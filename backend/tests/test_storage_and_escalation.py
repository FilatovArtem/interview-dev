import asyncio
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import event, select, update
from sqlalchemy.engine import Engine

from config import Settings
from controllers.chat import get_chat_service
from db import create_engine
from integrations.chad import ChadClient
from main import app
from models import Chat, TurnAttempt
from services.chat import AttemptRecord, ChatService, ChatServiceError
from tests.test_accounts_and_chats import client, make_account  # noqa: F401

CODE = 'Почему падает?\n```python\ndef f(x):\n    return x / 0\n```'


def _chad(calls: list[str], **overrides: object) -> ChatService:
    settings = Settings(
        **{
            'chat_mode': 'chad',
            'chad_api_key': 'sk-test',
            'chad_model': 'gpt-6.2-sol',
            'chad_api_base_url': 'https://chad.test/v1',
            'chad_timeout_seconds': 10.0,
            'chad_fast_model': 'claude-5.5-haiku',
            'chad_fallback_model': '',
            'chad_pro_model': 'claude-5.5-opus',
            **overrides,
        }
    )

    def handler(request: httpx.Request) -> httpx.Response:
        model = json.loads(request.content)['model']
        calls.append(model)
        return httpx.Response(
            200, json={'model': model, 'choices': [{'message': {'content': f'ответ {model}'}}]}
        )

    chad = ChadClient(
        api_key='sk-test',
        model='gpt-6.2-sol',
        base_url=settings.chad_api_base_url,
        transport=httpx.MockTransport(handler),
    )
    return ChatService(settings=settings, chad_client=chad)


def _db(query):
    async def run():
        engine = create_engine()
        try:
            async with engine.connect() as connection:
                return (await connection.execute(query)).all()
        finally:
            await engine.dispose()

    return asyncio.run(run())


def _attempts(chat_id: str) -> list:
    return _db(
        select(
            TurnAttempt.attempt_no,
            TurnAttempt.trigger,
            TurnAttempt.served_tier,
            TurnAttempt.status,
            TurnAttempt.operation_id,
        )
        .where(TurnAttempt.chat_id == UUID(chat_id))
        .order_by(TurnAttempt.created_at, TurnAttempt.attempt_no)
    )


def _chat_row(chat_id: str):
    (row,) = _db(
        select(Chat.revision, Chat.route_tier, Chat.in_flight_until).where(Chat.id == UUID(chat_id))
    )
    return row


@pytest.fixture
def sql():
    statements: list[str] = []

    def listen(_conn, _cursor, statement, *_):
        statements.append(statement)

    event.listen(Engine, 'before_cursor_execute', listen)
    yield statements
    event.remove(Engine, 'before_cursor_execute', listen)


def _new_chat(api, suffix):
    assert make_account(api, f'first-{suffix}').status_code == 201
    chat_id = api.post('/api/chats', json={}).json()['id']
    return chat_id, f'/api/chats/{chat_id}'


def _send(api, url, content, revision=None, **extra):
    body = {'id': str(uuid4()), 'content': content, **extra}
    if revision is not None:
        body['expected_revision'] = revision
    return api.post(f'{url}/messages', json=body)


def test_hot_path_reads_without_locks_and_replies_with_delta(client, sql):  # noqa: F811
    api, suffix = client
    chat_id, url = _new_chat(api, suffix)
    for i in range(30):
        assert _send(api, url, f'Вопрос {i}').status_code == 200

    sql.clear()
    full = api.get(url).json()
    assert len(full['messages']) == 60 and full['chat']['revision'] == 30
    assert not any('FOR UPDATE' in s for s in sql)

    tail = api.get(url, params={'after_position': 28}).json()
    assert [m['position'] for m in tail['messages']] == [29, 29, 30, 30]

    sql.clear()
    turn = {'id': str(uuid4()), 'content': 'Ещё', 'expected_revision': 30, 'delta': True}
    reply = api.post(f'{url}/messages', json=turn)
    assert reply.status_code == 200, reply.text
    body = reply.json()
    assert [m['role'] for m in body['messages']] == ['user', 'assistant']
    assert body['chat']['revision'] == 31 and body['previous_revision'] == 30
    assert body['messages'][0]['position'] == 31
    history_reads = [s for s in sql if 'FROM chat_turns' in s and 'position <=' in s]
    assert len(history_reads) == 1

    sql.clear()
    replay = api.post(f'{url}/messages', json=turn)
    assert replay.json()['messages'] == body['messages'] and replay.json()['is_delta'] is True


def test_stale_and_concurrent_tabs_are_rejected_before_llm(client):  # noqa: F811
    api, suffix = client
    chat_id, url = _new_chat(api, suffix)
    calls: list[str] = []
    entered, release = threading.Event(), threading.Event()

    class Held(ChatService):
        async def generate_reply(self, history):
            calls.append('call')
            entered.set()
            await asyncio.to_thread(release.wait, 5)
            return 'ответ'

    app.dependency_overrides[get_chat_service] = lambda: Held()
    with ThreadPoolExecutor(max_workers=1) as executor:
        first = executor.submit(_send, api, url, 'Первая вкладка', 0)
        assert entered.wait(5)
        second = _send(api, url, 'Вторая вкладка', 0)
        release.set()
        assert first.result().status_code == 200
    assert second.status_code == 409 and second.json()['code'] == 'chat_changed'
    assert calls == ['call']
    assert _chat_row(chat_id).in_flight_until is None

    stale = _send(api, url, 'Отставшая', 0)
    assert stale.status_code == 409 and stale.json()['code'] == 'chat_changed'
    assert calls == ['call']

    saved = first.result().json()['messages'][0]['turn_id']
    retry = {'id': saved, 'content': 'Первая вкладка', 'expected_revision': 0}
    assert api.post(f'{url}/messages', json=retry).status_code == 200
    conflict = api.post(f'{url}/messages', json={**retry, 'content': 'Другое'})
    assert conflict.status_code == 409 and conflict.json()['code'] == 'turn_conflict'
    assert calls == ['call']


def test_provider_failure_releases_lease_and_logs_attempt(client):  # noqa: F811
    api, suffix = client
    chat_id, url = _new_chat(api, suffix)
    service = _chad([])

    async def unavailable(*_, **__):
        raise ChatServiceError(503, 'chad_unavailable', 'Позже.', attempts=attempts)

    attempts = (
        AttemptRecord(
            1,
            'auto',
            'treatment',
            'v1',
            ('greeting',),
            'fast',
            'fast',
            'm',
            None,
            'error',
            'chad_unavailable',
            5,
        ),
    )
    service.generate = unavailable
    app.dependency_overrides[get_chat_service] = lambda: service
    assert _send(api, url, 'Привет!', 0).status_code == 503
    assert _chat_row(chat_id).in_flight_until is None
    assert [(a.status, a.attempt_no) for a in _attempts(chat_id)] == [('error', 1)]
    app.dependency_overrides.clear()
    assert _send(api, url, 'Привет!', 0).status_code == 200


def test_sticky_route_tier_and_escalation_ladder(client):  # noqa: F811
    api, suffix = client
    chat_id, url = _new_chat(api, suffix)
    calls: list[str] = []
    app.dependency_overrides[get_chat_service] = lambda: _chad(calls)

    first = _send(api, url, 'Привет!', 0, delta=True).json()
    assert calls == ['claude-5.5-haiku'] and first['can_escalate'] is True
    assert _chat_row(chat_id).route_tier == 'fast'
    turn1 = first['messages'][0]['turn_id']

    esc_url = f'{url}/turns/{turn1}/escalate'
    attempt_id = str(uuid4())
    escalated = api.post(esc_url, json={'attempt_id': attempt_id, 'expected_revision': 1})
    assert escalated.status_code == 200, escalated.text
    assert calls[-1] == 'gpt-6.2-sol'
    assert escalated.json()['chat']['revision'] == 2
    assert escalated.json()['messages'][-1]['content'] == 'ответ gpt-6.2-sol'
    assert _chat_row(chat_id).route_tier == 'balanced'
    again = api.post(esc_url, json={'attempt_id': attempt_id})
    assert again.status_code == 200 and len(calls) == 2
    rows = _attempts(chat_id)
    assert [(r.attempt_no, r.trigger, r.served_tier) for r in rows] == [
        (1, 'auto', 'fast'),
        (2, 'escalate', 'balanced'),
    ]
    assert rows[0].operation_id is None and str(rows[1].operation_id) == attempt_id

    pro = api.post(esc_url, json={'attempt_id': str(uuid4()), 'delta': True}).json()
    assert calls[-1] == 'claude-5.5-opus' and pro['can_escalate'] is False
    maxed = api.post(esc_url, json={'attempt_id': str(uuid4())})
    assert maxed.status_code == 409 and maxed.json()['code'] == 'already_max_tier'

    second = _send(api, url, CODE, 3, delta=True).json()
    assert second['messages'][0]['position'] == 4 and calls[-1] == 'gpt-6.2-sol'
    third = _send(api, url, 'Спасибо!', 4).json()
    assert calls[-1] == 'gpt-6.2-sol' and len(third['messages']) == 6
    assert _chat_row(chat_id).route_tier == 'balanced'
    stale = api.post(esc_url, json={'attempt_id': str(uuid4())})
    assert stale.status_code == 409 and stale.json()['code'] == 'not_latest_turn'


def test_floor_stays_balanced_after_complex_turn_leaves_window(client):  # noqa: F811
    api, suffix = client
    chat_id, url = _new_chat(api, suffix)
    calls: list[str] = []
    app.dependency_overrides[get_chat_service] = lambda: _chad(calls)
    assert _send(api, url, CODE, memory_limit=1).status_code == 200
    assert _send(api, url, 'Спасибо!', memory_limit=1).status_code == 200
    assert calls == ['gpt-6.2-sol', 'gpt-6.2-sol']


def test_control_arm_escalates_balanced_to_pro(client):  # noqa: F811
    api, suffix = client
    chat_id, url = _new_chat(api, suffix)
    calls: list[str] = []
    app.dependency_overrides[get_chat_service] = lambda: _chad(calls, router_rollout_percent=0)
    turn = _send(api, url, 'Привет!', 0).json()['messages'][0]['turn_id']
    assert calls == ['gpt-6.2-sol']
    response = api.post(f'{url}/turns/{turn}/escalate', json={'attempt_id': str(uuid4())})
    assert response.status_code == 200 and calls[-1] == 'claude-5.5-opus'
    assert response.json()['can_escalate'] is False


def _exec(statement):
    async def run():
        engine = create_engine()
        try:
            async with engine.begin() as connection:
                await connection.execute(statement)
        finally:
            await engine.dispose()

    asyncio.run(run())


def _held(service: ChatService, entered: threading.Event, release: threading.Event, fail=None):
    original = service.generate

    async def generate(*args, **kwargs):
        entered.set()
        await asyncio.to_thread(release.wait, 5)
        if fail is not None:
            raise fail
        return await original(*args, **kwargs)

    service.generate = generate
    return service


def _unavailable():
    record = AttemptRecord(
        1, 'escalate', 'treatment', 'v1', (), 'balanced', 'balanced', 'm', None, 'error',
        'chad_unavailable', 5,
    )  # fmt: skip
    return ChatServiceError(503, 'chad_unavailable', 'Позже.', attempts=(record,))


def test_escalation_moves_turn_to_new_revision_for_tail_reads(client, sql):  # noqa: F811
    api, suffix = client
    chat_id, url = _new_chat(api, suffix)
    app.dependency_overrides[get_chat_service] = lambda: _chad([])
    turn = _send(api, url, 'Привет!', 0).json()['messages'][0]['turn_id']
    escalated = api.post(f'{url}/turns/{turn}/escalate', json={'attempt_id': str(uuid4())})
    assert escalated.json()['chat']['revision'] == 2

    sql.clear()
    tail = api.get(url, params={'after_position': 1}).json()
    assert [m['position'] for m in tail['messages']] == [2, 2]
    assert tail['messages'][1]['content'] == 'ответ gpt-6.2-sol'
    assert tail['context_start_index'] == 0 and tail['can_escalate'] is True
    assert not any('FOR UPDATE' in s for s in sql)
    assert api.get(url).json()['context_start_index'] == 0


def test_delta_divider_and_replay_of_older_turn(client):  # noqa: F811
    api, suffix = client
    chat_id, url = _new_chat(api, suffix)
    small = {'context_char_budget': 400, 'context_epoch_step': 2}
    app.dependency_overrides[get_chat_service] = lambda: _chad([], **small)
    first = _send(api, url, 'Вопрос 0', delta=True).json()
    for i in range(1, 30):
        assert _send(api, url, f'Вопрос {i}').status_code == 200
    last = _send(api, url, 'Последний', delta=True).json()
    assert last['context_start_index'] > 0

    turn = last['messages'][0]['turn_id']
    escalated = api.post(
        f'{url}/turns/{turn}/escalate',
        json={'attempt_id': str(uuid4()), 'expected_revision': 31, 'delta': True},
    ).json()
    assert escalated['context_start_index'] == last['context_start_index'] > 0
    attempts = _db(
        select(TurnAttempt.trigger, TurnAttempt.reasons)
        .where(TurnAttempt.chat_id == UUID(chat_id), TurnAttempt.turn_id == UUID(turn))
        .order_by(TurnAttempt.attempt_no)
    )
    assert attempts == [('auto', 'digest_present'), ('escalate', 'digest_present')]

    old = first['messages'][0]['turn_id']
    replay = api.post(
        f'{url}/messages', json={'id': old, 'content': 'Вопрос 0', 'delta': True}
    ).json()
    assert replay['is_delta'] is False and replay['context_start_index'] > 0


def test_same_turn_retry_during_lease_is_rejected_until_ttl(client):  # noqa: F811
    api, suffix = client
    chat_id, url = _new_chat(api, suffix)
    calls: list[str] = []
    entered, release = threading.Event(), threading.Event()
    app.dependency_overrides[get_chat_service] = lambda: _held(_chad(calls), entered, release)
    body = {'id': str(uuid4()), 'content': 'Привет!', 'expected_revision': 0}
    with ThreadPoolExecutor(max_workers=1) as executor:
        first = executor.submit(api.post, f'{url}/messages', json=body)
        assert entered.wait(5)
        retry = api.post(f'{url}/messages', json=body)
        release.set()
        assert first.result().status_code == 200
    assert retry.status_code == 409 and retry.json()['code'] == 'operation_in_flight'
    assert len(calls) == 1

    # A lease left behind by a crashed worker expires and is taken over.
    _exec(
        update(Chat)
        .where(Chat.id == UUID(chat_id))
        .values(in_flight_operation_id=uuid4(), in_flight_until=datetime.now(UTC) - timedelta(1))
    )
    app.dependency_overrides[get_chat_service] = lambda: _chad(calls)
    assert _send(api, url, 'Снова', 1).status_code == 200
    assert _chat_row(chat_id).in_flight_until is None


def test_escalate_holds_lease_and_failure_releases_it(client):  # noqa: F811
    api, suffix = client
    chat_id, url = _new_chat(api, suffix)
    calls: list[str] = []
    app.dependency_overrides[get_chat_service] = lambda: _chad(calls)
    sent = _send(api, url, 'Привет!', 0).json()
    turn, answer = sent['messages'][0]['turn_id'], sent['messages'][1]['content']
    esc_url = f'{url}/turns/{turn}/escalate'

    entered, release = threading.Event(), threading.Event()
    app.dependency_overrides[get_chat_service] = lambda: _held(
        _chad(calls), entered, release, _unavailable()
    )
    attempt_id = str(uuid4())
    with ThreadPoolExecutor(max_workers=1) as executor:
        failing = executor.submit(
            api.post, esc_url, json={'attempt_id': attempt_id, 'expected_revision': 1}
        )
        assert entered.wait(5)
        other = api.post(esc_url, json={'attempt_id': str(uuid4()), 'expected_revision': 1})
        racing = _send(api, url, 'Вторая вкладка', 1)
        release.set()
        assert failing.result().status_code == 503
    assert other.status_code == 409 and racing.status_code == 409
    assert len(calls) == 1
    row = _chat_row(chat_id)
    assert row.in_flight_until is None and row.revision == 1
    assert [a.status for a in _attempts(chat_id)] == ['ok', 'error']
    assert api.get(url).json()['messages'][1]['content'] == answer

    app.dependency_overrides[get_chat_service] = lambda: _chad(calls)
    again = api.post(esc_url, json={'attempt_id': attempt_id, 'expected_revision': 1})
    assert again.status_code == 200 and again.json()['chat']['revision'] == 2
    assert [a.attempt_no for a in _attempts(chat_id)] == [1, 2, 3]


def test_soft_delete_during_failing_generation_keeps_503_and_attempt(client):  # noqa: F811
    api, suffix = client
    chat_id, url = _new_chat(api, suffix)
    entered, release = threading.Event(), threading.Event()
    failure = _unavailable()
    app.dependency_overrides[get_chat_service] = lambda: _held(_chad([]), entered, release, failure)
    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(_send, api, url, 'Привет!', 0)
        assert entered.wait(5)
        assert api.delete(url).status_code == 204
        release.set()
        response = pending.result()
    assert response.status_code == 503 and response.json()['code'] == 'chad_unavailable'
    assert [a.status for a in _attempts(chat_id)] == ['error']
    assert _chat_row(chat_id).in_flight_until is None


def test_superseded_generation_is_logged_but_never_served(client):  # noqa: F811
    api, suffix = client
    chat_id, url = _new_chat(api, suffix)
    calls: list[str] = []
    app.dependency_overrides[get_chat_service] = lambda: _chad(calls)
    turn = _send(api, url, 'Привет!', 0).json()['messages'][0]['turn_id']
    esc_url = f'{url}/turns/{turn}/escalate'

    entered, release = threading.Event(), threading.Event()
    app.dependency_overrides[get_chat_service] = lambda: _held(_chad(calls), entered, release)
    attempt_id = str(uuid4())
    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(api.post, esc_url, json={'attempt_id': attempt_id})
        assert entered.wait(5)
        _exec(update(Chat).where(Chat.id == UUID(chat_id)).values(revision=Chat.revision + 1))
        release.set()
        lost = pending.result()
    assert lost.status_code == 409 and lost.json()['code'] == 'chat_changed'
    rows = _attempts(chat_id)
    assert [(r.attempt_no, r.status, r.operation_id) for r in rows] == [
        (1, 'ok', None),
        (2, 'superseded', None),
    ]

    app.dependency_overrides[get_chat_service] = lambda: _chad(calls)
    retry = api.post(esc_url, json={'attempt_id': attempt_id})
    assert retry.status_code == 200 and calls[-1] == 'gpt-6.2-sol'
    assert retry.json()['messages'][-1]['content'] == 'ответ gpt-6.2-sol'
    pro = api.post(esc_url, json={'attempt_id': str(uuid4())})
    assert pro.status_code == 200 and calls[-1] == 'claude-5.5-opus'
    assert [r.attempt_no for r in _attempts(chat_id)] == [1, 2, 3, 4]


def test_legacy_race_marks_loser_superseded(client):  # noqa: F811
    api, suffix = client
    chat_id, url = _new_chat(api, suffix)
    entered, release = threading.Event(), threading.Event()
    app.dependency_overrides[get_chat_service] = lambda: _held(_chad([]), entered, release)
    with ThreadPoolExecutor(max_workers=1) as executor:
        slow = executor.submit(_send, api, url, 'Медленная')
        assert entered.wait(5)
        app.dependency_overrides[get_chat_service] = lambda: _chad([])
        assert _send(api, url, 'Быстрая').status_code == 200
        release.set()
        assert slow.result().status_code == 409
    assert sorted(r.status for r in _attempts(chat_id)) == ['ok', 'superseded']


def test_get_uses_repeatable_read_snapshot_across_concurrent_escalation(client):  # noqa: F811
    """Concurrent escalate moving position must not hide the latest turn from GET."""
    api, suffix = client
    chat_id, url = _new_chat(api, suffix)
    app.dependency_overrides[get_chat_service] = lambda: _chad([])
    assert _send(api, url, 'Ход 1', 0).status_code == 200
    second = _send(api, url, 'Ход 2', 1).json()
    turn_id = second['messages'][-1]['turn_id']

    from services.chat_storage import ChatStorage

    original_owned_chat = ChatStorage._owned_chat
    chat_read, esc_done = threading.Event(), threading.Event()

    async def paused_owned_chat(self, owner_id, cid, *, lock=False):
        row = await original_owned_chat(self, owner_id, cid, lock=lock)
        if not lock and not chat_read.is_set():
            chat_read.set()
            await asyncio.to_thread(esc_done.wait, 5)
        return row

    ChatStorage._owned_chat = paused_owned_chat  # type: ignore[method-assign]
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            reader = executor.submit(api.get, url)
            assert chat_read.wait(5)
            ChatStorage._owned_chat = original_owned_chat  # type: ignore[method-assign]
            esc = api.post(
                f'{url}/turns/{turn_id}/escalate',
                json={'attempt_id': str(uuid4()), 'expected_revision': 2},
            )
            assert esc.status_code == 200 and esc.json()['chat']['revision'] == 3
            esc_done.set()
            snap = reader.result().json()
    finally:
        ChatStorage._owned_chat = original_owned_chat  # type: ignore[method-assign]

    assert snap['chat']['revision'] == 2
    assert len(snap['messages']) == 4
    assert [m['position'] for m in snap['messages']] == [1, 1, 2, 2]


def test_replay_sees_escalation_committed_before_snapshot(client, monkeypatch):  # noqa: F811
    from services.chat_storage import ChatStorage

    api, suffix = client
    _, url = _new_chat(api, suffix)
    calls = []
    app.dependency_overrides[get_chat_service] = lambda: _chad(calls)
    turn_id = str(uuid4())
    turn = {'id': turn_id, 'content': CODE, 'expected_revision': 0, 'delta': True}
    assert api.post(f'{url}/messages', json=turn).status_code == 200

    snapshot = ChatStorage._snapshot

    async def snapshot_after_escalation(self, owner_id, chat_id, settings):
        # The retry has found the saved turn; let the other tab commit before its snapshot.
        improved = await asyncio.to_thread(
            api.post,
            f'{url}/turns/{turn_id}/escalate',
            json={'attempt_id': str(uuid4()), 'expected_revision': 1},
        )
        assert improved.status_code == 200, improved.text
        return await snapshot(self, owner_id, chat_id, settings)

    monkeypatch.setattr(ChatStorage, '_snapshot', snapshot_after_escalation)
    response = api.post(f'{url}/messages', json=turn)
    assert response.status_code == 200, response.text
    replay = response.json()
    current = api.get(url).json()
    assert replay['chat']['revision'] == current['chat']['revision'] == 2
    assert current['messages'][-1]['content'] == 'ответ claude-5.5-opus'
    assert replay['messages'] == current['messages']
    assert replay['previous_revision'] == 1
    assert calls == ['gpt-6.2-sol', 'claude-5.5-opus']


def test_replay_after_other_tab_turn_returns_full_snapshot(client):  # noqa: F811
    api, suffix = client
    chat_id, url = _new_chat(api, suffix)
    app.dependency_overrides[get_chat_service] = lambda: _chad([])
    t1 = {'id': str(uuid4()), 'content': 'Первый', 'expected_revision': 0, 'delta': True}
    fresh = api.post(f'{url}/messages', json=t1).json()
    assert fresh['is_delta'] is True and fresh['previous_revision'] == 0

    latest = api.post(f'{url}/messages', json=t1).json()
    assert latest['is_delta'] is True and latest['previous_revision'] == 0

    assert _send(api, url, 'Второй из B', 1).status_code == 200
    replay = api.post(f'{url}/messages', json=t1).json()
    assert replay['is_delta'] is False and replay['previous_revision'] is None
    assert replay['chat']['revision'] == 2
    assert [m['position'] for m in replay['messages']] == [1, 1, 2, 2]


def test_escalate_replay_after_newer_turn_is_full_snapshot(client):  # noqa: F811
    api, suffix = client
    chat_id, url = _new_chat(api, suffix)
    app.dependency_overrides[get_chat_service] = lambda: _chad([])
    turn = _send(api, url, 'Привет!', 0).json()['messages'][0]['turn_id']
    body = {'attempt_id': str(uuid4()), 'expected_revision': 1, 'delta': True}
    assert api.post(f'{url}/turns/{turn}/escalate', json=body).json()['is_delta'] is True
    assert _send(api, url, 'Дальше', 2).status_code == 200
    replay = api.post(f'{url}/turns/{turn}/escalate', json=body).json()
    assert replay['is_delta'] is False and len(replay['messages']) == 4


def test_tail_read_reports_exact_divider(client, monkeypatch):  # noqa: F811
    monkeypatch.setenv('CONTEXT_CHAR_BUDGET', '400')
    monkeypatch.setenv('CONTEXT_EPOCH_STEP', '2')
    api, suffix = client
    chat_id, url = _new_chat(api, suffix)
    small = {'context_char_budget': 400, 'context_epoch_step': 2}
    app.dependency_overrides[get_chat_service] = lambda: _chad([], **small)
    for i in range(20):
        assert _send(api, url, f'Вопрос {i}').status_code == 200
    full = api.get(url).json()
    assert full['context_start_index'] > 0 and full['is_delta'] is False
    tail = api.get(url, params={'after_position': 18}).json()
    assert tail['is_delta'] is True and len(tail['messages']) == 4
    assert tail['context_start_index'] == full['context_start_index']


def test_long_provider_model_name_is_stored(client):  # noqa: F811
    api, suffix = client
    chat_id, url = _new_chat(api, suffix)
    long_name = 'm' * 80
    service = _chad([])
    original = service._chad_client.complete

    async def complete(*args, **kwargs):
        return replace(await original(*args, **kwargs), model=long_name)

    service._chad_client.complete = complete
    app.dependency_overrides[get_chat_service] = lambda: service
    assert _send(api, url, 'Привет!', 0).status_code == 200
    (row,) = _db(select(TurnAttempt.model).where(TurnAttempt.chat_id == UUID(chat_id)))
    assert row.model == long_name


def test_same_balanced_and_pro_model_cannot_escalate(client):  # noqa: F811
    api, suffix = client
    chat_id, url = _new_chat(api, suffix)
    calls: list[str] = []
    same = {'chad_model': 'claude-5.5-opus', 'router_rollout_percent': 0}
    app.dependency_overrides[get_chat_service] = lambda: _chad(calls, **same)
    sent = _send(api, url, 'Привет!', 0).json()
    assert calls == ['claude-5.5-opus'] and sent['can_escalate'] is False
    turn = sent['messages'][0]['turn_id']
    refused = api.post(f'{url}/turns/{turn}/escalate', json={'attempt_id': str(uuid4())})
    assert refused.status_code == 409 and refused.json()['code'] == 'already_max_tier'
    assert calls == ['claude-5.5-opus']


def test_lease_too_short_refuses_paid_call(client, monkeypatch):  # noqa: F811
    api, suffix = client
    chat_id, url = _new_chat(api, suffix)
    calls: list[str] = []
    app.dependency_overrides[get_chat_service] = lambda: _chad(calls)
    monkeypatch.setattr('services.chat_storage.MIN_GENERATION_S', 100.0)
    response = _send(api, url, 'Привет!', 0)
    assert response.status_code == 409 and calls == []
    assert _chat_row(chat_id).in_flight_until is None

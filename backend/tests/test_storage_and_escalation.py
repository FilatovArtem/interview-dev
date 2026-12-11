import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import event, select, update
from sqlalchemy.engine import Engine

from controllers.chat import get_chat_service
from db import create_engine
from main import app
from models import Chat
from services.chat import ChatService, ChatServiceError
from tests.test_accounts_and_chats import client, make_account  # noqa: F401


def _db(query):
    async def run():
        engine = create_engine()
        try:
            async with engine.connect() as connection:
                return (await connection.execute(query)).all()
        finally:
            await engine.dispose()

    return asyncio.run(run())


def _chat_row(chat_id: str):
    (row,) = _db(
        select(Chat.revision, Chat.in_flight_until).where(Chat.id == UUID(chat_id))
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


def _exec(statement):
    async def run():
        engine = create_engine()
        try:
            async with engine.begin() as connection:
                await connection.execute(statement)
        finally:
            await engine.dispose()

    asyncio.run(run())



def test_provider_failure_releases_lease(client):  # noqa: F811
    api, suffix = client
    chat_id, url = _new_chat(api, suffix)
    service = ChatService()

    async def unavailable(*_):
        raise ChatServiceError(503, 'chad_unavailable', 'Позже.')

    service.generate_reply = unavailable
    app.dependency_overrides[get_chat_service] = lambda: service
    assert _send(api, url, 'Привет!', 0).status_code == 503
    assert _chat_row(chat_id).in_flight_until is None
    app.dependency_overrides.clear()
    assert _send(api, url, 'Повтор', 0).status_code == 200


def test_same_turn_retry_during_lease_is_rejected_until_ttl(client):  # noqa: F811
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
    app.dependency_overrides.clear()
    assert _send(api, url, 'Снова', 1).status_code == 200
    assert _chat_row(chat_id).in_flight_until is None


def test_replay_after_other_tab_turn_returns_full_snapshot(client):  # noqa: F811
    api, suffix = client
    chat_id, url = _new_chat(api, suffix)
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


def test_tail_read_reports_exact_divider(client, monkeypatch):  # noqa: F811
    monkeypatch.setenv('CONTEXT_CHAR_BUDGET', '400')
    monkeypatch.setenv('CONTEXT_EPOCH_STEP', '2')
    api, suffix = client
    chat_id, url = _new_chat(api, suffix)
    for i in range(20):
        assert _send(api, url, f'Вопрос {i}').status_code == 200
    full = api.get(url).json()
    assert full['context_start_index'] > 0 and full['is_delta'] is False
    tail = api.get(url, params={'after_position': 18}).json()
    assert tail['is_delta'] is True and len(tail['messages']) == 4
    assert tail['context_start_index'] == full['context_start_index']

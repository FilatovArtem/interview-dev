import asyncio
import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete

from controllers.chat import get_chat_service
from db import create_engine
from main import app
from models import User
from services.chat import ChatService, ChatServiceError


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[TestClient, str]]:
    url = os.getenv('TEST_DATABASE_URL')
    if not url:
        pytest.skip('Set TEST_DATABASE_URL to a migrated PostgreSQL test database.')
    monkeypatch.setenv('DATABASE_URL', url)
    monkeypatch.setenv('CHAT_MODE', 'demo')
    monkeypatch.setenv('SESSION_COOKIE_SECURE', '0')
    suffix = f'{uuid4().hex}@example.com'

    async def clean_up() -> None:
        engine = create_engine()
        try:
            async with engine.begin() as connection:
                await connection.execute(
                    delete(User).where(User.email.in_([f'first-{suffix}', f'second-{suffix}']))
                )
        finally:
            await engine.dispose()

    try:
        with TestClient(app) as test_client:
            yield test_client, suffix
    finally:
        app.dependency_overrides.clear()
        asyncio.run(clean_up())


def make_account(client: TestClient, email: str):
    return client.post(
        '/api/auth/register',
        json={'email': email, 'password': 'test-password', 'display_name': 'Interview Test'},
    )


def test_account_session_is_persistent_and_revocable(client):
    api, suffix = client
    email = f'first-{suffix}'
    assert api.get('/api/auth/me').status_code == 401
    assert (
        api.post(
            '/api/chat',
            json={
                'messages': [{'role': 'user', 'content': 'Без входа'}],
            },
        ).status_code
        == 401
    )
    result = make_account(api, email)
    assert result.status_code == 201, result.text
    assert result.json() == {'email': email, 'display_name': 'Interview Test'}
    assert 'HttpOnly' in result.headers['set-cookie']
    assert 'SameSite=lax' in result.headers['set-cookie']
    assert result.headers['cache-control'] == 'no-store'
    token = api.cookies.get('session_token')
    assert api.get('/api/auth/me').status_code == 200
    assert make_account(api, email.upper()).status_code == 409
    assert api.post('/api/auth/logout').status_code == 204
    api.cookies.set('session_token', token, domain='testserver.local')
    assert api.get('/api/auth/me').status_code == 401
    api.cookies.clear()
    assert (
        api.post('/api/auth/login', json={'email': email, 'password': 'wrong'}).status_code == 401
    )
    assert (
        api.post(
            '/api/auth/login',
            json={
                'email': email.upper(),
                'password': 'test-password',
            },
        ).status_code
        == 200
    )
    assert api.get('/api/auth/me').json()['email'] == email


def test_persistent_history_retries_and_owner_isolation(client):
    api, suffix = client
    assert make_account(api, f'first-{suffix}').status_code == 201
    chat_id = str(uuid4())
    for _ in range(2):
        assert api.post('/api/chats', json={'id': chat_id}).json()['id'] == chat_id
    url = f'/api/chats/{chat_id}'
    turn = {'id': str(uuid4()), 'content': 'Первый вопрос'}

    async def unavailable(*_):
        raise ChatServiceError(503, 'chad_unavailable', 'Попробуйте ещё раз.')

    service = ChatService()
    service.generate_reply = unavailable
    app.dependency_overrides[get_chat_service] = lambda: service
    assert api.post(f'{url}/messages', json=turn).status_code == 503
    assert api.get(url).json()['messages'] == []
    app.dependency_overrides.clear()

    assert api.post(f'{url}/messages', json={**turn, 'content': '  '}).status_code == 422
    first = api.post(f'{url}/messages', json=turn)
    assert first.status_code == 200, first.text
    assert first.json()['chat']['title'] == 'Первый вопрос'
    assert api.post(f'{url}/messages', json=turn).json() == first.json()
    assert api.post(f'{url}/messages', json={**turn, 'content': 'Другой'}).status_code == 409
    second = api.post(f'{url}/messages', json={'id': str(uuid4()), 'content': 'Уточнение'})
    assert second.status_code == 200, second.text
    messages = second.json()['messages']
    assert [message['role'] for message in messages] == ['user', 'assistant'] * 2
    assert 'предыдущий вопрос' in messages[-1]['content'].lower()
    assert 'Первый вопрос' in messages[-1]['content']

    first_token = api.cookies.get('session_token')
    api.cookies.clear()
    assert make_account(api, f'second-{suffix}').status_code == 201
    assert api.get('/api/chats').json() == []
    assert api.get(url).status_code == 404
    assert api.patch(url, json={'title': 'Чужой'}).status_code == 404
    assert api.post(f'{url}/messages', json=turn).status_code == 404
    assert api.delete(url).status_code == 404

    api.cookies.clear()
    api.cookies.set('session_token', first_token, domain='testserver.local')
    assert api.get(url).json()['messages'] == messages
    assert api.patch(url, json={'title': 'Мой чат'}).json()['title'] == 'Мой чат'
    assert api.delete(url).status_code == 204
    assert api.get(url).status_code == 404
    assert api.get('/api/chats').json() == []


def test_concurrent_turn_can_retry_against_current_history(client):
    api, suffix = client
    assert make_account(api, f'first-{suffix}').status_code == 201
    chat_id = api.post('/api/chats', json={}).json()['id']
    url = f'/api/chats/{chat_id}/messages'
    barrier = Barrier(2)
    original_service = ChatService()

    class ConcurrentChatService(ChatService):
        async def generate_reply(self, history):
            await asyncio.to_thread(barrier.wait, 5)
            return await original_service.generate_reply(history)

    app.dependency_overrides[get_chat_service] = lambda: ConcurrentChatService()
    turns = [{'id': str(uuid4()), 'content': content} for content in ('Первый', 'Второй')]
    with ThreadPoolExecutor(max_workers=2) as executor:
        responses = list(executor.map(lambda turn: api.post(url, json=turn), turns))
    assert sorted(response.status_code for response in responses) == [200, 409]
    conflict = next(
        index for index, response in enumerate(responses) if response.status_code == 409
    )
    assert responses[conflict].json()['code'] == 'chat_changed'
    app.dependency_overrides.clear()
    retry = api.post(url, json=turns[conflict])
    assert retry.status_code == 200, retry.text
    assert len(retry.json()['messages']) == 4
    assert 'сообщений в контексте: 3' in retry.json()['messages'][-1]['content']


def test_saved_chat_applies_sliding_window_while_keeping_full_history(client):
    api, suffix = client
    assert make_account(api, f'first-{suffix}').status_code == 201
    chat_id = api.post('/api/chats', json={}).json()['id']
    url = f'/api/chats/{chat_id}/messages'

    seen_contexts: list[list[dict[str, str]]] = []

    class SpyChatService(ChatService):
        async def generate_reply(self, history: list[dict[str, str]]) -> str:
            seen_contexts.append(list(history))
            return f'Ответ #{len(seen_contexts)} (контекст: {len(history)})'

    app.dependency_overrides[get_chat_service] = lambda: SpyChatService()

    r1 = api.post(url, json={'id': str(uuid4()), 'content': 'Меня зовут Илья', 'memory_limit': 3})
    assert r1.status_code == 200
    r2 = api.post(url, json={'id': str(uuid4()), 'content': 'Я пишу на Python', 'memory_limit': 3})
    assert r2.status_code == 200
    r3 = api.post(url, json={'id': str(uuid4()), 'content': 'Что ты помнишь?', 'memory_limit': 3})
    assert r3.status_code == 200
    r4 = api.post(url, json={'id': str(uuid4()), 'content': 'Без истории', 'memory_limit': 1})
    assert r4.status_code == 200

    assert len(seen_contexts[0]) == 1
    assert len(seen_contexts[1]) == 3
    assert seen_contexts[2] == [
        {'role': 'user', 'content': 'Я пишу на Python'},
        {'role': 'assistant', 'content': 'Ответ #2 (контекст: 3)'},
        {'role': 'user', 'content': 'Что ты помнишь?'},
    ]
    assert seen_contexts[3] == [{'role': 'user', 'content': 'Без истории'}]
    assert len(r4.json()['messages']) == 8
    assert len(api.get(f'/api/chats/{chat_id}').json()['messages']) == 8
    invalid = api.post(url, json={'id': str(uuid4()), 'content': 'Ок', 'memory_limit': 0})
    assert invalid.status_code == 422


def test_saved_chat_default_policy_keeps_pin_and_reports_turn_boundary(client, monkeypatch):
    api, suffix = client
    monkeypatch.setenv('CONTEXT_CHAR_BUDGET', '600')
    assert make_account(api, f'first-{suffix}').status_code == 201
    chat_id = api.post('/api/chats', json={}).json()['id']
    url = f'/api/chats/{chat_id}/messages'
    seen: list[list[dict[str, str]]] = []

    class SpyChatService(ChatService):
        async def generate_reply(self, history):
            seen.append(list(history))
            return 'a' * 100

    app.dependency_overrides[get_chat_service] = lambda: SpyChatService()
    first = api.post(url, json={'id': str(uuid4()), 'content': 'Код CHAD-PIN-742'})
    assert first.json()['context_start_index'] == 0
    for i in range(12):
        last = api.post(url, json={'id': str(uuid4()), 'content': f'Вопрос {i}'})
        assert last.status_code == 200
    start = last.json()['context_start_index']
    assert start > 0 and start % 2 == 0
    assert api.get(f'/api/chats/{chat_id}').json()['context_start_index'] == start
    assert seen[-1][0]['role'] == 'system' and 'CHAD-PIN-742' in seen[-1][0]['content']
    assert seen[-1][1]['role'] == 'user'
    assert len(last.json()['messages']) == 26

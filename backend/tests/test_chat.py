import json

import httpx
import pytest
from fastapi.testclient import TestClient

from config import Settings
from controllers.chat import get_chat_service
from integrations.chad import ChadClient
from main import app
from services.chat import ChatService


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv('DATABASE_URL', '')
    app.dependency_overrides.clear()
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def test_demo_two_consecutive_turns_preserve_context(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv('CHAT_MODE', 'demo')

    first_resp = client.post(
        '/api/chat',
        json={'messages': [{'role': 'user', 'content': 'Что такое FastAPI?'}]},
    )
    assert first_resp.status_code == 200
    first_data = first_resp.json()
    assert first_data['message']['role'] == 'assistant'
    assert 'Что такое FastAPI?' in first_data['message']['content']

    second_resp = client.post(
        '/api/chat',
        json={
            'messages': [
                {'role': 'user', 'content': 'Что такое FastAPI?'},
                first_data['message'],
                {'role': 'user', 'content': 'А как в нём работает DI?'},
            ]
        },
    )
    assert second_resp.status_code == 200
    second_data = second_resp.json()
    assert second_data['message']['role'] == 'assistant'
    assert 'ход 2' in second_data['message']['content']
    assert 'сообщений в контексте: 3' in second_data['message']['content']
    assert 'Что такое FastAPI?' in second_data['message']['content']
    assert 'А как в нём работает DI?' in second_data['message']['content']


@pytest.mark.parametrize(
    'payload',
    [
        {'messages': []},
        {'messages': [{'role': 'user', 'content': '   '}]},
        {'messages': [{'role': 'user', 'content': 123}]},
        {'messages': [{'role': 'user', 'content': [{'type': 'text', 'text': 'hi'}]}]},
        {'messages': [{'role': 'system', 'content': 'hi'}]},
        {'messages': [{'role': 'assistant', 'content': 'hi'}]},
        {
            'messages': [
                {'role': 'user', 'content': 'Привет'},
                {'role': 'assistant', 'content': 'Ответ'},
            ]
        },
    ],
)
def test_validation_rejects_invalid_history(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, payload: dict[str, object]
) -> None:
    monkeypatch.setenv('CHAT_MODE', 'demo')

    resp = client.post('/api/chat', json=payload)
    assert resp.status_code == 422
    body = resp.json()
    assert body['code'] == 'validation_error'
    assert isinstance(body['detail'], str) and body['detail']


def test_chad_mode_requires_api_key(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('CHAT_MODE', 'chad')
    monkeypatch.delenv('CHAD_API_KEY', raising=False)
    monkeypatch.setenv('CHAD_MODEL', 'gpt-6.2-sol')

    resp = client.post('/api/chat', json={'messages': [{'role': 'user', 'content': 'Привет'}]})
    assert resp.status_code == 500
    body = resp.json()
    assert body['code'] == 'configuration_error'
    assert 'CHAD_API_KEY' in body['detail']


def test_chad_mode_requires_model(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('CHAT_MODE', 'chad')
    monkeypatch.setenv('CHAD_API_KEY', 'sk-chad-test-key')
    monkeypatch.delenv('CHAD_MODEL', raising=False)

    resp = client.post('/api/chat', json={'messages': [{'role': 'user', 'content': 'Привет'}]})
    assert resp.status_code == 500
    body = resp.json()
    assert body['code'] == 'configuration_error'
    assert 'CHAD_MODEL' in body['detail']


def test_invalid_chat_mode_returns_configuration_error(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv('CHAT_MODE', 'unknown')

    resp = client.post('/api/chat', json={'messages': [{'role': 'user', 'content': 'Привет'}]})
    assert resp.status_code == 500
    body = resp.json()
    assert body['code'] == 'configuration_error'
    assert 'CHAT_MODE' in body['detail']


def _override_chad_service(transport: httpx.AsyncBaseTransport) -> None:
    settings = Settings(
        chat_mode='chad',
        chad_api_key='sk-chad-secret-test',
        chad_model='gpt-6.2-sol',
        chad_api_base_url='https://ask.chadgpt.ru/api/v1',
        chad_timeout_seconds=10.0,
    )
    chad_client = ChadClient(
        api_key=settings.chad_api_key,
        model=settings.chad_model,
        base_url=settings.chad_api_base_url,
        timeout_seconds=settings.chad_timeout_seconds,
        transport=transport,
    )
    service = ChatService(settings=settings, chad_client=chad_client)
    app.dependency_overrides[get_chat_service] = lambda: service


def test_chad_mode_success_with_mock_transport(client: TestClient) -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured['url'] = str(request.url)
        captured['auth'] = request.headers.get('authorization')
        captured['body'] = json.loads(request.content.decode('utf-8'))
        return httpx.Response(
            200,
            json={
                'choices': [
                    {
                        'index': 0,
                        'message': {'role': 'assistant', 'content': '  Ответ от модели Chad  '},
                    }
                ]
            },
        )

    _override_chad_service(httpx.MockTransport(handler))

    resp = client.post(
        '/api/chat',
        json={
            'messages': [
                {'role': 'user', 'content': 'Привет'},
                {'role': 'assistant', 'content': 'Здравствуйте!'},
                {'role': 'user', 'content': 'Расскажи про FastAPI'},
            ]
        },
    )
    assert resp.status_code == 200
    assert resp.json() == {'message': {'role': 'assistant', 'content': 'Ответ от модели Chad'}}
    assert captured['url'] == 'https://ask.chadgpt.ru/api/v1/chat/completions'
    assert captured['auth'] == 'Bearer sk-chad-secret-test'
    assert captured['body'] == {
        'model': 'gpt-6.2-sol',
        'messages': [
            {'role': 'user', 'content': 'Привет'},
            {'role': 'assistant', 'content': 'Здравствуйте!'},
            {'role': 'user', 'content': 'Расскажи про FastAPI'},
        ],
        'stream': False,
    }


@pytest.mark.parametrize(
    ('upstream_status', 'upstream_body', 'expected_status', 'expected_code'),
    [
        (
            401,
            {
                'error': {
                    'message': 'RAW_SECRET_TEXT invalid key sk-chad-secret-test',
                    'type': 'invalid_api_key',
                }
            },
            502,
            'chad_auth_error',
        ),
        (
            403,
            {'error': {'message': 'RAW_FORBIDDEN', 'type': 'permission_denied'}},
            502,
            'chad_auth_error',
        ),
        (
            429,
            {'error': {'message': 'RAW_QUOTA_INTERNAL_DETAILS', 'type': 'insufficient_quota'}},
            429,
            'chad_quota_exceeded',
        ),
        (
            404,
            {
                'error': {
                    'message': 'RAW_MODEL_DETAILS',
                    'type': 'model_not_found',
                    'param': 'model',
                }
            },
            502,
            'chad_model_error',
        ),
        (
            503,
            {'error': {'message': 'RAW_UPSTREAM_TRACEBACK'}},
            503,
            'chad_unavailable',
        ),
    ],
)
def test_chad_http_errors_hide_raw_provider_payload(
    client: TestClient,
    upstream_status: int,
    upstream_body: dict[str, object],
    expected_status: int,
    expected_code: str,
) -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(upstream_status, json=upstream_body)

    _override_chad_service(httpx.MockTransport(handler))

    resp = client.post('/api/chat', json={'messages': [{'role': 'user', 'content': 'Привет'}]})
    assert resp.status_code == expected_status
    body = resp.json()
    assert body['code'] == expected_code
    assert 'RAW_' not in body['detail']
    assert 'sk-chad-secret-test' not in json.dumps(body)


def test_chad_network_and_timeout_and_malformed_errors(client: TestClient) -> None:
    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout('timed out', request=request)

    _override_chad_service(httpx.MockTransport(timeout_handler))
    resp_timeout = client.post(
        '/api/chat', json={'messages': [{'role': 'user', 'content': 'Привет'}]}
    )
    assert resp_timeout.status_code == 504
    assert resp_timeout.json()['code'] == 'chad_timeout'

    def connect_error_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError('connection refused', request=request)

    _override_chad_service(httpx.MockTransport(connect_error_handler))
    resp_connect = client.post(
        '/api/chat', json={'messages': [{'role': 'user', 'content': 'Привет'}]}
    )
    assert resp_connect.status_code == 503
    assert resp_connect.json()['code'] == 'chad_unavailable'

    def malformed_handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={'choices': []})

    _override_chad_service(httpx.MockTransport(malformed_handler))
    resp_malformed = client.post(
        '/api/chat', json={'messages': [{'role': 'user', 'content': 'Привет'}]}
    )
    assert resp_malformed.status_code == 503
    assert resp_malformed.json()['code'] == 'chad_unavailable'


def test_sliding_window_memory_limit_trims_messages_sent_to_model(client: TestClient) -> None:
    captured_messages: list[list[dict[str, str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode('utf-8'))
        captured_messages.append(body['messages'])
        return httpx.Response(
            200,
            json={'choices': [{'index': 0, 'message': {'role': 'assistant', 'content': 'Ок'}}]},
        )

    _override_chad_service(httpx.MockTransport(handler))

    full_history = [
        {'role': 'user', 'content': 'Меня зовут Илья'},
        {'role': 'assistant', 'content': 'Привет, Илья!'},
        {'role': 'user', 'content': 'Я пишу на Python'},
        {'role': 'assistant', 'content': 'Отличный язык!'},
        {'role': 'user', 'content': 'Что ты помнишь?'},
    ]

    resp_window = client.post('/api/chat', json={'messages': full_history, 'memory_limit': 3})
    assert resp_window.status_code == 200
    assert captured_messages[0] == full_history[-3:]

    resp_single = client.post('/api/chat', json={'messages': full_history, 'memory_limit': 1})
    assert resp_single.status_code == 200
    assert captured_messages[1] == [full_history[-1]]


@pytest.mark.parametrize('invalid_limit', [0, -5, 101, True, '3', 2.5])
def test_validation_rejects_invalid_memory_limit(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, invalid_limit: object
) -> None:
    monkeypatch.setenv('CHAT_MODE', 'demo')

    resp = client.post(
        '/api/chat',
        json={
            'messages': [{'role': 'user', 'content': 'Привет'}],
            'memory_limit': invalid_limit,
        },
    )
    assert resp.status_code == 422
    assert resp.json()['code'] == 'validation_error'

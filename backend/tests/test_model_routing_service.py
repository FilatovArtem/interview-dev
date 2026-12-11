import json

import httpx

from config import Settings
from services.chat import ChatService


async def test_shared_http_client_is_reused_and_not_closed() -> None:
    settings = Settings(
        chat_mode='chad',
        chad_api_key='sk-test',
        chad_model='gpt-6.2-sol',
        chad_api_base_url='https://chad.test/v1',
        chad_timeout_seconds=10.0,
    )
    models: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        models.append(json.loads(request.content)['model'])
        return httpx.Response(200, json={'choices': [{'message': {'content': 'Ответ'}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as shared:
        for _ in range(2):
            service = ChatService(settings=settings, http_client=shared)
            await service.generate_reply([{'role': 'user', 'content': 'Привет!'}])
        assert not shared.is_closed
    assert models == ['gpt-6.2-sol', 'gpt-6.2-sol']

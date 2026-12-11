from collections.abc import AsyncIterator

import httpx
from dishka import Provider, Scope, provide

from services.accounts import AccountService
from services.chat_storage import ChatStorage


class ServiceProvider(Provider):
    accounts = provide(AccountService, scope=Scope.REQUEST)
    chats = provide(ChatStorage, scope=Scope.REQUEST)

    @provide(scope=Scope.APP)
    async def http_client(self) -> AsyncIterator[httpx.AsyncClient]:
        """One keep-alive pool per process (ADR-0005 п. 4); closed with the container."""
        async with httpx.AsyncClient() as client:
            yield client

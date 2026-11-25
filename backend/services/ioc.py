from dishka import Provider, Scope, provide

from services.accounts import AccountService
from services.chat_storage import ChatStorage


class ServiceProvider(Provider):
    accounts = provide(AccountService, scope=Scope.REQUEST)
    chats = provide(ChatStorage, scope=Scope.REQUEST)

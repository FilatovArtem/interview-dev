import os
from collections.abc import AsyncIterator

from dishka import Provider, Scope, provide
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from services.chat import ChatServiceError


def database_enabled() -> bool:
    return bool(os.getenv('DATABASE_URL', '').strip())


def database_url() -> URL:
    raw_url = os.getenv('DATABASE_URL', '').strip()
    if not raw_url:
        raise ChatServiceError(503, 'database_disabled', 'Хранилище чатов не настроено.')
    try:
        url = make_url(raw_url)
        if url.drivername in {'postgresql', 'postgresql+asyncpg'}:
            return url.set(drivername='postgresql+asyncpg')
    except (ArgumentError, ValueError):
        pass
    raise ChatServiceError(500, 'configuration_error', 'Проверьте настройку DATABASE_URL.')


def create_engine() -> AsyncEngine:
    return create_async_engine(
        database_url(), pool_pre_ping=True, hide_parameters=True, connect_args={'timeout': 5}
    )


class DatabaseProvider(Provider):
    @provide(scope=Scope.APP)
    async def engine(self) -> AsyncIterator[AsyncEngine]:
        engine = create_engine()
        try:
            yield engine
        finally:
            await engine.dispose()

    @provide(scope=Scope.APP)
    def session_factory(self, engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
        return async_sessionmaker(engine, expire_on_commit=False)

    @provide(scope=Scope.REQUEST)
    async def session(
        self, factory: async_sessionmaker[AsyncSession]
    ) -> AsyncIterator[AsyncSession]:
        async with factory() as session:
            yield session

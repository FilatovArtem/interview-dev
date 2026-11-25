import hashlib
import secrets
from datetime import UTC, datetime, timedelta

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from models import AccountSession, User
from services.chat import ChatServiceError

SESSION_COOKIE = 'session_token'
SESSION_LIFETIME = timedelta(days=7)
_hasher = PasswordHasher()
_dummy_hash = _hasher.hash(secrets.token_urlsafe(32))


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class AccountService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def register(self, email: str, display_name: str, password: str) -> tuple[User, str]:
        password_hash = await run_in_threadpool(_hasher.hash, password)
        async with self.session.begin():
            statement = (
                insert(User)
                .values(email=email.lower(), display_name=display_name, password_hash=password_hash)
                .on_conflict_do_nothing(index_elements=[User.email])
                .returning(User)
            )
            user = await self.session.scalar(statement)
            if user is None:
                raise ChatServiceError(409, 'email_taken', 'Аккаунт с таким email уже существует.')
            token = self._new_token(user)
        return user, token

    async def login(self, email: str, password: str, old_token: str | None) -> tuple[User, str]:
        async with self.session.begin():
            user = await self.session.scalar(select(User).where(User.email == email.lower()))
        try:
            await run_in_threadpool(
                _hasher.verify, user.password_hash if user else _dummy_hash, password
            )
        except VerifyMismatchError:
            user = None
        if user is None:
            raise ChatServiceError(401, 'invalid_credentials', 'Неверный email или пароль.')

        async with self.session.begin():
            await self._revoke(old_token)
            await self.session.execute(
                delete(AccountSession).where(
                    AccountSession.user_id == user.id,
                    AccountSession.expires_at <= datetime.now(UTC),
                )
            )
            token = self._new_token(user)
        return user, token

    async def current_user(self, token: str | None) -> User:
        if token:
            async with self.session.begin():
                user = await self.session.scalar(
                    select(User)
                    .join(AccountSession, AccountSession.user_id == User.id)
                    .where(
                        AccountSession.token_hash == token_digest(token),
                        AccountSession.expires_at > datetime.now(UTC),
                    )
                )
            if user is not None:
                return user
        raise ChatServiceError(401, 'unauthorized', 'Войдите в аккаунт.')

    async def logout(self, token: str | None) -> None:
        async with self.session.begin():
            await self._revoke(token)

    async def _revoke(self, token: str | None) -> None:
        if token:
            await self.session.execute(
                delete(AccountSession).where(AccountSession.token_hash == token_digest(token))
            )

    def _new_token(self, user: User) -> str:
        token = secrets.token_urlsafe(32)
        self.session.add(
            AccountSession(
                user_id=user.id,
                token_hash=token_digest(token),
                expires_at=datetime.now(UTC) + SESSION_LIFETIME,
            )
        )
        return token

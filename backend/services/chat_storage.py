import asyncio
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from models import Chat, ChatTurn
from services.chat import ChatService, ChatServiceError
from services.memory import apply_sliding_window, build_context_from_settings, stored_turns

DEFAULT_TITLE = 'Новый чат'
LEASE_MARGIN_S = 5.0
MIN_GENERATION_S = 0.5


def _chat_changed() -> ChatServiceError:
    return ChatServiceError(
        409, 'chat_changed', 'В чате появилось новое сообщение. Повторите отправку.'
    )


class ChatStorage:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def list_chats(self, owner_id: UUID) -> list[Chat]:
        async with self.session.begin():
            rows = await self.session.scalars(
                select(Chat)
                .where(Chat.owner_id == owner_id, Chat.deleted_at.is_(None))
                .order_by(Chat.updated_at.desc(), Chat.id)
            )
            return list(rows)

    async def create(self, owner_id: UUID, chat_id: UUID) -> Chat:
        async with self.session.begin():
            await self.session.execute(
                insert(Chat)
                .values(id=chat_id, owner_id=owner_id, title=DEFAULT_TITLE)
                .on_conflict_do_nothing(index_elements=[Chat.id])
            )
            return await self._owned_chat(owner_id, chat_id)

    async def get(self, owner_id: UUID, chat_id: UUID) -> tuple[Chat, list[ChatTurn]]:
        async with self.session.begin():
            chat = await self._owned_chat(owner_id, chat_id, lock=True)
            return chat, await self._history(chat.id, chat.revision)

    async def rename(self, owner_id: UUID, chat_id: UUID, title: str) -> Chat:
        async with self.session.begin():
            chat = await self._owned_chat(owner_id, chat_id, lock=True)
            chat.title = title
            chat.updated_at = datetime.now(UTC)
        return chat

    async def delete(self, owner_id: UUID, chat_id: UUID) -> None:
        async with self.session.begin():
            chat = await self._owned_chat(owner_id, chat_id, lock=True)
            chat.deleted_at = datetime.now(UTC)

    async def send(
        self,
        owner_id: UUID,
        chat_id: UUID,
        turn_id: UUID,
        content: str,
        service: ChatService,
        *,
        memory_limit: int | None = None,
        expected_revision: int | None = None,
    ) -> tuple[Chat, list[ChatTurn]]:
        # Legacy clients (no expected_revision) keep the optimistic check at write time only;
        # every client that sends expected_revision is guarded by the In-Flight Lease.
        leased = expected_revision is not None
        async with self.session.begin():
            chat = await self._owned_chat(owner_id, chat_id, lock=leased)
            existing = await self._turn(chat_id, turn_id)
            if existing is None and leased:
                if chat.revision != expected_revision:
                    raise _chat_changed()
                deadline = self._acquire(chat, turn_id, service)
            else:
                deadline = None
            revision = chat.revision
        if existing is not None:
            return await self._replayed(owner_id, chat, existing, content)

        try:
            async with self.session.begin():
                turns = await self._history(chat_id, revision)
            if memory_limit is None:
                context = build_context_from_settings(
                    stored_turns(turns), content, service.settings
                ).messages
            else:
                history = [message for turn in stored_turns(turns) for message in turn]
                history.append({'role': 'user', 'content': content})
                context = apply_sliding_window(history, memory_limit)
            try:
                async with asyncio.timeout(_remaining(deadline)):
                    answer = (await service.generate_reply(context)).strip()
            except TimeoutError as exc:
                raise ChatServiceError(504, 'chad_timeout', 'Истекло время ожидания.') from exc
            if not answer or '\0' in answer:
                raise ChatServiceError(502, 'invalid_reply', 'Получен некорректный ответ модели.')
        except BaseException:
            if leased:
                await asyncio.shield(self._fail(owner_id, chat_id, turn_id))
            raise

        turn = None
        async with self.session.begin():
            chat = await self._locked_chat(owner_id, chat_id)
            existing = await self._turn(chat_id, turn_id)
            self._release(chat, turn_id)
            accepted = chat.deleted_at is None and existing is None and chat.revision == revision
            if accepted:
                turn = ChatTurn(
                    chat_id=chat_id,
                    id=turn_id,
                    position=revision + 1,
                    user_content=content,
                    assistant_content=answer,
                )
                self.session.add(turn)
                if revision == 0 and chat.title == DEFAULT_TITLE:
                    chat.title = ' '.join(content.split())[:80]
                chat.revision = turn.position
                chat.updated_at = datetime.now(UTC)
        if chat.deleted_at is not None:
            raise ChatServiceError(404, 'chat_not_found', 'Чат не найден.')
        if existing is not None:
            return await self._replayed(owner_id, chat, existing, content)
        if turn is None:
            raise _chat_changed()
        return chat, [*turns, turn]

    async def _replayed(
        self, owner_id: UUID, chat: Chat, turn: ChatTurn, content: str
    ) -> tuple[Chat, list[ChatTurn]]:
        if turn.user_content != content:
            raise ChatServiceError(409, 'turn_conflict', 'Этот запрос уже был отправлен.')
        return await self.get(owner_id, chat.id)

    def _acquire(self, chat: Chat, operation_id: UUID, service: ChatService) -> datetime:
        now = datetime.now(UTC)
        # Not reentrant: a network retry of the same operation must not start a second paid call.
        if chat.in_flight_until is not None and chat.in_flight_until > now:
            if chat.in_flight_operation_id == operation_id:
                raise ChatServiceError(
                    409,
                    'operation_in_flight',
                    'Этот запрос ещё обрабатывается сервером. Повторите через несколько секунд.',
                )
            raise _chat_changed()
        ttl = service.settings.chad_timeout_seconds + LEASE_MARGIN_S
        chat.in_flight_operation_id = operation_id
        chat.in_flight_until = now + timedelta(seconds=ttl)
        return chat.in_flight_until

    @staticmethod
    def _release(chat: Chat, operation_id: UUID) -> None:
        if chat.in_flight_operation_id == operation_id:
            chat.in_flight_operation_id = None
            chat.in_flight_until = None

    async def _fail(self, owner_id: UUID, chat_id: UUID, lease_id: UUID) -> None:
        if self.session.in_transaction():
            await self.session.rollback()
        async with self.session.begin():
            chat = await self._locked_chat(owner_id, chat_id)
            if chat is not None:
                self._release(chat, lease_id)

    async def _owned_chat(self, owner_id: UUID, chat_id: UUID, *, lock: bool = False) -> Chat:
        statement = select(Chat).where(
            Chat.id == chat_id, Chat.owner_id == owner_id, Chat.deleted_at.is_(None)
        )
        if lock:
            statement = statement.with_for_update()
        chat = await self.session.scalar(statement.execution_options(populate_existing=True))
        if chat is None:
            raise ChatServiceError(404, 'chat_not_found', 'Чат не найден.')
        return chat

    async def _locked_chat(self, owner_id: UUID, chat_id: UUID) -> Chat | None:
        """Row lock that also finds a chat soft-deleted mid-generation."""
        return await self.session.scalar(
            select(Chat)
            .where(Chat.id == chat_id, Chat.owner_id == owner_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )

    async def _turn(self, chat_id: UUID, turn_id: UUID) -> ChatTurn | None:
        """O(1) idempotency probe by primary key (ADR-0005 п. 2)."""
        return await self.session.scalar(
            select(ChatTurn)
            .where(ChatTurn.chat_id == chat_id, ChatTurn.id == turn_id)
            .execution_options(populate_existing=True)
        )

    async def _history(self, chat_id: UUID, revision: int) -> list[ChatTurn]:
        rows = await self.session.scalars(
            select(ChatTurn)
            .where(ChatTurn.chat_id == chat_id, ChatTurn.position <= revision)
            .order_by(ChatTurn.position)
        )
        return list(rows)


def _remaining(deadline: datetime | None) -> float | None:
    """Generation budget left inside the lease; refuse to call a paid model after losing it."""
    if deadline is None:
        return None
    left = (deadline - datetime.now(UTC)).total_seconds() - LEASE_MARGIN_S
    if left < MIN_GENERATION_S:
        raise _chat_changed()
    return left


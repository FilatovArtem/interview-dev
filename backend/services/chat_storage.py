import asyncio
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import select, text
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


@dataclass(frozen=True)
class ChatState:
    """`turns` go to the client; `history` (None if unread) is the full list for the divider.

    `is_delta`: `turns` is a tail after `previous_revision` (or a cursor), not the whole chat.
    """

    chat: Chat
    turns: list[ChatTurn]
    history: list[ChatTurn] | None
    previous_revision: int | None = None
    is_delta: bool = False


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

    async def get(
        self,
        owner_id: UUID,
        chat_id: UUID,
        *,
        after_position: int | None = None,
    ) -> ChatState:
        """Lock-free snapshot read bound to the revision it saw (ADR-0005 п. 1).

        The whole history is read even for `after_position` so the divider stays exact;
        only the tail goes over the network.
        """
        async with self.session.begin():
            await self._repeatable_read()
            chat = await self._owned_chat(owner_id, chat_id)
            history = await self._history(chat.id, chat.revision)
        if after_position is None:
            return ChatState(chat, history, history)
        turns = [turn for turn in history if turn.position > after_position]
        return ChatState(chat, turns, history, is_delta=True)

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
        delta: bool = False,
    ) -> ChatState:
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
            return await self._replayed(owner_id, chat, existing, content, delta)

        try:
            # Legacy memory_limit with a delta reply needs only the last limit // 2 turns.
            last = memory_limit // 2 if memory_limit is not None and delta else None
            async with self.session.begin():
                turns = await self._history(chat_id, revision, last=last)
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
            return await self._replayed(owner_id, chat, existing, content, delta)
        if turn is None:
            raise _chat_changed()
        history = None if last is not None else [*turns, turn]
        return ChatState(
            chat, [turn] if delta else history or [turn], history, revision, is_delta=delta
        )

    async def _replayed(
        self,
        owner_id: UUID,
        chat: Chat,
        turn: ChatTurn,
        content: str,
        delta: bool,
    ) -> ChatState:
        """Idempotent retry of a saved turn_id: 200 even with a stale expected_revision.

        A delta is safe only while the turn is still the latest write; otherwise the chat
        has moved on (another tab sent a turn) and a full snapshot is returned.
        """
        if turn.user_content != content:
            raise ChatServiceError(409, 'turn_conflict', 'Этот запрос уже был отправлен.')
        state = await self.get(owner_id, chat.id)
        latest = state.history[-1] if state.history else None
        if latest is None or latest.id != turn.id:
            return state
        state = replace(state, previous_revision=latest.position - 1)
        return replace(state, turns=[latest], is_delta=True) if delta else state

    async def _repeatable_read(self) -> None:
        await self.session.execute(text('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ'))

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

    async def _history(
        self,
        chat_id: UUID,
        revision: int,
        *,
        last: int | None = None,
    ) -> list[ChatTurn]:
        """Turns visible at `revision`, ascending; `last` keeps the newest N."""
        if last == 0:
            return []
        statement = select(ChatTurn).where(
            ChatTurn.chat_id == chat_id, ChatTurn.position <= revision
        ).execution_options(populate_existing=True)
        if last is None:
            return list(await self.session.scalars(statement.order_by(ChatTurn.position)))
        rows = await self.session.scalars(statement.order_by(ChatTurn.position.desc()).limit(last))
        return list(reversed(list(rows)))


def _remaining(deadline: datetime | None) -> float | None:
    """Generation budget left inside the lease; refuse to call a paid model after losing it."""
    if deadline is None:
        return None
    left = (deadline - datetime.now(UTC)).total_seconds() - LEASE_MARGIN_S
    if left < MIN_GENERATION_S:
        raise _chat_changed()
    return left


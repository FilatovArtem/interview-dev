import asyncio
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from config import Settings
from models import Chat, ChatTurn, TurnAttempt
from services.chat import (
    AttemptRecord,
    ChatService,
    ChatServiceError,
    GenerationResult,
    can_escalate,
    next_floor,
)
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
    can_escalate: bool = False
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
        settings: Settings,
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
            # The latest turn always sits at position == revision (send and escalate keep it).
            escalate = bool(history) and await self._can_escalate(chat, history[-1].id, settings)
        if after_position is None:
            return ChatState(chat, history, history, escalate)
        turns = [turn for turn in history if turn.position > after_position]
        return ChatState(chat, turns, history, escalate, is_delta=True)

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
            revision, floor = chat.revision, chat.route_tier
        if existing is not None:
            return await self._replayed(owner_id, chat, existing, content, delta, service)

        try:
            # Legacy memory_limit with a delta reply needs only the last limit // 2 turns.
            last = memory_limit // 2 if memory_limit is not None and delta else None
            async with self.session.begin():
                turns = await self._history(chat_id, revision, last=last)
            has_digest = False
            if memory_limit is None:
                built = build_context_from_settings(
                    stored_turns(turns), content, service.settings
                )
                context, has_digest = built.messages, built.has_digest
            else:
                history = [message for turn in stored_turns(turns) for message in turn]
                history.append({'role': 'user', 'content': content})
                context = apply_sliding_window(history, memory_limit)
            generation = _valid(
                await service.generate(
                    context,
                    floor=floor,
                    has_digest=has_digest,
                    subject_key=str(owner_id),
                    timeout_seconds=_remaining(deadline),
                )
            )
        except BaseException as exc:
            await asyncio.shield(self._fail(owner_id, chat_id, turn_id, turn_id, None, exc))
            raise

        turn = None
        async with self.session.begin():
            chat = await self._locked_chat(owner_id, chat_id)
            existing = await self._turn(chat_id, turn_id)
            self._release(chat, turn_id)
            accepted = chat.deleted_at is None and existing is None and chat.revision == revision
            await self._record(
                owner_id, chat_id, turn_id, None, generation.attempts, superseded=not accepted
            )
            if accepted:
                turn = ChatTurn(
                    chat_id=chat_id,
                    id=turn_id,
                    # revision, not max(position): escalations bump revision too (gaps are fine).
                    position=revision + 1,
                    user_content=content,
                    assistant_content=generation.content,
                )
                self.session.add(turn)
                if revision == 0 and chat.title == DEFAULT_TITLE:
                    chat.title = ' '.join(content.split())[:80]
                chat.revision = turn.position
                chat.route_tier = next_floor(chat.route_tier, generation.new_floor)
                chat.updated_at = datetime.now(UTC)
        if chat.deleted_at is not None:
            raise ChatServiceError(404, 'chat_not_found', 'Чат не найден.')
        if existing is not None:
            return await self._replayed(owner_id, chat, existing, content, delta, service)
        if turn is None:
            raise _chat_changed()
        history = None if last is not None else [*turns, turn]
        escalate = can_escalate(
            service.settings, chat.route_tier, generation.served_tier, generation.model
        )
        return ChatState(
            chat,
            [turn] if delta else history or [turn],
            history,
            escalate,
            revision,
            is_delta=delta,
        )

    async def escalate(
        self,
        owner_id: UUID,
        chat_id: UUID,
        turn_id: UUID,
        attempt_id: UUID,
        service: ChatService,
        *,
        expected_revision: int | None = None,
        delta: bool = False,
    ) -> ChatState:
        """Re-answer the latest turn one tier up (ADR-0004 п. 3); idempotent by attempt_id."""
        async with self.session.begin():
            chat = await self._owned_chat(owner_id, chat_id, lock=True)
            target = await self._turn(chat_id, turn_id)
            if target is None:
                raise ChatServiceError(404, 'turn_not_found', 'Сообщение не найдено.')
            done = await self.session.scalar(
                select(TurnAttempt.id)
                .where(
                    TurnAttempt.chat_id == chat_id,
                    TurnAttempt.turn_id == turn_id,
                    TurnAttempt.operation_id == attempt_id,
                    TurnAttempt.status == 'ok',
                )
                .limit(1)
            )
            if done is None:
                newer = await self.session.scalar(
                    select(ChatTurn.id)
                    .where(ChatTurn.chat_id == chat_id, ChatTurn.position > target.position)
                    .limit(1)
                )
                if newer is not None:
                    raise ChatServiceError(
                        409, 'not_latest_turn', 'Улучшить можно только последний ответ в чате.'
                    )
                if expected_revision is not None and chat.revision != expected_revision:
                    raise _chat_changed()
                served = await self._last_ok(chat_id, turn_id)
                previous, previous_model = served or ('balanced', None)
                if not can_escalate(service.settings, chat.route_tier, previous, previous_model):
                    raise ChatServiceError(
                        409, 'already_max_tier', 'Ответ уже сгенерирован самой мощной моделью.'
                    )
                deadline = self._acquire(chat, attempt_id, service)
            revision, floor = chat.revision, chat.route_tier
            question = target.user_content
        if done is not None:
            # A replay may follow other writes: always a full consistent snapshot.
            return await self._snapshot(owner_id, chat_id, service.settings)

        try:
            async with self.session.begin():
                turns = await self._history(chat_id, target.position - 1)
            context = build_context_from_settings(
                stored_turns(turns), question, service.settings
            )
            generation = _valid(
                await service.generate(
                    context.messages,
                    has_digest=context.has_digest,
                    floor=floor,
                    subject_key=str(owner_id),
                    trigger='escalate',
                    previous_served_tier=previous,
                    previous_model=previous_model,
                    timeout_seconds=_remaining(deadline),
                )
            )
        except BaseException as exc:
            await asyncio.shield(
                self._fail(owner_id, chat_id, turn_id, attempt_id, attempt_id, exc)
            )
            raise

        async with self.session.begin():
            chat = await self._locked_chat(owner_id, chat_id)
            self._release(chat, attempt_id)
            accepted = chat.deleted_at is None and chat.revision == revision
            await self._record(
                owner_id,
                chat_id,
                turn_id,
                attempt_id,
                generation.attempts,
                superseded=not accepted,
            )
            if accepted:
                target = await self._turn(chat_id, turn_id)
                target.assistant_content = generation.content
                chat.revision = revision + 1
                # Keep the latest turn at position == revision so ?after_position sees it.
                target.position = chat.revision
                chat.route_tier = next_floor(chat.route_tier, generation.new_floor)
                chat.updated_at = datetime.now(UTC)
        if chat.deleted_at is not None:
            raise ChatServiceError(404, 'chat_not_found', 'Чат не найден.')
        if not accepted:
            raise _chat_changed()
        history = [*turns, target]
        escalate = can_escalate(
            service.settings, chat.route_tier, generation.served_tier, generation.model
        )
        return ChatState(
            chat,
            [target] if delta else history,
            history,
            escalate,
            revision,
            is_delta=delta,
        )

    async def _replayed(
        self,
        owner_id: UUID,
        chat: Chat,
        turn: ChatTurn,
        content: str,
        delta: bool,
        service: ChatService,
    ) -> ChatState:
        """Idempotent retry of a saved turn_id: 200 even with a stale expected_revision.

        A delta is safe only while the turn is still the latest write; otherwise the chat
        has moved on (another tab's turn or escalation) and a full snapshot is returned.
        """
        if turn.user_content != content:
            raise ChatServiceError(409, 'turn_conflict', 'Этот запрос уже был отправлен.')
        state = await self._snapshot(owner_id, chat.id, service.settings)
        latest = state.history[-1] if state.history else None
        if latest is None or latest.id != turn.id:
            return state
        state = replace(state, previous_revision=latest.position - 1)
        return replace(state, turns=[latest], is_delta=True) if delta else state

    async def _snapshot(self, owner_id: UUID, chat_id: UUID, settings: Settings) -> ChatState:
        """Full chat at one consistent revision (REPEATABLE READ)."""
        async with self.session.begin():
            await self._repeatable_read()
            chat = await self._owned_chat(owner_id, chat_id)
            history = await self._history(chat.id, chat.revision)
            escalate = bool(history) and await self._can_escalate(chat, history[-1].id, settings)
        return ChatState(chat, history, history, escalate)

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

    async def _fail(
        self,
        owner_id: UUID,
        chat_id: UUID,
        turn_id: UUID,
        lease_id: UUID,
        operation_id: UUID | None,
        exc: BaseException,
    ) -> None:
        """Release the lease at once and keep the failed attempts' telemetry."""
        attempts = exc.attempts if isinstance(exc, ChatServiceError) else ()
        if self.session.in_transaction():
            await self.session.rollback()
        async with self.session.begin():
            chat = await self._locked_chat(owner_id, chat_id)
            if chat is None:
                return
            self._release(chat, lease_id)
            await self._record(owner_id, chat_id, turn_id, operation_id, attempts)

    async def _record(
        self,
        owner_id: UUID,
        chat_id: UUID,
        turn_id: UUID,
        operation_id: UUID | None,
        attempts: Sequence[AttemptRecord],
        *,
        superseded: bool = False,
    ) -> None:
        """Numbering is taken under the chat row lock, so it never collides.

        A superseded generation keeps its cost but never counts as served or as done.
        """
        current_max = await self.session.scalar(
            select(func.coalesce(func.max(TurnAttempt.attempt_no), 0)).where(
                TurnAttempt.chat_id == chat_id, TurnAttempt.turn_id == turn_id
            )
        )
        if superseded:
            operation_id = None
            attempts = [
                replace(a, status='superseded', error_code='chat_changed')
                if a.status == 'ok'
                else a
                for a in attempts
            ]
        for i, attempt in enumerate(attempts, start=1):
            self.session.add(
                TurnAttempt(
                    chat_id=chat_id,
                    owner_id=owner_id,
                    turn_id=turn_id,
                    operation_id=operation_id,
                    attempt_no=current_max + i,
                    trigger=attempt.trigger,
                    arm=attempt.arm,
                    policy_version=attempt.policy_version,
                    reasons=','.join(attempt.reasons),
                    decided_tier=attempt.decided_tier,
                    served_tier=attempt.served_tier,
                    model=attempt.model,
                    fallback_from=attempt.fallback_from,
                    status=attempt.status,
                    error_code=attempt.error_code,
                    latency_ms=attempt.latency_ms,
                    prompt_tokens=attempt.prompt_tokens,
                    completion_tokens=attempt.completion_tokens,
                    cached_tokens=attempt.cached_tokens,
                    cost_rub=attempt.cost_rub,
                )
            )

    async def _last_ok(self, chat_id: UUID, turn_id: UUID) -> tuple[str, str] | None:
        """(served_tier, model) of the answer currently shown for the turn."""
        row = (
            await self.session.execute(
                select(TurnAttempt.served_tier, TurnAttempt.model)
                .where(
                    TurnAttempt.chat_id == chat_id,
                    TurnAttempt.turn_id == turn_id,
                    TurnAttempt.status == 'ok',
                )
                .order_by(TurnAttempt.attempt_no.desc())
                .limit(1)
            )
        ).first()
        return (row.served_tier, row.model) if row else None

    async def _can_escalate(self, chat: Chat, turn_id: UUID, settings: Settings) -> bool:
        served = await self._last_ok(chat.id, turn_id)
        tier, model = served or ('balanced', None)
        return can_escalate(settings, chat.route_tier, tier, model)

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
        after: int | None = None,
    ) -> list[ChatTurn]:
        """Turns visible at `revision`, ascending; `last` keeps the newest N, `after` the tail."""
        if last == 0:
            return []
        statement = select(ChatTurn).where(
            ChatTurn.chat_id == chat_id, ChatTurn.position <= revision
        ).execution_options(populate_existing=True)
        if after is not None:
            statement = statement.where(ChatTurn.position > after)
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


def _valid(generation: GenerationResult) -> GenerationResult:
    content = generation.content.strip()
    if not content or '\0' in content:
        attempts = generation.attempts
        if attempts:
            last = replace(attempts[-1], status='error', error_code='invalid_reply')
            attempts = (*attempts[:-1], last)
        raise ChatServiceError(
            502, 'invalid_reply', 'Получен некорректный ответ модели.', attempts=attempts
        )
    return replace(generation, content=content)

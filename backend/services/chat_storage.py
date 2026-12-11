from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from models import Chat, ChatTurn
from services.chat import ChatService, ChatServiceError
from services.memory import apply_sliding_window, build_context_from_settings, stored_turns

DEFAULT_TITLE = 'Новый чат'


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
            return chat, await self._history(chat.id)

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
    ) -> tuple[Chat, list[ChatTurn]]:
        chat, turns = await self.get(owner_id, chat_id)
        if self._already_saved(turns, turn_id, content):
            return chat, turns
        revision = chat.revision
        if memory_limit is None:
            context = build_context_from_settings(
                stored_turns(turns), content, service.settings
            ).messages
        else:
            history = [message for turn in stored_turns(turns) for message in turn]
            history.append({'role': 'user', 'content': content})
            context = apply_sliding_window(history, memory_limit)
        answer = (await service.generate_reply(context)).strip()
        if not answer or '\0' in answer:
            raise ChatServiceError(502, 'invalid_reply', 'Получен некорректный ответ модели.')

        async with self.session.begin():
            chat = await self._owned_chat(owner_id, chat_id, lock=True)
            turns = await self._history(chat_id)
            if self._already_saved(turns, turn_id, content):
                return chat, turns
            if chat.revision != revision:
                raise ChatServiceError(
                    409, 'chat_changed', 'В чате появилось новое сообщение. Повторите отправку.'
                )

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
        return chat, [*turns, turn]

    async def _owned_chat(self, owner_id: UUID, chat_id: UUID, *, lock: bool = False) -> Chat:
        statement = select(Chat).where(
            Chat.id == chat_id, Chat.owner_id == owner_id, Chat.deleted_at.is_(None)
        )
        if lock:
            statement = statement.with_for_update().execution_options(populate_existing=True)
        chat = await self.session.scalar(statement)
        if chat is None:
            raise ChatServiceError(404, 'chat_not_found', 'Чат не найден.')
        return chat

    async def _history(self, chat_id: UUID) -> list[ChatTurn]:
        rows = await self.session.scalars(
            select(ChatTurn).where(ChatTurn.chat_id == chat_id).order_by(ChatTurn.position)
        )
        return list(rows)

    @staticmethod
    def _already_saved(turns: list[ChatTurn], turn_id: UUID, content: str) -> bool:
        for turn in turns:
            if turn.id == turn_id:
                if turn.user_content != content:
                    raise ChatServiceError(409, 'turn_conflict', 'Этот запрос уже был отправлен.')
                return True
        return False

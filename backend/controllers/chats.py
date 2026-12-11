from datetime import datetime
from typing import Annotated
from uuid import UUID, uuid4

from dishka.integrations.fastapi import DishkaRoute, FromDishka
from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StringConstraints

from config import Settings
from controllers.chat import ChatMessage, get_chat_service, get_settings
from models import Chat, ChatTurn
from services.accounts import SESSION_COOKIE, AccountService
from services.chat import ChatService
from services.chat_storage import ChatStorage
from services.memory import (
    MAX_MEMORY_LIMIT,
    MIN_MEMORY_LIMIT,
    stored_turns,
    verbatim_start_from_settings,
)

router = APIRouter(prefix='/api/chats', tags=['chats'], route_class=DishkaRoute)


async def get_owner(request: Request) -> UUID:
    accounts = await request.state.dishka_container.get(AccountService)
    return (await accounts.current_user(request.cookies.get(SESSION_COOKIE))).id


Owner = Annotated[UUID, Depends(get_owner)]


class ChatSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    title: str
    revision: int
    updated_at: datetime


class SavedMessage(ChatMessage):
    id: str


class ChatDetail(BaseModel):
    chat: ChatSummary
    messages: list[SavedMessage]
    context_start_index: int = 0


class NewChat(BaseModel):
    id: UUID = Field(default_factory=uuid4)


class RenameChat(BaseModel):
    title: Annotated[
        str,
        StringConstraints(
            strip_whitespace=True, min_length=1, max_length=80, pattern=r'^[^\x00]+$'
        ),
    ]


class SendTurn(BaseModel):
    id: UUID
    content: Annotated[
        str,
        StringConstraints(
            strict=True,
            strip_whitespace=True,
            min_length=1,
            max_length=20000,
            pattern=r'^[^\x00]+$',
        ),
    ]
    memory_limit: StrictInt | None = Field(
        default=None, ge=MIN_MEMORY_LIMIT, le=MAX_MEMORY_LIMIT
    )
    expected_revision: StrictInt | None = Field(default=None, ge=0)


def _detail(chat: Chat, turns: list[ChatTurn], settings: Settings | None) -> ChatDetail:
    """`settings=None` (legacy memory_limit) reports no Context Divider."""
    messages = []
    for turn in turns:
        messages.extend(
            (
                SavedMessage(id=f'{turn.id}-user', role='user', content=turn.user_content),
                SavedMessage(
                    id=f'{turn.id}-assistant', role='assistant', content=turn.assistant_content
                ),
            )
        )
    # Boundary the default policy applies to the next turn: first message of the Verbatim Tail.
    start_turn = verbatim_start_from_settings(stored_turns(turns), settings) if settings else 0
    return ChatDetail(
        chat=ChatSummary.model_validate(chat),
        messages=messages,
        context_start_index=2 * start_turn,
    )


@router.get('')
async def list_chats(owner: Owner, storage: FromDishka[ChatStorage]) -> list[ChatSummary]:
    return [ChatSummary.model_validate(chat) for chat in await storage.list_chats(owner)]


@router.post('', status_code=201)
async def create_chat(
    payload: NewChat,
    owner: Owner,
    storage: FromDishka[ChatStorage],
) -> ChatSummary:
    return ChatSummary.model_validate(await storage.create(owner, payload.id))


@router.get('/{chat_id}')
async def get_chat(
    chat_id: UUID,
    owner: Owner,
    storage: FromDishka[ChatStorage],
) -> ChatDetail:
    return _detail(*await storage.get(owner, chat_id), get_settings())


@router.patch('/{chat_id}')
async def rename_chat(
    chat_id: UUID,
    payload: RenameChat,
    owner: Owner,
    storage: FromDishka[ChatStorage],
) -> ChatSummary:
    return ChatSummary.model_validate(await storage.rename(owner, chat_id, payload.title))


@router.delete('/{chat_id}', status_code=204)
async def delete_chat(chat_id: UUID, owner: Owner, storage: FromDishka[ChatStorage]) -> Response:
    await storage.delete(owner, chat_id)
    return Response(status_code=204)


@router.post('/{chat_id}/messages')
async def send_message(
    chat_id: UUID,
    payload: SendTurn,
    owner: Owner,
    storage: FromDishka[ChatStorage],
    service: Annotated[ChatService, Depends(get_chat_service)],
) -> ChatDetail:
    return _detail(
        *await storage.send(
            owner,
            chat_id,
            payload.id,
            payload.content,
            service,
            memory_limit=payload.memory_limit,
            expected_revision=payload.expected_revision,
        ),
        service.settings if payload.memory_limit is None else None,
    )

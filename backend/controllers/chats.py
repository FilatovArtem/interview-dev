from datetime import datetime
from typing import Annotated
from uuid import UUID, uuid4

from dishka.integrations.fastapi import DishkaRoute, FromDishka
from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StringConstraints

from config import Settings
from controllers.chat import ChatMessage, get_chat_service, get_settings
from services.accounts import SESSION_COOKIE, AccountService
from services.chat import ChatService
from services.chat_storage import ChatState, ChatStorage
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
    turn_id: UUID
    position: int


class ChatDetail(BaseModel):
    chat: ChatSummary
    messages: list[SavedMessage]
    # None: the full history was not read (legacy memory_limit), no divider is reported.
    context_start_index: int | None = 0
    # Whether the latest turn can still be re-answered by a stronger model (ADR-0004 п. 3).
    can_escalate: bool = False
    # Chat revision right before this operation: a tab whose revision differs must reload.
    previous_revision: int | None = None
    # True: `messages` is only a tail; False: the whole chat, the client replaces its copy.
    is_delta: bool = False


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
    memory_limit: StrictInt | None = Field(default=None, ge=MIN_MEMORY_LIMIT, le=MAX_MEMORY_LIMIT)
    expected_revision: StrictInt | None = Field(default=None, ge=0)
    # Reply with the created turn only instead of the whole chat (ADR-0005 п. 3).
    delta: bool = False


class EscalateTurn(BaseModel):
    attempt_id: UUID
    expected_revision: StrictInt | None = Field(default=None, ge=0)
    delta: bool = False


def _detail(state: ChatState, settings: Settings | None) -> ChatDetail:
    """`settings=None` (legacy memory_limit) reports no Context Divider."""
    messages = []
    for turn in state.turns:
        common = {'turn_id': turn.id, 'position': turn.position}
        messages.extend(
            (
                SavedMessage(
                    id=f'{turn.id}-user', role='user', content=turn.user_content, **common
                ),
                SavedMessage(
                    id=f'{turn.id}-assistant',
                    role='assistant',
                    content=turn.assistant_content,
                    **common,
                ),
            )
        )
    # Boundary the default policy applies to the next turn: first message of the Verbatim Tail.
    start_index = None
    if state.history is not None:
        start_turn = 0
        if settings and state.history:
            start_turn = verbatim_start_from_settings(stored_turns(state.history), settings)
        start_index = 2 * start_turn
    return ChatDetail(
        chat=ChatSummary.model_validate(state.chat),
        messages=messages,
        context_start_index=start_index,
        can_escalate=state.can_escalate,
        previous_revision=state.previous_revision,
        is_delta=state.is_delta,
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
    after_position: Annotated[int | None, Query(ge=0)] = None,
) -> ChatDetail:
    settings = get_settings()
    state = await storage.get(owner, chat_id, settings, after_position=after_position)
    return _detail(state, settings)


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
    state = await storage.send(
        owner,
        chat_id,
        payload.id,
        payload.content,
        service,
        memory_limit=payload.memory_limit,
        expected_revision=payload.expected_revision,
        delta=payload.delta,
    )
    return _detail(state, service.settings if payload.memory_limit is None else None)


@router.post('/{chat_id}/turns/{turn_id}/escalate')
async def escalate_turn(
    chat_id: UUID,
    turn_id: UUID,
    payload: EscalateTurn,
    owner: Owner,
    storage: FromDishka[ChatStorage],
    service: Annotated[ChatService, Depends(get_chat_service)],
) -> ChatDetail:
    state = await storage.escalate(
        owner,
        chat_id,
        turn_id,
        payload.attempt_id,
        service,
        expected_revision=payload.expected_revision,
        delta=payload.delta,
    )
    return _detail(state, service.settings)

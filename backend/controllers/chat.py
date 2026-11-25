from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field, StrictInt, StrictStr, field_validator

from db import database_enabled
from services.accounts import SESSION_COOKIE, AccountService
from services.chat import ChatService, ChatServiceError
from services.memory import MAX_MEMORY_LIMIT, MIN_MEMORY_LIMIT, apply_sliding_window


class ChatMessage(BaseModel):
    role: Literal['user', 'assistant']
    content: StrictStr

    @field_validator('content')
    @classmethod
    def validate_content(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError('Текст сообщения не может быть пустым.')
        return stripped


class ChatRequest(BaseModel):
    messages: list[ChatMessage]
    memory_limit: StrictInt | None = Field(
        default=None, ge=MIN_MEMORY_LIMIT, le=MAX_MEMORY_LIMIT
    )

    @field_validator('messages')
    @classmethod
    def validate_messages(cls, value: list[ChatMessage]) -> list[ChatMessage]:
        if len(value) == 0:
            raise ValueError('История сообщений не может быть пустой.')
        if value[-1].role != 'user':
            raise ValueError('Последнее сообщение в истории должно быть от пользователя.')
        return value


class ChatResponse(BaseModel):
    message: ChatMessage


router = APIRouter(prefix='/api', tags=['chat'])


def get_chat_service() -> ChatService:
    try:
        return ChatService()
    except ValueError as exc:
        raise ChatServiceError(500, 'configuration_error', str(exc)) from exc


@router.post('/chat', response_model=ChatResponse)
async def create_chat_reply(
    payload: ChatRequest,
    request: Request,
    service: Annotated[ChatService, Depends(get_chat_service)],
) -> ChatResponse:
    if database_enabled():
        accounts = await request.state.dishka_container.get(AccountService)
        await accounts.current_user(request.cookies.get(SESSION_COOKIE))
    history = [{'role': item.role, 'content': item.content} for item in payload.messages]
    history = apply_sliding_window(history, payload.memory_limit)
    reply_text = await service.generate_reply(history)
    return ChatResponse(message=ChatMessage(role='assistant', content=reply_text))

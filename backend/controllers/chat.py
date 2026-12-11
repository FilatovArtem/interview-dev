from typing import Annotated, Literal

import httpx
from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field, StrictInt, StrictStr, field_validator, model_validator

from config import Settings, load_settings
from db import database_enabled
from services.accounts import SESSION_COOKIE, AccountService
from services.chat import ChatService, ChatServiceError
from services.memory import (
    MAX_MEMORY_LIMIT,
    MIN_MEMORY_LIMIT,
    apply_sliding_window,
    build_context_from_settings,
    group_turns,
    verbatim_start_from_settings,
)
from services.telemetry import log_attempts

MAX_USER_MESSAGE_CHARS = 20_000
MAX_ASSISTANT_MESSAGE_CHARS = 100_000
MAX_HISTORY_MESSAGES = 400
MAX_TOTAL_HISTORY_CHARS = 1_000_000


class ChatMessage(BaseModel):
    role: Literal['user', 'assistant']
    content: StrictStr

    @field_validator('content')
    @classmethod
    def validate_content(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError('Текст сообщения не может быть пустым.')
        if '\x00' in stripped:
            raise ValueError('Сообщение не должно содержать нулевые байты.')
        return stripped


class GuestMessage(ChatMessage):
    @model_validator(mode='after')
    def validate_length(self) -> 'GuestMessage':
        limit = MAX_USER_MESSAGE_CHARS if self.role == 'user' else MAX_ASSISTANT_MESSAGE_CHARS
        if len(self.content) > limit:
            raise ValueError(f'Сообщение длиннее {limit} символов.')
        return self


class ChatRequest(BaseModel):
    messages: list[GuestMessage] = Field(max_length=MAX_HISTORY_MESSAGES)
    memory_limit: StrictInt | None = Field(default=None, ge=MIN_MEMORY_LIMIT, le=MAX_MEMORY_LIMIT)

    @field_validator('messages')
    @classmethod
    def validate_messages(cls, value: list[GuestMessage]) -> list[GuestMessage]:
        if len(value) == 0:
            raise ValueError('История сообщений не может быть пустой.')
        if value[-1].role != 'user':
            raise ValueError('Последнее сообщение в истории должно быть от пользователя.')
        if sum(len(item.content) for item in value) > MAX_TOTAL_HISTORY_CHARS:
            raise ValueError(
                f'Суммарный размер истории превышает {MAX_TOTAL_HISTORY_CHARS} символов.'
            )
        return value


class ChatResponse(BaseModel):
    message: ChatMessage
    context_start_index: int | None = None


router = APIRouter(prefix='/api', tags=['chat'])


def get_settings() -> Settings:
    try:
        return load_settings()
    except ValueError as exc:
        raise ChatServiceError(500, 'configuration_error', str(exc)) from exc


async def get_chat_service(request: Request) -> ChatService:
    http_client = await request.state.dishka_container.get(httpx.AsyncClient)
    return ChatService(settings=get_settings(), http_client=http_client)


@router.post('/chat', response_model=ChatResponse, response_model_exclude_none=True)
async def create_chat_reply(
    payload: ChatRequest,
    request: Request,
    service: Annotated[ChatService, Depends(get_chat_service)],
) -> ChatResponse:
    subject_key = None
    if database_enabled():
        accounts = await request.state.dishka_container.get(AccountService)
        user = await accounts.current_user(request.cookies.get(SESSION_COOKIE))
        subject_key = str(user.id)
    history = [{'role': item.role, 'content': item.content} for item in payload.messages]
    has_digest = False
    if payload.memory_limit is not None:
        context = apply_sliding_window(history, payload.memory_limit)
    else:
        built = build_context_from_settings(
            group_turns(history[:-1]), history[-1]['content'], service.settings
        )
        context, has_digest = built.messages, built.has_digest
    try:
        generation = await service.generate(context, subject_key=subject_key, has_digest=has_digest)
    except ChatServiceError as exc:
        log_attempts(exc.attempts)
        raise
    log_attempts(generation.attempts)
    reply_text = generation.content
    context_start_index = None
    if payload.memory_limit is None:
        completed = group_turns([*history, {'role': 'assistant', 'content': reply_text}])
        start_turn = verbatim_start_from_settings(completed, service.settings)
        context_start_index = sum(len(turn) for turn in completed[:start_turn]) or None
    return ChatResponse(
        message=ChatMessage(role='assistant', content=reply_text),
        context_start_index=context_start_index,
    )

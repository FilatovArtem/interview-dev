import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from dishka import make_async_container
from dishka.integrations.fastapi import setup_dishka
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from sqlalchemy.exc import SQLAlchemyError

from config import CHAT_MODES, load_env_files, load_settings
from controllers.auth import router as auth_router
from controllers.chat import router as chat_router
from controllers.chats import router as chats_router
from db import DatabaseProvider, database_enabled
from services.chat import ChatServiceError
from services.ioc import ServiceProvider

load_env_files()


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    try:
        yield
    finally:
        await app.state.dishka_container.close()


app = FastAPI(title='Interview AI Chat API', lifespan=lifespan)
setup_dishka(make_async_container(DatabaseProvider(), ServiceProvider()), app)


@app.middleware('http')
async def api_cache_control(request: Request, call_next) -> Response:
    response = await call_next(request)
    if request.url.path.startswith('/api/'):
        response.headers['Cache-Control'] = 'no-store'
    return response


def _format_validation_error(exc: RequestValidationError) -> str:
    errors = exc.errors()
    if not errors:
        return 'Некорректные данные запроса.'

    first = errors[0]
    err_type = first.get('type', '')
    field = first.get('loc', ())[-1:]
    msg = str(first.get('msg', ''))

    if field == ('email',):
        return 'Введите корректный email.'
    if field == ('password',):
        return 'Проверьте длину пароля. Для регистрации нужно от 8 до 128 символов.'
    if field == ('display_name',):
        return 'Введите имя длиной от 1 до 80 символов.'
    if field == ('title',):
        return 'Введите название длиной от 1 до 80 символов.'
    if field == ('content',) and str(err_type).startswith('string_too_'):
        return 'Введите сообщение длиной от 1 до 20 000 символов.'
    if str(err_type).startswith('uuid_'):
        return 'Некорректный идентификатор.'
    if err_type == 'string_type':
        return 'Сообщения должны содержать только текст.'
    if err_type == 'literal_error':
        return 'Поддерживаются только роли user и assistant.'
    if field == ('messages',) and err_type == 'too_long':
        return 'История не может содержать больше 400 сообщений.'
    if err_type == 'list_type':
        return 'Поле messages должно быть списком сообщений.'
    if err_type == 'missing':
        return 'Не передано обязательное поле запроса.'
    if err_type == 'json_invalid':
        return 'Тело запроса должно быть корректным JSON.'
    if msg.startswith('Value error, '):
        return msg.removeprefix('Value error, ')
    return msg or 'Некорректные данные запроса.'


@app.exception_handler(ChatServiceError)
async def handle_chat_service_error(_: Request, exc: ChatServiceError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={'detail': exc.message, 'code': exc.code},
    )


@app.exception_handler(RequestValidationError)
async def handle_validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
    return JSONResponse(
        status_code=422,
        content={
            'detail': _format_validation_error(exc),
            'code': 'validation_error',
        },
    )


@app.exception_handler(SQLAlchemyError)
@app.exception_handler(OSError)
async def handle_database_error(_: Request, exc: Exception) -> JSONResponse:
    logging.getLogger(__name__).error('Database operation failed: %s', type(exc).__name__)
    return JSONResponse(
        status_code=503,
        content={'detail': 'Хранилище чатов временно недоступно.', 'code': 'database_unavailable'},
    )


@app.get('/api/health')
async def health() -> dict[str, str | bool]:
    try:
        mode = load_settings().chat_mode
    except ValueError:
        mode = 'invalid'
    if mode not in CHAT_MODES:
        mode = 'invalid'
    return {'status': 'ok', 'mode': mode, 'accounts_enabled': database_enabled()}


app.include_router(chat_router)
app.include_router(auth_router)
app.include_router(chats_router)

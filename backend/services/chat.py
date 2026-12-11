import httpx

from config import Settings, load_settings
from integrations.chad import (
    ChadAuthError,
    ChadClient,
    ChadContextLengthError,
    ChadModelError,
    ChadQuotaError,
    ChadTimeoutError,
    ChadUnavailableError,
)


class ChatServiceError(Exception):
    """Application-level error with HTTP status and safe user-facing message."""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


def _truncate_preview(text: str, max_length: int = 80) -> str:
    if len(text) <= max_length:
        return text
    return f'{text[: max_length - 1]}…'


def _generate_demo_reply(messages: list[dict[str, str]]) -> str:
    user_messages = [m['content'] for m in messages if m['role'] == 'user']
    last_user = user_messages[-1]

    if len(user_messages) == 1:
        return (
            f'[Demo] Вы написали: «{last_user}». Это локальный демо-ответ без обращения к '
            'внешнему API. Задайте уточнение — история диалога будет передана на следующем ходе.'
        )

    prev_user = _truncate_preview(user_messages[-2])
    return (
        f'[Demo] Получено уточнение (ход {len(user_messages)}, сообщений в контексте: '
        f'{len(messages)}): «{last_user}». Предыдущий вопрос в контексте: «{prev_user}».'
    )


class ChatService:
    """Orchestrates demo and Chad chat completion flows."""

    def __init__(
        self,
        settings: Settings | None = None,
        chad_client: ChadClient | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._settings = settings if settings is not None else load_settings()
        self._chad_client = chad_client
        self._http_client = http_client

    @property
    def settings(self) -> Settings:
        return self._settings

    async def generate_reply(self, messages: list[dict[str, str]]) -> str:
        mode = self._settings.chat_mode
        if mode == 'demo':
            return _generate_demo_reply(messages)

        if mode != 'chad':
            raise ChatServiceError(
                500,
                'configuration_error',
                'Некорректное значение CHAT_MODE. Допустимые режимы: demo и chad.',
            )

        client = self._resolve_chad_client()
        try:
            return await client.create_chat_completion(messages)
        except ChadAuthError as exc:
            raise ChatServiceError(
                502,
                'chad_auth_error',
                'Ошибка авторизации в Chad API. Проверьте серверную переменную CHAD_API_KEY.',
            ) from exc
        except ChadQuotaError as exc:
            raise ChatServiceError(
                429,
                'chad_quota_exceeded',
                'Исчерпан лимит или баланс Chad API. '
                'Попробуйте позже или проверьте квоту аккаунта.',
            ) from exc
        except ChadModelError as exc:
            raise ChatServiceError(
                502,
                'chad_model_error',
                'Выбранная модель Chad недоступна. Проверьте CHAD_MODEL и список моделей в '
                'GET /api/v1/models.',
            ) from exc
        except ChadContextLengthError as exc:
            raise ChatServiceError(
                400,
                'context_length_exceeded',
                'Превышен допустимый размер контекста для модели. '
                'Начните новый чат или сократите сообщение.',
            ) from exc
        except ChadTimeoutError as exc:
            raise ChatServiceError(
                504,
                'chad_timeout',
                'Превышено время ожидания ответа от Chad API. Попробуйте повторить запрос.',
            ) from exc
        except ChadUnavailableError as exc:
            raise ChatServiceError(
                503,
                'chad_unavailable',
                'Сервис Chad API временно недоступен. Попробуйте повторить запрос позже.',
            ) from exc

    def _resolve_chad_client(self) -> ChadClient:
        if not self._settings.chad_api_key:
            raise ChatServiceError(
                500,
                'configuration_error',
                'Режим Chad не настроен: не задана серверная переменная CHAD_API_KEY.',
            )

        if not self._settings.chad_model:
            raise ChatServiceError(
                500,
                'configuration_error',
                'Режим Chad не настроен: не задана серверная переменная CHAD_MODEL.',
            )

        if self._chad_client is not None:
            return self._chad_client

        return ChadClient(
            api_key=self._settings.chad_api_key,
            model=self._settings.chad_model,
            base_url=self._settings.chad_api_base_url,
            timeout_seconds=self._settings.chad_timeout_seconds,
            http_client=self._http_client,
        )

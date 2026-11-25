import logging
from typing import Any

import httpx

logger = logging.getLogger(__name__)


class ChadClientError(Exception):
    """Base error raised when calling the Chad API fails."""


class ChadAuthError(ChadClientError):
    """Authentication or permission failure on Chad API."""


class ChadQuotaError(ChadClientError):
    """Quota or rate-limit failure on Chad API."""


class ChadModelError(ChadClientError):
    """Configured model is unavailable or not found in Chad API."""


class ChadUnavailableError(ChadClientError):
    """Upstream Chad API failure, network failure, or malformed payload."""


class ChadTimeoutError(ChadUnavailableError):
    """Timeout waiting for response from Chad API."""


def _extract_error_meta(response: httpx.Response) -> tuple[str | None, str | None]:
    """Read only safe error classification fields from a JSON response."""
    try:
        payload = response.json()
    except ValueError:
        return None, None

    if not isinstance(payload, dict):
        return None, None

    error_obj = payload.get('error')
    if not isinstance(error_obj, dict):
        return None, None

    error_type = error_obj.get('type')
    error_param = error_obj.get('param')
    return (
        error_type if isinstance(error_type, str) else None,
        error_param if isinstance(error_param, str) else None,
    )


def _extract_reply_content(payload: Any) -> str:
    """Validate and extract choices[0].message.content from a Chad completion payload."""
    if not isinstance(payload, dict):
        raise ChadUnavailableError('Unexpected response structure from Chad API.')

    choices = payload.get('choices')
    if not isinstance(choices, list) or not choices:
        raise ChadUnavailableError('Missing choices in Chad API response.')

    first_choice = choices[0]
    if not isinstance(first_choice, dict):
        raise ChadUnavailableError('Invalid choice item in Chad API response.')

    message = first_choice.get('message')
    if not isinstance(message, dict):
        raise ChadUnavailableError('Missing message in Chad API response.')

    content = message.get('content')
    if not isinstance(content, str) or not content.strip():
        raise ChadUnavailableError('Empty completion content in Chad API response.')

    return content.strip()


class ChadClient:
    """Async HTTP client for Chad OpenAI-compatible chat completions."""

    def __init__(
        self,
        api_key: str,
        model: str,
        base_url: str = 'https://ask.chadgpt.ru/api/v1',
        timeout_seconds: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._api_key = api_key
        self._model = model
        self._base_url = base_url.rstrip('/')
        self._timeout_seconds = timeout_seconds
        self._transport = transport

    async def create_chat_completion(self, messages: list[dict[str, str]]) -> str:
        url = f'{self._base_url}/chat/completions'
        headers = {
            'Authorization': f'Bearer {self._api_key}',
            'Content-Type': 'application/json',
        }
        body = {
            'model': self._model,
            'messages': messages,
            'stream': False,
        }

        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(self._timeout_seconds),
                transport=self._transport,
            ) as client:
                response = await client.post(url, json=body, headers=headers)
        except httpx.TimeoutException as exc:
            logger.warning('Chad API request timed out', extra={'timeout_s': self._timeout_seconds})
            raise ChadTimeoutError('Chad API request timed out.') from exc
        except httpx.RequestError as exc:
            logger.warning('Chad API request failed', extra={'error_kind': type(exc).__name__})
            raise ChadUnavailableError('Failed to connect to Chad API.') from exc

        if response.status_code != 200:
            self._raise_for_error_status(response)

        try:
            payload = response.json()
        except ValueError as exc:
            logger.warning('Chad API returned non-JSON 200 response')
            raise ChadUnavailableError('Invalid JSON received from Chad API.') from exc

        return _extract_reply_content(payload)

    def _raise_for_error_status(self, response: httpx.Response) -> None:
        status_code = response.status_code
        error_type, error_param = _extract_error_meta(response)
        logger.warning(
            'Chad API returned error status',
            extra={'status_code': status_code, 'error_type': error_type},
        )

        if status_code in (401, 403):
            raise ChadAuthError('Chad API authentication failed.')

        if status_code == 429 or error_type == 'insufficient_quota':
            raise ChadQuotaError('Chad API quota exceeded.')

        if status_code == 404 or (
            status_code in (400, 422)
            and (error_param == 'model' or error_type == 'model_not_found')
        ):
            raise ChadModelError('Chad model is unavailable.')

        raise ChadUnavailableError(f'Chad API error status {status_code}.')

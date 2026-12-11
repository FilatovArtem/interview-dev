import logging
import time
from dataclasses import dataclass, replace
from typing import Any

import httpx

logger = logging.getLogger(__name__)


class ChadClientError(Exception):
    """Base error raised when calling the Chad API fails."""

    # Billed usage of a 200 response that was still unusable (e.g. empty content).
    completion: 'ChadCompletion | None' = None


class ChadAuthError(ChadClientError):
    """Authentication or permission failure on Chad API."""


class ChadQuotaError(ChadClientError):
    """Quota or rate-limit failure on Chad API."""


class ChadModelError(ChadClientError):
    """Configured model is unavailable or not found in Chad API."""


class ChadContextLengthError(ChadClientError):
    """Request context exceeds the model's context window."""


class ChadUnavailableError(ChadClientError):
    """Upstream Chad API failure, network failure, or malformed payload."""


class ChadBadRequestError(ChadUnavailableError):
    """Client-side 4xx: maps to chad_unavailable but is never retried on another model."""


class ChadTimeoutError(ChadUnavailableError):
    """Timeout waiting for response from Chad API."""


_CONTEXT_LENGTH_MARKERS = ('context_length', 'maximum context', 'too many tokens', 'too long')


def _extract_error_meta(
    response: httpx.Response,
) -> tuple[str | None, str | None, str | None, bool]:
    """Read safe classification fields; the raw message is only checked for length markers."""
    try:
        payload = response.json()
    except ValueError:
        return None, None, None, False

    if not isinstance(payload, dict):
        return None, None, None, False

    error_obj = payload.get('error')
    if not isinstance(error_obj, dict):
        return None, None, None, False

    error_type = error_obj.get('type')
    error_param = error_obj.get('param')
    error_code = error_obj.get('code')
    message = error_obj.get('message')
    mentions_length = isinstance(message, str) and any(
        marker in message.lower() for marker in _CONTEXT_LENGTH_MARKERS
    )
    return (
        error_type if isinstance(error_type, str) else None,
        error_param if isinstance(error_param, str) else None,
        error_code if isinstance(error_code, str) else None,
        mentions_length,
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


def _token_count(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _extract_usage(payload: dict[str, Any]) -> tuple[int | None, int | None, int | None]:
    """Best-effort usage parsing: a missing or partial block never breaks a valid reply."""
    usage = payload.get('usage')
    if not isinstance(usage, dict):
        return None, None, None
    details = usage.get('prompt_tokens_details')
    cached = _token_count(details.get('cached_tokens')) if isinstance(details, dict) else None
    if cached is None:
        cached = _token_count(usage.get('cached_tokens'))
    return (
        _token_count(usage.get('prompt_tokens')),
        _token_count(usage.get('completion_tokens')),
        cached,
    )


@dataclass(frozen=True)
class ChadCompletion:
    content: str
    model: str
    prompt_tokens: int | None
    completion_tokens: int | None
    cached_tokens: int | None
    latency_ms: int


class ChadClient:
    """Async HTTP client for Chad OpenAI-compatible chat completions."""

    def __init__(
        self,
        api_key: str,
        model: str,
        base_url: str = 'https://ask.chadgpt.ru/api/v1',
        timeout_seconds: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._api_key = api_key
        self._model = model
        self._base_url = base_url.rstrip('/')
        self._timeout_seconds = timeout_seconds
        self._transport = transport
        self._http_client = http_client

    async def complete(
        self,
        messages: list[dict[str, str]],
        *,
        model: str | None = None,
        timeout_seconds: float | None = None,
    ) -> ChadCompletion:
        model = model or self._model
        timeout_s = timeout_seconds if timeout_seconds is not None else self._timeout_seconds
        started = time.perf_counter()
        url = f'{self._base_url}/chat/completions'
        headers = {
            'Authorization': f'Bearer {self._api_key}',
            'Content-Type': 'application/json',
        }
        body = {
            'model': model,
            'messages': messages,
            'stream': False,
        }

        timeout = httpx.Timeout(timeout_s)
        try:
            if self._http_client is not None and self._transport is None:
                response = await self._http_client.post(
                    url, json=body, headers=headers, timeout=timeout
                )
            else:
                async with httpx.AsyncClient(timeout=timeout, transport=self._transport) as client:
                    response = await client.post(url, json=body, headers=headers)
        except httpx.TimeoutException as exc:
            logger.warning('Chad API request timed out', extra={'timeout_s': timeout_s})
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

        actual_model = payload.get('model') if isinstance(payload, dict) else None
        prompt_tokens, completion_tokens, cached_tokens = (
            _extract_usage(payload) if isinstance(payload, dict) else (None, None, None)
        )
        completion = ChadCompletion(
            content='',
            model=actual_model if isinstance(actual_model, str) and actual_model else model,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cached_tokens=cached_tokens,
            latency_ms=round((time.perf_counter() - started) * 1000),
        )
        try:
            content = _extract_reply_content(payload)
        except ChadUnavailableError as exc:
            exc.completion = completion
            raise
        return replace(completion, content=content)

    def _raise_for_error_status(self, response: httpx.Response) -> None:
        status_code = response.status_code
        error_type, error_param, error_code, mentions_length = _extract_error_meta(response)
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
            and (error_param == 'model' or 'model_not_found' in (error_type, error_code))
        ):
            raise ChadModelError('Chad model is unavailable.')

        if status_code in (400, 413) and (
            status_code == 413 or error_code == 'context_length_exceeded' or mentions_length
        ):
            raise ChadContextLengthError('Chad API context length exceeded.')

        if 400 <= status_code < 500 and status_code != 408:
            raise ChadBadRequestError(f'Chad API rejected the request with status {status_code}.')
        raise ChadUnavailableError(f'Chad API error status {status_code}.')

import asyncio
import hashlib
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

import httpx

from config import Settings, estimate_cost_rub, load_settings
from integrations.chad import (
    ChadAuthError,
    ChadBadRequestError,
    ChadClient,
    ChadClientError,
    ChadCompletion,
    ChadContextLengthError,
    ChadModelError,
    ChadQuotaError,
    ChadTimeoutError,
    ChadUnavailableError,
)
from services.routing import POLICY_VERSION, RouteTier, decide_route, max_tier
from services.telemetry import log_attempts

Arm = Literal['control', 'treatment', 'off', 'shadow']
Trigger = Literal['auto', 'escalate']
AttemptStatus = Literal['ok', 'error', 'timeout']
# Only provider-side faults are worth a second model; auth/quota/context fail the same everywhere.
_FALLBACK_ERRORS = (ChadTimeoutError, ChadModelError, ChadUnavailableError)
_MIN_FALLBACK_TIMEOUT_S = 0.5


@dataclass(frozen=True)
class AttemptRecord:
    """One provider call; maps 1:1 onto a future turn_attempts row (no prompt/reply text)."""

    attempt_no: int
    trigger: Trigger
    arm: Arm
    policy_version: str
    reasons: tuple[str, ...]
    decided_tier: RouteTier
    served_tier: RouteTier
    model: str
    fallback_from: str | None
    status: AttemptStatus
    error_code: str | None
    latency_ms: int
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    cached_tokens: int | None = None
    cost_rub: Decimal | None = None


@dataclass(frozen=True)
class GenerationResult:
    content: str
    arm: Arm
    decided_tier: RouteTier
    served_tier: RouteTier
    new_floor: RouteTier
    model: str
    attempts: tuple[AttemptRecord, ...]


class ChatServiceError(Exception):
    """Application-level error with HTTP status and safe user-facing message."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        attempts: tuple[AttemptRecord, ...] = (),
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.attempts = attempts


def _truncate_preview(text: str, max_length: int = 80) -> str:
    if len(text) <= max_length:
        return text
    return f'{text[: max_length - 1]}…'


def _generate_demo_reply(messages: list[dict[str, str]], *, has_digest: bool) -> str:
    dialogue = messages[1:] if has_digest else messages
    user_messages = [m['content'] for m in dialogue if m['role'] == 'user']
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


def assign_arm(settings: Settings, subject_key: str | None) -> Arm:
    """Stable A/B bucket. Anonymous subjects join treatment only at 100%, else stay control."""
    if settings.router_mode != 'on':
        return settings.router_mode
    percent = settings.router_rollout_percent
    if subject_key is None:
        return 'treatment' if percent >= 100 else 'control'
    digest = hashlib.sha256(f'{settings.router_salt}:{subject_key}'.encode()).hexdigest()
    return 'treatment' if int(digest, 16) % 100 < percent else 'control'


def next_floor(current: RouteTier | None, served: RouteTier) -> RouteTier:
    """Sticky floor for chats.route_tier: pro is served on demand but pinned only as balanced."""
    return max_tier(current, 'balanced' if served == 'pro' else served)


def model_chain(settings: Settings, tier: RouteTier) -> list[tuple[RouteTier, str]]:
    """Candidates as (actual tier, model): a fallback is recorded at the tier it really serves."""
    if tier == 'fast' and settings.chad_fast_model not in ('', settings.chad_model):
        return [('fast', settings.chad_fast_model), ('balanced', settings.chad_model)]
    if tier == 'pro':
        first, second = ('pro', settings.chad_pro_model), ('balanced', settings.chad_model)
    else:
        first, second = (
            ('balanced', settings.chad_model),
            ('balanced', settings.chad_fallback_model),
        )
    return [pair for pair in (first, second) if pair[1]][: 1 if first[1] == second[1] else 2]


def _escalation_tier(floor: RouteTier | None, previous: RouteTier | None) -> RouteTier:
    """Manual escalation steps up from max(floor, previously served tier), never fast."""
    base = max_tier(floor, previous or 'fast')
    return 'pro' if base in ('balanced', 'pro') else 'balanced'


def escalation_chain(
    settings: Settings,
    floor: RouteTier | None,
    previous_tier: RouteTier | None,
    previous_model: str | None,
) -> tuple[RouteTier, list[tuple[RouteTier, str]]]:
    """Target tier and the models that may re-answer: never the tier or model already paid for."""
    served = _escalation_tier(floor, previous_tier)
    chain = model_chain(settings, served)
    if previous_tier in ('balanced', 'pro'):
        chain = [pair for pair in chain if pair[0] == 'pro']
    # The provider may report a dated alias, so the configured model of that tier counts too.
    configured = {'fast': settings.chad_fast_model, 'balanced': settings.chad_model}
    paid = {previous_model, configured.get(previous_tier or '')} - {None, ''}
    return served, [pair for pair in chain if pair[1] not in paid]


def can_escalate(
    settings: Settings,
    floor: RouteTier | None,
    previous_tier: RouteTier | None,
    previous_model: str | None,
) -> bool:
    """False once the next step would call no new model (e.g. CHAD_MODEL == CHAD_PRO_MODEL)."""
    if previous_tier == 'pro':
        return False
    if settings.chat_mode != 'chad':
        return True
    return bool(escalation_chain(settings, floor, previous_tier, previous_model)[1])


def _first_attempt_timeout(tier: RouteTier, total: float, chain_length: int) -> float:
    """Only a hung fast model is cut early; balanced/pro get the full budget.

    A slow but healthy balanced answer must not be cut into a double timeout; its fallback
    still gets the remaining deadline after fast 5xx/404/network failures.
    """
    if tier == 'fast' and chain_length >= 2:
        return min(12.0, total * 0.5)
    return total


def _to_service_error(exc: ChadClientError) -> ChatServiceError:
    if isinstance(exc, ChadAuthError):
        return ChatServiceError(
            502,
            'chad_auth_error',
            'Ошибка авторизации в Chad API. Проверьте серверную переменную CHAD_API_KEY.',
        )
    if isinstance(exc, ChadQuotaError):
        return ChatServiceError(
            429,
            'chad_quota_exceeded',
            'Исчерпан лимит или баланс Chad API. Попробуйте позже или проверьте квоту аккаунта.',
        )
    if isinstance(exc, ChadModelError):
        return ChatServiceError(
            502,
            'chad_model_error',
            'Выбранная модель Chad недоступна. Проверьте CHAD_MODEL и список моделей в '
            'GET /api/v1/models.',
        )
    if isinstance(exc, ChadContextLengthError):
        return ChatServiceError(
            400,
            'context_length_exceeded',
            'Превышен допустимый размер контекста для модели. '
            'Начните новый чат или сократите сообщение.',
        )
    if isinstance(exc, ChadTimeoutError):
        return ChatServiceError(
            504,
            'chad_timeout',
            'Превышено время ожидания ответа от Chad API. Попробуйте повторить запрос.',
        )
    return ChatServiceError(
        503,
        'chad_unavailable',
        'Сервис Chad API временно недоступен. Попробуйте повторить запрос позже.',
    )


def _usage_fields(completion: ChadCompletion | None, requested_model: str) -> dict[str, object]:
    if completion is None:
        return {}
    return {
        'prompt_tokens': completion.prompt_tokens,
        'completion_tokens': completion.completion_tokens,
        'cached_tokens': completion.cached_tokens,
        'cost_rub': estimate_cost_rub(
            completion.model,
            completion.prompt_tokens,
            completion.completion_tokens,
            completion.cached_tokens,
            fallback_model=requested_model,
        ),
    }


class ChatService:
    """Routes a turn to a model tier and runs it with fallback under one deadline."""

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
        """Text-only convenience wrapper over generate(); logs telemetry (no turn_attempts row)."""
        try:
            generation = await self.generate(messages)
        except ChatServiceError as exc:
            log_attempts(exc.attempts)
            raise
        log_attempts(generation.attempts)
        return generation.content

    async def generate(
        self,
        messages: list[dict[str, str]],
        *,
        floor: RouteTier | None = None,
        has_digest: bool = False,
        subject_key: str | None = None,
        trigger: Trigger = 'auto',
        previous_served_tier: RouteTier | None = None,
        previous_model: str | None = None,
        timeout_seconds: float | None = None,
    ) -> GenerationResult:
        mode = self._settings.chat_mode
        if mode not in ('demo', 'chad'):
            raise ChatServiceError(
                500,
                'configuration_error',
                'Некорректное значение CHAT_MODE. Допустимые режимы: demo и chad.',
            )

        # Auto never pins or serves pro: a pro floor is clamped to balanced.
        auto_floor: RouteTier | None = 'balanced' if floor == 'pro' else floor
        decision = decide_route(messages, floor=auto_floor, has_digest=has_digest)
        arm = assign_arm(self._settings, subject_key)
        decided = decision.decided_tier
        if trigger == 'escalate':
            served, escalation = escalation_chain(
                self._settings, floor, previous_served_tier, previous_model
            )
            new_floor = next_floor(auto_floor, 'balanced')
        else:
            served = decided if arm == 'treatment' else max_tier(decided, 'balanced')
            # The floor follows the policy decision, not what was served: control/shadow arms
            # and a one-off fast-model outage must not pin the chat to balanced.
            new_floor = next_floor(auto_floor, decided)

        def record(
            attempt_no: int, served_tier: RouteTier, model: str, **fields: object
        ) -> AttemptRecord:
            return AttemptRecord(
                attempt_no=attempt_no,
                trigger=trigger,
                arm=arm,
                policy_version=POLICY_VERSION,
                reasons=decision.reasons,
                decided_tier=decided,
                served_tier=served_tier,
                model=model,
                **fields,
            )

        def result(content: str, attempts: list[AttemptRecord]) -> GenerationResult:
            return GenerationResult(
                content=content,
                arm=arm,
                decided_tier=decided,
                served_tier=attempts[-1].served_tier,
                new_floor=new_floor,
                model=attempts[-1].model,
                attempts=tuple(attempts),
            )

        # A subclass/instance overriding generate_reply (tests, embedders) supplies the text.
        custom = 'generate_reply' in self.__dict__ or (
            type(self).generate_reply is not ChatService.generate_reply
        )
        if mode == 'demo' or custom:
            content = (
                await self.generate_reply(messages)
                if custom
                else _generate_demo_reply(messages, has_digest=has_digest)
            )
            attempt = record(
                1,
                served,
                f'{"custom" if custom else "demo"}-{served}',
                fallback_from=None,
                status='ok',
                error_code=None,
                latency_ms=0,
            )
            return result(content, [attempt])

        client = self._resolve_chad_client()
        # An escalation never resells the tier or model the user already paid for.
        chain = escalation if trigger == 'escalate' else model_chain(self._settings, served)
        if not chain:
            raise ChatServiceError(
                503,
                'chad_unavailable',
                'Более мощная модель сейчас недоступна. Попробуйте повторить запрос позже.',
            )
        total = self._settings.chad_timeout_seconds
        if timeout_seconds is not None:
            total = min(total, timeout_seconds)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + total
        attempts: list[AttemptRecord] = []
        for index, (attempt_tier, model) in enumerate(chain):
            if index == 0:
                timeout_s = _first_attempt_timeout(chain[0][0], total, len(chain))
            else:
                timeout_s = deadline - loop.time()
            fallback_from = chain[index - 1][1] if index else None
            started = loop.time()
            try:
                async with asyncio.timeout(timeout_s):
                    completion: ChadCompletion = await client.complete(
                        messages, model=model, timeout_seconds=timeout_s
                    )
            except (ChadClientError, TimeoutError) as raw_exc:
                exc = (
                    ChadTimeoutError('Chad API request timed out.')
                    if isinstance(raw_exc, TimeoutError)
                    else raw_exc
                )
                error = _to_service_error(exc)
                billed = exc.completion
                attempts.append(
                    record(
                        index + 1,
                        attempt_tier,
                        billed.model if billed else model,
                        fallback_from=fallback_from,
                        status='timeout' if isinstance(exc, ChadTimeoutError) else 'error',
                        error_code=error.code,
                        latency_ms=round((loop.time() - started) * 1000),
                        **_usage_fields(billed, model),
                    )
                )
                is_last = index == len(chain) - 1
                out_of_time = deadline - loop.time() < _MIN_FALLBACK_TIMEOUT_S
                retryable = isinstance(exc, _FALLBACK_ERRORS) and not isinstance(
                    exc, ChadBadRequestError
                )
                if is_last or not retryable or out_of_time:
                    error.attempts = tuple(attempts)
                    raise error from raw_exc
                continue
            attempts.append(
                record(
                    index + 1,
                    attempt_tier,
                    completion.model,
                    fallback_from=fallback_from,
                    status='ok',
                    error_code=None,
                    latency_ms=completion.latency_ms,
                    **_usage_fields(completion, model),
                )
            )
            return result(completion.content, attempts)
        raise AssertionError('model chain is never empty')  # pragma: no cover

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

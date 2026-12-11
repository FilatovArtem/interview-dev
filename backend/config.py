import math
import os
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Literal

from dotenv import load_dotenv

DEFAULT_CHAD_API_BASE_URL = 'https://ask.chadgpt.ru/api/v1'
DEFAULT_CHAD_TIMEOUT_SECONDS = '30'
CHAT_MODES = frozenset({'demo', 'chad'})
DEFAULT_CONTEXT_CHAR_BUDGET = 48_000
DEFAULT_CONTEXT_EPOCH_STEP = 4
DEFAULT_DIGEST_CHAR_BUDGET = 8_000
DEFAULT_DIGEST_ENTRY_MAX_CHARS = 600
ROUTER_MODES = frozenset({'off', 'shadow', 'on'})
DEFAULT_ROUTER_SALT = 'chad-router-v1'

# RUB per 1M tokens: (input, output, cached input).
MODEL_PRICES_RUB: dict[str, tuple[Decimal, Decimal, Decimal]] = {
    model: tuple(Decimal(price) for price in prices)
    for model, prices in {
        'claude-5.5-haiku': ('13.60', '68.00', '1.36'),
        'gpt-6-luna': ('13.60', '68.00', '1.36'),
        'gpt-6.2-sol': ('272.00', '1360.00', '13.60'),
        'claude-5.5-sonnet': ('272.00', '1360.00', '27.20'),
        'gemini-4-neon': ('408.00', '2040.00', '20.40'),
        'claude-5.5-opus': ('544.00', '2720.00', '27.20'),
    }.items()
}


def estimate_cost_rub(
    model: str,
    prompt_tokens: int | None,
    completion_tokens: int | None,
    cached_tokens: int | None,
    fallback_model: str | None = None,
) -> Decimal | None:
    """Estimated call cost; None (never zero) when usage or the model price is unknown.

    Providers may answer with a release-suffixed name, so the requested model is a fallback key.
    """
    prices = MODEL_PRICES_RUB.get(model)
    if prices is None and fallback_model:
        prices = MODEL_PRICES_RUB.get(fallback_model)
    if prices is None or prompt_tokens is None or completion_tokens is None:
        return None
    input_rub, output_rub, cached_rub = prices
    cached = min(cached_tokens or 0, prompt_tokens)
    total = (
        (prompt_tokens - cached) * input_rub + cached * cached_rub + completion_tokens * output_rub
    )
    return (total / 1_000_000).quantize(Decimal('0.000001'))


@dataclass(frozen=True)
class Settings:
    chat_mode: str
    chad_api_key: str
    chad_model: str
    chad_api_base_url: str
    chad_timeout_seconds: float
    context_char_budget: int = DEFAULT_CONTEXT_CHAR_BUDGET
    context_epoch_step: int = DEFAULT_CONTEXT_EPOCH_STEP
    digest_char_budget: int = DEFAULT_DIGEST_CHAR_BUDGET
    digest_entry_max_chars: int = DEFAULT_DIGEST_ENTRY_MAX_CHARS
    # Dataclass defaults keep a bare Settings(...) single-model; load_settings() enables routing.
    chad_fast_model: str = ''
    chad_fallback_model: str = ''
    chad_pro_model: str = ''
    router_mode: Literal['off', 'shadow', 'on'] = 'on'
    router_rollout_percent: int = 100
    router_salt: str = DEFAULT_ROUTER_SALT


def load_env_files() -> None:
    """Load local .env files once at process startup without overriding shell env."""
    backend_dir = Path(__file__).resolve().parent
    repo_root = backend_dir.parent
    for env_path in (backend_dir / '.env', repo_root / '.env'):
        if env_path.is_file():
            load_dotenv(env_path, override=False)


def _parse_timeout(raw_value: str) -> float:
    try:
        timeout = float(raw_value)
    except ValueError as exc:
        raise ValueError(
            'Некорректное значение CHAD_TIMEOUT_SECONDS: ожидается положительное число.'
        ) from exc

    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError(
            'Некорректное значение CHAD_TIMEOUT_SECONDS: таймаут должен быть больше нуля.'
        )

    return timeout


def _positive_int(name: str, default: int) -> int:
    raw_value = os.environ.get(name, '').strip()
    if not raw_value:
        return default
    try:
        value = int(raw_value)
    except ValueError as exc:
        raise ValueError(f'Некорректное значение {name}: ожидается целое число.') from exc
    if value <= 0:
        raise ValueError(f'Некорректное значение {name}: значение должно быть больше нуля.')
    return value


def _router_mode() -> str:
    mode = os.environ.get('ROUTER_MODE', 'on').strip().lower() or 'on'
    if mode not in ROUTER_MODES:
        raise ValueError('Некорректное значение ROUTER_MODE: допустимы off, shadow и on.')
    return mode


def _rollout_percent() -> int:
    raw_value = os.environ.get('ROUTER_ROLLOUT_PERCENT', '').strip() or '100'
    try:
        value = int(raw_value)
    except ValueError as exc:
        raise ValueError('Некорректное значение ROUTER_ROLLOUT_PERCENT: ожидается 0..100.') from exc
    if not 0 <= value <= 100:
        raise ValueError('Некорректное значение ROUTER_ROLLOUT_PERCENT: ожидается 0..100.')
    return value


def _env(name: str, default: str) -> str:
    return os.environ.get(name, default).strip()


def load_settings() -> Settings:
    """Build immutable settings from current process environment variables."""
    chat_mode = os.environ.get('CHAT_MODE', 'demo').strip().lower()
    chad_api_key = os.environ.get('CHAD_API_KEY', '').strip()
    chad_model = os.environ.get('CHAD_MODEL', '').strip()
    chad_api_base_url = (
        os.environ.get('CHAD_API_BASE_URL', DEFAULT_CHAD_API_BASE_URL).strip().rstrip('/')
        or DEFAULT_CHAD_API_BASE_URL
    )
    raw_timeout = os.environ.get('CHAD_TIMEOUT_SECONDS', DEFAULT_CHAD_TIMEOUT_SECONDS).strip()
    chad_timeout_seconds = _parse_timeout(raw_timeout or DEFAULT_CHAD_TIMEOUT_SECONDS)

    return Settings(
        chat_mode=chat_mode,
        chad_api_key=chad_api_key,
        chad_model=chad_model,
        chad_api_base_url=chad_api_base_url,
        chad_timeout_seconds=chad_timeout_seconds,
        context_char_budget=_positive_int('CONTEXT_CHAR_BUDGET', DEFAULT_CONTEXT_CHAR_BUDGET),
        context_epoch_step=_positive_int('CONTEXT_EPOCH_STEP', DEFAULT_CONTEXT_EPOCH_STEP),
        digest_char_budget=_positive_int('DIGEST_CHAR_BUDGET', DEFAULT_DIGEST_CHAR_BUDGET),
        digest_entry_max_chars=_positive_int(
            'DIGEST_ENTRY_MAX_CHARS', DEFAULT_DIGEST_ENTRY_MAX_CHARS
        ),
        chad_fast_model=_env('CHAD_FAST_MODEL', 'claude-5.5-haiku'),
        chad_fallback_model=_env('CHAD_FALLBACK_MODEL', 'claude-5.5-sonnet'),
        chad_pro_model=_env('CHAD_PRO_MODEL', 'claude-5.5-opus'),
        router_mode=_router_mode(),
        router_rollout_percent=_rollout_percent(),
        router_salt=_env('ROUTER_SALT', DEFAULT_ROUTER_SALT) or DEFAULT_ROUTER_SALT,
    )

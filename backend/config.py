import math
import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

DEFAULT_CHAD_API_BASE_URL = 'https://ask.chadgpt.ru/api/v1'
DEFAULT_CHAD_TIMEOUT_SECONDS = '30'
CHAT_MODES = frozenset({'demo', 'chad'})
DEFAULT_CONTEXT_CHAR_BUDGET = 48_000
DEFAULT_CONTEXT_EPOCH_STEP = 4
DEFAULT_DIGEST_CHAR_BUDGET = 8_000
DEFAULT_DIGEST_ENTRY_MAX_CHARS = 600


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
    )

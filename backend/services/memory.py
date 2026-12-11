"""Deterministic context assembly: Verbatim Tail + User-Turn Digest (ADR-0002, ADR-0003)."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from config import (
    DEFAULT_CONTEXT_CHAR_BUDGET,
    DEFAULT_CONTEXT_EPOCH_STEP,
    DEFAULT_DIGEST_CHAR_BUDGET,
    DEFAULT_DIGEST_ENTRY_MAX_CHARS,
    Settings,
)

MIN_MEMORY_LIMIT = 1
MAX_MEMORY_LIMIT = 100
MIN_CAP_CHARS = 24
TRUNCATION_MARKER = ' […] '
SKIP_LINE = '[…] (часть промежуточных сообщений пропущена)'

Message = dict[str, str]
Turn = tuple[Message, ...]

DIGEST_HEADER = (
    'Ранние сообщения и вводные пользователя из этого диалога в хронологическом порядке '
    '(ответы ассистента опущены). Более поздние уточнения заменяют ранние.'
)


class StoredTurn(Protocol):
    user_content: str
    assistant_content: str


def stored_turns(turns: Sequence[StoredTurn]) -> list[Turn]:
    return [
        (
            {'role': 'user', 'content': turn.user_content},
            {'role': 'assistant', 'content': turn.assistant_content},
        )
        for turn in turns
    ]


@dataclass(frozen=True)
class BuiltContext:
    messages: list[Message]
    verbatim_start_turn: int
    has_digest: bool


def apply_sliding_window(messages: list[Message], limit: int | None) -> list[Message]:
    """Legacy explicit `memory_limit`: return at most the last `limit` messages."""
    if limit is None:
        return messages
    if limit < MIN_MEMORY_LIMIT:
        raise ValueError(f'memory_limit must be >= {MIN_MEMORY_LIMIT}')
    return messages[-limit:]


def group_turns(history: Sequence[Message]) -> list[Turn]:
    """Group a flat history into turns: `user + assistant` pairs, otherwise single messages."""
    turns: list[Turn] = []
    index = 0
    while index < len(history):
        current = history[index]
        following = history[index + 1] if index + 1 < len(history) else None
        if current['role'] == 'user' and following and following['role'] == 'assistant':
            turns.append((current, following))
            index += 2
        else:
            turns.append((current,))
            index += 1
    return turns


def _truncate(text: str, max_chars: int) -> str:
    """Keep head and tail of `text`; the result never exceeds `max_chars`."""
    if len(text) <= max_chars:
        return text
    if max_chars <= len(TRUNCATION_MARKER):
        return text[:max_chars]
    keep = max_chars - len(TRUNCATION_MARKER)
    head = (keep + 1) // 2
    tail = text[len(text) - (keep - head) :]
    return f'{text[:head]}{TRUNCATION_MARKER}{tail}'


def build_user_turn_digest(turns: Sequence[Turn], *, char_budget: int, entry_max_chars: int) -> str:
    """Compactor seam: chronological user lines within `char_budget`, or '' if none fit.

    Water-filling: all entries share the largest common cap (MIN_CAP_CHARS..entry_max_chars)
    that fits, so short entries leave their unused share to long ones. If even MIN_CAP_CHARS
    overflows, only a contiguous tail of the newest entries is kept after SKIP_LINE: pinning
    turn 1 before a gap could revive a fact whose correction fell into that gap.
    """
    users = [
        # One line per turn: inner newlines must not fake extra '[Ход N]' entries.
        (number, ' '.join(message['content'].split()))
        for number, turn in enumerate(turns, start=1)
        for message in turn
        if message['role'] == 'user'
    ]
    available = char_budget - len(DIGEST_HEADER)
    if not users or available <= 0:
        return ''

    def render(cap: int) -> list[str]:
        return [f'[Ход {number}] {_truncate(content, cap)}' for number, content in users]

    def size(lines: list[str]) -> int:
        return sum(len(line) + 1 for line in lines)

    low, high = MIN_CAP_CHARS, max(MIN_CAP_CHARS, entry_max_chars)
    if size(render(high)) <= available:
        return '\n'.join([DIGEST_HEADER, *render(high)])
    if size(render(low)) <= available:
        while low < high:  # largest cap that still fits
            mid = (low + high + 1) // 2
            if size(render(mid)) <= available:
                low = mid
            else:
                high = mid - 1
        return '\n'.join([DIGEST_HEADER, *render(low)])

    used = len(SKIP_LINE) + 1
    newest: list[str] = []
    for line in reversed(render(MIN_CAP_CHARS)):
        if used + len(line) + 1 > available:
            break
        newest.append(line)
        used += len(line) + 1
    if not newest:
        return ''
    return '\n'.join([DIGEST_HEADER, SKIP_LINE, *reversed(newest)])


def _turn_size(turn: Turn) -> int:
    return sum(len(message['content']) for message in turn)


def compute_verbatim_start_turn(
    turns: Sequence[Turn], current_chars: int, char_budget: int, epoch_step: int
) -> int:
    """First turn of the Verbatim Tail: whole turns within the budget, epoch-aligned start."""
    if not turns:
        return 0
    start = len(turns)
    used = current_chars
    while start > 0 and used + _turn_size(turns[start - 1]) <= char_budget:
        start -= 1
        used += _turn_size(turns[start])
    if start == 0:
        return 0
    # Both bounds are monotone in len(turns), so the start never moves back. The epoch
    # bound gives clean jumps; the half bound keeps at least ceil(fit / 2) turns verbatim
    # when turns are so large that fewer than `epoch_step` fit.
    aligned = -(-start // epoch_step) * epoch_step
    return min(aligned, (len(turns) + start) // 2, len(turns) - 1)


def build_context(
    turns: Sequence[Turn],
    current: str,
    *,
    char_budget: int = DEFAULT_CONTEXT_CHAR_BUDGET,
    epoch_step: int = DEFAULT_CONTEXT_EPOCH_STEP,
    digest_char_budget: int = DEFAULT_DIGEST_CHAR_BUDGET,
    digest_entry_max_chars: int = DEFAULT_DIGEST_ENTRY_MAX_CHARS,
) -> BuiltContext:
    """Whole turns verbatim within the budget; the start moves in `epoch_step` jumps."""
    start = compute_verbatim_start_turn(turns, len(current), char_budget, epoch_step)
    messages = [message for turn in turns[start:] for message in turn]
    digest = ''
    if start > 0:
        digest = build_user_turn_digest(
            turns[:start],
            char_budget=digest_char_budget,
            entry_max_chars=digest_entry_max_chars,
        )
        if digest:
            messages.insert(0, {'role': 'user', 'content': digest})
    messages.append({'role': 'user', 'content': current})
    return BuiltContext(messages, verbatim_start_turn=start, has_digest=bool(digest))


def verbatim_start_from_settings(turns: Sequence[Turn], settings: Settings) -> int:
    """Predicted Verbatim Tail start for the next turn (Context Divider, ADR-0003)."""
    return compute_verbatim_start_turn(
        turns, 0, settings.context_char_budget, settings.context_epoch_step
    )


def build_context_from_settings(
    turns: Sequence[Turn], current: str, settings: Settings
) -> BuiltContext:
    return build_context(
        turns,
        current,
        char_budget=settings.context_char_budget,
        epoch_step=settings.context_epoch_step,
        digest_char_budget=settings.digest_char_budget,
        digest_entry_max_chars=settings.digest_entry_max_chars,
    )

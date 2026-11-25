MIN_MEMORY_LIMIT = 1
MAX_MEMORY_LIMIT = 100


def apply_sliding_window(
    messages: list[dict[str, str]],
    limit: int | None,
) -> list[dict[str, str]]:
    """Return at most the last `limit` messages from history (sliding window)."""
    if limit is None:
        return messages
    if limit < MIN_MEMORY_LIMIT:
        raise ValueError(f'memory_limit must be >= {MIN_MEMORY_LIMIT}')
    return messages[-limit:]

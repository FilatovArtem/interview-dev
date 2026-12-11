"""Metadata-only attempt telemetry for turns without a turn_attempts row."""

import json
import logging
from collections.abc import Iterable
from dataclasses import asdict
from typing import Any

telemetry_logger = logging.getLogger('telemetry.attempts')
# Under uvicorn root stays at WARNING, which would silently drop INFO lines.
telemetry_logger.setLevel(logging.INFO)
if not telemetry_logger.handlers and not logging.getLogger().handlers:
    telemetry_logger.addHandler(logging.StreamHandler())


def log_attempts(attempts: Iterable[Any]) -> None:
    for attempt in attempts:
        telemetry_logger.info(json.dumps(asdict(attempt), default=str, ensure_ascii=False))

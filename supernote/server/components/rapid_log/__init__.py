"""Bullet Journal Rapid Logging vertical component (`RapidLogComponent`).

Owns structured Rapid Logging parsing (`parse_rapid_log`), item-level structural
diffing (`diff_rapid_log`, `diff_rapid_log_text`), and durable diff persistence
(`RapidLogService`) across page transcript revisions.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from supernote.server.core import ServerCore

from .diff import (
    RapidLogChangeType,
    RapidLogDiff,
    diff_rapid_log,
    diff_rapid_log_text,
)
from .events import (
    RAPID_LOG_DIFFS_RECORDED_EVENT_TYPE,
    RapidLogDiffsRecordedEvent,
)
from .parser import (
    RapidLogItem,
    RapidLogKind,
    RapidLogTaskState,
    parse_rapid_log,
)
from .service import RAPID_LOG_SERVICE_KEY, RapidLogService

__all__ = [
    "RAPID_LOG_DIFFS_RECORDED_EVENT_TYPE",
    "RAPID_LOG_SERVICE_KEY",
    "RapidLogChangeType",
    "RapidLogComponent",
    "RapidLogDiff",
    "RapidLogDiffsRecordedEvent",
    "RapidLogItem",
    "RapidLogKind",
    "RapidLogService",
    "RapidLogTaskState",
    "diff_rapid_log",
    "diff_rapid_log_text",
    "parse_rapid_log",
]


class RapidLogComponent:
    """Vertical component for structured Bullet Journal Rapid Logging and timeline diffs."""

    domain = "rapid_log"
    dependencies: tuple[str, ...] = ("transcript",)
    platforms: tuple[str, ...] = ("processor",)

    async def async_setup(self, core: ServerCore, config: Mapping[str, Any]) -> None:
        """Instantiate `RapidLogService` and expose it via `RAPID_LOG_SERVICE_KEY`."""
        _ = config
        core.app[RAPID_LOG_SERVICE_KEY] = RapidLogService(
            session_manager=core.session_manager,
            event_bus=core.event_bus,
        )

    async def async_start(self, core: ServerCore) -> None:
        """No-op; `RapidLogService` subscribes inline to domain events in `async_setup`."""
        _ = core

    async def async_stop(self, core: ServerCore) -> None:
        """No-op; `RapidLogService` holds no background tasks."""
        _ = core

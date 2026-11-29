"""Bullet Journal Rapid Logging vertical component (`RapidLogComponent`).

Owns structured Rapid Logging parsing (`parse_rapid_log`) and item-level
structural diffing (`diff_rapid_log`, `diff_rapid_log_text`) across page
transcript revisions.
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
from .parser import (
    RapidLogItem,
    RapidLogKind,
    RapidLogTaskState,
    parse_rapid_log,
)

__all__ = [
    "RapidLogChangeType",
    "RapidLogComponent",
    "RapidLogDiff",
    "RapidLogItem",
    "RapidLogKind",
    "RapidLogTaskState",
    "diff_rapid_log",
    "diff_rapid_log_text",
    "parse_rapid_log",
]


class RapidLogComponent:
    """Vertical component for structured Bullet Journal Rapid Logging and timeline diffs."""

    domain = "rapid_log"
    dependencies: tuple[str, ...] = ()
    platforms: tuple[str, ...] = ()

    async def async_setup(self, core: ServerCore, config: Mapping[str, Any]) -> None:
        """Initialize the Rapid Logging component."""
        _ = (core, config)

    async def async_start(self, core: ServerCore) -> None:
        """Start background consumers for the Rapid Logging component."""
        _ = core

    async def async_stop(self, core: ServerCore) -> None:
        """Stop background consumers for the Rapid Logging component."""
        _ = core

"""Shared wire-format enums and event payload DTOs for Bullet Journal Rapid Logging."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from mashumaro.mixins.json import DataClassJSONMixin

__all__ = [
    "RapidLogChangeType",
    "RapidLogDiffPayloadDTO",
    "RapidLogKind",
    "RapidLogTaskState",
]


class RapidLogKind(StrEnum):
    """Bullet Journal Rapid Logging entry kind (per OCR legend)."""

    TASK = "TASK"
    EVENT = "EVENT"
    NOTE = "NOTE"


class RapidLogTaskState(StrEnum):
    """Lifecycle state of a Rapid Logging task bullet or checkbox."""

    INCOMPLETE = "INCOMPLETE"
    COMPLETED = "COMPLETED"
    MIGRATED_FORWARD = "MIGRATED_FORWARD"
    MIGRATED_SCHEDULED = "MIGRATED_SCHEDULED"
    CANCELLED = "CANCELLED"


class RapidLogChangeType(StrEnum):
    """Classification of a structural change between two Rapid Log snapshots."""

    ADDED = "ADDED"
    REMOVED = "REMOVED"
    STATE_CHANGED = "STATE_CHANGED"
    UPDATED = "UPDATED"


@dataclass(frozen=True, slots=True)
class RapidLogDiffPayloadDTO(DataClassJSONMixin):
    """Compact wire representation of one Rapid Log diff inside `rapid_log.diffs_recorded`."""

    change_type: RapidLogChangeType
    """Change classification (`ADDED`, `REMOVED`, `STATE_CHANGED`, `UPDATED`)."""

    kind: RapidLogKind
    """Entry kind (`TASK`, `EVENT`, `NOTE`)."""

    text: str
    """Current entry text, or prior entry text for `REMOVED` diffs."""

    previous_text: str | None = None
    """Prior entry text when wording changed, or `None`."""

    parent_text: str | None = None
    """Immediate parent entry text for nested child entries, or `None`."""

    before_state: RapidLogTaskState | None = None
    """Prior task state before this change, or `None`."""

    after_state: RapidLogTaskState | None = None
    """Updated task state after this change, or `None`."""

    before_starred: bool = False
    """Whether the entry was starred before this change."""

    after_starred: bool = False
    """Whether the entry is starred after this change."""

    before_cancelled: bool = False
    """Whether the entry was struck through before this change."""

    after_cancelled: bool = False
    """Whether the entry is struck through after this change."""

    line_number: int = 0
    """1-based line number in the source page transcript."""

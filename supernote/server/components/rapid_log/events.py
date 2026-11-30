"""Domain events emitted by the Rapid Logging component onto `LocalEventBus`."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import ClassVar

from mashumaro import field_options

from supernote.models.events import DomainEntityType
from supernote.models.rapid_log import RapidLogDiffPayloadDTO
from supernote.server.events import DomainEvent

__all__ = [
    "RAPID_LOG_DIFFS_RECORDED_EVENT_TYPE",
    "RapidLogDiffsRecordedEvent",
]

RAPID_LOG_DIFFS_RECORDED_EVENT_TYPE = "rapid_log.diffs_recorded"
"""Domain event type identifier emitted when Rapid Log diffs are persisted for a page."""


@dataclass(kw_only=True)
class RapidLogDiffsRecordedEvent(DomainEvent):
    """Triggered when structured Rapid Logging diffs are recorded for a notebook page."""

    EVENT_TYPE: ClassVar[str] = RAPID_LOG_DIFFS_RECORDED_EVENT_TYPE
    ENTITY_TYPE: ClassVar[str] = DomainEntityType.NOTE_PAGE
    DEFAULT_ACTOR: ClassVar[str] = "system:rapid_log"

    file_id: int = field(metadata=field_options(serialize=str))
    """VFS file ID of the source notebook (serialized as a string for JS safety)."""

    file_path: str = ""
    """Virtual file path of the source notebook (e.g. `NOTE/Note/Daily.note`)."""

    page_id: str
    """Stable device `<PAGEID>` of the source page."""

    page_index: int | None = None
    """0-based page index when recorded, or `None` for deleted pages."""

    diffs: list[RapidLogDiffPayloadDTO] = field(default_factory=list)
    """Ordered structured item-level diffs recorded for this page revision."""

    @property
    def entity_id(self) -> str:
        return f"{self.file_id}:{self.page_id}"

    @property
    def related_file_id(self) -> int | None:
        return self.file_id

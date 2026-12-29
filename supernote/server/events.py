"""In-process asynchronous event bus (`LocalEventBus`) and domain event dataclasses.

Decouples mutating domain services (`supernote.server.services.file.FileService`,
`supernote.server.components.summary.service.SummaryService`, `supernote.server.components.schedule.service.ScheduleService`,
`supernote.server.services.processor.ProcessorService`) from downstream subscribers:
- `supernote.server.components.processor.service.ProcessorService` listens for `NoteUpdatedEvent`, `VfsItemPurgedEvent`, and `SyncCompletedEvent`.
- `supernote.server.services.file.FileService` listens for `BlobCleanupEvent`.
- `supernote.server.components.conversion.service.ConversionService` listens for `SummaryUpdatedEvent` and `SummaryDeletedEvent` to remove stale cached summary handwriting renders.
- `supernote.server.components.webhooks.service.WebhookService` listens for `DomainEventRecorded`.
- `supernote.server.components.socketio` listens for VFS, summary, and schedule events to broadcast real-time Socket.IO messages to connected tablets and Web UI clients.

See `supernote.guides.architecture`.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, ClassVar

from mashumaro import field_options
from mashumaro.mixins.json import DataClassJSONMixin

from supernote.models.events import DomainEntityType, DomainEventType, DomainEventVO
from supernote.models.schedule import ScheduleTaskLinkDTO
from supernote.models.summary import SummaryItem, SummaryTagItem

logger = logging.getLogger(__name__)

_current_actor_var: ContextVar[str | None] = ContextVar(
    "supernote_current_event_actor", default=None
)
_current_provenance_var: ContextVar[dict[str, str] | None] = ContextVar(
    "supernote_current_event_provenance", default=None
)


@contextmanager
def bind_event_actor(actor: str | None) -> Generator[None]:
    """Bind the authenticated caller actor for domain events emitted in this async context."""
    token = _current_actor_var.set(actor)
    try:
        yield
    finally:
        _current_actor_var.reset(token)


MAX_PROVENANCE_CAUSE_SEQ_LENGTH = 64
MAX_PROVENANCE_REASON_LENGTH = 500


@contextmanager
def bind_event_provenance(
    *,
    cause_seq: str | None = None,
    reason: str | None = None,
) -> Generator[None]:
    """Attach optional causal provenance to domain events emitted in this async context.

    Automated clients and MCP tools often mutate server state in reaction to an
    earlier domain event (for example, creating a task after a notebook page is
    transcribed). Binding `cause_seq` and `reason` via this context manager
    merges them into `DomainEvent.to_payload()` for every event recorded in
    `f_user_event` inside the `with` block—keeping provenance out of domain
    service method signatures (mirroring `bind_event_actor`).

    Both fields are stripped of surrounding whitespace, omitted when empty, and
    truncated to `MAX_PROVENANCE_CAUSE_SEQ_LENGTH` (64) and
    `MAX_PROVENANCE_REASON_LENGTH` (500) characters respectively.

    Example::

        with bind_event_provenance(cause_seq="9001", reason="Extracted from page 2"):
            await schedule_service.create_task(user_id=user_id, title="Follow up")
    """
    provenance: dict[str, str] = {}
    if cause_seq is not None and (cleaned_seq := cause_seq.strip()):
        provenance["cause_seq"] = cleaned_seq[:MAX_PROVENANCE_CAUSE_SEQ_LENGTH]
    if reason is not None and (cleaned_reason := reason.strip()):
        provenance["reason"] = cleaned_reason[:MAX_PROVENANCE_REASON_LENGTH]
    token = _current_provenance_var.set(provenance or None)
    try:
        yield
    finally:
        _current_provenance_var.reset(token)


@dataclass
class Event:
    """Base class for all events."""


@dataclass
class DomainEvent(Event, DataClassJSONMixin):
    """Base class for domain events recorded in `f_user_event` and dumped directly to the wire."""

    EVENT_TYPE: ClassVar[str]
    ENTITY_TYPE: ClassVar[str]
    DEFAULT_ACTOR: ClassVar[str] = "user:web"

    user_id: int

    @property
    def entity_id(self) -> str:
        """Stable identifier of the affected entity."""
        raise NotImplementedError

    @property
    def related_file_id(self) -> int | None:
        """Associated VFS file ID when applicable."""
        return None

    @property
    def actor(self) -> str:
        """Originating actor identifier (e.g. 'user:web', 'device:<id>', 'api_key:<id>', 'oauth:<client_id>', 'system:processor')."""
        if self.DEFAULT_ACTOR != "user:web":
            return self.DEFAULT_ACTOR
        equipment_no = getattr(self, "equipment_no", None)
        eq = str(equipment_no).strip() if equipment_no is not None else ""
        if eq and eq.upper() != "WEB":
            return f"device:{eq}"[:64]
        return (_current_actor_var.get() or self.DEFAULT_ACTOR)[:64]

    def to_payload(self) -> dict[str, Any]:
        """Serialize event fields into the wire `payload` dict, omitting envelope metadata."""
        data = self.to_dict()
        data.pop("user_id", None)
        data.pop("equipment_no", None)
        if provenance := _current_provenance_var.get():
            data.update(provenance)
        return data


@dataclass
class NoteUpdatedEvent(Event):
    """Triggered when a .note file is created or updated."""

    file_id: int
    user_id: int
    file_path: str
    defer_processing: bool = False


@dataclass
class VfsItemPurgedEvent(Event):
    """Triggered when a VFS file or directory is permanently purged from the recycle bin."""

    item_id: int
    user_id: int
    name: str
    is_folder: bool = False
    md5: str | None = None
    parent_id: int | None = None
    """Directory the purged node lived in, when known.

    Subscribers use it to scope lookups (e.g. resolving a purged `.pdf.mark`
    sidecar to its same-directory paired PDF) instead of matching by name alone
    across every folder of the user.
    """


@dataclass
class NoteProcessingCompletedEvent(DomainEvent):
    """Triggered when the asynchronous processing pipeline for a .note file completes."""

    EVENT_TYPE: ClassVar[str] = DomainEventType.NOTE_PROCESSING_COMPLETED
    ENTITY_TYPE: ClassVar[str] = DomainEntityType.FILE
    DEFAULT_ACTOR: ClassVar[str] = "system:processor"

    file_id: int = field(metadata=field_options(serialize=str))
    file_path: str

    @property
    def entity_id(self) -> str:
        return str(self.file_id)

    @property
    def related_file_id(self) -> int | None:
        return self.file_id


@dataclass
class NoteProcessingFailedEvent(NoteProcessingCompletedEvent):
    """Triggered when a processing module fails for a .note file or page."""

    EVENT_TYPE: ClassVar[str] = DomainEventType.NOTE_PROCESSING_FAILED

    module_name: str = ""
    error: str = ""
    page_id: str | None = None


@dataclass
class NotePagesDeltaEvent(NoteProcessingCompletedEvent):
    """Triggered when structural page changes (add/modify/move/delete) are detected in a .note file."""

    EVENT_TYPE: ClassVar[str] = DomainEventType.NOTE_PAGES_DELTA

    added_pages: list[str] = field(default_factory=list)
    modified_pages: list[str] = field(default_factory=list)
    moved_pages: list[str] = field(default_factory=list)
    deleted_pages: list[str] = field(default_factory=list)
    deleted_page_texts: dict[str, str] = field(default_factory=dict)
    """Map of deleted `page_id` to its last extracted non-empty OCR transcript."""


@dataclass
class NotePageTranscribedEvent(NoteProcessingCompletedEvent):
    """Triggered when OCR finishes updating a single notebook page's text transcript."""

    EVENT_TYPE: ClassVar[str] = DomainEventType.NOTE_PAGE_TRANSCRIBED
    ENTITY_TYPE: ClassVar[str] = DomainEntityType.NOTE_PAGE

    page_id: str = ""
    page_index: int = 0
    text_content: str = ""
    previous_text: str | None = None
    """Prior non-empty OCR transcript for this page before this revision, or `None` on initial transcription."""

    @property
    def entity_id(self) -> str:
        return f"{self.file_id}:{self.page_id}"


@dataclass
class SyncCompletedEvent(Event):
    """Triggered when a device file synchronization session completes."""

    user_id: int
    equipment_no: str | None = None


@dataclass
class ScheduleUpdatedEvent(Event):
    """Triggered when a schedule task group or task is created, updated, or deleted."""

    user_id: int
    task_list_id: str | None = None
    task_id: str | None = None
    equipment_no: str | None = None


def _link_file_id(links: str | None) -> int | None:
    """Extract numeric `file_id` from a Base64-encoded `ScheduleTaskLinkDTO` when present."""
    if not links:
        return None
    try:
        dto = ScheduleTaskLinkDTO.from_b64(links)
    except Exception:
        return None
    if dto.file_id and dto.file_id.strip().isdigit():
        return int(dto.file_id.strip())
    return None


@dataclass
class ScheduleTaskCreatedEvent(DomainEvent):
    """Triggered when a schedule task is created."""

    EVENT_TYPE: ClassVar[str] = DomainEventType.SCHEDULE_TASK_CREATED
    ENTITY_TYPE: ClassVar[str] = DomainEntityType.SCHEDULE_TASK

    task_id: str
    task_list_id: str | None = None
    title: str = ""
    detail: str | None = None
    status: str = "needsAction"
    due_time: int | None = None
    links: str | None = None
    equipment_no: str | None = None

    @property
    def entity_id(self) -> str:
        return self.task_id

    @property
    def related_file_id(self) -> int | None:
        return _link_file_id(self.links)


@dataclass
class ScheduleTaskUpdatedEvent(ScheduleTaskCreatedEvent):
    """Triggered when semantic fields on a schedule task are updated."""

    EVENT_TYPE: ClassVar[str] = DomainEventType.SCHEDULE_TASK_UPDATED

    changed_fields: dict[str, list[Any]] = field(default_factory=dict)
    """Map of changed semantic field names to `[old_value, new_value]` pairs."""

    @property
    def related_file_id(self) -> int | None:
        """Return the current linked file ID, falling back to the prior link when unlinking."""
        if (linked_id := _link_file_id(self.links)) is not None:
            return linked_id
        if link_change := self.changed_fields.get("links"):
            old_links = link_change[0]
            if isinstance(old_links, str):
                return _link_file_id(old_links)
        return None


@dataclass
class ScheduleTaskDeletedEvent(DomainEvent):
    """Triggered when a schedule task is deleted."""

    EVENT_TYPE: ClassVar[str] = DomainEventType.SCHEDULE_TASK_DELETED
    ENTITY_TYPE: ClassVar[str] = DomainEntityType.SCHEDULE_TASK

    task_id: str
    task_list_id: str | None = None
    title: str = ""
    status: str = "needsAction"
    links: str | None = None
    equipment_no: str | None = None

    @property
    def entity_id(self) -> str:
        return self.task_id

    @property
    def related_file_id(self) -> int | None:
        return _link_file_id(self.links)


@dataclass
class SummaryTagUpsertedEvent(Event):
    """Triggered when a summary tag is created or updated."""

    user_id: int
    tag: SummaryTagItem
    is_new: bool
    equipment_no: str | None = None


@dataclass
class SummaryTagDeletedEvent(Event):
    """Triggered when a summary tag is deleted."""

    user_id: int
    tag_id: int
    equipment_no: str | None = None


@dataclass
class SummaryCreatedEvent(DomainEvent):
    """Triggered when a summary group or leaf summary item is created."""

    EVENT_TYPE: ClassVar[str] = DomainEventType.SUMMARY_CREATED
    ENTITY_TYPE: ClassVar[str] = DomainEntityType.SUMMARY

    summary: SummaryItem
    equipment_no: str | None = None

    @property
    def entity_id(self) -> str:
        return str(self.summary.id or self.summary.unique_identifier or "unknown")

    @property
    def related_file_id(self) -> int | None:
        return self.summary.file_id


@dataclass
class SummaryUpdatedEvent(SummaryCreatedEvent):
    """Triggered when a summary group or leaf summary item is updated."""

    EVENT_TYPE: ClassVar[str] = DomainEventType.SUMMARY_UPDATED


@dataclass
class SummaryDeletedEvent(DomainEvent):
    """Triggered when a summary group or leaf summary item is deleted."""

    EVENT_TYPE: ClassVar[str] = DomainEventType.SUMMARY_DELETED
    ENTITY_TYPE: ClassVar[str] = DomainEntityType.SUMMARY

    summary_id: int = field(metadata=field_options(serialize=str))
    is_summary_group: bool = False
    file_id: int | None = field(default=None, metadata=field_options(serialize=str))
    unique_identifier: str | None = None
    equipment_no: str | None = None

    @property
    def entity_id(self) -> str:
        return str(self.summary_id)

    @property
    def related_file_id(self) -> int | None:
        return self.file_id


@dataclass
class SummaryTranscribedEvent(DomainEvent):
    """Triggered when OCR finishes transcribing a handwritten Digest annotation."""

    EVENT_TYPE: ClassVar[str] = DomainEventType.SUMMARY_TRANSCRIBED
    ENTITY_TYPE: ClassVar[str] = DomainEntityType.SUMMARY
    DEFAULT_ACTOR: ClassVar[str] = "system:processor"

    summary_id: int = field(metadata=field_options(serialize=str))
    handwrite_md5: str
    text_content: str
    file_id: int | None = field(default=None, metadata=field_options(serialize=str))
    unique_identifier: str | None = None
    source_path: str | None = None
    model_id: str | None = None

    @property
    def entity_id(self) -> str:
        return str(self.summary_id)

    @property
    def related_file_id(self) -> int | None:
        return self.file_id


@dataclass
class VfsItemCreatedEvent(DomainEvent):
    """Triggered when a VFS file or directory is created, uploaded, or restored from recycle."""

    EVENT_TYPE: ClassVar[str] = DomainEventType.FILE_CREATED
    ENTITY_TYPE: ClassVar[str] = DomainEntityType.FILE

    item_id: int = field(metadata=field_options(serialize=str))
    parent_id: int = field(metadata=field_options(serialize=str))
    name: str
    is_folder: bool
    full_path: str
    size: int = 0
    md5: str | None = None
    equipment_no: str | None = None

    @property
    def entity_id(self) -> str:
        return str(self.item_id)

    @property
    def related_file_id(self) -> int | None:
        return None if self.is_folder else self.item_id


@dataclass
class VfsContentUpdatedEvent(DomainEvent):
    """Triggered when an existing VFS file is overwritten with new content."""

    EVENT_TYPE: ClassVar[str] = DomainEventType.FILE_CONTENT_UPDATED
    ENTITY_TYPE: ClassVar[str] = DomainEntityType.FILE

    item_id: int = field(metadata=field_options(serialize=str))
    parent_id: int = field(metadata=field_options(serialize=str))
    name: str
    full_path: str
    size: int = 0
    old_md5: str | None = None
    new_md5: str | None = None
    equipment_no: str | None = None

    @property
    def entity_id(self) -> str:
        return str(self.item_id)

    @property
    def related_file_id(self) -> int | None:
        return self.item_id


@dataclass
class VfsItemMovedEvent(DomainEvent):
    """Triggered when a VFS file or directory is renamed in-place or moved to a new directory."""

    EVENT_TYPE: ClassVar[str] = DomainEventType.FILE_MOVED
    ENTITY_TYPE: ClassVar[str] = DomainEntityType.FILE

    item_id: int = field(metadata=field_options(serialize=str))
    original_parent_id: int = field(metadata=field_options(serialize=str))
    new_parent_id: int = field(metadata=field_options(serialize=str))
    original_name: str
    new_name: str
    original_full_path: str
    new_full_path: str
    is_folder: bool
    size: int = 0
    md5: str | None = None
    equipment_no: str | None = None

    @property
    def entity_id(self) -> str:
        return str(self.item_id)

    @property
    def related_file_id(self) -> int | None:
        return None if self.is_folder else self.item_id


@dataclass
class VfsItemCopiedEvent(DomainEvent):
    """Triggered when a VFS file or directory is copied."""

    EVENT_TYPE: ClassVar[str] = DomainEventType.FILE_COPIED
    ENTITY_TYPE: ClassVar[str] = DomainEntityType.FILE

    source_id: int = field(metadata=field_options(serialize=str))
    new_id: int = field(metadata=field_options(serialize=str))
    source_parent_id: int = field(metadata=field_options(serialize=str))
    new_parent_id: int = field(metadata=field_options(serialize=str))
    original_name: str
    new_name: str
    original_full_path: str
    new_full_path: str
    is_folder: bool
    size: int = 0
    md5: str | None = None
    equipment_no: str | None = None

    @property
    def entity_id(self) -> str:
        return str(self.new_id)

    @property
    def related_file_id(self) -> int | None:
        return None if self.is_folder else self.new_id


@dataclass
class VfsItemDeletedEvent(DomainEvent):
    """Triggered when a VFS file or directory is soft-deleted into the recycle bin."""

    EVENT_TYPE: ClassVar[str] = DomainEventType.FILE_DELETED
    ENTITY_TYPE: ClassVar[str] = DomainEntityType.FILE

    item_id: int = field(metadata=field_options(serialize=str))
    parent_id: int = field(metadata=field_options(serialize=str))
    name: str
    full_path: str
    is_folder: bool
    size: int = 0
    md5: str | None = None
    equipment_no: str | None = None

    @property
    def entity_id(self) -> str:
        return str(self.item_id)

    @property
    def related_file_id(self) -> int | None:
        return None if self.is_folder else self.item_id


@dataclass
class BlobCleanupEvent(Event):
    """Requests asynchronous removal of candidate storage keys in USER_DATA_BUCKET if no file or summary rows reference them."""

    storage_keys: set[str]


@dataclass
class DomainEventRecorded(Event):
    """Published after a durable `UserEventDO` row is committed to `f_user_event`."""

    user_id: int
    seq: int
    timestamp_ms: int
    event_type: str
    actor: str
    entity_type: str
    entity_id: str
    related_file_id: int | None = None
    payload: dict[str, Any] = field(default_factory=dict)

    def to_vo(self) -> DomainEventVO:
        """Convert this recorded event into its wire `DomainEventVO` representation."""
        return DomainEventVO(
            seq=str(self.seq),
            timestamp=self.timestamp_ms,
            event_type=self.event_type,
            actor=self.actor,
            entity_type=self.entity_type,
            entity_id=self.entity_id,
            related_file_id=self.related_file_id,
            payload=self.payload,
        )


EventHandler = Callable[[Any], Awaitable[Any]]


class LocalEventBus:
    """A simple in-process event bus using asyncio."""

    def __init__(self) -> None:
        self._subscriptions: dict[
            object, tuple[type[Event], EventHandler, bool, bool]
        ] = {}
        self._background_tasks: set[asyncio.Task[None]] = set()

    def subscribe[E: Event](
        self,
        event_type: type[E],
        handler: Callable[[E], Awaitable[Any]],
        *,
        inline: bool = False,
        include_subclasses: bool = False,
    ) -> Callable[[], None]:
        """Subscribe a handler to an event type and return an idempotent unsubscribe callback.

        When `inline=True`, `publish()` awaits the handler directly in subscription
        order before returning. When `include_subclasses=True`, the handler also
        receives instances of any subclass of `event_type` (e.g. subscribing to
        `DomainEvent` captures all domain events including component-defined ones).
        """
        token = object()
        self._subscriptions[token] = (event_type, handler, inline, include_subclasses)
        logger.debug(
            f"Subscribed {handler} to {event_type.__name__} "
            f"(inline={inline}, include_subclasses={include_subclasses})"
        )

        def unsubscribe() -> None:
            self._subscriptions.pop(token, None)

        return unsubscribe

    async def publish(self, event: Event) -> None:
        """Publish an event to all matching subscribers in registration order."""
        event_type = type(event)
        matched = [
            (handler, inline)
            for sub_type, handler, inline, include_subclasses in self._subscriptions.values()
            if (
                isinstance(event, sub_type)
                if include_subclasses
                else event_type is sub_type
            )
        ]

        for handler, inline in matched:
            if inline:
                await self._safe_execute(handler, event)
            else:
                # We fire and forget using create_task to ensure background execution
                # and not block the caller (e.g., the API response).
                task = asyncio.create_task(self._safe_execute(handler, event))
                self._background_tasks.add(task)
                task.add_done_callback(self._background_tasks.discard)

    async def wait_idle(self) -> None:
        """Wait for all scheduled background event handler tasks to complete.

        Non-inline subscribers run as fire-and-forget tasks spawned by `publish()`.
        Looping until `_background_tasks` is empty also drains any follow-up events
        published by those handlers, allowing callers (e.g. graceful shutdown or
        tests) to synchronize deterministically without sleeping.
        """
        while pending := [t for t in self._background_tasks if not t.done()]:
            await asyncio.gather(*pending, return_exceptions=True)

    async def _safe_execute(self, handler: EventHandler, event: Event) -> None:
        """Execute handler and log exceptions."""
        try:
            await handler(event)
        except Exception:
            logger.exception(f"Error handling event {event} with handler {handler}")

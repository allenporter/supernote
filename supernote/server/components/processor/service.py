"""Asynchronous `.note` processing pipeline orchestrator and recovery loop.

`ProcessorService` subscribes to `NoteUpdatedEvent`, `SyncCompletedEvent`, and
`VfsItemPurgedEvent` on `supernote.server.events.LocalEventBus` and runs registered
`supernote.server.components.processor.ProcessorModule` stages in DAG order:
1. Global Pre-Stages: `PageHashingModule` -> `NoteMetadataModule`
2. Per-Page Stages (parallel): `PngConversionModule` -> `OcrModule` -> `EmbeddingModule`
3. Global Post-Stage: `SummaryModule`

Includes startup recovery (`recover_tasks`), missing/version-outdated task discovery
(`recover_missing_tasks`), a 5-minute stalled-task polling loop, and publish of
`NoteProcessingCompletedEvent`. See `supernote.guides.note_processing_design` and
`supernote.guides.mcp`.
"""

import asyncio
import logging
from collections.abc import AsyncGenerator, Collection, Coroutine, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from sqlalchemy import delete

from supernote.models.base import (
    BooleanEnum,
    ProcessingStatus,
    TaskEntityType,
    TaskType,
)
from supernote.models.extended import (
    SystemTaskVO,
)
from supernote.server.constants import (
    DEFAULT_PAGE_CONCURRENCY,
)
from supernote.server.db.models.note_processing import (
    NoteMetadataDO,
    NotePageContentDO,
    SystemTaskDO,
)
from supernote.server.db.session import DatabaseSessionManager
from supernote.server.events import (
    Event,
    LocalEventBus,
    NoteUpdatedEvent,
    SummaryCreatedEvent,
    SummaryDeletedEvent,
    SummaryUpdatedEvent,
    SyncCompletedEvent,
    VfsItemPurgedEvent,
)
from supernote.server.metrics import (
    PROCESSOR_MISSING_TASKS_RECOVERED_TOTAL,
    PROCESSOR_QUEUE_PAUSED,
    PROCESSOR_QUEUE_SIZE,
    PROCESSOR_STALLED_TASKS_RECOVERED_TOTAL,
    NoteProcessingMode,
    init_note_processing_metrics,
    init_processor_module_metrics,
    track_note_processing_run,
)
from supernote.server.services.file import FileService
from supernote.server.utils.image import (
    DEFAULT_IMAGE_EXCLUDE_PATTERNS,
    is_processable_filename,
)

from . import queries, runner
from .base import ProcessorModule, ProcessorWorkItem, TaskGraph, TaskScope
from .recovery import (
    filter_processable_file_items,
    find_incomplete_work_items,
    find_missing_file_work_items,
    find_missing_summary_work_items,
    find_stalled_work_items,
    should_process_file_path,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ProcessingFile:
    """Queued or in-flight file reference."""

    user_id: int
    """Owner user ID."""

    file_id: int
    """VFS file ID."""


class ProcessorService:
    """
    Manages the asynchronous processing pipeline for .note files.

    Responsibilities:
    1. Listens for NoteUpdatedEvents to enqueue processing tasks.
    2. Manages a background worker pool to process pages incrementally.
    3. Handles startup recovery of interrupted tasks.
    """

    def __init__(
        self,
        event_bus: LocalEventBus,
        session_manager: DatabaseSessionManager,
        file_service: FileService,
        coordination_service: Any = None,
        concurrency: int = 2,
        page_concurrency: int = DEFAULT_PAGE_CONCURRENCY,
        *,
        enable_pdf_processing: bool = False,
        enable_image_processing: bool = True,
        image_include_patterns: Sequence[str] = (),
        image_exclude_patterns: Sequence[str] = DEFAULT_IMAGE_EXCLUDE_PATTERNS,
    ) -> None:
        self.event_bus = event_bus
        self.session_manager = session_manager
        self.file_service = file_service
        self.coordination_service = coordination_service
        self.concurrency = concurrency
        self.page_concurrency = page_concurrency
        self.enable_pdf_processing = enable_pdf_processing
        self.enable_image_processing = enable_image_processing
        self.image_include_patterns = tuple(image_include_patterns)
        self.image_exclude_patterns = tuple(image_exclude_patterns)

        self.queue: asyncio.Queue[ProcessorWorkItem] = (
            asyncio.Queue()
        )  # Queue of (entity_type, user_id, entity_id)
        self.processing_entities: set[ProcessorWorkItem] = set()
        self._active_entities: set[ProcessorWorkItem] = set()
        self._rerun_entities: set[ProcessorWorkItem] = set()
        self._entity_locks: dict[ProcessorWorkItem, asyncio.Lock] = {}
        self._entity_lock_refcounts: dict[ProcessorWorkItem, int] = {}
        self.workers: list[asyncio.Task] = []
        self.polling_task: asyncio.Task | None = None
        self._recovery_tasks: set[asyncio.Task[Any]] = set()
        self._active_recovery_scans: dict[int, set[ProcessorWorkItem]] = {}
        self._shutdown_event = asyncio.Event()
        self._processing_enabled = asyncio.Event()
        init_note_processing_metrics()
        self._set_processing_enabled(True)
        self._update_queue_metrics()

        # Task DAG registry
        self.task_graph: TaskGraph = TaskGraph.empty()

    @property
    def processing_files(self) -> set[ProcessingFile]:
        """Currently queued or in-flight files."""
        return {
            ProcessingFile(user_id=item.user_id, file_id=item.entity_id)
            for item in self.processing_entities
            if item.entity_type == TaskEntityType.FILE
        }

    @property
    def page_modules(self) -> list[ProcessorModule]:
        """Page-scoped modules in deterministic topological order."""
        return [
            m
            for m in self.task_graph.for_entity_type(TaskEntityType.FILE).modules
            if m.scope == TaskScope.PAGE
        ]

    @property
    def global_post_modules(self) -> list[ProcessorModule]:
        """File-scoped modules that depend transitively on at least one page module."""
        file_graph = self.task_graph.for_entity_type(TaskEntityType.FILE)
        return [
            m
            for m in file_graph.modules
            if m.scope == TaskScope.FILE and file_graph.has_page_ancestor(m.task_type)
        ]

    def _set_processing_enabled(self, enabled: bool) -> None:
        if enabled:
            self._processing_enabled.set()
            PROCESSOR_QUEUE_PAUSED.set(0)
        else:
            self._processing_enabled.clear()
            PROCESSOR_QUEUE_PAUSED.set(1)

    def _update_queue_metrics(self) -> None:
        PROCESSOR_QUEUE_SIZE.set(self.queue.qsize())

    async def enqueue_entity(
        self, entity_type: TaskEntityType, user_id: int, entity_id: int
    ) -> None:
        """Deduplicate and enqueue a `ProcessorWorkItem` for background processing."""
        item = ProcessorWorkItem(
            entity_type=entity_type, user_id=user_id, entity_id=entity_id
        )
        if item in self.processing_entities:
            if item in self._active_entities:
                self._rerun_entities.add(item)
            return
        self.processing_entities.add(item)
        await self.queue.put(item)
        self._update_queue_metrics()

    @asynccontextmanager
    async def _entity_lock(
        self, entity_type: TaskEntityType, user_id: int, entity_id: int
    ) -> AsyncGenerator[None]:
        """Serialize processing and deletion per entity without leaking idle locks."""
        lock_key = ProcessorWorkItem(
            entity_type=entity_type, user_id=user_id, entity_id=entity_id
        )
        lock = self._entity_locks.setdefault(lock_key, asyncio.Lock())
        self._entity_lock_refcounts[lock_key] = (
            self._entity_lock_refcounts.get(lock_key, 0) + 1
        )
        try:
            async with lock:
                yield
        finally:
            remaining = self._entity_lock_refcounts[lock_key] - 1
            if remaining <= 0:
                self._entity_lock_refcounts.pop(lock_key, None)
                self._entity_locks.pop(lock_key, None)
            else:
                self._entity_lock_refcounts[lock_key] = remaining

    def set_modules(self, modules: Sequence[ProcessorModule]) -> None:
        """Validate and install the processor task dependency graph."""
        self.task_graph = TaskGraph.build(modules)
        init_processor_module_metrics(
            m.name
            for m in self.task_graph.modules
            if self.task_graph.is_effectively_enabled(m.task_type)
        )
        logger.info("Registered %d processor modules.", len(self.task_graph))

    def _spawn_recovery_task(self, coro: Coroutine[Any, Any, None]) -> None:
        """Track a background recovery task so `stop()` cancels and awaits it."""
        task = asyncio.create_task(coro)
        self._recovery_tasks.add(task)
        task.add_done_callback(self._recovery_tasks.discard)

    async def start(self) -> None:
        """Start the processor service workers and subscriptions."""
        logger.info("Starting ProcessorService...")

        # Load paused state from coordination service if available
        if self.coordination_service:
            try:
                paused_val = await self.coordination_service.get_value("queue_paused")
                if paused_val == "true":
                    self._set_processing_enabled(False)
                    logger.info(
                        "ProcessorService queue processing starts in PAUSED state."
                    )
                else:
                    self._set_processing_enabled(True)
            except Exception as e:
                logger.error(f"Failed to load queue paused state: {e}")
                self._set_processing_enabled(True)
        else:
            self._set_processing_enabled(True)

        # subscribe to events
        self.event_bus.subscribe(NoteUpdatedEvent, self.handle_note_updated)
        self.event_bus.subscribe(VfsItemPurgedEvent, self.handle_vfs_item_purged)
        self.event_bus.subscribe(SyncCompletedEvent, self.handle_sync_completed)
        self.event_bus.subscribe(SummaryCreatedEvent, self.handle_summary_changed)
        self.event_bus.subscribe(SummaryUpdatedEvent, self.handle_summary_changed)
        self.event_bus.subscribe(SummaryDeletedEvent, self.handle_summary_deleted)

        # Start workers
        for i in range(self.concurrency):
            worker = asyncio.create_task(self.worker_loop(i))
            self.workers.append(worker)

        # Recover pending tasks
        self._spawn_recovery_task(self.recover_tasks())
        # Discover missing tasks
        self._spawn_recovery_task(self.recover_missing_tasks())

        # Start Polling Loop
        self.polling_task = asyncio.create_task(self.poll_loop())

    async def pause(self) -> None:
        """Pause processing of tasks."""
        self._set_processing_enabled(False)
        if self.coordination_service:
            try:
                await self.coordination_service.set_value("queue_paused", "true")
            except Exception as e:
                logger.error(f"Failed to persist queue paused state: {e}")
        logger.info("ProcessorService queue processing paused.")

    async def resume(self) -> None:
        """Resume processing of tasks."""
        if self.coordination_service:
            try:
                await self.coordination_service.set_value("queue_paused", "false")
            except Exception as e:
                logger.error(f"Failed to persist queue resumed state: {e}")
        self._set_processing_enabled(True)
        logger.info("ProcessorService queue processing resumed.")

        # Trigger immediate recovery scan on resume to pick up any pending work immediately
        self._spawn_recovery_task(self.recover_tasks())
        self._spawn_recovery_task(self.recover_missing_tasks())

    def is_processing_enabled(self) -> bool:
        """Check if queue processing is enabled."""
        return self._processing_enabled.is_set()

    async def stop(self) -> None:
        """Stop the processor service."""
        logger.info("Stopping ProcessorService...")
        self._shutdown_event.set()

        tasks: list[asyncio.Task[Any]] = [*self.workers, *self._recovery_tasks]
        if self.polling_task is not None:
            tasks.append(self.polling_task)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _should_process_file_path(self, file_path: str) -> bool:
        """Return True when `file_path` is a `.note` file or an allowed standalone image/PDF."""
        return should_process_file_path(
            file_path,
            enable_pdf_processing=self.enable_pdf_processing,
            enable_image_processing=self.enable_image_processing,
            image_include_patterns=self.image_include_patterns,
            image_exclude_patterns=self.image_exclude_patterns,
        )

    async def handle_note_updated(self, event: Event) -> None:
        """Enqueue file for processing."""
        if not isinstance(event, NoteUpdatedEvent):
            return
        file_id = event.file_id
        file_path = event.file_path
        lowered_path = file_path.lower()
        if lowered_path.endswith(".pdf.mark"):
            paired_pdf_id = await self.file_service.get_paired_pdf_id_for_mark(
                mark_file_id=event.file_id,
                user_id=event.user_id,
            )
            if paired_pdf_id is None:
                logger.debug(
                    f"Skipping unpaired PDF mark file {event.file_id} ({file_path})"
                )
                return
            file_id = paired_pdf_id
            file_path = await self.file_service.get_full_path_by_node(
                event.user_id, file_id
            )
        elif lowered_path.endswith(".pdf"):
            pair = await self.file_service.get_pdf_mark_pair(
                event.file_id, event.user_id
            )
            if pair is None:
                logger.debug(
                    f"Skipping unpaired PDF file {event.file_id} ({file_path})"
                )
                return
        if not file_path:
            file_path = await self.file_service.get_full_path_by_node(
                event.user_id, file_id
            )
        if not file_path or not self._should_process_file_path(file_path):
            logger.debug(
                f"Skipping missing, excluded, or disabled file {file_id} ({file_path})"
            )
            return
        if event.defer_processing:
            logger.debug(
                f"Deferring processing for note {event.file_id} ({file_path}) until sync completes"
            )
            async with self.session_manager.session() as session:
                await session.execute(
                    delete(SystemTaskDO).where(
                        SystemTaskDO.user_id == event.user_id,
                        SystemTaskDO.entity_type == TaskEntityType.FILE.value,
                        SystemTaskDO.entity_id == file_id,
                        SystemTaskDO.task_type == TaskType.PAGE_HASHING,
                    )
                )
                await session.commit()
            return
        logger.info(f"Received update for file: {file_id} ({file_path})")
        await self.enqueue_entity(TaskEntityType.FILE, event.user_id, file_id)

    async def handle_sync_completed(self, event: Event) -> None:
        """Discover and enqueue unprocessed or updated .note files after sync completes."""
        if not isinstance(event, SyncCompletedEvent):
            return
        await self.recover_missing_tasks(user_id=event.user_id)

    async def handle_vfs_item_purged(self, event: Event) -> None:
        """Clean up artifacts when a processed file is permanently purged."""
        if not isinstance(event, VfsItemPurgedEvent):
            return
        file_id = event.item_id
        name_is_mark = event.name.lower().endswith(".pdf.mark")
        name_is_pdf = event.name.lower().endswith(".pdf")
        if name_is_mark:
            # The sidecar row is already gone; redirect cleanup to the paired PDF,
            # since all derived processing artifacts are keyed by the PDF's id.
            # Scoped to the purged sidecar's own directory and skipped when the
            # lookup is ambiguous, so a same-named PDF in another folder is never
            # touched.
            paired_pdf_id = await self.file_service.find_paired_pdf_id_by_name(
                user_id=event.user_id,
                mark_name=event.name,
                directory_id=event.parent_id,
            )
            if paired_pdf_id is None:
                return
            file_id = paired_pdf_id
        elif name_is_pdf:
            # A surviving same-directory sidecar does not keep the purged PDF's
            # artifacts alive: every derived row and page PNG is keyed by this
            # file id, the UserFileDO row was hard-deleted before this event was
            # published, and re-syncing mints a fresh id. Clean up regardless —
            # the leftover sidecar is inert, since enqueue skips unpaired marks.
            async with self.session_manager.session() as session:
                metadata = await session.get(NoteMetadataDO, (event.user_id, file_id))
            if metadata is None or metadata.file_type != "pdf":
                return
        if event.is_folder or not is_processable_filename(event.name):
            return
        logger.info(f"Received delete for note: {file_id}")

        async with self._entity_lock(TaskEntityType.FILE, event.user_id, file_id):
            for module in reversed(
                self.task_graph.for_entity_type(TaskEntityType.FILE).modules
            ):
                await module.cleanup_file(file_id, event.user_id, self.session_manager)

            async with self.session_manager.session() as session:
                await session.execute(
                    delete(NotePageContentDO).where(
                        NotePageContentDO.file_id == file_id
                    )
                )
                await session.execute(
                    delete(SystemTaskDO).where(
                        SystemTaskDO.user_id == event.user_id,
                        SystemTaskDO.entity_type == TaskEntityType.FILE.value,
                        SystemTaskDO.entity_id == file_id,
                    )
                )
                await session.commit()

        logger.info(f"Cleanup complete for deleted note: {file_id}")

    async def handle_summary_changed(self, event: Event) -> None:
        """Enqueue handwritten Digest summaries for background processing."""
        if not isinstance(event, (SummaryCreatedEvent, SummaryUpdatedEvent)):
            return
        summary = event.summary
        if summary.id is None or summary.is_summary_group == BooleanEnum.YES:
            return
        summary_id = int(summary.id)
        if summary.handwrite_inner_name and summary.handwrite_md5:
            summary_graph = self.task_graph.for_entity_type(TaskEntityType.SUMMARY)
            if any(
                self.task_graph.is_effectively_enabled(m.task_type)
                for m in summary_graph.modules
            ):
                await self.enqueue_entity(
                    TaskEntityType.SUMMARY, event.user_id, summary_id
                )
            return

        async with self._entity_lock(TaskEntityType.SUMMARY, event.user_id, summary_id):
            async with self.session_manager.session() as session:
                await session.execute(
                    delete(SystemTaskDO).where(
                        SystemTaskDO.user_id == event.user_id,
                        SystemTaskDO.entity_type == TaskEntityType.SUMMARY.value,
                        SystemTaskDO.entity_id == summary_id,
                    )
                )
                await session.commit()

    async def handle_summary_deleted(self, event: Event) -> None:
        """Clean up system task checkpoints when a leaf summary is deleted."""
        if not isinstance(event, SummaryDeletedEvent) or event.is_summary_group:
            return
        async with self._entity_lock(
            TaskEntityType.SUMMARY, event.user_id, event.summary_id
        ):
            async with self.session_manager.session() as session:
                await session.execute(
                    delete(SystemTaskDO).where(
                        SystemTaskDO.user_id == event.user_id,
                        SystemTaskDO.entity_type == TaskEntityType.SUMMARY.value,
                        SystemTaskDO.entity_id == event.summary_id,
                    )
                )
                await session.commit()

    def _skip_for_recovery(self, item: ProcessorWorkItem) -> bool:
        """Return True when a recovery/stall-retry scan must not re-enqueue `item`.

        Recovery scans observe `SystemTaskDO` checkpoints, and an entity being
        processed right now has a non-COMPLETED checkpoint row. If the scan's
        enqueue lands after the worker finished that pass (and discarded it from
        `processing_entities`), dedup misses and the work runs a second time —
        real modules skip it via their COMPLETED check in `run_if_needed`, but
        recovery must not schedule redundant passes at all. Skipping items that
        are queued or actively running also keeps a stale scan from turning into
        a guaranteed duplicate when it records a rerun mid-pass.
        """
        return item in self.processing_entities or item in self._active_entities

    async def _scan_untracked(
        self, coro: Coroutine[Any, Any, list[ProcessorWorkItem]]
    ) -> list[ProcessorWorkItem]:
        """Run a recovery query, drop PDF items that no longer qualify for
        background processing, and drop items active or finished while it ran."""
        completed: set[ProcessorWorkItem] = set()
        scan_id = id(completed)
        self._active_recovery_scans[scan_id] = completed
        try:
            items = await coro
        finally:
            self._active_recovery_scans.pop(scan_id, None)
        # Stale `SystemTaskDO` rows for PDFs (left by earlier runs or on-demand
        # preview renders) would otherwise be re-enqueued into a DAG whose page
        # hashing cannot parse them, failing forever. With
        # `enable_pdf_processing` off every PDF is dropped; when it is on, only
        # paired PDFs whose sidecar still exists are kept — matching the gate
        # applied at enqueue time (`handle_note_updated` /
        # `find_missing_file_work_items`).
        items = await filter_processable_file_items(
            self.session_manager,
            items,
            enable_pdf_processing=self.enable_pdf_processing,
        )
        return [
            item
            for item in items
            if item not in completed and item not in self.processing_entities
        ]

    async def recover_tasks(self) -> None:
        """Check DB for incomplete tasks on startup."""
        logger.info("Recovering pending processing tasks...")
        items = await self._scan_untracked(
            find_incomplete_work_items(self.session_manager)
        )
        for item in items:
            if self._skip_for_recovery(item):
                continue
            logger.info(
                f"Recovering incomplete pipeline for user {item.user_id} {item.entity_type.value} {item.entity_id}"
            )
            await self.enqueue_entity(item.entity_type, item.user_id, item.entity_id)

    async def poll_loop(self) -> None:
        """Background loop to poll for stalled tasks."""
        logger.info("Starting background task polling loop...")
        while not self._shutdown_event.is_set():
            try:
                # Wait for 5 minutes (adjustable)
                # We wait first to avoid thundering herd on startup (recover_tasks handles that)
                await asyncio.sleep(300)
                if self.is_processing_enabled():
                    await self.recover_stalled_tasks()
                    await self.recover_missing_tasks()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Error in polling loop: {e}", exc_info=True)

    async def recover_stalled_tasks(self) -> None:
        """Find tasks that haven't been updated recently and retry them."""
        logger.info("Checking for stalled tasks...")
        items = await self._scan_untracked(
            find_stalled_work_items(self.session_manager)
        )
        if not items:
            return

        logger.info(f"Found {len(items)} stalled entities. Enqueuing...")
        PROCESSOR_STALLED_TASKS_RECOVERED_TOTAL.inc(len(items))
        for item in items:
            if self._skip_for_recovery(item):
                continue
            logger.info(
                f"Enqueuing stalled user {item.user_id} {item.entity_type.value} {item.entity_id} for retry."
            )
            await self.enqueue_entity(item.entity_type, item.user_id, item.entity_id)

    async def recover_missing_tasks(self, user_id: int | None = None) -> None:
        """Find .note files that have missing or outdated tasks and enqueue them."""
        logger.info("Checking for files with missing tasks...")
        missing_files = await self._scan_untracked(
            find_missing_file_work_items(
                self.session_manager,
                self.file_service,
                self.task_graph,
                enable_pdf_processing=self.enable_pdf_processing,
                enable_image_processing=self.enable_image_processing,
                image_include_patterns=self.image_include_patterns,
                image_exclude_patterns=self.image_exclude_patterns,
                user_id=user_id,
            )
        )
        if missing_files:
            logger.info(
                f"Found {len(missing_files)} files with missing tasks. Enqueuing..."
            )
            PROCESSOR_MISSING_TASKS_RECOVERED_TOTAL.inc(len(missing_files))
            for item in missing_files:
                if self._skip_for_recovery(item):
                    continue
                logger.info(
                    f"Enqueuing user {item.user_id} file {item.entity_id} for initial processing."
                )
                await self.enqueue_entity(
                    item.entity_type, item.user_id, item.entity_id
                )

        missing_summaries = await self._scan_untracked(
            find_missing_summary_work_items(
                self.session_manager,
                self.task_graph,
                user_id=user_id,
            )
        )
        if missing_summaries:
            logger.info(
                "Found %d handwritten summaries with missing tasks. Enqueuing...",
                len(missing_summaries),
            )
            PROCESSOR_MISSING_TASKS_RECOVERED_TOTAL.inc(len(missing_summaries))
            for item in missing_summaries:
                if self._skip_for_recovery(item):
                    continue
                await self.enqueue_entity(
                    item.entity_type, item.user_id, item.entity_id
                )

    async def worker_loop(self, worker_id: int) -> None:
        """Background worker to process items from the queue."""
        logger.debug(f"Worker {worker_id} started.")
        while not self._shutdown_event.is_set():
            try:
                # Wait until processing is enabled
                await self._processing_enabled.wait()

                item = await self.queue.get()
                self._update_queue_metrics()

                # Re-check processing enabled status in case it was paused while we were waiting on get()
                if not self.is_processing_enabled():
                    await self.queue.put(item)
                    self.queue.task_done()
                    self._update_queue_metrics()
                    await asyncio.sleep(0.5)
                    continue
                self._active_entities.add(item)
                try:
                    await self.process_entity(
                        item.entity_type, item.entity_id, user_id=item.user_id
                    )
                except Exception as e:
                    logger.error(
                        f"Error processing user {item.user_id} {item.entity_type.value} {item.entity_id}: {e}",
                        exc_info=True,
                    )
                finally:
                    for completed in self._active_recovery_scans.values():
                        completed.add(item)
                    self._active_entities.discard(item)
                    if item in self._rerun_entities:
                        self._rerun_entities.discard(item)
                        self.queue.put_nowait(item)
                    else:
                        self.processing_entities.discard(item)
                    self.queue.task_done()
                    self._update_queue_metrics()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Worker {worker_id} encountered error: {e}")

    async def process_entity(
        self,
        entity_type: TaskEntityType,
        entity_id: int,
        *,
        user_id: int,
        task_types: Collection[str] | None = None,
    ) -> bool:
        """Orchestrate the registered task DAG for a file or non-file entity."""
        if entity_type == TaskEntityType.FILE:
            return await self.process_file(
                entity_id, user_id=user_id, task_types=task_types
            )
        async with self._entity_lock(entity_type, user_id, entity_id):
            return await runner.run_entity_dag(
                entity_type,
                entity_id,
                user_id=user_id,
                task_graph=self.task_graph,
                session_manager=self.session_manager,
                task_types=task_types,
            )

    async def process_file(
        self,
        file_id: int,
        *,
        user_id: int,
        task_types: Collection[str] | None = None,
        page_indices: set[int] | None = None,
    ) -> bool:
        """Orchestrate the processing pipeline (or a subset of task_types/page_indices) for a single file."""
        mode = (
            NoteProcessingMode.FULL
            if task_types is None and page_indices is None
            else NoteProcessingMode.ON_DEMAND
        )
        async with self._entity_lock(TaskEntityType.FILE, user_id, file_id):
            with track_note_processing_run(mode=mode) as run:
                ok = await runner.run_file_dag(
                    file_id,
                    user_id=user_id,
                    task_graph=self.task_graph,
                    session_manager=self.session_manager,
                    file_service=self.file_service,
                    event_bus=self.event_bus,
                    page_concurrency=self.page_concurrency,
                    task_types=task_types,
                    page_indices=page_indices,
                )
                run.set_succeeded(ok)
                return ok

    def _in_flight_file_ids(self, user_id: int) -> set[int]:
        """Return file IDs currently queued or in-flight for `user_id`."""
        return {
            item.entity_id
            for item in self.processing_entities
            if item.entity_type == TaskEntityType.FILE and item.user_id == user_id
        }

    def resolve_task_type(self, name: str) -> str:
        """Resolve a built-in friendly/raw `TaskType` or registered `TaskGraph` stage name."""
        return queries.resolve_task_type(self.task_graph, name)

    async def reprocess_tasks(
        self,
        task_type: str,
        file_id: int | None = None,
        *,
        cascade: bool = False,
    ) -> list[int]:
        """Clear matching `SystemTaskDO` checkpoints and re-enqueue active target files."""
        targets = await queries.clear_reprocess_targets(
            self.session_manager,
            self.file_service,
            self.task_graph,
            task_type,
            file_id=file_id,
            cascade=cascade,
            enable_pdf_processing=self.enable_pdf_processing,
            enable_image_processing=self.enable_image_processing,
            image_include_patterns=self.image_include_patterns,
            image_exclude_patterns=self.image_exclude_patterns,
        )
        for fid, uid, fpath in targets:
            await self.event_bus.publish(
                NoteUpdatedEvent(file_id=fid, user_id=uid, file_path=fpath)
            )
        return [fid for fid, _, _ in targets]

    async def list_system_tasks(
        self,
        user_id: int | None = None,
        limit: int = 100,
        status: str | None = None,
        file_id: int | None = None,
        task_type: str | None = None,
        *,
        entity_type: TaskEntityType | None = None,
    ) -> list[SystemTaskDO]:
        """List recent system tasks with optional filtering, prioritizing failed and active tasks."""
        return await queries.list_system_tasks(
            self.session_manager,
            user_id=user_id,
            limit=limit,
            status=status,
            file_id=file_id,
            task_type=task_type,
            entity_type=entity_type,
        )

    async def list_user_system_task_vos(
        self,
        user_id: int,
        limit: int = 100,
    ) -> tuple[list[SystemTaskVO], list[int]]:
        """Return enriched SystemTaskVOs (with file_name and page_index) and in-flight file IDs for user_id."""
        return await queries.list_user_system_task_vos(
            self.session_manager,
            user_id,
            in_flight_file_ids=self._in_flight_file_ids(user_id),
            limit=limit,
        )

    async def retry_failed_tasks(
        self,
        user_id: int,
        file_id: int | None = None,
    ) -> list[int]:
        """Clear FAILED SystemTaskDO checkpoints for user_id (or a specific file_id) and re-enqueue."""
        target_file_ids, non_file_items = await queries.clear_failed_tasks(
            self.session_manager,
            user_id,
            file_id=file_id,
        )
        for fid in target_file_ids:
            await self.event_bus.publish(
                NoteUpdatedEvent(file_id=fid, user_id=user_id, file_path="")
            )
        for item in non_file_items:
            if self._skip_for_recovery(item):
                continue
            await self.enqueue_entity(item.entity_type, item.user_id, item.entity_id)
        return target_file_ids

    async def get_file_processing_statuses(
        self,
        user_id: int,
        file_ids: list[int],
    ) -> dict[int, ProcessingStatus]:
        """Return aggregated processing status for each requested file owned by user_id."""
        return await queries.get_file_processing_statuses(
            self.session_manager,
            user_id,
            file_ids,
            in_flight_file_ids=self._in_flight_file_ids(user_id),
        )

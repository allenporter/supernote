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
from collections.abc import AsyncGenerator, Collection, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from sqlalchemy import delete, select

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
from supernote.server.db.models.file import UserFileDO
from supernote.server.db.models.note_processing import (
    NotePageContentDO,
    SystemTaskDO,
)
from supernote.server.db.session import DatabaseSessionManager
from supernote.server.events import (
    Event,
    LocalEventBus,
    NoteProcessingCompletedEvent,
    NoteProcessingFailedEvent,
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

from .base import ProcessorModule, ProcessorWorkItem, TaskGraph, TaskScope
from .queries import (
    clear_failed_tasks,
    clear_reprocess_targets,
)
from .queries import (
    get_file_processing_statuses as query_file_processing_statuses,
)
from .queries import (
    list_system_tasks as query_system_tasks,
)
from .queries import (
    list_user_system_task_vos as query_user_system_task_vos,
)
from .queries import (
    resolve_task_type as resolve_graph_task_type,
)
from .recovery import (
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
        self.enable_image_processing = enable_image_processing
        self.image_include_patterns = tuple(image_include_patterns)
        self.image_exclude_patterns = tuple(image_exclude_patterns)

        self.queue: asyncio.Queue[ProcessorWorkItem] = (
            asyncio.Queue()
        )  # Queue of (entity_type, user_id, entity_id)
        self.processing_entities: set[ProcessorWorkItem] = set()
        self._entity_locks: dict[ProcessorWorkItem, asyncio.Lock] = {}
        self._entity_lock_refcounts: dict[ProcessorWorkItem, int] = {}
        self.workers: list[asyncio.Task] = []
        self.polling_task: asyncio.Task | None = None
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
        if item not in self.processing_entities:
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
        asyncio.create_task(self.recover_tasks())
        # Discover missing tasks
        asyncio.create_task(self.recover_missing_tasks())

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
        self._set_processing_enabled(True)
        if self.coordination_service:
            try:
                await self.coordination_service.set_value("queue_paused", "false")
            except Exception as e:
                logger.error(f"Failed to persist queue resumed state: {e}")
        logger.info("ProcessorService queue processing resumed.")

        # Trigger immediate recovery scan on resume to pick up any pending work immediately
        asyncio.create_task(self.recover_tasks())
        asyncio.create_task(self.recover_missing_tasks())

    def is_processing_enabled(self) -> bool:
        """Check if queue processing is enabled."""
        return self._processing_enabled.is_set()

    async def stop(self) -> None:
        """Stop the processor service."""
        logger.info("Stopping ProcessorService...")
        self._shutdown_event.set()

        # Stop Polling
        if self.polling_task:
            self.polling_task.cancel()
            try:
                await self.polling_task
            except asyncio.CancelledError:
                pass

        # Cancel workers
        for worker in self.workers:
            worker.cancel()

        await asyncio.gather(*self.workers, return_exceptions=True)

    def _should_process_file_path(self, file_path: str) -> bool:
        """Return True when `file_path` is a `.note` file or an allowed standalone image."""
        return should_process_file_path(
            file_path,
            enable_image_processing=self.enable_image_processing,
            image_include_patterns=self.image_include_patterns,
            image_exclude_patterns=self.image_exclude_patterns,
        )

    async def handle_note_updated(self, event: Event) -> None:
        """Enqueue file for processing."""
        if not isinstance(event, NoteUpdatedEvent):
            return
        file_path = event.file_path
        if not file_path:
            file_path = await self.file_service.get_full_path_by_node(
                event.user_id, event.file_id
            )
        if not file_path or not self._should_process_file_path(file_path):
            logger.debug(
                f"Skipping missing, excluded, or disabled file {event.file_id} ({file_path})"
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
                        SystemTaskDO.entity_id == event.file_id,
                        SystemTaskDO.task_type == TaskType.PAGE_HASHING,
                    )
                )
                await session.commit()
            return
        logger.info(f"Received update for file: {event.file_id} ({file_path})")
        await self.enqueue_entity(TaskEntityType.FILE, event.user_id, event.file_id)

    async def handle_sync_completed(self, event: Event) -> None:
        """Discover and enqueue unprocessed or updated .note files after sync completes."""
        if not isinstance(event, SyncCompletedEvent):
            return
        await self.recover_missing_tasks(user_id=event.user_id)

    async def handle_vfs_item_purged(self, event: Event) -> None:
        """Clean up artifacts when a processed file is permanently purged."""
        if not isinstance(event, VfsItemPurgedEvent):
            return
        if event.is_folder or not is_processable_filename(event.name):
            return
        file_id = event.item_id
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

    async def recover_tasks(self) -> None:
        """Check DB for incomplete tasks on startup."""
        logger.info("Recovering pending processing tasks...")
        items = await find_incomplete_work_items(self.session_manager)
        for item in items:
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
        items = await find_stalled_work_items(self.session_manager)
        if not items:
            return

        logger.info(f"Found {len(items)} stalled entities. Enqueuing...")
        PROCESSOR_STALLED_TASKS_RECOVERED_TOTAL.inc(len(items))
        for item in items:
            logger.info(
                f"Enqueuing stalled user {item.user_id} {item.entity_type.value} {item.entity_id} for retry."
            )
            await self.enqueue_entity(item.entity_type, item.user_id, item.entity_id)

    async def recover_missing_tasks(self, user_id: int | None = None) -> None:
        """Find .note files that have missing or outdated tasks and enqueue them."""
        logger.info("Checking for files with missing tasks...")
        missing_files = await find_missing_file_work_items(
            self.session_manager,
            self.file_service,
            self.task_graph,
            enable_image_processing=self.enable_image_processing,
            image_include_patterns=self.image_include_patterns,
            image_exclude_patterns=self.image_exclude_patterns,
            user_id=user_id,
        )
        if missing_files:
            logger.info(
                f"Found {len(missing_files)} files with missing tasks. Enqueuing..."
            )
            PROCESSOR_MISSING_TASKS_RECOVERED_TOTAL.inc(len(missing_files))
            for item in missing_files:
                logger.info(
                    f"Enqueuing user {item.user_id} file {item.entity_id} for initial processing."
                )
                await self.enqueue_entity(
                    item.entity_type, item.user_id, item.entity_id
                )

        missing_summaries = await find_missing_summary_work_items(
            self.session_manager,
            self.task_graph,
            user_id=user_id,
        )
        if missing_summaries:
            logger.info(
                "Found %d handwritten summaries with missing tasks. Enqueuing...",
                len(missing_summaries),
            )
            PROCESSOR_MISSING_TASKS_RECOVERED_TOTAL.inc(len(missing_summaries))
            for item in missing_summaries:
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
            entity_graph = self.task_graph.for_entity_type(entity_type)
            if not entity_graph:
                return True
            run_graph = (
                entity_graph.subset(task_types)
                if task_types is not None
                else entity_graph
            )
            if not run_graph:
                return True

            task_succeeded: dict[str, bool] = {}
            overall_ok = True
            for mod in run_graph.modules:
                if any(
                    not task_succeeded.get(dep, False)
                    for dep in run_graph.depends_on(mod.task_type)
                ):
                    task_succeeded[mod.task_type] = False
                    overall_ok = False
                    continue
                ok = await mod.run(entity_id, self.session_manager, user_id=user_id)
                task_succeeded[mod.task_type] = ok
                if not ok:
                    overall_ok = False
            return overall_ok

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
                ok = await self._process_file_locked(
                    file_id,
                    user_id=user_id,
                    task_types=task_types,
                    page_indices=page_indices,
                )
                run.set_succeeded(ok)
                return ok

    def _collect_page_frontier(
        self,
        run_graph: TaskGraph,
        completed: set[str],
    ) -> list[ProcessorModule]:
        """Collect the maximal `PAGE` sub-DAG reachable before the next `FILE` barrier."""
        frontier: set[str] = set()
        result: list[ProcessorModule] = []
        for mod in run_graph.modules:
            if mod.scope != TaskScope.PAGE or mod.task_type in completed:
                continue
            if all(
                dep in completed or dep in frontier
                for dep in run_graph.depends_on(mod.task_type)
            ):
                frontier.add(mod.task_type)
                result.append(mod)
        return result

    async def _load_pages(
        self, file_id: int, page_indices: set[int] | None
    ) -> list[tuple[int, str]]:
        """Query ordered `(page_index, page_id)` pairs for ``file_id``."""
        async with self.session_manager.session() as session:
            stmt = (
                select(NotePageContentDO.page_index, NotePageContentDO.page_id)
                .where(NotePageContentDO.file_id == file_id)
                .order_by(NotePageContentDO.page_index)
            )
            if page_indices is not None:
                stmt = stmt.where(NotePageContentDO.page_index.in_(page_indices))
            result = await session.execute(stmt)
            return [(int(idx), str(pid)) for idx, pid in result.all() if pid]

    async def _process_file_locked(
        self,
        file_id: int,
        *,
        user_id: int,
        task_types: Collection[str] | None = None,
        page_indices: set[int] | None = None,
    ) -> bool:
        logger.info(f"Processing user {user_id} file {file_id}...")

        file_graph = self.task_graph.for_entity_type(TaskEntityType.FILE)
        if not file_graph:
            logger.error("Modules not registered. Skipping processing.")
            return False

        if task_types is not None or page_indices is not None:
            requested = (
                task_types
                if task_types is not None
                else [m.task_type for m in file_graph.modules]
            )
            run_graph = file_graph.subset(
                requested,
                exclude_page_dependent_file_tasks=page_indices is not None,
            )
        else:
            run_graph = file_graph

        if not run_graph:
            return True

        completed: set[str] = set()
        task_succeeded: dict[str, bool] = {}
        overall_ok = True

        while len(completed) < len(run_graph):
            ready = [
                m
                for m in run_graph.modules
                if m.task_type not in completed
                and all(dep in completed for dep in run_graph.depends_on(m.task_type))
            ]
            ready_file = [m for m in ready if m.scope == TaskScope.FILE]

            if ready_file:
                for mod in ready_file:
                    task_type = mod.task_type
                    if any(
                        not task_succeeded.get(dep, False)
                        for dep in run_graph.depends_on(task_type)
                    ):
                        task_succeeded[task_type] = False
                        completed.add(task_type)
                        continue

                    if await mod.run(file_id, self.session_manager, user_id=user_id):
                        task_succeeded[task_type] = True
                    else:
                        logger.error(
                            f"File module {mod.name} failed for file {file_id}."
                        )
                        await self._publish_processing_failed(
                            file_id, mod.name, user_id=user_id
                        )
                        task_succeeded[task_type] = False
                        overall_ok = False
                    completed.add(task_type)
                continue

            ready_page = [m.task_type for m in ready if m.scope == TaskScope.PAGE]
            page_frontier = self._collect_page_frontier(run_graph, completed)
            frontier_types = {m.task_type for m in page_frontier}
            has_runnable_root = any(
                all(
                    task_succeeded.get(dep, False)
                    for dep in run_graph.depends_on(t)
                    if dep not in frontier_types
                )
                for t in ready_page
            )
            if not has_runnable_root:
                for mod in page_frontier:
                    task_succeeded[mod.task_type] = False
                    completed.add(mod.task_type)
                continue

            pages = await self._load_pages(file_id, page_indices)
            if not pages:
                logger.info(f"No pages found for file {file_id}. Skipping page tasks.")
                for mod in page_frontier:
                    task_succeeded[mod.task_type] = all(
                        task_succeeded.get(dep, False)
                        for dep in run_graph.depends_on(mod.task_type)
                    )
                    completed.add(mod.task_type)
                continue

            sem = asyncio.Semaphore(self.page_concurrency)

            async def throttled_process_page(
                page_index: int, page_id: str
            ) -> dict[str, bool]:
                async with sem:
                    return await self._process_page_dag(
                        file_id,
                        page_index,
                        page_id,
                        user_id=user_id,
                        run_graph=run_graph,
                        page_frontier=page_frontier,
                        external_succeeded=task_succeeded,
                    )

            page_results = await asyncio.gather(
                *(
                    throttled_process_page(page_index, page_id)
                    for page_index, page_id in pages
                )
            )

            for mod in page_frontier:
                t = mod.task_type
                all_pages_for_task_ok = all(r.get(t, False) for r in page_results)
                task_succeeded[t] = all_pages_for_task_ok
                if not all_pages_for_task_ok:
                    overall_ok = False
                completed.add(t)

        if (
            task_types is None
            and page_indices is None
            and (
                overall_ok
                or any(
                    task_succeeded.get(m.task_type, False)
                    for m in run_graph.modules
                    if m.scope == TaskScope.FILE
                    and not run_graph.has_page_ancestor(m.task_type)
                )
            )
        ):
            await self._publish_processing_completed(file_id, user_id=user_id)

        return overall_ok

    async def _publish_processing_completed(
        self, file_id: int, *, user_id: int
    ) -> None:
        """Publish NoteProcessingCompletedEvent after pipeline stages complete."""
        async with self.session_manager.session() as session:
            result = await session.execute(
                select(UserFileDO).where(
                    UserFileDO.id == file_id,
                    UserFileDO.user_id == user_id,
                )
            )
            user_file = result.scalar_one_or_none()
            if not isinstance(user_file, UserFileDO):
                return

        file_path = await self.file_service.get_full_path_by_node(user_id, file_id)
        await self.event_bus.publish(
            NoteProcessingCompletedEvent(
                file_id=file_id,
                user_id=user_id,
                file_path=file_path,
            )
        )

    async def _publish_processing_failed(
        self,
        file_id: int,
        module_name: str,
        *,
        user_id: int,
        page_id: str | None = None,
    ) -> None:
        """Publish NoteProcessingFailedEvent when a module fails."""
        async with self.session_manager.session() as session:
            result = await session.execute(
                select(UserFileDO).where(
                    UserFileDO.id == file_id,
                    UserFileDO.user_id == user_id,
                )
            )
            user_file = result.scalar_one_or_none()
            if not isinstance(user_file, UserFileDO):
                return
            key = f"page_{page_id}" if page_id else "global"
            task_err = await session.scalar(
                select(SystemTaskDO.last_error)
                .where(
                    SystemTaskDO.user_id == user_id,
                    SystemTaskDO.entity_type == TaskEntityType.FILE.value,
                    SystemTaskDO.entity_id == file_id,
                    SystemTaskDO.key == key,
                )
                .order_by(SystemTaskDO.update_time.desc())
            )

        file_path = await self.file_service.get_full_path_by_node(user_id, file_id)
        await self.event_bus.publish(
            NoteProcessingFailedEvent(
                file_id=file_id,
                user_id=user_id,
                file_path=file_path,
                module_name=module_name,
                error=task_err or f"{module_name} failed",
                page_id=page_id,
            )
        )

    async def _process_page_dag(
        self,
        file_id: int,
        page_index: int,
        page_id: str,
        *,
        user_id: int,
        run_graph: TaskGraph,
        page_frontier: Sequence[ProcessorModule],
        external_succeeded: dict[str, bool],
    ) -> dict[str, bool]:
        """Execute a `PAGE` sub-DAG for a single page, isolating failures to dependent branches."""
        frontier_types = {m.task_type for m in page_frontier}
        page_task_ok: dict[str, bool] = {}
        try:
            for module in page_frontier:
                task_type = module.task_type
                deps = run_graph.depends_on(task_type)
                if any(
                    not (
                        page_task_ok.get(dep, False)
                        if dep in frontier_types
                        else external_succeeded.get(dep, False)
                    )
                    for dep in deps
                ):
                    page_task_ok[task_type] = False
                    continue

                if await module.run(
                    file_id,
                    self.session_manager,
                    page_index=page_index,
                    page_id=page_id,
                    user_id=user_id,
                ):
                    page_task_ok[task_type] = True
                else:
                    logger.warning(
                        f"Page {page_id} (idx {page_index}) processing failed at {module.name} for file {file_id}"
                    )
                    await self._publish_processing_failed(
                        file_id, module.name, user_id=user_id, page_id=page_id
                    )
                    page_task_ok[task_type] = False
            return page_task_ok
        except Exception as e:
            logger.error(
                f"Unhandled error processing page {page_id} (idx {page_index}) for file {file_id}: {e}",
                exc_info=True,
            )
            return page_task_ok

    def _in_flight_file_ids(self, user_id: int) -> set[int]:
        """Return file IDs currently queued or in-flight for `user_id`."""
        return {
            item.entity_id
            for item in self.processing_entities
            if item.entity_type == TaskEntityType.FILE and item.user_id == user_id
        }

    def resolve_task_type(self, name: str) -> str:
        """Resolve a built-in friendly/raw `TaskType` or registered `TaskGraph` stage name."""
        return resolve_graph_task_type(self.task_graph, name)

    async def reprocess_tasks(
        self,
        task_type: str,
        file_id: int | None = None,
        *,
        cascade: bool = False,
    ) -> list[int]:
        """Clear matching `SystemTaskDO` checkpoints and re-enqueue active target files."""
        targets = await clear_reprocess_targets(
            self.session_manager,
            self.file_service,
            self.task_graph,
            task_type,
            file_id=file_id,
            cascade=cascade,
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
        return await query_system_tasks(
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
        return await query_user_system_task_vos(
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
        target_file_ids, non_file_items = await clear_failed_tasks(
            self.session_manager,
            user_id,
            file_id=file_id,
        )
        for fid in target_file_ids:
            await self.event_bus.publish(
                NoteUpdatedEvent(file_id=fid, user_id=user_id, file_path="")
            )
        for item in non_file_items:
            await self.enqueue_entity(item.entity_type, item.user_id, item.entity_id)
        return target_file_ids

    async def get_file_processing_statuses(
        self,
        user_id: int,
        file_ids: list[int],
    ) -> dict[int, ProcessingStatus]:
        """Return aggregated processing status for each requested file owned by user_id."""
        return await query_file_processing_statuses(
            self.session_manager,
            user_id,
            file_ids,
            in_flight_file_ids=self._in_flight_file_ids(user_id),
        )

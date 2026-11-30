"""DAG execution engine for file and non-file processor pipelines.

Executes compiled `TaskGraph` stages in dependency order:
- Non-file entity DAGs (`run_entity_dag`)
- File DAGs with `FILE`-scoped barriers and parallel `PAGE`-scoped frontiers
  (`run_file_dag`, `collect_page_frontier`)
- Completion and failure event publishing (`NoteProcessingCompletedEvent`,
  `NoteProcessingFailedEvent`)
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Collection, Sequence

from sqlalchemy import select

from supernote.models.base import TaskEntityType
from supernote.server.db.models.file import UserFileDO
from supernote.server.db.models.note_processing import (
    NotePageContentDO,
    SystemTaskDO,
)
from supernote.server.db.session import DatabaseSessionManager
from supernote.server.events import (
    LocalEventBus,
    NoteProcessingCompletedEvent,
    NoteProcessingFailedEvent,
)
from supernote.server.services.file import FileService

from .base import ProcessorModule, TaskGraph, TaskScope

logger = logging.getLogger(__name__)


def collect_page_frontier(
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
    session_manager: DatabaseSessionManager,
    file_id: int,
    page_indices: set[int] | None,
) -> list[tuple[int, str]]:
    """Query ordered `(page_index, page_id)` pairs for `file_id`."""
    async with session_manager.session() as session:
        stmt = (
            select(NotePageContentDO.page_index, NotePageContentDO.page_id)
            .where(NotePageContentDO.file_id == file_id)
            .order_by(NotePageContentDO.page_index)
        )
        if page_indices is not None:
            stmt = stmt.where(NotePageContentDO.page_index.in_(page_indices))
        result = await session.execute(stmt)
        return [(int(idx), str(pid)) for idx, pid in result.all() if pid]


async def _publish_processing_completed(
    session_manager: DatabaseSessionManager,
    file_service: FileService,
    event_bus: LocalEventBus,
    file_id: int,
    *,
    user_id: int,
) -> None:
    """Publish `NoteProcessingCompletedEvent` after pipeline stages complete."""
    async with session_manager.session() as session:
        result = await session.execute(
            select(UserFileDO).where(
                UserFileDO.id == file_id,
                UserFileDO.user_id == user_id,
            )
        )
        user_file = result.scalar_one_or_none()
        if not isinstance(user_file, UserFileDO):
            return

    file_path = await file_service.get_full_path_by_node(user_id, file_id)
    await event_bus.publish(
        NoteProcessingCompletedEvent(
            file_id=file_id,
            user_id=user_id,
            file_path=file_path,
        )
    )


async def _publish_processing_failed(
    session_manager: DatabaseSessionManager,
    file_service: FileService,
    event_bus: LocalEventBus,
    file_id: int,
    module_name: str,
    *,
    user_id: int,
    page_id: str | None = None,
) -> None:
    """Publish `NoteProcessingFailedEvent` when a module fails."""
    async with session_manager.session() as session:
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

    file_path = await file_service.get_full_path_by_node(user_id, file_id)
    await event_bus.publish(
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
    session_manager: DatabaseSessionManager,
    file_service: FileService,
    event_bus: LocalEventBus,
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
                session_manager,
                page_index=page_index,
                page_id=page_id,
                user_id=user_id,
            ):
                page_task_ok[task_type] = True
            else:
                logger.warning(
                    f"Page {page_id} (idx {page_index}) processing failed at {module.name} for file {file_id}"
                )
                await _publish_processing_failed(
                    session_manager,
                    file_service,
                    event_bus,
                    file_id,
                    module.name,
                    user_id=user_id,
                    page_id=page_id,
                )
                page_task_ok[task_type] = False
        return page_task_ok
    except Exception as e:
        logger.error(
            f"Unhandled error processing page {page_id} (idx {page_index}) for file {file_id}: {e}",
            exc_info=True,
        )
        return page_task_ok


async def run_entity_dag(
    entity_type: TaskEntityType,
    entity_id: int,
    *,
    user_id: int,
    task_graph: TaskGraph,
    session_manager: DatabaseSessionManager,
    task_types: Collection[str] | None = None,
) -> bool:
    """Execute the registered task DAG for a non-file entity."""
    entity_graph = task_graph.for_entity_type(entity_type)
    if not entity_graph:
        return True
    run_graph = (
        entity_graph.subset(task_types) if task_types is not None else entity_graph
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
        ok = await mod.run(entity_id, session_manager, user_id=user_id)
        task_succeeded[mod.task_type] = ok
        if not ok:
            overall_ok = False
    return overall_ok


async def run_file_dag(
    file_id: int,
    *,
    user_id: int,
    task_graph: TaskGraph,
    session_manager: DatabaseSessionManager,
    file_service: FileService,
    event_bus: LocalEventBus,
    page_concurrency: int,
    task_types: Collection[str] | None = None,
    page_indices: set[int] | None = None,
) -> bool:
    """Execute the processing DAG (or subset) for a single file under the caller's entity lock."""
    logger.info(f"Processing user {user_id} file {file_id}...")

    file_graph = task_graph.for_entity_type(TaskEntityType.FILE)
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

                if await mod.run(file_id, session_manager, user_id=user_id):
                    task_succeeded[task_type] = True
                else:
                    logger.error(f"File module {mod.name} failed for file {file_id}.")
                    await _publish_processing_failed(
                        session_manager,
                        file_service,
                        event_bus,
                        file_id,
                        mod.name,
                        user_id=user_id,
                    )
                    task_succeeded[task_type] = False
                    overall_ok = False
                completed.add(task_type)
            continue

        ready_page = [m.task_type for m in ready if m.scope == TaskScope.PAGE]
        page_frontier = collect_page_frontier(run_graph, completed)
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

        pages = await _load_pages(session_manager, file_id, page_indices)
        if not pages:
            logger.info(f"No pages found for file {file_id}. Skipping page tasks.")
            for mod in page_frontier:
                task_succeeded[mod.task_type] = all(
                    task_succeeded.get(dep, False)
                    for dep in run_graph.depends_on(mod.task_type)
                )
                completed.add(mod.task_type)
            continue

        sem = asyncio.Semaphore(page_concurrency)

        async def throttled_process_page(
            page_index: int, page_id: str
        ) -> dict[str, bool]:
            async with sem:
                return await _process_page_dag(
                    session_manager,
                    file_service,
                    event_bus,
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
        await _publish_processing_completed(
            session_manager, file_service, event_bus, file_id, user_id=user_id
        )

    return overall_ok

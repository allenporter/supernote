"""Task inspection, status aggregation, and checkpoint-clearing queries for `ProcessorService`.

Pure database read/mutation helpers decoupled from `ProcessorService`'s worker
queue and event bus:
- Stage name resolution (`resolve_task_type`)
- System task listing and VO hydration (`list_system_tasks`, `list_user_system_task_vos`)
- File processing status aggregation (`resolve_file_status`, `get_file_processing_statuses`)
- Reprocess and retry checkpoint clearing (`clear_reprocess_targets`, `clear_failed_tasks`)
"""

from __future__ import annotations

import logging
from collections.abc import Collection, Sequence

from sqlalchemy import and_, case, delete, or_, select
from sqlalchemy.sql import ColumnElement

from supernote.models.base import ProcessingStatus, TaskEntityType, TaskType
from supernote.models.extended import SystemTaskVO
from supernote.server.db.models.file import UserFileDO
from supernote.server.db.models.note_processing import (
    NotePageContentDO,
    SystemTaskDO,
)
from supernote.server.db.session import DatabaseSessionManager
from supernote.server.services.file import FileService
from supernote.server.utils.image import DEFAULT_IMAGE_EXCLUDE_PATTERNS

from .base import ProcessorWorkItem, TaskGraph
from .recovery import processable_name_filter, should_process_file_path

logger = logging.getLogger(__name__)


def _status_priority() -> ColumnElement[int]:
    """Order failed, active, and pending tasks ahead of completed ones."""
    return case(
        (SystemTaskDO.status == ProcessingStatus.FAILED, 0),
        (SystemTaskDO.status == ProcessingStatus.PROCESSING, 1),
        (SystemTaskDO.status == ProcessingStatus.PENDING, 2),
        else_=3,
    )


def resolve_task_type(task_graph: TaskGraph, name: str) -> str:
    """Resolve a built-in friendly/raw `TaskType` or registered `TaskGraph` stage name."""
    stripped = name.strip()
    if not stripped:
        raise ValueError(f"Invalid task_type: {name}")
    try:
        return TaskType.from_friendly(stripped).value
    except ValueError:
        pass

    resolved = task_graph.resolve_task_type(stripped)
    if resolved is not None:
        return resolved
    raise ValueError(f"Invalid task_type: {name}")


async def clear_reprocess_targets(
    session_manager: DatabaseSessionManager,
    file_service: FileService,
    task_graph: TaskGraph,
    task_type: str,
    file_id: int | None = None,
    *,
    cascade: bool = False,
    enable_pdf_processing: bool = False,
    enable_image_processing: bool = True,
    image_include_patterns: Sequence[str] = (),
    image_exclude_patterns: Sequence[str] = DEFAULT_IMAGE_EXCLUDE_PATTERNS,
) -> list[tuple[int, int, str]]:
    """Clear matching `SystemTaskDO` checkpoints and return `(file_id, user_id, file_path)` targets."""
    stmt = delete(SystemTaskDO)

    if task_type.strip().upper() != "ALL":
        canonical_type = resolve_task_type(task_graph, task_type)
        if TaskType.entity_type_for(canonical_type) != TaskEntityType.FILE:
            raise ValueError(
                f"Reprocessing is only supported for file tasks, got: {canonical_type}"
            )
        if cascade:
            types_to_clear = [
                canonical_type,
                *sorted(task_graph.descendants(canonical_type)),
            ]
        else:
            types_to_clear = [canonical_type]
        stmt = stmt.where(SystemTaskDO.task_type.in_(types_to_clear))

    async with session_manager.session() as session:
        if file_id is not None:
            file_stmt = select(UserFileDO.user_id, UserFileDO.file_name).where(
                UserFileDO.id == file_id,
                UserFileDO.is_active == "Y",
            )
            row = (await session.execute(file_stmt)).one_or_none()
            candidates = [(file_id, row[0], row[1])] if row is not None else []
        else:
            file_stmt = select(
                UserFileDO.id, UserFileDO.user_id, UserFileDO.file_name
            ).where(
                processable_name_filter(
                    enable_image_processing,
                    include_pdfs=enable_pdf_processing,
                ),
                UserFileDO.is_active == "Y",
                UserFileDO.is_folder == "N",
            )
            candidates = list((await session.execute(file_stmt)).all())

    targets: list[tuple[int, int, str]] = []
    for fid, uid, fname in candidates:
        if not fname.lower().endswith(".note"):
            fpath = await file_service.get_full_path_by_node(uid, fid)
            if not should_process_file_path(
                fpath,
                enable_pdf_processing=enable_pdf_processing,
                enable_image_processing=enable_image_processing,
                image_include_patterns=image_include_patterns,
                image_exclude_patterns=image_exclude_patterns,
            ):
                continue
            targets.append((fid, uid, fpath))
        else:
            targets.append((fid, uid, fname))

    async with session_manager.session() as session:
        stmt = stmt.where(SystemTaskDO.entity_type == TaskEntityType.FILE.value)
        if file_id is not None:
            stmt = stmt.where(SystemTaskDO.entity_id == file_id)
            if targets:
                stmt = stmt.where(SystemTaskDO.user_id == targets[0][1])
        await session.execute(stmt)
        await session.commit()

    return targets


async def list_system_tasks(
    session_manager: DatabaseSessionManager,
    user_id: int | None = None,
    limit: int = 100,
    status: str | None = None,
    file_id: int | None = None,
    task_type: str | None = None,
    *,
    entity_type: TaskEntityType | None = None,
) -> list[SystemTaskDO]:
    """List recent system tasks with optional filtering, prioritizing failed and active tasks."""
    async with session_manager.session() as session:
        stmt = select(SystemTaskDO)
        if user_id is not None:
            stmt = stmt.where(SystemTaskDO.user_id == user_id)
        if entity_type is not None:
            stmt = stmt.where(SystemTaskDO.entity_type == entity_type.value)
        if status:
            stmt = stmt.where(SystemTaskDO.status == status.upper())
        if file_id is not None:
            stmt = stmt.where(
                SystemTaskDO.entity_type == TaskEntityType.FILE.value,
                SystemTaskDO.entity_id == file_id,
            )
        if task_type:
            stmt = stmt.where(SystemTaskDO.task_type == task_type)
        stmt = stmt.order_by(
            _status_priority().asc(), SystemTaskDO.update_time.desc()
        ).limit(limit)
        result = await session.execute(stmt)
        return list(result.scalars().all())


async def list_user_system_task_vos(
    session_manager: DatabaseSessionManager,
    user_id: int,
    *,
    in_flight_file_ids: Collection[int] = (),
    limit: int = 100,
) -> tuple[list[SystemTaskVO], list[int]]:
    """Return enriched `SystemTaskVO` rows and owned in-flight file IDs for `user_id`."""
    async with session_manager.session() as session:
        stmt = (
            select(
                SystemTaskDO,
                UserFileDO.file_name,
                NotePageContentDO.page_index,
            )
            .join(
                UserFileDO,
                and_(
                    SystemTaskDO.entity_id == UserFileDO.id,
                    SystemTaskDO.user_id == UserFileDO.user_id,
                ),
            )
            .outerjoin(
                NotePageContentDO,
                and_(
                    NotePageContentDO.file_id == SystemTaskDO.entity_id,
                    "page_" + NotePageContentDO.page_id == SystemTaskDO.key,
                ),
            )
            .where(
                SystemTaskDO.user_id == user_id,
                SystemTaskDO.entity_type == TaskEntityType.FILE.value,
                UserFileDO.is_active == "Y",
            )
            .order_by(_status_priority().asc(), SystemTaskDO.update_time.desc())
            .limit(limit)
        )
        rows = (await session.execute(stmt)).all()

        user_in_flight: list[int] = []
        if in_flight_file_ids:
            owned_in_flight = await session.execute(
                select(UserFileDO.id).where(
                    UserFileDO.user_id == user_id,
                    UserFileDO.is_active == "Y",
                    UserFileDO.id.in_(in_flight_file_ids),
                )
            )
            user_in_flight = sorted(owned_in_flight.scalars().all())

    vos = [
        SystemTaskVO(
            id=task.id,
            file_id=task.entity_id,
            task_type=task.task_type,
            key=task.key,
            status=ProcessingStatus(task.status),
            retry_count=task.retry_count,
            last_error=task.last_error,
            update_time=task.update_time,
            file_name=file_name,
            page_index=page_index,
            entity_type=task.entity_type,
            entity_id=task.entity_id,
        )
        for task, file_name, page_index in rows
    ]
    return vos, user_in_flight


async def clear_failed_tasks(
    session_manager: DatabaseSessionManager,
    user_id: int,
    file_id: int | None = None,
) -> tuple[list[int], list[ProcessorWorkItem]]:
    """Clear FAILED `SystemTaskDO` checkpoints and return `(file_ids, non_file_items)` to re-enqueue."""
    async with session_manager.session() as session:
        failed_files_stmt = (
            select(UserFileDO.id)
            .join(
                SystemTaskDO,
                and_(
                    SystemTaskDO.entity_id == UserFileDO.id,
                    SystemTaskDO.user_id == UserFileDO.user_id,
                ),
            )
            .where(
                SystemTaskDO.user_id == user_id,
                SystemTaskDO.entity_type == TaskEntityType.FILE.value,
                UserFileDO.is_active == "Y",
                SystemTaskDO.status == ProcessingStatus.FAILED,
            )
            .distinct()
        )
        if file_id is not None:
            failed_files_stmt = failed_files_stmt.where(UserFileDO.id == file_id)

        target_file_ids = sorted(
            (await session.execute(failed_files_stmt)).scalars().all()
        )
        non_file_rows: list[tuple[str, int]] = []
        if file_id is None:
            non_file_stmt = (
                select(SystemTaskDO.entity_type, SystemTaskDO.entity_id)
                .where(
                    SystemTaskDO.user_id == user_id,
                    SystemTaskDO.entity_type != TaskEntityType.FILE.value,
                    SystemTaskDO.status == ProcessingStatus.FAILED,
                )
                .distinct()
            )
            non_file_rows = [
                (etype, eid)
                for etype, eid in (await session.execute(non_file_stmt)).all()
            ]

        if not target_file_ids and not non_file_rows:
            return [], []

        if target_file_ids:
            await session.execute(
                delete(SystemTaskDO).where(
                    SystemTaskDO.user_id == user_id,
                    SystemTaskDO.entity_type == TaskEntityType.FILE.value,
                    SystemTaskDO.entity_id.in_(target_file_ids),
                    or_(
                        SystemTaskDO.status == ProcessingStatus.FAILED,
                        and_(
                            SystemTaskDO.key == "global",
                            SystemTaskDO.task_type != TaskType.PAGE_HASHING.value,
                        ),
                    ),
                )
            )
        if non_file_rows:
            await session.execute(
                delete(SystemTaskDO).where(
                    SystemTaskDO.user_id == user_id,
                    SystemTaskDO.entity_type != TaskEntityType.FILE.value,
                    SystemTaskDO.status == ProcessingStatus.FAILED,
                )
            )
        await session.commit()

    non_file_items: list[ProcessorWorkItem] = []
    for raw_etype, eid in non_file_rows:
        try:
            entity_type = TaskEntityType(raw_etype)
        except ValueError:
            logger.warning(
                "Skipping retry for unknown entity_type=%r (user %s, entity %s)",
                raw_etype,
                user_id,
                eid,
            )
            continue
        non_file_items.append(
            ProcessorWorkItem(
                entity_type=entity_type,
                user_id=user_id,
                entity_id=eid,
            )
        )
    return target_file_ids, non_file_items


def resolve_file_status(
    *, is_in_flight: bool, tasks: Sequence[SystemTaskDO]
) -> ProcessingStatus:
    """Aggregate task rows and active queue membership into a single file status."""
    if is_in_flight:
        if any(t.status == ProcessingStatus.PROCESSING for t in tasks):
            return ProcessingStatus.PROCESSING
        return ProcessingStatus.PENDING
    if not tasks:
        return ProcessingStatus.NONE
    if any(t.status == ProcessingStatus.FAILED for t in tasks):
        return ProcessingStatus.FAILED
    if any(t.status == ProcessingStatus.PROCESSING for t in tasks):
        return ProcessingStatus.PROCESSING
    if all(t.status == ProcessingStatus.COMPLETED for t in tasks):
        return ProcessingStatus.COMPLETED
    return ProcessingStatus.PENDING


async def get_file_processing_statuses(
    session_manager: DatabaseSessionManager,
    user_id: int,
    file_ids: Sequence[int],
    *,
    in_flight_file_ids: Collection[int] = (),
) -> dict[int, ProcessingStatus]:
    """Return aggregated processing status for each requested file owned by `user_id`."""
    if not file_ids:
        return {}

    in_flight = set(in_flight_file_ids)
    async with session_manager.session() as session:
        owned_rows = await session.execute(
            select(UserFileDO.id).where(
                UserFileDO.user_id == user_id,
                UserFileDO.id.in_(file_ids),
            )
        )
        owned_file_ids = set(owned_rows.scalars().all())

        tasks_by_file: dict[int, list[SystemTaskDO]] = {
            fid: [] for fid in owned_file_ids
        }
        if owned_file_ids:
            task_rows = await session.execute(
                select(SystemTaskDO).where(
                    SystemTaskDO.user_id == user_id,
                    SystemTaskDO.entity_type == TaskEntityType.FILE.value,
                    SystemTaskDO.entity_id.in_(owned_file_ids),
                )
            )
            for task in task_rows.scalars().all():
                tasks_by_file[task.entity_id].append(task)

    return {
        file_id: (
            resolve_file_status(
                is_in_flight=file_id in in_flight,
                tasks=tasks_by_file[file_id],
            )
            if file_id in owned_file_ids
            else ProcessingStatus.NONE
        )
        for file_id in file_ids
    }

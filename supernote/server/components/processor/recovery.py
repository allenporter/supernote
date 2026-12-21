"""Task recovery and missing-work discovery queries for `ProcessorService`.

Pure database discovery helpers that identify entities needing processing:
- Incomplete `SystemTaskDO` checkpoints on startup (`find_incomplete_work_items`)
- Stalled tasks past the freshness threshold (`find_stalled_work_items`)
- Active `.note` / standalone image files missing or outdated for enabled modules
  (`find_missing_file_work_items`)
- Handwritten Digest summaries missing or outdated for enabled summary modules
  (`find_missing_summary_work_items`)
"""

from __future__ import annotations

import logging
import time
from collections.abc import Sequence

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import aliased
from sqlalchemy.sql import ColumnElement

from supernote.models.base import ProcessingStatus, TaskEntityType
from supernote.server.db.models.file import UserFileDO
from supernote.server.db.models.note_processing import (
    NotePageContentDO,
    SystemTaskDO,
)
from supernote.server.db.models.summary import SummaryDO
from supernote.server.db.session import DatabaseSessionManager
from supernote.server.services.file import FileService
from supernote.server.utils.image import (
    DEFAULT_IMAGE_EXCLUDE_PATTERNS,
    is_indexable_image_path,
)

from .base import ProcessorModule, ProcessorWorkItem, TaskGraph, TaskScope

logger = logging.getLogger(__name__)

STALLED_TASK_THRESHOLD_SECONDS = 300

_IMAGE_NAME_SUFFIX_PATTERNS: tuple[str, ...] = (
    "%.png",
    "%.jpg",
    "%.jpeg",
    "%.gif",
    "%.webp",
    "%.bmp",
)


def processable_name_filter(
    enable_image_processing: bool,
    *,
    include_pdfs: bool = True,
) -> ColumnElement[bool]:
    """Match notes, paired PDFs (when enabled), and standalone image filenames."""
    mark_file = aliased(UserFileDO)
    paired_mark_exists = select(mark_file.id).where(
        mark_file.user_id == UserFileDO.user_id,
        mark_file.directory_id == UserFileDO.directory_id,
        mark_file.file_name == UserFileDO.file_name + ".mark",
        mark_file.is_active == "Y",
        mark_file.is_folder == "N",
    )
    filters: list[ColumnElement[bool]] = [UserFileDO.file_name.ilike("%.note")]
    if include_pdfs:
        filters.append(
            and_(
                UserFileDO.file_name.ilike("%.pdf"),
                paired_mark_exists.correlate(UserFileDO).exists(),
            )
        )
    if enable_image_processing:
        filters.extend(
            UserFileDO.file_name.ilike(pattern)
            for pattern in _IMAGE_NAME_SUFFIX_PATTERNS
        )
    return or_(*filters)


def should_process_file_path(
    file_path: str,
    *,
    enable_pdf_processing: bool = True,
    enable_image_processing: bool = True,
    image_include_patterns: Sequence[str] = (),
    image_exclude_patterns: Sequence[str] = DEFAULT_IMAGE_EXCLUDE_PATTERNS,
) -> bool:
    """Return True for notes, allowed PDFs, and allowed standalone images."""
    lowered_path = file_path.lower()
    if lowered_path.endswith(".note"):
        return True
    if lowered_path.endswith(".pdf") and enable_pdf_processing:
        return True
    return is_indexable_image_path(
        file_path,
        enabled=enable_image_processing,
        include_patterns=image_include_patterns,
        exclude_patterns=image_exclude_patterns,
    )


async def _query_incomplete_work_items(
    session_manager: DatabaseSessionManager,
    *,
    updated_before_ms: int | None = None,
) -> list[ProcessorWorkItem]:
    """Query distinct entities with incomplete `SystemTaskDO` rows."""
    async with session_manager.session() as session:
        stmt = (
            select(
                SystemTaskDO.entity_type,
                SystemTaskDO.user_id,
                SystemTaskDO.entity_id,
            )
            .where(SystemTaskDO.status != ProcessingStatus.COMPLETED)
            .distinct()
        )
        if updated_before_ms is not None:
            stmt = stmt.where(SystemTaskDO.update_time < updated_before_ms)
        rows = (await session.execute(stmt)).all()

    items: list[ProcessorWorkItem] = []
    for raw_entity_type, uid, entity_id in rows:
        try:
            entity_type = TaskEntityType(raw_entity_type)
        except ValueError:
            logger.warning(
                "Skipping recovery for unknown entity_type=%r (user %s, entity %s)",
                raw_entity_type,
                uid,
                entity_id,
            )
            continue
        items.append(
            ProcessorWorkItem(
                entity_type=entity_type,
                user_id=uid,
                entity_id=entity_id,
            )
        )
    return items


async def find_incomplete_work_items(
    session_manager: DatabaseSessionManager,
) -> list[ProcessorWorkItem]:
    """Find distinct entities with incomplete `SystemTaskDO` checkpoints."""
    return await _query_incomplete_work_items(session_manager)


async def find_stalled_work_items(
    session_manager: DatabaseSessionManager,
    *,
    stale_after_seconds: int = STALLED_TASK_THRESHOLD_SECONDS,
) -> list[ProcessorWorkItem]:
    """Find distinct entities with incomplete tasks older than `stale_after_seconds`."""
    stale_threshold_ms = int((time.time() - stale_after_seconds) * 1000)
    return await _query_incomplete_work_items(
        session_manager, updated_before_ms=stale_threshold_ms
    )


def _image_name_condition() -> ColumnElement[bool]:
    """Match standalone raster image filenames."""
    return or_(
        *(
            UserFileDO.file_name.ilike(pattern)
            for pattern in _IMAGE_NAME_SUFFIX_PATTERNS
        )
    )


def _paired_pdf_sidecar_exists() -> ColumnElement[bool]:
    """Return an EXISTS predicate matching a same-directory `.pdf.mark` sidecar."""
    mark_file = aliased(UserFileDO)
    return (
        select(mark_file.id)
        .where(
            mark_file.user_id == UserFileDO.user_id,
            mark_file.directory_id == UserFileDO.directory_id,
            mark_file.file_name == UserFileDO.file_name + ".mark",
            mark_file.is_active == "Y",
            mark_file.is_folder == "N",
        )
        .correlate(UserFileDO)
        .exists()
    )


def _module_kind_inclusion(
    module: ProcessorModule,
    *,
    enable_pdfs: bool,
) -> ColumnElement[bool]:
    """Build a name predicate matching document kinds the module actually backfills.

    Notes are always processed; PDFs and standalone images are included only when
    the module's capability flags (and the `enable_pdf_processing` toggle) allow it.
    Paired-PDF candidates additionally require a same-directory `.pdf.mark` sidecar.
    """
    allowed: list[ColumnElement[bool]] = [UserFileDO.file_name.ilike("%.note")]
    if enable_pdfs and module.supports_pdfs:
        allowed.append(
            and_(
                UserFileDO.file_name.ilike("%.pdf"),
                _paired_pdf_sidecar_exists(),
            )
        )
    if module.supports_standalone_images:
        allowed.append(_image_name_condition())
    return or_(*allowed)


def _build_missing_file_conditions(
    task_graph: TaskGraph,
    *,
    enable_pdfs: bool = True,
) -> list[ColumnElement[bool]]:
    """Build SQLAlchemy predicates matching files with missing or outdated tasks."""
    conditions: list[ColumnElement[bool]] = []

    file_modules = [
        module
        for module in task_graph.for_entity_type(TaskEntityType.FILE).modules
        if task_graph.is_effectively_enabled(module.task_type)
    ]
    if not file_modules:
        # No enabled FILE-scope modules means nothing would ever be processed;
        # avoid matching every file via a bare "no tasks" baseline.
        return conditions

    for module in file_modules:
        if not task_graph.is_effectively_enabled(module.task_type):
            continue
        # Restrict each missing-task condition to the document kinds the module
        # actually backfills (notes always; PDFs/images gated by capability flags
        # and the `enable_pdf_processing` toggle) so the OR across conditions does
        # not enqueue files the module would skip.
        kind_cond = _module_kind_inclusion(module, enable_pdfs=enable_pdfs)
        if module.scope == TaskScope.FILE:
            task_exists = select(SystemTaskDO.id).where(
                SystemTaskDO.user_id == UserFileDO.user_id,
                SystemTaskDO.entity_type == TaskEntityType.FILE.value,
                SystemTaskDO.entity_id == UserFileDO.id,
                SystemTaskDO.task_type == module.task_type,
                SystemTaskDO.key == "global",
            )
            if module.version is not None:
                task_exists = task_exists.where(SystemTaskDO.data == module.version)
            missing_cond: ColumnElement[bool] = and_(
                kind_cond,
                ~task_exists.correlate(UserFileDO).exists(),
            )
            conditions.append(missing_cond)
        else:
            page_task_exists = select(SystemTaskDO.id).where(
                SystemTaskDO.user_id == UserFileDO.user_id,
                SystemTaskDO.entity_type == TaskEntityType.FILE.value,
                SystemTaskDO.entity_id == NotePageContentDO.file_id,
                SystemTaskDO.task_type == module.task_type,
                SystemTaskDO.key == "page_" + NotePageContentDO.page_id,
            )
            if module.version is not None:
                page_task_exists = page_task_exists.where(
                    SystemTaskDO.data == module.version
                )
            page_missing_exists: ColumnElement[bool] = (
                select(NotePageContentDO.id)
                .where(
                    NotePageContentDO.file_id == UserFileDO.id,
                    NotePageContentDO.page_id != "",
                    ~page_task_exists.correlate(UserFileDO, NotePageContentDO).exists(),
                )
                .correlate(UserFileDO)
                .exists()
            )
            conditions.append(and_(kind_cond, page_missing_exists))

    return conditions


async def find_missing_file_work_items(
    session_manager: DatabaseSessionManager,
    file_service: FileService,
    task_graph: TaskGraph,
    *,
    enable_pdf_processing: bool = True,
    enable_image_processing: bool = True,
    image_include_patterns: Sequence[str] = (),
    image_exclude_patterns: Sequence[str] = DEFAULT_IMAGE_EXCLUDE_PATTERNS,
    user_id: int | None = None,
) -> list[ProcessorWorkItem]:
    """Find active notes or allowed PDF/image files with missing or outdated tasks."""
    conditions = _build_missing_file_conditions(
        task_graph,
        enable_pdfs=enable_pdf_processing,
    )
    async with session_manager.session() as session:
        stmt = (
            select(UserFileDO.id, UserFileDO.user_id, UserFileDO.file_name)
            .where(
                processable_name_filter(
                    enable_image_processing,
                    include_pdfs=enable_pdf_processing,
                ),
                UserFileDO.is_active == "Y",
                UserFileDO.is_folder == "N",
            )
            .where(or_(*conditions))
        )
        if user_id is not None:
            stmt = stmt.where(UserFileDO.user_id == user_id)
        candidates = (await session.execute(stmt)).all()

    items: list[ProcessorWorkItem] = []
    for file_id, uid, file_name in candidates:
        if not file_name.lower().endswith(".note"):
            full_path = await file_service.get_full_path_by_node(uid, file_id)
            if not should_process_file_path(
                full_path,
                enable_pdf_processing=enable_pdf_processing,
                enable_image_processing=enable_image_processing,
                image_include_patterns=image_include_patterns,
                image_exclude_patterns=image_exclude_patterns,
            ):
                continue
        items.append(
            ProcessorWorkItem(
                entity_type=TaskEntityType.FILE,
                user_id=uid,
                entity_id=file_id,
            )
        )
    return items


async def find_missing_summary_work_items(
    session_manager: DatabaseSessionManager,
    task_graph: TaskGraph,
    *,
    user_id: int | None = None,
) -> list[ProcessorWorkItem]:
    """Find handwritten Digest summaries missing checkpoints for enabled summary modules."""
    enabled_modules = [
        m
        for m in task_graph.for_entity_type(TaskEntityType.SUMMARY).modules
        if task_graph.is_effectively_enabled(m.task_type)
    ]
    if not enabled_modules:
        return []

    conditions: list[ColumnElement[bool]] = []
    for module in enabled_modules:
        task_exists = select(SystemTaskDO.id).where(
            SystemTaskDO.user_id == SummaryDO.user_id,
            SystemTaskDO.entity_type == TaskEntityType.SUMMARY.value,
            SystemTaskDO.entity_id == SummaryDO.id,
            SystemTaskDO.task_type == module.task_type,
            SystemTaskDO.key == "global",
        )
        if module.version is not None:
            task_exists = task_exists.where(
                or_(
                    SystemTaskDO.status != ProcessingStatus.COMPLETED,
                    SystemTaskDO.data == module.version,
                )
            )
        conditions.append(~task_exists.correlate(SummaryDO).exists())

    async with session_manager.session() as session:
        stmt = (
            select(SummaryDO.user_id, SummaryDO.id)
            .where(
                SummaryDO.is_deleted.is_(False),
                SummaryDO.is_summary_group.is_(False),
                SummaryDO.handwrite_inner_name.is_not(None),
                SummaryDO.handwrite_inner_name != "",
                SummaryDO.handwrite_md5.is_not(None),
                SummaryDO.handwrite_md5 != "",
            )
            .where(or_(*conditions))
        )
        if user_id is not None:
            stmt = stmt.where(SummaryDO.user_id == user_id)
        rows = (await session.execute(stmt)).all()

    return [
        ProcessorWorkItem(
            entity_type=TaskEntityType.SUMMARY,
            user_id=uid,
            entity_id=summary_id,
        )
        for uid, summary_id in rows
    ]

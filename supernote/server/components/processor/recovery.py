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
from collections.abc import Iterable, Iterator
from typing import Sequence, cast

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
from supernote.server.utils.pdf_mark import is_pdf_filename

from .base import ProcessorModule, ProcessorWorkItem, TaskGraph, TaskScope

logger = logging.getLogger(__name__)

STALLED_TASK_THRESHOLD_SECONDS = 300
MAX_TASK_RETRIES = 5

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
    include_pdfs: bool = False,
) -> ColumnElement[bool]:
    """Match notes, paired PDFs (when enabled), and standalone image filenames.

    PDF matching requires a same-directory `.pdf.mark` sidecar: `enable_pdf_processing`
    gates whether paired PDFs enter *background* AI processing (enqueue/recovery/
    reprocess/discovery), never on-demand rendering, so unpaired PDFs are never
    matched here regardless of the toggle.
    """
    filters: list[ColumnElement[bool]] = [UserFileDO.file_name.ilike("%.note")]
    if include_pdfs:
        filters.append(
            and_(
                UserFileDO.file_name.ilike("%.pdf"),
                _paired_pdf_sidecar_exists(),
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
    enable_pdf_processing: bool = False,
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
    max_retries: int = MAX_TASK_RETRIES,
) -> list[ProcessorWorkItem]:
    """Query distinct entities with incomplete, retry-eligible `SystemTaskDO` rows."""
    async with session_manager.session() as session:
        stmt = (
            select(
                SystemTaskDO.entity_type,
                SystemTaskDO.user_id,
                SystemTaskDO.entity_id,
            )
            .where(
                SystemTaskDO.status != ProcessingStatus.COMPLETED,
                or_(
                    SystemTaskDO.status != ProcessingStatus.FAILED,
                    SystemTaskDO.retry_count < max_retries,
                ),
            )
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
    *,
    max_retries: int = MAX_TASK_RETRIES,
) -> list[ProcessorWorkItem]:
    """Find distinct entities with incomplete `SystemTaskDO` checkpoints."""
    return await _query_incomplete_work_items(session_manager, max_retries=max_retries)


async def find_stalled_work_items(
    session_manager: DatabaseSessionManager,
    *,
    stale_after_seconds: int = STALLED_TASK_THRESHOLD_SECONDS,
    max_retries: int = MAX_TASK_RETRIES,
) -> list[ProcessorWorkItem]:
    """Find distinct entities with incomplete tasks older than `stale_after_seconds`."""
    stale_threshold_ms = int((time.time() - stale_after_seconds) * 1000)
    return await _query_incomplete_work_items(
        session_manager,
        updated_before_ms=stale_threshold_ms,
        max_retries=max_retries,
    )


def _has_failed_ancestor(
    task_graph: TaskGraph,
    task_type: str,
    entity_type: TaskEntityType,
    entity_model: type[UserFileDO] | type[SummaryDO],
) -> ColumnElement[bool] | None:
    """Return an EXISTS predicate when any upstream ancestor of `task_type` is FAILED."""
    ancestors = task_graph.ancestors(task_type)
    if not ancestors:
        return None
    return (
        select(SystemTaskDO.id)
        .where(
            SystemTaskDO.user_id == entity_model.user_id,
            SystemTaskDO.entity_type == entity_type.value,
            SystemTaskDO.entity_id == entity_model.id,
            SystemTaskDO.task_type.in_(sorted(ancestors)),
            SystemTaskDO.status == ProcessingStatus.FAILED,
        )
        .correlate(entity_model)
        .exists()
    )


def _image_name_condition() -> ColumnElement[bool]:
    """Match standalone raster image filenames."""
    return or_(
        *(
            UserFileDO.file_name.ilike(pattern)
            for pattern in _IMAGE_NAME_SUFFIX_PATTERNS
        )
    )


_SQL_PARAM_CHUNK_SIZE = 400
"""Keys per batched predicate, leaving room under SQLite's 999 bound-parameter cap."""


def _chunked(keys: Iterable[tuple[int, int]]) -> Iterator[Sequence[tuple[int, int]]]:
    """Split `(user_id, entity_id)` keys into predicate-sized batches."""
    ordered = list(keys)
    for start in range(0, len(ordered), _SQL_PARAM_CHUNK_SIZE):
        yield ordered[start : start + _SQL_PARAM_CHUNK_SIZE]


async def filter_processable_file_items(
    session_manager: DatabaseSessionManager,
    items: Sequence[ProcessorWorkItem],
    *,
    enable_pdf_processing: bool = False,
) -> list[ProcessorWorkItem]:
    """Drop PDF work items that must not re-enter background processing.

    Recovery and stall-retry queries only see `SystemTaskDO` checkpoints, so a
    PDF whose sidecar was deleted — or any PDF while `enable_pdf_processing` is
    off — would otherwise be re-enqueued forever (including FAILED rows left by
    on-demand preview renders). Only the PDF gate is enforced here: notes,
    standalone images, non-FILE entities, and items with no VFS row pass through
    so their existing enqueue-time gates and the DAG's own not-found handling
    stay authoritative.
    """
    file_keys = [
        (item.user_id, item.entity_id)
        for item in items
        if item.entity_type == TaskEntityType.FILE
    ]
    pdf_keys: set[tuple[int, int]] = set()
    paired_keys: set[tuple[int, int]] = set()
    # Chunk the IN/OR predicates so a large recovery set cannot produce a single
    # oversized statement; SQLite's default bound-parameter limit is 999.
    async with session_manager.session() as session:
        # Two statements per chunk instead of one query per item: the stall poller
        # runs every few minutes over an unbounded set. Items whose VFS row is gone
        # or inactive are absent from `pdf_keys` and therefore kept, as intended.
        for chunk in _chunked(file_keys):
            pdf_rows = [
                (uid, fid, name)
                for uid, fid, name in cast(
                    "list[tuple[int, int, str]]",
                    (
                        await session.execute(
                            select(
                                UserFileDO.user_id, UserFileDO.id, UserFileDO.file_name
                            ).where(
                                UserFileDO.is_active == "Y",
                                UserFileDO.is_folder == "N",
                                or_(
                                    *(
                                        and_(
                                            UserFileDO.user_id == uid,
                                            UserFileDO.id == fid,
                                        )
                                        for uid, fid in chunk
                                    )
                                ),
                            )
                        )
                    ).all(),
                )
            ]
            pdf_keys.update(
                (uid, fid) for uid, fid, name in pdf_rows if is_pdf_filename(name)
            )
        if enable_pdf_processing:
            for chunk in _chunked(pdf_keys):
                paired_rows = [
                    (uid, fid)
                    for uid, fid in cast(
                        "list[tuple[int, int]]",
                        (
                            await session.execute(
                                select(UserFileDO.user_id, UserFileDO.id).where(
                                    UserFileDO.is_active == "Y",
                                    UserFileDO.is_folder == "N",
                                    or_(
                                        *(
                                            and_(
                                                UserFileDO.user_id == uid,
                                                UserFileDO.id == fid,
                                            )
                                            for uid, fid in chunk
                                        )
                                    ),
                                    _paired_pdf_sidecar_exists(),
                                )
                            )
                        ).all(),
                    )
                ]
                paired_keys.update(paired_rows)

    kept: list[ProcessorWorkItem] = []
    for item in items:
        key = (item.user_id, item.entity_id)
        if (
            item.entity_type != TaskEntityType.FILE
            or key not in pdf_keys
            or (enable_pdf_processing and key in paired_keys)
        ):
            kept.append(item)
    return kept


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


async def _existing_paired_pdf_keys(
    session_manager: DatabaseSessionManager,
    pdf_keys: set[tuple[int, int]],
) -> set[tuple[int, int]]:
    """Return the subset of `(user_id, file_id)` PDF keys that still have a sidecar.

    Discovery matches PDFs by name with an EXISTS sidecar predicate, but the
    sidecar may be deleted between that query and the enqueue pass; re-checking
    here keeps unpaired PDFs out of background processing. Chunked like
    `filter_processable_file_items` to stay under SQLite's bound-parameter cap.
    """
    paired_keys: set[tuple[int, int]] = set()
    async with session_manager.session() as session:
        for chunk in _chunked(sorted(pdf_keys)):
            rows = (
                await session.execute(
                    select(UserFileDO.user_id, UserFileDO.id).where(
                        UserFileDO.is_active == "Y",
                        UserFileDO.is_folder == "N",
                        or_(
                            *(
                                and_(
                                    UserFileDO.user_id == uid,
                                    UserFileDO.id == fid,
                                )
                                for uid, fid in chunk
                            )
                        ),
                        _paired_pdf_sidecar_exists(),
                    )
                )
            ).all()
            paired_keys.update((uid, fid) for uid, fid in rows)
    return paired_keys


def _module_kind_inclusion(
    module: ProcessorModule,
    *,
    enable_pdfs: bool = False,
) -> ColumnElement[bool]:
    """Build a name predicate matching document kinds the module actually backfills.

    Notes are always processed; standalone images only when the module supports
    them. PDFs are included only when `enable_pdfs` is on — and even then each
    candidate must have a same-directory `.pdf.mark` sidecar, because background
    discovery may only pick up *paired* PDFs (the toggle gates AI processing for
    pairs, never rendering or unpaired PDFs).
    """
    allowed: list[ColumnElement[bool]] = [UserFileDO.file_name.ilike("%.note")]
    if enable_pdfs:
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
    enable_pdfs: bool = False,
) -> list[ColumnElement[bool]]:
    """Build SQLAlchemy predicates matching files with missing or outdated tasks."""
    any_task_exists = (
        select(SystemTaskDO.id)
        .where(
            SystemTaskDO.user_id == UserFileDO.user_id,
            SystemTaskDO.entity_type == TaskEntityType.FILE.value,
            SystemTaskDO.entity_id == UserFileDO.id,
        )
        .correlate(UserFileDO)
        .exists()
    )
    conditions: list[ColumnElement[bool]] = [~any_task_exists]

    for module in task_graph.for_entity_type(TaskEntityType.FILE).modules:
        if not task_graph.is_effectively_enabled(module.task_type):
            continue
        ancestor_failed = _has_failed_ancestor(
            task_graph, module.task_type, TaskEntityType.FILE, UserFileDO
        )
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
                task_exists = task_exists.where(
                    or_(
                        SystemTaskDO.status != ProcessingStatus.COMPLETED,
                        SystemTaskDO.data == module.version,
                    )
                )
            missing_cond: ColumnElement[bool] = ~task_exists.correlate(
                UserFileDO
            ).exists()
            if ancestor_failed is not None:
                missing_cond = and_(~ancestor_failed, missing_cond)
            conditions.append(and_(kind_cond, missing_cond))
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
                    or_(
                        SystemTaskDO.status != ProcessingStatus.COMPLETED,
                        SystemTaskDO.data == module.version,
                    )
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
            if ancestor_failed is not None:
                page_missing_exists = and_(~ancestor_failed, page_missing_exists)
            conditions.append(and_(kind_cond, page_missing_exists))

    return conditions


async def find_missing_file_work_items(
    session_manager: DatabaseSessionManager,
    file_service: FileService,
    task_graph: TaskGraph,
    *,
    enable_pdf_processing: bool = False,
    enable_image_processing: bool = True,
    image_include_patterns: Sequence[str] = (),
    image_exclude_patterns: Sequence[str] = DEFAULT_IMAGE_EXCLUDE_PATTERNS,
    user_id: int | None = None,
) -> list[ProcessorWorkItem]:
    """Find active notes, allowed standalone images, and paired PDFs (when enabled) with missing or outdated tasks."""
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
    pdf_ids = {
        (uid, file_id)
        for file_id, uid, file_name in candidates
        if file_name.lower().endswith(".pdf")
    }
    paired_pdf_keys = (
        await _existing_paired_pdf_keys(session_manager, pdf_ids)
        if pdf_ids and enable_pdf_processing
        else set()
    )
    for file_id, uid, file_name in candidates:
        lowered_name = file_name.lower()
        if lowered_name.endswith(".pdf"):
            # The name/module predicates already require a sidecar via EXISTS, but
            # re-verify per candidate batch: the sidecar may have been deleted
            # between the discovery query and this enqueue pass, and unpaired PDFs
            # must never enter background processing.
            if (uid, file_id) not in paired_pdf_keys:
                continue
        elif not lowered_name.endswith(".note"):
            full_path = await file_service.get_full_path_by_node(uid, file_id)
            if not should_process_file_path(
                full_path,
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
        missing_cond: ColumnElement[bool] = ~task_exists.correlate(SummaryDO).exists()
        ancestor_failed = _has_failed_ancestor(
            task_graph, module.task_type, TaskEntityType.SUMMARY, SummaryDO
        )
        if ancestor_failed is not None:
            missing_cond = and_(~ancestor_failed, missing_cond)
        conditions.append(missing_cond)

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

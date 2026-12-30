"""Unit tests for processor recovery and missing-work discovery queries."""

import logging
import time

import pytest
from sqlalchemy import select

from supernote.models.base import ProcessingStatus, TaskEntityType, TaskType
from supernote.server.components.processor.base import (
    ProcessorWorkItem,
    TaskGraph,
    TaskScope,
)
from supernote.server.components.processor.queries import clear_failed_tasks
from supernote.server.components.processor.recovery import (
    MAX_TASK_RETRIES,
    filter_processable_file_items,
    find_incomplete_work_items,
    find_missing_file_work_items,
    find_missing_summary_work_items,
    find_stalled_work_items,
    processable_name_filter,
)
from supernote.server.db.models.file import UserFileDO
from supernote.server.db.models.note_processing import NotePageContentDO, SystemTaskDO
from supernote.server.db.models.summary import SummaryDO
from supernote.server.db.session import DatabaseSessionManager
from supernote.server.services.file import FileService
from tests.fixtures.processor import StubProcessorModule


async def test_processable_name_filter_covers_notes_images_and_paired_pdfs(
    session_manager: DatabaseSessionManager,
) -> None:
    """Notes/images always match; PDFs match only with `include_pdfs` and a sidecar."""
    async with session_manager.session() as session:
        session.add_all(
            [
                UserFileDO(
                    id=290,
                    user_id=1,
                    directory_id=10,
                    file_name="paired.pdf",
                    is_active="Y",
                    is_folder="N",
                ),
                UserFileDO(
                    id=291,
                    user_id=1,
                    directory_id=10,
                    file_name="paired.pdf.mark",
                    is_active="Y",
                    is_folder="N",
                ),
                UserFileDO(
                    id=292,
                    user_id=1,
                    directory_id=11,
                    file_name="unpaired.pdf",
                    is_active="Y",
                    is_folder="N",
                ),
                UserFileDO(
                    id=293,
                    user_id=1,
                    directory_id=11,
                    file_name="diagram.png",
                    is_active="Y",
                    is_folder="N",
                ),
            ]
        )
        await session.commit()

        pdf_rows = (
            (
                await session.execute(
                    select(UserFileDO.id).where(
                        processable_name_filter(True, include_pdfs=True)
                    )
                )
            )
            .scalars()
            .all()
        )
        no_pdf_rows = (
            (
                await session.execute(
                    select(UserFileDO.id).where(processable_name_filter(True))
                )
            )
            .scalars()
            .all()
        )

    # Paired PDF 290 matches with `include_pdfs`; unpaired PDF 292 never does.
    assert 293 in pdf_rows
    assert 290 in pdf_rows
    assert 291 not in pdf_rows
    assert 292 not in pdf_rows
    # Without `include_pdfs`, no PDFs match at all.
    assert 290 not in no_pdf_rows
    assert 292 not in no_pdf_rows
    assert 293 in no_pdf_rows


async def test_find_incomplete_work_items_skips_completed_and_unknown_entity_types(
    session_manager: DatabaseSessionManager,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify incomplete discovery deduplicates entities and skips completed or unknown rows."""
    now_ms = int(time.time() * 1000)
    async with session_manager.session() as session:
        session.add_all(
            [
                SystemTaskDO(
                    user_id=1,
                    entity_type=TaskEntityType.FILE.value,
                    entity_id=101,
                    task_type=TaskType.OCR_EXTRACTION,
                    key="page_p1",
                    status=ProcessingStatus.PENDING,
                    update_time=now_ms,
                ),
                SystemTaskDO(
                    user_id=1,
                    entity_type=TaskEntityType.FILE.value,
                    entity_id=101,
                    task_type=TaskType.PNG_CONVERSION,
                    key="page_p1",
                    status=ProcessingStatus.PROCESSING,
                    update_time=now_ms,
                ),
                SystemTaskDO(
                    user_id=1,
                    entity_type=TaskEntityType.FILE.value,
                    entity_id=102,
                    task_type=TaskType.PAGE_HASHING,
                    key="global",
                    status=ProcessingStatus.COMPLETED,
                    update_time=now_ms,
                ),
                SystemTaskDO(
                    user_id=2,
                    entity_type="UNKNOWN_ENTITY",
                    entity_id=999,
                    task_type=TaskType.OCR_EXTRACTION,
                    key="global",
                    status=ProcessingStatus.PENDING,
                    update_time=now_ms,
                ),
            ]
        )
        await session.commit()

    with caplog.at_level(logging.WARNING):
        items = await find_incomplete_work_items(session_manager)

    assert items == [ProcessorWorkItem(TaskEntityType.FILE, 1, 101)]
    assert "unknown entity_type='UNKNOWN_ENTITY'" in caplog.text


async def test_find_stalled_work_items_respects_threshold(
    session_manager: DatabaseSessionManager,
) -> None:
    """Verify stalled discovery returns only incomplete items older than the cutoff."""
    now_ms = int(time.time() * 1000)
    old_ms = now_ms - 600_000
    async with session_manager.session() as session:
        session.add_all(
            [
                SystemTaskDO(
                    user_id=1,
                    entity_type=TaskEntityType.FILE.value,
                    entity_id=201,
                    task_type=TaskType.OCR_EXTRACTION,
                    key="page_p1",
                    status=ProcessingStatus.PROCESSING,
                    update_time=old_ms,
                ),
                SystemTaskDO(
                    user_id=1,
                    entity_type=TaskEntityType.FILE.value,
                    entity_id=202,
                    task_type=TaskType.OCR_EXTRACTION,
                    key="page_p1",
                    status=ProcessingStatus.PROCESSING,
                    update_time=now_ms,
                ),
                SystemTaskDO(
                    user_id=1,
                    entity_type=TaskEntityType.FILE.value,
                    entity_id=203,
                    task_type=TaskType.OCR_EXTRACTION,
                    key="page_p1",
                    status=ProcessingStatus.COMPLETED,
                    update_time=old_ms,
                ),
            ]
        )
        await session.commit()

    items = await find_stalled_work_items(session_manager, stale_after_seconds=300)

    assert items == [ProcessorWorkItem(TaskEntityType.FILE, 1, 201)]


async def test_find_missing_file_work_items_skips_images_for_note_only_page_module(
    session_manager: DatabaseSessionManager,
    file_service: FileService,
) -> None:
    """Verify page-scoped note-only modules backfill `.note` files without re-queuing images."""
    now_ms = int(time.time() * 1000)
    async with session_manager.session() as session:
        session.add_all(
            [
                UserFileDO(
                    id=301,
                    user_id=1,
                    directory_id=0,
                    file_name="notebook.note",
                    storage_key="k301",
                    is_active="Y",
                    is_folder="N",
                ),
                NotePageContentDO(
                    file_id=301,
                    page_index=0,
                    page_id="p1",
                    content_hash="h1",
                ),
                SystemTaskDO(
                    user_id=1,
                    entity_type=TaskEntityType.FILE.value,
                    entity_id=301,
                    task_type=TaskType.PAGE_HASHING,
                    key="global",
                    status=ProcessingStatus.COMPLETED,
                    update_time=now_ms,
                ),
                UserFileDO(
                    id=302,
                    user_id=1,
                    directory_id=0,
                    file_name="diagram.png",
                    storage_key="k302",
                    is_active="Y",
                    is_folder="N",
                ),
                NotePageContentDO(
                    file_id=302,
                    page_index=0,
                    page_id="img1",
                    content_hash="h2",
                ),
                SystemTaskDO(
                    user_id=1,
                    entity_type=TaskEntityType.FILE.value,
                    entity_id=302,
                    task_type=TaskType.PAGE_HASHING,
                    key="global",
                    status=ProcessingStatus.COMPLETED,
                    update_time=now_ms,
                ),
            ]
        )
        await session.commit()

    graph = TaskGraph.build(
        [
            StubProcessorModule(
                TaskType.PNG_CONVERSION,
                name="NoteOnlyPageModule",
                scope=TaskScope.PAGE,
                supports_standalone_images=False,
            )
        ]
    )
    items = await find_missing_file_work_items(
        session_manager,
        file_service,
        graph,
        enable_image_processing=True,
        user_id=1,
    )

    assert items == [ProcessorWorkItem(TaskEntityType.FILE, 1, 301)]


async def test_find_missing_summary_work_items_returns_empty_without_summary_modules(
    session_manager: DatabaseSessionManager,
) -> None:
    """Verify summary discovery returns empty when no summary modules are registered."""
    items = await find_missing_summary_work_items(session_manager, TaskGraph.empty())
    assert items == []


async def test_incomplete_and_stalled_work_items_exclude_exhausted_failed_tasks(
    session_manager: DatabaseSessionManager,
) -> None:
    """Verify FAILED tasks at or above max_retries are excluded while PROCESSING tasks stay eligible."""
    old_ms = int(time.time() * 1000) - 600_000
    async with session_manager.session() as session:
        session.add_all(
            [
                UserFileDO(
                    id=402,
                    user_id=1,
                    directory_id=0,
                    file_name="exhausted.note",
                    storage_key="k402",
                    is_active="Y",
                    is_folder="N",
                ),
                SystemTaskDO(
                    user_id=1,
                    entity_type=TaskEntityType.FILE.value,
                    entity_id=401,
                    task_type=TaskType.OCR_EXTRACTION,
                    key="page_p1",
                    status=ProcessingStatus.FAILED,
                    retry_count=MAX_TASK_RETRIES - 1,
                    update_time=old_ms,
                ),
                SystemTaskDO(
                    user_id=1,
                    entity_type=TaskEntityType.FILE.value,
                    entity_id=402,
                    task_type=TaskType.OCR_EXTRACTION,
                    key="page_p1",
                    status=ProcessingStatus.FAILED,
                    retry_count=MAX_TASK_RETRIES,
                    update_time=old_ms,
                ),
                SystemTaskDO(
                    user_id=1,
                    entity_type=TaskEntityType.FILE.value,
                    entity_id=403,
                    task_type=TaskType.OCR_EXTRACTION,
                    key="page_p1",
                    status=ProcessingStatus.FAILED,
                    retry_count=MAX_TASK_RETRIES + 2,
                    update_time=old_ms,
                ),
                SystemTaskDO(
                    user_id=1,
                    entity_type=TaskEntityType.FILE.value,
                    entity_id=404,
                    task_type=TaskType.OCR_EXTRACTION,
                    key="page_p1",
                    status=ProcessingStatus.PROCESSING,
                    retry_count=MAX_TASK_RETRIES,
                    update_time=old_ms,
                ),
            ]
        )
        await session.commit()

    expected_default = {
        ProcessorWorkItem(TaskEntityType.FILE, 1, 401),
        ProcessorWorkItem(TaskEntityType.FILE, 1, 404),
    }
    assert set(await find_incomplete_work_items(session_manager)) == expected_default
    assert (
        set(await find_stalled_work_items(session_manager, stale_after_seconds=300))
        == expected_default
    )

    # Custom max_retries override filters out entity 401 (retry_count == 4 >= 2) while keeping PROCESSING 404.
    assert await find_incomplete_work_items(session_manager, max_retries=2) == [
        ProcessorWorkItem(TaskEntityType.FILE, 1, 404)
    ]
    assert await find_stalled_work_items(
        session_manager, stale_after_seconds=300, max_retries=2
    ) == [ProcessorWorkItem(TaskEntityType.FILE, 1, 404)]

    # Manual retry clears exhausted FAILED tasks so the file can be retried explicitly.
    retried_files, _ = await clear_failed_tasks(session_manager, user_id=1, file_id=402)
    assert retried_files == [402]


async def test_find_missing_file_work_items_skips_failed_and_processing_versioned_tasks(
    session_manager: DatabaseSessionManager,
    file_service: FileService,
) -> None:
    """Verify missing-file discovery skips FAILED/PROCESSING versioned tasks and still backfills stale versions."""
    now_ms = int(time.time() * 1000)
    async with session_manager.session() as session:
        session.add_all(
            [
                # 501: FILE-scoped versioned task FAILED (downstream modules missing) -> skip.
                UserFileDO(
                    id=501,
                    user_id=1,
                    directory_id=0,
                    file_name="corrupt.note",
                    storage_key="k501",
                    is_active="Y",
                    is_folder="N",
                ),
                SystemTaskDO(
                    user_id=1,
                    entity_type=TaskEntityType.FILE.value,
                    entity_id=501,
                    task_type=TaskType.PAGE_HASHING,
                    key="global",
                    status=ProcessingStatus.FAILED,
                    data=None,
                    retry_count=MAX_TASK_RETRIES,
                    update_time=now_ms,
                ),
                # 502: PAGE-scoped versioned task FAILED (downstream page/file modules missing) -> skip.
                UserFileDO(
                    id=502,
                    user_id=1,
                    directory_id=0,
                    file_name="bad_page.note",
                    storage_key="k502",
                    is_active="Y",
                    is_folder="N",
                ),
                NotePageContentDO(
                    file_id=502, page_index=0, page_id="p1", content_hash="h1"
                ),
                SystemTaskDO(
                    user_id=1,
                    entity_type=TaskEntityType.FILE.value,
                    entity_id=502,
                    task_type=TaskType.PAGE_HASHING,
                    key="global",
                    status=ProcessingStatus.COMPLETED,
                    data="v3",
                    update_time=now_ms,
                ),
                SystemTaskDO(
                    user_id=1,
                    entity_type=TaskEntityType.FILE.value,
                    entity_id=502,
                    task_type=TaskType.PNG_CONVERSION,
                    key="page_p1",
                    status=ProcessingStatus.FAILED,
                    data=None,
                    retry_count=MAX_TASK_RETRIES,
                    update_time=now_ms,
                ),
                # 503: Versioned task currently PROCESSING (data=None), others COMPLETED -> skip.
                UserFileDO(
                    id=503,
                    user_id=1,
                    directory_id=0,
                    file_name="in_progress.note",
                    storage_key="k503",
                    is_active="Y",
                    is_folder="N",
                ),
                NotePageContentDO(
                    file_id=503, page_index=0, page_id="p1", content_hash="h1"
                ),
                SystemTaskDO(
                    user_id=1,
                    entity_type=TaskEntityType.FILE.value,
                    entity_id=503,
                    task_type=TaskType.PAGE_HASHING,
                    key="global",
                    status=ProcessingStatus.COMPLETED,
                    data="v3",
                    update_time=now_ms,
                ),
                SystemTaskDO(
                    user_id=1,
                    entity_type=TaskEntityType.FILE.value,
                    entity_id=503,
                    task_type=TaskType.PNG_CONVERSION,
                    key="page_p1",
                    status=ProcessingStatus.PROCESSING,
                    data=None,
                    update_time=now_ms,
                ),
                SystemTaskDO(
                    user_id=1,
                    entity_type=TaskEntityType.FILE.value,
                    entity_id=503,
                    task_type=TaskType.SUMMARY_GENERATION,
                    key="global",
                    status=ProcessingStatus.COMPLETED,
                    data="v1",
                    update_time=now_ms,
                ),
                # 504: Completed with outdated version -> MUST be returned for backfill.
                UserFileDO(
                    id=504,
                    user_id=1,
                    directory_id=0,
                    file_name="stale.note",
                    storage_key="k504",
                    is_active="Y",
                    is_folder="N",
                ),
                NotePageContentDO(
                    file_id=504, page_index=0, page_id="p1", content_hash="h1"
                ),
                SystemTaskDO(
                    user_id=1,
                    entity_type=TaskEntityType.FILE.value,
                    entity_id=504,
                    task_type=TaskType.PAGE_HASHING,
                    key="global",
                    status=ProcessingStatus.COMPLETED,
                    data="v2",
                    update_time=now_ms,
                ),
                SystemTaskDO(
                    user_id=1,
                    entity_type=TaskEntityType.FILE.value,
                    entity_id=504,
                    task_type=TaskType.PNG_CONVERSION,
                    key="page_p1",
                    status=ProcessingStatus.COMPLETED,
                    data="v2",
                    update_time=now_ms,
                ),
                SystemTaskDO(
                    user_id=1,
                    entity_type=TaskEntityType.FILE.value,
                    entity_id=504,
                    task_type=TaskType.SUMMARY_GENERATION,
                    key="global",
                    status=ProcessingStatus.COMPLETED,
                    data="v1",
                    update_time=now_ms,
                ),
                # 505: Root PAGE_HASHING cleared (e.g. deferred sync update) while downstream
                # PNG_CONVERSION is FAILED -> MUST still be returned so sync re-hashes the file.
                UserFileDO(
                    id=505,
                    user_id=1,
                    directory_id=0,
                    file_name="synced_after_fail.note",
                    storage_key="k505",
                    is_active="Y",
                    is_folder="N",
                ),
                NotePageContentDO(
                    file_id=505, page_index=0, page_id="p1", content_hash="h1"
                ),
                SystemTaskDO(
                    user_id=1,
                    entity_type=TaskEntityType.FILE.value,
                    entity_id=505,
                    task_type=TaskType.PNG_CONVERSION,
                    key="page_p1",
                    status=ProcessingStatus.FAILED,
                    data=None,
                    retry_count=MAX_TASK_RETRIES,
                    update_time=now_ms,
                ),
            ]
        )
        await session.commit()

    graph = TaskGraph.build(
        [
            StubProcessorModule(
                TaskType.PAGE_HASHING, scope=TaskScope.FILE, version="v3"
            ),
            StubProcessorModule(
                TaskType.PNG_CONVERSION,
                scope=TaskScope.PAGE,
                depends_on=(TaskType.PAGE_HASHING,),
                version="v2",
            ),
            StubProcessorModule(
                TaskType.SUMMARY_GENERATION,
                scope=TaskScope.FILE,
                depends_on=(TaskType.PNG_CONVERSION,),
                version="v1",
            ),
        ]
    )
    items = await find_missing_file_work_items(
        session_manager, file_service, graph, user_id=1
    )

    assert set(items) == {
        ProcessorWorkItem(TaskEntityType.FILE, 1, 504),
        ProcessorWorkItem(TaskEntityType.FILE, 1, 505),
    }


async def test_find_missing_summary_work_items_skips_failed_and_backfills_stale_version(
    session_manager: DatabaseSessionManager,
) -> None:
    """Verify summary missing-work discovery skips entities with FAILED tasks and backfills stale versions."""
    now_ms = int(time.time() * 1000)
    async with session_manager.session() as session:
        session.add_all(
            [
                SummaryDO(
                    id=601,
                    user_id=1,
                    unique_identifier="sum-failed",
                    content="Failed digest",
                    handwrite_inner_name="a.mark",
                    handwrite_md5="aaa",
                    is_summary_group=False,
                    is_deleted=False,
                ),
                SystemTaskDO(
                    user_id=1,
                    entity_type=TaskEntityType.SUMMARY.value,
                    entity_id=601,
                    task_type=TaskType.SUMMARY_OCR,
                    key="global",
                    status=ProcessingStatus.FAILED,
                    data=None,
                    retry_count=MAX_TASK_RETRIES,
                    update_time=now_ms,
                ),
                SummaryDO(
                    id=602,
                    user_id=1,
                    unique_identifier="sum-stale",
                    content="Stale digest",
                    handwrite_inner_name="b.mark",
                    handwrite_md5="bbb",
                    is_summary_group=False,
                    is_deleted=False,
                ),
                SystemTaskDO(
                    user_id=1,
                    entity_type=TaskEntityType.SUMMARY.value,
                    entity_id=602,
                    task_type=TaskType.SUMMARY_OCR,
                    key="global",
                    status=ProcessingStatus.COMPLETED,
                    data="v1",
                    update_time=now_ms,
                ),
            ]
        )
        await session.commit()

    graph = TaskGraph.build(
        [
            StubProcessorModule(
                TaskType.SUMMARY_OCR,
                entity_type=TaskEntityType.SUMMARY,
                version="v2",
            ),
            StubProcessorModule(
                "SUMMARY_POST",
                entity_type=TaskEntityType.SUMMARY,
                depends_on=(TaskType.SUMMARY_OCR,),
            ),
        ]
    )
    items = await find_missing_summary_work_items(session_manager, graph, user_id=1)

    assert items == [ProcessorWorkItem(TaskEntityType.SUMMARY, 1, 602)]


async def test_find_missing_file_work_items_gates_pdfs_and_module_kinds(
    session_manager: DatabaseSessionManager,
    file_service: FileService,
) -> None:
    """Verify discovery picks up only paired PDFs when enabled and honors `supports_standalone_images`."""
    now_ms = int(time.time() * 1000)
    async with session_manager.session() as session:
        session.add_all(
            [
                UserFileDO(
                    id=311,
                    user_id=1,
                    directory_id=0,
                    file_name="notes.note",
                    storage_key="k311",
                    is_active="Y",
                    is_folder="N",
                ),
                NotePageContentDO(
                    file_id=311,
                    page_index=0,
                    page_id="p1",
                    content_hash="h1",
                ),
                SystemTaskDO(
                    user_id=1,
                    entity_type=TaskEntityType.FILE.value,
                    entity_id=311,
                    task_type=TaskType.PAGE_HASHING,
                    key="global",
                    status=ProcessingStatus.COMPLETED,
                    update_time=now_ms,
                ),
                UserFileDO(
                    id=312,
                    user_id=1,
                    directory_id=0,
                    file_name="paired.pdf",
                    storage_key="k312",
                    is_active="Y",
                    is_folder="N",
                ),
                UserFileDO(
                    id=314,
                    user_id=1,
                    directory_id=0,
                    file_name="solo.pdf",
                    storage_key="k314",
                    is_active="Y",
                    is_folder="N",
                ),
                UserFileDO(
                    id=313,
                    user_id=1,
                    directory_id=0,
                    file_name="paired.pdf.mark",
                    storage_key="k313",
                    is_active="Y",
                    is_folder="N",
                ),
                NotePageContentDO(
                    file_id=312,
                    page_index=0,
                    page_id="pdf1",
                    content_hash="h2",
                ),
                SystemTaskDO(
                    user_id=1,
                    entity_type=TaskEntityType.FILE.value,
                    entity_id=312,
                    task_type=TaskType.PAGE_HASHING,
                    key="global",
                    status=ProcessingStatus.COMPLETED,
                    update_time=now_ms,
                ),
            ]
        )
        await session.commit()

    ai_graph = TaskGraph.build(
        [
            StubProcessorModule(
                TaskType.PNG_CONVERSION,
                name="AiPageModule",
                scope=TaskScope.PAGE,
                supports_standalone_images=False,
            ),
            StubProcessorModule(
                TaskType.OCR_EXTRACTION,
                name="AiNoteOnlyModule",
                scope=TaskScope.PAGE,
                supports_standalone_images=False,
            ),
        ]
    )

    # Toggle disabled: no PDFs are discovered at all — paired or unpaired.
    # Notes with a completed PAGE_HASHING row but a missing page task still
    # surface via the graph.
    disabled_items = await find_missing_file_work_items(
        session_manager,
        file_service,
        ai_graph,
        enable_pdf_processing=False,
        user_id=1,
    )
    assert ProcessorWorkItem(TaskEntityType.FILE, 1, 312) not in disabled_items
    assert all(item.entity_id != 314 for item in disabled_items)

    # Toggle enabled: the paired PDF (312 + sidecar 313) is discovered so its
    # missing page task gets backfilled; the unpaired PDF (314) never is, and
    # the note still surfaces.
    enabled_items = await find_missing_file_work_items(
        session_manager,
        file_service,
        ai_graph,
        enable_pdf_processing=True,
        user_id=1,
    )
    assert ProcessorWorkItem(TaskEntityType.FILE, 1, 312) in enabled_items
    assert all(item.entity_id != 314 for item in enabled_items)
    assert ProcessorWorkItem(TaskEntityType.FILE, 1, 311) in enabled_items

    # Image-supporting modules still pick up standalone images; notes with no
    # tasks are discovered regardless of the toggle.
    image_graph = TaskGraph.build(
        [
            StubProcessorModule(
                TaskType.PNG_CONVERSION,
                name="ImagePageModule",
                scope=TaskScope.PAGE,
            )
        ]
    )
    image_items = await find_missing_file_work_items(
        session_manager,
        file_service,
        image_graph,
        enable_pdf_processing=True,
        user_id=1,
    )
    assert ProcessorWorkItem(TaskEntityType.FILE, 1, 311) in image_items
    assert all(item.entity_id != 314 for item in image_items)


async def test_filter_processable_file_items_gates_pdfs_only(
    session_manager: DatabaseSessionManager,
) -> None:
    """Verify recovery filtering keeps notes, images and paired PDFs but drops unpaired ones."""
    async with session_manager.session() as session:
        session.add_all(
            [
                UserFileDO(
                    id=401,
                    user_id=1,
                    directory_id=0,
                    file_name="note.note",
                    is_active="Y",
                    is_folder="N",
                ),
                UserFileDO(
                    id=402,
                    user_id=1,
                    directory_id=0,
                    file_name="diagram.png",
                    is_active="Y",
                    is_folder="N",
                ),
                # Paired PDF: sidecar present in the same directory.
                UserFileDO(
                    id=403,
                    user_id=1,
                    directory_id=0,
                    file_name="paired.pdf",
                    is_active="Y",
                    is_folder="N",
                ),
                UserFileDO(
                    id=404,
                    user_id=1,
                    directory_id=0,
                    file_name="paired.pdf.mark",
                    is_active="Y",
                    is_folder="N",
                ),
                # Unpaired PDF: no sidecar.
                UserFileDO(
                    id=405,
                    user_id=1,
                    directory_id=0,
                    file_name="lonely.pdf",
                    is_active="Y",
                    is_folder="N",
                ),
                # Sidecar in a *different* directory does not pair with 406.
                UserFileDO(
                    id=406,
                    user_id=1,
                    directory_id=7,
                    file_name="moved.pdf",
                    is_active="Y",
                    is_folder="N",
                ),
                UserFileDO(
                    id=407,
                    user_id=1,
                    directory_id=0,
                    file_name="moved.pdf.mark",
                    is_active="Y",
                    is_folder="N",
                ),
            ]
        )
        await session.commit()

    items = [
        ProcessorWorkItem(TaskEntityType.FILE, 1, fid)
        for fid in (401, 402, 403, 405, 406)
    ]
    # 999 has no VFS row and must pass through for the DAG to handle.
    items.append(ProcessorWorkItem(TaskEntityType.FILE, 1, 999))
    items.append(ProcessorWorkItem(TaskEntityType.SUMMARY, 1, 1))

    kept = await filter_processable_file_items(
        session_manager, items, enable_pdf_processing=True
    )
    assert {item.entity_id for item in kept} == {401, 402, 403, 999, 1}


async def test_filter_processable_file_items_drops_all_pdfs_when_disabled(
    session_manager: DatabaseSessionManager,
) -> None:
    """Verify `enable_pdf_processing=False` drops paired PDFs too, keeping non-PDF work."""
    async with session_manager.session() as session:
        session.add_all(
            [
                UserFileDO(
                    id=411,
                    user_id=1,
                    directory_id=0,
                    file_name="note.note",
                    is_active="Y",
                    is_folder="N",
                ),
                UserFileDO(
                    id=412,
                    user_id=1,
                    directory_id=0,
                    file_name="paired.pdf",
                    is_active="Y",
                    is_folder="N",
                ),
                UserFileDO(
                    id=413,
                    user_id=1,
                    directory_id=0,
                    file_name="paired.pdf.mark",
                    is_active="Y",
                    is_folder="N",
                ),
            ]
        )
        await session.commit()

    items = [ProcessorWorkItem(TaskEntityType.FILE, 1, fid) for fid in (411, 412)]
    kept = await filter_processable_file_items(
        session_manager, items, enable_pdf_processing=False
    )
    assert {item.entity_id for item in kept} == {411}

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
from supernote.server.components.processor.recovery import (
    find_incomplete_work_items,
    find_missing_file_work_items,
    find_missing_summary_work_items,
    find_stalled_work_items,
    processable_name_filter,
)
from supernote.server.db.models.file import UserFileDO
from supernote.server.db.models.note_processing import NotePageContentDO, SystemTaskDO
from supernote.server.db.session import DatabaseSessionManager
from supernote.server.services.file import FileService
from tests.fixtures.processor import StubProcessorModule


async def test_processable_name_filter_includes_only_paired_pdfs(
    session_manager: DatabaseSessionManager,
) -> None:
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
            ]
        )
        await session.commit()

        rows = (
            (
                await session.execute(
                    select(UserFileDO.id).where(processable_name_filter(False))
                )
            )
            .scalars()
            .all()
        )

    assert 290 in rows
    assert 292 not in rows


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


async def test_find_missing_file_work_items_gates_pdfs_and_module_kinds(
    session_manager: DatabaseSessionManager,
    file_service: FileService,
) -> None:
    """Verify PDF gating honors `enable_pdf_processing`, sidecar pairing, and `supports_pdfs`."""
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
                supports_pdfs=False,
                supports_standalone_images=False,
            ),
        ]
    )

    # Toggle disabled: paired PDFs must not be discovered even though a page task is missing.
    disabled_items = await find_missing_file_work_items(
        session_manager,
        file_service,
        ai_graph,
        enable_pdf_processing=False,
        user_id=1,
    )
    assert ProcessorWorkItem(TaskEntityType.FILE, 1, 312) not in disabled_items
    assert all(item.entity_id != 314 for item in disabled_items)

    # Toggle enabled: paired PDFs with missing page tasks are discovered; unpaired
    # PDFs are still excluded because background processing requires a sidecar.
    enabled_items = await find_missing_file_work_items(
        session_manager,
        file_service,
        ai_graph,
        enable_pdf_processing=True,
        user_id=1,
    )
    assert ProcessorWorkItem(TaskEntityType.FILE, 1, 312) in enabled_items
    assert all(item.entity_id != 314 for item in enabled_items)

    # `supports_pdfs=False` modules exclude the PDF even when the toggle is on.
    note_only_graph = TaskGraph.build(
        [
            StubProcessorModule(
                TaskType.OCR_EXTRACTION,
                name="NoteOnlyModule",
                scope=TaskScope.PAGE,
                supports_pdfs=False,
                supports_standalone_images=False,
            )
        ]
    )
    note_only_items = await find_missing_file_work_items(
        session_manager,
        file_service,
        note_only_graph,
        enable_pdf_processing=True,
        user_id=1,
    )
    assert ProcessorWorkItem(TaskEntityType.FILE, 1, 312) not in note_only_items

"""Unit tests for processor recovery and missing-work discovery queries."""

import logging
import time

import pytest

from supernote.models.base import ProcessingStatus, TaskEntityType, TaskType
from supernote.server.components.processor.base import (
    ProcessorModule,
    ProcessorWorkItem,
    TaskGraph,
    TaskScope,
)
from supernote.server.components.processor.recovery import (
    find_incomplete_work_items,
    find_missing_file_work_items,
    find_missing_summary_work_items,
    find_stalled_work_items,
)
from supernote.server.db.models.file import UserFileDO
from supernote.server.db.models.note_processing import NotePageContentDO, SystemTaskDO
from supernote.server.db.session import DatabaseSessionManager
from supernote.server.services.file import FileService


class _NoteOnlyPageModule(ProcessorModule):
    """Minimal page-scoped module that applies to `.note` files only."""

    @property
    def name(self) -> str:
        return "NoteOnlyPageModule"

    @property
    def task_type(self) -> str:
        return TaskType.PNG_CONVERSION

    @property
    def scope(self) -> TaskScope:
        return TaskScope.PAGE

    @property
    def supports_standalone_images(self) -> bool:
        return False

    async def process(
        self,
        file_id: int,
        session_manager: DatabaseSessionManager,
        page_index: int | None = None,
        page_id: str | None = None,
        **kwargs: object,
    ) -> None:
        return None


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

    graph = TaskGraph.build([_NoteOnlyPageModule()])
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

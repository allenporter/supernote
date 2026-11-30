"""Unit tests for `RapidLogModule` and processor-driven Rapid Logging backfill."""

from __future__ import annotations

from unittest.mock import MagicMock

from supernote.models.base import ProcessingStatus, TaskEntityType, TaskType
from supernote.server.components.ai import AiModelsUpdatedEvent
from supernote.server.components.processor import PROCESSOR_SERVICE_KEY
from supernote.server.components.processor.base import get_task
from supernote.server.components.processor.recovery import find_missing_file_work_items
from supernote.server.components.rapid_log import (
    RAPID_LOG_SERVICE_KEY,
    RapidLogDiffsRecordedEvent,
    RapidLogService,
)
from supernote.server.components.rapid_log.processor import RapidLogModule
from supernote.server.core import ServerCore
from supernote.server.db.models.file import UserFileDO
from supernote.server.db.models.note_processing import (
    NotePageContentDO,
    SystemTaskDO,
)
from supernote.server.db.session import DatabaseSessionManager
from supernote.server.events import LocalEventBus, NotePageTranscribedEvent
from supernote.server.utils.note_content import get_page_content_by_id
from tests.server.components.conftest import LoadComponents


async def test_rapid_log_module_requires_ocr_transcript(
    session_manager: DatabaseSessionManager,
) -> None:
    """RapidLogModule should not run until OCR has populated text_content."""
    service = RapidLogService(session_manager=session_manager)
    module = RapidLogModule(rapid_log_service=service)

    async with session_manager.session() as session:
        session.add(
            NotePageContentDO(
                file_id=5001,
                page_index=0,
                page_id="P1",
                text_content=None,
            )
        )
        await session.commit()

    assert (
        await module.run_if_needed(
            5001, session_manager, page_index=0, page_id="P1", user_id=101
        )
        is False
    )

    async with session_manager.session() as session:
        row = await get_page_content_by_id(session, 5001, "P1")
        assert row is not None
        row.text_content = "• Ship backfill\n"
        await session.commit()

    assert (
        await module.run_if_needed(
            5001, session_manager, page_index=0, page_id="P1", user_id=101
        )
        is True
    )


async def test_rapid_log_module_backfills_silently_and_is_idempotent(
    session_manager: DatabaseSessionManager,
) -> None:
    """Running RapidLogModule seeds f_rapid_log_diff without emitting events and skips duplicates."""
    bus = LocalEventBus()
    recorded_events: list[RapidLogDiffsRecordedEvent] = []

    async def _on_recorded(event: RapidLogDiffsRecordedEvent) -> None:
        recorded_events.append(event)

    bus.subscribe(RapidLogDiffsRecordedEvent, _on_recorded, inline=True)
    service = RapidLogService(session_manager=session_manager, event_bus=bus)
    module = RapidLogModule(rapid_log_service=service)

    async with session_manager.session() as session:
        session.add(
            NotePageContentDO(
                file_id=5001,
                page_index=0,
                page_id="P1",
                text_content="• Buy groceries\nX File taxes\n",
            )
        )
        await session.commit()

    assert (
        await module.run(5001, session_manager, page_index=0, page_id="P1", user_id=101)
        is True
    )

    # Populated f_rapid_log_diff without emitting rapid_log.diffs_recorded.
    diffs = await service.list_diffs(user_id=101, descending=False)
    assert [(d.change_type, d.kind, d.text, d.after_state) for d in diffs] == [
        ("ADDED", "TASK", "Buy groceries", "INCOMPLETE"),
        ("ADDED", "TASK", "File taxes", "COMPLETED"),
    ]
    assert recorded_events == []

    # Checkpoint recorded as COMPLETED so restart recovery skips this page.
    task = await get_task(
        session_manager,
        101,
        5001,
        TaskType.RAPID_LOG,
        "page_P1",
        entity_type=TaskEntityType.FILE,
    )
    assert task is not None
    assert task.status == ProcessingStatus.COMPLETED

    # Even if process() is invoked again directly (e.g. after admin reprocess clears task),
    # existing diffs for (user_id, file_id, page_id) prevent duplicate ADDED rows.
    await module.process(5001, session_manager, page_index=0, page_id="P1", user_id=101)
    assert len(await service.list_diffs(user_id=101)) == 2
    assert recorded_events == []


async def test_rapid_log_module_does_not_duplicate_after_live_ocr_event(
    session_manager: DatabaseSessionManager,
) -> None:
    """When live OCR emits NotePageTranscribedEvent, subsequent RapidLogModule.run is a no-op."""
    bus = LocalEventBus()
    recorded_events: list[RapidLogDiffsRecordedEvent] = []

    async def _on_recorded(event: RapidLogDiffsRecordedEvent) -> None:
        recorded_events.append(event)

    bus.subscribe(RapidLogDiffsRecordedEvent, _on_recorded, inline=True)
    service = RapidLogService(session_manager=session_manager, event_bus=bus)
    module = RapidLogModule(rapid_log_service=service)

    async with session_manager.session() as session:
        session.add(
            NotePageContentDO(
                file_id=5001,
                page_index=0,
                page_id="P1",
                text_content="• Draft RFC\n",
            )
        )
        await session.commit()

    # Live OCR fires NotePageTranscribedEvent inline -> records diff AND emits event.
    await bus.publish(
        NotePageTranscribedEvent(
            user_id=101,
            file_id=5001,
            file_path="/Note/Daily.note",
            page_id="P1",
            page_index=0,
            previous_text=None,
            text_content="• Draft RFC\n",
        )
    )
    assert len(recorded_events) == 1
    assert len(await service.list_diffs(user_id=101)) == 1

    # ProcessorService then runs RapidLogModule for the same page -> must not duplicate.
    assert (
        await module.run(5001, session_manager, page_index=0, page_id="P1", user_id=101)
        is True
    )
    assert len(recorded_events) == 1
    assert len(await service.list_diffs(user_id=101)) == 1


async def test_processor_discovery_finds_already_ocrd_pages_for_rapid_log_backfill(
    component_core: ServerCore,
    load_components: LoadComponents,
) -> None:
    """Enabling rapid_log causes ProcessorService recovery to discover already-OCR'd pages."""
    await load_components("rapid_log", start=False)
    await component_core.event_bus.publish(
        AiModelsUpdatedEvent(
            ocr_model=MagicMock(),
            summary_model=None,
            embedding_model=None,
            text_model=None,
        )
    )
    processor_service = component_core.app[PROCESSOR_SERVICE_KEY]
    rapid_log_service = component_core.app[RAPID_LOG_SERVICE_KEY]
    session_manager = component_core.session_manager

    # Seed an active .note file with OCR already completed, but no RAPID_LOG task.
    async with session_manager.session() as session:
        session.add(
            UserFileDO(
                id=7001,
                user_id=101,
                file_name="Daily.note",
                directory_id=0,
                is_folder="N",
                is_active="Y",
            )
        )
        session.add(
            NotePageContentDO(
                file_id=7001,
                page_index=0,
                page_id="P_EXISTING",
                text_content="• Existing open task\n",
            )
        )
        for module in processor_service.task_graph.for_entity_type(
            TaskEntityType.FILE
        ).modules:
            if module.task_type == TaskType.RAPID_LOG:
                continue
            key = "global" if module.scope.value == "file" else "page_P_EXISTING"
            session.add(
                SystemTaskDO(
                    user_id=101,
                    entity_type=TaskEntityType.FILE.value,
                    entity_id=7001,
                    task_type=module.task_type,
                    key=key,
                    status=ProcessingStatus.COMPLETED,
                    data=module.version,
                )
            )
        await session.commit()

    missing = await find_missing_file_work_items(
        session_manager,
        component_core.file_service,
        processor_service.task_graph,
    )
    assert any(item.entity_id == 7001 and item.user_id == 101 for item in missing)

    # Running the registered RapidLogModule backfills it and records the COMPLETED task.
    rapid_log_module = next(
        m
        for m in processor_service.task_graph.for_entity_type(
            TaskEntityType.FILE
        ).modules
        if m.task_type == TaskType.RAPID_LOG
    )
    assert (
        await rapid_log_module.run(
            7001, session_manager, page_index=0, page_id="P_EXISTING", user_id=101
        )
        is True
    )
    diffs = await rapid_log_service.list_diffs(user_id=101)
    assert [(d.change_type, d.text) for d in diffs] == [("ADDED", "Existing open task")]

    task = await get_task(
        session_manager,
        101,
        7001,
        TaskType.RAPID_LOG,
        "page_P_EXISTING",
        entity_type=TaskEntityType.FILE,
    )
    assert task is not None
    assert task.status == ProcessingStatus.COMPLETED

    # Once backfilled, recovery discovery no longer enqueues the file.
    missing_after = await find_missing_file_work_items(
        session_manager,
        component_core.file_service,
        processor_service.task_graph,
    )
    assert not any(
        item.entity_id == 7001 and item.user_id == 101 for item in missing_after
    )

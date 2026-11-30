"""Unit tests for the processor DAG execution runner."""

import asyncio

from supernote.models.base import TaskEntityType, TaskType
from supernote.server.components.processor.base import TaskGraph, TaskScope
from supernote.server.components.processor.runner import (
    collect_page_frontier,
    run_entity_dag,
    run_file_dag,
)
from supernote.server.db.models.file import UserFileDO
from supernote.server.db.session import DatabaseSessionManager
from supernote.server.events import (
    Event,
    LocalEventBus,
    NoteProcessingCompletedEvent,
    NoteProcessingFailedEvent,
)
from supernote.server.services.file import FileService
from tests.fixtures.processor import StubProcessorModule


def test_collect_page_frontier_stops_at_file_barrier() -> None:
    """Verify collect_page_frontier collects chained page stages before a file barrier."""
    hashing = StubProcessorModule(TaskType.PAGE_HASHING, scope=TaskScope.FILE)
    png = StubProcessorModule(
        TaskType.PNG_CONVERSION,
        scope=TaskScope.PAGE,
        depends_on=(TaskType.PAGE_HASHING,),
    )
    ocr = StubProcessorModule(
        TaskType.OCR_EXTRACTION,
        scope=TaskScope.PAGE,
        depends_on=(TaskType.PNG_CONVERSION,),
    )
    summary = StubProcessorModule(
        TaskType.SUMMARY_GENERATION,
        scope=TaskScope.FILE,
        depends_on=(TaskType.OCR_EXTRACTION,),
    )
    graph = TaskGraph.build([hashing, png, ocr, summary])

    frontier = collect_page_frontier(graph, completed={TaskType.PAGE_HASHING})
    assert [m.task_type for m in frontier] == [
        TaskType.PNG_CONVERSION,
        TaskType.OCR_EXTRACTION,
    ]


async def test_run_entity_dag_handles_empty_and_dependency_failure(
    session_manager: DatabaseSessionManager,
) -> None:
    """Verify non-file entity DAG skips downstream stages after an upstream failure."""
    assert (
        await run_entity_dag(
            TaskEntityType.SUMMARY,
            1,
            user_id=1,
            task_graph=TaskGraph.empty(),
            session_manager=session_manager,
        )
        is True
    )

    first = StubProcessorModule(
        "SUMMARY_STEP_1",
        entity_type=TaskEntityType.SUMMARY,
        should_fail=True,
    )
    second = StubProcessorModule(
        "SUMMARY_STEP_2",
        entity_type=TaskEntityType.SUMMARY,
        depends_on=("SUMMARY_STEP_1",),
    )
    graph = TaskGraph.build([first, second])

    assert (
        await run_entity_dag(
            TaskEntityType.SUMMARY,
            42,
            user_id=1,
            task_graph=graph,
            session_manager=session_manager,
            task_types=(),
        )
        is True
    )

    ok = await run_entity_dag(
        TaskEntityType.SUMMARY,
        42,
        user_id=1,
        task_graph=graph,
        session_manager=session_manager,
    )
    assert ok is False
    assert first.calls == [(42, None, None)]
    assert second.calls == []


async def test_run_file_dag_empty_graph_and_empty_subset(
    session_manager: DatabaseSessionManager,
    file_service: FileService,
) -> None:
    """Verify run_file_dag returns False on empty graph and True on empty requested subset."""
    event_bus = LocalEventBus()
    assert (
        await run_file_dag(
            1,
            user_id=1,
            task_graph=TaskGraph.empty(),
            session_manager=session_manager,
            file_service=file_service,
            event_bus=event_bus,
            page_concurrency=2,
        )
        is False
    )

    graph = TaskGraph.build([StubProcessorModule(TaskType.PAGE_HASHING)])
    assert (
        await run_file_dag(
            1,
            user_id=1,
            task_graph=graph,
            session_manager=session_manager,
            file_service=file_service,
            event_bus=event_bus,
            page_concurrency=2,
            task_types=(),
        )
        is True
    )


async def test_run_file_dag_failed_root_skips_page_frontier_and_emits_failure(
    session_manager: DatabaseSessionManager,
    file_service: FileService,
) -> None:
    """Verify a failing root FILE stage skips dependent PAGE stages and publishes a failure event."""
    async with session_manager.session() as session:
        session.add(
            UserFileDO(
                id=777,
                user_id=1,
                directory_id=0,
                file_name="empty.note",
                storage_key="k777",
                is_active="Y",
                is_folder="N",
            )
        )
        await session.commit()

    event_bus = LocalEventBus()
    failed_events: list[NoteProcessingFailedEvent] = []
    completed_events: list[NoteProcessingCompletedEvent] = []

    async def on_failed(event: Event) -> None:
        if isinstance(event, NoteProcessingFailedEvent):
            failed_events.append(event)

    async def on_completed(event: Event) -> None:
        if isinstance(event, NoteProcessingCompletedEvent):
            completed_events.append(event)

    event_bus.subscribe(NoteProcessingFailedEvent, on_failed)
    event_bus.subscribe(NoteProcessingCompletedEvent, on_completed)

    failing_root = StubProcessorModule(TaskType.PAGE_HASHING, should_fail=True)
    dependent_page = StubProcessorModule(
        TaskType.PNG_CONVERSION,
        scope=TaskScope.PAGE,
        depends_on=(TaskType.PAGE_HASHING,),
    )
    ok = await run_file_dag(
        777,
        user_id=1,
        task_graph=TaskGraph.build([failing_root, dependent_page]),
        session_manager=session_manager,
        file_service=file_service,
        event_bus=event_bus,
        page_concurrency=2,
    )
    assert ok is False
    assert dependent_page.calls == []
    await asyncio.sleep(0)
    assert len(failed_events) == 1
    assert failed_events[0].module_name == failing_root.name
    assert completed_events == []


async def test_run_file_dag_zero_page_file_skips_page_stages_and_emits_completed(
    session_manager: DatabaseSessionManager,
    file_service: FileService,
) -> None:
    """Verify a 0-page file skips page stages cleanly and publishes a completion event."""
    async with session_manager.session() as session:
        session.add(
            UserFileDO(
                id=778,
                user_id=1,
                directory_id=0,
                file_name="blank.note",
                storage_key="k778",
                is_active="Y",
                is_folder="N",
            )
        )
        await session.commit()

    event_bus = LocalEventBus()
    completed_events: list[NoteProcessingCompletedEvent] = []

    async def on_completed(event: Event) -> None:
        if isinstance(event, NoteProcessingCompletedEvent):
            completed_events.append(event)

    event_bus.subscribe(NoteProcessingCompletedEvent, on_completed)

    ok_root = StubProcessorModule(TaskType.PAGE_HASHING)
    page_stage = StubProcessorModule(
        TaskType.PNG_CONVERSION,
        scope=TaskScope.PAGE,
        depends_on=(TaskType.PAGE_HASHING,),
    )
    ok = await run_file_dag(
        778,
        user_id=1,
        task_graph=TaskGraph.build([ok_root, page_stage]),
        session_manager=session_manager,
        file_service=file_service,
        event_bus=event_bus,
        page_concurrency=2,
    )
    assert ok is True
    assert page_stage.calls == []
    await asyncio.sleep(0)
    assert len(completed_events) == 1
    assert completed_events[0].file_id == 778

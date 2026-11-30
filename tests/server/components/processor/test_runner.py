"""Unit tests for the processor DAG execution runner."""

import asyncio

from supernote.models.base import TaskEntityType, TaskType
from supernote.server.components.processor.base import (
    ProcessorModule,
    TaskGraph,
    TaskScope,
)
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


class _StubModule(ProcessorModule):
    """Configurable test module recording invocations and optionally failing."""

    def __init__(
        self,
        task_type: str,
        *,
        scope: TaskScope = TaskScope.FILE,
        entity_type: TaskEntityType = TaskEntityType.FILE,
        depends_on: tuple[str, ...] = (),
        should_fail: bool = False,
    ) -> None:
        self._task_type = task_type
        self._scope = scope
        self._entity_type = entity_type
        self._depends_on = depends_on
        self._should_fail = should_fail
        self.calls: list[tuple[int, int | None, str | None]] = []

    @property
    def name(self) -> str:
        return f"Stub_{self._task_type}"

    @property
    def task_type(self) -> str:
        return self._task_type

    @property
    def scope(self) -> TaskScope:
        return self._scope

    @property
    def entity_type(self) -> TaskEntityType:
        return self._entity_type

    @property
    def depends_on(self) -> tuple[str, ...]:
        return self._depends_on

    async def process(
        self,
        file_id: int,
        session_manager: DatabaseSessionManager,
        page_index: int | None = None,
        page_id: str | None = None,
        **kwargs: object,
    ) -> None:
        self.calls.append((file_id, page_index, page_id))
        if self._should_fail:
            raise RuntimeError(f"{self.name} boom")


def test_collect_page_frontier_stops_at_file_barrier() -> None:
    """Verify collect_page_frontier collects chained page stages before a file barrier."""
    hashing = _StubModule(TaskType.PAGE_HASHING, scope=TaskScope.FILE)
    png = _StubModule(
        TaskType.PNG_CONVERSION,
        scope=TaskScope.PAGE,
        depends_on=(TaskType.PAGE_HASHING,),
    )
    ocr = _StubModule(
        TaskType.OCR_EXTRACTION,
        scope=TaskScope.PAGE,
        depends_on=(TaskType.PNG_CONVERSION,),
    )
    summary = _StubModule(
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

    first = _StubModule(
        "SUMMARY_STEP_1",
        entity_type=TaskEntityType.SUMMARY,
        should_fail=True,
    )
    second = _StubModule(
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

    graph = TaskGraph.build([_StubModule(TaskType.PAGE_HASHING)])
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


async def test_run_file_dag_publishes_failure_and_handles_zero_page_file(
    session_manager: DatabaseSessionManager,
    file_service: FileService,
) -> None:
    """Verify failed root skips page frontier and zero-page files complete cleanly."""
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

    # Failing root FILE module skips dependent PAGE frontier and emits failure event.
    failing_root = _StubModule(TaskType.PAGE_HASHING, should_fail=True)
    dependent_page = _StubModule(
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

    # Succeeding root FILE module on a 0-page file skips page stages and emits completion.
    ok_root = _StubModule(TaskType.PAGE_HASHING)
    page_stage = _StubModule(
        TaskType.PNG_CONVERSION,
        scope=TaskScope.PAGE,
        depends_on=(TaskType.PAGE_HASHING,),
    )
    ok2 = await run_file_dag(
        777,
        user_id=1,
        task_graph=TaskGraph.build([ok_root, page_stage]),
        session_manager=session_manager,
        file_service=file_service,
        event_bus=event_bus,
        page_concurrency=2,
    )
    assert ok2 is True
    assert page_stage.calls == []
    await asyncio.sleep(0)
    assert len(completed_events) == 1
    assert completed_events[0].file_id == 777

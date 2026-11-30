"""Unit tests for processor task inspection, status aggregation, and checkpoint queries."""

import logging
import time

import pytest
from sqlalchemy import select

from supernote.models.base import ProcessingStatus, TaskEntityType, TaskType
from supernote.server.components.processor.base import (
    ProcessorModule,
    ProcessorWorkItem,
    TaskGraph,
    TaskScope,
)
from supernote.server.components.processor.queries import (
    clear_failed_tasks,
    clear_reprocess_targets,
    get_file_processing_statuses,
    list_system_tasks,
    list_user_system_task_vos,
    resolve_file_status,
    resolve_task_type,
)
from supernote.server.db.models.file import UserFileDO
from supernote.server.db.models.note_processing import NotePageContentDO, SystemTaskDO
from supernote.server.db.session import DatabaseSessionManager
from supernote.server.services.file import FileService


class _CustomStageModule(ProcessorModule):
    """Minimal custom processor module for `TaskGraph` resolution and cascade tests."""

    def __init__(
        self,
        task_type: str,
        *,
        depends_on: tuple[str, ...] = (),
        scope: TaskScope = TaskScope.FILE,
    ) -> None:
        self._task_type = task_type
        self._depends_on = depends_on
        self._scope = scope

    @property
    def name(self) -> str:
        return f"Custom_{self._task_type}"

    @property
    def task_type(self) -> str:
        return self._task_type

    @property
    def depends_on(self) -> tuple[str, ...]:
        return self._depends_on

    @property
    def scope(self) -> TaskScope:
        return self._scope

    async def process(
        self,
        file_id: int,
        session_manager: DatabaseSessionManager,
        page_index: int | None = None,
        page_id: str | None = None,
        **kwargs: object,
    ) -> None:
        return None


def test_resolve_task_type_handles_builtin_custom_and_invalid() -> None:
    """Verify resolve_task_type handles friendly names, custom graph stages, and errors."""
    graph = TaskGraph.build([_CustomStageModule("CUSTOM_STAGE")])

    assert resolve_task_type(graph, "ocr") == TaskType.OCR_EXTRACTION.value
    assert resolve_task_type(graph, "custom_stage") == "CUSTOM_STAGE"

    with pytest.raises(ValueError, match="Invalid task_type"):
        resolve_task_type(graph, "   ")
    with pytest.raises(ValueError, match="Invalid task_type"):
        resolve_task_type(graph, "does_not_exist")


@pytest.mark.parametrize(
    ("is_in_flight", "statuses", "expected"),
    [
        (True, [ProcessingStatus.PROCESSING], ProcessingStatus.PROCESSING),
        (True, [ProcessingStatus.COMPLETED], ProcessingStatus.PENDING),
        (False, [], ProcessingStatus.NONE),
        (
            False,
            [ProcessingStatus.COMPLETED, ProcessingStatus.FAILED],
            ProcessingStatus.FAILED,
        ),
        (
            False,
            [ProcessingStatus.COMPLETED, ProcessingStatus.PROCESSING],
            ProcessingStatus.PROCESSING,
        ),
        (
            False,
            [ProcessingStatus.COMPLETED, ProcessingStatus.COMPLETED],
            ProcessingStatus.COMPLETED,
        ),
        (
            False,
            [ProcessingStatus.COMPLETED, ProcessingStatus.PENDING],
            ProcessingStatus.PENDING,
        ),
    ],
)
def test_resolve_file_status(
    is_in_flight: bool,
    statuses: list[ProcessingStatus],
    expected: ProcessingStatus,
) -> None:
    """Verify pure file status aggregation across all status combinations."""
    tasks = [
        SystemTaskDO(
            user_id=1,
            entity_type=TaskEntityType.FILE.value,
            entity_id=1,
            task_type=TaskType.OCR_EXTRACTION,
            key=f"page_{idx}",
            status=status,
        )
        for idx, status in enumerate(statuses)
    ]
    assert resolve_file_status(is_in_flight=is_in_flight, tasks=tasks) == expected


async def test_list_system_tasks_filters_and_prioritizes(
    session_manager: DatabaseSessionManager,
) -> None:
    """Verify list_system_tasks orders FAILED before PROCESSING/PENDING/COMPLETED and applies filters."""
    now_ms = int(time.time() * 1000)
    async with session_manager.session() as session:
        session.add_all(
            [
                SystemTaskDO(
                    user_id=1,
                    entity_type=TaskEntityType.FILE.value,
                    entity_id=10,
                    task_type=TaskType.PAGE_HASHING,
                    key="global",
                    status=ProcessingStatus.COMPLETED,
                    update_time=now_ms,
                ),
                SystemTaskDO(
                    user_id=1,
                    entity_type=TaskEntityType.FILE.value,
                    entity_id=10,
                    task_type=TaskType.OCR_EXTRACTION,
                    key="page_p1",
                    status=ProcessingStatus.FAILED,
                    update_time=now_ms - 1000,
                ),
                SystemTaskDO(
                    user_id=1,
                    entity_type=TaskEntityType.FILE.value,
                    entity_id=10,
                    task_type=TaskType.PNG_CONVERSION,
                    key="page_p1",
                    status=ProcessingStatus.PROCESSING,
                    update_time=now_ms - 500,
                ),
                SystemTaskDO(
                    user_id=2,
                    entity_type=TaskEntityType.SUMMARY.value,
                    entity_id=20,
                    task_type=TaskType.SUMMARY_OCR,
                    key="global",
                    status=ProcessingStatus.PENDING,
                    update_time=now_ms,
                ),
            ]
        )
        await session.commit()

    ordered = await list_system_tasks(
        session_manager, user_id=1, file_id=10, entity_type=TaskEntityType.FILE
    )
    assert [t.status for t in ordered] == [
        ProcessingStatus.FAILED,
        ProcessingStatus.PROCESSING,
        ProcessingStatus.COMPLETED,
    ]

    filtered = await list_system_tasks(
        session_manager,
        user_id=1,
        status="failed",
        task_type=TaskType.OCR_EXTRACTION,
    )
    assert len(filtered) == 1
    assert filtered[0].task_type == TaskType.OCR_EXTRACTION


async def test_list_user_system_task_vos_enriches_and_scopes_in_flight(
    session_manager: DatabaseSessionManager,
) -> None:
    """Verify VO listing joins file name and page index and scopes in-flight file IDs to the owner."""
    now_ms = int(time.time() * 1000)
    async with session_manager.session() as session:
        session.add_all(
            [
                UserFileDO(
                    id=501,
                    user_id=1,
                    directory_id=0,
                    file_name="daily.note",
                    storage_key="k501",
                    is_active="Y",
                    is_folder="N",
                ),
                UserFileDO(
                    id=502,
                    user_id=2,
                    directory_id=0,
                    file_name="other.note",
                    storage_key="k502",
                    is_active="Y",
                    is_folder="N",
                ),
                NotePageContentDO(
                    file_id=501,
                    page_index=3,
                    page_id="p3",
                    content_hash="h3",
                ),
                SystemTaskDO(
                    user_id=1,
                    entity_type=TaskEntityType.FILE.value,
                    entity_id=501,
                    task_type=TaskType.OCR_EXTRACTION,
                    key="page_p3",
                    status=ProcessingStatus.COMPLETED,
                    update_time=now_ms,
                ),
            ]
        )
        await session.commit()

    vos, in_flight = await list_user_system_task_vos(
        session_manager,
        user_id=1,
        in_flight_file_ids=[501, 502],
    )
    assert len(vos) == 1
    assert vos[0].file_name == "daily.note"
    assert vos[0].page_index == 3
    assert in_flight == [501]


async def test_clear_failed_tasks_handles_empty_and_unknown_entity_type(
    session_manager: DatabaseSessionManager,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify clear_failed_tasks handles no-op calls and skips unknown non-file entity types."""
    assert await clear_failed_tasks(session_manager, user_id=1) == ([], [])

    now_ms = int(time.time() * 1000)
    async with session_manager.session() as session:
        session.add_all(
            [
                SystemTaskDO(
                    user_id=1,
                    entity_type=TaskEntityType.SUMMARY.value,
                    entity_id=701,
                    task_type=TaskType.SUMMARY_OCR,
                    key="global",
                    status=ProcessingStatus.FAILED,
                    update_time=now_ms,
                ),
                SystemTaskDO(
                    user_id=1,
                    entity_type="UNKNOWN_ENTITY",
                    entity_id=702,
                    task_type=TaskType.SUMMARY_OCR,
                    key="global",
                    status=ProcessingStatus.FAILED,
                    update_time=now_ms,
                ),
            ]
        )
        await session.commit()

    with caplog.at_level(logging.WARNING):
        file_ids, non_file_items = await clear_failed_tasks(session_manager, user_id=1)

    assert file_ids == []
    assert non_file_items == [ProcessorWorkItem(TaskEntityType.SUMMARY, 1, 701)]
    assert "unknown entity_type='UNKNOWN_ENTITY'" in caplog.text


async def test_clear_reprocess_targets_validates_entity_type_and_cascades(
    session_manager: DatabaseSessionManager,
    file_service: FileService,
) -> None:
    """Verify clear_reprocess_targets rejects non-file tasks, filters images, and cascades."""
    graph = TaskGraph.build(
        [
            _CustomStageModule(TaskType.PNG_CONVERSION, scope=TaskScope.PAGE),
            _CustomStageModule(
                TaskType.OCR_EXTRACTION,
                depends_on=(TaskType.PNG_CONVERSION,),
                scope=TaskScope.PAGE,
            ),
        ]
    )

    with pytest.raises(ValueError, match="only supported for file tasks"):
        await clear_reprocess_targets(
            session_manager, file_service, graph, TaskType.SUMMARY_OCR
        )

    now_ms = int(time.time() * 1000)
    async with session_manager.session() as session:
        session.add_all(
            [
                UserFileDO(
                    id=801,
                    user_id=1,
                    directory_id=0,
                    file_name="work.note",
                    storage_key="k801",
                    is_active="Y",
                    is_folder="N",
                ),
                UserFileDO(
                    id=802,
                    user_id=1,
                    directory_id=0,
                    file_name="skip.png",
                    storage_key="k802",
                    is_active="Y",
                    is_folder="N",
                ),
                SystemTaskDO(
                    user_id=1,
                    entity_type=TaskEntityType.FILE.value,
                    entity_id=801,
                    task_type=TaskType.PNG_CONVERSION,
                    key="page_p1",
                    status=ProcessingStatus.COMPLETED,
                    update_time=now_ms,
                ),
                SystemTaskDO(
                    user_id=1,
                    entity_type=TaskEntityType.FILE.value,
                    entity_id=801,
                    task_type=TaskType.OCR_EXTRACTION,
                    key="page_p1",
                    status=ProcessingStatus.COMPLETED,
                    update_time=now_ms,
                ),
            ]
        )
        await session.commit()

    targets = await clear_reprocess_targets(
        session_manager,
        file_service,
        graph,
        "png",
        cascade=True,
        enable_image_processing=True,
        image_exclude_patterns=("*skip.png",),
    )
    assert targets == [(801, 1, "work.note")]

    async with session_manager.session() as session:
        remaining = (
            (
                await session.execute(
                    select(SystemTaskDO).where(SystemTaskDO.entity_id == 801)
                )
            )
            .scalars()
            .all()
        )
    assert remaining == []


async def test_get_file_processing_statuses_handles_empty_and_unowned(
    session_manager: DatabaseSessionManager,
) -> None:
    """Verify get_file_processing_statuses handles empty lists, unowned IDs, and in-flight files."""
    assert await get_file_processing_statuses(session_manager, 1, []) == {}

    async with session_manager.session() as session:
        session.add(
            UserFileDO(
                id=901,
                user_id=1,
                directory_id=0,
                file_name="mine.note",
                storage_key="k901",
                is_active="Y",
                is_folder="N",
            )
        )
        await session.commit()

    statuses = await get_file_processing_statuses(
        session_manager,
        user_id=1,
        file_ids=[901, 999],
        in_flight_file_ids=[901],
    )
    assert statuses == {
        901: ProcessingStatus.PENDING,
        999: ProcessingStatus.NONE,
    }


async def test_clear_reprocess_targets_single_file_and_missing_target(
    session_manager: DatabaseSessionManager,
    file_service: FileService,
) -> None:
    """Verify single-file reprocess respects cascade=False, allows images, and skips missing targets."""
    graph = TaskGraph.build(
        [
            _CustomStageModule(TaskType.PNG_CONVERSION, scope=TaskScope.PAGE),
            _CustomStageModule(
                TaskType.OCR_EXTRACTION,
                depends_on=(TaskType.PNG_CONVERSION,),
                scope=TaskScope.PAGE,
            ),
        ]
    )
    now_ms = int(time.time() * 1000)
    async with session_manager.session() as session:
        session.add_all(
            [
                UserFileDO(
                    id=850,
                    user_id=1,
                    directory_id=0,
                    file_name="chart.png",
                    storage_key="k850",
                    is_active="Y",
                    is_folder="N",
                ),
                SystemTaskDO(
                    user_id=1,
                    entity_type=TaskEntityType.FILE.value,
                    entity_id=850,
                    task_type=TaskType.PNG_CONVERSION,
                    key="page_p1",
                    status=ProcessingStatus.COMPLETED,
                    update_time=now_ms,
                ),
                SystemTaskDO(
                    user_id=1,
                    entity_type=TaskEntityType.FILE.value,
                    entity_id=850,
                    task_type=TaskType.OCR_EXTRACTION,
                    key="page_p1",
                    status=ProcessingStatus.COMPLETED,
                    update_time=now_ms,
                ),
                SystemTaskDO(
                    user_id=2,
                    entity_type=TaskEntityType.FILE.value,
                    entity_id=851,
                    task_type=TaskType.OCR_EXTRACTION,
                    key="page_p1",
                    status=ProcessingStatus.COMPLETED,
                    update_time=now_ms,
                ),
            ]
        )
        await session.commit()

    # Orphan file_id clears the checkpoint without returning a re-enqueue target.
    assert (
        await clear_reprocess_targets(
            session_manager, file_service, graph, "ocr", file_id=851
        )
        == []
    )
    async with session_manager.session() as session:
        orphan_remaining = (
            (
                await session.execute(
                    select(SystemTaskDO).where(SystemTaskDO.entity_id == 851)
                )
            )
            .scalars()
            .all()
        )
    assert orphan_remaining == []

    # Single allowed image with cascade=False clears only PNG_CONVERSION.
    targets = await clear_reprocess_targets(
        session_manager,
        file_service,
        graph,
        "png",
        file_id=850,
        cascade=False,
        enable_image_processing=True,
    )
    assert targets == [(850, 1, "chart.png")]
    async with session_manager.session() as session:
        remaining = (
            (
                await session.execute(
                    select(SystemTaskDO.task_type).where(SystemTaskDO.entity_id == 850)
                )
            )
            .scalars()
            .all()
        )
    assert remaining == [TaskType.OCR_EXTRACTION]


async def test_clear_failed_tasks_single_file_clears_failed_and_global_non_hashing(
    session_manager: DatabaseSessionManager,
) -> None:
    """Verify single-file retry clears failed tasks and non-hashing global checkpoints only."""
    now_ms = int(time.time() * 1000)
    async with session_manager.session() as session:
        session.add_all(
            [
                UserFileDO(
                    id=860,
                    user_id=1,
                    directory_id=0,
                    file_name="retry.note",
                    storage_key="k860",
                    is_active="Y",
                    is_folder="N",
                ),
                SystemTaskDO(
                    user_id=1,
                    entity_type=TaskEntityType.FILE.value,
                    entity_id=860,
                    task_type=TaskType.PAGE_HASHING,
                    key="global",
                    status=ProcessingStatus.COMPLETED,
                    update_time=now_ms,
                ),
                SystemTaskDO(
                    user_id=1,
                    entity_type=TaskEntityType.FILE.value,
                    entity_id=860,
                    task_type=TaskType.SUMMARY_GENERATION,
                    key="global",
                    status=ProcessingStatus.COMPLETED,
                    update_time=now_ms,
                ),
                SystemTaskDO(
                    user_id=1,
                    entity_type=TaskEntityType.FILE.value,
                    entity_id=860,
                    task_type=TaskType.OCR_EXTRACTION,
                    key="page_p1",
                    status=ProcessingStatus.FAILED,
                    update_time=now_ms,
                ),
            ]
        )
        await session.commit()

    file_ids, non_file = await clear_failed_tasks(
        session_manager, user_id=1, file_id=860
    )
    assert file_ids == [860]
    assert non_file == []

    async with session_manager.session() as session:
        remaining = (
            (
                await session.execute(
                    select(SystemTaskDO.task_type).where(SystemTaskDO.entity_id == 860)
                )
            )
            .scalars()
            .all()
        )
    assert remaining == [TaskType.PAGE_HASHING]

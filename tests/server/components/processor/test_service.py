import asyncio
import hashlib
import io
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import numpy as np
import pytest
from PIL import Image
from prometheus_client import REGISTRY
from sqlalchemy import select, update

from supernote.models.base import ProcessingStatus, TaskEntityType, TaskType
from supernote.notebook import fileformat
from supernote.server.ai.models.ocr import ConcurrencyLimitedOcrModel, OcrModel
from supernote.server.components.conversion.processor import (
    PngConversionModule,
)
from supernote.server.components.fake_ai.embedding import FakeEmbeddingModel
from supernote.server.components.fake_ai.ocr import FakeOcrModel
from supernote.server.components.fake_ai.summary import FakeSummaryModel
from supernote.server.components.note_metadata.processor import NoteMetadataModule
from supernote.server.components.processor import (
    PROCESSOR_SERVICE_KEY,
    ProcessingFile,
    ProcessorModule,
    ProcessorService,
    ProcessorWorkItem,
    TaskScope,
)
from supernote.server.components.processor import recovery as processor_recovery
from supernote.server.components.processor.page_hashing import PageHashingModule
from supernote.server.components.search import SearchService
from supernote.server.components.search.processor import EmbeddingModule
from supernote.server.components.summary import SummaryService
from supernote.server.components.summary.processor import SummaryModule
from supernote.server.components.transcript import TranscriptService
from supernote.server.components.transcript.processor import OcrModule
from supernote.server.config import AiConfig, ModelConfig, ProviderConfig
from supernote.server.constants import CACHE_BUCKET, USER_DATA_BUCKET
from supernote.server.core import ServerCore
from supernote.server.db.models.file import UserFileDO
from supernote.server.db.models.note_processing import (
    NoteMetadataDO,
    NotePageContentDO,
    NotePageMetadataDO,
    NoteTitleDO,
    SystemTaskDO,
)
from supernote.server.db.models.summary import SummaryDO
from supernote.server.db.session import DatabaseSessionManager
from supernote.server.events import (
    Event,
    LocalEventBus,
    NoteProcessingCompletedEvent,
    NoteProcessingFailedEvent,
    NoteUpdatedEvent,
    SyncCompletedEvent,
    VfsItemPurgedEvent,
)
from supernote.server.services.blob import BlobStorage
from supernote.server.services.coordination import SqliteCoordinationService
from supernote.server.services.file import FileService
from supernote.server.services.user import UserService
from supernote.server.utils.paths import (
    get_ai_summaries_group_id,
    get_page_png_path,
    get_summary_id,
)
from supernote.testing.notebook_fixtures import (
    SyntheticNotebook,
    append_synthetic_page,
    build_synthetic_notebook,
)
from tests.server.components.conftest import LoadComponents


@pytest.fixture
def file_service(
    storage_root: Path,
    blob_storage: BlobStorage,
    user_service: UserService,
    session_manager: DatabaseSessionManager,
) -> FileService:
    return FileService(
        storage_root=storage_root,
        blob_storage=blob_storage,
        user_service=user_service,
        session_manager=session_manager,
        event_bus=LocalEventBus(),
    )


@pytest.fixture
def summary_service(
    user_service: UserService,
    session_manager: DatabaseSessionManager,
) -> SummaryService:
    return SummaryService(
        user_service=user_service,
        session_manager=session_manager,
    )


@pytest.fixture(name="processor_service")
def processor_service_fixture(
    session_manager: DatabaseSessionManager,
    file_service: FileService,
) -> ProcessorService:
    return ProcessorService(
        event_bus=LocalEventBus(),
        session_manager=session_manager,
        file_service=file_service,
    )


class SlowModule(ProcessorModule):
    def __init__(
        self,
        name: str,
        sleep_time: float,
        *,
        task_type: str = TaskType.PAGE_HASHING,
        scope: TaskScope = TaskScope.FILE,
        depends_on: tuple[str, ...] = (),
    ):
        self._name = name
        self._task_type = task_type
        self._scope = scope
        self._depends_on = depends_on
        self.sleep_time = sleep_time
        self.active_count = 0
        self.max_active_seen = 0
        self.calls: list[tuple[int, int | None, str | None]] = []

    @property
    def name(self) -> str:
        return self._name

    @property
    def task_type(self) -> str:
        return self._task_type

    @property
    def scope(self) -> TaskScope:
        return self._scope

    @property
    def depends_on(self) -> tuple[str, ...]:
        return self._depends_on

    async def run_if_needed(self, *args: object, **kwargs: object) -> bool:
        return True

    async def process(
        self,
        file_id: int,
        session_manager: DatabaseSessionManager,
        page_index: int | None = None,
        page_id: str | None = None,
        **kwargs: object,
    ) -> None:
        self.calls.append((file_id, page_index, page_id))
        self.active_count += 1
        self.max_active_seen = max(self.max_active_seen, self.active_count)
        try:
            await asyncio.sleep(self.sleep_time)
        finally:
            self.active_count -= 1


class CheckpointAwareSlowModule(ProcessorModule):
    """Minimal module that honors its `SystemTaskDO` checkpoint like real modules do.

    Records each `process()` call and inherits the default
    `ProcessorModule.run_if_needed`, which skips work already COMPLETED. Real
    pipeline modules rely on that contract, so a duplicate enqueue (e.g. from a
    recovery scan racing an in-flight pass) runs no extra `process()` call;
    `SlowModule` forces re-execution unconditionally, which turns such races
    into observable duplicate calls.
    """

    def __init__(self, name: str, sleep_time: float):
        self._name = name
        self.sleep_time = sleep_time
        self.calls: list[tuple[int, int | None, str | None]] = []

    @property
    def name(self) -> str:
        return self._name

    @property
    def task_type(self) -> str:
        return TaskType.PAGE_HASHING

    async def process(
        self,
        file_id: int,
        session_manager: DatabaseSessionManager,
        page_index: int | None = None,
        page_id: str | None = None,
        **kwargs: object,
    ) -> None:
        self.calls.append((file_id, page_index, page_id))
        await asyncio.sleep(self.sleep_time)


async def test_processor_lifecycle(processor_service: ProcessorService) -> None:
    # Test Start
    await processor_service.start()
    assert len(processor_service.workers) == 2
    assert not processor_service._shutdown_event.is_set()

    # Test Stop
    await processor_service.stop()
    assert processor_service._shutdown_event.is_set()
    for worker in processor_service.workers:
        assert worker.cancelled() or worker.done()


@pytest.mark.parametrize("trigger", ["start", "resume"])
async def test_stop_cancels_and_awaits_recovery_tasks(
    processor_service: ProcessorService,
    trigger: str,
) -> None:
    """Verify stop() cancels and awaits in-flight recovery tasks spawned by start() or resume()."""
    started = {
        "recover_tasks": asyncio.Event(),
        "recover_missing_tasks": asyncio.Event(),
    }
    cancelled: set[str] = set()

    def make_blocking_recovery(name: str):
        async def _blocking(*_args: object, **_kwargs: object) -> None:
            started[name].set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.add(name)
                raise

        return _blocking

    with (
        patch.object(
            processor_service,
            "recover_tasks",
            side_effect=make_blocking_recovery("recover_tasks"),
        ),
        patch.object(
            processor_service,
            "recover_missing_tasks",
            side_effect=make_blocking_recovery("recover_missing_tasks"),
        ),
    ):
        await getattr(processor_service, trigger)()
        async with asyncio.timeout(2.0):
            for ev in started.values():
                await ev.wait()

        tracked = set(processor_service._recovery_tasks)
        assert len(tracked) == 2

        await processor_service.stop()

    assert cancelled == {"recover_tasks", "recover_missing_tasks"}
    assert all(task.cancelled() for task in tracked)
    assert processor_service._recovery_tasks == set()


async def test_processor_handles_event(processor_service: ProcessorService) -> None:
    hashing = SlowModule("Hashing", 0.0)
    processor_service.set_modules([hashing])
    await processor_service.start()

    event = NoteUpdatedEvent(file_id=123, user_id=1, file_path="test.note")
    await processor_service.event_bus.publish(event)
    await asyncio.sleep(0.1)

    assert hashing.calls == [(123, None, None)]

    await processor_service.stop()


async def test_processor_deduplication(processor_service: ProcessorService) -> None:
    event = NoteUpdatedEvent(file_id=123, user_id=1, file_path="test.note")

    await processor_service.handle_note_updated(event)
    assert ProcessingFile(1, 123) in processor_service.processing_files
    assert processor_service.queue.qsize() == 1

    # Second event for same (user_id, file_id) should be ignored
    await processor_service.handle_note_updated(event)
    assert processor_service.queue.qsize() == 1
    assert await processor_service.queue.get() == ProcessorWorkItem(
        TaskEntityType.FILE, 1, 123
    )


async def test_handle_note_deleted_cleanup(
    component_core: ServerCore,
    load_components: LoadComponents,
    session_manager: DatabaseSessionManager,
    blob_storage: BlobStorage,
    file_service: FileService,
    summary_service: SummaryService,
    test_user_id: int,
) -> None:
    file_id = 999
    await blob_storage.put(CACHE_BUCKET, get_page_png_path(file_id, "p0"), b"png0")
    await blob_storage.put(CACHE_BUCKET, get_page_png_path(file_id, "p1"), b"png1")

    async with session_manager.session() as session:
        session.add(
            UserFileDO(
                id=file_id,
                user_id=test_user_id,
                storage_key="delete_test_key",
                file_name="delete_me.note",
                directory_id=0,
            )
        )
        session.add(
            NotePageContentDO(
                file_id=file_id,
                page_index=0,
                page_id="p0",
                content_hash="h1",
                text_content="Page 1 text",
            )
        )
        session.add(
            NotePageContentDO(
                file_id=file_id,
                page_index=1,
                page_id="p1",
                content_hash="h2",
                text_content="Page 2 text",
            )
        )

        session.add(
            SystemTaskDO(
                user_id=test_user_id,
                entity_id=file_id,
                task_type="PNG",
                key="page_0",
                status="COMPLETED",
            )
        )
        session.add(
            SystemTaskDO(
                user_id=test_user_id,
                entity_id=file_id,
                task_type="OCR",
                key="page_0",
                status="COMPLETED",
            )
        )
        await session.commit()

    summary_module = SummaryModule(
        file_service=file_service,
        summary_service=summary_service,
        summary_model=FakeSummaryModel(),
    )
    assert (
        await summary_module.run(file_id, session_manager, user_id=test_user_id) is True
    )

    # Seed annotated and legacy records alongside the unannotated AI summary
    await blob_storage.put(USER_DATA_BUCKET, "note_sum_hw.bin", b"sum-hw")
    await blob_storage.put(USER_DATA_BUCKET, "shared_grp_hw.bin", b"shared-grp-hw")
    async with session_manager.session() as session:
        session.add_all(
            [
                SummaryDO(
                    user_id=test_user_id,
                    unique_identifier="delete_test_key-group",
                    name="delete_me.note",
                    is_summary_group=True,
                ),
                SummaryDO(
                    user_id=test_user_id,
                    file_id=file_id,
                    unique_identifier="delete_test_key-summary",
                    parent_unique_identifier="delete_test_key-group",
                    is_summary_group=False,
                ),
                SummaryDO(
                    user_id=test_user_id,
                    file_id=file_id,
                    unique_identifier="annotated-note-summary",
                    parent_unique_identifier=get_ai_summaries_group_id(test_user_id),
                    data_source="gemini-2.5-flash",
                    handwrite_inner_name="note_sum_hw.bin",
                    is_summary_group=False,
                ),
                SummaryDO(
                    user_id=test_user_id,
                    unique_identifier="shared-grp-uuid",
                    name="Shared Group",
                    is_summary_group=True,
                    handwrite_inner_name="shared_grp_hw.bin",
                ),
                SummaryDO(
                    user_id=test_user_id,
                    file_id=file_id,
                    unique_identifier="user-digest-in-shared-grp",
                    parent_unique_identifier="shared-grp-uuid",
                    is_summary_group=False,
                ),
                SummaryDO(
                    user_id=test_user_id,
                    file_id=None,
                    unique_identifier="surviving-digest-in-shared-grp",
                    parent_unique_identifier="shared-grp-uuid",
                    is_summary_group=False,
                ),
            ]
        )
        await session.commit()

    # Trigger deletion event across component-registered modules
    await load_components("processor", "transcript", "summary", start=False)
    processor_service = component_core.app[PROCESSOR_SERVICE_KEY]
    event = VfsItemPurgedEvent(item_id=file_id, user_id=test_user_id, name="test.note")
    await processor_service.handle_vfs_item_purged(event)

    # Unannotated generated summaries and empty legacy -group are deleted;
    # AI Summaries category, shared groups, and user/annotated digests survive detached.
    async with session_manager.session() as session:
        contents = (
            (
                await session.execute(
                    select(NotePageContentDO).where(
                        NotePageContentDO.file_id == file_id
                    )
                )
            )
            .scalars()
            .all()
        )
        tasks = (
            (
                await session.execute(
                    select(SystemTaskDO).where(SystemTaskDO.entity_id == file_id)
                )
            )
            .scalars()
            .all()
        )
        surviving_rows = (
            await session.execute(
                select(SummaryDO.unique_identifier, SummaryDO.file_id).where(
                    SummaryDO.user_id == test_user_id
                )
            )
        ).all()
        assert len(contents) == 0
        assert len(tasks) == 0
        assert get_summary_id(test_user_id, file_id) not in {
            uid for uid, _ in surviving_rows
        }
        assert {uid: fid for uid, fid in surviving_rows} == {
            get_ai_summaries_group_id(test_user_id): None,
            "annotated-note-summary": None,
            "shared-grp-uuid": None,
            "user-digest-in-shared-grp": None,
            "surviving-digest-in-shared-grp": None,
        }

    # Page PNGs are deleted while handwriting blobs on surviving rows remain intact
    assert not await blob_storage.exists(CACHE_BUCKET, get_page_png_path(file_id, "p0"))
    assert not await blob_storage.exists(CACHE_BUCKET, get_page_png_path(file_id, "p1"))
    assert await blob_storage.exists(USER_DATA_BUCKET, "note_sum_hw.bin")
    assert await blob_storage.exists(USER_DATA_BUCKET, "shared_grp_hw.bin")


async def test_page_hashing_orphan_cleanup(
    processor_service: ProcessorService,
    session_manager: DatabaseSessionManager,
    file_service: FileService,
    blob_storage: BlobStorage,
    test_note_path: Path,
) -> None:
    file_id = 888
    hashing_module = PageHashingModule(file_service=file_service)
    await blob_storage.put(USER_DATA_BUCKET, "key", test_note_path.read_bytes())

    async with session_manager.session() as session:
        session.add(
            UserFileDO(
                id=file_id,
                user_id=1,
                file_name="test.note",
                storage_key="key",
                md5="hash",
            )
        )
        await session.commit()

    # Initial hashing populates the real pages from test_note_path
    await hashing_module.process(file_id, session_manager)

    async with session_manager.session() as session:
        real_pages = (
            (
                await session.execute(
                    select(NotePageContentDO)
                    .where(NotePageContentDO.file_id == file_id)
                    .order_by(NotePageContentDO.page_index)
                )
            )
            .scalars()
            .all()
        )
        real_page_ids = [p.page_id for p in real_pages]
        assert len(real_page_ids) >= 1

    orphan_page_ids = ["orphan_1", "orphan_2"]
    all_page_ids = [*real_page_ids, *orphan_page_ids]
    for pid in all_page_ids:
        await blob_storage.put(
            CACHE_BUCKET, get_page_png_path(file_id, pid), f"png_{pid}".encode()
        )

    async with session_manager.session() as session:
        for idx, pid in enumerate(orphan_page_ids, start=len(real_page_ids)):
            session.add(
                NotePageContentDO(
                    file_id=file_id,
                    page_index=idx,
                    page_id=pid,
                    content_hash=f"old_{idx}",
                )
            )
        for pid in all_page_ids:
            session.add(
                SystemTaskDO(
                    user_id=1,
                    entity_id=file_id,
                    task_type="PNG_CONVERSION",
                    key=f"page_{pid}",
                    status="COMPLETED",
                )
            )
        await session.commit()

    processor_service.set_modules([hashing_module])
    await processor_service.process_file(file_id, user_id=1)

    async with session_manager.session() as session:
        contents = (
            (
                await session.execute(
                    select(NotePageContentDO)
                    .where(NotePageContentDO.file_id == file_id)
                    .order_by(NotePageContentDO.page_index)
                )
            )
            .scalars()
            .all()
        )
        assert [c.page_id for c in contents] == real_page_ids

        stmt = select(SystemTaskDO).where(
            SystemTaskDO.entity_id == file_id,
            SystemTaskDO.task_type == "PNG_CONVERSION",
        )
        tasks = (await session.execute(stmt)).scalars().all()
        assert {t.key for t in tasks} == {f"page_{pid}" for pid in real_page_ids}

    for pid in real_page_ids:
        assert await blob_storage.exists(CACHE_BUCKET, get_page_png_path(file_id, pid))
    for pid in orphan_page_ids:
        assert not await blob_storage.exists(
            CACHE_BUCKET, get_page_png_path(file_id, pid)
        )


async def test_recover_tasks_enqueues_incomplete(
    processor_service: ProcessorService, session_manager: DatabaseSessionManager
) -> None:
    async with session_manager.session() as session:
        session.add(
            SystemTaskDO(
                user_id=1, entity_id=1, task_type="PNG", key="page_0", status="FAILED"
            )
        )
        session.add(
            SystemTaskDO(
                user_id=2, entity_id=2, task_type="OCR", key="page_1", status="PENDING"
            )
        )
        session.add(
            SystemTaskDO(
                user_id=3,
                entity_id=3,
                task_type="EMBEDDING",
                key="page_0",
                status="COMPLETED",
            )
        )
        await session.commit()

    await processor_service.recover_tasks()

    assert ProcessingFile(1, 1) in processor_service.processing_files
    assert ProcessingFile(2, 2) in processor_service.processing_files
    assert ProcessingFile(3, 3) not in processor_service.processing_files
    assert processor_service.queue.qsize() == 2

    ids = []
    ids.append(await processor_service.queue.get())
    ids.append(await processor_service.queue.get())
    assert set(ids) == {
        ProcessorWorkItem(TaskEntityType.FILE, 1, 1),
        ProcessorWorkItem(TaskEntityType.FILE, 2, 2),
    }


async def test_start_calls_poll_loop(
    processor_service: ProcessorService,
    session_manager: DatabaseSessionManager,
) -> None:
    hashing = SlowModule("Hashing", 0.0)
    processor_service.set_modules([hashing])

    async with session_manager.session() as session:
        session.add(
            SystemTaskDO(
                user_id=1, entity_id=1, task_type="PNG", key="page_0", status="FAILED"
            )
        )
        await session.commit()

    await processor_service.start()
    async with asyncio.timeout(2.0):
        while not hashing.calls:
            await asyncio.sleep(0.01)

    assert hashing.calls == [(1, None, None)]
    assert processor_service.polling_task is not None
    assert not processor_service.polling_task.done()
    assert len(processor_service.workers) == processor_service.concurrency

    await processor_service.stop()
    assert (
        processor_service.polling_task.cancelled()
        or processor_service.polling_task.done()
    )


async def test_recover_stalled_tasks_time_threshold(
    processor_service: ProcessorService, session_manager: DatabaseSessionManager
) -> None:
    now_ms = int(time.time() * 1000)
    stale_ms = now_ms - (600 * 1000)  # 10 mins ago

    async with session_manager.session() as session:
        # Stalled task (old update time)
        session.add(
            SystemTaskDO(
                user_id=1,
                entity_id=10,
                task_type="PNG",
                key="p0",
                status="PROCESSING",
                update_time=stale_ms,
            )
        )
        # Fresh task (recent update time)
        session.add(
            SystemTaskDO(
                user_id=1,
                entity_id=11,
                task_type="OCR",
                key="p0",
                status="PROCESSING",
                update_time=now_ms,
            )
        )
        await session.commit()

    await processor_service.recover_stalled_tasks()

    assert ProcessingFile(1, 10) in processor_service.processing_files
    assert ProcessingFile(1, 11) not in processor_service.processing_files
    assert processor_service.queue.qsize() == 1
    assert await processor_service.queue.get() == ProcessorWorkItem(
        TaskEntityType.FILE, 1, 10
    )


async def test_recover_tasks_skips_pdf_work_items(
    processor_service: ProcessorService, session_manager: DatabaseSessionManager
) -> None:
    """Stale PDF task rows must not be re-enqueued into a DAG that cannot hash them."""
    async with session_manager.session() as session:
        session.add_all(
            [
                UserFileDO(
                    id=901,
                    user_id=1,
                    directory_id=0,
                    file_name="paper.pdf",
                    storage_key="k901",
                    is_active="Y",
                    is_folder="N",
                ),
                UserFileDO(
                    id=902,
                    user_id=1,
                    directory_id=0,
                    file_name="notes.note",
                    storage_key="k902",
                    is_active="Y",
                    is_folder="N",
                ),
                SystemTaskDO(
                    user_id=1,
                    entity_type=TaskEntityType.FILE.value,
                    entity_id=901,
                    task_type=TaskType.PAGE_HASHING,
                    key="global",
                    status=ProcessingStatus.FAILED,
                ),
                SystemTaskDO(
                    user_id=1,
                    entity_type=TaskEntityType.FILE.value,
                    entity_id=902,
                    task_type=TaskType.PAGE_HASHING,
                    key="global",
                    status=ProcessingStatus.FAILED,
                ),
            ]
        )
        await session.commit()

    await processor_service.recover_tasks()

    assert ProcessingFile(1, 902) in processor_service.processing_files
    assert ProcessingFile(1, 901) not in processor_service.processing_files
    assert processor_service.queue.qsize() == 1
    assert await processor_service.queue.get() == ProcessorWorkItem(
        TaskEntityType.FILE, 1, 902
    )


async def test_recover_stalled_tasks_skips_pdf_work_items(
    processor_service: ProcessorService, session_manager: DatabaseSessionManager
) -> None:
    """The stall poller applies the same PDF gate as startup recovery."""
    stale_ms = int(time.time() * 1000) - (600 * 1000)
    async with session_manager.session() as session:
        session.add_all(
            [
                UserFileDO(
                    id=903,
                    user_id=1,
                    directory_id=0,
                    file_name="paper.pdf",
                    storage_key="k903",
                    is_active="Y",
                    is_folder="N",
                ),
                SystemTaskDO(
                    user_id=1,
                    entity_type=TaskEntityType.FILE.value,
                    entity_id=903,
                    task_type=TaskType.PAGE_HASHING,
                    key="global",
                    status=ProcessingStatus.PROCESSING,
                    update_time=stale_ms,
                ),
            ]
        )
        await session.commit()

    await processor_service.recover_stalled_tasks()

    assert ProcessingFile(1, 903) not in processor_service.processing_files
    assert processor_service.queue.qsize() == 0


async def test_page_parallelism(
    processor_service: ProcessorService, session_manager: DatabaseSessionManager
) -> None:
    hashing = SlowModule(
        "Hashing", 0.01, task_type=TaskType.PAGE_HASHING, scope=TaskScope.FILE
    )
    png = SlowModule(
        "PNG",
        0.1,
        task_type=TaskType.PNG_CONVERSION,
        scope=TaskScope.PAGE,
        depends_on=(TaskType.PAGE_HASHING,),
    )
    summary = SlowModule(
        "Summary",
        0.01,
        task_type=TaskType.SUMMARY_GENERATION,
        scope=TaskScope.FILE,
        depends_on=(TaskType.PNG_CONVERSION,),
    )

    processor_service.set_modules([hashing, png, summary])

    file_id = 123
    async with session_manager.session() as session:
        for i in range(4):
            session.add(
                NotePageContentDO(
                    file_id=file_id,
                    page_index=i,
                    page_id=f"p{i}",
                    content_hash=f"h{i}",
                )
            )
        await session.commit()

    await processor_service.process_file(file_id, user_id=1)

    assert png.max_active_seen == 2, (
        f"Expected 2 pages in parallel, saw {png.max_active_seen}"
    )


async def test_gemini_concurrency_limit() -> None:
    max_concurrency = 2

    active_calls = 0
    max_active_seen = 0

    class SlowOcrModel(FakeOcrModel):
        async def extract_text(self, png_data: bytes, prompt: str) -> str:
            nonlocal active_calls, max_active_seen
            active_calls += 1
            max_active_seen = max(max_active_seen, active_calls)
            try:
                await asyncio.sleep(0.1)
                return await super().extract_text(png_data, prompt)
            finally:
                active_calls -= 1

    model = ConcurrencyLimitedOcrModel(SlowOcrModel(), max_concurrency=max_concurrency)
    tasks = [model.extract_text(b"png", "prompt") for _ in range(4)]
    await asyncio.gather(*tasks)

    assert max_active_seen == 2, (
        f"Expected max 2 concurrent calls, saw {max_active_seen}"
    )
    assert active_calls == 0


async def test_processor_pause_resume(
    session_manager: DatabaseSessionManager,
    file_service: FileService,
    summary_service: SummaryService,
) -> None:
    coordination_service = SqliteCoordinationService(session_manager)

    processor_service = ProcessorService(
        event_bus=LocalEventBus(),
        session_manager=session_manager,
        file_service=file_service,
        coordination_service=coordination_service,
        concurrency=1,
    )

    # 1. Default state
    assert processor_service.is_processing_enabled() is True

    # 2. Pause
    await processor_service.pause()
    assert processor_service.is_processing_enabled() is False
    assert await coordination_service.get_value("queue_paused") == "true"

    # Start service in paused state. A checkpoint-aware module mirrors the real
    # pipeline's COMPLETED-skip contract, so a recovery scan spawned by resume()
    # that races the worker's pass cannot turn into a duplicate process() call.
    hashing = CheckpointAwareSlowModule("Hashing", 0.0)
    processor_service.set_modules([hashing])

    # Start the workers (they will be blocked since it's paused)
    for i in range(processor_service.concurrency):
        worker = asyncio.create_task(processor_service.worker_loop(i))
        processor_service.workers.append(worker)

    # Enqueue (user_id, file_id)
    await processor_service.enqueue_entity(TaskEntityType.FILE, 1, 101)
    await asyncio.sleep(0.1)

    # Module should NOT have been called while paused
    assert hashing.calls == []

    # 3. Resume
    await processor_service.resume()
    assert processor_service.is_processing_enabled() is True
    assert await coordination_service.get_value("queue_paused") == "false"

    # Wait for the worker to process the item
    await asyncio.sleep(0.1)

    # Module should now have been called for file 101
    assert hashing.calls == [(101, None, None)]

    # Cleanup
    await processor_service.stop()


async def test_recover_tasks_skips_item_being_processed(
    session_manager: DatabaseSessionManager,
    file_service: FileService,
) -> None:
    """Recovery/stall-retry scans must not re-enqueue an entity a worker is running.

    The checkpoint row for an in-flight pass reads PROCESSING (non-COMPLETED), so
    `find_incomplete_work_items` / `find_stalled_work_items` surface the entity;
    a scan that reaches its enqueue loop after the worker finished and discarded
    it from `processing_entities` would otherwise re-queue duplicate work. The
    guard in the recovery loops skips items that are queued or actively running.
    """
    processor_service = ProcessorService(
        event_bus=LocalEventBus(),
        session_manager=session_manager,
        file_service=file_service,
        concurrency=1,
    )

    class GatedSlowModule(SlowModule):
        async def process(
            self,
            file_id: int,
            session_manager: DatabaseSessionManager,
            page_index: int | None = None,
            page_id: str | None = None,
            **kwargs: object,
        ) -> None:
            self.calls.append((file_id, page_index, page_id))

    module = GatedSlowModule("Hashing", 0.0)
    processor_service.set_modules([module])

    item = ProcessorWorkItem(TaskEntityType.FILE, 1, 101)
    # Simulate the queue state while a worker runs the item: claimed for dedup
    # and tracked as active, with its checkpoint row reading PROCESSING.
    processor_service.processing_entities.add(item)
    processor_service._active_entities.add(item)
    async with session_manager.session() as session:
        session.add(
            SystemTaskDO(
                user_id=1,
                entity_id=101,
                entity_type=TaskEntityType.FILE.value,
                task_type=TaskType.PAGE_HASHING,
                key="global",
                status=ProcessingStatus.PROCESSING,
            )
        )
        await session.commit()

    # A stale scan observing the PROCESSING row must skip the active item.
    await processor_service.recover_tasks()
    assert processor_service.queue.qsize() == 0
    assert not processor_service._rerun_entities

    # Stall-retry sees the same in-flight checkpoint once past the threshold.
    stale_ms = int((time.time() - 600) * 1000)
    async with session_manager.session() as session:
        await session.execute(
            update(SystemTaskDO)
            .where(SystemTaskDO.entity_id == 101)
            .values(update_time=stale_ms)
        )
        await session.commit()
    await processor_service.recover_stalled_tasks()
    assert processor_service.queue.qsize() == 0
    assert not processor_service._rerun_entities

    # Once the worker discards the item, recovery may re-enqueue it.
    processor_service._active_entities.discard(item)
    processor_service.processing_entities.discard(item)
    await processor_service.recover_tasks()
    assert processor_service.queue.qsize() == 1


async def test_process_file_without_page_modules(
    processor_service: ProcessorService,
) -> None:
    """Verify process_file runs global pre-modules and skips page queries when no page_modules are registered."""
    hashing = SlowModule("Hashing", 0.0)

    processor_service.set_modules([hashing])
    assert processor_service.page_modules == []
    assert processor_service.global_post_modules == []

    await processor_service.process_file(123, user_id=1)
    assert hashing.calls == [(123, None, None)]


async def test_process_file_publishes_processing_completed_event(
    processor_service: ProcessorService,
    session_manager: DatabaseSessionManager,
) -> None:
    """Verify process_file publishes NoteProcessingCompletedEvent when pipeline completes."""
    file_id = 777
    async with session_manager.session() as session:
        session.add(
            UserFileDO(
                id=10,
                user_id=7,
                file_name="Note",
                directory_id=0,
                is_folder="Y",
            )
        )
        session.add(
            UserFileDO(
                id=file_id,
                user_id=7,
                file_name="Daily.note",
                directory_id=10,
                storage_key="key",
                md5="hash",
            )
        )
        await session.commit()

    hashing = SlowModule("Hashing", 0.0)
    processor_service.set_modules([hashing])

    received_events: list[Event] = []

    async def capture_event(event: Event) -> None:
        received_events.append(event)

    processor_service.event_bus.subscribe(NoteProcessingCompletedEvent, capture_event)

    await processor_service.process_file(file_id, user_id=7)
    for _ in range(10):
        await asyncio.sleep(0)

    assert received_events == [
        NoteProcessingCompletedEvent(
            file_id=file_id,
            user_id=7,
            file_path="Note/Daily.note",
        )
    ]


async def test_recover_missing_tasks_skips_inactive_files(
    session_manager: DatabaseSessionManager,
    processor_service: ProcessorService,
) -> None:
    """Verify recover_missing_tasks enqueues active .note files and ignores inactive files."""
    async with session_manager.session() as session:
        # Active note with missing tasks
        session.add(
            UserFileDO(
                id=9001,
                user_id=1,
                file_name="active.note",
                storage_key="k1",
                md5="m1",
                is_active="Y",
            )
        )
        # Soft-deleted note (in recycle bin)
        session.add(
            UserFileDO(
                id=9002,
                user_id=1,
                file_name="deleted.note",
                storage_key="k2",
                md5="m2",
                is_active="N",
            )
        )
        await session.commit()

    await processor_service.recover_missing_tasks()

    assert ProcessingFile(1, 9001) in processor_service.processing_files
    assert ProcessingFile(1, 9002) not in processor_service.processing_files
    assert processor_service.queue.qsize() == 1
    enqueued = await processor_service.queue.get()
    assert enqueued == ProcessorWorkItem(TaskEntityType.FILE, 1, 9001)


async def test_recover_missing_tasks_backfills_embedding_model_and_ai_modules(
    component_core: ServerCore,
    load_components: LoadComponents,
    session_manager: DatabaseSessionManager,
) -> None:
    """Verify recover_missing_tasks enqueues files needing OCR, embedding, or summary backfill."""
    component_core.config.ai = AiConfig(
        providers={"fake_ai": ProviderConfig()},
        ocr=ModelConfig(provider="fake_ai", model="fake-ocr-v1"),
        embedding=ModelConfig(provider="fake_ai", model="new-model"),
        summary=ModelConfig(provider="fake_ai", model="fake-summary-v1"),
    )
    await load_components(
        "ai", "fake_ai", "processor", "transcript", "search", "summary", start=False
    )
    processor_service = component_core.app[PROCESSOR_SERVICE_KEY]

    async with session_manager.session() as session:
        # File 9101: All tasks completed with current versions -> should NOT be enqueued
        # File 9102: Missing OCR_EXTRACTION task -> needs OCR backfill
        # File 9103: Has EMBEDDING_GENERATION with data="old-model" -> needs embedding backfill
        # File 9104: Missing SUMMARY_GENERATION task -> needs summary backfill
        # File 9105: Has legacy OCR_EXTRACTION (data=None) -> needs v2 title OCR backfill
        for fid in (9101, 9102, 9103, 9104, 9105):
            session.add(
                UserFileDO(
                    id=fid,
                    user_id=1,
                    file_name=f"f{fid}.note",
                    storage_key=f"k{fid}",
                    md5="m",
                    is_active="Y",
                )
            )
            session.add(
                NotePageContentDO(
                    file_id=fid,
                    page_index=0,
                    page_id="p0",
                    content_hash="h",
                )
            )
            session.add(
                SystemTaskDO(
                    user_id=1,
                    entity_id=fid,
                    task_type="HASHING",
                    key="global",
                    status="COMPLETED",
                    data="v3",
                )
            )
            session.add(
                SystemTaskDO(
                    user_id=1,
                    entity_id=fid,
                    task_type="NOTE_METADATA",
                    key="global",
                    status="COMPLETED",
                    data="v1",
                )
            )
            session.add(
                SystemTaskDO(
                    user_id=1,
                    entity_id=fid,
                    task_type="PNG_CONVERSION",
                    key="page_p0",
                    status="COMPLETED",
                    data="v2",
                )
            )

        session.add_all(
            [
                # 9101: Complete for OCR, EMBEDDING ("new-model"), and SUMMARY
                SystemTaskDO(
                    user_id=1,
                    entity_id=9101,
                    task_type="OCR_EXTRACTION",
                    key="page_p0",
                    status="COMPLETED",
                    data="v2",
                ),
                SystemTaskDO(
                    user_id=1,
                    entity_id=9101,
                    task_type="EMBEDDING_GENERATION",
                    key="page_p0",
                    status="COMPLETED",
                    data="new-model",
                ),
                SystemTaskDO(
                    user_id=1,
                    entity_id=9101,
                    task_type="SUMMARY_GENERATION",
                    key="global",
                    status="COMPLETED",
                ),
                # 9102: Missing OCR_EXTRACTION (and EMBEDDING_GENERATION)
                SystemTaskDO(
                    user_id=1,
                    entity_id=9102,
                    task_type="SUMMARY_GENERATION",
                    key="global",
                    status="COMPLETED",
                ),
                # 9103: EMBEDDING_GENERATION completed with old-model
                SystemTaskDO(
                    user_id=1,
                    entity_id=9103,
                    task_type="OCR_EXTRACTION",
                    key="page_p0",
                    status="COMPLETED",
                    data="v2",
                ),
                SystemTaskDO(
                    user_id=1,
                    entity_id=9103,
                    task_type="EMBEDDING_GENERATION",
                    key="page_p0",
                    status="COMPLETED",
                    data="old-model",
                ),
                SystemTaskDO(
                    user_id=1,
                    entity_id=9103,
                    task_type="SUMMARY_GENERATION",
                    key="global",
                    status="COMPLETED",
                ),
                # 9104: Missing SUMMARY_GENERATION
                SystemTaskDO(
                    user_id=1,
                    entity_id=9104,
                    task_type="OCR_EXTRACTION",
                    key="page_p0",
                    status="COMPLETED",
                    data="v2",
                ),
                SystemTaskDO(
                    user_id=1,
                    entity_id=9104,
                    task_type="EMBEDDING_GENERATION",
                    key="page_p0",
                    status="COMPLETED",
                    data="new-model",
                ),
                # 9105: Legacy OCR_EXTRACTION (data=None) needs v2 title OCR backfill
                SystemTaskDO(
                    user_id=1,
                    entity_id=9105,
                    task_type="OCR_EXTRACTION",
                    key="page_p0",
                    status="COMPLETED",
                    data=None,
                ),
                SystemTaskDO(
                    user_id=1,
                    entity_id=9105,
                    task_type="EMBEDDING_GENERATION",
                    key="page_p0",
                    status="COMPLETED",
                    data="new-model",
                ),
                SystemTaskDO(
                    user_id=1,
                    entity_id=9105,
                    task_type="SUMMARY_GENERATION",
                    key="global",
                    status="COMPLETED",
                ),
            ]
        )
        await session.commit()

    await processor_service.recover_missing_tasks()

    assert ProcessingFile(1, 9101) not in processor_service.processing_files
    assert {
        ProcessingFile(1, 9102),
        ProcessingFile(1, 9103),
        ProcessingFile(1, 9104),
        ProcessingFile(1, 9105),
    }.issubset(processor_service.processing_files)


async def test_sync_completed_event_enqueues_new_and_updated_notes(
    session_manager: DatabaseSessionManager,
    processor_service: ProcessorService,
    file_service: FileService,
    blob_storage: BlobStorage,
    test_user_id: int,
) -> None:
    """Verify SyncCompletedEvent enqueues new notes and notes whose HASHING checkpoint was invalidated on overwrite."""
    processor_service.set_modules([PageHashingModule(file_service=file_service)])

    await blob_storage.put(USER_DATA_BUCKET, "k_old", b"old-content")
    await blob_storage.put(USER_DATA_BUCKET, "k_new", b"new-content")
    old_md5 = hashlib.md5(b"old-content").hexdigest()
    new_md5 = hashlib.md5(b"new-content").hexdigest()

    # Upload initial note and mark its HASHING checkpoint COMPLETED
    entity = await file_service.finish_upload(
        "test@example.com", "updated.note", "/Note", old_md5, inner_name="k_old"
    )
    async with session_manager.session() as session:
        session.add_all(
            [
                SystemTaskDO(
                    user_id=test_user_id,
                    entity_id=entity.id,
                    task_type=TaskType.PAGE_HASHING,
                    key="global",
                    status="COMPLETED",
                    data="v3",
                ),
                # Up-to-date note -> skip
                UserFileDO(
                    id=9201,
                    user_id=test_user_id,
                    file_name="unchanged.note",
                    storage_key="k9201",
                    md5="m1",
                    is_active="Y",
                ),
                SystemTaskDO(
                    user_id=test_user_id,
                    entity_id=9201,
                    task_type=TaskType.PAGE_HASHING,
                    key="global",
                    status="COMPLETED",
                    data="v3",
                ),
                # Brand-new note for test_user_id (no tasks yet) -> enqueue
                UserFileDO(
                    id=9203,
                    user_id=test_user_id,
                    file_name="new.note",
                    storage_key="k9203",
                    md5="m3",
                    is_active="Y",
                ),
                # Unprocessed note belonging to another user -> skip
                UserFileDO(
                    id=9204,
                    user_id=test_user_id + 999,
                    file_name="other_user.note",
                    storage_key="k9204",
                    md5="m4",
                    is_active="Y",
                ),
            ]
        )
        await session.commit()

    # Subscribe processor_service to file_service's event_bus and overwrite updated.note:
    # finish_upload publishes NoteUpdatedEvent(defer_processing=True), which invalidates
    # the PAGE_HASHING checkpoint without enqueueing the file until SyncCompletedEvent.
    assert file_service.event_bus is not None
    file_service.event_bus.subscribe(
        NoteUpdatedEvent, processor_service.handle_note_updated
    )
    await file_service.finish_upload(
        "test@example.com", "updated.note", "/Note", new_md5, inner_name="k_new"
    )
    await asyncio.sleep(0.05)
    assert (
        ProcessingFile(test_user_id, entity.id)
        not in processor_service.processing_files
    )

    await processor_service.handle_sync_completed(
        SyncCompletedEvent(user_id=test_user_id)
    )

    assert ProcessingFile(test_user_id, 9201) not in processor_service.processing_files
    assert (
        ProcessingFile(test_user_id + 999, 9204)
        not in processor_service.processing_files
    )
    assert {
        ProcessingFile(test_user_id, entity.id),
        ProcessingFile(test_user_id, 9203),
    }.issubset(processor_service.processing_files)


async def test_get_file_processing_statuses(
    processor_service: ProcessorService,
    session_manager: DatabaseSessionManager,
    test_user_id: int,
) -> None:
    """Verify batched file processing status aggregation, ownership scoping, and queue overrides."""
    assert await processor_service.get_file_processing_statuses(test_user_id, []) == {}

    other_user_id = test_user_id + 999
    async with session_manager.session() as session:
        for fid in (10, 20, 30, 40, 60):
            session.add(
                UserFileDO(
                    id=fid,
                    user_id=test_user_id,
                    file_name=f"Note{fid}.note",
                    directory_id=0,
                )
            )
        session.add(
            UserFileDO(
                id=77,
                user_id=other_user_id,
                file_name="OtherUser.note",
                directory_id=0,
            )
        )
        session.add_all(
            [
                SystemTaskDO(
                    user_id=test_user_id,
                    entity_id=10,
                    task_type="PNG",
                    key="p0",
                    status="FAILED",
                ),
                SystemTaskDO(
                    user_id=test_user_id,
                    entity_id=10,
                    task_type="OCR",
                    key="p0",
                    status="COMPLETED",
                ),
                SystemTaskDO(
                    user_id=test_user_id,
                    entity_id=20,
                    task_type="PNG",
                    key="p0",
                    status="PROCESSING",
                ),
                SystemTaskDO(
                    user_id=test_user_id,
                    entity_id=30,
                    task_type="PNG",
                    key="p0",
                    status="COMPLETED",
                ),
                SystemTaskDO(
                    user_id=test_user_id,
                    entity_id=40,
                    task_type="PNG",
                    key="p0",
                    status="PENDING",
                ),
                SystemTaskDO(
                    user_id=other_user_id,
                    entity_id=77,
                    task_type="PNG",
                    key="p0",
                    status="FAILED",
                ),
            ]
        )
        await session.commit()

    statuses = await processor_service.get_file_processing_statuses(
        user_id=test_user_id,
        file_ids=[10, 20, 30, 40, 50, 60, 77],
    )
    assert statuses == {
        10: ProcessingStatus.FAILED,
        20: ProcessingStatus.PROCESSING,
        30: ProcessingStatus.COMPLETED,
        40: ProcessingStatus.PENDING,
        50: ProcessingStatus.NONE,
        60: ProcessingStatus.NONE,
        77: ProcessingStatus.NONE,
    }

    # Enqueue files via the public NoteUpdatedEvent handler (workers not started):
    # - 60 has no SystemTaskDO rows yet -> PENDING
    # - 30 was previously COMPLETED and is now re-queued -> PENDING
    # - 20 already has an active PROCESSING task -> PROCESSING
    for fid in (20, 30, 60):
        await processor_service.handle_note_updated(
            NoteUpdatedEvent(
                file_id=fid,
                user_id=test_user_id,
                file_path=f"/Note/Note{fid}.note",
            )
        )

    queued_statuses = await processor_service.get_file_processing_statuses(
        user_id=test_user_id,
        file_ids=[20, 30, 60],
    )
    assert queued_statuses == {
        20: ProcessingStatus.PROCESSING,
        30: ProcessingStatus.PENDING,
        60: ProcessingStatus.PENDING,
    }


class _GroundTruthVisionOcrModel(OcrModel):
    """Test OCR model that validates the rendered PNG image and returns ground-truth text."""

    def __init__(self) -> None:
        self.page_map: dict[str, str] = {}
        self.processed_page_ids: list[str] = []

    @property
    def provider(self) -> str:
        return "fake"

    @property
    def model_id(self) -> str:
        return "synthetic-ground-truth-ocr-v1"

    def register(self, synth: SyntheticNotebook) -> None:
        for page in synth.pages:
            self.page_map[page.page_id] = page.text

    async def extract_text(self, png_data: bytes, prompt: str) -> str:
        with Image.open(io.BytesIO(png_data)) as img:
            assert img.size == (fileformat.PAGE_WIDTH, fileformat.PAGE_HEIGHT)
            lum = np.asarray(img.convert("L"), dtype=np.uint8)
            assert int((lum < 64).sum()) > 200

        for pid, text in self.page_map.items():
            if pid in prompt:
                self.processed_page_ids.append(pid)
                return text

        raise AssertionError(
            f"Prompt did not match any registered synthetic PAGEID: {prompt}"
        )


async def test_synthetic_handwriting_notebook_full_pipeline_and_incremental_append(
    storage_root: Path,
    blob_storage: BlobStorage,
    user_service: UserService,
    session_manager: DatabaseSessionManager,
    test_user_id: int,
) -> None:
    event_bus = LocalEventBus()
    file_service = FileService(
        storage_root=storage_root,
        blob_storage=blob_storage,
        user_service=user_service,
        session_manager=session_manager,
        event_bus=event_bus,
    )
    summary_service = SummaryService(
        user_service=user_service,
        session_manager=session_manager,
    )
    embedding_model = FakeEmbeddingModel()
    summary_model = FakeSummaryModel()
    ocr_model = _GroundTruthVisionOcrModel()

    processor = ProcessorService(
        event_bus=event_bus,
        session_manager=session_manager,
        file_service=file_service,
    )
    processor.set_modules(
        [
            PageHashingModule(file_service),
            NoteMetadataModule(file_service),
            PngConversionModule(file_service),
            OcrModule(file_service, ocr_model),
            EmbeddingModule(file_service, embedding_model),
            SummaryModule(file_service, summary_service, summary_model),
        ]
    )
    search_service = SearchService(
        session_manager=session_manager,
        embedding_model=embedding_model,
    )
    transcript_service = TranscriptService(session_manager=session_manager)

    synth = build_synthetic_notebook(
        pages=[
            "# Architecture Notes\n\n- [x] Designed RLE bitmap encoder #storage\n- Verified round-trip lossless decoding",
            "# Field Study\n\n- [ ] Test telescope alignment under clear skies #astronomy",
        ],
        style="handwriting",
        background="ruled",
        base_date=datetime(2026, 2, 10, 9, 0, tzinfo=UTC),
        seed=21,
    )
    ocr_model.register(synth)
    assert len(synth.pages) == 2

    storage_key = "synth-journal-001.note"
    await blob_storage.put(USER_DATA_BUCKET, storage_key, synth.data)

    file_id = 501
    async with session_manager.session() as session:
        session.add(
            UserFileDO(
                id=file_id,
                user_id=test_user_id,
                directory_id=0,
                file_name="ResearchJournal.note",
                is_folder="N",
                is_active="Y",
                storage_key=storage_key,
                md5=hashlib.md5(synth.data).hexdigest(),
                size=len(synth.data),
                create_time=1770685200000,
                update_time=1770685200000,
            )
        )
        await session.commit()

    ok = await processor.process_file(file_id, user_id=test_user_id)
    assert ok is True
    assert set(ocr_model.processed_page_ids) == {
        synth.pages[0].page_id,
        synth.pages[1].page_id,
    }

    for page in synth.pages:
        assert await blob_storage.exists(
            CACHE_BUCKET, get_page_png_path(file_id, page.page_id)
        )

    transcript = await transcript_service.get_transcript(
        user_id=test_user_id, file_id=file_id
    )
    assert transcript is not None
    assert "Designed RLE bitmap encoder" in transcript
    assert "telescope alignment" in transcript

    feb11_results = await search_service.search_chunks(
        user_id=test_user_id,
        query="telescope alignment",
        date_after="2026-02-11",
    )
    assert len(feb11_results) == 1
    assert feb11_results[0].page_id == synth.pages[1].page_id
    assert feb11_results[0].date == "2026-02-11"

    async with session_manager.session() as session:
        summaries = (
            (
                await session.execute(
                    select(SummaryDO).where(SummaryDO.file_id == file_id)
                )
            )
            .scalars()
            .all()
        )
        assert len(summaries) == 1
        assert summaries[0].unique_identifier == get_summary_id(test_user_id, file_id)
        assert summaries[0].parent_unique_identifier == get_ai_summaries_group_id(
            test_user_id
        )

    ocr_model.processed_page_ids.clear()
    updated_synth = append_synthetic_page(
        synth,
        "# Launch Retrospective\n\n- [x] Shipped CLI `supernote create` command #release",
        created_at=datetime(2026, 2, 12, 10, 0, tzinfo=UTC),
    )
    ocr_model.register(updated_synth)
    assert len(updated_synth.pages) == 3

    await blob_storage.put(USER_DATA_BUCKET, storage_key, updated_synth.data)
    async with session_manager.session() as session:
        file_row = await session.get(UserFileDO, file_id)
        assert file_row is not None
        file_row.md5 = hashlib.md5(updated_synth.data).hexdigest()
        file_row.size = len(updated_synth.data)
        await session.commit()

    ok2 = await processor.process_file(file_id, user_id=test_user_id)
    assert ok2 is True
    assert updated_synth.pages[2].page_id in ocr_model.processed_page_ids

    updated_transcript = await transcript_service.get_transcript(
        user_id=test_user_id, file_id=file_id
    )
    assert updated_transcript is not None
    assert "Launch Retrospective" in updated_transcript


async def test_file_lock_serializes_process_and_delete_and_evicts_lock(
    processor_service: ProcessorService,
) -> None:
    events_log: list[str] = []
    in_process = asyncio.Event()
    allow_finish = asyncio.Event()

    class LockingTestModule(ProcessorModule):
        @property
        def name(self) -> str:
            return "LockingTestModule"

        @property
        def task_type(self) -> TaskType:
            return TaskType.PAGE_HASHING

        async def run_if_needed(self, *args: object, **kwargs: object) -> bool:
            return True

        async def process(self, file_id: int, *args: object, **kwargs: object) -> None:
            events_log.append(f"process_start:{file_id}")
            in_process.set()
            await allow_finish.wait()
            events_log.append(f"process_end:{file_id}")

        async def cleanup_file(
            self,
            file_id: int,
            user_id: int,
            session_manager: DatabaseSessionManager,
        ) -> None:
            events_log.append(f"cleanup:{file_id}:{user_id}")

    processor_service.set_modules([LockingTestModule()])

    proc_task = asyncio.create_task(processor_service.process_file(777, user_id=42))
    await in_process.wait()

    del_task = asyncio.create_task(
        processor_service.handle_vfs_item_purged(
            VfsItemPurgedEvent(item_id=777, user_id=42, name="locked.note")
        )
    )
    await asyncio.sleep(0.02)
    # Delete must wait until in-flight process_file releases the per-file lock
    assert events_log == ["process_start:777"]
    assert (
        ProcessorWorkItem(TaskEntityType.FILE, 42, 777)
        in processor_service._entity_locks
    )

    allow_finish.set()
    await asyncio.gather(proc_task, del_task)

    assert events_log == [
        "process_start:777",
        "process_end:777",
        "cleanup:777:42",
    ]
    assert processor_service._entity_locks == {}
    assert processor_service._entity_lock_refcounts == {}


async def test_handle_note_deleted_removes_note_and_page_metadata(
    component_core: ServerCore,
    load_components: LoadComponents,
    session_manager: DatabaseSessionManager,
    test_user_id: int,
) -> None:
    """Verify VfsItemPurgedEvent purges note, page, and title metadata via NoteMetadataModule.cleanup_file."""
    await load_components("processor", "note_metadata", start=False)
    processor_service = component_core.app[PROCESSOR_SERVICE_KEY]

    async with session_manager.session() as session:
        session.add_all(
            [
                NoteMetadataDO(
                    user_id=test_user_id, file_id=601, file_type="note", total_pages=1
                ),
                NotePageMetadataDO(
                    user_id=test_user_id, file_id=601, page_index=0, page_id="p0"
                ),
                NoteTitleDO(
                    user_id=test_user_id, file_id=601, title_index=0, page_index=0
                ),
                NoteMetadataDO(
                    user_id=test_user_id, file_id=602, file_type="note", total_pages=1
                ),
                NotePageMetadataDO(
                    user_id=test_user_id, file_id=602, page_index=0, page_id="p0"
                ),
                NoteTitleDO(
                    user_id=test_user_id, file_id=602, title_index=0, page_index=0
                ),
            ]
        )
        await session.commit()

    # Non-.note files and folders are ignored.
    await processor_service.handle_vfs_item_purged(
        VfsItemPurgedEvent(item_id=602, user_id=test_user_id, name="doc.pdf")
    )
    await processor_service.handle_vfs_item_purged(
        VfsItemPurgedEvent(
            item_id=602, user_id=test_user_id, name="folder.note", is_folder=True
        )
    )

    await processor_service.handle_vfs_item_purged(
        VfsItemPurgedEvent(item_id=601, user_id=test_user_id, name="note.note")
    )

    async with session_manager.session() as session:
        assert await session.get(NoteMetadataDO, (test_user_id, 601)) is None
        assert await session.get(NotePageMetadataDO, (test_user_id, 601, 0)) is None
        assert await session.get(NoteTitleDO, (test_user_id, 601, 0)) is None
        assert await session.get(NoteMetadataDO, (test_user_id, 602)) is not None
        assert await session.get(NotePageMetadataDO, (test_user_id, 602, 0)) is not None
        assert await session.get(NoteTitleDO, (test_user_id, 602, 0)) is not None


async def test_recover_missing_tasks_enqueues_legacy_hashing_version(
    processor_service: ProcessorService,
    session_manager: DatabaseSessionManager,
    file_service: FileService,
    test_user_id: int,
) -> None:
    """Verify recover_missing_tasks re-enqueues files hashed by an older PageHashingModule version."""
    processor_service.set_modules([PageHashingModule(file_service)])

    async with session_manager.session() as session:
        session.add_all(
            [
                UserFileDO(
                    id=9301,
                    user_id=test_user_id,
                    file_name="legacy_hash.note",
                    storage_key="k9301",
                    is_active="Y",
                ),
                SystemTaskDO(
                    user_id=test_user_id,
                    entity_id=9301,
                    task_type=TaskType.PAGE_HASHING,
                    key="global",
                    status="COMPLETED",
                    data=None,
                ),
                UserFileDO(
                    id=9302,
                    user_id=test_user_id,
                    file_name="current_hash.note",
                    storage_key="k9302",
                    is_active="Y",
                ),
                SystemTaskDO(
                    user_id=test_user_id,
                    entity_id=9302,
                    task_type=TaskType.PAGE_HASHING,
                    key="global",
                    status="COMPLETED",
                    data="v3",
                ),
            ]
        )
        await session.commit()

    await processor_service.recover_missing_tasks()

    assert ProcessingFile(test_user_id, 9301) in processor_service.processing_files
    assert ProcessingFile(test_user_id, 9302) not in processor_service.processing_files


async def test_process_file_and_queue_pause_metrics(
    session_manager: DatabaseSessionManager,
    file_service: FileService,
    summary_service: SummaryService,
) -> None:
    """Verify full/on-demand `.note` run metrics, lock-wait exclusion, and queue_paused gauge."""
    coordination = SqliteCoordinationService(session_manager)
    await coordination.set_value("queue_paused", "true")

    processor = ProcessorService(
        event_bus=LocalEventBus(),
        session_manager=session_manager,
        file_service=file_service,
        coordination_service=coordination,
        concurrency=0,
    )
    assert REGISTRY.get_sample_value("supernote_processor_queue_paused") == 0.0

    await processor.start()
    try:
        assert REGISTRY.get_sample_value("supernote_processor_queue_paused") == 1.0
        await processor.resume()
        assert REGISTRY.get_sample_value("supernote_processor_queue_paused") == 0.0
        await processor.pause()
        assert REGISTRY.get_sample_value("supernote_processor_queue_paused") == 1.0
    finally:
        await processor.stop()

    full_ok = {"mode": "full", "status": "success"}
    full_fail = {"mode": "full", "status": "failure"}
    on_demand_ok = {"mode": "on_demand", "status": "success"}
    on_demand_cancel = {"mode": "on_demand", "status": "cancelled"}

    before_full_ok = (
        REGISTRY.get_sample_value("supernote_note_processing_runs_total", full_ok)
        or 0.0
    )
    before_full_fail = (
        REGISTRY.get_sample_value("supernote_note_processing_runs_total", full_fail)
        or 0.0
    )
    before_on_demand_ok = (
        REGISTRY.get_sample_value("supernote_note_processing_runs_total", on_demand_ok)
        or 0.0
    )
    before_on_demand_cancel = (
        REGISTRY.get_sample_value(
            "supernote_note_processing_runs_total", on_demand_cancel
        )
        or 0.0
    )
    before_on_demand_sum = (
        REGISTRY.get_sample_value(
            "supernote_note_processing_duration_seconds_sum", {"mode": "on_demand"}
        )
        or 0.0
    )

    # Unregistered modules -> returns False -> recorded as `status="failure"`
    assert await processor.process_file(9401, user_id=1) is False
    assert (
        REGISTRY.get_sample_value("supernote_note_processing_runs_total", full_fail)
        == before_full_fail + 1.0
    )

    should_fail = False
    block_event = asyncio.Event()
    in_hashing = asyncio.Event()

    class ControllableHashing(ProcessorModule):
        @property
        def name(self) -> str:
            return "ControllableHashing"

        @property
        def task_type(self) -> TaskType:
            return TaskType.PAGE_HASHING

        async def run_if_needed(self, *args: object, **kwargs: object) -> bool:
            return True

        async def process(self, *args: object, **kwargs: object) -> None:
            in_hashing.set()
            await block_event.wait()
            if should_fail:
                raise RuntimeError("hashing boom")

    processor.set_modules([ControllableHashing()])

    # Hold `_file_lock(1, 9402)` via a full run for ~120ms while an on-demand run waits on the lock;
    # the on-demand run's observed duration must exclude that lock contention wait!
    full_task = asyncio.create_task(processor.process_file(9402, user_id=1))
    await in_hashing.wait()
    on_demand_task = asyncio.create_task(
        processor.process_file(
            9402,
            user_id=1,
            task_types={TaskType.PAGE_HASHING},
            page_indices={0},
        )
    )
    await asyncio.sleep(0.12)
    block_event.set()
    assert await full_task is True
    assert await on_demand_task is True

    after_on_demand_sum = (
        REGISTRY.get_sample_value(
            "supernote_note_processing_duration_seconds_sum", {"mode": "on_demand"}
        )
        or 0.0
    )
    assert after_on_demand_sum - before_on_demand_sum < 0.08

    # Module failure -> returns False -> `status="failure"`
    should_fail = True
    assert await processor.process_file(9403, user_id=1) is False

    # Cancellation mid-run -> `status="cancelled"`
    should_fail = False
    block_event.clear()
    in_hashing.clear()
    cancel_task = asyncio.create_task(
        processor.process_file(9404, user_id=1, task_types={TaskType.PAGE_HASHING})
    )
    await in_hashing.wait()
    cancel_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancel_task

    assert (
        REGISTRY.get_sample_value("supernote_note_processing_runs_total", full_ok)
        == before_full_ok + 1.0
    )
    assert (
        REGISTRY.get_sample_value("supernote_note_processing_runs_total", full_fail)
        == before_full_fail + 2.0
    )
    assert (
        REGISTRY.get_sample_value("supernote_note_processing_runs_total", on_demand_ok)
        == before_on_demand_ok + 1.0
    )
    assert (
        REGISTRY.get_sample_value(
            "supernote_note_processing_runs_total", on_demand_cancel
        )
        == before_on_demand_cancel + 1.0
    )


async def test_processor_queue_size_and_module_metric_seeding(
    session_manager: DatabaseSessionManager,
    file_service: FileService,
    summary_service: SummaryService,
) -> None:
    """Verify `queue_size` tracks queued backlog and `set_modules` seeds per-module metrics."""
    processor = ProcessorService(
        event_bus=LocalEventBus(),
        session_manager=session_manager,
        file_service=file_service,
        concurrency=0,
    )

    await processor.handle_note_updated(
        NoteUpdatedEvent(file_id=9501, user_id=1, file_path="/Note/a.note")
    )
    await processor.handle_note_updated(
        NoteUpdatedEvent(file_id=9503, user_id=1, file_path="/Note/b.note")
    )
    assert REGISTRY.get_sample_value("supernote_processor_queue_size") == 2.0

    class _NoopHashing(ProcessorModule):
        @property
        def name(self) -> str:
            return "NoopHashing9501"

        @property
        def task_type(self) -> TaskType:
            return TaskType.PAGE_HASHING

        async def process(self, *args: object, **kwargs: object) -> None:
            return None

    processor.set_modules([_NoopHashing()])
    for status in ("success", "failure", "skipped", "cancelled"):
        assert (
            REGISTRY.get_sample_value(
                "supernote_processor_tasks_total",
                {"module": "NoopHashing9501", "status": status},
            )
            == 0.0
        )
    assert (
        REGISTRY.get_sample_value(
            "supernote_processor_task_duration_seconds_count",
            {"module": "NoopHashing9501"},
        )
        == 0.0
    )


class _DagStubModule(ProcessorModule):
    """Configurable DAG module for testing multi-wave scheduling and branch failures."""

    def __init__(
        self,
        task_type: str,
        *,
        scope: TaskScope,
        depends_on: tuple[str, ...] = (),
        enabled: bool = True,
        fail_pages: set[str] | None = None,
        fail_file: bool = False,
        log: list[str] | None = None,
    ) -> None:
        self._task_type = task_type
        self._scope = scope
        self._depends_on = depends_on
        self._enabled = enabled
        self._fail_pages = fail_pages or set()
        self._fail_file = fail_file
        self._log = log
        self.calls: list[tuple[int, int | None, str | None]] = []

    @property
    def name(self) -> str:
        return f"Dag_{self._task_type}"

    @property
    def task_type(self) -> str:
        return self._task_type

    @property
    def scope(self) -> TaskScope:
        return self._scope

    @property
    def depends_on(self) -> tuple[str, ...]:
        return self._depends_on

    @property
    def enabled(self) -> bool:
        return self._enabled

    async def process(
        self,
        file_id: int,
        session_manager: DatabaseSessionManager,
        page_index: int | None = None,
        page_id: str | None = None,
        **kwargs: object,
    ) -> None:
        self.calls.append((file_id, page_index, page_id))
        if self._log is not None:
            self._log.append(f"{self._task_type}:{page_id or 'global'}")
        if self._fail_file or (page_id is not None and page_id in self._fail_pages):
            raise RuntimeError(f"{self._task_type} boom")

    async def cleanup_file(
        self,
        file_id: int,
        user_id: int,
        session_manager: DatabaseSessionManager,
    ) -> None:
        if self._log is not None:
            self._log.append(f"cleanup:{self._task_type}")


async def test_dag_multi_wave_file_page_file_page_and_reverse_cleanup(
    processor_service: ProcessorService,
    session_manager: DatabaseSessionManager,
) -> None:
    """Multi-wave DAG runs FILE -> PAGE -> FILE -> PAGE in order and cleans up in reverse topo order."""
    log: list[str] = []
    file_id = 9601
    async with session_manager.session() as session:
        session.add(
            UserFileDO(
                id=file_id,
                user_id=1,
                file_name="multi_wave.note",
                storage_key="k9601",
                md5="m",
                is_active="Y",
            )
        )
        session.add_all(
            [
                NotePageContentDO(
                    file_id=file_id, page_index=0, page_id="p0", content_hash="h0"
                ),
                NotePageContentDO(
                    file_id=file_id, page_index=1, page_id="p1", content_hash="h1"
                ),
            ]
        )
        await session.commit()

    processor_service.set_modules(
        [
            _DagStubModule("W1_FILE", scope=TaskScope.FILE, log=log),
            _DagStubModule(
                "W2_PAGE", scope=TaskScope.PAGE, depends_on=("W1_FILE",), log=log
            ),
            _DagStubModule(
                "W3_FILE", scope=TaskScope.FILE, depends_on=("W2_PAGE",), log=log
            ),
            _DagStubModule(
                "W4_PAGE", scope=TaskScope.PAGE, depends_on=("W3_FILE",), log=log
            ),
        ]
    )

    assert await processor_service.process_file(file_id, user_id=1) is True

    # W1_FILE precedes all W2_PAGE; all W2_PAGE precede W3_FILE; W3_FILE precedes all W4_PAGE.
    w1_idx = log.index("W1_FILE:global")
    w2_indices = [log.index("W2_PAGE:p0"), log.index("W2_PAGE:p1")]
    w3_idx = log.index("W3_FILE:global")
    w4_indices = [log.index("W4_PAGE:p0"), log.index("W4_PAGE:p1")]
    assert w1_idx < min(w2_indices)
    assert max(w2_indices) < w3_idx
    assert w3_idx < min(w4_indices)

    # Deletion runs cleanup_file in reverse topological order.
    log.clear()
    await processor_service.handle_vfs_item_purged(
        VfsItemPurgedEvent(item_id=file_id, user_id=1, name="dag.note")
    )
    assert log == [
        "cleanup:W4_PAGE",
        "cleanup:W3_FILE",
        "cleanup:W2_PAGE",
        "cleanup:W1_FILE",
    ]


async def test_dag_branch_isolated_page_failure_and_failure_events(
    processor_service: ProcessorService,
    session_manager: DatabaseSessionManager,
) -> None:
    """A page branch failure stalls only its descendants; sibling branches and unrelated FILE fan-ins still run."""
    file_id = 9602
    async with session_manager.session() as session:
        session.add(
            UserFileDO(
                id=file_id,
                user_id=1,
                file_name="branch_fail.note",
                storage_key="k9602",
                md5="m",
                is_active="Y",
            )
        )
        session.add_all(
            [
                NotePageContentDO(
                    file_id=file_id, page_index=0, page_id="p0", content_hash="h0"
                ),
                NotePageContentDO(
                    file_id=file_id, page_index=1, page_id="p1", content_hash="h1"
                ),
            ]
        )
        await session.commit()

    failed_events: list[NoteProcessingFailedEvent] = []

    async def on_failed(ev: NoteProcessingFailedEvent) -> None:
        failed_events.append(ev)

    processor_service.event_bus.subscribe(
        NoteProcessingFailedEvent,
        on_failed,
        inline=True,
    )

    hashing = _DagStubModule("HASHING", scope=TaskScope.FILE)
    ocr = _DagStubModule("OCR", scope=TaskScope.PAGE, depends_on=("HASHING",))
    embedding = _DagStubModule(
        "EMBEDDING",
        scope=TaskScope.PAGE,
        depends_on=("OCR",),
        fail_pages={"p1"},
    )
    emb_child = _DagStubModule(
        "EMB_CHILD", scope=TaskScope.PAGE, depends_on=("EMBEDDING",)
    )
    sibling = _DagStubModule("SIBLING", scope=TaskScope.PAGE, depends_on=("OCR",))
    summary = _DagStubModule(
        "SUMMARY", scope=TaskScope.FILE, depends_on=("OCR",), fail_file=True
    )

    processor_service.set_modules(
        [hashing, ocr, embedding, emb_child, sibling, summary]
    )

    assert await processor_service.process_file(file_id, user_id=1) is False
    # Sibling page branch ran on BOTH pages despite EMBEDDING failing on p1.
    assert {c[2] for c in sibling.calls} == {"p0", "p1"}
    # EMB_CHILD only ran on p0, skipped on p1.
    assert {c[2] for c in emb_child.calls} == {"p0"}
    # SUMMARY depends on OCR (succeeded on all pages), so it STILL ran despite EMBEDDING failing.
    assert len(summary.calls) == 1

    # Both the page failure (EMBEDDING on p1) and the post-module failure (SUMMARY global) emitted events.
    assert {(e.module_name, e.page_id) for e in failed_events} == {
        ("Dag_EMBEDDING", "p1"),
        ("Dag_SUMMARY", None),
    }


async def test_recover_missing_tasks_skips_tasks_with_disabled_upstream(
    processor_service: ProcessorService,
    session_manager: DatabaseSessionManager,
) -> None:
    """recover_missing_tasks does not re-enqueue files for enabled tasks whose upstream dep is disabled."""
    file_id = 9604
    async with session_manager.session() as session:
        session.add(
            UserFileDO(
                id=file_id,
                user_id=1,
                file_name="disabled_upstream.note",
                storage_key="k9604",
                md5="m",
                is_active="Y",
            )
        )
        session.add(
            NotePageContentDO(
                file_id=file_id, page_index=0, page_id="p0", content_hash="h0"
            )
        )
        session.add_all(
            [
                SystemTaskDO(
                    user_id=1,
                    entity_id=file_id,
                    task_type="HASHING",
                    key="global",
                    status="COMPLETED",
                ),
                SystemTaskDO(
                    user_id=1,
                    entity_id=file_id,
                    task_type="PNG_CONVERSION",
                    key="page_p0",
                    status="COMPLETED",
                ),
            ]
        )
        await session.commit()

    processor_service.set_modules(
        [
            _DagStubModule("HASHING", scope=TaskScope.FILE, enabled=True),
            _DagStubModule(
                "PNG_CONVERSION",
                scope=TaskScope.PAGE,
                depends_on=("HASHING",),
                enabled=True,
            ),
            _DagStubModule(
                "OCR_EXTRACTION",
                scope=TaskScope.PAGE,
                depends_on=("PNG_CONVERSION",),
                enabled=False,
            ),
            _DagStubModule(
                "EMBEDDING_GENERATION",
                scope=TaskScope.PAGE,
                depends_on=("OCR_EXTRACTION",),
                enabled=True,
            ),
            _DagStubModule(
                "SUMMARY_GENERATION",
                scope=TaskScope.FILE,
                depends_on=("OCR_EXTRACTION",),
                enabled=True,
            ),
        ]
    )

    await processor_service.recover_missing_tasks()
    assert processor_service.queue.empty()


async def test_on_demand_partial_run_pulls_ancestors_and_skips_post_file_and_event(
    processor_service: ProcessorService,
    session_manager: DatabaseSessionManager,
) -> None:
    """On-demand process_file(task_types={PNG}, page_indices={0}) pulls in HASHING and skips SUMMARY/event."""
    file_id = 9605
    async with session_manager.session() as session:
        session.add(
            UserFileDO(
                id=file_id,
                user_id=1,
                file_name="on_demand.note",
                storage_key="k9605",
                md5="m",
                is_active="Y",
            )
        )
        session.add_all(
            [
                NotePageContentDO(
                    file_id=file_id, page_index=0, page_id="p0", content_hash="h0"
                ),
                NotePageContentDO(
                    file_id=file_id, page_index=1, page_id="p1", content_hash="h1"
                ),
            ]
        )
        await session.commit()

    completed_events: list[NoteProcessingCompletedEvent] = []

    async def on_completed(ev: NoteProcessingCompletedEvent) -> None:
        completed_events.append(ev)

    processor_service.event_bus.subscribe(
        NoteProcessingCompletedEvent,
        on_completed,
        inline=True,
    )

    hashing = _DagStubModule(TaskType.PAGE_HASHING, scope=TaskScope.FILE)
    png = _DagStubModule(
        TaskType.PNG_CONVERSION,
        scope=TaskScope.PAGE,
        depends_on=(TaskType.PAGE_HASHING,),
    )
    summary = _DagStubModule(
        TaskType.SUMMARY_GENERATION,
        scope=TaskScope.FILE,
        depends_on=(TaskType.PNG_CONVERSION,),
    )
    processor_service.set_modules([hashing, png, summary])

    assert (
        await processor_service.process_file(
            file_id, user_id=1, task_types={TaskType.PNG_CONVERSION}, page_indices={0}
        )
        is True
    )
    assert len(hashing.calls) == 1
    assert [c[2] for c in png.calls] == ["p0"]
    assert summary.calls == []
    assert completed_events == []


async def test_empty_note_does_not_mark_failed_upstream_page_branch_succeeded(
    processor_service: ProcessorService,
    session_manager: DatabaseSessionManager,
) -> None:
    """On a 0-page note, a PAGE branch whose upstream FILE task failed must still block its FILE post-task."""
    file_id = 9606
    async with session_manager.session() as session:
        session.add(
            UserFileDO(
                id=file_id,
                user_id=1,
                file_name="empty.note",
                storage_key="k9606",
                md5="m",
                is_active="Y",
            )
        )
        await session.commit()

    file_a = _DagStubModule("FILE_A", scope=TaskScope.FILE)
    file_b = _DagStubModule("FILE_B", scope=TaskScope.FILE, fail_file=True)
    page_a = _DagStubModule("PAGE_A", scope=TaskScope.PAGE, depends_on=("FILE_A",))
    page_b = _DagStubModule("PAGE_B", scope=TaskScope.PAGE, depends_on=("FILE_B",))
    post_a = _DagStubModule("POST_A", scope=TaskScope.FILE, depends_on=("PAGE_A",))
    post_b = _DagStubModule("POST_B", scope=TaskScope.FILE, depends_on=("PAGE_B",))
    processor_service.set_modules([file_a, file_b, page_a, page_b, post_a, post_b])

    assert await processor_service.process_file(file_id, user_id=1) is False
    assert len(post_a.calls) == 1
    assert post_b.calls == []


async def test_multi_user_queue_and_system_task_isolation(
    processor_service: ProcessorService,
    session_manager: DatabaseSessionManager,
) -> None:
    """Verify queue items, page-scoped recovery, purge, and task listing stay isolated per user."""
    user_a, user_b = 101, 202
    file_a, file_b = 9701, 9702

    processor_service.set_modules(
        [
            _DagStubModule("HASHING", scope=TaskScope.FILE),
            _DagStubModule("OCR", scope=TaskScope.PAGE, depends_on=("HASHING",)),
        ]
    )

    async with session_manager.session() as session:
        session.add_all(
            [
                UserFileDO(
                    id=file_a,
                    user_id=user_a,
                    file_name="a.note",
                    storage_key="ka",
                    md5="ma",
                    is_active="Y",
                ),
                UserFileDO(
                    id=file_b,
                    user_id=user_b,
                    file_name="b.note",
                    storage_key="kb",
                    md5="mb",
                    is_active="Y",
                ),
                NotePageContentDO(
                    file_id=file_a, page_index=0, page_id="pa", content_hash="ha"
                ),
                NotePageContentDO(
                    file_id=file_b, page_index=0, page_id="pb", content_hash="hb"
                ),
                # User A has completed HASHING and OCR; User B is missing page-scoped OCR.
                SystemTaskDO(
                    user_id=user_a,
                    entity_id=file_a,
                    task_type="HASHING",
                    key="global",
                    status="COMPLETED",
                ),
                SystemTaskDO(
                    user_id=user_a,
                    entity_id=file_a,
                    task_type="OCR",
                    key="page_pa",
                    status="COMPLETED",
                ),
                SystemTaskDO(
                    user_id=user_b,
                    entity_id=file_b,
                    task_type="HASHING",
                    key="global",
                    status="COMPLETED",
                ),
            ]
        )
        await session.commit()

    await processor_service.recover_missing_tasks()
    assert ProcessingFile(user_a, file_a) not in processor_service.processing_files
    assert ProcessingFile(user_b, file_b) in processor_service.processing_files

    tasks_a = await processor_service.list_system_tasks(user_id=user_a)
    tasks_b = await processor_service.list_system_tasks(user_id=user_b)
    assert {t.entity_id for t in tasks_a} == {file_a}
    assert {t.entity_id for t in tasks_b} == {file_b}

    # Purging user_b's file deletes only user_b's SystemTaskDO rows.
    await processor_service.handle_vfs_item_purged(
        VfsItemPurgedEvent(item_id=file_b, user_id=user_b, name="b.note")
    )
    assert len(await processor_service.list_system_tasks(user_id=user_a)) == 2
    assert await processor_service.list_system_tasks(user_id=user_b) == []


async def test_standalone_image_pipeline_end_to_end_and_search(
    session_manager: DatabaseSessionManager,
    file_service: FileService,
    summary_service: SummaryService,
    test_user_id: int,
) -> None:
    """Standalone images run Hash -> PNG -> Image OCR -> Embed, skip Summary, and appear in search."""
    event_bus = LocalEventBus()
    captured_prompts: list[str] = []

    class _CapturingOcr(OcrModel):
        @property
        def provider(self) -> str:
            return "fake"

        @property
        def model_id(self) -> str:
            return "capturing-ocr"

        async def extract_text(self, png_data: bytes, prompt: str) -> str:
            assert png_data.startswith(b"\x89PNG\r\n\x1a\n")
            captured_prompts.append(prompt)
            return "Whiteboard sketch of QuantumFlux architecture."

    buf = io.BytesIO()
    Image.new("RGB", (320, 200), color=(255, 255, 255)).save(buf, format="JPEG")
    jpg_bytes = buf.getvalue()
    md5_hex = hashlib.md5(jpg_bytes).hexdigest()
    storage_key = f"images/{md5_hex}.jpg"
    await file_service.blob_storage.put(USER_DATA_BUCKET, storage_key, jpg_bytes)

    async with session_manager.session() as db:
        screenshot_dir = UserFileDO(
            user_id=test_user_id,
            directory_id=0,
            file_name="SCREENSHOT",
            is_folder="Y",
            is_active="Y",
        )
        db.add(screenshot_dir)
        await db.flush()
        img_file = UserFileDO(
            user_id=test_user_id,
            directory_id=screenshot_dir.id,
            file_name="whiteboard.jpg",
            storage_key=storage_key,
            md5=md5_hex,
            size=len(jpg_bytes),
            is_folder="N",
            is_active="Y",
        )
        db.add(img_file)
        await db.commit()
        file_id = int(img_file.id)

    processor = ProcessorService(
        event_bus=event_bus,
        session_manager=session_manager,
        file_service=file_service,
    )
    processor.set_modules(
        [
            PageHashingModule(file_service),
            NoteMetadataModule(file_service),
            PngConversionModule(file_service),
            OcrModule(file_service, _CapturingOcr()),
            EmbeddingModule(file_service, FakeEmbeddingModel()),
            SummaryModule(file_service, summary_service, FakeSummaryModel()),
        ]
    )

    ok = await processor.process_file(file_id, user_id=test_user_id)
    assert ok is True
    assert len(captured_prompts) == 1
    assert 'Image Filename: "Screenshot/whiteboard.jpg"' in captured_prompts[0]
    assert "Rapid Logging" not in captured_prompts[0]

    png_key = get_page_png_path(file_id, "img")
    assert await file_service.blob_storage.exists(CACHE_BUCKET, png_key)

    tasks = await processor.list_system_tasks(user_id=test_user_id, file_id=file_id)
    task_types = {t.task_type for t in tasks}
    assert TaskType.PAGE_HASHING.value in task_types
    assert TaskType.NOTE_METADATA.value not in task_types
    assert TaskType.PNG_CONVERSION.value in task_types
    assert TaskType.OCR_EXTRACTION.value in task_types
    assert TaskType.EMBEDDING_GENERATION.value in task_types
    assert TaskType.SUMMARY_GENERATION.value not in task_types

    # Completed standalone image should not be re-enqueued by recover_missing_tasks.
    await processor.recover_missing_tasks(user_id=test_user_id)
    assert ProcessingFile(test_user_id, file_id) not in processor.processing_files

    # Standalone image appears in hybrid search, while list_notebooks stays .note-only.
    search_service = SearchService(session_manager, FakeEmbeddingModel())
    hits = await search_service.search_chunks(user_id=test_user_id, query="QuantumFlux")
    assert [h.file_id for h in hits] == [file_id]
    assert hits[0].page_id == "img"
    notebooks = await search_service.list_notebooks(user_id=test_user_id)
    assert all(nb.file_id != file_id for nb in notebooks)

    # Purging cleans up cached PNG, NotePageContentDO, and SystemTaskDO.
    await processor.handle_vfs_item_purged(
        VfsItemPurgedEvent(item_id=file_id, user_id=test_user_id, name="whiteboard.jpg")
    )
    assert not await file_service.blob_storage.exists(CACHE_BUCKET, png_key)
    assert (
        await processor.list_system_tasks(user_id=test_user_id, file_id=file_id) == []
    )


async def test_standalone_image_exclusions_for_mystyle_and_export(
    session_manager: DatabaseSessionManager,
    file_service: FileService,
    test_user_id: int,
) -> None:
    """Verify MyStyle/ and EXPORT/ images are skipped while SCREENSHOT/ images are enqueued."""
    event_bus = LocalEventBus()

    async with session_manager.session() as db:
        mystyle = UserFileDO(
            user_id=test_user_id,
            directory_id=0,
            file_name="MyStyle",
            is_folder="Y",
            is_active="Y",
        )
        export = UserFileDO(
            user_id=test_user_id,
            directory_id=0,
            file_name="EXPORT",
            is_folder="Y",
            is_active="Y",
        )
        screenshot = UserFileDO(
            user_id=test_user_id,
            directory_id=0,
            file_name="SCREENSHOT",
            is_folder="Y",
            is_active="Y",
        )
        db.add_all([mystyle, export, screenshot])
        await db.flush()
        f_style = UserFileDO(
            user_id=test_user_id,
            directory_id=mystyle.id,
            file_name="grid.png",
            storage_key="k1",
            is_folder="N",
            is_active="Y",
        )
        f_export = UserFileDO(
            user_id=test_user_id,
            directory_id=export.id,
            file_name="Daily_1.png",
            storage_key="k2",
            is_folder="N",
            is_active="Y",
        )
        f_shot = UserFileDO(
            user_id=test_user_id,
            directory_id=screenshot.id,
            file_name="shot.png",
            storage_key="k3",
            is_folder="N",
            is_active="Y",
        )
        db.add_all([f_style, f_export, f_shot])
        await db.commit()
        style_id, export_id, shot_id = int(f_style.id), int(f_export.id), int(f_shot.id)

    processor = ProcessorService(
        event_bus=event_bus,
        session_manager=session_manager,
        file_service=file_service,
    )
    processor.set_modules([PageHashingModule(file_service)])

    await processor.handle_note_updated(
        NoteUpdatedEvent(
            file_id=style_id, user_id=test_user_id, file_path="MyStyle/grid.png"
        )
    )
    await processor.handle_note_updated(
        NoteUpdatedEvent(
            file_id=export_id, user_id=test_user_id, file_path="EXPORT/Daily_1.png"
        )
    )
    assert processor.processing_files == set()

    await processor.recover_missing_tasks(user_id=test_user_id)
    assert processor.processing_files == {ProcessingFile(test_user_id, shot_id)}


async def test_recover_missing_tasks_backfills_note_metadata_for_notes_only(
    component_core: ServerCore,
    load_components: LoadComponents,
    session_manager: DatabaseSessionManager,
) -> None:
    """Verify recover_missing_tasks backfills missing NOTE_METADATA for .note files but skips images."""
    component_core.config.ai = AiConfig(
        providers={"fake_ai": ProviderConfig()},
        ocr=ModelConfig(provider="fake_ai", model="fake-ocr-v1"),
    )
    await load_components("ai", "fake_ai", "processor", "transcript", start=False)
    processor_service = component_core.app[PROCESSOR_SERVICE_KEY]

    async with session_manager.session() as session:
        # 9201: .note with HASHING/PNG/OCR completed but missing NOTE_METADATA -> backfill.
        # 9202: standalone image with HASHING/PNG/OCR completed and no NOTE_METADATA -> skip.
        for fid, fname, pid in [
            (9201, "existing.note", "p0"),
            (9202, "sketch.png", "img"),
        ]:
            session.add(
                UserFileDO(
                    id=fid,
                    user_id=1,
                    file_name=fname,
                    storage_key=f"k{fid}",
                    md5="m",
                    is_active="Y",
                )
            )
            session.add(
                NotePageContentDO(
                    file_id=fid,
                    page_index=0,
                    page_id=pid,
                    content_hash="h",
                )
            )
            session.add_all(
                [
                    SystemTaskDO(
                        user_id=1,
                        entity_id=fid,
                        task_type="HASHING",
                        key="global",
                        status="COMPLETED",
                        data="v3",
                    ),
                    SystemTaskDO(
                        user_id=1,
                        entity_id=fid,
                        task_type="PNG_CONVERSION",
                        key=f"page_{pid}",
                        status="COMPLETED",
                        data="v2",
                    ),
                    SystemTaskDO(
                        user_id=1,
                        entity_id=fid,
                        task_type="OCR_EXTRACTION",
                        key=f"page_{pid}",
                        status="COMPLETED",
                        data="v2",
                    ),
                ]
            )
        await session.commit()

    await processor_service.recover_missing_tasks(user_id=1)
    assert processor_service.processing_files == {ProcessingFile(1, 9201)}


async def test_note_metadata_failure_isolates_ocr_while_allowing_png(
    processor_service: ProcessorService,
    session_manager: DatabaseSessionManager,
    blob_storage: BlobStorage,
    file_service: FileService,
) -> None:
    """When NoteMetadataModule fails, PNG_CONVERSION still runs while OCR_EXTRACTION is skipped."""
    note_path = (
        Path(__file__).parents[3]
        / "testdata"
        / "nelinory"
        / "A5X_TestNote_With_Pdf_Template.note"
    )
    await blob_storage.put(USER_DATA_BUCKET, "k_meta_fail", note_path.read_bytes())
    async with session_manager.session() as session:
        session.add(
            UserFileDO(
                id=9210,
                user_id=1,
                file_name=note_path.name,
                storage_key="k_meta_fail",
                md5="m",
                is_active="Y",
            )
        )
        await session.commit()

    class _FailingMetadataModule(NoteMetadataModule):
        async def process(
            self,
            file_id: int,
            session_manager: DatabaseSessionManager,
            page_index: int | None = None,
            page_id: str | None = None,
            **kwargs: object,
        ) -> None:
            raise RuntimeError("simulated metadata failure")

    fake_ocr = FakeOcrModel()
    processor_service.set_modules(
        [
            PageHashingModule(file_service=file_service),
            _FailingMetadataModule(file_service=file_service),
            PngConversionModule(file_service=file_service),
            OcrModule(file_service=file_service, ocr_model=fake_ocr),
        ]
    )

    ok = await processor_service.process_file(9210, user_id=1)
    assert ok is False
    assert fake_ocr.calls == []

    tasks = await processor_service.list_system_tasks(user_id=1, file_id=9210)
    statuses_by_type: dict[str, set[str]] = {}
    for task in tasks:
        statuses_by_type.setdefault(task.task_type, set()).add(task.status)

    assert statuses_by_type[TaskType.PAGE_HASHING.value] == {"COMPLETED"}
    assert statuses_by_type[TaskType.NOTE_METADATA.value] == {"FAILED"}
    assert statuses_by_type[TaskType.PNG_CONVERSION.value] == {"COMPLETED"}
    assert TaskType.OCR_EXTRACTION.value not in statuses_by_type


async def test_process_entity_runs_summary_dag_and_skips_downstream_on_failure(
    processor_service: ProcessorService,
    session_manager: DatabaseSessionManager,
) -> None:
    """Verify process_entity executes non-file entity DAGs independently of file modules."""
    executed: list[tuple[str, int]] = []

    class _EntityStep(ProcessorModule):
        def __init__(
            self,
            task_type: str,
            entity_type: TaskEntityType,
            *,
            depends_on: tuple[str, ...] = (),
            fail: bool = False,
        ) -> None:
            self._task_type = task_type
            self._entity_type = entity_type
            self._depends_on = depends_on
            self._fail = fail

        @property
        def name(self) -> str:
            return self._task_type

        @property
        def task_type(self) -> str:
            return self._task_type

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
            executed.append((self._task_type, file_id))
            if self._fail:
                raise RuntimeError("summary step failed")

    processor_service.set_modules(
        [
            _EntityStep("FILE_ONLY", TaskEntityType.FILE),
            _EntityStep("SUM_A", TaskEntityType.SUMMARY),
            _EntityStep("SUM_B", TaskEntityType.SUMMARY, depends_on=("SUM_A",)),
        ]
    )

    ok = await processor_service.process_entity(TaskEntityType.SUMMARY, 801, user_id=5)
    assert ok is True
    assert executed == [("SUM_A", 801), ("SUM_B", 801)]

    # Verify failure stalls downstream summary modules without running FILE modules.
    executed.clear()
    processor_service.set_modules(
        [
            _EntityStep("FILE_ONLY", TaskEntityType.FILE),
            _EntityStep("SUM_A", TaskEntityType.SUMMARY, fail=True),
            _EntityStep("SUM_B", TaskEntityType.SUMMARY, depends_on=("SUM_A",)),
        ]
    )
    ok_fail = await processor_service.process_entity(
        TaskEntityType.SUMMARY, 802, user_id=5
    )
    assert ok_fail is False
    assert executed == [("SUM_A", 802)]


async def test_recover_and_retry_include_non_file_entity_tasks(
    processor_service: ProcessorService,
    session_manager: DatabaseSessionManager,
) -> None:
    """Verify recover_tasks and retry_failed_tasks handle non-file entity tasks."""
    async with session_manager.session() as session:
        session.add(
            SystemTaskDO(
                user_id=9,
                entity_type=TaskEntityType.SUMMARY.value,
                entity_id=7001,
                task_type="SUMMARY_OCR",
                key="global",
                status=ProcessingStatus.FAILED.value,
            )
        )
        await session.commit()

    await processor_service.recover_tasks()
    assert (
        ProcessorWorkItem(TaskEntityType.SUMMARY, 9, 7001)
        in processor_service.processing_entities
    )
    assert ProcessingFile(9, 7001) not in processor_service.processing_files
    item = await processor_service.queue.get()
    assert item == ProcessorWorkItem(TaskEntityType.SUMMARY, 9, 7001)
    processor_service.processing_entities.discard(item)

    retried_files = await processor_service.retry_failed_tasks(user_id=9)
    assert retried_files == []
    assert (
        ProcessorWorkItem(TaskEntityType.SUMMARY, 9, 7001)
        in processor_service.processing_entities
    )
    assert await processor_service.queue.get() == ProcessorWorkItem(
        TaskEntityType.SUMMARY, 9, 7001
    )


async def test_recover_tasks_does_not_reenqueue_item_completed_mid_scan(
    processor_service: ProcessorService,
    session_manager: DatabaseSessionManager,
) -> None:
    """Verify recover_tasks skips items whose worker finished between DB query and enqueue."""
    processing_started = asyncio.Event()
    allow_finish = asyncio.Event()

    class _GatedModule(SlowModule):
        async def process(
            self,
            file_id: int,
            session_manager: DatabaseSessionManager,
            page_index: int | None = None,
            page_id: str | None = None,
            **kwargs: object,
        ) -> None:
            self.calls.append((file_id, page_index, page_id))
            processing_started.set()
            await allow_finish.wait()

    module = _GatedModule("Hashing", 0.0)
    processor_service.set_modules([module])
    worker = asyncio.create_task(processor_service.worker_loop(0))
    processor_service.workers.append(worker)

    try:
        await processor_service.enqueue_entity(TaskEntityType.FILE, 1, 101)
        async with asyncio.timeout(2.0):
            await processing_started.wait()

        real_find = processor_recovery.find_incomplete_work_items

        async def _racing_find_incomplete(sm: DatabaseSessionManager):
            items = await real_find(sm)
            assert items == [ProcessorWorkItem(TaskEntityType.FILE, 1, 101)]
            # Let the worker complete and discard the item before recover_tasks enqueues.
            allow_finish.set()
            await processor_service.queue.join()
            assert processor_service.processing_entities == set()
            return items

        with patch(
            "supernote.server.components.processor.service.find_incomplete_work_items",
            side_effect=_racing_find_incomplete,
        ):
            await processor_service.recover_tasks()

        await processor_service.queue.join()
        assert module.calls == [(101, None, None)]
        assert processor_service.queue.qsize() == 0
        assert processor_service.processing_entities == set()
    finally:
        allow_finish.set()
        await processor_service.stop()


async def test_recover_missing_tasks_does_not_reenqueue_item_completed_mid_scan(
    processor_service: ProcessorService,
    session_manager: DatabaseSessionManager,
) -> None:
    """Verify recover_missing_tasks skips items enqueued and completed while the scan ran."""
    async with session_manager.session() as session:
        session.add(
            UserFileDO(
                id=102,
                user_id=1,
                directory_id=0,
                file_name="mid_scan.note",
                storage_key="k102",
                is_active="Y",
                is_folder="N",
            )
        )
        await session.commit()

    module = SlowModule("Hashing", 0.0)
    processor_service.set_modules([module])
    worker = asyncio.create_task(processor_service.worker_loop(0))
    processor_service.workers.append(worker)

    before_metric = (
        REGISTRY.get_sample_value("supernote_processor_missing_tasks_recovered_total")
        or 0.0
    )
    real_find_missing = processor_recovery.find_missing_file_work_items

    async def _racing_find_missing(*args: Any, **kwargs: Any):
        items = await real_find_missing(*args, **kwargs)
        assert items == [ProcessorWorkItem(TaskEntityType.FILE, 1, 102)]
        # Item was not in processing_entities at scan start; enqueue & finish it mid-scan.
        await processor_service.enqueue_entity(TaskEntityType.FILE, 1, 102)
        await processor_service.queue.join()
        assert processor_service.processing_entities == set()
        return items

    try:
        with patch(
            "supernote.server.components.processor.service.find_missing_file_work_items",
            side_effect=_racing_find_missing,
        ):
            await processor_service.recover_missing_tasks(user_id=1)

        await processor_service.queue.join()
        assert module.calls == [(102, None, None)]
        assert processor_service.queue.qsize() == 0
        assert processor_service.processing_entities == set()
        after_metric = (
            REGISTRY.get_sample_value(
                "supernote_processor_missing_tasks_recovered_total"
            )
            or 0.0
        )
        assert after_metric == before_metric
    finally:
        await processor_service.stop()


async def test_resume_persists_unpaused_before_enabling_workers(
    session_manager: DatabaseSessionManager,
    file_service: FileService,
) -> None:
    """Verify resume() writes queue_paused='false' before enabling worker execution."""
    coordination_service = SqliteCoordinationService(session_manager)
    processor_service = ProcessorService(
        event_bus=LocalEventBus(),
        session_manager=session_manager,
        file_service=file_service,
        coordination_service=coordination_service,
        concurrency=0,
    )
    await processor_service.pause()

    enabled_during_set_value: list[bool] = []
    real_set_value = coordination_service.set_value

    async def _spy_set_value(key: str, value: str, ttl: int | None = None) -> None:
        if key == "queue_paused" and value == "false":
            enabled_during_set_value.append(processor_service.is_processing_enabled())
        await real_set_value(key, value, ttl=ttl)

    with (
        patch.object(coordination_service, "set_value", side_effect=_spy_set_value),
        patch.object(processor_service, "recover_tasks", return_value=None),
        patch.object(processor_service, "recover_missing_tasks", return_value=None),
    ):
        await processor_service.resume()

    await processor_service.stop()
    assert enabled_during_set_value == [False]
    assert processor_service.is_processing_enabled() is True


async def test_processor_requeues_update_received_during_processing(
    processor_service: ProcessorService,
) -> None:
    started = asyncio.Event()
    release_first_run = asyncio.Event()
    second_run_started = asyncio.Event()

    class GatedModule(SlowModule):
        async def process(
            self,
            file_id: int,
            session_manager: DatabaseSessionManager,
            page_index: int | None = None,
            page_id: str | None = None,
            **kwargs: object,
        ) -> None:
            self.calls.append((file_id, page_index, page_id))
            if len(self.calls) == 1:
                started.set()
                await release_first_run.wait()
            else:
                second_run_started.set()

    module = GatedModule("Hashing", 0.0)
    processor_service.set_modules([module])
    await processor_service.start()
    event = NoteUpdatedEvent(file_id=123, user_id=1, file_path="test.note")

    try:
        await processor_service.handle_note_updated(event)
        await asyncio.wait_for(started.wait(), timeout=1)
        await processor_service.handle_note_updated(event)
        release_first_run.set()
        await asyncio.wait_for(second_run_started.wait(), timeout=1)
        await asyncio.wait_for(processor_service.queue.join(), timeout=1)

        assert module.calls == [(123, None, None), (123, None, None)]
    finally:
        await processor_service.stop()


async def test_handle_purged_pdf_mark_cleans_paired_pdf_artifacts(
    component_core: ServerCore,
    load_components: LoadComponents,
    session_manager: DatabaseSessionManager,
    test_user_id: int,
) -> None:
    """Purging a .pdf.mark sidecar redirects cleanup to the paired PDF's file_id.

    Mirrors the real purge order: the sidecar's VFS row is already gone when the
    event fires, but the paired PDF row remains active until purged separately.
    """
    await load_components("processor", "note_metadata", start=False)
    processor_service = component_core.app[PROCESSOR_SERVICE_KEY]

    pdf_id = 701
    async with session_manager.session() as session:
        session.add_all(
            [
                UserFileDO(
                    id=pdf_id,
                    user_id=test_user_id,
                    file_name="document.pdf",
                    directory_id=0,
                    is_active="Y",
                    is_folder="N",
                ),
                NoteMetadataDO(user_id=test_user_id, file_id=pdf_id, file_type="pdf"),
                NotePageMetadataDO(
                    user_id=test_user_id, file_id=pdf_id, page_index=0, page_id="pdf1"
                ),
                NotePageContentDO(
                    file_id=pdf_id,
                    page_index=0,
                    page_id="pdf1",
                    content_hash="h1",
                    text_content="printed text",
                ),
                SystemTaskDO(
                    user_id=test_user_id,
                    entity_id=pdf_id,
                    entity_type=TaskEntityType.FILE.value,
                    task_type=TaskType.PAGE_HASHING,
                    key="global",
                    status=ProcessingStatus.COMPLETED,
                ),
            ]
        )
        await session.commit()

    await processor_service.handle_vfs_item_purged(
        VfsItemPurgedEvent(
            item_id=pdf_id + 1,
            user_id=test_user_id,
            name="document.pdf.mark",
        )
    )

    async with session_manager.session() as session:
        assert await session.get(NoteMetadataDO, (test_user_id, pdf_id)) is None
        assert await session.get(NotePageMetadataDO, (test_user_id, pdf_id, 0)) is None
        content_rows = (
            (
                await session.execute(
                    select(NotePageContentDO).where(NotePageContentDO.file_id == pdf_id)
                )
            )
            .scalars()
            .all()
        )
        assert content_rows == []
        task_rows = (
            (
                await session.execute(
                    select(SystemTaskDO).where(
                        SystemTaskDO.user_id == test_user_id,
                        SystemTaskDO.entity_id == pdf_id,
                    )
                )
            )
            .scalars()
            .all()
        )
        assert task_rows == []


async def test_purging_pdf_cleans_up_even_when_sidecar_survives(
    component_core: ServerCore,
    load_components: LoadComponents,
    session_manager: DatabaseSessionManager,
    test_user_id: int,
) -> None:
    """Verify a purged PDF's artifacts are removed even if its `.pdf.mark` sidecar lives on.

    The surviving sidecar cannot keep them alive: every artifact is keyed by the
    PDF's file id, and `purge_recycle` hard-deletes that row before this event is
    published, so leaving them behind would strand unreachable rows and blobs.
    """
    await load_components("processor", "note_metadata", start=False)
    processor_service = component_core.app[PROCESSOR_SERVICE_KEY]

    async with session_manager.session() as session:
        session.add_all(
            [
                UserFileDO(
                    id=610,
                    user_id=test_user_id,
                    directory_id=0,
                    file_name="doc.pdf",
                    is_active="Y",
                    is_folder="N",
                ),
                # The sidecar outlives the purge; it must not suppress cleanup.
                UserFileDO(
                    id=611,
                    user_id=test_user_id,
                    directory_id=0,
                    file_name="doc.pdf.mark",
                    is_active="Y",
                    is_folder="N",
                ),
                NoteMetadataDO(
                    user_id=test_user_id, file_id=610, file_type="pdf", total_pages=1
                ),
                NotePageContentDO(
                    file_id=610, page_index=0, page_id="p0", content_hash="h0"
                ),
                SystemTaskDO(
                    user_id=test_user_id,
                    entity_type=TaskEntityType.FILE.value,
                    entity_id=610,
                    task_type=TaskType.PNG_CONVERSION,
                    key="global",
                    status=ProcessingStatus.PENDING,
                ),
            ]
        )
        await session.commit()

    # The sidecar row still exists at purge time; it must not suppress cleanup.
    await processor_service.handle_vfs_item_purged(
        VfsItemPurgedEvent(
            item_id=610,
            user_id=test_user_id,
            name="doc.pdf",
            parent_id=0,
        )
    )

    async with session_manager.session() as session:
        assert await session.get(NoteMetadataDO, (test_user_id, 610)) is None
        pages = (
            (
                await session.execute(
                    select(NotePageContentDO).where(NotePageContentDO.file_id == 610)
                )
            )
            .scalars()
            .all()
        )
        assert pages == []
        tasks = (
            (
                await session.execute(
                    select(SystemTaskDO).where(SystemTaskDO.entity_id == 610)
                )
            )
            .scalars()
            .all()
        )
        assert tasks == []


async def test_purging_sidecar_redirects_cleanup_to_same_directory_pdf_only(
    component_core: ServerCore,
    load_components: LoadComponents,
    session_manager: DatabaseSessionManager,
    test_user_id: int,
) -> None:
    """Verify a sidecar purge cleans its own folder's PDF and never another folder's namesake."""
    await load_components("processor", "note_metadata", start=False)
    processor_service = component_core.app[PROCESSOR_SERVICE_KEY]

    async with session_manager.session() as session:
        session.add_all(
            [
                # Target pair in directory 5.
                UserFileDO(
                    id=620,
                    user_id=test_user_id,
                    directory_id=5,
                    file_name="doc.pdf",
                    is_active="Y",
                    is_folder="N",
                ),
                NoteMetadataDO(
                    user_id=test_user_id, file_id=620, file_type="pdf", total_pages=1
                ),
                # Namesake pair in the root directory, which must survive.
                UserFileDO(
                    id=621,
                    user_id=test_user_id,
                    directory_id=0,
                    file_name="doc.pdf",
                    is_active="Y",
                    is_folder="N",
                ),
                NoteMetadataDO(
                    user_id=test_user_id, file_id=621, file_type="pdf", total_pages=1
                ),
            ]
        )
        await session.commit()

    # The sidecar row is already deleted by the time this event fires.
    await processor_service.handle_vfs_item_purged(
        VfsItemPurgedEvent(
            item_id=622,
            user_id=test_user_id,
            name="doc.pdf.mark",
            parent_id=5,
        )
    )

    async with session_manager.session() as session:
        assert await session.get(NoteMetadataDO, (test_user_id, 620)) is None
        assert await session.get(NoteMetadataDO, (test_user_id, 621)) is not None

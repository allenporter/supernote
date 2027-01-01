import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.orm import undefer, undefer_group

from supernote.models.base import TaskType
from supernote.server.ai.models.ocr import OcrModel
from supernote.server.components.conversion.processor import PngConversionModule
from supernote.server.components.fake_ai.ocr import FakeOcrModel
from supernote.server.components.note_metadata import NoteMetadataService
from supernote.server.components.note_metadata.processor import NoteMetadataModule
from supernote.server.components.processor import PROCESSOR_SERVICE_KEY
from supernote.server.components.processor.page_hashing import PageHashingModule
from supernote.server.components.transcript.processor import OcrModule
from supernote.server.constants import CACHE_BUCKET, USER_DATA_BUCKET
from supernote.server.core import ServerCore
from supernote.server.db.models.file import UserFileDO
from supernote.server.db.models.note_processing import (
    NotePageContentDO,
    NotePageMetadataDO,
    NoteTitleDO,
    NoteTitleTranscriptDO,
    SystemTaskDO,
)
from supernote.server.db.session import DatabaseSessionManager
from supernote.server.events import NotePageTranscribedEvent
from supernote.server.services.blob import BlobStorage
from supernote.server.services.file import FileService
from supernote.server.utils.paths import get_page_png_path
from tests.server.components.conftest import LoadComponents


@pytest.fixture
def ocr_module(
    file_service: FileService,
    fake_ocr_model: FakeOcrModel,
) -> OcrModule:
    return OcrModule(
        file_service=file_service,
        ocr_model=fake_ocr_model,
    )


async def test_process_ocr_success(
    ocr_module: OcrModule,
    session_manager: DatabaseSessionManager,
    blob_storage: BlobStorage,
    fake_ocr_model: FakeOcrModel,
) -> None:
    # Setup Data
    user_id = 100
    file_id = 999
    page_index = 0
    storage_key = "test_note_storage_key"

    # Create dummy PNG
    png_content = b"fake-png-data"
    png_path = get_page_png_path(file_id, "p0")
    await blob_storage.put(CACHE_BUCKET, png_path, png_content)

    async with session_manager.session() as session:
        folder = UserFileDO(
            id=file_id + 1,
            user_id=user_id,
            storage_key=None,
            file_name="Work",
            directory_id=0,
            is_folder="Y",
        )
        user_file = UserFileDO(
            id=file_id,
            user_id=user_id,
            storage_key=storage_key,
            file_name="real.note",
            directory_id=file_id + 1,
        )
        session.add(folder)
        session.add(user_file)

        content = NotePageContentDO(
            file_id=file_id,
            page_index=page_index,
            page_id="p0",
            content_hash="somehash",
        )
        session.add(content)
        await session.commit()

    await ocr_module.run(
        file_id, session_manager, page_index=page_index, page_id="p0", user_id=user_id
    )

    assert len(fake_ocr_model.calls) == 1
    called_png, called_prompt = fake_ocr_model.calls[0]
    assert called_png == png_content
    assert "--- Page 1 ---" in called_prompt
    assert 'Notebook Filename: "Work/real.note"' in called_prompt
    assert called_prompt.count("Notebook Filename:") == 1
    assert "Page ID: p0" in called_prompt

    # Verify DB Updates
    async with session_manager.session() as session:
        updated_content = (
            (
                await session.execute(
                    select(NotePageContentDO)
                    .where(NotePageContentDO.file_id == file_id)
                    .where(NotePageContentDO.page_index == page_index)
                )
            )
            .scalars()
            .first()
        )

        assert updated_content is not None
        assert updated_content.text_content == f"Transcribed ({len(png_content)} bytes)"

        task = (
            (
                await session.execute(
                    select(SystemTaskDO)
                    .where(SystemTaskDO.entity_id == file_id)
                    .where(SystemTaskDO.task_type == "OCR_EXTRACTION")
                    .where(SystemTaskDO.key == "page_p0")
                )
            )
            .scalars()
            .first()
        )

        assert task is not None
        assert task.status == "COMPLETED"


async def test_ocr_run_if_needed_disabled(
    file_service: FileService,
    session_manager: DatabaseSessionManager,
) -> None:
    module = OcrModule(file_service=file_service, ocr_model=None)

    assert (
        await module.run_if_needed(
            1, session_manager, page_index=0, page_id="p0", user_id=1
        )
        is False
    )

    # run() should still return True (skipped success)
    assert (
        await module.run(1, session_manager, page_index=0, page_id="p0", user_id=1)
        is True
    )


async def test_ocr_skips_llm_call_for_blank_page(
    ocr_module: OcrModule,
    session_manager: DatabaseSessionManager,
    fake_ocr_model: FakeOcrModel,
) -> None:
    """Verify blank pages (has_drawables=False) write empty text_content and complete without calling OcrModel."""
    file_id = 1005
    async with session_manager.session() as session:
        session.add(
            UserFileDO(
                id=file_id,
                user_id=7,
                storage_key="blank_key",
                file_name="blank.note",
                directory_id=0,
            )
        )
        session.add(
            NotePageContentDO(
                file_id=file_id,
                page_index=0,
                page_id="p_blank",
                content_hash="h_blank",
                text_content=None,
            )
        )
        session.add(
            NotePageMetadataDO(
                user_id=7,
                file_id=file_id,
                page_index=0,
                page_id="p_blank",
                content_hash="h_blank",
                has_ink=False,
                has_drawables=False,
            )
        )
        await session.commit()

    assert (
        await ocr_module.run(
            file_id, session_manager, page_index=0, page_id="p_blank", user_id=7
        )
        is True
    )
    assert fake_ocr_model.calls == []

    async with session_manager.session() as session:
        content = (
            await session.execute(
                select(NotePageContentDO).where(NotePageContentDO.file_id == file_id)
            )
        ).scalar_one()
        assert content.text_content == ""

        task = (
            await session.execute(
                select(SystemTaskDO)
                .where(SystemTaskDO.entity_id == file_id)
                .where(SystemTaskDO.task_type == "OCR_EXTRACTION")
                .where(SystemTaskDO.key == "page_p_blank")
            )
        ).scalar_one()
        assert task.status == "COMPLETED"


async def test_ocr_runs_when_blank_metadata_has_different_page_id(
    ocr_module: OcrModule,
    session_manager: DatabaseSessionManager,
    blob_storage: BlobStorage,
    fake_ocr_model: FakeOcrModel,
) -> None:
    """Verify a stale blank metadata row at the same page_index for another page_id does not skip OCR."""
    file_id = 1006
    await blob_storage.put(
        CACHE_BUCKET, get_page_png_path(file_id, "p_new_inked"), b"inked-png"
    )

    async with session_manager.session() as session:
        session.add(
            UserFileDO(
                id=file_id,
                user_id=7,
                storage_key="stale_slot_key",
                file_name="stale_slot.note",
                directory_id=0,
            )
        )
        session.add(
            NotePageContentDO(
                file_id=file_id,
                page_index=0,
                page_id="p_new_inked",
                content_hash="h_new",
            )
        )
        session.add(
            NotePageMetadataDO(
                user_id=7,
                file_id=file_id,
                page_index=0,
                page_id="p_old_blank",
                content_hash="h_new",
                has_ink=False,
                has_drawables=False,
            )
        )
        await session.commit()

    assert (
        await ocr_module.run(
            file_id, session_manager, page_index=0, page_id="p_new_inked", user_id=7
        )
        is True
    )
    assert len(fake_ocr_model.calls) == 1


async def test_ocr_runs_when_blank_metadata_hash_is_stale(
    ocr_module: OcrModule,
    session_manager: DatabaseSessionManager,
    blob_storage: BlobStorage,
    fake_ocr_model: FakeOcrModel,
) -> None:
    """Verify a stale blank metadata content_hash on the same page_id does not skip OCR."""
    file_id = 1007
    await blob_storage.put(CACHE_BUCKET, get_page_png_path(file_id, "p0"), b"inked-png")

    async with session_manager.session() as session:
        session.add(
            UserFileDO(
                id=file_id,
                user_id=7,
                storage_key="stale_hash_key",
                file_name="stale_hash.note",
                directory_id=0,
            )
        )
        session.add(
            NotePageContentDO(
                file_id=file_id,
                page_index=0,
                page_id="p0",
                content_hash="h_v2_inked",
            )
        )
        session.add(
            NotePageMetadataDO(
                user_id=7,
                file_id=file_id,
                page_index=0,
                page_id="p0",
                content_hash="h_v1_blank",
                has_ink=False,
                has_drawables=False,
            )
        )
        await session.commit()

    assert (
        await ocr_module.run(
            file_id, session_manager, page_index=0, page_id="p0", user_id=7
        )
        is True
    )
    assert len(fake_ocr_model.calls) == 1


async def test_ocr_run_if_needed_requires_page_content_row(
    ocr_module: OcrModule,
    session_manager: DatabaseSessionManager,
) -> None:
    """Verify run_if_needed returns False when NotePageContentDO is missing even if NotePageMetadataDO marks blank."""
    file_id = 1008
    async with session_manager.session() as session:
        session.add(
            UserFileDO(
                id=file_id,
                user_id=7,
                storage_key="missing_content_key",
                file_name="missing.note",
                directory_id=0,
            )
        )
        session.add(
            NotePageMetadataDO(
                user_id=7,
                file_id=file_id,
                page_index=0,
                page_id="p_blank",
                content_hash="h_blank",
                has_ink=False,
                has_drawables=False,
            )
        )
        await session.commit()

    assert (
        await ocr_module.run_if_needed(
            file_id, session_manager, page_index=0, page_id="p_blank", user_id=7
        )
        is False
    )


async def test_ocr_passes_verified_keywords_and_page_style_prompt(
    ocr_module: OcrModule,
    session_manager: DatabaseSessionManager,
    blob_storage: BlobStorage,
    fake_ocr_model: FakeOcrModel,
) -> None:
    """Verify OcrModule injects decoded page keywords and routes page_style to matching custom prompt."""
    file_id = 1009
    await blob_storage.put(CACHE_BUCKET, get_page_png_path(file_id, "p0"), b"inked-png")

    async with session_manager.session() as session:
        session.add(
            UserFileDO(
                id=file_id,
                user_id=7,
                storage_key="kw_style_key",
                file_name="WorkNotes.note",
                directory_id=0,
            )
        )
        session.add(
            NotePageContentDO(
                file_id=file_id,
                page_index=0,
                page_id="p0",
                content_hash="h_match",
            )
        )
        session.add(
            NotePageMetadataDO(
                user_id=7,
                file_id=file_id,
                page_index=0,
                page_id="p0",
                content_hash="h_match",
                page_style="user_Daily_a5x2",
                has_ink=True,
                has_drawables=True,
                keywords_json='[{"KEYWORDPAGE": "1", "KEYWORD": "Project Mercury"}]',
            )
        )
        await session.commit()

    assert (
        await ocr_module.run(
            file_id, session_manager, page_index=0, page_id="p0", user_id=7
        )
        is True
    )
    assert len(fake_ocr_model.calls) == 1
    _, prompt = fake_ocr_model.calls[0]
    assert "Page Keywords: Project Mercury" in prompt
    assert "Daily Log" in prompt


@pytest.mark.parametrize(
    ("file_name", "offered"), [("Plan.note", True), ("Whiteboard.jpg", False)]
)
async def test_ocr_prompt_gets_keywords_from_the_notebooks_folder(
    file_service: FileService,
    fake_ocr_model: FakeOcrModel,
    session_manager: DatabaseSessionManager,
    blob_storage: BlobStorage,
    file_name: str,
    offered: bool,
) -> None:
    """A keyword marked in another notebook nearby is offered as a spelling.

    A standalone image gets the image prompt, which takes no vocabulary.
    """
    ocr_module = OcrModule(file_service=file_service, ocr_model=fake_ocr_model)
    user_id = 100
    file_id = 1001
    sibling_id = 1002
    folder_id = 1000
    await blob_storage.put(CACHE_BUCKET, get_page_png_path(file_id, "p0"), b"png")
    async with session_manager.session() as session:
        session.add(
            UserFileDO(
                id=folder_id,
                user_id=user_id,
                file_name="Work",
                is_folder="Y",
                directory_id=0,
            )
        )
        for note_id, name in ((file_id, file_name), (sibling_id, "Notes.note")):
            session.add(
                UserFileDO(
                    id=note_id,
                    user_id=user_id,
                    storage_key=f"k{note_id}",
                    file_name=name,
                    directory_id=folder_id,
                )
            )
        session.add(
            NotePageContentDO(
                file_id=file_id, page_index=0, page_id="p0", content_hash="h"
            )
        )
        session.add(
            NotePageMetadataDO(
                user_id=user_id,
                file_id=sibling_id,
                page_index=0,
                page_id="s0",
                keywords_json='[{"KEYWORDPAGE": "1", "KEYWORD": "Lovelace"}]',
            )
        )
        await session.commit()

    assert await ocr_module.run(
        file_id, session_manager, page_index=0, page_id="p0", user_id=user_id
    )

    [(_, prompt)] = fake_ocr_model.calls
    assert ("may appear in the text." in prompt and "Lovelace" in prompt) is offered


async def test_ocr_emits_previous_text_diff_on_retranscription(
    ocr_module: OcrModule,
    file_service: FileService,
    session_manager: DatabaseSessionManager,
    blob_storage: BlobStorage,
) -> None:
    """Verify OcrModule emits previous_text=None initially and prior text on re-transcription."""
    assert file_service.event_bus is not None
    transcribed_events: list[NotePageTranscribedEvent] = []

    async def on_transcribed(event: NotePageTranscribedEvent) -> None:
        transcribed_events.append(event)

    file_service.event_bus.subscribe(
        NotePageTranscribedEvent, on_transcribed, inline=True
    )

    file_id = 1015
    await blob_storage.put(CACHE_BUCKET, get_page_png_path(file_id, "p0"), b"v1-png")

    async with session_manager.session() as session:
        session.add_all(
            [
                UserFileDO(
                    id=file_id,
                    user_id=7,
                    storage_key="delta_key",
                    file_name="Daily.note",
                    directory_id=0,
                ),
                NotePageContentDO(
                    file_id=file_id,
                    page_index=2,
                    page_id="p0",
                    content_hash="h_v1",
                    text_content=None,
                ),
            ]
        )
        await session.commit()

    await ocr_module.process(file_id, session_manager, page_id="p0")
    async with session_manager.session() as session:
        row = (
            await session.execute(
                select(NotePageContentDO).where(
                    NotePageContentDO.file_id == file_id,
                    NotePageContentDO.page_id == "p0",
                )
            )
        ).scalar_one()
        # Simulate PageHashingModule invalidation moving text_content -> previous_text
        row.previous_text = row.text_content
        row.text_content = None
        await session.commit()

    await blob_storage.put(
        CACHE_BUCKET, get_page_png_path(file_id, "p0"), b"v2-longer-png"
    )
    await ocr_module.process(file_id, session_manager, page_id="p0")

    async with session_manager.session() as session:
        row = (
            await session.execute(
                select(NotePageContentDO)
                .options(undefer(NotePageContentDO.previous_text))
                .where(
                    NotePageContentDO.file_id == file_id,
                    NotePageContentDO.page_id == "p0",
                )
            )
        ).scalar_one()
        assert row.previous_text is None
        assert row.text_content == "Transcribed (13 bytes)"

    assert [ev.to_payload() for ev in transcribed_events] == [
        {
            "file_id": "1015",
            "file_path": "Daily.note",
            "page_id": "p0",
            "page_index": 2,
            "text_content": "Transcribed (6 bytes)",
            "previous_text": None,
        },
        {
            "file_id": "1015",
            "file_path": "Daily.note",
            "page_id": "p0",
            "page_index": 2,
            "text_content": "Transcribed (13 bytes)",
            "previous_text": "Transcribed (6 bytes)",
        },
    ]


async def test_ocr_blank_page_emits_event_only_when_clearing_prior_text(
    ocr_module: OcrModule,
    file_service: FileService,
    session_manager: DatabaseSessionManager,
) -> None:
    """Verify blank pages emit NotePageTranscribedEvent when clearing prior text, not on fresh blank pages."""
    assert file_service.event_bus is not None
    transcribed_events: list[NotePageTranscribedEvent] = []

    async def on_transcribed(event: NotePageTranscribedEvent) -> None:
        transcribed_events.append(event)

    file_service.event_bus.subscribe(
        NotePageTranscribedEvent, on_transcribed, inline=True
    )

    file_id = 1016
    async with session_manager.session() as session:
        session.add_all(
            [
                UserFileDO(
                    id=file_id,
                    user_id=7,
                    storage_key="blank_delta_key",
                    file_name="Daily.note",
                    directory_id=0,
                ),
                NotePageContentDO(
                    file_id=file_id,
                    page_index=0,
                    page_id="p_fresh",
                    content_hash="h_blank",
                    text_content=None,
                ),
                NotePageContentDO(
                    file_id=file_id,
                    page_index=1,
                    page_id="p_erased",
                    content_hash="h_erased",
                    text_content=None,
                    previous_text="• Buy milk",
                ),
                NotePageMetadataDO(
                    user_id=7,
                    file_id=file_id,
                    page_index=0,
                    page_id="p_fresh",
                    content_hash="h_blank",
                    has_ink=False,
                    has_drawables=False,
                ),
                NotePageMetadataDO(
                    user_id=7,
                    file_id=file_id,
                    page_index=1,
                    page_id="p_erased",
                    content_hash="h_erased",
                    has_ink=False,
                    has_drawables=False,
                ),
            ]
        )
        await session.commit()

    await ocr_module.process(file_id, session_manager, page_index=0, page_id="p_fresh")
    assert transcribed_events == []

    await ocr_module.process(file_id, session_manager, page_index=1, page_id="p_erased")
    assert [ev.to_payload() for ev in transcribed_events] == [
        {
            "file_id": "1016",
            "file_path": "Daily.note",
            "page_id": "p_erased",
            "page_index": 1,
            "text_content": "",
            "previous_text": "• Buy milk",
        }
    ]


async def test_ocr_suppresses_event_when_transcript_unchanged_or_empty_doodle(
    file_service: FileService,
    session_manager: DatabaseSessionManager,
    blob_storage: BlobStorage,
) -> None:
    """Verify OcrModule suppresses no-op events on unchanged re-OCR and empty doodle pages."""

    class _ConstantOcrModel(OcrModel):
        def __init__(self, text: str) -> None:
            self._text = text

        @property
        def provider(self) -> str:
            return "stub"

        @property
        def model_id(self) -> str:
            return "stub-constant"

        async def extract_text(self, png_data: bytes, prompt: str) -> str:
            return self._text

    assert file_service.event_bus is not None
    transcribed_events: list[NotePageTranscribedEvent] = []

    async def on_transcribed(event: NotePageTranscribedEvent) -> None:
        transcribed_events.append(event)

    file_service.event_bus.subscribe(
        NotePageTranscribedEvent, on_transcribed, inline=True
    )

    file_id = 1017
    await blob_storage.put(CACHE_BUCKET, get_page_png_path(file_id, "p_same"), b"png1")
    await blob_storage.put(
        CACHE_BUCKET, get_page_png_path(file_id, "p_doodle"), b"png2"
    )
    async with session_manager.session() as session:
        session.add_all(
            [
                UserFileDO(
                    id=file_id,
                    user_id=7,
                    storage_key="noop_key",
                    file_name="Daily.note",
                    directory_id=0,
                ),
                NotePageContentDO(
                    file_id=file_id,
                    page_index=0,
                    page_id="p_same",
                    content_hash="h_same",
                    text_content="• Buy milk",
                ),
                NotePageContentDO(
                    file_id=file_id,
                    page_index=1,
                    page_id="p_doodle",
                    content_hash="h_doodle",
                    text_content=None,
                ),
            ]
        )
        await session.commit()

    same_ocr = OcrModule(
        file_service=file_service, ocr_model=_ConstantOcrModel("• Buy milk")
    )
    await same_ocr.process(file_id, session_manager, page_index=0, page_id="p_same")

    doodle_ocr = OcrModule(file_service=file_service, ocr_model=_ConstantOcrModel(""))
    await doodle_ocr.process(file_id, session_manager, page_index=1, page_id="p_doodle")

    assert transcribed_events == []


async def test_transcript_component_registers_ocr_stage_via_processor_platform(
    component_core: ServerCore,
    load_components: LoadComponents,
) -> None:
    """TranscriptComponent contributes OcrModule into ProcessorService via the processor platform."""
    await load_components("processor", "transcript")
    service = component_core.app[PROCESSOR_SERVICE_KEY]
    assert [m.task_type for m in service.task_graph.modules] == [
        TaskType.PAGE_HASHING,
        TaskType.PNG_CONVERSION,
        TaskType.NOTE_METADATA,
        TaskType.OCR_EXTRACTION,
        TaskType.SUMMARY_OCR,
    ]
    assert service.task_graph.depends_on(TaskType.OCR_EXTRACTION) == (
        "PNG_CONVERSION",
        "NOTE_METADATA",
    )


async def test_ocr_module_transcribes_title_crops_skips_cached_and_prunes_stale(
    file_service: FileService,
    session_manager: DatabaseSessionManager,
    blob_storage: BlobStorage,
) -> None:
    """OcrModule transcribes uncached title crops once, normalizes single-line text, and prunes stale titles."""
    user_id = 42
    file_id = 2050
    note_path = (
        Path(__file__).parents[3]
        / "testdata"
        / "philips"
        / "heading-n5-20260016-backgrounds-marker.note"
    )
    await blob_storage.put(USER_DATA_BUCKET, "headings_ocr_key", note_path.read_bytes())
    async with session_manager.session() as session:
        session.add(
            UserFileDO(
                id=file_id,
                user_id=user_id,
                storage_key="headings_ocr_key",
                file_name="Headings.note",
                directory_id=0,
                is_active="Y",
            )
        )
        await session.commit()

    # Run upstream stages so NotePageContentDO, NoteTitleDO, and page PNG exist.
    hashing = PageHashingModule(file_service=file_service)
    metadata = NoteMetadataModule(file_service=file_service)
    png = PngConversionModule(file_service=file_service)
    assert await hashing.run(file_id, session_manager, user_id=user_id) is True
    assert await metadata.run(file_id, session_manager, user_id=user_id) is True

    async with session_manager.session() as session:
        page_1 = (
            await session.execute(
                select(NotePageContentDO).where(
                    NotePageContentDO.file_id == file_id,
                    NotePageContentDO.page_index == 1,
                )
            )
        ).scalar_one()
        page_1_id = page_1.page_id
        # Seed a stale title transcript that no longer matches any NoteTitleDO.
        session.add(
            NoteTitleTranscriptDO(
                user_id=user_id,
                file_id=file_id,
                bitmap_md5="stale_deleted_title_md5",
                text_content="Old Heading",
            )
        )
        await session.commit()

    assert (
        await png.run(
            file_id, session_manager, page_index=1, page_id=page_1_id, user_id=user_id
        )
        is True
    )

    class _TitleAwareOcrModel(OcrModel):
        def __init__(self) -> None:
            self.calls: list[tuple[bytes, str]] = []
            self._title_counter = 0

        @property
        def provider(self) -> str:
            return "fake"

        @property
        def model_id(self) -> str:
            return "title-aware-ocr"

        async def extract_text(self, png_data: bytes, prompt: str) -> str:
            assert png_data.startswith(b"\x89PNG\r\n\x1a\n")
            self.calls.append((png_data, prompt))
            if "Notebook Heading Transcription Instruction" in prompt:
                self._title_counter += 1
                return f"  Heading  \n  #{self._title_counter}  "
            return "Full page transcript"

    model = _TitleAwareOcrModel()
    note_metadata_service = NoteMetadataService(
        session_manager=session_manager, blob_storage=blob_storage
    )
    ocr = OcrModule(
        file_service=file_service,
        ocr_model=model,
        note_metadata_service=note_metadata_service,
    )

    assert (
        await ocr.run(
            file_id, session_manager, page_index=1, page_id=page_1_id, user_id=user_id
        )
        is True
    )
    # 1 page OCR call + 4 title crop OCR calls.
    assert len(model.calls) == 5
    assert all(
        'Notebook Filename: "Headings.note"' in prompt for _, prompt in model.calls[1:]
    )

    async with session_manager.session() as session:
        rows = list(
            (
                await session.execute(
                    select(NoteTitleTranscriptDO).where(
                        NoteTitleTranscriptDO.user_id == user_id,
                        NoteTitleTranscriptDO.file_id == file_id,
                    )
                )
            ).scalars()
        )
    by_md5 = {r.bitmap_md5: r.text_content for r in rows}
    assert "stale_deleted_title_md5" not in by_md5
    assert by_md5 == {
        "4f60eac0ba701b4983269a55649430ad": "Heading #1",
        "b094a9f71c442cf2a0544d737603b0dc": "Heading #2",
        "f14caee340e90ceab17cad156682ca9c": "Heading #3",
        "63bcfe0053116378ededa5038ba7e389": "Heading #4",
    }

    # All titles on page 1 are cached -> run_if_needed returns False.
    assert (
        await ocr.run_if_needed(
            file_id, session_manager, page_index=1, page_id=page_1_id, user_id=user_id
        )
        is False
    )

    # Simulate deleting one title transcript AND evicting the cached page PNG:
    # title-only backfill should skip full-page OCR and succeed without the page PNG.
    await blob_storage.delete(CACHE_BUCKET, get_page_png_path(file_id, page_1_id))
    async with session_manager.session() as session:
        row = await session.get(
            NoteTitleTranscriptDO,
            (user_id, file_id, "63bcfe0053116378ededa5038ba7e389"),
        )
        assert row is not None
        await session.delete(row)
        await session.commit()

    assert (
        await ocr.run_if_needed(
            file_id, session_manager, page_index=1, page_id=page_1_id, user_id=user_id
        )
        is True
    )
    model.calls.clear()
    assert (
        await ocr.run(
            file_id, session_manager, page_index=1, page_id=page_1_id, user_id=user_id
        )
        is True
    )
    # Only 1 missing title crop call — 0 full-page OCR calls, 3 cached titles skipped.
    assert len(model.calls) == 1
    assert "Notebook Heading Transcription Instruction" in model.calls[0][1]


async def test_ocr_module_concurrent_duplicate_title_md5_and_unrenderable_crop(
    file_service: FileService,
    session_manager: DatabaseSessionManager,
    blob_storage: BlobStorage,
) -> None:
    """Concurrent pages sharing a title bitmap_md5 upsert cleanly, and unrenderable crops settle to empty string."""
    user_id = 43
    file_id = 2051
    shared_md5 = "1" * 32
    corrupt_md5 = "2" * 32

    await blob_storage.put(
        CACHE_BUCKET, f"{file_id}/titles/{shared_md5}.png", b"\x89PNG\r\n\x1a\n"
    )
    async with session_manager.session() as session:
        session.add(
            UserFileDO(
                id=file_id,
                user_id=user_id,
                storage_key="dup_titles_key",
                file_name="Dup.note",
                directory_id=0,
                is_active="Y",
            )
        )
        session.add_all(
            [
                NotePageContentDO(
                    file_id=file_id,
                    page_index=0,
                    page_id="p0",
                    content_hash="h0",
                    text_content="Already OCRd",
                ),
                NotePageContentDO(
                    file_id=file_id,
                    page_index=1,
                    page_id="p1",
                    content_hash="h1",
                    text_content="Already OCRd",
                ),
                NoteTitleDO(
                    user_id=user_id,
                    file_id=file_id,
                    title_index=0,
                    page_index=0,
                    bitmap_md5=shared_md5,
                ),
                NoteTitleDO(
                    user_id=user_id,
                    file_id=file_id,
                    title_index=1,
                    page_index=1,
                    bitmap_md5=shared_md5,
                ),
                NoteTitleDO(
                    user_id=user_id,
                    file_id=file_id,
                    title_index=2,
                    page_index=1,
                    bitmap_md5=corrupt_md5,
                ),
                SystemTaskDO(
                    user_id=user_id,
                    entity_id=file_id,
                    task_type=TaskType.OCR_EXTRACTION,
                    key="page_p0",
                    status="COMPLETED",
                ),
                SystemTaskDO(
                    user_id=user_id,
                    entity_id=file_id,
                    task_type=TaskType.OCR_EXTRACTION,
                    key="page_p1",
                    status="COMPLETED",
                ),
            ]
        )
        await session.commit()

    note_metadata_service = NoteMetadataService(
        session_manager=session_manager, blob_storage=blob_storage
    )

    async def _fake_get_title_png_key(
        *, user_id: int, file_id: int, bitmap_md5: str
    ) -> str | None:
        if bitmap_md5 == shared_md5:
            return f"{file_id}/titles/{shared_md5}.png"
        return None

    ocr = OcrModule(
        file_service=file_service,
        ocr_model=FakeOcrModel(),
        note_metadata_service=note_metadata_service,
    )
    with patch.object(
        note_metadata_service,
        "get_title_png_key",
        new=AsyncMock(side_effect=_fake_get_title_png_key),
    ):
        r0, r1 = await asyncio.gather(
            ocr.run(
                file_id, session_manager, page_index=0, page_id="p0", user_id=user_id
            ),
            ocr.run(
                file_id, session_manager, page_index=1, page_id="p1", user_id=user_id
            ),
        )
    assert r0 is True and r1 is True

    async with session_manager.session() as session:
        shared_row = await session.get(
            NoteTitleTranscriptDO, (user_id, file_id, shared_md5)
        )
        corrupt_row = await session.get(
            NoteTitleTranscriptDO, (user_id, file_id, corrupt_md5)
        )
    assert shared_row is not None and shared_row.text_content.startswith("Transcribed")
    assert corrupt_row is not None and corrupt_row.text_content == ""
    # Corrupt title recorded as "" so run_if_needed settles instead of looping.
    assert (
        await ocr.run_if_needed(
            file_id, session_manager, page_index=1, page_id="p1", user_id=user_id
        )
        is False
    )


async def test_ocr_module_cleanup_file_deletes_title_transcripts_for_owner_only(
    ocr_module: OcrModule,
    session_manager: DatabaseSessionManager,
) -> None:
    """cleanup_file removes NoteTitleTranscriptDO rows only for target (user_id, file_id)."""
    async with session_manager.session() as session:
        session.add_all(
            [
                NoteTitleTranscriptDO(
                    user_id=7, file_id=2060, bitmap_md5="md5_1", text_content="Mine"
                ),
                NoteTitleTranscriptDO(
                    user_id=8, file_id=2060, bitmap_md5="md5_1", text_content="Other"
                ),
                NoteTitleTranscriptDO(
                    user_id=7, file_id=2061, bitmap_md5="md5_1", text_content="Keep"
                ),
            ]
        )
        await session.commit()

    await ocr_module.cleanup_file(
        file_id=2060, user_id=7, session_manager=session_manager
    )

    async with session_manager.session() as session:
        assert await session.get(NoteTitleTranscriptDO, (7, 2060, "md5_1")) is None
        assert await session.get(NoteTitleTranscriptDO, (8, 2060, "md5_1")) is not None
        assert await session.get(NoteTitleTranscriptDO, (7, 2061, "md5_1")) is not None


async def test_ocr_module_backfills_titles_on_legacy_version_upgrade_without_re_ocring_pages(
    session_manager: DatabaseSessionManager,
    file_service: FileService,
    blob_storage: BlobStorage,
) -> None:
    """Legacy COMPLETED OCR tasks (data=None) upgrade to v2 by transcribing only missing titles."""
    user_id = 1
    file_id = 2070
    title_md5 = "11111111111111111111111111111111"
    await blob_storage.put(
        CACHE_BUCKET, f"{file_id}/titles/{title_md5}.png", b"title-png"
    )
    # Deliberately omit page PNGs from CACHE_BUCKET to prove full-page OCR is skipped.
    async with session_manager.session() as session:
        session.add_all(
            [
                UserFileDO(
                    id=file_id,
                    user_id=user_id,
                    storage_key="k2070",
                    file_name="Legacy.note",
                    directory_id=0,
                ),
                NotePageContentDO(
                    file_id=file_id,
                    page_index=0,
                    page_id="p0",
                    content_hash="h0",
                    text_content="Existing page 0 text",
                ),
                NotePageContentDO(
                    file_id=file_id,
                    page_index=1,
                    page_id="p1",
                    content_hash="h1",
                    text_content="Existing page 1 text",
                ),
                NoteTitleDO(
                    user_id=user_id,
                    file_id=file_id,
                    title_index=0,
                    page_index=0,
                    level=1,
                    bitmap_md5=title_md5,
                ),
                SystemTaskDO(
                    user_id=user_id,
                    entity_id=file_id,
                    task_type=TaskType.OCR_EXTRACTION,
                    key="page_p0",
                    status="COMPLETED",
                    data=None,
                ),
                SystemTaskDO(
                    user_id=user_id,
                    entity_id=file_id,
                    task_type=TaskType.OCR_EXTRACTION,
                    key="page_p1",
                    status="COMPLETED",
                    data=None,
                ),
            ]
        )
        await session.commit()

    calls: list[bytes] = []

    class RecordingOcrModel(FakeOcrModel):
        async def extract_text(self, png_data: bytes, prompt: str) -> str:
            calls.append(png_data)
            return "Backfilled Heading"

    note_metadata_service = NoteMetadataService(
        session_manager=session_manager, blob_storage=blob_storage
    )
    ocr = OcrModule(
        file_service=file_service,
        ocr_model=RecordingOcrModel(),
        note_metadata_service=note_metadata_service,
    )
    with patch.object(
        note_metadata_service,
        "get_title_png_key",
        new=AsyncMock(return_value=f"{file_id}/titles/{title_md5}.png"),
    ):
        assert (
            await ocr.run(
                file_id, session_manager, page_index=0, page_id="p0", user_id=user_id
            )
            is True
        )
        assert (
            await ocr.run(
                file_id, session_manager, page_index=1, page_id="p1", user_id=user_id
            )
            is True
        )

    # Exactly 1 LLM call: the single title crop on p0. Zero full-page OCR calls.
    assert calls == [b"title-png"]
    async with session_manager.session() as session:
        p0 = (
            await session.execute(
                select(NotePageContentDO).where(
                    NotePageContentDO.file_id == file_id,
                    NotePageContentDO.page_id == "p0",
                )
            )
        ).scalar_one()
        p1 = (
            await session.execute(
                select(NotePageContentDO).where(
                    NotePageContentDO.file_id == file_id,
                    NotePageContentDO.page_id == "p1",
                )
            )
        ).scalar_one()
        title_row = await session.get(
            NoteTitleTranscriptDO, (user_id, file_id, title_md5)
        )
        tasks = list(
            (
                await session.execute(
                    select(SystemTaskDO).where(
                        SystemTaskDO.entity_id == file_id,
                        SystemTaskDO.task_type == TaskType.OCR_EXTRACTION,
                    )
                )
            ).scalars()
        )
    assert p0.text_content == "Existing page 0 text"
    assert p1.text_content == "Existing page 1 text"
    assert title_row is not None and title_row.text_content == "Backfilled Heading"
    assert {t.key: t.data for t in tasks} == {"page_p0": "v2", "page_p1": "v2"}
    assert (
        await ocr.run_if_needed(
            file_id, session_manager, page_index=0, page_id="p0", user_id=user_id
        )
        is False
    )


async def test_ocr_module_explicit_reprocess_still_runs_full_page_ocr_with_titles(
    session_manager: DatabaseSessionManager,
    file_service: FileService,
    blob_storage: BlobStorage,
) -> None:
    """When SystemTaskDO is cleared for reprocessing, full-page OCR still runs even if text_content exists."""
    user_id = 1
    file_id = 2071
    title_md5 = "22222222222222222222222222222222"
    await blob_storage.put(CACHE_BUCKET, f"{file_id}/pages/p0.png", b"page-png")
    await blob_storage.put(
        CACHE_BUCKET, f"{file_id}/titles/{title_md5}.png", b"title-png"
    )
    async with session_manager.session() as session:
        session.add_all(
            [
                UserFileDO(
                    id=file_id,
                    user_id=user_id,
                    storage_key="k2071",
                    file_name="Reprocess.note",
                    directory_id=0,
                ),
                NotePageContentDO(
                    file_id=file_id,
                    page_index=0,
                    page_id="p0",
                    content_hash="h0",
                    text_content="Old page text",
                ),
                NoteTitleDO(
                    user_id=user_id,
                    file_id=file_id,
                    title_index=0,
                    page_index=0,
                    level=1,
                    bitmap_md5=title_md5,
                ),
            ]
        )
        await session.commit()

    calls: list[bytes] = []

    class RecordingOcrModel(FakeOcrModel):
        async def extract_text(self, png_data: bytes, prompt: str) -> str:
            calls.append(png_data)
            return "Fresh page text" if png_data == b"page-png" else "Fresh heading"

    note_metadata_service = NoteMetadataService(
        session_manager=session_manager, blob_storage=blob_storage
    )
    ocr = OcrModule(
        file_service=file_service,
        ocr_model=RecordingOcrModel(),
        note_metadata_service=note_metadata_service,
    )
    with patch.object(
        note_metadata_service,
        "get_title_png_key",
        new=AsyncMock(return_value=f"{file_id}/titles/{title_md5}.png"),
    ):
        assert (
            await ocr.run(
                file_id, session_manager, page_index=0, page_id="p0", user_id=user_id
            )
            is True
        )

    assert calls == [b"page-png", b"title-png"]
    async with session_manager.session() as session:
        p0 = (
            await session.execute(
                select(NotePageContentDO).where(
                    NotePageContentDO.file_id == file_id,
                    NotePageContentDO.page_id == "p0",
                )
            )
        ).scalar_one()
        title_row = await session.get(
            NoteTitleTranscriptDO, (user_id, file_id, title_md5)
        )
    assert p0.text_content == "Fresh page text"
    assert title_row is not None and title_row.text_content == "Fresh heading"


async def test_ocr_preserves_user_edit_and_tracks_text_revision(
    ocr_module: OcrModule,
    file_service: FileService,
    session_manager: DatabaseSessionManager,
    blob_storage: BlobStorage,
) -> None:
    """Verify OcrModule preserves human edits (both full and blank fast-path) and bumps text_revision on unedited changes."""
    assert file_service.event_bus is not None
    transcribed_events: list[NotePageTranscribedEvent] = []

    async def on_transcribed(event: NotePageTranscribedEvent) -> None:
        transcribed_events.append(event)

    file_service.event_bus.subscribe(
        NotePageTranscribedEvent, on_transcribed, inline=True
    )

    file_id = 1090
    await blob_storage.put(
        CACHE_BUCKET, get_page_png_path(file_id, "p_edit"), b"new-ink-png"
    )
    await blob_storage.put(
        CACHE_BUCKET, get_page_png_path(file_id, "p_auto"), b"auto-png"
    )

    async with session_manager.session() as session:
        session.add_all(
            [
                UserFileDO(
                    id=file_id,
                    user_id=7,
                    storage_key="preserve_edit_key",
                    file_name="Journal.note",
                    directory_id=0,
                ),
                NotePageContentDO(
                    file_id=file_id,
                    page_index=0,
                    page_id="p_edit",
                    content_hash="h_edit_new",
                    text_content="Human curated text",
                    ocr_text=None,
                    is_user_edited=True,
                    text_revision=5,
                    ocr_newer=True,
                ),
                NotePageContentDO(
                    file_id=file_id,
                    page_index=1,
                    page_id="p_edit_blank",
                    content_hash="h_blank_new",
                    text_content="Human note on erased page",
                    ocr_text="Old OCR",
                    is_user_edited=True,
                    text_revision=2,
                    ocr_newer=True,
                ),
                NotePageMetadataDO(
                    user_id=7,
                    file_id=file_id,
                    page_index=1,
                    page_id="p_edit_blank",
                    content_hash="h_blank_new",
                    has_ink=False,
                    has_drawables=False,
                ),
                NotePageContentDO(
                    file_id=file_id,
                    page_index=2,
                    page_id="p_auto",
                    content_hash="h_auto",
                    text_content=None,
                ),
            ]
        )
        await session.commit()

    # 1. Re-OCR on a user-edited page with ink: updates ocr_text only, no event emitted.
    await ocr_module.process(file_id, session_manager, page_index=0, page_id="p_edit")
    # 2. Re-OCR blank fast path on a user-edited page: sets ocr_text="", keeps human text, no event emitted.
    await ocr_module.process(
        file_id, session_manager, page_index=1, page_id="p_edit_blank"
    )
    assert transcribed_events == []

    # 3. Unedited page: first OCR bumps revision 0 -> 1; identical re-OCR keeps revision at 1; changed re-OCR bumps to 2.
    await ocr_module.process(file_id, session_manager, page_index=2, page_id="p_auto")
    await ocr_module.process(file_id, session_manager, page_index=2, page_id="p_auto")
    await blob_storage.put(
        CACHE_BUCKET, get_page_png_path(file_id, "p_auto"), b"auto-png-longer"
    )
    await ocr_module.process(file_id, session_manager, page_index=2, page_id="p_auto")

    async with session_manager.session() as session:
        rows = {
            r.page_id: r
            for r in (
                await session.execute(
                    select(NotePageContentDO)
                    .options(undefer_group("edit_tracking"))
                    .where(NotePageContentDO.file_id == file_id)
                )
            )
            .scalars()
            .all()
        }

    assert rows["p_edit"].text_content == "Human curated text"
    assert rows["p_edit"].ocr_text == "Transcribed (11 bytes)"
    assert rows["p_edit"].is_user_edited is True
    assert rows["p_edit"].text_revision == 5
    assert rows["p_edit"].ocr_newer is True

    assert rows["p_edit_blank"].text_content == "Human note on erased page"
    assert rows["p_edit_blank"].ocr_text == ""
    assert rows["p_edit_blank"].is_user_edited is True
    assert rows["p_edit_blank"].text_revision == 2
    assert rows["p_edit_blank"].ocr_newer is True

    assert rows["p_auto"].text_content == "Transcribed (15 bytes)"
    assert rows["p_auto"].ocr_text is None
    assert rows["p_auto"].is_user_edited is False
    assert rows["p_auto"].text_revision == 2
    assert rows["p_auto"].ocr_newer is False
    assert [ev.text_content for ev in transcribed_events] == [
        "Transcribed (8 bytes)",
        "Transcribed (15 bytes)",
    ]

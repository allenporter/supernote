"""Integration tests for paired-PDF processing through shared page pipeline stages."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image
from reportlab.pdfgen.canvas import Canvas
from sqlalchemy import select

from supernote.models.base import TaskType
from supernote.server.components.conversion.processor import PngConversionModule
from supernote.server.components.fake_ai.embedding import FakeEmbeddingModel
from supernote.server.components.fake_ai.ocr import FakeOcrModel
from supernote.server.components.fake_ai.summary import FakeSummaryModel
from supernote.server.components.note_metadata.processor import NoteMetadataModule
from supernote.server.components.processor import ProcessorService
from supernote.server.components.processor.page_hashing import PageHashingModule
from supernote.server.components.search.processor import EmbeddingModule
from supernote.server.components.summary import SummaryService
from supernote.server.components.summary.processor import SummaryModule
from supernote.server.components.transcript.processor import OcrModule
from supernote.server.constants import CACHE_BUCKET, USER_DATA_BUCKET
from supernote.server.db.models.file import UserFileDO
from supernote.server.db.models.note_processing import (
    NoteMetadataDO,
    NotePageContentDO,
    NotePageMetadataDO,
)
from supernote.server.db.models.summary import SummaryDO
from supernote.server.db.session import DatabaseSessionManager
from supernote.server.events import LocalEventBus
from supernote.server.services.blob import BlobStorage
from supernote.server.services.file import FileService
from supernote.server.services.user import UserService
from supernote.server.utils.paths import get_page_png_path


@pytest.fixture
def file_service(
    storage_root: Path,
    blob_storage: BlobStorage,
    user_service: UserService,
    session_manager: DatabaseSessionManager,
) -> FileService:
    """Provide a FileService wired to the test storage and session manager.

    Local copy of `tests/server/conftest.py`'s fixture: this module lives under
    `tests/integration/`, outside the server conftest's scope. No event bus is
    needed — the pipeline tests drive modules directly instead of via events.
    """
    return FileService(
        storage_root=storage_root,
        blob_storage=blob_storage,
        user_service=user_service,
        session_manager=session_manager,
        event_bus=LocalEventBus(),
    )


async def test_paired_pdf_runs_through_page_processing_stages(
    session_manager: DatabaseSessionManager,
    blob_storage: BlobStorage,
    file_service: FileService,
    user_service: UserService,
    test_user_id: int,
) -> None:
    file_id = 9301
    pdf_key = "processor_pdf_mark_9301.pdf"
    mark_key = "processor_pdf_mark_9301.pdf.mark"
    pdf_buffer = BytesIO()
    canvas = Canvas(pdf_buffer, pagesize=(612, 792))
    canvas.drawString(72, 720, "PDF page for OCR")
    canvas.save()
    await blob_storage.put(USER_DATA_BUCKET, pdf_key, pdf_buffer.getvalue())
    mark_path = Path("tests/testdata/nelinory/A5X_TestNote.pdf.mark")
    await blob_storage.put(USER_DATA_BUCKET, mark_key, mark_path.read_bytes())

    async with session_manager.session() as session:
        session.add_all(
            [
                UserFileDO(
                    id=file_id,
                    user_id=test_user_id,
                    directory_id=0,
                    file_name="Processor.pdf",
                    is_folder="N",
                    storage_key=pdf_key,
                    md5="processor-pdf-md5",
                ),
                UserFileDO(
                    id=file_id + 1,
                    user_id=test_user_id,
                    directory_id=0,
                    file_name="Processor.pdf.mark",
                    is_folder="N",
                    storage_key=mark_key,
                    md5="processor-mark-md5",
                ),
            ]
        )
        await session.commit()

    ocr_model = FakeOcrModel()
    summary_service = SummaryService(
        user_service=user_service,
        session_manager=session_manager,
    )
    processor = ProcessorService(
        event_bus=LocalEventBus(),
        session_manager=session_manager,
        file_service=file_service,
    )
    processor.set_modules(
        [
            PageHashingModule(file_service),
            NoteMetadataModule(file_service),
            PngConversionModule(file_service),
            OcrModule(file_service, ocr_model),
            EmbeddingModule(file_service, FakeEmbeddingModel()),
            SummaryModule(file_service, summary_service, FakeSummaryModel()),
        ]
    )
    assert await processor.process_file(file_id, user_id=test_user_id)

    async with session_manager.session() as session:
        page = (
            await session.execute(
                select(NotePageContentDO).where(
                    NotePageContentDO.file_id == file_id,
                    NotePageContentDO.page_index == 0,
                )
            )
        ).scalar_one()
        metadata = await session.get(NoteMetadataDO, (test_user_id, file_id))
        page_metadata = await session.get(
            NotePageMetadataDO, (test_user_id, file_id, 0)
        )
        summaries = (
            (
                await session.execute(
                    select(SummaryDO).where(SummaryDO.file_id == file_id)
                )
            )
            .scalars()
            .all()
        )

    assert page.page_id == "pdf1"
    assert page.text_content is not None
    assert page.text_content.startswith("Transcribed")
    assert len(ocr_model.calls) == 1
    assert ocr_model.calls[0][0].startswith(b"\x89PNG\r\n\x1a\n")
    assert metadata is not None and metadata.file_type == "pdf"
    assert page_metadata is not None and page_metadata.has_drawables
    assert summaries

    png_key = get_page_png_path(file_id, "pdf1")
    png_bytes = await blob_storage.get_bytes(CACHE_BUCKET, png_key)
    with Image.open(BytesIO(png_bytes)) as image:
        assert image.format == "PNG"
        assert image.width > 0
        assert image.height > 0


async def test_unpaired_pdf_renders_plain_page_previews(
    session_manager: DatabaseSessionManager,
    blob_storage: BlobStorage,
    file_service: FileService,
    user_service: UserService,
    test_user_id: int,
) -> None:
    """Verify plain PDFs hash, sync metadata, and render first-page PNGs without a sidecar."""
    file_id = 9401
    pdf_key = "processor_pdf_plain_9401.pdf"
    pdf_buffer = BytesIO()
    canvas = Canvas(pdf_buffer, pagesize=(612, 792))
    canvas.drawString(72, 720, "Unpaired PDF page")
    canvas.save()
    await blob_storage.put(USER_DATA_BUCKET, pdf_key, pdf_buffer.getvalue())

    async with session_manager.session() as session:
        session.add(
            UserFileDO(
                id=file_id,
                user_id=test_user_id,
                directory_id=0,
                file_name="Solo.pdf",
                is_folder="N",
                storage_key=pdf_key,
                md5="plain-pdf-md5",
            )
        )
        await session.commit()

    processor = ProcessorService(
        event_bus=LocalEventBus(),
        session_manager=session_manager,
        file_service=file_service,
    )
    processor.set_modules(
        [
            PageHashingModule(file_service),
            NoteMetadataModule(file_service),
            PngConversionModule(file_service),
        ]
    )

    assert await processor.process_file(
        file_id,
        user_id=test_user_id,
        task_types={TaskType.PAGE_HASHING, TaskType.NOTE_METADATA},
    )
    assert await processor.process_file(
        file_id,
        user_id=test_user_id,
        task_types={TaskType.PNG_CONVERSION},
        page_indices={0},
    )

    async with session_manager.session() as session:
        page = (
            await session.execute(
                select(NotePageContentDO).where(
                    NotePageContentDO.file_id == file_id,
                    NotePageContentDO.page_index == 0,
                )
            )
        ).scalar_one()
    assert page.page_id == "pdf1"

    png_bytes = await blob_storage.get_bytes(
        CACHE_BUCKET, get_page_png_path(file_id, "pdf1")
    )
    with Image.open(BytesIO(png_bytes)) as image:
        assert image.format == "PNG"
        assert image.width > 0
        assert image.height > 0

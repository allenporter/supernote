"""Unit tests for ConversionService."""

import base64
import hashlib
import io
import re
import zlib
from pathlib import Path
from unittest.mock import patch

import pytest
from pypdf import PdfReader
from reportlab.pdfgen.canvas import Canvas
from sqlalchemy import select, text

from supernote.models.base import ProcessingStatus, TaskEntityType, TaskType
from supernote.models.summary import (
    AddSummaryDTO,
    AddSummaryGroupDTO,
    SummaryItem,
    UpdateSummaryDTO,
)
from supernote.server.components.conversion import (
    CONVERSION_SERVICE_KEY,
    ConversionService,
    ConvertedBlob,
)
from supernote.server.components.conversion.service import _clean_markdown_for_pdf_text
from supernote.server.components.summary import SUMMARY_SERVICE_KEY
from supernote.server.constants import CACHE_BUCKET, USER_DATA_BUCKET
from supernote.server.core import ServerCore
from supernote.server.db.models.file import UserFileDO
from supernote.server.db.models.note_processing import (
    NotePageContentDO,
    NoteTitleDO,
    NoteTitleTranscriptDO,
    SystemTaskDO,
)
from supernote.server.db.session import DatabaseSessionManager
from supernote.server.events import (
    SummaryDeletedEvent,
    SummaryUpdatedEvent,
    VfsContentUpdatedEvent,
)
from supernote.server.exceptions import FileError, FileNotFound
from supernote.server.services.blob import BlobStorage
from supernote.server.utils.paths import (
    get_conversion_pdf_path,
    get_pdf_cover_png_path,
    get_pdf_mark_conversion_prefix,
    get_summary_handwriting_prefix,
)
from supernote.server.utils.pdf_mark import merge_pdf_marked_document
from tests.server.components.conftest import LoadComponents


async def _read(blob_storage: BlobStorage, key: str) -> bytes:
    return b"".join([chunk async for chunk in blob_storage.get(CACHE_BUCKET, key)])


async def test_convert_pdf_mark_to_pdf_preserves_original_text(
    conversion_service: ConversionService,
    session_manager: DatabaseSessionManager,
    blob_storage: BlobStorage,
    test_user_id: int,
) -> None:
    pdf_id = 5011
    pdf_key = "pdf_mark_5011.pdf"
    mark_key = "pdf_mark_5011.pdf.mark"
    pdf_buffer = io.BytesIO()
    canvas = Canvas(pdf_buffer, pagesize=(612, 792))
    canvas.drawString(72, 720, "Selectable original PDF text")
    canvas.save()
    await blob_storage.put(USER_DATA_BUCKET, pdf_key, pdf_buffer.getvalue())
    mark_path = Path("tests/testdata/nelinory/A5X_TestNote.pdf.mark")
    await blob_storage.put(USER_DATA_BUCKET, mark_key, mark_path.read_bytes())
    async with session_manager.session() as session:
        session.add_all(
            [
                UserFileDO(
                    id=pdf_id,
                    user_id=test_user_id,
                    directory_id=0,
                    file_name="Reading.pdf",
                    is_folder="N",
                    storage_key=pdf_key,
                    md5="pdf-md5",
                ),
                UserFileDO(
                    id=pdf_id + 1,
                    user_id=test_user_id,
                    directory_id=0,
                    file_name="Reading.pdf.mark",
                    is_folder="N",
                    storage_key=mark_key,
                    md5="mark-md5",
                ),
            ]
        )
        await session.commit()

    await conversion_service.convert_pdf_mark_to_pdf("test@example.com", pdf_id)
    blob = await conversion_service.get_pdf_marked_pdf("test@example.com", pdf_id)

    assert blob is not None
    assert blob.file_name == "Reading-annotated.pdf"
    merged = PdfReader(io.BytesIO(await _read(blob_storage, blob.storage_key)))
    assert "Selectable original PDF text" in merged.pages[0].extract_text()


async def test_convert_pdf_mark_to_pdf_skips_merge_when_cache_is_current(
    conversion_service: ConversionService,
    session_manager: DatabaseSessionManager,
    blob_storage: BlobStorage,
    test_user_id: int,
) -> None:
    """Repeat conversions with unchanged revisions must not re-merge the document."""
    pdf_id = 5021
    pdf_key = "pdf_mark_cache_5021.pdf"
    mark_key = "pdf_mark_cache_5021.pdf.mark"
    pdf_buffer = io.BytesIO()
    canvas = Canvas(pdf_buffer, pagesize=(612, 792))
    canvas.drawString(72, 720, "Selectable original PDF text")
    canvas.save()
    await blob_storage.put(USER_DATA_BUCKET, pdf_key, pdf_buffer.getvalue())
    mark_path = Path("tests/testdata/nelinory/A5X_TestNote.pdf.mark")
    await blob_storage.put(USER_DATA_BUCKET, mark_key, mark_path.read_bytes())
    async with session_manager.session() as session:
        session.add_all(
            [
                UserFileDO(
                    id=pdf_id,
                    user_id=test_user_id,
                    directory_id=0,
                    file_name="CachedReading.pdf",
                    is_folder="N",
                    storage_key=pdf_key,
                    md5="pdf-md5-cache",
                ),
                UserFileDO(
                    id=pdf_id + 1,
                    user_id=test_user_id,
                    directory_id=0,
                    file_name="CachedReading.pdf.mark",
                    is_folder="N",
                    storage_key=mark_key,
                    md5="mark-md5-cache",
                ),
            ]
        )
        await session.commit()

    with patch(
        "supernote.server.components.conversion.service.merge_pdf_marked_document",
        wraps=merge_pdf_marked_document,
    ) as merge_spy:
        await conversion_service.convert_pdf_mark_to_pdf("test@example.com", pdf_id)
        assert merge_spy.call_count == 1
        # Second call: same (pdf_md5, mark_md5) revision -> cache hit, no re-merge.
        await conversion_service.convert_pdf_mark_to_pdf("test@example.com", pdf_id)
        assert merge_spy.call_count == 1

        # New mark revision -> cache key changes, merge runs again.
        async with session_manager.session() as session:
            mark_row = await session.get(UserFileDO, pdf_id + 1)
            assert mark_row is not None
            mark_row.md5 = "mark-md5-cache-rotated"
            await session.commit()
        await conversion_service.convert_pdf_mark_to_pdf("test@example.com", pdf_id)
        assert merge_spy.call_count == 2


@pytest.fixture
async def conversion_service(
    component_core: ServerCore,
    load_components: LoadComponents,
) -> ConversionService:
    await load_components("conversion", "web_ui", start=False)
    return component_core.app[CONVERSION_SERVICE_KEY]


async def test_convert_note_to_png_and_resolve_page(
    conversion_service: ConversionService,
    session_manager: DatabaseSessionManager,
    blob_storage: BlobStorage,
    test_user_id: int,
    test_note_path: Path,
) -> None:
    user_email = "test@example.com"
    file_id = 5001
    storage_key = "note_5001.note"

    await blob_storage.put(USER_DATA_BUCKET, storage_key, test_note_path.read_bytes())
    async with session_manager.session() as session:
        session.add(
            UserFileDO(
                id=file_id,
                user_id=test_user_id,
                directory_id=0,
                file_name="My_Notebook.note",
                is_folder="N",
                storage_key=storage_key,
                md5="md5_5001",
            )
        )
        await session.commit()

    page_numbers = await conversion_service.convert_note_to_png(user_email, file_id)
    assert len(page_numbers) > 0
    assert page_numbers[0] == 0

    blob = await conversion_service.get_note_png_page(user_email, file_id, 0)
    assert blob is not None
    assert blob.file_name == "My_Notebook_page_0.png"
    assert await blob_storage.exists(CACHE_BUCKET, blob.storage_key)

    # Non-existent page or unknown user returns None
    assert await conversion_service.get_note_png_page(user_email, file_id, 999) is None
    assert (
        await conversion_service.get_note_png_page("unknown@example.com", file_id, 0)
        is None
    )


async def test_convert_note_to_png_page_subset_only_renders_requested_page(
    conversion_service: ConversionService,
    session_manager: DatabaseSessionManager,
    blob_storage: BlobStorage,
    test_user_id: int,
) -> None:
    user_email = "test@example.com"
    file_id = 5005
    storage_key = "note_5005.note"
    multipage_note = Path("tests/testdata/mmujynya/stroller.note")

    await blob_storage.put(USER_DATA_BUCKET, storage_key, multipage_note.read_bytes())
    async with session_manager.session() as session:
        session.add(
            UserFileDO(
                id=file_id,
                user_id=test_user_id,
                directory_id=0,
                file_name="MultiPage.note",
                is_folder="N",
                storage_key=storage_key,
                md5="md5_5005",
            )
        )
        await session.commit()

    cover_pages = await conversion_service.convert_note_to_png(
        user_email, file_id, page_indices={0}
    )
    assert cover_pages == [0]
    assert (
        await conversion_service.get_note_png_page(user_email, file_id, 0) is not None
    )
    assert await conversion_service.get_note_png_page(user_email, file_id, 1) is None

    all_pages = await conversion_service.convert_note_to_png(user_email, file_id)
    assert len(all_pages) >= 2
    assert (
        await conversion_service.get_note_png_page(user_email, file_id, 1) is not None
    )


async def test_convert_note_to_pdf_and_resolve(
    conversion_service: ConversionService,
    session_manager: DatabaseSessionManager,
    blob_storage: BlobStorage,
    test_user_id: int,
    test_data_dir: Path,
) -> None:
    user_email = "test@example.com"
    file_id = 5002
    storage_key = "note_5002.note"
    two_page_note = test_data_dir / "philips" / "blank-a6x-3.26.40-two-pages.note"

    await blob_storage.put(USER_DATA_BUCKET, storage_key, two_page_note.read_bytes())
    async with session_manager.session() as session:
        session.add(
            UserFileDO(
                id=file_id,
                user_id=test_user_id,
                directory_id=0,
                file_name="Project_Plan.note",
                is_folder="N",
                storage_key=storage_key,
                md5="md5_5002",
            )
        )
        await session.commit()

    assert await conversion_service.get_note_pdf(user_email, file_id) is None

    await conversion_service.convert_note_to_pdf(user_email, file_id, page_no_list=[])
    full_key = get_conversion_pdf_path(test_user_id, file_id, "md5_5002")
    full_pdf = await _read(blob_storage, full_key)

    # A page selection is stored apart from the full export it must not replace
    assert await conversion_service.get_note_pdf(user_email, file_id, [0]) is None
    await conversion_service.convert_note_to_pdf(user_email, file_id, page_no_list=[0])
    selection_key = get_conversion_pdf_path(test_user_id, file_id, "md5_5002", [0])

    assert await conversion_service.get_note_pdf(user_email, file_id) == ConvertedBlob(
        storage_key=full_key,
        file_name="Project_Plan.pdf",
    )
    assert await _read(blob_storage, full_key) == full_pdf
    assert await conversion_service.get_note_pdf(
        user_email, file_id, [0]
    ) == ConvertedBlob(
        storage_key=selection_key,
        file_name="Project_Plan.pdf",
    )
    selection_pdf = await _read(blob_storage, selection_key)
    assert selection_pdf.startswith(b"%PDF")
    assert selection_pdf != full_pdf


async def test_conversion_service_validation_errors(
    conversion_service: ConversionService,
    session_manager: DatabaseSessionManager,
    test_user_id: int,
) -> None:
    user_email = "test@example.com"

    with pytest.raises(FileNotFound):
        await conversion_service.convert_note_to_png(user_email, 99999)

    async with session_manager.session() as session:
        session.add_all(
            [
                UserFileDO(
                    id=5003,
                    user_id=test_user_id,
                    directory_id=0,
                    file_name="MissingMd5.note",
                    is_folder="N",
                    storage_key="k5003",
                    md5=None,
                ),
                UserFileDO(
                    id=5004,
                    user_id=test_user_id,
                    directory_id=0,
                    file_name="MissingStorageKey.note",
                    is_folder="N",
                    storage_key=None,
                    md5="md5_5004",
                ),
            ]
        )
        await session.commit()

    with pytest.raises(FileError, match="missing MD5"):
        await conversion_service.convert_note_to_png(user_email, 5003)

    with pytest.raises(FileNotFound, match="no content"):
        await conversion_service.convert_note_to_png(user_email, 5004)


DIGEST_MARK = "schaefer-dev/garmin_connect_20260016.pdf.mark"


async def test_convert_summary_to_pdf_and_png(
    conversion_service: ConversionService,
    blob_storage: BlobStorage,
    test_user_id: int,
    test_data_dir: Path,
) -> None:
    user_email = "test@example.com"
    summary = SummaryItem(
        id=7001, handwrite_inner_name="digest.mark", handwrite_md5="hwmd5"
    )
    await blob_storage.put(
        USER_DATA_BUCKET, "digest.mark", (test_data_dir / DIGEST_MARK).read_bytes()
    )

    assert await conversion_service.get_summary_pdf(user_email, summary) is None
    assert await conversion_service.get_summary_png_page(user_email, summary, 0) is None

    await conversion_service.convert_summary_to_pdf(user_email, summary)
    pdf_blob = await conversion_service.get_summary_pdf(user_email, summary)
    assert pdf_blob == ConvertedBlob(
        storage_key=f"conversions/{test_user_id}/summary_7001/handwrite_hwmd5.pdf",
        file_name="summary_7001.pdf",
    )
    assert (await _read(blob_storage, pdf_blob.storage_key)).startswith(b"%PDF")

    assert await conversion_service.convert_summary_to_png(user_email, summary) == [0]
    png_blob = await conversion_service.get_summary_png_page(user_email, summary, 0)
    assert png_blob is not None
    assert (await _read(blob_storage, png_blob.storage_key)).startswith(b"\x89PNG")
    assert await conversion_service.get_summary_png_page(user_email, summary, 1) is None

    # Cached renders are served without reading the source `.mark` blob again.
    await blob_storage.delete(USER_DATA_BUCKET, "digest.mark")
    await conversion_service.convert_summary_to_pdf(user_email, summary)
    assert await conversion_service.convert_summary_to_png(user_email, summary) == [0]


async def test_convert_summary_validation_errors(
    conversion_service: ConversionService,
    test_user_id: int,
) -> None:
    user_email = "test@example.com"
    no_handwriting = SummaryItem(id=7002)
    no_md5 = SummaryItem(id=7003, handwrite_inner_name="digest.mark")
    unsafe_md5 = SummaryItem(
        id=7004, handwrite_inner_name="digest.mark", handwrite_md5="../escape"
    )
    missing_blob = SummaryItem(
        id=7005, handwrite_inner_name="missing.mark", handwrite_md5="hwmd5"
    )

    for convert in (
        conversion_service.convert_summary_to_pdf,
        conversion_service.convert_summary_to_png,
    ):
        with pytest.raises(FileNotFound, match="Handwriting data not found"):
            await convert(user_email, no_handwriting)
        with pytest.raises(FileError, match="missing handwriting MD5"):
            await convert(user_email, no_md5)
        with pytest.raises(FileError, match="Invalid handwrite_md5"):
            await convert(user_email, unsafe_md5)
        with pytest.raises(FileNotFound, match="Handwriting data not found"):
            await convert(user_email, missing_blob)

    with pytest.raises(FileError, match="missing handwriting MD5"):
        await conversion_service.get_summary_pdf(user_email, no_md5)
    with pytest.raises(FileError, match="Invalid handwrite_md5"):
        await conversion_service.get_summary_png_page(user_email, unsafe_md5, 0)


_PDF_STREAM_RE = re.compile(rb"stream\r?\n(.*?)\r?\n?endstream", re.DOTALL)


def _extract_decompressed_pdf_streams(pdf_bytes: bytes) -> bytes:
    """Return joined decompressed PDF content streams for text assertions."""
    streams: list[bytes] = []
    for match in _PDF_STREAM_RE.finditer(pdf_bytes):
        data = match.group(1).strip()
        if data.endswith(b"~>"):
            data = base64.a85decode(data[:-2])
        try:
            streams.append(zlib.decompress(data))
        except zlib.error:
            streams.append(data)
    return b"\n".join(streams)


def test_clean_markdown_for_pdf_text_strips_markdown_and_mermaid_boilerplate() -> None:
    raw = """\
## Sprint Planning
- [x] Ship **searchable** `PDF` export
> See [design doc](https://example.com/spec)

| Owner | Status |
| :--- | :---: |
| Alice | Done |

---

```mermaid
flowchart TD
    subgraph Backend
        A["Auth Service"] --> B["SQLite Store"]
    end
    classDef muted fill:#eee
```
"""
    cleaned = _clean_markdown_for_pdf_text(raw)

    assert cleaned == "\n".join(
        [
            "Sprint Planning",
            "Ship searchable PDF export",
            "See design doc",
            "Owner Status",
            "Alice Done",
            "Backend",
            "A Auth Service B SQLite Store",
        ]
    )


async def test_convert_note_to_pdf_embeds_ocr_text_and_toc_outlines(
    conversion_service: ConversionService,
    session_manager: DatabaseSessionManager,
    blob_storage: BlobStorage,
    test_user_id: int,
    test_data_dir: Path,
) -> None:
    user_email = "test@example.com"
    file_id = 5010
    storage_key = "note_5010.note"
    two_page_note = test_data_dir / "philips" / "blank-a6x-3.26.40-two-pages.note"

    await blob_storage.put(USER_DATA_BUCKET, storage_key, two_page_note.read_bytes())
    async with session_manager.session() as session:
        session.add_all(
            [
                UserFileDO(
                    id=file_id,
                    user_id=test_user_id,
                    directory_id=0,
                    file_name="Architecture.note",
                    is_folder="N",
                    storage_key=storage_key,
                    md5="md5_5010",
                ),
                NotePageContentDO(
                    file_id=file_id,
                    page_index=0,
                    page_id="P0",
                    text_content=(
                        "# Overview\n```mermaid\nflowchart TD\n"
                        'A["Gateway"] --> B["Worker"]\n```\n'
                    ),
                ),
                NotePageContentDO(
                    file_id=file_id,
                    page_index=1,
                    page_id="P1",
                    text_content="Follow up action items",
                ),
                NoteTitleDO(
                    user_id=test_user_id,
                    file_id=file_id,
                    title_index=0,
                    page_index=0,
                    level=1,
                    bitmap_md5="md5_title_0",
                ),
                NoteTitleDO(
                    user_id=test_user_id,
                    file_id=file_id,
                    title_index=1,
                    page_index=0,
                    level=2,
                    bitmap_md5="md5_untranscribed",
                ),
                NoteTitleDO(
                    user_id=test_user_id,
                    file_id=file_id,
                    title_index=2,
                    page_index=1,
                    level=2,
                    bitmap_md5="md5_title_1",
                ),
                NoteTitleDO(
                    user_id=test_user_id,
                    file_id=file_id,
                    title_index=3,
                    page_index=1,
                    level=2,
                    bitmap_md5="md5_blank",
                ),
                # Another user's title on the same file_id must not leak into this PDF.
                NoteTitleDO(
                    user_id=test_user_id + 999,
                    file_id=file_id,
                    title_index=0,
                    page_index=0,
                    level=1,
                    bitmap_md5="md5_other_user",
                ),
                NoteTitleTranscriptDO(
                    user_id=test_user_id,
                    file_id=file_id,
                    bitmap_md5="md5_title_0",
                    text_content="System Architecture",
                ),
                NoteTitleTranscriptDO(
                    user_id=test_user_id,
                    file_id=file_id,
                    bitmap_md5="md5_title_1",
                    text_content="Next Steps",
                ),
                NoteTitleTranscriptDO(
                    user_id=test_user_id,
                    file_id=file_id,
                    bitmap_md5="md5_blank",
                    text_content="   ",
                ),
                NoteTitleTranscriptDO(
                    user_id=test_user_id + 999,
                    file_id=file_id,
                    bitmap_md5="md5_other_user",
                    text_content="Foreign Tenant Heading",
                ),
            ]
        )
        await session.commit()

    await conversion_service.convert_note_to_pdf(user_email, file_id, page_no_list=[])
    full_key = get_conversion_pdf_path(test_user_id, file_id, "md5_5010")
    pdf_bytes = await _read(blob_storage, full_key)

    streams = _extract_decompressed_pdf_streams(pdf_bytes)
    assert b"3 Tr" in streams
    assert b"Overview" in streams
    assert b"Gateway" in streams
    assert b"Worker" in streams
    assert b"Follow up action items" in streams
    assert b"flowchart" not in streams
    assert b"mermaid" not in streams

    assert b"/Outlines" in pdf_bytes
    assert b"(System Architecture)" in pdf_bytes
    assert b"(Next Steps)" in pdf_bytes
    assert b"(Foreign Tenant Heading)" not in pdf_bytes


async def test_convert_note_to_pdf_partial_pages_filters_toc_and_text(
    conversion_service: ConversionService,
    session_manager: DatabaseSessionManager,
    blob_storage: BlobStorage,
    test_user_id: int,
    test_data_dir: Path,
) -> None:
    user_email = "test@example.com"
    file_id = 5011
    storage_key = "note_5011.note"
    two_page_note = test_data_dir / "philips" / "blank-a6x-3.26.40-two-pages.note"

    await blob_storage.put(USER_DATA_BUCKET, storage_key, two_page_note.read_bytes())
    async with session_manager.session() as session:
        session.add_all(
            [
                UserFileDO(
                    id=file_id,
                    user_id=test_user_id,
                    directory_id=0,
                    file_name="Partial.note",
                    is_folder="N",
                    storage_key=storage_key,
                    md5="md5_5011",
                ),
                NotePageContentDO(
                    file_id=file_id,
                    page_index=0,
                    page_id="P0",
                    text_content="Excluded page zero text",
                ),
                NotePageContentDO(
                    file_id=file_id,
                    page_index=1,
                    page_id="P1",
                    text_content="Included page one text",
                ),
                NoteTitleDO(
                    user_id=test_user_id,
                    file_id=file_id,
                    title_index=0,
                    page_index=0,
                    level=1,
                    bitmap_md5="md5_p0",
                ),
                NoteTitleDO(
                    user_id=test_user_id,
                    file_id=file_id,
                    title_index=1,
                    page_index=1,
                    level=1,
                    bitmap_md5="md5_p1",
                ),
                NoteTitleTranscriptDO(
                    user_id=test_user_id,
                    file_id=file_id,
                    bitmap_md5="md5_p0",
                    text_content="Page Zero Heading",
                ),
                NoteTitleTranscriptDO(
                    user_id=test_user_id,
                    file_id=file_id,
                    bitmap_md5="md5_p1",
                    text_content="Page One Heading",
                ),
            ]
        )
        await session.commit()

    await conversion_service.convert_note_to_pdf(user_email, file_id, page_no_list=[1])
    selection_key = get_conversion_pdf_path(test_user_id, file_id, "md5_5011", [1])
    pdf_bytes = await _read(blob_storage, selection_key)

    streams = _extract_decompressed_pdf_streams(pdf_bytes)
    assert b"Included page one text" in streams
    assert b"Excluded page zero text" not in streams
    assert b"(Page One Heading)" in pdf_bytes
    assert b"(Page Zero Heading)" not in pdf_bytes


async def test_convert_note_to_pdf_handles_missing_title_transcript_table(
    conversion_service: ConversionService,
    session_manager: DatabaseSessionManager,
    blob_storage: BlobStorage,
    test_user_id: int,
    test_note_path: Path,
) -> None:
    user_email = "test@example.com"
    file_id = 5012
    storage_key = "note_5012.note"

    await blob_storage.put(USER_DATA_BUCKET, storage_key, test_note_path.read_bytes())
    async with session_manager.session() as session:
        session.add_all(
            [
                UserFileDO(
                    id=file_id,
                    user_id=test_user_id,
                    directory_id=0,
                    file_name="Legacy.note",
                    is_folder="N",
                    storage_key=storage_key,
                    md5="md5_5012",
                ),
                NotePageContentDO(
                    file_id=file_id,
                    page_index=0,
                    page_id="P0",
                    text_content="Legacy OCR transcript",
                ),
            ]
        )
        await session.execute(
            text(
                "ALTER TABLE f_note_title_transcript RENAME TO f_note_title_transcript_bak"
            )
        )
        await session.commit()

    try:
        await conversion_service.convert_note_to_pdf(
            user_email, file_id, page_no_list=[]
        )
        full_key = get_conversion_pdf_path(test_user_id, file_id, "md5_5012")
        pdf_bytes = await _read(blob_storage, full_key)

        streams = _extract_decompressed_pdf_streams(pdf_bytes)
        assert b"Legacy OCR transcript" in streams
        assert b"/Outlines" not in pdf_bytes
    finally:
        async with session_manager.session() as session:
            await session.execute(
                text(
                    "ALTER TABLE f_note_title_transcript_bak RENAME TO f_note_title_transcript"
                )
            )
            await session.commit()


async def test_summary_updated_event_cleans_stale_renders(
    conversion_service: ConversionService,
    component_core: ServerCore,
    blob_storage: BlobStorage,
    test_user_id: int,
) -> None:
    """Updating a summary removes stale handwrite_md5 renders while preserving current and unrelated ones."""
    summary_id = 7101
    # Use prefix-overlapping MD5s ("hwmd5" vs "hwmd5_v2") to verify exact prefix matching.
    old_prefix = get_summary_handwriting_prefix(test_user_id, summary_id, "hwmd5_v2")
    new_prefix = get_summary_handwriting_prefix(test_user_id, summary_id, "hwmd5")
    sibling_summary_prefix = get_summary_handwriting_prefix(
        test_user_id, 71010, "hwmd5_v2"
    )
    other_user_prefix = get_summary_handwriting_prefix(
        test_user_id + 1, summary_id, "hwmd5_v2"
    )

    old_pdf = f"{old_prefix}.pdf"
    old_png = f"{old_prefix}_page_0.png"
    new_pdf = f"{new_prefix}.pdf"
    new_png = f"{new_prefix}_page_0.png"
    sibling_pdf = f"{sibling_summary_prefix}.pdf"
    other_user_pdf = f"{other_user_prefix}.pdf"

    for key in (old_pdf, old_png, new_pdf, new_png, sibling_pdf, other_user_pdf):
        await blob_storage.put(CACHE_BUCKET, key, b"render")

    await component_core.event_bus.publish(
        SummaryUpdatedEvent(
            user_id=test_user_id,
            summary=SummaryItem(
                id=summary_id,
                handwrite_inner_name="digest.mark",
                handwrite_md5="hwmd5",
            ),
        )
    )
    await component_core.event_bus.wait_idle()

    assert await blob_storage.exists(CACHE_BUCKET, old_pdf) is False
    assert await blob_storage.exists(CACHE_BUCKET, old_png) is False
    assert await blob_storage.exists(CACHE_BUCKET, new_pdf) is True
    assert await blob_storage.exists(CACHE_BUCKET, new_png) is True
    assert await blob_storage.exists(CACHE_BUCKET, sibling_pdf) is True
    assert await blob_storage.exists(CACHE_BUCKET, other_user_pdf) is True


@pytest.mark.parametrize(
    ("handwrite_inner_name", "handwrite_md5"),
    [
        (None, None),
        ("digest.mark", None),
        ("digest.mark", "../escape"),
    ],
)
async def test_summary_updated_event_without_valid_handwriting_cleans_all_renders(
    conversion_service: ConversionService,
    component_core: ServerCore,
    blob_storage: BlobStorage,
    test_user_id: int,
    handwrite_inner_name: str | None,
    handwrite_md5: str | None,
) -> None:
    """Clearing or invalidating handwriting metadata removes all cached renders for that summary."""
    summary_id = 7103
    prefix = get_summary_handwriting_prefix(test_user_id, summary_id, "hwmd5")
    sibling_prefix = get_summary_handwriting_prefix(test_user_id, 71030, "hwmd5")
    for key in (f"{prefix}.pdf", f"{prefix}_page_0.png", f"{sibling_prefix}.pdf"):
        await blob_storage.put(CACHE_BUCKET, key, b"render")

    await component_core.event_bus.publish(
        SummaryUpdatedEvent(
            user_id=test_user_id,
            summary=SummaryItem(
                id=summary_id,
                handwrite_inner_name=handwrite_inner_name,
                handwrite_md5=handwrite_md5,
            ),
        )
    )
    await component_core.event_bus.wait_idle()

    assert await blob_storage.exists(CACHE_BUCKET, f"{prefix}.pdf") is False
    assert await blob_storage.exists(CACHE_BUCKET, f"{prefix}_page_0.png") is False
    assert await blob_storage.exists(CACHE_BUCKET, f"{sibling_prefix}.pdf") is True


async def test_summary_deleted_event_cleans_all_renders(
    conversion_service: ConversionService,
    component_core: ServerCore,
    blob_storage: BlobStorage,
    test_user_id: int,
) -> None:
    """Deleting a summary removes all cached renders for that summary only."""
    summary_id = 7102
    v1_prefix = get_summary_handwriting_prefix(test_user_id, summary_id, "md5_v1")
    v2_prefix = get_summary_handwriting_prefix(test_user_id, summary_id, "md5_v2")
    other_prefix = get_summary_handwriting_prefix(test_user_id, 71020, "md5_v1")

    for key in (
        f"{v1_prefix}.pdf",
        f"{v1_prefix}_page_0.png",
        f"{v2_prefix}.pdf",
        f"{other_prefix}.pdf",
    ):
        await blob_storage.put(CACHE_BUCKET, key, b"render")

    await component_core.event_bus.publish(
        SummaryDeletedEvent(user_id=test_user_id, summary_id=summary_id)
    )
    await component_core.event_bus.wait_idle()

    assert await blob_storage.exists(CACHE_BUCKET, f"{v1_prefix}.pdf") is False
    assert await blob_storage.exists(CACHE_BUCKET, f"{v1_prefix}_page_0.png") is False
    assert await blob_storage.exists(CACHE_BUCKET, f"{v2_prefix}.pdf") is False
    assert await blob_storage.exists(CACHE_BUCKET, f"{other_prefix}.pdf") is True


@pytest.fixture
async def rendered_summary_fixture(
    component_core: ServerCore,
    load_components: LoadComponents,
    blob_storage: BlobStorage,
    create_test_user: None,
    test_data_dir: Path,
) -> tuple[int, int, str, str]:
    """Create a group and summary with rendered PDF and PNG cached in CACHE_BUCKET."""
    await load_components("conversion", "summary", "web_ui", start=False)
    conversion_service = component_core.app[CONVERSION_SERVICE_KEY]
    summary_service = component_core.app[SUMMARY_SERVICE_KEY]
    user_email = "test@example.com"
    mark_bytes = (test_data_dir / DIGEST_MARK).read_bytes()
    await blob_storage.put(USER_DATA_BUCKET, "hw_v1.mark", mark_bytes)
    await blob_storage.put(USER_DATA_BUCKET, "hw_v2.mark", mark_bytes)

    group = await summary_service.add_group(
        user_email,
        AddSummaryGroupDTO(
            unique_identifier="grp-cache-1", name="Digest Group", md5_hash="grp-md5"
        ),
    )
    summary = await summary_service.add_summary(
        user_email,
        AddSummaryDTO(
            unique_identifier="sum-cache-1",
            parent_unique_identifier="grp-cache-1",
            content="Digest v1",
            handwrite_inner_name="hw_v1.mark",
            handwrite_md5="md5_v1",
        ),
    )
    assert group.id is not None and summary.id is not None

    await conversion_service.convert_summary_to_pdf(user_email, summary)
    await conversion_service.convert_summary_to_png(user_email, summary)
    pdf_blob = await conversion_service.get_summary_pdf(user_email, summary)
    png_blob = await conversion_service.get_summary_png_page(user_email, summary, 0)
    assert pdf_blob is not None and png_blob is not None
    return group.id, summary.id, pdf_blob.storage_key, png_blob.storage_key


async def test_summary_text_update_preserves_cached_handwriting_renders(
    component_core: ServerCore,
    blob_storage: BlobStorage,
    rendered_summary_fixture: tuple[int, int, str, str],
) -> None:
    """Editing summary text without changing handwrite_md5 preserves cached renders."""
    _, summary_id, pdf_key, png_key = rendered_summary_fixture
    summary_service = component_core.app[SUMMARY_SERVICE_KEY]

    await summary_service.update_summary(
        "test@example.com",
        UpdateSummaryDTO(id=summary_id, content="Digest v1 edited"),
    )
    await component_core.event_bus.wait_idle()

    assert await blob_storage.exists(CACHE_BUCKET, pdf_key) is True
    assert await blob_storage.exists(CACHE_BUCKET, png_key) is True


async def test_summary_handwriting_update_removes_stale_cached_renders(
    component_core: ServerCore,
    blob_storage: BlobStorage,
    rendered_summary_fixture: tuple[int, int, str, str],
) -> None:
    """Updating a summary's handwrite_md5 deletes prior cached renders."""
    _, summary_id, pdf_key, png_key = rendered_summary_fixture
    summary_service = component_core.app[SUMMARY_SERVICE_KEY]

    await summary_service.update_summary(
        "test@example.com",
        UpdateSummaryDTO(
            id=summary_id,
            handwrite_inner_name="hw_v2.mark",
            handwrite_md5="md5_v2",
        ),
    )
    await component_core.event_bus.wait_idle()

    assert await blob_storage.exists(CACHE_BUCKET, pdf_key) is False
    assert await blob_storage.exists(CACHE_BUCKET, png_key) is False


async def test_summary_group_delete_cascades_cached_render_cleanup(
    component_core: ServerCore,
    blob_storage: BlobStorage,
    rendered_summary_fixture: tuple[int, int, str, str],
) -> None:
    """Deleting a summary group cascades cache cleanup to its child summaries' renders."""
    group_id, _, pdf_key, png_key = rendered_summary_fixture
    summary_service = component_core.app[SUMMARY_SERVICE_KEY]

    await summary_service.delete_group("test@example.com", group_id)
    await component_core.event_bus.wait_idle()

    assert await blob_storage.exists(CACHE_BUCKET, pdf_key) is False
    assert await blob_storage.exists(CACHE_BUCKET, png_key) is False


async def test_file_overwrite_cleans_up_stale_conversion_pdf_blobs(
    component_core: ServerCore,
    conversion_service: ConversionService,
    blob_storage: BlobStorage,
    test_user_id: int,
    test_users: list[str],
) -> None:
    """Overwriting a file with a new MD5 deletes stale cached PDF exports via event bus."""
    user = test_users[0]
    content_v1 = b"note content v1"
    md5_v1 = hashlib.md5(content_v1).hexdigest()
    await blob_storage.put(USER_DATA_BUCKET, "conv_blob_v1", content_v1)

    entity_v1 = await component_core.file_service.finish_upload(
        user, "converted.note", "/", md5_v1, "conv_blob_v1"
    )

    pdf_v1 = get_conversion_pdf_path(
        user_id=test_user_id, file_id=entity_v1.id, file_md5=md5_v1
    )
    pdf_v1_pages = get_conversion_pdf_path(
        user_id=test_user_id, file_id=entity_v1.id, file_md5=md5_v1, page_no_list=[1]
    )
    await blob_storage.put(CACHE_BUCKET, pdf_v1, b"pdf bytes")
    await blob_storage.put(CACHE_BUCKET, pdf_v1_pages, b"pdf page bytes")

    content_v2 = b"note content v2"
    md5_v2 = hashlib.md5(content_v2).hexdigest()
    await blob_storage.put(USER_DATA_BUCKET, "conv_blob_v2", content_v2)

    await component_core.file_service.finish_upload(
        user, "converted.note", "/", md5_v2, "conv_blob_v2"
    )
    await component_core.event_bus.wait_idle()

    assert await blob_storage.exists(CACHE_BUCKET, pdf_v1) is False
    assert await blob_storage.exists(CACHE_BUCKET, pdf_v1_pages) is False


async def test_file_overwrite_same_md5_preserves_conversion_pdf_blobs(
    component_core: ServerCore,
    conversion_service: ConversionService,
    blob_storage: BlobStorage,
    test_user_id: int,
    test_users: list[str],
) -> None:
    """Re-uploading a file with identical MD5 preserves valid cached PDF exports."""
    user = test_users[0]
    content = b"identical note content"
    md5 = hashlib.md5(content).hexdigest()
    await blob_storage.put(USER_DATA_BUCKET, "same_md5_conv_1", content)

    entity = await component_core.file_service.finish_upload(
        user, "same_md5.note", "/", md5, "same_md5_conv_1"
    )
    pdf_key = get_conversion_pdf_path(
        user_id=test_user_id, file_id=entity.id, file_md5=md5
    )
    await blob_storage.put(CACHE_BUCKET, pdf_key, b"pdf")

    await blob_storage.put(USER_DATA_BUCKET, "same_md5_conv_2", content)
    await component_core.file_service.finish_upload(
        user, "same_md5.note", "/", md5, "same_md5_conv_2"
    )
    await component_core.event_bus.wait_idle()

    assert await blob_storage.exists(CACHE_BUCKET, pdf_key) is True


async def test_file_purge_cleans_up_conversion_pdf_blobs(
    component_core: ServerCore,
    conversion_service: ConversionService,
    blob_storage: BlobStorage,
    test_user_id: int,
    test_users: list[str],
) -> None:
    """Permanently purging a file deletes its cached PDF exports via VfsItemPurgedEvent."""
    user = test_users[0]
    content = b"note with conversions to purge"
    md5 = hashlib.md5(content).hexdigest()
    await blob_storage.put(USER_DATA_BUCKET, "purge_conv_blob", content)

    entity = await component_core.file_service.finish_upload(
        user, "purge_conv.note", "/", md5, "purge_conv_blob"
    )
    pdf_key = get_conversion_pdf_path(
        user_id=test_user_id, file_id=entity.id, file_md5=md5
    )
    await blob_storage.put(CACHE_BUCKET, pdf_key, b"pdf")

    await component_core.file_service.delete_item(user, entity.id)
    recycled = await component_core.file_service.list_recycle(user)
    await component_core.file_service.delete_from_recycle(user, [recycled[0].id])
    await component_core.event_bus.wait_idle()

    assert await blob_storage.exists(CACHE_BUCKET, pdf_key) is False


async def test_purging_pdf_pair_sweeps_all_marked_export_revisions(
    conversion_service: ConversionService,
    session_manager: DatabaseSessionManager,
    blob_storage: BlobStorage,
    test_user_id: int,
) -> None:
    """Verify purging either half of a PDF/sidecar pair deletes every cached merge.

    Merged exports are revision-addressed (`marked_{digest}.pdf`), so no single DB
    row names the current key; a stale revision would otherwise leak forever.
    """
    pdf_id = 5031
    marked_prefix = get_pdf_mark_conversion_prefix(test_user_id, pdf_id)
    live_key = f"{marked_prefix}{'a' * 64}.pdf"
    stale_key = f"{marked_prefix}{'b' * 64}.pdf"
    await blob_storage.put(CACHE_BUCKET, live_key, b"pdf")
    await blob_storage.put(CACHE_BUCKET, stale_key, b"pdf")

    # A content change on the PDF invalidates every cached merge of either half.
    await conversion_service._handle_vfs_content_updated(
        VfsContentUpdatedEvent(
            user_id=test_user_id,
            item_id=pdf_id,
            parent_id=0,
            name="Reading.pdf",
            full_path="/Reading.pdf",
            old_md5="old-md5",
            new_md5="new-md5",
        )
    )

    assert await blob_storage.exists(CACHE_BUCKET, live_key) is False
    assert await blob_storage.exists(CACHE_BUCKET, stale_key) is False


async def test_purging_pdf_deletes_all_marked_export_revisions(
    component_core: ServerCore,
    conversion_service: ConversionService,
    blob_storage: BlobStorage,
    test_user_id: int,
    test_users: list[str],
) -> None:
    """Verify a real recycle-bin purge sweeps every cached merge via the event bus."""
    user = test_users[0]
    content = b"pdf pair to purge"
    md5 = hashlib.md5(content).hexdigest()
    await blob_storage.put(USER_DATA_BUCKET, "purge_pair_blob", content)

    entity = await component_core.file_service.finish_upload(
        user, "PurgingPair.pdf", "/", md5, "purge_pair_blob"
    )
    marked_prefix = get_pdf_mark_conversion_prefix(test_user_id, entity.id)
    live_key = f"{marked_prefix}{'a' * 64}.pdf"
    stale_key = f"{marked_prefix}{'b' * 64}.pdf"
    await blob_storage.put(CACHE_BUCKET, live_key, b"pdf")
    await blob_storage.put(CACHE_BUCKET, stale_key, b"pdf")

    await component_core.file_service.delete_item(user, entity.id)
    recycled = await component_core.file_service.list_recycle(user)
    await component_core.file_service.delete_from_recycle(user, [recycled[0].id])
    await component_core.event_bus.wait_idle()

    assert await blob_storage.exists(CACHE_BUCKET, live_key) is False
    assert await blob_storage.exists(CACHE_BUCKET, stale_key) is False


async def test_cover_conversion_failure_discards_failed_preview_tasks(
    conversion_service: ConversionService,
    session_manager: DatabaseSessionManager,
    test_user_id: int,
) -> None:
    """Verify an unrenderable cover degrades to no pages and leaves no FAILED checkpoints.

    Left behind, those rows would be re-enqueued by startup recovery and the
    stalled-task poller into the full background DAG forever.
    """
    file_id = 5041
    async with session_manager.session() as session:
        session.add(
            UserFileDO(
                id=file_id,
                user_id=test_user_id,
                directory_id=0,
                file_name="Unreadable.pdf",
                is_folder="N",
                storage_key="unreadable.pdf",
                md5="pdf-md5-fail",
            )
        )
        await session.commit()

    with patch.object(
        conversion_service.processor_service,
        "process_file",
        side_effect=RuntimeError("encrypted PDF"),
    ):
        pages = await conversion_service.convert_file_cover_to_png(
            "test@example.com", file_id, page_indices={0}
        )
    assert pages == []

    # The failure path must also clear any FAILED rows a real render would leave.
    async with session_manager.session() as session:
        session.add_all(
            [
                SystemTaskDO(
                    user_id=test_user_id,
                    entity_type=TaskEntityType.FILE.value,
                    entity_id=file_id,
                    task_type=TaskType.PNG_CONVERSION,
                    key="page_p0",
                    status=ProcessingStatus.FAILED,
                ),
                SystemTaskDO(
                    user_id=test_user_id,
                    entity_type=TaskEntityType.FILE.value,
                    entity_id=file_id,
                    task_type=TaskType.OCR_EXTRACTION,
                    key="global",
                    status=ProcessingStatus.FAILED,
                ),
            ]
        )
        await session.commit()

    await conversion_service._discard_failed_preview_tasks(
        test_user_id, file_id, {TaskType.PAGE_HASHING, TaskType.PNG_CONVERSION}
    )

    async with session_manager.session() as session:
        remaining = (
            (
                await session.execute(
                    select(SystemTaskDO).where(SystemTaskDO.entity_id == file_id)
                )
            )
            .scalars()
            .all()
        )
    # Only the preview-stage row is discarded; unrelated stages are untouched.
    assert [row.task_type for row in remaining] == [TaskType.OCR_EXTRACTION.value]


async def test_cover_conversion_caps_oversized_plain_pdf_source(
    conversion_service: ConversionService,
    session_manager: DatabaseSessionManager,
    blob_storage: BlobStorage,
    test_user_id: int,
) -> None:
    """An oversized plain PDF degrades to no cover instead of loading into memory.

    Source reads are capped at `MAX_SOURCE_PDF_BYTES`; the storage layer raises
    ValueError past the cap and the caller treats it like any unreadable file.
    """
    file_id = 5042
    async with session_manager.session() as session:
        session.add(
            UserFileDO(
                id=file_id,
                user_id=test_user_id,
                directory_id=0,
                file_name="Huge.pdf",
                is_folder="N",
                storage_key="huge.pdf",
                md5="huge-md5",
            )
        )
        await session.commit()

    async def _oversized_get_bytes(bucket: str, key: str, **kwargs) -> bytes:
        # Mirror the real cap violation: exceed MAX_SOURCE_PDF_BYTES mid-read.
        if kwargs.get("max_bytes") is None or kwargs["max_bytes"] < 1024:
            raise AssertionError(
                f"cover source read must enforce a max_bytes cap, got {kwargs!r}"
            )
        raise ValueError(
            f"Blob exceeds maximum allowed size of {kwargs['max_bytes']} bytes."
        )

    with patch.object(blob_storage, "get_bytes", new=_oversized_get_bytes):
        pages = await conversion_service.convert_file_cover_to_png(
            "test@example.com", file_id, page_indices={0}
        )

    assert pages == []


async def _make_pair_rows(
    session_manager: DatabaseSessionManager,
    blob_storage: BlobStorage,
    test_user_id: int,
    *,
    pdf_id: int,
    pdf_name: str,
    pdf_md5: str,
) -> tuple[int, str]:
    """Upload a one-page PDF plus its sidecar and return (pdf_id, cover_key)."""
    pdf_key = f"{pdf_name}.blob"
    mark_key = f"{pdf_name}.mark.blob"
    pdf_buffer = io.BytesIO()
    canvas = Canvas(pdf_buffer, pagesize=(612, 792))
    canvas.drawString(72, 720, "Pair cover source")
    canvas.save()
    await blob_storage.put(USER_DATA_BUCKET, pdf_key, pdf_buffer.getvalue())
    mark_path = Path("tests/testdata/nelinory/A5X_TestNote.pdf.mark")
    await blob_storage.put(USER_DATA_BUCKET, mark_key, mark_path.read_bytes())
    async with session_manager.session() as session:
        session.add_all(
            [
                UserFileDO(
                    id=pdf_id,
                    user_id=test_user_id,
                    directory_id=0,
                    file_name=pdf_name,
                    is_folder="N",
                    storage_key=pdf_key,
                    md5=pdf_md5,
                ),
                UserFileDO(
                    id=pdf_id + 1,
                    user_id=test_user_id,
                    directory_id=0,
                    file_name=f"{pdf_name}.mark",
                    is_folder="N",
                    storage_key=mark_key,
                    md5="pair-mark-md5",
                ),
            ]
        )
        await session.commit()
    return pdf_id, get_pdf_cover_png_path(test_user_id, pdf_id, pdf_md5)


async def test_paired_pdf_cover_renders_directly_without_processor_dag(
    conversion_service: ConversionService,
    session_manager: DatabaseSessionManager,
    blob_storage: BlobStorage,
    test_user_id: int,
) -> None:
    """A paired-PDF cover composites page 0 without any processor DAG involvement."""
    user_email = "test@example.com"
    pdf_id, cover_key = await _make_pair_rows(
        session_manager,
        blob_storage,
        test_user_id,
        pdf_id=5101,
        pdf_name="PairCover.pdf",
        pdf_md5="pair-pdf-md5",
    )

    with patch.object(
        conversion_service.processor_service,
        "process_file",
        side_effect=AssertionError("cover render must not touch the DAG"),
    ):
        pages = await conversion_service.convert_file_cover_to_png(
            user_email, pdf_id, page_indices={0}
        )

    assert pages == [0]
    assert await blob_storage.exists(CACHE_BUCKET, cover_key) is True

    blob = await conversion_service.get_note_png_page(user_email, pdf_id, 0)
    assert blob is not None
    assert blob.storage_key == cover_key
    assert blob.file_name == "PairCover_page_0.png"


async def test_paired_pdf_cover_survives_failed_preview_tasks(
    conversion_service: ConversionService,
    session_manager: DatabaseSessionManager,
    blob_storage: BlobStorage,
    test_user_id: int,
) -> None:
    """FAILED preview rows left by earlier DAG attempts must not block a direct cover render."""
    user_email = "test@example.com"
    pdf_id, cover_key = await _make_pair_rows(
        session_manager,
        blob_storage,
        test_user_id,
        pdf_id=5102,
        pdf_name="ResilientCover.pdf",
        pdf_md5="resilient-pdf-md5",
    )
    async with session_manager.session() as session:
        session.add(
            SystemTaskDO(
                user_id=test_user_id,
                entity_type=TaskEntityType.FILE.value,
                entity_id=pdf_id,
                task_type=TaskType.PNG_CONVERSION,
                key="page_p0",
                status=ProcessingStatus.FAILED,
            )
        )
        await session.commit()

    pages = await conversion_service.convert_file_cover_to_png(
        user_email, pdf_id, page_indices={0}
    )
    assert pages == [0]
    assert await blob_storage.exists(CACHE_BUCKET, cover_key) is True


async def test_paired_pdf_cover_resync_invalidates_md5_keyed_cache(
    conversion_service: ConversionService,
    session_manager: DatabaseSessionManager,
    blob_storage: BlobStorage,
    test_user_id: int,
) -> None:
    """A sidecar content change sweeps the paired PDF's cover and merges."""
    pdf_id, cover_key = await _make_pair_rows(
        session_manager,
        blob_storage,
        test_user_id,
        pdf_id=5103,
        pdf_name="ResyncCover.pdf",
        pdf_md5="resync-pdf-md5",
    )
    marked_prefix = get_pdf_mark_conversion_prefix(test_user_id, pdf_id)
    merge_key = f"{marked_prefix}{'a' * 64}.pdf"
    await blob_storage.put(CACHE_BUCKET, cover_key, b"stale-cover")
    await blob_storage.put(CACHE_BUCKET, merge_key, b"stale-merge")

    # Simulate the sidecar being overwritten: the event carries the mark's id.
    await conversion_service._handle_vfs_content_updated(
        VfsContentUpdatedEvent(
            user_id=test_user_id,
            item_id=pdf_id + 1,
            parent_id=0,
            name="ResyncCover.pdf.mark",
            full_path="/ResyncCover.pdf.mark",
            old_md5="old-mark-md5",
            new_md5="new-mark-md5",
        )
    )

    assert await blob_storage.exists(CACHE_BUCKET, merge_key) is False


async def test_purging_sidecar_sweeps_paired_pdf_marked_exports(
    component_core: ServerCore,
    conversion_service: ConversionService,
    session_manager: DatabaseSessionManager,
    blob_storage: BlobStorage,
    test_user_id: int,
    test_users: list[str],
) -> None:
    """Purging a `.pdf.mark` sweeps the paired PDF's revision-addressed merges.

    Merged exports live under the *PDF's* file-id namespace; sweeping the
    sidecar's own id (as older code did) would leave every stale merge leaked.
    """
    user = test_users[0]
    pdf_name = "PurgeSidecar.pdf"
    content = b"sidecar purge source"
    md5 = hashlib.md5(content).hexdigest()
    await blob_storage.put(USER_DATA_BUCKET, "purge_sidecar_blob", content)

    pdf_entity = await component_core.file_service.finish_upload(
        user, pdf_name, "/", md5, "purge_sidecar_blob"
    )
    mark_content = Path("tests/testdata/nelinory/A5X_TestNote.pdf.mark").read_bytes()
    mark_md5 = hashlib.md5(mark_content).hexdigest()
    await blob_storage.put(USER_DATA_BUCKET, "purge_sidecar_mark_blob", mark_content)
    mark_entity = await component_core.file_service.finish_upload(
        user, f"{pdf_name}.mark", "/", mark_md5, "purge_sidecar_mark_blob"
    )

    marked_prefix = get_pdf_mark_conversion_prefix(test_user_id, pdf_entity.id)
    live_key = f"{marked_prefix}{'a' * 64}.pdf"
    stale_key = f"{marked_prefix}{'b' * 64}.pdf"
    for key in (live_key, stale_key):
        await blob_storage.put(CACHE_BUCKET, key, b"merged")

    # Recycle and purge the sidecar only.
    await component_core.file_service.delete_item(user, mark_entity.id)
    recycled = await component_core.file_service.list_recycle(user)
    mark_recycle = next(r for r in recycled if r.name == f"{pdf_name}.mark")
    await component_core.file_service.delete_from_recycle(user, [mark_recycle.id])
    await component_core.event_bus.wait_idle()

    assert await blob_storage.exists(CACHE_BUCKET, live_key) is False
    assert await blob_storage.exists(CACHE_BUCKET, stale_key) is False

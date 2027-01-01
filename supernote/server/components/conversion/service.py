"""On-demand `.note` to PNG and PDF conversion service with blob cache lookup.

`ConversionService` serves page PNG previews and multi-page vector PDF exports
of notes and summary handwriting `.mark` blobs for hardware devices, the Web UI,
the summary component, and signed OSS URLs. It checks `CACHE_BUCKET` via
`supernote.server.services.blob.BlobStorage` first and delegates missing page
PNGs to `supernote.server.components.processor.ProcessorService`
or renders PDFs in a worker thread via `supernote.notebook.converter.PdfConverter`.
"""

from __future__ import annotations

import asyncio
import logging
import re
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from aiohttp import web
from sqlalchemy import delete, select
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import OperationalError

from supernote.models.base import ProcessingStatus, TaskEntityType, TaskType
from supernote.models.summary import SummaryItem
from supernote.notebook import PdfConverter, PdfOutlineEntry, PngConverter
from supernote.notebook import load as load_notebook
from supernote.server.constants import CACHE_BUCKET, USER_DATA_BUCKET
from supernote.server.db.models.file import UserFileDO
from supernote.server.db.models.note_processing import (
    NotePageContentDO,
    NoteTitleDO,
    NoteTitleTranscriptDO,
    SystemTaskDO,
)
from supernote.server.db.session import DatabaseSessionManager
from supernote.server.events import (
    LocalEventBus,
    SummaryDeletedEvent,
    SummaryUpdatedEvent,
    VfsContentUpdatedEvent,
    VfsItemPurgedEvent,
)
from supernote.server.exceptions import FileError, FileNotFound
from supernote.server.services.blob import BlobStorage
from supernote.server.services.file import FileService
from supernote.server.services.user import UserService
from supernote.server.services.vfs import VirtualFileSystem
from supernote.server.utils.image import (
    DEFAULT_MAX_IMAGE_DIMENSION,
    MAX_ALLOWED_IMAGE_DIMENSION,
    MAX_SOURCE_IMAGE_BYTES,
    MIN_ALLOWED_IMAGE_DIMENSION,
    STANDALONE_IMAGE_PAGE_ID,
    is_image_filename,
    normalize_image_to_png,
)
from supernote.server.utils.paths import (
    get_conversion_pdf_path,
    get_conversion_pdf_prefix,
    get_page_png_path,
    get_pdf_cover_png_path,
    get_pdf_mark_conversion_path,
    get_pdf_mark_conversion_prefix,
    get_summary_conversion_prefix,
    get_summary_handwriting_prefix,
    get_summary_handwriting_prefix_of,
    is_valid_page_id,
)
from supernote.server.utils.pdf_mark import (
    PdfMarkFiles,
    is_pdf_filename,
    merge_pdf_marked_document,
    render_pdf_cover_sync,
    render_pdf_marked_page,
    render_pdf_page,
)

if TYPE_CHECKING:
    from supernote.server.components.processor import ProcessorService

logger = logging.getLogger(__name__)

MAX_SOURCE_PDF_BYTES: int = 100 * 1024 * 1024

__all__ = [
    "CONVERSION_SERVICE_KEY",
    "ConversionService",
    "ConvertedBlob",
    "PageImage",
]


@dataclass(frozen=True)
class ConvertedBlob:
    """Resolved CACHE_BUCKET blob reference and user-facing download filename."""

    storage_key: str
    file_name: str


@dataclass(frozen=True)
class PageImage:
    """Resolved and normalized PNG image for a notebook page or standalone image file."""

    file_name: str
    """Original VFS filename of the source file."""
    page_index: int
    """0-based page index (`0` for standalone image files)."""
    page_id: str
    """Stable page identifier (`'img'` for standalone image files)."""
    png_bytes: bytes
    """Normalized PNG image payload."""
    width: int
    """Normalized image width in pixels."""
    height: int
    """Normalized image height in pixels."""


_MERMAID_FENCE_OPEN_RE = re.compile(r"^```mermaid\b", re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r"^```")
_MERMAID_DIRECTIVE_RE = re.compile(
    r"^(?:flowchart|graph|sequenceDiagram|stateDiagram(?:-v2)?|classDiagram"
    r"|erDiagram|gantt|pie|mindmap|journey|gitGraph|timeline|xychart-beta"
    r"|end|classDef|class|style|linkStyle|direction)\b",
    re.IGNORECASE,
)
_MERMAID_SUBGRAPH_RE = re.compile(r"^subgraph\s+", re.IGNORECASE)
_MERMAID_SYNTAX_RE = re.compile(
    r"<-->|-\.->|==>|--+>|---|\[\"|\"\]|\(\"|\"\)|\{\"|\"\}|[\[\]|]"
)
_MD_TABLE_SEP_RE = re.compile(r"^\|?[\s:-]+(?:\|[\s:-]+)+\|?$")
_MD_HR_RE = re.compile(r"^[-*_]{3,}$")
_MD_LINE_PREFIX_RE = re.compile(r"^(?:#{1,6}\s+|>\s*|[-*+]\s+(?:\[[ xX]\]\s+)?)")
_MD_LINK_RE = re.compile(r"!?\[([^\]]+)\]\([^)]+\)")
_MD_INLINE_RE = re.compile(r"\*\*|__|~~|`")


def _clean_markdown_for_pdf_text(text: str) -> str:
    """Strip Markdown and Mermaid boilerplate while keeping searchable words and labels."""
    cleaned_lines: list[str] = []
    in_mermaid = False

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if _MERMAID_FENCE_OPEN_RE.match(line):
            in_mermaid = True
            continue
        if _CODE_FENCE_RE.match(line):
            in_mermaid = False
            continue
        if in_mermaid:
            if _MERMAID_DIRECTIVE_RE.match(line):
                continue
            line = _MERMAID_SUBGRAPH_RE.sub("", line)
            line = _MERMAID_SYNTAX_RE.sub(" ", line)
        else:
            if _MD_TABLE_SEP_RE.match(line) or _MD_HR_RE.match(line):
                continue
            line = _MD_LINE_PREFIX_RE.sub("", line)
            line = _MD_LINK_RE.sub(r"\1", line)
            line = _MD_INLINE_RE.sub("", line)
            line = line.replace("|", " ")

        normalized = " ".join(line.split())
        if normalized:
            cleaned_lines.append(normalized)

    return "\n".join(cleaned_lines)


def _convert_note_to_pdf_sync(
    blob_content: bytes,
    page_no_list: list[int],
    *,
    page_texts: Mapping[int, str] | None = None,
    toc_entries: Sequence[PdfOutlineEntry] | None = None,
) -> bytes:
    """Parse a note file and convert requested pages to PDF in a worker thread."""
    note = load_notebook(BytesIO(blob_content), policy="loose")
    converter = PdfConverter(note)
    return converter.convert(
        page_no_list if page_no_list else -1,
        page_texts=page_texts,
        toc_entries=toc_entries,
    )


def _convert_note_to_png_pages_sync(blob_content: bytes) -> list[bytes]:
    """Helper to parse a note file and render every page to PNG in a synchronous context."""
    note = load_notebook(BytesIO(blob_content), policy="loose")
    converter = PngConverter(note)
    pages = []
    for page_no in range(note.total_pages):
        buf = BytesIO()
        converter.convert(page_no).save(buf, format="PNG")
        pages.append(buf.getvalue())
    return pages


class ConversionService:
    """Manages on-demand note conversions (PNG and PDF) and CACHE_BUCKET resolution."""

    def __init__(
        self,
        session_manager: DatabaseSessionManager,
        blob_storage: BlobStorage,
        user_service: UserService,
        processor_service: ProcessorService,
        file_service: FileService,
        *,
        event_bus: LocalEventBus | None = None,
        notebook_preview: bool = True,
    ) -> None:
        self.session_manager = session_manager
        self.blob_storage = blob_storage
        self.user_service = user_service
        self.processor_service = processor_service
        self.file_service = file_service
        self.notebook_preview = notebook_preview
        if event_bus is not None:
            event_bus.subscribe(SummaryUpdatedEvent, self._handle_summary_updated)
            event_bus.subscribe(SummaryDeletedEvent, self._handle_summary_deleted)
            event_bus.subscribe(
                VfsContentUpdatedEvent, self._handle_vfs_content_updated
            )
            event_bus.subscribe(VfsItemPurgedEvent, self._handle_vfs_item_purged)

    async def _get_required_note_node(
        self, user: str, file_id: int
    ) -> tuple[int, UserFileDO]:
        """Resolve and validate a note VFS node owned by user, raising on missing metadata."""
        user_id = await self.user_service.get_user_id(user)
        async with self.session_manager.session() as session:
            vfs = VirtualFileSystem(session)
            node = await vfs.get_node_by_id(user_id, file_id)
            if not node or node.is_folder == "Y":
                raise FileNotFound(f"Note file {file_id} not found")
            if not node.md5:
                raise FileError(f"Note file {file_id} is missing MD5 hash")
            if node.storage_key is None:
                raise FileNotFound(f"Note file {file_id} has no content")
            return user_id, node

    async def _get_note_node_or_none(
        self, user: str, file_id: int
    ) -> tuple[int, UserFileDO] | None:
        """Resolve a note VFS node owned by user, returning None if user or file is not found."""
        try:
            user_id = await self.user_service.get_user_id(user)
        except ValueError:
            return None
        async with self.session_manager.session() as session:
            vfs = VirtualFileSystem(session)
            node = await vfs.get_node_by_id(user_id, file_id)
            if not node or node.is_folder == "Y":
                return None
            return user_id, node

    async def convert_note_to_png(
        self,
        user: str,
        file_id: int,
        page_indices: set[int] | None = None,
    ) -> list[int]:
        """Ensure requested (or all) pages of a note are converted to PNG in CACHE_BUCKET and return page numbers."""
        user_id, _ = await self._get_required_note_node(user, file_id)

        if not await self.processor_service.process_file(
            file_id,
            user_id=user_id,
            task_types={TaskType.PAGE_HASHING, TaskType.PNG_CONVERSION},
            page_indices=page_indices,
        ):
            raise FileError(f"Failed to convert note file {file_id} to PNG")

        async with self.session_manager.session() as session:
            stmt = (
                select(NotePageContentDO.page_index)
                .where(
                    NotePageContentDO.file_id == file_id,
                    NotePageContentDO.page_id != "",
                )
                .order_by(NotePageContentDO.page_index)
            )
            if page_indices is not None:
                stmt = stmt.where(NotePageContentDO.page_index.in_(page_indices))
            return list((await session.execute(stmt)).scalars().all())

    async def convert_file_cover_to_png(
        self,
        user: str,
        file_id: int,
        page_indices: set[int] | None = None,
    ) -> list[int]:
        """Ensure cover pages of a note or PDF are converted to PNG and return page numbers.

        Notes run only the lightweight preview stages (`PAGE_HASHING` +
        `PNG_CONVERSION`), so they never trigger OCR or summary processing.
        PDFs skip the DAG entirely — plain and paired alike: the cover is
        rendered directly into `CACHE_BUCKET` keyed by the file MD5 (page 0 of
        the annotated composite for paired PDFs), which avoids inserting
        synthetic metadata rows and rejects nothing based on the document's
        page count.
        """
        user_id = await self.user_service.get_user_id(user)

        async with self.session_manager.session() as session:
            row = (
                await session.execute(
                    select(
                        UserFileDO.file_name, UserFileDO.storage_key, UserFileDO.md5
                    ).where(
                        UserFileDO.id == file_id,
                        UserFileDO.user_id == user_id,
                        UserFileDO.is_active == "Y",
                        UserFileDO.is_folder == "N",
                    )
                )
            ).one_or_none()
        if row is None or row.storage_key is None:
            raise FileNotFound(f"Note file {file_id} not found")
        file_name, file_md5 = row.file_name, row.md5
        storage_key = row.storage_key

        if is_pdf_filename(file_name):
            pair = await self.file_service.get_pdf_mark_pair(
                file_id=file_id, user_id=user_id
            )
            return await self._convert_pdf_cover_to_png(
                user_id,
                file_id,
                storage_key,
                file_md5,
                pair=pair,
                page_indices=page_indices,
            )

        task_types = {TaskType.PAGE_HASHING, TaskType.PNG_CONVERSION}

        try:
            converted = await self.processor_service.process_file(
                file_id,
                user_id=user_id,
                task_types=task_types,
                page_indices=page_indices,
            )
        except Exception:
            # Cover previews are best-effort: an unrenderable file (encrypted,
            # oversized, corrupt) must degrade to `url: null` like the disabled-
            # preview paths instead of failing the request.
            logger.warning(
                "Cover conversion raised for file %s; returning no cover",
                file_id,
                exc_info=True,
            )
            converted = False
        if not converted:
            await self._discard_failed_preview_tasks(user_id, file_id, task_types)
            return []

        async with self.session_manager.session() as session:
            stmt = (
                select(NotePageContentDO.page_index)
                .where(
                    NotePageContentDO.file_id == file_id,
                    NotePageContentDO.page_id != "",
                )
                .order_by(NotePageContentDO.page_index)
            )
            if page_indices is not None:
                stmt = stmt.where(NotePageContentDO.page_index.in_(page_indices))
            return list((await session.execute(stmt)).scalars().all())

    async def _convert_pdf_cover_to_png(
        self,
        user_id: int,
        file_id: int,
        storage_key: str,
        file_md5: str | None,
        *,
        pair: PdfMarkFiles | None,
        page_indices: set[int] | None = None,
    ) -> list[int]:
        """Render a PDF cover directly into CACHE_BUCKET, bypassing the processor DAG.

        Works for plain and paired PDFs alike: a paired cover is page 0 of the
        annotated composite, a plain cover is page 0 of the document. No
        synthetic `NotePageMetadataDO` rows are inserted and there is no
        page-count limit, so a cover can be produced for any size of document.
        The render is keyed by the file MD5 so resyncs invalidate it, and
        corrupt or oversized PDFs degrade to no cover (the caller falls back to
        the generic PDF icon). Reads are capped at `MAX_SOURCE_PDF_BYTES` so an
        oversized document cannot exhaust memory before the render fails.
        """
        if not file_md5:
            return []
        wanted = {0} if page_indices is None else set(page_indices)
        if 0 not in wanted:
            return []
        cover_key = get_pdf_cover_png_path(user_id, file_id, file_md5)
        if await self.blob_storage.exists(CACHE_BUCKET, cover_key):
            return [0]
        try:
            pdf_bytes = await self.blob_storage.get_bytes(
                USER_DATA_BUCKET, storage_key, max_bytes=MAX_SOURCE_PDF_BYTES
            )
        except (FileNotFoundError, ValueError) as err:
            logger.debug("Skipping PDF cover render for file %s: %s", file_id, err)
            return []
        try:
            if pair is None:
                png_bytes = await asyncio.to_thread(render_pdf_cover_sync, pdf_bytes)
            else:
                # The annotated composite needs the sidecar on disk; write the
                # source bytes to a temp path so the file-based renderers can
                # consume them without touching USER_DATA_BUCKET semantics.
                with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
                    tmp.write(pdf_bytes)
                    tmp_pdf_path = Path(tmp.name)
                try:
                    png_bytes = await asyncio.to_thread(
                        render_pdf_marked_page,
                        tmp_pdf_path,
                        pair.mark_path,
                        0,
                    )
                finally:
                    tmp_pdf_path.unlink(missing_ok=True)
        except Exception as err:
            # Cover previews are best-effort: an unrenderable document
            # (encrypted, oversized, corrupt) degrades to no cover instead of
            # failing the request.
            logger.warning(
                "PDF cover render failed for file %s; returning no cover",
                file_id,
                exc_info=err,
            )
            return []
        if png_bytes is None:
            return []
        await self.blob_storage.put(CACHE_BUCKET, cover_key, png_bytes)
        return [0]

    async def _discard_failed_preview_tasks(
        self, user_id: int, file_id: int, task_types: set[TaskType]
    ) -> None:
        """Delete FAILED checkpoints left by a best-effort cover preview render.

        Without this, an unrenderable file (encrypted, oversized, corrupt) keeps
        non-COMPLETED `SystemTaskDO` rows that startup recovery and the stalled-
        task poller would re-enqueue into the full background DAG forever —
        including AI stages the operator may have disabled.
        """
        async with self.session_manager.session() as session:
            result = cast(
                CursorResult[Any],
                await session.execute(
                    delete(SystemTaskDO).where(
                        SystemTaskDO.user_id == user_id,
                        SystemTaskDO.entity_type == TaskEntityType.FILE.value,
                        SystemTaskDO.entity_id == file_id,
                        SystemTaskDO.task_type.in_(task_types),
                        SystemTaskDO.status == ProcessingStatus.FAILED,
                    )
                ),
            )
            deleted = result.rowcount
            await session.commit()
        if deleted:
            logger.info(
                "Discarded %d failed preview task row(s) for file %s",
                deleted,
                file_id,
            )

    async def get_note_png_page(
        self, user: str, file_id: int, page_no: int
    ) -> ConvertedBlob | None:
        """Resolve the CACHE_BUCKET blob and user-friendly filename for a converted note or PDF cover PNG."""
        resolved = await self._get_note_node_or_none(user, file_id)
        if not resolved:
            return None
        user_id, node = resolved

        if is_pdf_filename(node.file_name):
            # PDF covers live at an MD5-keyed path with no NotePageContentDO
            # row, so resolve them directly before the page-content lookup. A
            # paired PDF's cover renders through the same key regardless of
            # whether the background pipeline also produced page rows; any
            # recorded page renders fall through to the lookup below.
            if page_no == 0 and node.md5:
                cover_key = get_pdf_cover_png_path(user_id, file_id, node.md5)
                if await self.blob_storage.exists(CACHE_BUCKET, cover_key):
                    stem = Path(node.file_name).stem or f"pdf_{file_id}"
                    return ConvertedBlob(
                        storage_key=cover_key,
                        file_name=f"{stem}_page_0.png",
                    )

        async with self.session_manager.session() as session:
            stmt = select(NotePageContentDO.page_id).where(
                NotePageContentDO.file_id == file_id,
                NotePageContentDO.page_index == page_no,
            )
            page_id = (await session.execute(stmt)).scalar_one_or_none()

        if not page_id:
            return None
        png_key = get_page_png_path(file_id, page_id)
        if not await self.blob_storage.exists(CACHE_BUCKET, png_key):
            return None
        stem = Path(node.file_name).stem or f"note_{file_id}"
        return ConvertedBlob(
            storage_key=png_key,
            file_name=f"{stem}_page_{page_no}.png",
        )

    async def _load_pdf_enrichment(
        self, user_id: int, file_id: int
    ) -> tuple[dict[int, str], list[PdfOutlineEntry]]:
        """Load cleaned per-page OCR text and transcribed TOC headings for PDF export."""
        async with self.session_manager.session() as session:
            page_rows = (
                await session.execute(
                    select(
                        NotePageContentDO.page_index, NotePageContentDO.text_content
                    ).where(
                        NotePageContentDO.file_id == file_id,
                        NotePageContentDO.text_content.is_not(None),
                    )
                )
            ).all()
            try:
                title_rows = (
                    await session.execute(
                        select(
                            NoteTitleDO.page_index,
                            NoteTitleDO.level,
                            NoteTitleTranscriptDO.text_content,
                        )
                        .join(
                            NoteTitleTranscriptDO,
                            (NoteTitleDO.user_id == NoteTitleTranscriptDO.user_id)
                            & (NoteTitleDO.file_id == NoteTitleTranscriptDO.file_id)
                            & (
                                NoteTitleDO.bitmap_md5
                                == NoteTitleTranscriptDO.bitmap_md5
                            ),
                        )
                        .where(
                            NoteTitleDO.user_id == user_id,
                            NoteTitleDO.file_id == file_id,
                        )
                        .order_by(NoteTitleDO.title_index)
                    )
                ).all()
            except OperationalError as err:
                # Preserve export compatibility with pre-migration SQLite DBs
                # lacking `f_note_title` or `f_note_title_transcript`.
                if "no such table" in str(err).lower():
                    title_rows = []
                else:
                    raise

        page_texts: dict[int, str] = {}
        for page_index, raw_text in page_rows:
            if not raw_text:
                continue
            cleaned = _clean_markdown_for_pdf_text(raw_text)
            if cleaned:
                page_texts[page_index] = cleaned

        toc_entries = [
            PdfOutlineEntry(title=stripped, page_index=page_index, level=level)
            for page_index, level, text in title_rows
            if (stripped := text.strip())
        ]
        return page_texts, toc_entries

    async def convert_note_to_pdf(
        self, user: str, file_id: int, page_no_list: list[int]
    ) -> None:
        """Convert a note to PDF and store it in CACHE_BUCKET."""
        user_id, node = await self._get_required_note_node(user, file_id)
        assert node.storage_key is not None and node.md5 is not None

        blob_content = await self.blob_storage.get_bytes(
            USER_DATA_BUCKET, node.storage_key
        )
        page_texts, toc_entries = await self._load_pdf_enrichment(user_id, file_id)
        pdf_bytes = await asyncio.to_thread(
            _convert_note_to_pdf_sync,
            blob_content,
            page_no_list,
            page_texts=page_texts or None,
            toc_entries=toc_entries or None,
        )
        pdf_storage_key = get_conversion_pdf_path(
            user_id=user_id,
            file_id=file_id,
            file_md5=node.md5,
            page_no_list=page_no_list,
        )
        await self.blob_storage.put(CACHE_BUCKET, pdf_storage_key, pdf_bytes)

    async def convert_pdf_mark_to_pdf(self, user: str, file_id: int) -> None:
        """Merge a PDF with its `.pdf.mark` sidecar and cache the searchable export.

        Re-renders only when the current (pdf_md5, mark_md5) revision is not
        already cached, so repeat views of unchanged files skip the merge.
        """
        user_id = await self.user_service.get_user_id(user)
        pair = await self.file_service.get_pdf_mark_pair(
            file_id=file_id, user_id=user_id
        )
        if pair is None:
            raise FileNotFound(f"Paired PDF and mark file {file_id} not found")
        storage_key = get_pdf_mark_conversion_path(
            user_id,
            file_id,
            pair.pdf_md5,
            pair.mark_md5,
        )
        if await self.blob_storage.exists(CACHE_BUCKET, storage_key):
            return
        pdf_bytes = await asyncio.to_thread(
            merge_pdf_marked_document,
            pair.pdf_path,
            pair.mark_path,
        )
        await self.blob_storage.put(CACHE_BUCKET, storage_key, pdf_bytes)

    async def get_pdf_marked_pdf(self, user: str, file_id: int) -> ConvertedBlob | None:
        """Resolve the current marked-PDF export cache and its download filename."""
        try:
            user_id = await self.user_service.get_user_id(user)
        except ValueError:
            return None
        pair = await self.file_service.get_pdf_mark_pair(
            file_id=file_id, user_id=user_id
        )
        if pair is None:
            return None
        storage_key = get_pdf_mark_conversion_path(
            user_id,
            file_id,
            pair.pdf_md5,
            pair.mark_md5,
        )
        if not await self.blob_storage.exists(CACHE_BUCKET, storage_key):
            return None
        async with self.session_manager.session() as session:
            file_name = (
                await session.execute(
                    select(UserFileDO.file_name).where(
                        UserFileDO.id == file_id,
                        UserFileDO.user_id == user_id,
                    )
                )
            ).scalar_one_or_none()
        stem = Path(file_name).stem if file_name else f"document_{file_id}"
        return ConvertedBlob(
            storage_key=storage_key,
            file_name=f"{stem}-annotated.pdf",
        )

    async def get_note_pdf(
        self, user: str, file_id: int, page_no_list: list[int] | None = None
    ) -> ConvertedBlob | None:
        """Resolve the CACHE_BUCKET blob and user-friendly filename for a converted note PDF."""
        resolved = await self._get_note_node_or_none(user, file_id)
        if not resolved:
            return None
        user_id, node = resolved
        if not node.md5:
            return None

        pdf_storage_key = get_conversion_pdf_path(
            user_id=user_id,
            file_id=file_id,
            file_md5=node.md5,
            page_no_list=page_no_list,
        )
        if not await self.blob_storage.exists(CACHE_BUCKET, pdf_storage_key):
            return None
        stem = Path(node.file_name).stem or f"note_{file_id}"
        return ConvertedBlob(
            storage_key=pdf_storage_key,
            file_name=f"{stem}.pdf",
        )

    async def _get_summary_handwriting_prefix(
        self, user: str, summary: SummaryItem
    ) -> str:
        """Resolve the CACHE_BUCKET key prefix for a summary's current handwriting version."""
        if summary.id is None or not summary.handwrite_inner_name:
            raise FileNotFound("Handwriting data not found")
        if not summary.handwrite_md5:
            raise FileError(f"Summary {summary.id} is missing handwriting MD5 hash")
        user_id = await self.user_service.get_user_id(user)
        try:
            return get_summary_handwriting_prefix(
                user_id, summary.id, summary.handwrite_md5
            )
        except ValueError as err:
            raise FileError(str(err)) from err

    async def _read_summary_handwriting(self, summary: SummaryItem) -> bytes:
        """Read a summary's raw handwriting `.mark` blob from USER_DATA_BUCKET."""
        assert summary.handwrite_inner_name is not None
        try:
            return await self.blob_storage.get_bytes(
                USER_DATA_BUCKET, summary.handwrite_inner_name
            )
        except FileNotFoundError as err:
            raise FileNotFound("Handwriting data not found") from err

    async def convert_summary_to_pdf(self, user: str, summary: SummaryItem) -> None:
        """Render a summary's handwriting to PDF and store it in CACHE_BUCKET."""
        prefix = await self._get_summary_handwriting_prefix(user, summary)
        storage_key = f"{prefix}.pdf"
        if await self.blob_storage.exists(CACHE_BUCKET, storage_key):
            return
        blob_content = await self._read_summary_handwriting(summary)
        pdf_bytes = await asyncio.to_thread(_convert_note_to_pdf_sync, blob_content, [])
        await self.blob_storage.put(CACHE_BUCKET, storage_key, pdf_bytes)

    async def get_summary_pdf(
        self, user: str, summary: SummaryItem
    ) -> ConvertedBlob | None:
        """Resolve the CACHE_BUCKET blob for a summary's current handwriting PDF."""
        prefix = await self._get_summary_handwriting_prefix(user, summary)
        storage_key = f"{prefix}.pdf"
        if not await self.blob_storage.exists(CACHE_BUCKET, storage_key):
            return None
        return ConvertedBlob(
            storage_key=storage_key, file_name=f"summary_{summary.id}.pdf"
        )

    async def convert_summary_to_png(
        self, user: str, summary: SummaryItem
    ) -> list[int]:
        """Render every page of a summary's handwriting to PNG in CACHE_BUCKET and return page numbers."""
        prefix = await self._get_summary_handwriting_prefix(user, summary)
        page_prefix = f"{prefix}_page_"
        cached_keys = await self.blob_storage.list_blobs(CACHE_BUCKET, page_prefix)
        if cached_keys:
            return sorted(
                int(key.removeprefix(page_prefix).removesuffix(".png"))
                for key in cached_keys
            )
        blob_content = await self._read_summary_handwriting(summary)
        pages = await asyncio.to_thread(_convert_note_to_png_pages_sync, blob_content)
        for page_no, png_bytes in enumerate(pages):
            await self.blob_storage.put(
                CACHE_BUCKET, f"{prefix}_page_{page_no}.png", png_bytes
            )
        return list(range(len(pages)))

    async def get_summary_png_page(
        self, user: str, summary: SummaryItem, page_no: int
    ) -> ConvertedBlob | None:
        """Resolve the CACHE_BUCKET blob for one page PNG of a summary's current handwriting."""
        prefix = await self._get_summary_handwriting_prefix(user, summary)
        storage_key = f"{prefix}_page_{page_no}.png"
        if not await self.blob_storage.exists(CACHE_BUCKET, storage_key):
            return None
        return ConvertedBlob(
            storage_key=storage_key,
            file_name=f"summary_{summary.id}_page_{page_no}.png",
        )

    async def _cleanup_summary_renders(
        self,
        user_id: int,
        summary_id: int,
        *,
        keep_handwrite_md5: str | None = None,
    ) -> None:
        """Delete stale cached summary handwriting renders in CACHE_BUCKET.

        When `keep_handwrite_md5` is provided and valid, renders belonging to
        that handwriting version are preserved and all other cached renders
        under the summary's prefix are removed. Otherwise, all cached renders
        for the summary are deleted.
        """
        keep_prefix = (
            get_summary_handwriting_prefix(user_id, summary_id, keep_handwrite_md5)
            if keep_handwrite_md5 and is_valid_page_id(keep_handwrite_md5)
            else None
        )

        prefix = get_summary_conversion_prefix(user_id, summary_id)
        for key in await self.blob_storage.list_blobs(CACHE_BUCKET, prefix):
            if (
                keep_prefix is not None
                and get_summary_handwriting_prefix_of(key) == keep_prefix
            ):
                continue
            try:
                await self.blob_storage.delete(CACHE_BUCKET, key)
            except (FileNotFoundError, OSError) as err:
                logger.warning(
                    "Failed to delete stale summary render blob %s: %s", key, err
                )

    async def _handle_summary_updated(self, event: SummaryUpdatedEvent) -> None:
        """Remove stale cached handwriting renders when a summary is updated."""
        if event.summary.id is None:
            return
        keep_md5 = (
            event.summary.handwrite_md5
            if event.summary.handwrite_inner_name and event.summary.handwrite_md5
            else None
        )
        await self._cleanup_summary_renders(
            event.user_id,
            event.summary.id,
            keep_handwrite_md5=keep_md5,
        )

    async def _handle_summary_deleted(self, event: SummaryDeletedEvent) -> None:
        """Remove all cached handwriting renders when a summary is deleted."""
        await self._cleanup_summary_renders(event.user_id, event.summary_id)

    async def _delete_conversion_pdf_blobs(
        self, user_id: int, file_id: int, file_md5: str
    ) -> None:
        """Delete cached on-demand PDF conversion blobs for a specific file MD5."""
        prefix = get_conversion_pdf_prefix(
            user_id=user_id, file_id=file_id, file_md5=file_md5
        )
        for pdf_key in await self.blob_storage.list_blobs(CACHE_BUCKET, prefix):
            try:
                await self.blob_storage.delete(CACHE_BUCKET, pdf_key)
            except (FileNotFoundError, OSError) as err:
                logger.warning(
                    "Failed to delete stale conversion blob %s: %s", pdf_key, err
                )

    async def _delete_pdf_mark_conversion_blobs(
        self, user_id: int, file_id: int
    ) -> None:
        """Delete every cached merged PDF+mark export for a file (all revisions)."""
        prefix = get_pdf_mark_conversion_prefix(user_id, file_id)
        for pdf_key in await self.blob_storage.list_blobs(CACHE_BUCKET, prefix):
            try:
                await self.blob_storage.delete(CACHE_BUCKET, pdf_key)
            except (FileNotFoundError, OSError) as err:
                logger.warning(
                    "Failed to delete stale marked-PDF blob %s: %s", pdf_key, err
                )

    async def _delete_pdf_cover_blob(
        self, user_id: int, file_id: int, file_md5: str
    ) -> None:
        """Delete the cached first-page cover PNG for a specific PDF revision."""
        try:
            cover_key = get_pdf_cover_png_path(user_id, file_id, file_md5)
        except ValueError:
            return
        try:
            await self.blob_storage.delete(CACHE_BUCKET, cover_key)
        except (FileNotFoundError, OSError) as err:
            logger.warning(
                "Failed to delete stale PDF cover blob %s: %s", cover_key, err
            )

    async def _handle_vfs_content_updated(self, event: VfsContentUpdatedEvent) -> None:
        """Remove stale cached PDF exports when a file's content MD5 changes."""
        if not (event.old_md5 and event.old_md5 != event.new_md5):
            return
        await self._delete_conversion_pdf_blobs(
            user_id=event.user_id,
            file_id=event.item_id,
            file_md5=event.old_md5,
        )
        await self._delete_pdf_cover_blob(event.user_id, event.item_id, event.old_md5)
        # Merged PDF+mark exports are revision-addressed by both source MD5s and
        # live under the *PDF's* file-id namespace; a content change on the
        # sidecar half must therefore sweep the paired PDF's key space too.
        if event.name.lower().endswith(".pdf.mark"):
            pdf_id = await self.file_service.get_paired_pdf_id_for_mark(
                mark_file_id=event.item_id, user_id=event.user_id
            )
            if pdf_id is not None:
                await self._delete_pdf_mark_conversion_blobs(event.user_id, pdf_id)
        else:
            await self._delete_pdf_mark_conversion_blobs(event.user_id, event.item_id)

    async def _handle_vfs_item_purged(self, event: VfsItemPurgedEvent) -> None:
        """Remove cached PDF exports when a file is permanently purged."""
        if event.is_folder:
            return
        if event.md5:
            await self._delete_conversion_pdf_blobs(
                user_id=event.user_id,
                file_id=event.item_id,
                file_md5=event.md5,
            )
            await self._delete_pdf_cover_blob(event.user_id, event.item_id, event.md5)
        # Purging either half of a pair leaves its merged-export revisions
        # orphaned. Merged exports live under the *PDF's* file-id namespace, so
        # when the purged node is a sidecar (whose row may already be gone),
        # resolve the paired PDF by name instead of sweeping the sidecar's own
        # (unused) key space.
        if event.name.lower().endswith(".pdf.mark"):
            pdf_id = await self.file_service.find_paired_pdf_id_by_name(
                user_id=event.user_id,
                mark_name=event.name,
                directory_id=event.parent_id,
            )
            if pdf_id is not None:
                await self._delete_pdf_mark_conversion_blobs(event.user_id, pdf_id)
        else:
            await self._delete_pdf_mark_conversion_blobs(event.user_id, event.item_id)

    async def _get_page_id(self, file_id: int, page_index: int) -> str | None:
        """Look up the `NotePageContentDO.page_id` for `(file_id, page_index)`."""
        async with self.session_manager.session() as session:
            stmt = select(NotePageContentDO.page_id).where(
                NotePageContentDO.file_id == file_id,
                NotePageContentDO.page_index == page_index,
            )
            page_id = (await session.execute(stmt)).scalar_one_or_none()
        return page_id or None

    async def _load_note_page_png(
        self,
        *,
        user_id: int,
        file_id: int,
        page_index: int,
    ) -> tuple[str, bytes] | None:
        """Resolve a `.note` page PNG from `CACHE_BUCKET`, rendering on demand on cache miss."""
        page_id = await self._get_page_id(file_id, page_index)
        if page_id is not None:
            png_key = get_page_png_path(file_id, page_id)
            try:
                return page_id, await self.blob_storage.get_bytes(
                    CACHE_BUCKET,
                    png_key,
                    max_bytes=MAX_SOURCE_IMAGE_BYTES,
                )
            except FileNotFoundError:
                pass

        rendered = await self.processor_service.process_file(
            file_id,
            user_id=user_id,
            task_types={TaskType.PAGE_HASHING, TaskType.PNG_CONVERSION},
            page_indices={page_index},
        )
        if not rendered:
            return None

        page_id = await self._get_page_id(file_id, page_index)
        if page_id is None:
            return None

        png_key = get_page_png_path(file_id, page_id)
        try:
            return page_id, await self.blob_storage.get_bytes(
                CACHE_BUCKET,
                png_key,
                max_bytes=MAX_SOURCE_IMAGE_BYTES,
            )
        except FileNotFoundError:
            return None

    async def _load_pdf_page_png(
        self,
        *,
        user_id: int,
        file_id: int,
        page_index: int,
    ) -> tuple[str, bytes] | None:
        """Resolve or generate a composite PNG for a PDF page."""
        page_id = await self._get_page_id(file_id, page_index)
        if page_id is not None:
            png_key = get_page_png_path(file_id, page_id)
            try:
                return page_id, await self.blob_storage.get_bytes(
                    CACHE_BUCKET,
                    png_key,
                    max_bytes=MAX_SOURCE_IMAGE_BYTES,
                )
            except FileNotFoundError:
                pass

        # The processor DAG has no PDF support on this branch, so the direct
        # render path below is authoritative for every PDF page; there is no
        # fallback pipeline to trigger.
        return await self._render_pdf_page_direct(
            user_id=user_id, file_id=file_id, page_index=page_index
        )

    async def _render_pdf_page_direct(
        self,
        *,
        user_id: int,
        file_id: int,
        page_index: int,
    ) -> tuple[str, bytes] | None:
        """Render one PDF page straight from disk without the processor DAG.

        Used as a fallback when no synthetic page identities exist yet (plain
        PDFs before the paired-PDF pipeline slice lands): page 0 reuses the
        cached cover render, other pages composite on demand.
        """
        async with self.session_manager.session() as session:
            row = (
                await session.execute(
                    select(UserFileDO.md5, UserFileDO.storage_key).where(
                        UserFileDO.id == file_id,
                        UserFileDO.user_id == user_id,
                        UserFileDO.is_active == "Y",
                        UserFileDO.is_folder == "N",
                    )
                )
            ).one_or_none()

        pair = await self.file_service.get_pdf_mark_pair(
            file_id=file_id, user_id=user_id
        )

        if pair is not None:
            png_bytes = await asyncio.to_thread(
                render_pdf_marked_page,
                str(pair.pdf_path),
                str(pair.mark_path),
                page_index,
            )
            return f"pdf{page_index + 1}", png_bytes

        file_md5, storage_key = (row.md5, row.storage_key) if row else (None, None)

        if page_index == 0 and file_md5:
            cover_key = get_pdf_cover_png_path(user_id, file_id, file_md5)
            if await self.blob_storage.exists(CACHE_BUCKET, cover_key):
                return (
                    f"pdf{page_index + 1}",
                    await self.blob_storage.get_bytes(
                        CACHE_BUCKET,
                        cover_key,
                        max_bytes=MAX_SOURCE_IMAGE_BYTES,
                    ),
                )

        if not storage_key:
            return None
        pdf_path = self.blob_storage.get_blob_path(USER_DATA_BUCKET, storage_key)
        png_bytes = await asyncio.to_thread(render_pdf_page, pdf_path, page_index)
        return f"pdf{page_index + 1}", png_bytes

    async def _load_standalone_image_bytes(
        self,
        *,
        file_id: int,
        storage_key: str,
    ) -> tuple[str, bytes] | None:
        """Load cached PNG or raw standalone image bytes from blob storage."""
        cached_key = get_page_png_path(file_id, STANDALONE_IMAGE_PAGE_ID)
        try:
            return (
                STANDALONE_IMAGE_PAGE_ID,
                await self.blob_storage.get_bytes(
                    CACHE_BUCKET,
                    cached_key,
                    max_bytes=MAX_SOURCE_IMAGE_BYTES,
                ),
            )
        except FileNotFoundError:
            pass

        try:
            return (
                STANDALONE_IMAGE_PAGE_ID,
                await self.blob_storage.get_bytes(
                    USER_DATA_BUCKET,
                    storage_key,
                    max_bytes=MAX_SOURCE_IMAGE_BYTES,
                ),
            )
        except FileNotFoundError:
            return None

    async def get_page_image(
        self,
        *,
        user_id: int,
        file_id: int,
        page_index: int = 0,
        max_dimension: int = DEFAULT_MAX_IMAGE_DIMENSION,
    ) -> PageImage | None:
        """Return a normalized PNG `PageImage` for a `.note`/PDF page or standalone image.

        Returns `None` when the file or page is not accessible or does not exist.

        Raises:
            ValueError: If `page_index`, `max_dimension`, file type, or image size is invalid.
            FileError: If stored image bytes cannot be decoded.
        """
        if page_index < 0:
            raise ValueError(f"Invalid page_index '{page_index}': must be >= 0.")

        if (
            max_dimension < MIN_ALLOWED_IMAGE_DIMENSION
            or max_dimension > MAX_ALLOWED_IMAGE_DIMENSION
        ):
            raise ValueError(
                f"Invalid max_dimension '{max_dimension}': must be between "
                f"{MIN_ALLOWED_IMAGE_DIMENSION} and {MAX_ALLOWED_IMAGE_DIMENSION}."
            )

        async with self.session_manager.session() as session:
            stmt = select(UserFileDO).where(
                UserFileDO.id == file_id,
                UserFileDO.user_id == user_id,
                UserFileDO.is_active == "Y",
                UserFileDO.is_folder == "N",
            )
            file_do = (await session.execute(stmt)).scalar_one_or_none()

        if file_do is None or file_do.storage_key is None:
            return None

        is_note = file_do.file_name.lower().endswith(".note")
        is_pdf = is_pdf_filename(file_do.file_name)
        is_image = is_image_filename(file_do.file_name)
        if not is_note and not is_image and not is_pdf:
            raise ValueError(
                f"Unsupported file type for get_page_image: '{file_do.file_name}'."
            )

        if is_image and page_index != 0:
            return None

        loaded: tuple[str, bytes] | None
        if is_pdf:
            loaded = await self._load_pdf_page_png(
                user_id=user_id,
                file_id=file_id,
                page_index=page_index,
            )
        elif is_note:
            loaded = await self._load_note_page_png(
                user_id=user_id,
                file_id=file_id,
                page_index=page_index,
            )
        else:
            loaded = await self._load_standalone_image_bytes(
                file_id=file_id,
                storage_key=file_do.storage_key,
            )

        if loaded is None:
            return None

        page_id, raw_bytes = loaded
        try:
            png_bytes, width, height = await asyncio.to_thread(
                normalize_image_to_png,
                raw_bytes,
                max_dimension=max_dimension,
            )
        except ValueError as err:
            raise FileError(str(err)) from err

        return PageImage(
            file_name=file_do.file_name,
            page_index=page_index,
            page_id=page_id,
            png_bytes=png_bytes,
            width=width,
            height=height,
        )


CONVERSION_SERVICE_KEY: web.AppKey[ConversionService] = web.AppKey("conversion_service")

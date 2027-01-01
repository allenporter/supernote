"""ORM models (`NoteMetadataDO`, `NotePageMetadataDO`, `NoteTitleDO`, `NoteTitleTranscriptDO`, `NotePageContentDO`, and `SystemTaskDO`) for the `.note` processing pipeline.

- `NoteMetadataDO` (`f_note_metadata`, 1 row/notebook, owned by `note_metadata`):
  Raw `.note` header/footer JSON, `native_file_id`, and `total_pages` parsed by `NoteMetadataModule`.
- `NotePageMetadataDO` (`f_note_page_metadata`, 1 row/page, owned by `note_metadata`):
  Per-page template style, ink/drawable flags, and raw page/keyword/title/link wire JSON.
- `NoteTitleDO` (`f_note_title`, 1 row/title, owned by `note_metadata`):
  Relational projection of notebook titles in reading order `(page_index, rect_top, rect_left)`
  with `rect_*`, `style`, and computed `bitmap_md5` (used for SQL joins, title crop auth, and integrity checks).
- `NoteTitleTranscriptDO` (`f_note_title_transcript`, 1 row/unique title bitmap, owned by `transcript`):
  Single-line OCR text for a `<TITLEBITMAP>`, keyed by `(user_id, file_id, bitmap_md5)` so
  transcriptions follow identical handwriting across page reorders without coupling `note_metadata` to AI.
- `NotePageContentDO` (`f_note_page_content`, 1 row/stable page, shared by `processor`, `transcript`, `search`):
  Per-page layer MD5 hashes (`content_hash`), OCR transcripts (`text_content`), and vector embeddings.
- `SystemTaskDO` (`f_system_task`, 1 row/stage checkpoint, owned by `processor`):
  Per-file and per-page execution checkpoints (`ProcessingStatus`), retries, and task versions.

See `docs/architecture/note_processing_design.md` and `docs/architecture/adr/0004-note-processing-component-ownership.md`.
"""

import json
import time

from sqlalchemy import (
    BigInteger,
    Boolean,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    false,
)
from sqlalchemy.orm import Mapped, mapped_column

from supernote.models.base import ProcessingStatus, TaskEntityType
from supernote.notebook.exceptions import ParserException
from supernote.notebook.schema import KeywordMetadata
from supernote.server.db.base import Base
from supernote.server.utils.unique_id import next_id


class NoteMetadataDO(Base):
    """Notebook-level structural metadata parsed from `.note` files (`f_note_metadata`).

    Keyed by `(user_id, file_id)` and populated by `NoteMetadataModule` on every
    metadata pass. `header_json` and `footer_json` store native
    `supernote.notebook.schema` `.to_wire_dict()` JSON so unrecognized firmware
    tags round-trip without coupling persistence to HTTP DTO schemas.
    """

    __tablename__ = "f_note_metadata"

    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, nullable=False)
    """Owner user ID."""

    file_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, index=True, nullable=False
    )
    """The numeric ID of the source file."""

    native_file_id: Mapped[str | None] = mapped_column(String, nullable=True)
    """Stable device-generated notebook identifier (<FILE_ID>)."""

    file_type: Mapped[str | None] = mapped_column(String, nullable=True)
    """4-byte container prefix ('note' or 'mark')."""

    signature: Mapped[str | None] = mapped_column(String, nullable=True)
    """Format version signature (e.g. 'SN_FILE_VER_20230015')."""

    total_pages: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    """Total number of pages in the notebook."""

    header_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    """Lossless JSON serialization of HeaderMetadata wire dictionary."""

    footer_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    """Lossless JSON serialization of FooterMetadata wire dictionary."""

    create_time: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time() * 1000)
    )
    """System creation timestamp."""

    update_time: Mapped[int] = mapped_column(
        BigInteger,
        default=lambda: int(time.time() * 1000),
        onupdate=lambda: int(time.time() * 1000),
    )
    """System update timestamp."""

    __table_args__ = (
        Index(
            "ix_f_note_metadata_user_native_file_id",
            "user_id",
            "native_file_id",
        ),
    )


class NotePageMetadataDO(Base):
    """Per-page structural metadata, ink/drawable flags, and wire annotations (`f_note_page_metadata`).

    Unlike `NotePageContentDO` (which is keyed by `(file_id, page_id)` so expensive
    OCR text and vector embeddings follow pages across reorders), `NotePageMetadataDO`
    is keyed by `(user_id, file_id, page_index)` across `0..total_pages - 1`. This
    guarantees deterministic ordered metadata for every page in the notebook,
    including legacy firmware notes that lack `<PAGEID>` (`page_id == ""`).
    `content_hash` caches the MD5 digest of `PageMetadata.to_wire_dict()` so unchanged
    pages skip bitmap ink decoding and redundant row updates on subsequent syncs.
    """

    __tablename__ = "f_note_page_metadata"

    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, nullable=False)
    """Owner user ID."""

    file_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, index=True, nullable=False
    )
    """The numeric ID of the source file."""

    page_index: Mapped[int] = mapped_column(Integer, primary_key=True, nullable=False)
    """The 0-based index of the page in the notebook."""

    page_id: Mapped[str] = mapped_column(String, default="", nullable=False)
    """Stable unique page identifier (<PAGEID>), or empty string on legacy firmware."""

    content_hash: Mapped[str] = mapped_column(String, default="", nullable=False)
    """MD5 digest of the page's wire metadata block used to skip redundant bitmap ink scans."""

    page_style: Mapped[str | None] = mapped_column(String, nullable=True)
    """Raw Supernote PAGESTYLE template identifier (e.g. 'style_5mm_dots')."""

    has_ink: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    """Whether any visible foreground layer on the page contains non-transparent ink."""

    has_drawables: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    """Whether the page contains visible foreground ink, text boxes, or vector graphics."""

    page_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    """Lossless JSON serialization of PageMetadata wire dictionary."""

    keywords_json: Mapped[str] = mapped_column(Text, default="[]", nullable=False)
    """JSON list of KeywordMetadata wire dictionaries anchored to this page."""

    titles_json: Mapped[str] = mapped_column(Text, default="[]", nullable=False)
    """JSON list of TitleMetadata wire dictionaries anchored to this page."""

    links_json: Mapped[str] = mapped_column(Text, default="[]", nullable=False)
    """JSON list of LinkMetadata wire dictionaries anchored to this page."""

    create_time: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time() * 1000)
    )
    """System creation timestamp."""

    update_time: Mapped[int] = mapped_column(
        BigInteger,
        default=lambda: int(time.time() * 1000),
        onupdate=lambda: int(time.time() * 1000),
    )
    """System update timestamp."""

    __table_args__ = (
        Index(
            "ix_f_note_page_metadata_user_file_page_id",
            "user_id",
            "file_id",
            "page_id",
        ),
    )

    @property
    def keyword_texts(self) -> list[str]:
        """Return non-empty keyword strings decoded from `keywords_json`."""
        if not self.keywords_json:
            return []
        try:
            raw = json.loads(self.keywords_json)
        except json.JSONDecodeError:
            return []
        if not isinstance(raw, list):
            return []
        texts: list[str] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            try:
                kw = KeywordMetadata.from_params(item).keyword
            except ParserException:
                continue
            if kw and kw.strip():
                texts.append(kw.strip())
        return texts


class NoteTitleDO(Base):
    """Native notebook title (Supernote "Heading") with its transcribed text (`f_note_title`).

    `PageHashingModule` rebuilds these rows on every hash pass in reading order
    (`page_index`, then top-to-bottom, left-to-right). `bitmap_md5` identifies a
    title's handwriting independent of its slot, so `text_content` carries over
    when pages are edited, moved, or inserted and only new or redrawn titles need
    transcription. Legacy firmware stores full-page title bitmaps, so there
    repositioning a title on its page also counts as redrawn.
    """

    __tablename__ = "f_note_title"

    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, nullable=False)
    """Owner user ID."""

    file_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, index=True, nullable=False
    )
    """The numeric ID of the source file."""

    title_index: Mapped[int] = mapped_column(Integer, primary_key=True, nullable=False)
    """0-based position of this title in notebook reading order."""

    page_index: Mapped[int] = mapped_column(Integer, nullable=False)
    """0-based index of the page the title is on."""

    rect_left: Mapped[int | None] = mapped_column(Integer, nullable=True)
    """Left edge of the title's `<TITLERECT>` in page pixels (`None` if absent)."""

    rect_top: Mapped[int | None] = mapped_column(Integer, nullable=True)
    """Top edge of the title's `<TITLERECT>` in page pixels (`None` if absent)."""

    rect_width: Mapped[int | None] = mapped_column(Integer, nullable=True)
    """Width of the title's `<TITLERECT>` in pixels (`None` if absent)."""

    rect_height: Mapped[int | None] = mapped_column(Integer, nullable=True)
    """Height of the title's `<TITLERECT>` in pixels (`None` if absent)."""

    level: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    """Normalized 1..4 level from `TitleMetadata.heading_level`."""

    style: Mapped[str | None] = mapped_column(String, nullable=True)
    """Raw `<TITLESTYLE>` code; firmware uses it for the background the user picked."""

    bitmap_md5: Mapped[str | None] = mapped_column(String, nullable=True)
    """MD5 of the raw `<TITLEBITMAP>` bytes, or `None` when the title has no bitmap."""

    create_time: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time() * 1000)
    )
    """System creation timestamp."""

    update_time: Mapped[int] = mapped_column(
        BigInteger,
        default=lambda: int(time.time() * 1000),
        onupdate=lambda: int(time.time() * 1000),
    )
    """System update timestamp."""

    @property
    def rect(self) -> list[int] | None:
        """Bounding box `[left, top, width, height]`, or `None` when `<TITLERECT>` was absent."""
        if (
            self.rect_left is None
            or self.rect_top is None
            or self.rect_width is None
            or self.rect_height is None
        ):
            return None
        return [self.rect_left, self.rect_top, self.rect_width, self.rect_height]


class NoteTitleTranscriptDO(Base):
    """Transcribed text for a notebook title bitmap (`f_note_title_transcript`).

    Keyed by `(user_id, file_id, bitmap_md5)` so transcriptions follow identical
    handwriting across page reorders and edits without coupling `note_metadata`
    to OCR.
    """

    __tablename__ = "f_note_title_transcript"

    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, nullable=False)
    """Owner user ID."""

    file_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, index=True, nullable=False
    )
    """The numeric ID of the source file."""

    bitmap_md5: Mapped[str] = mapped_column(String, primary_key=True, nullable=False)
    """MD5 of the raw `<TITLEBITMAP>` bytes."""

    text_content: Mapped[str] = mapped_column(Text, nullable=False)
    """Transcribed single-line heading text (empty string if illegible/blank)."""

    create_time: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time() * 1000)
    )
    """System creation timestamp."""

    update_time: Mapped[int] = mapped_column(
        BigInteger,
        default=lambda: int(time.time() * 1000),
        onupdate=lambda: int(time.time() * 1000),
    )
    """System update timestamp."""


class NotePageContentDO(Base):
    """Cache for page-level content (OCR text and embeddings)."""

    __tablename__ = "f_note_page_content"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, default=next_id)
    """Internal database ID."""

    file_id: Mapped[int] = mapped_column(BigInteger, index=True, nullable=False)
    """The numeric ID of the source file."""

    page_index: Mapped[int] = mapped_column(BigInteger, nullable=False)
    """The 0-based index of the page in the note."""

    page_id: Mapped[str] = mapped_column(String, nullable=False, default="")
    """The stable unique identifier for the page (from .note file)."""

    content_hash: Mapped[str | None] = mapped_column(String, nullable=True)
    """MD5 hash of the page content (e.g. layers) to detect changes."""

    text_content: Mapped[str | None] = mapped_column(Text, nullable=True)
    """The effective text for this page (human-edited text when `is_user_edited` is True, otherwise OCR text)."""

    ocr_text: Mapped[str | None] = mapped_column(
        Text, nullable=True, deferred=True, deferred_group="edit_tracking"
    )
    """Machine-generated OCR snapshot stored when `is_user_edited` is True so re-OCR never overwrites human edits."""

    is_user_edited: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default=false(),
        nullable=False,
        deferred=True,
        deferred_group="edit_tracking",
    )
    """True when `text_content` holds a human-curated transcript edit rather than machine OCR."""

    text_revision: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default="0",
        nullable=False,
        deferred=True,
        deferred_group="edit_tracking",
    )
    """Monotonic revision counter bumped on unedited OCR changes and human transcript edits/reverts."""

    ocr_newer: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default=false(),
        nullable=False,
        deferred=True,
        deferred_group="edit_tracking",
    )
    """True when underlying page ink changed after a manual edit and newer OCR is pending or available."""

    previous_text: Mapped[str | None] = mapped_column(
        Text, nullable=True, deferred=True
    )
    """Prior extracted OCR text retained across hash invalidation until re-OCR completes.

    Deferred so transcript/search reads never fetch it unnecessarily and queries against
    pre-migration SQLite databases do not select the column before Alembic upgrades run.
    """

    embedding: Mapped[str | None] = mapped_column(Text, nullable=True)
    """JSON string representation of the vector embedding."""

    embedding_model: Mapped[str | None] = mapped_column(String, nullable=True)
    """Identifier of the model that produced the embedding."""

    create_time: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time() * 1000)
    )
    """System creation timestamp."""

    update_time: Mapped[int] = mapped_column(
        BigInteger,
        default=lambda: int(time.time() * 1000),
        onupdate=lambda: int(time.time() * 1000),
    )
    """System update timestamp."""

    __table_args__ = (
        UniqueConstraint("file_id", "page_id", name="uq_note_page_content"),
    )

    @property
    def is_blank(self) -> bool:
        """Return True when the page has no non-whitespace effective text."""
        return not self.text_content or not self.text_content.strip()

    @property
    def effective_ocr_text(self) -> str | None:
        """Return machine-generated OCR text, falling back to `text_content` when unedited."""
        return self.ocr_text if self.is_user_edited else self.text_content


class SystemTaskDO(Base):
    """Generic system task tracking."""

    __tablename__ = "f_system_task"

    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, nullable=False)
    """Owner user ID."""

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, default=next_id)
    """Internal database ID."""

    entity_type: Mapped[str] = mapped_column(
        String,
        default=TaskEntityType.FILE.value,
        server_default=TaskEntityType.FILE.value,
        index=True,
        nullable=False,
    )
    """Entity kind targeted by this task (e.g., 'file', 'summary')."""

    entity_id: Mapped[int] = mapped_column(BigInteger, index=True, nullable=False)
    """Numeric ID of the target entity (e.g., `UserFileDO.id` or `SummaryDO.id`)."""

    task_type: Mapped[str] = mapped_column(String, index=True, nullable=False)
    """Type of task (e.g., 'PNG', 'OCR', 'EMBED', 'SUMMARY')."""

    key: Mapped[str] = mapped_column(String, nullable=False)
    """Task key (e.g., 'page_1', 'global')."""

    status: Mapped[str] = mapped_column(
        String, default=ProcessingStatus.PENDING, nullable=False
    )
    """Current status (PENDING, PROCESSING, COMPLETED, FAILED)."""

    data: Mapped[str | None] = mapped_column(Text, nullable=True)
    """JSON string for task-specific data or output."""

    retry_count: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    """Number of retries."""

    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    """Error message from last failure."""

    create_time: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time() * 1000)
    )
    """System creation timestamp."""

    update_time: Mapped[int] = mapped_column(
        BigInteger,
        default=lambda: int(time.time() * 1000),
        onupdate=lambda: int(time.time() * 1000),
    )
    """System update timestamp."""

    __table_args__ = (
        UniqueConstraint(
            "user_id",
            "entity_type",
            "entity_id",
            "task_type",
            "key",
            name="uq_system_task",
        ),
    )

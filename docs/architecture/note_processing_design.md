# Asynchronous Note Processing Architecture

This document describes the architecture of the asynchronous, multi-stage `.note` processing pipeline implemented in `supernote.server.services.processor`.

---

## Core Principles

- **Incremental & Page-Atomic**: The **Page** (identified by its stable `.note` `PAGEID`) is the unit of processing. Only modified or newly added pages trigger expensive operations (PNG rendering, LLM OCR, and vector embedding generation).
- **Paired-Only PDF Processing**: When a PDF and its same-folder `.pdf.mark` annotation sidecar sync together (`document.pdf` + `document.pdf.mark`), `PageHashingModule` treats them as one document: page identities are synthetic and keyed by the pair's PDF/mark MD5 revision (`supernote.server.utils.pdf_mark`), `PngConversionModule` renders each PDF page composited with its Supernote ink overlay, and OCR and summary stages route through the built-in `pdf` prompt category. An unpaired PDF or lone `.pdf.mark` sidecar never enters the pipeline, and a `NoteUpdatedEvent` for either file resolves to the paired PDF file ID.
- **Blank Page Short-Circuiting**: `PageHashingModule` inspects each changed page's foreground layers (`has_drawables`). Blank pages (`has_drawables == False`) skip the OCR LLM call, vector embedding generation, and summary synthesis automatically.
- **Hierarchical Knowledge**: Intelligence is captured at three levels:
  1. **Binary Structural Metadata** (`NoteMetadataDO` and `NotePageMetadataDO`) for native `.note` headers, `PAGESTYLE` templates, keywords (`PAGE_KEYWORDS`), titles (`PAGE_TITLES`), links (`PAGE_LINKS`), and ink presence.
  2. **Page Chunks** (`NotePageContentDO`) for OCR transcripts and granular semantic vector search.
  3. **Documents** (`SummaryDO`) for chronological AI notebook syntheses synced to Digest.
- **Asynchronous & Event-Driven**: Processing is triggered by domain events on `LocalEventBus` (`NoteUpdatedEvent`, `SyncCompletedEvent`) and runs in background `asyncio` workers. Device sync is never blocked. During active hardware sync sessions (`defer_processing=True`), processing is deferred until `SyncCompletedEvent` fires.
- **Operation-Level Checkpoints**: Every stage (`HASHING`, `PNG_CONVERSION`, `OCR_EXTRACTION`, `EMBEDDING_GENERATION`, `SUMMARY_GENERATION`) is tracked independently in `SystemTaskDO` (`f_system_task`), including module/model version tags (`SystemTaskDO.data`).
- **Personal-Scale Concurrency**: Uses a bounded `asyncio.Queue` of file IDs with configurable file worker concurrency (`concurrency=2`) and per-page semaphore concurrency (`DEFAULT_PAGE_CONCURRENCY`).
- **Privacy & Multi-User Isolation**: All metadata, OCR transcripts, vector embeddings, tasks, and summaries are scoped strictly per user (`user_id` composite primary keys).
- **Lifecycle & Garbage Collection**: When a `.note` file is permanently purged from the recycle bin (`VfsItemPurgedEvent`), `ProcessorService` purges all associated `NoteMetadataDO`, `NotePageMetadataDO`, `NotePageContentDO`, `SystemTaskDO`, and `SummaryDO` rows, as well as cached page PNGs in `CACHE_BUCKET` and unreferenced handwriting blobs in `USER_DATA_BUCKET`.
- **Resilience & Self-Healing Recovery**: On server startup and every 5 minutes in `poll_loop()`, `ProcessorService` runs `recover_tasks()`, `recover_stalled_tasks()`, and `recover_missing_tasks()` to re-enqueue unfinished, stalled, or newly discovered/version-upgraded tasks.

---

## Pipeline Architecture

```mermaid
flowchart TD
    EVT["NoteUpdatedEvent / SyncCompletedEvent"] --> PRE["1. PageHashingModule (Global)<br/>Upsert metadata & compare page MD5s"]
    PRE --> DIFF{"Page Changed?"}
    DIFF -- "No" --> REUSE["Reuse cached task & page state"]
    DIFF -- "Yes" --> PNG["2. PngConversionModule<br/>Render page PNG to cache"]
    PNG --> OCR["3. OcrModule<br/>Extract Markdown transcript"]
    OCR --> EMB["4. EmbeddingModule<br/>Generate vector embedding"]
    REUSE --> POST["5. SummaryModule (Global)<br/>Assemble transcript & AI summary"]
    EMB --> POST
    POST --> DONE["Publish NoteProcessingCompletedEvent"]
```

---

## Data Schema (`supernote.server.db.models`)

### `SystemTaskDO` (`f_system_task` — Pipeline Checkpoint & Error Tracking)

Tracks the execution state of every module per user, file, and page (`supernote/server/db/models/note_processing.py`):

| Column | Type | Description |
| :--- | :--- | :--- |
| `user_id` | `BigInteger` (PK) | Owner user ID (`users.id`). |
| `id` | `BigInteger` (PK) | Internal task ID within user scope. |
| `file_id` | `BigInteger` | Numeric VFS file ID (`UserFileDO.id`). |
| `task_type` | `String` | `TaskType` value: `HASHING`, `PNG_CONVERSION`, `OCR_EXTRACTION`, `EMBEDDING_GENERATION`, or `SUMMARY_GENERATION`. |
| `key` | `String` | `"global"` for file-level modules (`PageHashingModule`, `SummaryModule`) or `"page_{page_id}"` for page-level modules. |
| `status` | `String` | `ProcessingStatus`: `PENDING`, `PROCESSING`, `COMPLETED`, or `FAILED`. |
| `data` | `Text` (nullable) | Module version or AI model identifier (e.g., `"v2"` for `PageHashingModule` and `PngConversionModule`, `embedding_model.model_id` for `EmbeddingModule`). |
| `retry_count` | `BigInteger` | Number of execution retries. |
| `last_error` | `Text` (nullable) | Exception type and message from the most recent failure. |
| `create_time` / `update_time` | `BigInteger` | Epoch timestamps in milliseconds. |

A `UniqueConstraint("user_id", "file_id", "task_type", "key")` ensures each stage has at most one checkpoint record per target.

### `NoteMetadataDO` (`f_note_metadata` — Notebook Header & Footer Cache)

Persisted by `NoteMetadataModule` (`TaskType.NOTE_METADATA`, `version="v1"`) to expose parsed `.note` header/footer fields without re-reading the binary blob (1 row per notebook):

| Column | Type | Description |
| :--- | :--- | :--- |
| `user_id` | `BigInteger` (PK) | Owner user ID. |
| `file_id` | `BigInteger` (PK) | Numeric VFS file ID (`UserFileDO.id`). |
| `native_file_id` | `String` (nullable) | Device-generated `FILE_ID` from the `.note` header. |
| `file_type` | `String` (nullable) | Header `MODULE_LABEL` (`FILE_TYPE`, e.g. `"NOTE"`). |
| `signature` | `String` (nullable) | Format version signature (e.g. `"SN_FILE_VER_20230015"`). |
| `total_pages` | `Integer` | Total page count in the notebook. |
| `header_json` | `Text` | Full `NotebookMetadata.header` dictionary serialized as JSON. |
| `footer_json` | `Text` | Non-page footer entries (`COVER_*`, `STYLE_*`, ` dirtied`, etc.) serialized as JSON. |
| `create_time` / `update_time` | `BigInteger` | Epoch timestamps in milliseconds. |

### `NotePageMetadataDO` (`f_note_page_metadata` — Per-Page Structural & Ink Metadata)

Stores per-page structural metadata, ink/drawable flags, and native `.note` annotations across `0..total_pages - 1`:

| Column | Type | Description |
| :--- | :--- | :--- |
| `user_id` | `BigInteger` (PK) | Owner user ID. |
| `file_id` | `BigInteger` (PK) | Numeric VFS file ID (`UserFileDO.id`). |
| `page_index` | `Integer` (PK) | 0-based page order within the notebook. |
| `page_id` | `String` (nullable) | Stable `PAGEID` from the `.note` binary metadata. |
| `content_hash` | `String` (nullable) | MD5 hash of the page's metadata dictionary (used to skip re-scanning unchanged layer streams). |
| `page_style` | `String` (nullable) | Raw `PAGESTYLE` template identifier (e.g. `"style_h_8mm_ruled_line_a5x2"`, `"user_Daily"`). |
| `has_ink` | `Boolean` | `True` when `MAINLAYER` or `BGLAYER` contains vector strokes (`TOTALPATH`) or non-empty bitmap content (`page_has_ink`). |
| `has_drawables` | `Boolean` | `True` when the page has foreground strokes/bitmaps (`MAINLAYER` or `LAYER1..3`), a `TEXTBOX`, or `GARBAGE` vector shapes (`page_has_drawables`). `False` indicates a blank page. |
| `page_json` | `Text` | Full `PageMetadata` dictionary serialized as JSON. |
| `keywords_json` | `Text` | JSON list of footer `KEYWORD_*` dictionaries matching this page (`keyword_texts` property returns deduplicated keyword strings). |
| `titles_json` | `Text` | JSON list of raw footer `TITLE_*` wire dictionaries matching this page (projected into `f_note_title` with computed `bitmap_md5`). |
| `links_json` | `Text` | JSON list of footer `LINK_*` hyperlink dictionaries matching this page. |

### `NoteTitleDO` (`f_note_title` — Relational Notebook Outline)

1-to-many per page (0, 1, or more headings per page), owned by `note_metadata` and populated by `NoteMetadataModule`. Stored as a dedicated relational table rather than only inside `f_note_page_metadata.titles_json` because `bitmap_md5` is computed from the binary `<TITLEBITMAP>` bytes (not present in the raw footer wire dict) and is indexed/joined directly by title crop authorization (`GET /api/oss/title/{file_id}/{bitmap_md5}`), integrity checks, and title OCR:

| Column | Type | Description |
| :--- | :--- | :--- |
| `user_id` | `BigInteger` (PK) | Owner user ID. |
| `file_id` | `BigInteger` (PK, indexed) | Numeric VFS file ID (`UserFileDO.id`). |
| `title_index` | `Integer` (PK) | 0-based position in notebook reading order `(page_index, rect_top, rect_left)`. |
| `page_index` | `Integer` | 0-based page the title is anchored to. |
| `rect_left` / `rect_top` / `rect_width` / `rect_height` | `Integer` (nullable) | `<TITLERECT>` bounding box in page pixels. |
| `level` | `Integer` | Normalized `1..4` level from `TitleMetadata.heading_level`. |
| `style` | `String` (nullable) | Raw `<TITLESTYLE>` code for the visual background style picked on the device. |
| `bitmap_md5` | `String` (nullable) | MD5 of the raw `<TITLEBITMAP>` bytes (`None` if the title has no bitmap). |

### `NoteTitleTranscriptDO` (`f_note_title_transcript` — Title Crop OCR Cache)

Owned by `transcript` and populated by `OcrModule`. Mirrors the page-level split between `f_note_page_metadata` (structure) and `f_note_page_content` (OCR text): keyed by `bitmap_md5` rather than `title_index` so transcriptions follow identical handwriting across page reorders and edits without coupling `note_metadata` to AI:

| Column | Type | Description |
| :--- | :--- | :--- |
| `user_id` | `BigInteger` (PK) | Owner user ID. |
| `file_id` | `BigInteger` (PK, indexed) | Numeric VFS file ID (`UserFileDO.id`). |
| `bitmap_md5` | `String` (PK) | MD5 of the raw `<TITLEBITMAP>` bytes (joins to `NoteTitleDO.bitmap_md5`). |
| `text_content` | `Text` | Single-line transcribed heading text (`""` when blank or unrenderable; omitted by `TranscriptService.get_title_transcripts()` so clients fall back to the crop image). |
| `create_time` / `update_time` | `BigInteger` | Epoch timestamps in milliseconds. |

### `SummaryTranscriptDO` (`f_summary_transcript` — Digest Handwriting OCR Cache)

Owned by `transcript` (`supernote/server/db/models/summary.py`). Stores OCR transcripts for handwritten `.mark` annotations attached to Supernote Digest entries (`SummaryDO`), keeping AI transcription state decoupled from `SummaryDO` synchronization and cleaning up automatically on `SummaryDeletedEvent`:

| Column | Type | Description |
| :--- | :--- | :--- |
| `user_id` | `BigInteger` (PK) | Owner user ID. |
| `summary_id` | `BigInteger` (PK) | Numeric ID of the `SummaryDO` whose handwriting was transcribed. |
| `handwrite_md5` | `String` | MD5 hash of the `.mark` handwriting blob used to detect stale transcripts on re-sync. |
| `text_content` | `Text` | Extracted OCR transcript text (`""` when blank or illegible). |
| `model_id` | `String` (nullable) | Identifier of the OCR model that produced `text_content`. |
| `create_time` / `update_time` | `BigInteger` | Epoch timestamps in milliseconds. |

### `NotePageContentDO` (`f_note_page_content` — Page Text & Vector Cache)

Stores per-page change hashes, extracted OCR text, and vector embeddings:

| Column | Type | Description |
| :--- | :--- | :--- |
| `user_id` | `BigInteger` (PK) | Owner user ID. |
| `id` | `BigInteger` (PK) | Internal database ID within user scope. |
| `file_id` | `BigInteger` | Numeric VFS file ID (`UserFileDO.id`). |
| `page_index` | `BigInteger` | Current 0-based page order within the notebook. |
| `page_id` | `String` | Stable `PAGEID` from the `.note` binary metadata (`uq_note_page_content` with `user_id, file_id`). |
| `content_hash` | `String` (nullable) | MD5 hash of the page's metadata dictionary (layer offsets and protocol info). |
| `text_content` | `Text` (nullable) | Extracted OCR markdown/text for this page (`""` when skipped as a blank page). Property `is_blank` returns `True` when `text_content` is empty or whitespace-only. |
| `previous_text` | `Text` (nullable, deferred) | Prior non-empty OCR transcript preserved across `content_hash` invalidation until re-OCR emits `NotePageTranscribedEvent` and clears it to `NULL`. |
| `embedding` | `Text` (nullable) | JSON array of floats representing the page's vector embedding. |
| `embedding_model` | `String` (nullable) | Model ID that generated `embedding` (e.g. `gemini-embedding-001`). |

### `SummaryDO` (`f_summary` — User-Facing AI Synthesis)

`SummaryModule` persists each notebook's chronological AI synthesis via `SummaryService` into `f_summary` under a shared per-user `"AI Summaries"` Digest category (`is_summary_group=True`, `unique_identifier=get_ai_summaries_group_id(user_id)`):

- `unique_identifier`: `get_summary_id(user_id, file_id)`
- `data_source`: `summary_model.model_id`
- `source_path`: VFS-relative notebook path (e.g. `Note/Daily.note`)
- `content`: Chronological Markdown synthesis with date-range headings and page citations (e.g., `## 2026-06-18 (Pages 1, 2)`).
- `extra_metadata`: JSON object containing structured `segments` (`date_range`, `summary`, `extracted_dates`, `page_refs`).

---

## Pipeline Stages (`supernote.server.components.processor`)

1. **`PageHashingModule` (`TaskType.PAGE_HASHING`, Global Pre-Module, `version="v2"`)**:
   - Parses `.note` metadata once via `supernote.notebook.parse_metadata` and inspects existing `NotePageMetadataDO` rows.
   - **Annotated PDF pairing**: for `.pdf` files, resolves the same-directory `.pdf.mark` sidecar via `FileService.get_pdf_mark_pair` and derives synthetic page identities with `pdf_mark_page_identities` (keyed by the pair's PDF/mark MD5 revision); unpaired PDFs are skipped. `NoteUpdatedEvent` handling resolves `.pdf.mark` events to their paired PDF's `file_id` before enqueueing, so a pair is always processed as one document.
   - For pages whose `content_hash` matches the existing `NotePageMetadataDO` row, reuses the cached `(has_ink, has_drawables)` flags without re-decoding binary layer streams. For new or modified pages, calls `supernote.notebook.load(stream, metadata=metadata, policy="loose", page_number=i)` in a worker thread to compute `page_has_ink` and `page_has_drawables`.
   - Upserts `NoteMetadataDO` (`f_note_metadata`) and `NotePageMetadataDO` (`f_note_page_metadata`, including `page_style`, `keywords_json`, `titles_json`, `links_json`).
   - Compares each page's `PAGEID` and `content_hash` against `NotePageContentDO`:
     - **New page**: Inserts a `NotePageContentDO` row.
     - **Moved page**: Updates `page_index` in place without re-running OCR/Embeddings if `content_hash` is unchanged.
     - **Modified page**: Updates `content_hash`, moves any existing `text_content` to `previous_text`, clears `text_content` and `embedding`, and deletes the page's `SystemTaskDO` rows (`key="page_{page_id}"`) so downstream page modules re-run.
     - **Deleted page**: Captures any existing `text_content` (or `previous_text`) in `NotePagesDeltaEvent.deleted_page_texts`, deletes the `NotePageContentDO` row, removes the cached PNG from `CACHE_BUCKET`, and deletes associated `SystemTaskDO` rows.
   - If any page was added, moved, modified, or deleted, deletes the `SUMMARY_GENERATION` `SystemTaskDO` checkpoint so `SummaryModule` regenerates the notebook AI synthesis.
2. **`PngConversionModule` (`TaskType.PNG_CONVERSION`, Page Module, `version="v2"`)**:
   - Uses single-page lazy loading (`load_notebook(path, policy="loose", page_number=page_index)`) and `ImageConverter` to render the page to PNG (`compress_level=1`) and stores it in `CACHE_BUCKET` at `get_page_png_path(file_id, page_id)`.
3. **`OcrModule` (`TaskType.OCR_EXTRACTION`, Page Module)**:
   - Checks `NotePageMetadataDO.has_drawables` first: if `has_drawables is False` (blank page), `run_if_needed()` does not require a cached PNG, and `process()` immediately sets `NotePageContentDO.text_content = ""` without invoking the OCR LLM (emitting `NotePageTranscribedEvent` with `previous_text` when clearing a previously transcribed page).
   - For non-blank pages, verifies that `ocr_model` is configured and the page PNG exists in `CACHE_BUCKET`.
   - Loads `NotePageMetadataDO` (`page_style` and `keyword_texts`) into `supernote.server.utils.note_content.PageMetadata` and formats the prompt via `supernote.server.ai.prompts.format_ocr_prompt`:
     - **Prompt Routing Precedence**: Resolves custom prompts in `prompts_dir` (`supernote.server.utils.prompt_loader.PromptLoader`) by checking `file_name_basis` (lowercase notebook stem, e.g. `Daily.note` -> `daily`) -> `page_style_basis` (`normalize_page_style_type`, e.g. `user_Daily` -> `daily`, `style_h_8mm_ruled_line_a5x2` -> `8mm_ruled_line`) -> `default`. The transcript module overrides filename/page-style routing for annotated PDF pairs by passing `custom_type="pdf"` at the call site, so they always select the built-in `pdf` prompt category (falling back to `common` + `default` when absent).
     - **Notebook Path Context**: The `Notebook Filename` header carries the file's full flattened VFS path (quoted, untrusted organizational context), so the model can use folder segments to disambiguate handwritten names or terms without ever transcribing path segments as page content.
     - **Page Keywords Injection**: Injects `Page Keywords: <kw1>, <kw2>` into the page metadata header block when native `.note` keywords exist on the page.
   - Calls `ocr_model.extract_text(png_data, prompt)`, stores the Markdown transcript in `NotePageContentDO.text_content`, and emits `NotePageTranscribedEvent` with `previous_text`.
4. **`EmbeddingModule` (`TaskType.EMBEDDING_GENERATION`, Page Module)**:
   - Skips blank pages (`content.is_blank`).
   - For non-blank pages, calls `embedding_model.embed(text_content, task_type=EmbeddingTaskType.RETRIEVAL_DOCUMENT)` and stores the vector JSON and `model_id` in `NotePageContentDO`.
5. **`SummaryModule` (`TaskType.SUMMARY_GENERATION`, Global Post-Module)**:
   - Verifies that `summary_model` is configured and every page in `NotePageContentDO` for `file_id` has completed OCR (`text_content is not None`).
   - Filters out blank pages (`not p.is_blank`), formats each non-blank page in memory with `format_page_metadata` (including `Page Keywords:`), and upserts the segmented AI synthesis `SummaryDO` under the shared `"AI Summaries"` category (skipping the LLM call if all pages in the notebook are blank, and preserving manual Partner App category reassignments).
   - **Prompt type**: the prompt category follows the filename stem (lowercased), with annotated PDF pairs routed to the built-in `pdf` category via `custom_type`. The incremental chunk cache fingerprint rides on each page's `formatted_text`, which already carries its full-path `Notebook Filename` header, so moving or renaming a notebook correctly invalidates cached chunks when folder context changes.

---

## Rapid Logging Component (`supernote.server.components.rapid_log`)

The built-in OCR prompts (`supernote/server/resources/prompts/ocr/`) transcribe handwritten Bullet Journal / Rapid Logging syntax into structured Markdown signifiers. `supernote.server.components.rapid_log` is an opt-in vertical component (`rapid_log.enabled: false` by default) that parses these OCR transcripts into typed `RapidLogItem` hierarchies (`parse_rapid_log`), computes recursive item-level structural diffs (`diff_rapid_log` / `diff_rapid_log_text`), persists diffs to `f_rapid_log_diff`, and publishes `rapid_log.diffs_recorded` domain events onto `LocalEventBus`:

| Signifier Syntax | `RapidLogKind` | `RapidLogTaskState` | Modifiers |
| :--- | :--- | :--- | :--- |
| `• ` (or `- [ ] `, `* • `) | `TASK` | `INCOMPLETE` | `is_starred=True` when prefixed with `* `; `is_cancelled=True` when wrapped in `~~...~~` |
| `X ` (or `- [x] `, `* X `) | `TASK` | `COMPLETED` | `is_starred` / `is_cancelled` |
| `> ` (or `* > `) | `TASK` | `MIGRATED_FORWARD` | `is_starred` / `is_cancelled` |
| `< ` (or `* < `) | `TASK` | `MIGRATED_SCHEDULED` | `is_starred` / `is_cancelled` |
| `~~• ...~~` | `TASK` | `CANCELLED` | `is_cancelled=True` |
| `o ` (or `* o `) | `EVENT` | `None` | `is_starred` / `is_cancelled` |
| `- ` (or `* - `) | `NOTE` | `None` | `is_starred` / `is_cancelled` |

Indented lines under a top-level bullet are attached as nested `children` (`list[RapidLogItem]`) and raw `detail` (`str | None`), while non-bullet headings, horizontal rules, and metadata lines are ignored automatically.

### Event-Driven Diff Ledger & Domain Event Spine

When enabled, `RapidLogService` subscribes inline on `LocalEventBus` to:

- **`NotePageTranscribedEvent`**: Diffs `previous_text` → `text_content` (`ADDED`, `REMOVED`, `STATE_CHANGED`, `UPDATED`), commits rows to `f_rapid_log_diff`, and publishes `RapidLogDiffsRecordedEvent` (`rapid_log.diffs_recorded`, `actor="system:rapid_log"`).
- **`NotePagesDeltaEvent`**: Diffs each deleted page's last transcript against `""`, records `REMOVED` rows with `page_index=None` in one transaction, and publishes a `RapidLogDiffsRecordedEvent` per deleted page.
- **`VfsItemPurgedEvent`**: Deletes all `f_rapid_log_diff` rows for permanently purged notebooks.

Because `EventLogService` subscribes to `DomainEvent` with `include_subclasses=True`, every `rapid_log.diffs_recorded` event is automatically persisted to `f_user_event` immediately after its causal `note.page_transcribed` or `note.pages_delta` event. Downstream consumers (such as webhooks or cursor-driven agents) can poll `GET /api/extended/events?event_types=rapid_log.*` alongside `schedule.*` using a single monotonic `sync_token` cursor.

In addition, `RapidLogComponent` registers `RapidLogModule` (`TaskType.RAPID_LOG`, `TaskScope.PAGE`, `depends_on=(TaskType.OCR_EXTRACTION,)`) on the `processor` platform. When `rapid_log` is enabled on a server with already-OCR'd pages, `ProcessorService` recovery automatically discovers pages lacking a `TaskType.RAPID_LOG` checkpoint and runs `RapidLogService.backfill_page` once per page to populate `f_rapid_log_diff` silently (without emitting `rapid_log.diffs_recorded` events or duplicating rows for pages already indexed by live OCR events).

---

## Extended Intelligence & Admin API Surface

### Extended Web & SDK Endpoints (`supernote.server.routes.extended` / `ExtendedClient`)

- **Semantic Search**: `POST /api/extended/search` (`ExtendedClient.search`)
  - Embeds the query with `EmbeddingTaskType.RETRIEVAL_QUERY` and performs in-memory NumPy cosine similarity across the user's `NotePageContentDO` vectors (`SearchService.search_chunks`), supporting `top_n`, `name_filter`, `date_after`, and `date_before`.
- **Notebook Transcript**: `POST /api/extended/transcript` (`ExtendedClient.get_transcript`)
  - Returns the formatted OCR transcript for an entire notebook or a specific `[start_index, end_index]` page range.
- **File Summaries**: `POST /api/extended/file/summary/list` (`ExtendedClient.list_summaries`)
  - Lists the active `SummaryDO` records associated with a `file_id`.
- **Structured Notebook Metadata**: `POST /api/extended/file/note/metadata` (`ExtendedClient.get_note_metadata`)
  - Returns `WebNoteMetadataVO` combining notebook-level metadata (`equipment`, `total_pages`, aggregated `keywords`, `titles`, `links`) and per-page metadata (`NotePageMetadataVO`: `page_index`, `page_id`, `date`, `style`, `is_blank`, `has_five_star`, `keywords`).
- **File Processing Status**: `POST /api/extended/file/processing/status` (`ExtendedClient.get_processing_status`)
  - Aggregates `SystemTaskDO` states for a list of `file_ids`.
- **Recent System Tasks**: `GET /api/extended/system/tasks` (`ExtendedClient.list_system_tasks`)
  - Returns recent `SystemTaskDO` entries for the authenticated user.
- **Domain Event Feed**: `GET /api/extended/events` (`EventsClient.list_events`)
  - Queries per-user domain events (`EventLogService.list_events`) with `sync_token` checkpointing and optional `event_types` (exact event types or globs like `file.*`, `note.*`, `rapid_log.*`, `schedule.*`, `summary.*`), `file_id`, and `limit` filters.
- **Static API Keys**: `POST /api/extended/keys`, `GET /api/extended/keys`, `DELETE /api/extended/keys/{id}`
  - Creates, lists, and revokes `sn_...` Bearer API keys (`@interactive_session_only`).

### Admin Inspection & Recovery Endpoints (`supernote.server.routes.admin` / `AdminClient`)

- `GET /api/admin/queue/status`, `POST /api/admin/queue/stop`, `POST /api/admin/queue/start` — Inspect, pause, or resume `ProcessorService`.
- `GET /api/admin/tasks` — Filter `SystemTaskDO` records across the server by `status`, `file_id`, `task_type`, and `limit`.
- `POST /api/admin/reprocess` — Delete `SystemTaskDO` checkpoints for `all` or a specific `TaskType` (`hashing`, `png`, `ocr`, `embedding`, `summary`) and re-enqueue affected files.
- `POST /api/admin/users/quota` — Set a user's storage quota in bytes (`supernote admin user set-quota`).

---

## ProcessorModule API Contract

Each stage inherits from `supernote.server.components.processor.ProcessorModule`:

| Method | Role | Return / Side Effect |
| :--- | :--- | :--- |
| `run_if_needed(file_id, session_manager, page_index, page_id)` | **Gating** | `True`: Execute `process()`. `False`: Skip execution (already `COMPLETED` with matching `version`, module disabled, blank page, or prerequisite missing). |
| `process(file_id, session_manager, page_index, page_id)` | **Work** | Performs idempotent CPU/IO work and commits domain data updates. Raises descriptive exceptions on error. |
| `run(file_id, session_manager, page_index, page_id)` | **Lifecycle** | Calls `run_if_needed()`; if needed, runs `process()`, records Prometheus metrics, and updates `SystemTaskDO` to `COMPLETED` (with `data=self.version`) or `FAILED` (with `last_error` and incremented `retry_count`). |

### Failure & Stall Semantics

- **`run_if_needed() -> False`**: `run()` returns `True` immediately without calling `process()`, allowing the orchestrator to continue.
- **`run() -> False` (Exception in `process()`)**:
  - `SystemTaskDO.status` is set to `FAILED` with `last_error = f"{type(e).__name__}: {e}"`.
  - For page modules, `ProcessorService._process_page` **stalls** the sequential chain for that specific page (e.g., if `PngConversionModule` fails on page 2, `OcrModule` and `EmbeddingModule` are skipped for page 2, while other pages continue processing in parallel).
  - Stalled or failed tasks are automatically retried by `recover_stalled_tasks()` (after 5 minutes) or on demand via `supernote admin reprocess`.

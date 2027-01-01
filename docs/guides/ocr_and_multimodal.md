# Handwriting OCR & Multimodal Workflows

On-device handwriting recognition drains battery and often misses dense cursive, Bullet Journal symbols, tables, and hand-drawn diagrams. If you configure an optional Vision AI provider, Open Private Cloud runs a background pipeline that turns your synced `.note` notebooks, PDFs with Supernote annotation sidecars, and standalone images into searchable Markdown, rendered diagrams, summaries, and visual context for AI assistants.

Nothing in this pipeline is required. Unchanged and blank pages are skipped automatically, and if you leave AI unconfigured, your server still syncs files and renders notebook pages with no AI overhead.

## PDFs with Supernote annotations

When a PDF and its same-folder `document.pdf.mark` sidecar are synced, the server composes each PDF page with its Supernote ink and highlight/underline annotations for the normal OCR, transcript, summary, embedding, and search pipeline. The pair is treated as one document end to end:

- **Paired processing**: A changed PDF or mark sidecar refreshes the paired pages. Unpaired files are skipped—neither a lone PDF nor a lone `.pdf.mark` sidecar enters the pipeline on its own, so there are no orphan transcripts. OCR requires a configured vision model.
- **Opt-in AI processing**: Because OCR and summarizing whole documents can be expensive, background AI processing of PDFs is off by default and independent from `.note` processing. Enable it with `enable_pdf_processing: true` under the `processor:` block (or via admin component settings); a server restart is required. Merged annotated-PDF viewing and first-page thumbnails in the file browser work either way.
- **One entry in the Web UI**: Paired files appear as a single file card (badged **Annotated PDF**), and the viewer previews the merged PDF-with-annotations render. Rename, move, and delete act on both files at once so the pair never gets orphaned.
- **Prompt routing**: Annotated pairs route through the built-in `pdf/` OCR and summary prompts (see [Customizing prompts by filename or stationery](#customizing-prompts-by-filename-or-stationery) and [Annotated PDF summaries](#annotated-pdf-summaries) below).

To download a merged copy, call `POST /api/file/pdf/mark/to/pdf` with `{"id": <file_id>}`. The response contains a signed URL at `/api/oss/pdf-mark/{file_id}`. The original PDF remains the bottom layer in the export, preserving its selectable embedded text; Supernote annotations are rasterized above it. This export requires the matching `.pdf.mark` sidecar.

Ink is composited as translucent multiply-style ink over the PDF, so gray strokes tint the document beneath them like a highlighter. Device white marker is the exception: it is tracked separately and painted back as opaque white, covering the underlying content just like it does on the device (the decoder marks white-stroke pixels at native resolution via `MarkPage.white_ink_mask`).

<p align="center">
  <img src="../static-assets/web-notebook-viewer.png" alt="Handwritten Notebook Viewer side-by-side with AI Markdown OCR Transcript" width="840">
</p>

## Handwriting, Bullet Journals, and diagrams

When a `.note` file syncs, modified pages are transcribed into Markdown and shown side-by-side with your handwriting in the Web UI.

The default OCR prompt preserves Bullet Journal Rapid Logging symbols (`•`, `X`, `>`, `<`, `o`, `-`, `*`), nested indentation, and `~~strikethroughs~~`. It marks clearly grey-highlighted, noticeably thicker, or underlined writing as `**important text**`; notebook summaries use these markers as signals to prioritize that content. It also handles tables and hand-drawn diagrams: tabular notes become GitHub-Flavored Markdown tables, and flowcharts or architecture sketches are transcribed as interactive diagrams using Mermaid syntax (` ```mermaid ` blocks).

In the Web UI, those Mermaid blocks render directly as diagrams inside the transcript panel, with a toggle to view the raw source.

<p align="center">
  <img src="../static-assets/guides/web-mermaid-diagram.png" alt="Hand-drawn sketch side-by-side with rendered Mermaid diagram and page keyword tags in the OCR transcript viewer" width="840">
</p>

## Notebook outlines (Supernote headings)

When you mark headings on your Supernote, the Web UI viewer adds an **Outline** tab in the side panel listing every heading in reading order (by page and position on the page) with its style swatch and page number. Click any heading to jump straight to that page. Notebooks without headings keep the standard **OCR Transcript** and **Summaries** tabs.

Outlines work whether or not you configure AI:

- When an OCR provider is enabled, each heading crop is transcribed into a single line of text and cached by its handwriting, so unchanged headings are not re-transcribed when you edit or reorder pages.
- When AI is disabled, transcription is still running, or a heading cannot be read, the Outline falls back to showing the cropped handwritten heading image directly from your `.note` file.

## Searchable PDF export

Click **Export PDF** in the notebook viewer toolbar (or call `POST /api/file/note/to/pdf`) to download any `.note` file as a multi-page PDF.

- **Zero configuration**: Works out of the box even without an AI provider (exporting a clean raster PDF). When OCR is enabled, each exported page automatically embeds an invisible searchable text layer (including CJK via built-in PDF CID fonts) and native PDF Table of Contents bookmarks from transcribed Supernote headings.
- **Clean search text**: Markdown formatting and Mermaid diagram syntax (` ```mermaid `, `flowchart TD`, arrows) are stripped before embedding while keeping your diagram labels and prose searchable.
- **Page-level indexing**: The invisible text layer is embedded per page rather than word-aligned over individual handwritten strokes, so macOS Spotlight, Preview, Obsidian, Zotero, and mobile PDF readers find the right notebook and page via search, though `Cmd+F` highlights will not line up directly over your strokes.

## Standalone images (screenshots, whiteboards, and photos)

You can also sync `.png`, `.jpg`, `.jpeg`, `.gif`, `.webp`, and `.bmp` files into your cloud folders. The pipeline transcribes visible text, tables, and whiteboard diagrams (including Mermaid blocks), and writes a short scene description for photos and illustrations so they show up in natural-language search.

Opening a standalone image in the Web UI shows its OCR text and scene description in a side panel.

<p align="center">
  <img src="../static-assets/guides/web-standalone-image-ocr.png" alt="Standalone architecture diagram PNG open in the Web UI alongside its extracted text and visual scene description" width="840">
</p>

Image indexing is on by default whenever an OCR provider is configured, and it automatically skips Supernote system folders (`MyStyle/**` and `EXPORT/**`). You can change the folder filters or turn it off in `config/config.yaml`:

```yaml
enable_image_processing: true
image_include_patterns: []                    # Empty = index all non-excluded folders
image_exclude_patterns: ["MyStyle/**", "EXPORT/**"]
```

## Reading digests and handwritten annotations

Reading digests and handwritten margin notes synced from your tablet appear in the **Digests** tab. If you need a shareable or archival copy of a handwritten digest, the extended API and Python client (`supernote.client`) can also render and cache it as a PDF or PNG.

<p align="center">
  <img src="../static-assets/guides/web-digests.png" alt="Digests and Annotations browser with categories, tags, and source links" width="840">
</p>

## Letting AI assistants see your pages (`get_page_image`)

Transcripts work well for text search, but sometimes an assistant needs to look at the actual drawing, floor plan, or whiteboard photo. When MCP is enabled, vision-capable clients like Claude Desktop and Cursor can call `get_page_image(file_id, page_index)` to fetch a normalized PNG of any notebook page or standalone image.

## Customizing prompts by filename or stationery

You can customize OCR or summary instructions for specific notebooks by dropping Markdown files into `prompts_dir` (`config/prompts` by default):

```text
config/prompts/
├── ocr/
│   ├── common/                    # Always prepended to every OCR prompt
│   ├── default/                   # Fallback when no filename or page-style folder matches
│   ├── daily/prompt.md            # Matches Daily.note, daily_log.note, etc.
│   ├── pdf/context.md             # Matches annotated PDF pairs (document.pdf + .pdf.mark)
│   └── cornell/prompt.md          # Matches pages using Cornell stationery (style_cornell)
├── summary/
│   ├── common/                    # Always prepended to every summary prompt
│   ├── pdf/prompt.md              # Annotation-first summary format for annotated PDF pairs
│   └── meeting_notes/prompt.md    # Custom summary format for meeting notebooks
├── title/
│   └── default/prompt.md          # Custom single-line prompt for notebook headings
└── image/
    └── default/prompt.md          # Custom prompt for standalone images
```

For each page, OCR prompts resolve in order: notebook filename stem (`Daily.note` → `daily/`), then page template name (for example, a Cornell template → `cornell/`), and finally `default/`. Native Supernote page keywords are included automatically so custom prompts can use your tablet's tags and headings. Prompts are loaded into memory once, so restart the server after adding or editing prompt files.

> [!NOTE]
> When customizing `summary/` prompts, keep the structured JSON output format intact so the server can parse date ranges and page references. See the [Async Note Processing Pipeline](../architecture/note_processing_design.md) for the expected schema.

## Annotated PDF summaries

When a paired `document.pdf` + `document.pdf.mark` file is processed, both the OCR and summary stages route through the built-in `pdf/` prompt category: add `ocr/pdf/context.md` or `summary/pdf/prompt.md` in your prompts dir to override them. The built-in OCR context tells the vision model that each page mixes two authors—printed document text and the reader's handwritten annotations—so it transcribes printed text verbatim while keeping the reader's margin notes as separate lines and wrapping the reader's highlighter/underline/thick-pen emphasis in `**double asterisks**`. The built-in summary prompt then tells the summarizer that those `**markers**` signal what the reader considered important, that the reader's handwritten margin notes are the highest-signal content, and that the printed document text is context — so the summary stays centered on your annotations rather than restating the document. Notebooks named `PDF.note` will also pick up these prompts (filename routing is case-insensitive); use a custom prompts dir override if you want them treated as a journal instead.

## Picking a vision model

For a side-by-side look at how Supernote's on-device recognition, Apple Vision, and Gemini Flash models compare on real handwritten pages, see [Benchmarking Handwriting OCR on Supernote Pages](../articles/handwriting_ocr_benchmarks.md). See [Choosing an AI Provider](./ai_providers.md) for local Ollama/vLLM examples and API data-retention policies, the [Configuration Reference](../reference/configuration.md) for full provider settings, the [MCP Guide](./mcp.md) for agent setup, and the [Async Note Processing Pipeline](../architecture/note_processing_design.md) for internal queue details.

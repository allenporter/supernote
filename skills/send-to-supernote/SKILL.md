---
name: send-to-supernote
description: Format and deliver articles, research papers, briefings, meeting agendas, templates, or local binary files to a Supernote tablet via MCP (upload_document, append_notebook_pages, upload_from_url, create_upload_url). Use whenever sending content to Supernote, appending pages to a .note notebook, or uploading PDFs/EPUBs to the device.
---

# Send to Supernote

Deliver readable documents, editable `.note` templates, or appended notebook pages to a Supernote tablet using the Supernote MCP server without overwriting existing handwriting or breaking e-ink layout.

## 1. Choose the Right Tool & Format

| Source / Goal | Tool & Arguments | Why |
| :--- | :--- | :--- |
| **Add pages to an existing `.note` notebook** (daily briefing, meeting agenda, weekly review) | `append_notebook_pages(content=..., file_id=...)` (or `path=...`, never both) | Preserves all existing pages, handwriting strokes, `PAGEID`s, titles, keywords, and links; renders new pages onto `BGLAYER` so `MAINLAYER` stays blank for stylus writing. |
| **New editable notebook or template** you want to handwrite on | `upload_document(content=..., format="note", title=..., directory_path="/Note")` | Renders Markdown onto `BGLAYER` as a `.note` file (up to 256 KiB). |
| **Long-form reading** (articles, essays, newsletters, digests) | `upload_document(content=..., format="epub", title=..., author=..., directory_path="/INBOX")` | Reflowable e-ink typography with native Supernote Digest highlighting (up to 2 MiB). |
| **Fixed-layout document** (tables, checklists, printable briefs, slides) | `upload_document(content=..., format="pdf", title=..., directory_path="/INBOX")` | Fixed A5 e-ink layout (up to 2 MiB). |
| **Public HTTPS PDF or EPUB** (e.g., arXiv paper) | `upload_from_url(url=..., directory_path="/INBOX")` | Server fetches directly (up to 25 MiB, max 5 redirects) without streaming bytes through the model. |
| **Local binary file** (`.pdf`, `.epub`, `.png`, `.note` on disk) | `create_upload_url(directory_path=..., file_name=...)` → `curl -X PUT --data-binary @file "<upload_url>"` | Streams raw bytes directly (up to 10 MiB) without base64 bloat; no extra auth headers on the `PUT`. |
| **Plain text / Markdown file verbatim** | `upload_document(content=..., format="raw", file_name=..., directory_path="/INBOX")` | Saves UTF-8 bytes verbatim (up to 10 MiB); `file_name` is required. |

## 2. Never Overwrite Handwriting Accidentally

- **Never** use `upload_document(..., overwrite=True)` on an existing `.note` file when the user asks to *add* or *append* content—that replaces the entire notebook and wipes existing strokes. Use `append_notebook_pages` instead.
- Check `list_files(path="/")` (or `list_notebooks()`) first when targeting a specific folder or notebook so you use the exact folder casing (e.g., `/Note` vs. `/NOTE`, `/DOCUMENT`, `/INBOX`) and exact `file_id`.
- If uploading into a subfolder that does not exist yet, call `create_folder(path=...)` first (`upload_from_url` and `create_upload_url` require an existing target folder).
- Only pass `overwrite=True` if the user explicitly asks to replace an existing file.
- If `append_notebook_pages` returns `CONFLICT` (the tablet synced concurrently), inform the user or retry once after confirming the latest state.

## 3. E-Ink Markdown & Page-Break Rules

- **Explicit page breaks**: Put `<!-- pagebreak -->` on its own line (outside fenced code blocks) for explicit page breaks across `epub`, `pdf`, and `note`.
- **Horizontal rules vs. page breaks**:
  - In `epub` and `pdf`, `---` renders as a horizontal rule.
  - In `note` (`upload_document(format="note")` and `append_notebook_pages`), `---` and `===` trigger a **page break**—use `***` or `___` when you want a horizontal rule without starting a new page.
- **Keep `.note` pages scannable for stylus annotation**:
  - Leave whitespace for handwritten answers/notes (short prompts, bullet lists, checkboxes `- [ ] ...`, generous section spacing).
  - Keep `append_notebook_pages` batches under 256 KiB and at most 50 pages.
  - Prefer concise headings and short paragraphs over dense walls of text.

## 4. Provenance & Reporting

- Pass a short `reason` (and `cause_seq` if triggered by an event) on write calls.
- After uploading or appending, report the destination path, format (or `pages_added` / `total_pages`), and confirm that device sync has been triggered.

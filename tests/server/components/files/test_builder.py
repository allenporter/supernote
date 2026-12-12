"""Unit tests for `supernote.server.components.files.builder`."""

from __future__ import annotations

import io
import xml.etree.ElementTree as ET
import zipfile

import pytest

from supernote.epub import read_epub_metadata
from supernote.notebook import load as load_notebook
from supernote.notebook.author import NotebookAuthor
from supernote.notebook.renderer import BackgroundStyle, RenderStyle
from supernote.server.components.files.builder import (
    MAX_NOTE_PAGES,
    DocumentFormat,
    append_markdown_to_note,
    build_document,
    build_epub,
    build_note,
    build_pdf,
    sanitize_filename,
)

_SAMPLE_MARKDOWN = """\
## Overview & Goals

A paragraph with **bold**, *italic*, `inline_code`, ~~old~~, and
[example](https://example.com/path?a=1&b=2).

> Quoted insight with *emphasis* & <script>alert(1)</script>

- First bullet
- Second bullet

1. Step one
2. Step two

---

```python
def greet(name: str) -> str:
    return f"hello {name} & friends <3"
```

| Metric | Value |
| :--- | :--- |
| Latency | `12ms` |
"""


@pytest.mark.parametrize(
    ("title", "ext", "expected"),
    [
        ("Research Brief", "epub", "Research Brief.epub"),
        ("  Scaling: Laws / 2026?  ", "pdf", "Scaling Laws 2026.pdf"),
        ("...", "epub", "Untitled.epub"),
        ("", "pdf", "Untitled.pdf"),
        ("A" * 200, "epub", f"{'A' * 120}.epub"),
    ],
)
def test_sanitize_filename(title: str, ext: str, expected: str) -> None:
    """Titles normalize into safe, bounded single-segment filenames."""
    assert sanitize_filename(title, ext) == expected


def test_build_epub_produces_valid_epub3_archive() -> None:
    """`build_epub` creates a spec-compliant EPUB 3 zip with uncompressed mimetype and valid XML."""
    epub_bytes = build_epub("My Brief & Notes", _SAMPLE_MARKDOWN, author="Ada")

    with zipfile.ZipFile(io.BytesIO(epub_bytes), "r") as zf:
        names = zf.namelist()
        assert names[0] == "mimetype"
        mimetype_info = zf.getinfo("mimetype")
        assert mimetype_info.compress_type == zipfile.ZIP_STORED
        assert zf.read("mimetype") == b"application/epub+zip"

        expected_entries = {
            "META-INF/container.xml",
            "OEBPS/content.opf",
            "OEBPS/nav.xhtml",
            "OEBPS/style.css",
            "OEBPS/content.xhtml",
        }
        assert expected_entries.issubset(set(names))

        # Every XML/XHTML file parses cleanly under strict XML parsing
        for xml_path in (
            "META-INF/container.xml",
            "OEBPS/content.opf",
            "OEBPS/nav.xhtml",
            "OEBPS/content.xhtml",
        ):
            ET.fromstring(zf.read(xml_path))

        content_text = zf.read("OEBPS/content.xhtml").decode("utf-8")
        assert "My Brief &amp; Notes" in content_text
        assert "https://example.com/path?a=1&amp;b=2" in content_text
        assert "<script>" not in content_text
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in content_text

        nav_text = zf.read("OEBPS/nav.xhtml").decode("utf-8")
        assert "Overview &amp; Goals" in nav_text

        opf_text = zf.read("OEBPS/content.opf").decode("utf-8")
        assert "<dc:creator>Ada</dc:creator>" in opf_text


def test_build_epub_strips_javascript_links() -> None:
    """Unsafe link schemes like `javascript:` are stripped from generated XHTML."""
    epub_bytes = build_epub("Safety", "[click](javascript:alert(1))")
    with zipfile.ZipFile(io.BytesIO(epub_bytes), "r") as zf:
        content_text = zf.read("OEBPS/content.xhtml").decode("utf-8")
        assert "javascript:" not in content_text


def test_build_pdf_produces_valid_pdf_document() -> None:
    """`build_pdf` renders rich Markdown into a non-empty PDF byte stream."""
    pdf_bytes = build_pdf("My Brief & Notes", _SAMPLE_MARKDOWN, author="Ada")
    assert pdf_bytes.startswith(b"%PDF-")
    assert b"%%EOF" in pdf_bytes
    assert len(pdf_bytes) > 1000


def test_build_document_dispatches_epub_pdf_and_note() -> None:
    """`build_document` returns `BuiltDocument` with matching filename and MIME type."""
    epub_doc = build_document("Daily Brief", "# Hi\n\nBody.", fmt=DocumentFormat.EPUB)
    assert epub_doc.file_name == "Daily Brief.epub"
    assert epub_doc.media_type == "application/epub+zip"
    assert zipfile.is_zipfile(io.BytesIO(epub_doc.content))

    pdf_doc = build_document("Daily Brief", "# Hi\n\nBody.", fmt=DocumentFormat.PDF)
    assert pdf_doc.file_name == "Daily Brief.pdf"
    assert pdf_doc.media_type == "application/pdf"
    assert pdf_doc.content.startswith(b"%PDF-")

    note_doc = build_document("Daily Brief", "# Hi\n\nBody.", fmt=DocumentFormat.NOTE)
    assert note_doc.file_name == "Daily Brief.note"
    assert note_doc.media_type == "application/octet-stream"
    notebook = load_notebook(io.BytesIO(note_doc.content))
    assert notebook.total_pages >= 1


def test_build_note_produces_parseable_notebook_with_toc_and_title_fallback() -> None:
    """`build_note` renders a valid `.note` archive, adding `# title` only when no leading heading exists."""
    plain_bytes = build_note("Meeting Plan", "- Review roadmap #q4\n- Ship API\n")
    plain_nb = load_notebook(io.BytesIO(plain_bytes))
    assert plain_nb.total_pages >= 1
    assert plain_nb.titles

    headed_bytes = build_note("Ignored Title", "# Existing Heading\n\nBody text.\n")
    headed_nb = load_notebook(io.BytesIO(headed_bytes))
    assert headed_nb.total_pages >= 1
    assert len(headed_nb.titles) == 1


def test_build_note_rejects_excessive_page_count() -> None:
    """`build_note` fails fast with `ValueError` when rendered pages exceed `MAX_NOTE_PAGES`."""
    page_bomb = "---\n" * (MAX_NOTE_PAGES + 5)
    with pytest.raises(ValueError, match=f"maximum of {MAX_NOTE_PAGES} pages"):
        build_note("Page Bomb", page_bomb)


def test_builders_strip_illegal_xml_control_characters() -> None:
    """ASCII control characters forbidden in XML 1.0 are stripped from EPUB and PDF."""
    dirty_md = "Line with\x00null and\x0cform-feed and\x07bell."
    epub_bytes = build_epub("Title\x00Bad", dirty_md, author="Ada\x0c")
    with zipfile.ZipFile(io.BytesIO(epub_bytes), "r") as zf:
        for xml_path in (
            "OEBPS/content.opf",
            "OEBPS/nav.xhtml",
            "OEBPS/content.xhtml",
        ):
            ET.fromstring(zf.read(xml_path))
        content = zf.read("OEBPS/content.xhtml").decode("utf-8")
        assert "\x00" not in content
        assert "\x0c" not in content
        assert "\x07" not in content

    pdf_bytes = build_pdf("Title\x00Bad", dirty_md, author="Ada\x0c")
    assert pdf_bytes.startswith(b"%PDF-")


def test_build_pdf_handles_ragged_tables_nested_lists_and_multi_paragraph_quotes() -> (
    None
):
    """Ragged tables, nested lists, and multi-paragraph blockquotes render without crashing."""
    edge_md = """\
> First quoted paragraph.
>
> Second quoted paragraph.

- Parent bullet
  - Nested bullet A
  - Nested bullet B
- Next parent

| A | B | C |
| - | - | - |
| 1 | 2 |
| 3 | 4 | 5 |
"""
    pdf_bytes = build_pdf("Edge Cases", edge_md)
    assert pdf_bytes.startswith(b"%PDF-")
    assert b"%%EOF" in pdf_bytes


def test_build_epub_and_pdf_support_explicit_pagebreak_comment() -> None:
    """Standalone `<!-- pagebreak -->` inserts page breaks in EPUB/PDF but not inside code fences."""
    md = (
        "Page one.\n\n"
        "<!-- pagebreak -->\n\n"
        "Page two.\n\n"
        "```md\n"
        "<!-- pagebreak -->\n"
        "```\n"
    )
    epub_bytes = build_epub("Paged", md)
    with zipfile.ZipFile(io.BytesIO(epub_bytes), "r") as zf:
        content = zf.read("OEBPS/content.xhtml").decode("utf-8")
        css = zf.read("OEBPS/style.css").decode("utf-8")
        ET.fromstring(content)
        assert content.count('class="page-break"') == 1
        assert "&lt;!-- pagebreak --&gt;" in content
        assert ".page-break" in css

    pdf_bytes = build_pdf("Paged", md)
    assert pdf_bytes.startswith(b"%PDF-")
    # ReportLab writes `/Count 2` in the Pages dictionary for a 2-page PDF.
    assert b"/Count 2" in pdf_bytes


def test_build_epub_round_trips_through_read_epub_metadata() -> None:
    """EPUBs rendered from Markdown by `build_epub` parse cleanly via `read_epub_metadata`."""
    epub_bytes = build_epub("My Brief & Notes", _SAMPLE_MARKDOWN, author="Ada")
    metadata = read_epub_metadata(epub_bytes)
    assert metadata.version == "3.0"
    assert metadata.title == "My Brief & Notes"
    assert [c.name for c in metadata.creators] == ["Ada"]
    assert [t.title for t in metadata.toc] == ["Overview & Goals"]
    assert len(metadata.spine) == 1
    assert metadata.spine[0].text_length > 0


@pytest.mark.parametrize(
    ("background", "expected_style"),
    [
        (BackgroundStyle.WHITE, "user_stylized"),
        (BackgroundStyle.GRID, "style_5mm_grid"),
    ],
)
def test_append_markdown_to_note_preserves_existing_pages_and_appends(
    background: BackgroundStyle, expected_style: str
) -> None:
    """`append_markdown_to_note` keeps original `PAGEID`s intact and appends new pages."""
    base_bytes = build_note("Journal", "# Day 1\n\nFirst entry.\n")
    base_nb = load_notebook(io.BytesIO(base_bytes))
    assert base_nb.total_pages == 1
    original_page_id = base_nb.pages[0].page_id

    updated_bytes, pages_added, total_pages = append_markdown_to_note(
        base_bytes,
        "# Day 2\n\nSecond entry.\n\n<!-- pagebreak -->\n\n# Day 3\n\nThird entry.\n",
        background=background,
    )

    assert pages_added == 2
    assert total_pages == 3
    updated_nb = load_notebook(io.BytesIO(updated_bytes))
    assert updated_nb.total_pages == 3
    assert updated_nb.pages[0].page_id == original_page_id
    assert updated_nb.pages[0].layer(4).content == base_nb.pages[0].layer(4).content
    assert [page.style for page in updated_nb.pages[1:]] == [expected_style] * 2
    if expected_style == "style_5mm_grid":
        assert updated_nb.pages[1].layer_visibility["LAYER1"]
        assert updated_nb.pages[1].layer(1).content
        assert updated_nb.pages[1].layer(0).content == base_nb.pages[0].layer(0).content


@pytest.mark.parametrize(
    ("equipment", "horizontal", "expected"),
    [("N6", False, "style_5mm_grid"), ("N5", True, "style_5mm_grid_a5x2")],
)
def test_append_matches_last_page_builtin_template(
    equipment: str, horizontal: bool, expected: str
) -> None:
    author = NotebookAuthor(equipment=equipment)
    author.add_page(background=BackgroundStyle.DOTS)
    author.add_page(background=BackgroundStyle.GRID, horizontal=horizontal)

    updated_bytes, _, _ = append_markdown_to_note(
        author.to_bytes(), "# Agenda\n\nPlan the day.", background="match"
    )

    assert load_notebook(io.BytesIO(updated_bytes)).pages[-1].style == expected


def test_append_match_falls_back_to_white_for_custom_template() -> None:
    base_bytes = build_note("Journal", "# Day 1\n\nHello.")
    updated_bytes, _, _ = append_markdown_to_note(
        base_bytes, "# Day 2", background="match"
    )

    assert load_notebook(io.BytesIO(updated_bytes)).pages[-1].style == "user_stylized"


@pytest.mark.parametrize("style", [RenderStyle.HANDWRITING, RenderStyle.ARCHITECT])
def test_build_note_draws_ink_over_builtin_paper(style: RenderStyle) -> None:
    data = build_note(
        "Agenda", "Plan the day.", background=BackgroundStyle.RULED, style=style
    )
    page = load_notebook(io.BytesIO(data)).pages[0]

    assert page.style == "style_8mm_ruled_line"
    assert page.layer(0).content
    assert not page.layer(1).content


def test_append_markdown_to_note_rejects_empty_markdown() -> None:
    """Blank Markdown raises `ValueError`."""
    base_bytes = build_note("Journal", "# Day 1\n\nHello.\n")
    with pytest.raises(ValueError, match="non-empty"):
        append_markdown_to_note(base_bytes, "   \n")


def test_append_markdown_to_note_rejects_corrupt_note_bytes() -> None:
    """Invalid `.note` bytes raise `ValueError`."""
    with pytest.raises(ValueError, match="Unable to parse"):
        append_markdown_to_note(b"not-a-note-file", "# Day 2\n")

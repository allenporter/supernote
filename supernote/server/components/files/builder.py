"""Pure-Python e-ink document builder converting Markdown to EPUB 3, PDF, and `.note`.

Generates distraction-free, e-ink-friendly `.epub`, `.pdf`, and `.note` documents
from Markdown without requiring native browser or LaTeX dependencies:

- **EPUB 3** (`build_epub`): packages well-formed XHTML, an e-ink stylesheet,
  and an auto-generated heading table of contents (`nav.xhtml`) into a valid
  EPUB 3 archive using stdlib `zipfile`.
- **PDF** (`build_pdf`): walks the same normalized XHTML tree and renders
  paginated flowables with `reportlab` sized for e-ink tablets.
- **Supernote `.note`** (`build_note`): renders Markdown onto a `BGLAYER`
  stationery template by default via `supernote.notebook.author.create_notebook`
  with automatic heading TOC entries and `#keyword` extraction.

Markdown & Page Break Syntax
----------------------------
- **Standard Markdown** (headings `#`–`######`, bold/italic/strikethrough,
  inline code, fenced code blocks, lists, blockquotes, tables, and links) is
  supported across all three rendered formats.
- **Explicit page breaks**: place `<!-- pagebreak -->` on its own line (outside
  fenced code blocks) to force a page break in `epub`, `pdf`, and `note`.
- **Horizontal rules vs. page breaks**:
  - In `epub` and `pdf`, `---` renders as a horizontal rule (`<hr/>`).
  - In `note`, `---` and `===` act as explicit page breaks, while `***` and
    `___` draw a horizontal rule (matching `supernote.notebook.renderer`).
"""

from __future__ import annotations

import io
import re
import xml.etree.ElementTree as ET
import zlib
from dataclasses import dataclass
from enum import StrEnum
from html.parser import HTMLParser
from typing import Literal
from xml.sax.saxutils import escape as xml_escape

import markdown2
from reportlab.lib import colors
from reportlab.lib.pagesizes import A5
from reportlab.lib.styles import ParagraphStyle, StyleSheet1, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import (
    Flowable,
    HRFlowable,
    PageBreak,
    Paragraph,
    Preformatted,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

from supernote.epub import EPUB_MEDIA_TYPE, build_epub_archive
from supernote.notebook import load
from supernote.notebook.author import NotebookAuthor, create_notebook
from supernote.notebook.exceptions import SupernoteLibException
from supernote.notebook.renderer import BackgroundStyle, RenderStyle, get_pagestyle_name

__all__ = [
    "MAX_NOTE_PAGES",
    "BuiltDocument",
    "DocumentFormat",
    "append_markdown_to_note",
    "build_document",
    "build_epub",
    "build_note",
    "build_pdf",
    "sanitize_filename",
]

MAX_NOTE_PAGES = 50
_PDF_MEDIA_TYPE = "application/pdf"
_NOTE_MEDIA_TYPE = "application/octet-stream"
_LEADING_HEADING_RE = re.compile(r"^\s*#{1,6}[ \t]+\S")
_PAGEBREAK_LINE_RE = re.compile(r"^[ \t]*<!--\s*pagebreak\s*-->[ \t]*$", re.IGNORECASE)
_FENCE_LINE_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})")
_PDF_MARGIN = 14 * mm
_PDF_CONTENT_WIDTH = A5[0] - (2 * _PDF_MARGIN)
_PDF_MAX_CODE_LINE_CHARS = 65
_PDF_LIST_BASE_INDENT = 14
_MAX_FILENAME_STEM_LEN = 120
_SAFE_FILENAME_RE = re.compile(r"[^\w\s.\-()]+", re.UNICODE)
_WHITESPACE_RE = re.compile(r"\s+")
_XML_ILLEGAL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_VOID_HTML_TAGS = frozenset({"br", "hr"})
_ALLOWED_TAGS = frozenset(
    {
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "p",
        "br",
        "hr",
        "strong",
        "b",
        "em",
        "i",
        "s",
        "del",
        "code",
        "pre",
        "blockquote",
        "ul",
        "ol",
        "li",
        "a",
        "table",
        "thead",
        "tbody",
        "tr",
        "th",
        "td",
        "div",
        "span",
    }
)
_SAFE_LINK_SCHEMES = ("http://", "https://", "mailto:")

_EINK_CSS = """\
body {
  font-family: Georgia, "Times New Roman", serif;
  color: #000000;
  background-color: #ffffff;
  line-height: 1.55;
  margin: 1.2em;
}
h1, h2, h3, h4, h5, h6 {
  font-family: -apple-system, Helvetica, Arial, sans-serif;
  line-height: 1.25;
  margin-top: 1.2em;
  margin-bottom: 0.4em;
  page-break-after: avoid;
}
h1 { font-size: 1.6em; border-bottom: 1px solid #444444; padding-bottom: 0.2em; }
h2 { font-size: 1.3em; }
h3 { font-size: 1.1em; }
p { margin: 0.6em 0; }
blockquote {
  margin: 0.8em 0;
  padding: 0.2em 0.9em;
  border-left: 3px solid #555555;
  color: #222222;
}
pre {
  font-family: "Courier New", Courier, monospace;
  font-size: 0.85em;
  background-color: #f2f2f2;
  padding: 0.6em 0.8em;
  white-space: pre-wrap;
  word-wrap: break-word;
}
code {
  font-family: "Courier New", Courier, monospace;
  font-size: 0.9em;
}
table {
  border-collapse: collapse;
  width: 100%;
  margin: 0.8em 0;
}
th, td {
  border: 1px solid #555555;
  padding: 0.35em 0.5em;
  text-align: left;
}
th { background-color: #eaeaea; font-weight: bold; }
hr { border: none; border-top: 1px solid #666666; margin: 1.2em 0; }
a { color: #000000; text-decoration: underline; }
.page-break { page-break-before: always; break-before: page; }
"""


class DocumentFormat(StrEnum):
    """Supported output formats for the e-ink Markdown document builder."""

    EPUB = "epub"
    PDF = "pdf"
    NOTE = "note"


@dataclass(frozen=True)
class BuiltDocument:
    """Rendered document bytes paired with a sanitized filename and MIME type."""

    content: bytes
    """Raw binary bytes of the generated `.epub`, `.pdf`, or `.note` document."""

    file_name: str
    """Sanitized single-segment filename including extension (e.g. `Brief.epub`)."""

    media_type: str
    """MIME media type (`application/epub+zip`, `application/pdf`, or `application/octet-stream`)."""


def _strip_xml_illegal_chars(text: str) -> str:
    """Remove ASCII control characters forbidden in XML 1.0 documents."""
    return _XML_ILLEGAL_CHARS_RE.sub("", text)


def _normalize_metadata(title: str, author: str | None) -> tuple[str, str]:
    """Strip illegal XML control characters and apply fallback title/author."""
    doc_title = _strip_xml_illegal_chars(title).strip() or "Untitled"
    doc_author = _strip_xml_illegal_chars(author or "Supernote").strip() or "Supernote"
    return doc_title, doc_author


def sanitize_filename(title: str, extension: str) -> str:
    """Convert a document title into a safe single-segment filename with `extension`."""
    cleaned = _SAFE_FILENAME_RE.sub("", _strip_xml_illegal_chars(title).strip())
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip(" .")
    stem = cleaned[:_MAX_FILENAME_STEM_LEN].rstrip(" .") or "Untitled"
    ext = extension.lstrip(".").lower()
    return f"{stem}.{ext}"


class _HtmlToXhtmlTreeBuilder(HTMLParser):
    """Parse HTML fragments into a strictly well-formed, sanitized `ElementTree`."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = ET.Element("div")
        self._stack: list[ET.Element] = [self.root]
        self._pre_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag not in _ALLOWED_TAGS:
            return
        # Flatten syntax-highlighter spans inside <pre> into plain text for clean e-ink output.
        if self._pre_depth > 0 and tag in ("span", "code"):
            return
        clean_attrs: dict[str, str] = {}
        if tag == "a":
            for key, val in attrs:
                if (
                    key.lower() == "href"
                    and val
                    and val.strip().lower().startswith(_SAFE_LINK_SCHEMES)
                ):
                    clean_attrs["href"] = val.strip()
        elem = ET.SubElement(self._stack[-1], tag, clean_attrs)
        if tag not in _VOID_HTML_TAGS:
            self._stack.append(elem)
            if tag == "pre":
                self._pre_depth += 1

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag not in _ALLOWED_TAGS or tag in _VOID_HTML_TAGS:
            return
        if self._pre_depth > 0 and tag in ("span", "code"):
            return
        for idx in range(len(self._stack) - 1, 0, -1):
            if self._stack[idx].tag == tag:
                if tag == "pre":
                    self._pre_depth = max(0, self._pre_depth - 1)
                del self._stack[idx:]
                break

    def handle_data(self, data: str) -> None:
        parent = self._stack[-1]
        if len(parent) == 0:
            parent.text = (parent.text or "") + data
        else:
            last = parent[-1]
            last.tail = (last.tail or "") + data


def _split_markdown_pagebreaks(markdown: str) -> list[str]:
    """Split Markdown on standalone `<!-- pagebreak -->` lines outside fenced code blocks."""
    sections: list[str] = []
    current: list[str] = []
    in_fence = False
    fence_char = ""
    for line in markdown.splitlines():
        if fence_match := _FENCE_LINE_RE.match(line):
            marker = fence_match.group(1)[0]
            if not in_fence:
                in_fence = True
                fence_char = marker
            elif marker == fence_char:
                in_fence = False
                fence_char = ""
        if not in_fence and _PAGEBREAK_LINE_RE.match(line):
            sections.append("\n".join(current))
            current = []
        else:
            current.append(line)
    sections.append("\n".join(current))
    return sections


def _markdown_to_xhtml_tree(markdown: str) -> ET.Element:
    """Convert Markdown text into a sanitized, well-formed XHTML `<div>` element."""
    cleaned = _strip_xml_illegal_chars(markdown)
    sections = _split_markdown_pagebreaks(cleaned)
    root = ET.Element("div")
    for idx, section in enumerate(sections):
        if idx > 0:
            ET.SubElement(root, "div", {"class": "page-break"})
        if not section.strip():
            continue
        raw_html = markdown2.markdown(
            section,
            extras=["fenced-code-blocks", "tables", "strike", "cuddled-lists"],
            safe_mode="escape",
        )
        builder = _HtmlToXhtmlTreeBuilder()
        builder.feed(str(raw_html))
        builder.close()
        for child in builder.root:
            root.append(child)
    return root


def _assign_heading_ids(body: ET.Element) -> list[tuple[str, str]]:
    """Assign anchor IDs to `h1`–`h3` elements and return `(anchor_id, text)` pairs."""
    toc: list[tuple[str, str]] = []
    for elem in body.iter():
        if elem.tag in ("h1", "h2", "h3"):
            heading_text = "".join(elem.itertext()).strip()
            if not heading_text:
                continue
            anchor = f"sec-{len(toc) + 1}"
            elem.set("id", anchor)
            toc.append((anchor, heading_text))
    return toc


def build_epub(title: str, markdown: str, *, author: str | None = None) -> bytes:
    """Build a valid EPUB 3 archive from Markdown text."""
    doc_title, doc_author = _normalize_metadata(title, author)
    body_tree = _markdown_to_xhtml_tree(markdown)
    toc_entries = _assign_heading_ids(body_tree)
    body_xhtml = ET.tostring(body_tree, encoding="unicode", method="xml")
    return build_epub_archive(
        doc_title,
        body_xhtml,
        author=doc_author,
        css=_EINK_CSS,
        toc_entries=toc_entries,
    )


def _inline_to_rml(elem: ET.Element) -> str:
    """Serialize an XHTML element's inline children into ReportLab Paragraph markup."""
    parts: list[str] = []
    if elem.text:
        parts.append(xml_escape(elem.text))
    for child in elem:
        inner = _inline_to_rml(child)
        tag = child.tag
        if tag in ("strong", "b"):
            parts.append(f"<b>{inner}</b>")
        elif tag in ("em", "i"):
            parts.append(f"<i>{inner}</i>")
        elif tag in ("s", "del"):
            parts.append(f"<strike>{inner}</strike>")
        elif tag == "code":
            parts.append(f'<font name="Courier">{inner}</font>')
        elif tag == "br":
            parts.append("<br/>")
        elif tag == "a" and (href := child.get("href")):
            safe_href = xml_escape(href, {'"': "&quot;"})
            parts.append(f'<u><a href="{safe_href}">{inner}</a></u>')
        else:
            parts.append(inner)
        if child.tail:
            parts.append(xml_escape(child.tail))
    return "".join(parts)


def _pdf_styles() -> dict[str, ParagraphStyle]:
    """Create clean e-ink paragraph styles for ReportLab PDF generation."""
    base: StyleSheet1 = getSampleStyleSheet()
    return {
        "title": ParagraphStyle(
            "EinkTitle",
            parent=base["Heading1"],
            fontName="Helvetica-Bold",
            fontSize=16,
            leading=20,
            spaceAfter=10,
            textColor=colors.black,
        ),
        "h1": ParagraphStyle(
            "EinkH1",
            parent=base["Heading1"],
            fontName="Helvetica-Bold",
            fontSize=14,
            leading=18,
            spaceBefore=10,
            spaceAfter=5,
            textColor=colors.black,
        ),
        "h2": ParagraphStyle(
            "EinkH2",
            parent=base["Heading2"],
            fontName="Helvetica-Bold",
            fontSize=12,
            leading=16,
            spaceBefore=8,
            spaceAfter=4,
            textColor=colors.black,
        ),
        "h3": ParagraphStyle(
            "EinkH3",
            parent=base["Heading3"],
            fontName="Helvetica-Bold",
            fontSize=10.5,
            leading=14,
            spaceBefore=6,
            spaceAfter=3,
            textColor=colors.black,
        ),
        "body": ParagraphStyle(
            "EinkBody",
            parent=base["Normal"],
            fontName="Times-Roman",
            fontSize=10,
            leading=14.5,
            spaceAfter=6,
            textColor=colors.black,
        ),
        "quote": ParagraphStyle(
            "EinkQuote",
            parent=base["Normal"],
            fontName="Times-Italic",
            fontSize=9.5,
            leading=13.5,
            leftIndent=14,
            spaceAfter=6,
            textColor=colors.HexColor("#222222"),
        ),
        "list_item": ParagraphStyle(
            "EinkListItem",
            parent=base["Normal"],
            fontName="Times-Roman",
            fontSize=10,
            leading=14,
            leftIndent=14,
            firstLineIndent=-8,
            spaceAfter=3,
            textColor=colors.black,
        ),
        "code": ParagraphStyle(
            "EinkCode",
            parent=base["Code"],
            fontName="Courier",
            fontSize=8.5,
            leading=11.5,
            leftIndent=8,
            spaceBefore=4,
            spaceAfter=6,
            backColor=colors.HexColor("#F2F2F2"),
            textColor=colors.black,
        ),
    }


def _append_list_items(
    list_elem: ET.Element,
    flowables: list[Flowable],
    styles: dict[str, ParagraphStyle],
    *,
    depth: int = 0,
) -> None:
    """Render `ul`/`ol` items and nested sublists with depth-based indentation."""
    item_style = (
        styles["list_item"]
        if depth == 0
        else ParagraphStyle(
            f"EinkListItemD{depth}",
            parent=styles["list_item"],
            leftIndent=_PDF_LIST_BASE_INDENT + (12 * depth),
        )
    )
    for idx, item in enumerate(list_elem.findall("li"), start=1):
        prefix = f"{idx}. " if list_elem.tag == "ol" else "• "
        nested_lists = [c for c in item if c.tag in ("ul", "ol")]
        # Serialize only non-list children for the item's own line.
        inline_copy = ET.Element("li")
        inline_copy.text = item.text
        for child in item:
            if child.tag not in ("ul", "ol"):
                inline_copy.append(child)
        line_text = _inline_to_rml(inline_copy).strip()
        if line_text:
            flowables.append(Paragraph(f"{prefix}{line_text}", item_style))
        for nested in nested_lists:
            _append_list_items(nested, flowables, styles, depth=depth + 1)


def _append_pdf_flowables(
    container: ET.Element,
    flowables: list[Flowable],
    styles: dict[str, ParagraphStyle],
) -> None:
    """Recursively convert XHTML block elements into ReportLab flowables."""
    for elem in container:
        tag = elem.tag
        if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            style_key = tag if tag in styles else "h3"
            flowables.append(Paragraph(_inline_to_rml(elem), styles[style_key]))
        elif tag == "p":
            flowables.append(Paragraph(_inline_to_rml(elem), styles["body"]))
        elif tag == "blockquote":
            paragraphs = elem.findall("p")
            if paragraphs:
                for p in paragraphs:
                    text = _inline_to_rml(p).strip()
                    if text:
                        flowables.append(Paragraph(text, styles["quote"]))
            else:
                text = _inline_to_rml(elem).strip()
                if text:
                    flowables.append(Paragraph(text, styles["quote"]))
        elif tag in ("ul", "ol"):
            _append_list_items(elem, flowables, styles)
            flowables.append(Spacer(1, 3))
        elif tag == "pre":
            code_text = "".join(elem.itertext()).rstrip("\n")
            flowables.append(
                Preformatted(
                    code_text, styles["code"], maxLineLength=_PDF_MAX_CODE_LINE_CHARS
                )
            )
        elif tag == "hr":
            flowables.append(
                HRFlowable(
                    width="100%",
                    thickness=0.6,
                    color=colors.HexColor("#666666"),
                    spaceBefore=6,
                    spaceAfter=6,
                )
            )
        elif tag == "table":
            rows: list[list[Paragraph]] = []
            for tr in elem.iter("tr"):
                row = [
                    Paragraph(_inline_to_rml(cell), styles["body"])
                    for cell in tr
                    if cell.tag in ("th", "td")
                ]
                if row:
                    rows.append(row)
            if rows:
                num_cols = max(len(r) for r in rows)
                padded_rows = [
                    r + [Paragraph("", styles["body"])] * (num_cols - len(r))
                    for r in rows
                ]
                col_widths = [_PDF_CONTENT_WIDTH / num_cols] * num_cols
                table = Table(padded_rows, colWidths=col_widths, hAlign="LEFT")
                table.setStyle(
                    TableStyle(
                        [
                            ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#555555")),
                            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#EAEAEA")),
                            ("VALIGN", (0, 0), (-1, -1), "TOP"),
                            ("TOPPADDING", (0, 0), (-1, -1), 4),
                            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
                        ]
                    )
                )
                flowables.append(table)
                flowables.append(Spacer(1, 6))
        elif tag == "div":
            if elem.get("class") == "page-break":
                flowables.append(PageBreak())
            else:
                _append_pdf_flowables(elem, flowables, styles)


def build_pdf(title: str, markdown: str, *, author: str | None = None) -> bytes:
    """Build an e-ink-friendly A5 PDF document from Markdown text."""
    doc_title, doc_author = _normalize_metadata(title, author)
    body_tree = _markdown_to_xhtml_tree(markdown)
    styles = _pdf_styles()

    flowables: list[Flowable] = [
        Paragraph(xml_escape(doc_title), styles["title"]),
        HRFlowable(
            width="100%",
            thickness=0.8,
            color=colors.HexColor("#444444"),
            spaceAfter=8,
        ),
    ]
    _append_pdf_flowables(body_tree, flowables, styles)

    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=A5,
        leftMargin=_PDF_MARGIN,
        rightMargin=_PDF_MARGIN,
        topMargin=_PDF_MARGIN,
        bottomMargin=_PDF_MARGIN,
        title=doc_title,
        author=doc_author,
    )
    doc.build(flowables)
    return buf.getvalue()


def _note_markdown_layer(style: RenderStyle, background: BackgroundStyle) -> str | None:
    # Keep the native paper on BGLAYER and MAINLAYER free for pen strokes.
    if style == RenderStyle.STYLIZED and background != BackgroundStyle.WHITE:
        return "LAYER1"
    return None


def _match_note_background(page_style: str | None) -> BackgroundStyle:
    template = (page_style or "").removeprefix("style_h_").removeprefix("style_")
    template = template.removesuffix("_a5x2")
    for background in BackgroundStyle:
        if template == get_pagestyle_name(background).removeprefix("style_"):
            return background
    return BackgroundStyle.WHITE


def build_note(
    title: str,
    markdown: str,
    *,
    background: BackgroundStyle = BackgroundStyle.WHITE,
    style: RenderStyle = RenderStyle.STYLIZED,
) -> bytes:
    """Build an editable Supernote `.note` notebook from Markdown text.

    Generates automatic TOC entries and extracts `#keyword` tokens. Prepends
    `# {title}` when `markdown` does not already start with a Markdown heading.
    """
    doc_title, _ = _normalize_metadata(title, None)
    heading_title = _WHITESPACE_RE.sub(" ", doc_title)
    cleaned_markdown = _strip_xml_illegal_chars(markdown)
    if _LEADING_HEADING_RE.match(cleaned_markdown):
        body = cleaned_markdown
    else:
        body = f"# {heading_title}\n\n{cleaned_markdown}"
    return create_notebook(
        body,
        style=style,
        background=background,
        layer=_note_markdown_layer(style, background),
        auto_toc=True,
        extract_keywords=True,
        max_pages=MAX_NOTE_PAGES,
    )


def append_markdown_to_note(
    existing_bytes: bytes,
    markdown: str,
    *,
    max_pages: int = MAX_NOTE_PAGES,
    background: BackgroundStyle | Literal["match"] = BackgroundStyle.WHITE,
    style: RenderStyle = RenderStyle.STYLIZED,
) -> tuple[bytes, int, int]:
    """Append Markdown-rendered page(s) to an existing `.note` binary stream.

    Preserves all existing pages' `PAGEID`, `TOTALPATH` vector strokes, recognition
    payloads, titles, keywords, and links via `NotebookAuthor.from_notebook()`.

    Returns:
        `(updated_bytes, pages_added, total_pages)`.
    """
    cleaned_markdown = _strip_xml_illegal_chars(markdown)
    if not cleaned_markdown.strip():
        raise ValueError("content must be non-empty.")
    try:
        notebook = load(io.BytesIO(existing_bytes))
        before_pages = notebook.total_pages
        if background == "match":
            last_style = notebook.page(before_pages - 1).style if before_pages else None
            background = _match_note_background(last_style)
        author = NotebookAuthor.from_notebook(notebook)
        added = author.add_markdown(
            cleaned_markdown,
            style=style,
            background=background,
            layer=_note_markdown_layer(style, background),
            auto_toc=True,
            extract_keywords=True,
            max_pages=max_pages,
        )
        updated_bytes = author.to_bytes()
    except (SupernoteLibException, OSError, EOFError, zlib.error) as err:
        raise ValueError(f"Unable to parse or update notebook: {err}") from err
    pages_added = len(added)
    return updated_bytes, pages_added, before_pages + pages_added


def build_document(
    title: str,
    markdown: str,
    *,
    fmt: DocumentFormat = DocumentFormat.EPUB,
    author: str | None = None,
    background: BackgroundStyle = BackgroundStyle.WHITE,
    style: RenderStyle = RenderStyle.STYLIZED,
) -> BuiltDocument:
    """Render Markdown into an e-ink-formatted `.epub`, `.pdf`, or `.note` `BuiltDocument`."""
    if fmt == DocumentFormat.EPUB:
        return BuiltDocument(
            content=build_epub(title, markdown, author=author),
            file_name=sanitize_filename(title, "epub"),
            media_type=EPUB_MEDIA_TYPE,
        )
    if fmt == DocumentFormat.PDF:
        return BuiltDocument(
            content=build_pdf(title, markdown, author=author),
            file_name=sanitize_filename(title, "pdf"),
            media_type=_PDF_MEDIA_TYPE,
        )
    if fmt == DocumentFormat.NOTE:
        return BuiltDocument(
            content=build_note(title, markdown, background=background, style=style),
            file_name=sanitize_filename(title, "note"),
            media_type=_NOTE_MEDIA_TYPE,
        )
    raise ValueError(f"Unsupported document format: {fmt!r}")

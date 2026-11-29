"""Pure-Python EPUB 3 archive writer (stdlib only).

Packages well-formed XHTML body content, a stylesheet, and a navigation TOC
(`nav.xhtml`) into a spec-compliant EPUB 3 zip archive with an uncompressed
leading `mimetype` entry.
"""

from __future__ import annotations

import datetime
import io
import uuid
import zipfile
from collections.abc import Sequence
from xml.sax.saxutils import escape as xml_escape

__all__ = [
    "EPUB_MEDIA_TYPE",
    "build_epub_archive",
]

EPUB_MEDIA_TYPE = "application/epub+zip"


def build_epub_archive(
    title: str,
    body_xhtml: str,
    *,
    author: str = "Supernote",
    css: str = "",
    toc_entries: Sequence[tuple[str, str]] = (),
    language: str = "en",
) -> bytes:
    """Package sanitized XHTML body content into a valid EPUB 3 zip archive.

    Args:
        title: Document title embedded in `dc:title`, `<title>`, and the opening `<h1>`.
        body_xhtml: Well-formed XHTML fragment inserted inside `<body>` after `<h1>`.
        author: Creator name embedded in `dc:creator`.
        css: Optional stylesheet written to `OEBPS/style.css`.
        toc_entries: Ordered `(anchor_id, label)` pairs linked from `OEBPS/nav.xhtml`.
        language: BCP 47 language code embedded in `xml:lang` and `dc:language`.
    """
    book_id = f"urn:uuid:{uuid.uuid4()}"
    modified = datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    escaped_title = xml_escape(title)
    escaped_author = xml_escape(author)
    escaped_lang = xml_escape(language, {'"': "&quot;"})

    content_xhtml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<!DOCTYPE html>\n"
        f'<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="{escaped_lang}">\n'
        "<head>\n"
        f"  <title>{escaped_title}</title>\n"
        '  <link rel="stylesheet" type="text/css" href="style.css"/>\n'
        "</head>\n"
        "<body>\n"
        f"  <h1>{escaped_title}</h1>\n"
        f"  {body_xhtml}\n"
        "</body>\n"
        "</html>\n"
    )

    if toc_entries:
        nav_items = "\n".join(
            f'      <li><a href="content.xhtml#{xml_escape(anchor, {chr(34): "&quot;"})}">{xml_escape(text)}</a></li>'
            for anchor, text in toc_entries
        )
    else:
        nav_items = f'      <li><a href="content.xhtml">{escaped_title}</a></li>'

    nav_xhtml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<!DOCTYPE html>\n"
        '<html xmlns="http://www.w3.org/1999/xhtml" '
        f'xmlns:epub="http://www.idpf.org/2007/ops" xml:lang="{escaped_lang}">\n'
        "<head>\n"
        f"  <title>{escaped_title}</title>\n"
        "</head>\n"
        "<body>\n"
        '  <nav epub:type="toc" id="toc">\n'
        "    <h1>Contents</h1>\n"
        "    <ol>\n"
        f"{nav_items}\n"
        "    </ol>\n"
        "  </nav>\n"
        "</body>\n"
        "</html>\n"
    )

    container_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<container version="1.0" '
        'xmlns="urn:oasis:names:tc:opendocument:xmlns:container">\n'
        "  <rootfiles>\n"
        '    <rootfile full-path="OEBPS/content.opf" '
        'media-type="application/oebps-package+xml"/>\n'
        "  </rootfiles>\n"
        "</container>\n"
    )

    content_opf = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<package xmlns="http://www.idpf.org/2007/opf" '
        'unique-identifier="bookid" version="3.0">\n'
        '  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">\n'
        f'    <dc:identifier id="bookid">{book_id}</dc:identifier>\n'
        f"    <dc:title>{escaped_title}</dc:title>\n"
        f"    <dc:creator>{escaped_author}</dc:creator>\n"
        f"    <dc:language>{xml_escape(language)}</dc:language>\n"
        f'    <meta property="dcterms:modified">{modified}</meta>\n'
        "  </metadata>\n"
        "  <manifest>\n"
        '    <item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" '
        'properties="nav"/>\n'
        '    <item id="content" href="content.xhtml" '
        'media-type="application/xhtml+xml"/>\n'
        '    <item id="css" href="style.css" media-type="text/css"/>\n'
        "  </manifest>\n"
        "  <spine>\n"
        '    <itemref idref="content"/>\n'
        "  </spine>\n"
        "</package>\n"
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        # EPUB 3 requires `mimetype` as the first entry, stored uncompressed.
        zf.writestr("mimetype", EPUB_MEDIA_TYPE, compress_type=zipfile.ZIP_STORED)
        zf.writestr(
            "META-INF/container.xml", container_xml, compress_type=zipfile.ZIP_DEFLATED
        )
        zf.writestr(
            "OEBPS/content.opf", content_opf, compress_type=zipfile.ZIP_DEFLATED
        )
        zf.writestr("OEBPS/nav.xhtml", nav_xhtml, compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr("OEBPS/style.css", css, compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr(
            "OEBPS/content.xhtml", content_xhtml, compress_type=zipfile.ZIP_DEFLATED
        )
    return buf.getvalue()

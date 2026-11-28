"""Tests for EPUB spine/TOC extraction."""

import io
import zipfile

import pytest

from supernote.server.utils.epub import read_epub_spine

_NCX = """<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/"><navMap>
<navPoint><navLabel><text>Part One</text></navLabel><content src="text/a.html"/></navPoint>
<navPoint><navLabel><text>1. Chapter</text></navLabel><content src="text/c.html#x"/></navPoint>
</navMap></ncx>"""

_NAV = """<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops"><body>
<nav epub:type="toc"><ol><li><a href="a.html">Part One</a></li>
<li><a href="c.html#x">1. Chapter</a></li></ol></nav></body></html>"""


def make_epub(nav: bool) -> bytes:
    toc_item = (
        '<item id="nav" href="text/nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
        if nav
        else '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>'
    )
    opf = f"""<package xmlns="http://www.idpf.org/2007/opf"><manifest>
<item id="a" href="text/a.html" media-type="application/xhtml+xml"/>
<item id="b" href="text/a_split_001.html" media-type="application/xhtml+xml"/>
<item id="c" href="text/c.html" media-type="application/xhtml+xml"/>
{toc_item}</manifest>
<spine toc="ncx"><itemref idref="a"/><itemref idref="b"/><itemref idref="c"/></spine></package>"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "META-INF/container.xml",
            '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
            '<rootfile full-path="OEBPS/content.opf"/></rootfiles></container>',
        )
        zf.writestr("OEBPS/content.opf", opf)
        zf.writestr("OEBPS/toc.ncx", _NCX)
        zf.writestr("OEBPS/text/nav.xhtml", _NAV)
        zf.writestr(
            "OEBPS/text/a.html",
            "<html><head><title>x</title></head><body>Part</body></html>",
        )
        zf.writestr(
            "OEBPS/text/a_split_001.html",
            "<html><body><p>Intro</p>\n<p>text</p></body></html>",
        )
        zf.writestr(
            "OEBPS/text/c.html",
            "<html><body><style>p{}</style><h1>1.  Chapter</h1></body></html>",
        )
    return buf.getvalue()


@pytest.mark.parametrize("nav", [False, True])
def test_read_epub_spine_inherits_titles(nav: bool) -> None:
    spine = read_epub_spine(make_epub(nav))
    assert [(s.spine_index, s.href, s.title, s.text_length) for s in spine] == [
        (0, "text/a.html", "Part One", 4),
        (1, "text/a_split_001.html", "Part One", 10),
        (2, "text/c.html", "1. Chapter", 10),
    ]

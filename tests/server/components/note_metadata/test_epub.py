"""Tests for EPUB package metadata, spine and navigation extraction."""

import io
import zipfile
from unittest.mock import patch

import pytest

from supernote.models.extended import (
    EpubCreatorVO,
    EpubIdentifierVO,
    EpubNavItemVO,
    EpubSpineItemVO,
    WebEpubMetadataVO,
)
from supernote.server.components.note_metadata import epub
from supernote.server.components.note_metadata.epub import read_epub_metadata

_NCX = """<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/"><navMap>
<navPoint><navLabel><text>Part One</text></navLabel><content src="text/a.html"/>
<navPoint><navLabel><text>1. Chapter</text></navLabel><content src="text/c.html#x"/></navPoint>
</navPoint></navMap>
<pageList><pageTarget><navLabel><text>1</text></navLabel><content src="text/a.html#p1"/></pageTarget></pageList>
</ncx>"""

_NAV = """<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops"><body>
<nav epub:type="toc"><ol><li><a href="a.html">Part One</a>
<ol><li><a href="c.html#x">1. Chapter</a></li></ol></li></ol></nav>
<nav epub:type="page-list"><ol><li><a href="a.html#p1">1</a></li></ol></nav>
<nav epub:type="landmarks"><ol><li><a epub:type="bodymatter" href="a.html">Start</a></li></ol></nav>
</body></html>"""

# EPUB3 metadata: `refines` metas, collection series, cover-image property.
_EPUB3_METADATA = """<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
<dc:title id="t2">A Subtitle</dc:title><meta refines="#t2" property="title-type">subtitle</meta>
<dc:title id="t1">Book</dc:title><meta refines="#t1" property="title-type">main</meta>
<dc:creator id="c1">Ann Author</dc:creator>
<meta refines="#c1" property="role" scheme="marc:relators">aut</meta>
<meta refines="#c1" property="file-as">Author, Ann</meta>
<dc:contributor>Ed Itor</dc:contributor>
<dc:identifier id="uid">urn:uuid:1234</dc:identifier>
<dc:identifier id="isbn">9780000000000</dc:identifier>
<meta refines="#isbn" property="identifier-type" scheme="onix:codelist5">15</meta>
<dc:language>en</dc:language><dc:publisher>Pub House</dc:publisher>
<dc:date>2021-03-04</dc:date><meta property="dcterms:modified">2022-01-01T00:00:00Z</meta>
<dc:description> A <b>bold</b> book. </dc:description>
<dc:subject>Business</dc:subject><dc:subject>Sales</dc:subject><dc:rights>All rights</dc:rights>
<meta property="belongs-to-collection" id="s1">Saga</meta>
<meta refines="#s1" property="collection-type">series</meta>
<meta refines="#s1" property="group-position">2</meta>
<meta property="rendition:layout">reflowable</meta>
</metadata>"""

# EPUB2 metadata: `opf:` attributes, Calibre series, `<meta name="cover">`.
_EPUB2_METADATA = """<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"
xmlns:opf="http://www.idpf.org/2007/opf">
<dc:title>Book</dc:title>
<dc:creator opf:role="aut" opf:file-as="Author, Ann">Ann Author</dc:creator>
<dc:contributor>Ed Itor</dc:contributor>
<dc:identifier id="uid" opf:scheme="uuid">urn:uuid:1234</dc:identifier>
<dc:identifier opf:scheme="ISBN">9780000000000</dc:identifier>
<dc:language>en</dc:language><dc:publisher>Pub House</dc:publisher>
<dc:date opf:event="modification">2022-01-01</dc:date>
<dc:date opf:event="publication">2021-03-04</dc:date>
<dc:description> A <b>bold</b> book. </dc:description>
<dc:subject>Business</dc:subject><dc:subject>Sales</dc:subject><dc:rights>All rights</dc:rights>
<meta name="calibre:series" content="Saga"/><meta name="calibre:series_index" content="2"/>
<meta name="cover" content="cover"/>
</metadata>"""


def make_epub(nav: bool) -> bytes:
    """Build a 3-item EPUB3 (`nav=True`) or EPUB2 (`nav=False`) book with full metadata."""
    toc_item = (
        '<item id="nav" href="text/nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
        if nav
        else '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>'
    )
    cover_props = ' properties="cover-image"' if nav else ""
    guide = (
        ""
        if nav
        else '<guide><reference type="text" title="Start" href="text/a.html"/></guide>'
    )
    opf = f"""<package xmlns="http://www.idpf.org/2007/opf" version="{"3.0" if nav else "2.0"}"
unique-identifier="uid">{_EPUB3_METADATA if nav else _EPUB2_METADATA}<manifest>
<item id="a" href="text/a.html" media-type="application/xhtml+xml"/>
<item id="b" href="text/a_split_001.html" media-type="application/xhtml+xml"/>
<item id="c" href="text/c.html" media-type="application/xhtml+xml"/>
<item id="cover" href="images/cover.jpg" media-type="image/jpeg"{cover_props}/>
{toc_item}</manifest>
<spine toc="ncx" page-progression-direction="ltr"><itemref idref="a"/><itemref idref="b"/>
<itemref idref="c"/></spine>{guide}</package>"""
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


@pytest.mark.parametrize("nav", [True, False])
def test_read_epub_metadata(nav: bool) -> None:
    """EPUB3 and EPUB2 forms of the same book yield the same metadata."""
    isbn_scheme = "15" if nav else "ISBN"
    assert read_epub_metadata(make_epub(nav)) == WebEpubMetadataVO(
        version="3.0" if nav else "2.0",
        title="Book",
        creators=[EpubCreatorVO(name="Ann Author", role="aut", file_as="Author, Ann")],
        contributors=[EpubCreatorVO(name="Ed Itor")],
        languages=["en"],
        identifiers=[
            EpubIdentifierVO(value="urn:uuid:1234", scheme=None if nav else "uuid"),
            EpubIdentifierVO(value="9780000000000", scheme=isbn_scheme),
        ],
        unique_identifier="urn:uuid:1234",
        publisher="Pub House",
        published="2021-03-04",
        modified="2022-01-01T00:00:00Z" if nav else "2022-01-01",
        description="A bold book.",
        subjects=["Business", "Sales"],
        rights="All rights",
        series="Saga",
        series_index=2.0,
        cover_href="images/cover.jpg",
        layout="reflowable" if nav else None,
        page_progression_direction="ltr",
        spine=[
            EpubSpineItemVO(0, "text/a.html", "Part One", 4),
            EpubSpineItemVO(1, "text/a_split_001.html", "Part One", 10),
            EpubSpineItemVO(2, "text/c.html", "1. Chapter", 10),
        ],
        toc=[
            EpubNavItemVO("Part One", "text/a.html", 0),
            EpubNavItemVO("1. Chapter", "text/c.html#x", 2, level=1),
        ],
        page_list=[EpubNavItemVO("1", "text/a.html#p1", 0)],
        landmarks=[
            EpubNavItemVO(
                "Start", "text/a.html", 0, type="bodymatter" if nav else "text"
            )
        ],
    )


def _zip(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return buf.getvalue()


_CONTAINER = (
    '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
    '<rootfile full-path="content.opf"/></rootfiles></container>'
)


@pytest.mark.parametrize(
    ("files", "error"),
    [
        (
            {"META-INF/container.xml": "<container><rootfiles/></container>"},
            "no rootfile",
        ),
        (
            {
                "META-INF/container.xml": _CONTAINER,
                "content.opf": '<package xmlns="http://www.idpf.org/2007/opf"/>',
            },
            "no spine",
        ),
    ],
)
def test_read_epub_metadata_rejects_malformed(
    files: dict[str, str], error: str
) -> None:
    with pytest.raises(ValueError, match=error):
        read_epub_metadata(_zip(files))


def test_read_epub_metadata_minimal_package() -> None:
    """A bare package yields empty metadata; dangling itemrefs keep their index slot."""
    opf = """<package xmlns="http://www.idpf.org/2007/opf"><manifest>
<item id="gone" href="gone.html" media-type="application/xhtml+xml"/>
<item id="a" href="a.html" media-type="application/xhtml+xml"/>
</manifest><spine><itemref idref="nope"/><itemref idref="gone"/><itemref idref="a"/></spine></package>"""
    metadata = read_epub_metadata(
        _zip(
            {
                "META-INF/container.xml": _CONTAINER,
                "content.opf": opf,
                "a.html": "<html><body>Hi</body></html>",
            }
        )
    )
    assert metadata == WebEpubMetadataVO(
        spine=[
            EpubSpineItemVO(1, "gone.html", None, 0),
            EpubSpineItemVO(2, "a.html", None, 2),
        ]
    )


@pytest.mark.parametrize("toc", [None, "<ncx><broken"])
def test_read_epub_metadata_tolerates_bad_toc(toc: str | None) -> None:
    """A declared TOC that is missing or unparsable leaves spine items untitled."""
    opf = """<package xmlns="http://www.idpf.org/2007/opf"><manifest>
<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>
<item id="a" href="a.html" media-type="application/xhtml+xml"/>
</manifest><spine toc="ncx"><itemref idref="a"/></spine></package>"""
    files = {
        "META-INF/container.xml": _CONTAINER,
        "content.opf": opf,
        "a.html": "<html><body>Hi</body></html>",
    }
    if toc is not None:
        files["toc.ncx"] = toc
    metadata = read_epub_metadata(_zip(files))
    assert [(s.href, s.title) for s in metadata.spine] == [("a.html", None)]
    assert metadata.toc == []


def test_read_epub_metadata_rejects_oversized_member() -> None:
    with patch.object(epub, "MAX_MEMBER_SIZE", 10):
        with pytest.raises(ValueError, match="exceeds"):
            read_epub_metadata(make_epub(nav=True))


def test_read_epub_metadata_rejects_oversized_total() -> None:
    """Cumulative decompressed bytes across members are capped by MAX_TOTAL_SIZE."""
    with patch.object(epub, "MAX_TOTAL_SIZE", 200):
        with pytest.raises(ValueError, match="decompressed content exceeds"):
            read_epub_metadata(make_epub(nav=True))


def test_read_epub_metadata_wraps_encrypted_member_as_value_error() -> None:
    """Encrypted or unsupported zip members raise ValueError instead of RuntimeError."""
    data = make_epub(nav=True)
    with patch.object(
        zipfile.ZipFile, "open", side_effect=RuntimeError("File is encrypted")
    ):
        with pytest.raises(ValueError, match="Failed to decompress EPUB member"):
            read_epub_metadata(data)


def test_read_epub_metadata_caps_deeply_nested_nav() -> None:
    """Deeply nested TOC/NCX trees stop at MAX_NAV_DEPTH without hitting RecursionError."""
    depth = 10
    open_tags = "".join('<ol><li><a href="a.html">L</a>' for _ in range(depth))
    close_tags = "</li></ol>" * depth
    nav = (
        '<html xmlns="http://www.w3.org/1999/xhtml" '
        'xmlns:epub="http://www.idpf.org/2007/ops"><body>'
        f'<nav epub:type="toc">{open_tags}{close_tags}</nav></body></html>'
    )
    opf = """<package xmlns="http://www.idpf.org/2007/opf"><manifest>
<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>
<item id="a" href="a.html" media-type="application/xhtml+xml"/>
</manifest><spine><itemref idref="a"/></spine></package>"""
    data = _zip(
        {
            "META-INF/container.xml": _CONTAINER,
            "content.opf": opf,
            "nav.xhtml": nav,
            "a.html": "<html><body>Hi</body></html>",
        }
    )
    with patch.object(epub, "MAX_NAV_DEPTH", 3):
        metadata = read_epub_metadata(data)
    assert [item.level for item in metadata.toc] == [0, 1, 2]


@pytest.mark.parametrize("raw_index", ["NaN", "inf", "-inf"])
def test_read_epub_metadata_ignores_non_finite_series_index(raw_index: str) -> None:
    """Non-finite float values in series_index are rejected as None for JSON safety."""
    opf = f"""<package xmlns="http://www.idpf.org/2007/opf">
<metadata><meta name="calibre:series" content="Saga"/>
<meta name="calibre:series_index" content="{raw_index}"/></metadata>
<manifest><item id="a" href="a.html" media-type="application/xhtml+xml"/></manifest>
<spine><itemref idref="a"/></spine></package>"""
    metadata = read_epub_metadata(
        _zip(
            {
                "META-INF/container.xml": _CONTAINER,
                "content.opf": opf,
                "a.html": "<html><body>Hi</body></html>",
            }
        )
    )
    assert metadata.series == "Saga"
    assert metadata.series_index is None


def test_read_epub_metadata_resolves_root_relative_href() -> None:
    """Root-relative hrefs starting with `/` resolve cleanly to zip member paths."""
    opf = """<package xmlns="http://www.idpf.org/2007/opf"><manifest>
<item id="a" href="/OEBPS/a.html" media-type="application/xhtml+xml"/>
</manifest><spine><itemref idref="a"/></spine></package>"""
    container = (
        '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
        '<rootfile full-path="OEBPS/content.opf"/></rootfiles></container>'
    )
    metadata = read_epub_metadata(
        _zip(
            {
                "META-INF/container.xml": container,
                "OEBPS/content.opf": opf,
                "OEBPS/a.html": "<html><body>Hello</body></html>",
            }
        )
    )
    assert [(s.href, s.text_length) for s in metadata.spine] == [("a.html", 5)]

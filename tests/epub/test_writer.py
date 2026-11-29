"""Unit and round-trip tests for `supernote.epub.writer`."""

from __future__ import annotations

import io
import xml.etree.ElementTree as ET
import zipfile

from supernote.epub import EPUB_MEDIA_TYPE, build_epub_archive, read_epub_metadata
from supernote.models.extended import EpubCreatorVO, EpubNavItemVO, EpubSpineItemVO


def test_build_epub_archive_writes_spec_compliant_zip() -> None:
    """`build_epub_archive` writes uncompressed leading `mimetype` and strict XML entries."""
    data = build_epub_archive(
        "Notes & Briefs",
        '<div><h2 id="sec-1">Intro &amp; Scope</h2><p>Hello world.</p></div>',
        author="Ada & Co",
        css="body { color: #000; }",
        toc_entries=[("sec-1", "Intro & Scope")],
    )

    with zipfile.ZipFile(io.BytesIO(data), "r") as zf:
        names = zf.namelist()
        assert names[0] == "mimetype"
        assert zf.getinfo("mimetype").compress_type == zipfile.ZIP_STORED
        assert zf.read("mimetype") == EPUB_MEDIA_TYPE.encode("ascii")

        for xml_path in (
            "META-INF/container.xml",
            "OEBPS/content.opf",
            "OEBPS/nav.xhtml",
            "OEBPS/content.xhtml",
        ):
            ET.fromstring(zf.read(xml_path))

        assert zf.read("OEBPS/style.css").decode("utf-8") == "body { color: #000; }"


def test_build_epub_archive_round_trips_through_read_epub_metadata() -> None:
    """Archives produced by `build_epub_archive` parse cleanly through `read_epub_metadata`."""
    data = build_epub_archive(
        "Quarterly Review",
        '<div><h2 id="sec-1">Highlights</h2>\n<p>Shipped EPUB package.</p>\n'
        '<h2 id="sec-2">Next Steps</h2>\n<p>Add CLI support.</p></div>',
        author="Ada Lovelace",
        toc_entries=[("sec-1", "Highlights"), ("sec-2", "Next Steps")],
        language="en",
    )

    metadata = read_epub_metadata(data)
    assert metadata.version == "3.0"
    assert metadata.title == "Quarterly Review"
    assert metadata.creators == [EpubCreatorVO(name="Ada Lovelace")]
    assert metadata.languages == ["en"]
    assert metadata.unique_identifier is not None
    assert metadata.unique_identifier.startswith("urn:uuid:")
    assert metadata.modified is not None
    assert metadata.spine == [
        EpubSpineItemVO(
            spine_index=0,
            href="content.xhtml",
            title="Highlights",
            text_length=len(
                "Quarterly Review Highlights Shipped EPUB package. Next Steps Add CLI support."
            ),
        )
    ]
    assert metadata.toc == [
        EpubNavItemVO(
            title="Highlights",
            href="content.xhtml#sec-1",
            spine_index=0,
            level=0,
        ),
        EpubNavItemVO(
            title="Next Steps",
            href="content.xhtml#sec-2",
            spine_index=0,
            level=0,
        ),
    ]


def test_build_epub_archive_falls_back_to_title_toc_when_no_entries() -> None:
    """When `toc_entries` is empty, `nav.xhtml` links directly to `content.xhtml` with the title."""
    data = build_epub_archive("Standalone Note", "<p>Body.</p>")
    metadata = read_epub_metadata(data)
    assert metadata.toc == [
        EpubNavItemVO(
            title="Standalone Note",
            href="content.xhtml",
            spine_index=0,
            level=0,
        )
    ]

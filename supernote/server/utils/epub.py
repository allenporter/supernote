"""EPUB spine and table-of-contents extraction (stdlib only).

Maps each spine item to its nearest TOC title so device digest locations
(`chapter` = 0-based spine index) and `.mark` pages can be grouped by chapter.
"""

from __future__ import annotations

import posixpath
import zipfile
from dataclasses import dataclass
from html.parser import HTMLParser
from io import BytesIO
from urllib.parse import unquote
from xml.etree import ElementTree

__all__ = ["EpubSpineItem", "read_epub_spine"]


@dataclass(frozen=True)
class EpubSpineItem:
    """One spine document with its inherited TOC title and visible text length."""

    spine_index: int
    href: str
    title: str | None
    text_length: int


class _TextLength(HTMLParser):
    """Collect visible `<body>` text, skipping script/style."""

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self._in_body = False
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "body":
            self._in_body = True
        elif tag in ("script", "style"):
            self._skip += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style") and self._skip:
            self._skip -= 1

    def handle_data(self, data: str) -> None:
        if self._in_body and not self._skip:
            self.parts.append(data)


def _text_length(html: bytes) -> int:
    parser = _TextLength()
    parser.feed(html.decode("utf-8", errors="replace"))
    return len(" ".join("".join(parser.parts).split()))


def _resolve(base_dir: str, href: str) -> str:
    """Resolve a manifest/TOC href against its document's directory, dropping `#fragment`."""
    return posixpath.normpath(posixpath.join(base_dir, unquote(href.split("#", 1)[0])))


def _toc_entries(zf: zipfile.ZipFile, path: str, is_nav: bool) -> list[tuple[str, str]]:
    """Return `(resolved_href, title)` TOC entries in document order."""
    root = ElementTree.fromstring(zf.read(path))
    base_dir = posixpath.dirname(path)
    entries: list[tuple[str, str]] = []
    if is_nav:
        navs = [
            nav
            for nav in root.iterfind(".//{*}nav")
            if "toc" in (nav.get("{http://www.idpf.org/2007/ops}type") or "").split()
        ]
        for nav in navs[:1]:
            for a in nav.iterfind(".//{*}a"):
                if href := a.get("href"):
                    entries.append(
                        (
                            _resolve(base_dir, href),
                            " ".join("".join(a.itertext()).split()),
                        )
                    )
    else:
        for point in root.iterfind(".//{*}navPoint"):
            text = point.find("{*}navLabel/{*}text")
            content = point.find("{*}content")
            if text is not None and content is not None and (src := content.get("src")):
                entries.append(
                    (
                        _resolve(base_dir, src),
                        " ".join("".join(text.itertext()).split()),
                    )
                )
    return entries


def read_epub_spine(data: bytes) -> list[EpubSpineItem]:
    """Parse an EPUB and return its spine items in reading order.

    `title` is the first TOC entry pointing into that spine item, else the title
    inherited from the previous spine item (e.g. split files), else `None`.
    Prefers the EPUB3 nav document over the EPUB2 NCX.
    """
    with zipfile.ZipFile(BytesIO(data)) as zf:
        container = ElementTree.fromstring(zf.read("META-INF/container.xml"))
        rootfile = container.find(".//{*}rootfile")
        if rootfile is None or not (opf_path := rootfile.get("full-path")):
            raise ValueError("EPUB container has no rootfile")
        opf = ElementTree.fromstring(zf.read(opf_path))
        opf_dir = posixpath.dirname(opf_path)

        manifest = {
            item.get("id"): item
            for item in opf.iterfind(".//{*}item")
            if item.get("id") and item.get("href")
        }
        spine = opf.find("{*}spine")
        if spine is None:
            raise ValueError("EPUB package has no spine")

        nav = next(
            (
                i
                for i in manifest.values()
                if "nav" in (i.get("properties") or "").split()
            ),
            None,
        )
        ncx = manifest.get(spine.get("toc") or "")
        if ncx is None:
            ncx = next(
                (
                    i
                    for i in manifest.values()
                    if i.get("media-type") == "application/x-dtbncx+xml"
                ),
                None,
            )
        toc_item = nav if nav is not None else ncx
        titles: dict[str, str] = {}
        if toc_item is not None:
            toc_path = _resolve(opf_dir, toc_item.get("href") or "")
            for href, title in _toc_entries(zf, toc_path, is_nav=toc_item is nav):
                titles.setdefault(href, title)

        items: list[EpubSpineItem] = []
        title: str | None = None
        # Index counts every itemref so it lines up with the device's spine index.
        for spine_index, itemref in enumerate(spine.iterfind(".//{*}itemref")):
            item = manifest.get(itemref.get("idref"))
            if item is None:
                continue
            path = _resolve(opf_dir, item.get("href") or "")
            title = titles.get(path, title)
            try:
                length = _text_length(zf.read(path))
            except KeyError:
                length = 0
            items.append(
                EpubSpineItem(
                    spine_index=spine_index,
                    href=posixpath.relpath(path, opf_dir) if opf_dir else path,
                    title=title,
                    text_length=length,
                )
            )
        return items

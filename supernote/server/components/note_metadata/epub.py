"""EPUB package metadata, spine and navigation extraction (stdlib only).

Reads EPUB2 and EPUB3 packages: Dublin Core metadata (with EPUB3 `refines` and
EPUB2 `opf:` attributes), the spine with inherited TOC titles so device digest
locations (`chapter` = 0-based spine index) can be grouped by chapter, and the
TOC, page list and landmarks from the EPUB3 nav document, else the EPUB2 NCX/guide.
"""

from __future__ import annotations

import math
import posixpath
import zipfile
import zlib
from dataclasses import dataclass
from html.parser import HTMLParser
from io import BytesIO
from urllib.parse import unquote
from xml.etree import ElementTree

from supernote.models.extended import (
    EpubCreatorVO,
    EpubIdentifierVO,
    EpubNavItemVO,
    EpubSpineItemVO,
    WebEpubMetadataVO,
)

__all__ = ["read_epub_metadata"]

# Per-member and cumulative decompressed size caps, guarding against zip bombs.
MAX_MEMBER_SIZE = 64 * 1024 * 1024
MAX_TOTAL_SIZE = 128 * 1024 * 1024
# Maximum TOC/NCX nesting depth to prevent RecursionError on crafted XML.
MAX_NAV_DEPTH = 32

_DC = "{http://purl.org/dc/elements/1.1/}"
_OPF = "{http://www.idpf.org/2007/opf}"
_OPS_TYPE = "{http://www.idpf.org/2007/ops}type"


@dataclass(frozen=True)
class _NavEntry:
    """A navigation entry with its target resolved to a zip path."""

    title: str
    path: str
    fragment: str
    level: int = 0
    type: str | None = None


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
    parser.close()
    return len(" ".join("".join(parser.parts).split()))


def _text(el: ElementTree.Element) -> str:
    """Return an element's text with whitespace collapsed."""
    return " ".join("".join(el.itertext()).split())


class _BoundedZipReader:
    """Reads zip members with streaming per-member and cumulative byte caps."""

    def __init__(self, zf: zipfile.ZipFile) -> None:
        self._zf = zf
        self._remaining = MAX_TOTAL_SIZE

    def read(self, path: str) -> bytes:
        """Read a zip member, enforcing caps on actual decompressed bytes."""
        limit = min(MAX_MEMBER_SIZE, self._remaining)
        try:
            with self._zf.open(path) as member:
                data = member.read(limit + 1)
        except (zlib.error, NotImplementedError, RuntimeError) as err:
            raise ValueError(f"Failed to decompress EPUB member {path}: {err}") from err
        if len(data) > MAX_MEMBER_SIZE:
            raise ValueError(f"EPUB member {path} exceeds {MAX_MEMBER_SIZE} bytes")
        if len(data) > self._remaining:
            raise ValueError(
                f"EPUB decompressed content exceeds {MAX_TOTAL_SIZE} bytes"
            )
        self._remaining -= len(data)
        return data


def _resolve(base_dir: str, href: str) -> tuple[str, str]:
    """Resolve an href against its document's directory into `(zip_path, fragment)`."""
    path, _, fragment = href.partition("#")
    resolved = posixpath.normpath(posixpath.join(base_dir, unquote(path))).lstrip("/")
    return resolved, fragment


def _walk_nav_ol(
    ol: ElementTree.Element, level: int, base_dir: str, out: list[_NavEntry]
) -> None:
    if level >= MAX_NAV_DEPTH:
        return
    for li in ol.findall("{*}li"):
        a = li.find("{*}a")
        if a is not None and (href := a.get("href")):
            out.append(
                _NavEntry(_text(a), *_resolve(base_dir, href), level, a.get(_OPS_TYPE))
            )
        if (child := li.find("{*}ol")) is not None:
            _walk_nav_ol(child, level + 1, base_dir, out)


def _nav_lists(root: ElementTree.Element, base_dir: str) -> dict[str, list[_NavEntry]]:
    """Return the `toc`, `page-list` and `landmarks` lists of an EPUB3 nav document."""
    lists: dict[str, list[_NavEntry]] = {}
    for nav in root.iterfind(".//{*}nav"):
        for kind in (nav.get(_OPS_TYPE) or "").split():
            if kind in ("toc", "page-list", "landmarks") and kind not in lists:
                lists[kind] = []
                if (ol := nav.find("{*}ol")) is not None:
                    _walk_nav_ol(ol, 0, base_dir, lists[kind])
    return lists


def _ncx_entry(
    point: ElementTree.Element, base_dir: str, level: int
) -> _NavEntry | None:
    label = point.find("{*}navLabel/{*}text")
    content = point.find("{*}content")
    if label is None or content is None or not (src := content.get("src")):
        return None
    return _NavEntry(_text(label), *_resolve(base_dir, src), level)


def _ncx_lists(root: ElementTree.Element, base_dir: str) -> dict[str, list[_NavEntry]]:
    """Return the `toc` and `page-list` lists of an EPUB2 NCX document."""
    toc: list[_NavEntry] = []

    def walk(parent: ElementTree.Element, level: int) -> None:
        if level >= MAX_NAV_DEPTH:
            return
        for point in parent.findall("{*}navPoint"):
            if entry := _ncx_entry(point, base_dir, level):
                toc.append(entry)
            walk(point, level + 1)

    if (nav_map := root.find("{*}navMap")) is not None:
        walk(nav_map, 0)
    pages = [
        entry
        for target in root.iterfind(".//{*}pageList/{*}pageTarget")
        if (entry := _ncx_entry(target, base_dir, 0))
    ]
    return {"toc": toc, "page-list": pages}


def _parse_float(value: str | None) -> float | None:
    if not value:
        return None
    try:
        parsed = float(value)
    except ValueError:
        return None
    return parsed if math.isfinite(parsed) else None


def read_epub_metadata(data: bytes) -> WebEpubMetadataVO:
    """Parse an EPUB's package metadata, spine and navigation lists.

    Spine `title` is the first TOC entry pointing into that spine item, else the
    title inherited from the previous spine item (e.g. split files), else `None`.
    Each navigation list prefers the EPUB3 nav document over the EPUB2 NCX/guide;
    a missing or broken navigation file leaves its lists empty. `fileId` is unset.
    """
    with zipfile.ZipFile(BytesIO(data)) as zf:
        reader = _BoundedZipReader(zf)
        container = ElementTree.fromstring(reader.read("META-INF/container.xml"))
        rootfile = container.find(".//{*}rootfile")
        if rootfile is None or not (opf_path := rootfile.get("full-path")):
            raise ValueError("EPUB container has no rootfile")
        opf = ElementTree.fromstring(reader.read(opf_path))
        opf_dir = posixpath.dirname(opf_path)

        manifest = {
            item.get("id"): item
            for item in opf.iterfind(".//{*}item")
            if item.get("id") and item.get("href")
        }
        spine = opf.find("{*}spine")
        if spine is None:
            raise ValueError("EPUB package has no spine")

        nav_lists = _parse_navigation(reader, opf, opf_dir, manifest, spine)
        spine_items, spine_index_by_path = _parse_spine(
            reader, opf_dir, manifest, spine, nav_lists.get("toc", [])
        )
        return _parse_package_metadata(
            opf, opf_dir, manifest, spine, spine_items, nav_lists, spine_index_by_path
        )


def _rel_href(opf_dir: str, path: str, fragment: str = "") -> str:
    """Return `path` relative to `opf_dir`, re-attaching any `#fragment`."""
    href = posixpath.relpath(path, opf_dir) if opf_dir else path
    return f"{href}#{fragment}" if fragment else href


def _parse_navigation(
    reader: _BoundedZipReader,
    opf: ElementTree.Element,
    opf_dir: str,
    manifest: dict[str | None, ElementTree.Element],
    spine: ElementTree.Element,
) -> dict[str, list[_NavEntry]]:
    """Extract `toc`, `page-list`, and `landmarks` preferring EPUB3 nav over EPUB2 NCX/guide."""
    nav_item = next(
        (i for i in manifest.values() if "nav" in (i.get("properties") or "").split()),
        None,
    )
    # Elements without children are falsy, so fall back with `is None`, not `or`.
    ncx_item = manifest.get(spine.get("toc") or "")
    if ncx_item is None:
        ncx_item = next(
            (
                i
                for i in manifest.values()
                if i.get("media-type") == "application/x-dtbncx+xml"
            ),
            None,
        )
    lists: dict[str, list[_NavEntry]] = {}
    for item, parse in ((nav_item, _nav_lists), (ncx_item, _ncx_lists)):
        if item is None:
            continue
        path, _ = _resolve(opf_dir, item.get("href") or "")
        try:
            root = ElementTree.fromstring(reader.read(path))
        except (KeyError, ElementTree.ParseError):
            continue
        for kind, entries in parse(root, posixpath.dirname(path)).items():
            if entries and not lists.get(kind):
                lists[kind] = entries
    if not lists.get("landmarks"):
        lists["landmarks"] = [
            _NavEntry(
                ref.get("title") or "",
                *_resolve(opf_dir, href),
                type=ref.get("type"),
            )
            for ref in opf.iterfind("{*}guide/{*}reference")
            if (href := ref.get("href"))
        ]
    return lists


def _parse_spine(
    reader: _BoundedZipReader,
    opf_dir: str,
    manifest: dict[str | None, ElementTree.Element],
    spine: ElementTree.Element,
    toc_entries: list[_NavEntry],
) -> tuple[list[EpubSpineItemVO], dict[str, int]]:
    """Build ordered spine items with inherited TOC titles and a path-to-spine-index map."""
    titles: dict[str, str] = {}
    for entry in toc_entries:
        titles.setdefault(entry.path, entry.title)

    spine_items: list[EpubSpineItemVO] = []
    spine_index_by_path: dict[str, int] = {}
    text_lengths: dict[str, int] = {}
    title: str | None = None
    # Index counts every itemref so it lines up with the device's spine index.
    for spine_index, itemref in enumerate(spine.iterfind(".//{*}itemref")):
        item = manifest.get(itemref.get("idref"))
        if item is None:
            continue
        path, _ = _resolve(opf_dir, item.get("href") or "")
        spine_index_by_path.setdefault(path, spine_index)
        title = titles.get(path, title)
        if path in text_lengths:
            length = text_lengths[path]
        else:
            try:
                length = _text_length(reader.read(path))
            except KeyError:
                length = 0
            text_lengths[path] = length
        spine_items.append(
            EpubSpineItemVO(
                spine_index=spine_index,
                href=_rel_href(opf_dir, path),
                title=title,
                text_length=length,
            )
        )
    return spine_items, spine_index_by_path


def _nav_vos(
    entries: list[_NavEntry], opf_dir: str, spine_index_by_path: dict[str, int]
) -> list[EpubNavItemVO]:
    """Convert internal navigation entries into serialized `EpubNavItemVO` instances."""
    return [
        EpubNavItemVO(
            title=e.title,
            href=_rel_href(opf_dir, e.path, e.fragment),
            spine_index=spine_index_by_path.get(e.path),
            level=e.level,
            type=e.type,
        )
        for e in entries
    ]


def _dc_elements(md: ElementTree.Element, tag: str) -> list[ElementTree.Element]:
    return [el for el in md.iterfind(f".//{_DC}{tag}") if _text(el)]


def _refined_attr(
    el: ElementTree.Element, refines: dict[str, dict[str, str]], prop: str
) -> str | None:
    return el.get(f"{_OPF}{prop}") or refines.get(el.get("id") or "", {}).get(prop)


def _parse_package_metadata(
    opf: ElementTree.Element,
    opf_dir: str,
    manifest: dict[str | None, ElementTree.Element],
    spine: ElementTree.Element,
    spine_items: list[EpubSpineItemVO],
    nav_lists: dict[str, list[_NavEntry]],
    spine_index_by_path: dict[str, int],
) -> WebEpubMetadataVO:
    """Assemble `WebEpubMetadataVO` from EPUB3 `<meta property refines>` and EPUB2 `opf:` metadata."""
    md = opf.find("{*}metadata")
    if md is None:
        md = ElementTree.Element("metadata")
    refines: dict[str, dict[str, str]] = {}
    props: dict[str, str] = {}
    names: dict[str, str] = {}
    collections: list[tuple[str, str]] = []
    for meta in md.iterfind(".//{*}meta"):
        if (name := meta.get("name")) is not None:
            names.setdefault(name, meta.get("content") or "")
        elif prop := meta.get("property"):
            value = _text(meta)
            if ref := meta.get("refines"):
                refines.setdefault(ref.lstrip("#"), {}).setdefault(prop, value)
            else:
                props.setdefault(prop, value)
                if prop == "belongs-to-collection":
                    collections.append((meta.get("id") or "", value))

    titles_el = _dc_elements(md, "title")
    main_title = next(
        (el for el in titles_el if _refined_attr(el, refines, "title-type") == "main"),
        titles_el[0] if titles_el else None,
    )
    identifiers = _dc_elements(md, "identifier")
    unique_id = opf.get("unique-identifier")
    dates = _dc_elements(md, "date")
    published = next(
        (_text(el) for el in dates if el.get(f"{_OPF}event") in (None, "publication")),
        None,
    )
    modified = props.get("dcterms:modified") or next(
        (_text(el) for el in dates if el.get(f"{_OPF}event") == "modification"),
        None,
    )
    description = next(
        ("".join(el.itertext()).strip() for el in _dc_elements(md, "description")),
        None,
    )

    # Calibre writes `series_index` 1 even for books without a series.
    series = names.get("calibre:series") or None
    series_index = _parse_float(names.get("calibre:series_index")) if series else None
    for collection_id, value in collections:
        refs = refines.get(collection_id, {})
        if refs.get("collection-type", "series") == "series":
            series = value
            series_index = _parse_float(refs.get("group-position"))
            break

    cover_item = next(
        (
            i
            for i in manifest.values()
            if "cover-image" in (i.get("properties") or "").split()
        ),
        None,
    )
    if cover_item is None:
        cover_item = manifest.get(names.get("cover"))

    creators = [
        EpubCreatorVO(
            name=_text(el),
            role=_refined_attr(el, refines, "role"),
            file_as=_refined_attr(el, refines, "file-as"),
        )
        for el in _dc_elements(md, "creator")
    ]
    contributors = [
        EpubCreatorVO(
            name=_text(el),
            role=_refined_attr(el, refines, "role"),
            file_as=_refined_attr(el, refines, "file-as"),
        )
        for el in _dc_elements(md, "contributor")
    ]

    return WebEpubMetadataVO(
        version=opf.get("version"),
        title=_text(main_title) if main_title is not None else None,
        creators=creators,
        contributors=contributors,
        languages=[_text(el) for el in _dc_elements(md, "language")],
        identifiers=[
            EpubIdentifierVO(
                value=_text(el),
                scheme=el.get(f"{_OPF}scheme")
                or refines.get(el.get("id") or "", {}).get("identifier-type"),
            )
            for el in identifiers
        ],
        unique_identifier=next(
            (_text(el) for el in identifiers if el.get("id") == unique_id), None
        ),
        publisher=next((_text(el) for el in _dc_elements(md, "publisher")), None),
        published=published,
        modified=modified,
        description=description,
        subjects=[_text(el) for el in _dc_elements(md, "subject")],
        rights=next((_text(el) for el in _dc_elements(md, "rights")), None),
        series=series,
        series_index=series_index,
        cover_href=(
            _rel_href(opf_dir, _resolve(opf_dir, cover_item.get("href") or "")[0])
            if cover_item is not None
            else None
        ),
        layout=props.get("rendition:layout"),
        page_progression_direction=spine.get("page-progression-direction"),
        spine=spine_items,
        toc=_nav_vos(nav_lists.get("toc", []), opf_dir, spine_index_by_path),
        page_list=_nav_vos(
            nav_lists.get("page-list", []), opf_dir, spine_index_by_path
        ),
        landmarks=_nav_vos(
            nav_lists.get("landmarks", []), opf_dir, spine_index_by_path
        ),
    )

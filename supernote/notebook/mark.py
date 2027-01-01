"""Public parsing API for Supernote `.pdf.mark` document-annotation sidecars.

A `.pdf.mark` sidecar uses the same binary block and RLE/vector stroke format as a
`.note` notebook, but its footer keys annotated document pages (`PAGE<N>`) and it may
carry a base64-encoded `HIGHLIGHTINFO` block with device highlighter/underline
annotations. This module exposes the sidecar-specific parsing concerns—`FILE_TYPE`
validation, mark-page to PDF-page mapping, highlight decoding, and per-page ink
extraction—without any PDF rendering or geometry (that stays with callers).
"""

from __future__ import annotations

import base64
import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

from . import color, exceptions
from .converter import ImageConverter
from .fileformat import Notebook
from .parser import load, parse_metadata
from .schema import FileType, SupernoteMetadata

__all__ = [
    "MarkHighlight",
    "MarkPage",
    "MarkSidecar",
    "load_mark_sidecar",
]

MAX_HIGHLIGHT_BLOCK_BYTES = 16 * 1024 * 1024
"""Upper bound for a raw `HIGHLIGHTINFO` block, guarding hostile metadata."""


@dataclass(frozen=True)
class MarkHighlight:
    """One device highlighter/underline annotation from the `HIGHLIGHTINFO` block."""

    page: int
    """0-based index of the annotated page within the sidecar.

    This is the raw JSON key from the decoded `HIGHLIGHTINFO` block, kept verbatim
    (no further interpretation). The codebase treats that key as a *sidecar* page
    index — the same index space as `MarkSidecar.page()` and the ink raster — so
    callers resolve PDF pages through `MarkSidecar.pdf_page_index_for` before
    filtering by this value.

    Verification status: real-device exports checked so far (`highlightinfo test`,
    `multipage-highlightinfo-test`) key HIGHLIGHTINFO consistently with the sidecar
    page sequence, but all of them map 1:1 onto their PDF pages, so they cannot
    distinguish sidecar-index keying from PDF-index (or `PAGE<N>`-value) keying. A
    genuinely sparse export — e.g. annotating only pages 3 and 5 of a several-page
    PDF — would settle it; until one is examined, the sidecar-index reading stays
    an assumption pinned by synthetic-offset tests rather than device truth.
    """

    annotation_type: int
    """Device annotation kind: `0` = rectangle highlight, `1` = underline."""

    color_type: int
    """Device color encoding for the annotation."""

    rects: tuple[tuple[float, float, float, float], ...]
    """Annotation rectangles as `(x0, y0, x1, y1)` in PDF point coordinates."""


@dataclass(frozen=True)
class MarkPage:
    """A single page of a `.pdf.mark` sidecar with its ink raster and mapping."""

    page_number: int
    """0-based index of this page within the sidecar."""

    document_page: int | None
    """Annotated PDF page number (1-based) from the footer `PAGE<N>` key, else `None`."""

    _notebook: Notebook = field(repr=False, compare=False)
    _path: Path = field(repr=False, compare=False)
    _policy: str = field(repr=False, compare=False)

    def _load_native(self) -> Image.Image:
        """Decode this page's ink at native resolution via `ImageConverter`.

        The flattened native raster preserves the device white-ink value (254)
        distinctly from the transparent background (255), which resampled output
        cannot; layer compositing, visibility, and X2 high-res grayscale decoding
        are all handled by the converter itself.
        """
        with self._path.open("rb") as stream:
            notebook = load(
                stream,
                metadata=self._notebook.metadata,
                policy=self._policy,
                page_number=self.page_number,
            )
        return ImageConverter(notebook).convert(self.page_number)

    def render_ink(
        self, size: tuple[int, int] | None = None
    ) -> tuple[Image.Image, "np.ndarray[Any, Any]"]:
        """Return this page's ink raster and white-ink mask from one native decode.

        The mask is computed at native resolution before any resizing (white ink
        is the palette value 254, one step away from transparent 255); when
        ``size`` is given, both are resized to it — LANCZOS for the raster, and
        the mask re-thresholded at 50% coverage to stay binary.
        """
        image = self._load_native()
        rgb = np.asarray(image.convert("RGB"))
        white = color.DEFAULT_COLORPALETTE.white
        mask = (rgb == white).all(axis=2)
        if size is not None:
            image = image.resize(size, Image.Resampling.LANCZOS)
            resized = Image.fromarray((mask * 255).astype(np.uint8), mode="L").resize(
                size, Image.Resampling.LANCZOS
            )
            mask = np.asarray(resized) >= 128
        return image.convert("RGB"), mask

    def ink_image(self, size: tuple[int, int] | None = None) -> Image.Image:
        """Return this page's handwritten ink as an RGB `Image`.

        When ``size`` is given, the raster is resized (LANCZOS) to it first.
        """
        image, _ = self.render_ink(size=size)
        return image

    def white_ink_mask(self, size: tuple[int, int] | None = None) -> "np.ndarray":
        """Return a boolean mask of pixels drawn with the device's white ink.

        The device encodes white marker strokes as a distinct color code that the
        notebook decoder maps to ``palette.white`` (grayscale value 254), one step
        away from the transparent/background value (255). The mask is derived from
        the native-resolution flattened decode, where the exact white value is
        preserved and layer occlusion is handled correctly; it is computed
        together with the ink raster in a single pass via `render_ink`.

        When ``size`` is given, the native-resolution mask is resized (LANCZOS) to
        it and re-thresholded at 50% coverage, preserving binary semantics.
        """
        _, mask = self.render_ink(size=size)
        return mask


@dataclass(frozen=True)
class MarkSidecar:
    """Parsed `.pdf.mark` sidecar: metadata, page mapping, and highlights."""

    metadata: SupernoteMetadata
    """Raw parsed metadata (header/footer/pages)."""

    notebook: Notebook
    """Notebook structure; page payloads are read on demand via `MarkPage.ink_image`."""

    highlights: tuple[MarkHighlight, ...]
    """All decoded `HIGHLIGHTINFO` annotations, in sidecar page order."""

    _path: Path = field(repr=False, compare=False)
    _policy: str = field(repr=False, compare=False)

    @property
    def file_type(self) -> FileType | str | None:
        """Declared `<FILE_TYPE>` of the sidecar container."""
        return self.metadata.header.file_type

    @property
    def pages(self) -> list[MarkPage]:
        """All sidecar pages in order."""
        return [self.page(index) for index in range(len(self.notebook.pages))]

    def page(self, page_number: int) -> MarkPage:
        """Return the `MarkPage` view for a 0-based sidecar page index."""
        self.notebook.page(page_number)  # bounds-check via Notebook
        return MarkPage(
            page_number=page_number,
            document_page=self.notebook.pages[page_number].document_page,
            _notebook=self.notebook,
            _path=self._path,
            _policy=self._policy,
        )

    def pdf_page_index_for(self, pdf_page_index: int) -> int | None:
        """Map a 0-based PDF page index to its 0-based sidecar page index.

        Prefers an explicit footer `PAGE<N>` (`document_page`) match. When the
        sidecar page omits `sourcePage`, falls back to the positional sidecar page
        whose index equals the PDF page, so annotations on opening pages are not
        silently dropped. Returns `None` when no sidecar page maps to the PDF page.
        """
        target = pdf_page_index + 1
        for page in self.notebook.pages:
            if page.document_page == target and page.page_number is not None:
                return page.page_number
        for page in self.notebook.pages:
            if page.document_page is None and page.page_number == pdf_page_index:
                return page.page_number
        return None

    def highlights_for(self, mark_page_index: int) -> tuple[MarkHighlight, ...]:
        """Return the decoded highlights attached to a 0-based sidecar page."""
        return tuple(h for h in self.highlights if h.page == mark_page_index)


def load_mark_sidecar(
    path: str | Path,
    *,
    policy: str = "strict",
) -> MarkSidecar:
    """Parse a Supernote `.pdf.mark` sidecar and validate it is a MARK container.

    Raises `exceptions.UnsupportedFileFormat` when the file declares a `<FILE_TYPE>`
    other than `MARK` (e.g. a `.note` renamed to `.pdf.mark`). A missing `FILE_TYPE`
    is tolerated: the loose parse policy allows genuine device files without it.
    """
    path = Path(path)
    with path.open("rb") as stream:
        metadata = parse_metadata(stream, policy=policy)
    file_type = metadata.header.file_type
    if file_type is not None and str(file_type) != FileType.MARK.value:
        raise exceptions.UnsupportedFileFormat(
            f"{path.name}: not a mark sidecar (FILE_TYPE is {str(file_type)!r}, expected 'MARK')"
        )
    notebook = Notebook(metadata)
    highlights = _decode_highlight_annotations(path, metadata)
    return MarkSidecar(
        metadata=metadata,
        notebook=notebook,
        highlights=highlights,
        _path=path,
        _policy=policy,
    )


def _decode_highlight_annotations(
    path: Path,
    metadata: SupernoteMetadata,
) -> tuple[MarkHighlight, ...]:
    """Decode the base64 `HIGHLIGHTINFO` block referenced by the sidecar header."""
    address_value = metadata.header.highlight_info
    if not address_value or address_value in {"0", "none"}:
        return ()
    try:
        address = int(address_value)
    except ValueError as err:
        raise exceptions.ParserException(
            f"{path.name}: invalid HIGHLIGHTINFO address {address_value!r}"
        ) from err
    if address <= 0:
        return ()

    with path.open("rb") as stream:
        stream.seek(0, 2)  # EOF
        file_size = stream.tell()
        if address + 4 > file_size:
            raise exceptions.ParserException(
                f"{path.name}: HIGHLIGHTINFO address is outside the file"
            )
        stream.seek(address)
        block_size = int.from_bytes(stream.read(4), "little")
        if (
            block_size > MAX_HIGHLIGHT_BLOCK_BYTES
            or address + 4 + block_size > file_size
        ):
            raise exceptions.ParserException(
                f"{path.name}: invalid HIGHLIGHTINFO block size"
            )
        encoded = stream.read(block_size)

    try:
        padded = encoded + b"=" * (-len(encoded) % 4)
        decoded = base64.b64decode(padded, altchars=b"-_", validate=True)
        raw_annotations = json.loads(decoded)
    except (ValueError, json.JSONDecodeError) as err:
        raise exceptions.ParserException(
            f"{path.name}: unable to decode HIGHLIGHTINFO annotations"
        ) from err
    if not isinstance(raw_annotations, dict):
        raise exceptions.ParserException(
            f"{path.name}: HIGHLIGHTINFO must contain a page-to-annotations object"
        )

    highlights: list[MarkHighlight] = []
    for raw_page_index, raw_page_annotations in raw_annotations.items():
        if (
            not isinstance(raw_page_index, str)
            or not raw_page_index.isascii()
            or not raw_page_index.isdecimal()
        ):
            continue
        page_index = int(raw_page_index)
        if not isinstance(raw_page_annotations, list):
            continue
        for item in raw_page_annotations:
            highlight = _coerce_highlight(page_index, item)
            if highlight is not None:
                highlights.append(highlight)
    highlights.sort(key=lambda h: h.page)
    return tuple(highlights)


def _coerce_highlight(page_index: int, item: Any) -> MarkHighlight | None:
    """Normalize one raw HIGHLIGHTINFO entry, or `None` when unusable."""
    if not isinstance(item, dict):
        return None
    annotation_type = item.get("annotationType")
    color_type = item.get("colorType", 0)
    rects_value = item.get("mupdfRectList")
    if (
        type(annotation_type) is not int
        or annotation_type not in (0, 1)
        or type(color_type) is not int
        or not isinstance(rects_value, list)
    ):
        return None
    rects: list[tuple[float, float, float, float]] = []
    for rect in rects_value:
        if not isinstance(rect, dict):
            continue
        try:
            x0 = float(rect["x0"])
            x1 = float(rect["x1"])
            y0 = float(rect["y0"])
            y1 = float(rect["y1"])
        except (KeyError, TypeError, ValueError):
            continue
        if all(math.isfinite(value) for value in (x0, x1, y0, y1)):
            rects.append((x0, y0, x1, y1))
    if not rects:
        return None
    return MarkHighlight(
        page=page_index,
        annotation_type=annotation_type,
        color_type=color_type,
        rects=tuple(rects),
    )

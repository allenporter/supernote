"""Notebook-level tests for `.pdf.mark` sidecar parsing (`supernote.notebook.mark`).

Covers the acceptance-criteria cases for issue #409: FILE_TYPE validation, explicit
and missing `sourcePage` page mapping, real-device HIGHLIGHTINFO decoding, and ink
raster extraction. Pixel-level rendering geometry (letterbox, rotation, highlight
compositing) is covered server-side in `tests/server/utils/test_pdf_mark.py`.
"""

from __future__ import annotations

import base64
import json
import struct
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from PIL import Image, ImageChops

from supernote.notebook import color, exceptions
from supernote.notebook.mark import (
    MAX_HIGHLIGHT_BLOCK_BYTES,
    MarkHighlight,
    load_mark_sidecar,
)

TEST_DATA_DIR = Path(__file__).parent.parent / "testdata"
BAD_JULIE_HIGHLIGHTINFO_MARK = (
    TEST_DATA_DIR / "bad_julie" / "highlightinfo test.pdf.mark"
)
BAD_JULIE_DOCUMENT_MARK = TEST_DATA_DIR / "bad_julie" / "test-document.pdf.mark"
BAD_JULIE_WHITE_IMAGE_MARK = (
    TEST_DATA_DIR / "bad_julie" / "test white image alpha.pdf.mark"
)
BAD_JULIE_MULTIPAGE_HIGHLIGHTINFO_MARK = (
    TEST_DATA_DIR / "bad_julie" / "multipage-highlightinfo-test.pdf.mark"
)
NELINORY_MARK = TEST_DATA_DIR / "nelinory" / "A5X_TestNote.pdf.mark"
NELINORY_NOTE = TEST_DATA_DIR / "nelinory" / "A5X_TestNote_2.11.26.note"
SCHAEFER_MARK = TEST_DATA_DIR / "schaefer-dev" / "garmin_connect_20260016.pdf.mark"


def test_load_mark_sidecar_accepts_genuine_fixtures() -> None:
    """Real device-generated `.pdf.mark` sidecars parse as MARK containers."""
    for path in (
        BAD_JULIE_HIGHLIGHTINFO_MARK,
        BAD_JULIE_DOCUMENT_MARK,
        BAD_JULIE_MULTIPAGE_HIGHLIGHTINFO_MARK,
        NELINORY_MARK,
        SCHAEFER_MARK,
    ):
        sidecar = load_mark_sidecar(path)
        assert sidecar.file_type == "MARK"
        assert len(sidecar.notebook.pages) >= 1


def test_load_mark_sidecar_rejects_note_renamed_as_mark(tmp_path: Path) -> None:
    """A `.note` renamed to `.pdf.mark` is rejected, not silently treated as annotations."""
    wrong_type = tmp_path / "notareal.pdf.mark"
    wrong_type.write_bytes(NELINORY_NOTE.read_bytes())

    with pytest.raises(exceptions.UnsupportedFileFormat, match="FILE_TYPE"):
        load_mark_sidecar(wrong_type)


def test_mark_page_index_prefers_explicit_source_page() -> None:
    """Footer `PAGE<N>` keys map PDF pages to sidecar pages directly."""
    sidecar = load_mark_sidecar(NELINORY_MARK)
    # The A5X fixture footer keys PAGE1/PAGE2 -> positional 1:1 mapping.
    assert [sidecar.pdf_page_index_for(pdf_page) for pdf_page in range(2)] == [0, 1]


def test_mark_page_index_falls_back_when_source_page_missing() -> None:
    """When sidecar pages omit `sourcePage`, mapping falls back to position."""
    sidecar = load_mark_sidecar(NELINORY_MARK)
    for page in sidecar.notebook.pages:
        page._document_page = None
    assert [sidecar.pdf_page_index_for(pdf_page) for pdf_page in range(2)] == [0, 1]
    # Out of range still returns None.
    assert sidecar.pdf_page_index_for(2) is None


def test_highlightinfo_decoded_from_real_device_file() -> None:
    """The device highlighter-tool annotations decode into typed MarkHighlight records."""
    sidecar = load_mark_sidecar(BAD_JULIE_HIGHLIGHTINFO_MARK)
    highlights = sidecar.highlights
    assert len(highlights) == 1
    highlight = highlights[0]
    assert isinstance(highlight, MarkHighlight)
    assert highlight.page == 0
    assert highlight.annotation_type == 0
    assert len(highlight.rects) == 2
    for x0, y0, x1, y1 in highlight.rects:
        assert x1 > x0
        assert y1 > y0
    # Filtering by page returns only that page's annotations.
    assert sidecar.highlights_for(0) == highlights
    assert sidecar.highlights_for(1) == ()


def test_multipage_highlightinfo_decoded_from_real_device_file() -> None:
    """A multi-page device export decodes per-page highlights across all sidecar pages."""
    sidecar = load_mark_sidecar(BAD_JULIE_MULTIPAGE_HIGHLIGHTINFO_MARK)
    # Every sidecar page declares its PDF page via the footer PAGE<N> key, and the
    # mapping is 1:1 (sidecar page i annotates PDF page i+1).
    assert [page.document_page for page in sidecar.notebook.pages] == [1, 2, 3]
    assert [sidecar.pdf_page_index_for(i) for i in range(3)] == [0, 1, 2]
    # HIGHLIGHTINFO carries annotations on all three pages, keyed by sidecar page
    # index (matching `document_page - 1` while the mapping is 1:1).
    assert sorted({highlight.page for highlight in sidecar.highlights}) == [0, 1, 2]
    assert len(sidecar.highlights_for(0)) == 2
    assert len(sidecar.highlights_for(1)) == 2
    assert len(sidecar.highlights_for(2)) == 1
    for highlight in sidecar.highlights:
        assert isinstance(highlight, MarkHighlight)
        assert highlight.annotation_type == 0
        assert highlight.rects
        for x0, y0, x1, y1 in highlight.rects:
            assert x1 > x0
            assert y1 > y0
    # No sidecar page exists beyond the last one.
    assert sidecar.pdf_page_index_for(3) is None


def test_ink_image_extracts_raster_with_requested_size() -> None:
    """Per-page ink extraction returns an RGB raster at the requested size."""
    sidecar = load_mark_sidecar(BAD_JULIE_HIGHLIGHTINFO_MARK)
    image = sidecar.page(0).ink_image(size=(351, 468))
    assert image.size == (351, 468)
    assert image.mode == "RGB"
    # The fixture carries real annotation ink, so not every pixel is white.
    white = Image.new("RGB", image.size, "white")
    assert ImageChops.difference(image, white).getbbox() is not None


def test_white_ink_mask_covers_device_white_stroke_pixels() -> None:
    """The white-ink mask marks exactly the palette-white pixels of the ink raster."""
    sidecar = load_mark_sidecar(BAD_JULIE_WHITE_IMAGE_MARK)
    page = sidecar.page(0)

    mask = page.white_ink_mask()
    assert mask.dtype == bool
    assert mask.shape == (1872, 1404)
    assert mask.any()

    ink_array = np.asarray(page.ink_image())
    white_pixels = (ink_array == color.DEFAULT_COLORPALETTE.white).all(axis=2)
    assert int(white_pixels.sum()) > 0
    assert bool((mask == white_pixels).all())


def test_white_ink_mask_is_empty_for_pages_without_white_marker() -> None:
    """Pages with no device white-marker strokes produce an all-False mask."""
    sidecar = load_mark_sidecar(BAD_JULIE_HIGHLIGHTINFO_MARK)

    mask = sidecar.page(0).white_ink_mask(size=(351, 468))
    assert mask.shape == (468, 351)
    assert not mask.any()


def test_pages_view_matches_notebook_pages() -> None:
    """`MarkSidecar.pages` exposes one MarkPage per sidecar page, in order."""
    sidecar = load_mark_sidecar(NELINORY_MARK)
    pages = sidecar.pages
    assert len(pages) == len(sidecar.notebook.pages)
    assert [page.page_number for page in pages] == list(range(len(pages)))
    assert [page.document_page for page in pages] == [
        notebook_page.document_page for notebook_page in sidecar.notebook.pages
    ]


def test_mark_page_index_maps_sparse_document_page_offsets() -> None:
    """Explicit footer `PAGE<N>` keys map non-1:1 sidecar-to-PDF offsets exactly."""
    sidecar = load_mark_sidecar(BAD_JULIE_MULTIPAGE_HIGHLIGHTINFO_MARK)
    # Re-key the three sidecar pages onto sparse PDF pages (6, <unset>, 7): the
    # explicit-key branch must resolve only the pages it names, never falling back
    # to positional mapping for the unset middle page.
    for page, document_page in zip(sidecar.notebook.pages, (6, None, 8), strict=True):
        page._document_page = document_page
    assert sidecar.pdf_page_index_for(5) == 0
    assert sidecar.pdf_page_index_for(6) is None
    assert sidecar.pdf_page_index_for(4) is None


# ---------------------------------------------------------------------------
# Synthetic MARK containers for HIGHLIGHTINFO validation tests.
# ---------------------------------------------------------------------------


def _build_mark_container(
    tmp_path: Path,
    name: str,
    highlight_info_value: str,
    body: bytes | None,
) -> Path:
    """Assemble a minimal MARK container with one blank page and a HIGHLIGHTINFO pointer.

    Layout mirrors the device format: 4-byte type prefix + signature, then
    length-prefixed `<KEY:VALUE>` metadata blocks (header, page, optional
    HIGHLIGHTINFO body, footer), then the 4-byte little-endian footer address
    tail. The header's `HIGHLIGHTINFO` value is iterated to a fixpoint because
    its digit count shifts the body address.
    """

    def block(payload: bytes) -> bytes:
        return struct.pack("<I", len(payload)) + payload

    def assemble(hi_value: str) -> bytes:
        header = block(b"<FILE_TYPE:MARK>" + f"<HIGHLIGHTINFO:{hi_value}>".encode())
        page_block = block(b"<PAGESTYLE:style_white><PAGEID:synthetic-page-0>")
        body_block = block(body) if body is not None else b""
        data = bytearray(b"markSN_FILE_VER_20260016")
        sig_len = len(data)  # parser reads the signature at offset 0
        data += header
        page_addr = len(data)
        data += page_block
        hl_addr = page_addr + len(page_block) if body is not None else 0
        footer_addr = hl_addr + len(body_block)
        data += body_block
        data += block(b"<FILE_FEATURE:%d><PAGE:%d>" % (sig_len, page_addr))
        data += struct.pack("<I", footer_addr)
        return bytes(data)

    sig_len = len(b"markSN_FILE_VER_20260016")
    # `"0"` is the placeholder meaning "resolve to wherever the body lands"; any
    # other value (including deliberately invalid ones like past-EOF addresses or
    # non-numerics) is written verbatim into the header.
    if highlight_info_value == "0":
        # Resolve the body address to a fixpoint: its digit count shifts the
        # header length, which shifts the address itself.
        hi_value = "0"
        for _ in range(8):
            candidate = assemble(hi_value)
            header_len = struct.unpack("<I", candidate[sig_len : sig_len + 4])[0]
            page_len = struct.unpack(
                "<I", candidate[sig_len + 4 + header_len : sig_len + 8 + header_len]
            )[0]
            new_value = str(sig_len + 4 + header_len + 4 + page_len)
            if new_value == hi_value:
                break
            hi_value = new_value
    else:
        hi_value = highlight_info_value
    path = tmp_path / name
    path.write_bytes(assemble(hi_value))
    return path


def _highlightinfo_body(annotations: dict[str, Any]) -> bytes:
    """Base64-encode an annotations mapping as the HIGHLIGHTINFO block body."""
    return base64.b64encode(json.dumps(annotations).encode())


_ONE_RECT = {"x0": 1.0, "y0": 2.0, "x1": 3.0, "y1": 4.0}


def test_highlightinfo_rejects_address_outside_file(tmp_path: Path) -> None:
    """A HIGHLIGHTINFO address past EOF raises instead of reading garbage."""
    probe = _build_mark_container(
        tmp_path, "probe.pdf.mark", "0", _highlightinfo_body({"0": []})
    )
    data = probe.read_bytes()
    sig_len = len(b"markSN_FILE_VER_20260016")
    header_len = struct.unpack("<I", data[sig_len : sig_len + 4])[0]
    page_len = struct.unpack(
        "<I", data[sig_len + 4 + header_len : sig_len + 8 + header_len]
    )[0]
    # The probe's body address; re-key the header onto an address past EOF. The
    # digit count is stable, so no fixpoint iteration is needed.
    beyond_eof = str(sig_len + 4 + header_len + 4 + page_len + len(data) + 10)
    path = _build_mark_container(
        tmp_path, "eof.pdf.mark", beyond_eof, _highlightinfo_body({"0": []})
    )
    with pytest.raises(exceptions.ParserException, match="outside the file"):
        load_mark_sidecar(path)


def test_highlightinfo_rejects_non_integer_address(tmp_path: Path) -> None:
    """A non-numeric HIGHLIGHTINFO address raises a ParserException."""
    path = _build_mark_container(
        tmp_path, "abc.pdf.mark", "abc", _highlightinfo_body({"0": []})
    )
    with pytest.raises(
        exceptions.ParserException, match="invalid HIGHLIGHTINFO address"
    ):
        load_mark_sidecar(path)


def test_highlightinfo_rejects_oversized_block(tmp_path: Path) -> None:
    """A block claiming more than MAX_HIGHLIGHT_BLOCK_BYTES raises."""
    path = _build_mark_container(
        tmp_path,
        "big.pdf.mark",
        "0",  # placeholder; fixpoint resolves the real address inside the builder
        b"\x00" * (MAX_HIGHLIGHT_BLOCK_BYTES + 1),
    )
    with pytest.raises(
        exceptions.ParserException, match="invalid HIGHLIGHTINFO block size"
    ):
        load_mark_sidecar(path)


def test_highlightinfo_rejects_corrupt_base64_body(tmp_path: Path) -> None:
    """A body that is not valid base64 raises a ParserException."""
    path = _build_mark_container(tmp_path, "badb64.pdf.mark", "0", b"!!!not-base64!!!")
    with pytest.raises(exceptions.ParserException, match="unable to decode"):
        load_mark_sidecar(path)


def test_highlightinfo_rejects_non_json_body(tmp_path: Path) -> None:
    """Valid base64 that decodes to non-JSON raises a ParserException."""
    path = _build_mark_container(
        tmp_path, "nonjson.pdf.mark", "0", base64.b64encode(b"not json at all")
    )
    with pytest.raises(exceptions.ParserException, match="unable to decode"):
        load_mark_sidecar(path)


def test_highlightinfo_rejects_non_object_json_body(tmp_path: Path) -> None:
    """A JSON array body (not a page-to-annotations object) raises."""
    path = _build_mark_container(
        tmp_path, "list.pdf.mark", "0", base64.b64encode(b"[1,2,3]")
    )
    with pytest.raises(exceptions.ParserException, match="page-to-annotations object"):
        load_mark_sidecar(path)


def test_highlightinfo_decodes_synthetic_valid_entry(tmp_path: Path) -> None:
    """A synthetic but well-formed HIGHLIGHTINFO block decodes into MarkHighlight."""
    path = _build_mark_container(
        tmp_path,
        "valid.pdf.mark",
        "0",
        _highlightinfo_body(
            {"0": [{"annotationType": 0, "colorType": 1, "mupdfRectList": [_ONE_RECT]}]}
        ),
    )
    sidecar = load_mark_sidecar(path)
    assert len(sidecar.highlights) == 1
    highlight = sidecar.highlights[0]
    assert highlight.page == 0
    assert highlight.annotation_type == 0
    assert highlight.color_type == 1
    assert highlight.rects == ((1.0, 2.0, 3.0, 4.0),)


def test_highlightinfo_skips_invalid_annotation_entries(tmp_path: Path) -> None:
    """Bool/invalid annotationType, bad colorType, and non-ASCII page keys are skipped."""
    entries = {
        # bool annotationType (True == 1 in Python) must not pass as an int
        "0": [
            {"annotationType": True, "colorType": 0, "mupdfRectList": [_ONE_RECT]},
            {"annotationType": 2, "colorType": 0, "mupdfRectList": [_ONE_RECT]},
            {"annotationType": "0", "colorType": 0, "mupdfRectList": [_ONE_RECT]},
        ],
        # colorType must be an int; None/str/dict are rejected
        "1": [
            {"annotationType": 0, "colorType": None, "mupdfRectList": [_ONE_RECT]},
            {"annotationType": 0, "colorType": "x", "mupdfRectList": [_ONE_RECT]},
            {"annotationType": 0, "colorType": {"a": 1}, "mupdfRectList": [_ONE_RECT]},
        ],
        # non-ASCII Unicode decimal digits are not accepted as page keys
        "\u0660": [{"annotationType": 0, "colorType": 0, "mupdfRectList": [_ONE_RECT]}],
        # a valid entry on the same page still decodes
        "2": [{"annotationType": 1, "colorType": 3, "mupdfRectList": [_ONE_RECT]}],
    }
    path = _build_mark_container(
        tmp_path, "mixed.pdf.mark", "0", _highlightinfo_body(entries)
    )
    sidecar = load_mark_sidecar(path)
    assert len(sidecar.highlights) == 1
    highlight = sidecar.highlights[0]
    assert highlight.page == 2
    assert highlight.annotation_type == 1
    assert highlight.color_type == 3

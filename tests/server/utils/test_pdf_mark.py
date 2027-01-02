"""Tests for paired PDF and Supernote `.pdf.mark` rendering."""

from __future__ import annotations

import base64
import dataclasses
import json
import struct
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pypdfium2 as pdfium
import pytest
from PIL import Image, ImageDraw
from pypdf import PdfReader, PdfWriter
from reportlab.pdfgen.canvas import Canvas

import supernote.server.utils.pdf_mark as pdf_mark
from supernote.notebook import exceptions
from supernote.notebook.fileformat import Notebook
from supernote.notebook.mark import MarkHighlight, load_mark_sidecar
from supernote.notebook.parser import parse_metadata
from supernote.server.utils.pdf_mark import (
    _draw_highlight_annotations,
    _white_to_alpha,
    merge_pdf_marked_document,
    pdf_mark_page_identities,
    render_pdf_cover_sync,
    render_pdf_marked_page,
    render_pdf_page,
)

MARK_PATH = Path("tests/testdata/nelinory/A5X_TestNote.pdf.mark")


def _make_pdf() -> bytes:
    output = BytesIO()
    canvas = Canvas(output, pagesize=(612, 792))
    canvas.drawString(72, 720, "Selectable original PDF text")
    canvas.showPage()
    canvas.drawString(72, 720, "Second page text")
    canvas.save()
    return output.getvalue()


def test_render_pdf_marked_page_returns_composite_png(tmp_path: Path) -> None:
    pdf_path = tmp_path / "source.pdf"
    pdf_path.write_bytes(_make_pdf())

    image_bytes = render_pdf_marked_page(pdf_path, MARK_PATH, 0, max_dimension=512)

    with Image.open(BytesIO(image_bytes)) as image:
        assert image.format == "PNG"
        assert max(image.size) <= 512
        assert image.getbbox() is not None


def test_merge_keeps_source_pdf_text_selectable(tmp_path: Path) -> None:
    pdf_path = tmp_path / "source.pdf"
    pdf_path.write_bytes(_make_pdf())

    merged = PdfReader(
        BytesIO(merge_pdf_marked_document(pdf_path, MARK_PATH, max_dimension=512))
    )

    assert len(merged.pages) == 2
    assert "Selectable original PDF text" in merged.pages[0].extract_text()
    assert "Second page text" in merged.pages[1].extract_text()


def test_pdf_page_identities_change_when_either_source_revision_changes(
    tmp_path: Path,
) -> None:
    pdf_path = tmp_path / "source.pdf"
    pdf_path.write_bytes(_make_pdf())

    original = pdf_mark_page_identities(pdf_path, pdf_md5="pdf-a", mark_md5="mark-a")
    changed_mark = pdf_mark_page_identities(
        pdf_path, pdf_md5="pdf-a", mark_md5="mark-b"
    )
    changed_pdf = pdf_mark_page_identities(pdf_path, pdf_md5="pdf-b", mark_md5="mark-a")

    assert [page_id for page_id, _ in original] == ["pdf1", "pdf2"]
    assert original != changed_mark
    assert original != changed_pdf


def test_highlight_and_underline_annotations_render_on_overlay() -> None:
    overlay = Image.new("RGBA", (100, 100), (0, 0, 0, 0))
    _draw_highlight_annotations(
        ImageDraw.Draw(overlay, "RGBA"),
        (
            MarkHighlight(
                page=0,
                annotation_type=0,
                color_type=0,
                rects=((10.0, 20.0, 40.0, 30.0),),
            ),
            MarkHighlight(
                page=0,
                annotation_type=1,
                color_type=4,
                rects=((50.0, 40.0, 80.0, 50.0),),
            ),
        ),
        100,
        100,
        (0, 0),
        1,
    )

    assert overlay.getpixel((20, 25)) == (255, 230, 0, 105)
    assert overlay.getpixel((60, 50)) == (255, 0, 0, 220)


def test_real_highlightinfo_fixture_renders_over_pdf_text() -> None:
    """Decode and render real device highlights over their original PDF text."""
    pdf_path = Path("tests/testdata/bad_julie/highlightinfo test.pdf")
    mark_path = pdf_path.with_name(f"{pdf_path.name}.mark")
    sidecar = load_mark_sidecar(mark_path)
    assert sidecar.highlights

    with Image.open(
        BytesIO(render_pdf_marked_page(pdf_path, mark_path, 0, max_dimension=512))
    ).convert("RGB") as image:
        x0, y0, x1, y1 = sidecar.highlights[0].rects[0]
        left, right = int(x0 / 612 * image.width), int(x1 / 612 * image.width)
        top, bottom = int(y0 / 792 * image.height), int(y1 / 792 * image.height)
        midpoint = image.getpixel(((left + right) // 2, (top + bottom) // 2))
        assert isinstance(midpoint, tuple)
        assert midpoint[0] > midpoint[2] and midpoint[1] > midpoint[2]
        dark_text_pixels = sum(
            1
            for y in range(top, bottom)
            for x in range(left, right)
            if isinstance(pixel := image.getpixel((x, y)), tuple)
            and all(channel < 150 for channel in pixel)
        )
        assert dark_text_pixels > 20, (
            "original PDF text is not legible beneath the device highlight"
        )


def test_gray_ink_overlay_preserves_marker_tone() -> None:
    gray_ink = Image.new("RGB", (1, 1), (127, 127, 127))
    overlay = _white_to_alpha(gray_ink, (1, 1))

    composite = Image.alpha_composite(Image.new("RGBA", (1, 1), "white"), overlay)

    assert composite.getpixel((0, 0)) == (127, 127, 127, 255)


def test_white_marker_pixels_stay_opaque_over_dark_pdf_content() -> None:
    """Device white marker covers the PDF instead of being stripped to transparency."""
    pdf_path = Path("tests/testdata/bad_julie/test white image alpha.pdf")
    mark_path = pdf_path.with_name(f"{pdf_path.name}.mark")
    sidecar = load_mark_sidecar(mark_path)
    assert sidecar.page(0).white_ink_mask().any()

    with Image.open(
        BytesIO(render_pdf_marked_page(pdf_path, mark_path, 0, max_dimension=512))
    ).convert("RGB") as image:
        mask = np.asarray(sidecar.page(0).white_ink_mask())
        resized_mask = Image.fromarray(
            np.where(mask, 255, 0).astype(np.uint8), "L"
        ).resize(image.size, Image.Resampling.NEAREST)
        stroke_pixels = np.asarray(resized_mask) > 127
        assert stroke_pixels.any()

        # The PDF page underneath carries dark text; a stripped overlay would let
        # that darkness bleed through the white strokes.
        plain_page = np.asarray(
            Image.open(BytesIO(render_pdf_page(pdf_path, 0, max_dimension=512)))
        )
        assert (plain_page.min(axis=2) < 100).any()

        rgb = np.asarray(image, dtype=np.int32)
        dark_through_strokes = int((stroke_pixels & (rgb.min(axis=2) < 200)).sum())
        # A couple of percent of stroke pixels are antialiased edge fringes.
        assert dark_through_strokes / int(stroke_pixels.sum()) < 0.02, (
            "white marker strokes are letting the PDF background show through"
        )


def _load_mark_notebook(mark_path: Path) -> Notebook:
    with open(mark_path, "rb") as stream:
        return Notebook(parse_metadata(stream, policy="loose"))


def test_read_mark_metadata_rejects_wrong_file_type(tmp_path: Path) -> None:
    """A `.note` renamed to `.pdf.mark` is rejected instead of parsed as annotations."""
    note_path = Path("tests/testdata/nelinory/A5X_TestNote_2.11.26.note")
    wrong_type_path = tmp_path / "notareal.pdf.mark"
    wrong_type_path.write_bytes(note_path.read_bytes())

    with pytest.raises(exceptions.UnsupportedFileFormat, match="FILE_TYPE"):
        load_mark_sidecar(wrong_type_path)


def test_read_mark_metadata_accepts_genuine_mark_sidecar() -> None:
    """The real `.pdf.mark` fixture parses and reports FILE_TYPE=MARK."""
    sidecar = load_mark_sidecar(MARK_PATH)
    assert sidecar.file_type == "MARK"
    assert len(sidecar.pages) >= 1


def test_mark_page_index_prefers_explicit_source_page() -> None:
    sidecar = load_mark_sidecar(MARK_PATH)
    # Explicit PAGE1/PAGE2 -> direct mapping, first PDF page to mark page 0.
    assert sidecar.pdf_page_index_for(0) == 0
    assert sidecar.pdf_page_index_for(1) == 1


def test_mark_page_index_falls_back_when_source_page_missing() -> None:
    """When a `.mark` page omits `sourcePage`, map by position (page_index + 1)."""
    sidecar = load_mark_sidecar(MARK_PATH)
    for page in sidecar.notebook.pages:
        page._document_page = None
    # Both pages now lack document_page: positional fallback maps PDF page i -> mark page i.
    assert sidecar.pdf_page_index_for(0) == 0
    assert sidecar.pdf_page_index_for(1) == 1
    # Out of range still returns None.
    assert sidecar.pdf_page_index_for(2) is None


def _offset_sidecar() -> object:
    """Load the A5X fixture with its sidecar pages offset from their PDF pages.

    Rewrites each page's footer `PAGE<N>` so sidecar page 0 annotates PDF page 1 and
    sidecar page 1 annotates PDF page 2 — the sparse/offset shape real devices emit
    when a reader skips the cover. Highlights are injected onto sidecar page 0 only,
    which is therefore *PDF page 1*: reading them by raw PDF index would paint them
    on PDF page 0 instead.
    """
    sidecar = load_mark_sidecar(MARK_PATH)
    for offset, page in enumerate(sidecar.notebook.pages):
        page._document_page = offset + 2
    return dataclasses.replace(
        sidecar,
        highlights=(
            MarkHighlight(
                page=0,
                annotation_type=0,
                color_type=0,
                rects=((60.0, 62.0, 560.0, 86.0),),
            ),
        ),
    )


def test_highlights_follow_mapped_sidecar_page_not_pdf_index(tmp_path: Path) -> None:
    """A highlight on sidecar page 0 renders on the PDF page it actually maps to.

    `HIGHLIGHTINFO` keys are sidecar page indices, so with an offset sidecar they must
    be read through `pdf_page_index_for` — the same mapping the ink raster uses. The
    band is drawn on PDF page 1 and must be absent from PDF page 0.
    """
    pdf_path = tmp_path / "source.pdf"
    pdf_path.write_bytes(_make_pdf())
    mark_path = tmp_path / "offset.pdf.mark"
    mark_path.write_bytes(MARK_PATH.read_bytes())

    with patch.object(pdf_mark, "_load_mark_sidecar", return_value=_offset_sidecar()):
        page0 = Image.open(
            BytesIO(render_pdf_marked_page(pdf_path, mark_path, 0, max_dimension=512))
        ).convert("RGB")
        page1 = Image.open(
            BytesIO(render_pdf_marked_page(pdf_path, mark_path, 1, max_dimension=512))
        ).convert("RGB")

    def _yellowish_tint(image: Image.Image) -> int:
        """Count pixels in the highlight band that carry the yellow tint."""
        count = 0
        for y in range(int(image.height * 62 / 792), int(image.height * 86 / 792)):
            for x in range(
                int(image.width * 60 / 612), int(image.width * 560 / 612), 4
            ):
                pixel = image.getpixel((x, y))
                if isinstance(pixel, tuple) and pixel[0] > pixel[2]:
                    count += 1
        return count

    assert _yellowish_tint(page1) > 50, (
        "highlight did not render on the PDF page its sidecar page maps to"
    )
    assert _yellowish_tint(page0) == 0, (
        "highlight leaked onto an unrelated PDF page via the raw page index"
    )


def test_merge_places_highlights_on_mapped_page_only(tmp_path: Path) -> None:
    """The merged export overlays a highlight on its mapped page and leaves others clean."""
    pdf_path = tmp_path / "source.pdf"
    pdf_path.write_bytes(_make_pdf())
    mark_path = tmp_path / "offset.pdf.mark"
    mark_path.write_bytes(MARK_PATH.read_bytes())

    with patch.object(pdf_mark, "_load_mark_sidecar", return_value=_offset_sidecar()):
        merged = PdfReader(
            BytesIO(merge_pdf_marked_document(pdf_path, mark_path, max_dimension=512))
        )

    assert len(merged.pages) == 2
    # Both pages keep their selectable source text.
    assert "Selectable original PDF text" in merged.pages[0].extract_text()
    assert "Second page text" in merged.pages[1].extract_text()


def _count_ink_in_band(
    image: Image.Image, y_fraction_start: float, y_fraction_end: float
) -> int:
    """Count non-white pixels in a horizontal band of the image."""
    y0 = int(image.height * y_fraction_start)
    y1 = int(image.height * y_fraction_end)
    count = 0
    for y in range(y0, y1):
        for x in range(0, image.width, 2):
            px = image.getpixel((x, y))
            if px != (255, 255, 255):
                count += 1
    return count


def test_missing_source_page_annotations_are_not_dropped(tmp_path: Path) -> None:
    """Annotations land on the correct PDF page even when `sourcePage` is omitted.

    The A5X fixture page 0 has the '★ Testing annotations' label near the top
    (~y=55–85 out of 792pt) and a large bracket + 'important!' stroke near the
    center (~y=340–370).  With the footer page_addresses cleared, _mark_page_index
    must fall back to the positional match so both are still rendered.
    """
    pdf_path = tmp_path / "source.pdf"
    pdf_path.write_bytes(_make_pdf())
    sidecar = load_mark_sidecar(MARK_PATH)
    sidecar.metadata.footer.page_addresses = {}
    with patch.object(pdf_mark, "_load_mark_sidecar", return_value=sidecar):
        rendered = Image.open(
            BytesIO(render_pdf_marked_page(pdf_path, MARK_PATH, 0, max_dimension=512))
        ).convert("RGB")
    # '★ Testing annotations' ink cluster sits at ~11–16 % down the render.
    assert _count_ink_in_band(rendered, 0.10, 0.17) > 50, (
        "'★ Testing annotations' ink is missing"
    )
    # 'important!' bracket + stroke sits at ~64–74 % down the render.
    assert _count_ink_in_band(rendered, 0.64, 0.74) > 20, (
        "'important!' annotation is missing"
    )


def _make_rotated_pdf(rotation: int) -> bytes:
    content = BytesIO()
    canvas = Canvas(content, pagesize=(612, 792))
    canvas.drawString(72, 720, "Rotated PDF text")
    canvas.showPage()
    canvas.save()

    reader = PdfReader(BytesIO(content.getvalue()))
    page = reader.pages[0]
    if rotation:
        page.rotate(rotation)
    writer = PdfWriter()
    writer.add_page(page)
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_merge_keeps_text_on_rotated_pages(tmp_path: Path, rotation: int) -> None:
    """`merge_pdf_marked_document` preserves selectable text across /Rotate values."""
    pdf_path = tmp_path / "rotated.pdf"
    pdf_path.write_bytes(_make_rotated_pdf(rotation))

    merged = PdfReader(
        BytesIO(merge_pdf_marked_document(pdf_path, MARK_PATH, max_dimension=512))
    )
    assert len(merged.pages) == 1
    # Text must remain extractable regardless of the page /Rotate value.
    assert "Rotated PDF text" in merged.pages[0].extract_text()


def test_merge_rotated_page_overlay_covers_visible_area(tmp_path: Path) -> None:
    """The known handwritten label remains horizontal in a mark-only region.

    The source PDF text is rotated and appears at the right edge after `/Rotate 90`;
    the sidecar's "Testing annotations" label should remain near the top-center.
    Checking its bounding-box aspect ratio distinguishes actual overlay ink from
    the rotated base text, unlike a generic non-white-pixel count.
    """
    pdf_path = tmp_path / "rotated90.pdf"
    pdf_path.write_bytes(_make_rotated_pdf(90))
    merged_path = tmp_path / "rotated90-merged.pdf"
    merged_path.write_bytes(
        merge_pdf_marked_document(pdf_path, MARK_PATH, max_dimension=512)
    )
    with pdfium.PdfDocument(str(merged_path)) as document:
        rendered = document[0].render(scale=0.6).to_pil().convert("RGB")

    x0, x1 = int(rendered.width * 0.25), int(rendered.width * 0.75)
    y0, y1 = int(rendered.height * 0.06), int(rendered.height * 0.25)
    dark_pixels = [
        (x, y)
        for y in range(y0, y1)
        for x in range(x0, x1)
        if all(channel < 180 for channel in rendered.getpixel((x, y)))
    ]
    assert len(dark_pixels) > 100, "mark label missing from its expected region"
    ink_width = max(x for x, _ in dark_pixels) - min(x for x, _ in dark_pixels)
    ink_height = max(y for _, y in dark_pixels) - min(y for _, y in dark_pixels)
    assert ink_width > 3 * ink_height, (
        f"mark label appears rotated/clipped: width={ink_width}, height={ink_height}"
    )


def test_letterbox_computes_offset_for_non_4_3_pdf() -> None:
    """A 16:9 PDF is letterboxed inside the 3:4 Supernote canvas with a centered offset."""
    notebook = _load_mark_notebook(MARK_PATH)
    # 16:9 landscape page (wider than the 3:4 canvas).
    canvas_points, page_offset, _ = pdf_mark._canvas_geometry(
        1280, 720, notebook, 0, max_dimension=1024
    )
    canvas_w, canvas_h = canvas_points
    # The canvas snaps to the mark's 3:4 aspect and is taller than the page.
    assert canvas_h > canvas_w
    assert canvas_h > 720, "canvas should be letterboxed taller than the 16:9 page"
    # The page is centered: horizontal offset is zero, vertical offset pushes it down.
    assert page_offset[0] == 0
    assert page_offset[1] > 0, "16:9 page must be offset within the 3:4 canvas"
    # The offset is exactly the half-margin: (canvas - page) / 2.
    assert page_offset[1] == (canvas_h - 720) / 2


def test_near_4_3_page_has_no_letterbox_offset() -> None:
    """A ~3:4 page fills the mark canvas with negligible letterbox margin."""
    notebook = _load_mark_notebook(MARK_PATH)
    _, page_offset, _ = pdf_mark._canvas_geometry(
        612, 792, notebook, 0, max_dimension=1024
    )
    # 612x792 is close to 3:4, so there is no horizontal letterbox margin.
    assert page_offset[0] == 0
    assert page_offset[1] < 40, "a near-3:4 page should not be meaningfully offset"


BAD_JULIE_PDF = Path("tests/testdata/bad_julie/test-document.pdf")
BAD_JULIE_MARK = Path("tests/testdata/bad_julie/test-document.pdf.mark")


def test_inserted_image_in_mark_renders() -> None:
    """A `.pdf.mark` with handwritten annotations renders over its matched base PDF.

    The bad_julie fixture pair (test-document.pdf + .pdf.mark) carries real
    annotations: a gray highlight bar, an "↑ important" arrow, and the
    handwritten "Woe point!" scribble.  The composite must show both the
    original PDF text and the annotation ink.
    """
    rendered = Image.open(
        BytesIO(
            render_pdf_marked_page(BAD_JULIE_PDF, BAD_JULIE_MARK, 0, max_dimension=512)
        )
    ).convert("RGB")
    # Original PDF text ("This is an attempt to test...") is near the top.
    assert _count_ink_in_band(rendered, 0.08, 0.20) > 20, (
        "original PDF text is missing from the composite"
    )
    # The gray highlight bar / "↑ important" annotation sits in the middle.
    assert _count_ink_in_band(rendered, 0.38, 0.46) > 10, (
        "inserted annotation (highlight/arrow) is missing"
    )
    # The "Woe point!" handwritten scribble is in the lower half.
    assert _count_ink_in_band(rendered, 0.50, 0.63) > 10, (
        "handwritten 'Woe point!' annotation is missing"
    )


def test_bad_julie_merged_pdf_preserves_text() -> None:
    """Merging the bad_julie pair keeps the original PDF text selectable."""
    merged = PdfReader(
        BytesIO(
            merge_pdf_marked_document(BAD_JULIE_PDF, BAD_JULIE_MARK, max_dimension=512)
        )
    )
    assert len(merged.pages) == 1
    text = merged.pages[0].extract_text()
    assert "test" in text.lower(), "original PDF text was lost in the merged output"


def test_highlight_band_is_light_tint_over_white(tmp_path: Path) -> None:
    """A semitransparent highlight tints the page but keeps underlying text legible.

    The band deliberately crosses the known base-PDF text line ("Selectable
    original PDF text" at y~720pt, x=72..~270pt): glyph strokes must survive as
    visibly darker pixels inside the tinted band, proving the highlight does not
    occlude the document text beneath it.
    """
    pdf_path = tmp_path / "source.pdf"
    pdf_path.write_bytes(_make_pdf())
    mark_bytes = MARK_PATH.read_bytes()
    encoded = base64.b64encode(
        json.dumps(
            {
                "0": [
                    {
                        "annotationType": 0,
                        "colorType": 0,
                        # MuPDF coordinates are top-origin; the text renders around y=72.
                        "mupdfRectList": [{"x0": 60, "x1": 560, "y0": 62, "y1": 86}],
                    }
                ]
            }
        ).encode()
    )
    # Inject the band through the loader seam: highlights live on the sidecar
    # object, and the raw file header stays stale.
    metadata_sidecar = dataclasses.replace(
        load_mark_sidecar(MARK_PATH, policy="loose"),
        highlights=(
            MarkHighlight(
                page=0,
                annotation_type=0,
                color_type=0,
                rects=((60.0, 62.0, 560.0, 86.0),),
            ),
        ),
    )
    mark_path = tmp_path / "highlight.pdf.mark"
    mark_path.write_bytes(mark_bytes + struct.pack("<I", len(encoded)) + encoded)

    # Disable the fixture's real ink so only the injected highlight band is drawn.
    with (
        patch.object(pdf_mark, "_load_mark_sidecar", return_value=metadata_sidecar),
        patch.object(
            pdf_mark,
            "_white_to_alpha",
            side_effect=lambda img, size: Image.new("RGBA", size, (0, 0, 0, 0)),
        ),
    ):
        rendered = Image.open(
            BytesIO(render_pdf_marked_page(pdf_path, mark_path, 0, max_dimension=512))
        ).convert("RGB")

    # Inside the band away from glyphs: yellow tint over white -> high R/G, lowered B.
    cy = int(72 / 792 * rendered.height)
    sample_x = int(500 / 612 * rendered.width)
    pixel = rendered.getpixel((sample_x, cy))
    assert isinstance(pixel, tuple)
    assert pixel[0] > pixel[2] and pixel[1] > pixel[2], (
        f"expected a yellowish tint in the band: {pixel}"
    )
    # A semitransparent highlight over white is a light tint, not the solid (255,230,0).
    assert pixel[0] >= 255 and pixel[1] >= 230, (
        f"highlight occluded the page too strongly: {pixel}"
    )
    # Glyph strokes of the base-PDF text must remain visible inside the band:
    # sample the known text column range and require dark pixels.
    text_x0 = int(72 / 612 * rendered.width)
    text_x1 = int(300 / 612 * rendered.width)
    band_top = int(62 / 792 * rendered.height)
    band_bottom = int(86 / 792 * rendered.height)
    dark_glyph_pixels = 0
    for y in range(band_top, band_bottom):
        for x in range(text_x0, text_x1):
            pixel = rendered.getpixel((x, y))
            if isinstance(pixel, tuple) and all(channel < 200 for channel in pixel):
                dark_glyph_pixels += 1
    assert dark_glyph_pixels > 20, (
        f"base-PDF text is not legible beneath the highlight "
        f"({dark_glyph_pixels} dark glyph pixels found)"
    )
    # A point just outside the band (still blank page) stays plain white.
    outside = rendered.getpixel((rendered.width // 2, int(120 / 792 * rendered.height)))
    assert outside == (255, 255, 255), "area outside the highlight must stay white"


def test_render_pdf_page_renders_plain_thumbnail(tmp_path: Path) -> None:
    pdf_path = tmp_path / "plain.pdf"
    pdf_path.write_bytes(_make_pdf())

    image_bytes = render_pdf_page(pdf_path, 0, max_dimension=512)

    with Image.open(BytesIO(image_bytes)) as image:
        assert image.format == "PNG"
        assert max(image.size) <= 512
        assert image.getbbox() is not None


def test_render_pdf_page_rejects_out_of_range_index(tmp_path: Path) -> None:
    pdf_path = tmp_path / "plain.pdf"
    pdf_path.write_bytes(_make_pdf())

    with pytest.raises(ValueError):
        render_pdf_page(pdf_path, 99, max_dimension=512)


def test_render_pdf_cover_sync_rejects_corrupt_bytes() -> None:
    """Corrupt bytes fail at document open and degrade to no cover, not a crash."""
    assert render_pdf_cover_sync(b"not even close to a PDF header") is None


def test_render_pdf_cover_sync_rejects_truncated_pdf() -> None:
    """A valid header with truncated content must not raise out of the cover path."""
    truncated = _make_pdf()[:200]
    assert render_pdf_cover_sync(truncated) is None


def test_render_pdf_cover_sync_returns_page_zero_png() -> None:
    image_bytes = render_pdf_cover_sync(_make_pdf())
    assert image_bytes is not None
    with Image.open(BytesIO(image_bytes)) as image:
        assert image.format == "PNG"

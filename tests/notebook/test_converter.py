import base64
import io
import re
import xml.etree.ElementTree as ET
import zlib
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path
from unittest.mock import patch

import pytest
from PIL import Image, ImageChops
from reportlab.pdfgen import canvas as reportlab_canvas
from syrupy.extensions.image import PNGImageSnapshotExtension

from supernote.notebook import (
    ColorPalette,
    ImageConverter,
    PdfConverter,
    PdfOutlineEntry,
    PngConverter,
    SvgConverter,
    TextConverter,
    VisibilityOverlay,
    color,
    exceptions,
    fileformat,
    load_notebook,
)
from supernote.notebook import (
    decoder as decoder_mod,
)
from supernote.notebook.color import (
    MODE_RGB,
    RGB_BLACK,
    RGB_DARK_GRAY,
    RGB_GRAY,
    RGB_WHITE,
)
from supernote.notebook.converter import build_visibility_overlay
from supernote.notebook.decoder import TextElement
from supernote.notebook.exceptions import DecoderException
from supernote.notebook.schema import RecognitionStatus

from .conftest import (
    HORIZONTAL_NOTE_PATH,
    ONE_TO_TEN_NOTE_PATH,
    STROLLER_NOTE_PATH,
    TEST_DATA_DIR,
    FakeDecoder,
)

NOTE_PATHS = sorted(
    [*TEST_DATA_DIR.glob("**/*.note"), *TEST_DATA_DIR.glob("**/*.mark")]
)


@lru_cache(maxsize=64)
def get_cached_notebook(note_path_str: str) -> fileformat.Notebook:
    return load_notebook(note_path_str)


class VisualPngSnapshotExtension(PNGImageSnapshotExtension):
    """Custom syrupy extension that stores snapshots as raw PNG files

    but compares them using pixel data difference (ImageChops) to be robust
    across different platforms and zlib/Pillow library versions.
    """

    def matches(self, *, serialized_data, snapshot_data) -> bool:
        if not serialized_data or not snapshot_data:
            return False
        try:
            img_new = Image.open(io.BytesIO(serialized_data))
            img_golden = Image.open(io.BytesIO(snapshot_data))

            if img_new.size != img_golden.size or img_new.mode != img_golden.mode:
                return False

            diff = ImageChops.difference(img_new, img_golden).getbbox()
            return diff is None
        except Exception:
            return False


def _serialize_notebook_metadata(notebook: fileformat.Notebook) -> dict:
    """Extract structural metadata that is serializable and useful for regression checks."""
    return {
        "type": notebook.type,
        "signature": notebook.signature,
        "width": notebook.width,
        "height": notebook.height,
        "total_pages": notebook.total_pages,
        "keywords": [kw.metadata.to_wire_dict() for kw in notebook.keywords],
        "titles": [t.metadata.to_wire_dict() for t in notebook.titles],
        "links": [link.metadata.to_wire_dict() for link in notebook.links],
    }


@pytest.mark.parametrize("note_path", NOTE_PATHS, ids=lambda p: p.name)
def test_notebook_metadata_snapshot(note_path: Path, snapshot) -> None:
    notebook = get_cached_notebook(str(note_path))
    metadata_snapshot = _serialize_notebook_metadata(notebook)
    assert metadata_snapshot == snapshot


@pytest.mark.parametrize("note_path", NOTE_PATHS, ids=lambda p: p.name)
def test_notebook_png_snapshots(note_path: Path, snapshot) -> None:
    notebook = get_cached_notebook(str(note_path))
    converter = PngConverter(notebook)
    total_pages = notebook.total_pages

    for p in range(total_pages):
        img = converter.convert(p)

        buf = io.BytesIO()
        img.save(buf, format="PNG", compress_level=1)
        png_bytes = buf.getvalue()

        assert png_bytes == snapshot(
            name=f"page_{p}", extension_class=VisualPngSnapshotExtension
        )


@pytest.mark.parametrize("note_path", NOTE_PATHS, ids=lambda p: p.name)
def test_notebook_text_snapshots(note_path: Path, snapshot) -> None:
    notebook = get_cached_notebook(str(note_path))
    texts = {}
    if notebook.is_realtime_recognition():
        converter = TextConverter(notebook)
        total_pages = notebook.total_pages

        for p in range(total_pages):
            texts[f"page_{p}"] = converter.convert(p)

    assert texts == snapshot


# --- ImageConverter Unit Tests ---


@pytest.mark.parametrize("bpp", [0, 7, 12])
def test_image_converter_rejects_unsupported_bit_depth(
    bpp: int, make_notebook: Callable[..., fileformat.Notebook]
) -> None:
    notebook = make_notebook(width=1, height=1)
    converter = ImageConverter(notebook)
    with pytest.raises(DecoderException, match=f"{bpp}"):
        converter._create_image_from_decoder(
            FakeDecoder(b"\x00", size=(1, 1), bpp=bpp), b"unused"
        )


@pytest.mark.parametrize(
    ("bitmap", "bpp", "expected_mode", "expected_pixel"),
    [
        (b"\x80", 8, "L", 128),
        (b"\x10\x20", 16, "I;16", 0x2010),
        (b"\x10\x20\x30", 24, "RGB", (0x10, 0x20, 0x30)),
        (b"\x10\x20\x30\xff", 32, "RGBA", (0x10, 0x20, 0x30, 0xFF)),
    ],
)
def test_image_converter_supported_bit_depths(
    bitmap: bytes,
    bpp: int,
    expected_mode: str,
    expected_pixel: int | tuple[int, ...],
    make_notebook: Callable[..., fileformat.Notebook],
) -> None:
    notebook = make_notebook(width=1, height=1)
    converter = ImageConverter(notebook)
    img = converter._create_image_from_decoder(
        FakeDecoder(bitmap, size=(1, 1), bpp=bpp), b"unused"
    )
    assert img.mode == expected_mode
    assert img.getpixel((0, 0)) == expected_pixel


def test_image_converter_16bpp_png_decoder_uses_la_mode(
    make_notebook: Callable[..., fileformat.Notebook],
) -> None:
    notebook = make_notebook(width=1, height=1)
    converter = ImageConverter(notebook)
    png_decoder = decoder_mod.PngDecoder()
    with patch.object(png_decoder, "decode", return_value=(b"\x40\xff", (1, 1), 16)):
        img = converter._create_image_from_decoder(png_decoder, b"unused")
    assert img.mode == "LA"
    assert img.getpixel((0, 0)) == (0x40, 0xFF)


def test_image_converter_nonlayered_page_and_find_decoder(
    make_notebook: Callable[..., fileformat.Notebook],
) -> None:
    notebook = make_notebook(
        width=2,
        height=2,
        pages=[
            {"PAGEID": "P0", "PROTOCOL": "RATTA_RLE"},
            {"PAGEID": "P1", "PROTOCOL": "SN_ASA_COMPRESS"},
            {"PAGEID": "P2", "PROTOCOL": "UNKNOWN_PROTO"},
        ],
    )
    converter = ImageConverter(notebook)

    # Empty content returns a blank transparent grayscale image
    blank_img = converter.convert(0)
    assert blank_img.mode == "L"
    assert blank_img.size == (2, 2)
    assert blank_img.getpixel((0, 0)) == color.TRANSPARENT

    # Non-layered page with RATTA_RLE content decodes via RattaRleDecoder
    notebook.page(0).content = bytes([decoder_mod.RattaRleDecoder.COLORCODE_BLACK, 3])
    decoded_img = converter.convert(0)
    assert decoded_img.mode == "L"
    assert decoded_img.size == (2, 2)
    assert decoded_img.getpixel((0, 0)) == color.BLACK

    # find_decoder returns FlateDecoder for SN_ASA_COMPRESS and raises on unknown protocol
    assert isinstance(
        converter.find_decoder(notebook.page(1)), decoder_mod.FlateDecoder
    )
    with pytest.raises(exceptions.UnknownDecodeProtocol, match="UNKNOWN_PROTO"):
        converter.find_decoder(notebook.page(2))


def test_image_converter_special_white_style_and_visibility_overlay(
    make_notebook: Callable[..., fileformat.Notebook],
) -> None:
    layer_info = (
        '[{"layerId": 0, "isBackgroundLayer": true, "isVisible": true}, '
        '{"layerId": 0, "isBackgroundLayer": false, "isVisible": false}, '
        '{"layerId": 1, "isBackgroundLayer": false, "isVisible": true}]'
    )
    notebook = make_notebook(
        width=2,
        height=2,
        pages=[
            {
                "PAGEID": "P1",
                "PAGESTYLE": "style_white",
                "LAYERINFO": layer_info.replace(":", "#"),
                "LAYERSEQ": "MAINLAYER,LAYER1,BGLAYER,MISSING",
                fileformat.KEY_LAYERS: [
                    {"LAYERNAME": "MAINLAYER", "LAYERPROTOCOL": "RATTA_RLE"},
                    {"LAYERNAME": "LAYER1", "LAYERPROTOCOL": "RATTA_RLE"},
                    {"LAYERNAME": "LAYER2", "LAYERPROTOCOL": "RATTA_RLE"},
                    {"LAYERNAME": "LAYER3", "LAYERPROTOCOL": "RATTA_RLE"},
                    {"LAYERNAME": "BGLAYER", "LAYERPROTOCOL": "RATTA_RLE"},
                ],
            }
        ],
    )
    page = notebook.page(0)
    page.layer(0).content = bytes([decoder_mod.RattaRleDecoder.COLORCODE_BLACK, 3])
    # LAYER1 is visible in LAYERINFO but has None content -> skipped cleanly
    page.layer(1).content = None
    # BGLAYER with style_white and SPECIAL_WHITE_STYLE_BLOCK_SIZE (0x140E) is skipped as all_blank
    page.layer(4).content = b"\x00" * ImageConverter.SPECIAL_WHITE_STYLE_BLOCK_SIZE

    converter = ImageConverter(notebook)
    overlay = build_visibility_overlay(
        background=VisibilityOverlay.DEFAULT,
        main=VisibilityOverlay.VISIBLE,
    )
    img = converter.convert(0, visibility_overlay=overlay)
    assert img.size == (2, 2)
    assert img.getpixel((0, 0)) == (0, 0, 0)


def test_image_converter_layered_page_omitted_layer_protocol_and_custom_png_bg(
    make_notebook: Callable[..., fileformat.Notebook],
) -> None:
    png_buf = io.BytesIO()
    Image.new("RGB", (2, 2), color=(200, 210, 220)).save(png_buf, format="PNG")
    custom_bg_png = png_buf.getvalue()

    layer_info = (
        '[{"layerId": -1, "isBackgroundLayer": true, "isVisible": true}, '
        '{"layerId": 0, "isBackgroundLayer": false, "isVisible": true}]'
    )
    notebook = make_notebook(
        width=2,
        height=2,
        pages=[
            {
                "PAGEID": "P1",
                "PAGESTYLE": "user_custom_template",
                "LAYERINFO": layer_info.replace(":", "#"),
                "LAYERSEQ": "MAINLAYER,BGLAYER",
                fileformat.KEY_LAYERS: [
                    {"LAYERNAME": "MAINLAYER", "LAYERBITMAP": "100"},
                    {"LAYERNAME": "BGLAYER", "LAYERBITMAP": "200"},
                ],
            }
        ],
    )
    page = notebook.page(0)
    # Pixel (0, 0) black ink, remaining 3 pixels transparent -> reveal PNG background
    page.layer(0).content = bytes(
        [
            decoder_mod.RattaRleDecoder.COLORCODE_BLACK,
            0,
            decoder_mod.RattaRleDecoder.COLORCODE_BACKGROUND,
            2,
        ]
    )
    page.layer(1).content = custom_bg_png

    converter = ImageConverter(notebook)
    rendered = converter.convert(0)
    assert rendered.size == (2, 2)
    assert rendered.getpixel((0, 0)) == (0, 0, 0)
    assert rendered.getpixel((1, 0)) == (200, 210, 220)

    # Explicit unknown protocol on a layer still raises UnknownDecodeProtocol
    page.layer(0).metadata.protocol = "BAD_LAYER_PROTO"
    with pytest.raises(exceptions.UnknownDecodeProtocol, match="BAD_LAYER_PROTO"):
        converter.convert(0)


def test_image_converter_layer_protocol_png_inkhub_bg_and_horizontal(
    make_notebook: Callable[..., fileformat.Notebook],
) -> None:
    bg_buf = io.BytesIO()
    Image.new("RGB", (3, 2), color=(180, 190, 200)).save(bg_buf, format="PNG")
    landscape_bg_png = bg_buf.getvalue()

    fg_png_buf = io.BytesIO()
    fg_img = Image.new("RGBA", (3, 2), color=(0, 0, 0, 0))
    fg_img.putpixel((2, 1), (12, 34, 56, 255))
    fg_img.save(fg_png_buf, format="PNG")
    fg_png = fg_png_buf.getvalue()

    layer_info = (
        '[{"layerId": -1, "isBackgroundLayer": true, "isVisible": true}, '
        '{"layerId": 0, "isBackgroundLayer": false, "isVisible": true}, '
        '{"layerId": 1, "isBackgroundLayer": false, "isVisible": true}]'
    )
    notebook = make_notebook(
        width=2,
        height=3,
        signature="SN_FILE_VER_20260016",
        pages=[
            {
                "PAGEID": "P1",
                "PAGESTYLE": "inkhub_planner_template",
                "ORIENTATION": "1090",
                "LAYERINFO": layer_info.replace(":", "#"),
                "LAYERSEQ": "LAYER1,MAINLAYER,BGLAYER",
                fileformat.KEY_LAYERS: [
                    {"LAYERNAME": "MAINLAYER", "LAYERPROTOCOL": "PNG"},
                    {"LAYERNAME": "LAYER1", "LAYERPROTOCOL": "PNG"},
                    {"LAYERNAME": "BGLAYER", "LAYERPROTOCOL": "PNG"},
                ],
            }
        ],
    )
    page = notebook.page(0)
    # MAINLAYER has LAYERPROTOCOL:PNG quirk with X2 RATTA_RLE bytes (pixel (0,0) dark gray, rest transparent)
    page.layer(0).content = bytes(
        [
            decoder_mod.RattaRleX2Decoder.COLORCODE_DARK_GRAY,
            0,
            decoder_mod.RattaRleX2Decoder.COLORCODE_BACKGROUND,
            4,
        ]
    )
    # LAYER1 has actual RGBA PNG content with a single opaque pixel at (2, 1)
    page.layer(1).content = fg_png
    # BGLAYER has non-user_ PAGESTYLE ("inkhub_planner_template") + landscape PNG bytes
    page.layer(2).content = landscape_bg_png

    converter = ImageConverter(notebook)
    rendered = converter.convert(0)
    assert rendered.size == (3, 2)
    assert rendered.getpixel((0, 0)) == (
        color.DARK_GRAY,
        color.DARK_GRAY,
        color.DARK_GRAY,
    )
    assert rendered.getpixel((1, 0)) == (180, 190, 200)
    assert rendered.getpixel((2, 1)) == (12, 34, 56)

    # Non-layered page with PNG protocol or PNG signature also resolves PngDecoder
    nonlayered_nb = make_notebook(
        width=3,
        height=2,
        pages=[{"PAGEID": "P_PNG", "PROTOCOL": "PNG"}],
    )
    nonlayered_nb.page(0).content = landscape_bg_png
    nonlayered_converter = ImageConverter(nonlayered_nb)
    assert isinstance(
        nonlayered_converter.find_decoder(nonlayered_nb.page(0)),
        decoder_mod.PngDecoder,
    )
    assert nonlayered_converter.convert(0).size == (3, 2)


@pytest.mark.parametrize(
    ("layer_info", "expected_visibility"),
    [
        (
            '[{"layerId": 0, "isBackgroundLayer": false, "isVisible": true}]',
            {"MAINLAYER": True},
        ),
        (
            "W3sibGF5ZXJJZCI6IDAsICJpc0JhY2tncm91bmRMYXllciI6IGZhbHNlLCAiaXNWaXNpYmxlIjogdHJ1ZX1d",
            {"MAINLAYER": True},
        ),
        (
            '[{"layerId": 0, "isBackgroundLayer": true, "isVisible": false}, '
            '{"layerId": 2, "isBackgroundLayer": false, "isVisible": true}]',
            {"BGLAYER": False, "LAYER2": True, "MAINLAYER": True},
        ),
    ],
)
def test_get_layer_visibility(
    layer_info: str,
    expected_visibility: dict[str, bool],
    make_notebook: Callable[..., fileformat.Notebook],
) -> None:
    converter = ImageConverter(make_notebook())
    page = fileformat.Page({"LAYERINFO": layer_info.replace(":", "#")})
    assert converter._get_layer_visibility(page) == expected_visibility


def test_get_layer_visibility_mark_fallback(
    make_notebook: Callable[..., fileformat.Notebook],
) -> None:
    converter = ImageConverter(make_notebook())
    page = fileformat.Page(
        {
            "LAYERINFO": "none",
            fileformat.KEY_LAYERS: [
                {"LAYERNAME": "MAINLAYER", "LAYERTYPE": "MARK"},
                {"LAYERNAME": "LAYER1", "LAYERTYPE": "NOTE"},
                {"LAYERNAME": "LAYER2", "LAYERTYPE": "NOTE"},
                {"LAYERNAME": "LAYER3", "LAYERTYPE": "NOTE"},
                {"LAYERNAME": "BGLAYER", "LAYERTYPE": "BACKGROUND"},
            ],
        }
    )
    assert converter._get_layer_visibility(page) == {
        "MAINLAYER": True,
        "LAYER1": False,
        "LAYER2": False,
        "LAYER3": False,
        "BGLAYER": False,
    }


@pytest.mark.parametrize(
    "layer_info",
    [
        "!!!not-base64!!!",  # malformed base64
        base64.b64encode(b"\xff\xfe\x00bad").decode(),  # base64 of non-UTF-8 bytes
        base64.b64encode(b"just a string").decode(),  # base64 of non-JSON text
        "not json at all {{{",  # neither JSON nor decodable base64 JSON
        "123",  # valid JSON primitive, not a list
        "[1, 2]",  # valid JSON list of non-dict items
    ],
)
def test_get_layer_visibility_malformed_payload(
    layer_info: str, make_notebook: Callable[..., fileformat.Notebook]
) -> None:
    converter = ImageConverter(make_notebook())
    with pytest.raises(exceptions.ParserException, match="invalid layer info payload"):
        page = fileformat.Page({"LAYERINFO": layer_info})
        converter._get_layer_visibility(page)


# --- TextConverter Unit Tests ---


def test_text_converter_formatting(
    make_notebook: Callable[..., fileformat.Notebook],
) -> None:
    notebook = make_notebook(
        header={"FILE_TYPE": "NOTE", "FILE_RECOGN_TYPE": "1"},
        pages=[
            {"PAGEID": "P1", "RECOGNSTATUS": str(fileformat.Page.RECOGNSTATUS_DONE)}
        ],
    )
    notebook.page(0).recogn_text = b"dummy_binary"

    elements = [
        TextElement(label="Hello", y=10),
        TextElement(label="world", y=12),  # gap <= 3 -> space
        TextElement(label="!", y=12),  # punctuation cleanup -> "world!"
        TextElement(label="This is a new line", y=20),  # gap > 3 -> newline
        TextElement(
            label=" ( with parens ) ", y=20
        ),  # punctuation cleanup -> "(with parens)"
    ]

    with patch("supernote.notebook.decoder.TextDecoder.decode", return_value=elements):
        converter = TextConverter(notebook)
        result = converter.convert(0)

    assert result == "Hello world!\nThis is a new line (with parens)"


def test_text_converter_edge_cases(sample_notebook: fileformat.Notebook) -> None:
    converter = TextConverter(sample_notebook)

    # non-realtime notebook returns None
    assert converter.convert(0) is None

    # status != RECOGNSTATUS_DONE
    sample_notebook.metadata.header.file_recogn_type = 1
    sample_notebook.page(0).metadata.recogn_status = RecognitionStatus.NONE
    assert converter.convert(0) is None

    # decode returns None
    sample_notebook.page(0).metadata.recogn_status = RecognitionStatus.DONE
    with patch("supernote.notebook.decoder.TextDecoder.decode", return_value=None):
        assert converter.convert(0) is None


# --- SVG Converter Tests ---


def test_svg_converter_export(sample_notebook: fileformat.Notebook) -> None:
    converter = SvgConverter(sample_notebook)
    svg_str = converter.convert(0)
    assert isinstance(svg_str, str)
    assert "<svg" in svg_str
    assert "</svg>" in svg_str


def test_svg_converter_horizontal_and_visibility() -> None:
    notebook = load_notebook(str(HORIZONTAL_NOTE_PATH))
    custom_palette = ColorPalette(
        MODE_RGB,
        (RGB_BLACK, RGB_DARK_GRAY, RGB_GRAY, RGB_WHITE),
    )
    converter = SvgConverter(notebook, palette=custom_palette)

    vo_invisible_bg = build_visibility_overlay(background=VisibilityOverlay.INVISIBLE)
    svg_str = converter.convert(0, visibility_overlay=vo_invisible_bg)
    assert isinstance(svg_str, str)
    assert "<svg" in svg_str


def test_svg_converter_traces_x2_intermediate_grayscale_shades_without_spurious_white(
    make_notebook: Callable[..., fileformat.Notebook],
) -> None:
    """X2 intermediate shades (1..253) trace in painter's order with bbox offset and no spurious white."""
    bg = decoder_mod.RattaRleX2Decoder.COLORCODE_BACKGROUND
    # 8x8 canvas with non-canonical X2 shades offset away from (0, 0) to verify bbox offsets:
    # black bucket (40) at x=4..7, y=4..5; darkgray (120) at x=2..5, y=2..3; gray (220/240) at x=0..3, y=6..7
    rows = [
        bytes([bg, 7]),
        bytes([bg, 7]),
        bytes([bg, 1, 120, 3, bg, 1]),
        bytes([bg, 1, 120, 3, bg, 1]),
        bytes([bg, 3, 40, 3]),
        bytes([bg, 3, 40, 3]),
        bytes([220, 3, bg, 3]),
        bytes([240, 3, bg, 3]),
    ]
    layer_info = '[{"layerId":0,"isBackgroundLayer":false,"isVisible":true}]'.replace(
        ":", "#"
    )
    notebook = make_notebook(
        width=8,
        height=8,
        signature="SN_FILE_VER_20260016",
        pages=[
            {
                "PAGEID": "P1",
                "LAYERINFO": layer_info,
                "LAYERSEQ": "MAINLAYER",
                fileformat.KEY_LAYERS: [
                    {"LAYERNAME": "MAINLAYER", "LAYERPROTOCOL": "RATTA_RLE"}
                ],
            }
        ],
    )
    notebook.page(0).layer(0).content = b"".join(rows)

    vo_no_bg = build_visibility_overlay(background=VisibilityOverlay.INVISIBLE)
    svg_str = SvgConverter(notebook).convert(0, visibility_overlay=vo_no_bg)
    paths = [
        (elem.attrib["fill"], elem.attrib["d"])
        for elem in ET.fromstring(svg_str)
        if elem.tag.endswith("path")
    ]
    assert [fill for fill, _ in paths] == ["#c9c9c9", "#9d9d9d", "#000000"]
    # Black block sits at x=4..8, y=4..6; verify bbox offset is applied to the black path
    black_d = paths[2][1]
    assert "M 4" in black_d or "4.0" in black_d


def test_svg_converter_handles_20260016_white_ink_and_calligraphy_fixtures() -> None:
    """Real Chauvet 20260016 fixtures preserve white ink and multi-shade calligraphy in SVG."""
    vo_no_bg = build_visibility_overlay(background=VisibilityOverlay.INVISIBLE)

    stroke_nb = get_cached_notebook(
        str(
            TEST_DATA_DIR
            / "philips"
            / "stroke-n5-20260016-isolation-tools-colors-widths.note"
        )
    )
    # Page 4 (0-based) contains black and opaque white marker strokes
    white_svg = SvgConverter(stroke_nb).convert(4, visibility_overlay=vo_no_bg)
    assert 'fill="#000000"' in white_svg
    assert 'fill="#fefefe"' in white_svg

    cal_nb = get_cached_notebook(
        str(TEST_DATA_DIR / "philips" / "caligraphy-n5-20260016-widths-erase.note")
    )
    cal_svg = SvgConverter(cal_nb).convert(0, visibility_overlay=vo_no_bg)
    assert 'fill="#000000"' in cal_svg
    assert 'fill="#9d9d9d"' in cal_svg
    assert 'fill="#c9c9c9"' in cal_svg
    assert 'fill="#fefefe"' not in cal_svg


# --- PDF Converter Tests ---


def test_pdf_converter_basic_export(sample_notebook: fileformat.Notebook) -> None:
    pdf_converter = PdfConverter(sample_notebook)

    pdf_bytes = pdf_converter.convert(0)
    assert pdf_bytes.startswith(b"%PDF-")

    all_pdf_bytes = pdf_converter.convert(-1)
    assert all_pdf_bytes.startswith(b"%PDF-")

    list_pdf_bytes = pdf_converter.convert([0])
    assert list_pdf_bytes.startswith(b"%PDF-")


def test_pdf_converter_keywords_and_landscape() -> None:
    notebook = load_notebook(str(STROLLER_NOTE_PATH))
    pdf_converter = PdfConverter(notebook)

    pdf_bytes = pdf_converter.convert(0, enable_keyword=True)
    assert pdf_bytes.startswith(b"%PDF-")

    horiz_nb = load_notebook(str(HORIZONTAL_NOTE_PATH))
    horiz_pdf_converter = PdfConverter(horiz_nb)
    horiz_pdf_bytes = horiz_pdf_converter.convert(0)
    assert horiz_pdf_bytes.startswith(b"%PDF-")


def test_pdf_converter_links(sample_notebook: fileformat.Notebook) -> None:
    page0 = sample_notebook.page(0)
    page0.metadata.page_id = "P0001"

    web_url_b64 = base64.b64encode(b"https://example.com").decode()
    l_internal = fileformat.Link(
        {
            "LINKTYPE": "0",
            "LINKINOUT": "0",
            "LINKRECT": "10,20,30,40",
            "LINKTIMESTAMP": "12345",
            "LINKFILE": "test.note",
            "LINKFILEID": str(sample_notebook.file_id),
            "PAGEID": "P0001",
        },
        page_number=0,
    )

    l_web = fileformat.Link(
        {
            "LINKTYPE": "4",
            "LINKINOUT": "0",
            "LINKRECT": "50,60,70,80",
            "LINKTIMESTAMP": "12345",
            "LINKFILE": web_url_b64,
            "LINKFILEID": "none",
            "PAGEID": "none",
        },
        page_number=0,
    )

    l_in = fileformat.Link(
        {
            "LINKTYPE": "0",
            "LINKINOUT": "1",  # DIRECTION_IN (should be ignored)
            "LINKRECT": "10,20,30,40",
            "LINKTIMESTAMP": "12345",
            "LINKFILE": "test.note",
            "LINKFILEID": "none",
            "PAGEID": "none",
        },
        page_number=0,
    )

    l_other_page = fileformat.Link(
        {
            "LINKTYPE": "0",
            "LINKINOUT": "0",
            "LINKRECT": "10,20,30,40",
            "LINKTIMESTAMP": "12345",
            "LINKFILE": "test.note",
            "LINKFILEID": str(sample_notebook.file_id),
            "PAGEID": "P0001",
        },
        page_number=99,
    )

    sample_notebook.links = [l_internal, l_web, l_in, l_other_page]

    pdf_converter = PdfConverter(sample_notebook)
    pdf_bytes = pdf_converter.convert(0, enable_link=True)
    assert pdf_bytes.startswith(b"%PDF-")


def test_pdf_converter_landscape_link_and_keyword_rects_use_landscape_height(
    make_notebook: Callable[..., fileformat.Notebook],
) -> None:
    """Landscape pages compute PDF link and keyword annotation rects against landscape page height."""
    layer_info = '[{"layerId":0,"isBackgroundLayer":false,"isVisible":true}]'.replace(
        ":", "#"
    )
    notebook = make_notebook(
        width=100,
        height=200,
        pages=[
            {
                "PAGEID": "P_LANDSCAPE",
                "ORIENTATION": "1090",
                "LAYERINFO": layer_info,
                "LAYERSEQ": "MAINLAYER",
                fileformat.KEY_LAYERS: [
                    {"LAYERNAME": "MAINLAYER", "LAYERPROTOCOL": "RATTA_RLE"}
                ],
            }
        ],
    )
    # Layered landscape page renders to (200, 100)
    notebook.page(0).layer(0).content = None
    notebook.links = [
        fileformat.Link(
            {
                "LINKTYPE": "4",
                "LINKINOUT": "0",
                "LINKRECT": "20,10,40,20",
                "LINKFILE": base64.b64encode(b"https://example.com").decode(),
            },
            page_number=0,
        )
    ]
    notebook.keywords = [
        fileformat.Keyword(
            {
                "KEYWORDPAGE": "1",
                "KEYWORDRECT": "20,10,40,20",
                "KEYWORDRECTORI": "20,10,40,20",
                "KEYWORD": "landscape-tag",
            }
        )
    ]

    pdf_converter = PdfConverter(notebook)
    # Landscape A4 is (height, width) = (841.89, 595.28)
    expected_w, expected_h = pdf_converter.pagesize[1], pdf_converter.pagesize[0]
    scale_x, scale_y = expected_w / 200.0, expected_h / 100.0
    expected_rect = (
        20 * scale_x,
        expected_h - 10 * scale_y,
        60 * scale_x,
        expected_h - 30 * scale_y,
    )

    recorded_link_rects: list[tuple[float, float, float, float]] = []
    recorded_kw_rects: list[tuple[float, float, float, float]] = []
    orig_link_url = reportlab_canvas.Canvas.linkURL
    orig_text_ann = reportlab_canvas.Canvas.textAnnotation

    def _spy_link_url(self, url, rect, *args, **kwargs):
        recorded_link_rects.append(rect)
        return orig_link_url(self, url, rect, *args, **kwargs)

    def _spy_text_ann(self, contents, rect, *args, **kwargs):
        recorded_kw_rects.append(rect)
        return orig_text_ann(self, contents, rect, *args, **kwargs)

    with (
        patch.object(reportlab_canvas.Canvas, "linkURL", _spy_link_url),
        patch.object(reportlab_canvas.Canvas, "textAnnotation", _spy_text_ann),
    ):
        pdf_bytes = pdf_converter.convert(0, enable_link=True, enable_keyword=True)

    assert pdf_bytes.startswith(b"%PDF-")
    assert len(recorded_link_rects) == 1
    assert recorded_link_rects[0] == pytest.approx(expected_rect)
    assert len(recorded_kw_rects) == 1
    assert recorded_kw_rects[0] == pytest.approx(expected_rect)


_PDF_STREAM_RE = re.compile(rb"stream\r?\n(.*?)\r?\n?endstream", re.DOTALL)


def _extract_decompressed_pdf_streams(pdf_bytes: bytes) -> list[bytes]:
    """Return decompressed content streams from a ReportLab-generated PDF."""
    streams: list[bytes] = []
    for match in _PDF_STREAM_RE.finditer(pdf_bytes):
        data = match.group(1).strip()
        if data.endswith(b"~>"):
            data = base64.a85decode(data[:-2])
        try:
            streams.append(zlib.decompress(data))
        except zlib.error:
            streams.append(data)
    return streams


def test_pdf_converter_embeds_invisible_page_texts(
    make_notebook: Callable[..., fileformat.Notebook],
) -> None:
    notebook = make_notebook(
        width=10,
        height=10,
        pages=[{"PAGEID": "P0"}, {"PAGEID": "P1"}],
    )
    pdf_bytes = PdfConverter(notebook).convert(
        -1,
        page_texts={0: "Alpha agenda notes", 1: "Beta retrospective"},
    )

    joined = b"\n".join(_extract_decompressed_pdf_streams(pdf_bytes))
    assert b"3 Tr" in joined
    assert b"Alpha agenda notes" in joined
    assert b"Beta retrospective" in joined


def test_pdf_converter_omits_invisible_text_when_blank(
    make_notebook: Callable[..., fileformat.Notebook],
) -> None:
    notebook = make_notebook(width=10, height=10, pages=[{"PAGEID": "P0"}])
    pdf_bytes = PdfConverter(notebook).convert(0, page_texts={0: "   \n\t  "})

    joined = b"\n".join(_extract_decompressed_pdf_streams(pdf_bytes))
    assert b"3 Tr" not in joined


def test_pdf_converter_wraps_and_scales_dense_page_text(
    make_notebook: Callable[..., fileformat.Notebook],
) -> None:
    notebook = make_notebook(width=10, height=10, pages=[{"PAGEID": "P0"}])
    dense_text = "\n".join(
        f"Line {idx:03d}: " + "handwritten transcript words " * 6 for idx in range(120)
    )
    pdf_bytes = PdfConverter(notebook).convert(0, page_texts={0: dense_text})

    joined = b"\n".join(_extract_decompressed_pdf_streams(pdf_bytes))
    assert b"3 Tr" in joined
    assert b"Line 000:" in joined
    assert b"Line 119:" in joined
    font_match = re.search(rb"/F1 ([0-9.]+) Tf\s+[0-9.]+ TL\s+3 Tr", joined)
    assert font_match is not None
    assert float(font_match.group(1)) < 10.0


def test_pdf_converter_uses_cid_font_for_cjk_text(
    make_notebook: Callable[..., fileformat.Notebook],
) -> None:
    notebook = make_notebook(width=10, height=10, pages=[{"PAGEID": "P0"}])
    pdf_bytes = PdfConverter(notebook).convert(
        0,
        page_texts={0: "Meeting 日本語 中文笔记"},
    )

    assert b"/STSong-Light" in pdf_bytes
    joined = b"\n".join(_extract_decompressed_pdf_streams(pdf_bytes))
    assert b"3 Tr" in joined
    assert b"(nnn)" not in joined


def test_pdf_converter_embeds_toc_outline_entries(
    make_notebook: Callable[..., fileformat.Notebook],
) -> None:
    # Omit PAGEID to verify outline bookmarks do not depend on firmware PAGEID.
    notebook = make_notebook(width=10, height=10, pages=[{}, {}])
    pdf_bytes = PdfConverter(notebook).convert(
        -1,
        toc_entries=[
            PdfOutlineEntry(title="Chapter One", page_index=0, level=1),
            PdfOutlineEntry(title="Section A", page_index=1, level=2),
        ],
    )

    assert b"/Outlines" in pdf_bytes
    assert b"(Chapter One)" in pdf_bytes
    assert b"(Section A)" in pdf_bytes


def test_pdf_converter_normalizes_non_contiguous_outline_levels(
    make_notebook: Callable[..., fileformat.Notebook],
) -> None:
    notebook = make_notebook(width=10, height=10, pages=[{"PAGEID": "P0"}])
    recorded: list[tuple[str, int]] = []
    orig_add_outline = reportlab_canvas.Canvas.addOutlineEntry

    def _record_outline(
        self: reportlab_canvas.Canvas,
        title: str,
        key: str,
        level: int = 0,
        closed: int | None = None,
    ) -> None:
        recorded.append((title, level))
        orig_add_outline(self, title, key, level=level, closed=closed)

    with patch.object(reportlab_canvas.Canvas, "addOutlineEntry", _record_outline):
        pdf_bytes = PdfConverter(notebook).convert(
            0,
            toc_entries=[
                PdfOutlineEntry(title="First H3", page_index=0, level=3),
                PdfOutlineEntry(title="Sibling H3", page_index=0, level=3),
                PdfOutlineEntry(title="Child H4", page_index=0, level=4),
                PdfOutlineEntry(title="Top H1", page_index=0, level=1),
                PdfOutlineEntry(title="Deep H4", page_index=0, level=4),
                PdfOutlineEntry(title="Shallower H2", page_index=0, level=2),
            ],
        )

    assert recorded == [
        ("First H3", 0),
        ("Sibling H3", 0),
        ("Child H4", 1),
        ("Top H1", 0),
        ("Deep H4", 1),
        ("Shallower H2", 1),
    ]
    assert b"/Outlines" in pdf_bytes
    for title, _ in recorded:
        assert f"({title})".encode() in pdf_bytes


def test_pdf_converter_filters_toc_entries_for_partial_page_export(
    make_notebook: Callable[..., fileformat.Notebook],
) -> None:
    notebook = make_notebook(
        width=10,
        height=10,
        pages=[{"PAGEID": "P0"}, {"PAGEID": "P1"}],
    )
    pdf_bytes = PdfConverter(notebook).convert(
        [1],
        toc_entries=[
            PdfOutlineEntry(title="Excluded Page Zero", page_index=0, level=1),
            PdfOutlineEntry(title="   ", page_index=1, level=1),
            PdfOutlineEntry(title="Included Page One", page_index=1, level=2),
        ],
    )

    assert b"/Outlines" in pdf_bytes
    assert b"(Included Page One)" in pdf_bytes
    assert b"(Excluded Page Zero)" not in pdf_bytes


def test_single_page_load_and_convert() -> None:
    """Verify loading a single page with page_number loads only that page's bitmaps and produces identical PNG output."""
    full_nb = load_notebook(str(ONE_TO_TEN_NOTE_PATH))
    full_converter = ImageConverter(full_nb)

    target_page = 3
    single_nb = load_notebook(str(ONE_TO_TEN_NOTE_PATH), page_number=target_page)
    single_converter = ImageConverter(single_nb)

    full_img = full_converter.convert(target_page)
    single_img = single_converter.convert(target_page)

    assert full_img.tobytes() == single_img.tobytes()

    with pytest.raises(ValueError, match="out of range"):
        load_notebook(str(ONE_TO_TEN_NOTE_PATH), page_number=999)

    with pytest.raises(ValueError, match="loaded with only page_number=3"):
        single_converter.convert(0)


HEADING_NOTE_PATH = (
    TEST_DATA_DIR / "philips" / "heading-n5-20260016-backgrounds-marker.note"
)
LEGACY_TITLE_NOTE_PATH = TEST_DATA_DIR / "philips" / "test.note"


def _title_png_bytes(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG", compress_level=1)
    return buf.getvalue()


@pytest.mark.parametrize(
    ("note_path", "expected_titles"),
    [
        # Modern firmware (2026 N5): TITLEBITMAP is cropped to TITLERECT.
        (HEADING_NOTE_PATH, 4),
        # Legacy firmware (SN_FILE_VER_20220011): TITLEBITMAP is a full page.
        (LEGACY_TITLE_NOTE_PATH, 2),
    ],
    ids=lambda v: v.name if isinstance(v, Path) else None,
)
def test_convert_title_snapshots(
    note_path: Path, expected_titles: int, snapshot
) -> None:
    notebook = get_cached_notebook(str(note_path))
    converter = ImageConverter(notebook)

    assert len(notebook.titles) == expected_titles
    for idx, title in enumerate(notebook.titles):
        assert title.metadata.rect is not None
        img = converter.convert_title(title)

        assert img.size == (title.metadata.rect.width, title.metadata.rect.height)
        assert img.mode == "L"
        assert _title_png_bytes(img) == snapshot(
            name=f"title_{idx}", extension_class=VisualPngSnapshotExtension
        )


def test_convert_title_raises_when_bitmap_missing() -> None:
    converter = ImageConverter(get_cached_notebook(str(HEADING_NOTE_PATH)))
    empty_title = fileformat.Title({"TITLERECT": "0,0,100,40"}, content=None)

    with pytest.raises(DecoderException, match="no bitmap content"):
        converter.convert_title(empty_title)


def test_convert_title_raises_when_rect_missing() -> None:
    notebook = get_cached_notebook(str(LEGACY_TITLE_NOTE_PATH))
    converter = ImageConverter(notebook)
    rectless_title = fileformat.Title(
        {"TITLEPROTOCOL": "RATTA_RLE"},
        content=notebook.titles[0].content,
        page_number=0,
    )

    with pytest.raises(DecoderException, match="no TITLERECT"):
        converter.convert_title(rectless_title)


@pytest.mark.parametrize(
    "rect_wire",
    [
        "0,0,16384,16384",  # oversized: would expand a tiny RLE payload to ~268 MB
        "1300,1800,400,400",  # extends past the bottom-right page edge
        "-10,0,100,40",  # negative origin
        "0,0,0,40",  # zero width
    ],
)
def test_convert_title_rejects_rect_outside_page(rect_wire: str) -> None:
    notebook = get_cached_notebook(str(LEGACY_TITLE_NOTE_PATH))
    converter = ImageConverter(notebook)
    # 0x61/0xFF pairs each expand to 0x4000 black pixels.
    bomb_payload = bytes([0x61, 0xFF]) * 16384
    title = fileformat.Title(
        {"TITLERECT": rect_wire, "TITLEPROTOCOL": "RATTA_RLE"},
        content=bomb_payload,
        page_number=0,
    )

    with pytest.raises(DecoderException, match="outside page bounds"):
        converter.convert_title(title)


def test_convert_title_corrupt_crop_reports_crop_error() -> None:
    """When both cropped and full-page decodes fail, surface the cropped-size error."""
    converter = ImageConverter(get_cached_notebook(str(LEGACY_TITLE_NOTE_PATH)))
    title = fileformat.Title(
        {"TITLERECT": "0,0,10,10", "TITLEPROTOCOL": "RATTA_RLE"},
        content=bytes([0x61, 0x05]),
        page_number=0,
    )

    with pytest.raises(DecoderException, match="expected = 100$"):
        converter.convert_title(title)


@pytest.mark.parametrize("page_number", [-1, 99])
def test_convert_title_rejects_out_of_range_page_number(page_number: int) -> None:
    notebook = get_cached_notebook(str(LEGACY_TITLE_NOTE_PATH))
    converter = ImageConverter(notebook)
    title = fileformat.Title(
        {"TITLERECT": "0,0,10,10", "TITLEPROTOCOL": "RATTA_RLE"},
        content=notebook.titles[0].content,
        page_number=page_number,
    )

    with pytest.raises(DecoderException, match="out of range"):
        converter.convert_title(title)


def test_image_converter_x2_multilayer_white_cover_intermediate_gray_and_hidden_layer(
    make_notebook: Callable[..., fileformat.Notebook],
) -> None:
    """X2 multi-layer compositing preserves intermediate grayscale, white-over-black cover, PNG bg, and hidden layers."""
    bg_buf = io.BytesIO()
    Image.new("RGB", (2, 2), color=(210, 210, 210)).save(bg_buf, format="PNG")
    bg_png = bg_buf.getvalue()

    layer_info_b64 = base64.b64encode(
        b'[{"layerId":2,"name":"Plugin #Hidden","isBackgroundLayer":false,"isVisible":false},'
        b'{"layerId":1,"name":"White Cover","isBackgroundLayer":false,"isVisible":true},'
        b'{"layerId":0,"name":"Main Layer","isBackgroundLayer":false,"isVisible":true},'
        b'{"layerId":-1,"name":"Background","isBackgroundLayer":true,"isVisible":true}]'
    ).decode("ascii")

    notebook = make_notebook(
        width=2,
        height=2,
        signature="SN_FILE_VER_20260016",
        pages=[
            {
                "PAGEID": "P1",
                "PAGESTYLE": "user_plugin_grid",
                "LAYERINFO": layer_info_b64,
                "LAYERSEQ": "LAYER2,LAYER1,MAINLAYER,BGLAYER",
                fileformat.KEY_LAYERS: [
                    {"LAYERNAME": "MAINLAYER", "LAYERPROTOCOL": "RATTA_RLE"},
                    {"LAYERNAME": "LAYER1", "LAYERPROTOCOL": "RATTA_RLE"},
                    {"LAYERNAME": "LAYER2", "LAYERPROTOCOL": "RATTA_RLE"},
                    {"LAYERNAME": "BGLAYER", "LAYERTYPE": "BACKGROUND"},
                ],
            }
        ],
    )
    page = notebook.page(0)
    bg_code = decoder_mod.RattaRleX2Decoder.COLORCODE_BACKGROUND
    black_code = decoder_mod.RattaRleX2Decoder.COLORCODE_BLACK
    white_code = decoder_mod.RattaRleX2Decoder.COLORCODE_WHITE
    # (0,0)=black, (1,0)=black (covered by LAYER1 white), (0,1)=intermediate X2 shade 120, (1,1)=transparent
    page.layer(0).content = bytes([black_code, 1, 120, 0, bg_code, 0])
    # LAYER1: opaque white at (1,0) masking MAINLAYER black, transparent elsewhere
    page.layer(1).content = bytes([bg_code, 0, white_code, 0, bg_code, 1])
    # LAYER2 (hidden): black ink at (1,1)
    page.layer(2).content = bytes([bg_code, 2, black_code, 0])
    page.layer(3).content = bg_png

    assert page.has_ink is True
    assert page.has_hidden_ink is True

    converter = ImageConverter(notebook)
    rendered = converter.convert(0)
    assert rendered.getpixel((0, 0)) == (0, 0, 0)
    assert rendered.getpixel((1, 0)) == (color.WHITE, color.WHITE, color.WHITE)
    assert rendered.getpixel((0, 1)) == (120, 120, 120)
    assert rendered.getpixel((1, 1)) == (210, 210, 210)

    revealed = converter.convert(
        0, visibility_overlay=build_visibility_overlay(layer2=VisibilityOverlay.VISIBLE)
    )
    assert revealed.getpixel((1, 1)) == (0, 0, 0)

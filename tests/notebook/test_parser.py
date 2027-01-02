import base64
import hashlib
import io
import struct
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from PIL import Image, ImageDraw

from supernote.notebook import (
    ImageConverter,
    PdfConverter,
    SupernoteMetadata,
    encoder,
    exceptions,
    fileformat,
    load,
    load_notebook,
    parse_metadata,
)
from supernote.notebook.parser import (
    SupernoteParser,
    SupernoteXParser,
    load_title_bitmaps,
)
from supernote.notebook.schema import (
    EquipmentType,
    FileType,
    HeaderMetadata,
    LayerName,
    LayerProtocol,
    LinkDirection,
    LinkType,
    encode_parameters,
)

from .conftest import (
    SyntheticLayer,
    blank_rle_x2,
    build_synthetic_note,
    encode_b64_layer_info,
    encode_hash_layer_info,
    png_bytes,
)


def _pack_block(payload: bytes) -> bytes:
    return len(payload).to_bytes(fileformat.LENGTH_FIELD_SIZE, "little") + payload


def _build_x_stream(
    *,
    header: bytes = b"<FILE_TYPE:NOTE>",
    footer_extra: bytes = b"",
    extra_blocks: list[bytes] | None = None,
    include_file_feature: bool = True,
) -> io.BytesIO:
    prefix = b"noteSN_FILE_VER_20230015"
    cursor = len(prefix)
    chunks = [prefix]

    header_addr = cursor
    header_block = _pack_block(header)
    chunks.append(header_block)
    cursor += len(header_block)

    for block in extra_blocks or []:
        chunks.append(block)
        cursor += len(block)

    footer_addr = cursor
    footer_payload = (
        f"<FILE_FEATURE:{header_addr}>".encode("ascii") if include_file_feature else b""
    ) + footer_extra
    footer_block = _pack_block(footer_payload)
    chunks.append(footer_block)
    chunks.append(b"tail")
    chunks.append(footer_addr.to_bytes(fileformat.ADDRESS_SIZE, "little"))
    return io.BytesIO(b"".join(chunks))


def test_load_notebook_valid_and_single_page(test_note_path: Path) -> None:
    notebook = load_notebook(test_note_path, page_number=0)
    assert notebook.total_pages >= 1
    assert notebook.page(0) is not None


@pytest.mark.parametrize(
    "payload",
    [
        b"",
        b"ab",
        b"\x89PNG\r\n\x1a\n" + b"\x00" * 32,
    ],
)
def test_parse_metadata_rejects_short_or_binary_header_as_unsupported_format(
    payload: bytes,
) -> None:
    with pytest.raises(exceptions.UnsupportedFileFormat):
        parse_metadata(io.BytesIO(payload))


def test_parse_metadata_rejects_missing_or_invalid_file_feature() -> None:
    missing_stream = _build_x_stream(
        include_file_feature=False, footer_extra=b"<PAGE1:0>"
    )
    with pytest.raises(exceptions.ParserException, match="FILE_FEATURE"):
        parse_metadata(missing_stream)

    duplicate_stream = _build_x_stream(
        include_file_feature=True, footer_extra=b"<FILE_FEATURE:24>"
    )
    with pytest.raises(exceptions.ParserException, match="FILE_FEATURE"):
        parse_metadata(duplicate_stream)

    non_int_stream = _build_x_stream(
        include_file_feature=False, footer_extra=b"<FILE_FEATURE:corrupt>"
    )
    with pytest.raises(exceptions.ParserException, match="FILE_FEATURE"):
        parse_metadata(non_int_stream)


def test_parse_metadata_allows_zero_pages_and_rejects_invalid_page_addresses() -> None:
    zero_page_stream = _build_x_stream()
    metadata = parse_metadata(zero_page_stream)
    assert metadata.pages == []
    assert metadata.total_pages == 0

    invalid_page_stream = _build_x_stream(footer_extra=b"<PAGE1:not_an_int>")
    with pytest.raises(exceptions.ParserException, match="PAGE1"):
        parse_metadata(invalid_page_stream)

    duplicate_page_stream = _build_x_stream(footer_extra=b"<PAGE1:0><PAGE1:0>")
    with pytest.raises(exceptions.ParserException, match="PAGE1"):
        parse_metadata(duplicate_page_stream)


def test_a5_parser_rejects_missing_or_invalid_page_address() -> None:
    prefix = b"SN_FILE_ASA_20190529"
    header_addr = len(prefix)
    header_block = _pack_block(b"<FILE_TYPE:NOTE>")
    footer_addr = header_addr + len(header_block)
    footer_block = _pack_block(f"<FILE_FEATURE:{header_addr}>".encode("ascii"))
    stream = io.BytesIO(
        prefix
        + header_block
        + footer_block
        + footer_addr.to_bytes(fileformat.ADDRESS_SIZE, "little")
    )
    with pytest.raises(exceptions.ParserException, match="PAGE"):
        parse_metadata(stream)


def test_parse_metadata_rejects_non_utf8_metadata_block() -> None:
    corrupt_header_stream = _build_x_stream(header=b"\xff\xfe\xfd")
    with pytest.raises(
        exceptions.ParserException, match="invalid UTF-8 metadata block"
    ):
        parse_metadata(corrupt_header_stream)


def test_parse_metadata_handles_empty_or_corrupt_keyword_blocks() -> None:
    prefix_len = len(b"noteSN_FILE_VER_20230015") + len(
        _pack_block(b"<FILE_TYPE:NOTE>")
    )
    kw_zero_block = _pack_block(b"<KEYWORDPAGE:1><KEYWORDSITE:0>")
    stream_zero = _build_x_stream(
        extra_blocks=[kw_zero_block],
        footer_extra=f"<KEYWORD_00010000:{prefix_len}>".encode("ascii"),
    )
    meta = parse_metadata(stream_zero)
    assert meta.footer.keywords[0].keyword == ""

    bad_kw_content = _pack_block(b"\xff\xfe")
    kw_bad_utf8_addr = prefix_len + len(bad_kw_content)
    kw_bad_utf8_block = _pack_block(
        f"<KEYWORDPAGE:1><KEYWORDSITE:{prefix_len}>".encode("ascii")
    )
    stream_bad_utf8 = _build_x_stream(
        extra_blocks=[bad_kw_content, kw_bad_utf8_block],
        footer_extra=f"<KEYWORD_00010000:{kw_bad_utf8_addr}>".encode("ascii"),
    )
    with pytest.raises(
        exceptions.ParserException, match="invalid UTF-8 keyword content"
    ):
        parse_metadata(stream_bad_utf8)


def test_load_rejects_nonlayered_page_missing_data_offset() -> None:
    prefix = b"SN_FILE_ASA_20190529"
    header_addr = len(prefix)
    header_block = _pack_block(b"<FILE_TYPE:NOTE>")
    page_addr = header_addr + len(header_block)
    page_block = _pack_block(b"<PAGESTYLE:style_white>")
    footer_addr = page_addr + len(page_block)
    footer_block = _pack_block(
        f"<FILE_FEATURE:{header_addr}><PAGE:{page_addr}>".encode("ascii")
    )
    stream = io.BytesIO(
        prefix
        + header_block
        + page_block
        + footer_block
        + footer_addr.to_bytes(fileformat.ADDRESS_SIZE, "little")
    )
    with pytest.raises(exceptions.ParserException, match="DATA"):
        load(stream)


def test_parse_metadata_full_header(test_note_path: Path) -> None:
    with test_note_path.open("rb") as fd:
        notebook: SupernoteMetadata = parse_metadata(fd)
    assert notebook.header == HeaderMetadata(
        file_type=FileType.NOTE,
        apply_equipment=EquipmentType.N6,
        final_operation_page=1,
        final_operation_layer=1,
        device_dpi=0,
        soft_dpi=0,
        file_parse_type=0,
        ratta_etmd=0,
        file_id="F202512072214597017338I6OJBpDccy1",
        file_recogn_type=0,
        file_recogn_language=None,
        horizontal_check=0,
        is_old_apply_equipment=1,
        antialiasing_convert=2,
    )
    assert notebook.header.to_wire_dict() == {
        "FILE_TYPE": "NOTE",
        "APPLY_EQUIPMENT": "N6",
        "FINALOPERATION_PAGE": "1",
        "FINALOPERATION_LAYER": "1",
        "DEVICE_DPI": "0",
        "SOFT_DPI": "0",
        "FILE_PARSE_TYPE": "0",
        "RATTA_ETMD": "0",
        "FILE_ID": "F202512072214597017338I6OJBpDccy1",
        "FILE_RECOGN_TYPE": "0",
        "FILE_RECOGN_LANGUAGE": "none",
        "HORIZONTAL_CHECK": "0",
        "IS_OLD_APPLY_EQUIPMENT": "1",
        "ANTIALIASING_CONVERT": "2",
    }


def test_parse_metadata_rejects_negative_truncated_or_oversized_blocks() -> None:
    prefix = b"noteSN_FILE_VER_20230015"

    # Negative block address
    neg_footer = _pack_block(b"<FILE_FEATURE:-1><PAGE1:0>")
    neg_stream = io.BytesIO(
        prefix + neg_footer + len(prefix).to_bytes(fileformat.ADDRESS_SIZE, "little")
    )
    with pytest.raises(
        exceptions.ParserException, match="invalid negative block address"
    ):
        parse_metadata(neg_stream)

    # Truncated 4-byte block length header
    bad_footer_address = len(prefix) + 2
    trunc_stream = io.BytesIO(
        prefix + bad_footer_address.to_bytes(fileformat.ADDRESS_SIZE, "little")
    )
    with pytest.raises(
        exceptions.ParserException, match="unexpected EOF reading block length"
    ):
        parse_metadata(trunc_stream)

    # Block length exceeding remaining stream size
    oversized_length = (0xFFFFFFFF).to_bytes(fileformat.LENGTH_FIELD_SIZE, "little")
    oversized_stream = io.BytesIO(
        prefix
        + oversized_length
        + b"<PAGE1:0>"
        + len(prefix).to_bytes(fileformat.ADDRESS_SIZE, "little")
    )
    with pytest.raises(
        exceptions.ParserException, match="exceeds remaining stream size"
    ):
        load(oversized_stream)


def test_parser_file_parse_and_invalid_signature(
    test_note_path: Path, tmp_path: Path
) -> None:
    parser = SupernoteXParser()
    metadata = parser.parse(str(test_note_path), policy="strict")
    assert metadata.signature == "SN_FILE_VER_20230015"

    raw = bytearray(test_note_path.read_bytes())
    raw[4:24] = b"SN_FILE_VER_INVALID!"
    bad_note = tmp_path / "bad.note"
    bad_note.write_bytes(raw)

    with pytest.raises(exceptions.UnsupportedFileFormat, match="unknown signature"):
        parser.parse(str(bad_note), policy="strict")


def test_original_supernote_a5_parser_and_nonlayered_load() -> None:
    sig = b"SN_FILE_ASA_20190529"
    header_offset = len(sig)
    header_block = _pack_block(b"<FILE_TYPE:NOTE><APPLY_EQUIPMENT:A5>")

    data_offset = header_offset + len(header_block)
    data_block = _pack_block(b"RAW_PAGE_BITMAP")

    cover_offset = data_offset + len(data_block)
    cover_block = _pack_block(b"COVER_1_BYTES")

    page1_offset = cover_offset + len(cover_block)
    page1_block = _pack_block(
        f"<DATA:{data_offset}><PROTOCOL:SN_ASA_COMPRESS>".encode()
    )

    page2_offset = page1_offset + len(page1_block)
    page2_block = _pack_block(b"<DATA:0><PROTOCOL:SN_ASA_COMPRESS>")

    footer_offset = page2_offset + len(page2_block)
    footer_block = _pack_block(
        (
            f"<FILE_FEATURE:{header_offset}>"
            f"<COVER_1:{cover_offset}>"
            f"<PAGE:{page1_offset}>"
            f"<PAGE:{page2_offset}>"
            f"<EXTRA:v1><EXTRA:v2><EXTRA:v3>"
        ).encode()
    )
    tail = footer_offset.to_bytes(fileformat.ADDRESS_SIZE, "little")

    stream = io.BytesIO(
        sig
        + header_block
        + data_block
        + cover_block
        + page1_block
        + page2_block
        + footer_block
        + tail
    )

    notebook = load(stream)
    assert notebook.signature == SupernoteParser.SN_SIGNATURES[0]
    assert notebook.total_pages == 2
    assert notebook.cover.content == b"COVER_1_BYTES"
    assert notebook.page(0).is_layer_supported() is False
    assert notebook.page(0).content == b"RAW_PAGE_BITMAP"
    assert notebook.page(1).content is None
    assert notebook.metadata.header.apply_equipment == EquipmentType.A5
    assert notebook.metadata.footer.extra["EXTRA"] == ["v1", "v2", "v3"]


def test_load_title_bitmaps_populates_without_loading_page_layers() -> None:
    note_path = (
        Path(__file__).parent.parent
        / "testdata"
        / "philips"
        / "heading-n5-20260016-backgrounds-marker.note"
    )
    full_notebook = load_notebook(note_path, policy="loose")

    with open(note_path, "rb") as stream:
        metadata = parse_metadata(stream, policy="loose")
        lightweight = fileformat.Notebook(metadata)
        assert all(t.content is None for t in lightweight.titles)
        load_title_bitmaps(stream, lightweight.titles)

    assert len(lightweight.titles) == len(full_notebook.titles) == 4
    for loaded, full in zip(lightweight.titles, full_notebook.titles, strict=True):
        assert loaded.content is not None
        assert loaded.content == full.content
    assert all(
        layer.content is None for page in lightweight.pages for layer in page.layers
    )


def test_mark_pages_expose_document_page() -> None:
    """`.mark` pages carry the footer `PAGE<N>` document page; `.note` pages do not."""
    testdata = Path("tests/testdata/nelinory")
    mark = (testdata / "A5X_TestNote.pdf.mark").read_bytes()
    # Same-length footer rewrite to a sparse key, like a book `.mark` (PAGE72, PAGE73...).
    sparse = mark.replace(b"<PAGE2:", b"<PAGE7:", 1)
    note = (testdata / "A5X_TestNote_2.15.29.note").read_bytes()

    def pages(data: bytes) -> list[int | None]:
        metadata = parse_metadata(io.BytesIO(data), policy="loose")
        return [p.document_page for p in fileformat.Notebook(metadata).pages]

    assert pages(mark) == [1, 2]
    assert pages(sparse) == [1, 7]
    assert set(pages(note)) == {None}


@settings(max_examples=100, deadline=None)
@given(
    data=st.binary(min_size=0, max_size=2048),
    policy=st.sampled_from(["strict", "loose"]),
)
def test_parse_metadata_arbitrary_bytes_only_raises_supernote_exception(
    data: bytes, policy: str
) -> None:
    """Untrusted binary inputs must never raise unhandled exceptions from `parse_metadata`."""
    try:
        parse_metadata(io.BytesIO(data), policy=policy)
    except exceptions.SupernoteLibException:
        pass


@settings(max_examples=100, deadline=None)
@given(
    header_kv=st.dictionaries(
        keys=st.sampled_from(["FILE_TYPE", "APPLY_EQUIPMENT", "FILE_ID"]),
        values=st.text(alphabet="0123456789abcdef_-.: ", min_size=0, max_size=16),
        max_size=3,
    ),
    page_kv=st.dictionaries(
        keys=st.sampled_from(["PAGESTYLE", "LAYERSEQ", "TOTALPATH", "DATA", "PAGEID"]),
        values=st.one_of(
            st.integers(min_value=-10, max_value=5000).map(str),
            st.text(alphabet="0123456789abcdef_-:,", min_size=0, max_size=16),
        ),
        max_size=4,
    ),
    layer_kv=st.dictionaries(
        keys=st.sampled_from(
            ["LAYERTYPE", "LAYERPROTOCOL", "LAYERNAME", "LAYERBITMAP"]
        ),
        values=st.one_of(
            st.integers(min_value=-10, max_value=5000).map(str),
            st.text(alphabet="0123456789abcdef_-:,", min_size=0, max_size=16),
        ),
        max_size=4,
    ),
    title_key=st.sampled_from(["TITLE_0001", "TITLE_0000", "TITLE_BAD"]),
    wire_mainlayer=st.booleans(),
    include_title=st.booleans(),
)
def test_parse_and_load_structured_x_notebook_crash_freedom(
    header_kv: dict[str, str],
    page_kv: dict[str, str],
    layer_kv: dict[str, str],
    title_key: str,
    wire_mainlayer: bool,
    include_title: bool,
) -> None:
    """Structure-aware X-series streams must either load or raise `SupernoteLibException`."""

    def kv_bytes(kv: dict[str, str]) -> bytes:
        return "".join(f"<{k}:{v}>" for k, v in kv.items()).encode("utf-8")

    buf = bytearray(b"noteSN_FILE_VER_20230015")
    header_addr = len(buf)
    buf += _pack_block(kv_bytes(header_kv))
    layer_addr = len(buf)
    buf += _pack_block(kv_bytes(layer_kv))

    p_kv = dict(page_kv)
    if wire_mainlayer:
        p_kv["MAINLAYER"] = str(layer_addr)
    page_addr = len(buf)
    buf += _pack_block(kv_bytes(p_kv))

    footer_kv: dict[str, str] = {
        "FILE_FEATURE": str(header_addr),
        "PAGE1": str(page_addr),
    }
    if include_title:
        title_addr = len(buf)
        buf += _pack_block(b"<TITLEBITMAP:0>")
        footer_kv[title_key] = str(title_addr)

    footer_addr = len(buf)
    buf += _pack_block(kv_bytes(footer_kv))
    buf += struct.pack("<I", footer_addr)

    raw = bytes(buf)
    try:
        meta = parse_metadata(io.BytesIO(raw), policy="strict")
        load(io.BytesIO(raw), metadata=meta, policy="strict")
    except exceptions.SupernoteLibException:
        pass


# --- Third-Party Writers & Forward-Compatible Signature Policy ---


def test_supernote_ios_append_only_note_writer_layout() -> None:
    """Append-only `.note` edits leaving dead blocks/footer (SupernoteIOS NoteWriter pattern)."""
    width, height = fileformat.PAGE_WIDTH, fileformat.PAGE_HEIGHT
    rle_x2 = encoder.RattaRleX2Encoder()

    layer_info = encode_hash_layer_info(
        [
            {
                "layerId": 3,
                "name": "Layer 3",
                "isBackgroundLayer": False,
                "isAllowAdd": False,
                "isCurrentLayer": False,
                "isVisible": True,
                "isDeleted": True,
                "isAllowUp": False,
                "isAllowDown": False,
            },
            {
                "layerId": 2,
                "name": "Layer 2",
                "isBackgroundLayer": False,
                "isAllowAdd": False,
                "isCurrentLayer": False,
                "isVisible": True,
                "isDeleted": True,
                "isAllowUp": False,
                "isAllowDown": False,
            },
            {
                "layerId": 1,
                "name": "Layer 1",
                "isBackgroundLayer": False,
                "isAllowAdd": False,
                "isCurrentLayer": False,
                "isVisible": True,
                "isDeleted": True,
                "isAllowUp": False,
                "isAllowDown": False,
            },
            {
                "layerId": 0,
                "name": "Main Layer",
                "isBackgroundLayer": False,
                "isAllowAdd": False,
                "isCurrentLayer": True,
                "isVisible": True,
                "isDeleted": False,
                "isAllowUp": False,
                "isAllowDown": False,
            },
            {
                "layerId": -1,
                "name": "Background Layer",
                "isBackgroundLayer": True,
                "isAllowAdd": True,
                "isCurrentLayer": False,
                "isVisible": True,
                "isDeleted": False,
                "isAllowUp": False,
                "isAllowDown": False,
            },
        ]
    )
    blank_rle = blank_rle_x2(width, height)
    initial_bytes, footer = build_synthetic_note(
        signature="SN_FILE_VER_20230015",
        equipment="N6",
        pages=[
            {
                "page_id": "P20260501000000000001IOSPage1",
                "layer_info": layer_info,
                "layers": [
                    SyntheticLayer("MAINLAYER", blank_rle),
                    SyntheticLayer("BGLAYER", blank_rle),
                ],
            }
        ],
    )

    assert initial_bytes[-8:-4] == b"tail"
    appended = bytearray(initial_bytes[:-8])

    def _append(payload: bytes) -> int:
        addr = len(appended)
        appended.extend(len(payload).to_bytes(4, "little"))
        appended.extend(payload)
        return addr

    edited_p1_img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    ImageDraw.Draw(edited_p1_img).rectangle([80, 90, 200, 180], fill=(0, 0, 0, 255))
    edited_p1_rle = rle_x2.encode(edited_p1_img, white_is_transparent=True)
    p1_bmp_addr = _append(edited_p1_rle)
    p1_tp_addr = _append(b"IOS_WRITER_TOTALPATH_V1")
    p1_main_meta_addr = _append(
        encode_parameters(
            {
                "LAYERTYPE": "NOTE",
                "LAYERPROTOCOL": "RATTA_RLE",
                "LAYERNAME": "MAINLAYER",
                "LAYERPATH": "0",
                "LAYERBITMAP": str(p1_bmp_addr),
                "LAYERVECTORGRAPH": "0",
                "LAYERRECOGN": "0",
            }
        )
    )
    orig_meta = parse_metadata(io.BytesIO(initial_bytes))
    orig_bg_layer_addr = orig_meta.pages[0].bg_layer_address

    p1_page_addr = _append(
        encode_parameters(
            {
                "PAGESTYLE": "style_white",
                "PAGESTYLEMD5": "0",
                "LAYERSEQ": "MAINLAYER,BGLAYER",
                "PAGEID": "P20260501000000000001IOSPage1",
                "MAINLAYER": str(p1_main_meta_addr),
                "LAYER1": "0",
                "LAYER2": "0",
                "LAYER3": "0",
                "BGLAYER": str(orig_bg_layer_addr),
                "TOTALPATH": str(p1_tp_addr),
                "THUMBNAILTYPE": "0",
                "RECOGNSTATUS": "0",
                "RECOGNTEXT": "0",
                "RECOGNFILE": "0",
                "LAYERINFO": layer_info,
                "RECOGNTYPE": "0",
                "RECOGNFILESTATUS": "0",
                "RECOGNLANGUAGE": "none",
                "ORIENTATION": "1000",
                "PAGETEXTBOX": "0",
                "DISABLE": "none",
            }
        )
    )

    p2_bmp_addr = _append(blank_rle)
    p2_main_meta_addr = _append(
        encode_parameters(
            {
                "LAYERTYPE": "NOTE",
                "LAYERPROTOCOL": "RATTA_RLE",
                "LAYERNAME": "MAINLAYER",
                "LAYERPATH": "0",
                "LAYERBITMAP": str(p2_bmp_addr),
                "LAYERVECTORGRAPH": "0",
                "LAYERRECOGN": "0",
            }
        )
    )
    p2_page_addr = _append(
        encode_parameters(
            {
                "PAGESTYLE": "style_white",
                "PAGESTYLEMD5": "0",
                "LAYERSEQ": "MAINLAYER,BGLAYER",
                "PAGEID": "P20260501000000000002IOSPage2",
                "MAINLAYER": str(p2_main_meta_addr),
                "LAYER1": "0",
                "LAYER2": "0",
                "LAYER3": "0",
                "BGLAYER": str(orig_bg_layer_addr),
                "TOTALPATH": "0",
                "THUMBNAILTYPE": "0",
                "RECOGNSTATUS": "0",
                "RECOGNTEXT": "0",
                "RECOGNFILE": "0",
                "LAYERINFO": layer_info,
                "RECOGNTYPE": "0",
                "RECOGNFILESTATUS": "0",
                "RECOGNLANGUAGE": "none",
                "ORIENTATION": "1000",
                "PAGETEXTBOX": "0",
                "DISABLE": "none",
            }
        )
    )

    new_footer = dict(footer)
    new_footer["PAGE1"] = str(p1_page_addr)
    new_footer["PAGE2"] = str(p2_page_addr)
    new_footer_addr = _append(encode_parameters(new_footer))
    appended.extend(b"tail")
    appended.extend(new_footer_addr.to_bytes(4, "little"))

    nb = load(io.BytesIO(bytes(appended)))
    assert nb.total_pages == 2
    assert nb.metadata.header.extra == {}
    assert nb.metadata.footer.extra == {}
    assert nb.page(0).totalpath == b"IOS_WRITER_TOTALPATH_V1"
    assert nb.page(0).has_ink is True
    assert nb.page(1).has_ink is False

    converter = ImageConverter(nb)
    img0 = converter.convert(0)
    assert img0.getpixel((140, 135)) == (0, 0, 0)
    assert img0.getpixel((500, 500)) == (255, 255, 255)
    assert converter.convert(1).size == (width, height)


def test_third_party_plugin_multilayer_vector_cropped_title_and_crossfile_links() -> (
    None
):
    """Multi-layer PNG/RLE plugin overlays, LAYERVECTORGRAPH, cropped TITLEBITMAP, and cross-file links."""
    width, height = fileformat.PAGE_WIDTH, fileformat.PAGE_HEIGHT
    rle_x2 = encoder.RattaRleX2Encoder()

    main_rle = blank_rle_x2(width, height)

    clip_img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    ImageDraw.Draw(clip_img).rectangle([300, 400, 500, 600], fill=(40, 40, 40, 255))
    clip_png = png_bytes(clip_img)

    bg_png = png_bytes(Image.new("RGB", (width, height), (242, 242, 242)))
    bg_md5 = hashlib.md5(bg_png).hexdigest()

    title_crop = Image.new("RGBA", (120, 40), (0, 0, 0, 0))
    ImageDraw.Draw(title_crop).rectangle([10, 8, 110, 32], fill=(0, 0, 0, 255))
    title_rle = rle_x2.encode(title_crop, white_is_transparent=True)

    link_bmp = rle_x2.encode(
        Image.new("RGBA", (10, 10), (0, 0, 0, 255)), white_is_transparent=True
    )
    target_note_b64 = base64.b64encode(b"/Note/SnapMark/Captured.note").decode("ascii")
    target_pdf_b64 = base64.b64encode(b"/Document/Paper.pdf").decode("ascii")
    target_web_b64 = base64.b64encode(b"https://example.com/plugin").decode("ascii")

    layer_info = encode_b64_layer_info(
        [
            {
                "layerId": 1,
                "name": "Clipboard Image",
                "isBackgroundLayer": False,
                "isVisible": True,
            },
            {
                "layerId": 0,
                "name": "Vector Layer",
                "isBackgroundLayer": False,
                "isVisible": True,
            },
            {
                "layerId": -1,
                "name": "Background",
                "isBackgroundLayer": True,
                "isVisible": True,
            },
        ]
    )

    raw_bytes, _ = build_synthetic_note(
        signature="SN_FILE_VER_20260016",
        equipment="N6",
        duplicate_styles=True,
        pages=[
            {
                "style": "user_snapmark_bg",
                "style_md5": bg_md5,
                "layer_seq": "LAYER1,MAINLAYER,BGLAYER",
                "layer_info": layer_info,
                "totalpath": b"SUPERCLAUDE_VECTOR_STROKES_V1",
                "id_table": b"IDTABLE_ENTRIES",
                "layers": [
                    SyntheticLayer(
                        "MAINLAYER",
                        main_rle,
                        protocol="PNG",
                        vector_graph=b"VECTOR_GRAPH_BLOB",
                        layer_path=b"LAYER_PATH_BLOB",
                    ),
                    SyntheticLayer("LAYER1", clip_png, protocol="PNG"),
                    SyntheticLayer("BGLAYER", bg_png, protocol=None),
                ],
            }
        ],
        titles=[
            {
                "page_num": 1,
                "rect": "100,60,120,40",
                "bitmap": title_rle,
                "style": "1157254",
            }
        ],
        links=[
            {
                "page_num": 1,
                "link_type": int(LinkType.FILE),
                "direction": int(LinkDirection.OUT),
                "rect": "100,200,200,60",
                "file_path": target_note_b64,
                "file_id": "F20260501999999000001TargetNote",
                "bitmap": link_bmp,
            },
            {
                "page_num": 1,
                "link_type": int(LinkType.DOCUMENT),
                "direction": int(LinkDirection.OUT),
                "rect": "100,280,200,60",
                "file_path": target_pdf_b64,
                "obj_page": 7,
                "bitmap": None,
                "FONTSIZE": "36.000000",
                "FULLTEXT": base64.b64encode(b"Paper p.7").decode("ascii"),
                "SHOWTEXT": base64.b64encode(b"Paper p.7").decode("ascii"),
                "ANTI": 1,
                "BOLD": 0,
                "ITALIC": 0,
            },
            {
                "page_num": 1,
                "link_type": int(LinkType.WEB),
                "direction": int(LinkDirection.OUT),
                "rect": "100,360,200,60",
                "file_path": target_web_b64,
                "bitmap": link_bmp,
            },
            {
                "page_num": 1,
                "link_type": int(LinkType.PAGE),
                "direction": int(LinkDirection.IN),
                "rect": "100,440,200,60",
                "file_path": target_note_b64,
                "file_id": "F20260501999999000001SourceNote",
                "page_id": "P_SOURCE_1",
                "bitmap": link_bmp,
            },
        ],
    )

    nb = load(io.BytesIO(raw_bytes))
    assert nb.metadata.header.extra == {}
    assert nb.metadata.footer.extra == {}
    page = nb.page(0)
    assert page.has_vector_graph is True
    assert page.has_drawables is True
    layers_by_name = {layer.name: layer for layer in page.layers}
    assert (
        layers_by_name[LayerName.MAINLAYER].bitmap_protocol == LayerProtocol.RATTA_RLE
    )
    assert layers_by_name[LayerName.LAYER1].bitmap_protocol == LayerProtocol.PNG
    assert layers_by_name[LayerName.BGLAYER].bitmap_protocol == LayerProtocol.PNG

    style_key = f"STYLE_user_snapmark_bg{bg_md5}"
    assert len(nb.metadata.footer.style_addresses[style_key]) == 2

    converter = ImageConverter(nb)
    assert len(nb.titles) == 1
    assert nb.titles[0].heading_level == 2
    title_img = converter.convert_title(nb.titles[0])
    assert title_img.size == (120, 40)
    assert title_img.getpixel((60, 20)) == 0

    rendered = converter.convert(0)
    assert rendered.getpixel((400, 500)) == (40, 40, 40)
    assert rendered.getpixel((50, 50)) == (242, 242, 242)

    assert len(page.links) == 4
    by_type = {(lk.link_type, lk.direction): lk for lk in page.links}
    assert (
        by_type[(LinkType.FILE, LinkDirection.OUT)].target
        == "/Note/SnapMark/Captured.note"
    )
    doc_link = by_type[(LinkType.DOCUMENT, LinkDirection.OUT)]
    assert doc_link.target == "/Document/Paper.pdf"
    assert doc_link.metadata.obj_page == 7
    assert doc_link.content is None
    assert (
        by_type[(LinkType.WEB, LinkDirection.OUT)].target
        == "https://example.com/plugin"
    )
    assert by_type[(LinkType.PAGE, LinkDirection.IN)].page_id == "P_SOURCE_1"

    pdf_bytes = PdfConverter(nb).convert(-1, enable_link=True)
    assert pdf_bytes.startswith(b"%PDF-")


def test_future_chauvet_signature_strict_vs_loose_policy() -> None:
    """Unknown future `SN_FILE_VER_*` signatures fail under strict and render under loose."""
    width, height = fileformat.PAGE_WIDTH, fileformat.PAGE_HEIGHT
    blank_rle = blank_rle_x2(width, height)
    layer_info = encode_b64_layer_info(
        [
            {
                "layerId": 0,
                "name": "Main layer",
                "isBackgroundLayer": False,
                "isVisible": True,
            },
            {
                "layerId": -1,
                "name": "Background",
                "isBackgroundLayer": True,
                "isVisible": True,
            },
        ]
    )
    raw_bytes, _ = build_synthetic_note(
        signature="SN_FILE_VER_20270017",
        equipment="N6",
        pages=[
            {
                "layer_info": layer_info,
                "layers": [
                    SyntheticLayer("MAINLAYER", blank_rle),
                    SyntheticLayer("BGLAYER", blank_rle),
                ],
            }
        ],
    )

    with pytest.raises(exceptions.UnsupportedFileFormat):
        parse_metadata(io.BytesIO(raw_bytes), policy="strict")

    nb = load(io.BytesIO(raw_bytes), policy="loose")
    assert nb.supports_highres_grayscale() is True
    assert ImageConverter(nb).convert(0).size == (width, height)

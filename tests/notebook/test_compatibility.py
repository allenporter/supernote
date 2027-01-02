"""Compatibility tests for Chauvet 3.31.45 transforms, plugins, and third-party `.note` writers.

Exercises real-device `SN_FILE_VER_20260016` / `20230015` corpus fixtures alongside
deterministic synthetic `.note` binary builders modeled on Chauvet 3.31.45 payloads
(flipped/rotated handwriting, non-proportionally scaled plugin shapes/images, text boxes)
and third-party writers (`SupernoteIOS NoteWriter` append-only streams, multi-layer PNG/RLE
plugin overlays, cropped `TITLEBITMAP`s, and cross-file `LINKO_`/`LINKI_` links).
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from PIL import Image, ImageDraw

from supernote.notebook import (
    ImageConverter,
    PdfConverter,
    SupernoteMetadata,
    VisibilityOverlay,
    color,
    encoder,
    exceptions,
    fileformat,
    load,
    load_notebook,
    parse_metadata,
)
from supernote.notebook.converter import build_visibility_overlay
from supernote.notebook.schema import (
    EquipmentType,
    LayerName,
    LayerProtocol,
    LinkDirection,
    LinkType,
    PageOrientation,
    encode_parameters,
)

from .conftest import TEST_DATA_DIR


class _RawNoteWriter:
    """Minimal append-only Supernote `.note` binary stream writer for synthetic fixtures."""

    def __init__(
        self,
        *,
        signature: str = "SN_FILE_VER_20260016",
        file_type_prefix: bytes = b"note",
    ) -> None:
        self._buf = bytearray(file_type_prefix + signature.encode("ascii"))

    def append_block(self, payload: bytes) -> int:
        addr = len(self._buf)
        self._buf.extend(len(payload).to_bytes(4, "little"))
        self._buf.extend(payload)
        return addr

    def append_params(self, params: dict[str, Any]) -> int:
        return self.append_block(encode_parameters(params))

    def finish(self, footer_params: dict[str, Any]) -> bytes:
        footer_addr = self.append_params(footer_params)
        self._buf.extend(b"tail")
        self._buf.extend(footer_addr.to_bytes(4, "little"))
        return bytes(self._buf)


@dataclass
class _SyntheticLayer:
    name: str
    content: bytes | None
    protocol: str | None = "RATTA_RLE"
    layer_type: str = "NOTE"
    vector_graph: bytes | None = None
    layer_path: bytes | None = None


def _encode_b64_layer_info(entries: list[dict[str, Any]]) -> str:
    return base64.b64encode(
        json.dumps(entries, separators=(",", ":")).encode("utf-8")
    ).decode("ascii")


def _encode_hash_layer_info(entries: list[dict[str, Any]]) -> str:
    return json.dumps(entries, separators=(",", ":")).replace(":", "#")


def _blank_rle_x2(width: int, height: int) -> bytes:
    img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    return encoder.RattaRleX2Encoder().encode(img, white_is_transparent=True)


def _png_bytes(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _build_synthetic_note(
    *,
    signature: str = "SN_FILE_VER_20260016",
    equipment: str = "N6",
    pages: list[dict[str, Any]],
    file_id: str = "F20260501120000000001CompatTest01",
    titles: list[dict[str, Any]] | None = None,
    links: list[dict[str, Any]] | None = None,
    duplicate_styles: bool = False,
) -> tuple[bytes, dict[str, Any]]:
    """Build a complete binary `.note` stream and return `(raw_bytes, footer_params)`."""
    writer = _RawNoteWriter(signature=signature)
    header_addr = writer.append_params(
        {
            "FILE_TYPE": "NOTE",
            "APPLY_EQUIPMENT": equipment,
            "FINALOPERATION_PAGE": "1",
            "FINALOPERATION_LAYER": "1",
            "DEVICE_DPI": "0",
            "SOFT_DPI": "0",
            "FILE_PARSE_TYPE": "0",
            "RATTA_ETMD": "0",
            "FILE_ID": file_id,
            "FILE_RECOGN_TYPE": "0",
            "FILE_RECOGN_LANGUAGE": "none",
            "HORIZONTAL_CHECK": "0",
            "IS_OLD_APPLY_EQUIPMENT": "1",
            "ANTIALIASING_CONVERT": "2",
        }
    )

    footer: dict[str, Any] = {"FILE_FEATURE": str(header_addr)}
    style_addrs: dict[str, list[int]] = {}

    for page_idx, spec in enumerate(pages, start=1):
        layers: list[_SyntheticLayer] = spec["layers"]
        style = spec.get("style", "style_white")
        style_md5 = spec.get("style_md5", "0")
        style_key = (
            f"STYLE_{style}{style_md5}"
            if style.startswith("user_") and style_md5 != "0"
            else f"STYLE_{style}"
        )

        layer_slot_addrs: dict[str, str] = {
            slot.value: "0"
            for slot in (
                LayerName.MAINLAYER,
                LayerName.LAYER1,
                LayerName.LAYER2,
                LayerName.LAYER3,
                LayerName.BGLAYER,
            )
        }
        for layer in layers:
            bitmap_addr = (
                writer.append_block(layer.content) if layer.content is not None else 0
            )
            if layer.name == "BGLAYER" and bitmap_addr > 0:
                style_addrs.setdefault(style_key, []).append(bitmap_addr)
                if duplicate_styles:
                    dup_addr = writer.append_block(layer.content or b"")
                    style_addrs[style_key].append(dup_addr)
            vec_addr = (
                writer.append_block(layer.vector_graph)
                if layer.vector_graph is not None
                else 0
            )
            path_addr = (
                writer.append_block(layer.layer_path)
                if layer.layer_path is not None
                else 0
            )
            layer_params: dict[str, Any] = {
                "LAYERTYPE": layer.layer_type,
                "LAYERNAME": layer.name,
                "LAYERPATH": str(path_addr),
                "LAYERBITMAP": str(bitmap_addr),
                "LAYERVECTORGRAPH": str(vec_addr),
                "LAYERRECOGN": "0",
            }
            if layer.protocol is not None:
                layer_params["LAYERPROTOCOL"] = layer.protocol
            layer_slot_addrs[layer.name] = str(writer.append_params(layer_params))

        totalpath_addr = (
            writer.append_block(spec["totalpath"])
            if spec.get("totalpath") is not None
            else 0
        )
        id_table_addr = (
            writer.append_block(spec["id_table"])
            if spec.get("id_table") is not None
            else 0
        )

        page_params: dict[str, Any] = {
            "PAGESTYLE": style,
            "PAGESTYLEMD5": style_md5,
            "LAYERSEQ": spec.get("layer_seq", "MAINLAYER,BGLAYER"),
            "PAGEID": spec.get("page_id", f"P2026050112000000000{page_idx}CompatPage"),
            **layer_slot_addrs,
            "TOTALPATH": str(totalpath_addr),
            "THUMBNAILTYPE": "0",
            "RECOGNSTATUS": "0",
            "RECOGNTEXT": "0",
            "RECOGNFILE": "0",
            "LAYERINFO": spec["layer_info"],
            "RECOGNTYPE": "0",
            "RECOGNFILESTATUS": "0",
            "RECOGNLANGUAGE": "none",
            "ORIENTATION": spec.get("orientation", PageOrientation.VERTICAL.value),
            "PAGETEXTBOX": str(spec.get("page_textbox", 0)),
            "DISABLE": spec.get("disable", "none"),
        }
        if id_table_addr > 0:
            page_params["IDTABLE"] = str(id_table_addr)
        footer[f"PAGE{page_idx}"] = str(writer.append_params(page_params))

    for title in titles or []:
        bmp_addr = writer.append_block(title["bitmap"]) if title.get("bitmap") else 0
        title_params = {
            "TITLESEQNO": str(title.get("seq_no", 0)),
            "TITLELEVEL": str(title.get("level", 1)),
            "TITLERECT": title["rect"],
            "TITLERECTORI": title.get("rect_ori", title["rect"]),
            "TITLEBITMAP": str(bmp_addr),
            "TITLEPROTOCOL": "RATTA_RLE",
            "TITLESTYLE": title.get("style", "1000254"),
        }
        t_addr = writer.append_params(title_params)
        page_num = title.get("page_num", 1)
        left, top, _, _ = (int(x) for x in title["rect"].split(","))
        footer[f"TITLE_{page_num:04d}{top:04d}{left:04d}"] = str(t_addr)

    for link in links or []:
        bmp_addr = writer.append_block(link["bitmap"]) if link.get("bitmap") else 0
        link_params: dict[str, Any] = {
            "LINKTYPE": str(link["link_type"]),
            "LINKINOUT": str(link["direction"]),
            "LINKRECT": link["rect"],
            "LINKRECTORI": link.get("rect_ori", link["rect"]),
            "LINKTIMESTAMP": link.get("timestamp", "1746100800000"),
            "LINKFILE": link.get("file_path", "none"),
            "LINKFILEID": link.get("file_id", "none"),
            "PAGEID": link.get("page_id", "none"),
            "OBJPAGE": str(link.get("obj_page", 0)),
            "LINKBITMAP": str(bmp_addr),
            "LINKPROTOCAL": "RATTA_RLE",
            "LINKSTYLE": link.get("style", "0"),
        }
        for opt_key in (
            "FONTSIZE",
            "FONTPATH",
            "FULLTEXT",
            "SHOWTEXT",
            "ANTI",
            "BOLD",
            "ITALIC",
        ):
            if opt_key in link:
                link_params[opt_key] = str(link[opt_key])
        lk_addr = writer.append_params(link_params)
        page_num = link.get("page_num", 1)
        left, top, width, height = (int(x) for x in link["rect"].split(","))
        prefix = "LINKI" if int(link["direction"]) == int(LinkDirection.IN) else "LINKO"
        footer[f"{prefix}_{page_num:04d}{top:04d}{left:04d}{height:04d}{width:04d}"] = (
            str(lk_addr)
        )

    for key, addrs in style_addrs.items():
        footer[key] = str(addrs[0]) if len(addrs) == 1 else [str(a) for a in addrs]
    footer["DIRTY"] = "0"

    return writer.finish(footer), footer


# --- Chauvet 3.31.45 Transforms, Plugins, and Text Boxes ---


def test_chauvet_33145_flipped_handwriting_and_totalpath_preservation() -> None:
    """Horizontally and vertically flipped high-res X2 handwriting decodes to exact quadrants."""
    width, height = fileformat.PAGE_WIDTH, fileformat.PAGE_HEIGHT
    # Draw an asymmetric black block in the top-left quadrant only.
    base_img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(base_img)
    draw.rectangle([100, 120, 260, 220], fill=(0, 0, 0, 255))
    # Anti-aliased dark gray border strip simulating Chauvet 3.31.45 resampled ink
    draw.rectangle([261, 120, 290, 220], fill=(120, 120, 120, 255))

    flipped_h = base_img.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
    flipped_v = base_img.transpose(Image.Transpose.FLIP_TOP_BOTTOM)

    rle_enc = encoder.RattaRleX2Encoder(highres_grayscale=True)
    bg_rle = _blank_rle_x2(width, height)
    layer_info = _encode_b64_layer_info(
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

    raw_bytes, _ = _build_synthetic_note(
        signature="SN_FILE_VER_20260016",
        equipment="N6",
        pages=[
            {
                "layer_info": layer_info,
                "totalpath": b"TOTALPATH_POINT_CONTOUR_FLIP_H_V1",
                "layers": [
                    _SyntheticLayer(
                        "MAINLAYER",
                        rle_enc.encode(flipped_h, white_is_transparent=True),
                    ),
                    _SyntheticLayer("BGLAYER", bg_rle),
                ],
            },
            {
                "layer_info": layer_info,
                "totalpath": b"TOTALPATH_POINT_CONTOUR_FLIP_V_V1",
                "layers": [
                    _SyntheticLayer(
                        "MAINLAYER",
                        rle_enc.encode(flipped_v, white_is_transparent=True),
                    ),
                    _SyntheticLayer("BGLAYER", bg_rle),
                ],
            },
        ],
    )

    nb = load(io.BytesIO(raw_bytes))
    assert nb.signature == "SN_FILE_VER_20260016"
    assert nb.metadata.header.extra == {}
    assert nb.page(0).totalpath == b"TOTALPATH_POINT_CONTOUR_FLIP_H_V1"
    assert nb.page(1).totalpath == b"TOTALPATH_POINT_CONTOUR_FLIP_V_V1"
    assert nb.page(0).has_ink is True
    assert nb.page(1).has_ink is True

    converter = ImageConverter(nb)
    img_h = converter.convert(0)
    # Horizontal flip moves x=[100..260] -> x=[width-261..width-101], keeping y=[120..220]
    assert img_h.getpixel((width - 180, 170)) == (0, 0, 0)
    assert img_h.getpixel((180, 170)) == (255, 255, 255)
    # Anti-aliased gray pixel preserved at mirrored strip
    assert img_h.getpixel((width - 275, 170)) == (120, 120, 120)

    img_v = converter.convert(1)
    # Vertical flip moves y=[120..220] -> y=[height-221..height-121], keeping x=[100..260]
    assert img_v.getpixel((180, height - 170)) == (0, 0, 0)
    assert img_v.getpixel((180, 170)) == (255, 255, 255)

    pdf_bytes = PdfConverter(nb).convert(-1)
    assert pdf_bytes.startswith(b"%PDF-")


def test_chauvet_33145_scaled_rotated_plugin_layers_and_hidden_ink() -> None:
    """Non-proportionally scaled/rotated plugin shapes across N5 multi-layer + PNG BGLAYER."""
    width, height = fileformat.A5X2_PAGE_WIDTH, fileformat.A5X2_PAGE_HEIGHT
    # Custom PNG background template with subtle gray tint so white ink vs transparent is observable
    bg_img = Image.new("RGB", (width, height), (210, 210, 210))
    bg_png = _png_bytes(bg_img)
    bg_md5 = hashlib.md5(bg_png).hexdigest()

    # MAINLAYER: non-proportionally scaled 3:1 black ellipse + rotated dark-gray stroke
    main_img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    main_draw = ImageDraw.Draw(main_img)
    main_draw.ellipse([200, 300, 1100, 600], fill=(0, 0, 0, 255))

    rot_stamp = Image.new("RGBA", (300, 100), (0, 0, 0, 0))
    ImageDraw.Draw(rot_stamp).rectangle([20, 30, 280, 70], fill=(157, 157, 157, 255))
    rotated = rot_stamp.rotate(35, expand=True, resample=Image.Resampling.BILINEAR)
    main_img.alpha_composite(rotated, dest=(400, 900))

    # LAYER1: opaque white plugin shape partially covering the black ellipse
    layer1_img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    ImageDraw.Draw(layer1_img).rectangle(
        [500, 380, 800, 520], fill=(255, 255, 255, 255)
    )

    # LAYER2: hidden plugin overlay (isVisible=False)
    layer2_img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    ImageDraw.Draw(layer2_img).rectangle([100, 100, 220, 220], fill=(0, 0, 0, 255))

    rle_x2 = encoder.RattaRleX2Encoder(highres_grayscale=True)
    layer_info = _encode_b64_layer_info(
        [
            {
                "layerId": 2,
                "name": "Plugin #Hidden",
                "isBackgroundLayer": False,
                "isVisible": False,
            },
            {
                "layerId": 1,
                "name": "Plugin Shapes",
                "isBackgroundLayer": False,
                "isVisible": True,
            },
            {
                "layerId": 0,
                "name": "Main Layer",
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

    raw_bytes, _ = _build_synthetic_note(
        signature="SN_FILE_VER_20260016",
        equipment="N5",
        pages=[
            {
                "style": "user_plugin_grid",
                "style_md5": bg_md5,
                "layer_seq": "LAYER2,LAYER1,MAINLAYER,BGLAYER",
                "layer_info": layer_info,
                "page_textbox": 1,
                "disable": "63,341,1735,616|84,195,1506,126|",
                "layers": [
                    _SyntheticLayer(
                        "MAINLAYER", rle_x2.encode(main_img, white_is_transparent=True)
                    ),
                    _SyntheticLayer(
                        "LAYER1", rle_x2.encode(layer1_img, white_is_transparent=False)
                    ),
                    _SyntheticLayer(
                        "LAYER2", rle_x2.encode(layer2_img, white_is_transparent=True)
                    ),
                    _SyntheticLayer(
                        "BGLAYER", bg_png, protocol=None, layer_type="BACKGROUND"
                    ),
                ],
            }
        ],
    )

    nb = load(io.BytesIO(raw_bytes))
    assert (nb.width, nb.height) == (width, height)
    page = nb.page(0)
    assert page.has_ink is True
    assert page.has_hidden_ink is True
    assert page.has_textbox is True
    assert page.metadata.disable == "63,341,1735,616|84,195,1506,126|"

    converter = ImageConverter(nb)
    rendered = converter.convert(0)
    assert rendered.size == (width, height)
    # Uncovered black ellipse interior
    assert rendered.getpixel((320, 450)) == (0, 0, 0)
    # Opaque white plugin card on LAYER1 covers MAINLAYER black ink
    assert rendered.getpixel((650, 450)) == (color.WHITE, color.WHITE, color.WHITE)
    # Transparent region reveals custom PNG BGLAYER
    assert rendered.getpixel((50, 50)) == (210, 210, 210)
    # Hidden LAYER2 stroke is suppressed under default visibility
    assert rendered.getpixel((150, 150)) == (210, 210, 210)

    # Forcing LAYER2 visible via VisibilityOverlay reveals the hidden stroke
    overlay = build_visibility_overlay(layer2=VisibilityOverlay.VISIBLE)
    revealed = converter.convert(0, visibility_overlay=overlay)
    assert revealed.getpixel((150, 150)) == (0, 0, 0)

    # Wire and JSON metadata round-trip losslessly
    wire = nb.metadata.to_wire_dict()
    assert SupernoteMetadata.from_wire_dict(wire) == nb.metadata
    assert SupernoteMetadata.from_json(nb.metadata.to_json()) == nb.metadata


def test_chauvet_33145_landscape_png_background_and_pdf_export() -> None:
    """Landscape orientations (`1090`, `1270`) swap canvas dimensions for PNG + RLE layers."""
    landscape_w, landscape_h = fileformat.PAGE_HEIGHT, fileformat.PAGE_WIDTH
    bg_png = _png_bytes(Image.new("RGB", (landscape_w, landscape_h), (235, 235, 235)))
    bg_md5 = hashlib.md5(bg_png).hexdigest()

    ink_img = Image.new("RGBA", (landscape_w, landscape_h), (0, 0, 0, 0))
    ImageDraw.Draw(ink_img).rectangle([1600, 100, 1750, 250], fill=(0, 0, 0, 255))
    rle_bytes = encoder.RattaRleX2Encoder().encode(ink_img, white_is_transparent=True)

    layer_info = _encode_b64_layer_info(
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

    raw_bytes, _ = _build_synthetic_note(
        signature="SN_FILE_VER_20260016",
        equipment="N6",
        pages=[
            {
                "style": "user_landscape_template",
                "style_md5": bg_md5,
                "orientation": PageOrientation.HORIZONTAL.value,
                "layer_info": layer_info,
                "layers": [
                    _SyntheticLayer("MAINLAYER", rle_bytes),
                    _SyntheticLayer("BGLAYER", bg_png, protocol="PNG"),
                ],
            },
            {
                "style": "user_landscape_template",
                "style_md5": bg_md5,
                "orientation": PageOrientation.HORIZONTAL_270.value,
                "layer_info": layer_info,
                "layers": [
                    _SyntheticLayer("MAINLAYER", rle_bytes),
                    _SyntheticLayer("BGLAYER", bg_png, protocol="PNG"),
                ],
            },
        ],
    )

    nb = load(io.BytesIO(raw_bytes))
    converter = ImageConverter(nb)
    for page_idx in (0, 1):
        assert nb.page(page_idx).is_horizontal() is True
        rendered = converter.convert(page_idx)
        assert rendered.size == (landscape_w, landscape_h)
        assert rendered.getpixel((1675, 175)) == (0, 0, 0)
        assert rendered.getpixel((50, 50)) == (235, 235, 235)

    assert PdfConverter(nb).convert(-1).startswith(b"%PDF-")


# --- Third-Party Writers (`SupernoteIOS`, `superclaude`, `SnapMark`, `Supernote-Clipboard`) ---


def test_supernote_ios_append_only_note_writer_layout() -> None:
    """Append-only `.note` edits leaving dead blocks/footer (SupernoteIOS NoteWriter pattern)."""
    width, height = fileformat.PAGE_WIDTH, fileformat.PAGE_HEIGHT
    rle_x2 = encoder.RattaRleX2Encoder()

    # Initial 1-page Nomad note matching NoteFactory.swift (isDeleted=true on unused LAYER1..3, no COVER_* key)
    layer_info = _encode_hash_layer_info(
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
    blank_rle = _blank_rle_x2(width, height)
    initial_bytes, footer = _build_synthetic_note(
        signature="SN_FILE_VER_20230015",
        equipment="N6",
        pages=[
            {
                "page_id": "P20260501000000000001IOSPage1",
                "layer_info": layer_info,
                "layers": [
                    _SyntheticLayer("MAINLAYER", blank_rle),
                    _SyntheticLayer("BGLAYER", blank_rle),
                ],
            }
        ],
    )

    # Simulate SupernoteIOS NoteWriter.write() + appendPages():
    # strip trailing "tail"+4-byte footer offset (leaving old footer as dead space),
    # append edited PAGE1 MAINLAYER + TOTALPATH, append new PAGE2, then fresh footer + trailer.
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
    # Reuse the original BGLAYER block from the initial stream via parsed metadata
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

    # MAINLAYER: blank bitmap with non-zero LAYERVECTORGRAPH & LAYERPATH (superclaude vector stroke layer)
    main_rle = _blank_rle_x2(width, height)

    # LAYER1: RGBA PNG snippet overlay (Supernote-Clipboard / supernote-pic2note pattern)
    clip_img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    ImageDraw.Draw(clip_img).rectangle([300, 400, 500, 600], fill=(40, 40, 40, 255))
    clip_png = _png_bytes(clip_img)

    # BGLAYER: custom user PNG background with omitted LAYERPROTOCOL and duplicate STYLE_* footer entries
    bg_png = _png_bytes(Image.new("RGB", (width, height), (242, 242, 242)))
    bg_md5 = hashlib.md5(bg_png).hexdigest()

    # Cropped TITLEBITMAP sized strictly to TITLERECT (120x40)
    title_crop = Image.new("RGBA", (120, 40), (0, 0, 0, 0))
    ImageDraw.Draw(title_crop).rectangle([10, 8, 110, 32], fill=(0, 0, 0, 255))
    title_rle = rle_x2.encode(title_crop, white_is_transparent=True)

    link_bmp = rle_x2.encode(
        Image.new("RGBA", (10, 10), (0, 0, 0, 255)), white_is_transparent=True
    )
    target_note_b64 = base64.b64encode(b"/Note/SnapMark/Captured.note").decode("ascii")
    target_pdf_b64 = base64.b64encode(b"/Document/Paper.pdf").decode("ascii")
    target_web_b64 = base64.b64encode(b"https://example.com/plugin").decode("ascii")

    layer_info = _encode_b64_layer_info(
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

    raw_bytes, _ = _build_synthetic_note(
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
                    _SyntheticLayer(
                        "MAINLAYER",
                        main_rle,
                        protocol="PNG",  # firmware quirk: PNG protocol stamped on RATTA_RLE MAINLAYER
                        vector_graph=b"VECTOR_GRAPH_BLOB",
                        layer_path=b"LAYER_PATH_BLOB",
                    ),
                    _SyntheticLayer("LAYER1", clip_png, protocol="PNG"),
                    _SyntheticLayer("BGLAYER", bg_png, protocol=None),
                ],
            }
        ],
        titles=[
            {
                "page_num": 1,
                "rect": "100,60,120,40",
                "bitmap": title_rle,
                "style": "1157254",  # level 2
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
                "bitmap": None,  # bitmap-less typeset/plugin link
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

    # Duplicate STYLE_* entries preserved as a 2-element list
    style_key = f"STYLE_user_snapmark_bg{bg_md5}"
    assert len(nb.metadata.footer.style_addresses[style_key]) == 2

    # Cropped TITLEBITMAP decodes cleanly to exact TITLERECT dimensions
    converter = ImageConverter(nb)
    assert len(nb.titles) == 1
    assert nb.titles[0].heading_level == 2
    title_img = converter.convert_title(nb.titles[0])
    assert title_img.size == (120, 40)
    assert title_img.getpixel((60, 20)) == 0

    # Multi-layer rendering composites LAYER1 RGBA PNG over custom PNG BGLAYER
    rendered = converter.convert(0)
    assert rendered.getpixel((400, 500)) == (40, 40, 40)
    assert rendered.getpixel((50, 50)) == (242, 242, 242)

    # All 4 link variants parse with decoded targets and directions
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

    # PDF conversion with links enabled succeeds without choking on cross-file or incoming links
    pdf_bytes = PdfConverter(nb).convert(-1, enable_link=True)
    assert pdf_bytes.startswith(b"%PDF-")


def test_future_chauvet_signature_strict_vs_loose_policy() -> None:
    """Unknown future `SN_FILE_VER_*` signatures fail under strict and render under loose."""
    width, height = fileformat.PAGE_WIDTH, fileformat.PAGE_HEIGHT
    blank_rle = _blank_rle_x2(width, height)
    layer_info = _encode_b64_layer_info(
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
    raw_bytes, _ = _build_synthetic_note(
        signature="SN_FILE_VER_20270017",
        equipment="N6",
        pages=[
            {
                "layer_info": layer_info,
                "layers": [
                    _SyntheticLayer("MAINLAYER", blank_rle),
                    _SyntheticLayer("BGLAYER", blank_rle),
                ],
            }
        ],
    )

    with pytest.raises(exceptions.UnsupportedFileFormat):
        parse_metadata(io.BytesIO(raw_bytes), policy="strict")

    nb = load(io.BytesIO(raw_bytes), policy="loose")
    assert nb.supports_highres_grayscale() is True
    assert ImageConverter(nb).convert(0).size == (width, height)


# --- Real-Device Chauvet 20260016 & X2 Palette Fixture Verification ---


@pytest.mark.parametrize(
    ("relative_path", "expected_sig", "expected_equipment", "expected_pages"),
    [
        (
            "philips/stroke-n5-20260016-isolation-tools-colors-widths.note",
            "SN_FILE_VER_20260016",
            EquipmentType.N5,
            5,
        ),
        (
            "philips/erase-n5-20260016-white-pen-cover.note",
            "SN_FILE_VER_20260016",
            EquipmentType.N5,
            4,
        ),
        (
            "philips/caligraphy-n5-20260016-widths-erase.note",
            "SN_FILE_VER_20260016",
            EquipmentType.N5,
            4,
        ),
        (
            "philips/color-n6-20230015-unknown-palette.note",
            "SN_FILE_VER_20230015",
            EquipmentType.N6,
            1,
        ),
    ],
)
def test_real_device_20260016_and_x2_fixtures_parse_and_render(
    relative_path: str,
    expected_sig: str,
    expected_equipment: EquipmentType,
    expected_pages: int,
) -> None:
    """Newly imported real-device Chauvet fixtures parse cleanly and render to PNG and PDF."""
    note_path: Path = TEST_DATA_DIR / relative_path
    nb = load_notebook(note_path)
    assert nb.signature == expected_sig
    assert nb.metadata.header.apply_equipment == expected_equipment
    assert nb.total_pages == expected_pages
    assert nb.supports_highres_grayscale() is True

    ic = ImageConverter(nb)
    for page_idx in range(nb.total_pages):
        img = ic.convert(page_idx)
        assert img.size == (nb.width, nb.height)

    pdf_bytes = PdfConverter(nb).convert(-1, enable_link=True, enable_keyword=True)
    assert pdf_bytes.startswith(b"%PDF-")

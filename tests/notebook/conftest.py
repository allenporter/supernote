"""Shared fixtures and fakes for notebook tests."""

import base64
import io
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from supernote.notebook import encoder, fileformat, load_notebook, schema
from supernote.notebook.parser import SupernoteXParser
from supernote.notebook.schema import (
    LayerName,
    LinkDirection,
    PageOrientation,
    encode_parameters,
)

TEST_DATA_DIR = Path(__file__).parent.parent / "testdata"
SAMPLE_NOTE_PATH = TEST_DATA_DIR / "20251207_221454.note"
STROLLER_NOTE_PATH = TEST_DATA_DIR / "mmujynya" / "stroller.note"
HORIZONTAL_NOTE_PATH = TEST_DATA_DIR / "philips" / "horizontal_1090.note"
ONE_TO_TEN_NOTE_PATH = TEST_DATA_DIR / "philips" / "1to10.note"
LATEST_SIG = SupernoteXParser.SN_SIGNATURES[-1]


class FakeDecoder:
    """Configurable fake decoder returning a fixed (bitmap, size, bpp) tuple."""

    def __init__(
        self, bitmap: bytes, size: tuple[int, int] = (1, 1), bpp: int = 8
    ) -> None:
        self._bitmap = bitmap
        self._size = size
        self._bpp = bpp

    def decode(
        self, binary: bytes, width: int, height: int, **kwargs: Any
    ) -> tuple[bytes, tuple[int, int], int]:
        return self._bitmap, self._size, self._bpp


@pytest.fixture
def sample_notebook() -> fileformat.Notebook:
    """Return a freshly loaded sample Notebook."""
    return load_notebook(str(SAMPLE_NOTE_PATH))


@pytest.fixture
def reconstructable_notebook_factory() -> Callable[[], fileformat.Notebook]:
    """Return a factory producing sample Notebooks upgraded to the latest signature."""

    def _create() -> fileformat.Notebook:
        notebook = load_notebook(str(SAMPLE_NOTE_PATH))
        notebook.signature = LATEST_SIG
        return notebook

    return _create


@pytest.fixture
def reconstructable_notebook(
    reconstructable_notebook_factory: Callable[[], fileformat.Notebook],
) -> fileformat.Notebook:
    """Return a sample Notebook upgraded to the latest signature for reconstruct/merge."""
    return reconstructable_notebook_factory()


@pytest.fixture
def make_notebook() -> Callable[..., fileformat.Notebook]:
    """Build a lightweight synthetic Notebook with configurable header/pages."""

    def _make(
        *,
        signature: str = LATEST_SIG,
        header: schema.HeaderMetadata | Mapping[str, Any] | None = None,
        pages: Sequence[schema.PageMetadata | Mapping[str, Any]] | None = None,
        footer: schema.FooterMetadata | Mapping[str, Any] | None = None,
        width: int | None = None,
        height: int | None = None,
    ) -> fileformat.Notebook:
        meta = fileformat.SupernoteMetadata(
            type="note",
            signature=signature,
            header=header or {"FILE_TYPE": "NOTE", "APPLY_EQUIPMENT": "N6"},
            footer=footer or {"FILE_FEATURE": "24"},
            pages=(
                pages
                if pages is not None
                else [{"PAGEID": "P1", "RECOGNSTATUS": "0", "PROTOCOL": "RATTA_RLE"}]
            ),
        )
        nb = fileformat.Notebook(meta)
        if width is not None:
            nb.page_width = width
        if height is not None:
            nb.page_height = height
        return nb

    return _make


class RawNoteWriter:
    """Minimal append-only Supernote `.note` binary stream writer for synthetic fixtures."""

    def __init__(
        self,
        *,
        signature: str = LATEST_SIG,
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
class SyntheticLayer:
    """Specification for a single layer in `build_synthetic_note()`."""

    name: str
    content: bytes | None
    protocol: str | None = "RATTA_RLE"
    layer_type: str = "NOTE"
    vector_graph: bytes | None = None
    layer_path: bytes | None = None


def encode_b64_layer_info(entries: list[dict[str, Any]]) -> str:
    return base64.b64encode(
        json.dumps(entries, separators=(",", ":")).encode("utf-8")
    ).decode("ascii")


def encode_hash_layer_info(entries: list[dict[str, Any]]) -> str:
    return json.dumps(entries, separators=(",", ":")).replace(":", "#")


def blank_rle_x2(width: int, height: int) -> bytes:
    img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    return encoder.RattaRleX2Encoder().encode(img, white_is_transparent=True)


def png_bytes(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def build_synthetic_note(
    *,
    signature: str = LATEST_SIG,
    equipment: str = "N6",
    pages: list[dict[str, Any]],
    file_id: str = "F20260501120000000001CompatTest01",
    titles: list[dict[str, Any]] | None = None,
    links: list[dict[str, Any]] | None = None,
    duplicate_styles: bool = False,
) -> tuple[bytes, dict[str, Any]]:
    """Build a complete binary `.note` stream and return `(raw_bytes, footer_params)`."""
    writer = RawNoteWriter(signature=signature)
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
        layers: list[SyntheticLayer] = spec["layers"]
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

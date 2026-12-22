"""PDF rendering and raster overlay helpers for Supernote `.pdf.mark` sidecars."""

from __future__ import annotations

import hashlib
import io
import math
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pypdfium2 as pdfium
from PIL import Image, ImageDraw
from pypdf import PdfReader, PdfWriter, Transformation
from pypdf.generic import RectangleObject
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas
from sqlalchemy import select

from supernote.notebook.exceptions import SupernoteLibException
from supernote.notebook.fileformat import Notebook
from supernote.notebook.mark import MarkHighlight, MarkSidecar, load_mark_sidecar
from supernote.notebook.schema import SupernoteMetadata
from supernote.server.constants import USER_DATA_BUCKET
from supernote.server.db.models.file import UserFileDO
from supernote.server.db.session import DatabaseSessionManager
from supernote.server.services.blob import BlobStorage


@dataclass(frozen=True)
class PdfMarkFiles:
    """Resolved paths and revision IDs for a PDF and its same-directory sidecar."""

    pdf_file_id: int
    pdf_path: Path
    mark_path: Path
    pdf_md5: str
    mark_md5: str


def is_pdf_filename(file_name: str) -> bool:
    """Return whether ``file_name`` is a PDF, excluding `.pdf.mark` sidecars."""
    return file_name.lower().endswith(".pdf")


def is_annotated_pdf_filename(file_name: str) -> bool:
    """Return whether ``file_name`` names a PDF document (including `.pdf.mark` sidecars)."""
    return file_name.lower().endswith((".pdf", ".pdf.mark"))


async def get_pdf_mark_files(
    session_manager: DatabaseSessionManager,
    blob_storage: BlobStorage,
    *,
    file_id: int,
    user_id: int,
) -> PdfMarkFiles | None:
    """Resolve the active PDF and same-directory `.pdf.mark` sidecar, if both exist."""
    async with session_manager.session() as session:
        pdf = (
            await session.execute(
                select(UserFileDO).where(
                    UserFileDO.id == file_id,
                    UserFileDO.user_id == user_id,
                    UserFileDO.is_active == "Y",
                    UserFileDO.is_folder == "N",
                )
            )
        ).scalar_one_or_none()
        if pdf is None or pdf.storage_key is None or not is_pdf_filename(pdf.file_name):
            return None
        mark = (
            await session.execute(
                select(UserFileDO).where(
                    UserFileDO.user_id == user_id,
                    UserFileDO.directory_id == pdf.directory_id,
                    UserFileDO.file_name == f"{pdf.file_name}.mark",
                    UserFileDO.is_active == "Y",
                    UserFileDO.is_folder == "N",
                )
            )
        ).scalar_one_or_none()
        if mark is None or mark.storage_key is None:
            return None
        pdf_path = blob_storage.get_blob_path(USER_DATA_BUCKET, pdf.storage_key)
        mark_path = blob_storage.get_blob_path(USER_DATA_BUCKET, mark.storage_key)
        if not pdf_path.is_file() or not mark_path.is_file():
            return None
        return PdfMarkFiles(
            pdf_file_id=pdf.id,
            pdf_path=pdf_path,
            mark_path=mark_path,
            pdf_md5=pdf.md5 or pdf.storage_key,
            mark_md5=mark.md5 or mark.storage_key,
        )


async def get_paired_pdf_id_for_mark(
    session_manager: DatabaseSessionManager,
    *,
    mark_file_id: int,
    user_id: int,
) -> int | None:
    """Find a same-directory PDF when an uploaded `.pdf.mark` sidecar changes."""
    async with session_manager.session() as session:
        mark = (
            await session.execute(
                select(UserFileDO).where(
                    UserFileDO.id == mark_file_id,
                    UserFileDO.user_id == user_id,
                    UserFileDO.is_active == "Y",
                    UserFileDO.is_folder == "N",
                )
            )
        ).scalar_one_or_none()
        if mark is None or not mark.file_name.lower().endswith(".pdf.mark"):
            return None
        return (
            await session.execute(
                select(UserFileDO.id).where(
                    UserFileDO.user_id == user_id,
                    UserFileDO.directory_id == mark.directory_id,
                    UserFileDO.file_name == mark.file_name[: -len(".mark")],
                    UserFileDO.is_active == "Y",
                    UserFileDO.is_folder == "N",
                )
            )
        ).scalar_one_or_none()


async def find_paired_pdf_id_by_name(
    session_manager: DatabaseSessionManager,
    *,
    user_id: int,
    mark_name: str,
) -> int | None:
    """Find a still-active same-user PDF named `<mark_name>` minus the `.mark` suffix.

    Used during recycle-bin purges, when the `.pdf.mark` row itself may already be
    deleted but its paired PDF may still need its processing artifacts cleaned up.
    Returns `None` when no active PDF with the matching name exists.
    """
    if not mark_name.lower().endswith(".pdf.mark"):
        return None
    pdf_name = mark_name[: -len(".mark")]
    async with session_manager.session() as session:
        return (
            await session.execute(
                select(UserFileDO.id).where(
                    UserFileDO.user_id == user_id,
                    UserFileDO.file_name == pdf_name,
                    UserFileDO.is_active == "Y",
                    UserFileDO.is_folder == "N",
                )
            )
        ).scalar_one_or_none()


PDF_MARK_MAX_DIMENSION = 2048
PDF_MARK_MAX_PAGES = 100  # (julie) honestly maybe still too big? I haven't tested gemma4's token limits enough
PDF_MARK_MAX_PAGE_POINTS = 20_000
_PDFIUM_LOCK = threading.Lock()


def _read_mark_metadata(mark_path: str | Path) -> SupernoteMetadata:
    return _load_mark_sidecar(mark_path).metadata


def _load_mark_sidecar(mark_path: str | Path) -> MarkSidecar:
    """Load and FILE_TYPE-validate a sidecar, mapping library errors to ValueError.

    The server surfaces user-facing parse failures as `ValueError`; the notebook
    library raises its own exception hierarchy instead. Uses the loose parse policy
    to match the server's previous direct `parse_metadata` behavior.
    """
    try:
        return load_mark_sidecar(mark_path, policy="loose")
    except SupernoteLibException as err:
        raise ValueError(str(err)) from err


def pdf_mark_page_identities(
    pdf_path: str | Path,
    *,
    pdf_md5: str,
    mark_md5: str,
) -> list[tuple[str, str]]:
    """Return stable synthetic page IDs and revision hashes for a paired PDF and mark."""
    reader = PdfReader(pdf_path, strict=False)
    _validate_pdf_reader(reader)
    revision = f"{pdf_md5}:{mark_md5}".encode()
    return [
        (
            f"pdf{page_index + 1}",
            hashlib.md5(
                revision + b":" + str(page_index).encode(),
                usedforsecurity=False,
            ).hexdigest(),
        )
        for page_index in range(len(reader.pages))
    ]


def render_pdf_marked_page(
    pdf_path: str | Path,
    mark_path: str | Path,
    page_index: int,
    *,
    max_dimension: int = PDF_MARK_MAX_DIMENSION,
) -> bytes:
    """Render one PDF page and its Supernote ink/highlights to a composite PNG."""
    with _PDFIUM_LOCK:
        document = pdfium.PdfDocument(str(pdf_path))
        try:
            if len(document) > PDF_MARK_MAX_PAGES:
                raise ValueError(
                    f"PDF exceeds the {PDF_MARK_MAX_PAGES}-page processing limit"
                )
            if page_index < 0 or page_index >= len(document):
                raise ValueError(
                    f"PDF page index {page_index} is outside 0..{len(document) - 1}"
                )
            pdf_page = document[page_index]
            try:
                page_width, page_height = map(float, pdf_page.get_size())
                _validate_page_dimensions(page_width, page_height, page_index)
                sidecar = _load_mark_sidecar(mark_path)
                mark_page_index = sidecar.pdf_page_index_for(page_index)
                annotations = sidecar.highlights_for(page_index)
                overlay, canvas_points, page_offset, scale = _render_mark_overlay(
                    page_width,
                    page_height,
                    sidecar,
                    mark_page_index,
                    annotations,
                    max_dimension=max_dimension,
                )

                bitmap = pdf_page.render(scale=scale)  # pyright: ignore[reportArgumentType]
                try:
                    page_image = bitmap.to_pil().convert("RGB")
                finally:
                    bitmap.close()
            finally:
                pdf_page.close()
        finally:
            document.close()

    canvas_size = _point_size_to_pixels(canvas_points, scale)
    base = Image.new("RGB", canvas_size, "white")
    base.paste(
        page_image,
        (round(page_offset[0] * scale), round(page_offset[1] * scale)),
    )
    if overlay is not None:
        base = Image.alpha_composite(base.convert("RGBA"), overlay).convert("RGB")
    output = io.BytesIO()
    base.save(output, format="PNG", compress_level=1)
    return output.getvalue()


def render_pdf_page(
    pdf_path: str | Path,
    page_index: int,
    *,
    max_dimension: int = PDF_MARK_MAX_DIMENSION,
) -> bytes:
    """Render a plain PDF page (no mark overlay) to a PNG thumbnail."""
    with _PDFIUM_LOCK:
        document = pdfium.PdfDocument(str(pdf_path))
        try:
            if len(document) > PDF_MARK_MAX_PAGES:
                raise ValueError(
                    f"PDF exceeds the {PDF_MARK_MAX_PAGES}-page processing limit"
                )
            if page_index < 0 or page_index >= len(document):
                raise ValueError(
                    f"PDF page index {page_index} is outside 0..{len(document) - 1}"
                )
            pdf_page = document[page_index]
            try:
                page_width, page_height = map(float, pdf_page.get_size())
                _validate_page_dimensions(page_width, page_height, page_index)
                scale = max_dimension / max(page_width, page_height)
                bitmap = pdf_page.render(scale=scale)  # pyright: ignore[reportArgumentType]
                try:
                    image = bitmap.to_pil().convert("RGB")
                finally:
                    bitmap.close()
            finally:
                pdf_page.close()
        finally:
            document.close()

    output = io.BytesIO()
    image.save(output, format="PNG", compress_level=1)
    return output.getvalue()


def merge_pdf_marked_document(
    pdf_path: str | Path,
    mark_path: str | Path,
    *,
    max_dimension: int = PDF_MARK_MAX_DIMENSION,
) -> bytes:
    """Keep original PDF content and place a transparent mark image above each marked page."""
    sidecar = _load_mark_sidecar(mark_path)
    reader = PdfReader(pdf_path, strict=False)
    _validate_pdf_reader(reader)
    writer = PdfWriter(clone_from=pdf_path)

    for page_index, page in enumerate(writer.pages):
        if page.rotation:
            page.transfer_rotation_to_content()
        source_box = page.cropbox
        page_width = float(source_box.width)
        page_height = float(source_box.height)
        _validate_page_dimensions(page_width, page_height, page_index)
        mark_page_index = sidecar.pdf_page_index_for(page_index)
        page_annotations = sidecar.highlights_for(page_index)
        if mark_page_index is None and not page_annotations:
            continue

        overlay, canvas_points, page_offset, _ = _render_mark_overlay(
            page_width,
            page_height,
            sidecar,
            mark_page_index,
            page_annotations,
            max_dimension=max_dimension,
        )
        if overlay is None:
            continue

        left, bottom = float(source_box.left), float(source_box.bottom)
        expanded_left = left - page_offset[0]
        expanded_bottom = bottom - page_offset[1]
        expanded_right = expanded_left + canvas_points[0]
        expanded_top = expanded_bottom + canvas_points[1]
        expanded_box = RectangleObject(
            (expanded_left, expanded_bottom, expanded_right, expanded_top)
        )
        page.mediabox = expanded_box
        page.cropbox = RectangleObject(expanded_box)

        overlay_pdf = _make_overlay_pdf(overlay, canvas_points)
        overlay_page = PdfReader(overlay_pdf, strict=False).pages[0]
        page.merge_transformed_page(
            overlay_page,
            Transformation().translate(expanded_left, expanded_bottom),
            over=True,
        )

    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def _validate_pdf_reader(reader: PdfReader) -> None:
    if reader.is_encrypted:
        raise ValueError("Password-protected PDFs cannot be processed")
    if not reader.pages:
        raise ValueError("PDF contains no pages")
    if len(reader.pages) > PDF_MARK_MAX_PAGES:
        raise ValueError(f"PDF exceeds the {PDF_MARK_MAX_PAGES}-page processing limit")
    for page_index, page in enumerate(reader.pages):
        _validate_page_dimensions(
            float(page.cropbox.width),
            float(page.cropbox.height),
            page_index,
        )


def _validate_page_dimensions(width: float, height: float, page_index: int) -> None:
    if (
        not math.isfinite(width)
        or not math.isfinite(height)
        or width <= 0
        or height <= 0
        or width > PDF_MARK_MAX_PAGE_POINTS
        or height > PDF_MARK_MAX_PAGE_POINTS
    ):
        raise ValueError(f"PDF page {page_index + 1} has invalid dimensions")


def _point_size_to_pixels(points: tuple[float, float], scale: float) -> tuple[int, int]:
    return (max(1, round(points[0] * scale)), max(1, round(points[1] * scale)))


def _canvas_geometry(
    page_width: float,
    page_height: float,
    mark_notebook: Notebook,
    mark_page_index: int | None,
    max_dimension: int,
) -> tuple[tuple[float, float], tuple[float, float], float]:
    if not PDF_MARK_MAX_DIMENSION >= max_dimension >= 64:
        raise ValueError(
            f"max_dimension must be between 64 and {PDF_MARK_MAX_DIMENSION}"
        )
    canvas_width, canvas_height = page_width, page_height
    if mark_page_index is not None:
        mark_aspect = mark_notebook.width / mark_notebook.height
        if (
            mark_page_index is not None
            and mark_notebook.pages[mark_page_index].is_horizontal()
        ):
            mark_aspect = 1 / mark_aspect
        if page_width / page_height > mark_aspect:
            canvas_height = page_width / mark_aspect
        else:
            canvas_width = page_height * mark_aspect
    scale = min(max_dimension / canvas_width, max_dimension / canvas_height)
    page_offset = (
        (canvas_width - page_width) / 2,
        (canvas_height - page_height) / 2,
    )
    return (canvas_width, canvas_height), page_offset, scale


def _render_mark_overlay(
    page_width: float,
    page_height: float,
    sidecar: MarkSidecar,
    mark_page_index: int | None,
    annotations: tuple[MarkHighlight, ...],
    *,
    max_dimension: int,
) -> tuple[
    Image.Image | None,
    tuple[float, float],
    tuple[float, float],
    float,
]:
    canvas_points, page_offset, scale = _canvas_geometry(
        page_width,
        page_height,
        sidecar.notebook,
        mark_page_index,
        max_dimension,
    )
    canvas_size = _point_size_to_pixels(canvas_points, scale)
    overlay = Image.new("RGBA", canvas_size, (0, 0, 0, 0))

    if annotations:
        _draw_highlight_annotations(
            ImageDraw.Draw(overlay, "RGBA"),
            annotations,
            page_width,
            page_height,
            page_offset,
            scale,
        )

    if mark_page_index is not None:
        mark_page = sidecar.page(mark_page_index)
        mark_rgb = mark_page.ink_image()
        mark_rgba = _white_to_alpha(mark_rgb, canvas_size)
        _punch_white_ink(mark_rgba, mark_page.white_ink_mask(), canvas_size)
        overlay = Image.alpha_composite(overlay, mark_rgba)

    result: Image.Image | None = None if overlay.getbbox() is None else overlay
    return result, canvas_points, page_offset, scale


def _punch_white_ink(
    mark_rgba: Image.Image, mask: np.ndarray[Any, Any], size: tuple[int, int]
) -> None:
    """Force device white-marker pixels to be opaque white in place.

    `_white_to_alpha` models ink as translucency over the PDF backdrop
    (alpha = 255 - min(rgb)), which makes exact-white strokes vanish and lets
    the document show through. The device instead paints white marker as an
    opaque cover. `mask` marks those pixels at native sidecar resolution; it is
    upscaled with NEAREST so stroke edges stay crisp, then masked into RGBA in
    place.
    """
    if not mask.any():
        return
    if tuple(mask.shape) != (size[1], size[0]):
        resized_mask = Image.fromarray(
            np.where(mask, 255, 0).astype(np.uint8), mode="L"
        ).resize(size, Image.Resampling.NEAREST)
        mask = np.asarray(resized_mask) > 127
    rgba = np.array(mark_rgba)
    rgba[mask] = (255, 255, 255, 255)
    mark_rgba.paste(Image.fromarray(rgba, mode="RGBA"))


def _white_to_alpha(image: Image.Image, size: tuple[int, int]) -> Image.Image:
    resized = image.resize(size, Image.Resampling.LANCZOS).convert("RGB")
    rgb = np.asarray(resized, dtype=np.uint16)
    alpha = 255 - rgb.min(axis=2)
    foreground = np.zeros_like(rgb, dtype=np.float32)
    np.divide(
        np.maximum(rgb.astype(np.float32) - (255 - alpha[:, :, None]), 0) * 255,
        alpha[:, :, None],
        out=foreground,
        where=alpha[:, :, None] != 0,
    )
    rgba = (
        np.concatenate((foreground, alpha[:, :, None]), axis=2)
        .clip(0, 255)
        .astype(np.uint8)
    )
    return Image.fromarray(rgba, mode="RGBA")


def _draw_highlight_annotations(
    draw: ImageDraw.ImageDraw,
    annotations: tuple[MarkHighlight, ...],
    page_width: float,
    page_height: float,
    page_offset: tuple[float, float],
    scale: float,
) -> None:
    for annotation in annotations:
        annotation_type = annotation.annotation_type
        color_type = annotation.color_type
        color = (255, 0, 0, 110) if color_type == 4 else (255, 230, 0, 105)
        for x0, y0, x1, y1 in annotation.rects:
            x0 = min(max(x0, 0), page_width)
            x1 = min(max(x1, 0), page_width)
            y0 = min(max(y0, 0), page_height)
            y1 = min(max(y1, 0), page_height)
            left = round((page_offset[0] + x0) * scale)
            right = round((page_offset[0] + x1) * scale)
            top = round((page_offset[1] + y0) * scale)
            bottom = round((page_offset[1] + y1) * scale)
            if right <= left or bottom <= top:
                continue
            if annotation_type == 0:
                draw.rectangle((left, top, right, bottom), fill=color)
            else:
                draw.line(
                    (left, bottom, right, bottom),
                    fill=color[:3] + (220,),
                    width=max(1, round(1.5 * scale)),
                )


def _make_overlay_pdf(
    overlay: Image.Image,
    canvas_points: tuple[float, float],
) -> io.BytesIO:
    output = io.BytesIO()
    canvas = Canvas(
        output,
        pagesize=canvas_points,
        pageCompression=1,
        invariant=1,
    )
    canvas.drawImage(
        ImageReader(overlay),
        0,
        0,
        width=canvas_points[0],
        height=canvas_points[1],
        mask="auto",
    )
    canvas.showPage()
    canvas.save()
    output.seek(0)
    return output

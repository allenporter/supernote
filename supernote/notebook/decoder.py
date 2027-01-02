# Copyright (c) 2020 jya
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Bitmap, vector, and text block decoders for Supernote `.note` files.

This module implements decompression protocols used across Supernote firmware generations,
including `RattaRleDecoder` and `RattaRleX2Decoder` (`RATTA_RLE` run-length encoded layer bitmaps),
`FlateDecoder` (`SN_ASA_COMPRESS` zlib streams for original A5 devices), `PngDecoder` (embedded PNG
templates and covers), and `TextDecoder` (base64-encoded JSON `RECOGNTEXT` blocks).
See `supernote.notebook` and `supernote.guides.notebook_spec` for RLE encoding details.
"""

import base64
import json
import zlib
from dataclasses import dataclass
from io import BytesIO

import numpy as np
from PIL import Image, UnidentifiedImageError

from . import color, exceptions

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


class BaseDecoder:
    """Abstract bitmap decoder class."""

    def decode(
        self,
        data: bytes,
        page_width: int,
        page_height: int,
        palette: color.ColorPalette | None = None,
        all_blank: bool = False,
        horizontal: bool = False,
    ) -> tuple[bytes, tuple[int, int], int]:
        raise NotImplementedError("subclasses must implement decode method")


class FlateDecoder(BaseDecoder):
    """Decoder for SN_ASA_COMPRESS protocol."""

    COLORCODE_BLACK = 0x0000
    COLORCODE_BACKGROUND = 0xFFFF
    COLORCODE_DARK_GRAY = 0x2104
    COLORCODE_GRAY = 0xE1E2

    INTERNAL_PAGE_HEIGHT = 1888
    INTERNAL_PAGE_WIDTH = 1404

    def decode(
        self,
        data: bytes,
        page_width: int,
        page_height: int,
        palette: color.ColorPalette | None = None,
        all_blank: bool = False,
        horizontal: bool = False,
    ) -> tuple[bytes, tuple[int, int], int]:
        """Uncompress bitmap data.

        Parameters
        ----------
        data : bytes
            compressed bitmap data
        page_width : int
            page width
        page_height : int
            page height

        Returns
        -------
        bytes
            uncompressed bitmap data
        tuple(int, int)
            bitmap size (width, height)
        int
            bit per pixel
        """
        expected_length = (
            self.INTERNAL_PAGE_WIDTH
            * self.INTERNAL_PAGE_HEIGHT
            * np.dtype(np.uint16).itemsize
        )
        decompressor = zlib.decompressobj()
        try:
            uncompressed = decompressor.decompress(data, expected_length + 1)
        except zlib.error as err:
            raise exceptions.DecoderException(
                f"failed to decompress bitmap: {err}"
            ) from err
        if decompressor.unconsumed_tail or len(uncompressed) != expected_length:
            raise exceptions.DecoderException(
                f"uncompressed bitmap length = {len(uncompressed)}, expected = {expected_length}"
            )
        bitmap = np.frombuffer(uncompressed, dtype=np.uint16)
        bitmap = np.reshape(
            bitmap, (self.INTERNAL_PAGE_WIDTH, self.INTERNAL_PAGE_HEIGHT)
        )
        bitmap = np.rot90(bitmap, -1)  # rotate 90 degrees clockwise
        bitmap = np.delete(bitmap, slice(-16, None), axis=0)  # delete bottom 16 lines

        # change colors
        if palette is None:
            palette = color.DEFAULT_COLORPALETTE
        if palette.mode == color.MODE_RGB:
            bit_per_pixel = 32
            bitmap = bitmap.astype(">u4")
            alpha = 0xFF
            bitmap[bitmap == self.COLORCODE_BLACK] = (palette.black << 8) | alpha
            bitmap[bitmap == self.COLORCODE_DARK_GRAY] = (palette.darkgray << 8) | alpha
            bitmap[bitmap == self.COLORCODE_GRAY] = (palette.gray << 8) | alpha
            bitmap[bitmap == self.COLORCODE_BACKGROUND] = (palette.white << 8) | alpha
        else:
            bit_per_pixel = 8
            bitmap[bitmap == self.COLORCODE_BLACK] = palette.black
            bitmap[bitmap == self.COLORCODE_DARK_GRAY] = palette.darkgray
            bitmap[bitmap == self.COLORCODE_GRAY] = palette.gray
            bitmap[bitmap == self.COLORCODE_BACKGROUND] = palette.white
            bitmap = bitmap.astype(np.uint8)
        return bitmap.tobytes(), (page_width, page_height), bit_per_pixel


class RattaRleDecoder(BaseDecoder):
    """Decoder for RATTA_RLE protocol."""

    COLORCODE_BLACK = 0x61
    COLORCODE_BACKGROUND = 0x62
    COLORCODE_DARK_GRAY = 0x63
    COLORCODE_GRAY = 0x64
    COLORCODE_WHITE = 0x65
    COLORCODE_MARKER_BLACK = 0x66
    COLORCODE_MARKER_DARK_GRAY = 0x67
    COLORCODE_MARKER_GRAY = 0x68

    SPECIAL_LENGTH_MARKER = 0xFF
    SPECIAL_LENGTH = 0x4000
    SPECIAL_LENGTH_FOR_BLANK = 0x400

    def decode(
        self,
        data: bytes,
        page_width: int,
        page_height: int,
        palette: color.ColorPalette | None = None,
        all_blank: bool = False,
        horizontal: bool = False,
    ) -> tuple[bytes, tuple[int, int], int]:
        """Uncompress bitmap data.

        Parameters
        ----------
        data : bytes
            compressed bitmap data
        page_width : int
            page width
        page_height : int
            page height

        Returns
        -------
        bytes
            uncompressed bitmap data
        tuple(int, int)
            bitmap size (width, height)
        int
            bit per pixel
        """
        if palette is None:
            palette = color.DEFAULT_COLORPALETTE

        if palette.mode == color.MODE_RGB:
            bit_per_pixel = 24
        else:
            bit_per_pixel = 8

        colormap = self._create_colormap(palette)

        # Precompute color byte arrays of size 256 for fast lookup
        color_bytes_list = self._precompute_color_bytes(palette, colormap)

        if horizontal:
            page_height, page_width = (page_width, page_height)  # swap width and height

        bytes_per_pixel = bit_per_pixel // 8
        expected_length = page_height * page_width * bytes_per_pixel

        uncompressed = bytearray()
        bin = iter(data)
        try:
            holder = ()
            while True:
                colorcode = next(bin)
                length = next(bin)
                data_pushed = False

                if len(holder) > 0:
                    (prev_colorcode, prev_length) = holder
                    holder = ()
                    if colorcode == prev_colorcode and length & 0x80 == 0:
                        length = 1 + length + (((prev_length & 0x7F) + 1) << 7)
                        uncompressed += color_bytes_list[colorcode] * length
                        data_pushed = True
                    else:
                        prev_length = ((prev_length & 0x7F) + 1) << 7
                        uncompressed += color_bytes_list[prev_colorcode] * prev_length

                if not data_pushed:
                    if length == self.SPECIAL_LENGTH_MARKER:
                        if all_blank:
                            length = self.SPECIAL_LENGTH_FOR_BLANK
                        else:
                            length = self.SPECIAL_LENGTH
                        uncompressed += color_bytes_list[colorcode] * length
                    elif length & 0x80 != 0:
                        holder = (colorcode, length)
                        # holded data are processed at next loop
                    else:
                        length += 1
                        uncompressed += color_bytes_list[colorcode] * length

                if len(uncompressed) > expected_length:
                    raise exceptions.DecoderException(
                        f"uncompressed bitmap length = {len(uncompressed)}, expected = {expected_length}"
                    )
        except StopIteration:
            if len(holder) > 0:
                (colorcode, length) = holder
                length = self._adjust_tail_length(
                    length,
                    len(uncompressed) // bytes_per_pixel,
                    expected_length // bytes_per_pixel,
                )
                if length > 0:
                    uncompressed += color_bytes_list[colorcode] * length

        if len(uncompressed) != expected_length:
            raise exceptions.DecoderException(
                f"uncompressed bitmap length = {len(uncompressed)}, expected = {expected_length}"
            )

        return bytes(uncompressed), (page_width, page_height), bit_per_pixel

    def _create_colormap(self, palette):
        colormap = {
            self.COLORCODE_BLACK: palette.black,
            self.COLORCODE_BACKGROUND: palette.transparent,
            self.COLORCODE_DARK_GRAY: palette.darkgray,
            self.COLORCODE_GRAY: palette.gray,
            self.COLORCODE_WHITE: palette.white,
            self.COLORCODE_MARKER_BLACK: palette.black,
            self.COLORCODE_MARKER_DARK_GRAY: palette.darkgray,
            self.COLORCODE_MARKER_GRAY: palette.gray,
        }
        return colormap

    def _precompute_color_bytes(
        self, palette: color.ColorPalette, colormap: dict[int, int]
    ) -> list[bytes]:
        """Precomputes color byte sequences for all 256 possible RLE color codes.

        This list maps Ratta RLE compressed color codes (indices 0 to 255) directly
        to their decompressed byte representations (either 1-byte grayscale values or
        3-byte RGB values) to avoid repeated dictionary lookups, conditional checks,
        and tuple/byte conversions during decompression.

        Parameters
        ----------
        palette : color.ColorPalette
            The active color palette indicating the color mode (grayscale or RGB).
        colormap : dict[int, int]
            A dictionary mapping Ratta RLE color codes to their corresponding palette values.

        Returns
        -------
        list[bytes]
            A list of 256 bytes objects where the index is the RLE color code.
        """
        color_bytes_list = [b""] * 256
        for code in range(256):
            c = colormap.get(code)
            if palette.mode == color.MODE_RGB:
                if c is not None:
                    r, g, b = color.get_rgb(c)
                else:
                    r, g, b = (code, code, code)
                color_bytes_list[code] = bytes((r, g, b))
            else:
                if c is None:
                    c = code
                color_bytes_list[code] = bytes((c,))
        return color_bytes_list

    def _adjust_tail_length(self, tail_length, current_length, total_length):
        gap = total_length - current_length
        for i in reversed(range(8)):
            length = ((tail_length & 0x7F) + 1) << i
            if length <= gap:
                return length
        return 0


class RattaRleX2Decoder(RattaRleDecoder):
    """Decoder for RATTA_RLE protocol of X2-series."""

    # 4 color codes were changed from X-series
    COLORCODE_DARK_GRAY = 0x9D
    COLORCODE_GRAY = 0xC9
    COLORCODE_MARKER_DARK_GRAY = 0x9E
    COLORCODE_MARKER_GRAY = 0xCA
    # color codes for X-series compatibility
    COLORCODE_DARK_GRAY_COMPAT = 0x63
    COLORCODE_GRAY_COMPAT = 0x64

    def _create_colormap(self, palette):
        colormap = {
            self.COLORCODE_BLACK: palette.black,
            self.COLORCODE_BACKGROUND: palette.transparent,
            self.COLORCODE_DARK_GRAY: palette.darkgray,
            self.COLORCODE_GRAY: palette.gray,
            self.COLORCODE_WHITE: palette.white,
            self.COLORCODE_MARKER_BLACK: palette.black,
            self.COLORCODE_MARKER_DARK_GRAY: palette.darkgray,
            self.COLORCODE_MARKER_GRAY: palette.gray,
            self.COLORCODE_DARK_GRAY_COMPAT: palette.darkgray_compat,
            self.COLORCODE_GRAY_COMPAT: palette.gray_compat,
        }
        return colormap


class PngDecoder(BaseDecoder):
    """Decoder for PNG."""

    def decode(
        self,
        data: bytes,
        page_width: int,
        page_height: int,
        palette: color.ColorPalette | None = None,
        all_blank: bool = False,
        horizontal: bool = False,
    ) -> tuple[bytes, tuple[int, int], int]:
        """Uncompress bitmap data.

        Parameters
        ----------
        data : bytes
            png data
        page_width : int
            page width
        page_height : int
            page height

        Returns
        -------
        bytes
            uncompressed bitmap data
        tuple(int, int)
            bitmap size (width, height)
        int
            bit per pixel
        """
        if horizontal:
            page_height, page_width = (page_width, page_height)
        try:
            with Image.open(BytesIO(data)) as img:
                width, height = img.size
                if width != page_width or height != page_height:
                    raise exceptions.DecoderException(
                        f"invalid size = ({width}, {height}), expected = ({page_width}, {page_height})"
                    )
                bitmap = img.convert("RGBA").tobytes()
        except (UnidentifiedImageError, OSError) as err:
            raise exceptions.DecoderException(
                f"failed to decode PNG bitmap: {err}"
            ) from err
        return bitmap, (page_width, page_height), 32


@dataclass(frozen=True)
class TextElement:
    """Represents a single text element with its spatial vertical position."""

    label: str
    y: int


class TextDecoder:
    """Decoder for text."""

    def decode(
        self,
        data: bytes | None,
        palette: color.ColorPalette | None = None,
        all_blank: bool = False,
        horizontal: bool = False,
    ) -> list[TextElement] | None:
        """Extract text from a realtime recognition data with spatial ordering.

        Parameters
        ----------
        data : bytes
            recognition text data (base64 encoded)

        Returns
        -------
        list of TextElement
            list of recognized text elements with spatial information.
            Returns None if no data available.
        """
        if data is None:
            return None
        recogn_json = base64.b64decode(data).decode("utf-8")
        recogn = json.loads(recogn_json)
        elements = recogn.get("elements")
        if not elements:
            return None

        # Extract text elements with their y-position for spatial ordering
        result = []
        for elem in filter(lambda e: e.get("type") == "Text", elements):
            label = elem.get("label", "")
            if not label:
                continue

            # Get y-position from first word's bounding box
            y = 0
            words = elem.get("words", [])
            if words:
                for word in words:
                    bbox = word.get("bounding-box")
                    if bbox:
                        y = bbox.get("y", 0)
                        break

            result.append(TextElement(label=label, y=y))

        return result if result else None

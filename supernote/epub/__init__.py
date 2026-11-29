"""Pure-Python EPUB 2/3 metadata reader and EPUB 3 archive writer."""

from __future__ import annotations

from .parser import read_epub_metadata
from .writer import EPUB_MEDIA_TYPE, build_epub_archive

__all__ = [
    "EPUB_MEDIA_TYPE",
    "build_epub_archive",
    "read_epub_metadata",
]

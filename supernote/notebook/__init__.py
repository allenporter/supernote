"""
.. include:: ./README.md
"""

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

from . import exceptions, schema
from .color import MODE_RGB, ColorPalette
from .converter import (
    ImageConverter,
    PdfConverter,
    PdfOutlineEntry,
    PngConverter,
    SvgConverter,
    TextConverter,
    VisibilityOverlay,
)
from .fileformat import (
    Cover,
    Keyword,
    Layer,
    Link,
    Notebook,
    Page,
    Title,
)
from .manipulator import merge, reconstruct
from .mark import MarkHighlight, MarkPage, MarkSidecar, load_mark_sidecar
from .parser import load, load_notebook, parse_metadata
from .schema import SupernoteMetadata

# Alias for convenience
parse_notebook = load_notebook

__all__ = [
    "MODE_RGB",
    "ColorPalette",
    "Cover",
    "ImageConverter",
    "Keyword",
    "Layer",
    "Link",
    "MarkHighlight",
    "MarkPage",
    "MarkSidecar",
    "Notebook",
    "Page",
    "PdfConverter",
    "PdfOutlineEntry",
    "PngConverter",
    "SupernoteMetadata",
    "SvgConverter",
    "TextConverter",
    "Title",
    "VisibilityOverlay",
    "exceptions",
    "load",
    "load_mark_sidecar",
    "load_notebook",
    "merge",
    "parse_metadata",
    "parse_notebook",
    "reconstruct",
    "schema",
]

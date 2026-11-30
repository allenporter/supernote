"""Configuration model for the Google Gemini AI provider component (`GeminiConfig`)."""

from __future__ import annotations

from dataclasses import dataclass, field

from mashumaro.config import TO_DICT_ADD_OMIT_NONE_FLAG, BaseConfig
from mashumaro.mixins.json import DataClassJSONMixin

from supernote.server.config import ProviderConfig

DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"
"""Recommended default Google Gemini model for OCR, summaries, and text/wiki synthesis."""

DEFAULT_GEMINI_EMBEDDING_MODEL = "gemini-embedding-2"
"""Recommended default Google Gemini model for semantic search embeddings."""


@dataclass
class GeminiConfig(DataClassJSONMixin):
    """Per-component settings for `supernote.server.components.gemini`."""

    enabled: bool = False
    """Whether the Google Gemini AI provider component is enabled."""

    providers: dict[str, ProviderConfig] = field(default_factory=dict)
    """Named Google Gemini provider entries (e.g. `gemini` or custom named accounts)."""

    class Config(BaseConfig):
        omit_none = True
        code_generation_options = [TO_DICT_ADD_OMIT_NONE_FLAG]  # type: ignore[list-item]

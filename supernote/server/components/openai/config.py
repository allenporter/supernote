"""Configuration model for the OpenAI-compatible AI provider component (`OpenAIConfig`)."""

from __future__ import annotations

from dataclasses import dataclass, field

from mashumaro.config import TO_DICT_ADD_OMIT_NONE_FLAG, BaseConfig
from mashumaro.mixins.json import DataClassJSONMixin

from supernote.server.config import ProviderConfig


@dataclass
class OpenAIConfig(DataClassJSONMixin):
    """Per-component settings for `supernote.server.components.openai`."""

    enabled: bool = False
    """Whether the OpenAI-compatible AI provider component is enabled."""

    providers: dict[str, ProviderConfig] = field(default_factory=dict)
    """Named OpenAI-compatible provider entries (supports multiple servers such as `openai`, `ollama`, and `llamacpp`)."""

    class Config(BaseConfig):
        omit_none = True
        code_generation_options = [TO_DICT_ADD_OMIT_NONE_FLAG]  # type: ignore[list-item]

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

    api_key: str | None = None
    """Default API key for authenticating with the OpenAI-compatible server."""

    base_url: str | None = None
    """Default base URL for the OpenAI-compatible server (e.g. `http://localhost:11434/v1` for Ollama)."""

    providers: dict[str, ProviderConfig] = field(default_factory=dict)
    """Named OpenAI-compatible provider entries (supports multiple servers such as `ollama` and `llamacpp`)."""

    @property
    def resolved_providers(self) -> dict[str, ProviderConfig]:
        """Return effective provider entries, including a synthesized ``'openai'`` entry from top-level shortcuts."""
        result = dict(self.providers)
        if (self.api_key or self.base_url) and "openai" not in result:
            result["openai"] = ProviderConfig(
                api_key=self.api_key,
                base_url=self.base_url,
                type="openai",
            )
        return result

    class Config(BaseConfig):
        omit_none = True
        code_generation_options = [TO_DICT_ADD_OMIT_NONE_FLAG]  # type: ignore[list-item]

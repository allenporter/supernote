"""Deterministic in-memory AI model component (`FakeAiComponent`).

Provides fake OCR, summary, and embedding models for testing and local
verification, registering provider type ``"fake_ai"`` onto the ``ocr``,
``summary``, and ``embedding`` platforms hosted by `supernote.server.components.ai`.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from supernote.server.core import ServerCore

__all__ = ["FakeAiComponent"]


class FakeAiComponent:
    """AI provider component registering the built-in ``fake`` OCR, summary, and embedding models."""

    domain = "fake_ai"
    dependencies: tuple[str, ...] = ("ai",)
    platforms: tuple[str, ...] = ("ocr", "summary", "embedding", "text")

    def __init__(self) -> None:
        self._provider_names: tuple[str, ...] = ()

    @property
    def provider_names(self) -> tuple[str, ...]:
        """Named fake AI provider aliases configured for this component."""
        return self._provider_names

    async def async_setup(self, core: ServerCore, config: Mapping[str, Any]) -> None:
        """Record any configured fake AI provider aliases."""
        raw_providers = config.get("providers")
        self._provider_names = (
            tuple(sorted(raw_providers)) if isinstance(raw_providers, Mapping) else ()
        )

    async def async_start(self, core: ServerCore) -> None:
        """No-op; fake models hold no background tasks."""

    async def async_stop(self, core: ServerCore) -> None:
        """No-op; fake models require no teardown."""

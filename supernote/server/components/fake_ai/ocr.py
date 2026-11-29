"""Fake OCR model for testing."""

from __future__ import annotations

from typing import TYPE_CHECKING

from supernote.server.ai.models.ocr import OcrModel
from supernote.server.keys import COMPONENT_LOADER_KEY

from . import FakeAiComponent

if TYPE_CHECKING:
    from supernote.server.components.ai import AiRegistrar
    from supernote.server.core import ServerCore

__all__ = [
    "FakeOcrModel",
    "async_setup_ocr",
]


class FakeOcrModel(OcrModel):
    """Fake OCR model returning deterministic page transcripts."""

    def __init__(
        self,
        model_id: str = "fake-ocr-v1",
        provider: str = "fake",
    ) -> None:
        self._model_id = model_id
        self._provider = provider
        self.calls: list[tuple[bytes, str]] = []

    @property
    def provider(self) -> str:
        return self._provider

    @property
    def model_id(self) -> str:
        return self._model_id

    async def extract_text(
        self,
        png_data: bytes,
        prompt: str,
    ) -> str:
        self.calls.append((png_data, prompt))
        return f"Transcribed ({len(png_data)} bytes)"


async def async_setup_ocr(core: ServerCore, registrar: AiRegistrar) -> None:
    """Register the ``fake_ai`` OCR provider with `AiRegistrar`."""

    async def _list_models(_provider: str) -> list[str]:
        return ["fake-embed", "fake-ocr", "fake-summary", "fake-text"]

    def _provider_names() -> tuple[str, ...]:
        comp = core.app[COMPONENT_LOADER_KEY].get("fake_ai")
        return comp.provider_names if isinstance(comp, FakeAiComponent) else ()

    registrar.register_ocr(
        "fake_ai",
        lambda provider, model: FakeOcrModel(model_id=model, provider=provider),
    )
    registrar.register_model_lister(
        "fake_ai", _list_models, singleton=True, provider_names=_provider_names
    )

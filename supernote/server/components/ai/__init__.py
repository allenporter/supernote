"""AI model registry and platform host (`AiComponent` and `AiRegistrar`).

Manages the AI model backends used for notebook OCR, summarization, and
semantic search embeddings. Rather than hardcoding vendors like Gemini, OpenAI,
or Apple Vision in one place, each backend registers its supported capabilities
here during server startup, and this component wraps every model with shared
Prometheus metrics, concurrency limiting, and embedding vector validation.

Provides `AiComponent`, `AI_PLATFORMS` (``("ocr", "summary", "embedding", "text")``),
and `AiRegistrar` (passed into
``<component>.<platform>:async_setup_<platform>(core, registrar)``).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

from aiohttp import web

from supernote.models.extended import WebAiProviderModelsVO
from supernote.server.ai.base import AIError
from supernote.server.ai.models.embedding import (
    ConcurrencyLimitedEmbeddingModel,
    EmbeddingModel,
    InstrumentedEmbeddingModel,
    ValidatingEmbeddingModel,
)
from supernote.server.ai.models.ocr import (
    ConcurrencyLimitedOcrModel,
    InstrumentedOcrModel,
    OcrModel,
    PromptOverrideOcrModel,
)
from supernote.server.ai.models.summary import (
    ConcurrencyLimitedSummaryModel,
    InstrumentedSummaryModel,
    SummaryModel,
)
from supernote.server.ai.models.text import (
    ConcurrencyLimitedTextGenerationModel,
    InstrumentedTextGenerationModel,
    TextGenerationModel,
)
from supernote.server.core import ServerCore
from supernote.server.events import Event
from supernote.server.utils.prompt_loader import PROMPT_LOADER, RESOURCES_DIR

from .config import AiComponentConfig

if TYPE_CHECKING:
    from supernote.server.config import ModelConfig

__all__ = [
    "AI_PLATFORMS",
    "EMBEDDING_MODEL_KEY",
    "OCR_MODEL_KEY",
    "SUMMARY_MODEL_KEY",
    "TEXT_MODEL_KEY",
    "AiComponent",
    "AiModelsUpdatedEvent",
    "AiRegistrar",
]

logger = logging.getLogger(__name__)


@dataclass
class AiModelsUpdatedEvent(Event):
    """Published inline when `AiComponent` rebinds active AI role models at runtime."""

    ocr_model: OcrModel | None
    summary_model: SummaryModel | None
    embedding_model: EmbeddingModel | None
    text_model: TextGenerationModel | None


AI_PLATFORMS: tuple[str, ...] = ("ocr", "summary", "embedding", "text")
"""AI capability platform names hosted by `AiComponent`."""

OCR_MODEL_KEY: web.AppKey[OcrModel | None] = web.AppKey("ocr_model")
"""Typed `AppKey` for the configured OCR model; read by components declaring ``dependencies = ("ai",)``."""

SUMMARY_MODEL_KEY: web.AppKey[SummaryModel | None] = web.AppKey("summary_model")
"""Typed `AppKey` for the configured summary model; read by components declaring ``dependencies = ("ai",)``."""

EMBEDDING_MODEL_KEY: web.AppKey[EmbeddingModel | None] = web.AppKey("embedding_model")
"""Typed `AppKey` for the configured embedding model; read by components declaring ``dependencies = ("ai",)``."""

TEXT_MODEL_KEY: web.AppKey[TextGenerationModel | None] = web.AppKey("text_model")
"""Typed `AppKey` for the configured structured text-generation model; read by components declaring ``dependencies = ("ai",)``."""

_ModelT = TypeVar("_ModelT")
OcrModelFactory = Callable[[str, str], OcrModel | None]
SummaryModelFactory = Callable[[str, str], SummaryModel | None]
EmbeddingModelFactory = Callable[[str, str], EmbeddingModel | None]
TextModelFactory = Callable[[str, str], TextGenerationModel | None]
ModelLister = Callable[[str], Awaitable[list[str] | None]]
_DISCOVERY_TIMEOUT_SECONDS = 10.0


def _normalize_provider_type(provider_type: str) -> str:
    normalized = provider_type.strip().lower()
    if not normalized:
        raise ValueError("AI provider type must be non-empty")
    return normalized


def _register_factory(
    registry: dict[str, Callable[[str, str], _ModelT | None]],
    capability: str,
    provider_type: str,
    factory: Callable[[str, str], _ModelT | None],
) -> None:
    key = _normalize_provider_type(provider_type)
    if key in registry:
        raise ValueError(f"{capability} provider {key!r} is already registered")
    registry[key] = factory


class _UnsupportedProviderError(ValueError):
    """Raised when a configured AI role references a provider type that is not registered."""


def _instantiate_raw_model(
    registry: Mapping[str, Callable[[str, str], _ModelT | None]],
    capability: str,
    model_cfg: ModelConfig | None,
    provider_type_resolver: Callable[[str], str],
) -> tuple[_ModelT, ModelConfig] | None:
    if model_cfg is None:
        return None
    raw_provider_type = provider_type_resolver(model_cfg.provider)
    key = raw_provider_type.strip().lower()
    factory = registry.get(key)
    if factory is None:
        raise _UnsupportedProviderError(
            f"Unsupported {capability} model provider type: {raw_provider_type!r}"
        )
    model = factory(model_cfg.provider, model_cfg.model)
    if model is None:
        return None
    return model, model_cfg


class AiRegistrar:
    """Registrar passed into ``<component>.{ocr,summary,embedding}:async_setup_*``."""

    def __init__(self) -> None:
        self._ocr_factories: dict[str, OcrModelFactory] = {}
        self._summary_factories: dict[str, SummaryModelFactory] = {}
        self._embedding_factories: dict[str, EmbeddingModelFactory] = {}
        self._text_factories: dict[str, TextModelFactory] = {}
        self._model_listers: dict[str, ModelLister] = {}
        self._default_models: dict[str, dict[str, str]] = {}
        self._provider_names: dict[str, Callable[[], Sequence[str]]] = {}
        self._singleton_providers: set[str] = set()

    @property
    def platforms(self) -> tuple[str, ...]:
        """Capability platform names hosted by this registrar."""
        return AI_PLATFORMS

    def register_ocr(self, provider_type: str, factory: OcrModelFactory) -> None:
        """Register an OCR model factory for ``provider_type``."""
        _register_factory(self._ocr_factories, "OCR", provider_type, factory)

    def register_summary(
        self, provider_type: str, factory: SummaryModelFactory
    ) -> None:
        """Register a summary model factory for ``provider_type``."""
        _register_factory(self._summary_factories, "Summary", provider_type, factory)

    def register_embedding(
        self, provider_type: str, factory: EmbeddingModelFactory
    ) -> None:
        """Register an embedding model factory for ``provider_type``."""
        _register_factory(
            self._embedding_factories, "Embedding", provider_type, factory
        )

    def register_text(self, provider_type: str, factory: TextModelFactory) -> None:
        """Register a text generation model factory for ``provider_type``."""
        _register_factory(self._text_factories, "Text", provider_type, factory)

    def register_model_lister(
        self,
        provider_type: str,
        lister: ModelLister,
        *,
        singleton: bool = False,
        provider_names: Callable[[], Sequence[str]] | None = None,
        default_models: Mapping[str, str] | None = None,
    ) -> None:
        """Register an async model discovery callback for ``provider_type``."""
        key = _normalize_provider_type(provider_type)
        if key in self._model_listers:
            raise ValueError(f"Model lister for provider {key!r} is already registered")
        validated_defaults: dict[str, str] = {}
        if default_models:
            for role, model in default_models.items():
                if role not in AI_PLATFORMS:
                    raise ValueError(
                        f"Unknown AI role {role!r} in default_models for provider {key!r}"
                    )
                if not isinstance(model, str) or not model.strip():
                    raise ValueError(
                        f"Default model for {key!r}.{role} must be a non-empty string"
                    )
                validated_defaults[role] = model.strip()
        self._model_listers[key] = lister
        if validated_defaults:
            self._default_models[key] = validated_defaults
        if provider_names is not None:
            self._provider_names[key] = provider_names
        if singleton:
            self._singleton_providers.add(key)

    def resolve_provider_type(self, config: AiComponentConfig, provider: str) -> str:
        """Resolve the backend provider type for ``provider`` from live provider components or ``config``."""
        for p_type in sorted(self._provider_names):
            if provider in self._provider_names[p_type]():
                return p_type
        return config.provider_type(provider)

    def capabilities_for(self, provider_type: str) -> list[str]:
        """Return the ordered list of AI roles supported by ``provider_type``."""
        key = _normalize_provider_type(provider_type)
        registries: tuple[tuple[str, Mapping[str, Any]], ...] = (
            ("ocr", self._ocr_factories),
            ("summary", self._summary_factories),
            ("embedding", self._embedding_factories),
            ("text", self._text_factories),
        )
        return [role for role, reg in registries if key in reg]

    async def discover_models(
        self, config: AiComponentConfig
    ) -> list[WebAiProviderModelsVO]:
        """Discover available model IDs across all configured and singleton AI providers."""
        targets: list[tuple[str, str]] = []
        seen_names_lower: set[str] = set()
        for p_type in sorted(self._provider_names):
            if not self.capabilities_for(p_type):
                continue
            for name in sorted(self._provider_names[p_type]()):
                norm = name.strip().lower()
                if norm and norm not in seen_names_lower:
                    targets.append((name, p_type))
                    seen_names_lower.add(norm)
        for name in sorted(config.providers):
            norm = name.strip().lower()
            p_type = config.provider_type(name).strip().lower()
            if not p_type or norm in seen_names_lower:
                continue
            if self.capabilities_for(p_type):
                targets.append((name, p_type))
                seen_names_lower.add(norm)
        for singleton_type in sorted(self._singleton_providers):
            if singleton_type not in seen_names_lower and self.capabilities_for(
                singleton_type
            ):
                targets.append((singleton_type, singleton_type))

        async def _discover_one(name: str, p_type: str) -> WebAiProviderModelsVO | None:
            capabilities = self.capabilities_for(p_type)
            default_models = {
                role: model
                for role, model in self._default_models.get(p_type, {}).items()
                if role in capabilities
            }
            lister = self._model_listers.get(p_type)
            if lister is None:
                return WebAiProviderModelsVO(
                    name=name,
                    provider_type=p_type,
                    capabilities=capabilities,
                    models=[],
                    default_models=default_models,
                )
            try:
                models = await asyncio.wait_for(
                    lister(name), timeout=_DISCOVERY_TIMEOUT_SECONDS
                )
                if models is None:
                    return None
                return WebAiProviderModelsVO(
                    name=name,
                    provider_type=p_type,
                    capabilities=capabilities,
                    models=sorted({m for m in models if m}),
                    default_models=default_models,
                )
            except TimeoutError:
                return WebAiProviderModelsVO(
                    name=name,
                    provider_type=p_type,
                    capabilities=capabilities,
                    models=[],
                    default_models=default_models,
                    error=f"Timed out after {int(_DISCOVERY_TIMEOUT_SECONDS)}s listing models",
                )
            except AIError as err:
                return WebAiProviderModelsVO(
                    name=name,
                    provider_type=p_type,
                    capabilities=capabilities,
                    models=[],
                    default_models=default_models,
                    error=str(err),
                )

        if not targets:
            return []
        discovered = await asyncio.gather(*(_discover_one(n, t) for n, t in targets))
        return [entry for entry in discovered if entry is not None]

    @property
    def ocr_providers(self) -> tuple[str, ...]:
        """Registered OCR provider types in registration order."""
        return tuple(self._ocr_factories)

    @property
    def summary_providers(self) -> tuple[str, ...]:
        """Registered summary provider types in registration order."""
        return tuple(self._summary_factories)

    @property
    def embedding_providers(self) -> tuple[str, ...]:
        """Registered embedding provider types in registration order."""
        return tuple(self._embedding_factories)

    @property
    def text_providers(self) -> tuple[str, ...]:
        """Registered text generation provider types in registration order."""
        return tuple(self._text_factories)

    def create_ocr_model(self, config: AiComponentConfig) -> OcrModel | None:
        """Instantiate the configured OCR model wrapped with telemetry and concurrency limiting."""
        resolved = _instantiate_raw_model(
            self._ocr_factories,
            "OCR",
            config.ocr,
            lambda p: self.resolve_provider_type(config, p),
        )
        if resolved is None:
            return None
        model, model_cfg = resolved
        if model_cfg.prompt_override is not None:
            model = PromptOverrideOcrModel(model, model_cfg.prompt_override)
        return ConcurrencyLimitedOcrModel(
            InstrumentedOcrModel(model),
            max_concurrency=model_cfg.max_concurrency,
        )

    def create_summary_model(self, config: AiComponentConfig) -> SummaryModel | None:
        """Instantiate the configured summary model wrapped with telemetry and concurrency limiting."""
        resolved = _instantiate_raw_model(
            self._summary_factories,
            "summary",
            config.summary,
            lambda p: self.resolve_provider_type(config, p),
        )
        if resolved is None:
            return None
        model, model_cfg = resolved
        return ConcurrencyLimitedSummaryModel(
            InstrumentedSummaryModel(model),
            max_concurrency=model_cfg.max_concurrency,
        )

    def create_embedding_model(
        self, config: AiComponentConfig
    ) -> EmbeddingModel | None:
        """Instantiate the configured embedding model with validation, telemetry, and concurrency limiting."""
        resolved = _instantiate_raw_model(
            self._embedding_factories,
            "embedding",
            config.embedding,
            lambda p: self.resolve_provider_type(config, p),
        )
        if resolved is None:
            return None
        model, model_cfg = resolved
        return ConcurrencyLimitedEmbeddingModel(
            InstrumentedEmbeddingModel(ValidatingEmbeddingModel(model)),
            max_concurrency=model_cfg.max_concurrency,
        )

    def create_text_model(
        self, config: AiComponentConfig
    ) -> TextGenerationModel | None:
        """Instantiate the configured text generation model wrapped with telemetry and concurrency limiting.

        When ``config.text`` is unset, falls back to ``config.summary`` if its
        provider supports structured text generation.
        """

        def _resolve_provider(provider: str) -> str:
            return self.resolve_provider_type(config, provider)

        if config.text is not None:
            resolved = _instantiate_raw_model(
                self._text_factories, "text", config.text, _resolve_provider
            )
        elif config.summary is not None:
            key = _resolve_provider(config.summary.provider).strip().lower()
            if key not in self._text_factories:
                return None
            resolved = _instantiate_raw_model(
                self._text_factories, "text", config.summary, _resolve_provider
            )
        else:
            return None
        if resolved is None:
            return None
        model, model_cfg = resolved
        return ConcurrencyLimitedTextGenerationModel(
            InstrumentedTextGenerationModel(model),
            max_concurrency=model_cfg.max_concurrency,
        )

    def resolve_models(
        self,
        config: AiComponentConfig,
        *,
        strict: bool = False,
    ) -> AiModelsUpdatedEvent:
        """Instantiate all configured AI role models; raise `ValueError` if ``strict`` and a configured provider is unavailable."""

        def _resolve_role(
            role_name: str,
            factory: Callable[[AiComponentConfig], _ModelT | None],
        ) -> _ModelT | None:
            try:
                return factory(config)
            except _UnsupportedProviderError as err:
                if strict:
                    raise
                logger.warning(
                    "Skipping unavailable %s model at startup: %s", role_name, err
                )
                return None

        ocr_model = _resolve_role("OCR", self.create_ocr_model)
        summary_model = _resolve_role("summary", self.create_summary_model)
        embedding_model = _resolve_role("embedding", self.create_embedding_model)
        text_model = _resolve_role("text", self.create_text_model)
        if strict:
            for role_name, role_cfg, resolved_model in (
                ("OCR", config.ocr, ocr_model),
                ("summary", config.summary, summary_model),
                ("embedding", config.embedding, embedding_model),
                ("text", config.text, text_model),
            ):
                if role_cfg is not None and resolved_model is None:
                    raise ValueError(
                        f"Provider {role_cfg.provider!r} is not configured for "
                        f"{role_name} model {role_cfg.model!r}"
                    )
        return AiModelsUpdatedEvent(
            ocr_model=ocr_model,
            summary_model=summary_model,
            embedding_model=embedding_model,
            text_model=text_model,
        )

    def bind_to_app(
        self,
        app: web.Application,
        models: AiModelsUpdatedEvent,
    ) -> None:
        """Bind resolved AI role models onto ``app``."""
        app[OCR_MODEL_KEY] = models.ocr_model
        app[SUMMARY_MODEL_KEY] = models.summary_model
        app[EMBEDDING_MODEL_KEY] = models.embedding_model
        app[TEXT_MODEL_KEY] = models.text_model


class AiComponent:
    """Platform host component for AI model providers (OCR, summary, embedding, text)."""

    domain = "ai"
    dependencies: tuple[str, ...] = ()
    platforms: tuple[str, ...] = ("http",)
    hosted_platforms: tuple[str, ...] = AI_PLATFORMS

    def __init__(self) -> None:
        self._registrar: AiRegistrar | None = None
        self._config: AiComponentConfig = AiComponentConfig()

    def get_platform_registrar(self) -> AiRegistrar:
        """Return the `AiRegistrar` initialized during `async_setup`."""
        assert self._registrar is not None
        return self._registrar

    async def async_setup(self, core: ServerCore, config: Mapping[str, Any]) -> None:
        """Configure prompt overrides and initialize `AiRegistrar`."""
        self._config = AiComponentConfig.from_dict(dict(config))
        if self._config.prompts_dir:
            PROMPT_LOADER.configure(Path(self._config.prompts_dir))
        core.app[OCR_MODEL_KEY] = None
        core.app[SUMMARY_MODEL_KEY] = None
        core.app[EMBEDDING_MODEL_KEY] = None
        core.app[TEXT_MODEL_KEY] = None
        self._registrar = AiRegistrar()

    async def async_finalize_platforms(self, core: ServerCore) -> None:
        """Instantiate configured AI models, bind them onto ``core.app``, and notify subscribers."""
        registrar = self.get_platform_registrar()
        models = registrar.resolve_models(self._config)
        registrar.bind_to_app(core.app, models)
        await core.event_bus.publish(models)

    async def async_update_config(
        self, core: ServerCore, config: Mapping[str, Any]
    ) -> None:
        """Live-reconfigure AI role models in place without tearing down hosted platforms."""
        new_config = AiComponentConfig.from_dict(dict(config))
        registrar = self.get_platform_registrar()
        models = registrar.resolve_models(new_config, strict=True)

        if new_config.prompts_dir != self._config.prompts_dir:
            PROMPT_LOADER.configure(
                Path(new_config.prompts_dir)
                if new_config.prompts_dir
                else RESOURCES_DIR
            )

        registrar.bind_to_app(core.app, models)
        self._config = new_config
        await core.event_bus.publish(models)

    async def discover_models(self) -> list[WebAiProviderModelsVO]:
        """Discover available models for all currently configured and running AI providers."""
        return await self.get_platform_registrar().discover_models(self._config)

    async def async_start(self, core: ServerCore) -> None:
        """No-op; AI model clients are invoked on demand by workers and services."""

    async def async_stop(self, core: ServerCore) -> None:
        """No-op; AI model registry holds no background tasks."""

"""Configuration resolution and runtime reconfiguration service for built-in components.

Resolves effective per-component configuration across four priority tiers
(`env` > `yaml` > `database` > `default`) and orchestrates live runtime
reconfiguration via `ComponentLoader.async_reconfigure`.
"""

from __future__ import annotations

import asyncio
import copy
import importlib
import json
import logging
from collections.abc import Mapping, Sequence
from dataclasses import MISSING, dataclass, field, fields, is_dataclass
from typing import TYPE_CHECKING, Any

from aiohttp import web
from mashumaro.exceptions import InvalidFieldValue, MissingField
from mashumaro.mixins.dict import DataClassDictMixin

from supernote.models.base import ErrorCode
from supernote.models.config import (
    ComponentConfigSource,
    ComponentFieldSpecVO,
    ComponentFieldType,
    ComponentStatusVO,
)
from supernote.server.components import (
    BUILTIN_COMPONENTS,
    BuiltinComponentSpec,
    is_component_enabled,
    load_component_from_spec,
)
from supernote.server.config import ServerConfig
from supernote.server.core import (
    ComponentError,
    ComponentLoader,
    LiveConfigurable,
    ServerCore,
)
from supernote.server.exceptions import (
    InvalidInputError,
    SupernoteError,
)

if TYPE_CHECKING:
    from supernote.server.services.coordination import CoordinationService

__all__ = [
    "CONFIG_SERVICE_KEY",
    "ConfigService",
    "ConfigurationConflictError",
    "ResolvedComponentConfig",
    "async_resolve_component_configs",
    "async_save_component_config",
    "build_static_component_configs",
    "extract_component_field_specs",
    "load_component_config_schema",
]

logger = logging.getLogger(__name__)

_COMPONENT_CONFIG_KEY_PREFIX = "component_config:"
_AI_PROVIDER_DOMAINS: frozenset[str] = frozenset(
    {"apple", "fake_ai", "gemini", "openai"}
)
# Components that host the HTTP server, Web UI, Config API itself, or test-only fakes
# cannot be disabled dynamically via the database/API (only via code, env, or config.yaml).
_PROTECTED_DYNAMIC_DOMAINS: frozenset[str] = frozenset(
    {"config", "fake_ai", "http", "web_ui"}
)
_SECRET_FIELD_NAMES: frozenset[str] = frozenset({"api_key", "secret"})
_REDACTED_SECRET = "***"
_SOURCE_PRIORITY: dict[ComponentConfigSource, int] = {
    ComponentConfigSource.DEFAULT: 0,
    ComponentConfigSource.DATABASE: 1,
    ComponentConfigSource.YAML: 2,
    ComponentConfigSource.ENV: 3,
}


def _highest_source(
    *sources: ComponentConfigSource | None,
) -> ComponentConfigSource:
    """Return the highest-priority `ComponentConfigSource` among ``sources``."""
    best = ComponentConfigSource.DEFAULT
    for src in sources:
        if src is not None and _SOURCE_PRIORITY[src] > _SOURCE_PRIORITY[best]:
            best = src
    return best


def _redact_secrets(value: Any) -> Any:
    """Return a copy of ``value`` with secret string fields replaced by ``'***'``."""
    if isinstance(value, Mapping):
        return {
            k: (
                _REDACTED_SECRET
                if k in _SECRET_FIELD_NAMES and isinstance(v, str) and v
                else _redact_secrets(v)
            )
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_redact_secrets(item) for item in value]
    return value


def _list_item_identity(item: Any) -> tuple[str, str | None] | None:
    """Return a stable identity key for list-of-mapping entries (e.g. webhook endpoints)."""
    if not isinstance(item, Mapping):
        return None
    url = item.get("url")
    if not isinstance(url, str) or not url:
        return None
    user = item.get("user")
    return (url, user if isinstance(user, str) else None)


def _restore_redacted_secrets(incoming: Any, existing: Any) -> Any:
    """Replace ``'***'`` secret placeholders in ``incoming`` with matching values from ``existing``."""
    if isinstance(incoming, Mapping):
        existing_map = existing if isinstance(existing, Mapping) else {}
        result: dict[str, Any] = {}
        for k, v in incoming.items():
            if k in _SECRET_FIELD_NAMES and v == _REDACTED_SECRET:
                existing_val = existing_map.get(k)
                if not isinstance(existing_val, str) or not existing_val:
                    raise InvalidInputError(
                        f"Cannot preserve redacted placeholder for secret field {k!r} with no existing value."
                    )
                result[k] = existing_val
            else:
                result[k] = _restore_redacted_secrets(v, existing_map.get(k))
        return result
    if isinstance(incoming, list):
        existing_list = existing if isinstance(existing, list) else []
        by_identity: dict[tuple[str, str | None], list[Mapping[str, Any]]] = {}
        for existing_item in existing_list:
            ident = _list_item_identity(existing_item)
            if ident is not None:
                by_identity.setdefault(ident, []).append(existing_item)
        restored_list: list[Any] = []
        for item in incoming:
            ident = _list_item_identity(item)
            matches = by_identity.get(ident, []) if ident is not None else []
            matched_existing = matches[0] if len(matches) == 1 else None
            restored_list.append(_restore_redacted_secrets(item, matched_existing))
        return restored_list
    return incoming


class ConfigurationConflictError(SupernoteError):
    """Raised when attempting to dynamically modify a component pinned by `env`/`yaml` or required by an active dependent."""

    def __init__(self, message: str) -> None:
        super().__init__(
            message,
            error_code=ErrorCode.CONFLICT_EXISTS,
            status_code=409,
        )


def _configured_ai_provider_domains(server_config: ServerConfig) -> set[str]:
    return server_config.ai.active_provider_types & _AI_PROVIDER_DOMAINS


def _bridge_ai_provider_configs(
    server_config: ServerConfig,
    configs: dict[str, dict[str, Any]],
) -> None:
    """Synchronize legacy `ai.providers` entries with per-provider component configs (`apple`, `fake_ai`, `gemini`, `openai`).

    Supports configuring AI providers either under legacy `ai.providers` or under
    their own root `<provider>:` component section in `config.yaml`:
    - Legacy `ai.providers` entries of type `<domain>` are copied into
      `configs[domain]["providers"]` and implicitly enable `<domain>` unless
      `configs[domain]["enabled"]` is explicitly set.
    - Root `configs[domain]["providers"]` entries are registered back into
      `configs["ai"]["providers"]` with `type: <domain>` so
      `AiComponentConfig.provider_type()` can route named providers (such as
      `ollama` -> `openai`) to the right platform.
    """
    ai_domains = _configured_ai_provider_domains(server_config)
    for domain in _AI_PROVIDER_DOMAINS:
        raw_domain_cfg = configs.get(domain, {})
        domain_cfg: dict[str, Any] = {
            **raw_domain_cfg,
            "enabled": bool(raw_domain_cfg.get("enabled", domain in ai_domains)),
        }
        legacy_entries = {
            name: p_cfg.to_dict()
            for name, p_cfg in server_config.ai.providers.items()
            if server_config.ai.provider_type(name).strip().lower() == domain
        }
        if legacy_entries:
            domain_cfg["providers"] = {
                **domain_cfg.get("providers", {}),
                **legacy_entries,
            }
        raw_providers = domain_cfg.get("providers")
        if isinstance(raw_providers, dict):
            ai_providers = dict(configs["ai"].get("providers") or {})
            for p_name, p_val in raw_providers.items():
                if isinstance(p_val, dict):
                    ai_providers.setdefault(
                        p_name,
                        {**p_val, "type": p_val.get("type") or domain},
                    )
            if ai_providers:
                configs["ai"]["providers"] = ai_providers
        configs[domain] = domain_cfg


def _resolve_static_component_sources(
    server_config: ServerConfig,
) -> dict[str, ComponentConfigSource]:
    """Return the static source tier (`ENV` or `YAML`) for every explicitly configured component domain.

    Starts from the per-field sources recorded by `ServerConfig.load` and expands
    an explicit `ai:` section in `config.yaml` to the active AI provider component
    domains (`apple`, `fake_ai`, `gemini`, `openai`).
    """
    sources = dict(server_config.component_sources)
    if "ai" in sources:
        for domain in _configured_ai_provider_domains(server_config):
            sources.setdefault(domain, sources["ai"])
    return sources


def build_static_component_configs(
    server_config: ServerConfig,
) -> dict[str, dict[str, Any]]:
    """Build a per-component configuration dictionary (`{domain: {key: value}}`) from `ServerConfig`.

    This is a transitional bridge from legacy top-level `config.yaml` fields
    (such as `mcp_enabled: true`, `web_enabled: true`, or `ai.providers`) to
    the target format where every component is configured under its own
    root-level `<domain>:` section in `config.yaml` (e.g. `mcp: {enabled: true}`).

    The dictionary returned here (`{domain: config_dict}`) is the target end-state
    shape consumed by `ComponentLoader` and `ConfigService`.

    TODO: Once all configurable components define a `config_schema_path` dataclass
    and read from their `async_setup(core, config)` mapping rather than flat
    `core.config` attributes, retire the legacy `metadata={"component": ...}`
    and `_AI_PROVIDER_DOMAINS` bridging below.
    """
    configs: dict[str, dict[str, Any]] = {
        domain: copy.deepcopy(cfg)
        for domain, cfg in server_config.root_component_configs.items()
    }
    configs["ai"] = {
        **configs.get("ai", {}),
        **server_config.ai.to_dict(),
    }
    _bridge_ai_provider_configs(server_config, configs)
    for f in fields(server_config):
        comp_meta = f.metadata.get("component")
        val = getattr(server_config, f.name)
        if isinstance(comp_meta, str):
            if val or comp_meta in configs:
                configs[comp_meta] = {
                    **configs.get(comp_meta, {}),
                    **copy.deepcopy(val),
                }
            else:
                configs[comp_meta] = {}
        elif isinstance(comp_meta, tuple):
            domain, target_key = comp_meta
            if (
                target_key in server_config.root_component_configs.get(domain, {})
                and val == f.default
                and server_config.component_sources.get(domain)
                != ComponentConfigSource.ENV
            ):
                continue
            configs[domain] = {
                **configs.get(domain, {}),
                target_key: copy.deepcopy(val),
            }
    # Legacy one-off: `oauth` is historically toggled alongside `mcp_enabled`
    # rather than having its own flag.
    # TODO: Support `oauth` enabled by default independently of `mcp`.
    configs["oauth"] = {
        **configs.get("oauth", {}),
        "enabled": bool(configs.get("mcp", {}).get("enabled", True)),
    }
    return configs


@dataclass(frozen=True)
class ResolvedComponentConfig:
    """Resolved configuration dictionary, enabled status, and winning source tier for a component."""

    domain: str
    """Component domain identifier."""
    config: dict[str, Any]
    """Effective configuration dictionary passed to `Component.async_setup`."""
    enabled: bool
    """Whether the component is configured as enabled after resolving all priority tiers."""
    source: ComponentConfigSource
    """Winning configuration tier (`ENV`, `YAML`, `DATABASE`, or `DEFAULT`)."""
    field_sources: dict[str, ComponentConfigSource] = field(default_factory=dict)
    """Per-field provenance for components supporting granular runtime edits."""


def load_component_config_schema(
    spec: BuiltinComponentSpec,
) -> type[DataClassDictMixin] | None:
    """Lazily import and return the component's `DataClassDictMixin` config schema class, if declared."""
    if not spec.config_schema_path:
        return None
    module_path, sep, attr_name = spec.config_schema_path.partition(":")
    if not sep or not module_path or not attr_name:
        raise ComponentError(
            f"Invalid config_schema_path {spec.config_schema_path!r}; expected 'module:ClassName'"
        )
    module = importlib.import_module(module_path)
    schema_cls = getattr(module, attr_name, None)
    if (
        not isinstance(schema_cls, type)
        or not is_dataclass(schema_cls)
        or not issubclass(schema_cls, DataClassDictMixin)
    ):
        raise ComponentError(
            f"Config schema {spec.config_schema_path!r} did not resolve to a DataClassDictMixin dataclass"
        )
    return schema_cls


def extract_component_field_specs(
    spec: BuiltinComponentSpec,
) -> list[ComponentFieldSpecVO]:
    """Extract declarative field descriptors from ``spec.config_schema_path`` (or default `enabled`)."""
    schema_cls = load_component_config_schema(spec)
    if schema_cls is None or not is_dataclass(schema_cls):
        return [
            ComponentFieldSpecVO(
                name="enabled",
                type=ComponentFieldType.BOOLEAN,
                default=spec.default_enabled,
            )
        ]
    result: list[ComponentFieldSpecVO] = []
    for f in fields(schema_cls):
        if f.name.startswith("_"):
            continue
        default_val: Any = None
        if f.default is not MISSING:
            default_val = f.default
        elif f.default_factory is not MISSING:
            default_val = f.default_factory()
        result.append(
            ComponentFieldSpecVO(
                name=f.name,
                type=ComponentFieldType.from_type_annotation(str(f.type)),
                default=default_val,
            )
        )
    return result


async def async_save_component_config(
    coordination: CoordinationService,
    domain: str,
    config: Mapping[str, Any],
) -> None:
    """Persist a dynamic component configuration override in `CoordinationService`."""
    await coordination.set_value(
        f"{_COMPONENT_CONFIG_KEY_PREFIX}{domain}",
        json.dumps(dict(config), sort_keys=True),
    )


async def async_resolve_component_configs(
    server_config: ServerConfig,
    coordination: CoordinationService,
    specs: Sequence[BuiltinComponentSpec] = BUILTIN_COMPONENTS,
) -> dict[str, ResolvedComponentConfig]:
    """Resolve effective per-component configuration across `env > yaml > database > default`.

    When a component's configuration is supplied via `SUPERNOTE_*` environment
    variables or an explicit `config.yaml` section, that static configuration
    wins over any persisted `CoordinationService` entry (`component_config:<domain>`).
    Otherwise, a valid persisted JSON dictionary from `CoordinationService` is used,
    falling back to the component's default configuration.
    """
    static_configs = build_static_component_configs(server_config)
    static_sources = _resolve_static_component_sources(server_config)
    static_field_sources_by_domain = server_config.component_field_sources
    resolved: dict[str, ResolvedComponentConfig] = {}

    for spec in specs:
        domain = spec.domain
        static_cfg = copy.deepcopy(static_configs.get(domain, {}))
        static_source = static_sources.get(domain)
        is_granular = spec.granular_config

        if not is_granular and static_source is not None and static_source.is_static:
            enabled = is_component_enabled(spec, static_cfg)
            static_cfg["enabled"] = enabled
            resolved[domain] = ResolvedComponentConfig(
                domain=domain,
                config=static_cfg,
                enabled=enabled,
                source=static_source,
            )
            continue

        static_field_sources: dict[str, ComponentConfigSource] = (
            dict(static_field_sources_by_domain.get(domain, {})) if is_granular else {}
        )
        if domain == "ai" and static_cfg.get("providers"):
            provider_static = _highest_source(
                *(static_sources.get(d) for d in _AI_PROVIDER_DOMAINS)
            )
            if provider_static.is_static:
                static_field_sources.setdefault("providers", provider_static)

        effective_cfg = copy.deepcopy(static_cfg)
        effective_field_sources = dict(static_field_sources)
        used_db = False
        raw_db_json = await coordination.get_value(
            f"{_COMPONENT_CONFIG_KEY_PREFIX}{domain}"
        )
        if raw_db_json:
            schema_cls = load_component_config_schema(spec)
            try:
                parsed = json.loads(raw_db_json)
                if not isinstance(parsed, dict):
                    raise ValueError("Persisted component config must be a JSON object")
                if "enabled" in parsed and not isinstance(parsed["enabled"], bool):
                    raise ValueError("Component 'enabled' field must be a boolean")
                candidate_cfg = copy.deepcopy(static_cfg)
                candidate_field_sources = dict(static_field_sources)
                for key, val in parsed.items():
                    if key in static_field_sources:
                        continue
                    if val is None and is_granular:
                        candidate_cfg.pop(key, None)
                    else:
                        candidate_cfg[key] = val
                    if is_granular:
                        candidate_field_sources[key] = ComponentConfigSource.DATABASE
                if schema_cls is not None:
                    schema_cls.from_dict(candidate_cfg if is_granular else parsed)
                effective_cfg = candidate_cfg
                effective_field_sources = candidate_field_sources
                used_db = True
            except (
                json.JSONDecodeError,
                InvalidFieldValue,
                MissingField,
                ValueError,
                TypeError,
                KeyError,
            ) as err:
                logger.warning(
                    "Ignoring invalid persisted component config for %s: %s",
                    domain,
                    err,
                )

        enabled = is_component_enabled(spec, effective_cfg)
        effective_cfg["enabled"] = enabled
        overall_source = (
            _highest_source(static_source, *effective_field_sources.values())
            if is_granular
            else (
                ComponentConfigSource.DATABASE
                if used_db
                else ComponentConfigSource.DEFAULT
            )
        )
        resolved[domain] = ResolvedComponentConfig(
            domain=domain,
            config=effective_cfg,
            enabled=enabled,
            source=overall_source,
            field_sources=effective_field_sources,
        )

        # Legacy one-off: `oauth` inherits `mcp`'s resolved enabled state when not configured directly.
    mcp_entry = resolved.get("mcp")
    oauth_entry = resolved.get("oauth")
    if (
        mcp_entry is not None
        and oauth_entry is not None
        and oauth_entry.source is ComponentConfigSource.DEFAULT
        and mcp_entry.source is not ComponentConfigSource.DEFAULT
    ):
        oauth_cfg = {**oauth_entry.config, "enabled": mcp_entry.enabled}
        resolved["oauth"] = ResolvedComponentConfig(
            domain="oauth",
            config=oauth_cfg,
            enabled=mcp_entry.enabled,
            source=ComponentConfigSource.DEFAULT,
        )

    return resolved


class ConfigService:
    """Service managing dynamic component configuration resolution, persistence, and runtime updates."""

    def __init__(
        self,
        core: ServerCore,
        loader: ComponentLoader,
        specs: Sequence[BuiltinComponentSpec] = BUILTIN_COMPONENTS,
    ) -> None:
        self._core = core
        self._server_config = core.config
        self._coordination = core.coordination
        self._loader = loader
        self._specs = tuple(specs)
        self._specs_by_domain = {spec.domain: spec for spec in self._specs}
        self._dependencies_by_domain: dict[str, tuple[str, ...]] = {}
        self._update_lock = asyncio.Lock()

    def _get_dependencies(self, domain: str) -> tuple[str, ...]:
        """Lazily resolve and cache ``domain``'s declared component dependencies."""
        deps = self._dependencies_by_domain.get(domain)
        if deps is None:
            spec = self._specs_by_domain[domain]
            existing = self._loader.get(domain)
            comp = existing if existing is not None else load_component_from_spec(spec)
            deps = tuple(comp.dependencies)
            self._dependencies_by_domain[domain] = deps
        return deps

    async def resolve_all(self) -> dict[str, ResolvedComponentConfig]:
        """Resolve effective configuration and source tiers for all built-in components."""
        return await async_resolve_component_configs(
            self._server_config,
            self._coordination,
            specs=self._specs,
        )

    def _build_status_vo(
        self,
        spec: BuiltinComponentSpec,
        entry: ResolvedComponentConfig,
    ) -> ComponentStatusVO:
        running = self._loader.is_running(spec.domain)
        if spec.granular_config:
            enabled_src = entry.field_sources.get(
                "enabled", ComponentConfigSource.DEFAULT
            )
            read_only = (
                enabled_src.is_static or spec.domain in _PROTECTED_DYNAMIC_DOMAINS
            )
        else:
            read_only = (
                entry.source.is_static or spec.domain in _PROTECTED_DYNAMIC_DOMAINS
            )
        return ComponentStatusVO(
            domain=spec.domain,
            enabled=entry.enabled,
            running=running,
            source=entry.source,
            read_only=read_only,
            runtime_configurable=spec.runtime_configurable,
            restart_required=(entry.enabled != running),
            config=_redact_secrets(entry.config),
            fields=extract_component_field_specs(spec),
            field_sources=dict(entry.field_sources),
        )

    def list_running_domains(self) -> list[str]:
        """Return the sorted domains of built-in components currently running."""
        return sorted(
            spec.domain for spec in self._specs if self._loader.is_running(spec.domain)
        )

    async def list_component_statuses(self) -> list[ComponentStatusVO]:
        """Return runtime status and configuration for all built-in components."""
        resolved = await self.resolve_all()
        return [
            self._build_status_vo(spec, resolved[spec.domain]) for spec in self._specs
        ]

    def _validate_dependency_graph(
        self,
        domain: str,
        target_enabled: bool,
        resolved: Mapping[str, ResolvedComponentConfig],
    ) -> None:
        """Reject enabling a component with disabled dependencies or disabling one required by an enabled dependent."""
        if target_enabled:
            for dep in self._get_dependencies(domain):
                dep_entry = resolved.get(dep)
                if dep_entry is not None and not dep_entry.enabled:
                    raise ConfigurationConflictError(
                        f"Cannot enable component '{domain}' while required dependency '{dep}' is disabled."
                    )
            return

        for spec in self._specs:
            if spec.domain == domain:
                continue
            other_entry = resolved.get(spec.domain)
            if (
                other_entry is not None
                and other_entry.enabled
                and domain in self._get_dependencies(spec.domain)
            ):
                raise ConfigurationConflictError(
                    f"Cannot disable component '{domain}' while dependent component '{spec.domain}' is enabled."
                )

    async def update_component_config(
        self,
        domain: str,
        updates: Mapping[str, Any],
    ) -> ComponentStatusVO:
        """Merge ``updates`` onto ``domain``'s current config, validate, live-reconfigure if supported, and persist."""
        spec = self._specs_by_domain.get(domain)
        if spec is None:
            raise InvalidInputError(f"Unknown component domain: {domain!r}")
        if domain in _PROTECTED_DYNAMIC_DOMAINS:
            raise ConfigurationConflictError(
                f"Component '{domain}' cannot be modified dynamically via the API; configure it in config.yaml or environment variables."
            )

        async with self._update_lock:
            resolved = await self.resolve_all()
            current_entry = resolved[domain]
            if not spec.granular_config and current_entry.source.is_static:
                raise ConfigurationConflictError(
                    f"Component '{domain}' is managed by {current_entry.source} configuration and is read-only."
                )

            restored_updates: dict[str, Any] = _restore_redacted_secrets(
                updates, current_entry.config
            )
            merged_config: dict[str, Any] = {
                **current_entry.config,
                **restored_updates,
            }

            field_specs = extract_component_field_specs(spec)
            allowed_keys = {f.name for f in field_specs}
            extra_keys = set(restored_updates.keys()) - allowed_keys
            if extra_keys:
                raise InvalidInputError(
                    f"Unexpected configuration field(s) for component '{domain}': "
                    f"{', '.join(sorted(extra_keys))}"
                )
            for f_spec in field_specs:
                # Mashumaro's default `bool` deserializer coerces ints/strings to booleans;
                # reject non-bool values explicitly so malformed payloads fail with 400.
                if (
                    f_spec.type is ComponentFieldType.BOOLEAN
                    and f_spec.name in merged_config
                    and not isinstance(merged_config[f_spec.name], bool)
                ):
                    raise InvalidInputError(
                        f"Component '{domain}' field '{f_spec.name}' must be a boolean."
                    )

            schema_cls = load_component_config_schema(spec)
            if schema_cls is not None:
                try:
                    validated = schema_cls.from_dict(merged_config)
                    merged_config = validated.to_dict()
                except (
                    InvalidFieldValue,
                    MissingField,
                    ValueError,
                    TypeError,
                    KeyError,
                ) as err:
                    raise InvalidInputError(
                        f"Invalid configuration for component '{domain}': {err}"
                    ) from err

            if spec.granular_config:
                for key in restored_updates:
                    field_src = current_entry.field_sources.get(key)
                    if (
                        field_src is not None
                        and field_src.is_static
                        and merged_config.get(key) != current_entry.config.get(key)
                    ):
                        raise ConfigurationConflictError(
                            f"Field '{key}' of component '{domain}' is managed by {field_src} configuration and is read-only."
                        )
                if (
                    domain == "ai"
                    and "providers" in restored_updates
                    and merged_config.get("providers")
                    != current_entry.config.get("providers")
                ):
                    raise InvalidInputError(
                        "AI providers must be configured in config.yaml or environment variables."
                    )

            merged_config["enabled"] = is_component_enabled(spec, merged_config)
            self._validate_dependency_graph(
                domain, bool(merged_config["enabled"]), resolved
            )

            live_updated_comp: LiveConfigurable | None = None
            if spec.runtime_configurable:
                was_running = self._loader.is_running(domain)
                comp_instance = load_component_from_spec(spec)
                try:
                    await self._loader.async_reconfigure(
                        self._core, comp_instance, merged_config
                    )
                except ComponentError as err:
                    raise ConfigurationConflictError(
                        f"Cannot reconfigure component '{domain}': {err}"
                    ) from err
                except (ValueError, TypeError) as err:
                    if was_running and not self._loader.is_running(domain):
                        await self._loader.async_reconfigure(
                            self._core,
                            load_component_from_spec(spec),
                            current_entry.config,
                        )
                    raise InvalidInputError(
                        f"Failed to reconfigure component '{domain}': {err}"
                    ) from err
            elif merged_config["enabled"] and self._loader.is_running(domain):
                existing_comp = self._loader.get(domain)
                if isinstance(existing_comp, LiveConfigurable):
                    try:
                        await existing_comp.async_update_config(
                            self._core, merged_config
                        )
                    except (ValueError, TypeError) as err:
                        raise InvalidInputError(
                            f"Failed to reconfigure component '{domain}': {err}"
                        ) from err
                    live_updated_comp = existing_comp

            if spec.granular_config:
                updated_field_sources = dict(current_entry.field_sources)
                for key in restored_updates:
                    field_src = current_entry.field_sources.get(key)
                    if field_src is None or not field_src.is_static:
                        updated_field_sources[key] = ComponentConfigSource.DATABASE
                db_payload = {
                    key: merged_config.get(key)
                    for key, src in updated_field_sources.items()
                    if src is ComponentConfigSource.DATABASE
                }
                overall_source = _highest_source(
                    current_entry.source,
                    *updated_field_sources.values(),
                )
            else:
                updated_field_sources = {}
                db_payload = merged_config
                overall_source = ComponentConfigSource.DATABASE

            try:
                await async_save_component_config(
                    self._coordination, domain, db_payload
                )
            except Exception:
                if live_updated_comp is not None:
                    await live_updated_comp.async_update_config(
                        self._core, current_entry.config
                    )
                raise
            updated_entry = ResolvedComponentConfig(
                domain=domain,
                config=merged_config,
                enabled=bool(merged_config["enabled"]),
                source=overall_source,
                field_sources=updated_field_sources,
            )
            status_vo = self._build_status_vo(spec, updated_entry)
            logger.info(
                "Updated configuration for component %r (enabled=%s, running=%s, restart_required=%s)",
                domain,
                status_vo.enabled,
                status_vo.running,
                status_vo.restart_required,
            )
            return status_vo


CONFIG_SERVICE_KEY: web.AppKey[ConfigService] = web.AppKey("config_service")

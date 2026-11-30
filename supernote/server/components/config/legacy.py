"""Transitional bridge from legacy flat `ServerConfig` fields to per-component configs.

Translates top-level `config.yaml` fields (such as `mcp_enabled`, `web_enabled`,
and legacy `ai.providers`) into the canonical `{domain: {key: value}}` mapping
consumed by `ComponentLoader` and `ConfigService`.
"""

from __future__ import annotations

import copy
from dataclasses import fields
from typing import Any

from supernote.models.config import ComponentConfigSource
from supernote.server.config import ServerConfig

__all__ = [
    "build_static_component_configs",
    "resolve_static_component_sources",
]

_AI_PROVIDER_DOMAINS: frozenset[str] = frozenset(
    {"apple", "fake_ai", "gemini", "openai"}
)


def _configured_ai_provider_domains(server_config: ServerConfig) -> set[str]:
    declared = {
        server_config.ai.provider_type(name).strip().lower()
        for name in server_config.ai.providers
    }
    return (server_config.ai.active_provider_types | declared) & _AI_PROVIDER_DOMAINS


def _bridge_ai_provider_configs(
    server_config: ServerConfig,
    configs: dict[str, dict[str, Any]],
) -> None:
    """Copy legacy `ai.providers` entries one-way into per-provider component configs."""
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
            existing_providers = domain_cfg.get("providers", {})
            merged_providers = dict(existing_providers)
            for name, entry in legacy_entries.items():
                merged_providers[name] = {**merged_providers.get(name, {}), **entry}
            domain_cfg["providers"] = merged_providers
        configs[domain] = domain_cfg
    configs["ai"].pop("providers", None)


def resolve_static_component_sources(
    server_config: ServerConfig,
) -> dict[str, ComponentConfigSource]:
    """Return the static source tier (`ENV` or `YAML`) for every explicitly configured component domain."""
    sources = dict(server_config.component_sources)
    for domain in _configured_ai_provider_domains(server_config):
        sources.setdefault(domain, sources.get("ai", ComponentConfigSource.YAML))
    return sources


def build_static_component_configs(
    server_config: ServerConfig,
) -> dict[str, dict[str, Any]]:
    """Build a per-component configuration dictionary (`{domain: {key: value}}`) from `ServerConfig`.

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
    # Legacy one-off: `oauth` is historically toggled alongside `mcp_enabled`.
    configs["oauth"] = {
        **configs.get("oauth", {}),
        "enabled": bool(configs.get("mcp", {}).get("enabled", True)),
    }
    return configs

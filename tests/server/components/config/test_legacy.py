"""Tests for legacy flat ServerConfig to per-component bridging helpers."""

from __future__ import annotations

import os
from collections.abc import Generator
from pathlib import Path
from unittest.mock import patch

import pytest

from supernote.models.config import ComponentConfigSource
from supernote.server.components.config.legacy import (
    build_static_component_configs,
    resolve_static_component_sources,
)
from supernote.server.config import ServerConfig


@pytest.fixture(autouse=True)
def patch_server_config() -> Generator[None]:
    """Allow `ServerConfig.load` to execute real YAML and env resolution in isolated environment."""
    with patch.dict(os.environ, {}, clear=True):
        yield


def test_build_static_component_configs_bridges_legacy_ai_providers_one_way(
    tmp_path: Path,
) -> None:
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        """
ai:
  ocr:
    provider: ollama
    model: llava:7b
  providers:
    ollama:
      type: openai
      base_url: http://localhost:11434/v1
"""
    )

    server_config = ServerConfig.load(config_file=cfg_path)
    static_configs = build_static_component_configs(server_config)
    static_sources = resolve_static_component_sources(server_config)

    assert "providers" not in static_configs["ai"]
    assert static_configs["openai"]["enabled"] is True
    assert static_configs["openai"]["providers"]["ollama"]["base_url"] == (
        "http://localhost:11434/v1"
    )
    assert static_configs["gemini"]["enabled"] is False
    assert static_sources["openai"] is ComponentConfigSource.YAML
    assert "gemini" not in static_sources


def test_build_static_component_configs_preserves_root_component_sections(
    tmp_path: Path,
) -> None:
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        """
mcp:
  enabled: false
openai:
  enabled: true
  providers:
    ollama:
      base_url: http://localhost:11434/v1
"""
    )

    server_config = ServerConfig.load(config_file=cfg_path)
    static_configs = build_static_component_configs(server_config)
    static_sources = resolve_static_component_sources(server_config)

    assert static_configs["mcp"]["enabled"] is False
    assert static_configs["oauth"]["enabled"] is False
    assert static_configs["openai"]["enabled"] is True
    assert (
        static_configs["openai"]["providers"]["ollama"]["base_url"]
        == "http://localhost:11434/v1"
    )
    assert static_sources["mcp"] is ComponentConfigSource.YAML
    assert static_sources["openai"] is ComponentConfigSource.YAML


def test_env_gemini_api_key_preserves_yaml_provider_base_url(
    tmp_path: Path,
) -> None:
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        """
gemini:
  enabled: true
  providers:
    gemini:
      api_key: yaml-key
      base_url: https://custom-proxy.example/v1
"""
    )

    with patch.dict(os.environ, {"SUPERNOTE_GEMINI_API_KEY": "env-key"}):
        server_config = ServerConfig.load(config_file=cfg_path)

    static_configs = build_static_component_configs(server_config)
    gemini_entry = static_configs["gemini"]["providers"]["gemini"]
    assert gemini_entry["api_key"] == "env-key"
    assert gemini_entry["base_url"] == "https://custom-proxy.example/v1"

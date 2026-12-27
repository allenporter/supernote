import os
from collections.abc import Generator
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from supernote.server.config import (
    AiConfig,
    ModelConfig,
    ProviderConfig,
    ServerConfig,
)


@pytest.fixture(autouse=True)
def patch_server_config() -> Generator[None]:
    """Override the autouse fixture from conftest.py to do nothing.

    This ensures that ServerConfig.load() runs the real logic instead of returning a mock.
    """
    yield


def test_server_config_defaults(tmp_path: Path) -> None:
    """Test loading configuration with defaults."""
    config_dir = tmp_path / "config"
    config = ServerConfig.load(config_dir)

    assert config.host == "0.0.0.0"
    assert config.port == 8080
    assert config.storage_dir == "storage"
    assert config.auth.secret_key == ""
    assert config.auth.expiration_hours == 24
    assert config.auth.remember_me_expiration_hours == 720
    assert config.trace_log_file is None
    assert not (config_dir / "config.yaml").exists()


def test_server_config_load_from_file(tmp_path: Path) -> None:
    """Test loading configuration from a file including users."""
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    config_file = config_dir / "config.yaml"

    data = {
        "host": "127.0.0.1",
        "port": 9090,
        "auth": {
            "secret_key": "my-secret-key",
            "enable_registration": True,
        },
    }
    with open(config_file, "w") as f:
        yaml.safe_dump(data, f)

    config = ServerConfig.load(config_dir)

    assert config.host == "127.0.0.1"
    assert config.port == 9090
    assert config.auth.secret_key == "my-secret-key"
    assert config.auth.enable_registration is True


def test_server_config_env_var_override(tmp_path: Path) -> None:
    """Test that environment variables override config file."""
    config_dir = tmp_path / "config"
    with patch.dict(
        os.environ,
        {
            "SUPERNOTE_JWT_SECRET": "env-secret",
            "SUPERNOTE_REMEMBER_ME_EXPIRATION_HOURS": "168",
            "SUPERNOTE_HOST": "1.2.3.4",
            "SUPERNOTE_PORT": "5555",
        },
    ):
        config = ServerConfig.load(config_dir)
        assert config.auth.secret_key == "env-secret"
        assert config.auth.remember_me_expiration_hours == 168
        assert config.host == "1.2.3.4"
        assert config.port == 5555


def test_example_config_is_valid() -> None:
    """Ensure config-example.yaml can be loaded by ServerConfig."""
    base_dir = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
    config_path = os.path.join(base_dir, "config-example.yaml")

    config = ServerConfig.load(config_file=config_path)

    assert config.host == "0.0.0.0"
    assert config.port == 8080
    assert config.storage_dir == "storage"
    assert config.auth.secret_key == "CHANGE_ME_TO_A_SECURE_RANDOM_STRING"
    assert config.auth.enable_registration is False


def test_configured_base_url_none_when_unset() -> None:
    """configured_base_url returns None when SUPERNOTE_BASE_URL is not set."""
    config = ServerConfig()
    assert config.configured_base_url is None


def test_configured_base_url_strips_trailing_slash() -> None:
    """configured_base_url returns the configured URL without a trailing slash."""
    config = ServerConfig(_base_url="https://notes.example.com/")
    assert config.configured_base_url == "https://notes.example.com"


def test_base_url_uses_configured_value() -> None:
    """base_url uses the configured base URL when set."""
    config = ServerConfig(_base_url="https://notes.example.com/")
    assert config.base_url == "https://notes.example.com"


def test_base_url_falls_back_to_host_and_port() -> None:
    """base_url falls back to host:port when SUPERNOTE_BASE_URL is unset."""
    config = ServerConfig(host="127.0.0.1", port=9090)
    assert config.configured_base_url is None
    assert config.base_url == "http://127.0.0.1:9090"


def test_base_url_fallback_maps_wildcard_host_to_localhost() -> None:
    """base_url fallback maps the 0.0.0.0 wildcard host to localhost."""
    config = ServerConfig(host="0.0.0.0", port=8080)
    assert config.base_url == "http://localhost:8080"


def test_configured_base_url_from_env(tmp_path: Path) -> None:
    """configured_base_url reflects SUPERNOTE_BASE_URL from the environment."""
    config_dir = tmp_path / "config"
    with patch.dict(os.environ, {"SUPERNOTE_BASE_URL": "https://env.example.com/"}):
        config = ServerConfig.load(config_dir)
        assert config.configured_base_url == "https://env.example.com"
        assert config.base_url == "https://env.example.com"


def test_server_config_webhooks_default_disabled(tmp_path: Path) -> None:
    """Webhooks config defaults to an empty mapping (disabled)."""
    config_dir = tmp_path / "config"
    config = ServerConfig.load(config_dir)

    assert config.webhooks == {}


def test_server_config_load_webhooks_from_file(tmp_path: Path) -> None:
    """Webhook endpoints are parsed from the config file."""
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    config_file = config_dir / "config.yaml"

    data = {
        "webhooks": {
            "enabled": True,
            "endpoints": [
                {
                    "url": "https://n8n.homelab.local/webhook/supernote",
                    "user": "alice@example.com",
                    "secret": "hmac-secret-key",
                    "events": ["note.sync_completed"],
                }
            ],
        }
    }
    with open(config_file, "w") as f:
        yaml.safe_dump(data, f)

    config = ServerConfig.load(config_dir)

    assert config.webhooks == {
        "enabled": True,
        "endpoints": [
            {
                "url": "https://n8n.homelab.local/webhook/supernote",
                "user": "alice@example.com",
                "secret": "hmac-secret-key",
                "events": ["note.sync_completed"],
            }
        ],
    }


def test_server_config_webhooks_enabled_env_var_override(tmp_path: Path) -> None:
    """SUPERNOTE_WEBHOOKS_ENABLED overrides the config file value."""
    config_dir = tmp_path / "config"
    with patch.dict(os.environ, {"SUPERNOTE_WEBHOOKS_ENABLED": "true"}):
        config = ServerConfig.load(config_dir)
        assert config.webhooks["enabled"] is True


def test_server_config_wiki_enabled_env_var_override(tmp_path: Path) -> None:
    """SUPERNOTE_WIKI_ENABLED overrides the config file value."""
    config_dir = tmp_path / "config"
    with patch.dict(os.environ, {"SUPERNOTE_WIKI_ENABLED": "true"}):
        config = ServerConfig.load(config_dir)
        assert config.wiki["enabled"] is True
    with patch.dict(os.environ, {"SUPERNOTE_WIKI_ENABLED": "false"}):
        config = ServerConfig.load(config_dir)
        assert config.wiki["enabled"] is False


def test_server_config_rapid_log_enabled_env_var_override(tmp_path: Path) -> None:
    """SUPERNOTE_RAPID_LOG_ENABLED overrides the config file value."""
    config_dir = tmp_path / "config"
    with patch.dict(os.environ, {"SUPERNOTE_RAPID_LOG_ENABLED": "true"}):
        config = ServerConfig.load(config_dir)
        assert config.rapid_log["enabled"] is True
    with patch.dict(os.environ, {"SUPERNOTE_RAPID_LOG_ENABLED": "false"}):
        config = ServerConfig.load(config_dir)
        assert config.rapid_log["enabled"] is False


def test_server_config_proxy_env_vars(tmp_path: Path) -> None:
    """Test that proxy configuration can be set via environment variables."""
    config_dir = tmp_path / "config"
    with patch.dict(
        os.environ,
        {
            "SUPERNOTE_PROXY_MODE": "strict",
            "SUPERNOTE_TRUSTED_PROXIES": "10.0.0.1,10.0.0.2",
        },
    ):
        config = ServerConfig.load(config_dir)
        assert config.proxy_mode == "strict"
        # The list should be parsed from the comma-separated string
        assert config.trusted_proxies == ["10.0.0.1", "10.0.0.2"]


def test_server_config_web_flags(tmp_path: Path) -> None:
    """Verify web_enabled and web_notebook_preview configuration loading."""
    config = ServerConfig()
    assert config.web_enabled is True
    assert config.web_notebook_preview is True
    assert config.mcp_enabled is True

    config_dir = tmp_path / "config"
    with patch.dict(
        os.environ,
        {
            "SUPERNOTE_WEB_ENABLED": "false",
            "SUPERNOTE_WEB_NOTEBOOK_PREVIEW": "0",
            "SUPERNOTE_MCP_ENABLED": "false",
        },
    ):
        loaded = ServerConfig.load(config_dir)
        assert loaded.web_enabled is False
        assert loaded.web_notebook_preview is False
        assert loaded.mcp_enabled is False


def test_server_config_ai_default_unconfigured() -> None:
    """AI providers and models are unconfigured by default."""
    config = ServerConfig()
    assert config.ai == AiConfig()
    assert config.ai.providers == {}
    assert config.ai.ocr is None
    assert config.ai.summary is None
    assert config.ai.embedding is None


def test_server_config_load_ai_from_file(tmp_path: Path) -> None:
    """Structured ai configuration is parsed from config.yaml."""
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    config_file = config_dir / "config.yaml"

    data = {
        "ai": {
            "providers": {
                "gemini": {"api_key": "gemini-key"},
                "openai": {
                    "base_url": "http://localhost:11434/v1",
                    "api_key": "ollama",
                },
            },
            "ocr": {
                "provider": "openai",
                "model": "qwen2.5-vl:7b",
                "max_concurrency": 2,
            },
            "summary": {
                "provider": "gemini",
                "model": "gemini-3.6-flash",
                "max_concurrency": 4,
            },
            "embedding": {
                "provider": "gemini",
                "model": "gemini-embedding-001",
                "max_concurrency": 8,
            },
        }
    }
    with open(config_file, "w") as f:
        yaml.safe_dump(data, f)

    config = ServerConfig.load(config_dir)

    assert config.ai.providers == {
        "gemini": ProviderConfig(api_key="gemini-key"),
        "openai": ProviderConfig(
            api_key="ollama",
            base_url="http://localhost:11434/v1",
        ),
    }
    assert config.ai.ocr == ModelConfig(
        provider="openai",
        model="qwen2.5-vl:7b",
        max_concurrency=2,
    )
    assert config.ai.summary == ModelConfig(
        provider="gemini",
        model="gemini-3.6-flash",
        max_concurrency=4,
    )
    assert config.ai.embedding == ModelConfig(
        provider="gemini",
        model="gemini-embedding-001",
        max_concurrency=8,
    )


def test_server_config_load_partial_ai_keeps_omitted_capabilities_none(
    tmp_path: Path,
) -> None:
    """Omitting ai.summary or ai.embedding in config.yaml leaves them disabled (None)."""
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    config_file = config_dir / "config.yaml"

    data = {
        "ai": {
            "providers": {
                "gemini": {"api_key": "gemini-key"},
            },
            "ocr": {
                "provider": "gemini",
                "model": "gemini-3.6-flash",
            },
        }
    }
    with open(config_file, "w") as f:
        yaml.safe_dump(data, f)

    config = ServerConfig.load(config_dir)
    assert config.ai.ocr == ModelConfig(provider="gemini", model="gemini-3.6-flash")
    assert config.ai.summary is None
    assert config.ai.embedding is None


def test_server_config_legacy_gemini_syncs_to_ai(tmp_path: Path) -> None:
    """Legacy gemini_* fields and env vars populate config.ai automatically."""
    default_gemini = ServerConfig(gemini_api_key="default-key")
    assert default_gemini.ai.ocr == ModelConfig(
        provider="gemini",
        model="gemini-3.5-flash-lite",
        max_concurrency=5,
    )
    assert default_gemini.ai.summary == ModelConfig(
        provider="gemini",
        model="gemini-3.5-flash-lite",
        max_concurrency=5,
    )
    assert default_gemini.ai.embedding == ModelConfig(
        provider="gemini",
        model="gemini-embedding-2",
        max_concurrency=5,
    )

    direct = ServerConfig(
        gemini_api_key="legacy-key",
        gemini_ocr_model="gemini-custom-ocr",
        gemini_embedding_model="gemini-custom-embed",
        gemini_max_concurrency=3,
    )
    assert direct.ai.providers["gemini"] == ProviderConfig(api_key="legacy-key")
    assert direct.ai.ocr == ModelConfig(
        provider="gemini",
        model="gemini-custom-ocr",
        max_concurrency=3,
    )
    assert direct.ai.summary == ModelConfig(
        provider="gemini",
        model="gemini-custom-ocr",
        max_concurrency=3,
    )
    assert direct.ai.embedding == ModelConfig(
        provider="gemini",
        model="gemini-custom-embed",
        max_concurrency=3,
    )

    config_dir = tmp_path / "config"
    with patch.dict(
        os.environ,
        {
            "SUPERNOTE_GEMINI_API_KEY": "env-gemini-key",
            "SUPERNOTE_GEMINI_OCR_MODEL": "gemini-env-ocr",
            "SUPERNOTE_GEMINI_EMBEDDING_MODEL": "gemini-env-embed",
            "SUPERNOTE_GEMINI_MAX_CONCURRENCY": "7",
        },
    ):
        loaded = ServerConfig.load(config_dir)
        assert loaded.ai.providers["gemini"] == ProviderConfig(api_key="env-gemini-key")
        assert loaded.ai.ocr == ModelConfig(
            provider="gemini",
            model="gemini-env-ocr",
            max_concurrency=7,
        )
        assert loaded.ai.summary == ModelConfig(
            provider="gemini",
            model="gemini-env-ocr",
            max_concurrency=7,
        )
        assert loaded.ai.embedding == ModelConfig(
            provider="gemini",
            model="gemini-env-embed",
            max_concurrency=7,
        )


def test_model_config_validation() -> None:
    """ModelConfig validates non-empty provider, model, positive max_concurrency, and prompt_override."""
    with pytest.raises(ValueError, match="non-empty provider"):
        ModelConfig(provider="  ", model="gemini-3.6-flash")

    with pytest.raises(ValueError, match="non-empty model"):
        ModelConfig(provider="gemini", model="")

    with pytest.raises(ValueError, match="max_concurrency must be >= 1"):
        ModelConfig(provider="gemini", model="gemini-3.6-flash", max_concurrency=0)

    with pytest.raises(ValueError, match="prompt_override must be non-empty"):
        ModelConfig(provider="local", model="DeepSeek-OCR-8bit", prompt_override="")

    with pytest.raises(ValueError, match="prompt_override must be non-empty"):
        ModelConfig(provider="local", model="DeepSeek-OCR-8bit", prompt_override="   ")

    cfg = ModelConfig(
        provider="local",
        model="DeepSeek-OCR-8bit",
        max_concurrency=1,
        prompt_override="Convert the document to markdown.",
    )
    assert cfg.prompt_override == "Convert the document to markdown."


def test_server_config_trace_log_flags(tmp_path: Path) -> None:
    """Verify trace_log_file defaults to disabled (None) and supports YAML/env opt-in."""
    config = ServerConfig()
    assert config.trace_log_file is None
    assert config.trace_log_unsafe is False
    assert config.log_level == "INFO"

    config_dir = tmp_path / "config"
    assert ServerConfig.load(config_dir).trace_log_file is None

    yaml_dir = tmp_path / "config_yaml_trace"
    yaml_dir.mkdir()
    yaml_trace = str(tmp_path / "yaml_trace.log")
    with open(yaml_dir / "config.yaml", "w") as f:
        yaml.safe_dump({"trace_log_file": yaml_trace}, f)
    yaml_loaded = ServerConfig.load(yaml_dir)
    assert yaml_loaded.trace_log_file == yaml_trace

    custom_trace = str(tmp_path / "custom_trace.log")
    with patch.dict(
        os.environ,
        {
            "SUPERNOTE_TRACE_LOG_FILE": custom_trace,
            "SUPERNOTE_TRACE_LOG_UNSAFE": "true",
        },
    ):
        loaded = ServerConfig.load(yaml_dir)
        assert loaded.trace_log_file == custom_trace
        assert loaded.trace_log_unsafe is True

    empty_dir = tmp_path / "config_empty_trace"
    with patch.dict(os.environ, {"SUPERNOTE_TRACE_LOG_FILE": ""}):
        disabled_trace = ServerConfig.load(empty_dir)
        assert disabled_trace.trace_log_file == ""


def test_server_config_log_level_and_token_expiration_env_overrides(
    tmp_path: Path,
) -> None:
    """Verify log_level and JWT/device token expiration env overrides and validation."""
    assert ServerConfig(log_level="debug").log_level == "DEBUG"
    assert ServerConfig(log_level=" info ").log_level == "INFO"
    assert ServerConfig(log_level="error").log_level == "ERROR"

    for invalid_level in ("VERBOSE", "WARN", "CRITICAL"):
        with pytest.raises(ValueError, match="Invalid log level"):
            ServerConfig(log_level=invalid_level)

    config_dir = tmp_path / "config"
    with patch.dict(
        os.environ,
        {
            "SUPERNOTE_LOG_LEVEL": "warning",
            "SUPERNOTE_JWT_EXPIRATION_HOURS": "12",
            "SUPERNOTE_DEVICE_EXPIRATION_HOURS": "720",
        },
    ):
        loaded = ServerConfig.load(config_dir)
        assert loaded.log_level == "WARNING"
        assert loaded.auth.expiration_hours == 12
        assert loaded.auth.device_expiration_hours == 720


def test_ai_provider_type_defaults_to_entry_name() -> None:
    """An entry's backend type is its `type`, or else its name."""
    ai = AiConfig(
        providers={
            "openai": ProviderConfig(base_url="http://localhost:11434/v1"),
            "llamacpp": ProviderConfig(
                type="openai", base_url="http://localhost:8080/v1"
            ),
        }
    )
    assert ai.provider_type("openai") == "openai"
    assert ai.provider_type("llamacpp") == "openai"
    assert ai.provider_type("gemini") == "gemini"


def test_server_config_load_named_ai_providers(tmp_path: Path) -> None:
    """Two entries of one type load from config.yaml under their own names."""
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    data = {
        "ai": {
            "providers": {
                "ollama": {"type": "openai", "base_url": "http://localhost:11434/v1"},
                "llamacpp": {"type": "openai", "base_url": "http://localhost:8080/v1"},
            },
            "summary": {"provider": "ollama", "model": "gemma3:27b"},
            "embedding": {"provider": "llamacpp", "model": "embeddinggemma"},
        }
    }
    with open(config_dir / "config.yaml", "w") as f:
        yaml.safe_dump(data, f)

    config = ServerConfig.load(config_dir)

    assert config.ai.providers["ollama"] == ProviderConfig(
        type="openai", base_url="http://localhost:11434/v1"
    )
    assert config.ai.provider_type("llamacpp") == "openai"


def test_default_user_quota_config_and_env(tmp_path: Path) -> None:
    """Verify default_user_quota defaults to 0 and parses YAML and env overrides."""
    assert ServerConfig().default_user_quota == 0

    config_dir = tmp_path / "config"
    config_dir.mkdir()
    quota_20gb = 20 * 1024**3
    quota_500mb = 500 * 1024**2
    with open(config_dir / "config.yaml", "w") as f:
        yaml.safe_dump({"default_user_quota": quota_20gb}, f)

    loaded = ServerConfig.load(config_dir)
    assert loaded.default_user_quota == quota_20gb

    with patch.dict(os.environ, {"SUPERNOTE_DEFAULT_USER_QUOTA": str(quota_500mb)}):
        env_loaded = ServerConfig.load(config_dir)
        assert env_loaded.default_user_quota == quota_500mb

    with patch.dict(os.environ, {"SUPERNOTE_DEFAULT_USER_QUOTA": "0"}):
        unlimited_loaded = ServerConfig.load(config_dir)
        assert unlimited_loaded.default_user_quota == 0

    with patch.dict(os.environ, {"SUPERNOTE_DEFAULT_USER_QUOTA": "invalid-size"}):
        fallback_loaded = ServerConfig.load(config_dir)
        assert fallback_loaded.default_user_quota == quota_20gb

    with patch.dict(os.environ, {"SUPERNOTE_DEFAULT_USER_QUOTA": "-10"}):
        neg_env_loaded = ServerConfig.load(config_dir)
        assert neg_env_loaded.default_user_quota == quota_20gb

    with pytest.raises(ValueError):
        ServerConfig(default_user_quota=-100)


def test_event_log_retention_days_config_and_env(tmp_path: Path) -> None:
    """Verify event_log_retention_days defaults to 90 and parses env overrides."""
    assert ServerConfig().event_log_retention_days == 90

    config_dir = tmp_path / "config"
    config_dir.mkdir()
    with open(config_dir / "config.yaml", "w") as f:
        yaml.safe_dump({"event_log_retention_days": 30}, f)

    loaded = ServerConfig.load(config_dir)
    assert loaded.event_log_retention_days == 30

    with patch.dict(os.environ, {"SUPERNOTE_EVENT_LOG_RETENTION_DAYS": "14"}):
        env_loaded = ServerConfig.load(config_dir)
        assert env_loaded.event_log_retention_days == 14

    with patch.dict(os.environ, {"SUPERNOTE_EVENT_LOG_RETENTION_DAYS": "0"}):
        zero_loaded = ServerConfig.load(config_dir)
        assert zero_loaded.event_log_retention_days == 0

    with patch.dict(os.environ, {"SUPERNOTE_EVENT_LOG_RETENTION_DAYS": "invalid"}):
        fallback_loaded = ServerConfig.load(config_dir)
        assert fallback_loaded.event_log_retention_days == 30

    with patch.dict(os.environ, {"SUPERNOTE_EVENT_LOG_RETENTION_DAYS": "-5"}):
        neg_loaded = ServerConfig.load(config_dir)
        assert neg_loaded.event_log_retention_days == 30

    with pytest.raises(ValueError):
        ServerConfig(event_log_retention_days=-1)


def test_server_config_default_component_sources(tmp_path: Path) -> None:
    """Unconfigured `ServerConfig.load` records no static `component_sources` and no active AI provider types."""
    default_cfg = ServerConfig.load(tmp_path / "missing")
    assert default_cfg.component_sources == {}
    assert default_cfg.root_component_configs == {}
    assert default_cfg.ai.active_provider_types == set()


def test_server_config_yaml_and_env_component_sources(tmp_path: Path) -> None:
    """Root `<domain>:` YAML sections record `'yaml'` provenance and `SUPERNOTE_*` env vars override with `'env'`."""
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    with open(config_dir / "config.yaml", "w") as f:
        yaml.safe_dump(
            {
                "mcp": {"enabled": False},
                "webhooks": {"enabled": True, "endpoints": []},
                "wiki": {"enabled": True, "debounce_seconds": 30},
            },
            f,
        )

    yaml_cfg = ServerConfig.load(config_dir)
    assert yaml_cfg.mcp_enabled is False
    assert yaml_cfg.component_sources["mcp"] == "yaml"
    assert yaml_cfg.component_sources["webhooks"] == "yaml"
    assert yaml_cfg.component_sources["wiki"] == "yaml"
    assert yaml_cfg.root_component_configs["mcp"] == {"enabled": False}

    with patch.dict(
        os.environ,
        {
            "SUPERNOTE_MCP_ENABLED": "true",
            "SUPERNOTE_WEBHOOKS_ENABLED": "false",
            "SUPERNOTE_WIKI_ENABLED": "false",
        },
    ):
        env_cfg = ServerConfig.load(config_dir)

    assert env_cfg.mcp_enabled is True
    assert env_cfg.component_sources["mcp"] == "env"
    assert env_cfg.component_sources["webhooks"] == "env"
    assert env_cfg.component_sources["wiki"] == "env"
    assert env_cfg.webhooks["enabled"] is False
    assert env_cfg.wiki["enabled"] is False


def test_ai_config_effective_text_fallback() -> None:
    """`AiConfig.effective_text` prefers explicit `text` and falls back to `summary`."""
    assert AiConfig().effective_text is None

    summary_cfg = ModelConfig(provider="gemini", model="gemini-3.5-flash-lite")
    text_cfg = ModelConfig(provider="gemini", model="gemini-3.6-flash")

    summary_only = AiConfig(summary=summary_cfg)
    assert summary_only.effective_text == summary_cfg

    both = AiConfig(summary=summary_cfg, text=text_cfg)
    assert both.effective_text == text_cfg

    legacy = ServerConfig(gemini_api_key="test-key")
    assert legacy.ai.text is None
    assert legacy.ai.effective_text == legacy.ai.summary
    assert legacy.ai.effective_text is not None
    assert legacy.ai.effective_text.provider == "gemini"

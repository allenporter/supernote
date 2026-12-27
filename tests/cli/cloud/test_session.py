"""Unit tests for `supernote.cli.cloud.session`."""

import os
from unittest.mock import patch

import pytest

from supernote.cli.cloud.session import (
    api_key_override,
    create_session,
    load_cached_auth,
    server_url_override,
    setup_logging,
)
from supernote.client.auth import ConstantAuth, FileCacheAuth


def test_load_cached_auth_no_cache_no_url(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Missing cache and server URL exits cleanly with code 1."""
    with pytest.raises(SystemExit) as exc_info:
        load_cached_auth()
    assert exc_info.value.code == 1
    captured = capsys.readouterr()
    assert "No cached credentials found" in captured.out
    assert "Legacy pickle cache" not in captured.out


def test_load_cached_auth_legacy_pkl_upgrade_hint(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Presence of a legacy ~/.cache/supernote.pkl prints an upgrade hint."""
    legacy_path = os.path.expanduser("~/.cache/supernote.pkl")
    os.makedirs(os.path.dirname(legacy_path), exist_ok=True)
    with open(legacy_path, "wb") as f:
        f.write(b"legacy-pickle")

    with pytest.raises(SystemExit) as exc_info:
        load_cached_auth()
    assert exc_info.value.code == 1
    captured = capsys.readouterr()
    assert "Legacy pickle cache" in captured.out
    assert "supernote cloud login" in captured.out


def test_load_cached_auth_no_host_in_cache(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Cache without a server host exits cleanly with code 1."""
    cache_path = os.path.expanduser("~/.cache/supernote.json")
    FileCacheAuth(cache_path).save_credentials("token-123", "")

    with pytest.raises(SystemExit) as exc_info:
        load_cached_auth()
    assert exc_info.value.code == 1
    captured = capsys.readouterr()
    assert "No server URL found in cached credentials" in captured.out


def test_load_cached_auth_success() -> None:
    """Valid cached credentials return FileCacheAuth and the cached host URL."""
    cache_path = os.path.expanduser("~/.cache/supernote.json")
    FileCacheAuth(cache_path).save_credentials("token-123", "http://cached-server:8080")

    auth, url = load_cached_auth()
    assert url == "http://cached-server:8080"
    assert auth.token == "token-123"


async def test_server_url_override_precedence() -> None:
    """server_url_override supersedes cached host and resets cleanly."""
    with server_url_override("http://bootstrap.example"):
        assert load_cached_auth()[1] == "http://bootstrap.example"

    cache_path = os.path.expanduser("~/.cache/supernote.json")
    FileCacheAuth(cache_path).save_credentials("token-123", "http://cached.example")

    assert load_cached_auth()[1] == "http://cached.example"
    with server_url_override("http://override.example"):
        assert load_cached_auth()[1] == "http://override.example"
        async with create_session() as sn:
            assert sn.client.host == "http://override.example"
        with server_url_override(None):
            assert load_cached_auth()[1] == "http://cached.example"
        assert load_cached_auth()[1] == "http://override.example"
    assert load_cached_auth()[1] == "http://cached.example"


def test_load_cached_auth_with_api_key_and_env(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """load_cached_auth supports api_key_override and SUPERNOTE_API_KEY / SUPERNOTE_URL."""
    with (
        api_key_override("sn_0123456789abcdef0123456789abcdef"),
        pytest.raises(SystemExit) as exc_info,
    ):
        load_cached_auth()
    assert exc_info.value.code == 1
    assert "Server URL required when using an API key" in capsys.readouterr().out

    with patch.dict(
        os.environ,
        {
            "SUPERNOTE_API_KEY": "sn_envkey0123456789abcdef01234567",
            "SUPERNOTE_URL": "http://127.0.0.1:8080",
        },
    ):
        with (
            server_url_override("http://127.0.0.1:9090"),
            api_key_override("sn_ctxkey0123456789abcdef01234567"),
        ):
            ctx_auth, ctx_url = load_cached_auth()
            assert isinstance(ctx_auth, ConstantAuth)
            assert ctx_auth.token == "sn_ctxkey0123456789abcdef01234567"
            assert ctx_url == "http://127.0.0.1:9090"

        auth, resolved_url = load_cached_auth()
        assert isinstance(auth, ConstantAuth)
        assert auth.token == "sn_envkey0123456789abcdef01234567"
        assert resolved_url == "http://127.0.0.1:8080"


def test_setup_logging() -> None:
    """setup_logging configures logging for both verbose and default modes."""
    setup_logging(verbose=True)
    setup_logging(verbose=False)

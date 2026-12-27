"""Tests for supernote.client.auth module."""

import json
import os
import stat
from pathlib import Path

import pytest
from aiohttp import web
from pytest_aiohttp import AiohttpClient

from supernote.client import Client
from supernote.client.auth import DEFAULT_CACHE_PATH, ConstantAuth, FileCacheAuth
from supernote.client.exceptions import UnauthorizedException
from supernote.models.base import BaseResponse


async def test_constant_auth() -> None:
    """Test ConstantAuth class methods and properties."""
    auth = ConstantAuth("my-secret-token")
    assert await auth.async_get_access_token() == "my-secret-token"
    assert auth.token == "my-secret-token"
    assert await auth.async_refresh_access_token("my-secret-token") is False


async def test_file_cache_auth_nonexistent_file(tmp_path: Path) -> None:
    """Test FileCacheAuth when cache file does not exist."""
    cache_file = str(tmp_path / "nonexistent" / "supernote.json")
    auth = FileCacheAuth(cache_file)
    assert auth.get_host() is None
    assert await auth.async_get_access_token() == ""


async def test_file_cache_auth_save_and_load_json(tmp_path: Path) -> None:
    """Test FileCacheAuth persists credentials as JSON and reloads them."""
    cache_path = tmp_path / "sub_dir" / "supernote.json"
    auth = FileCacheAuth(str(cache_path))
    auth.save_credentials("test-token-123", "https://cloud.supernote.com")

    assert cache_path.exists()
    assert json.loads(cache_path.read_text(encoding="utf-8")) == {
        "access_token": "test-token-123",
        "host": "https://cloud.supernote.com",
    }
    assert auth.get_host() == "https://cloud.supernote.com"
    assert await auth.async_get_access_token() == "test-token-123"

    reloaded = FileCacheAuth(str(cache_path))
    assert await reloaded.async_get_access_token() == "test-token-123"
    assert reloaded.get_host() == "https://cloud.supernote.com"


@pytest.mark.parametrize(
    "raw_bytes",
    [
        b"invalid json data",
        b"\x80\x04\x95\x05\x00\x00\x00\x00\x00\x00\x00}\x94.",
        b'["not", "a", "dict"]',
        b'{"access_token": "token123"}',
        b'{"host": "http://example.com"}',
        b'{"access_token": 123, "host": "http://example.com"}',
        b'{"access_token": "token123", "host": 456}',
    ],
)
async def test_file_cache_auth_invalid_cache_ignored(
    tmp_path: Path, raw_bytes: bytes
) -> None:
    """Corrupt, non-JSON, or schema-invalid cache files raise ValueError and leave auth empty."""
    cache_file = tmp_path / "invalid.json"
    cache_file.write_bytes(raw_bytes)

    auth = FileCacheAuth(str(cache_file))
    assert auth.get_host() is None
    assert await auth.async_get_access_token() == ""
    with pytest.raises(ValueError):
        auth._load_from_cache()


async def test_file_cache_auth_rejects_symlink_on_load(tmp_path: Path) -> None:
    """FileCacheAuth refuses to load credentials through a symlink."""
    target = tmp_path / "target.json"
    target.write_text(
        json.dumps({"access_token": "secret-tok", "host": "https://example.com"}),
        encoding="utf-8",
    )
    symlink = tmp_path / "link.json"
    symlink.symlink_to(target)

    auth = FileCacheAuth(str(symlink))
    assert auth.get_host() is None
    assert await auth.async_get_access_token() == ""
    with pytest.raises(ValueError, match="symlink"):
        auth._load_from_cache()


def test_file_cache_auth_rejects_symlink_on_save(tmp_path: Path) -> None:
    """FileCacheAuth refuses to write credentials through a symlink target."""
    target = tmp_path / "target.json"
    target.write_text("original", encoding="utf-8")
    symlink = tmp_path / "link.json"
    symlink.symlink_to(target)

    auth = FileCacheAuth(str(symlink))
    with pytest.raises(ValueError, match="symlink"):
        auth.save_credentials("new-tok", "https://example.com")

    assert target.read_text(encoding="utf-8") == "original"
    assert symlink.is_symlink()
    assert auth.token == ""
    assert auth.get_host() is None


async def test_auth_expiration_unauthorized(aiohttp_client: AiohttpClient) -> None:
    """Test handling of expired authentication token (401 Unauthorized)."""

    async def handler_csrf(request: web.Request) -> web.Response:
        return web.Response(text="ok", headers={"X-XSRF-TOKEN": "test-token"})

    async def handler_expired(request: web.Request) -> web.Response:
        return web.Response(status=401, text="Token Expired")

    app = web.Application()
    app.router.add_get("/api/csrf", handler_csrf)
    app.router.add_get("/api/protected", handler_expired)

    test_client = await aiohttp_client(app)
    base_url = str(test_client.make_url(""))

    auth = ConstantAuth("expired-token")
    client = Client(test_client.session, host=base_url, auth=auth)

    with pytest.raises(UnauthorizedException):
        await client.get_json("/api/protected", BaseResponse)


async def test_token_refresh_flow(tmp_path: Path) -> None:
    """Test updating token in cache when refreshed."""
    cache_file = str(tmp_path / "auth.json")
    auth = FileCacheAuth(cache_file)

    assert await auth.async_get_access_token() == ""

    auth.save_credentials("refreshed-token-xyz", "https://api.supernote.com")
    assert await auth.async_get_access_token() == "refreshed-token-xyz"
    assert auth.get_host() == "https://api.supernote.com"
    assert await auth.async_refresh_access_token("refreshed-token-xyz") is False


def test_file_cache_auth_enforces_0600_permissions(tmp_path: Path) -> None:
    """Verify FileCacheAuth atomically writes JSON cache files with strict 0600 permissions."""
    cache_file = tmp_path / "nested" / "supernote.json"
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    cache_file.write_bytes(b"stale")
    os.chmod(cache_file, 0o644)

    auth = FileCacheAuth(str(cache_file))
    auth.save_credentials("tok_secret", "http://localhost:8080")

    mode = stat.S_IMODE(cache_file.stat().st_mode)
    assert mode == 0o600
    assert list(cache_file.parent.iterdir()) == [cache_file]
    reloaded = FileCacheAuth(str(cache_file))
    assert reloaded.token == "tok_secret"
    assert reloaded.get_host() == "http://localhost:8080"


def test_default_cache_path_uses_json() -> None:
    """Default cache path uses JSON rather than pickle."""
    assert DEFAULT_CACHE_PATH == "~/.cache/supernote.json"

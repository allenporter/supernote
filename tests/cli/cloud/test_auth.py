"""Unit tests for `supernote.cli.cloud.auth`."""

import os
from pathlib import Path
from unittest.mock import patch

import pytest

from supernote.cli.cloud.auth import (
    async_cloud_keys_create,
    async_cloud_keys_list,
    async_cloud_keys_revoke,
    async_cloud_login,
)
from supernote.cli.cloud.files import async_cloud_ls, async_cloud_mkdir
from supernote.cli.cloud.session import api_key_override, server_url_override
from tests.cli.conftest import ADMIN_EMAIL, ADMIN_PASSWORD, CliServerEnv


async def test_async_cloud_login_success(
    cli_env: CliServerEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    """Logging in with valid credentials caches token and runs sanity checks."""
    await async_cloud_login(ADMIN_EMAIL, ADMIN_PASSWORD, cli_env.url)

    captured = capsys.readouterr()
    assert "✓ Login successful!" in captured.out
    assert "✓ User query successful!" in captured.out
    assert "✓ File list successful!" in captured.out


async def test_async_cloud_login_invalid_credentials(
    cli_env: CliServerEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    """Logging in with invalid credentials exits with code 1."""
    with pytest.raises(SystemExit) as exc_info:
        await async_cloud_login(ADMIN_EMAIL, "wrong-password", cli_env.url)
    assert exc_info.value.code == 1

    captured = capsys.readouterr()
    assert "Error during login flow:" in captured.out


async def test_cloud_keys_cli_and_headless_api_key_execution(
    cli_env: CliServerEnv,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify CLI API key management lifecycle and headless cloud commands without cached login."""
    await async_cloud_keys_list()
    assert "No active API keys." in capsys.readouterr().out

    await async_cloud_keys_create("Headless Script", expires_days=7)
    create_out = capsys.readouterr().out
    assert "Created API key 'Headless Script'" in create_out
    assert "Expires:" in create_out

    raw_key = ""
    key_id = ""
    for line in create_out.splitlines():
        if line.startswith("API Key: "):
            raw_key = line.removeprefix("API Key: ").strip()
        if "(ID: " in line:
            key_id = line.split("(ID: ", 1)[1].rstrip(")")
    assert raw_key.startswith("sn_")
    assert len(key_id) == 16

    await async_cloud_keys_list()
    list_out = capsys.readouterr().out
    assert key_id in list_out
    assert "Headless Script" in list_out

    cache_path = Path(os.path.expanduser("~/.cache/supernote.json"))
    saved_cache = cache_path.read_bytes()
    cache_path.unlink()
    try:
        with server_url_override(cli_env.url), api_key_override(raw_key):
            await async_cloud_mkdir("/NOTE/Note/HeadlessFolder")
        assert "Folder created successfully" in capsys.readouterr().out

        with patch.dict(
            os.environ,
            {"SUPERNOTE_API_KEY": raw_key, "SUPERNOTE_URL": cli_env.url},
        ):
            await async_cloud_ls("/NOTE/Note")
            assert "HeadlessFolder" in capsys.readouterr().out

            with pytest.raises(SystemExit) as exc_info:
                await async_cloud_keys_list()
            assert exc_info.value.code == 1
            capsys.readouterr()
    finally:
        cache_path.write_bytes(saved_cache)

    await async_cloud_keys_revoke(key_id)
    assert f"Revoked API key {key_id}" in capsys.readouterr().out

    with (
        server_url_override(cli_env.url),
        api_key_override(raw_key),
        pytest.raises(SystemExit) as exc_info,
    ):
        await async_cloud_ls("/")
    assert exc_info.value.code == 1

"""Shared session, credential loading, and logging helpers for `supernote cloud` CLI commands."""

import argparse
import asyncio
import logging
import os
import sys
from collections.abc import AsyncGenerator, Coroutine, Generator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from typing import Any

from supernote.client import Supernote
from supernote.client.auth import DEFAULT_CACHE_PATH, ConstantAuth, FileCacheAuth

__all__ = [
    "api_key_override",
    "create_session",
    "load_cached_auth",
    "run_cloud",
    "server_url_override",
    "setup_logging",
]

_server_url_override: ContextVar[str | None] = ContextVar(
    "supernote_server_url_override", default=None
)
_api_key_override: ContextVar[str | None] = ContextVar(
    "supernote_api_key_override", default=None
)


@contextmanager
def server_url_override(url: str | None) -> Generator[None]:
    """Use `url` instead of the cached server URL for sessions in this context.

    This lets a command-wide flag such as `supernote admin --url ...` apply to
    every session created while handling the command, without passing the URL
    through each helper. A `None` URL keeps the cached server URL.
    """
    token = _server_url_override.set(url)
    try:
        yield
    finally:
        _server_url_override.reset(token)


@contextmanager
def api_key_override(api_key: str | None) -> Generator[None]:
    """Use `api_key` instead of cached credentials for sessions in this context."""
    token = _api_key_override.set(api_key)
    try:
        yield
    finally:
        _api_key_override.reset(token)


def run_cloud(args: argparse.Namespace, coro: Coroutine[Any, Any, None]) -> None:
    """Run a cloud coroutine, honoring `--url` and `--api-key` overrides."""
    with (
        server_url_override(getattr(args, "url", None)),
        api_key_override(getattr(args, "api_key", None)),
    ):
        asyncio.run(coro)


def load_cached_auth() -> tuple[ConstantAuth | FileCacheAuth, str]:
    """Load credentials from context overrides, environment variables, or disk cache.

    The server URL is taken from an active `server_url_override`, `SUPERNOTE_URL`,
    or the cached credentials. The API key is taken from an active
    `api_key_override` or `SUPERNOTE_API_KEY`.
    """
    url = _server_url_override.get() or os.environ.get("SUPERNOTE_URL")
    api_key = _api_key_override.get() or os.environ.get("SUPERNOTE_API_KEY")
    cache_path = os.path.expanduser(DEFAULT_CACHE_PATH)

    if api_key:
        if not url and os.path.exists(cache_path):
            url = FileCacheAuth(cache_path).get_host()
        if not url:
            print(
                "Error: Server URL required when using an API key "
                "(pass --url or set SUPERNOTE_URL)."
            )
            sys.exit(1)
        return ConstantAuth(api_key), url

    if not os.path.exists(cache_path) and not url:
        legacy_cache_path = os.path.expanduser("~/.cache/supernote.pkl")
        if os.path.exists(legacy_cache_path):
            print(
                f"Note: Legacy pickle cache at {legacy_cache_path} is no longer "
                "supported (credentials now use JSON)."
            )
        print(f"Error: No cached credentials found at {cache_path}")
        print(
            "Please run 'supernote cloud login --url <URL> <EMAIL>' "
            "or set SUPERNOTE_API_KEY and SUPERNOTE_URL."
        )
        sys.exit(1)

    auth = FileCacheAuth(cache_path)
    if not url:
        url = auth.get_host()
        if not url:
            print("Error: No server URL found in cached credentials.")
            print("Please run 'supernote cloud login --url <URL> <EMAIL>' first.")
            sys.exit(1)

    return auth, url


@asynccontextmanager
async def create_session() -> AsyncGenerator[Supernote]:
    """Initialize Supernote session with API key or cached credentials."""
    auth, url = load_cached_auth()
    async with Supernote.from_auth(auth, host=url) as sn:
        yield sn


def setup_logging(verbose: bool = False) -> None:
    """Setup logging configuration."""
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        stream=sys.stdout,
    )
    if verbose:
        logging.getLogger("supernote").setLevel(logging.DEBUG)
        logging.getLogger("aiohttp").setLevel(logging.DEBUG)

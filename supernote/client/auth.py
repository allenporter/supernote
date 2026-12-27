"""Authentication token providers for the Supernote HTTP client.

This module defines the `supernote.client.auth.AbstractAuth` interface consumed by
`supernote.client.client.Client` and `supernote.client.Supernote.from_auth` (including optional
reactive token rotation via `AbstractAuth.async_refresh_access_token`), along with concrete
implementations for static in-memory tokens (`ConstantAuth`) and local disk-cached tokens
(`FileCacheAuth`, stored in `~/.cache/supernote.json`).
"""

import errno
import json
import logging
import os
import tempfile
from abc import ABC, abstractmethod

_LOGGER = logging.getLogger(__name__)

DEFAULT_CACHE_PATH = "~/.cache/supernote.json"
"""Default file path for cached authentication credentials."""

__all__ = [
    "AbstractAuth",
    "ConstantAuth",
    "DEFAULT_CACHE_PATH",
    "FileCacheAuth",
]


class AbstractAuth(ABC):
    """Authentication library."""

    @abstractmethod
    async def async_get_access_token(self) -> str:
        """Return a valid access token."""

    async def async_refresh_access_token(self, failed_token: str) -> bool:
        """Refresh the access token after a token-invalid error.

        Args:
            failed_token: The exact non-empty token sent on the failed request,
                allowing implementations with a refresh lock to skip redundant
                refreshes if a concurrent caller already rotated the token.

        Returns:
            True if a refreshed token is now available and the caller should
            retry once.
        """
        return False


class ConstantAuth(AbstractAuth):
    """Authentication library."""

    def __init__(self, access_token: str):
        """Initialize the auth."""
        self._access_token = access_token

    async def async_get_access_token(self) -> str:
        """Return a valid access token."""
        return self._access_token

    @property
    def token(self) -> str:
        """Return the access token."""
        return self._access_token


class FileCacheAuth(AbstractAuth):
    """Authentication library that caches token in a file."""

    def __init__(self, cache_path: str):
        """Initialize the auth."""
        self._cache_path = cache_path
        self._access_token: str | None = None
        self._host: str | None = None
        try:
            self._load_from_cache()
        except ValueError as err:
            _LOGGER.info(f"No cached credentials found at {self._cache_path} ({err})")

    async def async_get_access_token(self) -> str:
        """Return a valid access token."""
        return self._access_token or ""

    @property
    def token(self) -> str:
        """Return the access token."""
        return self._access_token or ""

    def get_host(self) -> str | None:
        """Return the cached host URL."""
        return self._host

    def _load_from_cache(self) -> None:
        if os.path.islink(self._cache_path):
            raise ValueError("Cache file must not be a symlink")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(self._cache_path, flags)
        except FileNotFoundError as err:
            raise ValueError("Cache file does not exist") from err
        except OSError as err:
            if err.errno == errno.ELOOP:
                raise ValueError("Cache file must not be a symlink") from err
            raise ValueError(f"Failed to open cache file: {err}") from err

        try:
            with os.fdopen(fd, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as err:
            raise ValueError(f"Failed to load token from cache: {err}") from err

        if not isinstance(data, dict):
            raise ValueError("Cache file is not a JSON object")
        access_token = data.get("access_token")
        if not isinstance(access_token, str):
            raise ValueError("Cache file is missing a valid string 'access_token'")
        host = data.get("host")
        if not isinstance(host, str):
            raise ValueError("Cache file is missing a valid string 'host'")

        self._access_token = access_token
        self._host = host

    def save_credentials(self, token: str, host: str) -> None:
        """Save access token and host to cache."""
        if os.path.islink(self._cache_path):
            raise ValueError(
                f"Refusing to write credentials to symlink: {self._cache_path}"
            )

        cache_dir = os.path.dirname(self._cache_path)
        if cache_dir:
            os.makedirs(cache_dir, exist_ok=True)

        fd, tmp_path = tempfile.mkstemp(
            prefix=".supernote-auth-",
            suffix=".tmp",
            dir=cache_dir or ".",
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"access_token": token, "host": host}, f)
            os.chmod(tmp_path, 0o600)
            if os.path.islink(self._cache_path):
                raise ValueError(
                    f"Refusing to write credentials to symlink: {self._cache_path}"
                )
            os.replace(tmp_path, self._cache_path)
        except BaseException:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise

        self._access_token = token
        self._host = host

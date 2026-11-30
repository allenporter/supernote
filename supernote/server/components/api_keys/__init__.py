"""Static Bearer API keys vertical component (`ApiKeysComponent`).

Owns personal `sn_...` API key persistence (`ApiKeyService`), token
verification via the ``"auth"`` platform (`api_keys/auth.py`), and management
endpoints (`/api/extended/keys*`) via the ``"http"`` platform (`api_keys/http.py`).

Provides `API_KEY_PREFIX`, `API_KEY_SERVICE_KEY`, `ApiKeyService`, and
`ApiKeysComponent`.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from supernote.server.core import ServerCore

from .service import API_KEY_PREFIX, API_KEY_SERVICE_KEY, ApiKeyService

__all__ = [
    "API_KEY_PREFIX",
    "API_KEY_SERVICE_KEY",
    "ApiKeyService",
    "ApiKeysComponent",
]


class ApiKeysComponent:
    """Vertical component providing static `sn_...` Bearer API keys via `auth` and `http` platforms."""

    domain = "api_keys"
    dependencies: tuple[str, ...] = ()
    platforms: tuple[str, ...] = ("auth", "http")

    async def async_setup(self, core: ServerCore, config: Mapping[str, Any]) -> None:
        """Instantiate `ApiKeyService` and bind `API_KEY_SERVICE_KEY` on `core.app`."""
        core.app[API_KEY_SERVICE_KEY] = ApiKeyService(core.session_manager)

    async def async_start(self, core: ServerCore) -> None:
        """No-op; API key endpoints and auth verification require no background workers."""

    async def async_stop(self, core: ServerCore) -> None:
        """No-op; API keys require no background task teardown."""

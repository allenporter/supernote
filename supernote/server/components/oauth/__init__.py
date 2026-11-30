"""OAuth 2.1 Authorization Server component (`OAuthComponent`).

Implements OAuth 2.1 authorization for MCP and third-party clients on the
primary HTTP server, including client metadata discovery, interactive login and
consent bridging, persistent grant storage (`OAuthGrantStore`), and token
verification via the ``"auth"`` platform. By encapsulating the Starlette/MCP
OAuth provider behind a vertical component, the rest of the server stays
decoupled from OAuth while `mcp` declares a clean dependency on `oauth`.

Provides `OAUTH_GRANT_STORE_KEY`, `OAuthComponent`, `OAuthGrantStore`, and
`OAuthTokenGrant`.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from supernote.server.core import ServerCore

from .grants import OAUTH_GRANT_STORE_KEY, OAuthGrantStore, OAuthTokenGrant

__all__ = [
    "OAUTH_GRANT_STORE_KEY",
    "OAuthComponent",
    "OAuthGrantStore",
    "OAuthTokenGrant",
]


class OAuthComponent:
    """Vertical component providing OAuth 2.1 authorization and token auth via `auth` and `http` platforms."""

    domain = "oauth"
    dependencies: tuple[str, ...] = ()
    platforms: tuple[str, ...] = ("auth", "http")

    async def async_setup(self, core: ServerCore, config: Mapping[str, Any]) -> None:
        """Instantiate `OAuthGrantStore` and bind `OAUTH_GRANT_STORE_KEY` on `core.app`."""
        core.app[OAUTH_GRANT_STORE_KEY] = OAuthGrantStore(core.session_manager)

    async def async_start(self, core: ServerCore) -> None:
        """No-op; OAuth endpoints are served directly on the primary `aiohttp` app."""

    async def async_stop(self, core: ServerCore) -> None:
        """No-op; OAuth endpoints require no background task teardown."""

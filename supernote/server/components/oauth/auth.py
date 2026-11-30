"""OAuth 2.1 `"auth"` platform integration (`OAuthAuthProvider` and `async_setup_auth`)."""

from __future__ import annotations

from supernote.server.components.auth import AuthRegistrar
from supernote.server.core import ServerCore
from supernote.server.services.user import API_KEY_PREFIX, SessionState

from .grants import OAUTH_GRANT_STORE_KEY, OAuthGrantStore

__all__ = ["OAuthAuthProvider", "async_setup_auth"]


class OAuthAuthProvider:
    """`AuthProvider` verifying OAuth 2.1 Bearer access tokens and revoking grants on lifecycle events."""

    def __init__(self, grant_store: OAuthGrantStore) -> None:
        self._grant_store = grant_store

    @property
    def name(self) -> str:
        return "oauth"

    def matches_token(self, token: str) -> bool:
        """Match opaque Bearer tokens that are neither `sn_...` API keys nor 3-part JWTs."""
        return (
            bool(token)
            and not token.startswith(API_KEY_PREFIX)
            and token.count(".") != 2
        )

    async def verify_token(self, token: str) -> SessionState | None:
        """Verify an OAuth 2.1 access token via `OAuthGrantStore`."""
        return await self._grant_store.verify_token(token)

    async def on_password_changed(self, user_id: int) -> None:
        """Revoke all OAuth grants when a user's password is changed or reset."""
        await self._grant_store.revoke_user_grants(user_id)

    async def on_account_deleted(self, user_id: int) -> None:
        """Delete all OAuth grants when a user account is permanently cleared."""
        await self._grant_store.revoke_user_grants(user_id)


async def async_setup_auth(core: ServerCore, registrar: AuthRegistrar) -> None:
    """Register `OAuthAuthProvider` with the `"auth"` platform."""
    grant_store = core.app[OAUTH_GRANT_STORE_KEY]
    registrar.register_provider(OAuthAuthProvider(grant_store))

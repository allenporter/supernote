"""Static API key `"auth"` platform integration (`ApiKeyAuthProvider` and `async_setup_auth`)."""

from __future__ import annotations

from supernote.server.components.auth import AuthRegistrar
from supernote.server.core import ServerCore
from supernote.server.services.user import SessionState

from .service import API_KEY_PREFIX, API_KEY_SERVICE_KEY, ApiKeyService

__all__ = ["ApiKeyAuthProvider", "async_setup_auth"]


class ApiKeyAuthProvider:
    """`AuthProvider` verifying `sn_...` static Bearer API keys.

    Static API keys intentionally survive password resets so headless agents
    can be rotated independently; they are purged when an account is deleted.
    """

    def __init__(self, service: ApiKeyService) -> None:
        self._service = service

    @property
    def name(self) -> str:
        return "api_keys"

    def matches_token(self, token: str) -> bool:
        """Match tokens bearing the `sn_` static API key prefix."""
        return token.startswith(API_KEY_PREFIX)

    async def verify_token(self, token: str) -> SessionState | None:
        """Verify a static API key via `ApiKeyService`."""
        return await self._service.verify_key(token)

    async def on_password_changed(self, user_id: int) -> None:
        """No-op; static API keys are revoked individually rather than on password reset."""

    async def on_account_deleted(self, user_id: int) -> None:
        """Purge all API keys when a user account is permanently cleared."""
        await self._service.revoke_user_keys(user_id)


async def async_setup_auth(core: ServerCore, registrar: AuthRegistrar) -> None:
    """Register `ApiKeyAuthProvider` with the `"auth"` platform."""
    service = core.app[API_KEY_SERVICE_KEY]
    registrar.register_provider(ApiKeyAuthProvider(service))

"""Unit tests for the API keys `"auth"` platform provider (`ApiKeyAuthProvider`)."""

from __future__ import annotations

import hashlib

from supernote.models.user import UpdatePasswordDTO, UserRegisterDTO
from supernote.server.components.api_keys import API_KEY_SERVICE_KEY, ApiKeyService
from supernote.server.components.api_keys.auth import ApiKeyAuthProvider
from supernote.server.components.auth import AUTH_REGISTRAR_KEY, AuthProvider
from supernote.server.core import ServerCore
from supernote.server.services.user import AuthMethod
from tests.server.components.conftest import LoadComponents


def test_api_key_auth_provider_token_matching(
    api_key_service: ApiKeyService,
) -> None:
    """ApiKeyAuthProvider matches only `sn_`-prefixed tokens."""
    provider = ApiKeyAuthProvider(api_key_service)
    assert isinstance(provider, AuthProvider)
    assert provider.name == "api_keys"
    assert provider.matches_token("sn_0123456789abcdef0123456789abcdef") is True
    assert provider.matches_token("") is False
    assert provider.matches_token("opaque_oauth_token") is False
    assert provider.matches_token("header.payload.signature") is False


async def test_api_keys_auth_platform_verifies_survives_password_change_and_clears_on_delete(
    component_core: ServerCore,
    load_components: LoadComponents,
) -> None:
    """Loading `auth` + `api_keys` verifies `sn_...` keys, preserves them on password reset, and clears on delete."""
    await load_components("auth", "api_keys")
    registrar = component_core.app[AUTH_REGISTRAR_KEY]
    assert registrar.provider_names == ("api_keys",)

    user = await component_core.user_service.register(
        UserRegisterDTO(
            email="apikey-platform@example.com",
            password=hashlib.md5(b"password123").hexdigest(),
        )
    )
    service = component_core.app[API_KEY_SERVICE_KEY]
    raw_token, _ = await service.create_key(user.id, "Platform Key")

    session = await component_core.user_service.verify_token(raw_token)
    assert session is not None
    assert session.auth_method == AuthMethod.API_KEY
    assert session.user_id == user.id

    await component_core.user_service.update_password(
        "apikey-platform@example.com",
        UpdatePasswordDTO(password=hashlib.md5(b"rotated").hexdigest()),
    )
    assert await component_core.user_service.verify_token(raw_token) is not None

    component_core.config.auth.enable_registration = True
    await component_core.user_service.clear_account("apikey-platform@example.com")
    assert await service.list_keys(user.id) == []


async def test_api_keys_rejected_when_api_keys_component_disabled(
    component_core: ServerCore,
    load_components: LoadComponents,
    api_key_service: ApiKeyService,
) -> None:
    """When `api_keys` is not loaded, existing `sn_...` tokens are rejected by UserService."""
    await load_components("auth")
    user = await component_core.user_service.register(
        UserRegisterDTO(
            email="apikey-disabled@example.com",
            password=hashlib.md5(b"password123").hexdigest(),
        )
    )
    raw_token, _ = await api_key_service.create_key(user.id, "Disabled Key")

    assert await component_core.user_service.verify_token(raw_token) is None

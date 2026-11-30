"""Unit tests for the OAuth `"auth"` platform provider (`OAuthAuthProvider`)."""

from __future__ import annotations

import hashlib

from supernote.models.user import UserRegisterDTO
from supernote.server.components.api_keys import ApiKeyService
from supernote.server.components.api_keys.auth import ApiKeyAuthProvider
from supernote.server.components.auth import AUTH_REGISTRAR_KEY, AuthProvider
from supernote.server.components.oauth import OAUTH_GRANT_STORE_KEY, OAuthGrantStore
from supernote.server.components.oauth.auth import OAuthAuthProvider
from supernote.server.core import ServerCore
from supernote.server.services.user import AuthMethod
from tests.server.components.conftest import LoadComponents


def test_oauth_auth_provider_token_matching(
    oauth_grant_store: OAuthGrantStore,
) -> None:
    """OAuthAuthProvider matches opaque non-JWT tokens while ignoring empty strings and JWTs."""
    provider = OAuthAuthProvider(oauth_grant_store)
    assert isinstance(provider, AuthProvider)
    assert provider.name == "oauth"
    assert provider.matches_token("opaque_oauth_token_value") is True
    assert provider.matches_token("") is False
    assert provider.matches_token("header.payload.signature") is False


async def test_oauth_provider_before_api_key_provider_falls_through(
    component_core: ServerCore,
    oauth_grant_store: OAuthGrantStore,
    api_key_service: ApiKeyService,
) -> None:
    """UserService.verify_token falls through to later AuthProviders when an earlier match returns None."""
    user = await component_core.user_service.register(
        UserRegisterDTO(
            email="fallthrough@example.com",
            password=hashlib.md5(b"password123").hexdigest(),
        )
    )
    raw_key, _ = await api_key_service.create_key(user.id, "Later Provider Key")
    component_core.user_service.set_auth_providers(
        (OAuthAuthProvider(oauth_grant_store), ApiKeyAuthProvider(api_key_service))
    )

    session = await component_core.user_service.verify_token(raw_key)
    assert session is not None
    assert session.auth_method == AuthMethod.API_KEY
    assert session.user_id == user.id


async def test_oauth_auth_platform_registers_provider_and_verifies_tokens(
    component_core: ServerCore,
    load_components: LoadComponents,
) -> None:
    """Loading `auth` + `oauth` wires OAuthAuthProvider into UserService for token auth and cleanup."""
    await load_components("auth", "oauth")
    registrar = component_core.app[AUTH_REGISTRAR_KEY]
    assert registrar.provider_names == ("oauth",)

    user = await component_core.user_service.register(
        UserRegisterDTO(
            email="oauth-platform@example.com",
            password=hashlib.md5(b"password123").hexdigest(),
        )
    )
    grant_store = component_core.app[OAUTH_GRANT_STORE_KEY]
    access, _ = await grant_store.create_grant(
        user.id, "https://client.example.com/", ["supernote:all"]
    )

    session = await component_core.user_service.verify_token(access)
    assert session is not None
    assert session.auth_method == AuthMethod.OAUTH
    assert session.user_id == user.id

    component_core.config.auth.enable_registration = True
    await component_core.user_service.clear_account("oauth-platform@example.com")
    assert await grant_store.list_grants(user.id) == []


async def test_oauth_tokens_rejected_when_oauth_component_disabled(
    component_core: ServerCore,
    load_components: LoadComponents,
    oauth_grant_store: OAuthGrantStore,
) -> None:
    """When `oauth` is not loaded, existing OAuth access tokens are rejected by UserService."""
    await load_components("auth")
    user = await component_core.user_service.register(
        UserRegisterDTO(
            email="oauth-disabled@example.com",
            password=hashlib.md5(b"password123").hexdigest(),
        )
    )
    access, _ = await oauth_grant_store.create_grant(
        user.id, "https://client.example.com/", ["supernote:all"]
    )

    assert await component_core.user_service.verify_token(access) is None

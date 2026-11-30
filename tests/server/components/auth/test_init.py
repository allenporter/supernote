"""Unit tests for `AuthComponent`, `AuthRegistrar`, and `AuthProvider` delegation."""

from __future__ import annotations

import hashlib
import sys
from collections.abc import Mapping
from types import ModuleType
from typing import Any

import pytest

from supernote.models.user import UpdatePasswordDTO, UserRegisterDTO
from supernote.server.components import KNOWN_PLATFORMS
from supernote.server.components.auth import (
    AUTH_REGISTRAR_KEY,
    AuthComponent,
    AuthProvider,
    AuthRegistrar,
)
from supernote.server.core import Component, ComponentLoader, PlatformHost, ServerCore
from supernote.server.services.user import AuthMethod, SessionState
from tests.server.components.conftest import LoadComponents


class _StubAuthProvider:
    """In-memory `AuthProvider` test double recording verification and lifecycle hooks."""

    def __init__(
        self,
        name: str = "stub",
        prefix: str = "stub_",
        sessions: dict[str, SessionState] | None = None,
    ) -> None:
        self._name = name
        self._prefix = prefix
        self._sessions = dict(sessions or {})
        self.password_changed_user_ids: list[int] = []
        self.account_deleted_user_ids: list[int] = []

    @property
    def name(self) -> str:
        return self._name

    def matches_token(self, token: str) -> bool:
        return token.startswith(self._prefix)

    async def verify_token(self, token: str) -> SessionState | None:
        return self._sessions.get(token)

    async def on_password_changed(self, user_id: int) -> None:
        self.password_changed_user_ids.append(user_id)

    async def on_account_deleted(self, user_id: int) -> None:
        self.account_deleted_user_ids.append(user_id)


async def test_auth_component_protocol_and_idempotent_lifecycle(
    component_core: ServerCore,
    load_components: LoadComponents,
) -> None:
    """AuthComponent satisfies Component + PlatformHost, locks registrar, and stops idempotently."""
    loader = await load_components("auth")
    comp = loader.get("auth")
    assert isinstance(comp, AuthComponent)
    assert set(comp.hosted_platforms) <= KNOWN_PLATFORMS
    assert isinstance(comp, Component)
    assert isinstance(comp, PlatformHost)

    registrar = component_core.app[AUTH_REGISTRAR_KEY]
    assert isinstance(registrar, AuthRegistrar)
    assert registrar is comp.get_platform_registrar()
    assert registrar.providers == ()
    assert registrar.provider_names == ()
    assert component_core.user_service.auth_providers == ()

    with pytest.raises(RuntimeError, match="after platforms are finalized"):
        registrar.register_provider(_StubAuthProvider())

    await loader.async_stop_all(component_core)
    await loader.async_stop_all(component_core)
    assert component_core.user_service.auth_providers == ()


def test_auth_registrar_validates_provider_names() -> None:
    """AuthRegistrar preserves registration order and rejects blank or duplicate provider names."""
    registrar = AuthRegistrar()
    first = _StubAuthProvider(name="api_keys", prefix="sn_")
    second = _StubAuthProvider(name="oauth", prefix="oa_")
    assert isinstance(first, AuthProvider)

    registrar.register_provider(first)
    registrar.register_provider(second)
    assert registrar.providers == (first, second)
    assert registrar.provider_names == ("api_keys", "oauth")

    with pytest.raises(ValueError, match="non-empty"):
        registrar.register_provider(_StubAuthProvider(name="   "))

    with pytest.raises(ValueError, match="Duplicate auth provider"):
        registrar.register_provider(_StubAuthProvider(name="oauth"))


async def test_auth_platform_loads_external_provider_and_delegates_verification(
    component_core: ServerCore,
) -> None:
    """A component declaring `platforms = ('auth',)` wires its AuthProvider into UserService."""
    expected_session = SessionState(
        token="stub_valid",
        email="alice@example.com",
        user_id=42,
        equipment_no=None,
        expires_at=9_999_999_999,
        auth_method=AuthMethod.API_KEY,
        actor_id="key-1",
    )
    provider = _StubAuthProvider(
        name="custom_tokens",
        prefix="stub_",
        sessions={"stub_valid": expected_session},
    )

    pkg_name = "tests.server.components.auth._synthetic_auth_pkg"
    platform_mod_name = f"{pkg_name}.auth"

    pkg = ModuleType(pkg_name)
    setattr(pkg, "__path__", [])
    platform_mod = ModuleType(platform_mod_name)

    async def async_setup_auth(core: ServerCore, registrar: AuthRegistrar) -> None:
        registrar.register_provider(provider)

    setattr(platform_mod, "async_setup_auth", async_setup_auth)

    class _ExternalAuthComponent:
        domain = "synthetic_auth"
        dependencies: tuple[str, ...] = ()
        platforms: tuple[str, ...] = ("auth",)

        async def async_setup(
            self, core: ServerCore, config: Mapping[str, Any]
        ) -> None:
            pass

        async def async_start(self, core: ServerCore) -> None:
            pass

        async def async_stop(self, core: ServerCore) -> None:
            pass

    _ExternalAuthComponent.__module__ = pkg_name

    sys.modules[pkg_name] = pkg
    sys.modules[platform_mod_name] = platform_mod
    try:
        loader = ComponentLoader()
        loader.register(AuthComponent())
        loader.register(_ExternalAuthComponent())
        await loader.async_setup_all(component_core, {})
        await loader.async_load_all_platforms(component_core)

        assert component_core.user_service.auth_providers == (provider,)
        assert (
            await component_core.user_service.verify_token("stub_valid")
            == expected_session
        )
        assert await component_core.user_service.verify_token("stub_unknown") is None

        await loader.async_stop_all(component_core)
        assert component_core.user_service.auth_providers == ()
        assert await component_core.user_service.verify_token("stub_valid") is None
    finally:
        sys.modules.pop(platform_mod_name, None)
        sys.modules.pop(pkg_name, None)


async def test_user_service_notifies_auth_providers_on_lifecycle_events(
    component_core: ServerCore,
) -> None:
    """UserService notifies AuthProviders on password changes/resets and account deletion."""
    user_service = component_core.user_service
    provider = _StubAuthProvider(name="lifecycle_probe", prefix="probe_")
    user_service.set_auth_providers((provider,))

    email = "lifecycle@example.com"
    pw1 = hashlib.md5(b"password-one").hexdigest()
    pw2 = hashlib.md5(b"password-two").hexdigest()
    pw3 = hashlib.md5(b"password-three").hexdigest()
    pw4 = hashlib.md5(b"password-four").hexdigest()

    user = await user_service.register(
        UserRegisterDTO(email=email, password=pw1, user_name="Lifecycle User")
    )

    await user_service.update_password(email, UpdatePasswordDTO(password=pw2))
    await user_service.admin_reset_password(email, pw3)
    assert await user_service.retrieve_password(email, pw4) is True
    assert provider.password_changed_user_ids == [user.id, user.id, user.id]
    assert provider.account_deleted_user_ids == []

    # Enable registration so clear_account is permitted.
    component_core.config.auth.enable_registration = True
    deleted_id = await user_service.clear_account(email)
    assert deleted_id == user.id
    assert provider.account_deleted_user_ids == [user.id]

"""Authentication platform host component (`AuthComponent` and `AuthRegistrar`).

Hosts the ``"auth"`` platform so vertical components contributing non-session
authentication mechanisms (such as OAuth 2.1 grants or static API keys) can
register `AuthProvider` implementations via
``<component>.auth:async_setup_auth(core, registrar)``. During platform
finalization, `AuthComponent` locks the registrar and binds the ordered
providers onto `core.user_service`.

Provides `AuthComponent`, `AuthProvider`, `AuthRegistrar`, and `AUTH_REGISTRAR_KEY`.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from aiohttp import web

from supernote.server.core import ServerCore
from supernote.server.services.user import AuthProvider

__all__ = [
    "AUTH_REGISTRAR_KEY",
    "AuthComponent",
    "AuthProvider",
    "AuthRegistrar",
]


class AuthRegistrar:
    """Registrar passed into ``<component>.auth:async_setup_auth(core, registrar)``."""

    def __init__(self) -> None:
        self._providers: list[AuthProvider] = []
        self._provider_names: set[str] = set()
        self._finalized = False

    def register_provider(self, provider: AuthProvider) -> None:
        """Register an `AuthProvider` to handle matching tokens and credential lifecycle events."""
        if self._finalized:
            raise RuntimeError(
                "Cannot register auth provider after platforms are finalized"
            )
        name = provider.name.strip()
        if not name:
            raise ValueError("AuthProvider.name must be a non-empty string")
        if name in self._provider_names:
            raise ValueError(f"Duplicate auth provider name: {name!r}")
        self._provider_names.add(name)
        self._providers.append(provider)

    def mark_finalized(self) -> None:
        """Lock the registrar against further provider registrations."""
        self._finalized = True

    @property
    def providers(self) -> tuple[AuthProvider, ...]:
        """Registered `AuthProvider` instances in registration order."""
        return tuple(self._providers)

    @property
    def provider_names(self) -> tuple[str, ...]:
        """Registered auth provider names in registration order."""
        return tuple(provider.name.strip() for provider in self._providers)


AUTH_REGISTRAR_KEY: web.AppKey[AuthRegistrar] = web.AppKey("auth_registrar")
"""Typed `AppKey` exposing the active `AuthRegistrar` on `core.app`."""


class AuthComponent:
    """Platform host component managing the `"auth"` platform."""

    domain = "auth"
    dependencies: tuple[str, ...] = ()
    platforms: tuple[str, ...] = ("http",)
    hosted_platforms: tuple[str, ...] = ("auth",)

    def __init__(self) -> None:
        self._registrar: AuthRegistrar | None = None

    def get_platform_registrar(self) -> AuthRegistrar:
        """Return the `AuthRegistrar` initialized during `async_setup`."""
        assert self._registrar is not None
        return self._registrar

    async def async_setup(self, core: ServerCore, config: Mapping[str, Any]) -> None:
        """Initialize `AuthRegistrar` and expose `AUTH_REGISTRAR_KEY` on ``core.app``."""
        registrar = AuthRegistrar()
        self._registrar = registrar
        core.app[AUTH_REGISTRAR_KEY] = registrar

    async def async_finalize_platforms(self, core: ServerCore) -> None:
        """Lock `AuthRegistrar` and bind registered `AuthProvider`s onto `core.user_service`."""
        registrar = self.get_platform_registrar()
        registrar.mark_finalized()
        core.user_service.set_auth_providers(registrar.providers)

    async def async_start(self, core: ServerCore) -> None:
        """No-op; auth providers are active as soon as platforms are finalized."""

    async def async_stop(self, core: ServerCore) -> None:
        """Clear bound auth providers idempotently on shutdown."""
        core.user_service.set_auth_providers(())

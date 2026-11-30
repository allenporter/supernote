"""Cross-notebook timeline platform host component (`TimelineComponent`, `TimelineRegistrar`).

Hosts the ``"timeline"`` platform so vertical components contributing chronological
activity (such as `note_metadata` page activity, Rapid Logging diffs, or completed tasks)
can register `TimelineProvider` implementations via
``<component>.timeline:async_setup_timeline(core, registrar)``. During platform
finalization, `TimelineComponent` locks the registrar and binds the ordered providers
onto `TimelineService`.

Provides `TimelineComponent`, `TimelineEntry`, `TimelineProvider`, `TimelineQuery`,
`TimelineRegistrar`, `TimelineService`, `PAGE_TIMELINE_KIND`, `TIMELINE_REGISTRAR_KEY`,
and `TIMELINE_SERVICE_KEY`.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from supernote.server.core import ServerCore

from .platform import (
    PAGE_TIMELINE_KIND,
    TIMELINE_REGISTRAR_KEY,
    TimelineEntry,
    TimelineProvider,
    TimelineQuery,
    TimelineRegistrar,
)
from .service import TIMELINE_SERVICE_KEY, TimelineService

__all__ = [
    "PAGE_TIMELINE_KIND",
    "TIMELINE_REGISTRAR_KEY",
    "TIMELINE_SERVICE_KEY",
    "TimelineComponent",
    "TimelineEntry",
    "TimelineProvider",
    "TimelineQuery",
    "TimelineRegistrar",
    "TimelineService",
]


class TimelineComponent:
    """Platform host component serving the pluggable cross-notebook activity timeline."""

    domain = "timeline"
    dependencies: tuple[str, ...] = ()
    platforms: tuple[str, ...] = ("http",)
    hosted_platforms: tuple[str, ...] = ("timeline",)

    def __init__(self) -> None:
        self._registrar: TimelineRegistrar | None = None
        self._service: TimelineService | None = None

    def get_platform_registrar(self) -> TimelineRegistrar:
        """Return the `TimelineRegistrar` initialized during `async_setup`."""
        assert self._registrar is not None
        return self._registrar

    async def async_setup(self, core: ServerCore, config: Mapping[str, Any]) -> None:
        """Initialize `TimelineRegistrar` and `TimelineService` on `core.app`."""
        _ = config
        registrar = TimelineRegistrar()
        service = TimelineService()
        self._registrar = registrar
        self._service = service
        core.app[TIMELINE_REGISTRAR_KEY] = registrar
        core.app[TIMELINE_SERVICE_KEY] = service

    async def async_finalize_platforms(self, core: ServerCore) -> None:
        """Lock `TimelineRegistrar` and bind registered `TimelineProvider`s onto `TimelineService`."""
        _ = core
        registrar = self.get_platform_registrar()
        registrar.mark_finalized()
        if self._service is not None:
            self._service.set_providers(registrar.providers)

    async def async_start(self, core: ServerCore) -> None:
        """No-op; timeline queries run on demand."""
        _ = core

    async def async_stop(self, core: ServerCore) -> None:
        """Clear bound providers idempotently on shutdown."""
        _ = core
        if self._service is not None:
            self._service.set_providers(())

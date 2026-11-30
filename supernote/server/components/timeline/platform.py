"""Pluggable timeline platform protocol and registrar (`TimelineProvider`, `TimelineRegistrar`).

Vertical components contributing chronological activity items (such as handwritten pages,
Rapid Logging diffs, or completed tasks) implement `TimelineProvider` and register it via
``<component>.timeline:async_setup_timeline(core, registrar)``.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timezone
from typing import Any, Protocol, runtime_checkable

from aiohttp import web

__all__ = [
    "PAGE_TIMELINE_KIND",
    "TIMELINE_REGISTRAR_KEY",
    "TimelineEntry",
    "TimelineProvider",
    "TimelineQuery",
    "TimelineRegistrar",
]

PAGE_TIMELINE_KIND = "page"


@dataclass(frozen=True)
class TimelineQuery:
    """Normalized query parameters passed to each registered `TimelineProvider`."""

    user_id: int
    """Owner user ID."""

    tz: timezone
    """Client timezone used for `YYYY-MM-DD` day bucketing."""

    start_ms: int | None = None
    """Optional inclusive lower UTC epoch-ms bound."""

    end_ms: int | None = None
    """Optional exclusive upper UTC epoch-ms bound."""

    max_ts: int | None = None
    """Optional inclusive upper UTC epoch-ms bound derived from pagination cursor."""

    include_blank: bool = False
    """When True, page providers include pages without foreground drawables."""

    starred_only: bool = False
    """When True, providers restrict results to starred/priority items."""

    include_summaries: bool = True
    """When True, page providers attach optional AI summary blurbs."""


@dataclass(frozen=True)
class TimelineEntry:
    """Generic chronological entry emitted by a `TimelineProvider`."""

    kind: str
    """Provider kind identifier (e.g. `'page'`, `'rapid_log'`, `'task'`)."""

    entry_id: str
    """Stable per-kind identifier within a day (e.g. `'1001:0'`)."""

    day: str
    """Calendar day (`YYYY-MM-DD`) in `TimelineQuery.tz`."""

    timestamp_ms: int
    """UTC epoch milliseconds used for chronological ordering."""

    sources: tuple[str, ...] = ()
    """Activity provenance labels (e.g. `('created',)`, `('created', 'edited')`)."""

    payload: Any = None
    """Provider-specific typed payload (e.g. `TimelinePageVO` for `kind == 'page'`)."""

    @property
    def sort_key(self) -> tuple[int, str, str]:
        return (self.timestamp_ms, self.kind, self.entry_id)


@runtime_checkable
class TimelineProvider(Protocol):
    """Protocol implemented by components contributing entries to the timeline platform."""

    @property
    def kind(self) -> str:
        """Unique item kind identifier owned by this provider (e.g. `'page'`)."""
        ...

    async def query(self, query: TimelineQuery) -> Sequence[TimelineEntry]:
        """Return chronological `TimelineEntry` items matching `query`."""
        ...


class TimelineRegistrar:
    """Registrar passed into ``<component>.timeline:async_setup_timeline(core, registrar)``."""

    def __init__(self) -> None:
        self._providers: list[TimelineProvider] = []
        self._provider_kinds: set[str] = set()
        self._finalized = False

    def register_provider(self, provider: TimelineProvider) -> None:
        """Register a `TimelineProvider` for a unique item `kind`."""
        if self._finalized:
            raise RuntimeError(
                "Cannot register timeline provider after platforms are finalized"
            )
        kind = provider.kind.strip()
        if not kind:
            raise ValueError("TimelineProvider.kind must be a non-empty string")
        if kind in self._provider_kinds:
            raise ValueError(f"Duplicate timeline provider kind: {kind!r}")
        self._provider_kinds.add(kind)
        self._providers.append(provider)

    def mark_finalized(self) -> None:
        """Lock the registrar against further provider registrations."""
        self._finalized = True

    @property
    def providers(self) -> tuple[TimelineProvider, ...]:
        """Registered `TimelineProvider` instances in registration order."""
        return tuple(self._providers)

    @property
    def provider_kinds(self) -> tuple[str, ...]:
        """Registered timeline provider kinds in registration order."""
        return tuple(provider.kind for provider in self._providers)


TIMELINE_REGISTRAR_KEY: web.AppKey[TimelineRegistrar] = web.AppKey("timeline_registrar")
"""Typed `AppKey` exposing the active `TimelineRegistrar` on `core.app`."""

"""Unit tests for `supernote.server.components.timeline.TimelineComponent` and platform registrar."""

from __future__ import annotations

from collections.abc import Sequence

import pytest

from supernote.models.timeline import TimelineDaysRequestDTO, TimelinePagesRequestDTO
from supernote.server.components.timeline import (
    PAGE_TIMELINE_KIND,
    TIMELINE_REGISTRAR_KEY,
    TIMELINE_SERVICE_KEY,
    TimelineEntry,
    TimelineProvider,
    TimelineQuery,
    TimelineRegistrar,
    TimelineService,
)
from supernote.server.core import Component, PlatformHost, ServerCore
from tests.server.components.conftest import LoadComponents


class _FakeProvider:
    """In-memory `TimelineProvider` stub for testing multi-provider aggregation."""

    def __init__(self, kind: str, entries: Sequence[TimelineEntry] = ()) -> None:
        self._kind = kind
        self._entries = tuple(entries)

    @property
    def kind(self) -> str:
        return self._kind

    async def query(self, query: TimelineQuery) -> Sequence[TimelineEntry]:
        return [
            entry
            for entry in self._entries
            if (query.start_ms is None or entry.timestamp_ms >= query.start_ms)
            and (query.end_ms is None or entry.timestamp_ms < query.end_ms)
            and (query.max_ts is None or entry.timestamp_ms <= query.max_ts)
        ]


async def test_timeline_component_lifecycle(
    component_core: ServerCore,
    load_components: LoadComponents,
) -> None:
    """Verify TimelineComponent is a pure platform host that discovers note_metadata's provider."""
    loader = await load_components("timeline", "note_metadata")
    component = loader.get("timeline")
    assert isinstance(component, Component)
    assert isinstance(component, PlatformHost)
    assert component.domain == "timeline"
    assert component.dependencies == ()
    assert component.platforms == ("http",)
    assert component.hosted_platforms == ("timeline",)

    registrar = component_core.app[TIMELINE_REGISTRAR_KEY]
    service = component_core.app[TIMELINE_SERVICE_KEY]
    assert isinstance(registrar, TimelineRegistrar)
    assert isinstance(service, TimelineService)
    assert registrar.provider_kinds == (PAGE_TIMELINE_KIND,)
    assert [p.kind for p in service.providers] == [PAGE_TIMELINE_KIND]

    # Registrar is locked after platform finalization.
    with pytest.raises(RuntimeError, match="finalized"):
        registrar.register_provider(_FakeProvider("rapid_log"))

    await loader.async_stop_all(component_core)
    assert service.providers == ()
    await loader.async_stop_all(component_core)


async def test_timeline_component_runs_standalone_without_providers(
    component_core: ServerCore,
    load_components: LoadComponents,
) -> None:
    """Verify TimelineComponent loads cleanly with zero providers when note_metadata is disabled."""
    loader = await load_components("timeline")
    service = component_core.app[TIMELINE_SERVICE_KEY]
    assert service.providers == ()
    pages = await service.list_pages(1, TimelinePagesRequestDTO())
    assert pages.items == []
    await loader.async_stop_all(component_core)


async def test_timeline_component_stop_after_setup_only(
    component_core: ServerCore,
    load_components: LoadComponents,
) -> None:
    """Verify stopping after async_setup (without async_start) is clean."""
    loader = await load_components("timeline", start=False)
    await loader.async_stop_all(component_core)


def test_timeline_registrar_validates_provider_kinds() -> None:
    """Verify TimelineRegistrar enforces non-empty, unique kinds and finalization lock."""
    registrar = TimelineRegistrar()
    p1 = _FakeProvider("rapid_log")
    assert isinstance(p1, TimelineProvider)
    registrar.register_provider(p1)
    assert registrar.provider_kinds == ("rapid_log",)

    with pytest.raises(ValueError, match="non-empty"):
        registrar.register_provider(_FakeProvider("   "))

    with pytest.raises(ValueError, match="Duplicate"):
        registrar.register_provider(_FakeProvider("rapid_log"))

    registrar.mark_finalized()
    with pytest.raises(RuntimeError, match="finalized"):
        registrar.register_provider(_FakeProvider("task"))


async def test_timeline_service_aggregates_multiple_providers_and_filters_by_kind() -> (
    None
):
    """Verify TimelineService merges, sorts, and counts entries across registered providers."""
    log_entry = TimelineEntry(
        kind="rapid_log",
        entry_id="diff-1",
        day="2026-03-14",
        timestamp_ms=1773496800000,
        sources=("state_changed",),
        payload={"text": "Ship timeline platform"},
    )
    task_entry = TimelineEntry(
        kind="task",
        entry_id="task-9",
        day="2026-03-14",
        timestamp_ms=1773500400000,
        sources=("completed",),
        payload={"title": "Renew gym"},
    )
    earlier_log = TimelineEntry(
        kind="rapid_log",
        entry_id="diff-0",
        day="2026-03-12",
        timestamp_ms=1773324000000,
        sources=("added",),
        payload={"text": "Draft platform RFC"},
    )

    service = TimelineService(
        providers=(
            _FakeProvider("rapid_log", [log_entry, earlier_log]),
            _FakeProvider("task", [task_entry]),
        )
    )

    all_entries = await service.list_entries(1, TimelineDaysRequestDTO())
    assert [(e.kind, e.entry_id) for e in all_entries] == [
        ("task", "task-9"),
        ("rapid_log", "diff-1"),
        ("rapid_log", "diff-0"),
    ]

    only_logs = await service.list_entries(
        1, TimelineDaysRequestDTO(), kinds=("rapid_log",)
    )
    assert [(e.kind, e.entry_id) for e in only_logs] == [
        ("rapid_log", "diff-1"),
        ("rapid_log", "diff-0"),
    ]

    days = await service.list_days(1, TimelineDaysRequestDTO())
    assert [(d.date, d.count) for d in days.days] == [
        ("2026-03-14", 2),
        ("2026-03-12", 1),
    ]

    task_days = await service.list_days(1, TimelineDaysRequestDTO(), kinds=("task",))
    assert [(d.date, d.count) for d in task_days.days] == [("2026-03-14", 1)]

    # list_pages scopes strictly to the "page" provider.
    pages = await service.list_pages(1, TimelinePagesRequestDTO())
    assert pages.items == []

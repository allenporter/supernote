"""Unit tests for `supernote.server.components.rapid_log.RapidLogComponent`."""

from __future__ import annotations

from supernote.server.components.rapid_log import (
    RAPID_LOG_SERVICE_KEY,
    RapidLogService,
)
from supernote.server.core import Component, ServerCore
from tests.server.components.conftest import LoadComponents


async def test_rapid_log_component_lifecycle(
    component_core: ServerCore,
    load_components: LoadComponents,
) -> None:
    """Verify RapidLogComponent registers RapidLogService and supports idempotent start/stop."""
    loader = await load_components("rapid_log")
    component = loader.get("rapid_log")
    assert isinstance(component, Component)
    assert component.domain == "rapid_log"
    assert component.dependencies == ("transcript",)
    assert component.platforms == ("processor",)
    assert isinstance(component_core.app[RAPID_LOG_SERVICE_KEY], RapidLogService)

    await loader.async_stop_all(component_core)
    await loader.async_stop_all(component_core)


async def test_rapid_log_component_stop_after_setup_only(
    component_core: ServerCore,
    load_components: LoadComponents,
) -> None:
    """Verify stopping after async_setup (without async_start) is clean."""
    loader = await load_components("rapid_log", start=False)
    await loader.async_stop_all(component_core)

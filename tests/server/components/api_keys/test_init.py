"""Unit tests for `supernote.server.components.api_keys.ApiKeysComponent`."""

from __future__ import annotations

from supernote.server.components.api_keys import (
    API_KEY_SERVICE_KEY,
    ApiKeysComponent,
    ApiKeyService,
)
from supernote.server.core import Component, ServerCore
from tests.server.components.conftest import LoadComponents


async def test_api_keys_component_lifecycle(
    component_core: ServerCore,
    load_components: LoadComponents,
) -> None:
    """ApiKeysComponent satisfies Component, binds API_KEY_SERVICE_KEY, and stops idempotently."""
    loader = await load_components("api_keys")
    component = loader.get("api_keys")
    assert isinstance(component, ApiKeysComponent)
    assert isinstance(component, Component)
    assert component.domain == "api_keys"
    assert component.dependencies == ()
    assert component.platforms == ("auth", "http")
    assert isinstance(component_core.app[API_KEY_SERVICE_KEY], ApiKeyService)

    await loader.async_stop_all(component_core)
    await loader.async_stop_all(component_core)

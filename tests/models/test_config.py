"""Unit tests for `supernote.models.config`."""

from __future__ import annotations

from supernote.models.config import (
    ComponentConfigSource,
    ComponentListResponseVO,
    ComponentStatusResponseVO,
    ComponentStatusVO,
    UpdateComponentConfigDTO,
)


def test_component_status_vo_camel_case_serialization() -> None:
    """`ComponentStatusVO` serializes camelCase aliases (`readOnly`, `runtimeConfigurable`, `restartRequired`)."""
    vo = ComponentStatusVO(
        domain="webhooks",
        enabled=True,
        running=True,
        source=ComponentConfigSource.DATABASE,
        read_only=False,
        runtime_configurable=True,
        restart_required=False,
        config={"enabled": True},
    )
    expected_vo_dict = {
        "domain": "webhooks",
        "enabled": True,
        "running": True,
        "source": "database",
        "readOnly": False,
        "runtimeConfigurable": True,
        "restartRequired": False,
        "config": {"enabled": True},
    }
    assert vo.to_dict() == expected_vo_dict
    assert ComponentListResponseVO(components=[vo]).to_dict() == {
        "success": True,
        "components": [expected_vo_dict],
    }
    assert ComponentStatusResponseVO(component=vo).to_dict() == {
        "success": True,
        "component": expected_vo_dict,
    }


def test_update_component_config_dto_deserialization() -> None:
    """`UpdateComponentConfigDTO` parses a component configuration update payload."""
    dto = UpdateComponentConfigDTO.from_dict({"config": {"enabled": True}})
    assert dto.config == {"enabled": True}

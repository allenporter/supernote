"""Wire models for the server component configuration API.

Shared by the `config` server component (`supernote.server.components.config`)
and `supernote.client.config.ConfigClient`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from mashumaro import field_options
from mashumaro.config import TO_DICT_ADD_OMIT_NONE_FLAG, BaseConfig
from mashumaro.mixins.json import DataClassJSONMixin

from .base import BaseResponse

__all__ = [
    "ComponentConfigSource",
    "ComponentListResponseVO",
    "ComponentStatusResponseVO",
    "ComponentStatusVO",
    "ServerFeaturesVO",
    "UpdateComponentConfigDTO",
]


class ComponentConfigSource(StrEnum):
    """Origin tier for a component's effective configuration."""

    ENV = "env"
    YAML = "yaml"
    DATABASE = "database"
    DEFAULT = "default"

    @property
    def is_static(self) -> bool:
        """Whether this tier comes from static startup configuration (`env` or `yaml`)."""
        return self in (ComponentConfigSource.ENV, ComponentConfigSource.YAML)


@dataclass
class ComponentStatusVO(DataClassJSONMixin):
    """Effective runtime status and configuration provenance for a built-in component."""

    domain: str
    """Component domain identifier (e.g. `'webhooks'`, `'wiki'`, `'mcp'`)."""

    enabled: bool
    """Whether the component is configured as enabled."""

    running: bool
    """Whether the component is currently active in `ComponentLoader`."""

    source: ComponentConfigSource
    """Configuration source tier (`ENV`, `YAML`, `DATABASE`, or `DEFAULT`)."""

    read_only: bool = field(metadata=field_options(alias="readOnly"))
    """Whether dynamic edits are blocked (e.g. pinned by `env` or `yaml`)."""

    runtime_configurable: bool = field(
        metadata=field_options(alias="runtimeConfigurable")
    )
    """Whether changes apply live without a server restart."""

    restart_required: bool = field(
        default=False,
        metadata=field_options(alias="restartRequired"),
    )
    """Whether the component's persisted enabled state differs from its running state."""

    config: dict[str, Any] = field(default_factory=dict)
    """Effective component configuration dictionary."""

    class Config(BaseConfig):
        omit_none = True
        code_generation_options = [TO_DICT_ADD_OMIT_NONE_FLAG]  # type: ignore[list-item]
        serialize_by_alias = True


@dataclass
class ComponentListResponseVO(BaseResponse):
    """Response payload for `GET /api/extended/system/components`."""

    components: list[ComponentStatusVO] = field(default_factory=list)


@dataclass
class UpdateComponentConfigDTO(DataClassJSONMixin):
    """Request payload for `PUT /api/extended/system/components/{domain}`."""

    config: dict[str, Any] = field(default_factory=dict)
    """Updated configuration dictionary for the target component domain."""


@dataclass
class ComponentStatusResponseVO(BaseResponse):
    """Response payload for `PUT /api/extended/system/components/{domain}`."""

    component: ComponentStatusVO | None = None


@dataclass
class ServerFeaturesVO(BaseResponse):
    """Response payload for `GET /api/extended/system/features`."""

    running_components: list[str] = field(
        default_factory=list,
        metadata=field_options(alias="runningComponents"),
    )
    """Sorted domains of built-in components currently running on this server."""

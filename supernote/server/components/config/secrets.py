"""Secret redaction and safe placeholder restoration for component config payloads.

Redacts ``api_key`` and ``secret`` string fields to ``"***"`` before returning
component configurations over HTTP, and restores ``"***"`` placeholders from
the persisted configuration when clients echo redacted payloads back on ``PUT``.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from supernote.server.exceptions import InvalidInputError

__all__ = [
    "REDACTED_SECRET",
    "redact_secrets",
    "restore_redacted_secrets",
]

_SECRET_FIELD_NAMES: frozenset[str] = frozenset({"api_key", "secret"})
REDACTED_SECRET = "***"


def redact_secrets(value: Any) -> Any:
    """Return a copy of ``value`` with secret string fields replaced by ``'***'``."""
    if isinstance(value, Mapping):
        return {
            k: (
                REDACTED_SECRET
                if k in _SECRET_FIELD_NAMES and isinstance(v, str) and v
                else redact_secrets(v)
            )
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [redact_secrets(item) for item in value]
    return value


def _list_item_identity(item: Any) -> tuple[str, str | None] | None:
    """Return a stable identity key for list-of-mapping entries (e.g. webhook endpoints)."""
    if not isinstance(item, Mapping):
        return None
    url = item.get("url")
    if not isinstance(url, str) or not url:
        return None
    user = item.get("user")
    return (url, user if isinstance(user, str) else None)


def restore_redacted_secrets(incoming: Any, existing: Any) -> Any:
    """Replace ``'***'`` secret placeholders in ``incoming`` with matching values from ``existing``."""
    if isinstance(incoming, Mapping):
        existing_map = existing if isinstance(existing, Mapping) else {}
        result: dict[str, Any] = {}
        for k, v in incoming.items():
            if k in _SECRET_FIELD_NAMES and v == REDACTED_SECRET:
                existing_val = existing_map.get(k)
                if not isinstance(existing_val, str) or not existing_val:
                    raise InvalidInputError(
                        f"Cannot preserve redacted placeholder for secret field {k!r} with no existing value."
                    )
                result[k] = existing_val
            else:
                result[k] = restore_redacted_secrets(v, existing_map.get(k))
        return result
    if isinstance(incoming, list):
        existing_list = existing if isinstance(existing, list) else []
        by_identity: dict[tuple[str, str | None], list[Mapping[str, Any]]] = {}
        for existing_item in existing_list:
            ident = _list_item_identity(existing_item)
            if ident is not None:
                by_identity.setdefault(ident, []).append(existing_item)
        restored_list: list[Any] = []
        for item in incoming:
            ident = _list_item_identity(item)
            matches = by_identity.get(ident, []) if ident is not None else []
            matched_existing = matches[0] if len(matches) == 1 else None
            restored_list.append(restore_redacted_secrets(item, matched_existing))
        return restored_list
    return incoming

"""Tests for secret redaction and placeholder restoration helpers."""

from __future__ import annotations

import pytest

from supernote.server.components.config.secrets import (
    REDACTED_SECRET,
    redact_secrets,
    restore_redacted_secrets,
)
from supernote.server.exceptions import InvalidInputError


def test_redact_secrets_masks_nested_fields_and_preserves_empty() -> None:
    payload = {
        "api_key": "sk-top",
        "empty_key": "",
        "providers": {
            "openai": {"api_key": "sk-nested", "base_url": "https://api.openai.com/v1"},
            "ollama": {"api_key": None, "base_url": "http://localhost:11434/v1"},
        },
        "endpoints": [
            {"url": "https://example.com/hook", "secret": "whsec-123"},
            {"url": "https://example.com/public", "secret": ""},
        ],
    }

    redacted = redact_secrets(payload)

    assert redacted["api_key"] == REDACTED_SECRET
    assert redacted["empty_key"] == ""
    assert redacted["providers"]["openai"]["api_key"] == REDACTED_SECRET
    assert redacted["providers"]["openai"]["base_url"] == "https://api.openai.com/v1"
    assert redacted["providers"]["ollama"]["api_key"] is None
    assert redacted["endpoints"][0]["secret"] == REDACTED_SECRET
    assert redacted["endpoints"][1]["secret"] == ""
    # Original input is not mutated.
    assert payload["api_key"] == "sk-top"


def test_restore_redacted_secrets_restores_nested_dict_values() -> None:
    existing = {
        "api_key": "sk-top",
        "providers": {
            "openai": {"api_key": "sk-nested", "base_url": "https://api.openai.com/v1"},
        },
    }
    incoming = {
        "api_key": REDACTED_SECRET,
        "providers": {
            "openai": {
                "api_key": REDACTED_SECRET,
                "base_url": "https://proxy.example.com/v1",
            },
        },
    }

    restored = restore_redacted_secrets(incoming, existing)

    assert restored["api_key"] == "sk-top"
    assert restored["providers"]["openai"]["api_key"] == "sk-nested"
    assert restored["providers"]["openai"]["base_url"] == "https://proxy.example.com/v1"


def test_restore_redacted_secrets_matches_list_items_by_identity() -> None:
    existing = {
        "endpoints": [
            {"url": "https://a.example.com/hook", "user": "alice", "secret": "sec-a"},
            {"url": "https://b.example.com/hook", "user": "bob", "secret": "sec-b"},
        ]
    }
    # Reordered list still restores each endpoint's matching secret by (url, user).
    incoming = {
        "endpoints": [
            {
                "url": "https://b.example.com/hook",
                "user": "bob",
                "secret": REDACTED_SECRET,
            },
            {
                "url": "https://a.example.com/hook",
                "user": "alice",
                "secret": REDACTED_SECRET,
            },
        ]
    }

    restored = restore_redacted_secrets(incoming, existing)

    assert restored["endpoints"][0]["secret"] == "sec-b"
    assert restored["endpoints"][1]["secret"] == "sec-a"


def test_restore_redacted_secrets_rejects_placeholder_without_existing_value() -> None:
    with pytest.raises(InvalidInputError, match="no existing value"):
        restore_redacted_secrets({"api_key": REDACTED_SECRET}, {})


def test_restore_redacted_secrets_rejects_ambiguous_list_identity() -> None:
    existing = {
        "endpoints": [
            {"url": "https://dup.example.com/hook", "secret": "sec-1"},
            {"url": "https://dup.example.com/hook", "secret": "sec-2"},
        ]
    }
    incoming = {
        "endpoints": [
            {"url": "https://dup.example.com/hook", "secret": REDACTED_SECRET},
        ]
    }

    with pytest.raises(InvalidInputError, match="no existing value"):
        restore_redacted_secrets(incoming, existing)

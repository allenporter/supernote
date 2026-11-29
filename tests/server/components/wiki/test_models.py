"""Tests for `supernote.server.components.wiki.models`."""

from __future__ import annotations

import json

import pytest

from supernote.models.base import ErrorCode
from supernote.server.components.wiki.models import (
    WikiConflictError,
    WikiNotFoundError,
    WikiPolicyError,
    extract_wikilinks,
    normalize_alias,
    normalize_slug,
)
from supernote.server.exceptions import SupernoteError


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Projects/Q3-Plan", "projects/q3-plan"),
        (" /entities/alice/ ", "entities/alice"),
        ("index", "index"),
    ],
)
def test_normalize_slug_valid(raw: str, expected: str) -> None:
    assert normalize_slug(raw) == expected


@pytest.mark.parametrize(
    "raw",
    ["", "   ", "../secret", "a//b", "projects/bad slug", "x" * 192],
)
def test_normalize_slug_invalid(raw: str) -> None:
    with pytest.raises(ValueError):
        normalize_slug(raw)


def test_normalize_alias() -> None:
    assert normalize_alias("  Alice   Smith ") == "alice smith"
    with pytest.raises(ValueError):
        normalize_alias("   ")


def test_extract_wikilinks_deduplicates_and_ignores_invalid() -> None:
    body = (
        "See [[entities/Alice|Alice]] and [[projects/q3-plan]] "
        "and [[entities/alice]] and [[../bad]]."
    )
    assert extract_wikilinks(body) == [
        ("entities/alice", "Alice"),
        ("projects/q3-plan", None),
    ]


def test_wiki_errors_serialize_as_supernote_errors() -> None:
    """Wiki domain exceptions inherit from `SupernoteError` and serialize HTTP payloads."""
    not_found = WikiNotFoundError("Wiki page not found")
    assert isinstance(not_found, SupernoteError)
    not_found_resp = not_found.to_response()
    assert not_found_resp.status == 404
    assert json.loads(not_found_resp.text or "") == {
        "success": False,
        "errorCode": ErrorCode.NOT_FOUND.value,
        "errorMsg": "Wiki page not found",
    }

    policy = WikiPolicyError("Wiki page 'index' is locked")
    assert isinstance(policy, SupernoteError)
    policy_resp = policy.to_response()
    assert policy_resp.status == 403
    assert json.loads(policy_resp.text or "") == {
        "success": False,
        "errorCode": ErrorCode.ACCESS_DENIED_SYSTEM.value,
        "errorMsg": "Wiki page 'index' is locked",
    }

    conflict = WikiConflictError("projects/q3", expected=1, actual=3)
    assert isinstance(conflict, SupernoteError)
    conflict_resp = conflict.to_response()
    assert conflict_resp.status == 409
    assert json.loads(conflict_resp.text or "") == {
        "success": False,
        "errorCode": ErrorCode.CONFLICT.value,
        "errorMsg": "Version conflict on wiki page 'projects/q3': expected 1, actual 3",
        "expected": 1,
        "actual": 3,
    }

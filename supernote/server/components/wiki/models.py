"""Pure domain DTOs, slug/wikilink helpers, and exceptions for the LLM Wiki."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from aiohttp import web
from mashumaro.mixins.json import DataClassJSONMixin

from supernote.models.base import BaseResponse, ErrorCode
from supernote.models.wiki import (
    WikiLintIssueDTO,
    WikiPageDTO,
    WikiRevisionDTO,
    WikiSearchHitDTO,
    WikiSourceRefDTO,
    WikiStatusDTO,
)
from supernote.server.exceptions import SupernoteError

__all__ = [
    "WikiConflictError",
    "WikiError",
    "WikiLintIssueDTO",
    "WikiNotFoundError",
    "WikiPageDTO",
    "WikiPolicyError",
    "WikiRevisionDTO",
    "WikiSearchHitDTO",
    "WikiSourceRefDTO",
    "WikiStatusDTO",
    "WikiUpsertInput",
]

VALID_AUTHOR_KINDS: frozenset[str] = frozenset({"compiler", "agent", "user"})
VALID_PAGE_KINDS: frozenset[str] = frozenset(
    {"index", "log", "source_digest", "project", "entity", "topic"}
)
VALID_EDIT_POLICIES: frozenset[str] = frozenset({"auto", "protected_prose", "locked"})

_SLUG_SEGMENT_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
_WIKILINK_RE = re.compile(r"\[\[([^\]|]+?)(?:\|([^\]]+?))?\]\]")
_WHITESPACE_RE = re.compile(r"\s+")


class WikiError(SupernoteError):
    """Base exception for wiki domain errors."""


class WikiNotFoundError(WikiError):
    """Raised when a requested wiki page or lint issue does not exist."""

    def __init__(
        self, message: str, error_code: str | ErrorCode = ErrorCode.NOT_FOUND
    ) -> None:
        super().__init__(message, error_code=error_code, status_code=404)


class WikiConflictError(WikiError):
    """Raised when optimistic-concurrency `expected_version` does not match."""

    def __init__(self, slug: str, expected: int, actual: int) -> None:
        self.slug = slug
        self.expected = expected
        self.actual = actual
        super().__init__(
            f"Version conflict on wiki page {slug!r}: expected {expected}, actual {actual}",
            error_code=ErrorCode.CONFLICT,
            status_code=409,
        )

    def to_response(self) -> web.Response:
        """Include expected and actual version numbers in the 409 JSON payload."""
        return web.json_response(
            {
                **BaseResponse(
                    success=False,
                    error_code=self.error_code,
                    error_msg=self.message,
                ).to_dict(),
                "expected": self.expected,
                "actual": self.actual,
            },
            status=self.status_code,
        )


class WikiPolicyError(WikiError):
    """Raised when a compiler write violates a page's `edit_policy`."""

    def __init__(
        self,
        message: str,
        error_code: str | ErrorCode = ErrorCode.ACCESS_DENIED_SYSTEM,
    ) -> None:
        super().__init__(message, error_code=error_code, status_code=403)


def normalize_slug(raw_slug: str) -> str:
    """Normalize and validate a canonical wiki slug (e.g. ``projects/q3-plan``).

    Rejects empty slugs, path traversal segments (`..`), leading/trailing slashes,
    and characters outside `[a-z0-9._-/]`.
    """
    cleaned = raw_slug.strip().strip("/").lower()
    if not cleaned or len(cleaned) > 191:
        raise ValueError(f"Invalid wiki slug: {raw_slug!r}")
    segments = cleaned.split("/")
    for seg in segments:
        if seg in ("", ".", "..") or not _SLUG_SEGMENT_RE.fullmatch(seg):
            raise ValueError(f"Invalid wiki slug segment {seg!r} in {raw_slug!r}")
    return "/".join(segments)


def normalize_alias(alias_text: str) -> str:
    """Case-fold and collapse whitespace for canonical alias matching."""
    normalized = _WHITESPACE_RE.sub(" ", alias_text.strip()).lower()
    if not normalized:
        raise ValueError("Alias text must be non-empty")
    return normalized


def extract_wikilinks(body_md: str) -> list[tuple[str, str | None]]:
    """Extract deduplicated `(normalized_target_slug, link_label)` pairs from Markdown."""
    seen: dict[str, str | None] = {}
    for match in _WIKILINK_RE.finditer(body_md):
        raw_target = match.group(1)
        raw_label = match.group(2)
        try:
            slug = normalize_slug(raw_target)
        except ValueError:
            continue
        if slug not in seen:
            seen[slug] = raw_label.strip() if raw_label else None
    return list(seen.items())


@dataclass
class WikiUpsertInput(DataClassJSONMixin):
    """Input payload for creating or updating a wiki page."""

    slug: str
    title: str
    body_md: str
    page_kind: str = "topic"
    summary: str = ""
    claims: list[dict[str, Any]] = field(default_factory=list)
    aliases: list[str] = field(default_factory=list)
    source_refs: list[WikiSourceRefDTO] = field(default_factory=list)
    author_kind: str = "user"
    author_ref: str | None = None
    change_summary: str = ""
    expected_version: int | None = None
    edit_policy: str | None = None
    source_event_seq: int | None = None

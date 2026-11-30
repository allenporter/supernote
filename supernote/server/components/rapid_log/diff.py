"""Pure structural diff engine for Bullet Journal Rapid Logging snapshots.

Compares two parsed `RapidLogItem` trees (or raw OCR page transcripts) and emits
typed `RapidLogDiff` records (`ADDED`, `REMOVED`, `STATE_CHANGED`, `UPDATED`).
Matching normalizes casing/punctuation and uses fuzzy pairing so re-transcribing
an edited page preserves item identity across minor OCR drift while never
silently dropping substantive text or nested task changes.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from difflib import SequenceMatcher

from supernote.models.rapid_log import RapidLogChangeType, RapidLogKind

from .parser import RapidLogItem, parse_rapid_log

__all__ = [
    "RapidLogChangeType",
    "RapidLogDiff",
    "diff_rapid_log",
    "diff_rapid_log_text",
]

_SIMILARITY_THRESHOLD = 0.82
_NON_ALNUM_RE = re.compile(r"[^\w\s]", re.UNICODE)
_WHITESPACE_RE = re.compile(r"\s+")


@dataclass(frozen=True, slots=True)
class RapidLogDiff:
    """Single item-level change detected between two Rapid Logging snapshots."""

    change_type: RapidLogChangeType
    """Classification of the change (`ADDED`, `REMOVED`, `STATE_CHANGED`, `UPDATED`)."""

    before: RapidLogItem | None = None
    """Prior item state before the change (`None` for `ADDED`)."""

    after: RapidLogItem | None = None
    """New item state after the change (`None` for `REMOVED`)."""

    parent_text: str | None = None
    """Immediate parent item text when this diff applies to a nested child entry."""


def _normalize_text(text: str | None) -> str:
    """Normalize text for case- and punctuation-insensitive comparison."""
    if not text:
        return ""
    cleaned = _NON_ALNUM_RE.sub(" ", text.casefold())
    return _WHITESPACE_RE.sub(" ", cleaned).strip()


def _match_key(text: str) -> str:
    """Return a non-empty comparison key, falling back to stripped text for symbol-only lines."""
    return _normalize_text(text) or text.strip().casefold()


def _resolve_effective_after(before: RapidLogItem, after: RapidLogItem) -> RapidLogItem:
    """Preserve prior kind when a bare strikethrough loses its original bullet."""
    if (
        not after.has_explicit_bullet
        and after.is_cancelled
        and before.kind != after.kind
    ):
        return replace(
            after,
            kind=before.kind,
            task_state=after.task_state if before.kind == RapidLogKind.TASK else None,
        )
    return after


def _build_pair_diff(
    before: RapidLogItem,
    after: RapidLogItem,
    *,
    parent_text: str | None,
) -> RapidLogDiff | None:
    """Return a `RapidLogDiff` for a matched `(before, after)` pair, or `None` if unchanged."""
    effective_after = _resolve_effective_after(before, after)
    state_changed = (
        before.task_state != effective_after.task_state
        or before.is_cancelled != effective_after.is_cancelled
    )
    star_changed = before.is_starred != effective_after.is_starred
    kind_changed = before.kind != effective_after.kind
    text_changed = _match_key(before.text) != _match_key(effective_after.text)

    if not (state_changed or star_changed or kind_changed or text_changed):
        return None

    change_type = (
        RapidLogChangeType.STATE_CHANGED
        if state_changed
        else RapidLogChangeType.UPDATED
    )
    return RapidLogDiff(
        change_type=change_type,
        before=before,
        after=effective_after,
        parent_text=parent_text,
    )


def _match_items(
    before: Sequence[RapidLogItem],
    after: Sequence[RapidLogItem],
) -> list[tuple[int, int]]:
    """Pair items between `before` and `after` using exact normalized then fuzzy matching."""
    before_keys = [_match_key(item.text) for item in before]
    after_keys = [_match_key(item.text) for item in after]

    used_before: set[int] = set()
    used_after: set[int] = set()
    pairs: list[tuple[int, int]] = []

    exact_predicates: tuple[Callable[[RapidLogItem, RapidLogItem], bool], ...] = (
        # Identical state/kind/star first so reordered duplicates never emit spurious diffs.
        lambda b, a: (
            b.kind == a.kind
            and b.task_state == a.task_state
            and b.is_cancelled == a.is_cancelled
            and b.is_starred == a.is_starred
        ),
        lambda b, a: b.kind == a.kind,
        lambda _b, _a: True,
    )
    for predicate in exact_predicates:
        for a_idx, a_key in enumerate(after_keys):
            if a_idx in used_after or not a_key:
                continue
            for b_idx, b_key in enumerate(before_keys):
                if b_idx in used_before or b_key != a_key:
                    continue
                if predicate(before[b_idx], after[a_idx]):
                    used_before.add(b_idx)
                    used_after.add(a_idx)
                    pairs.append((b_idx, a_idx))
                    break

    # Greedy best-ratio fuzzy pairing for remaining unmatched entries.
    candidates: list[tuple[float, int, int, int, int]] = []
    for a_idx, a_key in enumerate(after_keys):
        if a_idx in used_after or not a_key:
            continue
        for b_idx, b_key in enumerate(before_keys):
            if b_idx in used_before or not b_key:
                continue
            ratio = SequenceMatcher(None, b_key, a_key).ratio()
            if ratio >= _SIMILARITY_THRESHOLD:
                same_kind = 1 if before[b_idx].kind == after[a_idx].kind else 0
                candidates.append(
                    (ratio, same_kind, -abs(a_idx - b_idx), -b_idx, -a_idx)
                )

    candidates.sort(reverse=True)
    for _, _, _, neg_b, neg_a in candidates:
        b_idx, a_idx = -neg_b, -neg_a
        if b_idx in used_before or a_idx in used_after:
            continue
        used_before.add(b_idx)
        used_after.add(a_idx)
        pairs.append((b_idx, a_idx))

    return pairs


def _diff_level(
    before: Sequence[RapidLogItem],
    after: Sequence[RapidLogItem],
    *,
    parent_text: str | None,
) -> list[RapidLogDiff]:
    """Recursively compute diffs at one nesting level of a Rapid Log tree."""
    pairs = _match_items(before, after)
    matched_before_by_after = {a_idx: b_idx for b_idx, a_idx in pairs}
    matched_before = {b_idx for b_idx, _ in pairs}

    diffs: list[RapidLogDiff] = []

    for a_idx, after_item in enumerate(after):
        b_idx = matched_before_by_after.get(a_idx)
        if b_idx is None:
            diffs.append(
                RapidLogDiff(
                    change_type=RapidLogChangeType.ADDED,
                    after=after_item,
                    parent_text=parent_text,
                )
            )
            if after_item.children:
                diffs.extend(
                    _diff_level(
                        (),
                        after_item.children,
                        parent_text=after_item.text,
                    )
                )
            continue

        before_item = before[b_idx]
        pair_diff = _build_pair_diff(before_item, after_item, parent_text=parent_text)
        if pair_diff is not None:
            diffs.append(pair_diff)

        if before_item.children or after_item.children:
            diffs.extend(
                _diff_level(
                    before_item.children,
                    after_item.children,
                    parent_text=after_item.text,
                )
            )

    for b_idx, before_item in enumerate(before):
        if b_idx in matched_before:
            continue
        diffs.append(
            RapidLogDiff(
                change_type=RapidLogChangeType.REMOVED,
                before=before_item,
                parent_text=parent_text,
            )
        )
        if before_item.children:
            diffs.extend(
                _diff_level(
                    before_item.children,
                    (),
                    parent_text=before_item.text,
                )
            )

    return diffs


def diff_rapid_log(
    before: Sequence[RapidLogItem],
    after: Sequence[RapidLogItem],
) -> list[RapidLogDiff]:
    """Compute structured item-level diffs from `before` to `after`.

    Output order is deterministic: matched changes, nested child diffs, and
    additions appear in `after` document order, followed by removals in `before`
    document order.
    """
    return _diff_level(before, after, parent_text=None)


def diff_rapid_log_text(
    previous_text: str | None,
    current_text: str | None,
) -> list[RapidLogDiff]:
    """Parse two OCR page transcripts and return their structured Rapid Log diffs."""
    return diff_rapid_log(
        parse_rapid_log(previous_text),
        parse_rapid_log(current_text),
    )

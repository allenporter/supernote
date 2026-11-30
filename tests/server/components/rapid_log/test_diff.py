"""Unit tests for the Bullet Journal Rapid Logging structural diff engine."""

from __future__ import annotations

import pytest

from supernote.server.components.rapid_log import (
    RapidLogChangeType,
    RapidLogDiff,
    RapidLogItem,
    RapidLogKind,
    RapidLogTaskState,
    diff_rapid_log_text,
)


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (None, None),
        ("", ""),
        ("• Buy milk\no 10:00 AM Standup\n", "• Buy milk\no 10:00 AM Standup\n"),
    ],
)
def test_diff_unchanged_or_empty_returns_no_diffs(
    before: str | None, after: str | None
) -> None:
    assert diff_rapid_log_text(before, after) == []


def test_diff_initial_page_emits_additions() -> None:
    page = """# 2026-11-29
• Buy milk
o 10:00 AM Standup
- Server latency improved
"""
    assert diff_rapid_log_text(None, page) == [
        RapidLogDiff(
            change_type=RapidLogChangeType.ADDED,
            after=RapidLogItem(
                kind=RapidLogKind.TASK,
                text="Buy milk",
                task_state=RapidLogTaskState.INCOMPLETE,
                line_number=2,
            ),
        ),
        RapidLogDiff(
            change_type=RapidLogChangeType.ADDED,
            after=RapidLogItem(
                kind=RapidLogKind.EVENT,
                text="10:00 AM Standup",
                line_number=3,
            ),
        ),
        RapidLogDiff(
            change_type=RapidLogChangeType.ADDED,
            after=RapidLogItem(
                kind=RapidLogKind.NOTE,
                text="Server latency improved",
                line_number=4,
            ),
        ),
    ]


def test_diff_cleared_page_emits_removals() -> None:
    page = "• Buy milk\n- Note\n"
    assert diff_rapid_log_text(page, "") == [
        RapidLogDiff(
            change_type=RapidLogChangeType.REMOVED,
            before=RapidLogItem(
                kind=RapidLogKind.TASK,
                text="Buy milk",
                task_state=RapidLogTaskState.INCOMPLETE,
                line_number=1,
            ),
        ),
        RapidLogDiff(
            change_type=RapidLogChangeType.REMOVED,
            before=RapidLogItem(
                kind=RapidLogKind.NOTE,
                text="Note",
                line_number=2,
            ),
        ),
    ]


def test_diff_task_state_transitions_and_add_remove() -> None:
    before = """• Send Q4 budget to Alice
• Book dentist appointment
• Schedule haircut
• Old forgotten item
"""
    after = """X Send Q4 budget to Alice
> Book dentist appointment
< Schedule haircut
* • Review API security proposal
"""
    diffs = diff_rapid_log_text(before, after)
    assert [
        (
            d.change_type,
            d.before and d.before.task_state,
            d.after and d.after.task_state,
        )
        for d in diffs
    ] == [
        (
            RapidLogChangeType.STATE_CHANGED,
            RapidLogTaskState.INCOMPLETE,
            RapidLogTaskState.COMPLETED,
        ),
        (
            RapidLogChangeType.STATE_CHANGED,
            RapidLogTaskState.INCOMPLETE,
            RapidLogTaskState.MIGRATED_FORWARD,
        ),
        (
            RapidLogChangeType.STATE_CHANGED,
            RapidLogTaskState.INCOMPLETE,
            RapidLogTaskState.MIGRATED_SCHEDULED,
        ),
        (RapidLogChangeType.ADDED, None, RapidLogTaskState.INCOMPLETE),
        (RapidLogChangeType.REMOVED, RapidLogTaskState.INCOMPLETE, None),
    ]
    assert diffs[3].after is not None
    assert diffs[3].after.is_starred is True
    assert diffs[4].before is not None
    assert diffs[4].before.text == "Old forgotten item"


def test_diff_cancellations_preserve_kind_across_bare_strikethrough() -> None:
    before = """• Call Bob
o 4:00 PM Architecture sync
- Keep legacy endpoint
"""
    after = """~~Call Bob~~
~~4:00 PM Architecture sync~~
- ~~Keep legacy endpoint~~
"""
    diffs = diff_rapid_log_text(before, after)
    assert len(diffs) == 3

    assert diffs[0].change_type == RapidLogChangeType.STATE_CHANGED
    assert diffs[0].after == RapidLogItem(
        kind=RapidLogKind.TASK,
        text="Call Bob",
        task_state=RapidLogTaskState.CANCELLED,
        is_cancelled=True,
        has_explicit_bullet=False,
        line_number=1,
    )

    assert diffs[1].change_type == RapidLogChangeType.STATE_CHANGED
    assert diffs[1].after == RapidLogItem(
        kind=RapidLogKind.EVENT,
        text="4:00 PM Architecture sync",
        task_state=None,
        is_cancelled=True,
        has_explicit_bullet=False,
        line_number=2,
    )

    assert diffs[2].change_type == RapidLogChangeType.STATE_CHANGED
    assert diffs[2].after == RapidLogItem(
        kind=RapidLogKind.NOTE,
        text="Keep legacy endpoint",
        is_cancelled=True,
        line_number=3,
    )


def test_diff_nested_task_transitions_emit_child_diffs() -> None:
    before = """- Backlog
  • Fix auth bug
  • Migrate database
  • Cancel legacy sync
"""
    after = """- Backlog
  X Fix auth bug
  > Migrate database
  ~~Cancel legacy sync~~
"""
    diffs = diff_rapid_log_text(before, after)
    assert [
        (
            d.parent_text,
            d.change_type,
            d.after.text if d.after else None,
            d.after.task_state if d.after else None,
        )
        for d in diffs
    ] == [
        (
            "Backlog",
            RapidLogChangeType.STATE_CHANGED,
            "Fix auth bug",
            RapidLogTaskState.COMPLETED,
        ),
        (
            "Backlog",
            RapidLogChangeType.STATE_CHANGED,
            "Migrate database",
            RapidLogTaskState.MIGRATED_FORWARD,
        ),
        (
            "Backlog",
            RapidLogChangeType.STATE_CHANGED,
            "Cancel legacy sync",
            RapidLogTaskState.CANCELLED,
        ),
    ]


def test_diff_star_toggle_and_nested_note_addition() -> None:
    before = """• Send Q3 architecture proposal
  - Include SQLite benchmarks
"""
    after = """* • Send Q3 architecture proposal
  - Include SQLite benchmarks
  - CC Alice
"""
    diffs = diff_rapid_log_text(before, after)
    assert len(diffs) == 2
    assert diffs[0].change_type == RapidLogChangeType.UPDATED
    assert diffs[0].parent_text is None
    assert diffs[0].before is not None and diffs[0].before.is_starred is False
    assert diffs[0].after is not None and diffs[0].after.is_starred is True

    assert diffs[1] == RapidLogDiff(
        change_type=RapidLogChangeType.ADDED,
        after=RapidLogItem(
            kind=RapidLogKind.NOTE,
            text="CC Alice",
            line_number=3,
        ),
        parent_text="Send Q3 architecture proposal",
    )


def test_diff_ignores_punctuation_jitter_but_keeps_substantive_edits() -> None:
    before = """• Review API security proposal
o 2:00 PM Dentist appointment
• Send Q4 budget report to Alice
"""
    after = """• Review API security proposal.
o 3:00 PM Dentist appointment
X Send Q4 budget reporl to Alice
"""
    diffs = diff_rapid_log_text(before, after)
    assert len(diffs) == 2

    # Numeric edit is never swallowed as OCR jitter.
    assert diffs[0].change_type == RapidLogChangeType.UPDATED
    assert (
        diffs[0].before is not None
        and diffs[0].before.text == "2:00 PM Dentist appointment"
    )
    assert (
        diffs[0].after is not None
        and diffs[0].after.text == "3:00 PM Dentist appointment"
    )

    # State change still pairs through single-char OCR jitter.
    assert diffs[1].change_type == RapidLogChangeType.STATE_CHANGED
    assert (
        diffs[1].before is not None
        and diffs[1].before.task_state == RapidLogTaskState.INCOMPLETE
    )
    assert (
        diffs[1].after is not None
        and diffs[1].after.task_state == RapidLogTaskState.COMPLETED
    )


def test_diff_kind_change_emits_updated() -> None:
    diffs = diff_rapid_log_text("- Call Bob\n", "• Call Bob\n")
    assert len(diffs) == 1
    assert diffs[0].change_type == RapidLogChangeType.STATE_CHANGED
    assert diffs[0].before is not None and diffs[0].before.kind == RapidLogKind.NOTE
    assert diffs[0].after is not None and diffs[0].after.kind == RapidLogKind.TASK


def test_diff_symbol_only_item_does_not_churn() -> None:
    assert diff_rapid_log_text("• ???\n", "• ???\n") == []


def test_diff_newly_added_and_removed_parents_emit_nested_children() -> None:
    text = (
        "o Wed 14:00 Roadmap review\n"
        "  - Keep RAM under 160MB\n"
        "  • Follow up on latency numbers\n"
    )
    added = diff_rapid_log_text(None, text)
    assert [
        (
            d.change_type,
            d.after.kind if d.after else None,
            d.after.text if d.after else None,
            d.parent_text,
        )
        for d in added
    ] == [
        (
            RapidLogChangeType.ADDED,
            RapidLogKind.EVENT,
            "Wed 14:00 Roadmap review",
            None,
        ),
        (
            RapidLogChangeType.ADDED,
            RapidLogKind.NOTE,
            "Keep RAM under 160MB",
            "Wed 14:00 Roadmap review",
        ),
        (
            RapidLogChangeType.ADDED,
            RapidLogKind.TASK,
            "Follow up on latency numbers",
            "Wed 14:00 Roadmap review",
        ),
    ]

    removed = diff_rapid_log_text(text, "")
    assert [
        (
            d.change_type,
            d.before.kind if d.before else None,
            d.before.text if d.before else None,
            d.parent_text,
        )
        for d in removed
    ] == [
        (
            RapidLogChangeType.REMOVED,
            RapidLogKind.EVENT,
            "Wed 14:00 Roadmap review",
            None,
        ),
        (
            RapidLogChangeType.REMOVED,
            RapidLogKind.NOTE,
            "Keep RAM under 160MB",
            "Wed 14:00 Roadmap review",
        ),
        (
            RapidLogChangeType.REMOVED,
            RapidLogKind.TASK,
            "Follow up on latency numbers",
            "Wed 14:00 Roadmap review",
        ),
    ]


def test_diff_duplicate_lines_state_change() -> None:
    diffs = diff_rapid_log_text(
        "• Follow up\n• Follow up\n", "X Follow up\n• Follow up\n"
    )
    assert len(diffs) == 1
    assert diffs[0].change_type == RapidLogChangeType.STATE_CHANGED
    assert (
        diffs[0].before is not None
        and diffs[0].before.task_state == RapidLogTaskState.INCOMPLETE
    )
    assert (
        diffs[0].after is not None
        and diffs[0].after.task_state == RapidLogTaskState.COMPLETED
    )


def test_diff_reordered_duplicates_produce_no_diffs() -> None:
    assert (
        diff_rapid_log_text("• Follow up\nX Follow up\n", "X Follow up\n• Follow up\n")
        == []
    )

"""Unit tests for `RapidLogService` persistence and event-bus indexing."""

from __future__ import annotations

import pytest

from supernote.server.components.rapid_log import (
    RapidLogChangeType,
    RapidLogKind,
    RapidLogService,
)
from supernote.server.db.session import DatabaseSessionManager
from supernote.server.events import (
    LocalEventBus,
    NotePagesDeltaEvent,
    NotePageTranscribedEvent,
    VfsItemPurgedEvent,
)
from supernote.server.exceptions import InvalidInputError


async def test_record_page_diff_persists_structured_rows(
    session_manager: DatabaseSessionManager,
) -> None:
    service = RapidLogService(session_manager=session_manager)
    rows = await service.record_page_diff(
        user_id=101,
        file_id=5001,
        page_id="P20261129",
        page_index=2,
        previous_text="- Backlog\n  • Fix auth bug\n• Call Bob\n",
        current_text="- Backlog\n  X Fix auth bug\n• Call Rob\n",
        timestamp_ms=1_700_000_000_000,
    )
    assert len(rows) == 2

    fetched = await service.list_diffs(user_id=101, descending=False)
    assert [
        (
            r.change_type,
            r.kind,
            r.text,
            r.previous_text,
            r.parent_text,
            r.before_state,
            r.after_state,
        )
        for r in fetched
    ] == [
        (
            "STATE_CHANGED",
            "TASK",
            "Fix auth bug",
            None,
            "Backlog",
            "INCOMPLETE",
            "COMPLETED",
        ),
        ("UPDATED", "TASK", "Call Rob", "Call Bob", None, "INCOMPLETE", "INCOMPLETE"),
    ]


async def test_record_page_diff_noop_when_unchanged(
    session_manager: DatabaseSessionManager,
) -> None:
    service = RapidLogService(session_manager=session_manager)
    rows = await service.record_page_diff(
        user_id=101,
        file_id=5001,
        page_id="P1",
        page_index=0,
        previous_text="• Buy milk\n",
        current_text="• Buy milk.\n",
    )
    assert rows == []
    assert await service.list_diffs(user_id=101) == []


async def test_event_bus_records_transcribed_and_deleted_pages(
    session_manager: DatabaseSessionManager,
) -> None:
    bus = LocalEventBus()
    service = RapidLogService(session_manager=session_manager, event_bus=bus)

    await bus.publish(
        NotePageTranscribedEvent(
            user_id=101,
            file_id=5001,
            file_path="/Note/Daily.note",
            page_id="P1",
            page_index=0,
            previous_text="• Buy milk\n",
            text_content="X Buy milk\n* • Send report\n",
        )
    )
    await bus.publish(
        NotePagesDeltaEvent(
            user_id=101,
            file_id=5001,
            file_path="/Note/Daily.note",
            deleted_pages=["P2"],
            deleted_page_texts={"P2": "o 2:00 PM Standup\n"},
        )
    )

    diffs = await service.list_diffs(user_id=101, descending=False)
    assert [(d.page_id, d.change_type, d.kind, d.text) for d in diffs] == [
        ("P1", "STATE_CHANGED", "TASK", "Buy milk"),
        ("P1", "ADDED", "TASK", "Send report"),
        ("P2", "REMOVED", "EVENT", "2:00 PM Standup"),
    ]


async def test_vfs_purged_event_cleans_up_file_diffs(
    session_manager: DatabaseSessionManager,
) -> None:
    bus = LocalEventBus()
    service = RapidLogService(session_manager=session_manager, event_bus=bus)

    await service.record_page_diff(
        user_id=101,
        file_id=5001,
        page_id="P1",
        page_index=0,
        previous_text=None,
        current_text="• Temp task\n",
    )
    await service.record_page_diff(
        user_id=101,
        file_id=5002,
        page_id="P1",
        page_index=0,
        previous_text=None,
        current_text="• Keep task\n",
    )

    await bus.publish(
        VfsItemPurgedEvent(item_id=5001, user_id=101, name="Temp.note", is_folder=False)
    )

    remaining = await service.list_diffs(user_id=101)
    assert [(d.file_id, d.text) for d in remaining] == [(5002, "Keep task")]


async def test_list_diffs_filters_and_enforces_user_isolation(
    session_manager: DatabaseSessionManager,
) -> None:
    service = RapidLogService(session_manager=session_manager)

    await service.record_page_diff(
        user_id=101,
        file_id=5001,
        page_id="P1",
        page_index=0,
        previous_text=None,
        current_text="• Day 1 task\no Day 1 event\n",
        timestamp_ms=1_000,
    )
    await service.record_page_diff(
        user_id=101,
        file_id=5002,
        page_id="P1",
        page_index=0,
        previous_text="• Day 2 task\n",
        current_text="X Day 2 task\n",
        timestamp_ms=2_000,
    )
    await service.record_page_diff(
        user_id=202,
        file_id=5001,
        page_id="P1",
        page_index=0,
        previous_text=None,
        current_text="• Other user secret\n",
        timestamp_ms=1_500,
    )

    # User 101 never sees user 202's diffs.
    all_101 = await service.list_diffs(user_id=101)
    assert all(d.user_id == 101 for d in all_101)
    assert len(all_101) == 3

    # Time range [1500, 2500) + kind/change_type filter.
    filtered = await service.list_diffs(
        user_id=101,
        start_ms=1_500,
        end_ms=2_500,
        kind=RapidLogKind.TASK,
        change_types=[RapidLogChangeType.STATE_CHANGED],
    )
    assert [(d.file_id, d.text) for d in filtered] == [(5002, "Day 2 task")]

    # File filter.
    by_file = await service.list_diffs(
        user_id=101, file_id=5001, kind=RapidLogKind.EVENT
    )
    assert [d.text for d in by_file] == ["Day 1 event"]


async def test_list_diffs_rejects_invalid_limit(
    session_manager: DatabaseSessionManager,
) -> None:
    service = RapidLogService(session_manager=session_manager)
    with pytest.raises(InvalidInputError):
        await service.list_diffs(user_id=101, limit=0)
    with pytest.raises(InvalidInputError):
        await service.list_diffs(user_id=101, limit=501)

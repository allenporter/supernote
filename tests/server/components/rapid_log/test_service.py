"""Unit tests for `RapidLogService` persistence and event-bus indexing."""

from __future__ import annotations

import pytest

from supernote.server.components.rapid_log import (
    RapidLogChangeType,
    RapidLogDiffsRecordedEvent,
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
            r.page_index,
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
            2,
            "STATE_CHANGED",
            "TASK",
            "Fix auth bug",
            None,
            "Backlog",
            "INCOMPLETE",
            "COMPLETED",
        ),
        (
            2,
            "UPDATED",
            "TASK",
            "Call Rob",
            "Call Bob",
            None,
            "INCOMPLETE",
            "INCOMPLETE",
        ),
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


async def test_event_bus_records_transcribed_page(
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
            page_index=3,
            previous_text="• Buy milk\n",
            text_content="X Buy milk\n* • Send report\n",
        )
    )

    diffs = await service.list_diffs(user_id=101, descending=False)
    assert [
        (d.page_id, d.page_index, d.change_type, d.kind, d.text) for d in diffs
    ] == [
        ("P1", 3, "STATE_CHANGED", "TASK", "Buy milk"),
        ("P1", 3, "ADDED", "TASK", "Send report"),
    ]


async def test_event_bus_records_deleted_pages_with_null_page_index(
    session_manager: DatabaseSessionManager,
) -> None:
    bus = LocalEventBus()
    service = RapidLogService(session_manager=session_manager, event_bus=bus)

    # Empty deleted_page_texts is a no-op.
    await bus.publish(
        NotePagesDeltaEvent(
            user_id=101,
            file_id=5001,
            file_path="/Note/Daily.note",
            deleted_pages=[],
            deleted_page_texts={},
        )
    )
    assert await service.list_diffs(user_id=101) == []

    # Deleted pages record REMOVED diffs with page_index=None in one batch.
    await bus.publish(
        NotePagesDeltaEvent(
            user_id=101,
            file_id=5001,
            file_path="/Note/Daily.note",
            deleted_pages=["P2", "P3"],
            deleted_page_texts={
                "P2": "o 2:00 PM Standup\n",
                "P3": "Plain heading only\n",
            },
        )
    )

    diffs = await service.list_diffs(user_id=101, descending=False)
    assert [
        (d.page_id, d.page_index, d.change_type, d.kind, d.text) for d in diffs
    ] == [
        ("P2", None, "REMOVED", "EVENT", "2:00 PM Standup"),
    ]


async def test_vfs_purged_event_cleans_up_file_diffs_and_ignores_folders(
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
        VfsItemPurgedEvent(item_id=5001, user_id=101, name="Folder", is_folder=True)
    )
    assert len(await service.list_diffs(user_id=101)) == 2

    await bus.publish(
        VfsItemPurgedEvent(item_id=5001, user_id=101, name="Temp.note", is_folder=False)
    )
    remaining = await service.list_diffs(user_id=101)
    assert [(d.file_id, d.text) for d in remaining] == [(5002, "Keep task")]


async def test_list_diffs_enforces_user_isolation(
    session_manager: DatabaseSessionManager,
) -> None:
    service = RapidLogService(session_manager=session_manager)

    await service.record_page_diff(
        user_id=101,
        file_id=5001,
        page_id="P1",
        page_index=0,
        previous_text=None,
        current_text="• User 101 task\n",
        timestamp_ms=1_000,
    )
    await service.record_page_diff(
        user_id=202,
        file_id=5001,
        page_id="P1",
        page_index=0,
        previous_text=None,
        current_text="• User 202 secret\n",
        timestamp_ms=1_500,
    )

    diffs = await service.list_diffs(user_id=101)
    assert [(d.user_id, d.text) for d in diffs] == [(101, "User 101 task")]


async def test_list_diffs_filters_by_time_file_kind_and_change_type(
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

    filtered = await service.list_diffs(
        user_id=101,
        start_ms=1_500,
        end_ms=2_500,
        kind=RapidLogKind.TASK,
        change_types=[RapidLogChangeType.STATE_CHANGED],
    )
    assert [(d.file_id, d.text) for d in filtered] == [(5002, "Day 2 task")]

    by_file = await service.list_diffs(
        user_id=101, file_id=5001, kind=RapidLogKind.EVENT
    )
    assert [d.text for d in by_file] == ["Day 1 event"]


@pytest.mark.parametrize(
    ("limit", "start_ms", "end_ms"),
    [
        (0, None, None),
        (501, None, None),
        (200, 2_000, 2_000),
        (200, 3_000, 2_000),
    ],
)
async def test_list_diffs_rejects_invalid_inputs(
    session_manager: DatabaseSessionManager,
    limit: int,
    start_ms: int | None,
    end_ms: int | None,
) -> None:
    service = RapidLogService(session_manager=session_manager)
    with pytest.raises(InvalidInputError):
        await service.list_diffs(
            user_id=101, limit=limit, start_ms=start_ms, end_ms=end_ms
        )


async def test_backfill_page_persists_silently_and_skips_already_indexed_pages(
    session_manager: DatabaseSessionManager,
) -> None:
    bus = LocalEventBus()
    emitted: list[RapidLogDiffsRecordedEvent] = []

    async def _on_recorded(event: RapidLogDiffsRecordedEvent) -> None:
        emitted.append(event)

    bus.subscribe(RapidLogDiffsRecordedEvent, _on_recorded, inline=True)
    service = RapidLogService(session_manager=session_manager, event_bus=bus)

    # Blank / prose-only pages return empty without error.
    assert (
        await service.backfill_page(
            user_id=101, file_id=5001, page_id="P0", page_index=0, text_content="   "
        )
        == []
    )

    # First backfill records ADDED rows silently (no event emitted).
    rows = await service.backfill_page(
        user_id=101,
        file_id=5001,
        page_id="P1",
        page_index=1,
        text_content="• Prepare slides\n- Context note\n",
        timestamp_ms=1_700_000_000_000,
    )
    assert len(rows) == 2
    assert emitted == []

    # Second backfill on the same (user_id, file_id, page_id) is a no-op.
    second = await service.backfill_page(
        user_id=101,
        file_id=5001,
        page_id="P1",
        page_index=1,
        text_content="• Prepare slides\n• Brand new task\n",
    )
    assert second == []
    assert len(await service.list_diffs(user_id=101)) == 2
    assert emitted == []

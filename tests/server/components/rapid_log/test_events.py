"""Unit and EventLogService integration tests for `rapid_log.events`."""

from __future__ import annotations

from supernote.models.rapid_log import (
    RapidLogChangeType,
    RapidLogKind,
    RapidLogTaskState,
)
from supernote.server.components.events.service import EventLogService
from supernote.server.components.rapid_log import (
    RAPID_LOG_DIFFS_RECORDED_EVENT_TYPE,
    RapidLogDiffsRecordedEvent,
    RapidLogService,
)
from supernote.server.db.session import DatabaseSessionManager
from supernote.server.events import (
    LocalEventBus,
    NotePagesDeltaEvent,
    NotePageTranscribedEvent,
)
from supernote.server.services.coordination import CoordinationService


async def test_rapid_log_diffs_recorded_event_lands_on_event_log_feed(
    session_manager: DatabaseSessionManager,
    coordination_service: CoordinationService,
) -> None:
    """Verify NotePageTranscribedEvent flows through RapidLogService onto f_user_event."""
    bus = LocalEventBus()
    event_log = EventLogService(
        session_manager=session_manager,
        coordination_service=coordination_service,
        event_bus=bus,
    )
    RapidLogService(session_manager=session_manager, event_bus=bus)

    await bus.publish(
        NotePageTranscribedEvent(
            user_id=101,
            file_id=5001,
            file_path="/Note/Daily.note",
            page_id="P1",
            page_index=2,
            previous_text="- Backlog\n  • Fix auth bug\n",
            text_content="- Backlog\n  X Fix auth bug\n* • Send proposal\n",
        )
    )

    all_events = await event_log.list_events(user_id=101)
    assert [e.event_type for e in all_events.events] == [
        "note.page_transcribed",
        RAPID_LOG_DIFFS_RECORDED_EVENT_TYPE,
    ]
    assert all_events.events[0].seq < all_events.events[1].seq

    page = await event_log.list_events(user_id=101, event_types=["rapid_log.*"])
    assert len(page.events) == 1
    ev = page.events[0]
    assert ev.event_type == RAPID_LOG_DIFFS_RECORDED_EVENT_TYPE
    assert ev.entity_type == "note_page"
    assert ev.entity_id == "5001:P1"
    assert ev.related_file_id == 5001
    assert ev.actor == "system:rapid_log"
    assert ev.payload["file_id"] == "5001"
    assert ev.payload["file_path"] == "/Note/Daily.note"
    assert ev.payload["page_index"] == 2
    assert ev.payload["diffs"] == [
        {
            "change_type": RapidLogChangeType.STATE_CHANGED,
            "kind": RapidLogKind.TASK,
            "text": "Fix auth bug",
            "previous_text": None,
            "parent_text": "Backlog",
            "before_state": RapidLogTaskState.INCOMPLETE,
            "after_state": RapidLogTaskState.COMPLETED,
            "before_starred": False,
            "after_starred": False,
            "before_cancelled": False,
            "after_cancelled": False,
            "line_number": 2,
        },
        {
            "change_type": RapidLogChangeType.ADDED,
            "kind": RapidLogKind.TASK,
            "text": "Send proposal",
            "previous_text": None,
            "parent_text": None,
            "before_state": None,
            "after_state": RapidLogTaskState.INCOMPLETE,
            "before_starred": False,
            "after_starred": True,
            "before_cancelled": False,
            "after_cancelled": False,
            "line_number": 3,
        },
    ]


async def test_deleted_page_emits_rapid_log_diffs_recorded_event(
    session_manager: DatabaseSessionManager,
    coordination_service: CoordinationService,
) -> None:
    """Verify deleted pages in NotePagesDeltaEvent emit rapid_log.diffs_recorded with REMOVED diffs."""
    bus = LocalEventBus()
    event_log = EventLogService(
        session_manager=session_manager,
        coordination_service=coordination_service,
        event_bus=bus,
    )
    RapidLogService(session_manager=session_manager, event_bus=bus)

    await bus.publish(
        NotePagesDeltaEvent(
            user_id=101,
            file_id=5001,
            file_path="/Note/Daily.note",
            deleted_pages=["P9"],
            deleted_page_texts={"P9": "o 2:00 PM Standup\n"},
        )
    )

    all_events = await event_log.list_events(user_id=101)
    assert [e.event_type for e in all_events.events] == [
        "note.pages_delta",
        RAPID_LOG_DIFFS_RECORDED_EVENT_TYPE,
    ]
    assert all_events.events[0].seq < all_events.events[1].seq

    page = await event_log.list_events(
        user_id=101, event_types=[RAPID_LOG_DIFFS_RECORDED_EVENT_TYPE]
    )
    assert len(page.events) == 1
    assert page.events[0].entity_id == "5001:P9"
    assert page.events[0].payload["file_id"] == "5001"
    assert page.events[0].payload["file_path"] == "/Note/Daily.note"
    assert page.events[0].payload["page_index"] is None
    assert page.events[0].payload["diffs"][0]["change_type"] == "REMOVED"
    assert page.events[0].payload["diffs"][0]["text"] == "2:00 PM Standup"


def test_rapid_log_diffs_recorded_event_properties() -> None:
    ev = RapidLogDiffsRecordedEvent(
        user_id=101,
        file_id=5001,
        page_id="P4",
        page_index=3,
        diffs=[],
    )
    assert ev.entity_id == "5001:P4"
    assert ev.related_file_id == 5001
    assert ev.actor == "system:rapid_log"

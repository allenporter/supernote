"""Unit tests for `supernote.server.components.rapid_log.timeline`."""

from __future__ import annotations

from datetime import UTC, datetime

from supernote.models.rapid_log import (
    RapidLogChangeType,
    RapidLogKind,
    RapidLogTaskState,
)
from supernote.models.timeline import TimelineEntriesRequestDTO, TimelineRapidLogVO
from supernote.server.components.rapid_log import RAPID_LOG_SERVICE_KEY
from supernote.server.components.rapid_log.timeline import (
    RAPID_LOG_TIMELINE_KIND,
    RapidLogTimelineProvider,
)
from supernote.server.components.timeline import (
    TIMELINE_SERVICE_KEY,
    TimelineQuery,
)
from supernote.server.core import ServerCore
from supernote.server.db.models.file import UserFileDO
from supernote.server.db.session import DatabaseSessionManager
from tests.server.components.conftest import LoadComponents


def _utc_ms(year: int, month: int, day: int, hour: int = 12) -> int:
    return int(datetime(year, month, day, hour, 0, 0, tzinfo=UTC).timestamp() * 1000)


async def test_rapid_log_registers_timeline_provider(
    component_core: ServerCore,
    load_components: LoadComponents,
) -> None:
    """Loading `timeline` + `rapid_log` binds `RapidLogTimelineProvider` onto `TimelineService`."""
    await load_components("timeline", "rapid_log")
    timeline_service = component_core.app[TIMELINE_SERVICE_KEY]
    assert [p.kind for p in timeline_service.providers] == [RAPID_LOG_TIMELINE_KIND]
    assert isinstance(timeline_service.providers[0], RapidLogTimelineProvider)


async def test_rapid_log_timeline_provider_queries_active_user_diffs(
    component_core: ServerCore,
    load_components: LoadComponents,
    session_manager: DatabaseSessionManager,
) -> None:
    """Provider returns active-file diffs for the user, respecting bounds and starred_only."""
    await load_components("timeline", "rapid_log")
    rapid_log_service = component_core.app[RAPID_LOG_SERVICE_KEY]
    timeline_service = component_core.app[TIMELINE_SERVICE_KEY]

    async with session_manager.session() as session:
        session.add_all(
            [
                UserFileDO(
                    id=5001,
                    user_id=1,
                    storage_key="k5001",
                    file_name="Daily.note",
                    directory_id=0,
                    is_active="Y",
                    is_folder="N",
                    create_time=_utc_ms(2026, 4, 1),
                ),
                UserFileDO(
                    id=5002,
                    user_id=1,
                    storage_key="k5002",
                    file_name="Trashed.note",
                    directory_id=0,
                    is_active="N",
                    is_folder="N",
                    create_time=_utc_ms(2026, 4, 1),
                ),
                UserFileDO(
                    id=5003,
                    user_id=2,
                    storage_key="k5003",
                    file_name="OtherUser.note",
                    directory_id=0,
                    is_active="Y",
                    is_folder="N",
                    create_time=_utc_ms(2026, 4, 1),
                ),
            ]
        )
        await session.commit()

    # Day 1: add a starred task and a regular note on active notebook.
    await rapid_log_service.record_page_diff(
        user_id=1,
        file_id=5001,
        page_id="P1",
        page_index=0,
        previous_text="",
        current_text="* • Ship timeline\n- Remember milk",
        timestamp_ms=_utc_ms(2026, 4, 10, 9),
    )
    # Day 2: complete the starred task.
    await rapid_log_service.record_page_diff(
        user_id=1,
        file_id=5001,
        page_id="P1",
        page_index=0,
        previous_text="* • Ship timeline\n- Remember milk",
        current_text="* X Ship timeline\n- Remember milk",
        timestamp_ms=_utc_ms(2026, 4, 11, 14),
    )
    # Diff on inactive (trashed) notebook and another user's notebook must be excluded.
    await rapid_log_service.record_page_diff(
        user_id=1,
        file_id=5002,
        page_id="P2",
        page_index=0,
        previous_text="",
        current_text="• Hidden trashed task",
        timestamp_ms=_utc_ms(2026, 4, 11, 15),
    )
    await rapid_log_service.record_page_diff(
        user_id=2,
        file_id=5003,
        page_id="P3",
        page_index=0,
        previous_text="",
        current_text="• Other user task",
        timestamp_ms=_utc_ms(2026, 4, 11, 16),
    )

    page_vo = await timeline_service.list_entries_page(
        1, TimelineEntriesRequestDTO(limit=10)
    )
    assert page_vo.available_kinds == [RAPID_LOG_TIMELINE_KIND]
    assert len(page_vo.items) == 3

    newest = page_vo.items[0]
    assert newest.kind == RAPID_LOG_TIMELINE_KIND
    assert newest.date == "2026-04-11"
    assert newest.sources == ["state_changed"]
    assert isinstance(newest.rapid_log, TimelineRapidLogVO)
    assert newest.rapid_log.file_name == "Daily.note"
    assert newest.rapid_log.change_type == RapidLogChangeType.STATE_CHANGED.value
    assert newest.rapid_log.item_kind == RapidLogKind.TASK.value
    assert newest.rapid_log.before_state == RapidLogTaskState.INCOMPLETE.value
    assert newest.rapid_log.after_state == RapidLogTaskState.COMPLETED.value
    assert newest.rapid_log.starred is True

    # Starred-only filter excludes the unstarred note diff.
    starred_vo = await timeline_service.list_entries_page(
        1, TimelineEntriesRequestDTO(starred_only=True, limit=10)
    )
    assert len(starred_vo.items) == 2
    assert all(
        item.rapid_log is not None and item.rapid_log.starred
        for item in starred_vo.items
    )

    # Provider direct date-bound query.
    provider = timeline_service.providers[0]
    day1_entries = await provider.query(
        TimelineQuery(
            user_id=1,
            tz=UTC,
            start_ms=_utc_ms(2026, 4, 10, 0),
            end_ms=_utc_ms(2026, 4, 11, 0),
        )
    )
    assert len(day1_entries) == 2
    assert {e.day for e in day1_entries} == {"2026-04-10"}

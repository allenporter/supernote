"""Timeline platform adapter (`async_setup_timeline`) and `RapidLogTimelineProvider`.

Registers `RapidLogTimelineProvider` (`kind="rapid_log"`) onto `TimelineRegistrar` so
durable item-level Rapid Logging diffs (`f_rapid_log_diff`) surface as chronological
activity entries in the cross-notebook timeline.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import select

from supernote.models.rapid_log import RapidLogChangeType
from supernote.models.timeline import TimelineRapidLogVO
from supernote.server.components.timeline import (
    TimelineEntry,
    TimelineQuery,
    TimelineRegistrar,
)
from supernote.server.core import ServerCore
from supernote.server.db.models.file import UserFileDO
from supernote.server.db.models.rapid_log import RapidLogDiffDO
from supernote.server.db.session import DatabaseSessionManager

__all__ = [
    "RAPID_LOG_TIMELINE_KIND",
    "RapidLogTimelineProvider",
    "async_setup_timeline",
]

RAPID_LOG_TIMELINE_KIND = "rapid_log"


class RapidLogTimelineProvider:
    """`TimelineProvider` emitting item-level Rapid Logging diffs."""

    def __init__(self, session_manager: DatabaseSessionManager) -> None:
        self._session_manager = session_manager

    @property
    def kind(self) -> str:
        return RAPID_LOG_TIMELINE_KIND

    async def query(self, query: TimelineQuery) -> list[TimelineEntry]:
        """Collect user-scoped Rapid Log diff entries matching `query`."""
        stmt = (
            select(RapidLogDiffDO, UserFileDO.file_name)
            .join(
                UserFileDO,
                (RapidLogDiffDO.file_id == UserFileDO.id)
                & (RapidLogDiffDO.user_id == UserFileDO.user_id),
            )
            .where(
                RapidLogDiffDO.user_id == query.user_id,
                UserFileDO.is_active == "Y",
                UserFileDO.is_folder == "N",
            )
        )
        if query.start_ms is not None:
            stmt = stmt.where(RapidLogDiffDO.timestamp_ms >= query.start_ms)
        if query.end_ms is not None:
            stmt = stmt.where(RapidLogDiffDO.timestamp_ms < query.end_ms)
        if query.max_ts is not None:
            stmt = stmt.where(RapidLogDiffDO.timestamp_ms <= query.max_ts)
        if query.starred_only:
            stmt = stmt.where(
                RapidLogDiffDO.after_starred.is_(True)
                | (
                    (RapidLogDiffDO.change_type == RapidLogChangeType.REMOVED.value)
                    & RapidLogDiffDO.before_starred.is_(True)
                )
            )
        stmt = stmt.order_by(
            RapidLogDiffDO.timestamp_ms.desc(),
            RapidLogDiffDO.id.desc(),
        )

        async with self._session_manager.session() as session:
            rows = (await session.execute(stmt)).all()

        entries: list[TimelineEntry] = []
        for diff, file_name in rows:
            day = datetime.fromtimestamp(
                diff.timestamp_ms / 1000, tz=query.tz
            ).strftime("%Y-%m-%d")
            is_removed = diff.change_type == RapidLogChangeType.REMOVED.value
            vo = TimelineRapidLogVO(
                diff_id=diff.id,
                date=day,
                timestamp_ms=diff.timestamp_ms,
                file_id=diff.file_id,
                file_name=file_name,
                page_index=diff.page_index,
                page_id=diff.page_id,
                change_type=diff.change_type,
                item_kind=diff.kind,
                text=diff.text,
                previous_text=diff.previous_text,
                parent_text=diff.parent_text,
                before_state=diff.before_state,
                after_state=diff.after_state,
                starred=diff.before_starred if is_removed else diff.after_starred,
                cancelled=(
                    diff.before_cancelled if is_removed else diff.after_cancelled
                ),
            )
            entries.append(
                TimelineEntry(
                    kind=RAPID_LOG_TIMELINE_KIND,
                    entry_id=str(diff.id),
                    day=day,
                    timestamp_ms=diff.timestamp_ms,
                    sources=(diff.change_type.lower(),),
                    payload=vo,
                )
            )
        return entries


async def async_setup_timeline(core: ServerCore, registrar: TimelineRegistrar) -> None:
    """Register `RapidLogTimelineProvider` onto the timeline platform."""
    registrar.register_provider(RapidLogTimelineProvider(core.session_manager))

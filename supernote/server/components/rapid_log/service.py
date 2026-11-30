"""Persistence and event-driven indexing service for Rapid Logging diffs (`f_rapid_log_diff`)."""

from __future__ import annotations

import time
from collections.abc import Sequence
from typing import Any, cast

from aiohttp import web
from sqlalchemy import CursorResult, delete, select

from supernote.models.rapid_log import (
    RapidLogChangeType,
    RapidLogDiffPayloadDTO,
    RapidLogKind,
    RapidLogTaskState,
)
from supernote.server.db.models.rapid_log import RapidLogDiffDO
from supernote.server.db.session import DatabaseSessionManager
from supernote.server.events import (
    LocalEventBus,
    NotePagesDeltaEvent,
    NotePageTranscribedEvent,
    VfsItemPurgedEvent,
)
from supernote.server.exceptions import InvalidInputError

from .diff import RapidLogDiff, diff_rapid_log_text
from .events import RapidLogDiffsRecordedEvent

__all__ = [
    "RAPID_LOG_SERVICE_KEY",
    "RapidLogService",
]

_MAX_LIMIT = 500


def _diff_to_row(
    *,
    user_id: int,
    file_id: int,
    page_id: str,
    page_index: int | None,
    timestamp_ms: int,
    diff: RapidLogDiff,
) -> RapidLogDiffDO:
    """Convert a domain `RapidLogDiff` into an ORM `RapidLogDiffDO` row."""
    primary = diff.after if diff.after is not None else diff.before
    if primary is None:
        raise ValueError("RapidLogDiff must have at least one of before or after")
    before = diff.before
    after = diff.after
    previous_text = (
        before.text
        if before is not None and after is not None and before.text != after.text
        else None
    )
    return RapidLogDiffDO(
        user_id=user_id,
        timestamp_ms=timestamp_ms,
        file_id=file_id,
        page_id=page_id,
        page_index=page_index,
        change_type=diff.change_type.value,
        kind=primary.kind.value,
        text=primary.text,
        previous_text=previous_text,
        parent_text=diff.parent_text,
        before_state=before.task_state.value
        if before is not None and before.task_state is not None
        else None,
        after_state=after.task_state.value
        if after is not None and after.task_state is not None
        else None,
        before_starred=before.is_starred if before is not None else False,
        after_starred=after.is_starred if after is not None else False,
        before_cancelled=before.is_cancelled if before is not None else False,
        after_cancelled=after.is_cancelled if after is not None else False,
        line_number=primary.line_number,
    )


def _row_to_payload(row: RapidLogDiffDO) -> RapidLogDiffPayloadDTO:
    """Convert a persisted `RapidLogDiffDO` row into its domain event payload DTO."""
    return RapidLogDiffPayloadDTO(
        change_type=RapidLogChangeType(row.change_type),
        kind=RapidLogKind(row.kind),
        text=row.text,
        previous_text=row.previous_text,
        parent_text=row.parent_text,
        before_state=RapidLogTaskState(row.before_state)
        if row.before_state is not None
        else None,
        after_state=RapidLogTaskState(row.after_state)
        if row.after_state is not None
        else None,
        before_starred=row.before_starred,
        after_starred=row.after_starred,
        before_cancelled=row.before_cancelled,
        after_cancelled=row.after_cancelled,
        line_number=row.line_number,
    )


class RapidLogService:
    """Records and queries per-user Rapid Logging diffs across notebook page revisions."""

    def __init__(
        self,
        session_manager: DatabaseSessionManager,
        event_bus: LocalEventBus | None = None,
    ) -> None:
        self._session_manager = session_manager
        self._event_bus = event_bus
        if self._event_bus is not None:
            self._event_bus.subscribe(
                NotePageTranscribedEvent,
                self._on_page_transcribed,
                inline=True,
            )
            self._event_bus.subscribe(
                NotePagesDeltaEvent,
                self._on_pages_delta,
                inline=True,
            )
            self._event_bus.subscribe(
                VfsItemPurgedEvent,
                self._on_vfs_purged,
                inline=True,
            )

    async def _on_page_transcribed(self, event: NotePageTranscribedEvent) -> None:
        await self.record_page_diff(
            user_id=event.user_id,
            file_id=event.file_id,
            file_path=event.file_path,
            page_id=event.page_id,
            page_index=event.page_index,
            previous_text=event.previous_text,
            current_text=event.text_content,
        )

    async def _on_pages_delta(self, event: NotePagesDeltaEvent) -> None:
        if not event.deleted_page_texts:
            return
        timestamp_ms = int(time.time() * 1000)
        rows: list[RapidLogDiffDO] = []
        rows_by_page: dict[str, list[RapidLogDiffDO]] = {}
        for page_id, last_text in event.deleted_page_texts.items():
            for diff in diff_rapid_log_text(last_text, ""):
                row = _diff_to_row(
                    user_id=event.user_id,
                    file_id=event.file_id,
                    page_id=page_id,
                    page_index=None,
                    timestamp_ms=timestamp_ms,
                    diff=diff,
                )
                rows.append(row)
                rows_by_page.setdefault(page_id, []).append(row)
        if not rows:
            return
        async with self._session_manager.session() as session:
            session.add_all(rows)
            await session.commit()
        if self._event_bus is not None:
            for page_id, page_rows in rows_by_page.items():
                await self._event_bus.publish(
                    RapidLogDiffsRecordedEvent(
                        user_id=event.user_id,
                        file_id=event.file_id,
                        file_path=event.file_path,
                        page_id=page_id,
                        page_index=None,
                        diffs=[_row_to_payload(r) for r in page_rows],
                    )
                )

    async def _on_vfs_purged(self, event: VfsItemPurgedEvent) -> None:
        if event.is_folder:
            return
        await self.delete_file_diffs(event.user_id, event.item_id)

    async def record_page_diff(
        self,
        *,
        user_id: int,
        file_id: int,
        file_path: str = "",
        page_id: str,
        page_index: int | None,
        previous_text: str | None,
        current_text: str | None,
        timestamp_ms: int | None = None,
        emit_event: bool = True,
    ) -> list[RapidLogDiffDO]:
        """Diff two page transcripts and persist any Rapid Log item changes."""
        diffs = diff_rapid_log_text(previous_text, current_text)
        if not diffs:
            return []

        ts = timestamp_ms if timestamp_ms is not None else int(time.time() * 1000)
        rows = [
            _diff_to_row(
                user_id=user_id,
                file_id=file_id,
                page_id=page_id,
                page_index=page_index,
                timestamp_ms=ts,
                diff=diff,
            )
            for diff in diffs
        ]
        async with self._session_manager.session() as session:
            session.add_all(rows)
            await session.commit()
        if emit_event and self._event_bus is not None:
            await self._event_bus.publish(
                RapidLogDiffsRecordedEvent(
                    user_id=user_id,
                    file_id=file_id,
                    file_path=file_path,
                    page_id=page_id,
                    page_index=page_index,
                    diffs=[_row_to_payload(r) for r in rows],
                )
            )
        return rows

    async def backfill_page(
        self,
        *,
        user_id: int,
        file_id: int,
        page_id: str,
        page_index: int | None,
        text_content: str | None,
        timestamp_ms: int | None = None,
    ) -> list[RapidLogDiffDO]:
        """Seed `f_rapid_log_diff` once for a page without emitting domain events.

        Skips pages that already have recorded Rapid Log diffs so backfill is
        idempotent across live OCR events, restarts, and admin reprocessing.
        """
        if not text_content or not text_content.strip():
            return []
        async with self._session_manager.session() as session:
            existing_id = await session.scalar(
                select(RapidLogDiffDO.id)
                .where(
                    RapidLogDiffDO.user_id == user_id,
                    RapidLogDiffDO.file_id == file_id,
                    RapidLogDiffDO.page_id == page_id,
                )
                .limit(1)
            )
        if existing_id is not None:
            return []
        return await self.record_page_diff(
            user_id=user_id,
            file_id=file_id,
            page_id=page_id,
            page_index=page_index,
            previous_text=None,
            current_text=text_content,
            timestamp_ms=timestamp_ms,
            emit_event=False,
        )

    async def list_diffs(
        self,
        user_id: int,
        *,
        start_ms: int | None = None,
        end_ms: int | None = None,
        file_id: int | None = None,
        kind: RapidLogKind | None = None,
        change_types: Sequence[RapidLogChangeType] | None = None,
        limit: int = 200,
        descending: bool = True,
    ) -> list[RapidLogDiffDO]:
        """Return user-scoped Rapid Log diffs filtered by time range, file, kind, or change type."""
        if not (1 <= limit <= _MAX_LIMIT):
            raise InvalidInputError(f"limit must be between 1 and {_MAX_LIMIT}")
        if start_ms is not None and end_ms is not None and start_ms >= end_ms:
            raise InvalidInputError("start_ms must be less than end_ms")

        stmt = select(RapidLogDiffDO).where(RapidLogDiffDO.user_id == user_id)
        if start_ms is not None:
            stmt = stmt.where(RapidLogDiffDO.timestamp_ms >= start_ms)
        if end_ms is not None:
            stmt = stmt.where(RapidLogDiffDO.timestamp_ms < end_ms)
        if file_id is not None:
            stmt = stmt.where(RapidLogDiffDO.file_id == file_id)
        if kind is not None:
            stmt = stmt.where(RapidLogDiffDO.kind == kind.value)
        if change_types:
            stmt = stmt.where(
                RapidLogDiffDO.change_type.in_([ct.value for ct in change_types])
            )

        if descending:
            stmt = stmt.order_by(
                RapidLogDiffDO.timestamp_ms.desc(), RapidLogDiffDO.id.desc()
            )
        else:
            stmt = stmt.order_by(
                RapidLogDiffDO.timestamp_ms.asc(), RapidLogDiffDO.id.asc()
            )
        stmt = stmt.limit(limit)

        async with self._session_manager.session() as session:
            result = await session.execute(stmt)
            return list(result.scalars().all())

    async def delete_file_diffs(self, user_id: int, file_id: int) -> int:
        """Delete all recorded Rapid Log diffs for `(user_id, file_id)`."""
        async with self._session_manager.session() as session:
            result = await session.execute(
                delete(RapidLogDiffDO).where(
                    RapidLogDiffDO.user_id == user_id,
                    RapidLogDiffDO.file_id == file_id,
                )
            )
            await session.commit()
            cursor = cast(CursorResult[Any], result)
            return int(cursor.rowcount or 0)


RAPID_LOG_SERVICE_KEY = web.AppKey("rapid_log_service", RapidLogService)

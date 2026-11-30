"""Timeline platform adapter (`async_setup_timeline`) and `PageTimelineProvider` for `note_metadata`.

Registers `PageTimelineProvider` (`kind="page"`) onto `TimelineRegistrar` so handwritten
page creation dates (`<PAGEID>`), synced edit deltas (`note.pages_delta`), and optional
AI summary blurbs flow into the cross-notebook timeline platform.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, datetime

from sqlalchemy import select, tuple_

from supernote.models.events import DomainEventType
from supernote.models.timeline import TimelinePageVO
from supernote.notebook import exceptions as notebook_exceptions
from supernote.notebook.schema import PageMetadata
from supernote.server.components.timeline import (
    PAGE_TIMELINE_KIND,
    TimelineEntry,
    TimelineQuery,
    TimelineRegistrar,
)
from supernote.server.core import ServerCore
from supernote.server.db.models.event_log import UserEventDO
from supernote.server.db.models.file import UserFileDO
from supernote.server.db.models.note_processing import NotePageMetadataDO
from supernote.server.db.models.summary import SummaryDO
from supernote.server.db.session import DatabaseSessionManager
from supernote.server.utils.note_content import infer_page_created_ms

__all__ = [
    "PageTimelineProvider",
    "async_setup_timeline",
]

# Each (file_id, page_id) pair consumes 2 SQLite bind variables; 400 stays safely below 999.
_SQL_PAIR_BATCH_SIZE = 400


@dataclass
class _PageActivity:
    day: str
    timestamp_ms: int
    pm: NotePageMetadataDO
    file_name: str
    has_five_star: bool | None = None
    summary: str | None = None
    sources: set[str] = field(default_factory=set)

    def to_entry(self) -> TimelineEntry:
        five_star = (
            self.has_five_star
            if self.has_five_star is not None
            else _has_five_star(self.pm.page_json)
        )
        ordered_sources = tuple(s for s in ("created", "edited") if s in self.sources)
        vo = TimelinePageVO(
            date=self.day,
            timestamp_ms=self.timestamp_ms,
            file_id=self.pm.file_id,
            file_name=self.file_name,
            page_index=self.pm.page_index,
            page_id=self.pm.page_id,
            sources=list(ordered_sources),
            is_blank=not self.pm.has_drawables,
            has_five_star=five_star,
            keywords=self.pm.keyword_texts,
            summary=self.summary,
        )
        return TimelineEntry(
            kind=PAGE_TIMELINE_KIND,
            entry_id=f"{self.pm.file_id}:{self.pm.page_index}",
            day=self.day,
            timestamp_ms=self.timestamp_ms,
            sources=ordered_sources,
            payload=vo,
        )


def _has_five_star(page_json: str) -> bool:
    if not page_json:
        return False
    try:
        raw = json.loads(page_json)
        return isinstance(raw, dict) and bool(PageMetadata.from_params(raw).five_star)
    except (
        json.JSONDecodeError,
        ValueError,
        TypeError,
        notebook_exceptions.ParserException,
    ):
        return False


def _extract_page_summaries(
    rows: list[tuple[int | None, str | None]],
) -> tuple[dict[tuple[str, int, int], str], dict[tuple[int, int], str]]:
    """Extract summary blurbs by `(day, file_id, page_index)` and `(file_id, page_index)`."""
    by_day_page: dict[tuple[str, int, int], str] = {}
    by_page: dict[tuple[int, int], str] = {}
    for sum_fid, raw_meta in rows:
        if sum_fid is None or not raw_meta:
            continue
        try:
            parsed_meta = json.loads(raw_meta)
        except (json.JSONDecodeError, TypeError):
            continue
        segments = (
            parsed_meta.get("segments") if isinstance(parsed_meta, dict) else None
        )
        if not isinstance(segments, list):
            continue
        for seg in segments:
            if not isinstance(seg, dict):
                continue
            seg_summary = str(seg.get("summary") or "").strip()
            if not seg_summary:
                continue
            raw_refs = seg.get("page_refs")
            if not isinstance(raw_refs, list):
                continue
            valid_indices = [
                p - 1
                for p in raw_refs
                if isinstance(p, int) and not isinstance(p, bool) and p >= 1
            ]
            if not valid_indices:
                continue
            for page_idx in valid_indices:
                by_page.setdefault((sum_fid, page_idx), seg_summary)
            raw_dates = seg.get("extracted_dates")
            if not isinstance(raw_dates, list):
                continue
            for raw_day in raw_dates:
                if not isinstance(raw_day, str):
                    continue
                try:
                    day_str = date.fromisoformat(raw_day.strip()).isoformat()
                except ValueError:
                    continue
                for page_idx in valid_indices:
                    by_day_page.setdefault((day_str, sum_fid, page_idx), seg_summary)
    return by_day_page, by_page


class PageTimelineProvider:
    """`TimelineProvider` emitting notebook page creation and edit activity."""

    def __init__(self, session_manager: DatabaseSessionManager) -> None:
        self._session_manager = session_manager

    @property
    def kind(self) -> str:
        return PAGE_TIMELINE_KIND

    async def query(self, query: TimelineQuery) -> list[TimelineEntry]:
        """Collect `created` and `edited` page activity entries for `query`."""
        merged: dict[tuple[str, int, int], _PageActivity] = {}

        async with self._session_manager.session() as session:
            # Created pages from f_note_page_metadata (inferred from <PAGEID>, fallback to file create_time).
            page_stmt = (
                select(NotePageMetadataDO, UserFileDO.file_name, UserFileDO.create_time)
                .join(
                    UserFileDO,
                    (NotePageMetadataDO.file_id == UserFileDO.id)
                    & (NotePageMetadataDO.user_id == UserFileDO.user_id),
                )
                .where(
                    NotePageMetadataDO.user_id == query.user_id,
                    UserFileDO.is_active == "Y",
                    UserFileDO.is_folder == "N",
                )
            )
            if not query.include_blank:
                page_stmt = page_stmt.where(NotePageMetadataDO.has_drawables.is_(True))

            for pm, file_name, file_create_time in (
                await session.execute(page_stmt)
            ).all():
                ts_ms = infer_page_created_ms(pm.page_id)
                if ts_ms is None:
                    ts_ms = file_create_time
                if query.start_ms is not None and ts_ms < query.start_ms:
                    continue
                if query.end_ms is not None and ts_ms >= query.end_ms:
                    continue
                if query.max_ts is not None and ts_ms > query.max_ts:
                    continue
                starred = _has_five_star(pm.page_json) if query.starred_only else None
                if query.starred_only and not starred:
                    continue
                day = datetime.fromtimestamp(ts_ms / 1000, tz=query.tz).strftime(
                    "%Y-%m-%d"
                )
                merged[(day, pm.file_id, pm.page_index)] = _PageActivity(
                    day=day,
                    timestamp_ms=ts_ms,
                    pm=pm,
                    file_name=file_name,
                    has_five_star=starred,
                    sources={"created"},
                )

            # Edited pages from note.pages_delta events in f_user_event.
            ev_stmt = select(
                UserEventDO.related_file_id,
                UserEventDO.timestamp_ms,
                UserEventDO.payload,
            ).where(
                UserEventDO.user_id == query.user_id,
                UserEventDO.event_type == DomainEventType.NOTE_PAGES_DELTA.value,
                UserEventDO.related_file_id.is_not(None),
            )
            if query.start_ms is not None:
                ev_stmt = ev_stmt.where(UserEventDO.timestamp_ms >= query.start_ms)
            if query.end_ms is not None:
                ev_stmt = ev_stmt.where(UserEventDO.timestamp_ms < query.end_ms)
            if query.max_ts is not None:
                ev_stmt = ev_stmt.where(UserEventDO.timestamp_ms <= query.max_ts)

            edit_hits: dict[tuple[str, int, str], int] = {}
            pairs: set[tuple[int, str]] = set()
            for rel_fid, ev_ts, payload in (await session.execute(ev_stmt)).all():
                if rel_fid is None or not isinstance(payload, dict):
                    continue
                day = datetime.fromtimestamp(ev_ts / 1000, tz=query.tz).strftime(
                    "%Y-%m-%d"
                )
                for pid in payload.get("modified_pages") or ():
                    if isinstance(pid, str) and pid:
                        hit = (day, rel_fid, pid)
                        if ev_ts > edit_hits.get(hit, -1):
                            edit_hits[hit] = ev_ts
                        pairs.add((rel_fid, pid))

            if pairs:
                meta_by_pair: dict[tuple[int, str], tuple[NotePageMetadataDO, str]] = {}
                pair_list = list(pairs)
                for i in range(0, len(pair_list), _SQL_PAIR_BATCH_SIZE):
                    batch_stmt = (
                        select(NotePageMetadataDO, UserFileDO.file_name)
                        .join(
                            UserFileDO,
                            (NotePageMetadataDO.file_id == UserFileDO.id)
                            & (NotePageMetadataDO.user_id == UserFileDO.user_id),
                        )
                        .where(
                            NotePageMetadataDO.user_id == query.user_id,
                            UserFileDO.is_active == "Y",
                            UserFileDO.is_folder == "N",
                            tuple_(
                                NotePageMetadataDO.file_id, NotePageMetadataDO.page_id
                            ).in_(pair_list[i : i + _SQL_PAIR_BATCH_SIZE]),
                        )
                    )
                    if not query.include_blank:
                        batch_stmt = batch_stmt.where(
                            NotePageMetadataDO.has_drawables.is_(True)
                        )
                    for pm, file_name in (await session.execute(batch_stmt)).all():
                        meta_by_pair[(pm.file_id, pm.page_id)] = (pm, file_name)

                for (day, rel_fid, pid), ev_ts in edit_hits.items():
                    resolved = meta_by_pair.get((rel_fid, pid))
                    if resolved is None:
                        continue
                    pm, file_name = resolved
                    starred = (
                        _has_five_star(pm.page_json) if query.starred_only else None
                    )
                    if query.starred_only and not starred:
                        continue
                    key = (day, pm.file_id, pm.page_index)
                    existing = merged.get(key)
                    if existing is not None:
                        existing.sources.add("edited")
                        existing.timestamp_ms = max(existing.timestamp_ms, ev_ts)
                    else:
                        merged[key] = _PageActivity(
                            day=day,
                            timestamp_ms=ev_ts,
                            pm=pm,
                            file_name=file_name,
                            has_five_star=starred,
                            sources={"edited"},
                        )

            # Optional LLM enrichment: attach matching summary blurbs to existing page activity cards.
            if query.include_summaries and merged:
                file_ids = sorted({entry.pm.file_id for entry in merged.values()})
                sum_rows: list[tuple[int | None, str | None]] = []
                for i in range(0, len(file_ids), _SQL_PAIR_BATCH_SIZE):
                    batch = (
                        await session.execute(
                            select(SummaryDO.file_id, SummaryDO.extra_metadata).where(
                                SummaryDO.user_id == query.user_id,
                                SummaryDO.is_deleted.is_(False),
                                SummaryDO.is_summary_group.is_(False),
                                SummaryDO.file_id.in_(
                                    file_ids[i : i + _SQL_PAIR_BATCH_SIZE]
                                ),
                                SummaryDO.extra_metadata.is_not(None),
                            )
                        )
                    ).all()
                    sum_rows.extend((row[0], row[1]) for row in batch)
                by_day_page, by_page = _extract_page_summaries(sum_rows)
                for entry in merged.values():
                    entry.summary = by_day_page.get(
                        (entry.day, entry.pm.file_id, entry.pm.page_index)
                    ) or by_page.get((entry.pm.file_id, entry.pm.page_index))

        return [activity.to_entry() for activity in merged.values()]


async def async_setup_timeline(core: ServerCore, registrar: TimelineRegistrar) -> None:
    """Register `PageTimelineProvider` onto the timeline platform."""
    registrar.register_provider(PageTimelineProvider(core.session_manager))

"""Read-only aggregation service for the pluggable cross-notebook timeline platform."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from datetime import date, datetime, timedelta, timezone

from aiohttp import web

from supernote.models.timeline import (
    TimelineDayCountVO,
    TimelineDaysRequestDTO,
    TimelineDaysVO,
    TimelineEntriesRequestDTO,
    TimelineEntriesVO,
    TimelineEntryVO,
    TimelinePagesRequestDTO,
    TimelinePagesVO,
    TimelinePageVO,
    TimelineRapidLogVO,
)
from supernote.server.exceptions import InvalidInputError

from .platform import PAGE_TIMELINE_KIND, TimelineEntry, TimelineProvider, TimelineQuery

__all__ = [
    "TIMELINE_SERVICE_KEY",
    "TimelineService",
]

_MAX_LIMIT = 100


def _resolve_bounds(
    req: TimelineDaysRequestDTO,
) -> tuple[timezone, int | None, int | None]:
    if not (-720 <= req.tz_offset_minutes <= 840):
        raise InvalidInputError("tzOffsetMinutes must be between -720 and 840")
    tz = timezone(timedelta(minutes=req.tz_offset_minutes))

    def _day_start_ms(raw: str, name: str, *, plus_days: int = 0) -> int:
        try:
            d = date.fromisoformat(raw.strip()) + timedelta(days=plus_days)
        except ValueError as err:
            raise InvalidInputError(
                f"Invalid {name} {raw!r}; expected YYYY-MM-DD"
            ) from err
        return int(datetime(d.year, d.month, d.day, tzinfo=tz).timestamp() * 1000)

    start_ms = _day_start_ms(req.start_date, "startDate") if req.start_date else None
    end_ms = (
        _day_start_ms(req.end_date, "endDate", plus_days=1) if req.end_date else None
    )
    if start_ms is not None and end_ms is not None and start_ms >= end_ms:
        raise InvalidInputError("startDate must be on or before endDate")
    return tz, start_ms, end_ms


def _parse_cursor(cursor: str | None) -> tuple[int, int, int] | None:
    if not cursor:
        return None
    parts = cursor.split(":")
    if len(parts) != 3:
        raise InvalidInputError(f"Invalid cursor {cursor!r}")
    try:
        return (int(parts[0]), int(parts[1]), int(parts[2]))
    except ValueError as err:
        raise InvalidInputError(f"Invalid cursor {cursor!r}") from err


def _parse_entry_cursor(cursor: str | None) -> tuple[int, str, str] | None:
    if not cursor:
        return None
    parts = cursor.split("|", 2)
    if len(parts) != 3 or not parts[1] or not parts[2]:
        raise InvalidInputError(f"Invalid cursor {cursor!r}")
    try:
        return (int(parts[0]), parts[1], parts[2])
    except ValueError as err:
        raise InvalidInputError(f"Invalid cursor {cursor!r}") from err


def _entry_to_vo(entry: TimelineEntry) -> TimelineEntryVO:
    return TimelineEntryVO(
        kind=entry.kind,
        entry_id=entry.entry_id,
        date=entry.day,
        timestamp_ms=entry.timestamp_ms,
        sources=list(entry.sources),
        page=entry.payload if isinstance(entry.payload, TimelinePageVO) else None,
        rapid_log=(
            entry.payload if isinstance(entry.payload, TimelineRapidLogVO) else None
        ),
    )


def _page_sort_key(vo: TimelinePageVO) -> tuple[int, int, int]:
    return (vo.timestamp_ms, vo.file_id, vo.page_index)


class TimelineService:
    """Aggregates chronological activity across registered `TimelineProvider`s."""

    def __init__(
        self,
        *,
        providers: Sequence[TimelineProvider] = (),
    ) -> None:
        self._providers: tuple[TimelineProvider, ...] = tuple(providers)

    @property
    def providers(self) -> tuple[TimelineProvider, ...]:
        """Active `TimelineProvider` instances in registration order."""
        return self._providers

    def set_providers(self, providers: Sequence[TimelineProvider]) -> None:
        """Bind the ordered `TimelineProvider` sequence from `TimelineRegistrar`."""
        self._providers = tuple(providers)

    async def list_entries(
        self,
        user_id: int,
        req: TimelineDaysRequestDTO,
        *,
        kinds: Collection[str] | None = None,
        max_ts: int | None = None,
        include_summaries: bool = True,
    ) -> list[TimelineEntry]:
        """Query matching providers and return entries sorted newest-first."""
        tz, start_ms, end_ms = _resolve_bounds(req)
        query = TimelineQuery(
            user_id=user_id,
            tz=tz,
            start_ms=start_ms,
            end_ms=end_ms,
            max_ts=max_ts,
            include_blank=req.include_blank,
            starred_only=req.starred_only,
            include_summaries=include_summaries,
        )
        effective_kinds = kinds if kinds is not None else req.kinds
        entries = await self._collect_entries(query, kinds=effective_kinds)
        entries.sort(key=lambda e: e.sort_key, reverse=True)
        return entries

    async def list_entries_page(
        self,
        user_id: int,
        req: TimelineEntriesRequestDTO,
        *,
        include_summaries: bool = True,
    ) -> TimelineEntriesVO:
        """Return paginated multi-kind timeline entries ordered newest-first."""
        if not (1 <= req.limit <= _MAX_LIMIT):
            raise InvalidInputError(f"limit must be between 1 and {_MAX_LIMIT}")
        tz, start_ms, end_ms = _resolve_bounds(req)
        cursor_key = _parse_entry_cursor(req.cursor)

        query = TimelineQuery(
            user_id=user_id,
            tz=tz,
            start_ms=start_ms,
            end_ms=end_ms,
            max_ts=cursor_key[0] if cursor_key else None,
            include_blank=req.include_blank,
            starred_only=req.starred_only,
            include_summaries=include_summaries,
        )
        entries = await self._collect_entries(query, kinds=req.kinds)
        entries.sort(key=lambda e: e.sort_key, reverse=True)
        if cursor_key is not None:
            entries = [e for e in entries if e.sort_key < cursor_key]

        has_more = len(entries) > req.limit
        page = entries[: req.limit]
        next_cursor = (
            f"{page[-1].timestamp_ms}|{page[-1].kind}|{page[-1].entry_id}"
            if has_more and page
            else None
        )
        return TimelineEntriesVO(
            items=[_entry_to_vo(e) for e in page],
            available_kinds=[provider.kind for provider in self._providers],
            next_cursor=next_cursor,
            has_more=has_more,
        )

    async def list_pages(
        self,
        user_id: int,
        req: TimelinePagesRequestDTO,
        *,
        include_summaries: bool = True,
    ) -> TimelinePagesVO:
        """Return paginated page activity entries ordered newest-first."""
        if not (1 <= req.limit <= _MAX_LIMIT):
            raise InvalidInputError(f"limit must be between 1 and {_MAX_LIMIT}")
        tz, start_ms, end_ms = _resolve_bounds(req)
        cursor_key = _parse_cursor(req.cursor)

        query = TimelineQuery(
            user_id=user_id,
            tz=tz,
            start_ms=start_ms,
            end_ms=end_ms,
            max_ts=cursor_key[0] if cursor_key else None,
            include_blank=req.include_blank,
            starred_only=req.starred_only,
            include_summaries=include_summaries,
        )
        raw_entries = await self._collect_entries(query, kinds=(PAGE_TIMELINE_KIND,))
        page_vos = [
            entry.payload
            for entry in raw_entries
            if isinstance(entry.payload, TimelinePageVO)
        ]
        page_vos.sort(key=_page_sort_key, reverse=True)
        if cursor_key is not None:
            page_vos = [vo for vo in page_vos if _page_sort_key(vo) < cursor_key]

        has_more = len(page_vos) > req.limit
        page = page_vos[: req.limit]
        next_cursor = (
            f"{page[-1].timestamp_ms}:{page[-1].file_id}:{page[-1].page_index}"
            if has_more and page
            else None
        )
        return TimelinePagesVO(
            items=page,
            next_cursor=next_cursor,
            has_more=has_more,
        )

    async def list_days(
        self,
        user_id: int,
        req: TimelineDaysRequestDTO,
        *,
        kinds: Collection[str] | None = None,
    ) -> TimelineDaysVO:
        """Return per-day activity counts for calendar navigation."""
        tz, start_ms, end_ms = _resolve_bounds(req)
        query = TimelineQuery(
            user_id=user_id,
            tz=tz,
            start_ms=start_ms,
            end_ms=end_ms,
            include_blank=req.include_blank,
            starred_only=req.starred_only,
            include_summaries=False,
        )
        effective_kinds = kinds if kinds is not None else req.kinds
        entries = await self._collect_entries(query, kinds=effective_kinds)
        counts: dict[str, list[int]] = {}
        for entry in entries:
            bucket = counts.setdefault(entry.day, [0, 0, 0])
            bucket[0] += 1
            bucket[1] += int("created" in entry.sources)
            bucket[2] += int("edited" in entry.sources)
        return TimelineDaysVO(
            days=[
                TimelineDayCountVO(
                    date=day,
                    count=total,
                    created_count=created,
                    edited_count=edited,
                )
                for day, (total, created, edited) in sorted(
                    counts.items(), reverse=True
                )
            ]
        )

    async def _collect_entries(
        self,
        query: TimelineQuery,
        *,
        kinds: Collection[str] | None = None,
    ) -> list[TimelineEntry]:
        selected_kinds = set(kinds) if kinds is not None else None
        entries: list[TimelineEntry] = []
        for provider in self._providers:
            if selected_kinds is not None and provider.kind not in selected_kinds:
                continue
            entries.extend(await provider.query(query))
        return entries


TIMELINE_SERVICE_KEY = web.AppKey("timeline_service", TimelineService)

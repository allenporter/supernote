"""Helpers for querying `NotePageContentDO`, normalizing page styles, and inferring dates from `PAGEID`.

Provides `get_page_content_by_id`, `get_page_keywords_map`, `normalize_page_style_type`,
`infer_page_date`, and `infer_page_created_ms` (parsing `P<YYYYMMDDHHMMSS>...` page IDs).
"""

import re
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import undefer, undefer_group

from supernote.server.db.models.note_processing import (
    NotePageContentDO,
    NotePageMetadataDO,
)

_DEVICE_STYLE_SUFFIX_RE = re.compile(r"_(?:a5x2|a5x|a6x2|a6x|n5|n6)$", re.IGNORECASE)


async def get_page_content_by_id(
    session: AsyncSession, file_id: int, page_id: str
) -> NotePageContentDO | None:
    """Retrieve NotePageContentDO by file_id and page_id using an existing session."""
    return (
        (
            await session.execute(
                select(NotePageContentDO)
                .options(
                    undefer(NotePageContentDO.previous_text),
                    undefer_group("edit_tracking"),
                )
                .where(NotePageContentDO.file_id == file_id)
                .where(NotePageContentDO.page_id == page_id)
            )
        )
        .scalars()
        .first()
    )


async def get_page_keywords_map(
    session: AsyncSession,
    user_id: int,
    file_id: int,
) -> dict[str, list[str]]:
    """Return a map of `page_id -> keyword_texts` for a file's pages."""
    rows = (
        (
            await session.execute(
                select(NotePageMetadataDO).where(
                    NotePageMetadataDO.user_id == user_id,
                    NotePageMetadataDO.file_id == file_id,
                )
            )
        )
        .scalars()
        .all()
    )
    return {
        pm.page_id: pm.keyword_texts for pm in rows if pm.page_id and pm.keyword_texts
    }


def normalize_page_style_type(page_style: str | None) -> str | None:
    """Normalize a raw Supernote PAGESTYLE identifier into a canonical prompt slug.

    Examples:
        'user_Daily' -> 'daily'
        'style_h_8mm_ruled_line_a5x2' -> '8mm_ruled_line'
    """
    if not page_style:
        return None
    cleaned = page_style.strip()
    if not cleaned:
        return None

    lower = cleaned.lower()
    if lower.startswith("user_"):
        cleaned = cleaned[5:]
    elif lower.startswith("style_h_"):
        cleaned = cleaned[8:]
    elif lower.startswith("style_"):
        cleaned = cleaned[6:]

    cleaned = _DEVICE_STYLE_SUFFIX_RE.sub("", cleaned)
    slug = re.sub(r"[\s\-]+", "_", cleaned.strip(" _")).lower()
    return slug or None


def infer_page_date(page_id: str) -> datetime | None:
    """Infers a date from a Supernote PAGEID string.

    PAGEID usually looks like: P20231027123456... (P followed by YYYYMMDDHHMMSS)
    """
    if not page_id or not page_id.startswith("P"):
        return None

    # Try to extract YYYYMMDD
    match = re.match(r"P(\d{8})", page_id)
    if not match:
        return None

    date_str = match.group(1)
    try:
        return datetime.strptime(date_str, "%Y%m%d")
    except ValueError:
        return None


def infer_page_created_ms(page_id: str) -> int | None:
    """Infer a UTC epoch millisecond timestamp from a Supernote PAGEID string.

    Parses ``P<YYYYMMDDHHMMSS>...`` down to the second, returning ``None`` when
    ``page_id`` does not begin with a valid timestamp.
    """
    if not page_id:
        return None
    match = re.match(r"P(\d{14})", page_id)
    if not match:
        return None
    try:
        dt = datetime.strptime(match.group(1), "%Y%m%d%H%M%S").replace(tzinfo=UTC)
        return int(dt.timestamp() * 1000)
    except ValueError:
        return None

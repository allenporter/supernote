"""SQLAlchemy ORM model for the append-only Rapid Logging diff ledger (`f_rapid_log_diff`).

Stores durable, user-scoped item-level changes (`ADDED`, `REMOVED`, `STATE_CHANGED`,
`UPDATED`) extracted across notebook page revisions for timeline queries and exports.
"""

from __future__ import annotations

import time

from sqlalchemy import BigInteger, Boolean, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from supernote.server.db.base import Base
from supernote.server.utils.unique_id import next_id

__all__ = [
    "RapidLogDiffDO",
]


class RapidLogDiffDO(Base):
    """Durable item-level Rapid Logging diff record (`f_rapid_log_diff`).

    Keyed by `(user_id, id)` where `id` is a monotonic 64-bit Snowflake ID so
    timeline queries and exports have deterministic ordering within the same
    millisecond and cannot collide across users.
    """

    __tablename__ = "f_rapid_log_diff"
    __table_args__ = (
        Index("ix_f_rapid_log_diff_user_ts", "user_id", "timestamp_ms"),
        Index("ix_f_rapid_log_diff_user_file_ts", "user_id", "file_id", "timestamp_ms"),
    )

    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, nullable=False)
    """Owner user ID."""

    id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, default=next_id, nullable=False
    )
    """Monotonic 64-bit Snowflake diff identifier."""

    timestamp_ms: Mapped[int] = mapped_column(
        BigInteger, default=lambda: int(time.time() * 1000), nullable=False
    )
    """UTC epoch milliseconds when this diff was recorded."""

    file_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    """VFS file ID of the source notebook."""

    page_id: Mapped[str] = mapped_column(String, default="", nullable=False)
    """Stable device `<PAGEID>` of the source page."""

    page_index: Mapped[int | None] = mapped_column(Integer, nullable=True)
    """0-based page index when the diff was recorded, or `None` when unknown (e.g. deleted page)."""

    change_type: Mapped[str] = mapped_column(String(32), nullable=False)
    """Diff classification (`ADDED`, `REMOVED`, `STATE_CHANGED`, `UPDATED`)."""

    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    """Rapid Log entry kind (`TASK`, `EVENT`, `NOTE`)."""

    text: Mapped[str] = mapped_column(Text, nullable=False)
    """Current entry text, or prior entry text for `REMOVED` diffs."""

    previous_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    """Prior entry text when the entry wording changed, or `None`."""

    parent_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    """Immediate parent entry text when this diff applies to a nested child entry."""

    before_state: Mapped[str | None] = mapped_column(String(32), nullable=True)
    """Prior `RapidLogTaskState` value for tasks, or `None`."""

    after_state: Mapped[str | None] = mapped_column(String(32), nullable=True)
    """Updated `RapidLogTaskState` value for tasks, or `None`."""

    before_starred: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    """Whether the entry carried the `* ` signifier before this change."""

    after_starred: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    """Whether the entry carries the `* ` signifier after this change."""

    before_cancelled: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False
    )
    """Whether the entry was struck through before this change."""

    after_cancelled: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False
    )
    """Whether the entry is struck through after this change."""

    line_number: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    """1-based line number in the page transcript."""

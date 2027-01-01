"""Tests for session management.

These tests override the global sessionmanager for tests (if used by import
side-effects in other tests). Best practice is to test a fresh instance here.
"""

import asyncio
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from prometheus_client import REGISTRY
from sqlalchemy import event, text
from sqlalchemy.exc import SQLAlchemyError

from supernote.server.db.session import DatabaseSessionManager
from supernote.server.exceptions import DatabaseError, FileNotFound, QuotaExceeded


@pytest.fixture
async def seeded_manager(
    tmp_path: Path,
) -> AsyncGenerator[DatabaseSessionManager]:
    """Provide a file-backed DatabaseSessionManager seeded with a baseline row."""
    db_path = tmp_path / "session_metrics.db"
    manager = DatabaseSessionManager(f"sqlite+aiosqlite:///{db_path}")
    async with manager.session() as session:
        await session.execute(text("CREATE TABLE items (name TEXT PRIMARY KEY)"))
        await session.execute(text("INSERT INTO items (name) VALUES ('baseline')"))
        await session.commit()
    try:
        yield manager
    finally:
        await manager.close()


async def _fetch_items(manager: DatabaseSessionManager) -> list[str]:
    async with manager.session() as read_session:
        rows = await read_session.execute(text("SELECT name FROM items ORDER BY name"))
        return list(rows.scalars().all())


async def test_session_manager_session() -> None:
    """Test that sessionmanager can provide a session."""
    manager = DatabaseSessionManager("sqlite+aiosqlite:///:memory:")

    async with manager.session() as session:
        result = await session.execute(text("SELECT 1"))
        assert result.scalar() == 1
        fk_enabled = await session.execute(text("PRAGMA foreign_keys"))
        assert fk_enabled.scalar() == 1

    await manager.close()


async def test_session_manager_custom_sqlite_pragmas() -> None:
    """Custom sqlite_pragmas merge onto the default connection pragmas."""
    manager = DatabaseSessionManager(
        "sqlite+aiosqlite:///:memory:",
        sqlite_pragmas={"synchronous": "OFF", "temp_store": "MEMORY"},
    )
    async with manager.session() as session:
        assert (await session.execute(text("PRAGMA synchronous"))).scalar() == 0
        assert (await session.execute(text("PRAGMA temp_store"))).scalar() == 2
        assert (await session.execute(text("PRAGMA foreign_keys"))).scalar() == 1
    await manager.close()


@pytest.mark.parametrize(
    ("exc_type", "message"),
    [
        (FileNotFound, "note missing"),
        (QuotaExceeded, "quota full"),
        (ValueError, "bad payload"),
    ],
)
async def test_session_non_db_error_rolls_back_without_incrementing_metric(
    seeded_manager: DatabaseSessionManager,
    exc_type: type[Exception],
    message: str,
) -> None:
    """Domain and application errors roll back uncommitted writes without incrementing DB_SESSION_ERRORS_TOTAL."""
    errors_before = (
        REGISTRY.get_sample_value("supernote_db_session_errors_total") or 0.0
    )

    with pytest.raises(exc_type, match=message):
        async with seeded_manager.session() as session:
            await session.execute(text("INSERT INTO items (name) VALUES ('transient')"))
            raise exc_type(message)

    assert await _fetch_items(seeded_manager) == ["baseline"]
    assert (
        REGISTRY.get_sample_value("supernote_db_session_errors_total") or 0.0
    ) == errors_before


async def test_session_sqlalchemy_error_rolls_back_and_increments_metric(
    seeded_manager: DatabaseSessionManager,
) -> None:
    """SQLAlchemyError rolls back, wraps in DatabaseError, and increments DB_SESSION_ERRORS_TOTAL."""
    errors_before = (
        REGISTRY.get_sample_value("supernote_db_session_errors_total") or 0.0
    )

    with pytest.raises(DatabaseError):
        async with seeded_manager.session() as session:
            await session.execute(text("INSERT INTO items (name) VALUES ('sa_err')"))
            await session.execute(text("SELECT * FROM missing_table"))

    assert await _fetch_items(seeded_manager) == ["baseline"]
    assert (
        REGISTRY.get_sample_value("supernote_db_session_errors_total")
        == errors_before + 1.0
    )


async def test_session_database_error_rolls_back_and_increments_metric(
    seeded_manager: DatabaseSessionManager,
) -> None:
    """Explicit DatabaseError rolls back uncommitted writes and increments DB_SESSION_ERRORS_TOTAL."""
    errors_before = (
        REGISTRY.get_sample_value("supernote_db_session_errors_total") or 0.0
    )

    with pytest.raises(DatabaseError, match="explicit db fault"):
        async with seeded_manager.session() as session:
            await session.execute(text("INSERT INTO items (name) VALUES ('db_err')"))
            raise DatabaseError("explicit db fault")

    assert await _fetch_items(seeded_manager) == ["baseline"]
    assert (
        REGISTRY.get_sample_value("supernote_db_session_errors_total")
        == errors_before + 1.0
    )


async def test_session_rollback_failure_still_propagates_original_error(
    seeded_manager: DatabaseSessionManager,
) -> None:
    """If best-effort rollback raises SQLAlchemyError, the original exception still propagates cleanly."""
    errors_before = (
        REGISTRY.get_sample_value("supernote_db_session_errors_total") or 0.0
    )

    with pytest.raises(FileNotFound, match="still propagates"):
        async with seeded_manager.session() as session:
            session.rollback = AsyncMock(side_effect=SQLAlchemyError("broken conn"))  # type: ignore[method-assign]
            raise FileNotFound("still propagates")

    assert (
        REGISTRY.get_sample_value("supernote_db_session_errors_total") or 0.0
    ) == errors_before


async def test_write_session_issues_begin_immediate_on_sqlite(
    seeded_manager: DatabaseSessionManager,
) -> None:
    """write_session() emits BEGIN IMMEDIATE before user queries on SQLite."""
    statements: list[str] = []
    assert seeded_manager._engine is not None

    @event.listens_for(seeded_manager._engine.sync_engine, "before_cursor_execute")
    def _record_sql(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _parameters: Any,
        _context: Any,
        _executemany: bool,
    ) -> None:
        statements.append(statement)

    async with seeded_manager.write_session() as session:
        await session.execute(text("INSERT INTO items (name) VALUES ('immediate_row')"))
        await session.commit()

    assert statements[0] == "BEGIN IMMEDIATE"
    assert await _fetch_items(seeded_manager) == ["baseline", "immediate_row"]


@pytest.fixture
async def wal_counter_manager(
    tmp_path: Path,
) -> AsyncGenerator[DatabaseSessionManager]:
    """Provide a file-backed WAL DatabaseSessionManager with a counter row initialized to 0."""
    db_path = tmp_path / "wal_counter.db"
    manager = DatabaseSessionManager(f"sqlite+aiosqlite:///{db_path}")
    try:
        async with manager.session() as session:
            assert (
                await session.execute(text("PRAGMA journal_mode"))
            ).scalar() == "wal"
            await session.execute(
                text("CREATE TABLE counter (id INTEGER PRIMARY KEY, val INTEGER)")
            )
            await session.execute(text("INSERT INTO counter (id, val) VALUES (1, 0)"))
            await session.commit()
        yield manager
    finally:
        await manager.close()


async def test_write_session_serializes_concurrent_read_then_write_under_wal(
    wal_counter_manager: DatabaseSessionManager,
) -> None:
    """Concurrent read-then-write write_session() calls serialize cleanly under WAL."""

    async def increment_with_delay() -> int:
        async with wal_counter_manager.write_session() as session:
            current = (
                await session.execute(text("SELECT val FROM counter WHERE id = 1"))
            ).scalar_one()
            await asyncio.sleep(0.08)
            await session.execute(
                text("UPDATE counter SET val = :next_val WHERE id = 1"),
                {"next_val": current + 1},
            )
            await session.commit()
            return int(current)

    observed = await asyncio.gather(increment_with_delay(), increment_with_delay())

    async with wal_counter_manager.session() as session:
        final_val = (
            await session.execute(text("SELECT val FROM counter WHERE id = 1"))
        ).scalar_one()

    assert sorted(observed) == [0, 1]
    assert final_val == 2


async def test_write_session_concurrent_savepoint_read_then_write_avoids_sqlite_busy(
    wal_counter_manager: DatabaseSessionManager,
) -> None:
    """Nested savepoint read-then-write transactions serialize under write_session() without SQLITE_BUSY."""

    async def savepoint_increment() -> int:
        async with wal_counter_manager.write_session() as session:
            async with session.begin_nested():
                current = (
                    await session.execute(text("SELECT val FROM counter WHERE id = 1"))
                ).scalar_one()
                await asyncio.sleep(0.05)
                await session.execute(
                    text("UPDATE counter SET val = :next_val WHERE id = 1"),
                    {"next_val": current + 1},
                )
            await session.commit()
            return int(current)

    observed = await asyncio.gather(savepoint_increment(), savepoint_increment())

    async with wal_counter_manager.session() as session:
        final_val = (
            await session.execute(text("SELECT val FROM counter WHERE id = 1"))
        ).scalar_one()

    assert sorted(observed) == [0, 1]
    assert final_val == 2


async def test_write_session_commit_and_rollback_leave_no_dangling_locks(
    seeded_manager: DatabaseSessionManager,
) -> None:
    """Subsequent queries after commit or rollback inside write_session() work cleanly without dangling locks."""
    async with seeded_manager.write_session() as session:
        await session.execute(text("INSERT INTO items (name) VALUES ('first')"))
        await session.commit()
        count = (await session.execute(text("SELECT COUNT(*) FROM items"))).scalar_one()
        assert count == 2
        await session.execute(text("INSERT INTO items (name) VALUES ('second')"))
        await session.commit()

    async with seeded_manager.write_session() as session:
        await session.execute(text("INSERT INTO items (name) VALUES ('rolled_back')"))
        await session.rollback()
        count = (await session.execute(text("SELECT COUNT(*) FROM items"))).scalar_one()
        assert count == 3

    async with seeded_manager.write_session() as session:
        await session.execute(text("INSERT INTO items (name) VALUES ('after_unlock')"))
        await session.commit()

    assert await _fetch_items(seeded_manager) == [
        "after_unlock",
        "baseline",
        "first",
        "second",
    ]


async def test_write_session_skips_begin_immediate_for_non_sqlite(
    seeded_manager: DatabaseSessionManager,
) -> None:
    """Non-SQLite engines skip BEGIN IMMEDIATE and behave identically to session()."""
    statements: list[str] = []
    assert seeded_manager._engine is not None
    seeded_manager._is_sqlite = False

    @event.listens_for(seeded_manager._engine.sync_engine, "before_cursor_execute")
    def _record_sql(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _parameters: Any,
        _context: Any,
        _executemany: bool,
    ) -> None:
        statements.append(statement)

    async with seeded_manager.write_session() as session:
        await session.execute(text("INSERT INTO items (name) VALUES ('non_sqlite')"))
        await session.commit()

    assert "BEGIN IMMEDIATE" not in statements
    assert await _fetch_items(seeded_manager) == ["baseline", "non_sqlite"]


async def test_write_session_sqlalchemy_error_rolls_back_and_increments_metric(
    seeded_manager: DatabaseSessionManager,
) -> None:
    """SQLAlchemyError in write_session() rolls back, wraps in DatabaseError, and increments metric."""
    errors_before = (
        REGISTRY.get_sample_value("supernote_db_session_errors_total") or 0.0
    )

    with pytest.raises(DatabaseError):
        async with seeded_manager.write_session() as session:
            await session.execute(text("INSERT INTO items (name) VALUES ('sa_err')"))
            await session.execute(text("SELECT * FROM missing_table"))

    assert await _fetch_items(seeded_manager) == ["baseline"]
    assert (
        REGISTRY.get_sample_value("supernote_db_session_errors_total")
        == errors_before + 1.0
    )


async def test_write_session_non_db_error_rolls_back_without_incrementing_metric(
    seeded_manager: DatabaseSessionManager,
) -> None:
    """Non-DB errors in write_session() roll back without incrementing DB_SESSION_ERRORS_TOTAL."""
    errors_before = (
        REGISTRY.get_sample_value("supernote_db_session_errors_total") or 0.0
    )

    with pytest.raises(FileNotFound, match="abort write"):
        async with seeded_manager.write_session() as session:
            await session.execute(text("INSERT INTO items (name) VALUES ('aborted')"))
            raise FileNotFound("abort write")

    assert await _fetch_items(seeded_manager) == ["baseline"]
    assert (
        REGISTRY.get_sample_value("supernote_db_session_errors_total") or 0.0
    ) == errors_before


async def test_write_session_closed_manager_raises_database_error() -> None:
    """Calling write_session() on a closed manager raises DatabaseError."""
    manager = DatabaseSessionManager("sqlite+aiosqlite:///:memory:")
    await manager.close()

    with pytest.raises(DatabaseError, match="DatabaseSessionManager has been closed"):
        async with manager.write_session():
            pass

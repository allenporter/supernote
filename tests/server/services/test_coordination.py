import asyncio
from collections.abc import AsyncGenerator
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import select

from supernote.server.db.models.kv import KeyValueDO
from supernote.server.db.session import DatabaseSessionManager
from supernote.server.services.coordination import SqliteCoordinationService


@pytest.fixture
async def file_coordination_service(
    tmp_path: Path,
) -> AsyncGenerator[SqliteCoordinationService]:
    """Create a file-backed SQLite coordination service for true concurrent tests."""
    db_path = tmp_path / "coordination.db"
    manager = DatabaseSessionManager(f"sqlite+aiosqlite:///{db_path}")
    await manager.create_all_tables()

    service = SqliteCoordinationService(manager)
    yield service
    await manager.close()


async def test_key_expiry_and_readonly_get(
    coordination_service: SqliteCoordinationService,
) -> None:
    """Verify get_value enforces exact expiry boundaries without mutating expired rows."""
    base_ts = 1_704_110_400.0
    with patch("time.time", return_value=base_ts):
        await coordination_service.set_value("foo", "bar", ttl=15)
        assert await coordination_service.get_value("foo") == "bar"

    with patch("time.time", return_value=base_ts + 15.0):
        assert await coordination_service.get_value("foo") == "bar"

    with patch("time.time", return_value=base_ts + 16.0):
        assert await coordination_service.get_value("foo") is None

    async with coordination_service._session_manager.session() as session:
        result = await session.execute(
            select(KeyValueDO.key).where(KeyValueDO.key == "foo")
        )
        assert result.scalar_one_or_none() == "foo"


async def test_set_value_concurrent_upserts(
    file_coordination_service: SqliteCoordinationService,
) -> None:
    """Verify concurrent set_value upserts on the same key never raise IntegrityError."""
    values = [f"v-{i}" for i in range(20)]
    await asyncio.gather(
        *[
            file_coordination_service.set_value("shared:key", value, ttl=60)
            for value in values
        ]
    )

    stored = await file_coordination_service.get_value("shared:key")
    assert stored in values


async def test_set_value_does_not_globally_prune_unrelated_keys(
    coordination_service: SqliteCoordinationService,
) -> None:
    """Verify set_value performs a targeted upsert without deleting unrelated expired rows."""
    base_ts = 1_704_110_400.0
    with patch("time.time", return_value=base_ts):
        await coordination_service.set_value("abandoned:1", "v1", ttl=10)
        await coordination_service.set_value("active:1", "v2", ttl=100)

    with patch("time.time", return_value=base_ts + 20.0):
        await coordination_service.set_value("active:2", "v3", ttl=100)
        assert await coordination_service.get_value("abandoned:1") is None

    async with coordination_service._session_manager.session() as session:
        result = await session.execute(select(KeyValueDO.key))
        keys = set(result.scalars().all())

    assert keys >= {"abandoned:1", "active:1", "active:2"}


async def test_increment(coordination_service: SqliteCoordinationService) -> None:
    key = "incr:test"

    assert await coordination_service.increment(key, 1, ttl=60) == 1
    assert await coordination_service.get_value(key) == "1"
    assert await coordination_service.increment(key, 1) == 2
    assert await coordination_service.increment(key, 10) == 12


async def test_increment_preserves_active_ttl_and_resets_expired(
    coordination_service: SqliteCoordinationService,
) -> None:
    """Verify increment preserves fixed-window TTL while active and resets after expiry."""
    key = "incr:window"
    base_ts = 1_704_110_400.0

    with patch("time.time", return_value=base_ts):
        assert await coordination_service.increment(key, 1, ttl=60) == 1

    with patch("time.time", return_value=base_ts + 30.0):
        assert await coordination_service.increment(key, 2, ttl=60) == 3

    async with coordination_service._session_manager.session() as session:
        expiry = (
            await session.execute(
                select(KeyValueDO.expiry).where(KeyValueDO.key == key)
            )
        ).scalar_one()
    assert expiry == base_ts + 60.0

    with patch("time.time", return_value=base_ts + 61.0):
        assert await coordination_service.increment(key, 5, ttl=120) == 5

    async with coordination_service._session_manager.session() as session:
        expiry = (
            await session.execute(
                select(KeyValueDO.expiry).where(KeyValueDO.key == key)
            )
        ).scalar_one()
    assert expiry == base_ts + 181.0


async def test_delete_by_prefix(
    coordination_service: SqliteCoordinationService,
) -> None:
    await coordination_service.set_value("session:1:EQ1:tok1", "v1", ttl=60)
    await coordination_service.set_value("session:1:EQ2:tok2", "v2", ttl=60)
    await coordination_service.set_value("session:2:EQ1:tok3", "v3", ttl=60)

    await coordination_service.delete_by_prefix("")
    assert await coordination_service.get_value("session:1:EQ1:tok1") == "v1"

    await coordination_service.delete_by_prefix("session:1:EQ1:")
    assert await coordination_service.get_value("session:1:EQ1:tok1") is None
    assert await coordination_service.get_value("session:1:EQ2:tok2") == "v2"
    assert await coordination_service.get_value("session:2:EQ1:tok3") == "v3"

    await coordination_service.delete_by_prefix("session:1:")
    assert await coordination_service.get_value("session:1:EQ2:tok2") is None
    assert await coordination_service.get_value("session:2:EQ1:tok3") == "v3"


async def test_pop_value_atomic_and_expiry(
    coordination_service: SqliteCoordinationService,
) -> None:
    """Verify pop_value atomically consumes a key once and respects TTL expiry."""
    assert await coordination_service.pop_value("missing") is None

    await coordination_service.set_value("nonce:1", "secret", ttl=60)
    results = await asyncio.gather(
        *[coordination_service.pop_value("nonce:1") for _ in range(10)]
    )
    assert results.count("secret") == 1
    assert results.count(None) == 9
    assert await coordination_service.get_value("nonce:1") is None

    base_ts = 1_704_110_400.0
    with patch("time.time", return_value=base_ts):
        await coordination_service.set_value("nonce:expired", "old", ttl=10)

    with patch("time.time", return_value=base_ts + 15.0):
        assert await coordination_service.pop_value("nonce:expired") is None


async def test_get_values_by_prefix_filters_escapes_and_readonly_expiry(
    coordination_service: SqliteCoordinationService,
) -> None:
    """Verify get_values_by_prefix filters expired keys in SQL without writing."""
    base_ts = 1_704_110_400.0
    with patch("time.time", return_value=base_ts):
        await coordination_service.set_value("component_config:ai", '{"a":1}', ttl=100)
        await coordination_service.set_value("component_config:mcp", '{"b":2}', ttl=10)
        await coordination_service.set_value("componentXconfig:other", "x", ttl=100)
        await coordination_service.set_value("other:key", "y", ttl=100)

        assert await coordination_service.get_values_by_prefix("") == {}
        assert await coordination_service.get_values_by_prefix("component_config:") == {
            "component_config:ai": '{"a":1}',
            "component_config:mcp": '{"b":2}',
        }

    with patch("time.time", return_value=base_ts + 20.0):
        assert await coordination_service.get_values_by_prefix("component_config:") == {
            "component_config:ai": '{"a":1}',
        }

    async with coordination_service._session_manager.session() as session:
        result = await session.execute(select(KeyValueDO.key))
        keys = set(result.scalars().all())
    assert "component_config:mcp" in keys


async def test_acquire_lock_mutual_exclusion(
    coordination_service: SqliteCoordinationService,
) -> None:
    """Verify an active lock blocks other owners without overwriting ownership."""
    assert (
        await coordination_service.acquire_lock("lock:sync:1", "dev-a", ttl=60) is True
    )
    assert (
        await coordination_service.acquire_lock("lock:sync:1", "dev-b", ttl=60) is False
    )
    assert await coordination_service.get_value("lock:sync:1") == "dev-a"


async def test_acquire_lock_same_owner_reentry_renews_ttl(
    coordination_service: SqliteCoordinationService,
) -> None:
    """Verify the current lock owner can re-enter and extend the lock TTL."""
    base_ts = 1_704_110_400.0
    with patch("time.time", return_value=base_ts):
        assert (
            await coordination_service.acquire_lock("lock:sync:2", "dev-a", ttl=10)
            is True
        )

    with patch("time.time", return_value=base_ts + 8.0):
        assert (
            await coordination_service.acquire_lock("lock:sync:2", "dev-a", ttl=60)
            is True
        )

    with patch("time.time", return_value=base_ts + 20.0):
        assert await coordination_service.get_value("lock:sync:2") == "dev-a"
        assert (
            await coordination_service.acquire_lock("lock:sync:2", "dev-b", ttl=60)
            is False
        )


async def test_acquire_lock_after_expiry(
    coordination_service: SqliteCoordinationService,
) -> None:
    """Verify another owner can acquire a lock only strictly after TTL expiry."""
    base_ts = 1_704_110_400.0
    with patch("time.time", return_value=base_ts):
        assert (
            await coordination_service.acquire_lock("lock:sync:3", "dev-a", ttl=10)
            is True
        )

    with patch("time.time", return_value=base_ts + 10.0):
        assert (
            await coordination_service.acquire_lock("lock:sync:3", "dev-b", ttl=60)
            is False
        )

    with patch("time.time", return_value=base_ts + 10.1):
        assert (
            await coordination_service.acquire_lock("lock:sync:3", "dev-b", ttl=60)
            is True
        )
        assert await coordination_service.get_value("lock:sync:3") == "dev-b"


async def test_release_lock_owner_check(
    coordination_service: SqliteCoordinationService,
) -> None:
    """Verify release_lock deletes the lock only when called by the current owner."""
    assert await coordination_service.release_lock("lock:missing", "dev-a") is False

    assert (
        await coordination_service.acquire_lock("lock:sync:4", "dev-a", ttl=60) is True
    )
    assert await coordination_service.release_lock("lock:sync:4", "dev-b") is False
    assert await coordination_service.get_value("lock:sync:4") == "dev-a"

    assert await coordination_service.release_lock("lock:sync:4", "dev-a") is True
    assert await coordination_service.get_value("lock:sync:4") is None
    assert await coordination_service.release_lock("lock:sync:4", "dev-a") is False


async def test_acquire_lock_concurrent_race_single_winner(
    file_coordination_service: SqliteCoordinationService,
) -> None:
    """Verify concurrent acquire_lock attempts allow exactly one owner to win."""
    owners = [f"dev-{i}" for i in range(15)]
    results = await asyncio.gather(
        *[
            file_coordination_service.acquire_lock("lock:race", owner, ttl=60)
            for owner in owners
        ]
    )

    winners = [owner for owner, won in zip(owners, results, strict=True) if won]
    assert len(winners) == 1
    assert await file_coordination_service.get_value("lock:race") == winners[0]

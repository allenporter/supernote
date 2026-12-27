"""Distributed lock and TTL key-value coordination service backed by SQLite.

Defines `CoordinationService` and `SqliteCoordinationService`, which persist
expiring key-value pairs in `supernote.server.db.models.kv.KeyValueDO`. Used across
the server for stateful JWT session tokens (`supernote.server.services.user.UserService`),
OAuth 2.1 authorization codes and tokens (`supernote.server.components.oauth.provider`), single-use
signed URL nonces (`supernote.server.utils.url_signer.UrlSigner`), rate limiting
(`supernote.server.utils.rate_limit.RateLimiter`), and queue pause state.
"""

import time
from abc import ABC, abstractmethod

from sqlalchemy import delete, select, text

from supernote.server.db.models.kv import KeyValueDO
from supernote.server.db.session import DatabaseSessionManager

DEFAULT_TTL = 31536000  # 1 year in seconds


class CoordinationService(ABC):
    """Interface for distributed locks and key-value state (tokens).

    This acts as a "redis-like" architecture for handling:
    1. Distributed Locks (prevent concurrent syncs).
    2. Session Tokens (Stateful JWT validity).
    """

    @abstractmethod
    async def set_value(self, key: str, value: str, ttl: int | None = None) -> None:
        """Set a key-value pair with optional TTL."""

    @abstractmethod
    async def get_value(self, key: str) -> str | None:
        """Get a value by key."""

    @abstractmethod
    async def get_values_by_prefix(self, prefix: str) -> dict[str, str]:
        """Get all non-expired key-value pairs starting with the given prefix."""

    @abstractmethod
    async def delete_value(self, key: str) -> None:
        """Delete a key."""

    @abstractmethod
    async def delete_by_prefix(self, prefix: str) -> None:
        """Delete all keys starting with the given prefix."""

    @abstractmethod
    async def pop_value(self, key: str) -> str | None:
        """Get and delete a value atomically (if possible) or sequentially."""

    @abstractmethod
    async def increment(self, key: str, amount: int = 1, ttl: int | None = None) -> int:
        """Atomically increment a value. Returns new value."""

    @abstractmethod
    async def acquire_lock(self, key: str, owner: str, ttl: int) -> bool:
        """Atomically acquire or renew a lock if unowned, expired, or held by owner."""

    @abstractmethod
    async def release_lock(self, key: str, owner: str) -> bool:
        """Atomically release a lock only if currently held by owner."""


class SqliteCoordinationService(CoordinationService):
    """SQLite-backed implementation for distributed locks and key-value state."""

    def __init__(self, session_manager: DatabaseSessionManager) -> None:
        self._session_manager = session_manager

    async def set_value(self, key: str, value: str, ttl: int | None = None) -> None:
        """Set a key-value pair with optional TTL."""
        now = time.time()
        expiry = now + (ttl if ttl else DEFAULT_TTL)
        async with self._session_manager.session() as session:
            sql = text("""
                INSERT INTO key_values (key, value, expiry)
                VALUES (:key, :value, :expiry)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    expiry = excluded.expiry
            """)
            await session.execute(sql, {"key": key, "value": value, "expiry": expiry})
            await session.commit()

    async def get_value(self, key: str) -> str | None:
        """Get a value by key."""
        now = time.time()
        async with self._session_manager.session() as session:
            stmt = select(KeyValueDO.value).where(
                KeyValueDO.key == key,
                KeyValueDO.expiry >= now,
            )
            result = await session.execute(stmt)
            return result.scalar_one_or_none()

    async def get_values_by_prefix(self, prefix: str) -> dict[str, str]:
        """Get all non-expired key-value pairs starting with the given prefix."""
        if not prefix:
            return {}
        now = time.time()
        async with self._session_manager.session() as session:
            stmt = select(KeyValueDO.key, KeyValueDO.value).where(
                KeyValueDO.key.startswith(prefix, autoescape=True),
                KeyValueDO.expiry >= now,
            )
            result = await session.execute(stmt)
            return {key: value for key, value in result.all()}

    async def delete_value(self, key: str) -> None:
        """Delete a key."""
        async with self._session_manager.session() as session:
            stmt = delete(KeyValueDO).where(KeyValueDO.key == key)
            await session.execute(stmt)
            await session.commit()

    async def delete_by_prefix(self, prefix: str) -> None:
        """Delete all keys starting with the given prefix."""
        if not prefix:
            return
        async with self._session_manager.session() as session:
            stmt = delete(KeyValueDO).where(
                KeyValueDO.key.startswith(prefix, autoescape=True)
            )
            await session.execute(stmt)
            await session.commit()

    async def pop_value(self, key: str) -> str | None:
        """Get and delete a value atomically."""
        async with self._session_manager.session() as session:
            stmt = (
                delete(KeyValueDO)
                .where(KeyValueDO.key == key)
                .returning(KeyValueDO.value, KeyValueDO.expiry)
            )
            result = await session.execute(stmt)
            row = result.first()
            await session.commit()

            if not row:
                return None

            value, expiry = row
            if time.time() > expiry:
                return None
            return str(value)

    async def increment(self, key: str, amount: int = 1, ttl: int | None = None) -> int:
        """Atomically increment a value. Returns the new value.

        If key does not exist or is expired, it is set to `amount` with a fresh TTL.
        If key exists and is active, its value is incremented without extending TTL.
        """
        now = time.time()
        expiry = now + (ttl if ttl else DEFAULT_TTL)
        async with self._session_manager.session() as session:
            # DB stores value as String. Cast to integer for math, then back to text.
            # On conflict, reset value and expiry if expired; otherwise preserve fixed-window TTL.
            sql = text("""
                INSERT INTO key_values (key, value, expiry)
                VALUES (:key, :initial_val, :expiry)
                ON CONFLICT(key) DO UPDATE SET
                    value = CASE
                        WHEN key_values.expiry < :now THEN :initial_val
                        ELSE CAST(CAST(value AS INTEGER) + :amount AS TEXT)
                    END,
                    expiry = CASE
                        WHEN key_values.expiry < :now THEN :expiry
                        ELSE key_values.expiry
                    END
                RETURNING value
            """)
            result = await session.execute(
                sql,
                {
                    "key": key,
                    "initial_val": str(amount),
                    "expiry": expiry,
                    "amount": amount,
                    "now": now,
                },
            )
            row = result.first()
            await session.commit()

            if row:
                return int(row[0])
            return amount  # Should not happen with RETURNING

    async def acquire_lock(self, key: str, owner: str, ttl: int) -> bool:
        """Atomically acquire or renew a lock if unowned, expired, or held by owner."""
        now = time.time()
        expiry = now + ttl
        async with self._session_manager.session() as session:
            sql = text("""
                INSERT INTO key_values (key, value, expiry)
                VALUES (:key, :owner, :expiry)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    expiry = excluded.expiry
                WHERE key_values.expiry < :now OR key_values.value = :owner
                RETURNING value
            """)
            result = await session.execute(
                sql,
                {"key": key, "owner": owner, "expiry": expiry, "now": now},
            )
            row = result.first()
            await session.commit()
            return row is not None

    async def release_lock(self, key: str, owner: str) -> bool:
        """Atomically release a lock only if currently held by owner."""
        async with self._session_manager.session() as session:
            sql = text("""
                DELETE FROM key_values
                WHERE key = :key AND value = :owner
                RETURNING key
            """)
            result = await session.execute(sql, {"key": key, "owner": owner})
            row = result.first()
            await session.commit()
            return row is not None

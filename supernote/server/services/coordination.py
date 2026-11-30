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


class SqliteCoordinationService(CoordinationService):
    """SQLite-backed implementation for distributed locks and key-value state."""

    def __init__(self, session_manager: DatabaseSessionManager) -> None:
        self._session_manager = session_manager

    async def set_value(self, key: str, value: str, ttl: int | None = None) -> None:
        """Set a key-value pair with optional TTL."""
        async with self._session_manager.session() as session:
            now = time.time()
            expiry = now + (ttl if ttl else DEFAULT_TTL)

            await session.execute(delete(KeyValueDO).where(KeyValueDO.expiry < now))

            # Upsert
            stmt = select(KeyValueDO).where(KeyValueDO.key == key)
            result = await session.execute(stmt)
            existing = result.scalar_one_or_none()

            if existing:
                existing.value = value
                existing.expiry = expiry
            else:
                new_kv = KeyValueDO(key=key, value=value, expiry=expiry)
                session.add(new_kv)

            await session.commit()

    async def get_value(self, key: str) -> str | None:
        """Get a value by key."""
        async with self._session_manager.session() as session:
            stmt = select(KeyValueDO).where(KeyValueDO.key == key)
            result = await session.execute(stmt)
            kv = result.scalar_one_or_none()

            if not kv:
                return None

            if time.time() > kv.expiry:
                # Lazy delete
                await session.execute(delete(KeyValueDO).where(KeyValueDO.key == key))
                await session.commit()
                return None

            return kv.value

    async def get_values_by_prefix(self, prefix: str) -> dict[str, str]:
        """Get all non-expired key-value pairs starting with the given prefix."""
        if not prefix:
            return {}
        async with self._session_manager.session() as session:
            stmt = select(KeyValueDO.key, KeyValueDO.value, KeyValueDO.expiry).where(
                KeyValueDO.key.startswith(prefix, autoescape=True)
            )
            result = await session.execute(stmt)
            rows = result.all()

            now = time.time()
            active: dict[str, str] = {}
            expired_keys: list[str] = []
            for key, value, expiry in rows:
                if now > expiry:
                    expired_keys.append(key)
                else:
                    active[key] = value

            if expired_keys:
                await session.execute(
                    delete(KeyValueDO).where(KeyValueDO.key.in_(expired_keys))
                )
                await session.commit()

            return active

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

        If key does not exist, it is created with value `amount`.
        If key exists, its value is incremented.
        TTL is effective only if a new key is created.
        """
        async with self._session_manager.session() as session:
            now = time.time()
            expiry = now + (ttl if ttl else DEFAULT_TTL)

            # 1. Cleanup expired key if any (enforce fresh start if expired)
            stmt_del_expired = (
                delete(KeyValueDO)
                .where(KeyValueDO.key == key)
                .where(KeyValueDO.expiry < now)
            )
            await session.execute(stmt_del_expired)

            # 2. Upsert with RETURNING
            # DB stores value as String. We cast to int for math, then back to string.
            # On Conflict (key exists), we update value. We DO NOT update expiry (Redis behavior).

            sql = text("""
                INSERT INTO key_values (key, value, expiry)
                VALUES (:key, :initial_val, :expiry)
                ON CONFLICT(key) DO UPDATE SET
                    value = CAST(CAST(value AS INTEGER) + :amount AS TEXT)
                RETURNING value
            """)

            result = await session.execute(
                sql,
                {
                    "key": key,
                    "initial_val": str(amount),
                    "expiry": expiry,
                    "amount": amount,
                },
            )
            row = result.first()
            await session.commit()

            if row:
                return int(row[0])
            return amount  # Should not happen with RETURNING

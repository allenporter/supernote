"""Static Bearer API key persistence and verification (`ApiKeyService`).

Owns the `ApiKeyDO` table lifecycle: minting `sn_...` API keys, listing and
revoking per-user keys, purging keys on account deletion, and verifying API
keys into `SessionState`.

Provides `API_KEY_SERVICE_KEY`, `ApiKeyService`, and API key validation/cap
constants.
"""

from __future__ import annotations

import hashlib
import re
import secrets
import time

from aiohttp import web
from sqlalchemy import delete, func, select

from supernote.models.extended import ApiKeyVO
from supernote.server.db.models.api_key import ApiKeyDO
from supernote.server.db.models.user import UserDO
from supernote.server.db.session import DatabaseSessionManager
from supernote.server.services.user import AuthMethod, SessionState

__all__ = [
    "API_KEY_LAST_USED_TOUCH_INTERVAL_SECONDS",
    "API_KEY_PREFIX",
    "API_KEY_SERVICE_KEY",
    "MAX_API_KEYS_PER_USER",
    "MAX_API_KEY_NAME_LENGTH",
    "ApiKeyService",
]

API_KEY_PREFIX = "sn_"
MAX_API_KEY_NAME_LENGTH = 100
MAX_API_KEYS_PER_USER = 50
API_KEY_LAST_USED_TOUCH_INTERVAL_SECONDS = 60
_API_KEY_TOKEN_RE = re.compile(r"^sn_[0-9a-fA-F]{32}$")


class ApiKeyService:
    """SQLite-backed service for static `sn_...` Bearer API keys."""

    def __init__(self, session_manager: DatabaseSessionManager) -> None:
        self._session_manager = session_manager

    async def create_key(
        self,
        user_id: int,
        name: str,
        expires_at: int | None = None,
    ) -> tuple[str, ApiKeyVO]:
        """Generate and store a new static Bearer API key for an active user.

        Returns `(raw_token, ApiKeyVO)`. The raw token is only returned once on creation.
        """
        cleaned_name = name.strip()
        if not cleaned_name:
            raise ValueError("Key name cannot be empty")
        if len(cleaned_name) > MAX_API_KEY_NAME_LENGTH:
            raise ValueError(
                f"Key name cannot exceed {MAX_API_KEY_NAME_LENGTH} characters"
            )
        if not cleaned_name.isprintable():
            raise ValueError("Key name cannot contain control characters")

        now = int(time.time())
        if expires_at is not None and expires_at <= now:
            raise ValueError("Expiration time must be in the future")

        raw_token = f"{API_KEY_PREFIX}{secrets.token_hex(16)}"
        key_id = secrets.token_hex(8)
        sha256_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
        key_prefix = f"{raw_token[:11]}..."

        async with self._session_manager.session() as session:
            user = (
                await session.execute(select(UserDO).where(UserDO.id == user_id))
            ).scalar_one_or_none()
            if not user or not user.is_active:
                raise ValueError(f"Active user {user_id} not found")

            key_count = (
                await session.execute(
                    select(func.count())
                    .select_from(ApiKeyDO)
                    .where(ApiKeyDO.user_id == user_id)
                )
            ).scalar() or 0
            if key_count >= MAX_API_KEYS_PER_USER:
                raise ValueError(
                    f"Maximum of {MAX_API_KEYS_PER_USER} API keys per user reached"
                )

            session.add(
                ApiKeyDO(
                    user_id=user_id,
                    id=key_id,
                    name=cleaned_name,
                    key_prefix=key_prefix,
                    sha256_hash=sha256_hash,
                    created_at=now,
                    last_used_at=None,
                    expires_at=expires_at,
                )
            )
            await session.commit()

        vo = ApiKeyVO(
            id=key_id,
            name=cleaned_name,
            key_prefix=key_prefix,
            created_at=now,
            last_used_at=None,
            expires_at=expires_at,
        )
        return raw_token, vo

    async def list_keys(self, user_id: int) -> list[ApiKeyVO]:
        """List all active static Bearer API keys for a user."""
        async with self._session_manager.session() as session:
            stmt = (
                select(ApiKeyDO)
                .where(ApiKeyDO.user_id == user_id)
                .order_by(ApiKeyDO.created_at.asc(), ApiKeyDO.id.asc())
            )
            rows = (await session.execute(stmt)).scalars().all()
            return [
                ApiKeyVO(
                    id=row.id,
                    name=row.name,
                    key_prefix=row.key_prefix,
                    created_at=row.created_at,
                    last_used_at=row.last_used_at,
                    expires_at=row.expires_at,
                )
                for row in rows
            ]

    async def revoke_key(self, user_id: int, key_id: str) -> bool:
        """Revoke an active static Bearer API key belonging to `user_id`."""
        async with self._session_manager.session() as session:
            row = (
                await session.execute(
                    select(ApiKeyDO).where(
                        ApiKeyDO.user_id == user_id,
                        ApiKeyDO.id == key_id,
                    )
                )
            ).scalar_one_or_none()
            if not row:
                return False
            await session.delete(row)
            await session.commit()
            return True

    async def revoke_user_keys(self, user_id: int) -> None:
        """Delete all API keys belonging to ``user_id``."""
        async with self._session_manager.session() as session:
            await session.execute(delete(ApiKeyDO).where(ApiKeyDO.user_id == user_id))
            await session.commit()

    async def verify_key(self, token: str) -> SessionState | None:
        """Verify a static `sn_...` Bearer API key against its SHA-256 digest and active user record."""
        if not token or not _API_KEY_TOKEN_RE.match(token):
            return None

        sha256_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        now = int(time.time())

        async with self._session_manager.session() as session:
            stmt = (
                select(ApiKeyDO, UserDO)
                .join(UserDO, ApiKeyDO.user_id == UserDO.id)
                .where(ApiKeyDO.sha256_hash == sha256_hash)
            )
            row = (await session.execute(stmt)).one_or_none()
            if not row:
                return None

            record, user = row
            if not user.is_active:
                return None
            if record.expires_at is not None and record.expires_at <= now:
                return None

            created_at = record.created_at
            expires_at = record.expires_at
            key_id = record.id
            email = user.email
            user_id = user.id
            if (
                record.last_used_at is None
                or (now - record.last_used_at)
                >= API_KEY_LAST_USED_TOUCH_INTERVAL_SECONDS
            ):
                record.last_used_at = now
                await session.commit()

        return SessionState(
            token=token,
            email=email,
            user_id=user_id,
            equipment_no=None,
            created_at=float(created_at),
            last_active_at=float(now),
            expires_at=expires_at,
            auth_method=AuthMethod.API_KEY,
            actor_id=key_id,
        )


API_KEY_SERVICE_KEY: web.AppKey[ApiKeyService] = web.AppKey("api_key_service")
"""Typed `AppKey` exposing the active `ApiKeyService` on `core.app`."""

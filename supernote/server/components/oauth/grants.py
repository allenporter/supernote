"""OAuth 2.1 grant persistence and access/refresh token verification (`OAuthGrantStore`).

Owns the `OAuthGrantDO` table lifecycle: minting access + refresh tokens,
rotating access tokens on refresh, RFC 7009 token revocation, per-user grant
listing/revocation, and verifying OAuth Bearer access tokens into `SessionState`.

Provides `OAUTH_GRANT_STORE_KEY`, `OAuthGrantStore`, `OAuthTokenGrant`, and
OAuth token TTL/cap constants.
"""

from __future__ import annotations

import hashlib
import secrets
import time
from dataclasses import dataclass
from typing import Any, cast

from aiohttp import web
from sqlalchemy import CursorResult, delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute
from sqlalchemy.sql.elements import ColumnElement

from supernote.models.extended import OAuthGrantVO
from supernote.server.db.models.oauth_grant import OAuthGrantDO
from supernote.server.db.models.user import UserDO
from supernote.server.db.session import DatabaseSessionManager
from supernote.server.services.user import AuthMethod, SessionState

__all__ = [
    "MAX_OAUTH_GRANTS_PER_USER",
    "MAX_OAUTH_TOKEN_LENGTH",
    "OAUTH_ACCESS_TOKEN_TTL_SECONDS",
    "OAUTH_GRANT_STORE_KEY",
    "OAUTH_LAST_USED_TOUCH_INTERVAL_SECONDS",
    "OAUTH_REFRESH_TOKEN_TTL_SECONDS",
    "OAuthGrantStore",
    "OAuthTokenGrant",
]

MAX_OAUTH_TOKEN_LENGTH = 4096
OAUTH_ACCESS_TOKEN_TTL_SECONDS = 3600
OAUTH_REFRESH_TOKEN_TTL_SECONDS = 86400 * 30
MAX_OAUTH_GRANTS_PER_USER = 50
OAUTH_LAST_USED_TOUCH_INTERVAL_SECONDS = 60


@dataclass(frozen=True)
class OAuthTokenGrant:
    """A verified OAuth token: the grant it was issued under and what it allows."""

    user_id: int
    email: str
    client_id: str
    scopes: list[str]
    expires_at: int
    """When this token expires."""


def _sha256(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _token_grant(grant: OAuthGrantDO, email: str, expires_at: int) -> OAuthTokenGrant:
    return OAuthTokenGrant(
        user_id=grant.user_id,
        email=email,
        client_id=grant.client_id,
        scopes=grant.scopes.split(),
        expires_at=expires_at,
    )


async def _live_oauth_grant(
    session: AsyncSession,
    column: InstrumentedAttribute[str | None] | InstrumentedAttribute[str],
    token: str,
    now: int,
    *conditions: ColumnElement[bool],
) -> tuple[OAuthGrantDO, str] | None:
    """Return the unexpired grant whose `column` digest matches `token`, and its active user's email."""
    if not token or len(token) > MAX_OAUTH_TOKEN_LENGTH:
        return None
    row = (
        await session.execute(
            select(OAuthGrantDO, UserDO.email)
            .join(UserDO, OAuthGrantDO.user_id == UserDO.id)
            .where(
                column == _sha256(token),
                OAuthGrantDO.expires_at > now,
                UserDO.is_active.is_(True),
                *conditions,
            )
        )
    ).one_or_none()
    return (row[0], row[1]) if row else None


class OAuthGrantStore:
    """SQLite-backed store for OAuth 2.1 client grants and Bearer tokens."""

    def __init__(self, session_manager: DatabaseSessionManager) -> None:
        self._session_manager = session_manager

    async def create_grant(
        self, user_id: int, client_id: str, scopes: list[str]
    ) -> tuple[str, str]:
        """Record an approved OAuth authorization; return `(access_token, refresh_token)`.

        The user's expired grants are pruned here, and past `MAX_OAUTH_GRANTS_PER_USER`
        the oldest are evicted, so a client repeating the handshake cannot grow the
        table. It is a soft bound: two exchanges racing can each leave one extra.
        """
        access_token = secrets.token_urlsafe(32)
        refresh_token = secrets.token_urlsafe(32)
        now = int(time.time())
        async with self._session_manager.session() as session:
            await session.execute(
                delete(OAuthGrantDO).where(
                    OAuthGrantDO.user_id == user_id, OAuthGrantDO.expires_at <= now
                )
            )
            newest_first = (
                await session.scalars(
                    select(OAuthGrantDO.id)
                    .where(OAuthGrantDO.user_id == user_id)
                    .order_by(OAuthGrantDO.created_at.desc(), OAuthGrantDO.id)
                )
            ).all()
            if evict := newest_first[MAX_OAUTH_GRANTS_PER_USER - 1 :]:
                await session.execute(
                    delete(OAuthGrantDO).where(
                        OAuthGrantDO.user_id == user_id, OAuthGrantDO.id.in_(evict)
                    )
                )
            session.add(
                OAuthGrantDO(
                    user_id=user_id,
                    id=secrets.token_hex(8),
                    client_id=client_id,
                    scopes=" ".join(scopes),
                    access_token_hash=_sha256(access_token),
                    access_expires_at=now + OAUTH_ACCESS_TOKEN_TTL_SECONDS,
                    refresh_token_hash=_sha256(refresh_token),
                    created_at=now,
                    expires_at=now + OAUTH_REFRESH_TOKEN_TTL_SECONDS,
                )
            )
            await session.commit()
        return access_token, refresh_token

    async def refresh_grant(self, refresh_token: str) -> str | None:
        """Issue a new access token for the grant `refresh_token` belongs to.

        The previous access token stops working. Returns None if the grant is gone.
        """
        access_token = secrets.token_urlsafe(32)
        now = int(time.time())
        async with self._session_manager.session() as session:
            found = await _live_oauth_grant(
                session, OAuthGrantDO.refresh_token_hash, refresh_token, now
            )
            if found is None:
                return None
            grant, _ = found
            # A single conditional UPDATE, so a revoke landing between the read
            # and the write yields None rather than a stale-row error.
            result = cast(
                CursorResult[Any],
                await session.execute(
                    update(OAuthGrantDO)
                    .where(
                        OAuthGrantDO.user_id == grant.user_id,
                        OAuthGrantDO.id == grant.id,
                        OAuthGrantDO.refresh_token_hash == grant.refresh_token_hash,
                    )
                    .values(
                        access_token_hash=_sha256(access_token),
                        access_expires_at=now + OAUTH_ACCESS_TOKEN_TTL_SECONDS,
                    )
                ),
            )
            await session.commit()
        return access_token if result.rowcount else None

    async def load_refresh_token(self, token: str) -> OAuthTokenGrant | None:
        """Resolve an OAuth refresh token to its live grant."""
        async with self._session_manager.session() as session:
            found = await _live_oauth_grant(
                session, OAuthGrantDO.refresh_token_hash, token, int(time.time())
            )
            if found is None:
                return None
            grant, email = found
            return _token_grant(grant, email, grant.expires_at)

    async def load_access_token(self, token: str) -> OAuthTokenGrant | None:
        """Resolve an OAuth access token to its live grant, recording the use."""
        now = int(time.time())
        async with self._session_manager.session() as session:
            found = await _live_oauth_grant(
                session,
                OAuthGrantDO.access_token_hash,
                token,
                now,
                OAuthGrantDO.access_expires_at > now,
            )
            if found is None:
                return None
            grant, email = found
            result = _token_grant(grant, email, grant.access_expires_at or now)
            if (
                grant.last_used_at is None
                or now - grant.last_used_at >= OAUTH_LAST_USED_TOUCH_INTERVAL_SECONDS
            ):
                await session.execute(
                    update(OAuthGrantDO)
                    .where(
                        OAuthGrantDO.user_id == grant.user_id,
                        OAuthGrantDO.id == grant.id,
                    )
                    .values(last_used_at=now)
                )
                await session.commit()
        return result

    async def revoke_token(self, token: str) -> None:
        """RFC 7009 revocation: a refresh token ends its grant, an access token only itself."""
        if not token or len(token) > MAX_OAUTH_TOKEN_LENGTH:
            return
        digest = _sha256(token)
        async with self._session_manager.session() as session:
            result = cast(
                CursorResult[Any],
                await session.execute(
                    delete(OAuthGrantDO).where(
                        OAuthGrantDO.refresh_token_hash == digest
                    )
                ),
            )
            if not result.rowcount:
                await session.execute(
                    update(OAuthGrantDO)
                    .where(OAuthGrantDO.access_token_hash == digest)
                    .values(access_token_hash=None, access_expires_at=None)
                )
            await session.commit()

    async def list_grants(self, user_id: int) -> list[OAuthGrantVO]:
        """List unexpired OAuth client grants for a user."""
        async with self._session_manager.session() as session:
            rows = await session.scalars(
                select(OAuthGrantDO)
                .where(
                    OAuthGrantDO.user_id == user_id,
                    OAuthGrantDO.expires_at > int(time.time()),
                )
                .order_by(OAuthGrantDO.created_at, OAuthGrantDO.id)
            )
            return [
                OAuthGrantVO(
                    id=row.id,
                    client_id=row.client_id,
                    scopes=row.scopes.split(),
                    created_at=row.created_at,
                    expires_at=row.expires_at,
                    last_used_at=row.last_used_at,
                )
                for row in rows
            ]

    async def revoke_grant(self, user_id: int, grant_id: str) -> bool:
        """Delete a user's OAuth grant, invalidating its access and refresh tokens."""
        async with self._session_manager.session() as session:
            result = cast(
                CursorResult[Any],
                await session.execute(
                    delete(OAuthGrantDO).where(
                        OAuthGrantDO.user_id == user_id, OAuthGrantDO.id == grant_id
                    )
                ),
            )
            await session.commit()
        return bool(result.rowcount)

    async def revoke_user_grants(self, user_id: int) -> None:
        """Delete all OAuth grants belonging to ``user_id``."""
        async with self._session_manager.session() as session:
            await session.execute(
                delete(OAuthGrantDO).where(OAuthGrantDO.user_id == user_id)
            )
            await session.commit()

    async def verify_token(self, token: str) -> SessionState | None:
        """Verify an OAuth 2.1 Bearer access token against its live grant."""
        grant = await self.load_access_token(token)
        if grant is None:
            return None
        return SessionState(
            token=token,
            email=grant.email,
            user_id=grant.user_id,
            equipment_no=None,
            expires_at=grant.expires_at,
            auth_method=AuthMethod.OAUTH,
            actor_id=grant.client_id,
            scopes=list(grant.scopes),
        )


OAUTH_GRANT_STORE_KEY: web.AppKey[OAuthGrantStore] = web.AppKey("oauth_grant_store")
"""Typed `AppKey` exposing the active `OAuthGrantStore` on `core.app`."""

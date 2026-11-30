"""Unit tests for `OAuthGrantStore` grant persistence and token verification."""

from __future__ import annotations

import hashlib
import time

import pytest
from sqlalchemy import select, update

from supernote.models.extended import OAuthGrantVO
from supernote.models.user import UpdatePasswordDTO, UserRegisterDTO
from supernote.server.components.oauth.auth import OAuthAuthProvider
from supernote.server.components.oauth.grants import (
    MAX_OAUTH_GRANTS_PER_USER,
    OAuthGrantStore,
)
from supernote.server.db.models.oauth_grant import OAuthGrantDO
from supernote.server.db.models.user import UserDO
from supernote.server.db.session import DatabaseSessionManager
from supernote.server.services.user import AuthMethod, UserService


async def _oauth_user(user_service: UserService, email: str) -> int:
    pw_md5 = hashlib.md5(b"password123").hexdigest()
    user = await user_service.register(UserRegisterDTO(email=email, password=pw_md5))
    return user.id


async def test_verify_oauth_token_valid(
    user_service: UserService, oauth_grant_store: OAuthGrantStore
) -> None:
    """An access token from a grant authenticates as that grant's user and client."""
    user_id = await _oauth_user(user_service, "oauthuser@example.com")
    access, _ = await oauth_grant_store.create_grant(
        user_id, "https://client.example.com/", ["supernote:all"]
    )

    state = await oauth_grant_store.verify_token(access)

    assert state is not None
    assert state.email == "oauthuser@example.com"
    assert state.user_id == user_id
    assert state.equipment_no is None
    assert state.expires_at is not None and state.expires_at > time.time()
    assert state.auth_method == AuthMethod.OAUTH
    assert state.actor_id == "https://client.example.com/"
    assert state.is_api_key is False
    assert state.is_interactive_session is False


async def test_oauth_tokens_are_stored_only_as_digests(
    user_service: UserService,
    oauth_grant_store: OAuthGrantStore,
    session_manager: DatabaseSessionManager,
) -> None:
    user_id = await _oauth_user(user_service, "digest@example.com")
    access, refresh = await oauth_grant_store.create_grant(
        user_id, "https://client.example.com/", ["supernote:all"]
    )
    async with session_manager.session() as db:
        grant = (await db.execute(select(OAuthGrantDO))).scalar_one()
    assert grant.access_token_hash == hashlib.sha256(access.encode()).hexdigest()
    assert grant.refresh_token_hash == hashlib.sha256(refresh.encode()).hexdigest()


async def test_verify_oauth_token_rejects_expired_access_token(
    user_service: UserService,
    oauth_grant_store: OAuthGrantStore,
    session_manager: DatabaseSessionManager,
) -> None:
    user_id = await _oauth_user(user_service, "oauthexpired@example.com")
    access, _ = await oauth_grant_store.create_grant(user_id, "c", ["supernote:all"])
    async with session_manager.session() as db:
        await db.execute(
            update(OAuthGrantDO).values(access_expires_at=int(time.time()) - 1)
        )
        await db.commit()
    assert await oauth_grant_store.verify_token(access) is None


async def test_verify_oauth_token_rejects_inactive_user(
    user_service: UserService,
    oauth_grant_store: OAuthGrantStore,
    session_manager: DatabaseSessionManager,
) -> None:
    user_id = await _oauth_user(user_service, "oauthinactive@example.com")
    access, refresh = await oauth_grant_store.create_grant(
        user_id, "c", ["supernote:all"]
    )
    async with session_manager.session() as db:
        await db.execute(update(UserDO).values(is_active=False))
        await db.commit()
    assert await oauth_grant_store.verify_token(access) is None
    assert await oauth_grant_store.load_refresh_token(refresh) is None


@pytest.mark.parametrize("token", ["", "unknown-token", "x" * 5000])
async def test_verify_oauth_token_rejects_unknown_tokens(
    oauth_grant_store: OAuthGrantStore, token: str
) -> None:
    assert await oauth_grant_store.verify_token(token) is None


async def test_refresh_replaces_the_access_token(
    user_service: UserService, oauth_grant_store: OAuthGrantStore
) -> None:
    user_id = await _oauth_user(user_service, "oauthrefresh@example.com")
    access, refresh = await oauth_grant_store.create_grant(
        user_id, "c", ["supernote:all"]
    )

    renewed = await oauth_grant_store.refresh_grant(refresh)

    assert renewed is not None and renewed != access
    assert await oauth_grant_store.verify_token(access) is None
    assert await oauth_grant_store.verify_token(renewed) is not None


async def test_refresh_of_a_revoked_grant_fails(
    user_service: UserService, oauth_grant_store: OAuthGrantStore
) -> None:
    user_id = await _oauth_user(user_service, "oauthgone@example.com")
    _, refresh = await oauth_grant_store.create_grant(user_id, "c", ["supernote:all"])
    [grant] = await oauth_grant_store.list_grants(user_id)
    assert await oauth_grant_store.revoke_grant(user_id, grant.id)
    assert await oauth_grant_store.refresh_grant(refresh) is None


async def test_revoking_a_refresh_token_ends_the_grant(
    user_service: UserService, oauth_grant_store: OAuthGrantStore
) -> None:
    user_id = await _oauth_user(user_service, "oauthrfc@example.com")
    access, refresh = await oauth_grant_store.create_grant(
        user_id, "c", ["supernote:all"]
    )
    await oauth_grant_store.revoke_token(refresh)
    assert await oauth_grant_store.list_grants(user_id) == []
    assert await oauth_grant_store.verify_token(access) is None


async def test_revoking_an_access_token_keeps_the_grant(
    user_service: UserService, oauth_grant_store: OAuthGrantStore
) -> None:
    user_id = await _oauth_user(user_service, "oauthrfc2@example.com")
    access, refresh = await oauth_grant_store.create_grant(
        user_id, "c", ["supernote:all"]
    )
    await oauth_grant_store.revoke_token(access)
    assert await oauth_grant_store.verify_token(access) is None
    assert len(await oauth_grant_store.list_grants(user_id)) == 1
    assert await oauth_grant_store.refresh_grant(refresh) is not None


async def test_list_oauth_grants(
    user_service: UserService,
    oauth_grant_store: OAuthGrantStore,
    session_manager: DatabaseSessionManager,
) -> None:
    user_id = await _oauth_user(user_service, "oauthlist@example.com")
    await oauth_grant_store.create_grant(
        user_id, "https://a.example.com/", ["supernote:all"]
    )
    async with session_manager.session() as db:
        row = (await db.execute(select(OAuthGrantDO))).scalar_one()

    assert await oauth_grant_store.list_grants(user_id) == [
        OAuthGrantVO(
            id=row.id,
            client_id="https://a.example.com/",
            scopes=["supernote:all"],
            created_at=row.created_at,
            expires_at=row.expires_at,
            last_used_at=None,
        )
    ]


async def test_revoke_oauth_grant_ends_its_tokens(
    user_service: UserService, oauth_grant_store: OAuthGrantStore
) -> None:
    user_id = await _oauth_user(user_service, "oauthrevoke@example.com")
    access, _ = await oauth_grant_store.create_grant(user_id, "c", ["supernote:all"])
    [grant] = await oauth_grant_store.list_grants(user_id)

    assert await oauth_grant_store.revoke_grant(user_id, grant.id) is True
    assert await oauth_grant_store.list_grants(user_id) == []
    assert await oauth_grant_store.verify_token(access) is None


async def test_revoke_oauth_grant_is_scoped_to_its_user(
    user_service: UserService, oauth_grant_store: OAuthGrantStore
) -> None:
    owner_id = await _oauth_user(user_service, "oauthowner@example.com")
    other_id = await _oauth_user(user_service, "oauthother@example.com")
    access, _ = await oauth_grant_store.create_grant(owner_id, "c", ["supernote:all"])
    [grant] = await oauth_grant_store.list_grants(owner_id)

    assert await oauth_grant_store.revoke_grant(other_id, grant.id) is False
    assert await oauth_grant_store.verify_token(access) is not None


async def test_using_an_access_token_records_last_used(
    user_service: UserService, oauth_grant_store: OAuthGrantStore
) -> None:
    user_id = await _oauth_user(user_service, "oauthused@example.com")
    access, _ = await oauth_grant_store.create_grant(user_id, "c", ["supernote:all"])
    assert await oauth_grant_store.verify_token(access) is not None
    [grant] = await oauth_grant_store.list_grants(user_id)
    assert grant.last_used_at is not None


async def test_expired_grants_are_hidden_and_pruned(
    user_service: UserService,
    oauth_grant_store: OAuthGrantStore,
    session_manager: DatabaseSessionManager,
) -> None:
    user_id = await _oauth_user(user_service, "oauthprune@example.com")
    await oauth_grant_store.create_grant(user_id, "old", ["supernote:all"])
    async with session_manager.session() as db:
        await db.execute(update(OAuthGrantDO).values(expires_at=int(time.time()) - 1))
        await db.commit()
    assert await oauth_grant_store.list_grants(user_id) == []

    await oauth_grant_store.create_grant(user_id, "new", ["supernote:all"])

    async with session_manager.session() as db:
        clients = (await db.execute(select(OAuthGrantDO.client_id))).scalars().all()
    assert clients == ["new"]


async def test_grants_per_user_are_capped_by_evicting_the_oldest(
    user_service: UserService,
    oauth_grant_store: OAuthGrantStore,
    session_manager: DatabaseSessionManager,
) -> None:
    user_id = await _oauth_user(user_service, "oauthcap@example.com")
    for i in range(MAX_OAUTH_GRANTS_PER_USER):
        await oauth_grant_store.create_grant(user_id, f"c{i}", ["supernote:all"])
    async with session_manager.session() as db:
        for i in range(MAX_OAUTH_GRANTS_PER_USER):
            await db.execute(
                update(OAuthGrantDO)
                .where(OAuthGrantDO.client_id == f"c{i}")
                .values(created_at=1000 + i)
            )
        await db.commit()

    await oauth_grant_store.create_grant(user_id, "newest", ["supernote:all"])

    clients = [g.client_id for g in await oauth_grant_store.list_grants(user_id)]
    assert len(clients) == MAX_OAUTH_GRANTS_PER_USER
    assert "c0" not in clients
    assert clients[-1] == "newest"


async def test_password_change_ends_oauth_grants(
    user_service: UserService, oauth_grant_store: OAuthGrantStore
) -> None:
    user_service.set_auth_providers((OAuthAuthProvider(oauth_grant_store),))
    user_id = await _oauth_user(user_service, "oauthpw@example.com")
    access, _ = await oauth_grant_store.create_grant(user_id, "c", ["supernote:all"])
    await user_service.update_password(
        "oauthpw@example.com",
        UpdatePasswordDTO(password=hashlib.md5(b"new").hexdigest()),
    )
    assert await oauth_grant_store.list_grants(user_id) == []
    assert await user_service.verify_token(access) is None


async def test_admin_password_reset_ends_oauth_grants(
    user_service: UserService, oauth_grant_store: OAuthGrantStore
) -> None:
    user_service.set_auth_providers((OAuthAuthProvider(oauth_grant_store),))
    user_id = await _oauth_user(user_service, "oauthreset@example.com")
    await oauth_grant_store.create_grant(user_id, "c", ["supernote:all"])
    await user_service.admin_reset_password(
        "oauthreset@example.com", hashlib.md5(b"new").hexdigest()
    )
    assert await oauth_grant_store.list_grants(user_id) == []


async def test_forgot_password_reset_ends_oauth_grants(
    user_service: UserService, oauth_grant_store: OAuthGrantStore
) -> None:
    user_service.set_auth_providers((OAuthAuthProvider(oauth_grant_store),))
    user_id = await _oauth_user(user_service, "oauthforgot@example.com")
    await oauth_grant_store.create_grant(user_id, "c", ["supernote:all"])
    assert await user_service.retrieve_password(
        "oauthforgot@example.com", hashlib.md5(b"new").hexdigest()
    )
    assert await oauth_grant_store.list_grants(user_id) == []

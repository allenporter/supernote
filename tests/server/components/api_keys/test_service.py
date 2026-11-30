"""Unit tests for `ApiKeyService` persistence, bounds, expiry, and verification."""

from __future__ import annotations

import hashlib
import time
from unittest.mock import patch

import pytest
from sqlalchemy import delete, select

from supernote.models.user import (
    UpdateEmailDTO,
    UpdatePasswordDTO,
    UserRegisterDTO,
)
from supernote.server.components.api_keys.auth import ApiKeyAuthProvider
from supernote.server.components.api_keys.service import (
    MAX_API_KEY_NAME_LENGTH,
    MAX_API_KEYS_PER_USER,
    ApiKeyService,
)
from supernote.server.db.models.api_key import ApiKeyDO
from supernote.server.db.models.user import UserDO
from supernote.server.db.session import DatabaseSessionManager
from supernote.server.services.coordination import CoordinationService
from supernote.server.services.user import AuthMethod, UserService


async def test_api_key_lifecycle_storage_and_verification(
    user_service: UserService,
    api_key_service: ApiKeyService,
    coordination_service: CoordinationService,
    session_manager: DatabaseSessionManager,
) -> None:
    """Verify static Bearer API key creation, SHA-256 storage, verification, and revocation."""
    user_service.set_auth_providers((ApiKeyAuthProvider(api_key_service),))
    pw_md5 = hashlib.md5(b"password123").hexdigest()
    user1 = await user_service.register(
        UserRegisterDTO(email="apikey1@example.com", password=pw_md5)
    )
    user2 = await user_service.register(
        UserRegisterDTO(email="apikey2@example.com", password=pw_md5)
    )

    with pytest.raises(ValueError, match="Key name cannot be empty"):
        await api_key_service.create_key(user1.id, "   ")

    with pytest.raises(ValueError, match="not found"):
        await api_key_service.create_key(999999, "Ghost Key")

    raw_token, vo = await api_key_service.create_key(user1.id, "  CLI Agent  ")
    assert raw_token.startswith("sn_")
    assert len(raw_token) == 35
    assert len(vo.id) == 16
    assert vo.name == "CLI Agent"
    assert vo.key_prefix == f"{raw_token[:11]}..."
    assert vo.created_at <= int(time.time())
    assert vo.last_used_at is None
    assert vo.expires_at is None

    # Raw token is never persisted in plaintext
    assert await coordination_service.get_value(raw_token) is None
    assert await coordination_service.get_value(f"api_key:{raw_token}") is None

    sha256_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    async with session_manager.session() as db:
        stored_row = (
            await db.execute(
                select(ApiKeyDO).where(
                    ApiKeyDO.user_id == user1.id, ApiKeyDO.id == vo.id
                )
            )
        ).scalar_one()
        assert stored_row.name == "CLI Agent"
        assert stored_row.key_prefix == vo.key_prefix
        assert stored_row.created_at == vo.created_at
        assert stored_row.sha256_hash == sha256_hash
        assert stored_row.last_used_at is None

    # User isolation in list_keys and revoke_key
    _, user2_vo = await api_key_service.create_key(user2.id, "Obsidian")
    assert [k.id for k in await api_key_service.list_keys(user1.id)] == [vo.id]
    assert [k.id for k in await api_key_service.list_keys(user2.id)] == [user2_vo.id]
    assert await api_key_service.revoke_key(user2.id, vo.id) is False
    assert await api_key_service.revoke_key(user1.id, "missing_key") is False

    # verify_token authenticates static sn_... keys and records last_used_at
    assert await api_key_service.verify_key("") is None
    assert await api_key_service.verify_key("not_an_sn_token") is None
    assert (
        await user_service.verify_token("sn_0123456789abcdef0123456789abcdef") is None
    )
    session_state = await user_service.verify_token(raw_token)
    assert session_state is not None
    assert session_state.email == "apikey1@example.com"
    assert session_state.user_id == user1.id
    assert session_state.equipment_no is None
    assert session_state.auth_method == AuthMethod.API_KEY
    assert session_state.is_api_key is True

    interactive_token = await user_service.create_session("apikey1@example.com")
    interactive_state = await user_service.verify_token(interactive_token)
    assert interactive_state is not None
    assert interactive_state.auth_method == AuthMethod.SESSION
    assert interactive_state.is_api_key is False

    listed_after_use = await api_key_service.list_keys(user1.id)
    assert listed_after_use[0].last_used_at is not None
    assert listed_after_use[0].last_used_at > 0

    # Logout ignores static API keys rather than revoking them
    await user_service.logout(raw_token)
    assert await user_service.verify_token(raw_token) is not None

    # Email updates resolve dynamically to the user's updated email
    await user_service.update_email(
        "apikey1@example.com", UpdateEmailDTO(email="apikey1_new@example.com")
    )
    updated_state = await user_service.verify_token(raw_token)
    assert updated_state is not None
    assert updated_state.email == "apikey1_new@example.com"

    # Deactivating the user immediately rejects their static API keys
    async with session_manager.session() as db:
        db_user = (
            await db.execute(select(UserDO).where(UserDO.id == user1.id))
        ).scalar_one()
        db_user.is_active = False
        await db.commit()
    assert await user_service.verify_token(raw_token) is None

    async with session_manager.session() as db:
        db_user = (
            await db.execute(select(UserDO).where(UserDO.id == user1.id))
        ).scalar_one()
        db_user.is_active = True
        await db.commit()
    assert await user_service.verify_token(raw_token) is not None

    # Explicit revocation rejects subsequent verify_token calls and is idempotent
    assert await api_key_service.revoke_key(user1.id, vo.id) is True
    assert await api_key_service.revoke_key(user1.id, vo.id) is False
    assert await user_service.verify_token(raw_token) is None
    assert await api_key_service.list_keys(user1.id) == []

    # Account deletion purges all remaining API keys for that user
    user2_token, _ = await api_key_service.create_key(user2.id, "Second Key")
    assert await user_service.verify_token(user2_token) is not None
    await user_service.clear_account("apikey2@example.com")
    assert await user_service.verify_token(user2_token) is None
    assert await api_key_service.list_keys(user2.id) == []


async def test_api_key_adversarial_bounds_expiry_debouncing_and_recovery(
    user_service: UserService,
    api_key_service: ApiKeyService,
    session_manager: DatabaseSessionManager,
) -> None:
    """Verify API key input bounds, per-user cap, expiry, telemetry debouncing, and FK cascade."""
    user_service.set_auth_providers((ApiKeyAuthProvider(api_key_service),))
    pw_md5 = hashlib.md5(b"password123").hexdigest()
    new_pw_md5 = hashlib.md5(b"rotated_password").hexdigest()
    user = await user_service.register(
        UserRegisterDTO(email="hardened@example.com", password=pw_md5)
    )

    # Name length and control-character bounds
    with pytest.raises(ValueError, match="cannot exceed"):
        await api_key_service.create_key(user.id, "a" * (MAX_API_KEY_NAME_LENGTH + 1))

    for bad_name in (
        "Inject\x1b[31mANSI",
        "Null\x00Byte",
        "Line\nBreak",
        "Del\x7fChar",
    ):
        with pytest.raises(ValueError, match="control characters"):
            await api_key_service.create_key(user.id, bad_name)

    # Strict token format gate rejects malformed and oversized tokens without hashing
    for malformed in (
        "sn_short",
        "sn_" + "g" * 32,
        "sn_" + "a" * 33,
        "sn_" + "a" * 100_000,
    ):
        assert await api_key_service.verify_key(malformed) is None

    # Expiration validation and enforcement
    now = int(time.time())
    with pytest.raises(ValueError, match="future"):
        await api_key_service.create_key(user.id, "Already Expired", expires_at=now)

    exp_token, exp_vo = await api_key_service.create_key(
        user.id, "Short Lived", expires_at=now + 10
    )
    assert exp_vo.expires_at == now + 10
    with patch(
        "supernote.server.components.api_keys.service.time.time",
        return_value=float(now + 5),
    ):
        state = await api_key_service.verify_key(exp_token)
        assert state is not None
        assert state.expires_at == now + 10
    with patch(
        "supernote.server.components.api_keys.service.time.time",
        return_value=float(now + 10),
    ):
        assert await api_key_service.verify_key(exp_token) is None
    await api_key_service.revoke_key(user.id, exp_vo.id)

    # Telemetry last_used_at debouncing (60s window)
    live_token, live_vo = await api_key_service.create_key(user.id, "Burst Key")
    t0 = 1_800_000_000
    with patch(
        "supernote.server.components.api_keys.service.time.time",
        return_value=float(t0),
    ):
        assert await api_key_service.verify_key(live_token) is not None
    assert (await api_key_service.list_keys(user.id))[0].last_used_at == t0

    with patch(
        "supernote.server.components.api_keys.service.time.time",
        return_value=float(t0 + 30),
    ):
        assert await api_key_service.verify_key(live_token) is not None
    assert (await api_key_service.list_keys(user.id))[0].last_used_at == t0

    with patch(
        "supernote.server.components.api_keys.service.time.time",
        return_value=float(t0 + 61),
    ):
        assert await api_key_service.verify_key(live_token) is not None
    assert (await api_key_service.list_keys(user.id))[0].last_used_at == t0 + 61

    # Password rotation revokes interactive sessions while preserving static API keys
    session_tok = await user_service.create_session("hardened@example.com")
    assert await user_service.verify_token(session_tok) is not None
    await user_service.update_password(
        "hardened@example.com", UpdatePasswordDTO(password=new_pw_md5)
    )
    assert await user_service.verify_token(session_tok) is None
    assert await api_key_service.verify_key(live_token) is not None
    await api_key_service.revoke_key(user.id, live_vo.id)

    # Per-user key cap enforcement
    for idx in range(MAX_API_KEYS_PER_USER):
        await api_key_service.create_key(user.id, f"Key {idx}")
    with pytest.raises(ValueError, match="Maximum of"):
        await api_key_service.create_key(user.id, "Overflow Key")

    # SQLite PRAGMA foreign_keys=ON enforces ON DELETE CASCADE when UserDO is deleted directly
    async with session_manager.session() as db:
        await db.execute(delete(UserDO).where(UserDO.id == user.id))
        await db.commit()
    assert await api_key_service.list_keys(user.id) == []

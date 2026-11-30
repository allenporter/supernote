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


async def _register_user(user_service: UserService, email: str) -> int:
    pw_md5 = hashlib.md5(b"password123").hexdigest()
    user = await user_service.register(UserRegisterDTO(email=email, password=pw_md5))
    return user.id


async def test_create_api_key_stores_only_sha256_digest(
    user_service: UserService,
    api_key_service: ApiKeyService,
    coordination_service: CoordinationService,
    session_manager: DatabaseSessionManager,
) -> None:
    """Creating an API key trims its name and persists only its SHA-256 digest in SQLite."""
    user_id = await _register_user(user_service, "digest@example.com")

    raw_token, vo = await api_key_service.create_key(user_id, "  CLI Agent  ")
    assert raw_token.startswith("sn_")
    assert len(raw_token) == 35
    assert len(vo.id) == 16
    assert vo.name == "CLI Agent"
    assert vo.key_prefix == f"{raw_token[:11]}..."
    assert vo.created_at <= int(time.time())
    assert vo.last_used_at is None
    assert vo.expires_at is None

    assert await coordination_service.get_value(raw_token) is None
    assert await coordination_service.get_value(f"api_key:{raw_token}") is None

    sha256_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    async with session_manager.session() as db:
        stored_row = (
            await db.execute(
                select(ApiKeyDO).where(
                    ApiKeyDO.user_id == user_id, ApiKeyDO.id == vo.id
                )
            )
        ).scalar_one()
        assert stored_row.name == "CLI Agent"
        assert stored_row.key_prefix == vo.key_prefix
        assert stored_row.created_at == vo.created_at
        assert stored_row.sha256_hash == sha256_hash
        assert stored_row.last_used_at is None


@pytest.mark.parametrize(
    ("bad_name", "match"),
    [
        ("   ", "Key name cannot be empty"),
        ("a" * (MAX_API_KEY_NAME_LENGTH + 1), "cannot exceed"),
        ("Inject\x1b[31mANSI", "control characters"),
        ("Null\x00Byte", "control characters"),
        ("Line\nBreak", "control characters"),
        ("Del\x7fChar", "control characters"),
    ],
)
async def test_create_api_key_rejects_invalid_names(
    user_service: UserService,
    api_key_service: ApiKeyService,
    bad_name: str,
    match: str,
) -> None:
    """Creating an API key rejects empty, oversized, or non-printable names."""
    user_id = await _register_user(user_service, "badname@example.com")
    with pytest.raises(ValueError, match=match):
        await api_key_service.create_key(user_id, bad_name)


async def test_create_api_key_rejects_missing_user(
    api_key_service: ApiKeyService,
) -> None:
    """Creating an API key for a non-existent user raises ValueError."""
    with pytest.raises(ValueError, match="not found"):
        await api_key_service.create_key(999999, "Ghost Key")


async def test_list_and_revoke_api_keys_are_user_scoped(
    user_service: UserService,
    api_key_service: ApiKeyService,
) -> None:
    """Users can list and revoke only their own API keys, and revocation is idempotent."""
    user1_id = await _register_user(user_service, "owner@example.com")
    user2_id = await _register_user(user_service, "other@example.com")

    raw_token, vo1 = await api_key_service.create_key(user1_id, "CLI")
    _, vo2 = await api_key_service.create_key(user2_id, "Obsidian")

    assert [k.id for k in await api_key_service.list_keys(user1_id)] == [vo1.id]
    assert [k.id for k in await api_key_service.list_keys(user2_id)] == [vo2.id]
    assert await api_key_service.revoke_key(user2_id, vo1.id) is False
    assert await api_key_service.revoke_key(user1_id, "missing_key") is False

    assert await api_key_service.revoke_key(user1_id, vo1.id) is True
    assert await api_key_service.revoke_key(user1_id, vo1.id) is False
    assert await api_key_service.verify_key(raw_token) is None
    assert await api_key_service.list_keys(user1_id) == []


@pytest.mark.parametrize(
    "token",
    [
        "",
        "not_an_sn_token",
        "sn_short",
        "sn_" + "g" * 32,
        "sn_" + "a" * 33,
        "sn_" + "a" * 100_000,
        "sn_0123456789abcdef0123456789abcdef",
    ],
)
async def test_verify_api_key_rejects_malformed_or_unknown_tokens(
    api_key_service: ApiKeyService,
    token: str,
) -> None:
    """Strict format gate and digest lookup reject empty, malformed, oversized, or unknown keys."""
    assert await api_key_service.verify_key(token) is None


async def test_verify_api_key_authenticates_and_tracks_user_state(
    user_service: UserService,
    api_key_service: ApiKeyService,
    session_manager: DatabaseSessionManager,
) -> None:
    """Verified API keys resolve current email, ignore logout, and reject deactivated users."""
    user_service.set_auth_providers((ApiKeyAuthProvider(api_key_service),))
    user_id = await _register_user(user_service, "verify@example.com")
    raw_token, _ = await api_key_service.create_key(user_id, "Agent")

    state = await user_service.verify_token(raw_token)
    assert state is not None
    assert state.email == "verify@example.com"
    assert state.user_id == user_id
    assert state.equipment_no is None
    assert state.auth_method == AuthMethod.API_KEY
    assert state.is_api_key is True

    interactive_token = await user_service.create_session("verify@example.com")
    interactive_state = await user_service.verify_token(interactive_token)
    assert interactive_state is not None
    assert interactive_state.auth_method == AuthMethod.SESSION
    assert interactive_state.is_api_key is False

    # Logout ignores static API keys rather than revoking them
    await user_service.logout(raw_token)
    assert await user_service.verify_token(raw_token) is not None

    # Email updates resolve dynamically to the user's updated email
    await user_service.update_email(
        "verify@example.com", UpdateEmailDTO(email="verify_new@example.com")
    )
    updated_state = await user_service.verify_token(raw_token)
    assert updated_state is not None
    assert updated_state.email == "verify_new@example.com"

    # Deactivating the user immediately rejects their static API keys
    async with session_manager.session() as db:
        db_user = (
            await db.execute(select(UserDO).where(UserDO.id == user_id))
        ).scalar_one()
        db_user.is_active = False
        await db.commit()
    assert await user_service.verify_token(raw_token) is None

    async with session_manager.session() as db:
        db_user = (
            await db.execute(select(UserDO).where(UserDO.id == user_id))
        ).scalar_one()
        db_user.is_active = True
        await db.commit()
    assert await user_service.verify_token(raw_token) is not None


async def test_api_key_expiration_is_validated_and_enforced(
    user_service: UserService,
    api_key_service: ApiKeyService,
) -> None:
    """API keys reject past/current expirations and stop verifying once expired."""
    user_id = await _register_user(user_service, "expiry@example.com")
    now = int(time.time())

    with pytest.raises(ValueError, match="future"):
        await api_key_service.create_key(user_id, "Already Expired", expires_at=now)

    exp_token, exp_vo = await api_key_service.create_key(
        user_id, "Short Lived", expires_at=now + 10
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


async def test_api_key_last_used_at_is_debounced(
    user_service: UserService,
    api_key_service: ApiKeyService,
) -> None:
    """`last_used_at` updates on first use and then only after the 60s debounce window."""
    user_id = await _register_user(user_service, "debounce@example.com")
    live_token, _ = await api_key_service.create_key(user_id, "Burst Key")
    t0 = 1_800_000_000

    with patch(
        "supernote.server.components.api_keys.service.time.time",
        return_value=float(t0),
    ):
        assert await api_key_service.verify_key(live_token) is not None
    assert (await api_key_service.list_keys(user_id))[0].last_used_at == t0

    with patch(
        "supernote.server.components.api_keys.service.time.time",
        return_value=float(t0 + 30),
    ):
        assert await api_key_service.verify_key(live_token) is not None
    assert (await api_key_service.list_keys(user_id))[0].last_used_at == t0

    with patch(
        "supernote.server.components.api_keys.service.time.time",
        return_value=float(t0 + 61),
    ):
        assert await api_key_service.verify_key(live_token) is not None
    assert (await api_key_service.list_keys(user_id))[0].last_used_at == t0 + 61


async def test_api_key_survives_password_rotation_but_purges_on_account_delete(
    user_service: UserService,
    api_key_service: ApiKeyService,
) -> None:
    """Password rotation revokes sessions while keeping API keys; clear_account purges keys."""
    user_service.set_auth_providers((ApiKeyAuthProvider(api_key_service),))
    user_id = await _register_user(user_service, "lifecycle@example.com")
    raw_token, _ = await api_key_service.create_key(user_id, "Persistent Key")
    session_tok = await user_service.create_session("lifecycle@example.com")

    await user_service.update_password(
        "lifecycle@example.com",
        UpdatePasswordDTO(password=hashlib.md5(b"rotated").hexdigest()),
    )
    assert await user_service.verify_token(session_tok) is None
    assert await user_service.verify_token(raw_token) is not None

    await user_service.clear_account("lifecycle@example.com")
    assert await user_service.verify_token(raw_token) is None
    assert await api_key_service.list_keys(user_id) == []


async def test_api_key_per_user_cap_and_fk_cascade(
    user_service: UserService,
    api_key_service: ApiKeyService,
    session_manager: DatabaseSessionManager,
) -> None:
    """Enforces MAX_API_KEYS_PER_USER and cascades deletion when UserDO is removed directly."""
    user_id = await _register_user(user_service, "cap@example.com")

    for idx in range(MAX_API_KEYS_PER_USER):
        await api_key_service.create_key(user_id, f"Key {idx}")
    with pytest.raises(ValueError, match="Maximum of"):
        await api_key_service.create_key(user_id, "Overflow Key")

    async with session_manager.session() as db:
        await db.execute(delete(UserDO).where(UserDO.id == user_id))
        await db.commit()
    assert await api_key_service.list_keys(user_id) == []

"""User account, Admin-First bootstrap, device binding, and JWT session service.

`UserService` handles user registration (automatically promoting the first registered
user to administrator and closing public signup unless `AuthConfig.enable_registration`
is enabled), challenge-response authentication, stateful JWT token issuance/verification
via `supernote.server.services.coordination.CoordinationService`, equipment bindings
(`DeviceDO`), and storage quota tracking (`UserDO`). Used by `supernote.server.routes.auth`,
`supernote.server.routes.admin`, and `supernote.server.components.http.jwt_auth_middleware`.
See `supernote.guides.bootstrap_guide`.
"""

import datetime
import hashlib
import hmac
import logging
import re
import secrets
import time
import urllib.parse
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol, cast, runtime_checkable

import jwt
from mashumaro import DataClassDictMixin
from mashumaro.exceptions import MissingField
from mashumaro.mixins.json import DataClassJSONMixin
from sqlalchemy import CursorResult, delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute
from sqlalchemy.sql.elements import ColumnElement

from supernote.models.auth import Equipment, LoginVO, UserVO
from supernote.models.base import ErrorCode
from supernote.models.equipment import UserEquipmentVO
from supernote.models.extended import ApiKeyVO, OAuthGrantVO
from supernote.models.user import (
    LoginRecordVO,
    UpdateEmailDTO,
    UpdatePasswordDTO,
    UserCheckDTO,
    UserCheckVO,
    UserRegisterDTO,
)
from supernote.server.utils.hashing import hash_with_salt

from ..config import AuthConfig
from ..db.models.api_key import ApiKeyDO
from ..db.models.device import DeviceDO
from ..db.models.login_record import LoginRecordDO
from ..db.models.oauth_grant import OAuthGrantDO
from ..db.models.user import UserDO
from ..db.session import DatabaseSessionManager
from .coordination import CoordinationService
from .vfs import VirtualFileSystem

RANDOM_CODE_TTL = datetime.timedelta(minutes=5)
UNIQUE_MACHINE_ID_KEY = "system:unique_machine_id"
JWT_SECRET_KEY = "system:jwt_secret_key"
# CoordinationService requires a numeric expiry (defaults to 1 year if omitted);
# use a 100-year TTL for server-lifetime keys (unique_machine_id, jwt_secret_key, and sold_out_count).
UNIQUE_MACHINE_ID_TTL = 100 * 365 * 24 * 3600
SOLD_OUT_KEY_PREFIX = "user:sold_out_count:"
API_KEY_PREFIX = "sn_"
MAX_OAUTH_TOKEN_LENGTH = 4096
OAUTH_ACCESS_TOKEN_TTL_SECONDS = 3600
OAUTH_REFRESH_TOKEN_TTL_SECONDS = 86400 * 30
MAX_OAUTH_GRANTS_PER_USER = 50
MAX_API_KEY_NAME_LENGTH = 100
MAX_API_KEYS_PER_USER = 50
API_KEY_LAST_USED_TOUCH_INTERVAL_SECONDS = 60
_API_KEY_TOKEN_RE = re.compile(r"^sn_[0-9a-fA-F]{32}$")

# Validate email format
# 1. No consecutive dots: (?!.*\.\.)
# 2. No leading dot: (?!^\.)
# 3. No trailing dot in local part: (?<!\.)@
EMAIL_REGEX = r"^(?!.*\.\.)(?!^\.)[a-zA-Z0-9_.+-]+(?<!\.)@[a-zA-Z0-9][a-zA-Z0-9-]*\.[a-zA-Z0-9-.]+$"

# Validate MD5 hash
MD5_REGEX = r"^[a-f0-9]{32}$"


class AuthMethod(StrEnum):
    """Authentication mechanism backing a verified SessionState."""

    SESSION = "session"
    API_KEY = "api_key"
    OAUTH = "oauth"


@dataclass
class TokenClaims(DataClassDictMixin):
    sub: str
    equipment_no: str = ""
    user_id: int | None = None
    iat: int | None = None
    exp: int | None = None
    jti: str | None = None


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


@dataclass
class SessionState(DataClassJSONMixin):
    token: str
    email: str
    user_id: int
    equipment_no: str | None = None
    created_at: float = field(default_factory=time.time)
    last_active_at: float = field(default_factory=time.time)
    expires_at: int | None = None
    auth_method: AuthMethod = AuthMethod.SESSION
    actor_id: str | None = None
    scopes: list[str] = field(default_factory=list)
    resource: str | None = None

    @property
    def actor(self) -> str:
        """Canonical domain event actor identifier for this authenticated principal."""
        actor_id = (self.actor_id or "").strip() or "unknown"
        if self.auth_method == AuthMethod.API_KEY:
            return f"api_key:{actor_id}"[:64]
        if self.auth_method == AuthMethod.OAUTH:
            return f"oauth:{actor_id}"[:64]
        eq = (self.equipment_no or "").strip()
        if eq and eq.upper() != "WEB":
            return f"device:{eq}"[:64]
        return "user:web"

    @property
    def is_api_key(self) -> bool:
        """Return True when authenticated via a static Bearer API key rather than an interactive session."""
        return self.auth_method == AuthMethod.API_KEY

    @property
    def is_interactive_session(self) -> bool:
        """Return True when authenticated via an interactive login session JWT.

        Sensitive account, admin, API-key management (`@interactive_session_only`),
        and OAuth consent (`/login-bridge`) endpoints require an interactive login
        session so neither static `sn_...` API keys nor delegated OAuth 2.1 access
        tokens can mint new credentials or mutate account security settings.
        """
        return self.auth_method == AuthMethod.SESSION


@runtime_checkable
class AuthProvider(Protocol):
    """Pluggable token authentication and credential-lifecycle provider.

    Components contributing non-session authentication mechanisms (such as OAuth
    2.1 grants or static API keys) register an `AuthProvider` with `AuthRegistrar`
    via the ``"auth"`` platform (`<component>.auth:async_setup_auth`).
    """

    @property
    def name(self) -> str:
        """Unique provider identifier (e.g. ``'oauth'``, ``'api_keys'``)."""
        ...

    def matches_token(self, token: str) -> bool:
        """Return True if this provider owns tokens matching ``token``'s format."""
        ...

    async def verify_token(self, token: str) -> SessionState | None:
        """Verify ``token`` and return the authenticated `SessionState`, or None."""
        ...

    async def on_password_changed(self, user_id: int) -> None:
        """React to a password change or reset for ``user_id``."""
        ...

    async def on_account_deleted(self, user_id: int) -> None:
        """Purge all credentials belonging to ``user_id`` during account deletion."""
        ...


logger = logging.getLogger(__name__)

JWT_ALGORITHM = "HS256"


class UserService:
    """User service for authentication and authorization."""

    def __init__(
        self,
        config: AuthConfig,
        coordination_service: CoordinationService,
        session_manager: DatabaseSessionManager,
    ) -> None:
        """Initialize the user service."""
        self._config = config
        self._coordination_service = coordination_service
        self._session_manager = session_manager
        self._auth_providers: tuple[AuthProvider, ...] = ()

    @property
    def auth_providers(self) -> tuple[AuthProvider, ...]:
        """Registered external token authentication providers."""
        return self._auth_providers

    def set_auth_providers(self, providers: Sequence[AuthProvider]) -> None:
        """Bind finalized `AuthProvider` instances from the `"auth"` platform."""
        self._auth_providers = tuple(providers)

    async def _notify_password_changed(self, user_id: int) -> None:
        for provider in self._auth_providers:
            await provider.on_password_changed(user_id)

    async def _notify_account_deleted(self, user_id: int) -> None:
        for provider in self._auth_providers:
            await provider.on_account_deleted(user_id)

    async def get_secret_key(self) -> str:
        """Return the JWT secret key, generating and persisting one in CoordinationService if unconfigured."""
        if self._config.secret_key:
            return self._config.secret_key
        secret = await self._coordination_service.get_value(JWT_SECRET_KEY)
        if not secret:
            secret = secrets.token_hex(32)
            await self._coordination_service.set_value(
                JWT_SECRET_KEY,
                secret,
                ttl=UNIQUE_MACHINE_ID_TTL,
            )
        self._config.secret_key = secret
        return secret

    @staticmethod
    def _sold_out_key(account: str) -> str:
        """Build the CoordinationService key for tracking account deletion count."""
        return f"{SOLD_OUT_KEY_PREFIX}{account}"

    async def get_sold_out_count(self, account: str) -> int:
        """Return the number of times an account with this email has been deleted."""
        val = await self._coordination_service.get_value(self._sold_out_key(account))
        return int(val) if val and val.isdigit() else 0

    @staticmethod
    def _session_prefix(user_id: int, equipment_no: str | None = None) -> str:
        """Build the CoordinationService key prefix for user or device sessions."""
        if equipment_no is None:
            return f"session:{user_id}:"
        encoded_eq = urllib.parse.quote(equipment_no, safe="")
        return f"session:{user_id}:{encoded_eq}:"

    @classmethod
    def _session_key(cls, user_id: int, equipment_no: str | None, token: str) -> str:
        """Build the CoordinationService key for a user session."""
        return f"{cls._session_prefix(user_id, equipment_no or '')}{token}"

    async def revoke_user_sessions(self, user_id: int) -> None:
        """Revoke all active sessions for a user."""
        await self._coordination_service.delete_by_prefix(self._session_prefix(user_id))

    async def revoke_equipment_sessions(self, user_id: int, equipment_no: str) -> None:
        """Revoke all active sessions for a specific device belonging to a user."""
        if not equipment_no:
            return
        await self._coordination_service.delete_by_prefix(
            self._session_prefix(user_id, equipment_no)
        )

    async def logout(self, token: str) -> None:
        """Revoke a single session token."""
        if not token or token.startswith(API_KEY_PREFIX):
            return
        secret_key = await self.get_secret_key()
        try:
            payload = jwt.decode(
                token,
                secret_key,
                algorithms=[JWT_ALGORITHM],
                options={"verify_exp": False},
            )
        except jwt.PyJWTError:
            logger.debug("Logout called with invalid JWT")
            return

        try:
            claims = TokenClaims.from_dict(payload)
        except (MissingField, ValueError, TypeError):
            return
        if claims.user_id is None:
            return
        await self._coordination_service.delete_value(
            self._session_key(claims.user_id, claims.equipment_no, token)
        )

    @staticmethod
    def _to_user_vo(user: UserDO) -> UserVO:
        """Convert a UserDO database record to a UserVO API model."""
        return UserVO(
            user_id=user.id,
            user_name=user.display_name or user.email,
            email=user.email,
            phone=user.phone or "",
            total_capacity=user.total_capacity,
            file_server="",
            avatars_url=user.avatar or "",
            birthday="",
            sex="",
        )

    async def list_users(self) -> list[UserDO]:
        async with self._session_manager.session() as session:
            result = await session.execute(select(UserDO))
            return list(result.scalars().all())

    async def list_user_profiles(self) -> list[UserVO]:
        """List all users as UserVO profile models."""
        return [self._to_user_vo(u) for u in await self.list_users()]

    async def check_user_exists(self, account: str) -> bool:
        return (await self.get_user_by_email(account)) is not None

    async def get_unique_machine_id(self) -> str:
        """Return the persistent unique machine identifier for this server instance."""
        machine_id = await self._coordination_service.get_value(UNIQUE_MACHINE_ID_KEY)
        if machine_id:
            return machine_id
        machine_id = str(uuid.uuid4())
        await self._coordination_service.set_value(
            UNIQUE_MACHINE_ID_KEY,
            machine_id,
            ttl=UNIQUE_MACHINE_ID_TTL,
        )
        return machine_id

    async def check_user_server(self, dto: UserCheckDTO) -> UserCheckVO:
        """Check if a user exists on this server and return routing/machine metadata."""
        user = await self.get_user_by_email(dto.email) if dto.email else None
        if not user:
            return UserCheckVO(
                success=False,
                error_code=ErrorCode.ACCOUNT_NOT_EXIST.value,
                error_msg="User not found",
            )
        machine_id = await self.get_unique_machine_id()
        return UserCheckVO(
            user_id=user.id,
            unique_machine_id=machine_id,
            dms="ALL",
        )

    async def _create_user_entry(
        self, session: AsyncSession, dto: UserRegisterDTO, is_admin: bool = False
    ) -> UserDO:
        """Internal helper to insert user into DB."""
        if await self.check_user_exists(dto.email):
            raise ValueError("User already exists")

        if not re.match(EMAIL_REGEX, dto.email):
            raise ValueError("Invalid email address format")

        # Hash password before storage.
        if not re.match(MD5_REGEX, dto.password):
            raise ValueError("Invalid password format, must be md5 hash")
        new_user = UserDO(
            email=dto.email,
            password_md5=dto.password,
            display_name=dto.user_name,
            is_active=True,
            is_admin=is_admin,
        )
        session.add(new_user)
        # Flush to get ID, but let caller commit
        await session.flush()
        return new_user

    async def _create_system_directories(self, user_id: int) -> None:
        """Create the standard Supernote directory structure for a new user.

        Creates the real two-level structure used by device firmware:
        - System folders at root (EXPORT, INBOX, SCREENSHOT), named as the firmware names them
        - Category containers (NOTE, DOCUMENT) with children

        This structure is stored as-is in the database. The web API will
        flatten it during listing operations.
        """
        async with self._session_manager.session() as session:
            vfs = VirtualFileSystem(session)

            # System folders at root (directoryId=0) - always visible
            await vfs.create_directory(user_id, 0, "EXPORT")
            await vfs.create_directory(user_id, 0, "INBOX")
            await vfs.create_directory(user_id, 0, "SCREENSHOT")

            # Category containers with children (for device firmware compatibility)
            note_parent = await vfs.create_directory(user_id, 0, "NOTE")
            await vfs.create_directory(user_id, note_parent.id, "Note")
            await vfs.create_directory(user_id, note_parent.id, "MyStyle")

            doc_parent = await vfs.create_directory(user_id, 0, "DOCUMENT")
            await vfs.create_directory(user_id, doc_parent.id, "Document")

            await session.commit()

    async def register(self, dto: UserRegisterDTO) -> UserDO:
        """Register a new user (Public/Self-Service)."""
        async with self._session_manager.session() as session:
            # Check for bootstrapping condition (no users exist)
            user_count = (await session.execute(select(func.count(UserDO.id)))).scalar()
            is_bootstrap = user_count == 0

            if not self._config.enable_registration and not is_bootstrap:
                raise ValueError("Registration is disabled")

            new_user = await self._create_user_entry(
                session, dto, is_admin=is_bootstrap
            )
            await session.commit()
            await session.refresh(new_user)

        # Create system directories after user is committed
        await self._create_system_directories(new_user.id)
        return new_user

    async def create_user(self, dto: UserRegisterDTO) -> UserDO:
        """Create a new user (Admin/System). Skips registration enabled check."""
        async with self._session_manager.session() as session:
            new_user = await self._create_user_entry(session, dto, is_admin=False)
            await session.commit()
            await session.refresh(new_user)

        # Create system directories after user is committed
        await self._create_system_directories(new_user.id)
        return new_user

    async def clear_account(self, account: str) -> int | None:
        """Permanently delete a user account, its device bindings, login history, and sessions.

        WARNING: This permanently deletes the user record and revokes all active
        sessions. Callers are responsible for invoking domain service cleanup for
        the returned `user_id` to purge all user files, blobs, summaries, and
        schedule tasks.
        """
        if not self._config.enable_registration:
            raise ValueError("Registration is disabled")
        async with self._session_manager.session() as session:
            # Find user ID first
            stmt = select(UserDO).where(UserDO.email == account)
            result = await session.execute(stmt)
            user = result.scalar_one_or_none()
            if not user:
                return None
            user_id = user.id

        await self.revoke_user_sessions(user_id)
        await self._notify_account_deleted(user_id)

        async with self._session_manager.session() as session:
            await session.execute(delete(ApiKeyDO).where(ApiKeyDO.user_id == user_id))
            await session.execute(
                delete(OAuthGrantDO).where(OAuthGrantDO.user_id == user_id)
            )
            await session.execute(delete(DeviceDO).where(DeviceDO.user_id == user_id))
            await session.execute(
                delete(LoginRecordDO).where(LoginRecordDO.user_id == user_id)
            )
            await session.execute(delete(UserDO).where(UserDO.id == user_id))
            await session.commit()

        await self._coordination_service.increment(
            self._sold_out_key(account),
            ttl=UNIQUE_MACHINE_ID_TTL,
        )
        await self.revoke_user_sessions(user_id)
        return user_id

    async def generate_random_code(self, account: str) -> tuple[str, str]:
        """Generate a random code for login challenge."""
        random_code = secrets.token_hex(4)  # 8 chars
        ts_ms = int(time.time() * 1000)
        while (
            await self._coordination_service.get_value(f"challenge:{account}:{ts_ms}")
            is not None
        ):
            ts_ms += 1
        timestamp = str(ts_ms)

        # Store in coordination service with short TTL (e.g. 5 mins), scoped by account and timestamp
        await self._coordination_service.set_value(
            f"challenge:{account}:{timestamp}",
            random_code,
            ttl=int(RANDOM_CODE_TTL.total_seconds()),
        )

        return random_code, timestamp

    async def get_user_by_id(self, user_id: int) -> UserDO | None:
        """Get a user by their numeric user ID."""
        async with self._session_manager.session() as session:
            stmt = select(UserDO).where(UserDO.id == user_id)
            result = await session.execute(stmt)
            return result.scalar_one_or_none()

    async def get_user_by_email(self, account: str) -> UserDO | None:
        """Get a user by their email address."""
        async with self._session_manager.session() as session:
            stmt = select(UserDO).where(UserDO.email == account)
            result = await session.execute(stmt)
            return result.scalar_one_or_none()

    async def get_user_id(self, account: str) -> int:
        user = await self.get_user_by_email(account)
        if user:
            return user.id
        raise ValueError(f"User {account} not found")

    async def _verify_login_hash(
        self,
        account: str,
        password_md5: str,
        client_hash: str,
        timestamp: str,
    ) -> bool:
        if not timestamp:
            logger.warning("Login failed for %s: missing challenge timestamp", account)
            return False

        try:
            client_ts_ms = int(timestamp)
        except ValueError:
            logger.warning("Login failed for %s: invalid timestamp format", account)
            return False

        random_code = await self._coordination_service.pop_value(
            f"challenge:{account}:{client_ts_ms}"
        )
        if not random_code:
            logger.warning(
                "Login failed for %s: challenge expired or not found (timestamp=%d)",
                account,
                client_ts_ms,
            )
            return False

        expected_hash = hash_with_salt(password_md5, random_code)
        if not hmac.compare_digest(expected_hash, client_hash):
            logger.warning("Login failed for %s: password hash mismatch", account)
            return False

        return True

    async def login(
        self,
        account: str,
        password_hash: str,
        timestamp: str,
        equipment_no: str | None = None,
        equipment: Equipment = Equipment.WEB,
        ip: str | None = None,
        login_method: str | None = None,
        remember_me: bool = False,
    ) -> LoginVO:
        user = await self.get_user_by_email(account)
        if not user:
            logger.debug("User %s not found", account)
            return LoginVO(
                success=False,
                error_code=ErrorCode.ACCOUNT_NOT_EXIST.value,
                error_msg=ErrorCode.ACCOUNT_NOT_EXIST.message,
            )
        if not user.is_active:
            logger.debug("User %s is not active", account)
            return LoginVO(
                success=False,
                error_code=ErrorCode.USER_DISABLED.value,
                error_msg=ErrorCode.USER_DISABLED.message,
            )

        if not await self._verify_login_hash(
            account, user.password_md5, password_hash, timestamp
        ):
            logger.debug("Invalid login hash for user %s", account)
            return LoginVO(
                success=False,
                error_code=ErrorCode.PASSWORD_ERROR.value,
                error_msg=ErrorCode.PASSWORD_ERROR.message,
                counts="1",
            )

        # Check binding status from DB
        is_bind = "N"
        is_bind_equipment = "N"

        async with self._session_manager.session() as session:
            # Check devices
            stmt = select(DeviceDO).where(DeviceDO.user_id == user.id)
            devices = (await session.execute(stmt)).scalars().all()
            if devices:
                is_bind = "Y"
                if equipment_no and any(
                    d.equipment_no == equipment_no for d in devices
                ):
                    is_bind_equipment = "Y"

            # Record Login
            record = LoginRecordDO(
                user_id=user.id,
                login_method=login_method or "2",  # Default email
                equipment=equipment_no,
                ip=ip,
                create_time=datetime.datetime.now().isoformat(),
            )
            session.add(record)
            await session.commit()

        token = await self._create_session_for_user(
            user=user,
            equipment_no=equipment_no,
            equipment=equipment,
            remember_me=remember_me,
        )
        sold_out_count = await self.get_sold_out_count(account)

        return LoginVO(
            token=token,
            counts="0",
            is_bind=is_bind,
            is_bind_equipment=is_bind_equipment,
            user_name=user.email,
            sold_out_count=sold_out_count,
        )

    async def create_session(
        self,
        account: str,
        equipment_no: str | None = None,
        equipment: Equipment = Equipment.WEB,
        remember_me: bool = False,
    ) -> str:
        """Create and persist a new authenticated session token for an active account."""
        user = await self.get_user_by_email(account)
        if not user or not user.is_active:
            raise ValueError(f"Active user {account} not found")
        return await self._create_session_for_user(
            user, equipment_no, equipment, remember_me=remember_me
        )

    async def _create_session_for_user(
        self,
        user: UserDO,
        equipment_no: str | None = None,
        equipment: Equipment = Equipment.WEB,
        remember_me: bool = False,
    ) -> str:
        if equipment in (Equipment.TERMINAL, Equipment.APP):
            ttl = self._config.device_expiration_hours * 3600
        elif remember_me:
            ttl = self._config.remember_me_expiration_hours * 3600
        else:
            ttl = self._config.expiration_hours * 3600

        if equipment_no:
            await self.revoke_equipment_sessions(user.id, equipment_no)

        now = int(time.time())
        claims = TokenClaims(
            sub=user.email,
            user_id=user.id,
            equipment_no=equipment_no or "",
            iat=now,
            exp=now + ttl,
            jti=secrets.token_hex(8),
        )
        secret_key = await self.get_secret_key()
        token = jwt.encode(claims.to_dict(), secret_key, algorithm=JWT_ALGORITHM)

        session_state = SessionState(
            token=token,
            email=user.email,
            user_id=user.id,
            equipment_no=equipment_no or None,
        )
        session_key = self._session_key(user.id, equipment_no, token)
        await self._coordination_service.set_value(
            session_key, str(session_state.to_json()), ttl=ttl
        )
        return token

    async def create_api_key(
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

    async def list_api_keys(self, user_id: int) -> list[ApiKeyVO]:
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

    async def revoke_api_key(self, user_id: int, key_id: str) -> bool:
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

    async def verify_api_key(self, token: str) -> SessionState | None:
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

    async def create_oauth_grant(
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

    async def refresh_oauth_grant(self, refresh_token: str) -> str | None:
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

    async def load_oauth_refresh_token(self, token: str) -> OAuthTokenGrant | None:
        """Resolve an OAuth refresh token to its live grant."""
        async with self._session_manager.session() as session:
            found = await _live_oauth_grant(
                session, OAuthGrantDO.refresh_token_hash, token, int(time.time())
            )
            if found is None:
                return None
            grant, email = found
            return _token_grant(grant, email, grant.expires_at)

    async def load_oauth_access_token(self, token: str) -> OAuthTokenGrant | None:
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
                or now - grant.last_used_at >= API_KEY_LAST_USED_TOUCH_INTERVAL_SECONDS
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

    async def revoke_oauth_token(self, token: str) -> None:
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

    async def list_oauth_grants(self, user_id: int) -> list[OAuthGrantVO]:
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

    async def revoke_oauth_grant(self, user_id: int, grant_id: str) -> bool:
        """Disconnect an OAuth client grant belonging to `user_id`, ending its tokens."""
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

    async def _revoke_user_oauth_grants(self, user_id: int) -> None:
        async with self._session_manager.session() as session:
            await session.execute(
                delete(OAuthGrantDO).where(OAuthGrantDO.user_id == user_id)
            )
            await session.commit()

    async def verify_oauth_token(self, token: str) -> SessionState | None:
        """Verify an OAuth 2.1 Bearer access token against its live grant."""
        grant = await self.load_oauth_access_token(token)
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

    async def verify_token(self, token: str) -> SessionState | None:
        """Verify a session JWT, static Bearer API key, or OAuth 2.1 access token."""
        if not token:
            return None
        for provider in self._auth_providers:
            if provider.matches_token(token):
                return await provider.verify_token(token)
        if token.startswith(API_KEY_PREFIX):
            return await self.verify_api_key(token)
        if token.count(".") != 2:
            return await self.verify_oauth_token(token)
        secret_key = await self.get_secret_key()
        try:
            payload = jwt.decode(token, secret_key, algorithms=[JWT_ALGORITHM])
        except jwt.PyJWTError as err:
            logger.warning("Token verification failed: %s", err)
            return None

        try:
            claims = TokenClaims.from_dict(payload)
        except (MissingField, ValueError, TypeError):
            logger.warning("Token missing or malformed required claims")
            return None
        if not claims.sub:
            logger.warning("Token missing or malformed required claims")
            return None

        if claims.user_id is None:
            user = await self.get_user_by_email(claims.sub)
            if not user or not user.is_active:
                logger.warning(
                    "Legacy token user invalid or inactive for sub=%s", claims.sub
                )
                return None
            user_id = user.id
        else:
            user_id = claims.user_id

        session_key = self._session_key(user_id, claims.equipment_no, token)
        session_val = await self._coordination_service.get_value(session_key)
        if not session_val and claims.user_id is None:
            session_val = await self._migrate_legacy_session(
                token, user_id, claims, session_key
            )
        if not session_val:
            logger.warning(
                "Session not found in coordination service for user_id=%s", user_id
            )
            return None

        try:
            session_state = SessionState.from_json(session_val)
        except (ValueError, TypeError, KeyError) as err:
            logger.warning("Invalid persisted session state: %s", err)
            return None

        if (
            session_state.user_id != user_id
            or session_state.email != claims.sub
            or (session_state.equipment_no or "") != claims.equipment_no
        ):
            logger.warning("Persisted session state mismatch for user_id=%s", user_id)
            return None

        if claims.user_id is not None:
            user = await self.get_user_by_id(user_id)
            if not user or not user.is_active or user.email != claims.sub:
                logger.warning("Token user invalid or inactive for user_id=%s", user_id)
                return None

        return session_state

    async def _migrate_legacy_session(
        self,
        token: str,
        user_id: int,
        claims: TokenClaims,
        session_key: str,
    ) -> str | None:
        """Migrate a pre-#270 legacy session:{token} entry to session_key if valid."""
        legacy_key = f"session:{token}"
        legacy_val = await self._coordination_service.get_value(legacy_key)
        if not legacy_val:
            return None

        legacy_email, sep, legacy_eq = legacy_val.partition("|")
        if (
            legacy_email != claims.sub
            or (legacy_eq if sep else "") != claims.equipment_no
        ):
            logger.warning("Persisted legacy session mismatch for sub=%s", claims.sub)
            return None

        session_state = SessionState(
            token=token,
            email=claims.sub,
            user_id=user_id,
            equipment_no=claims.equipment_no or None,
        )
        ttl = (
            max(1, int(claims.exp - time.time()))
            if claims.exp is not None
            else self._config.device_expiration_hours * 3600
        )
        serialized = str(session_state.to_json())
        await self._coordination_service.set_value(session_key, serialized, ttl=ttl)
        await self._coordination_service.delete_value(legacy_key)
        return serialized

    async def get_user_profile(self, account: str) -> UserVO | None:
        user = await self.get_user_by_email(account)
        if not user:
            return None
        return self._to_user_vo(user)

    async def bind_equipment(self, account: str, equipment_no: str) -> None:
        """Bind a device to the user."""
        user = await self.get_user_by_email(account)
        if not user:
            return

        async with self._session_manager.session() as session:
            existing = (
                await session.execute(
                    select(DeviceDO).where(DeviceDO.equipment_no == equipment_no)
                )
            ).scalar_one_or_none()
            if existing:
                if existing.user_id == user.id:
                    return
                raise ValueError(
                    f"Equipment {equipment_no} is already bound to another account"
                )
            session.add(DeviceDO(user_id=user.id, equipment_no=equipment_no))
            await session.commit()

    async def unlink_equipment(self, equipment_no: str) -> None:
        """Unlink a device."""
        async with self._session_manager.session() as session:
            await session.execute(
                delete(DeviceDO).where(DeviceDO.equipment_no == equipment_no)
            )
            await session.commit()

    async def query_equipment_by_no(self, equipment_no: str) -> UserEquipmentVO:
        """Query bound device details by equipment serial number."""
        async with self._session_manager.session() as session:
            result = await session.execute(
                select(DeviceDO).where(DeviceDO.equipment_no == equipment_no)
            )
            device = result.scalar_one_or_none()
            if not device:
                return UserEquipmentVO()
            return UserEquipmentVO(
                equipment_number=device.equipment_no,
                user_id=device.user_id,
                status="Y",
            )

    async def update_password(self, account: str, dto: UpdatePasswordDTO) -> None:
        """Update user password and revoke active sessions."""
        if not re.match(MD5_REGEX, dto.password):
            raise ValueError("Invalid password format, must be md5 hash")

        async with self._session_manager.session() as session:
            result = await session.execute(
                select(UserDO).where(UserDO.email == account)
            )
            user = result.scalar_one_or_none()
            if not user:
                raise ValueError(f"User {account} not found")
            user_id = user.id
            user.password_md5 = dto.password
            await session.commit()

        await self.revoke_user_sessions(user_id)
        await self._revoke_user_oauth_grants(user_id)
        await self._notify_password_changed(user_id)

    async def update_email(self, account: str, dto: UpdateEmailDTO) -> None:
        """Update user email and revoke active sessions bound to the old email."""
        if not re.match(EMAIL_REGEX, dto.email):
            raise ValueError("Invalid email address format")

        async with self._session_manager.session() as session:
            result = await session.execute(
                select(UserDO).where(UserDO.email == account)
            )
            user = result.scalar_one_or_none()
            if not user:
                raise ValueError(f"User {account} not found")

            if dto.email != account:
                existing = await session.execute(
                    select(UserDO).where(UserDO.email == dto.email)
                )
                if existing.scalar_one_or_none() is not None:
                    raise ValueError("Email already registered")

            user_id = user.id
            user.email = dto.email
            try:
                await session.commit()
            except IntegrityError as err:
                await session.rollback()
                raise ValueError("Email already registered") from err

        await self.revoke_user_sessions(user_id)

    async def admin_reset_password(self, email: str, password_md5: str) -> None:
        """Force reset user password (Admin only) and revoke active sessions."""
        if not re.match(MD5_REGEX, password_md5):
            raise ValueError("Invalid password format, must be md5 hash")

        async with self._session_manager.session() as session:
            result = await session.execute(select(UserDO).where(UserDO.email == email))
            user = result.scalar_one_or_none()
            if not user:
                raise ValueError(f"User {email} not found")
            user_id = user.id
            user.password_md5 = password_md5
            await session.commit()

        await self.revoke_user_sessions(user_id)
        await self._revoke_user_oauth_grants(user_id)
        await self._notify_password_changed(user_id)

    async def admin_set_user_quota(self, email: str, total_capacity: int) -> None:
        """Set a user's storage quota in bytes (0 = unlimited / volume-backed)."""
        if isinstance(total_capacity, bool) or total_capacity < 0:
            raise ValueError("total_capacity must be a non-negative integer")

        async with self._session_manager.session() as session:
            result = await session.execute(select(UserDO).where(UserDO.email == email))
            user = result.scalar_one_or_none()
            if not user:
                raise ValueError(f"User {email} not found")
            user.total_capacity = str(total_capacity)
            await session.commit()

    async def retrieve_password(self, account: str, password_md5: str) -> bool:
        """Retrieve/Reset password and revoke active sessions."""
        # Find user by alias (email/phone/username) and reset password.
        if not account:
            return False

        if not re.match(MD5_REGEX, password_md5):
            raise ValueError("Invalid password format, must be md5 hash")

        async with self._session_manager.session() as session:
            # Find user
            stmt = select(UserDO).where(
                (UserDO.email == account) | (UserDO.phone == account)
            )
            result = await session.execute(stmt)
            user = result.scalar_one_or_none()

            if not user:
                return False

            user_id = user.id
            user.password_md5 = password_md5
            await session.commit()

        await self.revoke_user_sessions(user_id)
        await self._revoke_user_oauth_grants(user_id)
        await self._notify_password_changed(user_id)
        return True

    async def query_login_records(
        self, account: str, page: int, size: int
    ) -> tuple[list[LoginRecordVO], int]:
        """Query login records."""
        user = await self.get_user_by_email(account)
        if not user:
            return [], 0

        async with self._session_manager.session() as session:
            count_stmt = (
                select(func.count())
                .select_from(LoginRecordDO)
                .where(LoginRecordDO.user_id == user.id)
            )
            total = (await session.execute(count_stmt)).scalar() or 0

            stmt = (
                select(LoginRecordDO)
                .where(LoginRecordDO.user_id == user.id)
                .order_by(LoginRecordDO.create_time.desc())
                .offset((page - 1) * size)
                .limit(size)
            )
            records = (await session.execute(stmt)).scalars().all()

            vos = [
                LoginRecordVO(
                    user_id=str(user.id),
                    user_name=user.email,
                    create_time=r.create_time,
                    equipment=r.equipment,
                    ip=r.ip,
                    login_method=r.login_method,
                )
                for r in records
            ]

            return vos, total


async def _live_oauth_grant(
    session: AsyncSession,
    column: InstrumentedAttribute[str | None] | InstrumentedAttribute[str],
    token: str,
    now: int,
    *conditions: ColumnElement[bool],
) -> tuple[OAuthGrantDO, str] | None:
    """The unexpired grant whose `column` digest matches `token`, and its active user's email."""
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

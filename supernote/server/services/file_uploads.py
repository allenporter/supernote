"""Upload staging verification, quota enforcement, and VFS commit helpers for `FileService`."""

from __future__ import annotations

import asyncio
import weakref
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from supernote.models.base import ErrorCode
from supernote.server.constants import USER_DATA_BUCKET
from supernote.server.db.models.file import UserFileDO
from supernote.server.db.models.user import FALLBACK_QUOTA, UNLIMITED_QUOTA
from supernote.server.db.session import DatabaseSessionManager
from supernote.server.events import (
    Event,
    NoteUpdatedEvent,
    VfsContentUpdatedEvent,
    VfsItemCreatedEvent,
)
from supernote.server.exceptions import (
    FileAlreadyExists,
    FileConflict,
    FileError,
    FileNotFound,
    HashMismatch,
    InvalidPath,
    QuotaExceeded,
)
from supernote.server.metrics import NoteUploadSource, record_note_upload
from supernote.server.services.blob import BlobStorage
from supernote.server.services.user import UserService
from supernote.server.services.vfs import VirtualFileSystem
from supernote.server.utils.image import is_processable_filename

BlobCleanupCallback = Callable[[set[str]], Awaitable[None]]


@dataclass(frozen=True)
class FileUpsertResult:
    """Result of creating or updating a VFS file node, tracking any superseded blob."""

    node: UserFileDO
    superseded_storage_key: str | None = None
    was_existing: bool = False
    previous_md5: str | None = None


@dataclass(frozen=True)
class UploadCommitResult:
    """Committed VFS node, display path, and domain events produced by an upload."""

    node: UserFileDO
    full_path: str
    events: list[Event]


def extract_apply_parent_path(path_str: str, filename: str) -> str:
    """Normalize parent directory path from a device upload-apply path."""
    clean = path_str.strip("/")
    if clean == filename:
        return ""
    suffix = f"/{filename}"
    if clean.endswith(suffix):
        return clean[: -len(suffix)].strip("/")
    return clean


def is_over_quota(configured_limit: int, current_used: int, net_change: int) -> bool:
    """Return True when adding `net_change` bytes exceeds a positive configured quota."""
    return (
        configured_limit > 0
        and net_change > 0
        and current_used + net_change > configured_limit
    )


def build_file_upsert_events(
    *,
    user_id: int,
    upsert_result: FileUpsertResult,
    vfs_full_path: str,
    note_file_path: str,
    defer_note_processing: bool,
) -> list[Event]:
    """Build VFS create/content-update and note processing events for a committed upload."""
    node = upsert_result.node
    events: list[Event] = []
    if upsert_result.was_existing:
        if upsert_result.previous_md5 != node.md5:
            events.append(
                VfsContentUpdatedEvent(
                    user_id=user_id,
                    item_id=node.id,
                    parent_id=node.directory_id,
                    name=node.file_name,
                    full_path=vfs_full_path,
                    size=node.size,
                    old_md5=upsert_result.previous_md5,
                    new_md5=node.md5,
                )
            )
    else:
        events.append(
            VfsItemCreatedEvent(
                user_id=user_id,
                item_id=node.id,
                parent_id=node.directory_id,
                name=node.file_name,
                is_folder=False,
                full_path=vfs_full_path,
                size=node.size,
                md5=node.md5,
            )
        )
    if is_processable_filename(node.file_name):
        events.append(
            NoteUpdatedEvent(
                file_id=node.id,
                user_id=user_id,
                file_path=note_file_path,
                defer_processing=defer_note_processing,
            )
        )
    return events


class FileUploadCoordinator:
    """Coordinates upload pre-flight checks, staging verification, quotas, and VFS commits."""

    def __init__(
        self,
        *,
        blob_storage: BlobStorage,
        user_service: UserService,
        session_manager: DatabaseSessionManager,
        default_user_quota: int,
        cleanup_blobs: BlobCleanupCallback,
    ) -> None:
        self._blob_storage = blob_storage
        self._user_service = user_service
        self._session_manager = session_manager
        self.default_user_quota = default_user_quota
        self._cleanup_blobs = cleanup_blobs
        self._staging_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = (
            weakref.WeakValueDictionary()
        )

    async def resolve_user_quota(self, user: str) -> tuple[int, int]:
        """Resolve user ID and configured byte quota via UserService (0 when uncapped)."""
        user_do = await self._user_service.get_user_by_email(user)
        if not user_do:
            raise ValueError(f"User {user} not found")
        if user_do.total_capacity:
            try:
                parsed = int(user_do.total_capacity)
                if parsed > 0:
                    return user_do.id, parsed
            except (ValueError, TypeError):
                pass
        return user_do.id, max(UNLIMITED_QUOTA, self.default_user_quota)

    async def get_storage_quota(self, user: str) -> int:
        """Get effective total storage capacity in bytes for a specific user."""
        user_id, configured_limit = await self.resolve_user_quota(user)
        if configured_limit > 0:
            return configured_limit

        available_disk = self._blob_storage.get_available_bytes()
        if available_disk is None:
            return FALLBACK_QUOTA

        async with self._session_manager.session() as session:
            vfs = VirtualFileSystem(session)
            current_used = await vfs.get_total_usage(user_id)
        return current_used + max(0, available_disk)

    def _check_apply_quota_and_disk(
        self, configured_limit: int, current_used: int, old_size: int, size: int
    ) -> int | None:
        """Validate prospective upload size and return effective byte headroom, or None if uncapped."""
        if size > 0 and is_over_quota(configured_limit, current_used, size - old_size):
            raise QuotaExceeded("Storage quota exceeded", ErrorCode.QUOTA_EXCEEDED)

        available_disk = self._blob_storage.get_available_bytes()
        if size > 0 and available_disk is not None and size > available_disk:
            raise QuotaExceeded(
                "Insufficient storage space available", ErrorCode.QUOTA_EXCEEDED
            )

        headroom: int | None = None
        if configured_limit > 0:
            headroom = max(old_size, configured_limit - current_used + old_size)
        if available_disk is not None:
            disk_headroom = max(0, available_disk)
            headroom = (
                disk_headroom if headroom is None else min(headroom, disk_headroom)
            )
        return headroom

    async def check_upload_apply_device(
        self, user: str, path_str: str, filename: str, size: int
    ) -> int | None:
        """Pre-flight quota and disk headroom check before issuing device upload URLs."""
        user_id, configured_limit = await self.resolve_user_quota(user)
        parent_path = extract_apply_parent_path(path_str, filename)

        async with self._session_manager.session() as session:
            vfs = VirtualFileSystem(session)
            existing = None
            if parent_path:
                parent_dir = await vfs.resolve_path(user_id, parent_path)
                if parent_dir:
                    if parent_dir.is_folder != "Y":
                        raise InvalidPath(
                            f"Target parent is not a directory: {parent_path}"
                        )
                    existing = await vfs.get_active_file(
                        user_id, parent_dir.id, filename
                    )
            else:
                existing = await vfs.get_active_file(user_id, 0, filename)
            current_used = await vfs.get_total_usage(user_id)
            old_size = existing.size if existing else 0

        return self._check_apply_quota_and_disk(
            configured_limit, current_used, old_size, size
        )

    async def check_upload_apply_web(
        self, user: str, directory_id: int, file_name: str, size: int
    ) -> int | None:
        """Pre-flight quota and disk headroom check before issuing Web upload URLs."""
        user_id, configured_limit = await self.resolve_user_quota(user)

        async with self._session_manager.session() as session:
            vfs = VirtualFileSystem(session)
            existing = await vfs.get_active_file(user_id, directory_id, file_name)
            current_used = await vfs.get_total_usage(user_id)
            old_size = existing.size if existing else 0

        return self._check_apply_quota_and_disk(
            configured_limit, current_used, old_size, size
        )

    async def _verify_staged_blob(self, inner_name: str, expected_md5: str) -> int:
        """Verify that a staged blob exists and matches `expected_md5`, returning its byte size."""
        try:
            metadata = await self._blob_storage.get_metadata(
                USER_DATA_BUCKET, inner_name, include_md5=True
            )
        except FileNotFoundError:
            raise FileNotFound(f"Blob {inner_name} not found")

        if metadata.content_md5 != expected_md5:
            raise HashMismatch(
                f"Hash mismatch: expected {expected_md5}, got {metadata.content_md5}"
            )
        return metadata.size

    async def _finalize_upload(
        self,
        file_name: str,
        source: NoteUploadSource,
        upsert_result: FileUpsertResult,
    ) -> None:
        """Record upload metrics and garbage-collect any superseded primary blob."""
        if file_name.lower().endswith(".note"):
            record_note_upload(source=source)
        if upsert_result.superseded_storage_key:
            await self._cleanup_blobs({upsert_result.superseded_storage_key})

    async def _resolve_device_target_lock_key(
        self, user_id: int, clean_path: str, filename: str
    ) -> str:
        """Compute the per-target lock key for a device upload, sharing keys with Web uploads when the parent exists."""
        if not clean_path:
            return f"vfs:{user_id}:0:{filename}"
        async with self._session_manager.session() as session:
            vfs = VirtualFileSystem(session)
            parent_dir = await vfs.resolve_path(user_id, clean_path)
            if parent_dir is not None:
                if parent_dir.is_folder != "Y":
                    raise InvalidPath(f"Target parent is not a directory: {clean_path}")
                return f"vfs:{user_id}:{parent_dir.id}:{filename}"
        return f"vfs-path:{user_id}:{clean_path}/{filename}"

    async def finish_device_upload(
        self,
        user: str,
        filename: str,
        path_str: str,
        content_hash: str,
        inner_name: str,
    ) -> UploadCommitResult:
        """Commit a staged device upload to VFS, enforcing quota and cleanup."""
        user_id, configured_limit = await self.resolve_user_quota(user)
        clean_path = path_str.strip("/")

        staging_lock = self._staging_locks.setdefault(inner_name, asyncio.Lock())
        async with staging_lock:
            blob_size = await self._verify_staged_blob(inner_name, content_hash)

            try:
                target_lock_key = await self._resolve_device_target_lock_key(
                    user_id, clean_path, filename
                )
                target_lock = self._staging_locks.setdefault(
                    target_lock_key, asyncio.Lock()
                )
                async with target_lock:
                    async with self._session_manager.session() as session:
                        vfs = VirtualFileSystem(session)
                        parent_id: int | None = 0 if not clean_path else None
                        existing = None
                        if clean_path:
                            parent_dir = await vfs.resolve_path(user_id, clean_path)
                            if parent_dir:
                                if parent_dir.is_folder != "Y":
                                    raise InvalidPath(
                                        f"Target parent is not a directory: {clean_path}"
                                    )
                                parent_id = parent_dir.id
                                existing = await vfs.get_active_file(
                                    user_id, parent_id, filename
                                )
                        else:
                            existing = await vfs.get_active_file(user_id, 0, filename)

                        if parent_id is not None and await vfs.exists(
                            user_id, parent_id, filename, "Y"
                        ):
                            raise InvalidPath(
                                f"Target path is an existing directory: {filename}"
                            )

                        current_used = await vfs.get_total_usage(user_id)
                        old_size = existing.size if existing else 0
                        if is_over_quota(
                            configured_limit, current_used, blob_size - old_size
                        ):
                            raise QuotaExceeded(
                                "Storage quota exceeded", ErrorCode.QUOTA_EXCEEDED
                            )

                        if parent_id is None:
                            parent_id = await vfs.ensure_directory_path(
                                user_id, clean_path
                            )
                            if await vfs.exists(user_id, parent_id, filename, "Y"):
                                raise InvalidPath(
                                    f"Target path is an existing directory: {filename}"
                                )

                        upsert_result = await self._upsert_vfs_file(
                            vfs=vfs,
                            user_id=user_id,
                            parent_id=parent_id,
                            name=filename,
                            size=blob_size,
                            md5=content_hash,
                            storage_key=inner_name,
                        )
                        canonical_full_path = await vfs.get_full_path(
                            user_id, upsert_result.node.id
                        )
            except FileError:
                await self._cleanup_blobs({inner_name})
                raise

        await self._finalize_upload(
            filename, NoteUploadSource.DEVICE_SYNC, upsert_result
        )
        full_path = f"{clean_path}/{filename}" if clean_path else filename
        events = build_file_upsert_events(
            user_id=user_id,
            upsert_result=upsert_result,
            vfs_full_path=canonical_full_path,
            note_file_path=full_path,
            defer_note_processing=True,
        )
        return UploadCommitResult(
            node=upsert_result.node, full_path=full_path, events=events
        )

    async def finish_web_upload(
        self,
        user: str,
        directory_id: int,
        file_name: str,
        md5: str,
        inner_name: str,
        *,
        overwrite: bool = True,
        expected_existing_md5: str | None = None,
        expected_file_id: int | None = None,
    ) -> UploadCommitResult:
        """Commit a staged Web or MCP upload to VFS with destination and CAS validation."""
        user_id, configured_limit = await self.resolve_user_quota(user)

        staging_lock = self._staging_locks.setdefault(inner_name, asyncio.Lock())
        target_lock = self._staging_locks.setdefault(
            f"vfs:{user_id}:{directory_id}:{file_name}", asyncio.Lock()
        )
        async with staging_lock, target_lock:
            blob_size = await self._verify_staged_blob(inner_name, md5)

            try:
                async with self._session_manager.session() as session:
                    vfs = VirtualFileSystem(session)
                    await self._validate_upload_destination(
                        vfs=vfs,
                        user_id=user_id,
                        directory_id=directory_id,
                        file_name=file_name,
                        blob_size=blob_size,
                        configured_limit=configured_limit,
                        overwrite=overwrite,
                        expected_existing_md5=expected_existing_md5,
                        expected_file_id=expected_file_id,
                    )
                    upsert_result = await self._upsert_vfs_file(
                        vfs=vfs,
                        user_id=user_id,
                        parent_id=directory_id,
                        name=file_name,
                        size=blob_size,
                        md5=md5,
                        storage_key=inner_name,
                    )
                    full_path = await vfs.get_full_path(user_id, upsert_result.node.id)
            except FileError:
                await self._cleanup_blobs({inner_name})
                raise

        await self._finalize_upload(file_name, NoteUploadSource.WEB, upsert_result)
        events = build_file_upsert_events(
            user_id=user_id,
            upsert_result=upsert_result,
            vfs_full_path=full_path,
            note_file_path=full_path,
            defer_note_processing=False,
        )
        return UploadCommitResult(
            node=upsert_result.node, full_path=full_path, events=events
        )

    async def _validate_upload_destination(
        self,
        *,
        vfs: VirtualFileSystem,
        user_id: int,
        directory_id: int,
        file_name: str,
        blob_size: int,
        configured_limit: int,
        overwrite: bool,
        expected_existing_md5: str | None = None,
        expected_file_id: int | None = None,
    ) -> None:
        """Validate parent folder, name collisions, overwrite policy, optimistic concurrency, and quota."""
        if directory_id != 0:
            parent = await vfs.get_node_by_id(user_id, directory_id)
            if parent is None:
                raise FileNotFound(f"Directory {directory_id} not found")
            if parent.is_folder != "Y":
                raise InvalidPath(f"Target {directory_id} is not a directory")

        if await vfs.exists(user_id, directory_id, file_name, "Y"):
            raise InvalidPath(f"Target path is an existing directory: {file_name}")

        existing = await vfs.get_active_file(user_id, directory_id, file_name)
        if expected_file_id is not None and (
            existing is None or existing.id != expected_file_id
        ):
            raise FileConflict(
                f"File {file_name!r} was moved, renamed, or deleted concurrently."
            )
        if expected_existing_md5 is not None:
            if existing is None:
                raise FileNotFound(f"File not found: {file_name}")
            if existing.md5 != expected_existing_md5:
                raise FileConflict(
                    f"File {file_name!r} was modified concurrently (expected md5 {expected_existing_md5}, found {existing.md5})."
                )
        if existing is not None and not overwrite:
            raise FileAlreadyExists(f"File already exists: {file_name}")

        current_used = await vfs.get_total_usage(user_id)
        old_size = existing.size if existing else 0
        if is_over_quota(configured_limit, current_used, blob_size - old_size):
            raise QuotaExceeded("Storage quota exceeded", ErrorCode.QUOTA_EXCEEDED)

    @staticmethod
    async def _upsert_vfs_file(
        vfs: VirtualFileSystem,
        user_id: int,
        parent_id: int,
        name: str,
        size: int,
        md5: str,
        storage_key: str,
    ) -> FileUpsertResult:
        """Create or update a VFS file node and record any superseded primary blob."""
        existing = await vfs.get_active_file(user_id, parent_id, name)
        was_existing = existing is not None
        old_storage_key: str | None = existing.storage_key if existing else None
        old_md5: str | None = existing.md5 if existing else None

        new_file = await vfs.create_or_update_file(
            user_id=user_id,
            parent_id=parent_id,
            name=name,
            size=size,
            md5=md5,
            storage_key=storage_key,
        )

        superseded_storage_key = (
            old_storage_key
            if old_storage_key and old_storage_key != storage_key
            else None
        )
        return FileUpsertResult(
            node=new_file,
            superseded_storage_key=superseded_storage_key,
            was_existing=was_existing,
            previous_md5=old_md5,
        )

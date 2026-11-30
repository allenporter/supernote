"""High-level file, folder, and recycle bin orchestration service.

`FileService` coordinates metadata operations in `supernote.server.services.vfs.VirtualFileSystem`
with physical blob lifecycle management in `supernote.server.services.blob.BlobStorage`
and quota checks in `supernote.server.services.user.UserService`. When `.note` files or
VFS entries are created, updated, moved, or deleted, `FileService` publishes domain
events (`NoteUpdatedEvent`, `VfsItemPurgedEvent`, `VfsItemCreatedEvent`, `BlobCleanupEvent`)
onto `supernote.server.events.LocalEventBus` so background processing and Socket.IO
clients stay synchronized. See `supernote.guides.architecture`.
"""

import asyncio
import logging
import time
import weakref
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession

from supernote.models.base import BooleanEnum, ErrorCode
from supernote.server.constants import (
    CATEGORY_CONTAINERS,
    RECYCLE_RETENTION_MS,
    USER_DATA_BUCKET,
)
from supernote.server.exceptions import (
    AccessDenied,
    FileAlreadyExists,
    FileConflict,
    FileError,
    FileNotFound,
    HashMismatch,
    InvalidPath,
    QuotaExceeded,
)

from ..db.models.file import RecycleFileDO, UserFileDO
from ..db.models.user import FALLBACK_QUOTA, UNLIMITED_QUOTA
from ..db.session import DatabaseSessionManager
from ..events import (
    BlobCleanupEvent,
    Event,
    LocalEventBus,
    NoteUpdatedEvent,
    VfsContentUpdatedEvent,
    VfsItemCopiedEvent,
    VfsItemCreatedEvent,
    VfsItemDeletedEvent,
    VfsItemMovedEvent,
    VfsItemPurgedEvent,
)
from ..metrics import (
    NoteUploadSource,
    init_oss_and_upload_metrics,
    record_note_upload,
)
from ..utils.image import is_processable_filename
from .blob import BlobStorage
from .user import UserService
from .vfs import VirtualFileSystem

logger = logging.getLogger(__name__)


__all__ = [
    "FileEntity",
    "FileService",
]


@dataclass
class FileEntity:
    """Domain object representing a file in the system."""

    id: int
    parent_id: int
    name: str
    is_folder: bool
    size: int
    md5: str | None
    create_time: int
    update_time: int
    # Contextual fields computed by the service. This should be the
    # full path of the file in the storage system with no leading or trailing slashes.
    full_path: str
    storage_key: str | None = None

    def __post_init__(self) -> None:
        self.full_path = self.full_path.strip("/")

    @property
    def parent_path(self) -> str:
        """Return the parent path of the file."""
        return str(Path(self.full_path).parent)

    @property
    def tag(self) -> str:
        """Return the tag of the file."""
        return "folder" if self.is_folder else "file"

    @property
    def sort_time(self) -> int:
        """Return the sort time of the file."""
        return self.update_time


def _join_path(base_path: str, name: str) -> str:
    """Join a normalized parent path with a relative path or filename."""
    clean_base = base_path.strip("/")
    return f"{clean_base}/{name}" if clean_base else name


def _to_file_entity(node: UserFileDO, full_path: str) -> FileEntity:
    """Convert a UserFileDO to a FileEntity."""
    return FileEntity(
        id=node.id,
        parent_id=node.directory_id,
        name=node.file_name,
        is_folder=bool(node.is_folder == "Y"),
        size=node.size,
        md5=node.md5,
        create_time=int(node.create_time),
        update_time=int(node.update_time),
        full_path=full_path,
        storage_key=node.storage_key,
    )


def _build_created_event(
    user_id: int, entity: FileEntity, *, full_path: str | None = None
) -> VfsItemCreatedEvent:
    """Build a VfsItemCreatedEvent from a FileEntity."""
    return VfsItemCreatedEvent(
        user_id=user_id,
        item_id=entity.id,
        parent_id=entity.parent_id,
        name=entity.name,
        is_folder=entity.is_folder,
        full_path=entity.full_path if full_path is None else full_path,
        size=entity.size,
        md5=entity.md5,
    )


def _build_deleted_event(user_id: int, entity: FileEntity) -> VfsItemDeletedEvent:
    """Build a VfsItemDeletedEvent from a FileEntity."""
    return VfsItemDeletedEvent(
        user_id=user_id,
        item_id=entity.id,
        parent_id=entity.parent_id,
        name=entity.name,
        full_path=entity.full_path,
        is_folder=entity.is_folder,
        size=entity.size,
        md5=entity.md5,
    )


def _build_moved_event(
    user_id: int,
    entity: FileEntity,
    *,
    original_parent_id: int,
    original_name: str,
    original_full_path: str,
) -> VfsItemMovedEvent:
    """Build a VfsItemMovedEvent from a moved or renamed FileEntity."""
    return VfsItemMovedEvent(
        user_id=user_id,
        item_id=entity.id,
        original_parent_id=original_parent_id,
        new_parent_id=entity.parent_id,
        original_name=original_name,
        new_name=entity.name,
        original_full_path=original_full_path,
        new_full_path=entity.full_path,
        is_folder=entity.is_folder,
        size=entity.size,
        md5=entity.md5,
    )


def _build_copied_event(
    user_id: int,
    entity: FileEntity,
    *,
    source_id: int,
    source_parent_id: int,
    original_name: str,
    original_full_path: str,
) -> VfsItemCopiedEvent:
    """Build a VfsItemCopiedEvent from a newly copied FileEntity."""
    return VfsItemCopiedEvent(
        user_id=user_id,
        source_id=source_id,
        new_id=entity.id,
        source_parent_id=source_parent_id,
        new_parent_id=entity.parent_id,
        original_name=original_name,
        new_name=entity.name,
        original_full_path=original_full_path,
        new_full_path=entity.full_path,
        is_folder=entity.is_folder,
        size=entity.size,
        md5=entity.md5,
    )


@dataclass
class RecycleEntity:
    """Domain object representing a file in the system."""

    id: int
    name: str
    is_folder: bool
    size: int
    delete_time: int

    @property
    def sort_time(self) -> int:
        """Return the sort time of the file."""
        return self.delete_time


def _to_recycle_entity(node: RecycleFileDO) -> RecycleEntity:
    """Convert a RecycleFileVO to a FileEntity."""
    return RecycleEntity(
        id=node.id,
        name=node.file_name,
        is_folder=bool(node.is_folder == "Y"),
        size=node.size,
        delete_time=int(node.delete_time),
    )


@dataclass
class PathInfo:
    """Domain object for path information."""

    path: str
    id_path: str


@dataclass
class FolderDetail:
    """Domain object for folder details with metadata."""

    entity: FileEntity
    has_subfolders: bool


@dataclass
class _FileUpsertResult:
    """Result of creating or updating a VFS file node, tracking any superseded blob to clean up."""

    node: UserFileDO
    superseded_storage_key: str | None = None
    was_existing: bool = False
    previous_md5: str | None = None


BlobReferenceProvider = Callable[[AsyncSession, set[str]], Awaitable[set[str]]]
"""Async callback returning the subset of candidate `USER_DATA_BUCKET` keys still referenced outside `UserFileDO`.

Exists so core `FileService` blob garbage collection (`cleanup_unreferenced_blobs`)
stays decoupled from component ORM tables (such as `SummaryDO.handwrite_inner_name`)
while still preventing deletion of physical blobs referenced by another component.
New components should prefer their own `BlobStorage` bucket rather than sharing
`USER_DATA_BUCKET`.
"""


class FileService:
    """File service."""

    def __init__(
        self,
        storage_root: Path,
        blob_storage: BlobStorage,
        user_service: UserService,
        session_manager: DatabaseSessionManager,
        event_bus: LocalEventBus | None = None,
        default_user_quota: int = UNLIMITED_QUOTA,
    ) -> None:
        """Initialize the file service."""
        self.storage_root = storage_root
        self.blob_storage = blob_storage
        self.user_service = user_service
        self.session_manager = session_manager
        self.event_bus = event_bus
        self.default_user_quota = default_user_quota
        self._staging_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = (
            weakref.WeakValueDictionary()
        )
        self._blob_cleanup_subscribed = False
        self._blob_reference_providers: list[BlobReferenceProvider] = []
        init_oss_and_upload_metrics()

    def register_blob_reference_provider(
        self, provider: BlobReferenceProvider
    ) -> Callable[[], None]:
        """Register a provider that protects component-referenced `USER_DATA_BUCKET` blobs during GC.

        Components that store pointers to blobs in the shared `USER_DATA_BUCKET`
        outside `UserFileDO` register a `BlobReferenceProvider` during `async_setup`
        so `cleanup_unreferenced_blobs` checks their tables before deleting a
        physical blob—without forcing core `FileService` to import component models.
        Returns an idempotent unregister callback to invoke during `async_stop`.
        """
        if provider not in self._blob_reference_providers:
            self._blob_reference_providers.append(provider)

        def _unregister() -> None:
            if provider in self._blob_reference_providers:
                self._blob_reference_providers.remove(provider)

        return _unregister

    async def start(self) -> None:
        """Subscribe to asynchronous blob cleanup events."""
        if self.event_bus is not None and not self._blob_cleanup_subscribed:
            self.event_bus.subscribe(BlobCleanupEvent, self.handle_blob_cleanup)
            self._blob_cleanup_subscribed = True

    async def handle_blob_cleanup(self, event: BlobCleanupEvent) -> None:
        """Clean up unreferenced user data blobs asynchronously."""
        await self.cleanup_unreferenced_blobs(event.storage_keys)

    async def _publish_events(self, events: Sequence[Event]) -> None:
        """Publish domain events when an event bus is configured."""
        if not self.event_bus:
            return
        for event in events:
            await self.event_bus.publish(event)

    @staticmethod
    async def _list_entries(
        vfs: VirtualFileSystem,
        user_id: int,
        parent_id: int,
        base_path: str,
        *,
        recursive: bool,
    ) -> list[FileEntity]:
        """List flat or recursive VFS entries under `parent_id` with paths joined to `base_path`."""
        if recursive:
            recursive_list = await vfs.list_recursive(user_id, parent_id)
            return [
                _to_file_entity(item, _join_path(base_path, rel_path))
                for item, rel_path in recursive_list
            ]
        do_list = await vfs.list_directory(user_id, parent_id)
        return [
            _to_file_entity(item, _join_path(base_path, item.file_name))
            for item in do_list
        ]

    @staticmethod
    async def _get_mutable_node(
        vfs: VirtualFileSystem,
        user_id: int,
        item_id: int,
        *,
        action: str,
        not_found_message: str,
    ) -> UserFileDO:
        """Fetch a user's VFS node and reject mutations against immutable system directories."""
        node = await vfs.get_node_by_id(user_id, item_id)
        if not node:
            raise FileNotFound(not_found_message)
        if await vfs.is_system_directory(user_id, node):
            raise AccessDenied(f"Cannot {action} system directory: {node.file_name}")
        return node

    async def list_folder(
        self, user: str, path_str: str, recursive: bool = False
    ) -> list[FileEntity]:
        """List files in a folder for a specific user using VFS."""
        user_id = await self.user_service.get_user_id(user)
        async with self.session_manager.session() as session:
            vfs = VirtualFileSystem(session)
            clean_path = path_str.strip("/")
            parent_id = 0
            if clean_path:
                if (node := await vfs.resolve_path(user_id, clean_path)) is None:
                    raise FileNotFound(f"Path not found: {clean_path}")
                if node.is_folder != "Y":
                    raise InvalidPath(f"Not a folder: {clean_path}")
                parent_id = node.id
            return await self._list_entries(
                vfs, user_id, parent_id, clean_path, recursive=recursive
            )

    async def list_folder_by_id(
        self, user: str, folder_id: int, recursive: bool = False
    ) -> list[FileEntity]:
        """List files in a folder by ID for a specific user using VFS."""
        user_id = await self.user_service.get_user_id(user)
        async with self.session_manager.session() as session:
            vfs = VirtualFileSystem(session)
            if folder_id != 0:
                node = await vfs.get_node_by_id(user_id, folder_id)
                if not node:
                    raise FileNotFound(f"Folder ID {folder_id} not found")
                if node.is_folder != "Y":
                    raise InvalidPath(f"ID {folder_id} is not a folder")
            base_path = await vfs.get_full_path(user_id, folder_id)
            return await self._list_entries(
                vfs, user_id, folder_id, base_path, recursive=recursive
            )

    async def get_file_info(self, user: str, path_str: str) -> FileEntity | None:
        """Get file info by path or ID for a specific user using VFS."""
        user_id = await self.user_service.get_user_id(user)

        # Handle Root
        clean_path = path_str.strip("/")
        if not clean_path:
            # Virtual root directory
            return FileEntity(
                id=0,
                parent_id=-1,  # No parent
                name="",
                is_folder=True,
                size=0,
                md5=None,
                create_time=0,
                update_time=0,
                full_path="",
            )

        async with self.session_manager.session() as session:
            vfs = VirtualFileSystem(session)
            node = await vfs.resolve_path(user_id, path_str)
            if not node:
                return None

            # Always resolve the canonical path from the node structure
            full_path = await vfs.get_full_path(user_id, node.id)

            return _to_file_entity(node, full_path)

    async def get_file_info_by_id(self, user: str, file_id: int) -> FileEntity | None:
        """Get file info by path or ID for a specific user using VFS."""
        user_id = await self.user_service.get_user_id(user)
        async with self.session_manager.session() as session:
            vfs = VirtualFileSystem(session)
            node = await vfs.get_node_by_id(user_id, file_id)
            if not node:
                return None

            # Always resolve the canonical path from the node structure.
            # This may do a bunch of queries.
            full_path = await vfs.get_full_path(user_id, node.id)

            return _to_file_entity(node, full_path)

    async def get_path_info(self, user: str, node_id: int) -> PathInfo:
        """Resolve both full path and ID path for a node.

        Rules:
        - Both path and idPath do not have any starting or trailing slashes.
        - idPath includes the terminal item ID.
        - idPath does NOT start with the root ID (0/).
        """
        user_id = await self.user_service.get_user_id(user)
        async with self.session_manager.session() as session:
            vfs = VirtualFileSystem(session)

            # Resolve paths by walking up to root (directory_id=0)
            path_parts: list[str] = []
            id_path_parts: list[str] = []

            curr_id = node_id
            while curr_id != 0:
                node = await vfs.get_node_by_id(user_id, curr_id)
                if not node:
                    break
                path_parts.insert(0, node.file_name)
                id_path_parts.insert(0, str(node.id))
                curr_id = node.directory_id

            # Construct paths
            path = "/".join(path_parts).strip()
            id_path = "/".join(id_path_parts).strip()
            return PathInfo(path=path, id_path=id_path)

    @staticmethod
    def _extract_apply_parent_path(path_str: str, filename: str) -> str:
        """Normalize parent directory path from a device upload-apply path."""
        clean = path_str.strip("/")
        if clean == filename:
            return ""
        suffix = f"/{filename}"
        if clean.endswith(suffix):
            return clean[: -len(suffix)].strip("/")
        return clean

    def _check_apply_quota_and_disk(
        self, configured_limit: int, current_used: int, old_size: int, size: int
    ) -> None:
        """Validate prospective upload size against configured quota and free disk space."""
        net_change = size - old_size
        if (
            configured_limit > 0
            and net_change > 0
            and current_used + net_change > configured_limit
        ):
            raise QuotaExceeded("Storage quota exceeded", ErrorCode.QUOTA_EXCEEDED)

        available_disk = self.blob_storage.get_available_bytes()
        if available_disk is not None and size > available_disk:
            raise QuotaExceeded(
                "Insufficient storage space available", ErrorCode.QUOTA_EXCEEDED
            )

    @staticmethod
    def _is_commit_over_quota(
        configured_limit: int, current_used: int, net_change: int
    ) -> bool:
        """Check whether committing a staged blob would exceed the configured quota."""
        return (
            configured_limit > 0
            and net_change > 0
            and current_used + net_change > configured_limit
        )

    async def check_upload_apply_device(
        self, user: str, path_str: str, filename: str, size: int
    ) -> None:
        """Pre-flight quota and disk headroom check before issuing device upload URLs."""
        if size <= 0:
            return
        user_id, configured_limit = await self._resolve_user_quota(user)
        parent_path = self._extract_apply_parent_path(path_str, filename)

        async with self.session_manager.session() as session:
            vfs = VirtualFileSystem(session)
            existing = None
            if parent_path:
                parent_dir = await vfs.resolve_path(user_id, parent_path)
                if parent_dir:
                    existing = await vfs.get_active_file(
                        user_id, parent_dir.id, filename
                    )
            else:
                existing = await vfs.get_active_file(user_id, 0, filename)
            current_used = await vfs.get_total_usage(user_id)
            old_size = existing.size if existing else 0

        self._check_apply_quota_and_disk(configured_limit, current_used, old_size, size)

    async def check_upload_apply_web(
        self, user: str, directory_id: int, file_name: str, size: int
    ) -> None:
        """Pre-flight quota and disk headroom check before issuing Web upload URLs."""
        if size <= 0:
            return
        user_id, configured_limit = await self._resolve_user_quota(user)

        async with self.session_manager.session() as session:
            vfs = VirtualFileSystem(session)
            existing = await vfs.get_active_file(user_id, directory_id, file_name)
            current_used = await vfs.get_total_usage(user_id)
            old_size = existing.size if existing else 0

        self._check_apply_quota_and_disk(configured_limit, current_used, old_size, size)

    async def finish_upload(
        self,
        user: str,
        filename: str,
        path_str: str,
        content_hash: str,
        inner_name: str,
    ) -> FileEntity:
        """Finish upload for a specific user."""
        user_id, configured_limit = await self._resolve_user_quota(user)

        staging_lock = self._staging_locks.setdefault(inner_name, asyncio.Lock())
        async with staging_lock:
            # Verify blob and get metadata
            # We need MD5 to verify integrity
            try:
                metadata = await self.blob_storage.get_metadata(
                    USER_DATA_BUCKET, inner_name, include_md5=True
                )
            except FileNotFoundError:
                raise FileNotFound(f"Blob {inner_name} not found")

            if metadata.content_md5 != content_hash:
                raise HashMismatch(
                    f"Hash mismatch: expected {content_hash}, got {metadata.content_md5}"
                )

            blob_size = metadata.size

            # Create metadata in VFS
            async with self.session_manager.session() as session:
                vfs = VirtualFileSystem(session)
                clean_path = path_str.strip("/")
                parent_id: int | None = 0 if not clean_path else None
                existing = None
                if clean_path:
                    parent_dir = await vfs.resolve_path(user_id, clean_path)
                    if parent_dir:
                        parent_id = parent_dir.id
                        existing = await vfs.get_active_file(
                            user_id, parent_id, filename
                        )
                else:
                    existing = await vfs.get_active_file(user_id, 0, filename)

                current_used = await vfs.get_total_usage(user_id)
                old_size = existing.size if existing else 0
                net_change = blob_size - old_size

                if self._is_commit_over_quota(
                    configured_limit, current_used, net_change
                ):
                    is_over_quota = True
                else:
                    is_over_quota = False
                    if parent_id is None:
                        parent_id = await vfs.ensure_directory_path(user_id, clean_path)

                    upsert_result = await self._upsert_vfs_file(
                        vfs=vfs,
                        user_id=user_id,
                        parent_id=parent_id,
                        name=filename,
                        size=blob_size,
                        md5=content_hash,
                        storage_key=inner_name,
                    )
                    new_file = upsert_result.node
                    canonical_full_path = await vfs.get_full_path(user_id, new_file.id)

            if is_over_quota:
                await self.cleanup_unreferenced_blobs({inner_name})
                raise QuotaExceeded("Storage quota exceeded", ErrorCode.QUOTA_EXCEEDED)

        if filename.lower().endswith(".note"):
            record_note_upload(source=NoteUploadSource.DEVICE_SYNC)

        if upsert_result.superseded_storage_key:
            await self.cleanup_unreferenced_blobs(
                {upsert_result.superseded_storage_key}
            )

        # Construct response
        clean_path = path_str.strip("/")
        full_path = f"{clean_path}/{filename}" if clean_path else filename
        entity = _to_file_entity(new_file, full_path)

        # Emit domain events (fire and forget)
        if self.event_bus:
            await self._publish_file_upsert_events(
                user_id=user_id,
                upsert_result=upsert_result,
                vfs_full_path=canonical_full_path,
                note_file_path=full_path,
                defer_note_processing=True,
            )

        return entity

    async def upload_finish_web(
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
    ) -> FileEntity:
        """Finish upload (Web API and MCP uploads).

        TODO(#444): Add a dedicated upload-source metric label if MCP uploads
        need separate tracking from Web.
        """
        user_id, configured_limit = await self._resolve_user_quota(user)

        staging_lock = self._staging_locks.setdefault(inner_name, asyncio.Lock())
        target_lock = self._staging_locks.setdefault(
            f"vfs:{user_id}:{directory_id}:{file_name}", asyncio.Lock()
        )
        async with staging_lock, target_lock:
            # Check/promote blob and verify integrity
            try:
                metadata = await self.blob_storage.get_metadata(
                    USER_DATA_BUCKET, inner_name, include_md5=True
                )
            except FileNotFoundError:
                raise FileNotFound(f"Blob {inner_name} not found")

            if metadata.content_md5 != md5:
                # Note: The Web API might not expect a HashMismatch error, but it's correct for integrity.
                # Convert to appropriate error if needed, but HashMismatch is fine for now.
                raise HashMismatch(
                    f"Hash mismatch: expected {md5}, got {metadata.content_md5}"
                )

            blob_size = metadata.size

            # Validate VFS destination invariants and commit node
            try:
                async with self.session_manager.session() as session:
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
                    new_file = upsert_result.node
            except FileError:
                await self.cleanup_unreferenced_blobs({inner_name})
                raise

        if file_name.lower().endswith(".note"):
            record_note_upload(source=NoteUploadSource.WEB)

        if upsert_result.superseded_storage_key:
            await self.cleanup_unreferenced_blobs(
                {upsert_result.superseded_storage_key}
            )

        full_path = await self.get_full_path_by_node(user_id, new_file.id)

        # Emit domain events (fire and forget)
        if self.event_bus:
            await self._publish_file_upsert_events(
                user_id=user_id,
                upsert_result=upsert_result,
                vfs_full_path=full_path,
                note_file_path=full_path,
                defer_note_processing=False,
            )

        return _to_file_entity(new_file, full_path)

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
        """Validate parent folder, name collisions, overwrite policy, optimistic concurrency, and quota before committing."""
        if directory_id != 0:
            parent = await vfs.get_node_by_id(user_id, directory_id)
            if parent is None:
                raise FileNotFound(f"Directory {directory_id} not found")
            if parent.is_folder != "Y":
                raise InvalidPath(f"Target {directory_id} is not a directory")

        if await vfs._check_exists(user_id, directory_id, file_name, "Y"):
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
        if self._is_commit_over_quota(
            configured_limit, current_used, blob_size - old_size
        ):
            raise QuotaExceeded("Storage quota exceeded", ErrorCode.QUOTA_EXCEEDED)

    async def _publish_file_upsert_events(
        self,
        *,
        user_id: int,
        upsert_result: _FileUpsertResult,
        vfs_full_path: str,
        note_file_path: str,
        defer_note_processing: bool,
    ) -> None:
        """Publish VFS create/content-update and note processing events for a committed file upload."""
        if not self.event_bus:
            return
        node = upsert_result.node
        if upsert_result.was_existing:
            if upsert_result.previous_md5 != node.md5:
                await self.event_bus.publish(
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
            await self.event_bus.publish(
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
            await self.event_bus.publish(
                NoteUpdatedEvent(
                    file_id=node.id,
                    user_id=user_id,
                    file_path=note_file_path,
                    defer_processing=defer_note_processing,
                )
            )

    async def _upsert_vfs_file(
        self,
        vfs: VirtualFileSystem,
        user_id: int,
        parent_id: int,
        name: str,
        size: int,
        md5: str,
        storage_key: str,
    ) -> _FileUpsertResult:
        """Create or update a VFS file node and record any superseded artifacts to clean up."""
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

        return _FileUpsertResult(
            node=new_file,
            superseded_storage_key=superseded_storage_key,
            was_existing=was_existing,
            previous_md5=old_md5,
        )

    async def create_directory(self, user: str, path: str) -> FileEntity:
        """Create a directory for a specific user using VFS."""
        user_id = await self.user_service.get_user_id(user)
        rel_path = path.strip("/")
        if not rel_path:
            raise InvalidPath("Cannot create root directory")

        async with self.session_manager.session() as session:
            vfs = VirtualFileSystem(session)
            existed = await vfs.resolve_path(user_id, rel_path) is not None
            node_id = await vfs.ensure_directory_path(user_id, rel_path)
            node = await vfs.get_node_by_id(user_id, node_id)
            if not node:
                raise FileError(f"Failed to create directory: {rel_path}")
            canonical_full_path = await vfs.get_full_path(user_id, node.id)
            entity = _to_file_entity(node, rel_path)

        if not existed:
            await self._publish_events(
                [_build_created_event(user_id, entity, full_path=canonical_full_path)]
            )
        return entity

    async def create_directory_by_id(
        self, user: str, parent_id: int, name: str
    ) -> FileEntity:
        """Create a directory by parent ID for a specific user."""
        user_id = await self.user_service.get_user_id(user)
        async with self.session_manager.session() as session:
            vfs = VirtualFileSystem(session)
            existed = await vfs._check_exists(user_id, parent_id, name, "Y")
            new_dir = await vfs.create_directory(user_id, parent_id, name)
            full_path = await vfs.get_full_path(user_id, new_dir.id)
            entity = _to_file_entity(new_dir, full_path)

        if not existed:
            await self._publish_events([_build_created_event(user_id, entity)])
        return entity

    async def delete_item(self, email: str, id: int) -> FileEntity:
        """Delete a file or directory for a specific user using VFS."""
        user_id = await self.user_service.get_user_id(email)
        async with self.session_manager.session() as session:
            vfs = VirtualFileSystem(session)
            node = await self._get_mutable_node(
                vfs,
                user_id,
                id,
                action="delete",
                not_found_message=f"Node {id} not found for user {email}",
            )
            entity = _to_file_entity(node, await vfs.get_full_path(user_id, node.id))
            if not await vfs.delete_node(user_id, id):
                raise FileNotFound(f"Node {id} not found for user {email}")

        await self.prune_expired_recycle(user_id)
        await self._publish_events([_build_deleted_event(user_id, entity)])
        return entity

    async def delete_items(self, user: str, id_list: list[int], parent_id: int) -> None:
        """Delete files or directories for a specific user using VFS (Web API)."""
        user_id = await self.user_service.get_user_id(user)
        deleted_events: list[VfsItemDeletedEvent] = []
        async with self.session_manager.session() as session:
            vfs = VirtualFileSystem(session)
            for file_id in id_list:
                node = await vfs.get_node_by_id(user_id, file_id)
                if not node:
                    continue

                if node.directory_id != parent_id:
                    # Special case for flattened Web API: allow parent_id=0 for children of category containers.
                    parent_node = (
                        await vfs.get_node_by_id(user_id, node.directory_id)
                        if parent_id == 0
                        else None
                    )
                    if not (
                        parent_node and parent_node.file_name in CATEGORY_CONTAINERS
                    ):
                        raise InvalidPath(
                            f"File {file_id} is not in directory {parent_id}"
                        )

                if await vfs.is_system_directory(user_id, node):
                    raise AccessDenied(
                        f"Cannot delete system directory: {node.file_name}"
                    )

                entity = _to_file_entity(
                    node, await vfs.get_full_path(user_id, node.id)
                )
                if await vfs.delete_node(user_id, file_id):
                    deleted_events.append(_build_deleted_event(user_id, entity))

        await self.prune_expired_recycle(user_id)
        await self._publish_events(deleted_events)

    async def get_storage_usage(self, user: str) -> int:
        """Get total storage usage for a specific user using VFS."""
        user_id = await self.user_service.get_user_id(user)
        async with self.session_manager.session() as session:
            vfs = VirtualFileSystem(session)
            return await vfs.get_total_usage(user_id)

    async def get_storage_quota(self, user: str) -> int:
        """Get effective total storage capacity in bytes for a specific user.

        Returns the user's configured byte cap when set (> 0), or ``used + available_disk``
        when uncapped (falling back to ``FALLBACK_QUOTA`` if backend free space is unknown).
        """
        user_id, configured_limit = await self._resolve_user_quota(user)
        if configured_limit > 0:
            return configured_limit

        available_disk = self.blob_storage.get_available_bytes()
        if available_disk is None:
            return FALLBACK_QUOTA

        async with self.session_manager.session() as session:
            vfs = VirtualFileSystem(session)
            current_used = await vfs.get_total_usage(user_id)
        return current_used + max(0, available_disk)

    async def _resolve_user_quota(self, user: str) -> tuple[int, int]:
        """Resolve user ID and configured byte quota via UserService (0 when uncapped)."""
        user_do = await self.user_service.get_user_by_email(user)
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

    async def is_empty(self, user: str) -> bool:
        """Check if user storage is empty using VFS."""
        user_id = await self.user_service.get_user_id(user)
        async with self.session_manager.session() as session:
            vfs = VirtualFileSystem(session)
            return await vfs.is_empty(user_id)

    async def move_items(
        self,
        user: str,
        id_list: list[int],
        target_parent_id: int,
    ) -> None:
        """Batch move items for a specific user."""
        user_id = await self.user_service.get_user_id(user)
        moved_events: list[VfsItemMovedEvent] = []

        async with self.session_manager.session() as session:
            vfs = VirtualFileSystem(session)
            for item_id in id_list:
                node = await self._get_mutable_node(
                    vfs,
                    user_id,
                    item_id,
                    action="move",
                    not_found_message=f"Source item {item_id} not found",
                )
                original_parent_id = node.directory_id
                original_name = node.file_name
                original_full_path = await vfs.get_full_path(user_id, node.id)

                moved_node = await vfs.move_node(
                    user_id,
                    item_id,
                    target_parent_id,
                    node.file_name,
                    autorename=True,
                )
                if moved_node and (
                    original_parent_id != moved_node.directory_id
                    or original_name != moved_node.file_name
                ):
                    entity = _to_file_entity(
                        moved_node, await vfs.get_full_path(user_id, moved_node.id)
                    )
                    moved_events.append(
                        _build_moved_event(
                            user_id,
                            entity,
                            original_parent_id=original_parent_id,
                            original_name=original_name,
                            original_full_path=original_full_path,
                        )
                    )

        await self._publish_events(moved_events)

    async def move_item(
        self, user: str, item_id: int, to_path: str, autorename: bool = False
    ) -> FileEntity:
        """Move a file or directory for a specific user using VFS."""
        user_id = await self.user_service.get_user_id(user)

        async with self.session_manager.session() as session:
            vfs = VirtualFileSystem(session)
            node = await self._get_mutable_node(
                vfs,
                user_id,
                item_id,
                action="move",
                not_found_message=f"Source item {item_id} not found",
            )
            original_parent_id = node.directory_id
            original_name = node.file_name
            original_full_path = await vfs.get_full_path(user_id, node.id)

            new_node = await vfs.move_node_to_path(
                user_id, item_id, to_path, autorename
            )
            if not new_node:
                raise FileError(f"Moving item {item_id} to {to_path} failed")
            entity = _to_file_entity(
                new_node, await vfs.get_full_path(user_id, new_node.id)
            )

        if original_parent_id != entity.parent_id or original_name != entity.name:
            await self._publish_events(
                [
                    _build_moved_event(
                        user_id,
                        entity,
                        original_parent_id=original_parent_id,
                        original_name=original_name,
                        original_full_path=original_full_path,
                    )
                ]
            )
        return entity

    async def copy_items(
        self,
        user: str,
        id_list: list[int],
        target_parent_id: int,
    ) -> None:
        """Batch copy items for a specific user."""
        user_id = await self.user_service.get_user_id(user)
        copied_events: list[VfsItemCopiedEvent] = []

        async with self.session_manager.session() as session:
            vfs = VirtualFileSystem(session)
            for item_id in id_list:
                node = await self._get_mutable_node(
                    vfs,
                    user_id,
                    item_id,
                    action="copy",
                    not_found_message=f"Source item {item_id} not found",
                )
                source_parent_id = node.directory_id
                original_name = node.file_name
                original_full_path = await vfs.get_full_path(user_id, node.id)

                new_node = await vfs.copy_node(
                    user_id,
                    item_id,
                    target_parent_id,
                    autorename=True,
                    new_name=node.file_name,
                )
                if new_node:
                    entity = _to_file_entity(
                        new_node, await vfs.get_full_path(user_id, new_node.id)
                    )
                    copied_events.append(
                        _build_copied_event(
                            user_id,
                            entity,
                            source_id=item_id,
                            source_parent_id=source_parent_id,
                            original_name=original_name,
                            original_full_path=original_full_path,
                        )
                    )

        await self._publish_events(copied_events)

    async def copy_item(
        self, email: str, id: int, to_path: str, autorename: bool
    ) -> FileEntity:
        """Copy a file or directory for a specific user using VFS."""
        user_id = await self.user_service.get_user_id(email)

        async with self.session_manager.session() as session:
            vfs = VirtualFileSystem(session)
            node = await self._get_mutable_node(
                vfs,
                user_id,
                id,
                action="copy",
                not_found_message=f"Source {id} not found",
            )
            source_parent_id = node.directory_id
            original_name = node.file_name
            original_full_path = await vfs.get_full_path(user_id, node.id)

            clean_to_path = to_path.strip("/")
            parent_id = 0
            new_name = node.file_name

            if clean_to_path:
                dest_node = await vfs.resolve_path(user_id, clean_to_path)
                if dest_node and dest_node.is_folder == "Y":
                    parent_id = dest_node.id
                else:
                    parts = clean_to_path.rsplit("/", 1)
                    if len(parts) == 2:
                        parent_path, new_name = parts
                        parent_id = await vfs.ensure_directory_path(
                            user_id, parent_path
                        )
                    else:
                        new_name = parts[0]
                        parent_id = 0

            new_node = await vfs.copy_node(
                user_id, id, parent_id, autorename=autorename, new_name=new_name
            )
            if not new_node:
                raise FileError(f"Copying item {id} to {parent_id} failed")
            entity = _to_file_entity(
                new_node, await vfs.get_full_path(user_id, new_node.id)
            )

        await self._publish_events(
            [
                _build_copied_event(
                    user_id,
                    entity,
                    source_id=id,
                    source_parent_id=source_parent_id,
                    original_name=original_name,
                    original_full_path=original_full_path,
                )
            ]
        )
        return entity

    async def rename_item(self, user: str, id: int, new_name: str) -> None:
        """Rename a file or directory for a specific user using VFS."""
        user_id = await self.user_service.get_user_id(user)

        async with self.session_manager.session() as session:
            vfs = VirtualFileSystem(session)
            node = await self._get_mutable_node(
                vfs,
                user_id,
                id,
                action="rename",
                not_found_message="Source not found",
            )
            if await vfs._check_exists(
                user_id, node.directory_id, new_name, node.is_folder
            ):
                raise FileAlreadyExists("File already exists")

            original_parent_id = node.directory_id
            original_name = node.file_name
            original_full_path = await vfs.get_full_path(user_id, node.id)

            await vfs.move_node(
                user_id, id, node.directory_id, new_name, autorename=False
            )
            entity = _to_file_entity(node, await vfs.get_full_path(user_id, node.id))

        if original_name != entity.name:
            await self._publish_events(
                [
                    _build_moved_event(
                        user_id,
                        entity,
                        original_parent_id=original_parent_id,
                        original_name=original_name,
                        original_full_path=original_full_path,
                    )
                ]
            )

    async def get_folders_by_ids(
        self, user: str, parent_id: int, id_list: list[int]
    ) -> list[FolderDetail]:
        """Get details for a list of folders, specialized for Move/Copy dialogs.

        Rules:
        1. id_list is an EXCLUSION filter.
        2. has_subfolders is True if it has subfolders.
        """
        user_id = await self.user_service.get_user_id(user)
        results: list[FolderDetail] = []

        async with self.session_manager.session() as session:
            vfs = VirtualFileSystem(session)
            raw_nodes = await vfs.list_directory(user_id, parent_id)
            nodes = [
                n
                for n in raw_nodes
                if n.is_folder == BooleanEnum.YES and n.id not in id_list
            ]
            if not nodes:
                return results

            base_path = await vfs.get_full_path(user_id, parent_id)
            for node in nodes:
                children = await vfs.list_directory(user_id, node.id)
                has_subfolders = any(c.is_folder == BooleanEnum.YES for c in children)
                entity = _to_file_entity(node, _join_path(base_path, node.file_name))
                results.append(
                    FolderDetail(entity=entity, has_subfolders=has_subfolders)
                )

        return results

    async def get_full_path_by_node(self, user_id: int, node_id: int) -> str:
        """Helper to get full path for a node."""
        async with self.session_manager.session() as session:
            vfs = VirtualFileSystem(session)
            return await vfs.get_full_path(user_id, node_id)

    async def list_recycle(self, user: str) -> list[RecycleEntity]:
        """List files in recycle bin for a specific user using VFS."""
        user_id = await self.user_service.get_user_id(user)
        await self.prune_expired_recycle(user_id)

        recycle_files: list[RecycleEntity] = []

        async with self.session_manager.session() as session:
            vfs = VirtualFileSystem(session)
            items = await vfs.list_recycle(user_id)

            for item in items:
                recycle_files.append(_to_recycle_entity(item))

        return recycle_files

    async def prune_expired_recycle(self, user_id: int) -> None:
        """Opportunistically purge recycle bin entries older than the retention window."""
        cutoff_ms = int(time.time() * 1000) - RECYCLE_RETENTION_MS
        await self.purge_recycle(user_id=user_id, older_than_ms=cutoff_ms)

    async def cleanup_unreferenced_blobs(self, candidate_keys: set[str]) -> None:
        """Delete candidate keys from USER_DATA_BUCKET not referenced by VFS or registered providers."""
        clean_keys = {k for k in candidate_keys if k}
        if not clean_keys:
            return

        async with self.session_manager.session() as session:
            vfs = VirtualFileSystem(session)
            blobs_to_delete = await vfs.get_unreferenced_storage_keys(clean_keys)
            for provider in list(self._blob_reference_providers):
                if not blobs_to_delete:
                    break
                referenced = await provider(session, blobs_to_delete)
                blobs_to_delete -= referenced

        for blob_key in blobs_to_delete:
            try:
                await self.blob_storage.delete(USER_DATA_BUCKET, blob_key)
            except (FileNotFoundError, OSError) as e:
                logger.warning(f"Failed to delete blob {blob_key}: {e}")

    async def purge_recycle(
        self,
        user_id: int,
        recycle_ids: list[int] | None = None,
        older_than_ms: int | None = None,
    ) -> None:
        """Permanently purge items from recycle bin with reference-counted blob cleanup and event publishing."""
        async with self.session_manager.session() as session:
            vfs = VirtualFileSystem(session)
            purged_nodes = await vfs.purge_recycle(
                user_id=user_id,
                recycle_ids=recycle_ids,
                older_than_ms=older_than_ms,
            )
            if not purged_nodes:
                return

            candidate_keys = {
                n.storage_key
                for n in purged_nodes
                if n.is_folder == "N" and n.storage_key
            }

        await self.cleanup_unreferenced_blobs(candidate_keys)

        await self._publish_events(
            [
                VfsItemPurgedEvent(
                    item_id=node.id,
                    user_id=node.user_id,
                    name=node.file_name,
                    is_folder=node.is_folder == "Y",
                    md5=node.md5,
                )
                for node in purged_nodes
            ]
        )

    async def delete_from_recycle(self, user: str, id_list: list[int]) -> None:
        """Permanently delete items from recycle bin for a specific user using VFS."""
        user_id = await self.user_service.get_user_id(user)
        await self.purge_recycle(user_id=user_id, recycle_ids=id_list)

    async def revert_from_recycle(self, user: str, id_list: list[int]) -> None:
        """Restore items from recycle bin for a specific user using VFS."""
        user_id = await self.user_service.get_user_id(user)
        restored_events: list[VfsItemCreatedEvent] = []
        async with self.session_manager.session() as session:
            vfs = VirtualFileSystem(session)
            recycle_map = {r.id: r.file_id for r in await vfs.list_recycle(user_id)}
            for recycle_id in id_list:
                restored = await vfs.restore_node(user_id, recycle_id)
                file_id = recycle_map.get(recycle_id)
                if restored and file_id is not None:
                    node = await vfs.get_node_by_id(user_id, file_id)
                    if node is not None:
                        entity = _to_file_entity(
                            node, await vfs.get_full_path(user_id, node.id)
                        )
                        restored_events.append(_build_created_event(user_id, entity))
        await self._publish_events(restored_events)

    async def clear_recycle(self, user: str) -> None:
        """Empty the recycle bin for a specific user using VFS."""
        user_id = await self.user_service.get_user_id(user)
        await self.purge_recycle(user_id=user_id)

    async def search_files(self, user: str, keyword: str) -> list[FileEntity]:
        """Search for files matching the keyword in user's storage.

        Args:
            user: User email.
            keyword: Search keyword.
        """
        user_id = await self.user_service.get_user_id(user)
        results: list[FileEntity] = []

        async with self.session_manager.session() as session:
            vfs = VirtualFileSystem(session)
            do_list = await vfs.search_files(user_id, keyword)
            parent_paths: dict[int, str] = {0: ""}

            for item in do_list:
                dir_id = item.directory_id
                if dir_id not in parent_paths:
                    parent_paths[dir_id] = await vfs.get_full_path(user_id, dir_id)
                results.append(
                    _to_file_entity(
                        item, _join_path(parent_paths[dir_id], item.file_name)
                    )
                )

        return results

    async def query_file_list(
        self,
        user: str,
        directory_id: int,
    ) -> list[FileEntity]:
        """Query files in a directory for a specific user."""
        user_id = await self.user_service.get_user_id(user)

        async with self.session_manager.session() as session:
            vfs = VirtualFileSystem(session)
            items = await vfs.list_directory(user_id, directory_id)
            if not items:
                return []

            folder_ids = [item.id for item in items if item.is_folder == "Y"]
            folder_sizes = (
                await vfs.get_folder_sizes(user_id, folder_ids) if folder_ids else {}
            )
            base_path = await vfs.get_full_path(user_id, directory_id)

            file_entities: list[FileEntity] = []
            for item in items:
                entity = _to_file_entity(item, _join_path(base_path, item.file_name))
                if entity.is_folder:
                    entity.size = folder_sizes.get(entity.id, 0)
                file_entities.append(entity)

            return file_entities

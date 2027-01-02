"""High-level file, folder, and recycle bin orchestration service.

`FileService` coordinates metadata operations in `supernote.server.services.vfs.VirtualFileSystem`
with physical blob lifecycle management in `supernote.server.services.blob.BlobStorage`
and quota checks in `supernote.server.services.user.UserService`. When `.note` files or
VFS entries are created, updated, moved, or deleted, `FileService` publishes domain
events (`NoteUpdatedEvent`, `VfsItemPurgedEvent`, `VfsItemCreatedEvent`, `BlobCleanupEvent`)
onto `supernote.server.events.LocalEventBus` so background processing and Socket.IO
clients stay synchronized. See `supernote.guides.architecture`.
"""

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import select

from supernote.models.base import BooleanEnum
from supernote.server.constants import CATEGORY_CONTAINERS, USER_DATA_BUCKET
from supernote.server.exceptions import (
    AccessDenied,
    FileAlreadyExists,
    FileError,
    FileNotFound,
    InvalidPath,
)

from ..db.models.file import RecycleFileDO, UserFileDO
from ..db.models.user import UNLIMITED_QUOTA
from ..db.session import DatabaseSessionManager
from ..events import (
    BlobCleanupEvent,
    Event,
    LocalEventBus,
    VfsItemCopiedEvent,
    VfsItemCreatedEvent,
    VfsItemDeletedEvent,
    VfsItemMovedEvent,
)
from ..metrics import init_oss_and_upload_metrics
from ..utils.pdf_mark import PdfMarkFiles, is_pdf_filename
from .blob import BlobStorage
from .file_recycle import BlobReferenceProvider, FileRecycleManager, RecycleEntity
from .file_uploads import FileUploadCoordinator
from .user import UserService
from .vfs import VirtualFileSystem

__all__ = [
    "FileEntity",
    "FileService",
]


def _validate_pdf_mark_pair_name(new_name: str) -> str:
    """Trim and validate a renamed annotated-PDF name; raise `InvalidPath` otherwise.

    A pair rename derives the sidecar's name from this one (`{new_name}.mark`), so
    an empty stem, a path separator (either flavour), or a control character would
    corrupt the pairing or escape the directory.
    """
    name = new_name.strip()
    if not name.lower().endswith(".pdf"):
        raise InvalidPath("An annotated PDF must keep its .pdf extension")
    stem = name[: -len(".pdf")]
    if not stem:
        raise InvalidPath("An annotated PDF must have a non-empty file name")
    if "/" in name or "\\" in name:
        raise InvalidPath("An annotated PDF name must not contain path separators")
    if any(char in name for char in ("\x00", "\n", "\r", "\t")):
        raise InvalidPath("An annotated PDF name must not contain control characters")
    return name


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
class PathInfo:
    """Domain object for path information."""

    path: str
    id_path: str


@dataclass
class FolderDetail:
    """Domain object for folder details with metadata."""

    entity: FileEntity
    has_subfolders: bool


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
        self._recycle = FileRecycleManager(
            blob_storage=blob_storage,
            user_service=user_service,
            session_manager=session_manager,
        )
        self._uploads = FileUploadCoordinator(
            blob_storage=blob_storage,
            user_service=user_service,
            session_manager=session_manager,
            default_user_quota=default_user_quota,
            cleanup_blobs=self.cleanup_unreferenced_blobs,
        )
        self._blob_cleanup_subscribed = False
        init_oss_and_upload_metrics()

    @property
    def default_user_quota(self) -> int:
        """Default per-user byte quota when a user has no explicit override."""
        return self._uploads.default_user_quota

    @default_user_quota.setter
    def default_user_quota(self, value: int) -> None:
        self._uploads.default_user_quota = value

    def register_blob_reference_provider(
        self, provider: BlobReferenceProvider
    ) -> Callable[[], None]:
        """Register a provider that protects component-referenced `USER_DATA_BUCKET` blobs during GC."""
        return self._recycle.register_blob_reference_provider(provider)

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

    @staticmethod
    def _require_pdf_mark_pair(pdf: UserFileDO, mark: UserFileDO) -> None:
        """Validate that two VFS nodes form a same-directory PDF + `.pdf.mark` pair."""
        if (
            pdf.id == mark.id
            or pdf.is_folder != "N"
            or mark.is_folder != "N"
            or not pdf.file_name.lower().endswith(".pdf")
            or pdf.directory_id != mark.directory_id
            or mark.file_name != f"{pdf.file_name}.mark"
        ):
            raise InvalidPath("The selected files are not a matching PDF and mark pair")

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
            visited: set[int] = set()
            max_depth = 50

            curr_id = node_id
            while curr_id != 0 and curr_id not in visited and len(visited) < max_depth:
                visited.add(curr_id)
                node = await vfs.get_node_by_id(user_id, curr_id)
                if not node:
                    break
                path_parts.append(node.file_name)
                id_path_parts.append(str(node.id))
                curr_id = node.directory_id

            path_parts.reverse()
            id_path_parts.reverse()

            # Construct paths
            path = "/".join(path_parts).strip()
            id_path = "/".join(id_path_parts).strip()
            return PathInfo(path=path, id_path=id_path)

    async def check_upload_apply_device(
        self, user: str, path_str: str, filename: str, size: int
    ) -> int | None:
        """Pre-flight quota and disk headroom check before issuing device upload URLs."""
        return await self._uploads.check_upload_apply_device(
            user, path_str, filename, size
        )

    async def check_upload_apply_web(
        self, user: str, directory_id: int, file_name: str, size: int
    ) -> int | None:
        """Pre-flight quota and disk headroom check before issuing Web upload URLs."""
        return await self._uploads.check_upload_apply_web(
            user, directory_id, file_name, size
        )

    async def finish_upload(
        self,
        user: str,
        filename: str,
        path_str: str,
        content_hash: str,
        inner_name: str,
    ) -> FileEntity:
        """Finish upload for a specific user."""
        result = await self._uploads.finish_device_upload(
            user, filename, path_str, content_hash, inner_name
        )
        await self._publish_events(result.events)
        return _to_file_entity(result.node, result.full_path)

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
        result = await self._uploads.finish_web_upload(
            user,
            directory_id,
            file_name,
            md5,
            inner_name,
            overwrite=overwrite,
            expected_existing_md5=expected_existing_md5,
            expected_file_id=expected_file_id,
        )
        await self._publish_events(result.events)
        return _to_file_entity(result.node, result.full_path)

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
            existed = await vfs.exists(user_id, parent_id, name, "Y")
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
                    # Special case for flattened Web API: allow parent_id=0 for children of top-level category containers.
                    parent_node = (
                        await vfs.get_node_by_id(user_id, node.directory_id)
                        if parent_id == 0
                        else None
                    )
                    if not (
                        parent_node
                        and parent_node.directory_id == 0
                        and parent_node.file_name in CATEGORY_CONTAINERS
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
        return await self._uploads.get_storage_quota(user)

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

    async def rename_pdf_mark_pair(
        self, user: str, pdf_id: int, mark_file_id: int, new_name: str
    ) -> None:
        """Rename a PDF and its same-directory `.pdf.mark` sidecar in one transaction."""
        new_name = _validate_pdf_mark_pair_name(new_name)

        user_id = await self.user_service.get_user_id(user)
        moved_events: list[VfsItemMovedEvent] = []
        async with self.session_manager.session() as session:
            vfs = VirtualFileSystem(session)
            pdf = await self._get_mutable_node(
                vfs,
                user_id,
                pdf_id,
                action="rename",
                not_found_message="PDF not found",
            )
            mark = await self._get_mutable_node(
                vfs,
                user_id,
                mark_file_id,
                action="rename",
                not_found_message="PDF mark file not found",
            )
            self._require_pdf_mark_pair(pdf, mark)
            if new_name == pdf.file_name:
                return

            target_mark_name = f"{new_name}.mark"
            if await vfs.exists(
                user_id,
                pdf.directory_id,
                new_name,
                "N",
                exclude_node_id=pdf.id,
            ):
                raise FileAlreadyExists(f"File already exists: {new_name}")
            if await vfs.exists(
                user_id,
                mark.directory_id,
                target_mark_name,
                "N",
                exclude_node_id=mark.id,
            ):
                raise FileAlreadyExists(f"File already exists: {target_mark_name}")

            original_pdf_name = pdf.file_name
            original_mark_name = mark.file_name
            original_pdf_path = await vfs.get_full_path(user_id, pdf.id)
            original_mark_path = await vfs.get_full_path(user_id, mark.id)
            updated_at = int(time.time() * 1000)
            pdf.file_name = new_name
            pdf.update_time = updated_at
            mark.file_name = target_mark_name
            mark.update_time = updated_at
            await session.commit()

            moved_events = [
                _build_moved_event(
                    user_id,
                    _to_file_entity(pdf, await vfs.get_full_path(user_id, pdf.id)),
                    original_parent_id=pdf.directory_id,
                    original_name=original_pdf_name,
                    original_full_path=original_pdf_path,
                ),
                _build_moved_event(
                    user_id,
                    _to_file_entity(mark, await vfs.get_full_path(user_id, mark.id)),
                    original_parent_id=mark.directory_id,
                    original_name=original_mark_name,
                    original_full_path=original_mark_path,
                ),
            ]

        await self._publish_events(moved_events)

    async def move_pdf_mark_pair(
        self, user: str, pdf_id: int, mark_file_id: int, target_parent_id: int
    ) -> None:
        """Move a PDF and sidecar together, preserving their common basename."""
        user_id = await self.user_service.get_user_id(user)
        moved_events: list[VfsItemMovedEvent] = []
        async with self.session_manager.session() as session:
            vfs = VirtualFileSystem(session)
            pdf = await self._get_mutable_node(
                vfs,
                user_id,
                pdf_id,
                action="move",
                not_found_message="PDF not found",
            )
            mark = await self._get_mutable_node(
                vfs,
                user_id,
                mark_file_id,
                action="move",
                not_found_message="PDF mark file not found",
            )
            self._require_pdf_mark_pair(pdf, mark)

            if target_parent_id != 0:
                target = await vfs.get_node_by_id(user_id, target_parent_id)
                if target is None or target.is_folder != "Y":
                    raise InvalidPath(
                        f"Invalid destination: folder {target_parent_id} not found"
                    )

            original_parent_id = pdf.directory_id
            original_pdf_name = pdf.file_name
            original_mark_name = mark.file_name
            original_pdf_path = await vfs.get_full_path(user_id, pdf.id)
            original_mark_path = await vfs.get_full_path(user_id, mark.id)
            stem = pdf.file_name[:-4]
            extension = pdf.file_name[-4:]

            for suffix in range(101):
                new_pdf_name = (
                    f"{stem}{extension}"
                    if suffix == 0
                    else f"{stem} ({suffix}){extension}"
                )
                new_mark_name = f"{new_pdf_name}.mark"
                pdf_name_exists = await vfs.exists(
                    user_id,
                    target_parent_id,
                    new_pdf_name,
                    "N",
                    exclude_node_id=pdf.id,
                )
                mark_name_exists = await vfs.exists(
                    user_id,
                    target_parent_id,
                    new_mark_name,
                    "N",
                    exclude_node_id=mark.id,
                )
                if not pdf_name_exists and not mark_name_exists:
                    break
            else:
                raise FileAlreadyExists(
                    f"Could not find an available name for {pdf.file_name}"
                )

            if (
                original_parent_id == target_parent_id
                and original_pdf_name == new_pdf_name
                and original_mark_name == new_mark_name
            ):
                return

            updated_at = int(time.time() * 1000)
            pdf.directory_id = target_parent_id
            pdf.file_name = new_pdf_name
            pdf.update_time = updated_at
            mark.directory_id = target_parent_id
            mark.file_name = new_mark_name
            mark.update_time = updated_at
            await session.commit()

            moved_events = [
                _build_moved_event(
                    user_id,
                    _to_file_entity(pdf, await vfs.get_full_path(user_id, pdf.id)),
                    original_parent_id=original_parent_id,
                    original_name=original_pdf_name,
                    original_full_path=original_pdf_path,
                ),
                _build_moved_event(
                    user_id,
                    _to_file_entity(mark, await vfs.get_full_path(user_id, mark.id)),
                    original_parent_id=original_parent_id,
                    original_name=original_mark_name,
                    original_full_path=original_mark_path,
                ),
            ]

        await self._publish_events(moved_events)

    async def delete_pdf_mark_pair(
        self, user: str, pdf_id: int, mark_file_id: int
    ) -> None:
        """Move a PDF and sidecar to the recycle bin in one transaction."""
        user_id = await self.user_service.get_user_id(user)
        async with self.session_manager.session() as session:
            vfs = VirtualFileSystem(session)
            pdf = await self._get_mutable_node(
                vfs,
                user_id,
                pdf_id,
                action="delete",
                not_found_message="PDF not found",
            )
            mark = await self._get_mutable_node(
                vfs,
                user_id,
                mark_file_id,
                action="delete",
                not_found_message="PDF mark file not found",
            )
            self._require_pdf_mark_pair(pdf, mark)

            entities = [
                _to_file_entity(node, await vfs.get_full_path(user_id, node.id))
                for node in (pdf, mark)
            ]
            now_ms = int(time.time() * 1000)
            deleted_events: list[VfsItemDeletedEvent] = []
            for node, entity in zip((pdf, mark), entities, strict=True):
                node.is_active = "N"
                node.update_time = now_ms
                session.add(
                    RecycleFileDO(
                        user_id=user_id,
                        file_id=node.id,
                        file_name=node.file_name,
                        size=node.size,
                        is_folder=node.is_folder,
                        delete_time=now_ms,
                    )
                )
                deleted_events.append(_build_deleted_event(user_id, entity))
            await session.commit()

        await self.prune_expired_recycle(user_id)
        await self._publish_events(deleted_events)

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
            excluded_ids = set(id_list)
            nodes = [
                n
                for n in raw_nodes
                if n.is_folder == BooleanEnum.YES and n.id not in excluded_ids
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
        items, events = await self._recycle.list_recycle(user)
        await self._publish_events(events)
        return items

    async def prune_expired_recycle(self, user_id: int) -> None:
        """Opportunistically purge recycle bin entries older than the retention window."""
        await self._publish_events(await self._recycle.prune_expired_recycle(user_id))

    async def cleanup_unreferenced_blobs(self, candidate_keys: set[str]) -> None:
        """Delete candidate keys from USER_DATA_BUCKET not referenced by VFS or registered providers."""
        await self._recycle.cleanup_unreferenced_blobs(candidate_keys)

    async def purge_recycle(
        self,
        user_id: int,
        recycle_ids: list[int] | None = None,
        older_than_ms: int | None = None,
    ) -> None:
        """Permanently purge items from recycle bin with reference-counted blob cleanup and event publishing."""
        events = await self._recycle.purge_recycle(
            user_id=user_id,
            recycle_ids=recycle_ids,
            older_than_ms=older_than_ms,
        )
        await self._publish_events(events)

    async def delete_from_recycle(self, user: str, id_list: list[int]) -> None:
        """Permanently delete items from recycle bin for a specific user using VFS."""
        user_id = await self.user_service.get_user_id(user)
        await self.purge_recycle(user_id=user_id, recycle_ids=id_list)

    async def revert_from_recycle(self, user: str, id_list: list[int]) -> None:
        """Restore items from recycle bin for a specific user using VFS."""
        await self._publish_events(
            await self._recycle.revert_from_recycle(user, id_list)
        )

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

    async def get_pdf_mark_pair(
        self,
        file_id: int,
        user_id: int,
    ) -> PdfMarkFiles | None:
        """Resolve the active PDF and same-directory `.pdf.mark` sidecar, if both exist.

        Returns `None` when the file is not a PDF, has no active sidecar in the
        same directory, or either blob is missing from storage.
        """
        async with self.session_manager.session() as session:
            pdf = (
                await session.execute(
                    select(UserFileDO).where(
                        UserFileDO.id == file_id,
                        UserFileDO.user_id == user_id,
                        UserFileDO.is_active == "Y",
                        UserFileDO.is_folder == "N",
                    )
                )
            ).scalar_one_or_none()
            if (
                pdf is None
                or pdf.storage_key is None
                or not is_pdf_filename(pdf.file_name)
            ):
                return None
            mark = (
                await session.execute(
                    select(UserFileDO).where(
                        UserFileDO.user_id == user_id,
                        UserFileDO.directory_id == pdf.directory_id,
                        UserFileDO.file_name == f"{pdf.file_name}.mark",
                        UserFileDO.is_active == "Y",
                        UserFileDO.is_folder == "N",
                    )
                )
            ).scalar_one_or_none()
            if mark is None or mark.storage_key is None:
                return None
            pdf_path = self.blob_storage.get_blob_path(
                USER_DATA_BUCKET, pdf.storage_key
            )
            mark_path = self.blob_storage.get_blob_path(
                USER_DATA_BUCKET, mark.storage_key
            )
            if not pdf_path.is_file() or not mark_path.is_file():
                return None
            return PdfMarkFiles(
                pdf_file_id=pdf.id,
                pdf_path=pdf_path,
                mark_path=mark_path,
                pdf_md5=pdf.md5 or pdf.storage_key,
                mark_md5=mark.md5 or mark.storage_key,
            )

    async def get_paired_pdf_id_for_mark(
        self,
        *,
        mark_file_id: int,
        user_id: int,
    ) -> int | None:
        """Find a same-directory PDF when an uploaded `.pdf.mark` sidecar changes."""
        async with self.session_manager.session() as session:
            mark = (
                await session.execute(
                    select(UserFileDO).where(
                        UserFileDO.id == mark_file_id,
                        UserFileDO.user_id == user_id,
                        UserFileDO.is_active == "Y",
                        UserFileDO.is_folder == "N",
                    )
                )
            ).scalar_one_or_none()
            if mark is None or not mark.file_name.lower().endswith(".pdf.mark"):
                return None
            return (
                await session.execute(
                    select(UserFileDO.id).where(
                        UserFileDO.user_id == user_id,
                        UserFileDO.directory_id == mark.directory_id,
                        UserFileDO.file_name == mark.file_name[: -len(".mark")],
                        UserFileDO.is_active == "Y",
                        UserFileDO.is_folder == "N",
                    )
                )
            ).scalar_one_or_none()

    async def find_paired_pdf_id_by_name(
        self,
        *,
        user_id: int,
        mark_name: str,
        directory_id: int | None = None,
    ) -> int | None:
        """Find a still-active same-directory PDF named `<mark_name>` minus `.mark`.

        Used during recycle-bin purges, when the `.pdf.mark` row itself may already be
        deleted but its paired PDF may still need its processing artifacts cleaned up.
        Returns `None` when no active PDF with the matching name exists in that
        directory (or, when `directory_id` is unknown, anywhere for the user — in
        which case an ambiguous match across multiple folders also returns `None`
        rather than guessing, so cleanup never targets the wrong file's artifacts).
        """
        if not mark_name.lower().endswith(".pdf.mark"):
            return None
        pdf_name = mark_name[: -len(".mark")]
        async with self.session_manager.session() as session:
            stmt = select(UserFileDO.id).where(
                UserFileDO.user_id == user_id,
                UserFileDO.file_name == pdf_name,
                UserFileDO.is_active == "Y",
                UserFileDO.is_folder == "N",
            )
            if directory_id is not None:
                stmt = stmt.where(UserFileDO.directory_id == directory_id)
            rows = (await session.execute(stmt)).scalars().all()
        if len(rows) != 1:
            # Zero matches: nothing paired. Multiple matches (only possible when the
            # directory is unknown): ambiguous — refuse to pick one so a purge can
            # never wipe another folder's same-named PDF artifacts.
            return None
        return rows[0]

"""Recycle bin operations and reference-counted blob garbage collection for `FileService`."""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from supernote.server.constants import RECYCLE_RETENTION_MS, USER_DATA_BUCKET
from supernote.server.db.models.file import RecycleFileDO
from supernote.server.db.session import DatabaseSessionManager
from supernote.server.events import Event, VfsItemCreatedEvent, VfsItemPurgedEvent
from supernote.server.services.blob import BlobStorage
from supernote.server.services.user import UserService
from supernote.server.services.vfs import VirtualFileSystem

logger = logging.getLogger(__name__)

BlobReferenceProvider = Callable[[AsyncSession, set[str]], Awaitable[set[str]]]
"""Async callback returning the subset of candidate `USER_DATA_BUCKET` keys still referenced outside `UserFileDO`.

Exists so core `FileService` blob garbage collection (`cleanup_unreferenced_blobs`)
stays decoupled from component ORM tables (such as `SummaryDO.handwrite_inner_name`)
while still preventing deletion of physical blobs referenced by another component.
New components should prefer their own `BlobStorage` bucket rather than sharing
`USER_DATA_BUCKET`.
"""


@dataclass
class RecycleEntity:
    """Domain object representing a soft-deleted file or folder in the recycle bin."""

    id: int
    name: str
    is_folder: bool
    size: int
    delete_time: int

    @property
    def sort_time(self) -> int:
        """Return the sort time of the recycled item."""
        return self.delete_time


def _to_recycle_entity(node: RecycleFileDO) -> RecycleEntity:
    """Convert a RecycleFileDO to a RecycleEntity."""
    return RecycleEntity(
        id=node.id,
        name=node.file_name,
        is_folder=bool(node.is_folder == "Y"),
        size=node.size,
        delete_time=int(node.delete_time),
    )


class FileRecycleManager:
    """Coordinates recycle bin listing, retention pruning, restoration, and blob GC."""

    def __init__(
        self,
        *,
        blob_storage: BlobStorage,
        user_service: UserService,
        session_manager: DatabaseSessionManager,
    ) -> None:
        self._blob_storage = blob_storage
        self._user_service = user_service
        self._session_manager = session_manager
        self._blob_reference_providers: list[BlobReferenceProvider] = []

    def register_blob_reference_provider(
        self, provider: BlobReferenceProvider
    ) -> Callable[[], None]:
        """Register a provider that protects component-referenced `USER_DATA_BUCKET` blobs during GC.

        Returns an idempotent unregister callback to invoke during `async_stop`.
        """
        if provider not in self._blob_reference_providers:
            self._blob_reference_providers.append(provider)

        def _unregister() -> None:
            if provider in self._blob_reference_providers:
                self._blob_reference_providers.remove(provider)

        return _unregister

    async def cleanup_unreferenced_blobs(self, candidate_keys: set[str]) -> None:
        """Delete candidate keys from USER_DATA_BUCKET not referenced by VFS or registered providers."""
        clean_keys = {k for k in candidate_keys if k}
        if not clean_keys:
            return

        async with self._session_manager.session() as session:
            vfs = VirtualFileSystem(session)
            blobs_to_delete = await vfs.get_unreferenced_storage_keys(clean_keys)
            for provider in list(self._blob_reference_providers):
                if not blobs_to_delete:
                    break
                referenced = await provider(session, blobs_to_delete)
                blobs_to_delete -= referenced

        for blob_key in blobs_to_delete:
            try:
                await self._blob_storage.delete(USER_DATA_BUCKET, blob_key)
            except (FileNotFoundError, OSError) as err:
                logger.warning("Failed to delete blob %s: %s", blob_key, err)

    async def purge_recycle(
        self,
        user_id: int,
        recycle_ids: list[int] | None = None,
        older_than_ms: int | None = None,
    ) -> list[Event]:
        """Permanently purge items from recycle bin, GC unreferenced blobs, and return purge events."""
        async with self._session_manager.session() as session:
            vfs = VirtualFileSystem(session)
            purged_nodes = await vfs.purge_recycle(
                user_id=user_id,
                recycle_ids=recycle_ids,
                older_than_ms=older_than_ms,
            )
            if not purged_nodes:
                return []

            candidate_keys = {
                n.storage_key
                for n in purged_nodes
                if n.is_folder == "N" and n.storage_key
            }

        await self.cleanup_unreferenced_blobs(candidate_keys)
        return [
            VfsItemPurgedEvent(
                item_id=node.id,
                user_id=node.user_id,
                name=node.file_name,
                is_folder=node.is_folder == "Y",
                md5=node.md5,
                parent_id=node.directory_id,
            )
            for node in purged_nodes
        ]

    async def prune_expired_recycle(self, user_id: int) -> list[Event]:
        """Opportunistically purge recycle bin entries older than the retention window."""
        cutoff_ms = int(time.time() * 1000) - RECYCLE_RETENTION_MS
        return await self.purge_recycle(user_id=user_id, older_than_ms=cutoff_ms)

    async def list_recycle(self, user: str) -> tuple[list[RecycleEntity], list[Event]]:
        """Prune expired recycle entries and list remaining recycle bin items for a user."""
        user_id = await self._user_service.get_user_id(user)
        events = await self.prune_expired_recycle(user_id)

        async with self._session_manager.session() as session:
            vfs = VirtualFileSystem(session)
            items = await vfs.list_recycle(user_id)
            recycle_files = [_to_recycle_entity(item) for item in items]

        return recycle_files, events

    async def revert_from_recycle(self, user: str, id_list: list[int]) -> list[Event]:
        """Restore items from recycle bin and return VfsItemCreatedEvent instances."""
        user_id = await self._user_service.get_user_id(user)
        restored_events: list[Event] = []
        async with self._session_manager.session() as session:
            vfs = VirtualFileSystem(session)
            recycle_map = {r.id: r.file_id for r in await vfs.list_recycle(user_id)}
            for recycle_id in id_list:
                restored = await vfs.restore_node(user_id, recycle_id)
                file_id = recycle_map.get(recycle_id)
                if restored and file_id is not None:
                    node = await vfs.get_node_by_id(user_id, file_id)
                    if node is not None:
                        full_path = await vfs.get_full_path(user_id, node.id)
                        restored_events.append(
                            VfsItemCreatedEvent(
                                user_id=user_id,
                                item_id=node.id,
                                parent_id=node.directory_id,
                                name=node.file_name,
                                is_folder=node.is_folder == "Y",
                                full_path=full_path,
                                size=node.size,
                                md5=node.md5,
                            )
                        )
        return restored_events

"""Unit tests for FileService recycle bin purge, reference-counted blob cleanup, and event publishing."""

import asyncio
import hashlib
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from prometheus_client import REGISTRY
from sqlalchemy import select, update

from supernote.server.constants import (
    RECYCLE_RETENTION_MS,
    USER_DATA_BUCKET,
)
from supernote.server.db.models.file import RecycleFileDO, UserFileDO
from supernote.server.db.models.user import FALLBACK_QUOTA, UserDO
from supernote.server.db.session import DatabaseSessionManager
from supernote.server.events import (
    BlobCleanupEvent,
    Event,
    LocalEventBus,
    VfsItemCopiedEvent,
    VfsItemCreatedEvent,
    VfsItemDeletedEvent,
    VfsItemMovedEvent,
    VfsItemPurgedEvent,
)
from supernote.server.exceptions import (
    FileAlreadyExists,
    FileConflict,
    FileNotFound,
    HashMismatch,
    InvalidPath,
    QuotaExceeded,
)
from supernote.server.metrics import NoteUploadSource
from supernote.server.services.blob import BlobStorage
from supernote.server.services.file import FileService, PathInfo
from supernote.server.services.user import UserService
from supernote.server.services.vfs import VirtualFileSystem


@pytest.fixture
def published_events(event_bus: LocalEventBus) -> list[Event]:
    """Capture domain events published on the LocalEventBus."""
    events: list[Event] = []

    async def capture(event: Event) -> None:
        events.append(event)

    event_bus.subscribe(VfsItemPurgedEvent, capture)
    return events


async def test_recycle_bin_lifecycle(
    file_service: FileService,
    blob_storage: BlobStorage,
    published_events: list[Event],
    test_user_id: int,
    test_users: list[str],
) -> None:
    """Verify moving files to recycle bin, restoring, permanent deletion, and VfsItemPurgedEvent."""
    user = test_users[0]
    content = b"recycle bin test note"
    md5 = hashlib.md5(content).hexdigest()
    await blob_storage.put(USER_DATA_BUCKET, "rec_blob", content)
    file_entity = await file_service.finish_upload(
        user, "rec_item.note", "/", md5, "rec_blob"
    )

    # Soft delete (move to recycle bin)
    await file_service.delete_item(user, file_entity.id)
    root_items = await file_service.list_folder(user, "/")
    assert not any(item.id == file_entity.id for item in root_items)

    recycled_items = await file_service.list_recycle(user)
    assert len(recycled_items) == 1
    assert recycled_items[0].name == "rec_item.note"
    recycle_id = recycled_items[0].id

    # Revert from recycle bin
    await file_service.revert_from_recycle(user, [recycle_id])
    assert len(await file_service.list_recycle(user)) == 0
    restored_items = await file_service.list_folder(user, "/")
    assert any(item.id == file_entity.id for item in restored_items)

    # Delete again and permanently purge
    await file_service.delete_item(user, file_entity.id)
    recycled_items_2 = await file_service.list_recycle(user)
    recycle_id_2 = recycled_items_2[0].id

    published_events.clear()
    await file_service.delete_from_recycle(user, [recycle_id_2])
    await asyncio.sleep(0)
    assert len(await file_service.list_recycle(user)) == 0
    assert await blob_storage.exists(USER_DATA_BUCKET, "rec_blob") is False

    # Permanent purge publishes VfsItemPurgedEvent
    assert published_events == [
        VfsItemPurgedEvent(
            item_id=file_entity.id,
            user_id=test_user_id,
            name="rec_item.note",
            is_folder=False,
            md5=md5,
            parent_id=0,
        )
    ]


async def test_file_shared_blob_reference_counting(
    file_service: FileService,
    blob_storage: BlobStorage,
    create_test_user: None,
    test_users: list[str],
) -> None:
    """Verify blob survives until all copies referencing its storage key are permanently purged."""
    user = test_users[0]
    content = b"shared content bytes"
    md5 = hashlib.md5(content).hexdigest()
    storage_key = "shared_key_1"
    await blob_storage.put(USER_DATA_BUCKET, storage_key, content)

    orig_file = await file_service.finish_upload(
        user, "orig.txt", "/", md5, storage_key
    )
    copied_file = await file_service.copy_item(
        user, orig_file.id, to_path="/copy.txt", autorename=True
    )
    assert copied_file.storage_key == orig_file.storage_key

    # Soft-delete and permanently purge original file
    await file_service.delete_item(user, orig_file.id)
    recycle_orig = (await file_service.list_recycle(user))[0]
    await file_service.delete_from_recycle(user, [recycle_orig.id])

    # Physical blob survives because copy still references it
    assert await blob_storage.exists(USER_DATA_BUCKET, storage_key) is True

    # Soft-delete and permanently purge copy
    await file_service.delete_item(user, copied_file.id)
    recycle_copy = (await file_service.list_recycle(user))[0]
    await file_service.delete_from_recycle(user, [recycle_copy.id])

    # Physical blob is deleted now that no references survive
    assert await blob_storage.exists(USER_DATA_BUCKET, storage_key) is False


async def test_file_purge_multiple_files_shared_blob_single_deletion(
    file_service: FileService,
    blob_storage: BlobStorage,
    create_test_user: None,
    test_users: list[str],
) -> None:
    """Verify permanently purging multiple files sharing the same blob key executes a single blob deletion."""
    user = test_users[0]
    content = b"shared content bytes 2"
    md5 = hashlib.md5(content).hexdigest()
    storage_key = "shared_key_2"
    await blob_storage.put(USER_DATA_BUCKET, storage_key, content)

    f1 = await file_service.finish_upload(user, "f1.txt", "/", md5, storage_key)
    f2 = await file_service.copy_item(user, f1.id, to_path="/f2.txt", autorename=True)
    f3 = await file_service.copy_item(user, f1.id, to_path="/f3.txt", autorename=True)

    await file_service.delete_item(user, f1.id)
    await file_service.delete_item(user, f2.id)
    await file_service.delete_item(user, f3.id)

    recycle_ids = [r.id for r in await file_service.list_recycle(user)]
    assert len(recycle_ids) == 3

    delete_calls: list[tuple[str, str]] = []
    orig_delete = blob_storage.delete

    async def tracking_delete(bucket: str, key: str) -> None:
        delete_calls.append((bucket, key))
        await orig_delete(bucket, key)

    setattr(blob_storage, "delete", tracking_delete)

    await file_service.delete_from_recycle(user, recycle_ids)

    matching_calls = [
        call for call in delete_calls if call == (USER_DATA_BUCKET, storage_key)
    ]
    assert len(matching_calls) == 1
    assert await blob_storage.exists(USER_DATA_BUCKET, storage_key) is False


async def test_recycle_bin_opportunistic_retention_cleanup(
    file_service: FileService,
    blob_storage: BlobStorage,
    session_manager: DatabaseSessionManager,
    published_events: list[Event],
    test_user_id: int,
    test_users: list[str],
) -> None:
    """Verify expired recycle bin items (>30 days) are opportunistically purged while recent items survive."""
    user = test_users[0]
    content = b"expired note content"
    md5 = hashlib.md5(content).hexdigest()
    await blob_storage.put(USER_DATA_BUCKET, "expired_blob", content)
    await blob_storage.put(USER_DATA_BUCKET, "recent_blob", content)

    expired_file = await file_service.finish_upload(
        user, "expired.note", "/", md5, "expired_blob"
    )
    recent_file = await file_service.finish_upload(
        user, "recent.note", "/", md5, "recent_blob"
    )

    await file_service.delete_item(user, expired_file.id)
    await file_service.delete_item(user, recent_file.id)

    # Backdate expired_file's delete_time beyond the 30-day retention window
    expired_time = int(time.time() * 1000) - RECYCLE_RETENTION_MS - 10_000
    async with session_manager.session() as session:
        await session.execute(
            update(RecycleFileDO)
            .where(RecycleFileDO.file_id == expired_file.id)
            .values(delete_time=expired_time)
        )
        await session.commit()

    published_events.clear()

    # Listing recycle bin opportunistically prunes the expired entry
    recycled = await file_service.list_recycle(user)
    await asyncio.sleep(0)
    assert [r.name for r in recycled] == ["recent.note"]
    assert await blob_storage.exists(USER_DATA_BUCKET, "expired_blob") is False
    assert await blob_storage.exists(USER_DATA_BUCKET, "recent_blob") is True

    assert published_events == [
        VfsItemPurgedEvent(
            item_id=expired_file.id,
            user_id=test_user_id,
            name="expired.note",
            is_folder=False,
            md5=md5,
            parent_id=0,
        )
    ]


async def test_finish_upload_overwrite_deletes_superseded_blob(
    file_service: FileService,
    blob_storage: BlobStorage,
    create_test_user: None,
    test_users: list[str],
) -> None:
    """Overwriting an existing file via device finish_upload deletes the superseded storage_key blob."""
    user = test_users[0]
    content_v1 = b"version 1 content"
    md5_v1 = hashlib.md5(content_v1).hexdigest()
    await blob_storage.put(USER_DATA_BUCKET, "blob_v1_key", content_v1)

    entity_v1 = await file_service.finish_upload(
        user, "overwrite.note", "/", md5_v1, "blob_v1_key"
    )
    assert await blob_storage.exists(USER_DATA_BUCKET, "blob_v1_key") is True

    content_v2 = b"version 2 updated content"
    md5_v2 = hashlib.md5(content_v2).hexdigest()
    await blob_storage.put(USER_DATA_BUCKET, "blob_v2_key", content_v2)

    entity_v2 = await file_service.finish_upload(
        user, "overwrite.note", "/", md5_v2, "blob_v2_key"
    )
    assert entity_v2.id == entity_v1.id
    assert entity_v2.storage_key == "blob_v2_key"
    assert await blob_storage.exists(USER_DATA_BUCKET, "blob_v1_key") is False
    assert await blob_storage.exists(USER_DATA_BUCKET, "blob_v2_key") is True


async def test_upload_finish_web_overwrite_deletes_superseded_blob(
    file_service: FileService,
    blob_storage: BlobStorage,
    create_test_user: None,
    test_users: list[str],
) -> None:
    """Overwriting an existing file via Web upload_finish_web deletes the superseded storage_key blob."""
    user = test_users[0]
    content_v1 = b"web version 1 content"
    md5_v1 = hashlib.md5(content_v1).hexdigest()
    await blob_storage.put(USER_DATA_BUCKET, "web_blob_v1", content_v1)

    await file_service.upload_finish_web(
        user=user,
        directory_id=0,
        file_name="web_overwrite.note",
        md5=md5_v1,
        inner_name="web_blob_v1",
    )
    assert await blob_storage.exists(USER_DATA_BUCKET, "web_blob_v1") is True

    content_v2 = b"web version 2 content"
    md5_v2 = hashlib.md5(content_v2).hexdigest()
    await blob_storage.put(USER_DATA_BUCKET, "web_blob_v2", content_v2)

    await file_service.upload_finish_web(
        user=user,
        directory_id=0,
        file_name="web_overwrite.note",
        md5=md5_v2,
        inner_name="web_blob_v2",
    )
    assert await blob_storage.exists(USER_DATA_BUCKET, "web_blob_v1") is False
    assert await blob_storage.exists(USER_DATA_BUCKET, "web_blob_v2") is True


async def test_overwrite_copied_file_preserves_shared_blob(
    file_service: FileService,
    blob_storage: BlobStorage,
    create_test_user: None,
    test_users: list[str],
) -> None:
    """If a copied file shares old_storage_key, overwriting one copy preserves the shared blob."""
    user = test_users[0]
    content_v1 = b"shared initial content"
    md5_v1 = hashlib.md5(content_v1).hexdigest()
    await blob_storage.put(USER_DATA_BUCKET, "shared_v1_key", content_v1)

    orig_file = await file_service.finish_upload(
        user, "orig_copy.note", "/", md5_v1, "shared_v1_key"
    )
    copied_file = await file_service.copy_item(
        user, orig_file.id, to_path="/copied.note", autorename=True
    )
    assert copied_file.storage_key == "shared_v1_key"

    # Overwrite original file with v2
    content_v2 = b"updated original content"
    md5_v2 = hashlib.md5(content_v2).hexdigest()
    await blob_storage.put(USER_DATA_BUCKET, "orig_v2_key", content_v2)

    await file_service.finish_upload(user, "orig_copy.note", "/", md5_v2, "orig_v2_key")

    # Shared v1 blob must still exist because copied.note still references it
    assert await blob_storage.exists(USER_DATA_BUCKET, "shared_v1_key") is True
    assert await blob_storage.exists(USER_DATA_BUCKET, "orig_v2_key") is True

    # Overwrite the copy as well -> now no row references shared_v1_key
    content_v3 = b"updated copy content"
    md5_v3 = hashlib.md5(content_v3).hexdigest()
    await blob_storage.put(USER_DATA_BUCKET, "copy_v3_key", content_v3)

    await file_service.finish_upload(user, "copied.note", "/", md5_v3, "copy_v3_key")
    assert await blob_storage.exists(USER_DATA_BUCKET, "shared_v1_key") is False
    assert await blob_storage.exists(USER_DATA_BUCKET, "copy_v3_key") is True


async def test_overwrite_same_md5_deletes_superseded_blob(
    file_service: FileService,
    blob_storage: BlobStorage,
    create_test_user: None,
    test_users: list[str],
) -> None:
    """Re-uploading a file with identical MD5 deletes the superseded storage_key."""
    user = test_users[0]
    content = b"identical note content"
    md5 = hashlib.md5(content).hexdigest()
    await blob_storage.put(USER_DATA_BUCKET, "same_md5_blob_1", content)

    await file_service.finish_upload(user, "same_md5.note", "/", md5, "same_md5_blob_1")

    await blob_storage.put(USER_DATA_BUCKET, "same_md5_blob_2", content)
    await file_service.finish_upload(user, "same_md5.note", "/", md5, "same_md5_blob_2")

    assert await blob_storage.exists(USER_DATA_BUCKET, "same_md5_blob_1") is False
    assert await blob_storage.exists(USER_DATA_BUCKET, "same_md5_blob_2") is True


async def test_overwrite_file_with_soft_deleted_copy_in_recycle_preserves_shared_blob(
    file_service: FileService,
    blob_storage: BlobStorage,
    create_test_user: None,
    test_users: list[str],
) -> None:
    """Overwriting a file when a copy is soft-deleted in the recycle bin preserves the shared blob."""
    user = test_users[0]
    content_v1 = b"shared with recycle bin copy"
    md5_v1 = hashlib.md5(content_v1).hexdigest()
    await blob_storage.put(USER_DATA_BUCKET, "shared_recycle_key", content_v1)

    orig_file = await file_service.finish_upload(
        user, "active_orig.note", "/", md5_v1, "shared_recycle_key"
    )
    trashed_copy = await file_service.copy_item(
        user, orig_file.id, to_path="/trashed_copy.note", autorename=True
    )
    await file_service.delete_item(user, trashed_copy.id)

    # Overwrite active_orig.note with v2 while trashed_copy is in the recycle bin
    content_v2 = b"updated active orig"
    md5_v2 = hashlib.md5(content_v2).hexdigest()
    await blob_storage.put(USER_DATA_BUCKET, "active_orig_v2", content_v2)
    await file_service.finish_upload(
        user, "active_orig.note", "/", md5_v2, "active_orig_v2"
    )

    # Shared v1 blob must survive so trashed_copy can still be restored from recycle bin
    assert await blob_storage.exists(USER_DATA_BUCKET, "shared_recycle_key") is True


async def test_purge_recycle_publishes_purged_event_with_md5(
    file_service: FileService,
    blob_storage: BlobStorage,
    event_bus: LocalEventBus,
    published_events: list[Event],
    test_user_id: int,
    test_users: list[str],
) -> None:
    """Permanently purging a file deletes its blob and includes its MD5 on VfsItemPurgedEvent."""
    user = test_users[0]
    content = b"note to purge"
    md5 = hashlib.md5(content).hexdigest()
    await blob_storage.put(USER_DATA_BUCKET, "purge_md5_blob", content)

    entity = await file_service.finish_upload(
        user, "purge_md5.note", "/", md5, "purge_md5_blob"
    )
    await file_service.delete_item(user, entity.id)
    recycled = await file_service.list_recycle(user)
    published_events.clear()

    await file_service.delete_from_recycle(user, [recycled[0].id])
    await event_bus.wait_idle()

    assert await blob_storage.exists(USER_DATA_BUCKET, "purge_md5_blob") is False
    purged = [e for e in published_events if isinstance(e, VfsItemPurgedEvent)]
    assert len(purged) == 1
    assert purged[0] == VfsItemPurgedEvent(
        item_id=entity.id,
        user_id=test_user_id,
        name="purge_md5.note",
        is_folder=False,
        md5=md5,
        parent_id=0,
    )


async def test_query_file_list_and_get_folders_by_ids_resolve_parent_path_once(
    file_service: FileService,
    blob_storage: BlobStorage,
    create_test_user: None,
    test_users: list[str],
) -> None:
    """Verify query_file_list and get_folders_by_ids resolve parent path once instead of per child item."""
    user = test_users[0]
    parent_dir = await file_service.create_directory(user, "/Note/Projects")
    sub_a = await file_service.create_directory(user, "/Note/Projects/Alpha")
    sub_b = await file_service.create_directory(user, "/Note/Projects/Beta")
    await file_service.create_directory(user, "/Note/Projects/Alpha/Nested")

    content = b"project note"
    md5 = hashlib.md5(content).hexdigest()
    for idx in range(3):
        key = f"proj_blob_{idx}"
        await blob_storage.put(USER_DATA_BUCKET, key, content)
        await file_service.finish_upload(
            user, f"doc_{idx}.note", "/Note/Projects", md5, key
        )

    orig_get_full_path = VirtualFileSystem.get_full_path
    get_full_path_calls: list[int] = []

    async def tracking_get_full_path(
        self: VirtualFileSystem, user_id: int, node_id: int
    ) -> str:
        get_full_path_calls.append(node_id)
        return await orig_get_full_path(self, user_id, node_id)

    with patch.object(VirtualFileSystem, "get_full_path", tracking_get_full_path):
        # query_file_list resolves parent_dir.id once for all 5 children (2 folders + 3 files)
        items = await file_service.query_file_list(user, parent_dir.id)
        assert len(items) == 5
        assert get_full_path_calls == [parent_dir.id]
        assert {item.full_path for item in items} == {
            "NOTE/Note/Projects/Alpha",
            "NOTE/Note/Projects/Beta",
            "NOTE/Note/Projects/doc_0.note",
            "NOTE/Note/Projects/doc_1.note",
            "NOTE/Note/Projects/doc_2.note",
        }

        # get_folders_by_ids resolves parent_dir.id once for all non-excluded folders
        get_full_path_calls.clear()
        folder_details = await file_service.get_folders_by_ids(
            user, parent_id=parent_dir.id, id_list=[]
        )
        assert len(folder_details) == 2
        assert get_full_path_calls == [parent_dir.id]
        by_id = {fd.entity.id: fd for fd in folder_details}
        assert by_id[sub_a.id].entity.full_path == "NOTE/Note/Projects/Alpha"
        assert by_id[sub_a.id].has_subfolders is True
        assert by_id[sub_b.id].entity.full_path == "NOTE/Note/Projects/Beta"
        assert by_id[sub_b.id].has_subfolders is False


async def test_search_files_caches_parent_paths(
    file_service: FileService,
    blob_storage: BlobStorage,
    create_test_user: None,
    test_users: list[str],
) -> None:
    """Verify search_files memoizes parent directory paths across multiple matching items."""
    user = test_users[0]
    folder = await file_service.create_directory(user, "/Note/Archive")
    content = b"searchable note"
    md5 = hashlib.md5(content).hexdigest()

    for idx in range(3):
        key = f"search_blob_{idx}"
        await blob_storage.put(USER_DATA_BUCKET, key, content)
        await file_service.finish_upload(
            user, f"match_{idx}.note", "/Note/Archive", md5, key
        )
    await blob_storage.put(USER_DATA_BUCKET, "root_search_blob", content)
    await file_service.finish_upload(
        user, "match_root.note", "/", md5, "root_search_blob"
    )

    orig_get_full_path = VirtualFileSystem.get_full_path
    get_full_path_calls: list[int] = []

    async def tracking_get_full_path(
        self: VirtualFileSystem, user_id: int, node_id: int
    ) -> str:
        get_full_path_calls.append(node_id)
        return await orig_get_full_path(self, user_id, node_id)

    with patch.object(VirtualFileSystem, "get_full_path", tracking_get_full_path):
        results = await file_service.search_files(user, "match_")
    assert len(results) == 4
    # Root directory (0) is pre-seeded, and folder.id is resolved only once for all 3 matches in /Note/Archive
    assert get_full_path_calls == [folder.id]
    assert {item.full_path for item in results} == {
        "match_root.note",
        "NOTE/Note/Archive/match_0.note",
        "NOTE/Note/Archive/match_1.note",
        "NOTE/Note/Archive/match_2.note",
    }


async def test_file_service_publishes_vfs_domain_events(
    file_service: FileService,
    blob_storage: BlobStorage,
    event_bus: LocalEventBus,
    test_user_id: int,
    test_users: list[str],
) -> None:
    """Verify FileService emits VfsItemCreatedEvent, VfsItemMovedEvent, VfsItemCopiedEvent, and VfsItemDeletedEvent."""
    user = test_users[0]
    vfs_events: list[Event] = []

    async def on_vfs_event(event: Event) -> None:
        vfs_events.append(event)

    event_bus.subscribe(VfsItemCreatedEvent, on_vfs_event)
    event_bus.subscribe(VfsItemMovedEvent, on_vfs_event)
    event_bus.subscribe(VfsItemCopiedEvent, on_vfs_event)
    event_bus.subscribe(VfsItemDeletedEvent, on_vfs_event)

    dir_a = await file_service.create_directory(user, "/WorkDir")
    await asyncio.sleep(0)
    assert vfs_events == [
        VfsItemCreatedEvent(
            user_id=test_user_id,
            item_id=dir_a.id,
            parent_id=0,
            name="WorkDir",
            is_folder=True,
            full_path="WorkDir",
        )
    ]
    vfs_events.clear()

    # Calling create_directory or create_directory_by_id on an existing directory is a no-op
    await file_service.create_directory(user, "/WorkDir")
    await file_service.create_directory_by_id(user, 0, "WorkDir")
    await asyncio.sleep(0)
    assert vfs_events == []

    dir_b = await file_service.create_directory_by_id(user, dir_a.id, "SubDir")
    await asyncio.sleep(0)
    assert vfs_events == [
        VfsItemCreatedEvent(
            user_id=test_user_id,
            item_id=dir_b.id,
            parent_id=dir_a.id,
            name="SubDir",
            is_folder=True,
            full_path="WorkDir/SubDir",
        )
    ]
    vfs_events.clear()

    content = b"vfs event payload"
    md5 = hashlib.md5(content).hexdigest()
    await blob_storage.put(USER_DATA_BUCKET, "vfs_blob_1", content)
    file_1 = await file_service.finish_upload(
        user, "doc1.pdf", "/WorkDir", md5, "vfs_blob_1"
    )
    await asyncio.sleep(0)
    assert vfs_events == [
        VfsItemCreatedEvent(
            user_id=test_user_id,
            item_id=file_1.id,
            parent_id=dir_a.id,
            name="doc1.pdf",
            is_folder=False,
            full_path="WorkDir/doc1.pdf",
            size=len(content),
            md5=md5,
        )
    ]
    vfs_events.clear()

    await blob_storage.put(USER_DATA_BUCKET, "vfs_blob_2", content)
    await file_service.upload_finish_web(
        user=user,
        directory_id=dir_a.id,
        file_name="web_doc.pdf",
        md5=md5,
        inner_name="vfs_blob_2",
    )
    web_file = await file_service.get_file_info(user, "/WorkDir/web_doc.pdf")
    assert web_file is not None
    await asyncio.sleep(0)
    assert vfs_events == [
        VfsItemCreatedEvent(
            user_id=test_user_id,
            item_id=web_file.id,
            parent_id=dir_a.id,
            name="web_doc.pdf",
            is_folder=False,
            full_path="WorkDir/web_doc.pdf",
            size=len(content),
            md5=md5,
        )
    ]
    vfs_events.clear()

    await file_service.rename_item(user, file_1.id, "doc1_renamed.pdf")
    await asyncio.sleep(0)
    assert vfs_events == [
        VfsItemMovedEvent(
            user_id=test_user_id,
            item_id=file_1.id,
            original_parent_id=dir_a.id,
            new_parent_id=dir_a.id,
            original_name="doc1.pdf",
            new_name="doc1_renamed.pdf",
            original_full_path="WorkDir/doc1.pdf",
            new_full_path="WorkDir/doc1_renamed.pdf",
            is_folder=False,
            size=len(content),
            md5=md5,
        )
    ]
    vfs_events.clear()

    # Identity move to same path is a no-op and emits no event (both files and folders)
    await file_service.move_item(
        user, file_1.id, "/WorkDir/doc1_renamed.pdf", autorename=False
    )
    await file_service.move_item(user, dir_b.id, "/WorkDir/SubDir", autorename=False)
    await asyncio.sleep(0)
    assert vfs_events == []

    await file_service.move_item(
        user, file_1.id, "/WorkDir/SubDir/doc1_moved.pdf", autorename=False
    )
    await asyncio.sleep(0)
    assert vfs_events == [
        VfsItemMovedEvent(
            user_id=test_user_id,
            item_id=file_1.id,
            original_parent_id=dir_a.id,
            new_parent_id=dir_b.id,
            original_name="doc1_renamed.pdf",
            new_name="doc1_moved.pdf",
            original_full_path="WorkDir/doc1_renamed.pdf",
            new_full_path="WorkDir/SubDir/doc1_moved.pdf",
            is_folder=False,
            size=len(content),
            md5=md5,
        )
    ]
    vfs_events.clear()

    await file_service.move_items(user, [web_file.id], target_parent_id=dir_b.id)
    await asyncio.sleep(0)
    assert vfs_events == [
        VfsItemMovedEvent(
            user_id=test_user_id,
            item_id=web_file.id,
            original_parent_id=dir_a.id,
            new_parent_id=dir_b.id,
            original_name="web_doc.pdf",
            new_name="web_doc.pdf",
            original_full_path="WorkDir/web_doc.pdf",
            new_full_path="WorkDir/SubDir/web_doc.pdf",
            is_folder=False,
            size=len(content),
            md5=md5,
        )
    ]
    vfs_events.clear()

    copied = await file_service.copy_item(
        user, file_1.id, to_path="/WorkDir/doc1_copy.pdf", autorename=True
    )
    await asyncio.sleep(0)
    assert vfs_events == [
        VfsItemCopiedEvent(
            user_id=test_user_id,
            source_id=file_1.id,
            new_id=copied.id,
            source_parent_id=dir_b.id,
            new_parent_id=dir_a.id,
            original_name="doc1_moved.pdf",
            new_name="doc1_copy.pdf",
            original_full_path="WorkDir/SubDir/doc1_moved.pdf",
            new_full_path="WorkDir/doc1_copy.pdf",
            is_folder=False,
            size=len(content),
            md5=md5,
        )
    ]
    vfs_events.clear()

    await file_service.copy_items(user, [web_file.id], target_parent_id=dir_a.id)
    web_copied = await file_service.get_file_info(user, "/WorkDir/web_doc.pdf")
    assert web_copied is not None
    await asyncio.sleep(0)
    assert vfs_events == [
        VfsItemCopiedEvent(
            user_id=test_user_id,
            source_id=web_file.id,
            new_id=web_copied.id,
            source_parent_id=dir_b.id,
            new_parent_id=dir_a.id,
            original_name="web_doc.pdf",
            new_name="web_doc.pdf",
            original_full_path="WorkDir/SubDir/web_doc.pdf",
            new_full_path="WorkDir/web_doc.pdf",
            is_folder=False,
            size=len(content),
            md5=md5,
        )
    ]
    vfs_events.clear()

    await file_service.delete_item(user, copied.id)
    await asyncio.sleep(0)
    assert vfs_events == [
        VfsItemDeletedEvent(
            user_id=test_user_id,
            item_id=copied.id,
            parent_id=dir_a.id,
            name="doc1_copy.pdf",
            full_path="WorkDir/doc1_copy.pdf",
            is_folder=False,
            size=len(content),
            md5=md5,
        )
    ]
    vfs_events.clear()

    await file_service.delete_items(user, [web_copied.id], parent_id=dir_a.id)
    await asyncio.sleep(0)
    assert vfs_events == [
        VfsItemDeletedEvent(
            user_id=test_user_id,
            item_id=web_copied.id,
            parent_id=dir_a.id,
            name="web_doc.pdf",
            full_path="WorkDir/web_doc.pdf",
            is_folder=False,
            size=len(content),
            md5=md5,
        )
    ]
    vfs_events.clear()

    recycle_entries = await file_service.list_recycle(user)
    copied_recycle = next(r for r in recycle_entries if r.name == "doc1_copy.pdf")
    await file_service.revert_from_recycle(user, [copied_recycle.id])
    await asyncio.sleep(0)
    assert vfs_events == [
        VfsItemCreatedEvent(
            user_id=test_user_id,
            item_id=copied.id,
            parent_id=dir_a.id,
            name="doc1_copy.pdf",
            is_folder=False,
            full_path="WorkDir/doc1_copy.pdf",
            size=len(content),
            md5=md5,
        )
    ]


async def test_file_overwrite_and_purge_preserve_provider_referenced_blob(
    file_service: FileService,
    blob_storage: BlobStorage,
    test_user_id: int,
    test_users: list[str],
) -> None:
    """Overwriting or purging a file must not delete a blob still referenced by a registered provider."""
    _ = test_user_id
    protected_keys = {"shared_ext_key_v1", "shared_ext_key_v2"}

    async def _provider(_session: object, candidate_keys: set[str]) -> set[str]:
        return candidate_keys & protected_keys

    unregister = file_service.register_blob_reference_provider(_provider)
    user = test_users[0]
    content_v1 = b"shared with external table v1"
    md5_v1 = hashlib.md5(content_v1).hexdigest()
    content_v2 = b"shared with external table v2"
    md5_v2 = hashlib.md5(content_v2).hexdigest()

    await blob_storage.put(USER_DATA_BUCKET, "shared_ext_key_v1", content_v1)
    await blob_storage.put(USER_DATA_BUCKET, "shared_ext_key_v2", content_v2)

    await file_service.finish_upload(
        user, "cross_ref.txt", "/", md5_v1, "shared_ext_key_v1"
    )
    # Overwrite with v2 -> v1 blob must survive because the provider still references it
    entity_v2 = await file_service.finish_upload(
        user, "cross_ref.txt", "/", md5_v2, "shared_ext_key_v2"
    )
    assert await blob_storage.exists(USER_DATA_BUCKET, "shared_ext_key_v1") is True

    # Soft-delete and purge v2 -> v2 blob must survive because the provider still references it
    await file_service.delete_item(user, entity_v2.id)
    recycled = await file_service.list_recycle(user)
    await file_service.delete_from_recycle(user, [recycled[0].id])
    assert await blob_storage.exists(USER_DATA_BUCKET, "shared_ext_key_v2") is True

    # Once the provider stops referencing (or is unregistered), cleanup deletes both keys
    protected_keys.clear()
    unregister()
    await file_service.cleanup_unreferenced_blobs(
        {"shared_ext_key_v1", "shared_ext_key_v2"}
    )
    assert await blob_storage.exists(USER_DATA_BUCKET, "shared_ext_key_v1") is False
    assert await blob_storage.exists(USER_DATA_BUCKET, "shared_ext_key_v2") is False


async def test_get_storage_quota(
    file_service: FileService,
    blob_storage: BlobStorage,
    session_manager: DatabaseSessionManager,
    create_test_user: None,
    test_users: list[str],
    test_user_id: int,
) -> None:
    """Verify two-tier quota resolution across volume free space, default_user_quota, and per-user overrides."""
    user = test_users[0]

    with patch.object(blob_storage, "get_available_bytes", return_value=123456):
        assert await file_service.get_storage_quota(user) == 123456

    with patch.object(blob_storage, "get_available_bytes", return_value=None):
        assert await file_service.get_storage_quota(user) == FALLBACK_QUOTA

    file_service.default_user_quota = 10 * 1024 * 1024
    assert await file_service.get_storage_quota(user) == 10 * 1024 * 1024

    custom_quota = 50 * 1024 * 1024
    async with session_manager.session() as session:
        user_row = (
            await session.execute(select(UserDO).where(UserDO.id == test_user_id))
        ).scalar_one()
        user_row.total_capacity = str(custom_quota)
        await session.commit()

    assert await file_service.get_storage_quota(user) == custom_quota

    # Invalid stored quota string defers to server default_user_quota (or volume space when 0)
    async with session_manager.session() as session:
        user_row = (
            await session.execute(select(UserDO).where(UserDO.id == test_user_id))
        ).scalar_one()
        user_row.total_capacity = "not-an-int"
        await session.commit()

    assert await file_service.get_storage_quota(user) == 10 * 1024 * 1024
    file_service.default_user_quota = 0
    with patch.object(blob_storage, "get_available_bytes", return_value=99999):
        assert await file_service.get_storage_quota(user) == 99999


async def test_finish_upload_enforces_quota_and_purges_staged_blob(
    file_service: FileService,
    blob_storage: BlobStorage,
    session_manager: DatabaseSessionManager,
    create_test_user: None,
    test_users: list[str],
    test_user_id: int,
) -> None:
    """Verify device finish_upload deletes staged unreferenced blob and raises QuotaExceeded when over quota."""
    user = test_users[0]

    # Set quota to 500 bytes
    async with session_manager.session() as session:
        user_row = (
            await session.execute(select(UserDO).where(UserDO.id == test_user_id))
        ).scalar_one()
        user_row.total_capacity = "500"
        await session.commit()

    # Upload 300 bytes -> fits in 500 byte quota
    content1 = b"1" * 300
    md5_1 = hashlib.md5(content1).hexdigest()
    await blob_storage.put(USER_DATA_BUCKET, "staged_blob_1", content1)

    entity1 = await file_service.finish_upload(
        user, "file1.txt", "/", md5_1, "staged_blob_1"
    )
    assert entity1.size == 300
    assert await blob_storage.exists(USER_DATA_BUCKET, "staged_blob_1") is True
    assert await file_service.get_storage_usage(user) == 300

    # Upload second file of 300 bytes -> total 600 > 500 -> QuotaExceeded
    content2 = b"2" * 300
    md5_2 = hashlib.md5(content2).hexdigest()
    await blob_storage.put(USER_DATA_BUCKET, "staged_blob_overflow", content2)
    assert await blob_storage.exists(USER_DATA_BUCKET, "staged_blob_overflow") is True

    with pytest.raises(QuotaExceeded):
        await file_service.finish_upload(
            user, "file2.txt", "/", md5_2, "staged_blob_overflow"
        )

    # Staged blob must be deleted because upload was aborted
    assert await blob_storage.exists(USER_DATA_BUCKET, "staged_blob_overflow") is False
    # Usage must remain unchanged at 300
    assert await file_service.get_storage_usage(user) == 300


async def test_finish_upload_overwrite_accounts_for_net_size_change(
    file_service: FileService,
    blob_storage: BlobStorage,
    session_manager: DatabaseSessionManager,
    create_test_user: None,
    test_users: list[str],
    test_user_id: int,
) -> None:
    """Verify finish_upload calculates net_change when overwriting an active file."""
    user = test_users[0]

    # Set quota to 500 bytes
    async with session_manager.session() as session:
        user_row = (
            await session.execute(select(UserDO).where(UserDO.id == test_user_id))
        ).scalar_one()
        user_row.total_capacity = "500"
        await session.commit()

    # Upload original 400 bytes
    content_orig = b"a" * 400
    md5_orig = hashlib.md5(content_orig).hexdigest()
    await blob_storage.put(USER_DATA_BUCKET, "blob_orig", content_orig)
    await file_service.finish_upload(
        user, "overwrite_test.txt", "/", md5_orig, "blob_orig"
    )
    assert await file_service.get_storage_usage(user) == 400

    # Overwrite with 450 bytes -> net change is +50 bytes (total 450 <= 500) -> succeeds!
    content_ok = b"b" * 450
    md5_ok = hashlib.md5(content_ok).hexdigest()
    await blob_storage.put(USER_DATA_BUCKET, "blob_ok", content_ok)
    entity_ok = await file_service.finish_upload(
        user, "overwrite_test.txt", "/", md5_ok, "blob_ok"
    )
    assert entity_ok.size == 450
    assert await file_service.get_storage_usage(user) == 450
    assert await blob_storage.exists(USER_DATA_BUCKET, "blob_orig") is False
    assert await blob_storage.exists(USER_DATA_BUCKET, "blob_ok") is True

    # Overwrite with 600 bytes -> net change is +150 bytes (total 600 > 500) -> QuotaExceeded
    content_overflow = b"c" * 600
    md5_overflow = hashlib.md5(content_overflow).hexdigest()
    await blob_storage.put(USER_DATA_BUCKET, "blob_overflow", content_overflow)
    with pytest.raises(QuotaExceeded):
        await file_service.finish_upload(
            user, "overwrite_test.txt", "/", md5_overflow, "blob_overflow"
        )

    # Staged overflow blob deleted; existing 450-byte file remains intact
    assert await blob_storage.exists(USER_DATA_BUCKET, "blob_overflow") is False
    assert await blob_storage.exists(USER_DATA_BUCKET, "blob_ok") is True
    assert await file_service.get_storage_usage(user) == 450


async def test_upload_finish_web_enforces_quota_and_purges_staged_blob(
    file_service: FileService,
    blob_storage: BlobStorage,
    session_manager: DatabaseSessionManager,
    create_test_user: None,
    test_users: list[str],
    test_user_id: int,
) -> None:
    """Verify Web upload_finish_web deletes staged unreferenced blob and raises QuotaExceeded when over quota."""
    user = test_users[0]

    # Set quota to 500 bytes
    async with session_manager.session() as session:
        user_row = (
            await session.execute(select(UserDO).where(UserDO.id == test_user_id))
        ).scalar_one()
        user_row.total_capacity = "500"
        await session.commit()

    # Upload 600 bytes -> exceeds quota
    content = b"w" * 600
    md5_val = hashlib.md5(content).hexdigest()
    await blob_storage.put(USER_DATA_BUCKET, "web_stage_overflow", content)
    assert await blob_storage.exists(USER_DATA_BUCKET, "web_stage_overflow") is True

    with pytest.raises(QuotaExceeded):
        await file_service.upload_finish_web(
            user=user,
            directory_id=0,
            file_name="web_overflow.txt",
            md5=md5_val,
            inner_name="web_stage_overflow",
        )

    assert await blob_storage.exists(USER_DATA_BUCKET, "web_stage_overflow") is False
    assert await file_service.get_storage_usage(user) == 0


async def test_upload_finish_web_overwrite_accounts_for_net_size_change(
    file_service: FileService,
    blob_storage: BlobStorage,
    session_manager: DatabaseSessionManager,
    create_test_user: None,
    test_users: list[str],
    test_user_id: int,
) -> None:
    """Verify upload_finish_web accounts for net size change when overwriting active file."""
    user = test_users[0]

    # Set quota to 500 bytes
    async with session_manager.session() as session:
        user_row = (
            await session.execute(select(UserDO).where(UserDO.id == test_user_id))
        ).scalar_one()
        user_row.total_capacity = "500"
        await session.commit()

    # Initial upload 400 bytes
    c1 = b"a" * 400
    md5_1 = hashlib.md5(c1).hexdigest()
    await blob_storage.put(USER_DATA_BUCKET, "web_b1", c1)
    await file_service.upload_finish_web(
        user=user,
        directory_id=0,
        file_name="web_file.txt",
        md5=md5_1,
        inner_name="web_b1",
    )
    assert await file_service.get_storage_usage(user) == 400

    # Overwrite with 350 bytes (net -50 bytes, smaller size) -> succeeds
    c2 = b"b" * 350
    md5_2 = hashlib.md5(c2).hexdigest()
    await blob_storage.put(USER_DATA_BUCKET, "web_b2", c2)
    await file_service.upload_finish_web(
        user=user,
        directory_id=0,
        file_name="web_file.txt",
        md5=md5_2,
        inner_name="web_b2",
    )
    assert await file_service.get_storage_usage(user) == 350
    assert await blob_storage.exists(USER_DATA_BUCKET, "web_b1") is False
    assert await blob_storage.exists(USER_DATA_BUCKET, "web_b2") is True

    # Overwrite with 600 bytes (net +250 bytes, total 600 > 500) -> QuotaExceeded
    c3 = b"c" * 600
    md5_3 = hashlib.md5(c3).hexdigest()
    await blob_storage.put(USER_DATA_BUCKET, "web_b3_overflow", c3)
    with pytest.raises(QuotaExceeded):
        await file_service.upload_finish_web(
            user=user,
            directory_id=0,
            file_name="web_file.txt",
            md5=md5_3,
            inner_name="web_b3_overflow",
        )

    assert await blob_storage.exists(USER_DATA_BUCKET, "web_b3_overflow") is False
    assert await blob_storage.exists(USER_DATA_BUCKET, "web_b2") is True
    assert await file_service.get_storage_usage(user) == 350


async def test_upload_apply_and_volume_free_space_enforcement(
    file_service: FileService,
    blob_storage: BlobStorage,
    create_test_user: None,
    test_users: list[str],
) -> None:
    """Verify pre-flight upload_apply checks and disk exhaustion checks for uncapped and default-capped users."""
    user = test_users[0]

    # Uncapped user: volume reports 500 bytes free -> 600-byte upload rejected at upload_apply
    with patch.object(blob_storage, "get_available_bytes", return_value=500):
        await file_service.check_upload_apply_device(user, "/doc.pdf", "doc.pdf", 400)
        await file_service.check_upload_apply_web(user, 0, "doc.pdf", 400)

        with pytest.raises(QuotaExceeded):
            await file_service.check_upload_apply_device(
                user, "/INBOX/big.pdf", "big.pdf", 600
            )
        with pytest.raises(QuotaExceeded):
            await file_service.check_upload_apply_web(user, 0, "big.pdf", 600)

    # Server default_user_quota = 500 bytes enforced when UserDO.total_capacity == "0"
    file_service.default_user_quota = 500
    content = b"d" * 400
    md5_val = hashlib.md5(content).hexdigest()
    await blob_storage.put(USER_DATA_BUCKET, "def_quota_1", content)
    await file_service.finish_upload(user, "f1.txt", "/", md5_val, "def_quota_1")

    with pytest.raises(QuotaExceeded):
        await file_service.check_upload_apply_device(user, "/f2.txt", "f2.txt", 200)
    with pytest.raises(QuotaExceeded):
        await file_service.check_upload_apply_web(user, 0, "f2.txt", 200)

    # Overwriting f1.txt (400B) with 450B (net +50B, total 450B <= 500B) passes upload_apply
    await file_service.check_upload_apply_device(user, "/f1.txt", "f1.txt", 450)
    await file_service.check_upload_apply_web(user, 0, "f1.txt", 450)

    # Zero available bytes at commit time still succeeds once the blob is already staged on disk
    # (including overwrites that reclaim superseded blob space)
    file_service.default_user_quota = 0
    c_smaller = b"z" * 100
    md5_smaller = hashlib.md5(c_smaller).hexdigest()
    await blob_storage.put(USER_DATA_BUCKET, "disk_full_overwrite", c_smaller)
    with patch.object(blob_storage, "get_available_bytes", return_value=0):
        overwritten = await file_service.finish_upload(
            user, "f1.txt", "/", md5_smaller, "disk_full_overwrite"
        )
    assert overwritten.size == 100
    assert await blob_storage.exists(USER_DATA_BUCKET, "disk_full_overwrite") is True
    assert await blob_storage.exists(USER_DATA_BUCKET, "def_quota_1") is False


async def test_concurrent_finish_upload_same_inner_name_preserves_committed_blob(
    file_service: FileService,
    blob_storage: BlobStorage,
    session_manager: DatabaseSessionManager,
    create_test_user: None,
    test_users: list[str],
    test_user_id: int,
) -> None:
    """Verify concurrent finish_upload calls for the same inner_name never delete a committed blob."""
    user = test_users[0]
    async with session_manager.session() as session:
        user_row = (
            await session.execute(select(UserDO).where(UserDO.id == test_user_id))
        ).scalar_one()
        user_row.total_capacity = "500"
        await session.commit()

    content = b"s" * 400
    md5_val = hashlib.md5(content).hexdigest()
    await blob_storage.put(USER_DATA_BUCKET, "shared_race_key", content)

    results = await asyncio.gather(
        file_service.finish_upload(user, "first.txt", "/", md5_val, "shared_race_key"),
        file_service.finish_upload(user, "second.txt", "/", md5_val, "shared_race_key"),
        return_exceptions=True,
    )

    successes = [r for r in results if not isinstance(r, BaseException)]
    quota_errors = [r for r in results if isinstance(r, QuotaExceeded)]
    assert len(successes) == 1
    assert len(quota_errors) == 1
    assert await blob_storage.exists(USER_DATA_BUCKET, "shared_race_key") is True
    assert await file_service.get_storage_usage(user) == 400


def _note_uploads(source: NoteUploadSource) -> float:
    val = REGISTRY.get_sample_value(
        "supernote_note_uploads_total",
        {"source": source.value},
    )
    assert val is not None
    return val


async def test_note_upload_metrics_by_source_and_extension(
    storage_root: Path,
    blob_storage: BlobStorage,
    user_service: UserService,
    session_manager: DatabaseSessionManager,
    create_test_user: None,
    test_users: list[str],
) -> None:
    """Verify supernote_note_uploads_total zero-seeding and counting for .note vs non-.note uploads."""
    # Construct FileService with event_bus=None to also verify metric recording is independent of EventBus
    headless_file_service = FileService(
        storage_root=storage_root,
        blob_storage=blob_storage,
        user_service=user_service,
        session_manager=session_manager,
        event_bus=None,
    )
    user = test_users[0]

    before_device = _note_uploads(NoteUploadSource.DEVICE_SYNC)
    before_web = _note_uploads(NoteUploadSource.WEB)

    payload = b"notebook binary bytes"
    md5_val = hashlib.md5(payload).hexdigest()

    # Device sync .note (including uppercase .NOTE) increments source="device_sync"
    await blob_storage.put(USER_DATA_BUCKET, "metric_dev_note_1", payload)
    await headless_file_service.finish_upload(
        user, "daily.note", "/Note", md5_val, "metric_dev_note_1"
    )
    await blob_storage.put(USER_DATA_BUCKET, "metric_dev_note_2", payload)
    await headless_file_service.finish_upload(
        user, "UPPER.NOTE", "/Note", md5_val, "metric_dev_note_2"
    )
    assert _note_uploads(NoteUploadSource.DEVICE_SYNC) == before_device + 2.0
    assert _note_uploads(NoteUploadSource.WEB) == before_web

    # Non-.note upload via device sync does NOT increment supernote_note_uploads_total
    await blob_storage.put(USER_DATA_BUCKET, "metric_dev_pdf", payload)
    await headless_file_service.finish_upload(
        user, "manual.pdf", "/Document", md5_val, "metric_dev_pdf"
    )
    assert _note_uploads(NoteUploadSource.DEVICE_SYNC) == before_device + 2.0
    assert _note_uploads(NoteUploadSource.WEB) == before_web

    # Web upload .note increments source="web", while non-.note does not
    await blob_storage.put(USER_DATA_BUCKET, "metric_web_note", payload)
    await headless_file_service.upload_finish_web(
        user=user,
        directory_id=0,
        file_name="web_journal.note",
        md5=md5_val,
        inner_name="metric_web_note",
    )
    await blob_storage.put(USER_DATA_BUCKET, "metric_web_pdf", payload)
    await headless_file_service.upload_finish_web(
        user=user,
        directory_id=0,
        file_name="slides.pdf",
        md5=md5_val,
        inner_name="metric_web_pdf",
    )
    assert _note_uploads(NoteUploadSource.DEVICE_SYNC) == before_device + 2.0
    assert _note_uploads(NoteUploadSource.WEB) == before_web + 1.0

    # Failed .note uploads (e.g. MD5 mismatch) do NOT increment either counter
    await blob_storage.put(USER_DATA_BUCKET, "metric_bad_md5", payload)
    with pytest.raises(HashMismatch):
        await headless_file_service.finish_upload(
            user, "corrupt.note", "/Note", "0" * 32, "metric_bad_md5"
        )
    with pytest.raises(HashMismatch):
        await headless_file_service.upload_finish_web(
            user=user,
            directory_id=0,
            file_name="corrupt_web.note",
            md5="0" * 32,
            inner_name="metric_bad_md5",
        )
    assert _note_uploads(NoteUploadSource.DEVICE_SYNC) == before_device + 2.0
    assert _note_uploads(NoteUploadSource.WEB) == before_web + 1.0


async def test_handle_blob_cleanup_event(
    file_service: FileService,
    event_bus: LocalEventBus,
    session_manager: DatabaseSessionManager,
    blob_storage: BlobStorage,
    test_user_id: int,
) -> None:
    """Verify FileService.start() subscribes to BlobCleanupEvent and deletes only unreferenced blobs."""
    await blob_storage.put(USER_DATA_BUCKET, "unreferenced_hw.bin", b"orphan")
    await blob_storage.put(USER_DATA_BUCKET, "referenced_by_file.bin", b"file-data")
    await blob_storage.put(
        USER_DATA_BUCKET, "referenced_by_recycled_file.bin", b"recycled-file-data"
    )
    await blob_storage.put(USER_DATA_BUCKET, "referenced_by_provider.bin", b"ext-data")

    async with session_manager.session() as session:
        session.add_all(
            [
                UserFileDO(
                    id=777,
                    user_id=test_user_id,
                    storage_key="referenced_by_file.bin",
                    file_name="keep.note",
                    directory_id=0,
                    is_active="Y",
                ),
                UserFileDO(
                    id=778,
                    user_id=test_user_id,
                    storage_key="referenced_by_recycled_file.bin",
                    file_name="recycled.note",
                    directory_id=0,
                    is_active="N",
                ),
            ]
        )
        await session.commit()

    async def _provider(_session: object, candidate_keys: set[str]) -> set[str]:
        return candidate_keys & {"referenced_by_provider.bin"}

    file_service.register_blob_reference_provider(_provider)
    await file_service.start()
    await file_service.start()  # idempotent
    await event_bus.publish(
        BlobCleanupEvent(
            storage_keys={
                "unreferenced_hw.bin",
                "referenced_by_file.bin",
                "referenced_by_recycled_file.bin",
                "referenced_by_provider.bin",
            }
        )
    )
    await asyncio.sleep(0.05)

    assert not await blob_storage.exists(USER_DATA_BUCKET, "unreferenced_hw.bin")
    assert await blob_storage.exists(USER_DATA_BUCKET, "referenced_by_file.bin")
    assert await blob_storage.exists(
        USER_DATA_BUCKET, "referenced_by_recycled_file.bin"
    )
    assert await blob_storage.exists(USER_DATA_BUCKET, "referenced_by_provider.bin")


async def test_upload_finish_web_rejects_deleted_parent_and_cleans_blob(
    file_service: FileService,
    blob_storage: BlobStorage,
    create_test_user: None,
    test_users: list[str],
) -> None:
    """`upload_finish_web` raises `FileNotFound` and removes the staged blob if the parent folder was deleted."""
    user = test_users[0]
    folder = await file_service.create_directory(user, "/TempDir")
    await file_service.delete_item(user, folder.id)

    payload = b"orphan payload"
    md5 = hashlib.md5(payload).hexdigest()
    await blob_storage.put(USER_DATA_BUCKET, "orphan_deleted_dir_blob", payload)

    with pytest.raises(FileNotFound):
        await file_service.upload_finish_web(
            user=user,
            directory_id=folder.id,
            file_name="paper.pdf",
            md5=md5,
            inner_name="orphan_deleted_dir_blob",
        )
    assert not await blob_storage.exists(USER_DATA_BUCKET, "orphan_deleted_dir_blob")


async def test_upload_finish_web_rejects_non_folder_parent_and_folder_collision(
    file_service: FileService,
    blob_storage: BlobStorage,
    create_test_user: None,
    test_users: list[str],
) -> None:
    """`upload_finish_web` raises `InvalidPath` and cleans up blobs on non-folder parents or folder collisions."""
    user = test_users[0]
    await file_service.create_directory(user, "/Docs")

    # 1. Non-folder parent ID
    seed = b"seed file"
    seed_md5 = hashlib.md5(seed).hexdigest()
    await blob_storage.put(USER_DATA_BUCKET, "seed_file_blob", seed)
    seed_entity = await file_service.upload_finish_web(
        user=user,
        directory_id=0,
        file_name="plain.txt",
        md5=seed_md5,
        inner_name="seed_file_blob",
    )

    child = b"child under file"
    child_md5 = hashlib.md5(child).hexdigest()
    await blob_storage.put(USER_DATA_BUCKET, "bad_parent_blob", child)
    with pytest.raises(InvalidPath):
        await file_service.upload_finish_web(
            user=user,
            directory_id=seed_entity.id,
            file_name="child.pdf",
            md5=child_md5,
            inner_name="bad_parent_blob",
        )
    assert not await blob_storage.exists(USER_DATA_BUCKET, "bad_parent_blob")

    # 2. Active folder with the same name in the target directory
    colliding = b"colliding with folder"
    colliding_md5 = hashlib.md5(colliding).hexdigest()
    await blob_storage.put(USER_DATA_BUCKET, "folder_collision_blob", colliding)
    with pytest.raises(InvalidPath):
        await file_service.upload_finish_web(
            user=user,
            directory_id=0,
            file_name="Docs",
            md5=colliding_md5,
            inner_name="folder_collision_blob",
        )
    assert not await blob_storage.exists(USER_DATA_BUCKET, "folder_collision_blob")


async def test_upload_finish_web_enforces_expected_existing_md5_and_file_id(
    file_service: FileService,
    blob_storage: BlobStorage,
    create_test_user: None,
    test_users: list[str],
) -> None:
    """`upload_finish_web` checks `expected_existing_md5` and `expected_file_id`, cleaning up staged blobs on `FileConflict`."""
    user = test_users[0]
    v1 = b"version 1"
    v1_md5 = hashlib.md5(v1).hexdigest()
    await blob_storage.put(USER_DATA_BUCKET, "cas_v1", v1)
    entity = await file_service.upload_finish_web(
        user=user,
        directory_id=0,
        file_name="cas.note",
        md5=v1_md5,
        inner_name="cas_v1",
    )

    # Matching md5 + file_id succeeds
    v2 = b"version 2"
    v2_md5 = hashlib.md5(v2).hexdigest()
    await blob_storage.put(USER_DATA_BUCKET, "cas_v2", v2)
    updated = await file_service.upload_finish_web(
        user=user,
        directory_id=0,
        file_name="cas.note",
        md5=v2_md5,
        inner_name="cas_v2",
        expected_existing_md5=v1_md5,
        expected_file_id=entity.id,
    )
    assert updated.md5 == v2_md5

    # Stale expected_existing_md5 raises FileConflict and cleans up staged blob
    v3 = b"version 3"
    v3_md5 = hashlib.md5(v3).hexdigest()
    await blob_storage.put(USER_DATA_BUCKET, "cas_v3", v3)
    with pytest.raises(FileConflict):
        await file_service.upload_finish_web(
            user=user,
            directory_id=0,
            file_name="cas.note",
            md5=v3_md5,
            inner_name="cas_v3",
            expected_existing_md5=v1_md5,
            expected_file_id=entity.id,
        )
    assert not await blob_storage.exists(USER_DATA_BUCKET, "cas_v3")

    # Wrong expected_file_id (e.g. renamed/replaced) raises FileConflict and cleans up staged blob
    await blob_storage.put(USER_DATA_BUCKET, "cas_v4", v3)
    with pytest.raises(FileConflict):
        await file_service.upload_finish_web(
            user=user,
            directory_id=0,
            file_name="cas.note",
            md5=v3_md5,
            inner_name="cas_v4",
            expected_existing_md5=v2_md5,
            expected_file_id=entity.id + 999,
        )
    assert not await blob_storage.exists(USER_DATA_BUCKET, "cas_v4")


async def test_delete_items_allows_root_parent_for_category_container_child(
    file_service: FileService,
    blob_storage: BlobStorage,
    create_test_user: None,
    test_users: list[str],
) -> None:
    """Flattened Web delete with parent_id=0 succeeds for items inside a category container."""
    user = test_users[0]
    content = b"note in category container"
    md5 = hashlib.md5(content).hexdigest()
    await blob_storage.put(USER_DATA_BUCKET, "cat_del_blob", content)
    entity = await file_service.finish_upload(
        user, "cat.note", "NOTE", md5, "cat_del_blob"
    )

    await file_service.delete_items(user, [entity.id], parent_id=0)

    assert await file_service.get_file_info_by_id(user, entity.id) is None


async def test_delete_items_rejects_mismatched_parent_for_regular_folder(
    file_service: FileService,
    blob_storage: BlobStorage,
    create_test_user: None,
    test_users: list[str],
) -> None:
    """Deleting a file in a non-category folder with parent_id=0 raises InvalidPath."""
    user = test_users[0]
    content = b"note in regular folder"
    md5 = hashlib.md5(content).hexdigest()
    await blob_storage.put(USER_DATA_BUCKET, "reg_del_blob", content)
    entity = await file_service.finish_upload(
        user, "reg.note", "CustomFolder", md5, "reg_del_blob"
    )

    with pytest.raises(InvalidPath):
        await file_service.delete_items(user, [entity.id], parent_id=0)


async def test_delete_items_rejects_nested_folder_named_like_category_container(
    file_service: FileService,
    blob_storage: BlobStorage,
    create_test_user: None,
    test_users: list[str],
) -> None:
    """Only top-level category containers qualify for flattened parent_id=0 deletion."""
    user = test_users[0]
    content = b"note inside nested NOTE folder"
    md5 = hashlib.md5(content).hexdigest()
    await blob_storage.put(USER_DATA_BUCKET, "nested_cat_blob", content)
    entity = await file_service.finish_upload(
        user, "nested.note", "CustomFolder/NOTE", md5, "nested_cat_blob"
    )

    with pytest.raises(InvalidPath):
        await file_service.delete_items(user, [entity.id], parent_id=0)


async def test_rename_item_to_same_name_is_noop(
    file_service: FileService,
    blob_storage: BlobStorage,
    event_bus: LocalEventBus,
    create_test_user: None,
    test_users: list[str],
) -> None:
    """Renaming a file to its current name is a no-op and emits no move event."""
    user = test_users[0]
    content = b"keep same name"
    md5 = hashlib.md5(content).hexdigest()
    await blob_storage.put(USER_DATA_BUCKET, "same_name_blob", content)
    entity = await file_service.finish_upload(
        user, "same.note", "", md5, "same_name_blob"
    )

    moved_events: list[VfsItemMovedEvent] = []

    async def capture(event: Event) -> None:
        assert isinstance(event, VfsItemMovedEvent)
        moved_events.append(event)

    event_bus.subscribe(VfsItemMovedEvent, capture)

    await file_service.rename_item(user, entity.id, "same.note")
    await asyncio.sleep(0.05)

    updated = await file_service.get_file_info_by_id(user, entity.id)
    assert updated is not None
    assert updated.name == "same.note"
    assert moved_events == []


async def test_rename_item_colliding_with_sibling_raises(
    file_service: FileService,
    blob_storage: BlobStorage,
    create_test_user: None,
    test_users: list[str],
) -> None:
    """Renaming a file to an existing sibling's name raises FileAlreadyExists."""
    user = test_users[0]
    for idx, name in enumerate(("first.note", "second.note")):
        content = f"content-{idx}".encode()
        md5 = hashlib.md5(content).hexdigest()
        key = f"collide_blob_{idx}"
        await blob_storage.put(USER_DATA_BUCKET, key, content)
        await file_service.finish_upload(user, name, "", md5, key)

    first = await file_service.get_file_info(user, "first.note")
    assert first is not None
    with pytest.raises(FileAlreadyExists):
        await file_service.rename_item(user, first.id, "second.note")


async def test_rename_pdf_mark_pair_is_atomic_and_publishes_both_moves(
    file_service: FileService,
    blob_storage: BlobStorage,
    event_bus: LocalEventBus,
    create_test_user: None,
    test_users: list[str],
) -> None:
    """A paired PDF rename updates both VFS names together and emits both move events."""
    user = test_users[0]
    entities = []
    for name, key, content in (
        ("paper.pdf", "paper_pdf_blob", b"pdf"),
        ("paper.pdf.mark", "paper_mark_blob", b"mark"),
        ("taken.pdf.mark", "taken_mark_blob", b"orphan mark"),
    ):
        md5 = hashlib.md5(content).hexdigest()
        await blob_storage.put(USER_DATA_BUCKET, key, content)
        entities.append(await file_service.finish_upload(user, name, "", md5, key))
    pdf, mark, _ = entities

    moved_events: list[VfsItemMovedEvent] = []

    async def capture(event: Event) -> None:
        assert isinstance(event, VfsItemMovedEvent)
        moved_events.append(event)

    event_bus.subscribe(VfsItemMovedEvent, capture)

    for bad_name in (
        "notes.txt",  # wrong extension
        ".pdf",  # empty stem
        "   .pdf",  # whitespace-only stem (trims to the same thing)
        "sub\\dir.pdf",  # backslash separator
        "bad\x00name.pdf",  # control character
    ):
        with pytest.raises(InvalidPath):
            await file_service.rename_pdf_mark_pair(user, pdf.id, mark.id, bad_name)
    with pytest.raises(FileAlreadyExists):
        await file_service.rename_pdf_mark_pair(user, pdf.id, mark.id, "taken.pdf")

    unchanged_pdf = await file_service.get_file_info_by_id(user, pdf.id)
    unchanged_mark = await file_service.get_file_info_by_id(user, mark.id)
    assert unchanged_pdf is not None and unchanged_pdf.name == "paper.pdf"
    assert unchanged_mark is not None and unchanged_mark.name == "paper.pdf.mark"

    # Surrounding whitespace is trimmed before the pair is renamed.
    await file_service.rename_pdf_mark_pair(user, pdf.id, mark.id, "  renamed.pdf  ")
    await asyncio.sleep(0.05)

    renamed_pdf = await file_service.get_file_info_by_id(user, pdf.id)
    renamed_mark = await file_service.get_file_info_by_id(user, mark.id)
    assert renamed_pdf is not None and renamed_pdf.name == "renamed.pdf"
    assert renamed_mark is not None and renamed_mark.name == "renamed.pdf.mark"
    assert [event.item_id for event in moved_events] == [pdf.id, mark.id]
    assert [event.new_name for event in moved_events] == [
        "renamed.pdf",
        "renamed.pdf.mark",
    ]


async def test_move_pdf_mark_pair_keeps_names_matched_when_only_sidecar_collides(
    file_service: FileService,
    blob_storage: BlobStorage,
    create_test_user: None,
    test_users: list[str],
) -> None:
    """A sidecar-only destination collision autorenames both members consistently."""
    user = test_users[0]
    destination = await file_service.create_directory(user, "Destination")
    for name, key, content, path in (
        ("paper.pdf", "move_pdf_blob", b"pdf", ""),
        ("paper.pdf.mark", "move_mark_blob", b"mark", ""),
        (
            "paper.pdf.mark",
            "destination_orphan_mark_blob",
            b"existing sidecar",
            "Destination",
        ),
    ):
        md5 = hashlib.md5(content).hexdigest()
        await blob_storage.put(USER_DATA_BUCKET, key, content)
        await file_service.finish_upload(user, name, path, md5, key)

    pdf = await file_service.get_file_info(user, "paper.pdf")
    mark = await file_service.get_file_info(user, "paper.pdf.mark")
    assert pdf is not None and mark is not None

    await file_service.move_pdf_mark_pair(user, pdf.id, mark.id, destination.id)

    moved_pdf = await file_service.get_file_info(user, "Destination/paper (1).pdf")
    moved_mark = await file_service.get_file_info(
        user, "Destination/paper (1).pdf.mark"
    )
    assert moved_pdf is not None
    assert moved_mark is not None


async def test_delete_pdf_mark_pair_recycles_both_files_together(
    file_service: FileService,
    blob_storage: BlobStorage,
    create_test_user: None,
    test_users: list[str],
) -> None:
    """Deleting a paired PDF places both original files in the recycle bin."""
    user = test_users[0]
    entities = []
    for name, key, content in (
        ("delete.pdf", "delete_pdf_blob", b"pdf"),
        ("delete.pdf.mark", "delete_mark_blob", b"mark"),
    ):
        md5 = hashlib.md5(content).hexdigest()
        await blob_storage.put(USER_DATA_BUCKET, key, content)
        entities.append(await file_service.finish_upload(user, name, "", md5, key))
    pdf, mark = entities

    await file_service.delete_pdf_mark_pair(user, pdf.id, mark.id)

    assert await file_service.get_file_info(user, "delete.pdf") is None
    assert await file_service.get_file_info(user, "delete.pdf.mark") is None
    recycled = await file_service.list_recycle(user)
    assert {item.name for item in recycled} == {"delete.pdf", "delete.pdf.mark"}


async def test_get_path_info_resolves_nested_path(
    file_service: FileService,
    blob_storage: BlobStorage,
    create_test_user: None,
    test_users: list[str],
) -> None:
    """get_path_info returns slash-separated path and id_path without root ID."""
    user = test_users[0]
    folder_a = await file_service.create_directory(user, "Alpha")
    folder_b = await file_service.create_directory_by_id(user, folder_a.id, "Beta")
    content = b"nested file"
    md5 = hashlib.md5(content).hexdigest()
    await blob_storage.put(USER_DATA_BUCKET, "path_info_blob", content)
    doc = await file_service.upload_finish_web(
        user, folder_b.id, "doc.note", md5, "path_info_blob"
    )

    info = await file_service.get_path_info(user, doc.id)
    assert info == PathInfo(
        path="Alpha/Beta/doc.note",
        id_path=f"{folder_a.id}/{folder_b.id}/{doc.id}",
    )


async def test_get_path_info_guards_against_cycle(
    file_service: FileService,
    session_manager: DatabaseSessionManager,
    create_test_user: None,
    test_users: list[str],
) -> None:
    """get_path_info terminates cleanly if corrupted parent links form a cycle."""
    user = test_users[0]
    folder_a = await file_service.create_directory(user, "CycleA")
    folder_b = await file_service.create_directory_by_id(user, folder_a.id, "CycleB")

    async with session_manager.session() as session:
        await session.execute(
            update(UserFileDO)
            .where(UserFileDO.id == folder_a.id)
            .values(directory_id=folder_b.id)
        )
        await session.commit()

    info = await file_service.get_path_info(user, folder_b.id)
    assert info == PathInfo(
        path="CycleA/CycleB",
        id_path=f"{folder_a.id}/{folder_b.id}",
    )


async def test_get_pdf_mark_pair_resolves_paired_files(
    file_service: FileService,
    blob_storage: BlobStorage,
    create_test_user: None,
    test_users: list[str],
) -> None:
    """get_pdf_mark_pair resolves an active PDF with its same-directory sidecar."""
    user = test_users[0]
    pdf_content = b"%PDF-1.4 fake pdf"
    mark_content = b"mark sidecar content"
    await blob_storage.put(USER_DATA_BUCKET, "pair_pdf", pdf_content)
    await blob_storage.put(USER_DATA_BUCKET, "pair_mark", mark_content)
    pdf_entity = await file_service.finish_upload(
        user, "paired.pdf", "/", hashlib.md5(pdf_content).hexdigest(), "pair_pdf"
    )
    mark_entity = await file_service.finish_upload(
        user, "paired.pdf.mark", "/", hashlib.md5(mark_content).hexdigest(), "pair_mark"
    )
    assert mark_entity.id  # sidecar registered

    user_id = await file_service.user_service.get_user_id(user)
    pair = await file_service.get_pdf_mark_pair(pdf_entity.id, user_id)
    assert pair is not None
    assert pair.pdf_file_id == pdf_entity.id
    assert pair.pdf_path.name  # blob path resolved
    assert pair.mark_path.name
    assert pair.pdf_md5 == hashlib.md5(pdf_content).hexdigest()
    assert pair.mark_md5 == hashlib.md5(mark_content).hexdigest()


async def test_get_pdf_mark_pair_returns_none_without_sidecar(
    file_service: FileService,
    blob_storage: BlobStorage,
    create_test_user: None,
    test_users: list[str],
) -> None:
    """get_pdf_mark_pair returns None when the PDF has no active sidecar."""
    user = test_users[0]
    pdf_content = b"%PDF-1.4 fake pdf"
    await blob_storage.put(USER_DATA_BUCKET, "solo_pdf", pdf_content)
    pdf_entity = await file_service.finish_upload(
        user, "solo.pdf", "/", hashlib.md5(pdf_content).hexdigest(), "solo_pdf"
    )
    user_id = await file_service.user_service.get_user_id(user)

    assert await file_service.get_pdf_mark_pair(pdf_entity.id, user_id) is None


async def test_get_pdf_mark_pair_ignores_sidecar_in_other_directory(
    file_service: FileService,
    blob_storage: BlobStorage,
    create_test_user: None,
    test_users: list[str],
) -> None:
    """get_pdf_mark_pair does not pair a sidecar that lives in a different folder."""
    user = test_users[0]
    pdf_content = b"%PDF-1.4 fake pdf"
    mark_content = b"mark sidecar content"
    await blob_storage.put(USER_DATA_BUCKET, "dir_pdf", pdf_content)
    await blob_storage.put(USER_DATA_BUCKET, "dir_mark", mark_content)
    await file_service.create_directory(user, "PairDir")
    pdf_entity = await file_service.finish_upload(
        user, "dirtest.pdf", "/PairDir", hashlib.md5(pdf_content).hexdigest(), "dir_pdf"
    )
    # Same name, different directory: must not pair.
    await file_service.finish_upload(
        user, "dirtest.pdf.mark", "/", hashlib.md5(mark_content).hexdigest(), "dir_mark"
    )
    user_id = await file_service.user_service.get_user_id(user)

    assert await file_service.get_pdf_mark_pair(pdf_entity.id, user_id) is None


async def test_find_paired_pdf_id_by_name_refuses_ambiguous_matches(
    file_service: FileService,
    blob_storage: BlobStorage,
    create_test_user: None,
    test_users: list[str],
) -> None:
    """find_paired_pdf_id_by_name refuses to guess when the directory is unknown."""
    user = test_users[0]
    content = b"%PDF-1.4 fake pdf"
    md5 = hashlib.md5(content).hexdigest()
    await blob_storage.put(USER_DATA_BUCKET, "amb_pdf_a", content)
    await blob_storage.put(USER_DATA_BUCKET, "amb_pdf_b", content)
    folder_a = await file_service.create_directory(user, "AmbA")
    folder_b = await file_service.create_directory(user, "AmbB")
    pdf_a = await file_service.finish_upload(
        user, "ambiguous.pdf", "/AmbA", md5, "amb_pdf_a"
    )
    pdf_b = await file_service.finish_upload(
        user, "ambiguous.pdf", "/AmbB", md5, "amb_pdf_b"
    )
    user_id = await file_service.user_service.get_user_id(user)

    # Unknown directory: ambiguous across two folders -> None.
    assert (
        await file_service.find_paired_pdf_id_by_name(
            user_id=user_id, mark_name="ambiguous.pdf.mark"
        )
        is None
    )
    # Scoped to one folder: unambiguous.
    assert (
        await file_service.find_paired_pdf_id_by_name(
            user_id=user_id, mark_name="ambiguous.pdf.mark", directory_id=folder_a.id
        )
        == pdf_a.id
    )
    assert (
        await file_service.find_paired_pdf_id_by_name(
            user_id=user_id, mark_name="ambiguous.pdf.mark", directory_id=folder_b.id
        )
        == pdf_b.id
    )


async def test_get_paired_pdf_id_for_mark_finds_same_directory_pdf(
    file_service: FileService,
    blob_storage: BlobStorage,
    create_test_user: None,
    test_users: list[str],
) -> None:
    """get_paired_pdf_id_for_mark finds the same-directory PDF for an uploaded sidecar."""
    user = test_users[0]
    pdf_content = b"%PDF-1.4 fake pdf"
    mark_content = b"mark sidecar content"
    await blob_storage.put(USER_DATA_BUCKET, "rev_pdf", pdf_content)
    await blob_storage.put(USER_DATA_BUCKET, "rev_mark", mark_content)
    pdf_entity = await file_service.finish_upload(
        user, "revidx.pdf", "/", hashlib.md5(pdf_content).hexdigest(), "rev_pdf"
    )
    mark_entity = await file_service.finish_upload(
        user, "revidx.pdf.mark", "/", hashlib.md5(mark_content).hexdigest(), "rev_mark"
    )
    user_id = await file_service.user_service.get_user_id(user)

    assert (
        await file_service.get_paired_pdf_id_for_mark(
            mark_file_id=mark_entity.id, user_id=user_id
        )
        == pdf_entity.id
    )

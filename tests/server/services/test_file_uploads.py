"""Unit tests for upload staging, quota math, and event-building helpers."""

import hashlib

import pytest

from supernote.server.constants import USER_DATA_BUCKET
from supernote.server.db.models.file import UserFileDO
from supernote.server.events import (
    NoteUpdatedEvent,
    VfsContentUpdatedEvent,
    VfsItemCreatedEvent,
)
from supernote.server.exceptions import InvalidPath
from supernote.server.services.blob import BlobStorage
from supernote.server.services.file import FileService
from supernote.server.services.file_uploads import (
    FileUpsertResult,
    build_file_upsert_events,
    extract_apply_parent_path,
    is_over_quota,
)


@pytest.mark.parametrize(
    ("path_str", "filename", "expected"),
    [
        ("/doc.note", "doc.note", ""),
        ("doc.note", "doc.note", ""),
        ("/Note/sub/doc.note", "doc.note", "Note/sub"),
        ("Note/sub/doc.note/", "doc.note", "Note/sub"),
        ("/Note/sub", "doc.note", "Note/sub"),
        ("/", "doc.note", ""),
    ],
)
def test_extract_apply_parent_path(path_str: str, filename: str, expected: str) -> None:
    """Device upload-apply paths normalize to the parent directory without leading/trailing slashes."""
    assert extract_apply_parent_path(path_str, filename) == expected


@pytest.mark.parametrize(
    ("configured_limit", "current_used", "net_change", "expected"),
    [
        (0, 100, 50, False),
        (100, 90, 0, False),
        (100, 90, -10, False),
        (100, 90, 10, False),
        (100, 90, 11, True),
    ],
)
def test_is_over_quota(
    configured_limit: int, current_used: int, net_change: int, expected: bool
) -> None:
    """Quota check rejects only positive net increases beyond a positive configured limit."""
    assert is_over_quota(configured_limit, current_used, net_change) is expected


def _make_node(*, name: str, md5: str = "md5_new", size: int = 42) -> UserFileDO:
    return UserFileDO(
        id=10,
        user_id=1,
        directory_id=2,
        file_name=name,
        is_folder="N",
        size=size,
        md5=md5,
        storage_key="blob_1",
        create_time=100,
        update_time=200,
    )


def test_build_file_upsert_events_new_note_file() -> None:
    """Creating a new .note emits VfsItemCreatedEvent and NoteUpdatedEvent."""
    node = _make_node(name="meeting.note")
    events = build_file_upsert_events(
        user_id=1,
        upsert_result=FileUpsertResult(node=node, was_existing=False),
        vfs_full_path="Note/meeting.note",
        note_file_path="Note/meeting.note",
        defer_note_processing=True,
    )

    assert events == [
        VfsItemCreatedEvent(
            user_id=1,
            item_id=10,
            parent_id=2,
            name="meeting.note",
            is_folder=False,
            full_path="Note/meeting.note",
            size=42,
            md5="md5_new",
        ),
        NoteUpdatedEvent(
            file_id=10,
            user_id=1,
            file_path="Note/meeting.note",
            defer_processing=True,
        ),
    ]


def test_build_file_upsert_events_overwrite_with_new_md5() -> None:
    """Overwriting an existing non-note file with a new MD5 emits VfsContentUpdatedEvent only."""
    node = _make_node(name="readme.txt", md5="md5_v2")
    events = build_file_upsert_events(
        user_id=1,
        upsert_result=FileUpsertResult(
            node=node, was_existing=True, previous_md5="md5_v1"
        ),
        vfs_full_path="readme.txt",
        note_file_path="readme.txt",
        defer_note_processing=False,
    )

    assert events == [
        VfsContentUpdatedEvent(
            user_id=1,
            item_id=10,
            parent_id=2,
            name="readme.txt",
            full_path="readme.txt",
            size=42,
            old_md5="md5_v1",
            new_md5="md5_v2",
        )
    ]


def test_build_file_upsert_events_overwrite_same_md5_skips_content_updated() -> None:
    """Overwriting a file with identical MD5 does not emit VfsContentUpdatedEvent."""
    node = _make_node(name="readme.txt", md5="md5_same")
    events = build_file_upsert_events(
        user_id=1,
        upsert_result=FileUpsertResult(
            node=node, was_existing=True, previous_md5="md5_same"
        ),
        vfs_full_path="readme.txt",
        note_file_path="readme.txt",
        defer_note_processing=False,
    )

    assert events == []


async def test_check_upload_apply_device_rejects_file_as_parent(
    file_service: FileService,
    blob_storage: BlobStorage,
    create_test_user: None,
    test_users: list[str],
) -> None:
    """Device upload-apply rejects a parent path that resolves to an existing file."""
    user = test_users[0]
    content = b"existing file"
    md5 = hashlib.md5(content).hexdigest()
    await blob_storage.put(USER_DATA_BUCKET, "existing_file_blob", content)
    await file_service.finish_upload(user, "blocker.txt", "", md5, "existing_file_blob")

    with pytest.raises(InvalidPath, match="not a directory"):
        await file_service.check_upload_apply_device(
            user, "blocker.txt/child.note", "child.note", 10
        )


async def test_finish_device_upload_rejects_file_as_parent_and_cleans_blob(
    file_service: FileService,
    blob_storage: BlobStorage,
    create_test_user: None,
    test_users: list[str],
) -> None:
    """Device upload finish rejects a file parent path and cleans up the staged blob."""
    user = test_users[0]
    content = b"existing file"
    md5 = hashlib.md5(content).hexdigest()
    await blob_storage.put(USER_DATA_BUCKET, "parent_file_blob", content)
    await file_service.finish_upload(user, "blocker.txt", "", md5, "parent_file_blob")

    child_content = b"child payload"
    child_md5 = hashlib.md5(child_content).hexdigest()
    await blob_storage.put(USER_DATA_BUCKET, "orphan_child_blob", child_content)

    with pytest.raises(InvalidPath, match="not a directory"):
        await file_service.finish_upload(
            user, "child.note", "blocker.txt", child_md5, "orphan_child_blob"
        )

    assert not await blob_storage.exists(USER_DATA_BUCKET, "orphan_child_blob")


async def test_finish_device_upload_rejects_existing_folder_collision_and_cleans_blob(
    file_service: FileService,
    blob_storage: BlobStorage,
    create_test_user: None,
    test_users: list[str],
) -> None:
    """Device upload finish rejects uploading a file over an existing folder name and cleans up the staged blob."""
    user = test_users[0]
    await file_service.create_directory(user, "Projects/Subdir")

    payload = b"cannot overwrite folder"
    md5 = hashlib.md5(payload).hexdigest()
    await blob_storage.put(USER_DATA_BUCKET, "folder_collide_blob", payload)

    with pytest.raises(InvalidPath, match="existing directory"):
        await file_service.finish_upload(
            user, "Subdir", "Projects", md5, "folder_collide_blob"
        )

    assert not await blob_storage.exists(USER_DATA_BUCKET, "folder_collide_blob")


async def test_device_upload_target_lock_key_matches_web_upload_for_existing_dir(
    file_service: FileService,
    test_user_id: int,
    test_users: list[str],
) -> None:
    """Device uploads share the same per-target lock key as Web uploads when the parent directory exists."""
    user = test_users[0]
    folder = await file_service.create_directory(user, "SharedDir")

    lock_key = await file_service._uploads._resolve_device_target_lock_key(
        test_user_id, "SharedDir", "doc.note"
    )
    assert lock_key == f"vfs:{test_user_id}:{folder.id}:doc.note"

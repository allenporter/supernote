"""Unit tests for upload staging, quota math, and event-building helpers."""

import pytest

from supernote.server.db.models.file import UserFileDO
from supernote.server.events import (
    NoteUpdatedEvent,
    VfsContentUpdatedEvent,
    VfsItemCreatedEvent,
)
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

"""Unit and service tests for `supernote.server.components.files.publish`."""

from __future__ import annotations

import hashlib
import io
from typing import Any
from unittest.mock import patch

import pytest

from supernote.notebook import load
from supernote.server.components.files.builder import DocumentFormat
from supernote.server.components.files.publish import (
    MAX_MARKDOWN_BYTES,
    MAX_NOTE_MARKDOWN_BYTES,
    append_note_pages,
    commit_bytes_upload,
    parse_document_format,
    publish_markdown_document,
)
from supernote.server.constants import USER_DATA_BUCKET
from supernote.server.exceptions import FileAlreadyExists, FileConflict, FileNotFound
from supernote.server.keys import BLOB_STORAGE_KEY, FILE_SERVICE_KEY


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("epub", DocumentFormat.EPUB),
        ("EPUB", DocumentFormat.EPUB),
        (" pdf ", DocumentFormat.PDF),
        ("note", DocumentFormat.NOTE),
        (" NOTE ", DocumentFormat.NOTE),
    ],
)
def test_parse_document_format_valid(raw: str, expected: DocumentFormat) -> None:
    """Valid format strings normalize to `DocumentFormat`."""
    assert parse_document_format(raw) is expected


@pytest.mark.parametrize("bad", ["", "docx", "html", "rtf"])
def test_parse_document_format_invalid(bad: str) -> None:
    """Unsupported format strings raise `ValueError`."""
    with pytest.raises(ValueError, match="Unsupported format"):
        parse_document_format(bad)


async def test_publish_markdown_auto_creates_inbox_and_commits_epub(
    client: Any,
    test_user_id: int,
    test_users: list[str],
) -> None:
    """Publishing to `/INBOX` auto-creates `/INBOX`, renders EPUB, and persists blob."""
    _ = test_user_id
    file_service = client.app[FILE_SERVICE_KEY]
    blob_storage = client.app[BLOB_STORAGE_KEY]

    entity, doc = await publish_markdown_document(
        file_service,
        blob_storage,
        email=test_users[0],
        title="Weekly Brief",
        markdown="# Highlights\n\n- Item one\n",
        fmt=DocumentFormat.EPUB,
    )

    assert entity.name == "Weekly Brief.epub"
    assert entity.full_path == "INBOX/Weekly Brief.epub"
    assert entity.size == len(doc.content)
    assert entity.md5 == hashlib.md5(doc.content).hexdigest()
    assert doc.media_type == "application/epub+zip"
    assert doc.content[:2] == b"PK"


async def test_publish_markdown_renders_pdf_and_appends_extension_for_custom_name(
    client: Any,
    test_user_id: int,
    test_users: list[str],
) -> None:
    """Custom `file_name` without `.pdf` gets `.pdf` appended and stores valid PDF bytes."""
    _ = test_user_id
    file_service = client.app[FILE_SERVICE_KEY]
    blob_storage = client.app[BLOB_STORAGE_KEY]

    entity, doc = await publish_markdown_document(
        file_service,
        blob_storage,
        email=test_users[0],
        title="Paper Notes",
        markdown="## Summary\n\nClean e-ink PDF output.\n",
        fmt=DocumentFormat.PDF,
        file_name="paper-notes",
    )

    assert entity.name == "paper-notes.pdf"
    assert doc.media_type == "application/pdf"
    assert doc.content.startswith(b"%PDF-")


async def test_publish_markdown_enforces_overwrite_flag(
    client: Any,
    test_user_id: int,
    test_users: list[str],
) -> None:
    """Duplicate publishes fail with `FileAlreadyExists` unless `overwrite=True`."""
    _ = test_user_id
    file_service = client.app[FILE_SERVICE_KEY]
    blob_storage = client.app[BLOB_STORAGE_KEY]

    await publish_markdown_document(
        file_service,
        blob_storage,
        email=test_users[0],
        title="Brief",
        markdown="First version",
    )

    with pytest.raises(FileAlreadyExists):
        await publish_markdown_document(
            file_service,
            blob_storage,
            email=test_users[0],
            title="Brief",
            markdown="Second version",
            overwrite=False,
        )

    replaced, _ = await publish_markdown_document(
        file_service,
        blob_storage,
        email=test_users[0],
        title="Brief",
        markdown="Second version with more text",
        overwrite=True,
    )
    assert replaced.name == "Brief.epub"


async def test_publish_markdown_rejects_missing_custom_directory(
    client: Any,
    test_user_id: int,
    test_users: list[str],
) -> None:
    """Non-`/INBOX` target directories are not auto-created and raise `FileNotFound`."""
    _ = test_user_id
    file_service = client.app[FILE_SERVICE_KEY]
    blob_storage = client.app[BLOB_STORAGE_KEY]

    with pytest.raises(FileNotFound):
        await publish_markdown_document(
            file_service,
            blob_storage,
            email=test_users[0],
            title="Brief",
            markdown="Hello",
            directory_path="/MISSING",
        )


@pytest.mark.parametrize(
    ("title", "markdown"),
    [
        ("   ", "valid markdown"),
        ("Valid Title", "   "),
        ("Valid Title", "x" * (MAX_MARKDOWN_BYTES + 1)),
    ],
)
async def test_publish_markdown_rejects_invalid_inputs(
    client: Any,
    test_users: list[str],
    title: str,
    markdown: str,
) -> None:
    """Blank title/markdown or oversized markdown raises `ValueError`."""
    file_service = client.app[FILE_SERVICE_KEY]
    blob_storage = client.app[BLOB_STORAGE_KEY]

    with pytest.raises(ValueError):
        await publish_markdown_document(
            file_service,
            blob_storage,
            email=test_users[0],
            title=title,
            markdown=markdown,
        )


async def test_publish_markdown_renders_note_with_extension(
    client: Any,
    test_user_id: int,
    test_users: list[str],
) -> None:
    """Publishing with `DocumentFormat.NOTE` appends `.note` and commits a valid `.note` blob."""
    _ = test_user_id
    file_service = client.app[FILE_SERVICE_KEY]
    blob_storage = client.app[BLOB_STORAGE_KEY]

    entity, doc = await publish_markdown_document(
        file_service,
        blob_storage,
        email=test_users[0],
        title="Sprint Plan",
        markdown="# Sprint Plan\n\n- Ship note upload\n",
        fmt=DocumentFormat.NOTE,
        file_name="sprint-plan",
    )

    assert entity.name == "sprint-plan.note"
    assert entity.full_path == "INBOX/sprint-plan.note"
    assert doc.media_type == "application/octet-stream"
    assert doc.content.startswith(b"noteSN_FILE_VER_")


async def test_publish_markdown_rejects_oversized_note_markdown(
    client: Any,
    test_users: list[str],
) -> None:
    """Markdown exceeding `MAX_NOTE_MARKDOWN_BYTES` raises `ValueError` for `DocumentFormat.NOTE`."""
    file_service = client.app[FILE_SERVICE_KEY]
    blob_storage = client.app[BLOB_STORAGE_KEY]

    with pytest.raises(ValueError, match=str(MAX_NOTE_MARKDOWN_BYTES)):
        await publish_markdown_document(
            file_service,
            blob_storage,
            email=test_users[0],
            title="Too Big",
            markdown="x" * (MAX_NOTE_MARKDOWN_BYTES + 1),
            fmt=DocumentFormat.NOTE,
        )


async def test_append_note_pages_aborts_on_concurrent_update(
    file_service: Any,
    blob_storage: Any,
    create_test_user: None,
    test_users: list[str],
) -> None:
    """A concurrent file update during rendering aborts with `FileConflict` instead of overwriting."""
    _ = create_test_user

    entity, _ = await publish_markdown_document(
        file_service,
        blob_storage,
        email=test_users[0],
        title="Daily Log",
        markdown="# Page 1\n\nInitial.\n",
        fmt=DocumentFormat.NOTE,
    )

    real_commit = commit_bytes_upload
    tablet_entity = None

    async def concurrent_tablet_sync(*args: Any, **kwargs: Any) -> Any:
        nonlocal tablet_entity
        if kwargs.get("expected_existing_md5") is not None:
            tablet_entity, _ = await publish_markdown_document(
                file_service,
                blob_storage,
                email=test_users[0],
                title="Daily Log",
                markdown="# Page 1\n\nTablet edit.\n\n<!-- pagebreak -->\n\n# Page 2\n\nTablet page 2.\n",
                fmt=DocumentFormat.NOTE,
                overwrite=True,
            )
        return await real_commit(*args, **kwargs)

    with (
        patch(
            "supernote.server.components.files.publish.commit_bytes_upload",
            side_effect=concurrent_tablet_sync,
        ),
        pytest.raises(FileConflict),
    ):
        await append_note_pages(
            file_service,
            blob_storage,
            email=test_users[0],
            file_id=entity.id,
            content="# Page 3\n\nShould abort.\n",
        )

    assert tablet_entity is not None
    current = await file_service.get_file_info_by_id(test_users[0], entity.id)
    assert current is not None
    assert current.md5 == tablet_entity.md5
    assert current.storage_key is not None
    stored = await blob_storage.get_bytes(USER_DATA_BUCKET, current.storage_key)
    assert load(io.BytesIO(stored)).total_pages == 2


async def test_append_note_pages_by_path(
    file_service: Any,
    blob_storage: Any,
    create_test_user: None,
    test_users: list[str],
) -> None:
    """`append_note_pages` resolves a `.note` file by VFS `path` and appends Markdown pages."""
    _ = create_test_user

    await publish_markdown_document(
        file_service,
        blob_storage,
        email=test_users[0],
        title="Path Log",
        markdown="# Page 1\n\nInitial.\n",
        fmt=DocumentFormat.NOTE,
    )

    result = await append_note_pages(
        file_service,
        blob_storage,
        email=test_users[0],
        path="/INBOX/Path Log.note",
        content="# Page 2\n\nAdded by path.\n",
    )

    assert result.pages_added == 1
    assert result.total_pages == 2
    assert result.entity.storage_key is not None
    stored = await blob_storage.get_bytes(USER_DATA_BUCKET, result.entity.storage_key)
    assert load(io.BytesIO(stored)).total_pages == 2


async def test_append_note_pages_rejects_mismatched_expected_md5(
    file_service: Any,
    blob_storage: Any,
    create_test_user: None,
    test_users: list[str],
) -> None:
    """Explicit `expected_md5` mismatch raises `FileConflict`."""
    _ = create_test_user

    entity, _ = await publish_markdown_document(
        file_service,
        blob_storage,
        email=test_users[0],
        title="Pinned Note",
        markdown="# Page 1\n\nInitial.\n",
        fmt=DocumentFormat.NOTE,
    )

    with pytest.raises(FileConflict):
        await append_note_pages(
            file_service,
            blob_storage,
            email=test_users[0],
            file_id=entity.id,
            content="# Page 2\n\nShould fail.\n",
            expected_md5="0" * 32,
        )

"""Unit and service tests for `supernote.server.components.files.publish`."""

from __future__ import annotations

import hashlib
from typing import Any

import pytest

from supernote.server.components.files.builder import DocumentFormat
from supernote.server.components.files.publish import (
    MAX_MARKDOWN_BYTES,
    MAX_NOTE_MARKDOWN_BYTES,
    parse_document_format,
    publish_markdown_document,
)
from supernote.server.exceptions import FileAlreadyExists, FileNotFound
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

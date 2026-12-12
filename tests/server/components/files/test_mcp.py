"""MCP protocol tests for `supernote.server.components.files.mcp`."""

from __future__ import annotations

import asyncio
import hashlib
import io
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import update

from supernote.client.device import DeviceClient
from supernote.models.base import ErrorCode
from supernote.notebook import load as load_notebook
from supernote.server.components.api_keys import API_KEY_SERVICE_KEY
from supernote.server.components.files import mcp as files_mcp
from supernote.server.components.files.fetch import (
    FetchedDocument,
    RemoteFetchError,
    RemoteResourceTooLargeError,
)
from supernote.server.db.models.user import UserDO
from supernote.server.db.session import DatabaseSessionManager
from supernote.server.events import VfsItemCreatedEvent, VfsItemDeletedEvent
from supernote.server.keys import EVENT_BUS_KEY, FILE_SERVICE_KEY
from tests.server.components.conftest import call_mcp_tool, mcp_session


@pytest.fixture
def mcp_enabled() -> bool:
    """Enable the embedded MCP Streamable HTTP server for protocol tests."""
    return True


async def test_files_mcp_upload_utf8_and_list_files(
    client: Any,
    mcp_url: str,
    auth_headers: dict[str, str],
    test_user_id: int,
    test_users: list[str],
) -> None:
    """`upload_document` lands UTF-8 Markdown, emits `VfsItemCreatedEvent`, and appears in `list_files`."""
    file_service = client.app[FILE_SERVICE_KEY]
    event_bus = client.app[EVENT_BUS_KEY]
    await file_service.create_directory(test_users[0], "/INBOX")

    created_events: list[VfsItemCreatedEvent] = []

    async def _on_created(ev: VfsItemCreatedEvent) -> None:
        created_events.append(ev)

    event_bus.subscribe(VfsItemCreatedEvent, _on_created)

    md_text = "# Research Brief\n\nSummary for e-ink reading.\n"
    expected_md5 = hashlib.md5(md_text.encode("utf-8")).hexdigest()

    async with mcp_session(mcp_url, auth_headers) as session:
        tools = await session.list_tools()
        assert {
            "list_files",
            "upload_document",
            "upload_from_url",
            "create_upload_url",
            "create_folder",
            "delete_item",
        }.issubset({t.name for t in tools.tools})

        res = await call_mcp_tool(
            session,
            "upload_document",
            {
                "directory_path": "/INBOX",
                "file_name": "brief.md",
                "content": md_text,
                "reason": "deliver brief to inbox",
            },
        )
        await asyncio.sleep(0)

        assert res["success"] is True
        assert res["file"]["name"] == "brief.md"
        assert res["file"]["path"] == "/INBOX/brief.md"
        assert res["file"]["is_folder"] is False
        assert res["file"]["size"] == len(md_text.encode("utf-8"))
        assert res["file"]["md5"] == expected_md5

        assert len(created_events) == 1
        assert created_events[0].user_id == test_user_id
        assert created_events[0].name == "brief.md"

        flat = await call_mcp_tool(session, "list_files", {"path": "/INBOX"})
        assert flat["success"] is True
        assert [i["name"] for i in flat["items"]] == ["brief.md"]

        recursive = await call_mcp_tool(
            session, "list_files", {"path": "/", "recursive": True}
        )
        assert recursive["success"] is True
        assert any(i["path"] == "/INBOX/brief.md" for i in recursive["items"])


async def test_files_mcp_upload_rejects_invalid_inputs(
    client: Any,
    mcp_url: str,
    auth_headers: dict[str, str],
    test_users: list[str],
) -> None:
    """Invalid filenames return BAD_REQUEST."""
    file_service = client.app[FILE_SERVICE_KEY]
    await file_service.create_directory(test_users[0], "/INBOX")

    async with mcp_session(mcp_url, auth_headers) as session:
        for file_name in ("", "   ", " brief.md", "sub/brief.md", ".."):
            res = await call_mcp_tool(
                session,
                "upload_document",
                {
                    "directory_path": "/INBOX",
                    "file_name": file_name,
                    "content": "hello",
                },
            )
            assert res["success"] is False, f"expected failure for {file_name!r}"
            assert res["errorCode"] == ErrorCode.BAD_REQUEST


async def test_files_mcp_upload_enforces_size_limit(
    client: Any,
    mcp_url: str,
    auth_headers: dict[str, str],
    test_users: list[str],
) -> None:
    """Payloads exceeding `MAX_INLINE_UPLOAD_BYTES` are rejected before commit."""
    file_service = client.app[FILE_SERVICE_KEY]
    await file_service.create_directory(test_users[0], "/INBOX")

    with patch.object(files_mcp, "MAX_INLINE_UPLOAD_BYTES", 8):
        async with mcp_session(mcp_url, auth_headers) as session:
            too_big = await call_mcp_tool(
                session,
                "upload_document",
                {
                    "directory_path": "/INBOX",
                    "file_name": "too_big.txt",
                    "content": "0123456789",
                },
            )

    assert too_big["success"] is False
    assert too_big["errorCode"] == ErrorCode.BAD_REQUEST


async def test_files_mcp_rejects_missing_dir_and_folder_collision(
    client: Any,
    mcp_url: str,
    auth_headers: dict[str, str],
    test_users: list[str],
) -> None:
    """Missing folders return NOT_FOUND and uploading over an existing folder returns BAD_REQUEST."""
    file_service = client.app[FILE_SERVICE_KEY]
    await file_service.create_directory(test_users[0], "/INBOX")

    async with mcp_session(mcp_url, auth_headers) as session:
        missing_list = await call_mcp_tool(
            session, "list_files", {"path": "/NO_SUCH_DIR"}
        )
        missing_upload = await call_mcp_tool(
            session,
            "upload_document",
            {
                "directory_path": "/NO_SUCH_DIR",
                "file_name": "paper.pdf",
                "content": "hello",
            },
        )
        folder_collision = await call_mcp_tool(
            session,
            "upload_document",
            {
                "directory_path": "/",
                "file_name": "INBOX",
                "content": "hello",
            },
        )

    assert missing_list["success"] is False
    assert missing_list["errorCode"] == ErrorCode.NOT_FOUND
    assert missing_upload["success"] is False
    assert missing_upload["errorCode"] == ErrorCode.NOT_FOUND
    assert folder_collision["success"] is False
    assert folder_collision["errorCode"] == ErrorCode.BAD_REQUEST


async def test_files_mcp_upload_quota_exceeded(
    client: Any,
    mcp_url: str,
    auth_headers: dict[str, str],
    session_manager: DatabaseSessionManager,
    test_user_id: int,
    test_users: list[str],
) -> None:
    """Uploads exceeding user storage quota return QUOTA_EXCEEDED."""
    file_service = client.app[FILE_SERVICE_KEY]
    await file_service.create_directory(test_users[0], "/INBOX")

    async with session_manager.session() as db_session:
        await db_session.execute(
            update(UserDO).where(UserDO.id == test_user_id).values(total_capacity=5)
        )
        await db_session.commit()

    async with mcp_session(mcp_url, auth_headers) as session:
        over_quota = await call_mcp_tool(
            session,
            "upload_document",
            {
                "directory_path": "/INBOX",
                "file_name": "big.txt",
                "content": "0123456789",
            },
        )

    assert over_quota["success"] is False
    assert over_quota["errorCode"] == ErrorCode.QUOTA_EXCEEDED


async def test_files_mcp_upload_conflict_and_overwrite(
    client: Any,
    mcp_url: str,
    auth_headers: dict[str, str],
    test_users: list[str],
) -> None:
    """`upload_document` rejects conflicts by default (`CONFLICT`) and replaces when `overwrite=True`."""
    file_service = client.app[FILE_SERVICE_KEY]
    await file_service.create_directory(test_users[0], "/INBOX")

    async with mcp_session(mcp_url, auth_headers) as session:
        first = await call_mcp_tool(
            session,
            "upload_document",
            {"directory_path": "/INBOX", "file_name": "notes.md", "content": "v1"},
        )
        assert first["success"] is True

        conflict = await call_mcp_tool(
            session,
            "upload_document",
            {"directory_path": "/INBOX", "file_name": "notes.md", "content": "v2"},
        )
        assert conflict["success"] is False
        assert conflict["errorCode"] == ErrorCode.CONFLICT

        replaced = await call_mcp_tool(
            session,
            "upload_document",
            {
                "directory_path": "/INBOX",
                "file_name": "notes.md",
                "content": "v2 updated",
                "overwrite": True,
            },
        )
        assert replaced["success"] is True
        assert replaced["file"]["file_id"] == first["file"]["file_id"]
        assert replaced["file"]["md5"] == hashlib.md5(b"v2 updated").hexdigest()


async def test_files_mcp_create_folder_and_emit_event(
    client: Any,
    mcp_url: str,
    auth_headers: dict[str, str],
    test_user_id: int,
) -> None:
    """`create_folder` creates nested directories and emits `VfsItemCreatedEvent`."""
    event_bus = client.app[EVENT_BUS_KEY]
    created_events: list[VfsItemCreatedEvent] = []

    async def _on_created(ev: VfsItemCreatedEvent) -> None:
        created_events.append(ev)

    event_bus.subscribe(VfsItemCreatedEvent, _on_created)

    async with mcp_session(mcp_url, auth_headers) as session:
        res = await call_mcp_tool(
            session,
            "create_folder",
            {"path": "/DOCUMENT/Research/2026", "reason": "organize papers"},
        )
        await asyncio.sleep(0)

    assert res["success"] is True
    assert res["folder"]["name"] == "2026"
    assert res["folder"]["path"] == "/DOCUMENT/Research/2026"
    assert res["folder"]["is_folder"] is True
    assert len(created_events) == 1
    assert created_events[0].user_id == test_user_id
    assert created_events[0].is_folder is True


async def test_files_mcp_create_folder_rejects_invalid_paths(
    mcp_url: str,
    auth_headers: dict[str, str],
) -> None:
    """Invalid or root folder paths return BAD_REQUEST."""
    async with mcp_session(mcp_url, auth_headers) as session:
        for bad_path in (
            "",
            "   ",
            "/",
            "/DOCUMENT//Research",
            "/DOCUMENT/../etc",
            "/DOCUMENT/ .",
        ):
            res = await call_mcp_tool(session, "create_folder", {"path": bad_path})
            assert res["success"] is False, f"expected failure for {bad_path!r}"
            assert res["errorCode"] == ErrorCode.BAD_REQUEST


async def test_files_mcp_delete_item_soft_deletes_and_protects_system_dirs(
    client: Any,
    mcp_url: str,
    auth_headers: dict[str, str],
    test_user_id: int,
    test_users: list[str],
) -> None:
    """`delete_item` moves files to the recycle bin, emits `VfsItemDeletedEvent`, and blocks system directories."""
    file_service = client.app[FILE_SERVICE_KEY]
    event_bus = client.app[EVENT_BUS_KEY]
    inbox = await file_service.create_directory(test_users[0], "/INBOX")

    deleted_events: list[VfsItemDeletedEvent] = []

    async def _on_deleted(ev: VfsItemDeletedEvent) -> None:
        deleted_events.append(ev)

    event_bus.subscribe(VfsItemDeletedEvent, _on_deleted)

    async with mcp_session(mcp_url, auth_headers) as session:
        uploaded = await call_mcp_tool(
            session,
            "upload_document",
            {"directory_path": "/INBOX", "file_name": "temp.md", "content": "bye"},
        )
        file_id = uploaded["file"]["file_id"]

        deleted = await call_mcp_tool(
            session,
            "delete_item",
            {"file_id": file_id, "reason": "clean up temp note"},
        )
        await asyncio.sleep(0)

        assert deleted["success"] is True
        assert deleted["deleted"]["file_id"] == file_id
        assert deleted["deleted"]["name"] == "temp.md"
        assert len(deleted_events) == 1
        assert deleted_events[0].user_id == test_user_id
        assert deleted_events[0].item_id == int(file_id)

        # File is no longer listed in /INBOX and is in the recycle bin
        inbox_items = await call_mcp_tool(session, "list_files", {"path": "/INBOX"})
        assert inbox_items["items"] == []
        recycled = await file_service.list_recycle(test_users[0])
        assert [r.name for r in recycled] == ["temp.md"]

        # Protected system directory cannot be deleted
        sys_del = await call_mcp_tool(
            session, "delete_item", {"file_id": str(inbox.id)}
        )
        assert sys_del["success"] is False
        assert sys_del["errorCode"] == ErrorCode.FORBIDDEN

        # Invalid and non-existent file IDs
        bad_id = await call_mcp_tool(session, "delete_item", {"file_id": "abc"})
        assert bad_id["success"] is False
        assert bad_id["errorCode"] == ErrorCode.BAD_REQUEST

        zero_id = await call_mcp_tool(session, "delete_item", {"file_id": "0"})
        assert zero_id["success"] is False
        assert zero_id["errorCode"] == ErrorCode.BAD_REQUEST

        missing_id = await call_mcp_tool(session, "delete_item", {"file_id": "999999"})
        assert missing_id["success"] is False
        assert missing_id["errorCode"] == ErrorCode.NOT_FOUND


async def test_files_mcp_delete_item_user_isolation(
    client: Any,
    mcp_url: str,
    auth_headers: dict[str, str],
    session_manager: DatabaseSessionManager,
    test_users: list[str],
) -> None:
    """A user cannot delete another user's file by ID."""
    file_service = client.app[FILE_SERVICE_KEY]
    await file_service.create_directory(test_users[0], "/INBOX")

    async with session_manager.session() as db_session:
        other_user = UserDO(
            email="other_del@example.com",
            password_md5="unused",
            is_active=True,
        )
        db_session.add(other_user)
        await db_session.commit()
        await db_session.refresh(other_user)

    other_token, _ = await client.app[API_KEY_SERVICE_KEY].create_key(
        other_user.id, "other-del-key"
    )
    other_headers = {"x-access-token": other_token}

    async with mcp_session(mcp_url, auth_headers) as owner_session:
        uploaded = await call_mcp_tool(
            owner_session,
            "upload_document",
            {"directory_path": "/INBOX", "file_name": "owned.md", "content": "mine"},
        )
        file_id = uploaded["file"]["file_id"]

    async with mcp_session(mcp_url, other_headers) as other_session:
        res = await call_mcp_tool(other_session, "delete_item", {"file_id": file_id})
        assert res["success"] is False
        assert res["errorCode"] == ErrorCode.NOT_FOUND

    # Owner's file is untouched
    items = await file_service.list_folder(test_users[0], "/INBOX")
    assert [i.name for i in items] == ["owned.md"]


async def test_files_mcp_upload_from_url_defaults_to_inbox_and_infers_pdf_name(
    client: Any,
    mcp_url: str,
    auth_headers: dict[str, str],
    test_user_id: int,
    test_users: list[str],
) -> None:
    """`upload_from_url` defaults to `/INBOX`, infers `.pdf` from arXiv URLs, and emits sync events."""
    file_service = client.app[FILE_SERVICE_KEY]
    event_bus = client.app[EVENT_BUS_KEY]
    await file_service.create_directory(test_users[0], "/INBOX")

    created_events: list[VfsItemCreatedEvent] = []

    async def _on_created(ev: VfsItemCreatedEvent) -> None:
        created_events.append(ev)

    event_bus.subscribe(VfsItemCreatedEvent, _on_created)

    pdf_bytes = b"%PDF-1.7\n%mock research paper\n"
    expected_md5 = hashlib.md5(pdf_bytes).hexdigest()
    fetched = FetchedDocument(
        data=pdf_bytes,
        final_url="https://arxiv.org/pdf/2307.09288",
        content_type="application/pdf",
    )

    with patch.object(
        files_mcp, "fetch_public_url", new=AsyncMock(return_value=fetched)
    ):
        async with mcp_session(mcp_url, auth_headers) as session:
            res = await call_mcp_tool(
                session,
                "upload_from_url",
                {
                    "url": "https://arxiv.org/pdf/2307.09288",
                    "reason": "save paper to inbox",
                },
            )
            await asyncio.sleep(0)

    assert res["success"] is True
    assert res["source_url"] == "https://arxiv.org/pdf/2307.09288"
    assert res["content_type"] == "application/pdf"
    assert res["file"]["name"] == "2307.09288.pdf"
    assert res["file"]["path"] == "/INBOX/2307.09288.pdf"
    assert res["file"]["size"] == len(pdf_bytes)
    assert res["file"]["md5"] == expected_md5

    assert len(created_events) == 1
    assert created_events[0].user_id == test_user_id
    assert created_events[0].name == "2307.09288.pdf"


async def test_files_mcp_upload_from_url_respects_overwrite_flag(
    client: Any,
    mcp_url: str,
    auth_headers: dict[str, str],
    test_users: list[str],
) -> None:
    """`upload_from_url` rejects collisions by default and replaces when `overwrite=True`."""
    file_service = client.app[FILE_SERVICE_KEY]
    await file_service.create_directory(test_users[0], "/INBOX")

    v1 = FetchedDocument(
        data=b"%PDF-v1",
        final_url="https://arxiv.org/pdf/2307.09288",
        content_type="application/pdf",
    )
    v2 = FetchedDocument(
        data=b"%PDF-v2-updated",
        final_url="https://arxiv.org/pdf/2307.09288",
        content_type="application/pdf",
    )

    with patch.object(
        files_mcp,
        "fetch_public_url",
        new=AsyncMock(side_effect=[v1, v2, v2]),
    ):
        async with mcp_session(mcp_url, auth_headers) as session:
            first = await call_mcp_tool(
                session,
                "upload_from_url",
                {"url": "https://arxiv.org/pdf/2307.09288"},
            )
            assert first["success"] is True

            conflict = await call_mcp_tool(
                session,
                "upload_from_url",
                {"url": "https://arxiv.org/pdf/2307.09288"},
            )
            assert conflict["success"] is False
            assert conflict["errorCode"] == ErrorCode.CONFLICT

            replaced = await call_mcp_tool(
                session,
                "upload_from_url",
                {"url": "https://arxiv.org/pdf/2307.09288", "overwrite": True},
            )
            assert replaced["success"] is True
            assert replaced["file"]["size"] == len(v2.data)


async def test_files_mcp_upload_from_url_rejects_unsafe_url_without_fetching(
    client: Any,
    mcp_url: str,
    auth_headers: dict[str, str],
    test_users: list[str],
) -> None:
    """Non-HTTPS and private IP URLs fail fast with `BAD_REQUEST` before any fetch."""
    file_service = client.app[FILE_SERVICE_KEY]
    await file_service.create_directory(test_users[0], "/INBOX")

    fetch_mock = AsyncMock()
    with patch.object(files_mcp, "fetch_public_url", new=fetch_mock):
        async with mcp_session(mcp_url, auth_headers) as session:
            res = await call_mcp_tool(
                session,
                "upload_from_url",
                {"url": "https://169.254.169.254/latest/meta-data/"},
            )

    assert res["success"] is False
    assert res["errorCode"] == ErrorCode.BAD_REQUEST
    fetch_mock.assert_not_awaited()


async def test_files_mcp_upload_from_url_rejects_missing_directory_without_fetching(
    client: Any,
    mcp_url: str,
    auth_headers: dict[str, str],
) -> None:
    """Missing target directories fail with `NOT_FOUND` before fetching the remote URL."""
    fetch_mock = AsyncMock()
    with patch.object(files_mcp, "fetch_public_url", new=fetch_mock):
        async with mcp_session(mcp_url, auth_headers) as session:
            res = await call_mcp_tool(
                session,
                "upload_from_url",
                {
                    "url": "https://arxiv.org/pdf/2307.09288",
                    "directory_path": "/DOES_NOT_EXIST",
                },
            )

    assert res["success"] is False
    assert res["errorCode"] == ErrorCode.NOT_FOUND
    fetch_mock.assert_not_awaited()


async def test_files_mcp_upload_from_url_maps_oversized_and_remote_errors(
    client: Any,
    mcp_url: str,
    auth_headers: dict[str, str],
    test_users: list[str],
) -> None:
    """Oversized responses return `BAD_REQUEST` and upstream failures return `INTERNAL_ERROR`."""
    file_service = client.app[FILE_SERVICE_KEY]
    await file_service.create_directory(test_users[0], "/INBOX")

    with patch.object(
        files_mcp,
        "fetch_public_url",
        new=AsyncMock(side_effect=RemoteResourceTooLargeError("too large")),
    ):
        async with mcp_session(mcp_url, auth_headers) as session:
            too_large = await call_mcp_tool(
                session,
                "upload_from_url",
                {"url": "https://arxiv.org/pdf/2307.09288"},
            )
    assert too_large["success"] is False
    assert too_large["errorCode"] == ErrorCode.BAD_REQUEST

    with patch.object(
        files_mcp,
        "fetch_public_url",
        new=AsyncMock(side_effect=RemoteFetchError("Remote server returned HTTP 502.")),
    ):
        async with mcp_session(mcp_url, auth_headers) as session:
            upstream_err = await call_mcp_tool(
                session,
                "upload_from_url",
                {"url": "https://arxiv.org/pdf/2307.09288"},
            )
    assert upstream_err["success"] is False
    assert upstream_err["errorCode"] == ErrorCode.INTERNAL_ERROR


async def test_files_mcp_upload_document_rendered_epub_and_pdf(
    client: Any,
    mcp_url: str,
    auth_headers: dict[str, str],
    test_user_id: int,
) -> None:
    """`upload_document` renders Markdown to EPUB/PDF in `/INBOX` when `format` is `epub` or `pdf`."""
    event_bus = client.app[EVENT_BUS_KEY]
    created_events: list[VfsItemCreatedEvent] = []

    async def _on_created(ev: VfsItemCreatedEvent) -> None:
        created_events.append(ev)

    event_bus.subscribe(VfsItemCreatedEvent, _on_created)

    async with mcp_session(mcp_url, auth_headers) as session:
        epub_res = await call_mcp_tool(
            session,
            "upload_document",
            {
                "title": "LLM Survey",
                "content": "# LLM Survey\n\nKey findings.\n",
                "format": "epub",
                "reason": "deliver survey to inbox",
            },
        )
        pdf_res = await call_mcp_tool(
            session,
            "upload_document",
            {
                "title": "LLM Survey",
                "content": "# LLM Survey\n\nKey findings.\n",
                "format": "pdf",
            },
        )
        await asyncio.sleep(0)

    assert epub_res["success"] is True
    assert epub_res["format"] == "epub"
    assert epub_res["media_type"] == "application/epub+zip"
    assert epub_res["file"]["path"] == "/INBOX/LLM Survey.epub"

    assert pdf_res["success"] is True
    assert pdf_res["format"] == "pdf"
    assert pdf_res["media_type"] == "application/pdf"
    assert pdf_res["file"]["path"] == "/INBOX/LLM Survey.pdf"

    assert len(created_events) == 2
    assert all(ev.user_id == test_user_id for ev in created_events)


async def test_files_mcp_upload_document_rendered_handles_conflict_and_bad_format(
    mcp_url: str,
    auth_headers: dict[str, str],
) -> None:
    """`upload_document` returns `CONFLICT` on duplicate EPUB and `BAD_REQUEST` on unsupported format."""
    async with mcp_session(mcp_url, auth_headers) as session:
        first = await call_mcp_tool(
            session,
            "upload_document",
            {"title": "Duplicate", "content": "v1", "format": "epub"},
        )
        assert first["success"] is True

        conflict = await call_mcp_tool(
            session,
            "upload_document",
            {"title": "Duplicate", "content": "v2", "format": "epub"},
        )
        assert conflict["success"] is False
        assert conflict["errorCode"] == ErrorCode.CONFLICT

        bad_fmt = await call_mcp_tool(
            session,
            "upload_document",
            {"title": "Bad", "content": "hello", "format": "rtf"},
        )
        assert bad_fmt["success"] is False
        assert bad_fmt["errorCode"] == ErrorCode.BAD_REQUEST


async def test_files_mcp_upload_document_rendered_note(
    client: Any,
    mcp_url: str,
    auth_headers: dict[str, str],
    test_users: list[str],
) -> None:
    """`upload_document` with `format='note'` creates an editable `.note` notebook."""
    file_service = client.app[FILE_SERVICE_KEY]
    await file_service.create_directory(test_users[0], "/NOTE")

    async with mcp_session(mcp_url, auth_headers) as session:
        res = await call_mcp_tool(
            session,
            "upload_document",
            {
                "title": "Daily Focus",
                "content": "- [ ] Review architecture #roadmap\n- [ ] Test on Nomad\n",
                "directory_path": "/NOTE",
                "format": "note",
            },
        )

    assert res["success"] is True
    assert res["format"] == "note"
    assert res["media_type"] == "application/octet-stream"
    assert res["file"]["name"] == "Daily Focus.note"
    assert res["file"]["path"] == "/NOTE/Daily Focus.note"
    assert res["file"]["size"] > 0


async def test_files_mcp_append_notebook_pages_by_path(
    client: Any,
    mcp_url: str,
    auth_headers: dict[str, str],
    test_users: list[str],
    device_client: DeviceClient,
) -> None:
    """`append_notebook_pages` appends Markdown pages by VFS `path`."""
    file_service = client.app[FILE_SERVICE_KEY]
    await file_service.create_directory(test_users[0], "/NOTE")

    async with mcp_session(mcp_url, auth_headers) as session:
        created = await call_mcp_tool(
            session,
            "upload_document",
            {
                "title": "Journal",
                "content": "# Day 1\n\nFirst entry.\n",
                "directory_path": "/NOTE",
                "format": "note",
            },
        )
        assert created["success"] is True

        appended = await call_mcp_tool(
            session,
            "append_notebook_pages",
            {
                "path": "/NOTE/Journal.note",
                "content": "# Day 2\n\nSecond entry.\n\n<!-- pagebreak -->\n\n# Day 3\n\nThird entry.\n",
                "reason": "append daily journal",
                "background": "grid",
                "style": "architect",
            },
        )

    assert appended["success"] is True
    assert appended["pages_added"] == 2
    assert appended["total_pages"] == 3
    assert appended["file"]["file_id"] == created["file"]["file_id"]
    assert appended["file"]["md5"] != created["file"]["md5"]
    data = await device_client.download_content(path="/NOTE/Journal.note")
    notebook = load_notebook(io.BytesIO(data))
    assert [page.style for page in notebook.pages] == [
        "user_stylized",
        "style_5mm_grid",
        "style_5mm_grid",
    ]
    assert not notebook.page(1).layer(1).content


async def test_files_mcp_append_notebook_pages_by_file_id(
    client: Any,
    mcp_url: str,
    auth_headers: dict[str, str],
) -> None:
    """`append_notebook_pages` appends Markdown pages by `file_id`."""
    _ = client
    async with mcp_session(mcp_url, auth_headers) as session:
        created = await call_mcp_tool(
            session,
            "upload_document",
            {
                "title": "Scratchpad",
                "content": "# Page 1\n\nInitial.\n",
                "format": "note",
            },
        )
        assert created["success"] is True

        appended = await call_mcp_tool(
            session,
            "append_notebook_pages",
            {
                "file_id": created["file"]["file_id"],
                "content": "# Page 2\n\nAppended by ID.\n",
            },
        )

    assert appended["success"] is True
    assert appended["pages_added"] == 1
    assert appended["total_pages"] == 2
    assert appended["file"]["file_id"] == created["file"]["file_id"]


async def test_files_mcp_append_notebook_pages_missing_returns_not_found(
    client: Any,
    mcp_url: str,
    auth_headers: dict[str, str],
) -> None:
    """Missing target path returns `ErrorCode.NOT_FOUND`."""
    _ = client
    async with mcp_session(mcp_url, auth_headers) as session:
        res = await call_mcp_tool(
            session,
            "append_notebook_pages",
            {"path": "/NOTE/Missing.note", "content": "# Hi\n"},
        )

    assert res["success"] is False
    assert res["errorCode"] == ErrorCode.NOT_FOUND


async def test_files_mcp_append_notebook_pages_rejects_invalid_file_id(
    client: Any,
    mcp_url: str,
    auth_headers: dict[str, str],
) -> None:
    """Non-numeric or non-positive `file_id` returns `ErrorCode.BAD_REQUEST`."""
    _ = client
    async with mcp_session(mcp_url, auth_headers) as session:
        for bad_id in ("abc", "0", "-1"):
            res = await call_mcp_tool(
                session,
                "append_notebook_pages",
                {"file_id": bad_id, "content": "# Hi\n"},
            )
            assert res["success"] is False, f"expected failure for {bad_id!r}"
            assert res["errorCode"] == ErrorCode.BAD_REQUEST


async def test_files_mcp_append_notebook_pages_rejects_non_note_file(
    client: Any,
    mcp_url: str,
    auth_headers: dict[str, str],
    test_users: list[str],
) -> None:
    """Appending to a non-`.note` file returns `ErrorCode.BAD_REQUEST`."""
    file_service = client.app[FILE_SERVICE_KEY]
    await file_service.create_directory(test_users[0], "/INBOX")

    async with mcp_session(mcp_url, auth_headers) as session:
        created = await call_mcp_tool(
            session,
            "upload_document",
            {"file_name": "notes.txt", "content": "plain text"},
        )
        assert created["success"] is True

        res = await call_mcp_tool(
            session,
            "append_notebook_pages",
            {"file_id": created["file"]["file_id"], "content": "# Nope\n"},
        )

    assert res["success"] is False
    assert res["errorCode"] == ErrorCode.BAD_REQUEST

"""Integration tests for presigned binary uploads (`create_upload_url` -> `PUT /api/extended/uploads/{upload_id}`)."""

from __future__ import annotations

import asyncio
import hashlib
import urllib.parse
from typing import Any
from unittest.mock import patch

import pytest
from sqlalchemy import update

from supernote.models.base import ErrorCode
from supernote.server.components.files import http as files_http
from supernote.server.components.files import mcp as files_mcp
from supernote.server.components.files import upload as files_upload
from supernote.server.db.models.user import UserDO
from supernote.server.db.session import DatabaseSessionManager
from supernote.server.events import VfsItemCreatedEvent
from supernote.server.keys import CONFIG_KEY, EVENT_BUS_KEY, FILE_SERVICE_KEY
from tests.server.components.conftest import call_mcp_tool, mcp_session


@pytest.fixture
def mcp_enabled() -> bool:
    """Enable the embedded MCP Streamable HTTP server for protocol tests."""
    return True


def _relative_path(upload_url: str) -> str:
    parsed = urllib.parse.urlsplit(upload_url)
    return f"{parsed.path}?{parsed.query}" if parsed.query else parsed.path


async def test_presigned_upload_happy_path_and_single_use_replay(
    client: Any,
    mcp_url: str,
    auth_headers: dict[str, str],
    test_user_id: int,
    test_users: list[str],
) -> None:
    """`create_upload_url` -> `PUT` raw binary PDF commits to VFS, emits event, and rejects replay."""
    file_service = client.app[FILE_SERVICE_KEY]
    event_bus = client.app[EVENT_BUS_KEY]
    await file_service.create_directory(test_users[0], "/INBOX")

    created_events: list[VfsItemCreatedEvent] = []

    async def _on_created(ev: VfsItemCreatedEvent) -> None:
        created_events.append(ev)

    event_bus.subscribe(VfsItemCreatedEvent, _on_created)

    pdf_bytes = b"%PDF-1.4\n" + bytes(range(256)) * 120  # ~30 KB binary PDF
    expected_md5 = hashlib.md5(pdf_bytes).hexdigest()

    async with mcp_session(mcp_url, auth_headers) as session:
        minted = await call_mcp_tool(
            session,
            "create_upload_url",
            {
                "directory_path": "/INBOX",
                "file_name": "paper.pdf",
                "expected_md5": expected_md5,
                "expected_size": len(pdf_bytes),
                "reason": "deliver binary pdf to inbox",
            },
        )
        assert minted["success"] is True
        assert minted["method"] == "PUT"
        assert minted["max_bytes"] == files_upload.MAX_UPLOAD_BYTES
        assert minted["expires_at"].endswith("Z")
        assert "signature=" in minted["upload_url"]

        target = _relative_path(minted["upload_url"])
        # No Authorization header needed — UrlSigner signature is the single-use capability
        resp = await client.put(target, data=pdf_bytes)
        assert resp.status == 200, await resp.text()
        body = await resp.json()
        await asyncio.sleep(0)

        assert body["success"] is True
        assert body["file"]["name"] == "paper.pdf"
        assert body["file"]["path"] == "/INBOX/paper.pdf"
        assert body["file"]["size"] == len(pdf_bytes)
        assert body["file"]["md5"] == expected_md5

        assert len(created_events) == 1
        assert created_events[0].user_id == test_user_id
        assert created_events[0].name == "paper.pdf"

        # Single-use replay is rejected by UrlSigner (403)
        replay = await client.put(target, data=pdf_bytes)
        assert replay.status == 403


async def test_presigned_upload_rejects_unsigned_and_tampered_urls(
    client: Any,
    mcp_url: str,
    auth_headers: dict[str, str],
    test_users: list[str],
) -> None:
    """Unsigned and tampered URLs are rejected by `UrlSigner` with 403."""
    file_service = client.app[FILE_SERVICE_KEY]
    await file_service.create_directory(test_users[0], "/INBOX")

    unsigned = await client.put("/api/extended/uploads/unsigned-id", data=b"hi")
    assert unsigned.status == 403

    async with mcp_session(mcp_url, auth_headers) as session:
        minted = await call_mcp_tool(
            session,
            "create_upload_url",
            {"directory_path": "/INBOX", "file_name": "tamper.pdf"},
        )
        assert minted["success"] is True

    tampered = _relative_path(minted["upload_url"]) + "x"
    resp = await client.put(tampered, data=b"hi")
    assert resp.status == 403


async def test_presigned_upload_rejects_md5_and_size_mismatch_without_writing(
    client: Any,
    mcp_url: str,
    auth_headers: dict[str, str],
    test_users: list[str],
) -> None:
    """MD5 or size mismatch returns 400 and does not write any file to VFS."""
    file_service = client.app[FILE_SERVICE_KEY]
    await file_service.create_directory(test_users[0], "/INBOX")

    payload = b"%PDF-1.4 actual bytes"

    async with mcp_session(mcp_url, auth_headers) as session:
        minted_md5 = await call_mcp_tool(
            session,
            "create_upload_url",
            {
                "directory_path": "/INBOX",
                "file_name": "bad_md5.pdf",
                "expected_md5": "a" * 32,
            },
        )
        resp_md5 = await client.put(
            _relative_path(minted_md5["upload_url"]), data=payload
        )
        assert resp_md5.status == 400
        md5_body = await resp_md5.json()
        assert md5_body["success"] is False
        assert "MD5 mismatch" in md5_body["errorMsg"]

        minted_size = await call_mcp_tool(
            session,
            "create_upload_url",
            {
                "directory_path": "/INBOX",
                "file_name": "bad_size.pdf",
                "expected_size": len(payload) + 5,
            },
        )
        resp_size = await client.put(
            _relative_path(minted_size["upload_url"]), data=payload
        )
        assert resp_size.status == 400
        size_body = await resp_size.json()
        assert size_body["success"] is False
        assert "size mismatch" in size_body["errorMsg"]

    assert await file_service.list_folder(test_users[0], "/INBOX") == []


async def test_presigned_upload_rejects_oversized_body(
    client: Any,
    mcp_url: str,
    auth_headers: dict[str, str],
    test_users: list[str],
) -> None:
    """Payloads exceeding max_bytes return 413."""
    file_service = client.app[FILE_SERVICE_KEY]
    await file_service.create_directory(test_users[0], "/INBOX")

    with (
        patch.object(files_mcp, "MAX_UPLOAD_BYTES", 8),
        patch.object(files_http, "MAX_UPLOAD_BYTES", 8),
    ):
        async with mcp_session(mcp_url, auth_headers) as session:
            too_big_arg = await call_mcp_tool(
                session,
                "create_upload_url",
                {
                    "directory_path": "/INBOX",
                    "file_name": "big.pdf",
                    "expected_size": 100,
                },
            )
            assert too_big_arg["success"] is False
            assert too_big_arg["errorCode"] == ErrorCode.BAD_REQUEST

            minted = await call_mcp_tool(
                session,
                "create_upload_url",
                {"directory_path": "/INBOX", "file_name": "big.pdf"},
            )
            assert minted["success"] is True

        resp = await client.put(
            _relative_path(minted["upload_url"]), data=b"0123456789"
        )
        assert resp.status == 413


async def test_presigned_upload_overwrite_conflict(
    client: Any,
    mcp_url: str,
    auth_headers: dict[str, str],
    test_users: list[str],
) -> None:
    """`overwrite=False` rejects existing files both at mint time and at PUT commit time."""
    file_service = client.app[FILE_SERVICE_KEY]
    await file_service.create_directory(test_users[0], "/INBOX")

    async with mcp_session(mcp_url, auth_headers) as session:
        first = await call_mcp_tool(
            session,
            "create_upload_url",
            {"directory_path": "/INBOX", "file_name": "dup.pdf", "overwrite": False},
        )
        second = await call_mcp_tool(
            session,
            "create_upload_url",
            {"directory_path": "/INBOX", "file_name": "dup.pdf", "overwrite": False},
        )
        assert first["success"] is True
        assert second["success"] is True

        resp1 = await client.put(_relative_path(first["upload_url"]), data=b"v1")
        assert resp1.status == 200

        resp2 = await client.put(_relative_path(second["upload_url"]), data=b"v2")
        assert resp2.status == 409

        third = await call_mcp_tool(
            session,
            "create_upload_url",
            {"directory_path": "/INBOX", "file_name": "dup.pdf", "overwrite": False},
        )
        assert third["success"] is False
        assert third["errorCode"] == ErrorCode.CONFLICT


async def test_presigned_upload_toctou_deleted_folder_and_inactive_user(
    client: Any,
    mcp_url: str,
    auth_headers: dict[str, str],
    session_manager: DatabaseSessionManager,
    test_user_id: int,
    test_users: list[str],
) -> None:
    """Rejects PUT if the target folder was deleted or the user was deactivated after minting."""
    file_service = client.app[FILE_SERVICE_KEY]
    sub = await file_service.create_directory(test_users[0], "/TempFolder")

    async with mcp_session(mcp_url, auth_headers) as session:
        minted_deleted_dir = await call_mcp_tool(
            session,
            "create_upload_url",
            {"directory_path": "/TempFolder", "file_name": "orphan.pdf"},
        )
        minted_inactive_user = await call_mcp_tool(
            session,
            "create_upload_url",
            {"directory_path": "/", "file_name": "disabled.pdf"},
        )

    await file_service.delete_item(test_users[0], sub.id)
    resp_deleted_dir = await client.put(
        _relative_path(minted_deleted_dir["upload_url"]), data=b"pdf"
    )
    assert resp_deleted_dir.status == 404

    async with session_manager.session() as db_session:
        await db_session.execute(
            update(UserDO).where(UserDO.id == test_user_id).values(is_active=False)
        )
        await db_session.commit()

    resp_inactive = await client.put(
        _relative_path(minted_inactive_user["upload_url"]), data=b"pdf"
    )
    assert resp_inactive.status == 403


async def test_presigned_upload_uses_configured_base_url(
    client: Any,
    mcp_url: str,
    auth_headers: dict[str, str],
    test_users: list[str],
) -> None:
    """`create_upload_url` uses `core.config.base_url` for externally reachable upload URLs."""
    file_service = client.app[FILE_SERVICE_KEY]
    config = client.app[CONFIG_KEY]
    await file_service.create_directory(test_users[0], "/INBOX")

    orig_base = config._base_url
    config._base_url = "https://notes.example.com/"
    try:
        async with mcp_session(mcp_url, auth_headers) as session:
            minted = await call_mcp_tool(
                session,
                "create_upload_url",
                {"directory_path": "/INBOX", "file_name": "proxy.pdf"},
            )
            assert minted["success"] is True
            assert minted["upload_url"].startswith(
                "https://notes.example.com/api/extended/uploads/"
            )
    finally:
        config._base_url = orig_base


async def test_http_upload_document_epub_and_emits_sync_event(
    client: Any,
    auth_headers: dict[str, str],
    test_user_id: int,
) -> None:
    """`POST /api/extended/files/upload` builds an EPUB in `/INBOX` and emits `VfsItemCreatedEvent`."""
    event_bus = client.app[EVENT_BUS_KEY]
    created_events: list[VfsItemCreatedEvent] = []

    async def _on_created(ev: VfsItemCreatedEvent) -> None:
        created_events.append(ev)

    event_bus.subscribe(VfsItemCreatedEvent, _on_created)

    resp = await client.post(
        "/api/extended/files/upload",
        headers=auth_headers,
        json={
            "title": "Morning Digest",
            "content": "# Morning Digest\n\nKey updates for today.\n",
            "format": "epub",
            "author": "Assistant",
        },
    )
    await asyncio.sleep(0)

    assert resp.status == 200
    payload = await resp.json()
    assert payload["success"] is True
    assert payload["format"] == "epub"
    assert payload["media_type"] == "application/epub+zip"
    assert payload["file"]["name"] == "Morning Digest.epub"
    assert payload["file"]["path"] == "/INBOX/Morning Digest.epub"
    assert payload["file"]["size"] > 0

    assert len(created_events) == 1
    assert created_events[0].user_id == test_user_id
    assert created_events[0].name == "Morning Digest.epub"


async def test_http_upload_document_raw_and_pdf_with_conflict(
    client: Any,
    auth_headers: dict[str, str],
    test_users: list[str],
) -> None:
    """`POST /api/extended/files/upload` supports `raw` and `pdf`, returning 409 on collision."""
    file_service = client.app[FILE_SERVICE_KEY]
    await file_service.create_directory(test_users[0], "/INBOX")

    raw_resp = await client.post(
        "/api/extended/files/upload",
        headers=auth_headers,
        json={"file_name": "notes.txt", "content": "plain text"},
    )
    assert raw_resp.status == 200
    raw_json = await raw_resp.json()
    assert raw_json["format"] == "raw"
    assert raw_json["file"]["path"] == "/INBOX/notes.txt"

    body = {
        "title": "Research Summary",
        "content": "## Abstract\n\nA concise summary.\n",
        "format": "pdf",
    }
    first = await client.post(
        "/api/extended/files/upload",
        headers=auth_headers,
        json=body,
    )
    assert first.status == 200
    first_json = await first.json()
    assert first_json["format"] == "pdf"
    assert first_json["media_type"] == "application/pdf"
    assert first_json["file"]["name"] == "Research Summary.pdf"

    conflict = await client.post(
        "/api/extended/files/upload",
        headers=auth_headers,
        json=body,
    )
    assert conflict.status == 409
    conflict_json = await conflict.json()
    assert conflict_json["success"] is False
    assert conflict_json["errorCode"] == ErrorCode.CONFLICT


async def test_http_upload_document_rejects_bad_format_and_unauthenticated(
    client: Any,
    auth_headers: dict[str, str],
) -> None:
    """Unauthenticated requests get 401; unsupported formats get 400."""
    unauth = await client.post(
        "/api/extended/files/upload",
        json={"title": "Test", "content": "Hello", "format": "epub"},
    )
    assert unauth.status == 401

    bad_fmt = await client.post(
        "/api/extended/files/upload",
        headers=auth_headers,
        json={"title": "Test", "content": "Hello", "format": "docx"},
    )
    assert bad_fmt.status == 400
    bad_json = await bad_fmt.json()
    assert bad_json["errorCode"] == ErrorCode.BAD_REQUEST


async def test_http_upload_document_note_format(
    client: Any,
    auth_headers: dict[str, str],
) -> None:
    """`POST /api/extended/files/upload` with `format='note'` commits a `.note` file."""
    resp = await client.post(
        "/api/extended/files/upload",
        headers=auth_headers,
        json={
            "title": "Field Notes",
            "content": "# Field Notes\n\n- Observation one\n",
            "format": "note",
        },
    )

    assert resp.status == 200
    payload = await resp.json()
    assert payload["success"] is True
    assert payload["format"] == "note"
    assert payload["media_type"] == "application/octet-stream"
    assert payload["file"]["name"] == "Field Notes.note"
    assert payload["file"]["path"] == "/INBOX/Field Notes.note"
    assert payload["file"]["size"] > 0


async def test_http_append_note_pages_success_and_error_cases(
    client: Any,
    auth_headers: dict[str, str],
) -> None:
    """`POST /api/extended/files/{file_id}/pages` appends pages and enforces validation/409/404."""
    create_resp = await client.post(
        "/api/extended/files/upload",
        headers=auth_headers,
        json={
            "title": "Running Log",
            "content": "# Entry 1\n\nFirst entry.\n",
            "format": "note",
        },
    )
    assert create_resp.status == 200
    created = await create_resp.json()
    file_id = created["file"]["file_id"]
    initial_md5 = created["file"]["md5"]

    append_resp = await client.post(
        f"/api/extended/files/{file_id}/pages",
        headers=auth_headers,
        json={
            "content": "# Entry 2\n\nSecond entry.\n\n<!-- pagebreak -->\n\n# Entry 3\n\nThird entry.\n"
        },
    )
    assert append_resp.status == 200
    appended = await append_resp.json()
    assert appended["success"] is True
    assert appended["pages_added"] == 2
    assert appended["total_pages"] == 3
    assert appended["file"]["file_id"] == file_id
    assert appended["file"]["md5"] != initial_md5

    # Stale expected_md5 -> 409 Conflict
    conflict_resp = await client.post(
        f"/api/extended/files/{file_id}/pages",
        headers=auth_headers,
        json={"content": "# Entry 4\n", "expected_md5": initial_md5},
    )
    assert conflict_resp.status == 409
    assert (await conflict_resp.json())["errorCode"] == ErrorCode.CONFLICT

    # Non-.note file -> 400 Bad Request
    txt_resp = await client.post(
        "/api/extended/files/upload",
        headers=auth_headers,
        json={"file_name": "readme.txt", "content": "plain text"},
    )
    assert txt_resp.status == 200
    txt_id = (await txt_resp.json())["file"]["file_id"]
    non_note = await client.post(
        f"/api/extended/files/{txt_id}/pages",
        headers=auth_headers,
        json={"content": "# Nope\n"},
    )
    assert non_note.status == 400

    # Invalid file_id -> 400, missing file_id -> 404, unauthenticated -> 401
    bad_id = await client.post(
        "/api/extended/files/not-an-int/pages",
        headers=auth_headers,
        json={"content": "# Hi\n"},
    )
    assert bad_id.status == 400

    missing = await client.post(
        "/api/extended/files/999999999/pages",
        headers=auth_headers,
        json={"content": "# Hi\n"},
    )
    assert missing.status == 404

    unauth = await client.post(
        f"/api/extended/files/{file_id}/pages",
        json={"content": "# Hi\n"},
    )
    assert unauth.status == 401

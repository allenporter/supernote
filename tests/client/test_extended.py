"""Tests for ExtendedClient."""

from typing import Any

from aiohttp import web
from pytest_aiohttp import AiohttpClient

from supernote.client.auth import ConstantAuth
from supernote.client.client import Client
from supernote.client.extended import ExtendedClient
from supernote.models.base import ProcessingStatus


async def test_extended_client_methods(aiohttp_client: AiohttpClient) -> None:
    """Verify all ExtendedClient methods send expected payloads and parse typed VOs."""
    recorded: list[tuple[str, str, dict[str, Any] | None]] = []

    async def handle_csrf(_request: web.Request) -> web.Response:
        return web.Response(text="ok", headers={"X-XSRF-TOKEN": "csrf-token"})

    async def handle_summaries(request: web.Request) -> web.Response:
        recorded.append((request.method, request.path, await request.json()))
        return web.json_response(
            {"success": True, "summaryDOList": [], "totalRecords": 0}
        )

    async def handle_search(request: web.Request) -> web.Response:
        recorded.append((request.method, request.path, await request.json()))
        return web.json_response(
            {
                "success": True,
                "results": [
                    {
                        "fileId": 10,
                        "fileName": "Notes.note",
                        "pageIndex": 1,
                        "pageId": "P1",
                        "score": 0.9,
                        "textPreview": "match",
                        "date": "2026-11-01",
                    }
                ],
            }
        )

    async def handle_transcript(request: web.Request) -> web.Response:
        recorded.append((request.method, request.path, await request.json()))
        return web.json_response(
            {
                "success": True,
                "pages": [
                    {
                        "pageIndex": 0,
                        "pageId": "P0",
                        "text": "Hello",
                        "date": None,
                    }
                ],
            }
        )

    async def handle_processing_status(request: web.Request) -> web.Response:
        recorded.append((request.method, request.path, await request.json()))
        return web.json_response({"success": True, "statusMap": {"10": "COMPLETED"}})

    async def handle_system_tasks(request: web.Request) -> web.Response:
        recorded.append((request.method, request.path, None))
        return web.json_response(
            {
                "success": True,
                "tasks": [
                    {
                        "id": 1,
                        "fileId": 10,
                        "taskType": "OCR",
                        "key": "P0",
                        "status": "COMPLETED",
                        "retryCount": 0,
                        "updateTime": 1000,
                        "lastError": None,
                    }
                ],
            }
        )

    async def handle_ai_status(request: web.Request) -> web.Response:
        recorded.append((request.method, request.path, None))
        return web.json_response(
            {
                "success": True,
                "hasApiKey": True,
                "ocrEnabled": True,
                "ocrModel": "apple-vision",
                "summaryEnabled": True,
                "summaryModel": "ollama/qwen2.5",
                "vectorSearchEnabled": False,
                "embeddingModel": None,
                "model": "apple-vision",
            }
        )

    async def handle_note_cover(request: web.Request) -> web.Response:
        recorded.append((request.method, request.path, await request.json()))
        return web.json_response(
            {
                "success": True,
                "url": "http://127.0.0.1/api/oss/png/10/0?sig=abc",
            }
        )

    async def handle_epub_metadata(request: web.Request) -> web.Response:
        recorded.append((request.method, request.path, await request.json()))
        return web.json_response(
            {
                "success": True,
                "fileId": "10",
                "title": "Book",
                "spine": [
                    {"spineIndex": 0, "href": "a.html", "title": "One", "textLength": 3}
                ],
            }
        )

    async def handle_note_metadata(request: web.Request) -> web.Response:
        recorded.append((request.method, request.path, await request.json()))
        return web.json_response(
            {
                "success": True,
                "fileId": "10",
                "equipment": "N5",
                "totalPages": 1,
                "keywords": {},
                "titles": [],
                "links": [],
                "pages": [
                    {
                        "pageIndex": 0,
                        "pageId": "P20261101120000abc",
                        "date": "2026-11-01",
                        "style": "5mm_dots",
                        "isBlank": False,
                        "hasFiveStar": False,
                        "keywords": [],
                    }
                ],
            }
        )

    app = web.Application()
    app.router.add_get("/api/csrf", handle_csrf)
    app.router.add_post("/api/extended/file/summary/list", handle_summaries)
    app.router.add_post("/api/extended/search", handle_search)
    app.router.add_post("/api/extended/transcript", handle_transcript)
    app.router.add_post(
        "/api/extended/file/processing/status", handle_processing_status
    )
    app.router.add_get("/api/extended/system/tasks", handle_system_tasks)
    app.router.add_get("/api/extended/ai/status", handle_ai_status)
    app.router.add_post("/api/extended/file/note/cover", handle_note_cover)
    app.router.add_post("/api/extended/file/note/metadata", handle_note_metadata)
    app.router.add_post("/api/extended/file/epub/metadata", handle_epub_metadata)

    test_client = await aiohttp_client(app)
    base_client = Client(
        test_client.session,
        host=str(test_client.make_url("")),
        auth=ConstantAuth("token-123"),
    )
    ext = ExtendedClient(base_client)

    summaries = await ext.list_summaries(file_id=10)
    assert summaries.total_records == 0

    search_vo = await ext.search(query="match", top_n=2, name_filter="Notes")
    assert len(search_vo.results) == 1
    assert search_vo.results[0].file_id == 10

    transcript_vo = await ext.get_transcript(file_id=10, start_index=0, end_index=1)
    assert len(transcript_vo.pages) == 1
    assert transcript_vo.pages[0].text == "Hello"

    status_vo = await ext.get_processing_status(file_ids=[10])
    assert status_vo.status_map == {"10": ProcessingStatus.COMPLETED}

    tasks_vo = await ext.list_system_tasks()
    assert len(tasks_vo.tasks) == 1
    assert tasks_vo.tasks[0].status == ProcessingStatus.COMPLETED

    ai_vo = await ext.get_ai_status()
    assert ai_vo.has_api_key is True
    assert ai_vo.ocr_enabled is True
    assert ai_vo.ocr_model == "apple-vision"
    assert ai_vo.summary_enabled is True
    assert ai_vo.summary_model == "ollama/qwen2.5"
    assert ai_vo.vector_search_enabled is False
    assert ai_vo.embedding_model is None
    assert ai_vo.model == "apple-vision"

    cover_vo = await ext.get_note_cover(file_id=10)
    assert cover_vo.url == "http://127.0.0.1/api/oss/png/10/0?sig=abc"

    meta_vo = await ext.get_note_metadata(file_id=10)
    assert meta_vo.file_id == 10
    assert meta_vo.equipment == "N5"
    assert meta_vo.total_pages == 1
    assert len(meta_vo.pages) == 1
    assert meta_vo.pages[0].is_blank is False

    epub_vo = await ext.get_epub_metadata(file_id=10)
    assert epub_vo.title == "Book"
    assert epub_vo.spine[0].title == "One"

    assert recorded == [
        ("POST", "/api/extended/file/summary/list", {"fileId": "10"}),
        (
            "POST",
            "/api/extended/search",
            {
                "query": "match",
                "topN": 2,
                "nameFilter": "Notes",
                "dateAfter": None,
                "dateBefore": None,
            },
        ),
        (
            "POST",
            "/api/extended/transcript",
            {"fileId": "10", "startIndex": 0, "endIndex": 1},
        ),
        ("POST", "/api/extended/file/processing/status", {"fileIds": ["10"]}),
        ("GET", "/api/extended/system/tasks", None),
        ("GET", "/api/extended/ai/status", None),
        ("POST", "/api/extended/file/note/cover", {"fileId": "10"}),
        ("POST", "/api/extended/file/note/metadata", {"fileId": "10"}),
        ("POST", "/api/extended/file/epub/metadata", {"fileId": "10"}),
    ]


async def test_extended_client_api_key_methods(aiohttp_client: AiohttpClient) -> None:
    """Verify ExtendedClient static Bearer API key management methods."""
    recorded: list[tuple[str, str, dict[str, Any] | None]] = []

    async def handle_csrf(_request: web.Request) -> web.Response:
        return web.Response(text="ok", headers={"X-XSRF-TOKEN": "csrf-token"})

    async def handle_list_keys(request: web.Request) -> web.Response:
        recorded.append((request.method, request.path, None))
        return web.json_response(
            {
                "success": True,
                "keys": [
                    {
                        "id": "k1",
                        "name": "Claude Code",
                        "keyPrefix": "sn_abcdef01...",
                        "createdAt": 1700000000,
                        "lastUsedAt": None,
                    }
                ],
            }
        )

    async def handle_create_key(request: web.Request) -> web.Response:
        recorded.append((request.method, request.path, await request.json()))
        return web.json_response(
            {
                "success": True,
                "id": "k1",
                "name": "Claude Code",
                "key": "sn_abcdef0123456789abcdef0123456789",
                "createdAt": 1700000000,
            }
        )

    async def handle_delete_key(request: web.Request) -> web.Response:
        recorded.append((request.method, request.path, None))
        return web.json_response({"success": True})

    app = web.Application()
    app.router.add_get("/api/csrf", handle_csrf)
    app.router.add_get("/api/extended/keys", handle_list_keys)
    app.router.add_post("/api/extended/keys", handle_create_key)
    app.router.add_delete("/api/extended/keys/{key_id}", handle_delete_key)

    test_client = await aiohttp_client(app)
    base_client = Client(
        test_client.session,
        host=str(test_client.make_url("")),
        auth=ConstantAuth("token-123"),
    )
    ext = ExtendedClient(base_client)

    created = await ext.create_api_key("Claude Code", expires_in_days=30)
    assert created.id == "k1"
    assert created.key == "sn_abcdef0123456789abcdef0123456789"

    listed = await ext.list_api_keys()
    assert len(listed.keys) == 1
    assert listed.keys[0].key_prefix == "sn_abcdef01..."

    deleted = await ext.delete_api_key("k1")
    assert deleted.success is True

    assert recorded == [
        ("POST", "/api/extended/keys", {"name": "Claude Code", "expiresInDays": 30}),
        ("GET", "/api/extended/keys", None),
        ("DELETE", "/api/extended/keys/k1", None),
    ]


async def test_extended_client_oauth_grant_methods(
    aiohttp_client: AiohttpClient,
) -> None:
    """Verify ExtendedClient OAuth grant list and revoke methods."""
    recorded: list[tuple[str, str]] = []

    async def handle_csrf(_request: web.Request) -> web.Response:
        return web.Response(text="ok", headers={"X-XSRF-TOKEN": "csrf-token"})

    async def handle_list_grants(request: web.Request) -> web.Response:
        recorded.append((request.method, request.path))
        return web.json_response(
            {
                "success": True,
                "grants": [
                    {
                        "id": "g1",
                        "clientId": "https://client.example.com/",
                        "scopes": ["supernote:all"],
                        "createdAt": 1700000000,
                        "expiresAt": 1702592000,
                        "lastUsedAt": None,
                    }
                ],
            }
        )

    async def handle_revoke_grant(request: web.Request) -> web.Response:
        recorded.append((request.method, request.path))
        return web.json_response({"success": True})

    app = web.Application()
    app.router.add_get("/api/csrf", handle_csrf)
    app.router.add_get("/api/extended/oauth/grants", handle_list_grants)
    app.router.add_delete("/api/extended/oauth/grants/{grant_id}", handle_revoke_grant)

    test_client = await aiohttp_client(app)
    base_client = Client(
        test_client.session,
        host=str(test_client.make_url("")),
        auth=ConstantAuth("token-123"),
    )
    ext = ExtendedClient(base_client)

    listed = await ext.list_oauth_grants()
    assert [g.client_id for g in listed.grants] == ["https://client.example.com/"]
    revoked = await ext.revoke_oauth_grant("g1")
    assert revoked.success is True

    assert recorded == [
        ("GET", "/api/extended/oauth/grants"),
        ("DELETE", "/api/extended/oauth/grants/g1"),
    ]


async def test_upload_document(aiohttp_client: Any) -> None:
    """`ExtendedClient.upload_document` posts `UploadDocumentRequestDTO` and parses `UploadDocumentResponseVO`."""
    received: dict[str, Any] = {}

    async def handle_csrf(_request: web.Request) -> web.Response:
        return web.Response(headers={"X-XSRF-TOKEN": "csrf-tok"})

    async def handle_upload(request: web.Request) -> web.Response:
        received.update(await request.json())
        return web.json_response(
            {
                "success": True,
                "format": "epub",
                "media_type": "application/epub+zip",
                "file": {
                    "file_id": "42",
                    "parent_id": "10",
                    "name": "Weekly Brief.epub",
                    "path": "/INBOX/Weekly Brief.epub",
                    "is_folder": False,
                    "size": 2048,
                    "md5": "d41d8cd98f00b204e9800998ecf8427e",
                    "create_time": 1000,
                    "update_time": 1000,
                },
            }
        )

    app = web.Application()
    app.router.add_get("/api/csrf", handle_csrf)
    app.router.add_post("/api/extended/files/upload", handle_upload)
    test_client = await aiohttp_client(app)

    base_client = Client(
        test_client.session,
        host=str(test_client.make_url("")),
        auth=ConstantAuth("token-123"),
    )
    ext = ExtendedClient(base_client)

    res = await ext.upload_document(
        "# Highlights\n\nShipped CLI.",
        directory_path="/INBOX",
        format="epub",
        title="Weekly Brief",
        author="Ada",
        overwrite=True,
    )

    assert received["content"] == "# Highlights\n\nShipped CLI."
    assert received["directory_path"] == "/INBOX"
    assert received["format"] == "epub"
    assert received["title"] == "Weekly Brief"
    assert received["author"] == "Ada"
    assert received["overwrite"] is True
    assert res.success is True
    assert res.format == "epub"
    assert res.media_type == "application/epub+zip"
    assert res.file is not None
    assert res.file.path == "/INBOX/Weekly Brief.epub"
    assert res.file.size == 2048


async def test_append_notebook_pages(aiohttp_client: Any) -> None:
    """`ExtendedClient.append_notebook_pages` posts to `/api/extended/files/{file_id}/pages`."""
    received: dict[str, Any] = {}

    async def handle_csrf(_request: web.Request) -> web.Response:
        return web.Response(headers={"X-XSRF-TOKEN": "csrf-tok"})

    async def handle_append(request: web.Request) -> web.Response:
        received["file_id"] = request.match_info["file_id"]
        received["body"] = await request.json()
        return web.json_response(
            {
                "success": True,
                "pages_added": 2,
                "total_pages": 5,
                "file": {
                    "file_id": "42",
                    "parent_id": "10",
                    "name": "Daily.note",
                    "path": "/NOTE/Daily.note",
                    "is_folder": False,
                    "size": 8192,
                    "md5": "a" * 32,
                    "create_time": 1000,
                    "update_time": 2000,
                },
            }
        )

    app = web.Application()
    app.router.add_get("/api/csrf", handle_csrf)
    app.router.add_post("/api/extended/files/{file_id}/pages", handle_append)
    test_client = await aiohttp_client(app)

    base_client = Client(
        test_client.session,
        host=str(test_client.make_url("")),
        auth=ConstantAuth("token-123"),
    )
    ext = ExtendedClient(base_client)

    res = await ext.append_notebook_pages(42, "## 2026-11-29\n\nAppended.")

    assert received["file_id"] == "42"
    assert received["body"]["content"] == "## 2026-11-29\n\nAppended."
    assert res.success is True
    assert res.pages_added == 2
    assert res.total_pages == 5
    assert res.file is not None
    assert res.file.path == "/NOTE/Daily.note"

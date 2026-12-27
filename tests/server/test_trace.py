"""Unit tests for HTTP trace redaction helpers, rotation, and SanitizedAccessLogger."""

import asyncio
import json
import logging
import stat
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import StreamReader, web
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request

from supernote.server.config import ServerConfig
from supernote.server.keys import CONFIG_KEY
from supernote.server.trace import (
    ACCESS_LOG_FORMAT,
    TRUNCATE_BODY_LOG,
    SanitizedAccessLogger,
    _capture_request_body,
    is_binary_content_type,
    redact_url,
    sanitize_body,
    sanitize_headers,
    trace_middleware,
    try_parse_json,
)


def test_sanitize_headers_redacts_channel_and_jwt_values() -> None:
    """Verify sanitize_headers redacts channel, auth, cookies, URLs, and embedded JWTs."""
    sample_jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1c2VyQGV4YW1wbGUuY29tIn0.sig_bytes"
    headers = {
        "X-Access-Token": "secret_jwt",
        "Authorization": "Bearer secret",
        "Cookie": "sid=123",
        "Set-Cookie": "sid=456; HttpOnly",
        "channel": f"{sample_jwt}_SN12345_1700000000",
        "X-Custom-Trace": f"prefix {sample_jwt} suffix",
        "Location": "https://client.example.com/cb?code=oauth_secret&state=123",
        "Referer": "https://app.example.com/?Token=ref_tok",
        "Content-Type": "application/json",
    }
    assert sanitize_headers(headers) == {
        "X-Access-Token": "***",
        "Authorization": "***",
        "Cookie": "***",
        "Set-Cookie": "***",
        "channel": "***",
        "X-Custom-Trace": "prefix *** suffix",
        "Location": "https://client.example.com/cb?code=***&state=123",
        "Referer": "https://app.example.com/?Token=***",
        "Content-Type": "application/json",
    }


def test_redact_url_query_params_and_malformed_fallback() -> None:
    """Verify redact_url redacts sensitive query keys on valid, encoded, and malformed URLs."""
    assert (
        redact_url("/socket.io/?EIO=3&transport=polling&token=secret_jwt&sign=sio_sig")
        == "/socket.io/?EIO=3&transport=polling&token=***&sign=***"
    )
    assert (
        redact_url(
            "https://example.com/socket.io/?EIO=4&Signature=Upper&%74oken=enc&sign=sio_sig"
        )
        == "https://example.com/socket.io/?EIO=4&Signature=***&token=***&sign=***"
    )
    assert (
        redact_url("http://[::1/socket.io/?token=malformed_jwt&sign=malformed_sig")
        == "http://[::1/socket.io/?token=***&sign=***"
    )
    assert redact_url("/api/health") == "/api/health"


def test_try_parse_json_and_binary_helpers() -> None:
    """Verify JSON parsing helper and binary content-type predicate."""
    assert try_parse_json('{"ok": true}') == {"ok": True}
    assert try_parse_json("123") == 123
    assert try_parse_json("{invalid") == "{invalid"
    assert try_parse_json(None) is None
    assert is_binary_content_type("application/octet-stream") is True
    assert is_binary_content_type("image/png") is True
    assert is_binary_content_type("application/pdf") is True
    assert is_binary_content_type("application/json") is False
    assert is_binary_content_type("text/plain") is False


def test_sanitize_body_redacts_nested_and_raw_strings() -> None:
    """Verify sanitize_body redacts sensitive fields across dicts, lists, and raw/truncated payloads."""
    sample_jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1c2VyQGV4YW1wbGUuY29tIn0.sig_bytes"
    payload = {
        "account": "user@example.com",
        "password": "secret",
        "oldPassword": "old",
        "newPassword": "new",
        "validCode": "123456",
        "sign": "sms_sig",
        "token": None,
        "nested": [
            {
                "access_token": "tok1",
                "refresh_token": "ref1",
                "fullUploadUrl": "http://localhost/api/oss/upload?path=a&signature=sig1",
                "socketUrl": "/socket.io/?token=url_tok",
            }
        ],
    }
    assert sanitize_body(payload) == {
        "account": "user@example.com",
        "password": "***",
        "oldPassword": "***",
        "newPassword": "***",
        "validCode": "***",
        "sign": "***",
        "token": None,
        "nested": [
            {
                "access_token": "***",
                "refresh_token": "***",
                "fullUploadUrl": "http://localhost/api/oss/upload?path=a&signature=***",
                "socketUrl": "/socket.io/?token=***",
            }
        ],
    }

    truncated_json = '{"account": "user@example.com", "password": "raw\\"password", "token": "cut_off_secret'
    assert sanitize_body(truncated_json) == (
        '{"account": "user@example.com", "password": "***", "token": "***"'
    )
    assert (
        sanitize_body("account=user&password=secret with spaces&other=1")
        == "account=user&password=***&other=1"
    )
    assert (
        sanitize_body(f"Error connecting to ?token=err_secret with {sample_jwt}")
        == "Error connecting to ?token=*** with ***"
    )


async def test_sanitized_access_logger_redacts_and_supports_unsafe_mode(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify SanitizedAccessLogger redacts URL tokens and headers using ACCESS_LOG_FORMAT."""
    config = ServerConfig(trace_log_unsafe=False)
    app = web.Application()
    app[CONFIG_KEY] = config

    async def ok_handler(_request: web.Request) -> web.Response:
        return web.Response(text="ok")

    app.router.add_get("/socket.io/", ok_handler)

    access_logger = logging.getLogger("test.aiohttp.access")
    server = TestServer(app)
    embedded_jwt = (
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJkZXZpY2VAZXhhbXBsZS5jb20ifQ.raw_sig_part"
    )

    with caplog.at_level(logging.INFO, logger="test.aiohttp.access"):
        await server.start_server(
            access_log_class=SanitizedAccessLogger,
            access_log=access_logger,
            access_log_format=ACCESS_LOG_FORMAT,
        )
        async with TestClient(server) as test_client:
            resp = await test_client.get(
                "/socket.io/?EIO=3&transport=polling&token=raw_sio_jwt&sign=raw_sio_sig",
                headers={
                    "Referer": "https://app.example.com/?token=raw_ref_jwt",
                    "User-Agent": f"SupernoteClient/1.0 {embedded_jwt}",
                },
            )
            assert resp.status == 200
            await resp.text()

            assert len(caplog.records) == 1
            redacted_record = caplog.records[0]
            redacted_msg = redacted_record.getMessage()
            assert "raw_sio_jwt" not in redacted_msg
            assert "raw_sio_sig" not in redacted_msg
            assert "raw_ref_jwt" not in redacted_msg
            assert embedded_jwt not in redacted_msg
            assert (
                "GET /socket.io/?EIO=3&transport=polling&token=***&sign=*** HTTP/1.1"
                in redacted_msg
            )
            assert '"https://app.example.com/?token=***"' in redacted_msg
            assert '"SupernoteClient/1.0 ***"' in redacted_msg
            assert redacted_record.__dict__["first_request_line"] == (
                "GET /socket.io/?EIO=3&transport=polling&token=***&sign=*** HTTP/1.1"
            )
            assert redacted_record.__dict__["request_header"] == {
                "Referer": "https://app.example.com/?token=***",
                "User-Agent": "SupernoteClient/1.0 ***",
            }

            caplog.clear()
            config.trace_log_unsafe = True
            resp_unsafe = await test_client.get(
                "/socket.io/?EIO=3&transport=polling&token=raw_sio_jwt&sign=raw_sio_sig",
                headers={
                    "Referer": "https://app.example.com/?token=raw_ref_jwt",
                    "User-Agent": f"SupernoteClient/1.0 {embedded_jwt}",
                },
            )
            assert resp_unsafe.status == 200
            await resp_unsafe.text()

            assert len(caplog.records) == 1
            unsafe_msg = caplog.records[0].getMessage()
            assert "token=raw_sio_jwt&sign=raw_sio_sig" in unsafe_msg
            assert "https://app.example.com/?token=raw_ref_jwt" in unsafe_msg
            assert embedded_jwt in unsafe_msg


async def test_trace_redacts_static_sn_api_keys_across_response_bodies_and_preserve_task_keys(
    tmp_path: Path,
) -> None:
    """Verify sn_<32_hex> secrets are scrubbed from POST /api/extended/keys responses without breaking SystemTaskVO.key."""
    raw_api_key = "sn_0123456789abcdef0123456789abcdef"

    # Parsed JSON response body from CreateApiKeyResponseVO
    create_key_body = {
        "success": True,
        "id": "a1b2c3d4e5f67890",
        "name": "Obsidian Sync",
        "key": raw_api_key,
        "createdAt": 1700000000,
    }
    assert sanitize_body(create_key_body) == {
        "success": True,
        "id": "a1b2c3d4e5f67890",
        "name": "Obsidian Sync",
        "key": "***",
        "createdAt": 1700000000,
    }

    # Non-secret SystemTaskVO "key" values remain untouched
    task_body = {"tasks": [{"id": 1, "fileId": 10, "key": "page_0"}]}
    assert sanitize_body(task_body) == task_body

    # Inline sn_... keys in custom headers, URLs, and error strings are scrubbed
    assert sanitize_headers({"X-Debug": f"leaked {raw_api_key} here"}) == {
        "X-Debug": "leaked *** here"
    }
    assert (
        redact_url(f"https://example.com/callback?custom={raw_api_key}")
        == "https://example.com/callback?custom=***"
    )
    assert sanitize_body(f"Auth error for {raw_api_key}") == "Auth error for ***"

    # End-to-end trace_middleware disk output never contains raw_api_key
    trace_file = tmp_path / "trace.jsonl"
    config = ServerConfig(trace_log_file=str(trace_file), trace_log_unsafe=False)
    app = web.Application(middlewares=[trace_middleware])
    app[CONFIG_KEY] = config

    async def mint_key_handler(_request: web.Request) -> web.Response:
        return web.json_response(create_key_body)

    app.router.add_post("/api/extended/keys", mint_key_handler)

    server = TestServer(app)
    await server.start_server()
    try:
        async with TestClient(server) as test_client:
            resp = await test_client.post(
                "/api/extended/keys", json={"name": "Obsidian Sync"}
            )
            assert resp.status == 200
            # Caller still receives the real key over HTTP
            assert (await resp.json())["key"] == raw_api_key
    finally:
        await server.close()

    disk_contents = trace_file.read_text(encoding="utf-8")
    assert raw_api_key not in disk_contents
    assert '"key": "***"' in disk_contents


def test_sanitize_body_redacts_api_keys_and_webhook_secrets() -> None:
    """Verify sanitize_body redacts api_key, apiKey, secret, secret_key, and webhook_secret."""
    payload = {
        "providers": {
            "gemini": {"api_key": "AIzaSy-secret-gemini-key"},
            "openai": {
                "apiKey": "sk-proj-secret-openai-key",
                "base_url": "https://api.openai.com/v1",
            },
        },
        "webhooks": {
            "endpoints": [
                {
                    "url": "https://hooks.example.com/sn",
                    "secret": "whsec_hmac_secret",
                    "webhook_secret": "whsec_alt_secret",
                }
            ]
        },
        "auth": {"secret_key": "jwt_signing_secret"},
    }
    assert sanitize_body(payload) == {
        "providers": {
            "gemini": {"api_key": "***"},
            "openai": {"apiKey": "***", "base_url": "https://api.openai.com/v1"},
        },
        "webhooks": {
            "endpoints": [
                {
                    "url": "https://hooks.example.com/sn",
                    "secret": "***",
                    "webhook_secret": "***",
                }
            ]
        },
        "auth": {"secret_key": "***"},
    }
    assert (
        sanitize_body('{"api_key": "sk-raw", "webhook_secret": "hmac-raw"')
        == '{"api_key": "***", "webhook_secret": "***"'
    )
    assert (
        sanitize_body("provider=gemini&api_key=raw_key&secret=raw_hmac")
        == "provider=gemini&api_key=***&secret=***"
    )


@pytest.mark.parametrize("trace_log_file", [None, ""])
async def test_trace_middleware_disabled_fast_path(trace_log_file: str | None) -> None:
    """Verify trace_middleware skips body capture and disk writes when trace_log_file is unset or empty."""
    config = ServerConfig(trace_log_file=trace_log_file)
    app = web.Application(middlewares=[trace_middleware])
    app[CONFIG_KEY] = config

    async def echo_handler(request: web.Request) -> web.Response:
        data = await request.json()
        return web.json_response({"echo": data})

    app.router.add_post("/api/echo", echo_handler)

    with (
        patch(
            "supernote.server.trace._capture_request_body", new_callable=AsyncMock
        ) as capture_mock,
        patch(
            "supernote.server.trace._write_trace_log", new_callable=AsyncMock
        ) as write_mock,
    ):
        server = TestServer(app)
        await server.start_server()
        try:
            async with TestClient(server) as test_client:
                resp = await test_client.post("/api/echo", json={"hello": "world"})
                assert resp.status == 200
                assert await resp.json() == {"echo": {"hello": "world"}}
        finally:
            await server.close()

    capture_mock.assert_not_awaited()
    write_mock.assert_not_awaited()


async def test_trace_middleware_skips_static_and_metrics_paths(tmp_path: Path) -> None:
    """Verify /static/*, /metrics, and custom metrics_path are excluded from trace logs."""
    trace_file = tmp_path / "trace.log"
    config = ServerConfig(
        trace_log_file=str(trace_file),
        metrics_path="/custom-metrics",
    )
    app = web.Application(middlewares=[trace_middleware])
    app[CONFIG_KEY] = config

    async def ok_handler(_request: web.Request) -> web.Response:
        return web.Response(text="ok")

    app.router.add_get("/static/js/app.js", ok_handler)
    app.router.add_get("/metrics", ok_handler)
    app.router.add_get("/custom-metrics", ok_handler)
    app.router.add_get("/api/ping", ok_handler)

    server = TestServer(app)
    await server.start_server()
    try:
        async with TestClient(server) as test_client:
            assert (await test_client.get("/static/js/app.js")).status == 200
            assert (await test_client.get("/metrics")).status == 200
            assert (await test_client.get("/custom-metrics")).status == 200
            assert not trace_file.exists()

            assert (await test_client.get("/api/ping")).status == 200
    finally:
        await server.close()

    lines = trace_file.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert entry["request"]["url"].endswith("/api/ping")
    assert entry["response"]["status"] == 200


def _make_stream_payload(data: bytes = b"", *, eof: bool = True) -> StreamReader:
    """Create a real aiohttp StreamReader payload for request body tests."""
    reader = StreamReader(MagicMock(), limit=2**16, loop=asyncio.get_running_loop())
    if data:
        reader.feed_data(data)
    if eof:
        reader.feed_eof()
    return reader


async def test_capture_request_body_omits_oversized_binary_and_unread_chunked() -> None:
    """Verify _capture_request_body omits oversized, binary, and unread chunked bodies without calling read()."""
    oversized_len = TRUNCATE_BODY_LOG + 512
    oversized_req = make_mocked_request(
        "POST",
        "/api/large",
        headers={
            "Content-Type": "application/json",
            "Content-Length": str(oversized_len),
        },
        payload=_make_stream_payload(b'{"a": 1}', eof=False),
    )
    with patch.object(oversized_req, "read", new_callable=AsyncMock) as read_mock:
        result = await _capture_request_body(oversized_req)
    assert result == f"<Binary or large body omitted: {oversized_len} bytes>"
    read_mock.assert_not_awaited()

    binary_req = make_mocked_request(
        "POST",
        "/api/blob",
        headers={
            "Content-Type": "application/octet-stream",
            "Content-Length": "128",
        },
        payload=_make_stream_payload(b"\x00\x01\x02", eof=True),
    )
    with patch.object(binary_req, "read", new_callable=AsyncMock) as read_mock:
        result = await _capture_request_body(binary_req)
    assert result == "<Binary or large body omitted: 128 bytes>"
    read_mock.assert_not_awaited()

    chunked_req = make_mocked_request(
        "POST",
        "/api/stream",
        headers={
            "Content-Type": "application/json",
            "Transfer-Encoding": "chunked",
        },
        payload=_make_stream_payload(b'{"chunk": 1}', eof=False),
    )
    with patch.object(chunked_req, "read", new_callable=AsyncMock) as read_mock:
        result = await _capture_request_body(chunked_req)
    assert result == "<Binary or large body omitted: unknown size>"
    read_mock.assert_not_awaited()


async def test_trace_log_jsonl_permissions_and_recreation(tmp_path: Path) -> None:
    """Verify trace files use single-line JSONL, 0o600 permissions, and recover after deletion."""
    trace_file = tmp_path / "nested" / "trace.log"
    config = ServerConfig(trace_log_file=str(trace_file))
    app = web.Application(middlewares=[trace_middleware])
    app[CONFIG_KEY] = config

    async def ping_handler(request: web.Request) -> web.Response:
        return web.json_response({"seq": request.query["seq"]})

    app.router.add_get("/api/ping", ping_handler)

    server = TestServer(app)
    await server.start_server()
    try:
        async with TestClient(server) as test_client:
            assert (await test_client.get("/api/ping?seq=1")).status == 200
            assert (await test_client.get("/api/ping?seq=2")).status == 200

            assert stat.S_IMODE(trace_file.stat().st_mode) == 0o600
            lines = trace_file.read_text(encoding="utf-8").splitlines()
            assert len(lines) == 2
            assert [json.loads(line)["response"]["body"]["seq"] for line in lines] == [
                "1",
                "2",
            ]

            trace_file.unlink()
            assert (await test_client.get("/api/ping?seq=3")).status == 200
    finally:
        await server.close()

    assert stat.S_IMODE(trace_file.stat().st_mode) == 0o600
    recreated_lines = trace_file.read_text(encoding="utf-8").splitlines()
    assert len(recreated_lines) == 1
    assert json.loads(recreated_lines[0])["response"]["body"] == {"seq": "3"}


async def test_trace_log_rotation_and_concurrent_writes(tmp_path: Path) -> None:
    """Verify locked rotation caps backups at TRACE_LOG_BACKUP_COUNT and keeps JSONL lines intact."""
    trace_file = tmp_path / "trace.log"
    config = ServerConfig(trace_log_file=str(trace_file))
    app = web.Application(middlewares=[trace_middleware])
    app[CONFIG_KEY] = config

    async def echo_handler(request: web.Request) -> web.Response:
        return web.json_response({"seq": request.query["seq"], "pad": "x" * 120})

    app.router.add_get("/api/echo", echo_handler)

    with (
        patch("supernote.server.trace.TRACE_LOG_MAX_BYTES", 500),
        patch("supernote.server.trace.TRACE_LOG_BACKUP_COUNT", 3),
    ):
        server = TestServer(app)
        await server.start_server()
        try:
            async with TestClient(server) as test_client:
                responses = await asyncio.gather(
                    *(test_client.get(f"/api/echo?seq={i}") for i in range(12))
                )
                assert all(resp.status == 200 for resp in responses)
        finally:
            await server.close()

    rotated_files = [
        trace_file,
        trace_file.with_name("trace.log.1"),
        trace_file.with_name("trace.log.2"),
        trace_file.with_name("trace.log.3"),
    ]
    assert all(path.exists() for path in rotated_files)
    assert not trace_file.with_name("trace.log.4").exists()

    parsed_entries = []
    for path in rotated_files:
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        for line in path.read_text(encoding="utf-8").splitlines():
            parsed_entries.append(json.loads(line))
    assert len(parsed_entries) >= 4


async def test_trace_log_tightens_preexisting_wide_permissions(tmp_path: Path) -> None:
    """Verify a pre-existing 0o644 trace.log is tightened to 0o600 on write."""
    trace_file = tmp_path / "trace.log"
    trace_file.write_text("", encoding="utf-8")
    trace_file.chmod(0o644)
    assert stat.S_IMODE(trace_file.stat().st_mode) == 0o644

    config = ServerConfig(trace_log_file=str(trace_file))
    app = web.Application(middlewares=[trace_middleware])
    app[CONFIG_KEY] = config

    async def ok_handler(_request: web.Request) -> web.Response:
        return web.json_response({"ok": True})

    app.router.add_get("/api/ping", ok_handler)

    server = TestServer(app)
    await server.start_server()
    try:
        async with TestClient(server) as test_client:
            assert (await test_client.get("/api/ping")).status == 200
    finally:
        await server.close()

    assert stat.S_IMODE(trace_file.stat().st_mode) == 0o600
    lines = trace_file.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["response"]["body"] == {"ok": True}


async def test_trace_log_refuses_symlink_target(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Verify a symlinked trace.log is refused without writing to or chmodding its target."""
    target_file = tmp_path / "target.txt"
    target_file.write_text("untouched\n", encoding="utf-8")
    target_file.chmod(0o644)

    trace_link = tmp_path / "trace.log"
    trace_link.symlink_to(target_file)

    config = ServerConfig(trace_log_file=str(trace_link))
    app = web.Application(middlewares=[trace_middleware])
    app[CONFIG_KEY] = config

    async def ok_handler(_request: web.Request) -> web.Response:
        return web.Response(text="ok")

    app.router.add_get("/api/ping", ok_handler)

    with caplog.at_level(logging.ERROR, logger="supernote.server.trace"):
        server = TestServer(app)
        await server.start_server()
        try:
            async with TestClient(server) as test_client:
                resp = await test_client.get("/api/ping")
                assert resp.status == 200
        finally:
            await server.close()

    assert target_file.read_text(encoding="utf-8") == "untouched\n"
    assert stat.S_IMODE(target_file.stat().st_mode) == 0o644
    assert any("symlink" in record.getMessage() for record in caplog.records)

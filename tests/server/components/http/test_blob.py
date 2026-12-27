"""Unit tests for shared signed-URL and blob-streaming HTTP helpers."""

from __future__ import annotations

from http import HTTPStatus
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from supernote.server.components.http import stream_blob_response, verify_signed_user
from supernote.server.components.http.blob import _build_download_headers
from supernote.server.constants import USER_DATA_BUCKET
from supernote.server.exceptions import AccessDenied, InvalidSignature
from supernote.server.keys import URL_SIGNER_KEY
from supernote.server.metrics import OSSTransferKind
from supernote.server.services.blob import LocalBlobStorage
from supernote.server.utils.url_signer import UrlSigner


def test_build_download_headers_inline_and_sanitization() -> None:
    """Safe MIME types honor inline=True; unsafe types force attachment and sanitize quotes."""
    pdf_headers = _build_download_headers(
        file_name='report "final".pdf',
        file_size=100,
        start=0,
        end=99,
        is_range=False,
        inline=True,
    )
    assert pdf_headers["Content-Type"] == "application/pdf"
    assert (
        pdf_headers["Content-Disposition"]
        == 'inline; filename="report \\"final\\".pdf"'
    )
    assert "Content-Range" not in pdf_headers
    assert pdf_headers["X-Frame-Options"] == "SAMEORIGIN"
    assert (
        pdf_headers["Content-Security-Policy"]
        == "default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline'; "
        "frame-ancestors 'self'; sandbox"
    )

    html_headers = _build_download_headers(
        file_name="evil\r\n.html",
        file_size=100,
        start=10,
        end=19,
        is_range=True,
        inline=True,
    )
    assert html_headers["Content-Disposition"] == 'attachment; filename="evil.html"'
    assert html_headers["X-Frame-Options"] == "DENY"
    assert (
        html_headers["Content-Security-Policy"]
        == "default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline'; "
        "frame-ancestors 'none'; sandbox"
    )
    assert html_headers["Content-Length"] == "10"
    assert html_headers["Content-Range"] == "bytes 10-19/100"


async def test_verify_signed_user_and_stream_blob_response(
    tmp_path: Path,
    aiohttp_client: Any,
) -> None:
    """Verify signed user extraction and full/partial Range blob streaming."""
    blob_storage = LocalBlobStorage(tmp_path)
    await blob_storage.put(USER_DATA_BUCKET, "sample.txt", b"0123456789")
    signer = UrlSigner("test-secret-key-at-least-32-bytes")

    app = web.Application()
    app[URL_SIGNER_KEY] = signer

    async def handle_download(request: web.Request) -> web.StreamResponse:
        try:
            email = await verify_signed_user(request)
        except AccessDenied as err:
            return err.to_response()
        assert email == "alice@example.com"
        return await stream_blob_response(
            request=request,
            blob_storage=blob_storage,
            bucket=USER_DATA_BUCKET,
            storage_key="sample.txt",
            file_name="sample.txt",
            file_size=10,
            kind=OSSTransferKind.USER_BLOB,
        )

    app.router.add_get("/blob", handle_download)
    client: TestClient = await aiohttp_client(TestServer(app))

    signed_url = await signer.sign("/blob", user="alice@example.com")
    resp = await client.get(signed_url)
    assert resp.status == HTTPStatus.OK
    assert await resp.read() == b"0123456789"

    range_resp = await client.get(signed_url, headers={"Range": "bytes=2-5"})
    assert range_resp.status == HTTPStatus.PARTIAL_CONTENT
    assert range_resp.headers["Content-Range"] == "bytes 2-5/10"
    assert await range_resp.read() == b"2345"

    bad_range = await client.get(signed_url, headers={"Range": "bytes=99-100"})
    assert bad_range.status == HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE

    no_user_url = await signer.sign("/blob")
    denied = await client.get(no_user_url)
    assert denied.status == HTTPStatus.FORBIDDEN


async def test_verify_signed_user_rejects_missing_signature(
    aiohttp_client: Any,
) -> None:
    """Missing signature raises InvalidSignature via UrlSigner."""
    app = web.Application()
    app[URL_SIGNER_KEY] = UrlSigner("test-secret-key-at-least-32-bytes")

    async def handle_check(request: web.Request) -> web.Response:
        with pytest.raises(InvalidSignature):
            await verify_signed_user(request)
        return web.json_response({"ok": True})

    app.router.add_get("/check", handle_check)
    client: TestClient = await aiohttp_client(TestServer(app))
    resp = await client.get("/check")
    assert resp.status == HTTPStatus.OK

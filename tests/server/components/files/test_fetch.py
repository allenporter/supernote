"""Unit and local-server tests for `supernote.server.components.files.fetch`."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import AsyncMock, patch

import aiohttp
import pytest
import yarl
from aiohttp import web
from aiohttp.pytest_plugin import AiohttpServer
from aiohttp.resolver import DefaultResolver

from supernote.server.components.files.fetch import (
    MAX_REDIRECTS,
    FetchedDocument,
    InvalidFetchUrlError,
    RemoteFetchError,
    RemoteResourceTooLargeError,
    _fetch_with_session,
    fetch_public_url,
    infer_file_name,
    validate_fetch_url,
)


@pytest.fixture
async def remote_server(
    aiohttp_server: AiohttpServer,
) -> AsyncIterator[tuple[Any, list[str]]]:
    """Local `aiohttp` server simulating PDF downloads, redirects, chunked streams, and errors."""
    requested_paths: list[str] = []

    async def pdf_redirect(request: web.Request) -> web.Response:
        requested_paths.append(request.path)
        raise web.HTTPFound("/pdf/2307.09288.pdf")

    async def pdf_ok(request: web.Request) -> web.Response:
        requested_paths.append(request.path)
        return web.Response(
            body=b"%PDF-1.7 body",
            content_type="application/pdf",
            headers={"Content-Disposition": 'attachment; filename="llama2.pdf"'},
        )

    async def redirect_target(request: web.Request) -> web.Response:
        requested_paths.append(request.path)
        raise web.HTTPFound(request.query["to"])

    async def redirect_no_location(request: web.Request) -> web.Response:
        requested_paths.append(request.path)
        return web.Response(status=302)

    async def redirect_loop(request: web.Request) -> web.Response:
        requested_paths.append(request.path)
        hop = int(request.match_info["hop"])
        raise web.HTTPFound(f"/hop/{hop + 1}")

    async def fixed_large(request: web.Request) -> web.Response:
        requested_paths.append(request.path)
        return web.Response(body=b"x" * 1024, content_type="application/pdf")

    async def chunked_large(request: web.Request) -> web.StreamResponse:
        requested_paths.append(request.path)
        response = web.StreamResponse()
        response.content_type = "application/pdf"
        response.enable_chunked_encoding()
        await response.prepare(request)
        for _ in range(4):
            await response.write(b"a" * 60)
        await response.write_eof()
        return response

    async def missing(request: web.Request) -> web.Response:
        requested_paths.append(request.path)
        return web.Response(status=404)

    app = web.Application()
    app.router.add_get("/pdf/2307.09288", pdf_redirect)
    app.router.add_get("/pdf/2307.09288.pdf", pdf_ok)
    app.router.add_get("/redirect", redirect_target)
    app.router.add_get("/redirect-empty", redirect_no_location)
    app.router.add_get("/hop/{hop}", redirect_loop)
    app.router.add_get("/fixed-large", fixed_large)
    app.router.add_get("/chunked-large", chunked_large)
    app.router.add_get("/missing", missing)

    server = await aiohttp_server(app)
    yield server, requested_paths


@pytest.mark.parametrize(
    ("raw_url", "expected"),
    [
        ("https://arxiv.org/pdf/2307.09288", "https://arxiv.org/pdf/2307.09288"),
        (
            "https://arxiv.org/pdf/2307.09288#page=3",
            "https://arxiv.org/pdf/2307.09288",
        ),
        ("https://93.184.216.34/paper.pdf", "https://93.184.216.34/paper.pdf"),
    ],
)
def test_validate_fetch_url_accepts_public_https(raw_url: str, expected: str) -> None:
    """Public HTTPS URLs are accepted and fragments are stripped."""
    assert str(validate_fetch_url(raw_url)) == expected


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "   ",
        "http://arxiv.org/pdf/2307.09288",
        "file:///etc/passwd",
        "ftp://example.com/paper.pdf",
        "https://",
        "https://user:pass@arxiv.org/pdf/2307.09288",
        "https://user@arxiv.org/pdf/2307.09288",
        "https://127.0.0.1/paper.pdf",
        "https://[::1]/paper.pdf",
        "https://169.254.169.254/latest/meta-data/",
        "https://10.0.0.5/internal.pdf",
        "https://arxiv.org/pdf/2307.09288\r\nX-Injected: 1",
    ],
)
def test_validate_fetch_url_rejects_unsafe_urls(bad_url: str) -> None:
    """Non-HTTPS, private IP, credentialed, and control-char URLs are rejected."""
    with pytest.raises(InvalidFetchUrlError):
        validate_fetch_url(bad_url)


async def test_fetch_follows_relative_redirects_against_real_server(
    remote_server: tuple[Any, list[str]],
) -> None:
    """Redirects are followed manually and preserve response metadata and bytes."""
    server, requested_paths = remote_server
    async with aiohttp.ClientSession() as session:
        doc = await _fetch_with_session(
            session,
            server.make_url("/pdf/2307.09288"),
            validate_hop=yarl.URL,
        )

    assert doc.data == b"%PDF-1.7 body"
    assert doc.final_url == str(server.make_url("/pdf/2307.09288.pdf"))
    assert doc.content_type == "application/pdf"
    assert doc.disposition_filename == "llama2.pdf"
    assert requested_paths == ["/pdf/2307.09288", "/pdf/2307.09288.pdf"]


@pytest.mark.parametrize(
    "redirect_target",
    [
        "http://arxiv.org/pdf/2307.09288.pdf",
        "https://169.254.169.254/latest/meta-data/",
        "https://127.0.0.1/secret",
        "https://[::1]/secret",
    ],
)
async def test_fetch_blocks_unsafe_redirect_target(
    remote_server: tuple[Any, list[str]],
    redirect_target: str,
) -> None:
    """Redirects to HTTP or private/metadata IP literals are rejected before following."""
    server, requested_paths = remote_server
    async with aiohttp.ClientSession() as session:
        with pytest.raises(InvalidFetchUrlError):
            await _fetch_with_session(
                session,
                server.make_url("/redirect").with_query(to=redirect_target),
                validate_hop=validate_fetch_url,
            )

    assert requested_paths == ["/redirect"]


async def test_fetch_rejects_redirect_without_location(
    remote_server: tuple[Any, list[str]],
) -> None:
    """3xx responses without a `Location` header raise `RemoteFetchError`."""
    server, _ = remote_server
    async with aiohttp.ClientSession() as session:
        with pytest.raises(RemoteFetchError, match="Location"):
            await _fetch_with_session(
                session,
                server.make_url("/redirect-empty"),
                validate_hop=yarl.URL,
            )


async def test_fetch_rejects_too_many_redirects(
    remote_server: tuple[Any, list[str]],
) -> None:
    """More than `MAX_REDIRECTS` hops raises `RemoteFetchError`."""
    server, requested_paths = remote_server
    async with aiohttp.ClientSession() as session:
        with pytest.raises(RemoteFetchError, match="Too many redirects"):
            await _fetch_with_session(
                session,
                server.make_url("/hop/0"),
                validate_hop=yarl.URL,
            )

    assert len(requested_paths) == MAX_REDIRECTS + 1


async def test_fetch_rejects_oversized_content_length(
    remote_server: tuple[Any, list[str]],
) -> None:
    """Responses whose `Content-Length` exceeds `max_bytes` raise `RemoteResourceTooLargeError`."""
    server, _ = remote_server
    async with aiohttp.ClientSession() as session:
        with pytest.raises(RemoteResourceTooLargeError):
            await _fetch_with_session(
                session,
                server.make_url("/fixed-large"),
                max_bytes=100,
                validate_hop=yarl.URL,
            )


async def test_fetch_rejects_oversized_chunked_stream(
    remote_server: tuple[Any, list[str]],
) -> None:
    """Chunked streams without `Content-Length` abort as soon as `max_bytes` is exceeded."""
    server, _ = remote_server
    async with aiohttp.ClientSession() as session:
        with pytest.raises(RemoteResourceTooLargeError):
            await _fetch_with_session(
                session,
                server.make_url("/chunked-large"),
                max_bytes=100,
                validate_hop=yarl.URL,
            )


async def test_fetch_rejects_non_200_status(
    remote_server: tuple[Any, list[str]],
) -> None:
    """Non-200 upstream responses raise `RemoteFetchError`."""
    server, _ = remote_server
    async with aiohttp.ClientSession() as session:
        with pytest.raises(RemoteFetchError, match="HTTP 404"):
            await _fetch_with_session(
                session,
                server.make_url("/missing"),
                validate_hop=yarl.URL,
            )


async def test_fetch_public_url_rejects_private_dns_resolution() -> None:
    """`fetch_public_url` rejects hostnames that resolve only to private IPs."""
    with (
        patch.object(
            DefaultResolver,
            "resolve",
            new=AsyncMock(return_value=[{"host": "10.0.0.5", "port": 443}]),
        ),
        pytest.raises(InvalidFetchUrlError, match="public address"),
    ):
        await fetch_public_url("https://internal.example/paper.pdf")


async def test_fetch_public_url_rejects_non_canonical_ipv4() -> None:
    """Non-canonical IPv4 literals (e.g. decimal `2130706433`) map to `InvalidFetchUrlError`."""
    with pytest.raises(InvalidFetchUrlError):
        await fetch_public_url("https://2130706433/paper.pdf")


@pytest.mark.parametrize(
    ("doc", "expected"),
    [
        (
            FetchedDocument(
                data=b"%PDF",
                final_url="https://arxiv.org/pdf/2307.09288",
                content_type="application/pdf",
            ),
            "2307.09288.pdf",
        ),
        (
            FetchedDocument(
                data=b"%PDF",
                final_url="https://arxiv.org/pdf/2307.09288v2",
                content_type="application/pdf",
            ),
            "2307.09288v2.pdf",
        ),
        (
            FetchedDocument(
                data=b"%PDF",
                final_url="https://arxiv.org/pdf/2307.09288.pdf",
                content_type="application/pdf",
            ),
            "2307.09288.pdf",
        ),
        (
            FetchedDocument(
                data=b"# Notes",
                final_url="https://raw.githubusercontent.com/org/repo/main/README.md",
                content_type="text/plain",
            ),
            "README.md",
        ),
        (
            FetchedDocument(
                data=b"%PDF",
                final_url="https://example.com/download?id=1",
                content_type="application/pdf",
                disposition_filename="Attention Is All You Need.pdf",
            ),
            "Attention Is All You Need.pdf",
        ),
        (
            FetchedDocument(
                data=b"%PDF",
                final_url="https://example.com/download",
                content_type="application/pdf",
                disposition_filename="../../etc/evil.pdf",
            ),
            "evil.pdf",
        ),
        (
            FetchedDocument(
                data=b"PK",
                final_url="https://example.com/book",
                content_type="application/epub+zip",
            ),
            "book.epub",
        ),
        (
            FetchedDocument(
                data=b"%PDF",
                final_url="https://example.com/",
                content_type="application/pdf",
            ),
            "document.pdf",
        ),
    ],
)
def test_infer_file_name(doc: FetchedDocument, expected: str) -> None:
    """Filenames are safely inferred from `Content-Disposition`, URL path, and MIME type."""
    assert infer_file_name(doc) == expected

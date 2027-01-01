import asyncio
import hashlib
import json
import logging
import urllib.parse
from collections.abc import AsyncIterator
from http import HTTPStatus
from pathlib import Path
from unittest.mock import patch

import pytest
from aiohttp import FormData, web
from aiohttp.test_utils import TestClient
from prometheus_client import REGISTRY
from pytest_aiohttp import AiohttpClient

from supernote.client.client import Client
from supernote.client.device import DeviceClient
from supernote.client.exceptions import ApiException, ForbiddenException
from supernote.models.base import ErrorCode
from supernote.models.file_common import FileUploadApplyLocalVO
from supernote.models.system import FileChunkVO, UploadFileVO
from supernote.server import constants
from supernote.server.components.http import error_handling_middleware
from supernote.server.config import ServerConfig
from supernote.server.constants import USER_DATA_BUCKET
from supernote.server.keys import BLOB_STORAGE_KEY
from supernote.server.metrics import (
    OSSTransferDirection,
    OSSTransferKind,
    record_oss_transfer_bytes,
)
from supernote.server.utils.paths import get_file_chunk_path
from supernote.server.utils.url_signer import UrlSigner

TEST_USER = "user@example.com"


async def test_oss_upload_simple(
    authenticated_client: Client,
    device_client: DeviceClient,
) -> None:
    path = "/oss_simple.txt"
    content = b"Simple Content"

    # Use client which now uses OSS under the hood
    await device_client.upload_content(path=path, content=content, equipment_no="TEST")

    # Download to verify
    downloaded = await device_client.download_content(path=path)
    assert downloaded == content


async def test_oss_chunked_upload(
    device_client: DeviceClient,
) -> None:
    path = "/oss_chunked.txt"
    content = b"Chunk " * 1000  # Enough to force chunks if chunk_size is small

    await device_client.upload_content(
        path=path, content=content, equipment_no="TEST", chunk_size=1024
    )

    downloaded = await device_client.download_content(path=path)
    assert downloaded == content


async def test_oss_download_range(
    device_client: DeviceClient,
) -> None:
    path = "/oss_range.txt"
    content = b"0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    await device_client.upload_content(
        path="oss_range.txt", content=content, equipment_no="TEST"
    )

    # Test first 10 bytes
    part1 = await device_client.download_content(path=path, offset=0, length=10)
    assert part1 == b"0123456789"

    # Test offset 10, length 10
    part2 = await device_client.download_content(path=path, offset=10, length=10)
    assert part2 == b"ABCDEFGHIJ"

    # Test offset 20 to end
    part3 = await device_client.download_content(path=path, offset=20)
    assert part3 == b"KLMNOPQRSTUVWXYZ"

    # Test single byte
    part4 = await device_client.download_content(path=path, offset=0, length=1)
    assert part4 == b"0"


async def test_oss_download_range_reuses_signed_url(
    device_client: DeviceClient,
    client: Client,
) -> None:
    """Verify multiple Range requests can reuse a single signed download URL within its TTL."""
    content = b"0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    upload_result = await device_client.upload_content(
        path="oss_range_reuse.txt", content=content, equipment_no="TEST"
    )
    assert upload_result.id

    download_info = await device_client.download_v3(int(upload_result.id), "TEST")
    assert download_info
    parsed = urllib.parse.urlparse(download_info.url)
    relative_url = f"{parsed.path}?{parsed.query}"

    resp1 = await client.get(relative_url, headers={"Range": "bytes=0-9"})
    assert resp1.status == 206
    assert await resp1.read() == b"0123456789"

    resp2 = await client.get(relative_url, headers={"Range": "bytes=10-19"})
    assert resp2.status == 206
    assert await resp2.read() == b"ABCDEFGHIJ"

    resp3 = await client.get(relative_url, headers={"Range": "bytes=20-"})
    assert resp3.status == 206
    assert await resp3.read() == b"KLMNOPQRSTUVWXYZ"


async def test_oss_invalid_signature(
    authenticated_client: Client,
    device_client: DeviceClient,
) -> None:
    # Get a valid URL then tamper with it
    path = "/oss_tamper.txt"
    await device_client.upload_content(path=path, content=b"content")

    query_res = await device_client.query_by_path(path, "WEB")
    assert query_res.entries_vo
    info = await device_client.download_v3(int(query_res.entries_vo.id), "WEB")
    assert info
    valid_url = info.url

    # Tamper signature
    parsed = urllib.parse.urlparse(valid_url)
    qs = urllib.parse.parse_qs(parsed.query)
    qs["signature"] = ["invalid_signature"]
    tampered_query = urllib.parse.urlencode(qs, doseq=True)
    tampered_url = parsed._replace(query=tampered_query).geturl()

    # Client should raise ForbiddenException (403)
    with pytest.raises(ForbiddenException):
        await authenticated_client.get(tampered_url)


async def test_oss_invalid_range_header(
    authenticated_client: Client,
    device_client: DeviceClient,
) -> None:
    # Upload a file first
    path = "/oss_bad_range.txt"
    await device_client.upload_content(path=path, content=b"content")

    query_res = await device_client.query_by_path(path, "WEB")
    assert query_res.entries_vo
    info = await device_client.download_v3(int(query_res.entries_vo.id), "WEB")
    assert info
    valid_url = info.url

    # Malformed Range header
    with pytest.raises(ApiException) as excinfo:
        await authenticated_client.get(valid_url, headers={"Range": "garbage"})
    assert "400" in str(excinfo.value)


@pytest.mark.parametrize("configured_base_url", ["https://notes.example.com/"])
async def test_upload_url_uses_configured_base_url(
    authenticated_client: Client,
) -> None:
    """A configured base URL is used regardless of the request's host."""
    payload = {"directoryId": 0, "fileName": "note.pdf", "size": 10, "md5": "deadbeef"}
    headers = {"Host": "internal-device.local:8080"}
    vo = await authenticated_client.post_json(
        "/api/file/upload/apply",
        FileUploadApplyLocalVO,
        json=payload,
        headers=headers,
    )

    assert vo.full_upload_url is not None
    assert vo.full_upload_url.startswith(
        "https://notes.example.com/api/oss/upload?path="
    )


async def test_upload_url_falls_back_to_request_origin(
    authenticated_client: Client,
) -> None:
    """With no configured base URL, the request's own origin (scheme + host) is used."""
    payload = {"directoryId": 0, "fileName": "note.pdf", "size": 10, "md5": "deadbeef"}
    headers = {"Host": "device.local:9000"}
    vo = await authenticated_client.post_json(
        "/api/file/upload/apply",
        FileUploadApplyLocalVO,
        json=payload,
        headers=headers,
    )

    assert vo.full_upload_url is not None
    assert vo.full_upload_url.startswith(
        "http://device.local:9000/api/oss/upload?path="
    )


async def test_oss_download_public_access_flow(
    authenticated_client: Client,
    device_client: DeviceClient,
    client: Client,
) -> None:
    """Verify entire flow of public OSS download with signature."""

    # Upload a file as authenticated user
    path = "/oss_security_test.txt"
    content = b"Security Test Content"
    upload_result = await device_client.upload_content(
        path=path, content=content, equipment_no="TEST"
    )
    assert upload_result.id
    file_id = int(upload_result.id)

    # Generate a signed url
    download_info = await device_client.download_v3(file_id, "TEST")
    assert download_info
    signed_url = download_info.url

    # 1. Access with authenticated client (Consumes Nonce 1)
    resp_bytes = await authenticated_client.get_content(signed_url)
    assert resp_bytes == content

    # 2. Access with UNauthenticated client
    # Cannot reuse signed_url because it was single-use and consumed above.
    # Generate a NEW signed URL for this step.
    download_info_2 = await device_client.download_v3(file_id, "TEST")
    signed_url_2 = download_info_2.url

    # Extract relative path from signed_url for test client
    parsed = urllib.parse.urlparse(signed_url_2)
    relative_url = f"{parsed.path}?{parsed.query}"

    resp_public = await client.get(relative_url, headers={})
    assert resp_public.status == 200
    assert await resp_public.read() == content


async def test_oss_upload_public_access_flow(
    device_client: DeviceClient,
    client: Client,
) -> None:
    """Verify entire flow of public OSS upload with signature."""

    filename = "oss_upload_security_test.txt"
    content = b"Upload Security Test Content"
    equipment_no = "TEST"

    # 1. Get upload URL (authenticated)
    # calls /api/file/3/files/upload/apply
    full_path = f"/{filename}"
    apply_vo = await device_client.upload_apply(
        file_name=filename, path=full_path, size=len(content), equipment_no=equipment_no
    )
    assert apply_vo.full_upload_url

    signed_url = apply_vo.full_upload_url

    # 2. Upload with UNauthenticated client using signed URL
    # Target behavior: Success (200 OK)

    # Extract relative path for client
    parsed = urllib.parse.urlparse(signed_url)
    relative_url = f"{parsed.path}?{parsed.query}"

    data = FormData()
    data.add_field("file", content, filename=filename)

    resp = await client.post(relative_url, data=data, headers={})
    assert resp.status == 200
    result = await resp.text()
    vo = UploadFileVO.from_json(result)
    assert vo.success
    assert vo.md5 == hashlib.md5(content).hexdigest()


async def test_oss_upload_part_public_access_flow(
    device_client: DeviceClient,
    client: Client,
) -> None:
    """Verify entire flow of public OSS upload part with signature."""

    filename = "oss_upload_part_security_test.txt"
    content = b"Part Security Test Content"
    equipment_no = "TEST"

    # 1. Get upload URL (authenticated)
    full_path = f"/{filename}"
    apply_vo = await device_client.upload_apply(
        file_name=filename, path=full_path, size=len(content), equipment_no=equipment_no
    )
    assert apply_vo.part_upload_url

    signed_url = apply_vo.part_upload_url

    # 2. Upload part with UNauthenticated client
    # Target behavior: Success (200 OK)

    parsed = urllib.parse.urlparse(signed_url)
    relative_url = f"{parsed.path}?{parsed.query}"

    data = FormData()
    data.add_field("file", content, filename=filename)

    # Append extra params expected by the endpoint
    upload_id = "test_upload_id"
    part_number = 1
    total_chunks = 1

    params = {
        "uploadId": upload_id,
        "partNumber": part_number,
        "totalChunks": total_chunks,
    }

    resp = await client.post(relative_url, data=data, params=params, headers={})
    assert resp.status == 200
    result = await resp.text()
    vo = FileChunkVO.from_json(result)
    assert vo.status == "success"
    assert vo.chunk_md5 == hashlib.md5(content).hexdigest()


async def test_oss_upload_part_consumption_logic(
    device_client: DeviceClient,
    client: Client,
) -> None:
    """Verify nonce consumption logic for chunked uploads.

    Expectation:
    - Nonce is NOT consumed for intermediate chunks.
    - Nonce IS consumed for the last chunk (part_number == total_chunks).
    """
    filename = "oss_consumption_test.txt"
    content = b"Consumption Test Content"
    equipment_no = "TEST"

    # 1. Get upload URL
    full_path = f"/{filename}"
    apply_vo = await device_client.upload_apply(
        file_name=filename, path=full_path, size=len(content), equipment_no=equipment_no
    )
    signed_url = apply_vo.part_upload_url
    assert signed_url and isinstance(signed_url, str)

    parsed = urllib.parse.urlparse(signed_url)
    relative_url = f"{parsed.path}?{parsed.query}"

    upload_id = "test_consumption_id"

    # 2. Upload Part 1 of 2 (Intermediate)
    # Should NOT consume nonce
    data1 = FormData()
    data1.add_field("file", b"part1", filename=filename)
    params1 = {
        "uploadId": upload_id,
        "partNumber": 1,
        "totalChunks": 2,
        "object_name": apply_vo.inner_name,
    }
    resp1 = await client.post(relative_url, data=data1, params=params1, headers={})
    assert resp1.status == 200

    # 3. Verify nonce is still valid by reusing URL for Part 1 again (simulating retry or parallel)
    # This proves it wasn't consumed
    data1_retry = FormData()
    data1_retry.add_field("file", b"part1", filename=filename)
    resp1_retry = await client.post(
        relative_url, data=data1_retry, params=params1, headers={}
    )
    assert resp1_retry.status == 200

    # 4. Upload Part 2 of 2 (Last Chunk)
    # Should CONSUME nonce
    data2 = FormData()
    data2.add_field("file", b"part2", filename=filename)
    params2 = {
        "uploadId": upload_id,
        "partNumber": 2,
        "totalChunks": 2,
        "object_name": apply_vo.inner_name,
    }
    resp2 = await client.post(relative_url, data=data2, params=params2, headers={})
    assert resp2.status == 200

    # 5. Verify nonce is now invalid
    data_fail = FormData()
    data_fail.add_field("file", b"msg", filename=filename)
    resp_fail = await client.post(
        relative_url, data=data_fail, params=params1, headers={}
    )
    assert resp_fail.status == 403
    text = await resp_fail.text()
    assert "Token invalid" in text


@pytest.mark.parametrize(
    ("file_name", "expected_mime", "can_inline"),
    [
        ("screenshot.png", "image/png", True),
        ("document.pdf", "application/pdf", True),
        ("notes.txt", "text/plain", True),
        ("data.json", "application/json", True),
        ("vector.svg", "image/svg+xml", False),
        ("page.html", "text/html", False),
        ("feed.xml", ("application/xml", "text/xml"), False),
        ("notebook.note", "application/octet-stream", False),
    ],
)
async def test_oss_download_content_type_and_disposition(
    device_client: DeviceClient,
    client: Client,
    file_name: str,
    expected_mime: str | tuple[str, ...],
    can_inline: bool,
) -> None:
    """Verify /api/oss/download sets Content-Type from filename and supports inline disposition for safe types."""
    content = b"Sample file content"
    upload_result = await device_client.upload_content(
        path=f"/{file_name}", content=content, equipment_no="TEST"
    )
    assert upload_result.id
    file_id = int(upload_result.id)

    download_info = await device_client.download_v3(file_id, "TEST")
    assert download_info
    parsed = urllib.parse.urlparse(download_info.url)
    relative_url = f"{parsed.path}?{parsed.query}"

    expected_mimes = (
        (expected_mime,) if isinstance(expected_mime, str) else expected_mime
    )
    expected_default_csp = (
        "default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline'; "
        "frame-ancestors 'none'; sandbox"
    )
    inline_frame_ancestors = "'self'" if can_inline else "'none'"
    expected_inline_csp = (
        "default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline'; "
        f"frame-ancestors {inline_frame_ancestors}; sandbox"
    )

    # Default download (without inline=1) always uses attachment
    resp_default = await client.get(relative_url, headers={})
    assert resp_default.status == 200
    assert resp_default.headers.get("Content-Type") in expected_mimes
    assert resp_default.headers.get("X-Content-Type-Options") == "nosniff"
    assert resp_default.headers.get("X-Frame-Options") == "DENY"
    assert resp_default.headers.get("Content-Security-Policy") == expected_default_csp
    assert (
        resp_default.headers.get("Content-Disposition")
        == f'attachment; filename="{file_name}"'
    )
    assert await resp_default.read() == content

    # Inline request (?inline=1) uses inline only for safe previewable types
    resp_inline = await client.get(f"{relative_url}&inline=1", headers={})
    assert resp_inline.status == 200
    assert resp_inline.headers.get("Content-Type") in expected_mimes
    assert resp_inline.headers.get("X-Content-Type-Options") == "nosniff"
    assert resp_inline.headers.get("X-Frame-Options") == (
        "SAMEORIGIN" if can_inline else "DENY"
    )
    assert resp_inline.headers.get("Content-Security-Policy") == expected_inline_csp
    expected_disposition = "inline" if can_inline else "attachment"
    assert (
        resp_inline.headers.get("Content-Disposition")
        == f'{expected_disposition}; filename="{file_name}"'
    )
    assert await resp_inline.read() == content


async def test_oss_png_and_pdf_routes_require_matching_signed_path_and_ownership(
    device_client: DeviceClient,
    server_config: ServerConfig,
    test_data_dir: Path,
    client: Client,
) -> None:
    """Verify /api/oss/png/{file_id}/{page_no} and /api/oss/pdf/{file_id} enforce signature and user ownership."""
    url_signer = UrlSigner(secret_key=server_config.auth.secret_key)

    note_content = (
        test_data_dir / "philips" / "blank-a6x-3.26.40-two-pages.note"
    ).read_bytes()
    upload_res = await device_client.upload_content(
        path="/oss_route_note.note", content=note_content, equipment_no="SN_TEST"
    )
    assert upload_res.id is not None
    file_id = int(upload_res.id)

    png_vo = await device_client.note_to_png(file_id)
    assert len(png_vo.png_page_vo_list) > 0
    first_png_url = png_vo.png_page_vo_list[0].url
    parsed_png = urllib.parse.urlparse(first_png_url)
    assert parsed_png.path == f"/api/oss/png/{file_id}/0"
    resp_png = await client.get(f"{parsed_png.path}?{parsed_png.query}", headers={})
    assert resp_png.status == HTTPStatus.OK
    assert (
        resp_png.headers.get("Content-Disposition")
        == 'attachment; filename="oss_route_note_page_0.png"'
    )

    pdf_vo = await device_client.note_to_pdf(file_id)
    assert pdf_vo.url is not None
    parsed_pdf = urllib.parse.urlparse(pdf_vo.url)
    assert parsed_pdf.path == f"/api/oss/pdf/{file_id}"
    resp_pdf = await client.get(f"{parsed_pdf.path}?{parsed_pdf.query}", headers={})
    assert resp_pdf.status == HTTPStatus.OK
    assert (
        resp_pdf.headers.get("Content-Disposition")
        == 'attachment; filename="oss_route_note.pdf"'
    )
    full_pdf_bytes = await resp_pdf.read()

    # A page selection is signed with its pages and served from its own blob
    pages_vo = await device_client.note_to_pdf(file_id, [0])
    assert pages_vo.url is not None
    parsed_pages = urllib.parse.urlparse(pages_vo.url)
    assert parsed_pages.path == f"/api/oss/pdf/{file_id}"
    assert urllib.parse.parse_qs(parsed_pages.query)["pages"] == ["0"]
    resp_pages = await client.get(
        f"{parsed_pages.path}?{parsed_pages.query}", headers={}
    )
    assert resp_pages.status == HTTPStatus.OK
    pages_pdf_bytes = await resp_pages.read()
    assert pages_pdf_bytes != full_pdf_bytes

    resp_full = await client.get(f"{parsed_pdf.path}?{parsed_pdf.query}", headers={})
    assert resp_full.status == HTTPStatus.OK
    assert await resp_full.read() == full_pdf_bytes

    # Appending an unsigned pages query parameter to a full-export URL is rejected
    resp_unsigned_pages = await client.get(
        f"{parsed_pdf.path}?{parsed_pdf.query}&pages=0", headers={}
    )
    assert resp_unsigned_pages.status == HTTPStatus.FORBIDDEN

    bad_pages_url = await url_signer.sign(
        f"/api/oss/pdf/{file_id}?pages=first",
        user="test@example.com",
        single_use=False,
    )
    resp_bad_pages = await client.get(bad_pages_url, headers={})
    assert resp_bad_pages.status == HTTPStatus.BAD_REQUEST

    # Using a PNG signature on the PDF endpoint (or another page) is rejected
    tampered_path = f"/api/oss/pdf/{file_id}?{parsed_png.query}"
    resp_tampered = await client.get(tampered_path, headers={})
    assert resp_tampered.status == HTTPStatus.FORBIDDEN

    # A signed URL for a different user who does not own file_id returns 404
    other_user_url = await url_signer.sign(
        f"/api/oss/png/{file_id}/0",
        user="other@example.com",
        single_use=False,
    )
    resp_other = await client.get(other_user_url, headers={})
    assert resp_other.status == HTTPStatus.NOT_FOUND


async def test_oss_upload_routes_do_not_log_request_headers(
    client: Client,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify OSS upload and part routes do not dump request headers/tokens to application logs."""
    raw_token = "raw_oss_access_token_secret"
    raw_channel = "raw_oss_channel_jwt_SN123_1700000000"
    headers = {
        "x-access-token": raw_token,
        "channel": raw_channel,
    }

    with caplog.at_level(logging.DEBUG, logger="supernote.server"):
        await client.post("/api/oss/upload?path=x", headers=headers)
        await client.post(
            "/api/oss/upload/part?uploadId=u1&partNumber=1&path=x", headers=headers
        )

    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert raw_token not in logged
    assert raw_channel not in logged


def _oss_bytes(direction: OSSTransferDirection, kind: OSSTransferKind) -> float:
    val = REGISTRY.get_sample_value(
        "supernote_oss_transfer_bytes_total",
        {"direction": direction.value, "kind": kind.value},
    )
    assert val is not None
    return val


async def test_oss_transfer_bytes_metrics_all_paths(
    device_client: DeviceClient,
    test_note_path: Path,
    client: Client,
) -> None:
    """Verify supernote_oss_transfer_bytes_total across uploads, chunk merges, Range downloads, PNG, and PDF."""
    # Pre-seeded at >= 0.0 for all 5 valid (direction, kind) combinations
    expected_series = (
        (OSSTransferDirection.UPLOAD, OSSTransferKind.USER_BLOB),
        (OSSTransferDirection.UPLOAD, OSSTransferKind.USER_CHUNK),
        (OSSTransferDirection.DOWNLOAD, OSSTransferKind.USER_BLOB),
        (OSSTransferDirection.DOWNLOAD, OSSTransferKind.PNG_PREVIEW),
        (OSSTransferDirection.DOWNLOAD, OSSTransferKind.PDF_EXPORT),
    )
    baseline = {pair: _oss_bytes(*pair) for pair in expected_series}

    # Non-positive byte counts are ignored
    record_oss_transfer_bytes(
        direction=OSSTransferDirection.UPLOAD,
        kind=OSSTransferKind.USER_BLOB,
        byte_count=0,
    )
    record_oss_transfer_bytes(
        direction=OSSTransferDirection.UPLOAD,
        kind=OSSTransferKind.USER_BLOB,
        byte_count=-10,
    )
    assert {pair: _oss_bytes(*pair) for pair in expected_series} == baseline

    # Single-shot upload records exact payload size on (upload, user_blob)
    single_payload = b"0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    single_res = await device_client.upload_content(
        path="/metrics_single.txt",
        content=single_payload,
        equipment_no="SN_METRICS",
    )
    assert single_res.id is not None
    single_file_id = int(single_res.id)
    assert _oss_bytes(OSSTransferDirection.UPLOAD, OSSTransferKind.USER_BLOB) == (
        baseline[(OSSTransferDirection.UPLOAD, OSSTransferKind.USER_BLOB)]
        + len(single_payload)
    )
    assert (
        _oss_bytes(OSSTransferDirection.UPLOAD, OSSTransferKind.USER_CHUNK)
        == (baseline[(OSSTransferDirection.UPLOAD, OSSTransferKind.USER_CHUNK)])
    )

    # Multi-part chunk upload with implicit merge on final chunk counts each part once (no double-counting)
    before_chunk_upload = _oss_bytes(
        OSSTransferDirection.UPLOAD, OSSTransferKind.USER_CHUNK
    )
    before_blob_upload = _oss_bytes(
        OSSTransferDirection.UPLOAD, OSSTransferKind.USER_BLOB
    )
    before_blob_download = _oss_bytes(
        OSSTransferDirection.DOWNLOAD, OSSTransferKind.USER_BLOB
    )
    chunked_payload = b"X" * 2500  # 3 chunks: 1024 + 1024 + 452 = 2500 bytes
    await device_client.upload_content(
        path="/metrics_chunked.txt",
        content=chunked_payload,
        equipment_no="SN_METRICS",
        chunk_size=1024,
    )
    assert _oss_bytes(OSSTransferDirection.UPLOAD, OSSTransferKind.USER_CHUNK) == (
        before_chunk_upload + len(chunked_payload)
    )
    assert (
        _oss_bytes(OSSTransferDirection.UPLOAD, OSSTransferKind.USER_BLOB)
        == before_blob_upload
    )
    assert (
        _oss_bytes(OSSTransferDirection.DOWNLOAD, OSSTransferKind.USER_BLOB)
        == before_blob_download
    )

    # Full download records full blob length on (download, user_blob)
    download_info = await device_client.download_v3(single_file_id, "SN_METRICS")
    parsed_dl = urllib.parse.urlparse(download_info.url)
    rel_dl_url = f"{parsed_dl.path}?{parsed_dl.query}"

    resp_full = await client.get(rel_dl_url, headers={})
    assert resp_full.status == HTTPStatus.OK
    assert await resp_full.read() == single_payload
    assert _oss_bytes(OSSTransferDirection.DOWNLOAD, OSSTransferKind.USER_BLOB) == (
        before_blob_download + len(single_payload)
    )

    # HTTP 206 Range download records only the requested slice length (10 bytes), and 416 records 0 bytes
    before_range = _oss_bytes(OSSTransferDirection.DOWNLOAD, OSSTransferKind.USER_BLOB)
    resp_range = await client.get(rel_dl_url, headers={"Range": "bytes=10-19"})
    assert resp_range.status == HTTPStatus.PARTIAL_CONTENT
    range_body = await resp_range.read()
    assert len(range_body) == 10
    assert _oss_bytes(OSSTransferDirection.DOWNLOAD, OSSTransferKind.USER_BLOB) == (
        before_range + 10
    )

    resp_invalid_range = await client.get(
        rel_dl_url, headers={"Range": f"bytes={len(single_payload) + 100}-"}
    )
    assert resp_invalid_range.status == HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE
    assert _oss_bytes(OSSTransferDirection.DOWNLOAD, OSSTransferKind.USER_BLOB) == (
        before_range + 10
    )

    # PNG preview download and PDF export download record exact bytes on their respective kinds
    note_bytes = test_note_path.read_bytes()
    note_upload = await device_client.upload_content(
        path="/metrics_note.note",
        content=note_bytes,
        equipment_no="SN_METRICS",
    )
    assert note_upload.id is not None
    note_file_id = int(note_upload.id)

    before_png = _oss_bytes(OSSTransferDirection.DOWNLOAD, OSSTransferKind.PNG_PREVIEW)
    png_vo = await device_client.note_to_png(note_file_id)
    parsed_png = urllib.parse.urlparse(png_vo.png_page_vo_list[0].url)
    resp_png = await client.get(f"{parsed_png.path}?{parsed_png.query}", headers={})
    assert resp_png.status == HTTPStatus.OK
    png_body = await resp_png.read()
    assert len(png_body) > 0
    assert _oss_bytes(OSSTransferDirection.DOWNLOAD, OSSTransferKind.PNG_PREVIEW) == (
        before_png + len(png_body)
    )

    before_pdf = _oss_bytes(OSSTransferDirection.DOWNLOAD, OSSTransferKind.PDF_EXPORT)
    pdf_vo = await device_client.note_to_pdf(note_file_id)
    assert pdf_vo.url is not None
    parsed_pdf = urllib.parse.urlparse(pdf_vo.url)
    resp_pdf = await client.get(f"{parsed_pdf.path}?{parsed_pdf.query}", headers={})
    assert resp_pdf.status == HTTPStatus.OK
    pdf_body = await resp_pdf.read()
    assert len(pdf_body) > 0
    assert _oss_bytes(OSSTransferDirection.DOWNLOAD, OSSTransferKind.PDF_EXPORT) == (
        before_pdf + len(pdf_body)
    )

    metrics_resp = await client.get("/metrics", headers={})
    assert metrics_resp.status == HTTPStatus.OK
    metrics_text = await metrics_resp.text()
    assert "supernote_oss_transfer_bytes_total" in metrics_text
    assert "supernote_note_uploads_total" in metrics_text


def _relative_url(signed_url: str) -> str:
    parsed = urllib.parse.urlparse(signed_url)
    return f"{parsed.path}?{parsed.query}"


def _build_multipart_body(
    payload: bytes, filename: str, boundary: str = "----SupernoteTestBoundary"
) -> tuple[bytes, str]:
    body = (
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n"
        ).encode()
        + payload
        + f"\r\n--{boundary}--\r\n".encode()
    )
    return body, f"multipart/form-data; boundary={boundary}"


def _assert_no_temp_files(storage_root: Path) -> None:
    temp_dir = storage_root / "temp"
    if temp_dir.exists():
        assert list(temp_dir.glob("*.tmp")) == []


async def test_oss_upload_exact_declared_size_succeeds(
    device_client: DeviceClient,
    client: TestClient,
) -> None:
    """Multipart framing overhead does not trip the signed declared-size limit."""
    filename = "exact_size.txt"
    payload = b"A" * 100
    apply_vo = await device_client.upload_apply(
        file_name=filename, path=f"/{filename}", size=len(payload), equipment_no="TEST"
    )
    assert apply_vo.full_upload_url

    data = FormData()
    data.add_field("file", payload, filename=filename)
    resp = await client.post(_relative_url(apply_vo.full_upload_url), data=data)
    assert resp.status == HTTPStatus.OK
    vo = UploadFileVO.from_json(await resp.text())
    assert vo.success
    assert vo.md5 == hashlib.md5(payload).hexdigest()


async def test_oss_upload_oversized_declared_size_returns_413_and_cleans_temp(
    device_client: DeviceClient,
    client: TestClient,
    storage_root: Path,
) -> None:
    """Single-shot OSS upload exceeding declared size returns JSON 413 with no leftover temp/blob."""
    filename = "oversized_declared.txt"
    apply_vo = await device_client.upload_apply(
        file_name=filename, path=f"/{filename}", size=128, equipment_no="TEST"
    )
    assert apply_vo.full_upload_url and apply_vo.inner_name

    data = FormData()
    data.add_field("file", b"X" * 2048, filename=filename)
    resp = await client.post(_relative_url(apply_vo.full_upload_url), data=data)
    assert resp.status == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
    body = await resp.json()
    assert body["success"] is False
    assert body["errorCode"] == ErrorCode.PAYLOAD_TOO_LARGE.value
    assert "128" in body["errorMsg"]

    blob_storage = client.app[BLOB_STORAGE_KEY]
    assert not await blob_storage.exists(USER_DATA_BUCKET, apply_vo.inner_name)
    _assert_no_temp_files(storage_root)


async def test_oss_upload_oversized_raw_tcp_streams_413_without_socket_reset(
    device_client: DeviceClient,
    client: TestClient,
    storage_root: Path,
) -> None:
    """Streaming client without Expect: 100-continue reads JSON 413 without ECONNRESET."""
    filename = "raw_tcp_oversized.bin"
    apply_vo = await device_client.upload_apply(
        file_name=filename, path=f"/{filename}", size=128, equipment_no="TEST"
    )
    assert apply_vo.full_upload_url and apply_vo.inner_name

    body, content_type = _build_multipart_body(b"Z" * (64 * 1024), filename)
    rel_url = _relative_url(apply_vo.full_upload_url)
    headers = (
        f"POST {rel_url} HTTP/1.1\r\n"
        f"Host: {client.host}:{client.port}\r\n"
        f"Content-Type: {content_type}\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Connection: close\r\n"
        "\r\n"
    ).encode()

    reader, writer = await asyncio.open_connection(client.host, client.port)
    try:
        writer.write(headers)
        await writer.drain()
        for offset in range(0, len(body), 8192):
            writer.write(body[offset : offset + 8192])
            await writer.drain()
        raw_response = await asyncio.wait_for(reader.read(), timeout=5.0)
    finally:
        writer.close()
        await writer.wait_closed()

    head, _, raw_json = raw_response.partition(b"\r\n\r\n")
    status_line = head.split(b"\r\n", 1)[0]
    assert b"413" in status_line
    parsed = json.loads(raw_json.decode("utf-8"))
    assert parsed["success"] is False
    assert parsed["errorCode"] == ErrorCode.PAYLOAD_TOO_LARGE.value

    blob_storage = client.app[BLOB_STORAGE_KEY]
    assert not await blob_storage.exists(USER_DATA_BUCKET, apply_vo.inner_name)
    _assert_no_temp_files(storage_root)


async def test_oss_upload_chunked_encoding_and_hard_drain_ceiling(
    device_client: DeviceClient,
    client: TestClient,
    storage_root: Path,
) -> None:
    """Chunked uploads within drain budget return 413 cleanly; bodies over ceiling force close."""
    filename = "chunked_limit.bin"
    apply_within = await device_client.upload_apply(
        file_name=filename, path=f"/{filename}", size=0, equipment_no="TEST"
    )
    assert apply_within.full_upload_url and apply_within.inner_name

    body_within, ct_within = _build_multipart_body(b"B" * 1024, filename)

    async def _chunked_stream(data: bytes) -> AsyncIterator[bytes]:
        for offset in range(0, len(data), 256):
            yield data[offset : offset + 256]

    with (
        patch.object(constants, "MAX_UPLOAD_SIZE", 512),
        patch.object(constants, "MAX_UPLOAD_DRAIN_BYTES", 8192),
    ):
        resp_within = await client.post(
            _relative_url(apply_within.full_upload_url),
            data=_chunked_stream(body_within),
            headers={"Content-Type": ct_within},
        )
        assert resp_within.status == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
        assert resp_within.headers.get("Connection") != "close"
        parsed_within = await resp_within.json()
        assert parsed_within["success"] is False
        assert parsed_within["errorCode"] == ErrorCode.PAYLOAD_TOO_LARGE.value

    blob_storage = client.app[BLOB_STORAGE_KEY]
    assert not await blob_storage.exists(USER_DATA_BUCKET, apply_within.inner_name)
    _assert_no_temp_files(storage_root)

    # Abusive Content-Length above hard drain ceiling closes immediately with Connection: close
    apply_over = await device_client.upload_apply(
        file_name=filename, path=f"/{filename}", size=0, equipment_no="TEST"
    )
    assert apply_over.full_upload_url and apply_over.inner_name
    body_over, ct_over = _build_multipart_body(b"C" * 4096, filename)

    with (
        patch.object(constants, "MAX_UPLOAD_SIZE", 512),
        patch.object(constants, "MAX_UPLOAD_DRAIN_BYTES", 1024),
    ):
        resp_over = await client.post(
            _relative_url(apply_over.full_upload_url),
            data=body_over,
            headers={"Content-Type": ct_over},
        )
        assert resp_over.status == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
        assert resp_over.headers.get("Connection") == "close"
        parsed_over = await resp_over.json()
        assert parsed_over["success"] is False
        assert parsed_over["errorCode"] == ErrorCode.PAYLOAD_TOO_LARGE.value

    assert not await blob_storage.exists(USER_DATA_BUCKET, apply_over.inner_name)
    _assert_no_temp_files(storage_root)

    # Chunked upload (no Content-Length) exceeding hard drain ceiling stops draining and closes
    apply_chunked_over = await device_client.upload_apply(
        file_name=filename, path=f"/{filename}", size=0, equipment_no="TEST"
    )
    assert apply_chunked_over.full_upload_url and apply_chunked_over.inner_name
    body_chunked_over, ct_chunked_over = _build_multipart_body(
        b"D" * (32 * 1024), filename
    )

    with (
        patch.object(constants, "MAX_UPLOAD_SIZE", 512),
        patch.object(constants, "MAX_UPLOAD_DRAIN_BYTES", 1024),
    ):
        resp_chunked_over = await client.post(
            _relative_url(apply_chunked_over.full_upload_url),
            data=_chunked_stream(body_chunked_over),
            headers={"Content-Type": ct_chunked_over},
        )
        assert resp_chunked_over.status == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
        assert resp_chunked_over.headers.get("Connection") == "close"
        parsed_chunked_over = await resp_chunked_over.json()
        assert parsed_chunked_over["success"] is False
        assert parsed_chunked_over["errorCode"] == ErrorCode.PAYLOAD_TOO_LARGE.value

    assert not await blob_storage.exists(
        USER_DATA_BUCKET, apply_chunked_over.inner_name
    )
    _assert_no_temp_files(storage_root)


async def test_oss_upload_part_oversized_chunk_and_merge_cleanup(
    device_client: DeviceClient,
    client: TestClient,
    storage_root: Path,
) -> None:
    """Chunked OSS uploads reject oversized individual parts and oversized merged totals."""
    filename = "part_oversized.bin"
    blob_storage = client.app[BLOB_STORAGE_KEY]

    # Single chunk larger than declared upload size
    apply_single = await device_client.upload_apply(
        file_name=filename, path=f"/{filename}", size=100, equipment_no="TEST"
    )
    assert apply_single.part_upload_url and apply_single.inner_name
    data_big = FormData()
    data_big.add_field("file", b"P" * 256, filename=filename)
    resp_big = await client.post(
        _relative_url(apply_single.part_upload_url),
        data=data_big,
        params={"uploadId": "u_big", "partNumber": 1, "totalChunks": 1},
    )
    assert resp_big.status == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
    body_big = await resp_big.json()
    assert body_big["success"] is False
    assert body_big["errorCode"] == ErrorCode.PAYLOAD_TOO_LARGE.value
    assert not await blob_storage.exists(
        USER_DATA_BUCKET, get_file_chunk_path(apply_single.inner_name, 1)
    )
    assert not await blob_storage.exists(USER_DATA_BUCKET, apply_single.inner_name)
    _assert_no_temp_files(storage_root)

    # Two individually valid chunks whose combined size exceeds declared size
    apply_merge = await device_client.upload_apply(
        file_name=filename, path=f"/{filename}", size=100, equipment_no="TEST"
    )
    assert apply_merge.part_upload_url and apply_merge.inner_name
    part_url = _relative_url(apply_merge.part_upload_url)

    part1 = FormData()
    part1.add_field("file", b"1" * 70, filename=filename)
    resp1 = await client.post(
        part_url,
        data=part1,
        params={"uploadId": "u_merge", "partNumber": 1, "totalChunks": 2},
    )
    assert resp1.status == HTTPStatus.OK

    part2 = FormData()
    part2.add_field("file", b"2" * 70, filename=filename)
    resp2 = await client.post(
        part_url,
        data=part2,
        params={"uploadId": "u_merge", "partNumber": 2, "totalChunks": 2},
    )
    assert resp2.status == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
    body2 = await resp2.json()
    assert body2["success"] is False
    assert body2["errorCode"] == ErrorCode.PAYLOAD_TOO_LARGE.value

    assert not await blob_storage.exists(
        USER_DATA_BUCKET, get_file_chunk_path(apply_merge.inner_name, 1)
    )
    assert not await blob_storage.exists(
        USER_DATA_BUCKET, get_file_chunk_path(apply_merge.inner_name, 2)
    )
    assert not await blob_storage.exists(USER_DATA_BUCKET, apply_merge.inner_name)
    _assert_no_temp_files(storage_root)


async def test_middleware_converts_http_413_and_respects_drain_timeout(
    aiohttp_client: AiohttpClient,
) -> None:
    """error_handling_middleware returns JSON 413 for HTTPRequestEntityTooLarge and bounds drain time."""
    app = web.Application(middlewares=[error_handling_middleware])

    async def _raise_413(_request: web.Request) -> web.Response:
        raise web.HTTPRequestEntityTooLarge(max_size=100)

    app.router.add_post("/too-large", _raise_413)

    test_client: TestClient = await aiohttp_client(app)
    resp = await test_client.post("/too-large", data=b"x" * 200)
    assert resp.status == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
    body = await resp.json()
    assert body["success"] is False
    assert body["errorCode"] == ErrorCode.PAYLOAD_TOO_LARGE.value
    assert resp.headers.get("Connection") != "close"

    # Stalled chunked stream hits drain timeout and closes connection cleanly
    async def _stalled_stream() -> AsyncIterator[bytes]:
        yield b"x" * 64
        await asyncio.sleep(5.0)

    with patch.object(constants, "UPLOAD_DRAIN_TIMEOUT_SECONDS", 0.05):
        resp_timeout = await test_client.post("/too-large", data=_stalled_stream())
        assert resp_timeout.status == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
        assert resp_timeout.headers.get("Connection") == "close"
        timeout_body = await resp_timeout.json()
        assert timeout_body["success"] is False
        assert timeout_body["errorCode"] == ErrorCode.PAYLOAD_TOO_LARGE.value

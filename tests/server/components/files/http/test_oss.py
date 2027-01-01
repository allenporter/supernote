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
from aiohttp import FormData
from aiohttp.test_utils import TestClient
from prometheus_client import REGISTRY
from sqlalchemy import select

from supernote.client.client import Client
from supernote.client.device import DeviceClient
from supernote.client.exceptions import ApiException, ForbiddenException
from supernote.client.web import WebClient
from supernote.models.base import ErrorCode
from supernote.models.file_common import FileUploadApplyLocalVO
from supernote.models.system import FileChunkVO, UploadFileVO
from supernote.server import constants
from supernote.server.config import ServerConfig
from supernote.server.constants import USER_DATA_BUCKET
from supernote.server.db.models.user import UserDO
from supernote.server.db.session import DatabaseSessionManager
from supernote.server.keys import BLOB_STORAGE_KEY
from supernote.server.metrics import (
    OSSTransferDirection,
    OSSTransferKind,
    record_oss_transfer_bytes,
)
from supernote.server.utils.paths import get_file_chunk_path
from supernote.server.utils.url_signer import UrlSigner
from tests.fixtures.server import TEST_USERNAME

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


def _rel_url(signed_url: str) -> str:
    parsed = urllib.parse.urlparse(signed_url)
    return f"{parsed.path}?{parsed.query}"


def _multipart_bytes(payload: bytes, filename: str = "f.bin") -> tuple[bytes, str]:
    boundary = "----SupernoteTestBoundary"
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


def _assert_clean_temp(storage_root: Path) -> None:
    temp_dir = storage_root / "temp"
    assert not temp_dir.exists() or list(temp_dir.glob("*.tmp")) == []


async def _chunk_iter(data: bytes) -> AsyncIterator[bytes]:
    for offset in range(0, len(data), 256):
        yield data[offset : offset + 256]


@pytest.mark.parametrize(("declared_size", "max_upload"), [(100, None), (0, 512)])
async def test_oss_upload_exact_boundary_multipart_succeeds(
    device_client: DeviceClient,
    client: TestClient,
    declared_size: int,
    max_upload: int | None,
) -> None:
    """Multipart framing overhead does not falsely trip declared-size or MAX_UPLOAD_SIZE caps."""
    payload = b"A" * (declared_size or max_upload or 100)
    apply_vo = await device_client.upload_apply(
        file_name="exact.bin", path="/exact.bin", size=declared_size, equipment_no="T"
    )
    assert apply_vo.full_upload_url
    data = FormData()
    data.add_field("file", payload, filename="exact.bin")

    if max_upload is not None:
        with patch.object(constants, "MAX_UPLOAD_SIZE", max_upload):
            resp = await client.post(_rel_url(apply_vo.full_upload_url), data=data)
    else:
        resp = await client.post(_rel_url(apply_vo.full_upload_url), data=data)
    assert resp.status == HTTPStatus.OK
    assert (
        UploadFileVO.from_json(await resp.text()).md5
        == hashlib.md5(payload).hexdigest()
    )


@pytest.mark.parametrize("via_web", [False, True])
async def test_oss_upload_oversized_declared_size_returns_413_and_cleans_temp(
    authenticated_client: Client,
    device_client: DeviceClient,
    client: TestClient,
    storage_root: Path,
    via_web: bool,
) -> None:
    """Single-shot uploads exceeding device or web declared size return JSON 413 with clean temp."""
    if via_web:
        apply_vo = await WebClient(authenticated_client).upload_apply(
            0, "big.bin", 128, hashlib.md5(b"x" * 128).hexdigest()
        )
    else:
        apply_vo = await device_client.upload_apply("big.bin", "/big.bin", 128, "T")
    assert apply_vo.full_upload_url and apply_vo.inner_name

    data = FormData()
    data.add_field("file", b"X" * 2048, filename="big.bin")
    resp = await client.post(_rel_url(apply_vo.full_upload_url), data=data)
    assert resp.status == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
    assert await resp.json() == {
        "success": False,
        "errorCode": ErrorCode.PAYLOAD_TOO_LARGE.value,
        "errorMsg": "Upload exceeds maximum allowed size of 128 bytes.",
    }
    assert not await client.app[BLOB_STORAGE_KEY].exists(
        USER_DATA_BUCKET, apply_vo.inner_name
    )
    _assert_clean_temp(storage_root)


@pytest.mark.parametrize("above_ceiling", [False, True])
async def test_oss_upload_oversized_raw_tcp_drain_vs_hard_ceiling(
    device_client: DeviceClient,
    client: TestClient,
    storage_root: Path,
    above_ceiling: bool,
) -> None:
    """Raw TCP clients without Expect: 100-continue get JSON 413 without resets; abusive bodies close immediately."""
    apply_vo = await device_client.upload_apply("tcp.bin", "/tcp.bin", 128, "T")
    assert apply_vo.full_upload_url and apply_vo.inner_name
    body, content_type = _multipart_bytes(b"Z" * (64 * 1024), "tcp.bin")
    content_length = 10 * 1024 * 1024 if above_ceiling else len(body)
    headers = (
        f"POST {_rel_url(apply_vo.full_upload_url)} HTTP/1.1\r\n"
        f"Host: {client.host}:{client.port}\r\n"
        f"Content-Type: {content_type}\r\n"
        f"Content-Length: {content_length}\r\n"
        "Connection: close\r\n\r\n"
    ).encode()

    drain_cap = 1024 if above_ceiling else constants.MAX_UPLOAD_DRAIN_BYTES
    with patch.object(constants, "MAX_UPLOAD_DRAIN_BYTES", drain_cap):
        reader, writer = await asyncio.open_connection(client.host, client.port)
        try:
            writer.write(headers)
            await writer.drain()
            if not above_ceiling:
                for offset in range(0, len(body), 8192):
                    writer.write(body[offset : offset + 8192])
                    await writer.drain()
            raw_resp = await asyncio.wait_for(reader.read(), timeout=5.0)
        finally:
            writer.close()
            await writer.wait_closed()

    head, _, raw_json = raw_resp.partition(b"\r\n\r\n")
    assert b"413" in head.split(b"\r\n", 1)[0]
    if above_ceiling:
        assert b"Connection: close" in head
    assert (
        json.loads(raw_json.decode("utf-8"))["errorCode"]
        == ErrorCode.PAYLOAD_TOO_LARGE.value
    )
    assert not await client.app[BLOB_STORAGE_KEY].exists(
        USER_DATA_BUCKET, apply_vo.inner_name
    )
    _assert_clean_temp(storage_root)


@pytest.mark.parametrize(
    ("payload_size", "drain_cap", "expect_close"),
    [(1024, 8192, False), (32 * 1024, 1024, True)],
)
async def test_oss_upload_chunked_encoding_drain_and_ceiling(
    device_client: DeviceClient,
    client: TestClient,
    storage_root: Path,
    payload_size: int,
    drain_cap: int,
    expect_close: bool,
) -> None:
    """Chunked-encoding uploads exceeding MAX_UPLOAD_SIZE drain cleanly within budget or close over ceiling."""
    apply_vo = await device_client.upload_apply("c.bin", "/c.bin", 0, "T")
    assert apply_vo.full_upload_url and apply_vo.inner_name
    body, content_type = _multipart_bytes(b"B" * payload_size, "c.bin")

    with (
        patch.object(constants, "MAX_UPLOAD_SIZE", 512),
        patch.object(constants, "MAX_UPLOAD_DRAIN_BYTES", drain_cap),
    ):
        resp = await client.post(
            _rel_url(apply_vo.full_upload_url),
            data=_chunk_iter(body),
            headers={"Content-Type": content_type},
        )
    assert resp.status == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
    assert (resp.headers.get("Connection") == "close") is expect_close
    assert (await resp.json())["errorCode"] == ErrorCode.PAYLOAD_TOO_LARGE.value
    assert not await client.app[BLOB_STORAGE_KEY].exists(
        USER_DATA_BUCKET, apply_vo.inner_name
    )
    _assert_clean_temp(storage_root)


@pytest.mark.parametrize(
    ("part_number", "total_chunks"),
    [(0, 1), (-1, 2), (3, 2), (1, constants.MAX_UPLOAD_PARTS + 1)],
)
async def test_oss_upload_part_rejects_invalid_part_bounds(
    device_client: DeviceClient,
    client: TestClient,
    part_number: int,
    total_chunks: int,
) -> None:
    """Invalid partNumber / totalChunks query params return 400 without writing chunks."""
    apply_vo = await device_client.upload_apply("p.bin", "/p.bin", 100, "T")
    assert apply_vo.part_upload_url and apply_vo.inner_name
    data = FormData()
    data.add_field("file", b"abc", filename="p.bin")
    resp = await client.post(
        _rel_url(apply_vo.part_upload_url),
        data=data,
        params={
            "uploadId": "u",
            "partNumber": part_number,
            "totalChunks": total_chunks,
        },
    )
    assert resp.status == HTTPStatus.BAD_REQUEST


async def test_oss_upload_part_oversized_chunk_and_merge_cleanup(
    device_client: DeviceClient,
    client: TestClient,
    storage_root: Path,
) -> None:
    """Chunked OSS uploads reject oversized parts and oversized merged totals, cleaning temp and chunk files."""
    blob_storage = client.app[BLOB_STORAGE_KEY]

    # Single oversized chunk
    apply1 = await device_client.upload_apply("p.bin", "/p.bin", 100, "T")
    assert apply1.part_upload_url and apply1.inner_name
    big = FormData()
    big.add_field("file", b"P" * 256, filename="p.bin")
    resp_big = await client.post(
        _rel_url(apply1.part_upload_url),
        data=big,
        params={"uploadId": "u1", "partNumber": 1, "totalChunks": 1},
    )
    assert resp_big.status == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
    assert not await blob_storage.exists(
        USER_DATA_BUCKET, get_file_chunk_path(apply1.inner_name, 1)
    )

    # Two valid parts whose merged total exceeds declared size
    apply2 = await device_client.upload_apply("m.bin", "/m.bin", 100, "T")
    assert apply2.part_upload_url and apply2.inner_name
    for part_no in (1, 2):
        part = FormData()
        part.add_field("file", b"1" * 70, filename="m.bin")
        resp = await client.post(
            _rel_url(apply2.part_upload_url),
            data=part,
            params={"uploadId": "u2", "partNumber": part_no, "totalChunks": 2},
        )
        expected = (
            HTTPStatus.OK if part_no == 1 else HTTPStatus.REQUEST_ENTITY_TOO_LARGE
        )
        assert resp.status == expected

    for key in (
        get_file_chunk_path(apply2.inner_name, 1),
        get_file_chunk_path(apply2.inner_name, 2),
        apply2.inner_name,
    ):
        assert not await blob_storage.exists(USER_DATA_BUCKET, key)
    _assert_clean_temp(storage_root)


async def test_oss_upload_zero_declared_size_enforces_user_quota(
    device_client: DeviceClient,
    client: TestClient,
    session_manager: DatabaseSessionManager,
    storage_root: Path,
) -> None:
    """Declaring size=0 at upload_apply still caps OSS streaming at remaining quota headroom."""
    async with session_manager.session() as session:
        user = (
            await session.execute(select(UserDO).where(UserDO.email == TEST_USERNAME))
        ).scalar_one()
        user.total_capacity = "500"
        await session.commit()

    await device_client.upload_content("/used.txt", b"a" * 300, equipment_no="T")

    # Remaining quota is 200 bytes -> streaming 300 bytes with size=0 returns 413
    apply_over = await device_client.upload_apply("over.bin", "/over.bin", 0, "T")
    assert apply_over.full_upload_url and apply_over.inner_name
    over = FormData()
    over.add_field("file", b"b" * 300, filename="over.bin")
    resp_over = await client.post(_rel_url(apply_over.full_upload_url), data=over)
    assert resp_over.status == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
    assert not await client.app[BLOB_STORAGE_KEY].exists(
        USER_DATA_BUCKET, apply_over.inner_name
    )

    # Fill remaining 200 bytes (quota 100% full): empty upload succeeds, 1-byte upload fails 413
    await device_client.upload_content("/fill.txt", b"c" * 200, equipment_no="T")
    for payload, expected in (
        (b"", HTTPStatus.OK),
        (b"x", HTTPStatus.REQUEST_ENTITY_TOO_LARGE),
    ):
        apply_vo = await device_client.upload_apply("z.bin", "/z.bin", 0, "T")
        assert apply_vo.full_upload_url
        data = FormData()
        data.add_field("file", payload, filename="z.bin")
        resp = await client.post(_rel_url(apply_vo.full_upload_url), data=data)
        assert resp.status == expected
    _assert_clean_temp(storage_root)


async def test_oss_upload_part_enforces_cumulative_cap_on_intermediate_chunks(
    device_client: DeviceClient,
    client: TestClient,
    storage_root: Path,
) -> None:
    """Intermediate chunks cannot amplify disk usage beyond max_bytes before the final chunk."""
    blob_storage = client.app[BLOB_STORAGE_KEY]
    apply_vo = await device_client.upload_apply("cum.bin", "/cum.bin", 100, "T")
    assert apply_vo.part_upload_url and apply_vo.inner_name
    part_url = _rel_url(apply_vo.part_upload_url)

    p1 = FormData()
    p1.add_field("file", b"1" * 70, filename="cum.bin")
    assert (
        await client.post(
            part_url,
            data=p1,
            params={"uploadId": "u", "partNumber": 1, "totalChunks": 3},
        )
    ).status == HTTPStatus.OK

    # Part 2 of 3 exceeds remaining 30-byte budget and is rejected before writing .part.2
    p2 = FormData()
    p2.add_field("file", b"2" * 70, filename="cum.bin")
    assert (
        await client.post(
            part_url,
            data=p2,
            params={"uploadId": "u", "partNumber": 2, "totalChunks": 3},
        )
    ).status == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
    assert not await blob_storage.exists(
        USER_DATA_BUCKET, get_file_chunk_path(apply_vo.inner_name, 2)
    )
    _assert_clean_temp(storage_root)

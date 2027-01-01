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


async def _chunked_stream(data: bytes, chunk_size: int = 256) -> AsyncIterator[bytes]:
    for offset in range(0, len(data), chunk_size):
        yield data[offset : offset + chunk_size]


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


async def test_oss_upload_exact_max_upload_size_multipart_succeeds(
    device_client: DeviceClient,
    client: TestClient,
) -> None:
    """A valid file matching MAX_UPLOAD_SIZE succeeds despite multipart framing headers."""
    filename = "exact_max.bin"
    payload = b"M" * 512
    apply_vo = await device_client.upload_apply(
        file_name=filename, path=f"/{filename}", size=0, equipment_no="TEST"
    )
    assert apply_vo.full_upload_url

    data = FormData()
    data.add_field("file", payload, filename=filename)
    with patch.object(constants, "MAX_UPLOAD_SIZE", 512):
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
    assert await resp.json() == {
        "success": False,
        "errorCode": ErrorCode.PAYLOAD_TOO_LARGE.value,
        "errorMsg": "Upload exceeds maximum allowed size of 128 bytes.",
    }

    blob_storage = client.app[BLOB_STORAGE_KEY]
    assert not await blob_storage.exists(USER_DATA_BUCKET, apply_vo.inner_name)
    _assert_no_temp_files(storage_root)


async def test_oss_upload_web_apply_enforces_declared_size(
    authenticated_client: Client,
    client: TestClient,
    storage_root: Path,
) -> None:
    """Web upload_apply signs max_bytes so oversized binary uploads fail with JSON 413."""
    web_client = WebClient(authenticated_client)
    filename = "web_declared.bin"
    apply_vo = await web_client.upload_apply(
        directory_id=0,
        file_name=filename,
        size=128,
        md5=hashlib.md5(b"x" * 128).hexdigest(),
    )
    assert apply_vo.full_upload_url and apply_vo.inner_name

    data = FormData()
    data.add_field("file", b"W" * 512, filename=filename)
    resp = await client.post(_relative_url(apply_vo.full_upload_url), data=data)
    assert resp.status == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
    assert await resp.json() == {
        "success": False,
        "errorCode": ErrorCode.PAYLOAD_TOO_LARGE.value,
        "errorMsg": "Upload exceeds maximum allowed size of 128 bytes.",
    }

    blob_storage = client.app[BLOB_STORAGE_KEY]
    assert not await blob_storage.exists(USER_DATA_BUCKET, apply_vo.inner_name)
    _assert_no_temp_files(storage_root)


async def test_oss_upload_zero_declared_size_still_enforces_user_quota(
    device_client: DeviceClient,
    client: TestClient,
    session_manager: DatabaseSessionManager,
    storage_root: Path,
) -> None:
    """Declaring size=0 at upload_apply cannot bypass user storage quota during OSS streaming."""
    async with session_manager.session() as session:
        user = (
            await session.execute(select(UserDO).where(UserDO.email == TEST_USERNAME))
        ).scalar_one()
        user.total_capacity = "500"
        await session.commit()

    await device_client.upload_content(
        path="/existing.txt", content=b"a" * 300, equipment_no="TEST"
    )

    apply_vo = await device_client.upload_apply(
        file_name="sneaky.bin", path="/sneaky.bin", size=0, equipment_no="TEST"
    )
    assert apply_vo.full_upload_url and apply_vo.inner_name

    # Remaining quota headroom is 200 bytes; streaming 300 bytes is rejected with 413
    data = FormData()
    data.add_field("file", b"b" * 300, filename="sneaky.bin")
    resp = await client.post(_relative_url(apply_vo.full_upload_url), data=data)
    assert resp.status == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
    assert await resp.json() == {
        "success": False,
        "errorCode": ErrorCode.PAYLOAD_TOO_LARGE.value,
        "errorMsg": "Upload exceeds maximum allowed size of 200 bytes.",
    }

    blob_storage = client.app[BLOB_STORAGE_KEY]
    assert not await blob_storage.exists(USER_DATA_BUCKET, apply_vo.inner_name)
    _assert_no_temp_files(storage_root)


async def test_oss_upload_zero_headroom_allows_empty_file_and_rejects_nonzero(
    device_client: DeviceClient,
    client: TestClient,
    session_manager: DatabaseSessionManager,
) -> None:
    """When quota is 100% full, size=0 signs max_bytes=0 allowing empty files but blocking >0 bytes."""
    async with session_manager.session() as session:
        user = (
            await session.execute(select(UserDO).where(UserDO.email == TEST_USERNAME))
        ).scalar_one()
        user.total_capacity = "200"
        await session.commit()

    await device_client.upload_content(
        path="/fill.txt", content=b"f" * 200, equipment_no="TEST"
    )

    apply_empty = await device_client.upload_apply(
        file_name="empty.txt", path="/empty.txt", size=0, equipment_no="TEST"
    )
    assert apply_empty.full_upload_url
    empty_data = FormData()
    empty_data.add_field("file", b"", filename="empty.txt")
    resp_empty = await client.post(
        _relative_url(apply_empty.full_upload_url), data=empty_data
    )
    assert resp_empty.status == HTTPStatus.OK

    apply_nonzero = await device_client.upload_apply(
        file_name="one_byte.txt", path="/one_byte.txt", size=0, equipment_no="TEST"
    )
    assert apply_nonzero.full_upload_url
    nonzero_data = FormData()
    nonzero_data.add_field("file", b"1", filename="one_byte.txt")
    resp_nonzero = await client.post(
        _relative_url(apply_nonzero.full_upload_url), data=nonzero_data
    )
    assert resp_nonzero.status == HTTPStatus.REQUEST_ENTITY_TOO_LARGE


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
    assert b"413" in head.split(b"\r\n", 1)[0]
    assert json.loads(raw_json.decode("utf-8")) == {
        "success": False,
        "errorCode": ErrorCode.PAYLOAD_TOO_LARGE.value,
        "errorMsg": "Upload exceeds maximum allowed size of 128 bytes.",
    }

    blob_storage = client.app[BLOB_STORAGE_KEY]
    assert not await blob_storage.exists(USER_DATA_BUCKET, apply_vo.inner_name)
    _assert_no_temp_files(storage_root)


async def test_oss_upload_raw_tcp_above_hard_ceiling_closes_without_draining_body(
    device_client: DeviceClient,
    client: TestClient,
    storage_root: Path,
) -> None:
    """Abusive Content-Length above hard drain ceiling returns JSON 413 and closes before receiving body."""
    filename = "raw_tcp_ceiling.bin"
    apply_vo = await device_client.upload_apply(
        file_name=filename, path=f"/{filename}", size=128, equipment_no="TEST"
    )
    assert apply_vo.full_upload_url and apply_vo.inner_name

    declared_length = 10 * 1024 * 1024  # 10 MiB, far above patched 1 KiB ceiling
    rel_url = _relative_url(apply_vo.full_upload_url)
    headers = (
        f"POST {rel_url} HTTP/1.1\r\n"
        f"Host: {client.host}:{client.port}\r\n"
        "Content-Type: multipart/form-data; boundary=----SupernoteTestBoundary\r\n"
        f"Content-Length: {declared_length}\r\n"
        "\r\n"
    ).encode()

    with patch.object(constants, "MAX_UPLOAD_DRAIN_BYTES", 1024):
        reader, writer = await asyncio.open_connection(client.host, client.port)
        try:
            # Send only headers without transmitting the 10 MiB body; server must respond and close immediately
            writer.write(headers)
            await writer.drain()
            raw_response = await asyncio.wait_for(reader.read(), timeout=2.0)
        finally:
            writer.close()
            await writer.wait_closed()

    head, _, raw_json = raw_response.partition(b"\r\n\r\n")
    assert b"413" in head.split(b"\r\n", 1)[0]
    assert b"Connection: close" in head
    assert json.loads(raw_json.decode("utf-8")) == {
        "success": False,
        "errorCode": ErrorCode.PAYLOAD_TOO_LARGE.value,
        "errorMsg": "Upload exceeds maximum allowed size of 128 bytes.",
    }

    blob_storage = client.app[BLOB_STORAGE_KEY]
    assert not await blob_storage.exists(USER_DATA_BUCKET, apply_vo.inner_name)
    _assert_no_temp_files(storage_root)


async def test_oss_upload_chunked_encoding_within_drain_threshold_returns_413(
    device_client: DeviceClient,
    client: TestClient,
    storage_root: Path,
) -> None:
    """Chunked-encoding upload exceeding MAX_UPLOAD_SIZE within drain budget drains cleanly to 413."""
    filename = "chunked_within.bin"
    apply_vo = await device_client.upload_apply(
        file_name=filename, path=f"/{filename}", size=0, equipment_no="TEST"
    )
    assert apply_vo.full_upload_url and apply_vo.inner_name
    body, content_type = _build_multipart_body(b"B" * 1024, filename)

    with (
        patch.object(constants, "MAX_UPLOAD_SIZE", 512),
        patch.object(constants, "MAX_UPLOAD_DRAIN_BYTES", 8192),
    ):
        resp = await client.post(
            _relative_url(apply_vo.full_upload_url),
            data=_chunked_stream(body),
            headers={"Content-Type": content_type},
        )
        assert resp.status == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
        assert resp.headers.get("Connection") != "close"
        assert await resp.json() == {
            "success": False,
            "errorCode": ErrorCode.PAYLOAD_TOO_LARGE.value,
            "errorMsg": "Upload exceeds maximum allowed size of 512 bytes.",
        }

    blob_storage = client.app[BLOB_STORAGE_KEY]
    assert not await blob_storage.exists(USER_DATA_BUCKET, apply_vo.inner_name)
    _assert_no_temp_files(storage_root)


async def test_oss_upload_content_length_above_hard_ceiling_forces_close(
    device_client: DeviceClient,
    client: TestClient,
    storage_root: Path,
) -> None:
    """Oversized Content-Length exceeding hard drain ceiling returns JSON 413 with Connection: close."""
    filename = "content_length_over.bin"
    apply_vo = await device_client.upload_apply(
        file_name=filename, path=f"/{filename}", size=0, equipment_no="TEST"
    )
    assert apply_vo.full_upload_url and apply_vo.inner_name
    # Exceeds MAX_UPLOAD_SIZE (512) + 64 KiB multipart overhead so Content-Length pre-check rejects upfront
    body, content_type = _build_multipart_body(b"C" * (70 * 1024), filename)

    with (
        patch.object(constants, "MAX_UPLOAD_SIZE", 512),
        patch.object(constants, "MAX_UPLOAD_DRAIN_BYTES", 1024),
    ):
        resp = await client.post(
            _relative_url(apply_vo.full_upload_url),
            data=body,
            headers={"Content-Type": content_type},
        )
        assert resp.status == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
        assert resp.headers.get("Connection") == "close"
        assert await resp.json() == {
            "success": False,
            "errorCode": ErrorCode.PAYLOAD_TOO_LARGE.value,
            "errorMsg": "Upload exceeds maximum allowed size of 512 bytes.",
        }

    blob_storage = client.app[BLOB_STORAGE_KEY]
    assert not await blob_storage.exists(USER_DATA_BUCKET, apply_vo.inner_name)
    _assert_no_temp_files(storage_root)


async def test_oss_upload_chunked_encoding_above_hard_ceiling_forces_close(
    device_client: DeviceClient,
    client: TestClient,
    storage_root: Path,
) -> None:
    """Chunked-encoding upload exceeding hard drain ceiling stops draining and closes."""
    filename = "chunked_over.bin"
    apply_vo = await device_client.upload_apply(
        file_name=filename, path=f"/{filename}", size=0, equipment_no="TEST"
    )
    assert apply_vo.full_upload_url and apply_vo.inner_name
    body, content_type = _build_multipart_body(b"D" * (32 * 1024), filename)

    with (
        patch.object(constants, "MAX_UPLOAD_SIZE", 512),
        patch.object(constants, "MAX_UPLOAD_DRAIN_BYTES", 1024),
    ):
        resp = await client.post(
            _relative_url(apply_vo.full_upload_url),
            data=_chunked_stream(body),
            headers={"Content-Type": content_type},
        )
        assert resp.status == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
        assert resp.headers.get("Connection") == "close"
        assert await resp.json() == {
            "success": False,
            "errorCode": ErrorCode.PAYLOAD_TOO_LARGE.value,
            "errorMsg": "Upload exceeds maximum allowed size of 512 bytes.",
        }

    blob_storage = client.app[BLOB_STORAGE_KEY]
    assert not await blob_storage.exists(USER_DATA_BUCKET, apply_vo.inner_name)
    _assert_no_temp_files(storage_root)


@pytest.mark.parametrize(
    ("part_number", "total_chunks"),
    [
        (0, 1),
        (-1, 2),
        (1, 0),
        (3, 2),
        (1, constants.MAX_UPLOAD_PARTS + 1),
    ],
)
async def test_oss_upload_part_rejects_invalid_part_and_total_chunks(
    device_client: DeviceClient,
    client: TestClient,
    part_number: int,
    total_chunks: int,
) -> None:
    """Chunked upload endpoint rejects out-of-range partNumber or totalChunks with 400."""
    apply_vo = await device_client.upload_apply(
        file_name="bad_part.bin", path="/bad_part.bin", size=100, equipment_no="TEST"
    )
    assert apply_vo.part_upload_url and apply_vo.inner_name

    data = FormData()
    data.add_field("file", b"abc", filename="bad_part.bin")
    resp = await client.post(
        _relative_url(apply_vo.part_upload_url),
        data=data,
        params={
            "uploadId": "u_bad",
            "partNumber": part_number,
            "totalChunks": total_chunks,
        },
    )
    assert resp.status == HTTPStatus.BAD_REQUEST
    blob_storage = client.app[BLOB_STORAGE_KEY]
    assert not await blob_storage.exists(
        USER_DATA_BUCKET, get_file_chunk_path(apply_vo.inner_name, part_number)
    )


async def test_oss_upload_part_oversized_single_chunk_cleans_temp(
    device_client: DeviceClient,
    client: TestClient,
    storage_root: Path,
) -> None:
    """Single chunk exceeding declared upload size returns JSON 413 with no leftover temp/chunk."""
    filename = "part_single_oversized.bin"
    apply_vo = await device_client.upload_apply(
        file_name=filename, path=f"/{filename}", size=100, equipment_no="TEST"
    )
    assert apply_vo.part_upload_url and apply_vo.inner_name

    data = FormData()
    data.add_field("file", b"P" * 256, filename=filename)
    resp = await client.post(
        _relative_url(apply_vo.part_upload_url),
        data=data,
        params={"uploadId": "u_big", "partNumber": 1, "totalChunks": 1},
    )
    assert resp.status == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
    assert await resp.json() == {
        "success": False,
        "errorCode": ErrorCode.PAYLOAD_TOO_LARGE.value,
        "errorMsg": "Upload exceeds maximum allowed size of 100 bytes.",
    }

    blob_storage = client.app[BLOB_STORAGE_KEY]
    assert not await blob_storage.exists(
        USER_DATA_BUCKET, get_file_chunk_path(apply_vo.inner_name, 1)
    )
    assert not await blob_storage.exists(USER_DATA_BUCKET, apply_vo.inner_name)
    _assert_no_temp_files(storage_root)


async def test_oss_upload_part_cumulative_chunks_exceeding_limit_rejected_before_merge(
    device_client: DeviceClient,
    client: TestClient,
    storage_root: Path,
) -> None:
    """Cumulative chunk bytes are enforced on every part, blocking intermediate disk amplification."""
    filename = "part_cumulative.bin"
    apply_vo = await device_client.upload_apply(
        file_name=filename, path=f"/{filename}", size=100, equipment_no="TEST"
    )
    assert apply_vo.part_upload_url and apply_vo.inner_name
    part_url = _relative_url(apply_vo.part_upload_url)
    blob_storage = client.app[BLOB_STORAGE_KEY]

    part1 = FormData()
    part1.add_field("file", b"1" * 70, filename=filename)
    resp1 = await client.post(
        part_url,
        data=part1,
        params={"uploadId": "u_cum", "partNumber": 1, "totalChunks": 3},
    )
    assert resp1.status == HTTPStatus.OK

    # Intermediate part 2 of 3 exceeding remaining 30-byte budget is rejected immediately
    part2 = FormData()
    part2.add_field("file", b"2" * 70, filename=filename)
    resp2 = await client.post(
        part_url,
        data=part2,
        params={"uploadId": "u_cum", "partNumber": 2, "totalChunks": 3},
    )
    assert resp2.status == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
    assert not await blob_storage.exists(
        USER_DATA_BUCKET, get_file_chunk_path(apply_vo.inner_name, 2)
    )

    # Final part 3 of 3 exceeding remaining budget rejects and cleans up earlier part.1
    part3 = FormData()
    part3.add_field("file", b"3" * 70, filename=filename)
    resp3 = await client.post(
        part_url,
        data=part3,
        params={"uploadId": "u_cum", "partNumber": 3, "totalChunks": 3},
    )
    assert resp3.status == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
    assert not await blob_storage.exists(
        USER_DATA_BUCKET, get_file_chunk_path(apply_vo.inner_name, 1)
    )
    assert not await blob_storage.exists(
        USER_DATA_BUCKET, get_file_chunk_path(apply_vo.inner_name, 3)
    )
    assert not await blob_storage.exists(USER_DATA_BUCKET, apply_vo.inner_name)
    _assert_no_temp_files(storage_root)


async def test_oss_upload_part_merge_guard_cleans_chunks_on_parallel_overflow(
    device_client: DeviceClient,
    client: TestClient,
    storage_root: Path,
) -> None:
    """Implicit merge enforces max_bytes and deletes all chunks if parallel parts overflow."""
    filename = "part_parallel_merge.bin"
    apply_vo = await device_client.upload_apply(
        file_name=filename, path=f"/{filename}", size=100, equipment_no="TEST"
    )
    assert apply_vo.part_upload_url and apply_vo.inner_name
    blob_storage = client.app[BLOB_STORAGE_KEY]

    # Pre-seed an oversized part.1 and simulate a racing list_chunk_sizes snapshot of {}
    await blob_storage.put(
        USER_DATA_BUCKET, get_file_chunk_path(apply_vo.inner_name, 1), b"1" * 70
    )
    part2 = FormData()
    part2.add_field("file", b"2" * 70, filename=filename)
    with patch.object(blob_storage, "list_chunk_sizes", return_value={}):
        resp = await client.post(
            _relative_url(apply_vo.part_upload_url),
            data=part2,
            params={"uploadId": "u_race", "partNumber": 2, "totalChunks": 2},
        )

    assert resp.status == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
    assert await resp.json() == {
        "success": False,
        "errorCode": ErrorCode.PAYLOAD_TOO_LARGE.value,
        "errorMsg": "Upload exceeds maximum allowed size of 100 bytes.",
    }
    assert not await blob_storage.exists(
        USER_DATA_BUCKET, get_file_chunk_path(apply_vo.inner_name, 1)
    )
    assert not await blob_storage.exists(
        USER_DATA_BUCKET, get_file_chunk_path(apply_vo.inner_name, 2)
    )
    assert not await blob_storage.exists(USER_DATA_BUCKET, apply_vo.inner_name)
    _assert_no_temp_files(storage_root)

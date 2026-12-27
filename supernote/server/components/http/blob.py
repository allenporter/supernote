"""Shared HTTP helpers for signed URL verification and Range-capable blob streaming.

Re-exported from `supernote.server.components.http` so every `http` platform
component (`files`, `conversion`, `note_metadata`, `summary`) can verify
`UrlSigner` requests and stream blobs from `BlobStorage` without coupling to
the `files` component.
"""

from __future__ import annotations

import mimetypes
from http import HTTPStatus

from aiohttp import web

from supernote.models.base import create_error_response
from supernote.server.exceptions import AccessDenied
from supernote.server.keys import URL_SIGNER_KEY
from supernote.server.metrics import (
    OSSTransferDirection,
    OSSTransferKind,
    record_oss_transfer_bytes,
)
from supernote.server.services.blob import BlobStorage
from supernote.server.utils.url_signer import UrlSigner

__all__ = [
    "stream_blob_response",
    "verify_signed_user",
]

_SAFE_INLINE_MIME_TYPES = frozenset(
    {
        "application/pdf",
        "application/json",
        "image/png",
        "image/jpeg",
        "image/gif",
        "image/webp",
        "image/bmp",
        "text/plain",
        "text/markdown",
        "text/csv",
    }
)


def _build_download_headers(
    file_name: str,
    file_size: int,
    start: int,
    end: int,
    *,
    is_range: bool,
    inline: bool,
) -> dict[str, str]:
    """Build HTTP response headers for a signed blob download."""
    content_length = end - start + 1
    guessed_type, _ = mimetypes.guess_type(file_name)
    content_type = guessed_type or "application/octet-stream"

    is_safe_inline_type = content_type in _SAFE_INLINE_MIME_TYPES
    is_inline = inline and is_safe_inline_type
    disposition_type = "inline" if is_inline else "attachment"
    frame_ancestors = "'self'" if is_inline else "'none'"
    safe_file_name = (
        file_name.replace("\r", "")
        .replace("\n", "")
        .replace("\\", "\\\\")
        .replace('"', '\\"')
    )

    headers = {
        "Content-Type": content_type,
        "Content-Disposition": f'{disposition_type}; filename="{safe_file_name}"',
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "SAMEORIGIN" if is_inline else "DENY",
        "Content-Security-Policy": (
            "default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline'; "
            f"frame-ancestors {frame_ancestors}; sandbox"
        ),
        "Content-Length": str(content_length),
        "Accept-Ranges": "bytes",
    }
    if is_range:
        headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"
    return headers


async def verify_signed_user(
    request: web.Request,
    *,
    consume: bool = False,
    signed_query_keys: tuple[str, ...] = (),
) -> str:
    """Verify a signed URL and return the signed user email."""
    # TODO: Embed and verify numeric `user_id` instead of user email in UrlSigner
    # tokens to avoid leaking email in signed query params and extra DB lookups.
    url_signer: UrlSigner = request.app[URL_SIGNER_KEY]
    payload = await url_signer.verify(
        request.path_qs, consume=consume, signed_query_keys=signed_query_keys
    )
    user_email = payload.get("user")
    if not user_email:
        raise AccessDenied("Missing user identity in signature")
    return str(user_email)


async def stream_blob_response(
    request: web.Request,
    blob_storage: BlobStorage,
    bucket: str,
    storage_key: str,
    file_name: str,
    file_size: int,
    *,
    kind: OSSTransferKind,
) -> web.StreamResponse:
    """Stream a blob from storage with HTTP Range and Content-Disposition support."""
    range_header = request.headers.get("Range")

    start = 0
    end = file_size - 1

    if range_header:
        # Simplistic Range parsing: bytes=start-end
        try:
            unit, ranges = range_header.split("=")
            if unit == "bytes":
                r = ranges.split("-")
                if r[0]:
                    start = int(r[0])
                if len(r) > 1 and r[1]:
                    end = int(r[1])

                # Check bounds
                if start >= file_size:
                    return web.json_response(
                        create_error_response("Invalid range").to_dict(),
                        status=HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE,
                    )

                if end >= file_size:
                    end = file_size - 1
        except ValueError:
            return web.json_response(
                create_error_response("Invalid Range header").to_dict(),
                status=HTTPStatus.BAD_REQUEST,
            )

    status = HTTPStatus.PARTIAL_CONTENT if range_header else HTTPStatus.OK
    headers = _build_download_headers(
        file_name=file_name,
        file_size=file_size,
        start=start,
        end=end,
        is_range=bool(range_header),
        inline=request.query.get("inline") in ("1", "true"),
    )

    response = web.StreamResponse(status=status, headers=headers)
    await response.prepare(request)

    try:
        stream = blob_storage.get(bucket, storage_key, start=start, end=end)
        async for chunk in stream:
            await response.write(chunk)
            record_oss_transfer_bytes(
                direction=OSSTransferDirection.DOWNLOAD,
                kind=kind,
                byte_count=len(chunk),
            )
    except FileNotFoundError:
        return web.json_response(
            create_error_response("Blob not found").to_dict(),
            status=HTTPStatus.NOT_FOUND,
        )

    return response

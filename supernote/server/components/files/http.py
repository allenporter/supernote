"""HTTP platform routes for the `files` component.

Exposes HTTP endpoints for cloud file management that complement the `files`
MCP tools. Currently provides the `UrlSigner`-verified binary upload endpoint
(`PUT /api/extended/uploads/{upload_id}`) so clients can stream raw binary files
(such as PDFs) directly over HTTP without passing base64 payloads through MCP
tool arguments.
"""

from __future__ import annotations

import hashlib
from http import HTTPStatus

from aiohttp import web

from supernote.models.base import ErrorCode, create_error_response
from supernote.server.components.http import HttpRegistrar
from supernote.server.core import ServerCore
from supernote.server.events import bind_event_actor
from supernote.server.exceptions import (
    FileAlreadyExists,
    FileNotFound,
    InvalidPath,
    QuotaExceeded,
    SupernoteError,
)
from supernote.server.routes.decorators import public_route
from supernote.server.routes.oss import verify_signed_user

from .upload import (
    MAX_UPLOAD_BYTES,
    UPLOAD_TICKET_PREFIX,
    PresignedUploadTicket,
    commit_bytes_upload,
    serialize_file,
)

__all__ = ["async_setup_http"]

_READ_CHUNK_BYTES = 64 * 1024  # 64 KiB


async def async_setup_http(core: ServerCore, registrar: HttpRegistrar) -> None:
    """Register the signed single-use binary upload endpoint onto `registrar`."""
    routes = web.RouteTableDef()
    file_service = core.file_service
    user_service = core.user_service
    blob_storage = core.blob_storage
    coordination = core.coordination

    @routes.put("/api/extended/uploads/{upload_id}")
    @public_route
    async def handle_presigned_upload(request: web.Request) -> web.Response:
        try:
            signed_email = await verify_signed_user(request, consume=True)
        except SupernoteError as err:
            return err.to_response()

        upload_id = request.match_info["upload_id"]
        raw_ticket = await coordination.pop_value(f"{UPLOAD_TICKET_PREFIX}{upload_id}")
        if raw_ticket is None:
            return web.json_response(
                create_error_response(
                    "Upload ticket not found or expired.", ErrorCode.NOT_FOUND
                ).to_dict(),
                status=HTTPStatus.NOT_FOUND,
            )

        ticket = PresignedUploadTicket.from_json(raw_ticket)
        if ticket.email != signed_email:
            return web.json_response(
                create_error_response(
                    "Upload ticket does not match signed user.", ErrorCode.FORBIDDEN
                ).to_dict(),
                status=HTTPStatus.FORBIDDEN,
            )

        if (
            request.content_length is not None
            and request.content_length > MAX_UPLOAD_BYTES
        ):
            return web.json_response(
                create_error_response(
                    f"Upload exceeds {MAX_UPLOAD_BYTES} bytes limit.",
                    ErrorCode.BAD_REQUEST,
                ).to_dict(),
                status=HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
            )

        buf = bytearray()
        hasher = hashlib.md5()
        async for chunk in request.content.iter_chunked(_READ_CHUNK_BYTES):
            if len(buf) + len(chunk) > MAX_UPLOAD_BYTES:
                return web.json_response(
                    create_error_response(
                        f"Upload exceeds {MAX_UPLOAD_BYTES} bytes limit.",
                        ErrorCode.BAD_REQUEST,
                    ).to_dict(),
                    status=HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                )
            buf.extend(chunk)
            hasher.update(chunk)

        raw_bytes = bytes(buf)
        actual_size = len(raw_bytes)
        actual_md5 = hasher.hexdigest()

        if ticket.expected_size is not None and actual_size != ticket.expected_size:
            return web.json_response(
                create_error_response(
                    f"Upload size mismatch: expected {ticket.expected_size} bytes, got {actual_size} bytes.",
                    ErrorCode.BAD_REQUEST,
                ).to_dict(),
                status=HTTPStatus.BAD_REQUEST,
            )

        if ticket.expected_md5 is not None and actual_md5 != ticket.expected_md5:
            return web.json_response(
                create_error_response(
                    f"Upload MD5 mismatch: expected {ticket.expected_md5}, got {actual_md5}.",
                    ErrorCode.BAD_REQUEST,
                ).to_dict(),
                status=HTTPStatus.BAD_REQUEST,
            )

        user_do = await user_service.get_user_by_id(ticket.user_id)
        if user_do is None or not user_do.is_active:
            return web.json_response(
                create_error_response(
                    "User account is inactive or no longer exists.",
                    ErrorCode.FORBIDDEN,
                ).to_dict(),
                status=HTTPStatus.FORBIDDEN,
            )

        try:
            with bind_event_actor(ticket.actor):
                entity = await commit_bytes_upload(
                    file_service,
                    blob_storage,
                    email=user_do.email,
                    directory_id=ticket.directory_id,
                    file_name=ticket.file_name,
                    raw_bytes=raw_bytes,
                    overwrite=ticket.overwrite,
                    cause_seq=ticket.cause_seq,
                    reason=ticket.reason,
                )
        except FileNotFound as err:
            return web.json_response(
                create_error_response(str(err), ErrorCode.NOT_FOUND).to_dict(),
                status=HTTPStatus.NOT_FOUND,
            )
        except InvalidPath as err:
            return web.json_response(
                create_error_response(str(err), ErrorCode.BAD_REQUEST).to_dict(),
                status=HTTPStatus.BAD_REQUEST,
            )
        except FileAlreadyExists as err:
            return web.json_response(
                create_error_response(str(err), ErrorCode.CONFLICT).to_dict(),
                status=HTTPStatus.CONFLICT,
            )
        except QuotaExceeded as err:
            return web.json_response(
                create_error_response(str(err), ErrorCode.QUOTA_EXCEEDED).to_dict(),
                status=HTTPStatus.INSUFFICIENT_STORAGE,
            )
        except SupernoteError as err:
            return err.to_response()

        return web.json_response(
            {
                "success": True,
                "file": serialize_file(entity),
            }
        )

    registrar.router.add_routes(routes)

"""HTTP signed endpoint for single-use presigned binary uploads.

Handles `PUT /api/extended/uploads/{upload_id}` for URLs signed by the MCP
`create_upload_url` tool using `UrlSigner` (HMAC-SHA256 + atomic single-use
nonce + expiry + user binding). Streams the raw binary request body with a hard
10 MiB ceiling, enforces optional size/MD5 verification and active user/folder
checks, and commits through the same `FileService` + provenance path as
`upload_document`.
"""

from __future__ import annotations

import hashlib
import json
from http import HTTPStatus

from aiohttp import web

from supernote.models.base import ErrorCode, create_error_response
from supernote.server.components.http import HttpRegistrar
from supernote.server.core import ServerCore
from supernote.server.events import bind_event_actor
from supernote.server.exceptions import (
    FileAlreadyExists,
    QuotaExceeded,
    SupernoteError,
)
from supernote.server.keys import URL_SIGNER_KEY
from supernote.server.routes.decorators import public_route
from supernote.server.utils.url_signer import UrlSigner

from .upload import (
    MAX_UPLOAD_BYTES,
    UPLOAD_TICKET_PREFIX,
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
        url_signer: UrlSigner = request.app[URL_SIGNER_KEY]
        try:
            payload = await url_signer.verify(request.path_qs)
        except SupernoteError as err:
            return err.to_response()

        signed_email = payload.get("user")
        if not signed_email:
            return web.json_response(
                create_error_response(
                    "Missing user identity in signature.", ErrorCode.FORBIDDEN
                ).to_dict(),
                status=HTTPStatus.FORBIDDEN,
            )

        upload_id = request.match_info["upload_id"]
        raw_ticket = await coordination.pop_value(f"{UPLOAD_TICKET_PREFIX}{upload_id}")
        if raw_ticket is None:
            return web.json_response(
                create_error_response(
                    "Upload ticket not found or expired.", ErrorCode.NOT_FOUND
                ).to_dict(),
                status=HTTPStatus.NOT_FOUND,
            )

        ticket = json.loads(raw_ticket)
        if ticket.get("email") != signed_email:
            return web.json_response(
                create_error_response(
                    "Upload ticket does not match signed user.", ErrorCode.FORBIDDEN
                ).to_dict(),
                status=HTTPStatus.FORBIDDEN,
            )

        max_bytes = int(ticket.get("max_bytes", MAX_UPLOAD_BYTES))
        if (raw_cl := request.headers.get("Content-Length")) is not None:
            try:
                content_length = int(raw_cl)
            except ValueError:
                return web.json_response(
                    create_error_response(
                        "Invalid Content-Length header.", ErrorCode.BAD_REQUEST
                    ).to_dict(),
                    status=HTTPStatus.BAD_REQUEST,
                )
            if content_length < 0:
                return web.json_response(
                    create_error_response(
                        "Invalid negative Content-Length header.", ErrorCode.BAD_REQUEST
                    ).to_dict(),
                    status=HTTPStatus.BAD_REQUEST,
                )
            if content_length > max_bytes:
                return web.json_response(
                    create_error_response(
                        f"Upload exceeds {max_bytes} bytes limit.",
                        ErrorCode.BAD_REQUEST,
                    ).to_dict(),
                    status=HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                )

        buf = bytearray()
        hasher = hashlib.md5()
        async for chunk in request.content.iter_chunked(_READ_CHUNK_BYTES):
            if len(buf) + len(chunk) > max_bytes:
                return web.json_response(
                    create_error_response(
                        f"Upload exceeds {max_bytes} bytes limit.",
                        ErrorCode.BAD_REQUEST,
                    ).to_dict(),
                    status=HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                )
            buf.extend(chunk)
            hasher.update(chunk)

        raw_bytes = bytes(buf)
        actual_size = len(raw_bytes)
        actual_md5 = hasher.hexdigest()

        expected_size = ticket.get("expected_size")
        if expected_size is not None and actual_size != expected_size:
            return web.json_response(
                create_error_response(
                    f"Upload size mismatch: expected {expected_size} bytes, got {actual_size} bytes.",
                    ErrorCode.BAD_REQUEST,
                ).to_dict(),
                status=HTTPStatus.BAD_REQUEST,
            )

        expected_md5 = ticket.get("expected_md5")
        if expected_md5 is not None and actual_md5 != expected_md5:
            return web.json_response(
                create_error_response(
                    f"Upload MD5 mismatch: expected {expected_md5}, got {actual_md5}.",
                    ErrorCode.BAD_REQUEST,
                ).to_dict(),
                status=HTTPStatus.BAD_REQUEST,
            )

        # Re-verify active user, active target directory, and folder collisions at commit time.
        user_do = await user_service.get_user_by_id(ticket["user_id"])
        if user_do is None or not user_do.is_active:
            return web.json_response(
                create_error_response(
                    "User account is inactive or no longer exists.",
                    ErrorCode.FORBIDDEN,
                ).to_dict(),
                status=HTTPStatus.FORBIDDEN,
            )

        email = user_do.email
        directory_id = int(ticket["directory_id"])
        file_name = str(ticket["file_name"])
        if directory_id != 0:
            dir_entity = await file_service.get_file_info_by_id(email, directory_id)
            if dir_entity is None or not dir_entity.is_folder:
                return web.json_response(
                    create_error_response(
                        "Target directory no longer exists.", ErrorCode.NOT_FOUND
                    ).to_dict(),
                    status=HTTPStatus.NOT_FOUND,
                )
            target_path = (
                f"/{dir_entity.full_path}/{file_name}"
                if dir_entity.full_path
                else f"/{file_name}"
            )
        else:
            target_path = f"/{file_name}"

        existing = await file_service.get_file_info(email, target_path)
        if existing is not None and existing.is_folder:
            return web.json_response(
                create_error_response(
                    f"Target path is an existing directory: {target_path}",
                    ErrorCode.BAD_REQUEST,
                ).to_dict(),
                status=HTTPStatus.BAD_REQUEST,
            )

        try:
            with bind_event_actor(ticket.get("actor")):
                entity = await commit_bytes_upload(
                    file_service,
                    blob_storage,
                    email=email,
                    directory_id=directory_id,
                    file_name=file_name,
                    raw_bytes=raw_bytes,
                    overwrite=bool(ticket.get("overwrite", False)),
                    cause_seq=ticket.get("cause_seq"),
                    reason=ticket.get("reason"),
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

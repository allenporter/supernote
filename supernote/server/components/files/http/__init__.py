"""HTTP platform routes for the `files` component.

Exposes HTTP endpoints for cloud file management:
- Web UI file browser, upload/download, and recycle bin routes (`/api/file/*`,
  from `file_web.py`).
- Hardware device sync routes (`/api/file/2/*`, `/api/file/3/*`, from
  `file_device.py`).
- Signed local OSS binary transfer routes (`/api/oss/*`, from `oss.py`).
- `UrlSigner`-verified single-use binary upload endpoint
  (`PUT /api/extended/uploads/{upload_id}`) so clients can stream raw binary
  files (such as PDFs) directly over HTTP without passing file bytes through
  MCP tool arguments.
- Single-call text/Markdown document upload (`POST /api/extended/files/upload`),
  saving UTF-8 verbatim (`format="raw"`) or rendered to e-ink `.epub`/`.pdf`/`.note`.
"""

from __future__ import annotations

import hashlib
from http import HTTPStatus

from aiohttp import web

from supernote.models.base import ErrorCode, create_error_response
from supernote.models.extended import (
    AppendNotePagesRequestDTO,
    UploadDocumentRequestDTO,
)
from supernote.server.components.http import (
    HttpRegistrar,
    parse_json_dto,
    verify_signed_user,
)
from supernote.server.core import ServerCore
from supernote.server.events import bind_event_actor
from supernote.server.exceptions import (
    FileAlreadyExists,
    FileNotFound,
    InvalidInputError,
    InvalidPath,
    QuotaExceeded,
    SupernoteError,
)
from supernote.server.keys import REQUEST_USER_KEY
from supernote.server.routes.decorators import public_route

from ..publish import append_note_pages, upload_text_document
from ..upload import (
    MAX_UPLOAD_BYTES,
    UPLOAD_TICKET_PREFIX,
    PresignedUploadTicket,
    commit_bytes_upload,
    serialize_file,
)
from . import file_device, file_web, oss

__all__ = ["UploadDocumentRequestDTO", "async_setup_http"]

_READ_CHUNK_BYTES = 64 * 1024  # 64 KiB


def _error_response(message: str, code: ErrorCode, status: HTTPStatus) -> web.Response:
    """Build a JSON error response with the given `ErrorCode` and HTTP status."""
    return web.json_response(
        create_error_response(message, code).to_dict(), status=status
    )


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
            return _error_response(
                "Upload ticket not found or expired.",
                ErrorCode.NOT_FOUND,
                HTTPStatus.NOT_FOUND,
            )

        ticket = PresignedUploadTicket.from_json(raw_ticket)
        if ticket.email != signed_email:
            return _error_response(
                "Upload ticket does not match signed user.",
                ErrorCode.FORBIDDEN,
                HTTPStatus.FORBIDDEN,
            )

        if (
            request.content_length is not None
            and request.content_length > MAX_UPLOAD_BYTES
        ):
            return _error_response(
                f"Upload exceeds {MAX_UPLOAD_BYTES} bytes limit.",
                ErrorCode.BAD_REQUEST,
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
            )

        buf = bytearray()
        hasher = hashlib.md5()
        async for chunk in request.content.iter_chunked(_READ_CHUNK_BYTES):
            if len(buf) + len(chunk) > MAX_UPLOAD_BYTES:
                return _error_response(
                    f"Upload exceeds {MAX_UPLOAD_BYTES} bytes limit.",
                    ErrorCode.BAD_REQUEST,
                    HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                )
            buf.extend(chunk)
            hasher.update(chunk)

        raw_bytes = bytes(buf)
        actual_size = len(raw_bytes)
        actual_md5 = hasher.hexdigest()

        if ticket.expected_size is not None and actual_size != ticket.expected_size:
            return _error_response(
                f"Upload size mismatch: expected {ticket.expected_size} bytes, got {actual_size} bytes.",
                ErrorCode.BAD_REQUEST,
                HTTPStatus.BAD_REQUEST,
            )

        if ticket.expected_md5 is not None and actual_md5 != ticket.expected_md5:
            return _error_response(
                f"Upload MD5 mismatch: expected {ticket.expected_md5}, got {actual_md5}.",
                ErrorCode.BAD_REQUEST,
                HTTPStatus.BAD_REQUEST,
            )

        user_do = await user_service.get_user_by_id(ticket.user_id)
        if user_do is None or not user_do.is_active:
            return _error_response(
                "User account is inactive or no longer exists.",
                ErrorCode.FORBIDDEN,
                HTTPStatus.FORBIDDEN,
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
                    md5=actual_md5,
                    cause_seq=ticket.cause_seq,
                    reason=ticket.reason,
                )
        except FileNotFound as err:
            return _error_response(str(err), ErrorCode.NOT_FOUND, HTTPStatus.NOT_FOUND)
        except InvalidPath as err:
            return _error_response(
                str(err), ErrorCode.BAD_REQUEST, HTTPStatus.BAD_REQUEST
            )
        except FileAlreadyExists as err:
            return _error_response(str(err), ErrorCode.CONFLICT, HTTPStatus.CONFLICT)
        except QuotaExceeded as err:
            return _error_response(
                str(err), ErrorCode.QUOTA_EXCEEDED, HTTPStatus.INSUFFICIENT_STORAGE
            )
        except SupernoteError as err:
            return err.to_response()

        return web.json_response({"success": True, "file": serialize_file(entity)})

    @routes.post("/api/extended/files/upload")
    async def handle_upload_document(request: web.Request) -> web.Response:
        email = request.get(REQUEST_USER_KEY)
        if not email:
            return _error_response(
                "Authentication required.",
                ErrorCode.UNAUTHORIZED,
                HTTPStatus.UNAUTHORIZED,
            )

        try:
            dto = await parse_json_dto(request, UploadDocumentRequestDTO)
        except InvalidInputError as err:
            return _error_response(
                str(err), ErrorCode.BAD_REQUEST, HTTPStatus.BAD_REQUEST
            )

        try:
            result = await upload_text_document(
                file_service,
                blob_storage,
                email=email,
                content=dto.content,
                directory_path=dto.directory_path,
                file_name=dto.file_name,
                format=dto.format,
                title=dto.title,
                author=dto.author,
                overwrite=dto.overwrite,
                cause_seq=dto.cause_seq,
                reason=dto.reason,
            )
        except ValueError as err:
            return _error_response(
                str(err), ErrorCode.BAD_REQUEST, HTTPStatus.BAD_REQUEST
            )
        except FileNotFound as err:
            return _error_response(str(err), ErrorCode.NOT_FOUND, HTTPStatus.NOT_FOUND)
        except InvalidPath as err:
            return _error_response(
                str(err), ErrorCode.BAD_REQUEST, HTTPStatus.BAD_REQUEST
            )
        except FileAlreadyExists as err:
            return _error_response(str(err), ErrorCode.CONFLICT, HTTPStatus.CONFLICT)
        except QuotaExceeded as err:
            return _error_response(
                str(err), ErrorCode.QUOTA_EXCEEDED, HTTPStatus.INSUFFICIENT_STORAGE
            )
        except SupernoteError as err:
            return err.to_response()

        payload: dict[str, object] = {
            "success": True,
            "file": serialize_file(result.entity),
            "format": result.format,
        }
        if result.media_type is not None:
            payload["media_type"] = result.media_type
        return web.json_response(payload)

    @routes.post("/api/extended/files/{file_id}/pages")
    async def handle_append_note_pages(request: web.Request) -> web.Response:
        email = request.get(REQUEST_USER_KEY)
        if not email:
            return _error_response(
                "Authentication required.",
                ErrorCode.UNAUTHORIZED,
                HTTPStatus.UNAUTHORIZED,
            )

        raw_file_id = request.match_info["file_id"]
        try:
            file_id = int(raw_file_id)
        except ValueError:
            return _error_response(
                f"Invalid file_id: {raw_file_id!r}.",
                ErrorCode.BAD_REQUEST,
                HTTPStatus.BAD_REQUEST,
            )
        if file_id <= 0:
            return _error_response(
                f"Invalid file_id: {raw_file_id!r}.",
                ErrorCode.BAD_REQUEST,
                HTTPStatus.BAD_REQUEST,
            )

        try:
            dto = await parse_json_dto(request, AppendNotePagesRequestDTO)
        except InvalidInputError as err:
            return _error_response(
                str(err), ErrorCode.BAD_REQUEST, HTTPStatus.BAD_REQUEST
            )

        try:
            result = await append_note_pages(
                file_service,
                blob_storage,
                email=email,
                file_id=file_id,
                content=dto.content,
                expected_md5=dto.expected_md5,
                cause_seq=dto.cause_seq,
                reason=dto.reason,
            )
        except (ValueError, InvalidPath) as err:
            return _error_response(
                str(err), ErrorCode.BAD_REQUEST, HTTPStatus.BAD_REQUEST
            )
        except FileNotFound as err:
            return _error_response(str(err), ErrorCode.NOT_FOUND, HTTPStatus.NOT_FOUND)
        except QuotaExceeded as err:
            return _error_response(
                str(err), ErrorCode.QUOTA_EXCEEDED, HTTPStatus.INSUFFICIENT_STORAGE
            )
        except SupernoteError as err:
            return err.to_response()

        return web.json_response(
            {
                "success": True,
                "file": serialize_file(result.entity),
                "pages_added": result.pages_added,
                "total_pages": result.total_pages,
            }
        )

    registrar.router.add_routes(file_web.routes)
    registrar.router.add_routes(file_device.routes)
    registrar.router.add_routes(oss.routes)
    registrar.router.add_routes(routes)

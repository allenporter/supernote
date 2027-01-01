"""Local Object Storage Service (OSS) routes (`/api/oss/*`) for signed binary transfers.

Implements HMAC-signed (`supernote.server.utils.url_signer.UrlSigner`) upload and download
endpoints that emulate the cloud object storage layer expected by Supernote devices and the
Web UI:
- `POST /api/oss/upload`: Single-shot multipart file upload to `USER_DATA_BUCKET`.
- `POST /api/oss/upload/part` and `POST /api/oss/upload/complete`: Chunked multipart upload assembly.
- `GET /api/oss/download`: Byte-range streaming downloads from `USER_DATA_BUCKET` (`supernote.server.services.blob.BlobStorage`).

Summary handwriting uploads reuse `/api/oss/upload` and `/api/oss/upload/part`.
"""

import asyncio
import logging
from collections.abc import AsyncGenerator, Mapping
from http import HTTPStatus
from pathlib import Path
from typing import Any

from aiohttp import BodyPartReader, web

from supernote.models.base import create_error_response
from supernote.models.system import FileChunkParams, FileChunkVO, UploadFileVO
from supernote.server import constants
from supernote.server.components.http import stream_blob_response
from supernote.server.constants import USER_DATA_BUCKET
from supernote.server.exceptions import InvalidInputError, PayloadTooLarge
from supernote.server.keys import (
    BLOB_STORAGE_KEY,
    FILE_SERVICE_KEY,
    URL_SIGNER_KEY,
)
from supernote.server.metrics import (
    OSSTransferDirection,
    OSSTransferKind,
    record_oss_transfer_bytes,
)
from supernote.server.routes.decorators import public_route
from supernote.server.services.blob import STREAM_CHUNK_SIZE, BlobStorage
from supernote.server.services.file import FileService
from supernote.server.utils.paths import get_file_chunk_path
from supernote.server.utils.request import parse_query_dto
from supernote.server.utils.url_signer import UrlSigner

logger = logging.getLogger(__name__)
routes = web.RouteTableDef()


_MULTIPART_OVERHEAD_BYTES = 64 * 1024  # 64 KiB for headers and boundaries


def _resolve_upload_limit(payload: Mapping[str, Any]) -> int:
    """Return the effective byte limit from signed upload claims and server max."""
    signed_limit = payload.get("max_bytes")
    if (
        isinstance(signed_limit, int)
        and not isinstance(signed_limit, bool)
        and signed_limit >= 0
    ):
        return min(constants.MAX_UPLOAD_SIZE, signed_limit)
    return constants.MAX_UPLOAD_SIZE


def _check_upload_content_length(request: web.Request, max_bytes: int) -> None:
    """Reject uploads whose declared Content-Length clearly exceeds allowed bounds."""
    if (content_length := request.content_length) is None:
        return
    if content_length > max_bytes + _MULTIPART_OVERHEAD_BYTES:
        raise PayloadTooLarge(
            f"Upload exceeds maximum allowed size of {max_bytes} bytes."
        )


async def _stream_upload_field(
    field: BodyPartReader,
    *,
    max_bytes: int | None = None,
) -> AsyncGenerator[bytes]:
    """Stream chunks from a multipart field, enforcing a byte limit."""
    limit = constants.MAX_UPLOAD_SIZE if max_bytes is None else max_bytes
    total_bytes = 0
    while True:
        read_size = min(
            STREAM_CHUNK_SIZE, max(BodyPartReader.chunk_size, limit - total_bytes + 1)
        )
        chunk = await field.read_chunk(read_size)
        if not chunk:
            break
        total_bytes += len(chunk)
        if total_bytes > limit:
            raise PayloadTooLarge(
                f"Upload exceeds maximum allowed size of {limit} bytes."
            )
        yield chunk


@routes.post("/api/oss/upload")
@public_route
async def handle_oss_upload(request: web.Request) -> web.Response:
    """Handle OSS upload (device/v3).

    Query: object_name
    """
    url_signer: UrlSigner = request.app[URL_SIGNER_KEY]
    blob_storage: BlobStorage = request.app[BLOB_STORAGE_KEY]

    payload = await url_signer.verify(request.path_qs)

    user_email = payload.get("user")
    if not user_email:
        return web.json_response(
            create_error_response("Missing user identity in signature").to_dict(),
            status=403,
        )

    # Extract object name/path from query params
    object_name = request.query.get("path")
    if not object_name:
        return web.json_response(
            create_error_response("Missing path", "E400").to_dict(), status=400
        )

    if not request.content_type.startswith("multipart/"):
        return web.json_response(
            create_error_response(
                f"Expected multipart content, got {request.content_type}", "E400"
            ).to_dict(),
            status=400,
        )

    max_bytes = _resolve_upload_limit(payload)
    _check_upload_content_length(request, max_bytes)

    reader = await request.multipart()
    field = await reader.next()
    if isinstance(field, BodyPartReader) and field.name == "file":
        metadata = await blob_storage.put(
            USER_DATA_BUCKET,
            object_name,
            _stream_upload_field(field, max_bytes=max_bytes),
        )
        record_oss_transfer_bytes(
            direction=OSSTransferDirection.UPLOAD,
            kind=OSSTransferKind.USER_BLOB,
            byte_count=metadata.size,
        )
        logger.info(
            f"Received OSS upload for {object_name} (user: {user_email}): {metadata.size} bytes, MD5: {metadata.content_md5}"
        )

        # Return UploadFileVO with innerName and md5
        response = UploadFileVO(
            inner_name=object_name,
            md5=metadata.content_md5,
        )
        return web.json_response(response.to_dict())

    return web.json_response(
        create_error_response("No file field found", "E400").to_dict(), status=400
    )


@routes.put("/api/oss/upload/part")
@routes.post("/api/oss/upload/part")
@public_route
async def handle_oss_upload_part(request: web.Request) -> web.Response:
    """Handle upload of a single part (chunk).

    Endpoint: POST /api/oss/upload/part
    Query Params: uploadId, partNumber, object_name, signature, totalChunks (optional/implied for implicit merge)
    """
    url_signer: UrlSigner = request.app[URL_SIGNER_KEY]
    blob_storage: BlobStorage = request.app[BLOB_STORAGE_KEY]

    try:
        params = parse_query_dto(request, FileChunkParams)
    except InvalidInputError:
        return web.json_response(
            create_error_response("Invalid param types", "E400").to_dict(), status=400
        )
    # Validate object_name which we added to model
    if not params.path:
        return web.json_response(
            create_error_response("Missing path", "E400").to_dict(), status=400
        )
    if (
        params.part_number < 1
        or params.total_chunks < 1
        or params.part_number > params.total_chunks
        or params.total_chunks > constants.MAX_UPLOAD_PARTS
    ):
        return web.json_response(
            create_error_response(
                "Invalid partNumber or totalChunks", "E400"
            ).to_dict(),
            status=400,
        )

    # Determine if this is the last chunk to consume the nonce
    should_consume = params.part_number == params.total_chunks

    payload = await url_signer.verify(request.path_qs, consume=should_consume)

    user_email = payload.get("user")
    if not user_email:
        return web.json_response(
            create_error_response("Missing user identity in signature").to_dict(),
            status=403,
        )

    if not request.content_type.startswith("multipart/"):
        return web.json_response(
            create_error_response(
                f"Expected multipart content, got {request.content_type}", "E400"
            ).to_dict(),
            status=400,
        )

    max_bytes = _resolve_upload_limit(payload)
    chunk_sizes = await blob_storage.list_chunk_sizes(USER_DATA_BUCKET, params.path)
    other_chunks_bytes = sum(
        size for part_no, size in chunk_sizes.items() if part_no != params.part_number
    )
    part_max_bytes = max(0, max_bytes - other_chunks_bytes)
    source_keys = (
        [get_file_chunk_path(params.path, i) for i in range(1, params.total_chunks + 1)]
        if should_consume
        else []
    )
    try:
        _check_upload_content_length(request, part_max_bytes)
    except PayloadTooLarge:
        if source_keys:
            await asyncio.gather(
                *[blob_storage.delete(USER_DATA_BUCKET, key) for key in source_keys]
            )
        raise

    reader = await request.multipart()
    field = await reader.next()
    if isinstance(field, BodyPartReader) and field.name == "file":
        chunk_key = get_file_chunk_path(params.path, params.part_number)

        try:
            metadata = await blob_storage.put(
                USER_DATA_BUCKET,
                chunk_key,
                _stream_upload_field(field, max_bytes=part_max_bytes),
            )
        except PayloadTooLarge:
            if source_keys:
                await asyncio.gather(
                    *[blob_storage.delete(USER_DATA_BUCKET, key) for key in source_keys]
                )
            raise
        chunk_md5 = metadata.content_md5
        total_bytes = metadata.size
        record_oss_transfer_bytes(
            direction=OSSTransferDirection.UPLOAD,
            kind=OSSTransferKind.USER_CHUNK,
            byte_count=total_bytes,
        )

        logger.info(
            f"Received chunk {params.part_number} for {params.path} (uploadId: {params.upload_id}): {total_bytes} bytes, MD5: {chunk_md5}"
        )

        # Implicit Merge Logic (for Device Compatibility)
        if should_consume:
            logger.info(
                f"Implicitly merging {params.total_chunks} chunks for {params.path}"
            )

            async def combined_stream() -> AsyncGenerator[bytes]:
                merged_bytes = 0
                for source_key in source_keys:
                    async for chunk in blob_storage.get(USER_DATA_BUCKET, source_key):
                        merged_bytes += len(chunk)
                        if merged_bytes > max_bytes:
                            raise PayloadTooLarge(
                                f"Upload exceeds maximum allowed size of {max_bytes} bytes."
                            )
                        yield chunk

            try:
                await blob_storage.put(USER_DATA_BUCKET, params.path, combined_stream())
            except PayloadTooLarge:
                await asyncio.gather(
                    *[blob_storage.delete(USER_DATA_BUCKET, key) for key in source_keys]
                )
                raise
            logger.info(f"Successfully merged chunks for {params.path}")

            # Cleanup chunks
            await asyncio.gather(
                *[blob_storage.delete(USER_DATA_BUCKET, key) for key in source_keys]
            )

        # Return FileChunkVO with chunk MD5
        resp_vo = FileChunkVO(
            upload_id=params.upload_id,
            part_number=params.part_number,
            total_chunks=params.total_chunks,
            chunk_md5=chunk_md5,
            status="success",
        )
        return web.json_response(resp_vo.to_dict())

    return web.json_response(
        create_error_response("No file field", "E400").to_dict(), status=400
    )


@routes.get("/api/oss/download")
@public_route
async def handle_oss_download(request: web.Request) -> web.StreamResponse:
    """Handle file download with Range support.

    Endpoint: GET /api/oss/download
    Query Params: path (which effectively is the object key/ID), signature
    Headers: Range (optional)
    """
    url_signer: UrlSigner = request.app[URL_SIGNER_KEY]
    file_service: FileService = request.app[FILE_SERVICE_KEY]
    payload = await url_signer.verify(request.path_qs, consume=False)

    # This takes the place of the authentication middlewhere.
    user_email = payload.get("user")
    if not user_email:
        return web.json_response(
            create_error_response("Missing user identity in signature").to_dict(),
            status=HTTPStatus.FORBIDDEN,
        )

    file_id_str = request.query.get("path")
    if not file_id_str:
        return web.json_response(
            create_error_response("Missing path").to_dict(),
            status=HTTPStatus.BAD_REQUEST,
        )

    # Resolve file metadata
    try:
        # Try as numeric ID (legacy/sync flow)
        id_val = int(file_id_str)
        info = await file_service.get_file_info_by_id(user_email, id_val)
        if not info:
            return web.json_response(
                create_error_response("File not found").to_dict(),
                status=HTTPStatus.NOT_FOUND,
            )
        if info.is_folder:
            return web.json_response(
                create_error_response("Not a file").to_dict(),
                status=HTTPStatus.BAD_REQUEST,
            )
        storage_key = info.storage_key
        if not storage_key:
            return web.json_response(
                create_error_response("File content not found").to_dict(),
                status=HTTPStatus.NOT_FOUND,
            )
        file_name = info.name
        file_size = info.size
    except ValueError:
        # Treat as direct storage key in USER_DATA_BUCKET (summary handwriting flow)
        storage_key = file_id_str
        if not await file_service.blob_storage.exists(USER_DATA_BUCKET, storage_key):
            return web.json_response(
                create_error_response("Blob not found").to_dict(),
                status=HTTPStatus.NOT_FOUND,
            )
        metadata = await file_service.blob_storage.get_metadata(
            USER_DATA_BUCKET, storage_key
        )
        file_size = metadata.size
        file_name = Path(storage_key).name

    return await stream_blob_response(
        request=request,
        blob_storage=file_service.blob_storage,
        bucket=USER_DATA_BUCKET,
        storage_key=storage_key,
        file_name=file_name,
        file_size=file_size,
        kind=OSSTransferKind.USER_BLOB,
    )

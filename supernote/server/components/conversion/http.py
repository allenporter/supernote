"""HTTP platform routes for on-demand `.note` conversion and signed cache downloads.

Mounts:
- `POST /api/extended/file/note/cover`
- `POST /api/extended/file/epub/toc`
- `POST /api/file/note/to/png`
- `POST /api/file/note/to/pdf`
- `GET /api/oss/png/{file_id}/{page_no}`
- `GET /api/oss/pdf/{file_id}`
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable
from http import HTTPStatus

from aiohttp import web

from supernote.models.base import create_error_response
from supernote.models.extended import (
    EpubSpineItemVO,
    WebEpubTocRequestDTO,
    WebEpubTocVO,
    WebNoteCoverRequestDTO,
    WebNoteCoverVO,
)
from supernote.models.file_device import PdfDTO, PdfVO, PngDTO, PngPageVO, PngVO
from supernote.server.components.http import HttpRegistrar, parse_json_dto
from supernote.server.constants import CACHE_BUCKET
from supernote.server.core import ServerCore
from supernote.server.exceptions import InvalidInputError, SupernoteError
from supernote.server.keys import (
    BLOB_STORAGE_KEY,
    COMPONENT_LOADER_KEY,
    REQUEST_USER_KEY,
    URL_SIGNER_KEY,
)
from supernote.server.metrics import OSSTransferKind
from supernote.server.routes.decorators import public_route
from supernote.server.routes.oss import stream_blob_response, verify_signed_user
from supernote.server.services.blob import BlobStorage
from supernote.server.utils.url_signer import UrlSigner, get_request_base_url

from .service import CONVERSION_SERVICE_KEY, ConversionService, ConvertedBlob

__all__ = [
    "async_setup_http",
]

logger = logging.getLogger(__name__)
routes = web.RouteTableDef()


@routes.post("/api/extended/file/note/cover")
async def handle_extended_note_cover(request: web.Request) -> web.Response:
    """Convert/fetch only the first page (page 0) PNG for lightweight explorer thumbnails."""
    user_email = request[REQUEST_USER_KEY]
    try:
        req_dto = await parse_json_dto(request, WebNoteCoverRequestDTO)
    except InvalidInputError as err:
        return err.to_response()

    conversion_service: ConversionService = request.app[CONVERSION_SERVICE_KEY]
    web_ui_loaded = request.app[COMPONENT_LOADER_KEY].get("web_ui") is not None
    if not (web_ui_loaded and conversion_service.notebook_preview):
        return web.json_response(WebNoteCoverVO(url=None).to_dict())

    url_signer: UrlSigner = request.app[URL_SIGNER_KEY]

    try:
        page_numbers = await conversion_service.convert_note_to_png(
            user_email, req_dto.file_id, page_indices={0}
        )
        if not page_numbers:
            return web.json_response(WebNoteCoverVO(url=None).to_dict())

        page_no = page_numbers[0]
        path_to_sign = f"/api/oss/png/{req_dto.file_id}/{page_no}"
        signed_path = await url_signer.sign(
            path_to_sign, user=user_email, single_use=False
        )
        download_url = f"{get_request_base_url(request)}{signed_path}"
        return web.json_response(WebNoteCoverVO(url=download_url).to_dict())
    except SupernoteError as err:
        return err.to_response()
    except Exception as err:
        logger.exception("Error fetching note cover preview")
        return SupernoteError.uncaught(err).to_response()


@routes.post("/api/extended/file/epub/toc")
async def handle_extended_epub_toc(request: web.Request) -> web.Response:
    """Return an EPUB's spine items with inherited TOC titles and text lengths."""
    try:
        req_dto = await parse_json_dto(request, WebEpubTocRequestDTO)
    except InvalidInputError as err:
        return err.to_response()

    conversion_service: ConversionService = request.app[CONVERSION_SERVICE_KEY]
    try:
        spine = await conversion_service.get_epub_spine(
            request[REQUEST_USER_KEY], req_dto.file_id
        )
    except SupernoteError as err:
        return err.to_response()
    except Exception as err:
        logger.exception("Error reading EPUB TOC")
        return SupernoteError.uncaught(err).to_response()
    return web.json_response(
        WebEpubTocVO(
            spine=[
                EpubSpineItemVO(
                    spine_index=item.spine_index,
                    href=item.href,
                    title=item.title,
                    text_length=item.text_length,
                )
                for item in spine
            ]
        ).to_dict()
    )


@routes.post("/api/file/note/to/png")
async def handle_note_to_png(request: web.Request) -> web.Response:
    """Convert a note to PNG pages and return signed `/api/oss/png/*` URLs."""
    try:
        req_data = await parse_json_dto(request, PngDTO)
    except InvalidInputError as err:
        return err.to_response()

    user_email = request[REQUEST_USER_KEY]
    conversion_service: ConversionService = request.app[CONVERSION_SERVICE_KEY]
    web_ui_loaded = request.app[COMPONENT_LOADER_KEY].get("web_ui") is not None

    if not (web_ui_loaded and conversion_service.notebook_preview):
        return web.json_response(PngVO(png_page_vo_list=[]).to_dict())

    url_signer: UrlSigner = request.app[URL_SIGNER_KEY]

    try:
        page_numbers = await conversion_service.convert_note_to_png(
            user_email, req_data.id
        )
        document_pages = await conversion_service.get_document_pages(
            user_email, req_data.id
        )
        base_url = get_request_base_url(request)
        png_pages = []
        for page_no in page_numbers:
            path_to_sign = f"/api/oss/png/{req_data.id}/{page_no}"
            signed_path = await url_signer.sign(
                path_to_sign, user=user_email, single_use=False
            )
            download_url = f"{base_url}{signed_path}"
            document_page = (
                document_pages[page_no] if page_no < len(document_pages) else None
            )
            png_pages.append(
                PngPageVO(
                    page_no=page_no, url=download_url, document_page=document_page
                )
            )

        return web.json_response(PngVO(png_page_vo_list=png_pages).to_dict())
    except SupernoteError as err:
        return err.to_response()
    except Exception as err:
        return SupernoteError.uncaught(err).to_response()


@routes.post("/api/file/note/to/pdf")
async def handle_note_to_pdf(request: web.Request) -> web.Response:
    """Convert a note to PDF and return a signed `/api/oss/pdf/*` URL."""
    try:
        req_data = await parse_json_dto(request, PdfDTO)
    except InvalidInputError as err:
        return err.to_response()

    user_email = request[REQUEST_USER_KEY]
    conversion_service: ConversionService = request.app[CONVERSION_SERVICE_KEY]
    url_signer: UrlSigner = request.app[URL_SIGNER_KEY]

    try:
        await conversion_service.convert_note_to_pdf(
            user_email, req_data.id, req_data.page_no_list
        )

        path_to_sign = f"/api/oss/pdf/{req_data.id}"
        if req_data.page_no_list:
            pages = ",".join(str(page_no) for page_no in req_data.page_no_list)
            path_to_sign += f"?pages={pages}"
        signed_path = await url_signer.sign(
            path_to_sign, user=user_email, single_use=False
        )
        base_url = get_request_base_url(request)
        download_url = f"{base_url}{signed_path}"

        return web.json_response(PdfVO(url=download_url).to_dict())
    except SupernoteError as err:
        return err.to_response()
    except Exception as err:
        return SupernoteError.uncaught(err).to_response()


async def _stream_cached_note_render(
    request: web.Request,
    *,
    resolve_blob: Awaitable[ConvertedBlob | None],
    not_found_message: str,
    kind: OSSTransferKind,
) -> web.StreamResponse:
    """Resolve and stream a previously converted `CACHE_BUCKET` blob."""
    blob_storage: BlobStorage = request.app[BLOB_STORAGE_KEY]

    try:
        blob = await resolve_blob
        if not blob:
            raise FileNotFoundError(not_found_message)
        metadata = await blob_storage.get_metadata(CACHE_BUCKET, blob.storage_key)
    except SupernoteError as err:
        return err.to_response()
    except FileNotFoundError:
        return web.json_response(
            create_error_response(not_found_message).to_dict(),
            status=HTTPStatus.NOT_FOUND,
        )

    return await stream_blob_response(
        request=request,
        blob_storage=blob_storage,
        bucket=CACHE_BUCKET,
        storage_key=blob.storage_key,
        file_name=blob.file_name,
        file_size=metadata.size,
        kind=kind,
    )


@routes.get("/api/oss/png/{file_id}/{page_no}")
@public_route
async def handle_oss_png_download(request: web.Request) -> web.StreamResponse:
    """Handle converted note page PNG download from CACHE_BUCKET."""
    try:
        user_email = await verify_signed_user(request)
    except SupernoteError as err:
        return err.to_response()

    try:
        file_id = int(request.match_info["file_id"])
        page_no = int(request.match_info["page_no"])
    except (KeyError, ValueError):
        return web.json_response(
            create_error_response("Invalid file_id or page_no").to_dict(),
            status=HTTPStatus.BAD_REQUEST,
        )

    conversion_service: ConversionService = request.app[CONVERSION_SERVICE_KEY]
    return await _stream_cached_note_render(
        request,
        resolve_blob=conversion_service.get_note_png_page(user_email, file_id, page_no),
        not_found_message="Page PNG not found",
        kind=OSSTransferKind.PNG_PREVIEW,
    )


@routes.get("/api/oss/pdf/{file_id}")
@public_route
async def handle_oss_pdf_download(request: web.Request) -> web.StreamResponse:
    """Handle converted note PDF download from CACHE_BUCKET."""
    try:
        user_email = await verify_signed_user(request, signed_query_keys=("pages",))
    except SupernoteError as err:
        return err.to_response()

    try:
        file_id = int(request.match_info["file_id"])
        pages = request.query.get("pages")
        page_no_list = (
            [int(page_no) for page_no in pages.split(",")] if pages is not None else []
        )
    except (KeyError, ValueError):
        return web.json_response(
            create_error_response("Invalid file_id or pages").to_dict(),
            status=HTTPStatus.BAD_REQUEST,
        )

    conversion_service: ConversionService = request.app[CONVERSION_SERVICE_KEY]
    return await _stream_cached_note_render(
        request,
        resolve_blob=conversion_service.get_note_pdf(user_email, file_id, page_no_list),
        not_found_message="Note PDF not found",
        kind=OSSTransferKind.PDF_EXPORT,
    )


async def async_setup_http(core: ServerCore, registrar: HttpRegistrar) -> None:
    """Register conversion HTTP routes on ``registrar.router``."""
    registrar.router.add_routes(routes)

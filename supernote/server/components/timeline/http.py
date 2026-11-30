"""HTTP platform routes for the cross-notebook timeline.

Mounts onto the main `aiohttp` application via `async_setup_http`:
- `POST /api/extended/timeline/entries`
- `POST /api/extended/timeline/pages`
- `POST /api/extended/timeline/days`
"""

from __future__ import annotations

from collections.abc import Sequence

from aiohttp import web

from supernote.models.timeline import (
    TimelineDaysRequestDTO,
    TimelineEntriesRequestDTO,
    TimelinePagesRequestDTO,
    TimelinePageVO,
)
from supernote.server.components.http import HttpRegistrar, parse_json_dto
from supernote.server.constants import CACHE_BUCKET
from supernote.server.core import ServerCore
from supernote.server.keys import (
    BLOB_STORAGE_KEY,
    COMPONENT_LOADER_KEY,
    REQUEST_USER_ID_KEY,
    REQUEST_USER_KEY,
    URL_SIGNER_KEY,
)
from supernote.server.services.blob import BlobStorage
from supernote.server.utils.paths import get_page_png_path
from supernote.server.utils.url_signer import UrlSigner, get_request_base_url

from .service import TIMELINE_SERVICE_KEY, TimelineService

__all__ = [
    "async_setup_http",
    "routes",
]

routes = web.RouteTableDef()


async def _sign_page_images(
    request: web.Request, pages: Sequence[TimelinePageVO], user_email: str
) -> None:
    if request.app[COMPONENT_LOADER_KEY].get("conversion") is None or not pages:
        return
    url_signer: UrlSigner = request.app[URL_SIGNER_KEY]
    base_url = get_request_base_url(request)
    blob_storage: BlobStorage = request.app[BLOB_STORAGE_KEY]
    for item in pages:
        if not item.page_id:
            continue
        png_key = get_page_png_path(item.file_id, item.page_id)
        if await blob_storage.exists(CACHE_BUCKET, png_key):
            signed_path = await url_signer.sign(
                f"/api/oss/png/{item.file_id}/{item.page_index}",
                user=user_email,
                single_use=False,
            )
            item.image_url = f"{base_url}{signed_path}"


@routes.post("/api/extended/timeline/entries")
async def handle_timeline_entries(request: web.Request) -> web.Response:
    """Return paginated multi-kind activity entries across registered timeline providers."""
    req_dto = await parse_json_dto(request, TimelineEntriesRequestDTO)
    user_email = request[REQUEST_USER_KEY]
    user_id = request[REQUEST_USER_ID_KEY]

    timeline_service: TimelineService = request.app[TIMELINE_SERVICE_KEY]
    include_summaries = request.app[COMPONENT_LOADER_KEY].get("summary") is not None
    result_vo = await timeline_service.list_entries_page(
        user_id, req_dto, include_summaries=include_summaries
    )
    await _sign_page_images(
        request,
        [entry.page for entry in result_vo.items if entry.page is not None],
        user_email,
    )
    return web.json_response(result_vo.to_dict())


@routes.post("/api/extended/timeline/pages")
async def handle_timeline_pages(request: web.Request) -> web.Response:
    """Return paginated page activity across all active notebooks."""
    req_dto = await parse_json_dto(request, TimelinePagesRequestDTO)
    user_email = request[REQUEST_USER_KEY]
    user_id = request[REQUEST_USER_ID_KEY]

    timeline_service: TimelineService = request.app[TIMELINE_SERVICE_KEY]
    include_summaries = request.app[COMPONENT_LOADER_KEY].get("summary") is not None
    result_vo = await timeline_service.list_pages(
        user_id, req_dto, include_summaries=include_summaries
    )
    await _sign_page_images(request, result_vo.items, user_email)

    return web.json_response(result_vo.to_dict())


@routes.post("/api/extended/timeline/days")
async def handle_timeline_days(request: web.Request) -> web.Response:
    """Return per-day activity counts for calendar navigation."""
    req_dto = await parse_json_dto(request, TimelineDaysRequestDTO)
    user_id = request[REQUEST_USER_ID_KEY]

    timeline_service: TimelineService = request.app[TIMELINE_SERVICE_KEY]
    result_vo = await timeline_service.list_days(user_id, req_dto)

    return web.json_response(result_vo.to_dict())


async def async_setup_http(core: ServerCore, registrar: HttpRegistrar) -> None:
    """Register timeline HTTP routes on ``registrar.router``."""
    _ = core
    registrar.router.add_routes(routes)

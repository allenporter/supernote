"""HTTP platform routes for static Bearer API key management (`/api/extended/keys*`)."""

from __future__ import annotations

import time

from aiohttp import web

from supernote.models.base import BaseResponse, create_error_response
from supernote.models.extended import (
    ApiKeyListResponseVO,
    CreateApiKeyDTO,
    CreateApiKeyResponseVO,
)
from supernote.server.components.http import HttpRegistrar, parse_json_dto
from supernote.server.core import ServerCore
from supernote.server.keys import REQUEST_USER_ID_KEY
from supernote.server.routes.decorators import interactive_session_only

from .service import API_KEY_SERVICE_KEY

__all__ = [
    "api_key_routes",
    "async_setup_http",
    "handle_create_api_key",
    "handle_delete_api_key",
    "handle_list_api_keys",
]

api_key_routes = web.RouteTableDef()


@api_key_routes.get("/api/extended/keys")
@interactive_session_only
async def handle_list_api_keys(request: web.Request) -> web.Response:
    """List active static Bearer API keys for the authenticated user."""
    user_id = request[REQUEST_USER_ID_KEY]
    api_key_service = request.app[API_KEY_SERVICE_KEY]
    keys = await api_key_service.list_keys(user_id)
    return web.json_response(ApiKeyListResponseVO(keys=keys).to_dict())


@api_key_routes.post("/api/extended/keys")
@interactive_session_only
async def handle_create_api_key(request: web.Request) -> web.Response:
    """Generate and return a new static Bearer API key."""
    req_dto = await parse_json_dto(request, CreateApiKeyDTO)

    expires_at: int | None = None
    if req_dto.expires_in_days is not None:
        if req_dto.expires_in_days <= 0 or req_dto.expires_in_days > 3650:
            return web.json_response(
                create_error_response(
                    "expiresInDays must be between 1 and 3650"
                ).to_dict(),
                status=400,
            )
        expires_at = int(time.time()) + req_dto.expires_in_days * 86400

    user_id = request[REQUEST_USER_ID_KEY]
    api_key_service = request.app[API_KEY_SERVICE_KEY]
    try:
        raw_token, vo = await api_key_service.create_key(
            user_id, req_dto.name, expires_at=expires_at
        )
    except ValueError as err:
        return web.json_response(create_error_response(str(err)).to_dict(), status=400)

    return web.json_response(
        CreateApiKeyResponseVO(
            id=vo.id,
            name=vo.name,
            key=raw_token,
            created_at=vo.created_at,
            expires_at=vo.expires_at,
        ).to_dict()
    )


@api_key_routes.delete("/api/extended/keys/{key_id}")
@interactive_session_only
async def handle_delete_api_key(request: web.Request) -> web.Response:
    """Revoke an existing static Bearer API key."""
    user_id = request[REQUEST_USER_ID_KEY]
    key_id = request.match_info["key_id"]
    api_key_service = request.app[API_KEY_SERVICE_KEY]

    revoked = await api_key_service.revoke_key(user_id, key_id)
    if not revoked:
        return web.json_response(
            create_error_response("API key not found or already revoked").to_dict(),
            status=404,
        )

    return web.json_response(BaseResponse(success=True).to_dict())


async def async_setup_http(core: ServerCore, registrar: HttpRegistrar) -> None:
    """Register `/api/extended/keys*` routes on the primary HTTP router."""
    registrar.router.add_routes(api_key_routes)

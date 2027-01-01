"""Unit tests for `supernote.server.components.http` (`HttpComponent` and `HttpRegistrar`)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from http import HTTPStatus
from typing import Any
from unittest.mock import patch

import pytest
from aiohttp import web
from aiohttp.http_exceptions import TransferEncodingError
from aiohttp.test_utils import TestClient, TestServer
from aiohttp_asgi import ASGIResource
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from supernote.models.base import ErrorCode
from supernote.server import constants
from supernote.server.components.http import (
    HTTP_REGISTRAR_KEY,
    HttpRegistrar,
    error_handling_middleware,
    jwt_auth_middleware,
)
from supernote.server.config import ServerConfig
from supernote.server.core import Component, ServerCore
from supernote.server.exceptions import FileNotFound, InvalidInputError
from supernote.server.keys import (
    CONFIG_KEY,
    REQUEST_ACTOR_KEY,
    REQUEST_EQUIPMENT_NO_KEY,
    REQUEST_USER_ID_KEY,
    REQUEST_USER_KEY,
    USER_SERVICE_KEY,
)
from supernote.server.services.user import SessionState, UserService
from supernote.server.trace import trace_middleware
from tests.server.components.conftest import LoadComponents


def test_http_registrar_collects_middlewares_prefixes_and_resources() -> None:
    @web.middleware
    async def outer_mw(request: web.Request, handler: Any) -> web.StreamResponse:
        return await handler(request)

    @web.middleware
    async def inner_mw(request: web.Request, handler: Any) -> web.StreamResponse:
        return await handler(request)

    app = web.Application()
    registrar = HttpRegistrar(app.router)
    assert registrar.router is app.router
    registrar.add_middleware(outer_mw, pre_auth=True)
    registrar.add_middleware(inner_mw)
    registrar.add_public_prefix("/socket.io")
    registrar.add_public_prefix("/socket.io")

    assert registrar.outer_middlewares == (outer_mw,)
    assert registrar.inner_middlewares == (inner_mw,)
    assert registrar.public_prefixes == ("/socket.io",)

    with pytest.raises(ValueError, match="must start with '/'"):
        registrar.add_public_prefix("socket.io")

    resource = web.PlainResource("/oauth")
    registrar.add_public_resource(resource, known_paths=("/authorize", "/token"))
    registrar.add_public_resource(resource, known_paths=("/token",))

    assert registrar.public_resources == (resource,)
    assert registrar.known_resource_paths == frozenset({"/authorize", "/token"})

    registrar.apply_to_app(app)
    # mount_resources is idempotent on repeat calls
    registrar.mount_resources(app)
    assert list(app.router.resources()).count(resource) == 1
    assert len(app.on_response_prepare) == 1
    assert list(app.middlewares) == [
        outer_mw,
        trace_middleware,
        error_handling_middleware,
        jwt_auth_middleware,
        inner_mw,
    ]


async def test_http_component_lifecycle(
    component_core: ServerCore,
    load_components: LoadComponents,
) -> None:
    loader = await load_components("http")
    component = loader.get("http")
    assert isinstance(component, Component)
    assert component.domain == "http"
    assert component.dependencies == ()
    assert component.platforms == ()

    registrar = component_core.app[HTTP_REGISTRAR_KEY]
    assert isinstance(registrar, HttpRegistrar)
    assert registrar.router is component_core.app.router

    await loader.async_stop_all(component_core)


async def test_http_component_proxy_modes_and_validation(
    component_core: ServerCore,
    load_components: LoadComponents,
) -> None:
    await load_components(
        "http",
        configs={"http": {"proxy_mode": "strict", "trusted_proxies": ["10.0.0.1"]}},
        start=False,
    )
    assert len(component_core.app.middlewares) >= 1

    with pytest.raises(ValueError, match="http.proxy_mode must be one of"):
        await load_components(
            "http",
            configs={"http": {"proxy_mode": "invalid"}},
            start=False,
        )


async def test_error_handling_middleware_translates_exceptions(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify error_handling_middleware maps SupernoteError and sanitizes unexpected exceptions."""

    async def handle_ok(_request: web.Request) -> web.Response:
        return web.json_response({"success": True})

    async def handle_domain_error(_request: web.Request) -> web.Response:
        raise FileNotFound("missing file")

    async def handle_invalid_input(_request: web.Request) -> web.Response:
        raise InvalidInputError("bad payload")

    async def handle_http_exception(_request: web.Request) -> web.Response:
        raise web.HTTPFound("/redirect-target")

    async def handle_unexpected(_request: web.Request) -> web.Response:
        raise RuntimeError("boom")

    app = web.Application(middlewares=[error_handling_middleware])
    app.router.add_get("/ok", handle_ok)
    app.router.add_get("/domain", handle_domain_error)
    app.router.add_get("/invalid", handle_invalid_input)
    app.router.add_get("/redirect", handle_http_exception)
    app.router.add_get("/unexpected", handle_unexpected)

    async with TestClient(TestServer(app)) as client:
        resp = await client.get("/ok")
        assert resp.status == 200
        assert await resp.json() == {"success": True}

        resp = await client.get("/domain")
        assert resp.status == 404
        body = await resp.json()
        assert body["success"] is False
        assert body["errorCode"] == ErrorCode.PATH_NOT_FOUND.value
        assert body["errorMsg"] == "missing file"

        resp = await client.get("/invalid")
        assert resp.status == 400
        body = await resp.json()
        assert body["success"] is False
        assert body["errorCode"] == ErrorCode.BAD_REQUEST.value
        assert body["errorMsg"] == "bad payload"

        resp = await client.get("/redirect", allow_redirects=False)
        assert resp.status == 302
        assert resp.headers["Location"] == "/redirect-target"

        with caplog.at_level(logging.ERROR):
            resp = await client.get("/unexpected")
        assert resp.status == 500
        body = await resp.json()
        assert body["success"] is False
        assert body["errorCode"] == ErrorCode.INTERNAL_ERROR.value
        assert body["errorMsg"] == "Internal server error"
        assert "boom" in caplog.text

        resp = await client.get("/does-not-exist")
        assert resp.status == 404


async def test_error_handling_middleware_converts_http_413_to_json() -> None:
    """HTTPRequestEntityTooLarge drains bounded bodies and returns JSON 413."""
    app = web.Application(middlewares=[error_handling_middleware])

    async def handle_too_large(_request: web.Request) -> web.Response:
        raise web.HTTPRequestEntityTooLarge(max_size=100)

    app.router.add_post("/too-large", handle_too_large)

    async with TestClient(TestServer(app)) as client:
        resp = await client.post("/too-large", data=b"x" * 200)
        assert resp.status == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
        assert resp.headers.get("Connection") != "close"
        assert await resp.json() == {
            "success": False,
            "errorCode": ErrorCode.PAYLOAD_TOO_LARGE.value,
            "errorMsg": "Maximum request body size 100 exceeded.",
        }


async def test_error_handling_middleware_closes_on_drain_timeout() -> None:
    """Stalled oversized bodies abort draining after UPLOAD_DRAIN_TIMEOUT_SECONDS and close."""
    app = web.Application(middlewares=[error_handling_middleware])

    async def handle_too_large(_request: web.Request) -> web.Response:
        raise web.HTTPRequestEntityTooLarge(max_size=100)

    app.router.add_post("/too-large", handle_too_large)

    async def stalled_stream() -> AsyncIterator[bytes]:
        yield b"x" * 64
        await asyncio.sleep(5.0)

    async with TestClient(TestServer(app)) as client:
        with patch.object(constants, "UPLOAD_DRAIN_TIMEOUT_SECONDS", 0.05):
            resp = await client.post("/too-large", data=stalled_stream())
            assert resp.status == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
            assert resp.headers.get("Connection") == "close"
            assert await resp.json() == {
                "success": False,
                "errorCode": ErrorCode.PAYLOAD_TOO_LARGE.value,
                "errorMsg": "Maximum request body size 100 exceeded.",
            }


async def test_error_handling_middleware_closes_on_malformed_chunked_drain() -> None:
    """Malformed chunked framing during a 413 drain closes cleanly instead of raising 500."""
    app = web.Application(middlewares=[error_handling_middleware])

    async def handle_too_large(request: web.Request) -> web.Response:
        request.content.set_exception(TransferEncodingError("bad chunk size"))
        raise web.HTTPRequestEntityTooLarge(max_size=100)

    app.router.add_post("/too-large", handle_too_large)

    async with TestClient(TestServer(app)) as client:
        resp = await client.post("/too-large", data=b"x" * 64)
        assert resp.status == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
        assert resp.headers.get("Connection") == "close"
        assert await resp.json() == {
            "success": False,
            "errorCode": ErrorCode.PAYLOAD_TOO_LARGE.value,
            "errorMsg": "Maximum request body size 100 exceeded.",
        }


async def test_jwt_auth_middleware_populates_request_user_context() -> None:
    """Verify jwt_auth_middleware binds email, user_id, equipment_no, and actor on request."""

    class _FakeUserService(UserService):
        def __init__(self) -> None:
            pass

        async def verify_token(self, token: str) -> SessionState | None:
            if token == "valid-token":
                return SessionState(
                    token=token,
                    email="alice@example.com",
                    user_id=42,
                    equipment_no="SN123",
                )
            return None

    async def handle_whoami(request: web.Request) -> web.Response:
        return web.json_response(
            {
                "email": request[REQUEST_USER_KEY],
                "user_id": request[REQUEST_USER_ID_KEY],
                "equipment_no": request[REQUEST_EQUIPMENT_NO_KEY],
                "actor": request[REQUEST_ACTOR_KEY],
            }
        )

    app = web.Application(middlewares=[jwt_auth_middleware])
    app[USER_SERVICE_KEY] = _FakeUserService()
    app.router.add_get("/whoami", handle_whoami)

    async with TestClient(TestServer(app)) as client:
        resp = await client.get("/whoami", headers={"x-access-token": "valid-token"})
        assert resp.status == 200
        assert await resp.json() == {
            "email": "alice@example.com",
            "user_id": 42,
            "equipment_no": "SN123",
            "actor": "device:SN123",
        }


_DEFAULT_SECURITY_HEADERS = {
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": (
        "frame-ancestors 'none'; object-src 'none'; base-uri 'self'"
    ),
}


def _build_security_headers_app() -> web.Application:
    """Build a minimal app wired with HttpRegistrar for security-header tests."""

    async def handle_ok(_request: web.Request) -> web.Response:
        return web.json_response({"ok": True})

    async def handle_redirect(_request: web.Request) -> web.Response:
        raise web.HTTPFound("/next")

    async def handle_stream(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(
            status=200,
            headers={
                "X-Frame-Options": "SAMEORIGIN",
                "Content-Security-Policy": "default-src 'none'; sandbox",
            },
        )
        await resp.prepare(request)
        await resp.write(b"blob")
        return resp

    async def asgi_ok(_request: Request) -> JSONResponse:
        return JSONResponse({"asgi": True})

    app = web.Application()
    app[CONFIG_KEY] = ServerConfig()
    registrar = HttpRegistrar(app.router)
    app[HTTP_REGISTRAR_KEY] = registrar
    for prefix in ("/ok", "/redirect", "/stream"):
        registrar.add_public_prefix(prefix)
    registrar.router.add_get("/ok", handle_ok)
    registrar.router.add_get("/redirect", handle_redirect)
    registrar.router.add_get("/stream", handle_stream)
    registrar.add_public_resource(
        ASGIResource(Starlette(routes=[Route("/asgi", asgi_ok)])),
        known_paths=("/asgi",),
    )
    registrar.apply_to_app(app)
    return app


@pytest.mark.parametrize(
    ("path", "expected_status", "expected_overrides"),
    [
        ("/ok", 200, {}),
        ("/redirect", 302, {}),
        ("/missing", 404, {}),
        ("/asgi", 200, {}),
        (
            "/stream",
            200,
            {
                "X-Frame-Options": "SAMEORIGIN",
                "Content-Security-Policy": "default-src 'none'; sandbox",
            },
        ),
    ],
    ids=[
        "json-response",
        "http-redirect",
        "http-not-found",
        "asgi-resource",
        "stream-route-overrides",
    ],
)
async def test_security_headers_applied_and_preserve_route_overrides(
    path: str,
    expected_status: int,
    expected_overrides: dict[str, str],
) -> None:
    """Verify HttpRegistrar applies default security headers and preserves route-specific overrides."""
    expected = {**_DEFAULT_SECURITY_HEADERS, **expected_overrides}
    async with TestClient(TestServer(_build_security_headers_app())) as client:
        resp = await client.get(path, allow_redirects=False)
        assert resp.status == expected_status
        assert {k: resp.headers.get(k) for k in expected} == expected

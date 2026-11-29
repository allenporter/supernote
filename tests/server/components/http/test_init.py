"""Unit tests for `supernote.server.components.http` (`HttpComponent` and `HttpRegistrar`)."""

from __future__ import annotations

from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from supernote.models.base import ErrorCode
from supernote.server.components.http import (
    HTTP_REGISTRAR_KEY,
    HttpRegistrar,
    error_handling_middleware,
    jwt_auth_middleware,
)
from supernote.server.core import Component, ServerCore
from supernote.server.exceptions import FileNotFound, InvalidInputError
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


async def test_error_handling_middleware_translates_exceptions() -> None:
    """Verify error_handling_middleware maps SupernoteError and unexpected exceptions while passing HTTPException."""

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

        resp = await client.get("/unexpected")
        assert resp.status == 500
        body = await resp.json()
        assert body["success"] is False
        assert body["errorCode"] == ErrorCode.INTERNAL_ERROR.value
        assert body["errorMsg"] == "boom"

        resp = await client.get("/does-not-exist")
        assert resp.status == 404

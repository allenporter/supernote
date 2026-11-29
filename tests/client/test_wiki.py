"""Client-only edge-case tests for `supernote.client.wiki` (`WikiClient`)."""

from __future__ import annotations

import pytest
from aiohttp import web
from pytest_aiohttp import AiohttpClient

from supernote.client.auth import ConstantAuth
from supernote.client.client import Client
from supernote.client.exceptions import ApiException
from supernote.client.wiki import WikiClient, _encode_slug


async def _handle_csrf(_request: web.Request) -> web.Response:
    return web.Response(text="ok", headers={"X-XSRF-TOKEN": "csrf-token"})


def test_encode_slug_prevents_traversal_and_encodes_segments() -> None:
    assert _encode_slug("projects/q3-plan") == "projects/q3-plan"
    assert _encode_slug("/projects/q3-plan/") == "projects/q3-plan"
    assert _encode_slug("projects/foo?bar=1#frag") == "projects/foo%3Fbar%3D1%23frag"

    for bad in ("", "   ", "/", "../status", "projects/../secret", "a/./b", "a//b"):
        with pytest.raises(ValueError):
            _encode_slug(bad)


async def test_wiki_client_raises_api_exception_on_empty_payloads(
    aiohttp_client: AiohttpClient,
) -> None:
    """WikiClient raises ApiException when required response fields are absent."""

    async def handle_empty(_request: web.Request) -> web.Response:
        return web.json_response({"success": True})

    app = web.Application()
    app.router.add_get("/api/csrf", _handle_csrf)
    app.router.add_get("/api/extended/wiki/pages/{slug:.+}", handle_empty)
    app.router.add_put("/api/extended/wiki/pages/{slug:.+}", handle_empty)
    app.router.add_get("/api/extended/wiki/status", handle_empty)
    app.router.add_post("/api/extended/wiki/lint/{issue_id}/resolve", handle_empty)
    test_client = await aiohttp_client(app)

    client = WikiClient(
        Client(
            test_client.session,
            host=str(test_client.make_url("/")),
            auth=ConstantAuth("test-token"),
        )
    )
    with pytest.raises(ApiException, match="empty wiki page"):
        await client.get_page("projects/a")
    with pytest.raises(ApiException, match="empty wiki status"):
        await client.get_status()
    with pytest.raises(ApiException, match="empty wiki page"):
        await client.upsert_page("projects/a", title="A")
    with pytest.raises(ApiException, match="empty wiki lint issue"):
        await client.resolve_lint_issue(1)

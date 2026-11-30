"""HTTP platform tests for `supernote.server.components.api_keys.http`."""

from __future__ import annotations

import hashlib

from pytest_aiohttp import AiohttpClient

from supernote.models.user import UserRegisterDTO
from supernote.server.core import ServerCore
from tests.server.components.conftest import LoadComponents


async def test_api_keys_http_crud_and_interactive_session_boundary(
    component_core: ServerCore,
    load_components: LoadComponents,
    aiohttp_client: AiohttpClient,
) -> None:
    """`/api/extended/keys*` supports list, create, revoke for interactive sessions and blocks API keys."""
    await load_components("auth", "http", "api_keys")
    client = await aiohttp_client(component_core.app)

    await component_core.user_service.register(
        UserRegisterDTO(
            email="http-keys@example.com",
            password=hashlib.md5(b"password123").hexdigest(),
        )
    )
    session_jwt = await component_core.user_service.create_session(
        "http-keys@example.com"
    )
    headers = {"x-access-token": session_jwt}

    # Unauthorized request returns 401
    assert (await client.get("/api/extended/keys")).status == 401

    # Create key with invalid expiry returns 400
    bad_expiry = await client.post(
        "/api/extended/keys",
        json={"name": "Bad", "expiresInDays": 0},
        headers=headers,
    )
    assert bad_expiry.status == 400

    # Create valid key
    created_resp = await client.post(
        "/api/extended/keys",
        json={"name": "Automation", "expiresInDays": 30},
        headers=headers,
    )
    assert created_resp.status == 200
    created = await created_resp.json()
    key_id = created["id"]
    raw_key = created["key"]
    assert raw_key.startswith("sn_")

    # Static API key itself is forbidden on @interactive_session_only key endpoints
    api_key_headers = {"Authorization": f"Bearer {raw_key}"}
    assert (
        await client.get("/api/extended/keys", headers=api_key_headers)
    ).status == 403

    # List returns the created key
    list_resp = await client.get("/api/extended/keys", headers=headers)
    assert list_resp.status == 200
    listed = await list_resp.json()
    assert [k["id"] for k in listed["keys"]] == [key_id]

    # Revoke succeeds once and 404s on repeat
    assert (
        await client.delete(f"/api/extended/keys/{key_id}", headers=headers)
    ).status == 200
    assert (
        await client.delete(f"/api/extended/keys/{key_id}", headers=headers)
    ).status == 404

"""Tests for application-level functionality including proxy header handling.

These tests verify that the server correctly handles X-Forwarded-* headers
when deployed behind a reverse proxy, with different proxy modes.
"""

import argparse
import asyncio
import dataclasses
import json
import logging
import os
import subprocess
import sys
from typing import Any
from unittest.mock import patch

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient
from pytest_aiohttp import AiohttpClient, AiohttpServer
from sqlalchemy import delete, select, text

from supernote.models.file_device import FileUploadApplyLocalDTO
from supernote.server.app import (
    bootstrap_ephemeral_user,
    create_app,
    run,
)
from supernote.server.components.ai import (
    EMBEDDING_MODEL_KEY,
    OCR_MODEL_KEY,
    SUMMARY_MODEL_KEY,
    TEXT_MODEL_KEY,
)
from supernote.server.components.config.service import async_save_component_config
from supernote.server.components.conversion.processor import (
    PngConversionModule,
)
from supernote.server.components.fake_ai import FakeAiComponent
from supernote.server.components.gemini import GeminiComponent
from supernote.server.components.integrity import INTEGRITY_SERVICE_KEY
from supernote.server.components.oauth import OAUTH_GRANT_STORE_KEY
from supernote.server.components.openai import OpenAIComponent
from supernote.server.components.processor import PROCESSOR_SERVICE_KEY
from supernote.server.components.search import SEARCH_SERVICE_KEY
from supernote.server.components.webhooks import WebhooksComponent
from supernote.server.config import AiConfig, ModelConfig, ProviderConfig, ServerConfig
from supernote.server.core import ComponentLoader, ServerCore
from supernote.server.db.models.user import UserDO
from supernote.server.events import Event
from supernote.server.keys import (
    COMPONENT_LOADER_KEY,
    COORDINATION_SERVICE_KEY,
    CORE_KEY,
    EVENT_BUS_KEY,
    SESSION_MANAGER_KEY,
    USER_SERVICE_KEY,
)
from supernote.server.trace import ACCESS_LOG_FORMAT, SanitizedAccessLogger


def test_import_does_not_load_optional_or_component_modules() -> None:
    """Importing the server bootstrap module should not eagerly import optional SDKs
    (`google-genai`, issue #106) or dynamic component subpackages.

    Run in a fresh subprocess so the check isn't polluted by other tests in this
    session having already imported those modules.
    """
    check = (
        "import json, sys, supernote.server.app; "
        "print(json.dumps({"
        "'genai': sorted(m for m in sys.modules if m == 'google.genai' or m.startswith('google.genai.')),"
        "'components': sorted(m for m in sys.modules if m.startswith('supernote.server.components.'))"
        "}))"
    )
    result = subprocess.run(
        [sys.executable, "-c", check],
        capture_output=True,
        text=True,
        check=True,
    )
    loaded = json.loads(result.stdout.strip())
    assert loaded["genai"] == [], (
        f"google-genai modules unexpectedly loaded: {loaded['genai']}"
    )
    assert loaded["components"] == [], (
        "Component subpackages unexpectedly loaded at runtime when importing "
        f"supernote.server.app: {loaded['components']}"
    )


# Test for default proxy mode (disabled)
async def test_proxy_headers_ignored_by_default(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """Verify that proxy headers are ignored when proxy_mode is None (default)."""

    payload = FileUploadApplyLocalDTO(
        equipment_no="TEST_DEVICE",
        file_name="test_default.note",
        path="/",
        size="1234",
    ).to_dict()

    # Send proxy headers (should be ignored)
    proxy_headers = {
        "X-Forwarded-Proto": "https",
        "X-Forwarded-Host": "malicious-domain.com",
        **auth_headers,
    }

    resp = await client.post(
        "/api/file/3/files/upload/apply", json=payload, headers=proxy_headers
    )
    assert resp.status == 200
    data = await resp.json()

    full_upload_url = data.get("fullUploadUrl")
    assert full_upload_url is not None

    # Should NOT use forwarded headers, should use actual test client host
    assert not full_upload_url.startswith("https://malicious-domain.com"), (
        f"Proxy headers should be ignored by default, got: {full_upload_url}"
    )
    # Should use the test server's actual scheme and host
    assert (
        "http://127.0.0.1" in full_upload_url or "http://localhost" in full_upload_url
    )


@pytest.mark.parametrize("proxy_mode", ["relaxed"])
async def test_upload_url_proxy_headers_relaxed(
    client: TestClient, auth_headers: dict[str, str], proxy_mode: str
) -> None:
    """Verify that upload URLs respect X-Forwarded headers in relaxed mode."""

    # Payload for upload apply
    payload = FileUploadApplyLocalDTO(
        equipment_no="TEST_DEVICE",
        file_name="test_proxy.note",
        path="/",
        size="1234",
    ).to_dict()

    # Headers mocking a proxy
    proxy_headers = {
        "X-Forwarded-Proto": "https",
        "X-Forwarded-Host": "my-public-domain.com",
        **auth_headers,
    }

    resp = await client.post(
        "/api/file/3/files/upload/apply", json=payload, headers=proxy_headers
    )
    assert resp.status == 200
    data = await resp.json()

    full_upload_url = data.get("fullUploadUrl")
    assert full_upload_url is not None

    # Verification: Should use forwarded headers
    assert full_upload_url.startswith("https://my-public-domain.com"), (
        f"Got URL: {full_upload_url}"
    )


@pytest.mark.parametrize("proxy_mode", ["relaxed"])
async def test_upload_url_no_proxy_headers(
    client: TestClient, auth_headers: dict[str, str], proxy_mode: str
) -> None:
    """Verify that upload URLs work without proxy headers."""

    payload = FileUploadApplyLocalDTO(
        equipment_no="TEST_DEVICE",
        file_name="test_no_proxy.note",
        path="/",
        size="1234",
    ).to_dict()

    resp = await client.post(
        "/api/file/3/files/upload/apply", json=payload, headers=auth_headers
    )
    assert resp.status == 200
    data = await resp.json()

    full_upload_url = data.get("fullUploadUrl")
    assert full_upload_url is not None

    # Should use the test client's host (127.0.0.1 or similar)
    assert "http://127.0.0.1:" in full_upload_url


@pytest.mark.parametrize("proxy_mode", ["relaxed"])
async def test_upload_url_with_port_in_forwarded_host(
    client: TestClient, auth_headers: dict[str, str], proxy_mode: str
) -> None:
    """Verify that upload URLs respect X-Forwarded-Host with port."""

    payload = FileUploadApplyLocalDTO(
        equipment_no="TEST_DEVICE",
        file_name="test_port.note",
        path="/",
        size="1234",
    ).to_dict()

    # Headers with port in host
    proxy_headers = {
        "X-Forwarded-Proto": "http",
        "X-Forwarded-Host": "localhost:9888",
        **auth_headers,
    }

    resp = await client.post(
        "/api/file/3/files/upload/apply", json=payload, headers=proxy_headers
    )
    assert resp.status == 200
    data = await resp.json()

    full_upload_url = data.get("fullUploadUrl")
    assert full_upload_url is not None

    # Should use forwarded host with port
    assert full_upload_url.startswith("http://localhost:9888"), (
        f"Got URL: {full_upload_url}"
    )


@pytest.mark.parametrize(
    "path",
    [
        "/",
        "/static/style.css",
        "/static/js/main.js",
        "/static/js/api/http.js",
        "/static/js/composables/useToast.js",
    ],
)
async def test_static_frontend_cache_control_no_cache(
    client: TestClient, path: str
) -> None:
    """Verify that index.html and /static/ assets set Cache-Control: no-cache."""
    resp = await client.get(path)
    assert resp.status == 200
    assert resp.headers.get("Cache-Control") == "no-cache"


async def test_static_frontend_disabled_when_web_enabled_false(
    aiohttp_client: AiohttpClient,
    server_config: ServerConfig,
    session_manager: Any,
) -> None:
    """Verify that index and static routes are not registered when web_enabled is False."""
    disabled_config = dataclasses.replace(server_config, web_enabled=False)
    app = create_app(disabled_config)
    client = await aiohttp_client(app)

    resp = await client.get("/")
    assert resp.status == 404

    resp = await client.get("/static/js/api/http.js")
    assert resp.status == 404


@pytest.mark.parametrize(
    ("web_enabled", "web_notebook_preview", "gemini_api_key", "expected_png"),
    [
        (False, False, "fake-key", True),
        (True, True, None, True),
        (True, False, None, False),
        (False, True, None, False),
    ],
)
async def test_png_module_registration_matrix(
    aiohttp_client: AiohttpClient,
    server_config: ServerConfig,
    session_manager: Any,
    web_enabled: bool,
    web_notebook_preview: bool,
    gemini_api_key: str | None,
    expected_png: bool,
) -> None:
    """Verify PngConversionModule is only enabled when OCR or web notebook preview is active."""
    cfg = dataclasses.replace(
        server_config,
        web_enabled=web_enabled,
        web_notebook_preview=web_notebook_preview,
        gemini_api_key=gemini_api_key,
    )
    app = create_app(cfg)
    await aiohttp_client(app)
    page_modules = app[PROCESSOR_SERVICE_KEY].page_modules
    has_png = any(
        isinstance(m, PngConversionModule) and m.enabled for m in page_modules
    )
    assert has_png is expected_png


async def test_bootstrap_ephemeral_user(client: TestClient) -> None:
    """Verify bootstrap_ephemeral_user registers debug@example.com as an admin with system folders."""
    assert client.app is not None
    session_manager = client.app[SESSION_MANAGER_KEY]
    async with session_manager.session() as session:
        await session.execute(delete(UserDO))
        await session.commit()

    await bootstrap_ephemeral_user(client.app)

    async with session_manager.session() as session:
        user = (
            await session.execute(
                select(UserDO).where(UserDO.email == "debug@example.com")
            )
        ).scalar_one()
        assert user.is_admin is True

    integrity_service = client.app[INTEGRITY_SERVICE_KEY]
    report = await integrity_service.verify_user_storage(user.id)
    assert report.scanned == 8
    assert report.ok == 8


def test_run_configures_default_info_level_and_sanitized_access_logger(
    server_config: ServerConfig,
) -> None:
    """Verify run() defaults root logging to INFO and wires SanitizedAccessLogger into web.run_app."""
    cfg = dataclasses.replace(server_config, log_level="INFO")
    captured_kwargs: dict[str, Any] = {}

    def fake_run_app(app: Any, **kwargs: Any) -> None:
        captured_kwargs["app"] = app
        captured_kwargs.update(kwargs)

    with (
        patch.dict(os.environ, {}, clear=False),
        patch.object(ServerConfig, "load", return_value=cfg),
        patch("supernote.server.app.web.run_app", fake_run_app),
    ):
        os.environ.pop("SUPERNOTE_LOG_LEVEL", None)
        run(argparse.Namespace(config_dir=None))

    assert logging.getLogger().level == logging.INFO
    assert logging.getLogger("aiosqlite").level == logging.INFO
    assert logging.getLogger("asyncio").level == logging.INFO
    assert captured_kwargs["access_log_class"] is SanitizedAccessLogger
    assert captured_kwargs["access_log_format"] == ACCESS_LOG_FORMAT


def test_run_respects_config_and_env_log_level(
    server_config: ServerConfig,
) -> None:
    """Verify run() applies config.log_level while keeping noisy library loggers at INFO+."""
    try:
        with patch("supernote.server.app.web.run_app", lambda *_a, **_kw: None):
            debug_cfg = dataclasses.replace(server_config, log_level="DEBUG")
            with (
                patch.dict(os.environ, {}, clear=False),
                patch.object(ServerConfig, "load", return_value=debug_cfg),
            ):
                os.environ.pop("SUPERNOTE_LOG_LEVEL", None)
                run(argparse.Namespace(config_dir=None))
            assert logging.getLogger().level == logging.DEBUG
            assert logging.getLogger("aiosqlite").level == logging.INFO
            assert logging.getLogger("asyncio").level == logging.INFO

            warn_cfg = dataclasses.replace(server_config, log_level="WARNING")
            with (
                patch.dict(os.environ, {"SUPERNOTE_LOG_LEVEL": "WARNING"}),
                patch.object(ServerConfig, "load", return_value=warn_cfg),
            ):
                run(argparse.Namespace(config_dir=None))
            assert logging.getLogger().level == logging.WARNING
            assert logging.getLogger("aiosqlite").level == logging.WARNING
            assert logging.getLogger("asyncio").level == logging.WARNING
    finally:
        logging.getLogger().setLevel(logging.INFO)
        logging.getLogger("aiosqlite").setLevel(logging.INFO)
        logging.getLogger("asyncio").setLevel(logging.INFO)


async def test_jwt_auth_middleware_blocks_api_key_on_interactive_route(
    client: TestClient,
    auth_headers: dict[str, str],
) -> None:
    """Verify jwt_auth_middleware rejects static API keys on @interactive_session_only handlers."""
    create_resp = await client.post(
        "/api/extended/keys",
        json={"name": "Middleware Check"},
        headers=auth_headers,
    )
    assert create_resp.status == 200
    raw_key = (await create_resp.json())["key"]
    api_key_headers = {"Authorization": f"Bearer {raw_key}"}

    # Standard API route succeeds with Bearer API key
    ok_resp = await client.post(
        "/api/file/capacity/query", json={}, headers=api_key_headers
    )
    assert ok_resp.status == 200

    # @interactive_session_only route returns 403 before reaching the handler
    forbidden_resp = await client.get("/api/extended/keys", headers=api_key_headers)
    assert forbidden_resp.status == 403
    assert "Interactive session required" in (await forbidden_resp.json())["errorMsg"]


@pytest.mark.parametrize("mcp_enabled", [True])
async def test_jwt_auth_middleware_accepts_oauth_token_on_file_apis_and_blocks_interactive_route(
    client: TestClient,
    create_test_user: None,
) -> None:
    """Verify OAuth 2.1 Bearer tokens authenticate file/extended APIs and are blocked on @interactive_session_only routes."""
    user_service = client.app[USER_SERVICE_KEY]
    user_id = await user_service.get_user_id("test@example.com")

    grant_store = client.app[OAUTH_GRANT_STORE_KEY]
    oauth_token, _ = await grant_store.create_grant(
        user_id, "composer_app", ["supernote:all"]
    )
    oauth_headers = {"Authorization": f"Bearer {oauth_token}"}

    # File and extended REST endpoints succeed with OAuth 2.1 Bearer token
    list_resp = await client.post(
        "/api/file/list/query",
        json={"directoryId": 0, "pageNo": 1, "pageSize": 20},
        headers=oauth_headers,
    )
    assert list_resp.status == 200
    assert (await list_resp.json())["success"] is True

    events_resp = await client.get("/api/extended/events", headers=oauth_headers)
    assert events_resp.status == 200

    # @interactive_session_only routes remain forbidden (403)
    forbidden_resp = await client.get("/api/extended/keys", headers=oauth_headers)
    assert forbidden_resp.status == 403
    assert "Interactive session required" in (await forbidden_resp.json())["errorMsg"]


async def test_create_app_wires_server_core_and_skips_disabled_webhooks(
    aiohttp_client: AiohttpClient,
    server_config: ServerConfig,
    session_manager: Any,
) -> None:
    """Verify `create_app` exposes `ServerCore` + `ComponentLoader` and omits disabled webhooks."""
    config = dataclasses.replace(server_config, web_enabled=False)
    app = create_app(config)

    assert isinstance(app[CORE_KEY], ServerCore)
    assert isinstance(app[COMPONENT_LOADER_KEY], ComponentLoader)
    assert app[COMPONENT_LOADER_KEY].get("webhooks") is None

    test_client = await aiohttp_client(app)
    resp = await test_client.get("/api/health")
    assert resp.status == 200


async def test_create_app_registers_and_runs_webhooks_component_when_enabled(
    aiohttp_client: AiohttpClient,
    server_config: ServerConfig,
    session_manager: Any,
) -> None:
    """Verify enabled webhooks are registered and started via `ComponentLoader`."""
    config = dataclasses.replace(
        server_config,
        web_enabled=False,
        webhooks={
            "enabled": True,
            "endpoints": [
                {
                    "url": "http://127.0.0.1:9999/hook",
                    "user": "test@example.com",
                    "secret": "secret",
                }
            ],
        },
    )
    app = create_app(config)

    comp = app[COMPONENT_LOADER_KEY].get("webhooks")
    assert isinstance(comp, WebhooksComponent)

    test_client = await aiohttp_client(app)
    resp = await test_client.get("/api/health")
    assert resp.status == 200


async def test_create_app_loads_fake_ai_only_when_configured(
    aiohttp_client: AiohttpClient,
    server_config: ServerConfig,
    session_manager: Any,
) -> None:
    """Verify `create_app` registers `fake_ai` only when configured and resolves models via `AiRegistrar` on startup."""
    default_app = create_app(dataclasses.replace(server_config, web_enabled=False))
    assert default_app[COMPONENT_LOADER_KEY].get("fake_ai") is None

    fake_config = dataclasses.replace(
        server_config,
        web_enabled=False,
        ai=AiConfig(
            providers={"local_fake": ProviderConfig(type="Fake_Ai")},
            ocr=ModelConfig(provider="local_fake", model="fake-ocr"),
            embedding=ModelConfig(provider="local_fake", model="fake-embed"),
        ),
    )
    fake_app = create_app(fake_config)
    assert isinstance(fake_app[COMPONENT_LOADER_KEY].get("fake_ai"), FakeAiComponent)

    await aiohttp_client(fake_app)
    ocr_model = fake_app[OCR_MODEL_KEY]
    assert ocr_model is not None
    assert ocr_model.model_id == "fake-ocr"
    assert fake_app[EMBEDDING_MODEL_KEY] is not None
    assert fake_app[SEARCH_SERVICE_KEY].embedding_model is fake_app[EMBEDDING_MODEL_KEY]


async def test_startup_loads_db_persisted_component_when_not_overridden_by_yaml_or_env(
    aiohttp_client: AiohttpClient,
    server_config: ServerConfig,
    session_manager: Any,
) -> None:
    """Verify `on_startup` resolves DB-persisted component config and enables opt-in components."""
    config = dataclasses.replace(server_config, web_enabled=False)
    app = create_app(config)
    assert app[COMPONENT_LOADER_KEY].get("webhooks") is None

    await async_save_component_config(
        app[COORDINATION_SERVICE_KEY],
        "webhooks",
        {
            "enabled": True,
            "endpoints": [
                {
                    "url": "http://127.0.0.1:9999/db-startup-hook",
                    "user": "test@example.com",
                    "secret": "db-secret",
                }
            ],
        },
    )

    await aiohttp_client(app)
    comp = app[COMPONENT_LOADER_KEY].get("webhooks")
    assert isinstance(comp, WebhooksComponent)


async def test_app_shutdown_closes_shared_ai_backend_sessions(
    aiohttp_client: AiohttpClient,
    aiohttp_server: AiohttpServer,
    server_config: ServerConfig,
    session_manager: Any,
) -> None:
    """App shutdown closes open OpenAI and Gemini HTTP sessions without leaking."""

    async def handle_openai_chat(request: web.Request) -> web.Response:
        return web.json_response({"choices": [{"message": {"content": "transcribed"}}]})

    async def handle_gemini_generate(request: web.Request) -> web.Response:
        return web.json_response(
            {"candidates": [{"content": {"parts": [{"text": '{"ok": true}'}]}}]}
        )

    fake_ai_app = web.Application()
    fake_ai_app.router.add_post("/v1/chat/completions", handle_openai_chat)
    fake_ai_app.router.add_post(
        "/v1beta/models/{model}:generateContent", handle_gemini_generate
    )
    ai_srv = await aiohttp_server(fake_ai_app)

    config = dataclasses.replace(
        server_config,
        web_enabled=False,
        ai=AiConfig(
            providers={
                "openai": ProviderConfig(base_url=str(ai_srv.make_url("/v1"))),
                "gemini": ProviderConfig(
                    api_key="test-key", base_url=str(ai_srv.make_url("/"))
                ),
            },
            ocr=ModelConfig(provider="openai", model="gemma-vision"),
            summary=ModelConfig(provider="openai", model="gemma"),
            embedding=ModelConfig(provider="openai", model="nomic-embed-text"),
            text=ModelConfig(provider="gemini", model="gemini-2.0-flash"),
        ),
    )
    app = create_app(config)
    test_client = await aiohttp_client(app)

    ocr_model = app[OCR_MODEL_KEY]
    summary_model = app[SUMMARY_MODEL_KEY]
    embedding_model = app[EMBEDDING_MODEL_KEY]
    text_model = app[TEXT_MODEL_KEY]
    assert ocr_model is not None
    assert summary_model is not None
    assert embedding_model is not None
    assert text_model is not None

    openai_comp = app[COMPONENT_LOADER_KEY].get("openai")
    gemini_comp = app[COMPONENT_LOADER_KEY].get("gemini")
    assert isinstance(openai_comp, OpenAIComponent)
    assert isinstance(gemini_comp, GeminiComponent)
    openai_session = openai_comp.session
    gemini_session = gemini_comp.session
    assert openai_session is not None
    assert gemini_session is not None
    assert list(gemini_comp._backends) == ["gemini"]
    gemini_backend = gemini_comp._backends["gemini"]
    assert gemini_backend._session is gemini_session

    assert await ocr_model.extract_text(b"png", "hi") == "transcribed"
    assert await text_model.generate_json("hi", response_schema={"type": "object"}) == {
        "ok": True
    }

    assert not openai_session.closed
    assert not gemini_session.closed
    assert gemini_backend._client is not None

    await test_client.close()
    assert openai_session.closed
    assert gemini_session.closed
    assert gemini_backend._client is None


async def test_app_shutdown_drains_event_bus_before_closing_db(
    aiohttp_client: AiohttpClient,
    server_config: ServerConfig,
    session_manager: Any,
) -> None:
    """App shutdown drains in-flight background event handlers before closing the DB."""
    app = create_app(dataclasses.replace(server_config, web_enabled=False))
    test_client = await aiohttp_client(app)

    event_bus = app[EVENT_BUS_KEY]
    app_session_manager = app[SESSION_MANAGER_KEY]
    handler_started = asyncio.Event()
    release_handler = asyncio.Event()
    order: list[str] = []

    async def slow_db_handler(_event: Event) -> None:
        handler_started.set()
        await release_handler.wait()
        async with app_session_manager.session() as session:
            await session.execute(text("SELECT 1"))
        order.append("handler_done")

    orig_close = app_session_manager.close

    async def tracked_close() -> None:
        order.append("db_close")
        await orig_close()

    event_bus.subscribe(Event, slow_db_handler)
    with patch.object(app_session_manager, "close", side_effect=tracked_close):
        await event_bus.publish(Event())
        async with asyncio.timeout(2.0):
            await handler_started.wait()

        close_task = asyncio.create_task(test_client.close())
        await asyncio.sleep(0.05)
        assert order == []
        assert not close_task.done()

        release_handler.set()
        async with asyncio.timeout(2.0):
            await close_task

    assert order == ["handler_done", "db_close"]

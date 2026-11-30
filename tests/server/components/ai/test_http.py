"""HTTP platform tests for `supernote.server.components.ai.http` (`GET /api/extended/ai/status`)."""

from __future__ import annotations

from pytest_aiohttp import AiohttpClient

from supernote.server.ai.base import AIError
from supernote.server.components.ai import AiComponent
from supernote.server.config import AiConfig, ModelConfig, ProviderConfig
from supernote.server.core import ServerCore
from tests.server.components.conftest import LoadComponents


async def test_ai_status_endpoint_requires_auth_and_reports_unconfigured_models(
    component_core: ServerCore,
    load_components: LoadComponents,
    aiohttp_client: AiohttpClient,
    auth_headers: dict[str, str],
) -> None:
    await load_components("http", "ai", "fake_ai")
    client = await aiohttp_client(component_core.app)

    unauth = await client.get("/api/extended/ai/status")
    assert unauth.status == 401

    resp = await client.get("/api/extended/ai/status", headers=auth_headers)
    assert resp.status == 200
    assert await resp.json() == {
        "success": True,
        "errorCode": None,
        "errorMsg": None,
        "hasApiKey": False,
        "ocrEnabled": False,
        "ocrModel": None,
        "summaryEnabled": False,
        "summaryModel": None,
        "vectorSearchEnabled": False,
        "embeddingModel": None,
        "textEnabled": False,
        "textModel": None,
        "model": None,
    }


async def test_ai_status_endpoint_reports_configured_models(
    component_core: ServerCore,
    load_components: LoadComponents,
    aiohttp_client: AiohttpClient,
    auth_headers: dict[str, str],
) -> None:
    component_core.config.ai = AiConfig(
        providers={"fake_ai": ProviderConfig()},
        ocr=ModelConfig(provider="fake_ai", model="fake-ocr"),
        summary=ModelConfig(provider="fake_ai", model="fake-summary"),
        embedding=ModelConfig(provider="fake_ai", model="fake-embed"),
    )

    await load_components("http", "ai", "fake_ai")
    client = await aiohttp_client(component_core.app)

    resp = await client.get("/api/extended/ai/status", headers=auth_headers)
    assert resp.status == 200
    assert await resp.json() == {
        "success": True,
        "errorCode": None,
        "errorMsg": None,
        "hasApiKey": True,
        "ocrEnabled": True,
        "ocrModel": "fake-ocr",
        "summaryEnabled": True,
        "summaryModel": "fake-summary",
        "vectorSearchEnabled": True,
        "embeddingModel": "fake-embed",
        "textEnabled": True,
        "textModel": "fake-summary",
        "model": "fake-ocr",
    }


async def test_ai_status_endpoint_reports_explicit_text_model(
    component_core: ServerCore,
    load_components: LoadComponents,
    aiohttp_client: AiohttpClient,
    auth_headers: dict[str, str],
) -> None:
    component_core.config.ai = AiConfig(
        providers={"fake_ai": ProviderConfig()},
        summary=ModelConfig(provider="fake_ai", model="fake-summary"),
        text=ModelConfig(provider="fake_ai", model="fake-text"),
    )

    await load_components("http", "ai", "fake_ai")
    client = await aiohttp_client(component_core.app)

    resp = await client.get("/api/extended/ai/status", headers=auth_headers)
    assert resp.status == 200
    data = await resp.json()
    assert data["summaryEnabled"] is True
    assert data["summaryModel"] == "fake-summary"
    assert data["textEnabled"] is True
    assert data["textModel"] == "fake-text"


async def test_ai_models_endpoint_requires_admin(
    component_core: ServerCore,
    load_components: LoadComponents,
    aiohttp_client: AiohttpClient,
    auth_headers: dict[str, str],
) -> None:
    """`GET /api/extended/ai/models` rejects unauthenticated (401) and non-admin (403) callers."""
    await load_components("http", "ai", "fake_ai")
    client = await aiohttp_client(component_core.app)

    assert (await client.get("/api/extended/ai/models")).status == 401
    assert (
        await client.get("/api/extended/ai/models", headers=auth_headers)
    ).status == 403


async def test_ai_models_endpoint_discovers_providers_and_degrades_gracefully(
    component_core: ServerCore,
    load_components: LoadComponents,
    aiohttp_client: AiohttpClient,
    auth_headers: dict[str, str],
    admin_user_id: int,
) -> None:
    """Admin `GET /api/extended/ai/models` returns discovered models and isolates per-provider errors."""
    del admin_user_id
    loader = await load_components("http", "ai", "fake_ai")
    ai_comp = loader.get("ai")
    assert isinstance(ai_comp, AiComponent)

    # Register a second singleton provider that fails discovery to verify graceful degradation.
    async def _failing_lister(_provider: str) -> list[str]:
        raise AIError("connection refused")

    async def _timeout_lister(_provider: str) -> list[str]:
        raise TimeoutError

    async def _unconfigured_lister(_provider: str) -> list[str] | None:
        return None

    registrar = ai_comp.get_platform_registrar()
    registrar.register_ocr("broken", lambda _p, _m: None)
    registrar.register_model_lister("broken", _failing_lister, singleton=True)
    registrar.register_ocr("slow", lambda _p, _m: None)
    registrar.register_model_lister("slow", _timeout_lister, singleton=True)
    registrar.register_ocr("empty", lambda _p, _m: None)
    registrar.register_model_lister("empty", _unconfigured_lister, singleton=True)

    client = await aiohttp_client(component_core.app)
    resp = await client.get("/api/extended/ai/models", headers=auth_headers)
    assert resp.status == 200
    assert await resp.json() == {
        "success": True,
        "errorCode": None,
        "errorMsg": None,
        "providers": [
            {
                "name": "broken",
                "providerType": "broken",
                "capabilities": ["ocr"],
                "models": [],
                "defaultModels": {},
                "error": "connection refused",
            },
            {
                "name": "fake_ai",
                "providerType": "fake_ai",
                "capabilities": ["ocr", "summary", "embedding", "text"],
                "models": ["fake-embed", "fake-ocr", "fake-summary", "fake-text"],
                "defaultModels": {},
                "error": None,
            },
            {
                "name": "slow",
                "providerType": "slow",
                "capabilities": ["ocr"],
                "models": [],
                "defaultModels": {},
                "error": "Timed out after 10s listing models",
            },
        ],
    }

"""HTTP round-trip tests for `supernote.client.wiki` (`WikiClient`)."""

from __future__ import annotations

from typing import Any

import pytest
from aiohttp import web
from pytest_aiohttp import AiohttpClient

from supernote.client.auth import ConstantAuth
from supernote.client.client import Client
from supernote.client.exceptions import ApiException
from supernote.client.wiki import WikiClient, _encode_slug
from supernote.models.wiki import (
    WikiCompileMode,
    WikiCompileResponseVO,
    WikiDeleteResponseVO,
    WikiDiagnosticsResponseVO,
    WikiDryRunResponseVO,
    WikiLintIssueDTO,
    WikiLintIssueResponseVO,
    WikiLintListVO,
    WikiNotebookCoverageDTO,
    WikiPageDTO,
    WikiPageListVO,
    WikiPageResponseVO,
    WikiRevisionDTO,
    WikiRevisionsResponseVO,
    WikiSearchHitDTO,
    WikiSearchResponseVO,
    WikiSourceRefDTO,
    WikiSourceType,
    WikiStatusDTO,
    WikiStatusResponseVO,
)


def _sample_page() -> WikiPageDTO:
    return WikiPageDTO(
        page_id=1,
        slug="projects/q3-plan",
        title="Q3 Plan",
        page_kind="project",
        summary="Quarterly plan",
        body_md="# Q3 Plan\n",
        claims=[{"text": "Launch in Q3"}],
        edit_policy="auto",
        last_author_kind="user",
        version=2,
        create_time=1_700_000_000_000,
        update_time=1_700_000_000_100,
    )


def _sample_lint_issue(status: str = "open") -> WikiLintIssueDTO:
    return WikiLintIssueDTO(
        issue_id=7,
        dedup_key="broken-link:projects/q3-plan",
        issue_type="broken_link",
        severity="warning",
        page_id=1,
        target_page_id=None,
        description="Broken wikilink",
        proposal=None,
        status=status,
        create_time=1_700_000_000_000,
        update_time=1_700_000_000_200,
    )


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


async def test_wiki_client_endpoints(aiohttp_client: AiohttpClient) -> None:
    """Exercise all WikiClient methods over real HTTP requests and typed VOs."""
    page = _sample_page()
    revision = WikiRevisionDTO(
        revision_id=10,
        page_id=1,
        revision_no=2,
        title="Q3 Plan",
        body_md="# Q3 Plan\n",
        claims=[],
        author_kind="user",
        author_ref="user:web",
        change_summary="update",
        source_event_seq=None,
        create_time=1_700_000_000_100,
    )
    hit = WikiSearchHitDTO(
        slug="projects/q3-plan",
        title="Q3 Plan",
        page_kind="project",
        summary="Quarterly plan",
        score=0.95,
    )
    status = WikiStatusDTO(
        page_count=1,
        open_lint_count=1,
        last_sync_token="djE6MTA",
        pending_events_since_lint=0,
        tokens_used_day=120,
        budget_day_utc="2026-11-29",
        status="idle",
        last_error=None,
    )
    coverage = WikiNotebookCoverageDTO(
        file_id="9",
        file_name="Plan.note",
        ocr_pages=3,
        cited_pages=2,
        avg_chars_per_page=420,
        cited_slugs=["projects/q3-plan"],
    )
    recorded: list[tuple[str, str, dict[str, str], Any]] = []

    async def handle_list_pages(request: web.Request) -> web.Response:
        recorded.append((request.method, request.path, dict(request.query), None))
        return web.json_response(WikiPageListVO(pages=[page]).to_dict())

    async def handle_get_page(request: web.Request) -> web.Response:
        recorded.append((request.method, request.path, dict(request.query), None))
        return web.json_response(WikiPageResponseVO(page=page).to_dict())

    async def handle_put_page(request: web.Request) -> web.Response:
        recorded.append(
            (request.method, request.path, dict(request.query), await request.json())
        )
        return web.json_response(WikiPageResponseVO(page=page).to_dict())

    async def handle_delete_page(request: web.Request) -> web.Response:
        recorded.append((request.method, request.path, dict(request.query), None))
        return web.json_response(WikiDeleteResponseVO(deleted=True).to_dict())

    async def handle_revisions(request: web.Request) -> web.Response:
        recorded.append((request.method, request.path, dict(request.query), None))
        return web.json_response(
            WikiRevisionsResponseVO(revisions=[revision]).to_dict()
        )

    async def handle_search(request: web.Request) -> web.Response:
        recorded.append((request.method, request.path, dict(request.query), None))
        return web.json_response(WikiSearchResponseVO(hits=[hit]).to_dict())

    async def handle_status(request: web.Request) -> web.Response:
        recorded.append((request.method, request.path, dict(request.query), None))
        return web.json_response(WikiStatusResponseVO(status=status).to_dict())

    async def handle_diagnostics(request: web.Request) -> web.Response:
        recorded.append((request.method, request.path, dict(request.query), None))
        return web.json_response(
            WikiDiagnosticsResponseVO(notebooks=[coverage]).to_dict()
        )

    async def handle_dry_run(request: web.Request) -> web.Response:
        recorded.append(
            (request.method, request.path, dict(request.query), await request.json())
        )
        return web.json_response(
            WikiDryRunResponseVO(
                candidate_slugs=["projects/q3-plan"],
                lint_proposals_count=1,
                elapsed_ms=42,
            ).to_dict()
        )

    async def handle_compile(request: web.Request) -> web.Response:
        recorded.append(
            (request.method, request.path, dict(request.query), await request.json())
        )
        return web.json_response(
            WikiCompileResponseVO(
                mode=WikiCompileMode.BACKFILL,
                files_processed=["Plan.note"],
                pages_updated=2,
            ).to_dict()
        )

    async def handle_list_lint(request: web.Request) -> web.Response:
        recorded.append((request.method, request.path, dict(request.query), None))
        return web.json_response(
            WikiLintListVO(issues=[_sample_lint_issue("open")]).to_dict()
        )

    async def handle_resolve_lint(request: web.Request) -> web.Response:
        recorded.append(
            (request.method, request.path, dict(request.query), await request.json())
        )
        return web.json_response(
            WikiLintIssueResponseVO(issue=_sample_lint_issue("dismissed")).to_dict()
        )

    async def handle_export_md(request: web.Request) -> web.Response:
        recorded.append((request.method, request.path, dict(request.query), None))
        return web.Response(text="# Q3 Plan\n", content_type="text/markdown")

    async def handle_export_zip(request: web.Request) -> web.Response:
        recorded.append((request.method, request.path, dict(request.query), None))
        return web.Response(body=b"PK\x03\x04zip", content_type="application/zip")

    app = web.Application()
    app.router.add_get("/api/csrf", _handle_csrf)
    app.router.add_get("/api/extended/wiki/pages", handle_list_pages)
    app.router.add_get("/api/extended/wiki/pages/{slug:.+}", handle_get_page)
    app.router.add_put("/api/extended/wiki/pages/{slug:.+}", handle_put_page)
    app.router.add_delete("/api/extended/wiki/pages/{slug:.+}", handle_delete_page)
    app.router.add_get("/api/extended/wiki/revisions/{slug:.+}", handle_revisions)
    app.router.add_get("/api/extended/wiki/search", handle_search)
    app.router.add_get("/api/extended/wiki/status", handle_status)
    app.router.add_get("/api/extended/wiki/diagnostics", handle_diagnostics)
    app.router.add_post("/api/extended/wiki/diagnostics/dry-run", handle_dry_run)
    app.router.add_post("/api/extended/wiki/compile", handle_compile)
    app.router.add_get("/api/extended/wiki/lint", handle_list_lint)
    app.router.add_post(
        "/api/extended/wiki/lint/{issue_id}/resolve", handle_resolve_lint
    )
    app.router.add_get("/api/extended/wiki/export.zip", handle_export_zip)
    app.router.add_get("/api/extended/wiki/export/{slug:.+}.md", handle_export_md)
    test_client = await aiohttp_client(app)

    wiki = WikiClient(
        Client(
            test_client.session,
            host=str(test_client.make_url("/")),
            auth=ConstantAuth("test-token"),
        )
    )

    assert await wiki.list_pages(page_kind="project", limit=25, offset=5) == [page]
    assert await wiki.get_page("projects/q3-plan") == page
    assert (
        await wiki.upsert_page(
            "projects/q3-plan",
            title="Q3 Plan",
            body_md="# Q3 Plan\n",
            page_kind="project",
            aliases=["q3"],
            claims=[{"text": "Launch in Q3"}],
            source_refs=[
                WikiSourceRefDTO(
                    source_type=WikiSourceType.NOTE_PAGE,
                    source_key="9:0",
                    file_id=9,
                )
            ],
            expected_version=1,
            edit_policy="protected_prose",
        )
        == page
    )
    assert await wiki.delete_page("projects/q3-plan") is True
    assert await wiki.list_revisions("projects/q3-plan") == [revision]
    assert await wiki.search("quarterly", top_k=5) == [hit]
    assert await wiki.get_status() == status
    assert await wiki.get_diagnostics() == [coverage]
    dry_run = await wiki.dry_run_compile(
        file_id=9, start_date="2026-11-01", offset_pages=2, max_pages=4
    )
    assert dry_run.candidate_slugs == ["projects/q3-plan"]
    assert dry_run.elapsed_ms == 42
    compile_res = await wiki.compile(mode="backfill", max_files=3)
    assert compile_res.mode is WikiCompileMode.BACKFILL
    assert compile_res.files_processed == ["Plan.note"]
    assert (await wiki.list_lint_issues(status="all"))[0].issue_id == 7
    assert (await wiki.resolve_lint_issue(7, status="dismissed")).status == "dismissed"
    assert await wiki.export_markdown("projects/q3-plan") == "# Q3 Plan\n"
    assert await wiki.export_zip() == b"PK\x03\x04zip"

    # Spot-check serialized query params and payloads on the wire
    assert recorded[0] == (
        "GET",
        "/api/extended/wiki/pages",
        {"limit": "25", "offset": "5", "page_kind": "project"},
        None,
    )
    assert recorded[2][3]["expected_version"] == 1
    assert recorded[2][3]["edit_policy"] == "protected_prose"
    assert recorded[5] == (
        "GET",
        "/api/extended/wiki/search",
        {"q": "quarterly", "top_k": "5"},
        None,
    )
    assert recorded[8][3] == {
        "file_id": "9",
        "start_date": "2026-11-01",
        "offset_pages": 2,
        "max_pages": 4,
    }
    assert recorded[9][3] == {"mode": "backfill", "max_files": 3}

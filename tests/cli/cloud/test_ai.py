"""Unit tests for `supernote.cli.cloud.ai`."""

import json
from pathlib import Path

import pytest
from sqlalchemy import select

from supernote.cli.cloud.ai import (
    async_cloud_insights,
    async_cloud_search,
    async_cloud_wiki_diagnostics,
    async_cloud_wiki_dry_run,
)
from supernote.cli.cloud.files import async_cloud_upload
from supernote.models.summary import AddSummaryDTO
from supernote.server.components.summary import SUMMARY_SERVICE_KEY, SummaryService
from supernote.server.db.models.file import UserFileDO
from supernote.server.db.models.note_processing import NotePageContentDO
from tests.cli.conftest import ADMIN_EMAIL, CliServerEnv


async def test_async_cloud_insights_not_found(
    cli_env: CliServerEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    """Missing notebook path exits with code 1."""
    with pytest.raises(SystemExit) as exc_info:
        await async_cloud_insights("/NOTE/Note/nonexistent.note")
    assert exc_info.value.code == 1

    captured = capsys.readouterr()
    assert "Error: File not found" in captured.out


async def test_async_cloud_insights_success(
    cli_env: CliServerEnv,
    test_note_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Displays AI summaries for an uploaded notebook."""
    await async_cloud_upload(str(test_note_path), "/NOTE/Note/my_note.note")
    capsys.readouterr()

    assert cli_env.client.app is not None
    summary_service: SummaryService = cli_env.client.app[SUMMARY_SERVICE_KEY]
    async with cli_env.session_manager.session() as session:
        user_file = (
            await session.execute(
                select(UserFileDO).where(UserFileDO.file_name == "my_note.note")
            )
        ).scalar_one()

    await summary_service.add_summary(
        ADMIN_EMAIL,
        AddSummaryDTO(
            file_id=user_file.id,
            unique_identifier="summary-insight-1",
            content="Key take-aways from meeting.",
            data_source="AI Synthesis",
            creation_time=1700000000000,
        ),
    )

    await async_cloud_insights("/NOTE/Note/my_note.note")
    captured = capsys.readouterr()
    assert "AI INSIGHTS & SYNCHRONIZED SYNTHESIS" in captured.out
    assert "Key take-aways from meeting." in captured.out


async def test_async_cloud_search_no_results_and_with_results(
    cli_env: CliServerEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    """Semantic search handles both empty and populated notebook indexes."""
    await async_cloud_search("project deadline")
    captured = capsys.readouterr()
    assert "No results found." in captured.out

    admin_id = await cli_env.user_service.get_user_id(ADMIN_EMAIL)
    async with cli_env.session_manager.session() as session:
        session.add(
            UserFileDO(
                id=501,
                user_id=admin_id,
                file_name="20250615_Project_Notes.note",
                directory_id=0,
            )
        )
        session.add(
            NotePageContentDO(
                file_id=501,
                page_index=0,
                page_id="P2025061500000000000000000",
                text_content="Deadline is end of month.",
                embedding="[1.0, 0.0, 0.0]",
                embedding_model="fake-embedding-v1",
            )
        )
        await session.commit()

    await async_cloud_search(
        "project deadline",
        top_n=5,
        name_filter="Project",
        after="2025-01-01",
        before="2025-12-31",
    )
    captured = capsys.readouterr()
    assert "Semantic Search Results for: 'project deadline'" in captured.out
    assert "20250615_Project_Notes.note" in captured.out
    assert "Deadline is end of month." in captured.out


async def test_cloud_wiki_diagnostics_and_dry_run_cli(
    cli_env: CliServerEnv,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify `cloud wiki diagnostics` and `cloud wiki dry-run` end-to-end against server."""
    await async_cloud_wiki_diagnostics()
    assert "No transcribed notebooks found." in capsys.readouterr().out

    user_id = await cli_env.user_service.get_user_id(ADMIN_EMAIL)
    assert user_id is not None
    async with cli_env.session_manager.session() as session:
        session.add(
            UserFileDO(
                id=8801,
                user_id=user_id,
                directory_id=0,
                file_name="Daily_Journal.note",
                is_folder="N",
                is_active="Y",
            )
        )
        session.add(
            NotePageContentDO(
                file_id=8801,
                page_index=0,
                page_id="P20260415080000D01",
                text_content="04.15 Daily journal entry about home solar inverter.",
            )
        )
        await session.commit()

    await async_cloud_wiki_diagnostics()
    diag_out = capsys.readouterr().out
    assert "8801" in diag_out
    assert "Daily_Journal.note" in diag_out
    assert "0/1" in diag_out

    await async_cloud_wiki_diagnostics(as_json=True)
    diag_json = json.loads(capsys.readouterr().out)
    assert len(diag_json) == 1
    assert diag_json[0]["file_id"] == "8801"
    assert diag_json[0]["ocr_pages"] == 1
    assert diag_json[0]["cited_pages"] == 0

    await async_cloud_wiki_dry_run(file_id=8801, start_date="2026-04-01", max_pages=4)
    dry_out = capsys.readouterr().out
    assert "Dry-run compile: 1 page(s) sent" in dry_out
    assert "[page01] 2026-04-15 Daily_Journal.note p.0" in dry_out

    await async_cloud_wiki_dry_run(file_id=8801, as_json=True)
    dry_json = json.loads(capsys.readouterr().out)
    assert len(dry_json["pages_sent"]) == 1
    assert dry_json["pages_sent"][0]["source_id"] == "page01"

    with pytest.raises(SystemExit) as exc_info:
        await async_cloud_wiki_dry_run(start_date="not-a-date")
    assert exc_info.value.code == 1
    assert "Error:" in capsys.readouterr().out

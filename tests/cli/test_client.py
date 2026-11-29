"""Tests for supernote.cli.client against a real in-process Supernote server."""

import argparse
import io
import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import select

from supernote.cli.client import (
    _format_socket_event_item,
    add_parser,
    api_key_override,
    async_cloud_append,
    async_cloud_download,
    async_cloud_insights,
    async_cloud_keys_create,
    async_cloud_keys_list,
    async_cloud_keys_revoke,
    async_cloud_login,
    async_cloud_ls,
    async_cloud_mkdir,
    async_cloud_rm,
    async_cloud_search,
    async_cloud_seed,
    async_cloud_socket,
    async_cloud_upload,
    async_cloud_upload_document,
    async_cloud_wiki_diagnostics,
    async_cloud_wiki_dry_run,
    create_session,
    load_cached_auth,
    server_url_override,
    setup_logging,
    subcommand_cloud_download,
    subcommand_cloud_insights,
    subcommand_cloud_keys_create,
    subcommand_cloud_keys_list,
    subcommand_cloud_keys_revoke,
    subcommand_cloud_login,
    subcommand_cloud_ls,
    subcommand_cloud_mkdir,
    subcommand_cloud_rm,
    subcommand_cloud_search,
    subcommand_cloud_socket,
    subcommand_cloud_upload,
    subcommand_cloud_wiki_diagnostics,
    subcommand_cloud_wiki_dry_run,
)
from supernote.client.auth import ConstantAuth, FileCacheAuth
from supernote.models.socket import (
    DigestMessageTemplate,
    ScheduleMessageTemplate,
    SocketIoMessageTemplate,
)
from supernote.models.summary import AddSummaryDTO
from supernote.server.components.summary import SUMMARY_SERVICE_KEY, SummaryService
from supernote.server.db.models.file import UserFileDO
from supernote.server.db.models.note_processing import NotePageContentDO

from .conftest import ADMIN_EMAIL, ADMIN_PASSWORD, CliServerEnv


def test_add_parser() -> None:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command")
    add_parser(subparsers)

    parsed = parser.parse_args(
        ["cloud", "login", "user@example.com", "--url", "http://localhost:8080"]
    )
    assert parsed.command == "cloud"
    assert parsed.cloud_command == "login"
    assert parsed.email == "user@example.com"
    assert parsed.url == "http://localhost:8080"
    assert parsed.func == subcommand_cloud_login

    parsed = parser.parse_args(["cloud", "ls", "/MyFolder"])
    assert parsed.path == "/MyFolder"
    assert parsed.func == subcommand_cloud_ls

    parsed = parser.parse_args(["cloud", "upload", "local.note", "/remote.note"])
    assert parsed.local_path == "local.note"
    assert parsed.remote_path == "/remote.note"
    assert parsed.format is None
    assert parsed.func == subcommand_cloud_upload

    parsed = parser.parse_args(
        [
            "cloud",
            "upload",
            "brief.md",
            "/NOTE/",
            "--format",
            "note",
            "--title",
            "Daily Plan",
            "--author",
            "Ada",
            "--overwrite",
        ]
    )
    assert parsed.local_path == "brief.md"
    assert parsed.remote_path == "/NOTE/"
    assert parsed.format == "note"
    assert parsed.title == "Daily Plan"
    assert parsed.author == "Ada"
    assert parsed.overwrite is True
    assert parsed.func == subcommand_cloud_upload

    parsed = parser.parse_args(["cloud", "download", "/remote.note", "local.note"])
    assert parsed.remote_path == "/remote.note"
    assert parsed.local_path == "local.note"
    assert parsed.func == subcommand_cloud_download

    parsed = parser.parse_args(["cloud", "mkdir", "/NewFolder"])
    assert parsed.path == "/NewFolder"
    assert parsed.func == subcommand_cloud_mkdir

    parsed = parser.parse_args(["cloud", "rm", "/OldFolder"])
    assert parsed.path == "/OldFolder"
    assert parsed.func == subcommand_cloud_rm

    parsed = parser.parse_args(["cloud", "insights", "/note.note"])
    assert parsed.path == "/note.note"
    assert parsed.func == subcommand_cloud_insights

    parsed = parser.parse_args(["cloud", "search", "meeting notes", "--top-n", "3"])
    assert parsed.query == "meeting notes"
    assert parsed.top_n == 3
    assert parsed.func == subcommand_cloud_search

    parsed = parser.parse_args(["cloud", "wiki", "diagnostics", "--json"])
    assert parsed.cloud_command == "wiki"
    assert parsed.wiki_command == "diagnostics"
    assert parsed.json is True
    assert parsed.func == subcommand_cloud_wiki_diagnostics

    parsed = parser.parse_args(
        [
            "cloud",
            "wiki",
            "dry-run",
            "--file-id",
            "42",
            "--start-date",
            "2026-04-01",
            "--offset",
            "8",
            "--max-pages",
            "4",
            "--json",
        ]
    )
    assert parsed.wiki_command == "dry-run"
    assert parsed.file_id == 42
    assert parsed.start_date == "2026-04-01"
    assert parsed.offset == 8
    assert parsed.max_pages == 4
    assert parsed.json is True
    assert parsed.func == subcommand_cloud_wiki_dry_run

    for argv in [
        [
            "cloud",
            "ls",
            "/NOTE",
            "--url",
            "http://localhost:9000",
            "--api-key",
            "sn_test",
        ],
        [
            "cloud",
            "--url",
            "http://localhost:9000",
            "--api-key",
            "sn_test",
            "ls",
            "/NOTE",
        ],
    ]:
        parsed = parser.parse_args(argv)
        assert parsed.url == "http://localhost:9000"
        assert parsed.api_key == "sn_test"
        assert parsed.path == "/NOTE"

    parsed = parser.parse_args(
        ["cloud", "--url", "http://localhost:9000", "keys", "list"]
    )
    assert parsed.keys_command == "list"
    assert parsed.url == "http://localhost:9000"
    assert parsed.func == subcommand_cloud_keys_list

    parsed = parser.parse_args(
        ["cloud", "keys", "create", "Obsidian", "--expires-days", "30"]
    )
    assert parsed.keys_command == "create"
    assert parsed.name == "Obsidian"
    assert parsed.expires_days == 30
    assert parsed.func == subcommand_cloud_keys_create

    parsed = parser.parse_args(["cloud", "keys", "revoke", "abc123def456"])
    assert parsed.keys_command == "revoke"
    assert parsed.key_id == "abc123def456"
    assert parsed.func == subcommand_cloud_keys_revoke


def test_add_parser_socket() -> None:
    """Verify that 'cloud socket' parser registers options correctly."""
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command")
    add_parser(subparsers)

    parsed = parser.parse_args(
        ["cloud", "socket", "--duration", "5.0", "--type", "ANDROID"]
    )
    assert parsed.command == "cloud"
    assert parsed.cloud_command == "socket"
    assert parsed.duration == 5.0
    assert parsed.type == "ANDROID"
    assert parsed.func == subcommand_cloud_socket


def test_load_cached_auth_no_cache_no_url(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exc_info:
        load_cached_auth()
    assert exc_info.value.code == 1
    captured = capsys.readouterr()
    assert "No cached credentials found" in captured.out


def test_load_cached_auth_no_host_in_cache(
    capsys: pytest.CaptureFixture[str],
) -> None:
    cache_path = os.path.expanduser("~/.cache/supernote.pkl")
    FileCacheAuth(cache_path).save_credentials("token-123", "")

    with pytest.raises(SystemExit) as exc_info:
        load_cached_auth()
    assert exc_info.value.code == 1
    captured = capsys.readouterr()
    assert "No server URL found in cached credentials" in captured.out


def test_load_cached_auth_success() -> None:
    cache_path = os.path.expanduser("~/.cache/supernote.pkl")
    FileCacheAuth(cache_path).save_credentials("token-123", "http://cached-server:8080")

    auth, url = load_cached_auth()
    assert url == "http://cached-server:8080"
    assert auth.token == "token-123"


async def test_server_url_override_precedence() -> None:
    """Verify server_url_override supersedes cached host and resets cleanly."""
    with server_url_override("http://bootstrap.example"):
        assert load_cached_auth()[1] == "http://bootstrap.example"

    cache_path = os.path.expanduser("~/.cache/supernote.pkl")
    FileCacheAuth(cache_path).save_credentials("token-123", "http://cached.example")

    assert load_cached_auth()[1] == "http://cached.example"
    with server_url_override("http://override.example"):
        assert load_cached_auth()[1] == "http://override.example"
        async with create_session() as sn:
            assert sn.client.host == "http://override.example"
        with server_url_override(None):
            assert load_cached_auth()[1] == "http://cached.example"
        assert load_cached_auth()[1] == "http://override.example"
    assert load_cached_auth()[1] == "http://cached.example"


def test_setup_logging() -> None:
    setup_logging(verbose=True)
    setup_logging(verbose=False)


async def test_async_cloud_login_success(
    cli_env: CliServerEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    await async_cloud_login(ADMIN_EMAIL, ADMIN_PASSWORD, cli_env.url)

    captured = capsys.readouterr()
    assert "✓ Login successful!" in captured.out
    assert "✓ User query successful!" in captured.out
    assert "✓ File list successful!" in captured.out


async def test_async_cloud_login_invalid_credentials(
    cli_env: CliServerEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exc_info:
        await async_cloud_login(ADMIN_EMAIL, "wrong-password", cli_env.url)
    assert exc_info.value.code == 1

    captured = capsys.readouterr()
    assert "Error during login flow:" in captured.out


async def test_async_cloud_mkdir_upload_ls_download_rm(
    cli_env: CliServerEnv,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    await async_cloud_mkdir("/NOTE/Note/Projects")
    captured = capsys.readouterr()
    assert "✓ Folder created successfully!" in captured.out

    local_file = tmp_path / "test.txt"
    local_file.write_bytes(b"note binary content")

    await async_cloud_upload(str(local_file), "/NOTE/Note/Projects/test.txt")
    captured = capsys.readouterr()
    assert "✓ Upload successful!" in captured.out

    await async_cloud_ls("/NOTE/Note/Projects")
    captured = capsys.readouterr()
    assert "Total files: 1" in captured.out
    assert "test.txt" in captured.out

    downloaded_file = tmp_path / "downloaded.txt"
    await async_cloud_download("/NOTE/Note/Projects/test.txt", str(downloaded_file))
    captured = capsys.readouterr()
    assert f"✓ Downloaded to {downloaded_file}" in captured.out
    assert downloaded_file.read_bytes() == b"note binary content"

    await async_cloud_rm("/NOTE/Note/Projects/test.txt")
    captured = capsys.readouterr()
    assert "✓ Removed successfully!" in captured.out


async def test_async_cloud_ls_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    cache_path = os.path.expanduser("~/.cache/supernote.pkl")
    FileCacheAuth(cache_path).save_credentials("token", "http://127.0.0.1:1")

    with pytest.raises(SystemExit) as exc_info:
        await async_cloud_ls("/")
    assert exc_info.value.code == 1

    captured = capsys.readouterr()
    assert "Error:" in captured.out


def test_subcommand_cloud_upload_file_not_found(
    capsys: pytest.CaptureFixture[str],
) -> None:
    parser = argparse.ArgumentParser()
    add_parser(parser.add_subparsers())
    args = parser.parse_args(["cloud", "upload", "nonexistent_file.note"])
    with pytest.raises(SystemExit) as exc_info:
        subcommand_cloud_upload(args)
    assert exc_info.value.code == 1

    captured = capsys.readouterr()
    assert "Local file not found" in captured.out


async def test_async_cloud_insights_not_found(
    cli_env: CliServerEnv, capsys: pytest.CaptureFixture[str]
) -> None:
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


async def test_async_cloud_socket_success(
    cli_env: CliServerEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    await async_cloud_socket(duration=0.1, conn_type="ANDROID", verbose=True)

    captured = capsys.readouterr()
    assert "[SUCCESS] Connected to Socket.IO real-time server!" in captured.out
    assert "Ping:" in captured.out
    assert "Status check:" in captured.out
    assert "Disconnected cleanly from Socket.IO server." in captured.out


def test_load_cached_auth_with_api_key_and_env(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify load_cached_auth supports api_key_override and SUPERNOTE_API_KEY / SUPERNOTE_URL."""
    # Missing URL when no cache exists exits cleanly with code 1
    with (
        api_key_override("sn_0123456789abcdef0123456789abcdef"),
        pytest.raises(SystemExit) as exc_info,
    ):
        load_cached_auth()
    assert exc_info.value.code == 1
    assert "Server URL required when using an API key" in capsys.readouterr().out

    # Context overrides take precedence over environment variables
    with patch.dict(
        os.environ,
        {
            "SUPERNOTE_API_KEY": "sn_envkey0123456789abcdef01234567",
            "SUPERNOTE_URL": "http://127.0.0.1:8080",
        },
    ):
        with (
            server_url_override("http://127.0.0.1:9090"),
            api_key_override("sn_ctxkey0123456789abcdef01234567"),
        ):
            ctx_auth, ctx_url = load_cached_auth()
            assert isinstance(ctx_auth, ConstantAuth)
            assert ctx_auth.token == "sn_ctxkey0123456789abcdef01234567"
            assert ctx_url == "http://127.0.0.1:9090"

        # Environment variable resolution after context exit
        auth, resolved_url = load_cached_auth()
        assert isinstance(auth, ConstantAuth)
        assert auth.token == "sn_envkey0123456789abcdef01234567"
        assert resolved_url == "http://127.0.0.1:8080"


def test_cloud_flags_override_cached_credentials(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The `--url` and `--api-key` flags reach create_session via _run_cloud without cached login."""
    with pytest.raises(SystemExit) as exc_info:
        subcommand_cloud_ls(
            argparse.Namespace(
                path="/",
                verbose=False,
                url="http://127.0.0.1:1",
                api_key="sn_0123456789abcdef0123456789abcdef",
            )
        )
    assert exc_info.value.code == 1
    captured = capsys.readouterr()
    assert "Using server: http://127.0.0.1:1" in captured.out
    assert "Error:" in captured.out


async def test_cloud_keys_cli_and_headless_api_key_execution(
    cli_env: CliServerEnv,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify CLI API key management lifecycle and headless cloud commands without cached login."""
    await async_cloud_keys_list()
    assert "No active API keys." in capsys.readouterr().out

    await async_cloud_keys_create("Headless Script", expires_days=7)
    create_out = capsys.readouterr().out
    assert "Created API key 'Headless Script'" in create_out
    assert "Expires:" in create_out

    raw_key = ""
    key_id = ""
    for line in create_out.splitlines():
        if line.startswith("API Key: "):
            raw_key = line.removeprefix("API Key: ").strip()
        if "(ID: " in line:
            key_id = line.split("(ID: ", 1)[1].rstrip(")")
    assert raw_key.startswith("sn_")
    assert len(key_id) == 16

    await async_cloud_keys_list()
    list_out = capsys.readouterr().out
    assert key_id in list_out
    assert "Headless Script" in list_out

    # Delete local login cache and run cloud commands purely via headless API key + URL
    cache_path = Path(os.path.expanduser("~/.cache/supernote.pkl"))
    saved_cache = cache_path.read_bytes()
    cache_path.unlink()
    try:
        with server_url_override(cli_env.url), api_key_override(raw_key):
            await async_cloud_mkdir("/NOTE/Note/HeadlessFolder")
        assert "Folder created successfully" in capsys.readouterr().out

        with patch.dict(
            os.environ,
            {"SUPERNOTE_API_KEY": raw_key, "SUPERNOTE_URL": cli_env.url},
        ):
            await async_cloud_ls("/NOTE/Note")
            assert "HeadlessFolder" in capsys.readouterr().out

            # Attempting key management with a static API key fails with 403 -> SystemExit(1)
            with pytest.raises(SystemExit) as exc_info:
                await async_cloud_keys_list()
            assert exc_info.value.code == 1
            capsys.readouterr()
    finally:
        cache_path.write_bytes(saved_cache)

    # Revoke key using interactive session cache, then verify headless key no longer works
    await async_cloud_keys_revoke(key_id)
    assert f"Revoked API key {key_id}" in capsys.readouterr().out

    with (
        server_url_override(cli_env.url),
        api_key_override(raw_key),
        pytest.raises(SystemExit) as exc_info,
    ):
        await async_cloud_ls("/")
    assert exc_info.value.code == 1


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


async def test_async_cloud_upload_document_markdown_to_epub(
    cli_env: CliServerEnv,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`async_cloud_upload_document` renders a local Markdown file to EPUB in `/INBOX`."""
    _ = cli_env
    md_file = tmp_path / "weekly-brief.md"
    md_file.write_text("# Highlights\n\n- Shipped CLI upload\n", encoding="utf-8")

    await async_cloud_upload_document(str(md_file), format="epub")
    out = capsys.readouterr().out
    assert "✓ Uploaded /INBOX/weekly-brief.epub" in out


async def test_async_cloud_upload_document_stdin_to_note(
    cli_env: CliServerEnv,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`async_cloud_upload_document` reads Markdown from stdin (`-`) and renders a `.note`."""
    _ = cli_env
    await async_cloud_mkdir("/NOTE")
    capsys.readouterr()

    with patch("sys.stdin", io.StringIO("# Focus\n\n- [ ] Test CLI\n")):
        await async_cloud_upload_document(
            "-",
            "/NOTE/",
            format="note",
            title="Daily Focus",
            overwrite=True,
        )
    out = capsys.readouterr().out
    assert "✓ Uploaded /NOTE/Daily Focus.note" in out


def test_subcommand_cloud_upload_rejects_format_flags_without_format(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Passing `--title`, `--author`, or `--overwrite` without `--format` exits with code 2."""
    args = argparse.Namespace(
        local_path="brief.md",
        remote_path=None,
        format=None,
        title="Weekly Brief",
        author=None,
        overwrite=False,
        verbose=False,
    )
    with pytest.raises(SystemExit) as exc_info:
        subcommand_cloud_upload(args)
    assert exc_info.value.code == 2
    assert "require --format" in capsys.readouterr().out


async def test_async_cloud_upload_document_rejects_directory_and_binary_file(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Directories and non-UTF-8 files exit cleanly with code 1 instead of a traceback."""
    with pytest.raises(SystemExit) as dir_exc:
        await async_cloud_upload_document(str(tmp_path), format="epub")
    assert dir_exc.value.code == 1
    assert "Local file not found" in capsys.readouterr().out

    bin_file = tmp_path / "binary.bin"
    bin_file.write_bytes(b"\xff\xfe\x00\x01")
    with pytest.raises(SystemExit) as bin_exc:
        await async_cloud_upload_document(str(bin_file), format="epub")
    assert bin_exc.value.code == 1
    assert "not valid UTF-8 text" in capsys.readouterr().out


async def test_async_cloud_append_from_file(
    cli_env: CliServerEnv,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`async_cloud_append` appends Markdown pages from a local file onto an existing `.note`."""
    _ = cli_env
    await async_cloud_mkdir("/NOTE")
    base_md = tmp_path / "base.md"
    base_md.write_text("# Day 1\n\nFirst entry.\n", encoding="utf-8")
    await async_cloud_upload_document(
        str(base_md), "/NOTE/", format="note", title="Daily"
    )
    capsys.readouterr()

    entry_md = tmp_path / "entry.md"
    entry_md.write_text(
        "# Day 2\n\nSecond entry.\n\n<!-- pagebreak -->\n\n# Day 3\n\nThird.\n",
        encoding="utf-8",
    )
    await async_cloud_append("/NOTE/Daily.note", str(entry_md))
    out = capsys.readouterr().out
    assert "✓ Appended 2 pages to /NOTE/Daily.note (total: 3 pages)" in out


async def test_async_cloud_append_from_stdin(
    cli_env: CliServerEnv,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`async_cloud_append` reads Markdown from stdin (`-`) and appends to an existing `.note`."""
    _ = cli_env
    await async_cloud_mkdir("/NOTE")
    with patch("sys.stdin", io.StringIO("# Page 1\n\nSeed.\n")):
        await async_cloud_upload_document(
            "-", "/NOTE/", format="note", title="StdinLog"
        )
    capsys.readouterr()

    with patch("sys.stdin", io.StringIO("# Page 2\n\nFrom stdin.\n")):
        await async_cloud_append("/NOTE/StdinLog.note", "-")
    out = capsys.readouterr().out
    assert "✓ Appended 1 page to /NOTE/StdinLog.note (total: 2 pages)" in out


async def test_async_cloud_append_missing_remote_exits_with_code_1(
    cli_env: CliServerEnv,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Appending to a nonexistent remote `.note` exits cleanly with code 1."""
    _ = cli_env
    entry_md = tmp_path / "entry.md"
    entry_md.write_text("# Entry\n", encoding="utf-8")

    with pytest.raises(SystemExit) as exc_info:
        await async_cloud_append("/NOTE/DoesNotExist.note", str(entry_md))
    assert exc_info.value.code == 1
    assert "File not found" in capsys.readouterr().out


def test_cloud_append_parser_parses_args() -> None:
    """`supernote cloud append` registers `remote_path`, `local_path`, and `subcommand_cloud_append`."""
    parser = argparse.ArgumentParser()
    add_parser(parser.add_subparsers())
    args = parser.parse_args(["cloud", "append", "/NOTE/Daily.note", "-"])
    assert args.remote_path == "/NOTE/Daily.note"
    assert args.local_path == "-"
    assert args.func.__name__ == "subcommand_cloud_append"


def test_format_socket_event_item_all_templates() -> None:
    """`_format_socket_event_item` handles file, schedule, and digest push templates."""
    file_lines = _format_socket_event_item(
        SocketIoMessageTemplate(
            message_type="ADDFILE",
            equipment_no="SN123",
            id=42,
            file_type="FILE",
            new_name="notes.note",
            new_path="/NOTE/notes.note",
        )
    )
    assert file_lines == [
        "  - Action: ADDFILE",
        "    Equipment: SN123",
        "    Item ID: 42",
        "    File Type: FILE",
        "    File Name: notes.note",
        "    File Path: /NOTE/notes.note",
    ]

    fallback_file_lines = _format_socket_event_item(
        SocketIoMessageTemplate(
            original_name="old.note",
            original_path="/NOTE/old.note",
        )
    )
    assert fallback_file_lines == [
        "  - Action: UNKNOWN",
        "    File Name: old.note",
        "    File Path: /NOTE/old.note",
    ]

    schedule_lines = _format_socket_event_item(
        ScheduleMessageTemplate(
            message_type="QUERY",
            equipment_no="SN123",
            task_list_id="group-1",
            task_id="task-9",
        )
    )
    assert schedule_lines == [
        "  - Action: QUERY",
        "    Equipment: SN123",
        "    Task List ID: group-1",
        "    Task ID: task-9",
    ]

    digest_lines = _format_socket_event_item(
        DigestMessageTemplate(
            message_type="ADD_DIGEST",
            data_type="2",
            id=7,
            summary_group_id="sg-1",
            summary_id="sum-2",
            file_id=99,
        )
    )
    assert digest_lines == [
        "  - Action: ADD_DIGEST",
        "    Data Type: 2",
        "    Item ID: 7",
        "    Summary Group ID: sg-1",
        "    Summary ID: sum-2",
        "    File ID: 99",
    ]


async def test_async_cloud_seed_registers_new_user_and_seeds_tasks(
    cli_env: CliServerEnv,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`async_cloud_seed` registers a missing user via `AdminClient(Client(...))` and seeds tasks."""
    await async_cloud_seed(
        url=cli_env.url,
        email="seed-user@example.com",
        password="seedpassword123",
    )
    out = capsys.readouterr().out
    assert "attempting registration via AdminClient" in out
    assert "✓ Logged in as seed-user@example.com" in out
    assert "Created Group: Work & Projects" in out

"""Tests for supernote.cli.client against a real in-process Supernote server."""

import argparse
import io
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from supernote.cli.client import (
    add_parser,
    async_cloud_append,
    async_cloud_download,
    async_cloud_ls,
    async_cloud_mkdir,
    async_cloud_rm,
    async_cloud_upload,
    async_cloud_upload_document,
    subcommand_cloud_download,
    subcommand_cloud_ls,
    subcommand_cloud_mkdir,
    subcommand_cloud_rm,
    subcommand_cloud_upload,
)
from supernote.cli.cloud.ai import (
    subcommand_cloud_insights,
    subcommand_cloud_search,
    subcommand_cloud_wiki_diagnostics,
    subcommand_cloud_wiki_dry_run,
)
from supernote.cli.cloud.auth import (
    subcommand_cloud_keys_create,
    subcommand_cloud_keys_list,
    subcommand_cloud_keys_revoke,
    subcommand_cloud_login,
)
from supernote.client.auth import FileCacheAuth

from .conftest import CliServerEnv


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

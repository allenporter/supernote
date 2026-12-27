"""Unit tests for `supernote.cli.cloud.files`."""

import argparse
import io
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from supernote.cli.client import add_parser
from supernote.cli.cloud.files import (
    async_cloud_append,
    async_cloud_download,
    async_cloud_ls,
    async_cloud_mkdir,
    async_cloud_rm,
    async_cloud_upload,
    async_cloud_upload_document,
    subcommand_cloud_upload,
)
from supernote.client.auth import FileCacheAuth
from tests.cli.conftest import CliServerEnv


async def test_async_cloud_mkdir_upload_ls_download_rm(
    cli_env: CliServerEnv,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """End-to-end mkdir, upload, ls, download, and rm flow against live server."""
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
    """Connection errors during ls exit cleanly with code 1."""
    cache_path = os.path.expanduser("~/.cache/supernote.json")
    FileCacheAuth(cache_path).save_credentials("token", "http://127.0.0.1:1")

    with pytest.raises(SystemExit) as exc_info:
        await async_cloud_ls("/")
    assert exc_info.value.code == 1

    captured = capsys.readouterr()
    assert "Error:" in captured.out


def test_subcommand_cloud_upload_file_not_found(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Uploading a nonexistent local file exits with code 1."""
    parser = argparse.ArgumentParser()
    add_parser(parser.add_subparsers())
    args = parser.parse_args(["cloud", "upload", "nonexistent_file.note"])
    with pytest.raises(SystemExit) as exc_info:
        subcommand_cloud_upload(args)
    assert exc_info.value.code == 1

    captured = capsys.readouterr()
    assert "Local file not found" in captured.out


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
    """`supernote cloud append` parses `remote_path` and `local_path`."""
    parser = argparse.ArgumentParser()
    add_parser(parser.add_subparsers())
    args = parser.parse_args(["cloud", "append", "/NOTE/Daily.note", "-"])
    assert args.remote_path == "/NOTE/Daily.note"
    assert args.local_path == "-"
    assert args.func.__name__ == "subcommand_cloud_append"

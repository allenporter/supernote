"""Tests for supernote.cli.client against a real in-process Supernote server."""

import argparse

import pytest

from supernote.cli.client import add_parser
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
from supernote.cli.cloud.files import (
    subcommand_cloud_download,
    subcommand_cloud_ls,
    subcommand_cloud_mkdir,
    subcommand_cloud_rm,
    subcommand_cloud_upload,
)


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


def test_cloud_flags_override_cached_credentials(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The `--url` and `--api-key` flags reach create_session via run_cloud without cached login."""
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

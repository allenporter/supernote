"""Unit tests for `supernote.cli.cloud.socket`."""

import argparse

import pytest

from supernote.cli.client import add_parser
from supernote.cli.cloud.socket import (
    _format_socket_event_item,
    async_cloud_socket,
    subcommand_cloud_socket,
)
from supernote.models.socket import (
    DigestMessageTemplate,
    ScheduleMessageTemplate,
    SocketIoMessageTemplate,
)
from tests.cli.conftest import CliServerEnv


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


async def test_async_cloud_socket_success(
    cli_env: CliServerEnv, capsys: pytest.CaptureFixture[str]
) -> None:
    """Connects to the live Socket.IO endpoint, runs ping/status checks, and disconnects cleanly."""
    await async_cloud_socket(duration=0.1, conn_type="ANDROID", verbose=True)

    captured = capsys.readouterr()
    assert "[SUCCESS] Connected to Socket.IO real-time server!" in captured.out
    assert "Ping:" in captured.out
    assert "Status check:" in captured.out
    assert "Disconnected cleanly from Socket.IO server." in captured.out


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

"""Tests for the notebook prompts exposed by the MCP server."""

from datetime import UTC, datetime
from typing import Any

import pytest
from freezegun import freeze_time
from mcp.server.mcpserver import MCPServer
from mcp.shared.exceptions import MCPError
from mcp.types import TextContent

from supernote.server.components.mcp import McpRegistrar
from supernote.server.components.mcp.prompts import synthesize_recent_notes
from tests.server.components.conftest import mcp_session


@pytest.fixture
def mcp_enabled() -> bool:
    """Enable Streamable HTTP for prompt discovery and rendering."""
    return True


@pytest.mark.parametrize("first", ["list_notebooks", "get_notebook_transcript"])
async def test_prompts_follow_available_tools(first: str) -> None:
    """A prompt only becomes available once all its tools are registered."""
    registrar = McpRegistrar()
    server = MCPServer("Test MCP")

    async def unused() -> dict[str, Any]:
        pytest.fail("Rendering a prompt should not read a notebook")

    registrar.add_tool(unused, name=first)
    registrar.apply_to_server(server)
    names = [p.name for p in await server.list_prompts()]
    assert names == ([] if first == "list_notebooks" else ["summarize_meeting_notes"])

    second = (
        "get_notebook_transcript" if first == "list_notebooks" else "list_notebooks"
    )
    registrar.add_tool(unused, name=second)
    registrar.apply_to_server(server)
    registrar.apply_to_server(server)
    assert sorted(p.name for p in await server.list_prompts()) == [
        "summarize_meeting_notes",
        "synthesize_recent_notes",
    ]
    await server.get_prompt("summarize_meeting_notes", {"file_id": "123"})
    await server.get_prompt("synthesize_recent_notes")


async def test_notebook_prompts(mcp_url: str, auth_headers: dict[str, str]) -> None:
    """Clients can discover prompt arguments and request user messages."""
    async with mcp_session(mcp_url, auth_headers) as session:
        prompts = {p.name: p for p in (await session.list_prompts()).prompts}
        meeting_args = prompts["summarize_meeting_notes"].arguments
        assert meeting_args and meeting_args[0].name == "file_id"
        assert meeting_args[0].required
        digest_args = prompts["synthesize_recent_notes"].arguments
        assert digest_args and digest_args[0].name == "days"
        assert not digest_args[0].required

        meeting = await session.get_prompt(
            "summarize_meeting_notes", {"file_id": "123"}
        )
        (message,) = meeting.messages
        assert message.role == "user"
        assert isinstance(message.content, TextContent)
        assert "get_notebook_transcript" in message.content.text
        assert "123" in message.content.text
        assert "action items" in message.content.text

        for args, days in [({}, 7), ({"days": "2"}, 2)]:
            result = await session.get_prompt("synthesize_recent_notes", args)
            (message,) = result.messages
            assert message.role == "user"
            assert isinstance(message.content, TextContent)
            assert f"last {days} days" in message.content.text
            assert "list_notebooks" in message.content.text
            assert "updateTime" in message.content.text
            assert "get_notebook_transcript" in message.content.text


@freeze_time("2025-01-02 14:30:00")
def test_digest_uses_rolling_millisecond_cutoff() -> None:
    """Match the updateTime units returned by list_notebooks, across year boundaries."""
    cutoff = datetime(2024, 12, 26, 14, 30, tzinfo=UTC)
    assert (
        f"updateTime >= {int(cutoff.timestamp() * 1000)}" in synthesize_recent_notes()
    )
    assert "last day" in synthesize_recent_notes(1)


async def test_invalid_prompt_arguments(
    mcp_url: str, auth_headers: dict[str, str]
) -> None:
    """Reject invalid inputs before interpolating them into instructions."""
    async with mcp_session(mcp_url, auth_headers) as session:
        names = {p.name for p in (await session.list_prompts()).prompts}
        assert {"summarize_meeting_notes", "synthesize_recent_notes"} <= names
        for args in ({}, {"file_id": "123 extra text"}):
            with pytest.raises(MCPError):
                await session.get_prompt("summarize_meeting_notes", args)
        for value in ("0", "-1", "today"):
            with pytest.raises(MCPError):
                await session.get_prompt("synthesize_recent_notes", {"days": value})

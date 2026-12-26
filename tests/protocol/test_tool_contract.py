from __future__ import annotations

import httpx
import pytest
from mcp import Client

from gramps_mcp.research_assistant import RESEARCH_ASSISTANT_TOOL_NAMES
from gramps_mcp.review import (
    REVIEW_LOCAL_WRITE_TOOL_NAMES,
    REVIEW_READ_TOOL_NAMES,
)
from gramps_mcp.server import READ_TOOLS, build_server
from gramps_mcp.toolsets import (
    COLLABORATION_LOCAL_WRITE_TOOL_NAMES,
    COLLABORATION_READ_TOOL_NAMES,
    DIFF_LOCAL_WRITE_TOOL_NAMES,
    DIFF_READ_TOOL_NAMES,
    DISCOVERY_TOOL_NAMES,
    JOURNAL_READ_TOOL_NAMES,
    JOURNAL_WRITE_TOOL_NAMES,
    MONITOR_LOCAL_WRITE_TOOL_NAMES,
    MONITOR_TOOL_NAMES,
)
from support.fake_gramps import connect, token_response

pytestmark = [pytest.mark.protocol, pytest.mark.timeout(60)]


@pytest.mark.anyio
async def test_tool_schemas_annotations_and_order_are_deterministic(fake_api):
    server = build_server(enable_writes=False, toolsets=frozenset({"all"}))
    async with Client(server, mode="legacy") as client:
        first = await client.list_tools()
        second = await client.list_tools()
    assert [tool.name for tool in first.tools] == [tool.name for tool in second.tools]
    expected = (
        {func.__name__ for func in READ_TOOLS}
        | DISCOVERY_TOOL_NAMES
        | JOURNAL_READ_TOOL_NAMES
        | REVIEW_READ_TOOL_NAMES
        | REVIEW_LOCAL_WRITE_TOOL_NAMES
        | DIFF_READ_TOOL_NAMES
        | DIFF_LOCAL_WRITE_TOOL_NAMES
        | MONITOR_TOOL_NAMES
        | COLLABORATION_READ_TOOL_NAMES
        | COLLABORATION_LOCAL_WRITE_TOOL_NAMES
    )
    assert {tool.name for tool in first.tools} == expected
    local_writes = (
        REVIEW_LOCAL_WRITE_TOOL_NAMES
        | COLLABORATION_LOCAL_WRITE_TOOL_NAMES
        | MONITOR_LOCAL_WRITE_TOOL_NAMES
        | DIFF_LOCAL_WRITE_TOOL_NAMES
        | {"gramps_semantic_index", "gramps_record_match_feedback"}
    )
    for tool in first.tools:
        assert tool.input_schema["type"] == "object"
        assert tool.annotations is not None
        assert tool.annotations.read_only_hint is (tool.name not in local_writes)
        assert tool.annotations.destructive_hint is False


@pytest.mark.anyio
async def test_write_tools_are_opt_in(fake_api):
    read_only = {
        tool.name
        for tool in await build_server(
            enable_writes=False, toolsets=frozenset({"all"})
        ).list_tools()
    }
    with_writes = {
        tool.name
        for tool in await build_server(
            enable_writes=True,
            enable_admin=True,
            toolsets=frozenset({"all"}),
        ).list_tools()
    }
    assert "gramps_create_person" not in read_only
    assert "gramps_create_person" in with_writes
    assert "gramps_delete_object" not in read_only
    assert "gramps_delete_object" in with_writes
    assert "gramps_import_file" in with_writes
    assert JOURNAL_WRITE_TOOL_NAMES <= with_writes


@pytest.mark.anyio
async def test_research_assistant_tools_are_registered_read_only(fake_api):
    async with Client(
        build_server(enable_writes=False, toolsets=frozenset({"all"})),
        mode="legacy",
    ) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
    assert set(RESEARCH_ASSISTANT_TOOL_NAMES) <= set(tools)
    for name in RESEARCH_ASSISTANT_TOOL_NAMES:
        assert tools[name].annotations.read_only_hint is True
        assert tools[name].annotations.destructive_hint is False
        assert tools[name].input_schema["type"] == "object"


@pytest.mark.anyio
async def test_unknown_tool_and_invalid_arguments_are_clean_errors(fake_api):
    async with Client(build_server(enable_writes=False), mode="legacy") as client:
        unknown = await client.call_tool("no_such_tool", {})
        invalid = await client.call_tool(
            "gramps_get_person_timeline", {"handle": "p1", "ancestors": 0}
        )
    assert unknown.is_error is True
    assert "Unknown tool" in unknown.content[0].text
    assert invalid.is_error is True
    assert "ancestors" in invalid.content[0].text
    for result in (unknown, invalid):
        text = result.content[0].text
        assert "Traceback" not in text
        assert 'File "' not in text


@pytest.mark.anyio
async def test_backend_failure_is_an_mcp_error_without_stack_trace(
    fake_api, monkeypatch
):
    def handler(request: httpx.Request) -> httpx.Response:
        return token_response(request) or httpx.Response(
            500, json={"error": "backend exploded"}
        )

    async with connect(monkeypatch, handler, writes=False) as client:
        result = await client.call_tool("gramps_get_tree_stats", {})
    assert result.is_error is True
    text = result.content[0].text
    assert "Traceback" not in text
    assert 'File "' not in text
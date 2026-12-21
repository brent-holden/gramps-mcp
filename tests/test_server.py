from __future__ import annotations

import os
from pathlib import Path

import pytest
from mcp import Client

from gramps_mcp.server import mcp

CONFIG_PATH = Path(
    os.environ.get("GRAMPS_MCP_CONFIG", "~/.config/gramps-mcp/gramps.env")
).expanduser()

pytestmark = pytest.mark.skipif(
    not CONFIG_PATH.is_file() and not os.environ.get("GRAMPS_USERNAME"),
    reason="Gramps credentials are not configured",
)


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def client():
    async with Client(mcp) as connected:
        yield connected


@pytest.mark.anyio
async def test_tools_are_deterministic_and_read_only(client):
    first = await client.list_tools()
    second = await client.list_tools()
    assert [tool.name for tool in first.tools] == [tool.name for tool in second.tools]
    assert {tool.name for tool in first.tools} == {
        "gramps_search",
        "gramps_list",
        "gramps_get",
        "gramps_get_relationship",
        "gramps_get_relationship_paths",
        "gramps_get_person_timeline",
        "gramps_get_family_timeline",
        "gramps_get_event_span",
        "gramps_get_ancestors",
        "gramps_get_descendants",
        "gramps_get_common_ancestors",
        "gramps_query",
        "gramps_query_people",
        "gramps_filter",
        "gramps_get_recent_changes",
        "gramps_get_object_history",
        "gramps_get_tree_stats",
        "gramps_get_types",
        "gramps_list_reports",
        "gramps_generate_report",
        "gramps_get_dna_matches",
        "gramps_get_living",
    }
    for tool in first.tools:
        assert tool.input_schema["type"] == "object"
        assert tool.annotations.read_only_hint is True
        assert tool.annotations.destructive_hint is False


@pytest.mark.anyio
async def test_tree_stats(client):
    result = await client.call_tool("gramps_get_tree_stats", {})
    assert result.is_error is False
    payload = result.structured_content
    assert payload["object_counts"]["people"] >= 0
    assert payload["api_version"]


@pytest.mark.anyio
async def test_search_then_get_person(client):
    listing = await client.call_tool(
        "gramps_list", {"object_type": "person", "pagesize": 1}
    )
    assert listing.is_error is False
    items = listing.structured_content["items"]
    if not items:
        pytest.skip("The configured tree has no people")

    listed_person = items[0]
    handle = listed_person["handle"]
    name = listed_person.get("primary_name") or {}
    surnames = name.get("surname_list") or []
    query = next(
        (entry.get("surname") for entry in surnames if entry.get("surname")),
        None,
    )
    query = query or name.get("first_name") or listed_person.get("gramps_id")
    assert query

    search = await client.call_tool(
        "gramps_search",
        {"query": query, "types": ["person"], "pagesize": 1},
    )
    assert search.is_error is False
    assert search.structured_content["items"]

    person = await client.call_tool(
        "gramps_get",
        {"object_type": "person", "handle": handle},
    )
    assert person.is_error is False
    assert person.structured_content["handle"] == handle


@pytest.mark.anyio
async def test_timeline_generation_range_matches_gramps_web(client):
    tools = await client.list_tools()
    timeline = next(
        tool for tool in tools.tools if tool.name == "gramps_get_person_timeline"
    )
    for key in ("ancestors", "offspring"):
        schema = timeline.input_schema["properties"][key]
        assert schema["minimum"] == 1
        assert schema["maximum"] == 5

    listing = await client.call_tool(
        "gramps_list", {"object_type": "person", "pagesize": 1}
    )
    items = listing.structured_content["items"]
    if not items:
        pytest.skip("The configured tree has no people")
    handle = items[0]["handle"]

    result = await client.call_tool("gramps_get_person_timeline", {"handle": handle})
    assert result.is_error is False
    assert result.structured_content["handle"] == handle

    rejected = await client.call_tool(
        "gramps_get_person_timeline", {"handle": handle, "ancestors": 0}
    )
    assert rejected.is_error is True
    assert "ancestors" in rejected.content[0].text


@pytest.mark.anyio
async def test_invalid_handle_is_tool_error(client):
    result = await client.call_tool(
        "gramps_get",
        {"object_type": "person", "handle": "../../etc/passwd"},
    )
    assert result.is_error is True
    assert "handle" in result.content[0].text.lower()


@pytest.mark.anyio
async def test_unknown_tool_is_error(client):
    result = await client.call_tool("gramps_does_not_exist", {})
    assert result.is_error is True
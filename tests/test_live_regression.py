from __future__ import annotations

import os

import pytest
from mcp import Client

from gramps_mcp.server import build_server

LIVE = os.environ.get("GRAMPS_MCP_LIVE_TESTS") == "1"
LIVE_WRITES = os.environ.get("GRAMPS_MCP_LIVE_WRITE_TESTS") == "1"

pytestmark = pytest.mark.skipif(
    not LIVE,
    reason="Set GRAMPS_MCP_LIVE_TESTS=1 to run against a real Gramps Web",
)


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_read_surface_and_core_workflows():
    async with Client(build_server(enable_writes=False)) as client:
        tools = await client.list_tools()
        assert len(tools.tools) >= 70

        stats = await client.call_tool("gramps_get_tree_stats", {})
        assert stats.is_error is False
        assert stats.structured_content["object_counts"]["people"] >= 0

        listing = await client.call_tool(
            "gramps_list",
            {"object_type": "person", "pagesize": 1, "concise": True},
        )
        assert listing.is_error is False
        items = listing.structured_content["items"]
        assert items, "The integration tree has no people"
        person = items[0]
        assert person["handle"]
        assert "name" in person

        fetched = await client.call_tool(
            "gramps_get",
            {
                "object_type": "person",
                "handle": person["handle"],
                "concise": True,
            },
        )
        assert fetched.is_error is False

        query = await client.call_tool(
            "gramps_query",
            {
                "object_type": "person",
                "select": ["gramps_id", "primary_name.first_name"],
                "limit": 1,
            },
        )
        assert query.is_error is False
        assert "items" in query.structured_content

        types = await client.call_tool(
            "gramps_get_types",
            {
                "scope": "default",
                "datatype": "event_types",
                "include_map": True,
            },
        )
        assert types.is_error is False
        assert "map" in types.structured_content

        capabilities = await client.call_tool("gramps_get_capabilities", {})
        assert capabilities.is_error is False
        assert capabilities.structured_content["writes_enabled"] is False


@pytest.mark.anyio
async def test_read_analysis_tools():
    async with Client(build_server(enable_writes=False)) as client:
        listing = await client.call_tool(
            "gramps_list", {"object_type": "person", "pagesize": 1}
        )
        items = listing.structured_content["items"]
        assert items, "The integration tree has no people"
        person = items[0]
        gramps_id = person["gramps_id"]
        handle = person["handle"]

        ancestors = await client.call_tool(
            "gramps_get_ancestors",
            {"gramps_id": gramps_id, "generations": 2, "pagesize": 5},
        )
        assert ancestors.is_error is False

        descendants = await client.call_tool(
            "gramps_get_descendants",
            {"gramps_id": gramps_id, "generations": 2, "pagesize": 5},
        )
        assert descendants.is_error is False

        timeline = await client.call_tool(
            "gramps_get_person_timeline", {"handle": handle, "pagesize": 5}
        )
        assert timeline.is_error is False

        duplicates = await client.call_tool(
            "gramps_find_duplicate_people", {"limit": 5}
        )
        assert duplicates.is_error is False

        uncited = await client.call_tool(
            "gramps_find_uncited_records", {"object_type": "person", "limit": 5}
        )
        assert uncited.is_error is False

        broken = await client.call_tool(
            "gramps_find_broken_media", {"pagesize": 5}
        )
        assert broken.is_error is False


@pytest.mark.anyio
async def test_report_and_quality_tasks():
    async with Client(build_server(enable_writes=False)) as client:
        listing = await client.call_tool(
            "gramps_list", {"object_type": "person", "pagesize": 1}
        )
        items = listing.structured_content["items"]
        assert items, "The integration tree has no people"
        gramps_id = items[0]["gramps_id"]
        report = await client.call_tool(
            "gramps_generate_report",
            {
                "report_id": "ancestor_report",
                "person_gramps_id": gramps_id,
                "generations": 1,
                "background": True,
            },
        )
        assert report.is_error is False
        task = report.structured_content["task"]
        task_id = (task.get("task") or task).get("id")
        if task_id:
            waited = await client.call_tool(
                "gramps_wait_for_task",
                {"task_id": task_id, "timeout": 120, "poll_interval": 1},
            )
            assert waited.is_error is False


@pytest.mark.anyio
@pytest.mark.skipif(
    not LIVE_WRITES,
    reason="Set GRAMPS_MCP_LIVE_WRITE_TESTS=1 for write round-trip tests",
)
async def test_write_round_trip():
    async with Client(build_server(enable_writes=True)) as client:
        created = await client.call_tool(
            "gramps_create_note",
            {"data": {"text": "MCP regression test note", "type": "Research"}},
        )
        assert created.is_error is False
        handle = created.structured_content["handle"]
        try:
            fetched = await client.call_tool(
                "gramps_get", {"object_type": "note", "handle": handle}
            )
            assert fetched.is_error is False

            preview = await client.call_tool(
                "gramps_update_note",
                {
                    "handle": handle,
                    "data": {"text": "updated"},
                    "dry_run": True,
                },
            )
            assert preview.is_error is False
            assert preview.structured_content["dry_run"] is True
        finally:
            deleted = await client.call_tool(
                "gramps_delete_object",
                {"object_type": "note", "handle": handle, "confirm": True},
            )
            assert deleted.is_error is False
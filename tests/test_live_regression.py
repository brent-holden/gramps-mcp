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


async def _find_handle(client, object_type: str, name: str) -> str:
    listing = await client.call_tool(
        "gramps_list", {"object_type": object_type, "pagesize": 100}
    )
    assert listing.is_error is False
    for item in listing.structured_content["items"]:
        if object_type == "person":
            primary = item.get("primary_name") or {}
            surnames = " ".join(
                part.get("surname", "")
                for part in primary.get("surname_list") or []
            )
            full_name = f"{primary.get('first_name', '')} {surnames}".strip()
        else:
            full_name = item.get("title")
        if full_name == name:
            return item["handle"]
    raise AssertionError(f"Could not find {object_type} named {name!r}")


@pytest.mark.anyio
async def test_semantic_index_and_search(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAMPS_MCP_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv(
        "GRAMPS_MCP_SEMANTIC_INDEX_PATH", str(tmp_path / "semantic.sqlite3")
    )
    async with Client(build_server(enable_writes=False)) as client:
        indexed = await client.call_tool(
            "gramps_semantic_index", {"full": True}
        )
        assert indexed.is_error is False
        payload = indexed.structured_content
        assert payload["complete"] is True
        assert payload["total_documents"] >= 1
        assert payload["counts_by_type"]["person"] >= 1

        search = await client.call_tool(
            "gramps_semantic_search",
            {"query": "Parish Register", "mode": "lexical", "limit": 5},
        )
        assert search.is_error is False
        assert search.structured_content["count"] >= 1
        assert any(
            item["object_type"] == "source"
            for item in search.structured_content["results"]
        )

        status = await client.call_tool("gramps_semantic_index_status", {})
        assert status.is_error is False
        assert status.structured_content["exists"] is True
        assert status.structured_content["total_documents"] >= 1


@pytest.mark.anyio
async def test_evidence_workflows():
    async with Client(build_server(enable_writes=False)) as client:
        handle = await _find_handle(client, "person", "Evidence Person")

        evidence = await client.call_tool(
            "gramps_get_person_evidence", {"handle": handle}
        )
        assert evidence.is_error is False
        births = [
            fact
            for fact in evidence.structured_content["facts"]
            if fact["fact_type"] == "Birth"
        ]
        assert len(births) == 2
        assert all(fact["evidence_status"] == "cited" for fact in births)
        titles = {
            citation["source"]["title"]
            for citation in evidence.structured_content["citations"]
            if citation.get("source")
        }
        assert {"Parish Register", "Family Bible"} <= titles

        fact = await client.call_tool(
            "gramps_get_fact_evidence",
            {
                "object_type": "person",
                "handle": handle,
                "fact_key": "birth",
            },
        )
        assert fact.is_error is False
        assert fact.structured_content["count"] == 2

        conflicts = await client.call_tool(
            "gramps_find_evidence_conflicts", {"handle": handle}
        )
        assert conflicts.is_error is False
        birth_conflicts = [
            conflict
            for conflict in conflicts.structured_content["conflicts"]
            if conflict["event_type"] == "Birth"
        ]
        assert {conflict["dimension"] for conflict in birth_conflicts} == {
            "date",
            "place",
        }

        proof = await client.call_tool(
            "gramps_get_proof_summary", {"handle": handle}
        )
        assert proof.is_error is False
        assert proof.structured_content["facts"]
        assert proof.structured_content["citations"]
        assert proof.structured_content["conflicts"]
        assert proof.structured_content["research_gaps"]
        assert "summary" not in proof.structured_content


@pytest.mark.anyio
@pytest.mark.skipif(
    not LIVE_WRITES,
    reason="Set GRAMPS_MCP_LIVE_WRITE_TESTS=1 for write round-trip tests",
)
async def test_research_log_round_trip():
    async with Client(build_server(enable_writes=True)) as client:
        handle = await _find_handle(client, "person", "Evidence Person")
        source_handle = await _find_handle(
            client, "source", "Parish Register"
        )
        created = await client.call_tool(
            "gramps_add_research_log_entry",
            {
                "object_type": "person",
                "handle": handle,
                "objective": "Integration research log",
                "result": "found",
                "findings": "Parish register checked",
                "conclusion": "Order the original",
                "next_steps": ["Verify original"],
                "source_handle": source_handle,
            },
        )
        assert created.is_error is False
        note_handle = created.structured_content["note"]["handle"]
        try:
            log = await client.call_tool(
                "gramps_get_research_log",
                {"object_type": "person", "handle": handle},
            )
            assert log.is_error is False
            assert any(
                entry["objective"] == "Integration research log"
                for entry in log.structured_content["entries"]
            )

            listed = await client.call_tool(
                "gramps_list_research_logs", {}
            )
            assert listed.is_error is False
            assert any(
                entry["objective"] == "Integration research log"
                for entry in listed.structured_content["entries"]
            )

            proof = await client.call_tool(
                "gramps_get_proof_summary", {"handle": handle}
            )
            assert proof.is_error is False
            assert proof.structured_content["research_log"]["count"] >= 1
            assert (
                "Verify original"
                in proof.structured_content["research_log"]["next_steps"]
            )
        finally:
            deleted = await client.call_tool(
                "gramps_delete_object",
                {
                    "object_type": "note",
                    "handle": note_handle,
                    "confirm": True,
                },
            )
            assert deleted.is_error is False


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

@pytest.mark.anyio
async def test_proposal_creation_is_available_read_only(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAMPS_MCP_REVIEW_DIR", str(tmp_path / "reviews"))
    async with Client(build_server(enable_writes=False)) as client:
        tools = {tool.name for tool in (await client.list_tools()).tools}
        assert "gramps_propose_create" in tools
        assert "gramps_apply_proposal" not in tools

        created = await client.call_tool(
            "gramps_propose_create",
            {
                "object_type": "note",
                "data": {"text": "Read-only proposal", "type": "Research"},
            },
        )
        assert created.is_error is False
        assert created.structured_content["proposal"]["status"] == "pending"


@pytest.mark.anyio
@pytest.mark.skipif(
    not LIVE_WRITES,
    reason="Set GRAMPS_MCP_LIVE_WRITE_TESTS=1 for write round-trip tests",
)
async def test_proposal_review_round_trip(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAMPS_MCP_REVIEW_DIR", str(tmp_path / "reviews"))
    async with Client(build_server(enable_writes=False)) as client:
        created = await client.call_tool(
            "gramps_propose_create",
            {
                "object_type": "note",
                "data": {"text": "Proposed note", "type": "Research"},
            },
        )
        assert created.is_error is False
        proposal_id = created.structured_content["proposal"]["id"]

    handle = None
    async with Client(build_server(enable_writes=True)) as client:
        try:
            approved = await client.call_tool(
                "gramps_approve_proposal", {"proposal_id": proposal_id}
            )
            assert approved.is_error is False
            applied = await client.call_tool(
                "gramps_apply_proposal",
                {"proposal_id": proposal_id, "confirm": True},
            )
            assert applied.is_error is False
            handle = applied.structured_content["result"]["handle"]
            fetched = await client.call_tool(
                "gramps_get", {"object_type": "note", "handle": handle}
            )
            assert fetched.is_error is False
            assert "Proposed note" in str(fetched.structured_content)
        finally:
            if handle:
                await client.call_tool(
                    "gramps_delete_object",
                    {"object_type": "note", "handle": handle, "confirm": True},
                )


@pytest.mark.anyio
@pytest.mark.skipif(
    not LIVE_WRITES,
    reason="Set GRAMPS_MCP_LIVE_WRITE_TESTS=1 for write round-trip tests",
)
async def test_update_proposal_conflict_and_force(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAMPS_MCP_REVIEW_DIR", str(tmp_path / "reviews"))
    async with Client(build_server(enable_writes=True)) as client:
        created = await client.call_tool(
            "gramps_create_note",
            {"data": {"text": "original", "type": "Research"}},
        )
        assert created.is_error is False
        handle = created.structured_content["handle"]
        try:
            async with Client(build_server(enable_writes=False)) as reader:
                proposal = await reader.call_tool(
                    "gramps_propose_update",
                    {
                        "object_type": "note",
                        "handle": handle,
                        "data": {"text": "reviewed"},
                    },
                )
                assert proposal.is_error is False
                proposal_id = proposal.structured_content["proposal"]["id"]

            changed = await client.call_tool(
                "gramps_update_note",
                {"handle": handle, "data": {"text": "changed elsewhere"}},
            )
            assert changed.is_error is False

            await client.call_tool(
                "gramps_approve_proposal", {"proposal_id": proposal_id}
            )
            conflict = await client.call_tool(
                "gramps_apply_proposal",
                {"proposal_id": proposal_id, "confirm": True},
            )
            assert conflict.is_error is True

            forced = await client.call_tool(
                "gramps_apply_proposal",
                {
                    "proposal_id": proposal_id,
                    "confirm": True,
                    "force": True,
                },
            )
            assert forced.is_error is False
            fetched = await client.call_tool(
                "gramps_get", {"object_type": "note", "handle": handle}
            )
            assert "reviewed" in str(fetched.structured_content)
        finally:
            await client.call_tool(
                "gramps_delete_object",
                {"object_type": "note", "handle": handle, "confirm": True},
            )


@pytest.mark.anyio
@pytest.mark.skipif(
    not LIVE_WRITES,
    reason="Set GRAMPS_MCP_LIVE_WRITE_TESTS=1 for write round-trip tests",
)
async def test_merge_proposal_round_trip(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAMPS_MCP_REVIEW_DIR", str(tmp_path / "reviews"))
    async with Client(build_server(enable_writes=True)) as client:
        first = await client.call_tool(
            "gramps_create_note",
            {"data": {"text": "merge phoenix", "type": "Research"}},
        )
        second = await client.call_tool(
            "gramps_create_note",
            {"data": {"text": "merge titanic", "type": "Research"}},
        )
        phoenix = first.structured_content["handle"]
        titanic = second.structured_content["handle"]
        try:
            async with Client(build_server(enable_writes=False)) as reader:
                proposal = await reader.call_tool(
                    "gramps_propose_merge",
                    {
                        "object_type": "note",
                        "phoenix_handle": phoenix,
                        "titanic_handle": titanic,
                    },
                )
                assert proposal.is_error is False
                proposal_id = proposal.structured_content["proposal"]["id"]

            await client.call_tool(
                "gramps_approve_proposal", {"proposal_id": proposal_id}
            )
            applied = await client.call_tool(
                "gramps_apply_proposal",
                {"proposal_id": proposal_id, "confirm": True},
            )
            assert applied.is_error is False
            missing = await client.call_tool(
                "gramps_get", {"object_type": "note", "handle": titanic}
            )
            assert missing.is_error is True
        finally:
            for handle in (phoenix, titanic):
                await client.call_tool(
                    "gramps_delete_object",
                    {"object_type": "note", "handle": handle, "confirm": True},
                )

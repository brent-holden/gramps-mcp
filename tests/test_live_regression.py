from __future__ import annotations

import json
import os

import anyio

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


@pytest.fixture(autouse=True)
def _full_tool_surface(monkeypatch):
    """Live regression exercises the full surface, not the essential default."""

    monkeypatch.setenv("GRAMPS_MCP_TOOLSETS", "all")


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

        routed = await client.call_tool(
            "gramps_research_query",
            {
                "query": "Parish Register",
                "mode": "semantic",
                "limit": 5,
                "policy": {
                    "include_private": True,
                    "living": "include_all",
                },
            },
        )
        assert routed.is_error is False
        routed_payload = routed.structured_content
        assert routed_payload["routing"]["intent"] == "semantic"
        semantic = routed_payload["results"]["semantic"]
        assert semantic["count"] >= 1
        assert all(
            hit["handle"] and hit["object_type"]
            for hit in semantic["results"]
        )
        assert any(
            hit["object_type"] == "source"
            for hit in semantic["results"]
        )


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


def _assert_claims_and_references(payload, *, require_evidence=True):
    claims = payload.get("claims") or []
    assert claims
    claim_ids = {claim["claim_id"] for claim in claims}
    citations = payload.get("citations") or []
    sources = payload.get("sources") or []
    if require_evidence:
        assert citations
        assert sources
    citation_handles = {
        citation.get("citation_handle") for citation in citations
    }
    source_handles = {source.get("handle") for source in sources}
    for claim in claims:
        assert claim["claim_id"]
        assert claim["text"]
        assert set(claim.get("citation_handles") or []) <= citation_handles
        assert set(claim.get("source_handles") or []) <= source_handles
    narrative = payload.get("narrative")
    if narrative:
        assert set(narrative.get("claims_used") or []) <= claim_ids
        for reference in narrative.get("references") or []:
            assert reference["citation_handle"] in citation_handles
            if reference.get("source_handle"):
                assert reference["source_handle"] in source_handles


async def _family_handles_for(client, handle: str) -> list[str]:
    person = await client.call_tool(
        "gramps_get",
        {"object_type": "person", "handle": handle},
    )
    assert person.is_error is False
    payload = person.structured_content
    return [
        family_handle
        for key in ("family_list", "parent_family_list")
        for family_handle in payload.get(key) or []
        if isinstance(family_handle, str) and family_handle
    ]


@pytest.mark.anyio
async def test_research_assistant_read_only_workflows():
    policy = {"include_private": True, "living": "include_all"}
    async with Client(build_server(enable_writes=False)) as client:
        handle = await _find_handle(client, "person", "Evidence Person")

        briefing = await client.call_tool(
            "gramps_get_person_briefing",
            {"handle": handle, "policy": policy},
        )
        assert briefing.is_error is False
        briefing_payload = briefing.structured_content
        _assert_claims_and_references(briefing_payload)
        assert briefing_payload["person"]["handle"] == handle
        assert briefing_payload["summary"]["counts"]["cited_facts"] >= 1
        assert briefing_payload["narrative"]["text"]

        biography = await client.call_tool(
            "gramps_get_source_backed_biography",
            {"handle": handle, "policy": policy},
        )
        assert biography.is_error is False
        biography_payload = biography.structured_content
        _assert_claims_and_references(biography_payload)
        assert biography_payload["narrative"]["text"]
        assert biography_payload["conflicts"]

        questions = await client.call_tool(
            "gramps_suggest_research_questions",
            {"handle": handle, "policy": policy},
        )
        assert questions.is_error is False
        question_payload = questions.structured_content
        assert question_payload["questions"]
        assert question_payload["counts"]["questions"] == len(
            question_payload["questions"]
        )
        assert all(
            question["question"] and question["based_on"]
            for question in question_payload["questions"]
        )

        recommendations = await client.call_tool(
            "gramps_recommend_next_records",
            {"handle": handle, "policy": policy},
        )
        assert recommendations.is_error is False
        recommendation_payload = recommendations.structured_content
        assert recommendation_payload["recommendations"]
        assert recommendation_payload["counts"]["recommendations"] == len(
            recommendation_payload["recommendations"]
        )
        for recommendation in recommendation_payload["recommendations"]:
            assert recommendation["record_type"]
            assert recommendation["rationale"]
            assert recommendation["based_on"]

        # Evidence Person has no spouse/child family in the integration tree,
        # so read a family handle from a person who does and exercise the
        # explicit family-handle route.
        family_handle = next(
            iter(await _family_handles_for(client, handle)), None
        )
        if family_handle is None:
            john_handle = await _find_handle(client, "person", "John Smith")
            family_handle = next(
                iter(await _family_handles_for(client, john_handle)), None
            )
        assert family_handle
        sheet = await client.call_tool(
            "gramps_get_family_group_sheet",
            {"family_handle": family_handle, "policy": policy},
        )
        assert sheet.is_error is False
        sheet_payload = sheet.structured_content
        _assert_claims_and_references(sheet_payload)
        assert sheet_payload["family"]["handle"] == family_handle
        assert sheet_payload["parents"]
        assert sheet_payload["children"]

        # The person route is valid even when no spouse/child family exists.
        person_sheet = await client.call_tool(
            "gramps_get_family_group_sheet",
            {"person_handle": handle, "policy": policy},
        )
        assert person_sheet.is_error is False
        assert person_sheet.structured_content["family"] is None
        assert person_sheet.structured_content["claims"] == []


@pytest.mark.anyio
async def test_research_assistant_privacy_overrides():
    async with Client(build_server(enable_writes=False)) as client:
        handle = await _find_handle(client, "person", "Living Person")

        excluded = await client.call_tool(
            "gramps_get_person_briefing", {"handle": handle}
        )
        assert excluded.is_error is False
        excluded_payload = excluded.structured_content
        assert excluded_payload["privacy"]["anchor_excluded"] is True
        assert excluded_payload["privacy"]["anchor_exclusion_reason"] == (
            "living"
        )
        assert excluded_payload["claims"] == []
        assert excluded_payload["narrative"] is None

        included = await client.call_tool(
            "gramps_get_person_briefing",
            {
                "handle": handle,
                "policy": {
                    "include_private": True,
                    "living": "include_all",
                },
            },
        )
        assert included.is_error is False
        included_payload = included.structured_content
        assert included_payload["privacy"]["anchor_excluded"] is False
        assert included_payload["claims"]
        assert included_payload["narrative"]["text"]


@pytest.mark.anyio
async def test_research_query_router_read_only():
    policy = {"include_private": True, "living": "include_all"}
    async with Client(build_server(enable_writes=False)) as client:
        handle = await _find_handle(client, "person", "Evidence Person")

        evidence = await client.call_tool(
            "gramps_research_query",
            {
                "query": "What is the evidence for this person's birth?",
                "person_handle": handle,
                "policy": policy,
            },
        )
        assert evidence.is_error is False
        evidence_payload = evidence.structured_content
        assert evidence_payload["routing"]["intent"] == "evidence"
        assert evidence_payload["answer"]
        assert evidence_payload["answer"]["claims"]
        _assert_claims_and_references(evidence_payload["answer"])

        search = await client.call_tool(
            "gramps_research_query",
            {"query": "Boston", "limit": 10},
        )
        assert search.is_error is False
        search_payload = search.structured_content
        assert search_payload["routing"]["intent"] == "search"
        hits = search_payload["results"]["search"]["items"]
        assert hits
        assert all(hit["handle"] for hit in hits)
        assert all(
            hit["object_type"] and hit["title"] is not None for hit in hits
        )
        called = {
            call["name"]
            for call in search_payload["routing"]["tools_called"]
        }
        assert "gramps_search" in called
        assert not any(
            name.startswith(
                ("gramps_create_", "gramps_update_", "gramps_delete_")
            )
            for name in called
        )
        assert "gramps_semantic_index" not in called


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
async def test_privacy_aware_sharing():
    async with Client(build_server(enable_writes=False)) as client:
        handle = await _find_handle(client, "person", "Living Person")

        summary = await client.call_tool(
            "gramps_get_privacy_summary",
            {
                "object_type": "person",
                "handle": handle,
                "policy": {"living": "full_name_only"},
            },
        )
        assert summary.is_error is False
        assert summary.structured_content["living"] is True
        assert summary.structured_content["living_known"] is True
        assert summary.structured_content["action"] == "restrict_living"

        restricted = await client.call_tool(
            "gramps_get_redacted_records",
            {
                "object_type": "person",
                "handles": [handle],
                "policy": {"living": "full_name_only"},
            },
        )
        assert restricted.is_error is False
        item = restricted.structured_content["items"][0]
        assert item["primary_name"]["first_name"] == "Living"
        assert "event_ref_list" not in item
        assert item["family_list"] == []
        assert item["parent_family_list"]

        omitted = await client.call_tool(
            "gramps_get_redacted_records",
            {
                "object_type": "person",
                "handles": [handle],
                "policy": {"living": "exclude_all"},
            },
        )
        assert omitted.is_error is False
        assert omitted.structured_content["count"] == 0
        assert omitted.structured_content["omitted"] == 1

        preview = await client.call_tool(
            "gramps_preview_redaction",
            {
                "policy": {"living": "exclude_all"},
                "object_types": ["person"],
                "limit": 100,
            },
        )
        assert preview.is_error is False
        assert preview.structured_content["counts"]["person"]["omitted"] >= 1
        assert all(
            entry["record"].get("handle") != handle
            for entry in preview.structured_content["items"]
        )

        exported = await client.call_tool(
            "gramps_export_tree_redacted",
            {"extension": "ged", "policy": {"living": "exclude_all"}},
        )
        assert exported.is_error is False
        assert "Living /Person/" not in exported.structured_content["content"]
        assert "SecretPrivateEvent" not in exported.structured_content["content"]

        named = await client.call_tool(
            "gramps_export_tree_redacted",
            {"extension": "ged", "policy": {"living": "full_name_only"}},
        )
        assert named.is_error is False
        assert "Living /Person/" in named.structured_content["content"]
        assert "SecretPrivateEvent" not in named.structured_content["content"]

        with_private = await client.call_tool(
            "gramps_export_tree_redacted",
            {
                "extension": "ged",
                "policy": {
                    "include_private": True,
                    "living": "include_all",
                },
            },
        )
        assert with_private.is_error is False
        assert "SecretPrivateEvent" in with_private.structured_content["content"]
        assert "Living /Person/" in with_private.structured_content["content"]

        john_handle = await _find_handle(client, "person", "John Smith")
        john = await client.call_tool(
            "gramps_get",
            {"object_type": "person", "handle": john_handle},
        )
        assert john.is_error is False
        report = await client.call_tool(
            "gramps_generate_report_redacted",
            {
                "report_id": "det_descendant_report",
                "person_gramps_id": john.structured_content["gramps_id"],
                "generations": 2,
                "options": {"incevents": True},
                "policy": {
                    "include_private": False,
                    "living": "exclude_all",
                },
            },
        )
        assert report.is_error is False
        assert report.structured_content["content"]
        assert "Living" not in report.structured_content["content"]
        assert "SecretPrivateEvent" not in report.structured_content["content"]

        report_all = await client.call_tool(
            "gramps_generate_report_redacted",
            {
                "report_id": "det_descendant_report",
                "person_gramps_id": john.structured_content["gramps_id"],
                "generations": 2,
                "options": {"incevents": True},
                "policy": {
                    "include_private": True,
                    "living": "include_all",
                },
            },
        )
        assert report_all.is_error is False
        assert "Living" in report_all.structured_content["content"]
        assert "SecretPrivateEvent" in report_all.structured_content["content"]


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

            preview = await client.call_tool(
                "gramps_apply_proposal",
                {
                    "proposal_id": proposal_id,
                    "confirm": True,
                    "force": True,
                },
            )
            assert preview.is_error is False
            assert preview.structured_content["requires_reconfirmation"] is True
            fresh = preview.structured_content["fresh_preview"]
            assert fresh["object"]["text"]["string"] == "reviewed"
            assert preview.structured_content["current"]["etag"]

            forced = await client.call_tool(
                "gramps_apply_proposal",
                {
                    "proposal_id": proposal_id,
                    "confirm": True,
                    "force": True,
                    "force_token": preview.structured_content["force_token"],
                },
            )
            assert forced.is_error is False
            assert forced.structured_content["proposal"]["status"] == "applied"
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


@pytest.mark.anyio
async def test_merge_workbench_read_tools():
    async with Client(build_server(enable_writes=False)) as client:
        for object_type in ("person", "place", "source", "media", "family"):
            duplicates = await client.call_tool(
                "gramps_find_duplicate_candidates",
                {"object_type": object_type, "limit": 5, "scan_limit": 50},
            )
            assert duplicates.is_error is False, (
                object_type,
                duplicates.content,
            )
            payload = duplicates.structured_content
            assert payload["object_type"] == object_type
            assert payload["threshold"] > 0
            assert payload["examined"] >= 0
            assert isinstance(payload["candidates"], list)

        listing = await client.call_tool(
            "gramps_list", {"object_type": "person", "pagesize": 2}
        )
        people = listing.structured_content["items"]
        if len(people) < 2:
            return
        phoenix, titanic = people[0]["handle"], people[1]["handle"]
        preview = await client.call_tool(
            "gramps_preview_merge",
            {
                "object_type": "person",
                "phoenix_handle": phoenix,
                "titanic_handle": titanic,
            },
        )
        assert preview.is_error is False, preview.content
        assert preview.structured_content["fields"]
        assert preview.structured_content["suggested_plan"]["version"] == 1

        planned = await client.call_tool(
            "gramps_plan_merge",
            {
                "object_type": "person",
                "phoenix_handle": phoenix,
                "titanic_handle": titanic,
                "choices": {"primary_name": "phoenix"},
            },
        )
        assert planned.is_error is False, planned.content
        assert planned.structured_content["plan"]["choices"][
            "primary_name"
        ] == "phoenix"
        assert "result_preview" in planned.structured_content


async def _undo_merge_steps(client, undo_plan: dict) -> None:
    for step in undo_plan["steps"]:
        arguments = step["arguments"]
        undone = await client.call_tool(
            step["tool"],
            {
                "transaction_id": arguments["transaction_id"],
                "confirm": True,
                "force": arguments.get("force", False),
                "message": arguments.get("message"),
            },
        )
        assert undone.is_error is False, undone.content
        payload = undone.structured_content.get("result")
        task = payload.get("task") if isinstance(payload, dict) else None
        task_id = task.get("id") if isinstance(task, dict) else None
        if task_id:
            waited = await client.call_tool(
                "gramps_wait_for_task",
                {"task_id": task_id, "timeout": 120, "poll_interval": 1},
            )
            assert waited.is_error is False, waited.content


@pytest.mark.anyio
@pytest.mark.skipif(
    not LIVE_WRITES,
    reason="Set GRAMPS_MCP_LIVE_WRITE_TESTS=1 for write round-trip tests",
)
async def test_direct_merge_round_trip_and_undo():
    suffix = os.urandom(4).hex()
    phoenix_text = f"merge workbench phoenix {suffix}"
    titanic_text = f"merge workbench titanic {suffix}"
    async with Client(build_server(enable_writes=True)) as client:
        first = await client.call_tool(
            "gramps_create_note",
            {"data": {"text": phoenix_text, "type": "Research"}},
        )
        second = await client.call_tool(
            "gramps_create_note",
            {"data": {"text": titanic_text, "type": "Research"}},
        )
        assert first.is_error is False, first.content
        assert second.is_error is False, second.content
        phoenix = first.structured_content["handle"]
        titanic = second.structured_content["handle"]
        try:
            planned = await client.call_tool(
                "gramps_plan_merge",
                {
                    "object_type": "note",
                    "phoenix_handle": phoenix,
                    "titanic_handle": titanic,
                    "choices": {"text": "titanic"},
                },
            )
            assert planned.is_error is False, planned.content
            plan = planned.structured_content["plan"]
            assert planned.structured_content["unresolved_conflicts"] == []

            merged = await client.call_tool(
                "gramps_merge_records",
                {
                    "object_type": "note",
                    "phoenix_handle": phoenix,
                    "titanic_handle": titanic,
                    "plan": plan,
                    "dry_run": False,
                    "confirm": True,
                },
            )
            assert merged.is_error is False, merged.content
            result = merged.structured_content
            assert result["operation"] == "merged"
            assert result["titanic_deleted"] is True
            assert result["undo_plan"]["steps"]

            surviving = await client.call_tool(
                "gramps_get", {"object_type": "note", "handle": phoenix}
            )
            assert surviving.is_error is False
            assert titanic_text in str(surviving.structured_content)
            missing = await client.call_tool(
                "gramps_get", {"object_type": "note", "handle": titanic}
            )
            assert missing.is_error is True

            undo = await client.call_tool(
                "gramps_get_merge_undo_plan",
                {
                    "object_type": "note",
                    "phoenix_handle": phoenix,
                    "titanic_handle": titanic,
                    "merge_transaction_id": result["merge"]["transaction_id"],
                    "pre_merge_transaction_id": result[
                        "pre_merge_update"
                    ]["transaction_id"],
                    "post_merge_transaction_id": result[
                        "post_merge_update"
                    ]["transaction_id"],
                },
            )
            assert undo.is_error is False, undo.content
            await _undo_merge_steps(client, undo.structured_content)

            restored_phoenix = await client.call_tool(
                "gramps_get", {"object_type": "note", "handle": phoenix}
            )
            restored_titanic = await client.call_tool(
                "gramps_get", {"object_type": "note", "handle": titanic}
            )
            assert restored_phoenix.is_error is False
            assert restored_titanic.is_error is False
            assert phoenix_text in str(restored_phoenix.structured_content)
            assert titanic_text in str(restored_titanic.structured_content)
        finally:
            for handle in (phoenix, titanic):
                await client.call_tool(
                    "gramps_delete_object",
                    {
                        "object_type": "note",
                        "handle": handle,
                        "confirm": True,
                    },
                )


@pytest.mark.anyio
@pytest.mark.skipif(
    not LIVE_WRITES,
    reason="Set GRAMPS_MCP_LIVE_WRITE_TESTS=1 for write round-trip tests",
)
async def test_workbench_merge_proposal_round_trip(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAMPS_MCP_REVIEW_DIR", str(tmp_path / "reviews"))
    suffix = os.urandom(4).hex()
    phoenix_given = f"MergePhoenix{suffix}"
    titanic_given = f"MergeTitanic{suffix}"
    async with Client(build_server(enable_writes=True)) as client:
        first = await client.call_tool(
            "gramps_create_person",
            {"data": {"given_name": phoenix_given, "surname": "Workbench"}},
        )
        second = await client.call_tool(
            "gramps_create_person",
            {"data": {"given_name": titanic_given, "surname": "Workbench"}},
        )
        assert first.is_error is False, first.content
        assert second.is_error is False, second.content
        phoenix = first.structured_content["handle"]
        titanic = second.structured_content["handle"]
        try:
            async with Client(build_server(enable_writes=False)) as reader:
                proposed = await reader.call_tool(
                    "gramps_propose_merge",
                    {
                        "object_type": "person",
                        "phoenix_handle": phoenix,
                        "titanic_handle": titanic,
                        "workbench": True,
                        "choices": {"primary_name": "titanic"},
                    },
                )
                assert proposed.is_error is False, proposed.content
                assert proposed.structured_content["workbench"] is True
                proposal_id = proposed.structured_content["proposal"]["id"]

            approved = await client.call_tool(
                "gramps_approve_proposal", {"proposal_id": proposal_id}
            )
            assert approved.is_error is False, approved.content
            applied = await client.call_tool(
                "gramps_apply_proposal",
                {"proposal_id": proposal_id, "confirm": True},
            )
            assert applied.is_error is False, applied.content
            payload = applied.structured_content
            assert payload["proposal"]["status"] == "applied"
            result = payload["result"]
            assert result["operation"] == "merged"
            assert result["undo_plan"]["steps"]

            surviving = await client.call_tool(
                "gramps_get", {"object_type": "person", "handle": phoenix}
            )
            assert surviving.is_error is False
            assert titanic_given in str(surviving.structured_content)
            missing = await client.call_tool(
                "gramps_get", {"object_type": "person", "handle": titanic}
            )
            assert missing.is_error is True

            await _undo_merge_steps(client, result["undo_plan"])

            restored_phoenix = await client.call_tool(
                "gramps_get", {"object_type": "person", "handle": phoenix}
            )
            restored_titanic = await client.call_tool(
                "gramps_get", {"object_type": "person", "handle": titanic}
            )
            assert restored_phoenix.is_error is False
            assert restored_titanic.is_error is False
            assert phoenix_given in str(restored_phoenix.structured_content)
            assert titanic_given in str(restored_titanic.structured_content)
        finally:
            for handle in (phoenix, titanic):
                await client.call_tool(
                    "gramps_delete_object",
                    {
                        "object_type": "person",
                        "handle": handle,
                        "confirm": True,
                    },
                )


@pytest.mark.anyio
async def test_change_subscription_lifecycle(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAMPS_MCP_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv(
        "GRAMPS_MCP_MONITOR_DB", str(tmp_path / "monitor.sqlite3")
    )
    monkeypatch.setenv("GRAMPS_MCP_MONITOR_POLL_INTERVAL", "0")

    async with Client(build_server(enable_writes=False)) as client:
        created = await client.call_tool(
            "gramps_create_change_subscription",
            {
                "name": "live-monitor",
                "start": "latest",
                "include_tasks": True,
            },
        )
        assert created.is_error is False, created.content
        subscription = created.structured_content["subscription"]
        subscription_id = subscription["id"]
        assert created.structured_content["webhook_secret"] is None
        try:
            listed = await client.call_tool(
                "gramps_list_change_subscriptions", {}
            )
            assert listed.is_error is False
            assert any(
                item["id"] == subscription_id
                for item in listed.structured_content["subscriptions"]
            )

            stateless = await client.call_tool(
                "gramps_poll_changes",
                {"after_id": subscription["transaction_cursor"]},
            )
            assert stateless.is_error is False
            assert "next_after_id" in stateless.structured_content

            # include_tasks exercises the real /api/tasks/ endpoint; a task
            # does not need to exist for the poll to succeed.
            polled = await client.call_tool(
                "gramps_poll_change_subscription",
                {
                    "subscription_id": subscription_id,
                    "deliver_webhooks": False,
                },
            )
            assert polled.is_error is False, polled.content
            assert isinstance(polled.structured_content["warnings"], list)

            resource = await client.read_resource(
                f"gramps://changes/{subscription_id}"
            )
            body = json.loads(resource.contents[0].text)
            assert body["subscription"]["id"] == subscription_id
            assert "events" in body

            collection = await client.read_resource("gramps://changes")
            assert subscription_id in collection.contents[0].text

            events = await client.call_tool(
                "gramps_read_change_events",
                {"subscription_id": subscription_id, "limit": 10},
            )
            assert events.is_error is False
            assert "events" in events.structured_content

            ack = await client.call_tool(
                "gramps_ack_change_events",
                {
                    "subscription_id": subscription_id,
                    "through_event_id": 0,
                },
            )
            assert ack.is_error is False
            assert ack.structured_content["read_cursor"] == 0
        finally:
            deleted = await client.call_tool(
                "gramps_delete_change_subscription",
                {"subscription_id": subscription_id},
            )
            assert deleted.is_error is False


@pytest.mark.anyio
@pytest.mark.skipif(
    not LIVE_WRITES,
    reason="Set GRAMPS_MCP_LIVE_WRITE_TESTS=1 for write round-trip tests",
)
async def test_change_monitoring_research_log_events(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAMPS_MCP_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv(
        "GRAMPS_MCP_MONITOR_DB", str(tmp_path / "monitor.sqlite3")
    )
    monkeypatch.setenv("GRAMPS_MCP_MONITOR_POLL_INTERVAL", "0")

    async with Client(build_server(enable_writes=True)) as client:
        handle = await _find_handle(client, "person", "Evidence Person")
        created_sub = await client.call_tool(
            "gramps_create_change_subscription",
            {
                "name": "research-log-monitor",
                "start": "latest",
                "include_research_log": True,
            },
        )
        assert created_sub.is_error is False, created_sub.content
        subscription_id = created_sub.structured_content["subscription"]["id"]
        note_handle = None
        try:
            created = await client.call_tool(
                "gramps_add_research_log_entry",
                {
                    "object_type": "person",
                    "handle": handle,
                    "objective": "Monitoring integration",
                    "result": "found",
                    "findings": "Watched by the change monitor",
                },
            )
            assert created.is_error is False, created.content
            note_handle = created.structured_content["note"]["handle"]

            events: list[dict] = []
            for _ in range(20):
                polled = await client.call_tool(
                    "gramps_poll_change_subscription",
                    {
                        "subscription_id": subscription_id,
                        "deliver_webhooks": False,
                    },
                )
                assert polled.is_error is False, polled.content
                read = await client.call_tool(
                    "gramps_read_change_events",
                    {
                        "subscription_id": subscription_id,
                        "after_event_id": 0,
                        "use_read_cursor": False,
                        "limit": 1000,
                    },
                )
                assert read.is_error is False
                events = read.structured_content["events"]
                kinds = {event["kind"] for event in events}
                if "research_log.added" in kinds and any(
                    kind.startswith("record.") for kind in kinds
                ):
                    break
                await anyio.sleep(0.5)

            research_events = [
                event
                for event in events
                if event["kind"] == "research_log.added"
            ]
            assert research_events, events
            assert (
                research_events[0]["research_log"]["objective"]
                == "Monitoring integration"
            )
            assert research_events[0]["research_log"]["result"] == "found"
            assert any(
                event["kind"].startswith("record.") for event in events
            )
        finally:
            deleted_sub = await client.call_tool(
                "gramps_delete_change_subscription",
                {"subscription_id": subscription_id},
            )
            assert deleted_sub.is_error is False
            if note_handle is not None:
                deleted_note = await client.call_tool(
                    "gramps_delete_object",
                    {
                        "object_type": "note",
                        "handle": note_handle,
                        "confirm": True,
                    },
                )
                assert deleted_note.is_error is False


# --- GEDCOM/tree diff-and-merge ---------------------------------------------

_DIFF_GEDCOM_HEADER = (
    "0 HEAD\n1 SOUR Diff Live Test\n1 GEDC\n2 VERS 5.5.1\n"
    "2 FORM LINEAGE-LINKED\n1 CHAR UTF-8\n"
)
_DIFF_TARGET = (
    "0 @I90@ INDI\n1 NAME Diffupdate /Target/\n1 SEX F\n"
    "1 BIRT\n2 DATE 5 MAY 1850\n1 DEAT\n2 DATE 1 JUN 1920\n"
)


def _ok(result, label: str):
    assert result.is_error is False, f"{label}: {result.content[0].text}"
    return result.structured_content


def _diff_env(tmp_path, monkeypatch):
    """Isolate diff sessions; reuse the script's import root when set."""

    import_root = os.environ.get("GRAMPS_MCP_IMPORT_ROOT") or str(
        tmp_path / "imports"
    )
    os.makedirs(import_root, exist_ok=True)
    monkeypatch.setenv("GRAMPS_MCP_IMPORT_ROOT", import_root)
    monkeypatch.setenv("GRAMPS_MCP_DIFF_DIR", str(tmp_path / "diffs"))
    monkeypatch.setenv("GRAMPS_MCP_REVIEW_DIR", str(tmp_path / "reviews"))
    return import_root


def _write_gedcom(import_root: str, name: str, body: str) -> str:
    filename = f"{name}-{os.getpid()}.ged"
    with open(os.path.join(import_root, filename), "w", encoding="utf-8") as fh:
        fh.write(_DIFF_GEDCOM_HEADER + body + "0 TRLR\n")
    return filename


async def _person_by_name(client, given: str) -> dict | None:
    listing = _ok(
        await client.call_tool(
            "gramps_list",
            {"object_type": "person", "pagesize": 100, "profile": None},
        ),
        "list people",
    )
    for item in listing["items"]:
        if (item.get("primary_name") or {}).get("first_name") == given:
            return item
    return None


async def _apply_session(client, session_id: str) -> dict:
    preview = _ok(
        await client.call_tool("gramps_apply_diff", {"session_id": session_id}),
        "apply preview",
    )
    assert preview["requires_plan_confirmation"] is True
    plan_hash = preview["plan_hash"]
    dry = _ok(
        await client.call_tool(
            "gramps_apply_diff",
            {"session_id": session_id, "plan_hash": plan_hash, "dry_run": True},
        ),
        "apply dry run",
    )
    assert dry["dry_run"] is True
    assert dry["issues"] == []
    unconfirmed = await client.call_tool(
        "gramps_apply_diff", {"session_id": session_id, "plan_hash": plan_hash}
    )
    assert unconfirmed.is_error is True
    assert "confirm=true" in unconfirmed.content[0].text
    return _ok(
        await client.call_tool(
            "gramps_apply_diff",
            {"session_id": session_id, "plan_hash": plan_hash, "confirm": True},
        ),
        "apply",
    )


@pytest.mark.anyio
async def test_diff_tree_self_comparison_is_empty(tmp_path, monkeypatch):
    _diff_env(tmp_path, monkeypatch)
    profiles = tmp_path / "profiles.json"
    profiles.write_text(
        json.dumps(
            {
                "profiles": {
                    "mirror": {
                        "api_url": os.environ["GRAMPS_API_URL"],
                        "username": os.environ["GRAMPS_USERNAME"],
                        "password": os.environ["GRAMPS_PASSWORD"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    profiles.chmod(0o600)
    monkeypatch.setenv("GRAMPS_MCP_PROFILES_FILE", str(profiles))
    monkeypatch.delenv("GRAMPS_MCP_PROFILE", raising=False)
    async with Client(build_server(enable_writes=False)) as client:
        tools = {tool.name for tool in (await client.list_tools()).tools}
        assert "gramps_compare_trees" in tools
        assert "gramps_apply_diff" not in tools
        compared = _ok(
            await client.call_tool(
                "gramps_compare_trees", {"source_profile": "mirror"}
            ),
            "compare trees",
        )
        by_action = compared["stats"]["by_action"]
        assert set(by_action) <= {"noop"}, by_action
        assert by_action.get("noop", 0) >= 1
        assert compared["conflict_count"] == 0
        listed = _ok(
            await client.call_tool("gramps_list_diff_sessions", {}),
            "list sessions",
        )
        assert listed["sessions"][0]["id"] == compared["session_id"]
        assert listed["sessions"][0]["source"]["kind"] == "tree"


@pytest.mark.anyio
@pytest.mark.skipif(
    not LIVE_WRITES,
    reason="Set GRAMPS_MCP_LIVE_WRITE_TESTS=1 for write round-trip tests",
)
async def test_gedcom_diff_preview_apply_privacy_and_undo(tmp_path, monkeypatch):
    import_root = _diff_env(tmp_path, monkeypatch)
    first = _write_gedcom(
        import_root,
        "diff-first",
        _DIFF_TARGET
        + "0 @I91@ INDI\n1 NAME Diffliving /Child/\n1 SEX M\n"
        "1 BIRT\n2 DATE 4 APR 2015\n"
        "0 @I92@ INDI\n1 NAME Diffprivate /Record/\n1 SEX F\n"
        "1 RESN confidential\n1 BIRT\n2 DATE 2 FEB 1890\n"
        "1 DEAT\n2 DATE 3 MAR 1950\n",
    )
    second = _write_gedcom(
        import_root,
        "diff-second",
        _DIFF_TARGET
        + "1 OCCU Blacksmith\n"
        "0 @I93@ INDI\n1 NAME Diffsecond /Addition/\n1 SEX M\n"
        "1 BIRT\n2 DATE 7 JUL 1855\n1 DEAT\n2 DATE 8 AUG 1930\n",
    )
    created_names = ("Diffupdate", "Diffliving", "Diffprivate", "Diffsecond")
    first_id: str | None = None
    second_id: str | None = None
    first_undone = second_undone = False
    async with Client(build_server(enable_writes=True)) as client:
        try:
            # 1. Preview additions; private and living data are redacted.
            compared = _ok(
                await client.call_tool(
                    "gramps_compare_gedcom", {"file_path": first}
                ),
                "compare first",
            )
            first_id = compared["session_id"]
            assert compared["stats"]["by_action"].get("add", 0) >= 3
            assert compared["conflict_count"] == 0
            people = _ok(
                await client.call_tool(
                    "gramps_get_diff_session",
                    {
                        "session_id": first_id,
                        "object_type": "person",
                        "action": "add",
                    },
                ),
                "get first session",
            )["changes"]
            by_key = {change["incoming_key"]: change for change in people}
            private_change = by_key["person:I92"]
            assert private_change["redacted"] is True
            assert private_change["payload"] is None
            living_change = by_key["person:I91"]
            assert living_change["payload"]["primary_name"]["first_name"] == (
                "Diffliving"
            )
            assert "event_ref_list" not in living_change["payload"]

            applied = await _apply_session(client, first_id)
            assert applied["status"] == "applied"
            assert applied["semantic_index_stale"] is True
            private_person = await _person_by_name(client, "Diffprivate")
            assert private_person is not None
            assert private_person["private"] is True
            target = await _person_by_name(client, "Diffupdate")
            assert target is not None
            target_events = len(target.get("event_ref_list") or [])

            # 2. A second GEDCOM updates the new record and adds another.
            compared = _ok(
                await client.call_tool(
                    "gramps_compare_gedcom", {"file_path": second}
                ),
                "compare second",
            )
            second_id = compared["session_id"]
            assert compared["stats"]["by_action"].get("update") == 1
            assert compared["stats"]["by_action"].get("add", 0) >= 2
            listing = _ok(
                await client.call_tool(
                    "gramps_get_diff_session",
                    {"session_id": second_id, "action": "update"},
                ),
                "get second session",
            )
            update = listing["changes"][0]
            assert update["handle"] == target["handle"]
            detail = _ok(
                await client.call_tool(
                    "gramps_get_diff_change",
                    {"session_id": second_id, "change_id": update["id"]},
                ),
                "get change",
            )
            changed = {
                field["path"]: field["kind"]
                for field in detail["fields"]
                if field["kind"] != "same"
            }
            assert changed == {"event_ref_list": "add"}
            assert detail["expected_etag"]

            applied = await _apply_session(client, second_id)
            assert applied["status"] == "applied"
            updated = _ok(
                await client.call_tool(
                    "gramps_get",
                    {
                        "object_type": "person",
                        "handle": target["handle"],
                        "profile": None,
                    },
                ),
                "get updated",
            )
            assert len(updated["event_ref_list"]) == target_events + 1
            assert await _person_by_name(client, "Diffsecond") is not None

            # 3. Undo in reverse order restores the prior state.
            dry = _ok(
                await client.call_tool(
                    "gramps_undo_diff",
                    {"session_id": second_id, "dry_run": True},
                ),
                "undo dry run",
            )
            assert dry["steps"]
            undone = _ok(
                await client.call_tool(
                    "gramps_undo_diff",
                    {"session_id": second_id, "confirm": True},
                ),
                "undo second",
            )
            assert undone["status"] == "undone", undone
            second_undone = True
            restored = _ok(
                await client.call_tool(
                    "gramps_get",
                    {
                        "object_type": "person",
                        "handle": target["handle"],
                        "profile": None,
                    },
                ),
                "get restored",
            )
            assert len(restored["event_ref_list"]) == target_events
            assert await _person_by_name(client, "Diffsecond") is None

            undone = _ok(
                await client.call_tool(
                    "gramps_undo_diff",
                    {"session_id": first_id, "confirm": True},
                ),
                "undo first",
            )
            assert undone["status"] == "undone", undone
            first_undone = True
            for given in created_names:
                assert await _person_by_name(client, given) is None
        finally:
            # Best effort: never leave diff-created records behind.
            for session_id, done in (
                (second_id, second_undone),
                (first_id, first_undone),
            ):
                if session_id and not done:
                    await client.call_tool(
                        "gramps_undo_diff",
                        {"session_id": session_id, "confirm": True, "force": True},
                    )


@pytest.mark.anyio
@pytest.mark.skipif(
    not LIVE_WRITES
    or os.environ.get("GRAMPS_MCP_DIFF_ALLOW_DELETIONS", "").lower() != "true",
    reason=(
        "Set GRAMPS_MCP_LIVE_WRITE_TESTS=1 and "
        "GRAMPS_MCP_DIFF_ALLOW_DELETIONS=true for the diff deletion test"
    ),
)
async def test_gedcom_full_mode_deletion_apply_and_undo(tmp_path, monkeypatch):
    import_root = _diff_env(tmp_path, monkeypatch)
    async with Client(build_server(enable_writes=True)) as client:
        created = _ok(
            await client.call_tool(
                "gramps_create_person_with_birth_death",
                {
                    "given_name": "Diffdisposable",
                    "surname": "Deletion",
                    "gender": "male",
                    "birth_date": "1 Jan 1801",
                    "death_date": "1 Jan 1870",
                },
            ),
            "create disposable",
        )
        person_handle = created["person"]["handle"]
        cleanup = [
            ("person", person_handle),
            *(
                ("event", created[key]["handle"])
                for key in ("birth_event", "death_event")
                if isinstance(created.get(key), dict)
            ),
        ]
        try:
            exported = _ok(
                await client.call_tool("gramps_export_tree", {"extension": "ged"}),
                "export",
            )
            xref = f"@{created['person']['gramps_id']}@"
            lines: list[str] = []
            skipping = False
            for line in exported["content"].splitlines():
                if line.startswith("0 "):
                    skipping = line.startswith(f"0 {xref} ")
                if not skipping:
                    lines.append(line)
            filename = f"diff-minus-{os.getpid()}.ged"
            with open(
                os.path.join(import_root, filename), "w", encoding="utf-8"
            ) as fh:
                fh.write("\n".join(lines) + "\n")

            # The exporter omits some records (for example private data), so
            # the coverage guard is relaxed and nothing is auto-selected;
            # only the disposable person's deletion is selected explicitly.
            compared = _ok(
                await client.call_tool(
                    "gramps_compare_gedcom",
                    {
                        "file_path": filename,
                        "source_mode": "full",
                        "auto_select": "none",
                        "match_options": {"deletion_min_match_ratio": 0.0},
                    },
                ),
                "compare full",
            )
            session_id = compared["session_id"]
            deletions = _ok(
                await client.call_tool(
                    "gramps_get_diff_session",
                    {"session_id": session_id, "action": "delete", "pagesize": 200},
                ),
                "get deletions",
            )["changes"]
            target = next(
                change for change in deletions if change["handle"] == person_handle
            )
            assert target["selected"] is False
            assert target["impact"]["total"] == 0
            _ok(
                await client.call_tool(
                    "gramps_select_diff_changes",
                    {"session_id": session_id, "change_ids": [target["id"]]},
                ),
                "select deletion",
            )
            preview = _ok(
                await client.call_tool("gramps_apply_diff", {"session_id": session_id}),
                "deletion plan",
            )
            assert preview["plan"]["stats"]["deletes"] == 1
            assert preview["plan"]["stats"]["total"] == 1
            gated = await client.call_tool(
                "gramps_apply_diff",
                {
                    "session_id": session_id,
                    "plan_hash": preview["plan_hash"],
                    "confirm": True,
                },
            )
            assert gated.is_error is True
            assert "allow_deletions" in gated.content[0].text
            applied = _ok(
                await client.call_tool(
                    "gramps_apply_diff",
                    {
                        "session_id": session_id,
                        "plan_hash": preview["plan_hash"],
                        "confirm": True,
                        "allow_deletions": True,
                    },
                ),
                "apply deletion",
            )
            assert applied["status"] == "applied"
            gone = await client.call_tool(
                "gramps_get", {"object_type": "person", "handle": person_handle}
            )
            assert gone.is_error is True

            undone = _ok(
                await client.call_tool(
                    "gramps_undo_diff", {"session_id": session_id, "confirm": True}
                ),
                "undo deletion",
            )
            assert undone["status"] == "undone", undone
            restored = _ok(
                await client.call_tool(
                    "gramps_get",
                    {"object_type": "person", "handle": person_handle, "profile": None},
                ),
                "get restored",
            )
            assert restored["primary_name"]["first_name"] == "Diffdisposable"
        finally:
            for object_type, handle in cleanup:
                await client.call_tool(
                    "gramps_delete_object",
                    {"object_type": object_type, "handle": handle, "confirm": True},
                )


@pytest.mark.anyio
@pytest.mark.skipif(
    not LIVE_WRITES,
    reason="Set GRAMPS_MCP_LIVE_WRITE_TESTS=1 for write round-trip tests",
)
async def test_write_journal_idempotency_and_unified_undo(monkeypatch):
    monkeypatch.setenv("GRAMPS_MCP_CACHE_TTL", "0")
    monkeypatch.setenv("GRAMPS_MCP_TREE_ID", "live-test-tree")
    suffix = os.urandom(4).hex()
    key = f"live-journal-{suffix}"
    async with Client(build_server(enable_writes=True)) as client:
        created = await client.call_tool(
            "gramps_create_note",
            {
                "data": {"text": f"journal {suffix}", "type": "Research"},
                "idempotency_key": key,
            },
        )
        assert created.is_error is False, created.content
        handle = created.structured_content["handle"]
        batch_id = created.structured_content["write_batch_id"]
        try:
            replay = await client.call_tool(
                "gramps_create_note",
                {
                    "data": {
                        "text": f"journal {suffix}",
                        "type": "Research",
                    },
                    "idempotency_key": key,
                },
            )
            assert replay.is_error is False, replay.content
            assert replay.structured_content["idempotent_replay"] is True
            assert replay.structured_content["handle"] == handle
            assert replay.structured_content["write_batch_id"] == batch_id

            listed = await client.call_tool(
                "gramps_list_write_batches", {"tool": "gramps_create_note"}
            )
            assert listed.is_error is False, listed.content
            assert any(
                item["id"] == batch_id
                for item in listed.structured_content["batches"]
            )
            fetched = await client.call_tool(
                "gramps_get_write_batch", {"batch_id": batch_id}
            )
            assert fetched.is_error is False, fetched.content
            assert fetched.structured_content["batch"]["origin"] == "direct"
            checked = await client.call_tool(
                "gramps_check_write_batch", {"batch_id": batch_id}
            )
            assert checked.is_error is False, checked.content
            assert checked.structured_content["undo_safe"] is True, (
                checked.structured_content
            )

            preview = await client.call_tool(
                "gramps_undo_write_batch",
                {
                    "batch_id": batch_id,
                    "dry_run": True,
                    "mode": "compensate",
                    "force": True,
                },
            )
            assert preview.is_error is False, preview.content
            assert preview.structured_content["steps"]
            undone = await client.call_tool(
                "gramps_undo_write_batch",
                {
                    "batch_id": batch_id,
                    "dry_run": False,
                    "confirm": True,
                    "mode": "compensate",
                    "force": True,
                },
            )
            assert undone.is_error is False, undone.content
            assert undone.structured_content["status"] == "undone"
            missing = await client.call_tool(
                "gramps_get", {"object_type": "note", "handle": handle}
            )
            assert missing.is_error is True
        finally:
            await client.call_tool(
                "gramps_delete_object",
                {
                    "object_type": "note",
                    "handle": handle,
                    "confirm": True,
                },
            )

        # Update undo restores the original text.
        original = f"original {suffix}"
        created = await client.call_tool(
            "gramps_create_note",
            {"data": {"text": original, "type": "Research"}},
        )
        assert created.is_error is False, created.content
        handle = created.structured_content["handle"]
        try:
            updated = await client.call_tool(
                "gramps_update_note",
                {"handle": handle, "data": {"text": f"updated {suffix}"}},
            )
            assert updated.is_error is False, updated.content
            update_batch = updated.structured_content["write_batch_id"]
            undone = await client.call_tool(
                "gramps_undo_write_batch",
                {
                    "batch_id": update_batch,
                    "dry_run": False,
                    "confirm": True,
                    "mode": "compensate",
                    "force": True,
                },
            )
            assert undone.is_error is False, undone.content
            assert undone.structured_content["status"] == "undone"
            restored = await client.call_tool(
                "gramps_get", {"object_type": "note", "handle": handle}
            )
            assert restored.is_error is False, restored.content
            assert original in str(restored.structured_content)
        finally:
            await client.call_tool(
                "gramps_delete_object",
                {
                    "object_type": "note",
                    "handle": handle,
                    "confirm": True,
                },
            )

        # Delete undo restores the record through transaction history.
        created = await client.call_tool(
            "gramps_create_note",
            {"data": {"text": f"delete {suffix}", "type": "Research"}},
        )
        assert created.is_error is False, created.content
        handle = created.structured_content["handle"]
        deleted = await client.call_tool(
            "gramps_delete_object",
            {
                "object_type": "note",
                "handle": handle,
                "confirm": True,
            },
        )
        assert deleted.is_error is False, deleted.content
        delete_batch = deleted.structured_content["write_batch_id"]
        undone = await client.call_tool(
            "gramps_undo_write_batch",
            {
                "batch_id": delete_batch,
                "dry_run": False,
                "confirm": True,
                "mode": "transaction",
                "force": True,
            },
        )
        assert undone.is_error is False, undone.content
        assert undone.structured_content["status"] == "undone"
        restored = await client.call_tool(
            "gramps_get", {"object_type": "note", "handle": handle}
        )
        assert restored.is_error is False, restored.content
        await client.call_tool(
            "gramps_delete_object",
            {
                "object_type": "note",
                "handle": handle,
                "confirm": True,
            },
        )


@pytest.mark.anyio
@pytest.mark.skipif(
    not LIVE_WRITES,
    reason="Set GRAMPS_MCP_LIVE_WRITE_TESTS=1 for write round-trip tests",
)
async def test_workflow_batch_undo_removes_created_records(monkeypatch):
    monkeypatch.setenv("GRAMPS_MCP_CACHE_TTL", "0")
    suffix = os.urandom(4).hex()
    async with Client(build_server(enable_writes=True)) as client:
        created = await client.call_tool(
            "gramps_create_person_with_birth_death",
            {
                "given_name": f"Journal{suffix}",
                "surname": "Workflow",
                "birth_date": "1 Jan 1900",
                "death_date": "2 Jan 1980",
            },
        )
        assert created.is_error is False, created.content
        result = created.structured_content
        batch_id = result["write_batch_id"]
        handles = [
            ("person", result["person"]["handle"]),
            ("event", result["birth_event"]["handle"]),
            ("event", result["death_event"]["handle"]),
        ]
        try:
            undone = await client.call_tool(
                "gramps_undo_write_batch",
                {
                    "batch_id": batch_id,
                    "dry_run": False,
                    "confirm": True,
                    "mode": "compensate",
                    "force": True,
                },
            )
            assert undone.is_error is False, undone.content
            assert undone.structured_content["status"] == "undone"
            for object_type, handle in handles:
                missing = await client.call_tool(
                    "gramps_get",
                    {"object_type": object_type, "handle": handle},
                )
                assert missing.is_error is True
        finally:
            for object_type, handle in handles:
                await client.call_tool(
                    "gramps_delete_object",
                    {
                        "object_type": object_type,
                        "handle": handle,
                        "confirm": True,
                    },
                )


@pytest.mark.anyio
@pytest.mark.skipif(
    not LIVE_WRITES,
    reason="Set GRAMPS_MCP_LIVE_WRITE_TESTS=1 for write round-trip tests",
)
async def test_merge_round_trip_uses_unified_undo(monkeypatch):
    monkeypatch.setenv("GRAMPS_MCP_CACHE_TTL", "0")
    suffix = os.urandom(4).hex()
    async with Client(build_server(enable_writes=True)) as client:
        first = await client.call_tool(
            "gramps_create_note",
            {"data": {"text": f"unified phoenix {suffix}", "type": "Research"}},
        )
        second = await client.call_tool(
            "gramps_create_note",
            {"data": {"text": f"unified titanic {suffix}", "type": "Research"}},
        )
        assert first.is_error is False, first.content
        assert second.is_error is False, second.content
        phoenix = first.structured_content["handle"]
        titanic = second.structured_content["handle"]
        try:
            planned = await client.call_tool(
                "gramps_plan_merge",
                {
                    "object_type": "note",
                    "phoenix_handle": phoenix,
                    "titanic_handle": titanic,
                    "choices": {"text": "titanic"},
                },
            )
            assert planned.is_error is False, planned.content
            merged = await client.call_tool(
                "gramps_merge_records",
                {
                    "object_type": "note",
                    "phoenix_handle": phoenix,
                    "titanic_handle": titanic,
                    "plan": planned.structured_content["plan"],
                    "dry_run": False,
                    "confirm": True,
                },
            )
            assert merged.is_error is False, merged.content
            batch_id = merged.structured_content["write_batch_id"]
            batch = await client.call_tool(
                "gramps_get_write_batch", {"batch_id": batch_id}
            )
            assert batch.is_error is False, batch.content
            assert batch.structured_content["batch"]["origin"] == "merge"
            assert batch.structured_content["batch"]["references"][
                "merge_undo_plan"
            ]["steps"]
            undone = await client.call_tool(
                "gramps_undo_write_batch",
                {
                    "batch_id": batch_id,
                    "dry_run": False,
                    "confirm": True,
                    "force": True,
                },
            )
            assert undone.is_error is False, undone.content
            assert undone.structured_content["status"] == "undone"
            for handle in (phoenix, titanic):
                restored = await client.call_tool(
                    "gramps_get", {"object_type": "note", "handle": handle}
                )
                assert restored.is_error is False, restored.content
        finally:
            for handle in (phoenix, titanic):
                await client.call_tool(
                    "gramps_delete_object",
                    {
                        "object_type": "note",
                        "handle": handle,
                        "confirm": True,
                    },
                )


@pytest.mark.anyio
@pytest.mark.skipif(
    not LIVE_WRITES,
    reason="Set GRAMPS_MCP_LIVE_WRITE_TESTS=1 for write round-trip tests",
)
async def test_diff_apply_creates_envelope_and_unified_undo(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("GRAMPS_MCP_CACHE_TTL", "0")
    import_root = _diff_env(tmp_path, monkeypatch)
    path = _write_gedcom(
        import_root,
        f"diff-envelope-{os.getpid()}.ged",
        "0 @I1@ INDI\n1 NAME Envelope /Person/\n1 SEX U\n",
    )
    async with Client(build_server(enable_writes=True)) as client:
        compared = _ok(
            await client.call_tool(
                "gramps_compare_gedcom", {"file_path": path}
            ),
            "compare envelope",
        )
        session_id = compared["session_id"]
        applied = await _apply_session(client, session_id)
        assert applied["status"] == "applied"
        batch_id = applied["write_batch_id"]
        batch = _ok(
            await client.call_tool(
                "gramps_get_write_batch", {"batch_id": batch_id}
            ),
            "get diff envelope",
        )["batch"]
        assert batch["origin"] == "diff"
        assert batch["operations"] == []
        assert batch["references"]["diff_session_id"] == session_id
        undone = _ok(
            await client.call_tool(
                "gramps_undo_write_batch",
                {
                    "batch_id": batch_id,
                    "dry_run": False,
                    "confirm": True,
                    "force": True,
                },
            ),
            "unified diff undo",
        )
        assert undone["status"] == "undone"
        assert await _person_by_name(client, "Envelope") is None


@pytest.mark.anyio
@pytest.mark.skipif(
    not (
        LIVE_WRITES
        and os.environ.get("GRAMPS_MCP_LIVE_BACKUP_TESTS") == "1"
    ),
    reason=(
        "Set GRAMPS_MCP_LIVE_WRITE_TESTS=1 and "
        "GRAMPS_MCP_LIVE_BACKUP_TESTS=1 for backup coverage"
    ),
)
async def test_auto_backup_precedes_destructive_write(monkeypatch):
    monkeypatch.setenv("GRAMPS_MCP_CACHE_TTL", "0")
    monkeypatch.setenv("GRAMPS_MCP_WRITE_AUTO_BACKUP", "destructive")
    async with Client(
        build_server(enable_writes=True, enable_admin=True)
    ) as client:
        before = await client.call_tool("gramps_list_backups", {})
        assert before.is_error is False, before.content
        created = await client.call_tool(
            "gramps_create_note",
            {"data": {"text": "backup probe", "type": "Research"}},
        )
        assert created.is_error is False, created.content
        handle = created.structured_content["handle"]
        try:
            deleted = await client.call_tool(
                "gramps_delete_object",
                {
                    "object_type": "note",
                    "handle": handle,
                    "confirm": True,
                    "auto_backup": True,
                },
            )
            assert deleted.is_error is False, deleted.content
            batch_id = deleted.structured_content["write_batch_id"]
            batch = await client.call_tool(
                "gramps_get_write_batch", {"batch_id": batch_id}
            )
            assert batch.is_error is False, batch.content
            assert batch.structured_content["batch"]["backup"]["status"] == (
                "succeeded"
            )
            after = await client.call_tool("gramps_list_backups", {})
            assert after.is_error is False, after.content
            assert len(after.structured_content["backups"]) >= len(
                before.structured_content["backups"]
            )
        finally:
            await client.call_tool(
                "gramps_delete_object",
                {
                    "object_type": "note",
                    "handle": handle,
                    "confirm": True,
                },
            )


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["warn", "redact", "strict"])
async def test_server_wide_privacy_modes(monkeypatch, mode):
    """Exercise the server-wide guard against the live integration tree."""

    monkeypatch.setenv("GRAMPS_MCP_PRIVACY_MODE", mode)
    async with Client(build_server(enable_writes=False)) as client:
        capabilities = await client.call_tool("gramps_get_capabilities", {})
        assert capabilities.is_error is False
        assert capabilities.structured_content["privacy"]["mode"] == mode

        listing = await client.call_tool(
            "gramps_list", {"object_type": "person", "pagesize": 5}
        )
        assert listing.is_error is False
        listed = listing.structured_content
        assert listed["privacy"]["mode"] == mode
        assert listed["privacy"]["enforced"] is (mode != "warn")
        handles = [
            item["handle"]
            for item in listed["items"]
            if isinstance(item, dict) and item.get("handle")
        ]

        search = await client.call_tool(
            "gramps_search",
            {"query": "a", "types": ["person"], "pagesize": 5},
        )
        assert search.is_error is False
        assert search.structured_content["privacy"]["mode"] == mode

        if not handles:
            pytest.skip("The integration tree has no listable people")

        fetched = await client.call_tool(
            "gramps_get", {"object_type": "person", "handle": handles[0]}
        )
        assert fetched.is_error is False
        assert fetched.structured_content["privacy"]["mode"] == mode

        timeline = await client.call_tool(
            "gramps_get_person_timeline", {"handle": handles[0]}
        )
        assert timeline.is_error is False
        assert timeline.structured_content["privacy"]["mode"] == mode

        if len(handles) >= 2:
            relationship = await client.call_tool(
                "gramps_get_relationship",
                {"handle1": handles[0], "handle2": handles[1]},
            )
            assert relationship.is_error is False
            assert relationship.structured_content["privacy"]["mode"] == mode

        facts = await client.call_tool(
            "gramps_get_facts",
            {"living": "IncludeAll", "private": True},
        )
        assert facts.is_error is False
        facts_privacy = facts.structured_content["privacy"]
        assert facts_privacy["mode"] == mode
        if mode in {"redact", "strict"}:
            assert "applied" in facts_privacy

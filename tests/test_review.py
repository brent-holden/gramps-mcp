from __future__ import annotations

import copy
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import httpx
import pytest
from mcp import Client

import gramps_mcp.server as server_module
from gramps_mcp.client import GrampsClient
from gramps_mcp.config import load_settings
from gramps_mcp.review import (
    REVIEW_LOCAL_WRITE_TOOL_NAMES,
    REVIEW_READ_TOOL_NAMES,
    REVIEW_WRITE_TOOL_NAMES,
    _get_optional,
)
from gramps_mcp.review_store import (
    ApplyRecord,
    Proposal,
    ReviewStore,
    new_proposal_id,
)
from gramps_mcp.server import build_server


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def review_env(monkeypatch, tmp_path):
    monkeypatch.setenv("GRAMPS_MCP_CONFIG", str(tmp_path / "missing.env"))
    monkeypatch.setenv("GRAMPS_API_URL", "http://gramps.test")
    monkeypatch.setenv("GRAMPS_USERNAME", "tester")
    monkeypatch.setenv("GRAMPS_PASSWORD", "secret")
    monkeypatch.setenv("GRAMPS_MCP_ENABLE_WRITES", "false")
    monkeypatch.setenv("GRAMPS_MCP_REVIEW_DIR", str(tmp_path / "reviews"))
    monkeypatch.setenv("GRAMPS_MCP_REVIEW_ACTOR", "tester")
    monkeypatch.setenv("GRAMPS_MCP_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv(
        "GRAMPS_MCP_MONITOR_DB", str(tmp_path / "monitor.sqlite3")
    )
    monkeypatch.setenv("GRAMPS_MCP_MONITOR_POLL_INTERVAL", "0")
    return tmp_path


def token_response(request: httpx.Request) -> httpx.Response | None:
    if request.url.path == "/api/token/":
        return httpx.Response(
            200, json={"access_token": "access", "refresh_token": "refresh"}
        )
    return None


def connect(monkeypatch, handler, *, writes: bool = False, admin: bool = False):
    real_client = GrampsClient

    def factory(settings):
        return real_client(settings, transport=httpx.MockTransport(handler))

    monkeypatch.setattr(server_module, "GrampsClient", factory)
    return Client(
        build_server(
            enable_writes=writes,
            enable_admin=admin,
            toolsets=frozenset({"all"}),
        )
    )


def make_proposal(tmp_path: Path, **overrides) -> Proposal:
    now = datetime.now(timezone.utc).isoformat()
    values = {
        "id": new_proposal_id(),
        "operation": "create",
        "status": "pending",
        "object_type": "note",
        "data": {
            "_class": "Note",
            "text": {"_class": "StyledText", "string": "A note"},
            "type": "Research",
        },
        "title": "Create note",
        "created_at": now,
        "updated_at": now,
        "created_by": "tester",
    }
    values.update(overrides)
    return Proposal(**values)


def test_review_tools_available_read_only(review_env):
    tools = {
        tool.name: tool
        for tool in anyio.run(
            build_server(
                enable_writes=False, toolsets=frozenset({"all"})
            ).list_tools
        )
    }
    for name in REVIEW_READ_TOOL_NAMES | REVIEW_LOCAL_WRITE_TOOL_NAMES:
        assert name in tools
        if name in REVIEW_READ_TOOL_NAMES:
            assert tools[name].annotations.read_only_hint is True
        else:
            assert tools[name].annotations.read_only_hint is False
            assert tools[name].annotations.destructive_hint is False
    for name in REVIEW_WRITE_TOOL_NAMES:
        assert name not in tools


@pytest.mark.anyio
async def test_propose_update_captures_etag_and_diff_without_writing(
    review_env, monkeypatch
):
    methods: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        methods.append(request.method)
        if request.method == "GET" and request.url.path == "/api/people/p1":
            return httpx.Response(
                200,
                json={
                    "_class": "Person",
                    "handle": "p1",
                    "gramps_id": "I1",
                    "primary_name": {
                        "first_name": "Ada",
                        "surname_list": [{"surname": "Lovelace"}],
                    },
                },
                headers={"ETag": '"v1"'},
            )
        return httpx.Response(500, json={"message": "should not write"})

    async with connect(monkeypatch, handler) as client:
        result = await client.call_tool(
            "gramps_propose_update",
            {
                "object_type": "person",
                "handle": "p1",
                "data": {"surname": "Byron"},
                "reason": "Marriage name",
            },
        )
        assert result.is_error is False
        proposal = result.structured_content["proposal"]
        assert proposal["status"] == "pending"
        assert proposal["integrity_ok"] is True

    assert methods == ["GET"]
    path = review_env / "reviews" / f"{proposal['id']}.json"
    assert path.is_file()
    stored = json.loads(path.read_text())
    assert stored["base"]["etag"] == '"v1"'
    paths = {change["path"] for change in stored["preview"]["changes"]}
    assert "primary_name.surname_list" in paths
    assert "primary_name.first_name" not in paths


@pytest.mark.anyio
async def test_propose_update_requires_etag_and_rejects_noop(
    review_env, monkeypatch
):
    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        return httpx.Response(
            200,
            json={
                "_class": "Person",
                "handle": "p1",
                "primary_name": {"first_name": "Ada"},
            },
        )

    async with connect(monkeypatch, handler) as client:
        missing_etag = await client.call_tool(
            "gramps_propose_update",
            {"object_type": "person", "handle": "p1", "data": {"gender": 1}},
        )
        assert missing_etag.is_error is True
        assert "ETag" in missing_etag.content[0].text

    assert not (review_env / "reviews").exists() or not list(
        (review_env / "reviews").glob("prop_*.json")
    )


@pytest.mark.anyio
async def test_propose_create_validates_and_persists(review_env, monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        raise AssertionError("No Gramps write should happen")

    async with connect(monkeypatch, handler) as client:
        created = await client.call_tool(
            "gramps_propose_create",
            {
                "object_type": "note",
                "data": {"text": "Research lead", "type": "Research"},
            },
        )
        assert created.is_error is False
        proposal_id = created.structured_content["proposal"]["id"]
        stored = json.loads(
            (review_env / "reviews" / f"{proposal_id}.json").read_text()
        )
        assert stored["data"]["text"]["_class"] == "StyledText"

        invalid = await client.call_tool(
            "gramps_propose_create",
            {"object_type": "person", "data": {"gender": 9}},
        )
        assert invalid.is_error is True


@pytest.mark.anyio
async def test_proposal_lifecycle_and_persistence(review_env, monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return token_response(request) or httpx.Response(404, json={})

    async with connect(monkeypatch, handler) as client:
        created = await client.call_tool(
            "gramps_propose_create",
            {"object_type": "note", "data": {"text": "note"}},
        )
        proposal_id = created.structured_content["proposal"]["id"]

        listed = await client.call_tool("gramps_list_proposals", {})
        assert listed.structured_content["total"] == 1

        fetched = await client.call_tool(
            "gramps_get_proposal", {"proposal_id": proposal_id}
        )
        assert fetched.is_error is False

        commented = await client.call_tool(
            "gramps_comment_proposal",
            {"proposal_id": proposal_id, "text": "Looks good"},
        )
        assert commented.is_error is False
        assert commented.structured_content["proposal"]["comment_count"] == 1

        approved = await client.call_tool(
            "gramps_approve_proposal", {"proposal_id": proposal_id}
        )
        assert approved.structured_content["proposal"]["status"] == "approved"

        pending = await client.call_tool("gramps_list_proposals", {})
        assert pending.structured_content["total"] == 0

        rejected = await client.call_tool(
            "gramps_reject_proposal", {"proposal_id": proposal_id}
        )
        assert rejected.structured_content["proposal"]["status"] == "rejected"

        approve_rejected = await client.call_tool(
            "gramps_approve_proposal", {"proposal_id": proposal_id}
        )
        assert approve_rejected.is_error is True


@pytest.mark.anyio
async def test_apply_requires_writes_and_confirmation(review_env, monkeypatch):
    methods: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        methods.append(request.method)
        if request.method == "GET" and request.url.path == "/api/notes/n1":
            return httpx.Response(
                200,
                json={
                    "_class": "Note",
                    "handle": "n1",
                    "gramps_id": "N1",
                    "text": {"_class": "StyledText", "string": "old"},
                },
                headers={"ETag": '"v1"'},
            )
        if request.method == "PUT" and request.url.path == "/api/notes/n1":
            assert request.headers["If-Match"] == '"v1"'
            return httpx.Response(
                200,
                json=[
                    {
                        "new": {
                            "_class": "Note",
                            "handle": "n1",
                            "gramps_id": "N1",
                        }
                    }
                ],
            )
        return httpx.Response(404, json={"message": "unexpected"})

    async with connect(monkeypatch, handler) as client:
        created = await client.call_tool(
            "gramps_propose_update",
            {
                "object_type": "note",
                "handle": "n1",
                "data": {"text": "new"},
            },
        )
        proposal_id = created.structured_content["proposal"]["id"]

    async with connect(monkeypatch, handler, writes=True) as client:
        await client.call_tool(
            "gramps_approve_proposal", {"proposal_id": proposal_id}
        )
        rejected = await client.call_tool(
            "gramps_apply_proposal", {"proposal_id": proposal_id}
        )
        assert rejected.is_error is True
        assert "confirm=true" in rejected.content[0].text
        assert "PUT" not in methods

        applied = await client.call_tool(
            "gramps_apply_proposal",
            {"proposal_id": proposal_id, "confirm": True},
        )
        assert applied.is_error is False
        assert applied.structured_content["proposal"]["status"] == "applied"

        again = await client.call_tool(
            "gramps_apply_proposal",
            {"proposal_id": proposal_id, "confirm": True},
        )
        assert again.structured_content["already_applied"] is True


@pytest.mark.anyio
async def test_apply_update_conflict_and_force(review_env, monkeypatch):
    state = {"etag": '"v2"'}

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.method == "GET" and request.url.path == "/api/notes/n1":
            return httpx.Response(
                200,
                json={
                    "_class": "Note",
                    "handle": "n1",
                    "text": {"_class": "StyledText", "string": "current"},
                },
                headers={"ETag": state["etag"]},
            )
        if request.method == "PUT" and request.url.path == "/api/notes/n1":
            assert request.headers["If-Match"] == state["etag"]
            return httpx.Response(
                200,
                json=[
                    {
                        "new": {
                            "_class": "Note",
                            "handle": "n1",
                            "gramps_id": "N1",
                        }
                    }
                ],
            )
        return httpx.Response(404, json={"message": "unexpected"})

    async with connect(monkeypatch, handler) as client:
        created = await client.call_tool(
            "gramps_propose_update",
            {
                "object_type": "note",
                "handle": "n1",
                "data": {"text": "reviewed"},
            },
        )
        proposal_id = created.structured_content["proposal"]["id"]

    state["etag"] = '"v3"'
    async with connect(monkeypatch, handler, writes=True) as client:
        await client.call_tool(
            "gramps_approve_proposal", {"proposal_id": proposal_id}
        )
        conflict = await client.call_tool(
            "gramps_apply_proposal",
            {"proposal_id": proposal_id, "confirm": True},
        )
        assert conflict.is_error is True
        assert "changed since" in conflict.content[0].text

        fetched = await client.call_tool(
            "gramps_get_proposal", {"proposal_id": proposal_id}
        )
        assert fetched.structured_content["status"] == "conflict"

        preview = await client.call_tool(
            "gramps_apply_proposal",
            {"proposal_id": proposal_id, "confirm": True, "force": True},
        )
        assert preview.is_error is False
        payload = preview.structured_content
        assert payload["requires_reconfirmation"] is True
        assert payload["proposal"]["status"] == "conflict"
        assert payload["current"]["etag"] == '"v3"'
        changed = {item["path"] for item in payload["fresh_preview"]["changes"]}
        assert "text.string" in changed

        forced = await client.call_tool(
            "gramps_apply_proposal",
            {
                "proposal_id": proposal_id,
                "confirm": True,
                "force": True,
                "force_token": payload["force_token"],
            },
        )
        assert forced.is_error is False
        assert forced.structured_content["proposal"]["status"] == "applied"


@pytest.mark.anyio
async def test_apply_create_uses_validated_create_path(review_env, monkeypatch):
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.method == "POST" and request.url.path == "/api/notes/":
            bodies.append(json.loads(request.content))
            return httpx.Response(
                201,
                json=[
                    {
                        "new": {
                            "_class": "Note",
                            "handle": "n1",
                            "gramps_id": "N1",
                        }
                    }
                ],
            )
        return httpx.Response(404, json={"message": "unexpected"})

    async with connect(monkeypatch, handler) as client:
        created = await client.call_tool(
            "gramps_propose_create",
            {
                "object_type": "note",
                "data": {"text": "A note", "type": "Research"},
            },
        )
        proposal_id = created.structured_content["proposal"]["id"]

    async with connect(monkeypatch, handler, writes=True) as client:
        await client.call_tool(
            "gramps_approve_proposal", {"proposal_id": proposal_id}
        )
        applied = await client.call_tool(
            "gramps_apply_proposal",
            {"proposal_id": proposal_id, "confirm": True},
        )
        assert applied.is_error is False
        assert applied.structured_content["result"]["handle"] == "n1"
        assert bodies[0]["text"]["_class"] == "StyledText"


@pytest.mark.anyio
async def test_merge_proposal_preflights_both_etags(review_env, monkeypatch):
    methods: list[str] = []
    etags = {"p1": '"p1-v1"', "p2": '"p2-v1"'}

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        methods.append(request.method)
        if request.method == "GET":
            handle = request.url.path.rsplit("/", 1)[-1]
            return httpx.Response(
                200,
                json={"_class": "Note", "handle": handle, "gramps_id": "N1"},
                headers={"ETag": etags[handle]},
            )
        if request.method == "POST" and request.url.path.endswith("/merge/p2"):
            return httpx.Response(200, json={})
        return httpx.Response(404, json={"message": "unexpected"})

    async with connect(monkeypatch, handler) as client:
        created = await client.call_tool(
            "gramps_propose_merge",
            {
                "object_type": "note",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
            },
        )
        proposal_id = created.structured_content["proposal"]["id"]

    etags["p2"] = '"p2-v2"'
    async with connect(monkeypatch, handler, writes=True) as client:
        await client.call_tool(
            "gramps_approve_proposal", {"proposal_id": proposal_id}
        )
        conflict = await client.call_tool(
            "gramps_apply_proposal",
            {"proposal_id": proposal_id, "confirm": True},
        )
        assert conflict.is_error is True
        assert not any(method == "POST" for method in methods)


@pytest.mark.anyio
async def test_change_feed_cursor_and_params(review_env, monkeypatch):
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.url.path == "/api/transactions/history/":
            seen.update(request.url.params)
            return httpx.Response(
                200,
                json=[{"id": 42, "changes": []}, {"id": 43, "changes": []}],
                headers={"X-Total-Count": "2"},
            )
        return httpx.Response(404, json={"message": "unexpected"})

    async with connect(monkeypatch, handler) as client:
        result = await client.call_tool(
            "gramps_get_change_feed",
            {"after_id": 41, "include_changes": True},
        )
        assert result.is_error is False
        assert seen["after_id"] == "41"
        assert seen["sort"] == "id"
        assert seen["old"] == "true"
        assert seen["new"] == "true"
        assert result.structured_content["next_after_id"] == 43


@pytest.mark.anyio
async def test_review_resources(review_env, monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.url.path == "/api/transactions/history/":
            return httpx.Response(
                200, json=[{"id": 1, "changes": []}], headers={"X-Total-Count": "1"}
            )
        return httpx.Response(404, json={"message": "unexpected"})

    async with connect(monkeypatch, handler) as client:
        created = await client.call_tool(
            "gramps_propose_create",
            {"object_type": "note", "data": {"text": "note"}},
        )
        assert created.is_error is False
        await client.list_resources()
        templates = await client.list_resource_templates()
        template_uris = {item.uri_template for item in templates.resource_templates}
        assert "gramps://review-queue/{status}" in template_uris
        assert "gramps://recent-changes/{after_id}" in template_uris
        queue = await client.read_resource("gramps://review-queue/active")
        assert created.structured_content["proposal"]["id"] in queue.contents[0].text
        changes = await client.read_resource("gramps://recent-changes/0")
        assert "next_after_id" in changes.contents[0].text


@pytest.mark.anyio
async def test_diff_sessions_resource_is_gated_like_review_queue(
    review_env, monkeypatch
):
    from gramps_mcp.diff import DiffOptions, DiffSession
    from gramps_mcp.diff_store import DiffStore, new_diff_id
    from gramps_mcp.tree_model import TreeSnapshot

    monkeypatch.setenv("GRAMPS_MCP_DIFF_DIR", str(review_env / "diffs"))
    session = DiffSession(
        id=new_diff_id(),
        source={"kind": "gedcom", "label": "test.ged"},
        options=DiffOptions().to_dict(),
    )
    DiffStore(review_env / "diffs").create(
        session, changes=[], incoming=TreeSnapshot(), current=TreeSnapshot()
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return token_response(request) or httpx.Response(404, json={})

    async with connect(monkeypatch, handler) as client:
        templates = await client.list_resource_templates()
        uris = {item.uri_template for item in templates.resource_templates}
        assert "gramps://diff-sessions/{status}" in uris
        active = await client.read_resource("gramps://diff-sessions/active")
        payload = json.loads(active.contents[0].text)
        assert payload["total"] == 1
        assert payload["items"][0]["id"] == session.id
        assert payload["counts"] == {"open": 1}

    async def templates_for(toolsets: set[str]) -> set[str]:
        server = build_server(enable_writes=False, toolsets=frozenset(toolsets))
        listed = await server.list_resource_templates()
        return {item.uri_template for item in listed}

    assert "gramps://diff-sessions/{status}" in await templates_for({"review"})
    assert "gramps://diff-sessions/{status}" not in await templates_for({"core"})


@pytest.mark.anyio
async def test_content_hash_detects_tampering(review_env, monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return token_response(request) or httpx.Response(404, json={})

    async with connect(monkeypatch, handler) as client:
        created = await client.call_tool(
            "gramps_propose_create",
            {"object_type": "note", "data": {"text": "original"}},
        )
        proposal_id = created.structured_content["proposal"]["id"]
        path = review_env / "reviews" / f"{proposal_id}.json"
        payload = json.loads(path.read_text())
        payload["data"]["text"]["string"] = "tampered"
        path.write_text(json.dumps(payload))

        fetched = await client.call_tool(
            "gramps_get_proposal", {"proposal_id": proposal_id}
        )
        assert fetched.structured_content["integrity_ok"] is False

    async with connect(monkeypatch, handler, writes=True) as client:
        await client.call_tool(
            "gramps_approve_proposal", {"proposal_id": proposal_id}
        )
        applied = await client.call_tool(
            "gramps_apply_proposal",
            {"proposal_id": proposal_id, "confirm": True},
        )
        assert applied.is_error is True
        assert "integrity" in applied.content[0].text


@pytest.mark.anyio
async def test_review_store_permissions_and_corruption(review_env):
    store = ReviewStore(review_env / "reviews")
    proposal = make_proposal(review_env)
    store.create(proposal)
    assert (review_env / "reviews").stat().st_mode & 0o777 == 0o700
    assert (review_env / "reviews" / f"{proposal.id}.json").stat().st_mode & 0o777 == 0o600

    corrupt = review_env / "reviews" / "prop_0000000000000000.json"
    corrupt.write_text("not json")
    proposals, skipped = store.list_all()
    assert [item.id for item in proposals] == [proposal.id]
    assert corrupt.name in skipped

    with pytest.raises(ValueError):
        store.path_for("../escape")


@pytest.mark.anyio
async def test_stale_applying_recovers_to_failed(review_env):
    store = ReviewStore(review_env / "reviews")
    old = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat()
    proposal = make_proposal(
        review_env,
        status="applying",
        created_at=old,
        updated_at=old,
        apply={
            "attempted_at": old,
            "attempted_by": "tester",
            "forced": False,
        },
    )
    store.create(proposal)
    recovered = store.get(proposal.id)
    assert recovered is not None
    # A create's outcome is unknown, so it must be reconciled, not retried.
    assert recovered.status == "needs_reconciliation"
    assert "interrupted" in (recovered.apply.error or "")

    update = make_proposal(
        review_env,
        operation="update",
        handle="n1",
        status="applying",
        created_at=old,
        updated_at=old,
        apply={"attempted_at": old, "attempted_by": "tester"},
    )
    store.create(update)
    recovered_update = store.get(update.id)
    assert recovered_update is not None
    assert recovered_update.status == "failed"
    assert "interrupted" in (recovered_update.apply.error or "")


def test_review_toolsets(review_env):
    review_only = {
        tool.name
        for tool in anyio.run(
            build_server(
                enable_writes=True,
                enable_admin=True,
                toolsets=frozenset({"review"}),
            ).list_tools
        )
    }
    assert "gramps_propose_create" in review_only
    assert "gramps_apply_proposal" in review_only
    assert "gramps_compare_gedcom" in review_only
    assert "gramps_compare_trees" in review_only
    assert "gramps_list_diff_sessions" in review_only
    assert "gramps_resolve_diff" in review_only
    assert "gramps_apply_diff" in review_only
    assert "gramps_undo_diff" in review_only
    assert "gramps_search" not in review_only

    writes_only = {
        tool.name
        for tool in anyio.run(
            build_server(
                enable_writes=True,
                enable_admin=True,
                toolsets=frozenset({"writes"}),
            ).list_tools
        )
    }
    assert "gramps_apply_proposal" in writes_only
    assert "gramps_apply_diff" in writes_only
    assert "gramps_undo_diff" in writes_only
    assert "gramps_compare_gedcom" not in writes_only
    assert "gramps_propose_create" not in writes_only


@pytest.mark.anyio
async def test_audit_redacts_proposal_data(review_env, monkeypatch, tmp_path):
    audit_path = tmp_path / "audit.log"
    monkeypatch.setenv("GRAMPS_MCP_AUDIT_LOG", str(audit_path))

    def handler(request: httpx.Request) -> httpx.Response:
        return token_response(request) or httpx.Response(404, json={})

    async with connect(monkeypatch, handler) as client:
        result = await client.call_tool(
            "gramps_propose_create",
            {
                "object_type": "note",
                "data": {"text": "sensitive proposal text"},
            },
        )
        assert result.is_error is False

    line = audit_path.read_text()
    assert '"data":"<redacted>"' in line
    assert "sensitive proposal text" not in line

@pytest.mark.anyio
async def test_diff_proposals_apply_through_review_workflow(
    review_env, monkeypatch
):
    from gramps_mcp.diff import Change, DiffOptions, DiffSession
    from gramps_mcp.diff_store import DiffStore, new_diff_id
    from gramps_mcp.tree_model import TreeSnapshot

    monkeypatch.setenv("GRAMPS_MCP_DIFF_DIR", str(review_env / "diffs"))
    planned = "c" * 32
    create = Change(
        action="add",
        object_type="note",
        incoming_key="note:N9",
        planned_handle=planned,
        payload={
            "_class": "Note",
            "handle": planned,
            "text": {"_class": "StyledText", "string": "from gedcom"},
        },
        selected=True,
        status="selected",
    )
    update = Change(
        action="update",
        object_type="note",
        incoming_key="note:N1",
        current_key="note:n1",
        handle="n1",
        expected_etag='"v1"',
        payload={
            "_class": "Note",
            "handle": "n1",
            "text": {"_class": "StyledText", "string": "updated"},
        },
        selected=True,
        status="selected",
    )
    session = DiffSession(
        id=new_diff_id(),
        source={"kind": "gedcom", "label": "test.ged"},
        options=DiffOptions().to_dict(),
    )
    DiffStore(review_env / "diffs").create(
        session,
        changes=[create, update],
        incoming=TreeSnapshot(),
        current=TreeSnapshot(),
    )
    writes: list[tuple[str, str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.method == "GET" and request.url.path == "/api/notes/n1":
            return httpx.Response(
                200,
                json={
                    "_class": "Note",
                    "handle": "n1",
                    "gramps_id": "N1",
                    "text": {"_class": "StyledText", "string": "old"},
                },
                headers={"ETag": '"v1"'},
            )
        if request.method == "GET" and request.url.path == f"/api/notes/{planned}":
            return httpx.Response(404, json={"message": "missing"})
        if request.method in {"POST", "PUT"}:
            body = json.loads(request.content or b"{}")
            writes.append(
                (request.method, request.url.path, request.headers.get("If-Match"))
            )
            handle = body.get("handle") if isinstance(body, dict) else None
            return httpx.Response(
                200,
                json=[
                    {
                        "new": {
                            "_class": "Note",
                            "handle": handle or "n1",
                            "gramps_id": "N2",
                        }
                    }
                ],
            )
        return httpx.Response(404, json={"message": "unexpected"})

    async with connect(monkeypatch, handler) as client:
        converted = await client.call_tool(
            "gramps_diff_to_proposals", {"session_id": session.id}
        )
        assert converted.is_error is False, converted.content
        created = converted.structured_content["created"]
        assert {item["operation"] for item in created} == {"create", "update"}

    store = ReviewStore(review_env / "reviews")
    proposals = {proposal.operation: proposal for proposal in store.list_all()[0]}
    assert proposals["create"].client_handle == planned
    assert proposals["update"].base is not None
    assert proposals["update"].base.etag == '"v1"'

    async with connect(monkeypatch, handler, writes=True) as client:
        for proposal in proposals.values():
            approved = await client.call_tool(
                "gramps_approve_proposal", {"proposal_id": proposal.id}
            )
            assert approved.is_error is False
            applied = await client.call_tool(
                "gramps_apply_proposal",
                {"proposal_id": proposal.id, "confirm": True},
            )
            assert applied.is_error is False, applied.content
            assert applied.structured_content["proposal"]["status"] == "applied"

    assert ("POST", "/api/notes/", None) in writes
    assert ("PUT", "/api/notes/n1", '"v1"') in writes


def test_review_toolset_constants_match_toolsets_module():
    from gramps_mcp import diff_tools, toolsets

    assert toolsets.REVIEW_READ_TOOL_NAMES == REVIEW_READ_TOOL_NAMES
    assert toolsets.REVIEW_LOCAL_WRITE_TOOL_NAMES == REVIEW_LOCAL_WRITE_TOOL_NAMES
    assert toolsets.REVIEW_WRITE_TOOL_NAMES == REVIEW_WRITE_TOOL_NAMES
    assert toolsets.DIFF_READ_TOOL_NAMES == diff_tools.DIFF_READ_TOOL_NAMES
    assert (
        toolsets.DIFF_LOCAL_WRITE_TOOL_NAMES
        == diff_tools.DIFF_LOCAL_WRITE_TOOL_NAMES
    )
    assert toolsets.DIFF_WRITE_TOOL_NAMES == diff_tools.DIFF_WRITE_TOOL_NAMES


# --- Merge workbench proposals ---------------------------------------------


class WorkbenchState:
    """Stateful person merge mock used by workbench proposal tests."""

    def __init__(
        self,
        phoenix,
        titanic,
        *,
        merge_status: int = 200,
        merge_commits_then_status: int | None = None,
    ):
        self.records = {
            phoenix["handle"]: copy.deepcopy(phoenix),
            titanic["handle"]: copy.deepcopy(titanic),
        }
        self.etags = {
            phoenix["handle"]: '"phoenix-v1"',
            titanic["handle"]: '"titanic-v1"',
        }
        self.transactions: list[dict] = []
        self.requests: list[tuple[str, str, dict]] = []
        self.merge_status = merge_status
        self.merge_commits_then_status = merge_commits_then_status

    def add(self, changes):
        self.transactions.append(
            {"id": len(self.transactions) + 1, "changes": changes}
        )

    def apply_merge(self) -> None:
        phoenix = self.records["p1"]
        titanic = self.records["p2"]
        old = copy.deepcopy(phoenix)
        phoenix["private"] = bool(
            phoenix.get("private") or titanic.get("private")
        )
        phoenix["note_list"] = list(
            dict.fromkeys(
                [
                    *(phoenix.get("note_list") or []),
                    *(titanic.get("note_list") or []),
                ]
            )
        )
        self.add(
            [
                {
                    "_class": "Person",
                    "handle": "p1",
                    "old": old,
                    "new": copy.deepcopy(phoenix),
                },
                {
                    "_class": "Person",
                    "handle": "p2",
                    "old": copy.deepcopy(titanic),
                },
            ]
        )
        del self.records["p2"]
        self.etags["p1"] = '"phoenix-merged"'

    def handler(self, request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        body = json.loads(request.content or b"{}")
        self.requests.append((request.method, request.url.path, body))
        if request.url.path == "/api/transactions/history/":
            return httpx.Response(
                200,
                json=sorted(
                    copy.deepcopy(self.transactions),
                    key=lambda item: item["id"],
                    reverse=request.url.params.get("sort") == "-id",
                ),
            )
        if request.url.path.startswith(
            "/api/transactions/history/"
        ) and request.url.path.endswith("/undo"):
            return httpx.Response(200, json={"conflicts": []})
        if request.url.path.startswith("/api/transactions/history/"):
            transaction_id = int(request.url.path.rsplit("/", 1)[-1])
            for transaction in self.transactions:
                if transaction["id"] == transaction_id:
                    return httpx.Response(200, json=transaction)
            return httpx.Response(404, json={"message": "not found"})
        if request.method == "GET":
            handle = request.url.path.rsplit("/", 1)[-1]
            if handle not in self.records:
                return httpx.Response(404, json={"message": "not found"})
            return httpx.Response(
                200,
                json=copy.deepcopy(self.records[handle]),
                headers={"ETag": self.etags[handle]},
            )
        if request.method == "PUT":
            handle = request.url.path.rsplit("/", 1)[-1]
            old = copy.deepcopy(self.records[handle])
            self.records[handle] = copy.deepcopy(body)
            self.etags[handle] = f'"{handle}-v{len(self.transactions) + 2}"'
            self.add(
                [
                    {
                        "_class": "Person",
                        "handle": handle,
                        "old": old,
                        "new": copy.deepcopy(body),
                    }
                ]
            )
            return httpx.Response(200, json=[{"new": body}])
        if request.method == "POST" and request.url.path.endswith("/merge/p2"):
            if self.merge_status != 200:
                return httpx.Response(
                    self.merge_status, json={"message": "merge failed"}
                )
            self.apply_merge()
            if self.merge_commits_then_status is not None:
                return httpx.Response(
                    self.merge_commits_then_status,
                    json={"message": "merge response lost"},
                )
            return httpx.Response(200, json={})
        return httpx.Response(404, json={"message": "unexpected"})


def workbench_person(handle: str, given: str, surname: str, **overrides):
    record = {
        "_class": "Person",
        "handle": handle,
        "gramps_id": f"I-{handle}",
        "gender": 1,
        "primary_name": {
            "_class": "Name",
            "first_name": given,
            "surname_list": [{"surname": surname}],
        },
        "alternate_names": [],
        "event_ref_list": [],
        "family_list": [],
        "parent_family_list": [],
        "note_list": [],
        "private": False,
    }
    record.update(overrides)
    return record


@pytest.mark.anyio
async def test_workbench_merge_proposal_stores_plan_and_preview(
    review_env, monkeypatch
):
    phoenix = workbench_person("p1", "Ada", "Lovelace")
    titanic = workbench_person("p2", "Augusta", "Byron")
    methods: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        methods.append(request.method)
        if request.url.path == "/api/people/p1":
            return httpx.Response(200, json=phoenix, headers={"ETag": '"p1-v1"'})
        if request.url.path == "/api/people/p2":
            return httpx.Response(200, json=titanic, headers={"ETag": '"p2-v1"'})
        return httpx.Response(404, json={"message": "unexpected"})

    async with connect(monkeypatch, handler) as client:
        result = await client.call_tool(
            "gramps_propose_merge",
            {
                "object_type": "person",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
                "workbench": True,
                "choices": {"primary_name": "titanic"},
            },
        )
        assert result.is_error is False, result.content
        payload = result.structured_content
        assert payload["workbench"] is True
        assert payload["plan"]["version"] == 1
        assert payload["unresolved_conflicts"] == []
        proposal_id = payload["proposal"]["id"]
        assert payload["proposal"]["integrity_ok"] is True

    stored_path = review_env / "reviews" / f"{proposal_id}.json"
    stored_raw = json.loads(stored_path.read_text())
    assert stored_raw["merge_options"]["workbench_plan"]["choices"][
        "primary_name"
    ] == "titanic"
    assert stored_raw["preview"]["fields"]
    assert stored_raw["preview"]["changes"]
    assert stored_raw["preview"]["unresolved_conflicts"] == []
    stored = Proposal(**stored_raw)
    assert stored.integrity_ok() is True
    assert methods == ["GET", "GET"]


@pytest.mark.anyio
async def test_workbench_merge_proposal_requires_acknowledge_conflicts(
    review_env, monkeypatch
):
    phoenix = workbench_person("p1", "Ada", "Lovelace")
    titanic = workbench_person("p2", "Augusta", "Byron")
    state = WorkbenchState(phoenix, titanic)

    async with connect(monkeypatch, state.handler) as client:
        created = await client.call_tool(
            "gramps_propose_merge",
            {
                "object_type": "person",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
                "workbench": True,
            },
        )
        assert created.is_error is False, created.content
        assert created.structured_content["unresolved_conflicts"] == [
            "primary_name"
        ]
        proposal_id = created.structured_content["proposal"]["id"]

    async with connect(monkeypatch, state.handler, writes=True) as client:
        await client.call_tool(
            "gramps_approve_proposal", {"proposal_id": proposal_id}
        )
        before = len(state.requests)
        refused = await client.call_tool(
            "gramps_apply_proposal",
            {"proposal_id": proposal_id, "confirm": True},
        )
        assert refused.is_error is True
        assert "acknowledge_conflicts" in refused.content[0].text
        assert not any(
            method in {"PUT", "POST"} and path != "/api/token/"
            for method, path, _ in state.requests[before:]
        )

        applied = await client.call_tool(
            "gramps_apply_proposal",
            {
                "proposal_id": proposal_id,
                "confirm": True,
                "acknowledge_conflicts": True,
            },
        )
        assert applied.is_error is False, applied.content
        assert applied.structured_content["proposal"]["status"] == "applied"
        assert applied.structured_content["result"]["operation"] == "merged"


@pytest.mark.anyio
async def test_workbench_merge_proposal_stale_etag_is_conflict(
    review_env, monkeypatch
):
    phoenix = workbench_person("p1", "Ada", "Lovelace")
    titanic = workbench_person("p2", "Augusta", "Byron")
    etags = {"p1": '"p1-v1"', "p2": '"p2-v1"'}

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.url.path == "/api/people/p1":
            return httpx.Response(200, json=phoenix, headers={"ETag": etags["p1"]})
        if request.url.path == "/api/people/p2":
            return httpx.Response(200, json=titanic, headers={"ETag": etags["p2"]})
        return httpx.Response(404, json={"message": "unexpected"})

    async with connect(monkeypatch, handler) as client:
        created = await client.call_tool(
            "gramps_propose_merge",
            {
                "object_type": "person",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
                "workbench": True,
                "choices": {"primary_name": "titanic"},
            },
        )
        proposal_id = created.structured_content["proposal"]["id"]

    etags["p2"] = '"p2-v2"'
    async with connect(monkeypatch, handler, writes=True) as client:
        await client.call_tool(
            "gramps_approve_proposal", {"proposal_id": proposal_id}
        )
        conflict = await client.call_tool(
            "gramps_apply_proposal",
            {"proposal_id": proposal_id, "confirm": True},
        )
        assert conflict.is_error is True
        detail = await client.call_tool(
            "gramps_get_proposal", {"proposal_id": proposal_id}
        )
        assert detail.structured_content["status"] == "conflict"
        assert detail.structured_content["apply"]["conflict"]["handle"] == "p2"


@pytest.mark.anyio
async def test_workbench_apply_returns_undo_plan_and_marks_applied(
    review_env, monkeypatch
):
    phoenix = workbench_person(
        "p1", "Ada", "Lovelace", note_list=["n1"], private=False
    )
    titanic = workbench_person(
        "p2", "Augusta", "Byron", note_list=["n2"], private=True
    )
    state = WorkbenchState(phoenix, titanic)

    async with connect(monkeypatch, state.handler) as client:
        created = await client.call_tool(
            "gramps_propose_merge",
            {
                "object_type": "person",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
                "workbench": True,
                "choices": {
                    "primary_name": "titanic",
                    "private": "phoenix",
                    "note_list": "phoenix",
                },
            },
        )
        proposal_id = created.structured_content["proposal"]["id"]

    async with connect(monkeypatch, state.handler, writes=True) as client:
        await client.call_tool(
            "gramps_approve_proposal", {"proposal_id": proposal_id}
        )
        applied = await client.call_tool(
            "gramps_apply_proposal",
            {"proposal_id": proposal_id, "confirm": True},
        )
        assert applied.is_error is False, applied.content
        payload = applied.structured_content
        assert payload["proposal"]["status"] == "applied"
        result = payload["result"]
        assert result["operation"] == "merged"
        assert result["pre_merge_update"]["transaction_id"] == 1
        assert result["merge"]["transaction_id"] == 2
        assert result["post_merge_update"]["transaction_id"] == 3
        assert [step["role"] for step in result["undo_plan"]["steps"]] == [
            "post_merge_update",
            "merge",
            "pre_merge_update",
        ]
        detail = await client.call_tool(
            "gramps_get_proposal", {"proposal_id": proposal_id}
        )
        assert detail.structured_content["apply"]["result"]["undo_plan"][
            "complete"
        ] is True


@pytest.mark.anyio
async def test_legacy_merge_preflight_uses_fresh_gets(review_env, monkeypatch):
    """ETag preflight must not read a cached object (issue 2)."""

    monkeypatch.setenv("GRAMPS_MCP_CACHE_TTL", "60")
    phoenix = workbench_person("p1", "Ada", "Lovelace")
    titanic = workbench_person("p2", "Augusta", "Byron")
    etags = {"p1": '"p1-v1"', "p2": '"p2-v1"'}
    merge_posts = []

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.url.path == "/api/people/p1":
            return httpx.Response(200, json=phoenix, headers={"ETag": etags["p1"]})
        if request.url.path == "/api/people/p2":
            return httpx.Response(200, json=titanic, headers={"ETag": etags["p2"]})
        if request.method == "POST" and request.url.path.endswith("/merge/p2"):
            merge_posts.append(request.url.path)
            return httpx.Response(200, json={})
        return httpx.Response(404, json={"message": "unexpected"})

    async with connect(monkeypatch, handler) as reader:
        first = await reader.call_tool(
            "gramps_propose_merge",
            {
                "object_type": "person",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
            },
        )
        first_id = first.structured_content["proposal"]["id"]

    async with connect(monkeypatch, handler, writes=True) as writer:
        await writer.call_tool(
            "gramps_approve_proposal", {"proposal_id": first_id}
        )
        applied = await writer.call_tool(
            "gramps_apply_proposal",
            {"proposal_id": first_id, "confirm": True},
        )
        assert applied.is_error is False, applied.content

    async with connect(monkeypatch, handler) as reader:
        second = await reader.call_tool(
            "gramps_propose_merge",
            {
                "object_type": "person",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
            },
        )
        second_id = second.structured_content["proposal"]["id"]

    etags["p2"] = '"p2-v2"'
    async with connect(monkeypatch, handler, writes=True) as writer:
        await writer.call_tool(
            "gramps_approve_proposal", {"proposal_id": second_id}
        )
        conflict = await writer.call_tool(
            "gramps_apply_proposal",
            {"proposal_id": second_id, "confirm": True},
        )
        assert conflict.is_error is True
        assert len(merge_posts) == 1


@pytest.mark.anyio
async def test_workbench_reads_bypass_cache(review_env, monkeypatch):
    """Proposal, staleness, and force-preview reads must be fresh (issue 5)."""

    monkeypatch.setenv("GRAMPS_MCP_CACHE_TTL", "60")
    phoenix = workbench_person("p1", "Ada", "Lovelace")
    titanic = workbench_person("p2", "Augusta", "Byron")
    etags = {"p1": '"p1-v1"', "p2": '"p2-v1"'}

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.url.path == "/api/people/p1":
            return httpx.Response(200, json=phoenix, headers={"ETag": etags["p1"]})
        if request.url.path == "/api/people/p2":
            return httpx.Response(200, json=titanic, headers={"ETag": etags["p2"]})
        return httpx.Response(404, json={"message": "unexpected"})

    async with connect(monkeypatch, handler) as reader:
        first = await reader.call_tool(
            "gramps_propose_merge",
            {
                "object_type": "person",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
                "workbench": True,
                "choices": {"primary_name": "titanic"},
            },
        )
        assert first.is_error is False, first.content
        etags["p1"] = '"p1-v2"'
        second = await reader.call_tool(
            "gramps_propose_merge",
            {
                "object_type": "person",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
                "workbench": True,
                "choices": {"primary_name": "titanic"},
            },
        )
        assert second.is_error is False, second.content
        proposal_id = second.structured_content["proposal"]["id"]
        detail = await reader.call_tool(
            "gramps_get_proposal", {"proposal_id": proposal_id}
        )
        assert detail.structured_content["base"]["phoenix_etag"] == '"p1-v2"'

        current = await reader.call_tool(
            "gramps_get_proposal",
            {"proposal_id": proposal_id, "check_current": True},
        )
        assert current.structured_content["current"]["phoenix"]["etag"] == (
            '"p1-v2"'
        )
        etags["p1"] = '"p1-v3"'
        stale = await reader.call_tool(
            "gramps_get_proposal",
            {"proposal_id": proposal_id, "check_current": True},
        )
        assert stale.structured_content["current"]["phoenix"]["etag"] == (
            '"p1-v3"'
        )
        assert stale.structured_content["current"]["stale"] is True

    async with connect(monkeypatch, handler, writes=True) as writer:
        await writer.call_tool(
            "gramps_approve_proposal", {"proposal_id": proposal_id}
        )
        first_force = await writer.call_tool(
            "gramps_apply_proposal",
            {"proposal_id": proposal_id, "confirm": True, "force": True},
        )
        assert first_force.is_error is False, first_force.content
        assert first_force.structured_content["requires_reconfirmation"] is True
        assert first_force.structured_content["current"]["phoenix"]["etag"] == (
            '"p1-v3"'
        )
        etags["p1"] = '"p1-v4"'
        second_force = await writer.call_tool(
            "gramps_apply_proposal",
            {"proposal_id": proposal_id, "confirm": True, "force": True},
        )
        assert second_force.is_error is False, second_force.content
        assert second_force.structured_content["current"]["phoenix"]["etag"] == (
            '"p1-v4"'
        )


@pytest.mark.anyio
async def test_reconcile_optional_get_bypasses_cache(review_env, monkeypatch):
    monkeypatch.setenv("GRAMPS_MCP_CACHE_TTL", "60")
    etags = {"p1": '"p1-v1"'}

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.url.path == "/api/people/p1":
            return httpx.Response(
                200,
                json=workbench_person("p1", "Ada", "Lovelace"),
                headers={"ETag": etags["p1"]},
            )
        return httpx.Response(404, json={"message": "not found"})

    settings = load_settings()
    real_client = GrampsClient(
        settings, transport=httpx.MockTransport(handler)
    )
    ctx = SimpleNamespace(
        request_context=SimpleNamespace(
            lifespan_context={"client": real_client, "settings": settings}
        )
    )
    try:
        first = await _get_optional(ctx, "/api/people/p1")
        assert first is not None
        assert first.headers["ETag"] == '"p1-v1"'
        etags["p1"] = '"p1-v2"'
        second = await _get_optional(ctx, "/api/people/p1")
        assert second is not None
        assert second.headers["ETag"] == '"p1-v2"'
    finally:
        await real_client.aclose()


@pytest.mark.anyio
async def test_workbench_ambiguous_merge_needs_reconciliation(
    review_env, monkeypatch
):
    phoenix = workbench_person("p1", "Ada", "Lovelace")
    titanic = workbench_person("p2", "Augusta", "Byron")
    state = WorkbenchState(phoenix, titanic, merge_status=500)

    async with connect(monkeypatch, state.handler) as reader:
        created = await reader.call_tool(
            "gramps_propose_merge",
            {
                "object_type": "person",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
                "workbench": True,
                "choices": {"primary_name": "titanic"},
            },
        )
        proposal_id = created.structured_content["proposal"]["id"]

    async with connect(monkeypatch, state.handler, writes=True) as writer:
        await writer.call_tool(
            "gramps_approve_proposal", {"proposal_id": proposal_id}
        )
        applied = await writer.call_tool(
            "gramps_apply_proposal",
            {"proposal_id": proposal_id, "confirm": True},
        )
        assert applied.is_error is False, applied.content
        payload = applied.structured_content
        assert payload["needs_reconciliation"] is True
        assert payload["proposal"]["status"] == "needs_reconciliation"
        assert payload["result"]["ambiguous"] is True
        detail = await writer.call_tool(
            "gramps_get_proposal", {"proposal_id": proposal_id}
        )
        assert detail.structured_content["apply"]["post_started"] is True
        assert detail.structured_content["apply"]["result"]["ambiguous"] is True

        # Simulate the merge having committed after the lost response.
        state.apply_merge()
        reconciled = await writer.call_tool(
            "gramps_apply_proposal",
            {
                "proposal_id": proposal_id,
                "confirm": True,
                "reconcile": True,
            },
        )
        assert reconciled.is_error is False, reconciled.content
        assert reconciled.structured_content["reconciled"] is True
        assert reconciled.structured_content["proposal"]["status"] == "applied"
        reconciled_result = reconciled.structured_content["result"]
        assert reconciled_result["operation"] == "merged"
        assert reconciled_result["titanic_deleted"] is True
        assert reconciled_result["merge"]["performed"] is True
        assert reconciled_result["merge"]["transaction_id"] == 2
        assert reconciled_result["undo_plan"]["complete"] is True
        assert [
            step["role"] for step in reconciled_result["undo_plan"]["steps"]
        ] == ["merge", "pre_merge_update"]
        assert "may have reached Gramps" not in json.dumps(
            reconciled_result["warnings"]
        )


@pytest.mark.anyio
async def test_workbench_committed_ambiguous_merge_recovers(
    review_env, monkeypatch
):
    phoenix = workbench_person(
        "p1", "Ada", "Lovelace", note_list=["n1"], private=False
    )
    titanic = workbench_person(
        "p2", "Augusta", "Byron", note_list=["n2"], private=True
    )
    state = WorkbenchState(
        phoenix, titanic, merge_commits_then_status=500
    )

    async with connect(monkeypatch, state.handler) as reader:
        created = await reader.call_tool(
            "gramps_propose_merge",
            {
                "object_type": "person",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
                "workbench": True,
                "choices": {
                    "primary_name": "titanic",
                    "private": "phoenix",
                    "note_list": "phoenix",
                },
            },
        )
        proposal_id = created.structured_content["proposal"]["id"]

    async with connect(monkeypatch, state.handler, writes=True) as writer:
        await writer.call_tool(
            "gramps_approve_proposal", {"proposal_id": proposal_id}
        )
        applied = await writer.call_tool(
            "gramps_apply_proposal",
            {"proposal_id": proposal_id, "confirm": True},
        )
        assert applied.is_error is False, applied.content
        payload = applied.structured_content
        assert payload["proposal"]["status"] == "applied"
        result = payload["result"]
        assert result["operation"] == "merged"
        assert result["recovered_from_history"] is True
        assert result["merge"]["transaction_id"] == 2
        assert result["undo_plan"]["complete"] is True
        assert [step["role"] for step in result["undo_plan"]["steps"]] == [
            "post_merge_update",
            "merge",
            "pre_merge_update",
        ]


@pytest.mark.anyio
async def test_merge_reconciliation_without_prior_result_marks_undo_incomplete(
    review_env, monkeypatch
):
    now = datetime.now(timezone.utc).isoformat()
    proposal = make_proposal(
        review_env,
        operation="merge",
        status="needs_reconciliation",
        object_type="person",
        handle="p1",
        related_handle="p2",
        apply=ApplyRecord(
            attempted_at=now,
            attempted_by="tester",
            post_started=True,
        ),
    )
    ReviewStore(review_env / "reviews").create(proposal)
    phoenix = workbench_person("p1", "Ada", "Lovelace")
    transactions = [
        {
            "id": 1,
            "changes": [
                {
                    "_class": "Person",
                    "handle": "p1",
                    "old": {"_class": "Person", "handle": "p1"},
                    "new": {
                        "_class": "Person",
                        "handle": "p1",
                        "primary_name": {"first_name": "Pre"},
                    },
                }
            ],
        },
        {
            "id": 2,
            "changes": [
                {
                    "_class": "Person",
                    "handle": "p1",
                    "old": {"_class": "Person", "handle": "p1"},
                    "new": {
                        "_class": "Person",
                        "handle": "p1",
                        "primary_name": {"first_name": "Merged"},
                    },
                },
                {
                    "_class": "Person",
                    "handle": "p2",
                    "old": {"_class": "Person", "handle": "p2"},
                },
            ],
        },
        {
            "id": 3,
            "changes": [
                {
                    "_class": "Person",
                    "handle": "p1",
                    "old": {"_class": "Person", "handle": "p1"},
                    "new": {
                        "_class": "Person",
                        "handle": "p1",
                        "primary_name": {"first_name": "Post"},
                    },
                }
            ],
        },
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.url.path == "/api/transactions/history/":
            reverse = request.url.params.get("sort") == "-id"
            return httpx.Response(
                200,
                json=sorted(
                    transactions,
                    key=lambda item: item["id"],
                    reverse=reverse,
                ),
            )
        if request.url.path == "/api/people/p1":
            return httpx.Response(
                200, json=phoenix, headers={"ETag": '"p1-v2"'}
            )
        if request.url.path == "/api/people/p2":
            return httpx.Response(404, json={"message": "not found"})
        return httpx.Response(404, json={"message": "unexpected"})

    async with connect(monkeypatch, handler, writes=True) as client:
        reconciled = await client.call_tool(
            "gramps_apply_proposal",
            {
                "proposal_id": proposal.id,
                "confirm": True,
                "reconcile": True,
            },
        )
        assert reconciled.is_error is False, reconciled.content
        payload = reconciled.structured_content
        assert payload["reconciled"] is True
        assert payload["proposal"]["status"] == "applied"
        result = payload["result"]
        assert result["operation"] == "merged"
        assert result["titanic_deleted"] is True
        assert result["merge"]["transaction_id"] == 2
        assert [step["role"] for step in result["undo_plan"]["steps"]] == [
            "merge"
        ]
        assert result["undo_plan"]["complete"] is False
        assert result["undo_plan"]["pre_merge_candidate"]["transaction_id"] == 1
        assert result["undo_plan"]["post_merge_candidate"]["transaction_id"] == 3

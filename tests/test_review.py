from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import anyio
import httpx
import pytest
from mcp import Client

import gramps_mcp.server as server_module
from gramps_mcp.client import GrampsClient
from gramps_mcp.review import (
    REVIEW_LOCAL_WRITE_TOOL_NAMES,
    REVIEW_READ_TOOL_NAMES,
    REVIEW_WRITE_TOOL_NAMES,
)
from gramps_mcp.review_store import Proposal, ReviewStore, new_proposal_id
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
    return Client(build_server(enable_writes=writes, enable_admin=admin))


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
            build_server(enable_writes=False).list_tools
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

        forced = await client.call_tool(
            "gramps_apply_proposal",
            {"proposal_id": proposal_id, "confirm": True, "force": True},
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
    assert recovered.status == "failed"
    assert "interrupted" in (recovered.apply.error or "")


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

def test_review_toolset_constants_match_toolsets_module():
    from gramps_mcp import toolsets

    assert toolsets.REVIEW_READ_TOOL_NAMES == REVIEW_READ_TOOL_NAMES
    assert toolsets.REVIEW_LOCAL_WRITE_TOOL_NAMES == REVIEW_LOCAL_WRITE_TOOL_NAMES
    assert toolsets.REVIEW_WRITE_TOOL_NAMES == REVIEW_WRITE_TOOL_NAMES

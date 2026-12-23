from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import pytest
from mcp.server.mcpserver import MCPServer

from gramps_mcp.client import GrampsApiError
from gramps_mcp.diff import (
    ApplyState,
    Change,
    Conflict,
    DiffOptions,
    DiffSession,
    FieldChange,
    PlannedOperation,
    compute_plan_hash,
    new_change_id,
)
from gramps_mcp.diff_store import DiffStore, new_diff_id
from gramps_mcp.diff_tools import (
    DIFF_LOCAL_WRITE_TOOL_NAMES,
    DIFF_READ_TOOL_NAMES,
    DIFF_WRITE_TOOL_NAMES,
    gramps_apply_diff,
    gramps_compare_gedcom,
    gramps_compare_trees,
    gramps_diff_to_proposals,
    gramps_get_diff_change,
    gramps_get_diff_session,
    gramps_resolve_diff,
    gramps_select_diff_changes,
    gramps_undo_diff,
    register_diff_tools,
)
from gramps_mcp.merge import WORKBENCH_PLAN_KEY, plan_from_records
from gramps_mcp.review_store import Proposal, ReviewStore
from gramps_mcp.tree_model import TreeSnapshot


class FakeResponse:
    def __init__(self, payload: Any, headers: dict[str, str] | None = None):
        self._payload = payload
        self.headers = headers or {}

    def json(self) -> Any:
        return self._payload


class FakeClient:
    def __init__(self, objects: dict[str, dict[str, Any]] | None = None):
        self.objects = objects or {}
        self.etags: dict[str, str] = {}
        self.requests: list[tuple[str, str, Any]] = []
        self.settings = SimpleNamespace(max_concurrency=4)
        self.transactions: list[dict[str, Any]] = []

    async def get_response(
        self, path: str, *, params: dict[str, Any] | None = None, use_cache: bool = True
    ) -> FakeResponse:
        self.requests.append(("GET", path, params))
        if path not in self.objects:
            raise GrampsApiError("not found", 404)
        headers = {}
        if path in self.etags:
            headers["ETag"] = self.etags[path]
        return FakeResponse(self.objects[path], headers)

    async def get_json(
        self, path: str, *, params: dict[str, Any] | None = None, use_cache: bool = True
    ) -> Any:
        self.requests.append(("GET", path, params))
        if path == "/api/transactions/history/":
            return self.transactions
        if path.endswith("/undo"):
            return {}
        if path.startswith("/api/living/"):
            return {"living": True}
        if path not in self.objects:
            raise GrampsApiError("not found", 404)
        return self.objects[path]

    async def get_list(
        self, path: str, *, params: dict[str, Any] | None = None, use_cache: bool = True
    ) -> dict[str, Any]:
        self.requests.append(("GET", path, params))
        return {"items": [], "total": 0}

    async def get_many_json(self, requests: Any, **kwargs: Any) -> list[Any]:
        return []

    async def post_json(
        self,
        path: str,
        *,
        json: Any = None,
        params: dict[str, Any] | None = None,
    ) -> Any:
        self.requests.append(("POST", path, json))
        if path.endswith("/undo"):
            return {"undone": True}
        if isinstance(json, dict):
            handle = json.get("handle")
            if handle:
                self.objects[f"{path}{handle}"] = json
            return json
        return {}

    async def put_json(
        self,
        path: str,
        *,
        json: Any,
        extra_headers: dict[str, str] | None = None,
    ) -> Any:
        self.requests.append(("PUT", path, json))
        self.objects[path] = json
        return json

    async def delete_json(
        self, path: str, *, params: dict[str, Any] | None = None
    ) -> Any:
        self.requests.append(("DELETE", path, params))
        self.objects.pop(path, None)
        return {}


class FakeCtx:
    def __init__(self, client: FakeClient, settings: Any):
        self.request_context = SimpleNamespace(
            lifespan_context={"client": client, "settings": settings}
        )


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def diff_env(monkeypatch, tmp_path):
    monkeypatch.setenv("GRAMPS_MCP_CONFIG", str(tmp_path / "missing.env"))
    monkeypatch.setenv("GRAMPS_MCP_DIFF_DIR", str(tmp_path / "diffs"))
    monkeypatch.setenv("GRAMPS_MCP_IMPORT_ROOT", str(tmp_path / "imports"))
    monkeypatch.setenv("GRAMPS_MCP_REVIEW_DIR", str(tmp_path / "reviews"))
    monkeypatch.setenv("GRAMPS_MCP_REVIEW_ACTOR", "tester")
    monkeypatch.setenv("GRAMPS_MCP_DIFF_ALLOW_DELETIONS", "false")
    (tmp_path / "imports").mkdir()
    return tmp_path


def make_settings(tmp_path: Path) -> Any:
    return SimpleNamespace(
        import_root=tmp_path / "imports",
        media_root=None,
        max_upload_bytes=25 * 1024 * 1024,
        review_dir=tmp_path / "reviews",
        review_actor="tester",
        semantic_tree_id="tree1",
        data_dir=tmp_path / "data",
        max_concurrency=4,
    )


def make_ctx(tmp_path: Path, client: FakeClient | None = None) -> FakeCtx:
    return FakeCtx(client or FakeClient(), make_settings(tmp_path))


def make_session(tmp_path: Path, **overrides) -> DiffSession:
    now = datetime.now(timezone.utc).isoformat()
    values = {
        "id": new_diff_id(),
        "status": "open",
        "created_at": now,
        "updated_at": now,
        "created_by": "tester",
        "source": {"kind": "gedcom", "label": "test.ged"},
        "base": {"tree_id": "tree1"},
        "options": DiffOptions().to_dict(),
        "stats": {},
        "revision": 1,
    }
    values.update(overrides)
    return DiffSession(**values)


def store_session(
    tmp_path: Path,
    session: DiffSession,
    changes: list[Change],
    conflicts: list[Conflict] | None = None,
    *,
    incoming: TreeSnapshot | None = None,
    current: TreeSnapshot | None = None,
) -> DiffStore:
    store = DiffStore(tmp_path / "diffs")
    store.create(
        session,
        changes=changes,
        conflicts=conflicts or [],
        incoming=incoming or TreeSnapshot(),
        current=current or TreeSnapshot(),
    )
    return store


def test_tool_surface_read_only_and_write_enabled():
    read_only = MCPServer("read-only")
    register_diff_tools(
        read_only, toolsets=frozenset({"all"}), writes_enabled=False
    )
    tools = {tool.name: tool for tool in anyio.run(read_only.list_tools)}
    assert DIFF_READ_TOOL_NAMES <= set(tools)
    assert DIFF_LOCAL_WRITE_TOOL_NAMES <= set(tools)
    assert not DIFF_WRITE_TOOL_NAMES & set(tools)
    assert tools["gramps_compare_trees"].annotations.open_world_hint is True
    assert tools["gramps_compare_gedcom"].annotations.read_only_hint is False
    assert tools["gramps_list_diff_sessions"].annotations.read_only_hint is True

    writable = MCPServer("writable")
    register_diff_tools(
        writable, toolsets=frozenset({"all"}), writes_enabled=True
    )
    writable_tools = {tool.name for tool in anyio.run(writable.list_tools)}
    assert DIFF_WRITE_TOOL_NAMES <= writable_tools


def test_compare_gedcom_import_root_confinement(diff_env):
    ctx = make_ctx(diff_env)
    with pytest.raises(Exception, match="must stay inside"):
        anyio.run(
            gramps_compare_gedcom,
            ctx,
            "../outside.ged",
        )

    source = Path("tests/fixtures/integration.ged").read_bytes()
    (diff_env / "imports" / "tree.ged").write_bytes(source)
    result = anyio.run(gramps_compare_gedcom, ctx, "tree.ged")
    assert result["session_id"].startswith("diff_")
    assert result["source"]["kind"] == "gedcom"
    assert result["source"]["encoding"] == "UTF-8"
    assert result["change_count"] > 0
    store = DiffStore(diff_env / "diffs")
    session = store.get(result["session_id"])
    assert session is not None
    assert store.read_source(session.id) == source


def test_compare_trees_profile_allowlist(diff_env, monkeypatch):
    profiles = diff_env / "profiles.json"
    profiles.write_text(
        json.dumps(
            {
                "profiles": {
                    "allowed": {"api_url": "http://allowed.test"},
                    "other": {"api_url": "http://other.test"},
                }
            }
        )
    )
    monkeypatch.setenv("GRAMPS_MCP_PROFILES_FILE", str(profiles))
    monkeypatch.setenv("GRAMPS_MCP_DIFF_ALLOWED_PROFILES", "allowed")
    ctx = make_ctx(diff_env)
    with pytest.raises(Exception, match="ALLOWED_PROFILES"):
        anyio.run(gramps_compare_trees, ctx, "other")


def test_get_diff_session_pagination_and_privacy(diff_env):
    private_change = Change(
        id=new_change_id(),
        action="add",
        object_type="person",
        payload={
            "_class": "Person",
            "handle": "p1",
            "private": True,
            "primary_name": {"first_name": "Secret"},
        },
        selected=True,
    )
    living_change = Change(
        id=new_change_id(),
        action="update",
        object_type="person",
        handle="p2",
        payload={
            "_class": "Person",
            "handle": "p2",
            "primary_name": {"first_name": "Living", "surname_list": []},
        },
        fields=[
            FieldChange(
                path="primary_name",
                kind="change",
                current={"first_name": "Old"},
                incoming={"first_name": "Living"},
            )
        ],
        selected=True,
    )
    session = make_session(diff_env)
    store_session(diff_env, session, [private_change, living_change])
    ctx = make_ctx(diff_env)
    result = anyio.run(
        gramps_get_diff_session, ctx, session.id, 1, 1
    )
    assert result["total"] == 2
    assert len(result["changes"]) == 1
    assert result["changes"][0]["payload"] is None
    assert result["changes"][0]["redacted"] is True

    second = anyio.run(gramps_get_diff_session, ctx, session.id, 2, 1)
    assert second["changes"][0]["payload"] is not None


def test_resolution_and_dependency_selection(diff_env):
    note = Change(
        id=new_change_id(),
        action="add",
        object_type="note",
        incoming_key="note:N1",
        payload={"text": {"_class": "StyledText", "string": "note"}},
        selected=False,
    )
    person = Change(
        id=new_change_id(),
        action="add",
        object_type="person",
        incoming_key="person:I1",
        payload={"primary_name": {"first_name": "New"}},
        dependencies=["note:N1"],
        selected=False,
    )
    conflict_change = Change(
        id=new_change_id(),
        action="update",
        object_type="person",
        incoming_key="person:I2",
        handle="p2",
        fields=[
            FieldChange(
                path="primary_name",
                kind="conflict",
                current={"first_name": "Old"},
                incoming={"first_name": "New"},
                conflict_id="cfl_1234567890abcdef",
            )
        ],
        selected=True,
    )
    conflict = Conflict(
        id="cfl_1234567890abcdef",
        change_id=conflict_change.id,
        kind="field",
        path="primary_name",
        message="Name differs",
    )
    session = make_session(diff_env)
    store = store_session(
        diff_env, session, [note, person, conflict_change], [conflict]
    )
    ctx = make_ctx(diff_env)
    selected = anyio.run(
        gramps_select_diff_changes,
        ctx,
        session.id,
        [person.id],
        None,
        None,
        True,
        True,
        None,
        None,
    )
    assert set(selected["selected"]) == {person.id, note.id}

    current_revision = store.get(session.id).revision
    resolved = anyio.run(
        gramps_resolve_diff,
        ctx,
        session.id,
        [
            {
                "change_id": conflict_change.id,
                "action": "custom",
                "path": "primary_name",
                "value": {"first_name": "Custom"},
            }
        ],
        current_revision,
        None,
    )
    assert resolved["revision"] == current_revision + 1
    assert resolved["open_conflicts"] == 0
    reloaded = store.get(session.id)
    assert reloaded is not None
    assert reloaded.plan_hash == resolved["plan_hash"]


def test_diff_to_proposals_creates_valid_proposals_and_skips(diff_env):
    update = Change(
        id=new_change_id(),
        action="update",
        object_type="person",
        handle="p1",
        payload={"primary_name": {"first_name": "Updated"}},
        expected_etag='"v1"',
        selected=True,
    )
    note = Change(
        id=new_change_id(),
        action="add",
        object_type="note",
        incoming_key="note:N1",
        planned_handle="n" * 32,
        payload={"text": {"_class": "StyledText", "string": "note"}},
        selected=True,
    )
    dependent = Change(
        id=new_change_id(),
        action="add",
        object_type="person",
        incoming_key="person:I1",
        planned_handle="p" * 32,
        payload={"primary_name": {"first_name": "New"}},
        dependencies=["note:N1"],
        selected=True,
    )
    delete = Change(
        id=new_change_id(),
        action="delete",
        object_type="source",
        handle="s1",
        selected=True,
    )
    phoenix = {
        "_class": "Person",
        "handle": "p1",
        "gramps_id": "I1",
        "primary_name": {"_class": "Name", "first_name": "Keep"},
    }
    titanic = {
        "_class": "Person",
        "handle": "p2",
        "gramps_id": "I2",
        "primary_name": {"_class": "Name", "first_name": "Merge"},
    }
    prepared = plan_from_records("person", phoenix, titanic)
    merge = Change(
        id=new_change_id(),
        action="merge",
        object_type="person",
        handle="p1",
        merge_plan=prepared.plan,
        selected=True,
    )
    session = make_session(diff_env)
    store_session(
        diff_env, session, [update, note, dependent, delete, merge]
    )
    ctx = make_ctx(diff_env)
    result = anyio.run(gramps_diff_to_proposals, ctx, session.id, None)
    reasons = {item["reason"] for item in result["skipped"]}
    assert "delete_requires_diff_apply" in reasons
    assert "dependent_create_use_diff_apply" in reasons
    assert result["proposal_count"] == 3
    review_store = ReviewStore(diff_env / "reviews")
    proposals, skipped = review_store.list_all()
    assert len(proposals) == 3
    assert skipped == []
    merge_proposals = [p for p in proposals if p.operation == "merge"]
    assert merge_proposals
    assert WORKBENCH_PLAN_KEY in merge_proposals[0].merge_options
    create_proposals = [p for p in proposals if p.operation == "create"]
    assert create_proposals[0].client_handle == "n" * 32


def _apply_session(tmp_path: Path, changes: list[Change]) -> DiffSession:
    session = make_session(tmp_path)
    store_session(tmp_path, session, changes)
    return session


def test_apply_requires_plan_hash_and_confirmation(diff_env):
    change = Change(
        id=new_change_id(),
        action="add",
        object_type="note",
        incoming_key="note:N1",
        planned_handle="n" * 32,
        payload={
            "_class": "Note",
            "handle": "n" * 32,
            "text": {"_class": "StyledText", "string": "note"},
            "type": {"_class": "NoteType", "string": "General"},
        },
        selected=True,
    )
    session = _apply_session(diff_env, [change])
    ctx = make_ctx(diff_env)
    preview = anyio.run(gramps_apply_diff, ctx, session.id)
    assert preview["requires_plan_confirmation"] is True
    assert preview["plan_hash"]
    with pytest.raises(Exception, match="confirm=true"):
        anyio.run(
            gramps_apply_diff,
            ctx,
            session.id,
            False,
            False,
            False,
            preview["plan_hash"],
        )


def test_apply_create_update_delete_mock_sequence(diff_env, monkeypatch):
    monkeypatch.setenv("GRAMPS_MCP_DIFF_ALLOW_DELETIONS", "true")
    create = Change(
        id=new_change_id(),
        action="add",
        object_type="note",
        incoming_key="note:N1",
        planned_handle="n" * 32,
        payload={
            "_class": "Note",
            "handle": "n" * 32,
            "text": {"_class": "StyledText", "string": "note"},
            "type": {"_class": "NoteType", "string": "General"},
        },
        selected=True,
    )
    update = Change(
        id=new_change_id(),
        action="update",
        object_type="person",
        incoming_key="person:I1",
        current_key="person:p1",
        handle="p1",
        payload={
            "_class": "Person",
            "handle": "p1",
            "primary_name": {
                "_class": "Name",
                "first_name": "Updated",
                "surname_list": [],
            },
        },
        expected_etag='"v1"',
        base_fingerprint="sha256:old",
        selected=True,
    )
    delete = Change(
        id=new_change_id(),
        action="delete",
        object_type="source",
        current_key="source:s1",
        handle="s1",
        expected_etag='"v1"',
        impact={"total": 0},
        selected=True,
    )
    session = _apply_session(diff_env, [create, update, delete])
    client = FakeClient(
        objects={
            "/api/people/p1": {
                "_class": "Person",
                "handle": "p1",
                "gramps_id": "I1",
                "primary_name": {"_class": "Name", "first_name": "Old"},
            },
            "/api/sources/s1": {
                "_class": "Source",
                "handle": "s1",
                "title": "Old source",
            },
        }
    )
    client.etags["/api/people/p1"] = '"v1"'
    client.etags["/api/sources/s1"] = '"v1"'
    ctx = make_ctx(diff_env, client)
    preview = anyio.run(gramps_apply_diff, ctx, session.id)
    result = anyio.run(
        gramps_apply_diff,
        ctx,
        session.id,
        False,
        True,
        False,
        preview["plan_hash"],
        "abort",
        True,
        False,
        False,
        None,
        False,
        None,
    )
    assert result["status"] == "applied"
    methods = [method for method, _, _ in client.requests]
    assert "POST" in methods
    assert "PUT" in methods
    assert "DELETE" in methods
    reloaded = DiffStore(diff_env / "diffs").get(session.id)
    assert reloaded is not None
    assert reloaded.status == "applied"
    assert reloaded.apply is not None
    assert len(reloaded.apply.operations) == 3


def test_apply_deletion_gate(diff_env):
    delete = Change(
        id=new_change_id(),
        action="delete",
        object_type="source",
        handle="s1",
        expected_etag='"v1"',
        impact={"total": 0},
        selected=True,
    )
    session = _apply_session(diff_env, [delete])
    client = FakeClient(
        objects={"/api/sources/s1": {"_class": "Source", "handle": "s1"}}
    )
    client.etags["/api/sources/s1"] = '"v1"'
    ctx = make_ctx(diff_env, client)
    preview = anyio.run(gramps_apply_diff, ctx, session.id)
    with pytest.raises(Exception, match="allow_deletions"):
        anyio.run(
            gramps_apply_diff,
            ctx,
            session.id,
            False,
            True,
            False,
            preview["plan_hash"],
            "abort",
            True,
            False,
            False,
            None,
            False,
            None,
        )


def test_reconcile_create_marks_applied(diff_env):
    planned = "n" * 32
    change = Change(
        id=new_change_id(),
        action="add",
        object_type="note",
        incoming_key="note:N1",
        planned_handle=planned,
        payload={
            "_class": "Note",
            "handle": planned,
            "text": {"_class": "StyledText", "string": "note"},
        },
        selected=True,
    )
    session = make_session(diff_env, status="needs_reconciliation")
    session.apply = ApplyState(
        attempt_id="att_1234567890abcdef",
        started_at=datetime.now(timezone.utc).isoformat(),
        started_by="tester",
        plan_hash="sha256:old",
        status="needs_reconciliation",
        post_started=True,
        operations=[
            PlannedOperation(
                order=1,
                op="create",
                object_type="note",
                planned_handle=planned,
                change_ids=[change.id],
                status="pending",
                post_started=True,
            )
        ],
    )
    store_session(diff_env, session, [change])
    client = FakeClient(
        objects={
            f"/api/notes/{planned}": {
                "_class": "Note",
                "handle": planned,
                "text": {"_class": "StyledText", "string": "note"},
            }
        }
    )
    ctx = make_ctx(diff_env, client)
    session.changes = [change]
    plan_hash = compute_plan_hash(session)
    result = anyio.run(
        gramps_apply_diff,
        ctx,
        session.id,
        False,
        False,
        False,
        plan_hash,
        "abort",
        False,
        False,
        False,
        None,
        True,
        None,
    )
    assert result["status"] == "applied"
    assert result["result"]["reconciled"] is True


def test_undo_transaction_checks_and_reverse_order(diff_env):
    session = make_session(diff_env, status="applied")
    session.apply = ApplyState(
        attempt_id="att_1234567890abcdef",
        started_at=datetime.now(timezone.utc).isoformat(),
        started_by="tester",
        plan_hash="sha256:abc",
        status="applied",
        operations=[
            PlannedOperation(
                order=1,
                op="update",
                object_type="person",
                handle="p1",
                transaction_id=1,
                status="applied",
            ),
            PlannedOperation(
                order=2,
                op="update",
                object_type="person",
                handle="p2",
                transaction_id=2,
                status="applied",
            ),
        ],
        transaction_ids=[1, 2],
    )
    store_session(diff_env, session, [])
    client = FakeClient()
    client.transactions = [
        {
            "id": 1,
            "changes": [
                {
                    "handle": "p1",
                    "old": {"_class": "Person", "handle": "p1"},
                    "new": {"_class": "Person", "handle": "p1"},
                }
            ],
        },
        {
            "id": 2,
            "changes": [
                {
                    "handle": "p2",
                    "old": {"_class": "Person", "handle": "p2"},
                    "new": {"_class": "Person", "handle": "p2"},
                }
            ],
        },
    ]
    ctx = make_ctx(diff_env, client)
    dry_run = anyio.run(
        gramps_undo_diff,
        ctx,
        session.id,
        True,
        False,
        False,
        "transaction",
        False,
        None,
        None,
    )
    assert [step["transaction_id"] for step in dry_run["steps"]] == [2, 1]
    result = anyio.run(
        gramps_undo_diff,
        ctx,
        session.id,
        False,
        True,
        False,
        "transaction",
        False,
        None,
        None,
    )
    undo_calls = [
        path for method, path, _ in client.requests if method == "POST" and path.endswith("/undo")
    ]
    assert undo_calls == [
        "/api/transactions/history/2/undo",
        "/api/transactions/history/1/undo",
    ]
    assert result["status"] == "undone"

def test_compare_captures_etags_for_update_targets(diff_env):
    class TreeClient(FakeClient):
        async def get_list(
            self,
            path: str,
            *,
            params: dict[str, Any] | None = None,
            use_cache: bool = True,
        ) -> dict[str, Any]:
            self.requests.append(("GET", path, params))
            if path == "/api/people/" and (params or {}).get("page") == 1:
                return {"items": [self.objects["/api/people/p1"]], "total": 1}
            return {"items": [], "total": 0}

    client = TreeClient(
        objects={
            "/api/people/p1": {
                "_class": "Person",
                "handle": "p1",
                "gramps_id": "I1",
                "gender": 2,
                "primary_name": {
                    "_class": "Name",
                    "first_name": "John",
                    "surname_list": [{"_class": "Surname", "surname": "Smith"}],
                },
            }
        }
    )
    client.etags["/api/people/p1"] = '"v7"'
    (diff_env / "imports" / "patch.ged").write_bytes(
        b"0 HEAD\n1 GEDC\n2 VERS 5.5.1\n1 CHAR UTF-8\n"
        b"0 @I1@ INDI\n1 NAME John /Smith/\n1 SEX M\n0 TRLR\n"
    )
    ctx = make_ctx(diff_env, client)
    result = anyio.run(gramps_compare_gedcom, ctx, "patch.ged")
    changes = DiffStore(diff_env / "diffs").load_changes(result["session_id"])
    update = next(change for change in changes if change.handle == "p1")
    assert update.action == "update"
    assert update.expected_etag == '"v7"'


def test_apply_delete_rechecks_etag_immediately_before_delete(
    diff_env, monkeypatch
):
    monkeypatch.setenv("GRAMPS_MCP_DIFF_ALLOW_DELETIONS", "true")

    class ChangingClient(FakeClient):
        """Reports the captured ETag during preflight, then a new one."""

        reads = 0

        async def get_response(
            self,
            path: str,
            *,
            params: dict[str, Any] | None = None,
            use_cache: bool = True,
        ) -> FakeResponse:
            if path == "/api/sources/s1":
                self.reads += 1
                if self.reads > 1:
                    self.etags[path] = '"v2"'
            return await super().get_response(
                path, params=params, use_cache=use_cache
            )

    delete = Change(
        id=new_change_id(),
        action="delete",
        object_type="source",
        handle="s1",
        expected_etag='"v1"',
        impact={"total": 0},
        selected=True,
    )
    session = _apply_session(diff_env, [delete])
    client = ChangingClient(
        objects={"/api/sources/s1": {"_class": "Source", "handle": "s1"}}
    )
    client.etags["/api/sources/s1"] = '"v1"'
    ctx = make_ctx(diff_env, client)
    preview = anyio.run(gramps_apply_diff, ctx, session.id)
    result = anyio.run(
        gramps_apply_diff,
        ctx,
        session.id,
        False,
        True,
        False,
        preview["plan_hash"],
        "abort",
        True,
        False,
        False,
        None,
        False,
        None,
    )
    assert result["status"] == "failed"
    assert not any(method == "DELETE" for method, _, _ in client.requests)
    assert "/api/sources/s1" in client.objects


def _proposal(operation, status, **overrides):
    from gramps_mcp.review_store import new_proposal_id

    now = datetime.now(timezone.utc).isoformat()
    values = {
        "id": new_proposal_id(),
        "operation": operation,
        "status": status,
        "object_type": "note",
        "title": "test proposal",
        "reason": "test",
        "created_at": now,
        "updated_at": now,
        "created_by": "tester",
    }
    values.update(overrides)
    return Proposal(**values)


def test_compare_captures_raw_fingerprint_with_etag(diff_env):
    from gramps_mcp.merge import record_fingerprint

    class TreeClient(FakeClient):
        async def get_list(
            self,
            path: str,
            *,
            params: dict[str, Any] | None = None,
            use_cache: bool = True,
        ) -> dict[str, Any]:
            self.requests.append(("GET", path, params))
            if path == "/api/people/" and (params or {}).get("page") == 1:
                return {"items": [self.objects["/api/people/p1"]], "total": 1}
            return {"items": [], "total": 0}

    raw = {
        "_class": "Person",
        "handle": "p1",
        "gramps_id": "I1",
        "gender": 2,
        "primary_name": {
            "_class": "Name",
            "first_name": "John",
            "surname_list": [{"_class": "Surname", "surname": "Smith"}],
        },
    }
    client = TreeClient(objects={"/api/people/p1": raw})
    client.etags["/api/people/p1"] = '"v7"'
    (diff_env / "imports" / "patch.ged").write_bytes(
        b"0 HEAD\n1 GEDC\n2 VERS 5.5.1\n1 CHAR UTF-8\n"
        b"0 @I1@ INDI\n1 NAME John /Smith/\n1 SEX M\n0 TRLR\n"
    )
    ctx = make_ctx(diff_env, client)
    result = anyio.run(gramps_compare_gedcom, ctx, "patch.ged")
    store = DiffStore(diff_env / "diffs")
    session = store.get(result["session_id"])
    assert session is not None
    update = next(
        change
        for change in store.load_changes(session.id)
        if change.handle == "p1"
    )
    assert update.expected_etag == '"v7"'
    assert update.base_fingerprint == record_fingerprint(raw)
    assert session.etags["p1"] == '"v7"'
    assert session.base_fingerprints["p1"] == record_fingerprint(raw)
    reads = [
        path
        for method, path, _ in client.requests
        if method == "GET" and path == "/api/people/p1"
    ]
    assert len(reads) == 1


def test_preflight_uses_raw_fingerprint_when_etag_unavailable(diff_env):
    from gramps_mcp.merge import record_fingerprint

    raw = {
        "_class": "Person",
        "handle": "p1",
        "gramps_id": "I1",
        "gender": 1,
        "primary_name": {
            "_class": "Name",
            "first_name": "John",
            "surname_list": [{"_class": "Surname", "surname": "Smith"}],
        },
    }
    change = Change(
        id=new_change_id(),
        action="update",
        object_type="person",
        handle="p1",
        payload=raw,
        expected_etag=None,
        base_fingerprint=record_fingerprint(raw),
        selected=True,
    )
    session = _apply_session(diff_env, [change])
    client = FakeClient(objects={"/api/people/p1": dict(raw)})
    ctx = make_ctx(diff_env, client)
    preview = anyio.run(gramps_apply_diff, ctx, session.id)
    result = anyio.run(
        gramps_apply_diff,
        ctx,
        session.id,
        True,
        False,
        False,
        preview["plan_hash"],
    )
    assert result["dry_run"] is True
    assert result["issues"] == []

    client.objects["/api/people/p1"] = {**raw, "gender": 2}
    changed = anyio.run(
        gramps_apply_diff,
        ctx,
        session.id,
        True,
        False,
        False,
        preview["plan_hash"],
    )
    assert any(
        issue["kind"] == "fingerprint" for issue in changed["issues"]
    )

    # Restore the baseline and confirm a fingerprint-only update can apply.
    client.objects["/api/people/p1"] = dict(raw)
    applied = anyio.run(
        gramps_apply_diff,
        ctx,
        session.id,
        False,
        True,
        False,
        preview["plan_hash"],
        "abort",
        False,
        False,
        False,
        None,
        False,
        None,
    )
    assert applied["status"] == "applied"
    assert any(method == "PUT" for method, _, _ in client.requests)


def test_preflight_validates_update_payloads_before_write(diff_env):
    update = Change(
        id=new_change_id(),
        action="update",
        object_type="person",
        handle="p1",
        payload={"handle": "p1", "gender": "not-a-gender"},
        selected=True,
    )
    session = _apply_session(diff_env, [update])
    client = FakeClient(
        objects={
            "/api/people/p1": {
                "_class": "Person",
                "handle": "p1",
                "gender": 1,
                "primary_name": {"_class": "Name", "first_name": "Old"},
            }
        }
    )
    ctx = make_ctx(diff_env, client)
    preview = anyio.run(gramps_apply_diff, ctx, session.id)
    result = anyio.run(
        gramps_apply_diff,
        ctx,
        session.id,
        True,
        False,
        False,
        preview["plan_hash"],
    )
    assert result.get("conflict") is True
    assert any(issue["kind"] == "validation" for issue in result["issues"])
    assert not any(method == "PUT" for method, _, _ in client.requests)


def test_preflight_checks_proposals_for_create_and_merge(diff_env):
    review_store = ReviewStore(diff_env / "reviews")
    create_proposal = _proposal(
        "create",
        "pending",
        object_type="note",
        client_handle="n" * 32,
        data={},
    )
    review_store.create(create_proposal)
    create = Change(
        id=new_change_id(),
        action="add",
        object_type="note",
        planned_handle="n" * 32,
        payload={
            "_class": "Note",
            "handle": "n" * 32,
            "text": {"_class": "StyledText", "string": "note"},
            "type": {"_class": "NoteType", "string": "General"},
        },
        proposal_id=create_proposal.id,
        selected=True,
    )
    phoenix = {
        "_class": "Person",
        "handle": "p1",
        "gramps_id": "I1",
        "primary_name": {"_class": "Name", "first_name": "Keep"},
    }
    titanic = {
        "_class": "Person",
        "handle": "p2",
        "gramps_id": "I2",
        "primary_name": {"_class": "Name", "first_name": "Merge"},
    }
    prepared = plan_from_records("person", phoenix, titanic)
    merge_proposal = _proposal(
        "merge",
        "approved",
        object_type="person",
        handle="p1",
        related_handle="p2",
        merge_options={WORKBENCH_PLAN_KEY: prepared.plan},
    )
    review_store.create(merge_proposal)
    merge = Change(
        id=new_change_id(),
        action="merge",
        object_type="person",
        handle="p1",
        merge_plan=prepared.plan,
        proposal_id=merge_proposal.id,
        selected=True,
    )
    session = make_session(diff_env)
    store_session(diff_env, session, [create, merge])
    client = FakeClient(
        objects={"/api/people/p1": phoenix, "/api/people/p2": titanic}
    )
    ctx = make_ctx(diff_env, client)
    preview = anyio.run(gramps_apply_diff, ctx, session.id)
    result = anyio.run(
        gramps_apply_diff,
        ctx,
        session.id,
        True,
        False,
        False,
        preview["plan_hash"],
    )
    assert result.get("conflict") is True
    proposal_issues = [
        issue for issue in result["issues"] if issue["kind"] == "proposal"
    ]
    assert {issue["change_id"] for issue in proposal_issues} == {
        create.id,
        merge.id,
    }


def test_applied_proposal_is_treated_as_already_applied(diff_env):
    review_store = ReviewStore(diff_env / "reviews")
    proposal = _proposal(
        "create",
        "applied",
        object_type="note",
        client_handle="n" * 32,
        data={},
    )
    review_store.create(proposal)
    change = Change(
        id=new_change_id(),
        action="add",
        object_type="note",
        planned_handle="n" * 32,
        payload={
            "_class": "Note",
            "handle": "n" * 32,
            "text": {"_class": "StyledText", "string": "note"},
            "type": {"_class": "NoteType", "string": "General"},
        },
        proposal_id=proposal.id,
        selected=True,
    )
    session = _apply_session(diff_env, [change])
    client = FakeClient()
    ctx = make_ctx(diff_env, client)
    result = anyio.run(gramps_apply_diff, ctx, session.id)
    assert result["already_applied"] is True
    assert result["applied_change_ids"] == [change.id]
    assert not any(method in {"POST", "PUT", "DELETE"} for method, _, _ in client.requests)


def test_apply_claim_cas_and_live_lease_reconcile_guard(diff_env):
    from gramps_mcp.diff_tools import _claim_apply, _persist_apply

    session = make_session(diff_env)
    store = store_session(diff_env, session, [])
    first = session.model_copy(deep=True)
    first.apply = ApplyState(
        attempt_id="att_1234567890abcdef",
        started_at=datetime.now(timezone.utc).isoformat(),
        started_by="tester",
        plan_hash="sha256:abc",
    )
    first.status = "applying"
    _claim_apply(store, first)
    assert first.revision == 2

    stale = session.model_copy(deep=True)
    stale.apply = ApplyState(
        attempt_id="att_fedcba0987654321",
        started_at=datetime.now(timezone.utc).isoformat(),
        started_by="tester",
        plan_hash="sha256:def",
    )
    stale.status = "applying"
    with pytest.raises(Exception, match="changed while starting apply"):
        _claim_apply(store, stale)

    live = make_session(
        diff_env,
        status="applying",
        apply=ApplyState(
            attempt_id="att_1234567890abcdef",
            started_at=datetime.now(timezone.utc).isoformat(),
            started_by="tester",
            lease_expires_at="2999-01-01T00:00:00+00:00",
            plan_hash="sha256:abc",
        ),
    )
    store_session(diff_env, live, [])
    ctx = make_ctx(diff_env)
    with pytest.raises(Exception, match="still active"):
        anyio.run(
            gramps_apply_diff,
            ctx,
            live.id,
            False,
            False,
            False,
            "sha256:anything",
            "abort",
            False,
            False,
            False,
            None,
            True,
            None,
        )

    wrong_attempt = make_session(
        diff_env,
        status="applying",
        apply=ApplyState(
            attempt_id="att_1234567890abcdef",
            started_at=datetime.now(timezone.utc).isoformat(),
            started_by="tester",
            plan_hash="sha256:abc",
        ),
    )
    store_session(diff_env, wrong_attempt, [])
    wrong_attempt.apply.attempt_id = "att_wrong"
    with pytest.raises(Exception, match="no longer active"):
        anyio.run(_persist_apply, DiffStore(diff_env / "diffs"), wrong_attempt)


def test_delete_fingerprint_fallback_and_cascade_refusal(diff_env, monkeypatch):
    from gramps_mcp.merge import record_fingerprint

    monkeypatch.setenv("GRAMPS_MCP_DIFF_ALLOW_DELETIONS", "true")
    raw = {"_class": "Source", "handle": "s1", "title": "Source"}
    delete = Change(
        id=new_change_id(),
        action="delete",
        object_type="source",
        handle="s1",
        expected_etag=None,
        base_fingerprint=record_fingerprint(raw),
        impact={"total": 0},
        selected=True,
    )
    session = _apply_session(diff_env, [delete])
    client = FakeClient(objects={"/api/sources/s1": dict(raw)})
    ctx = make_ctx(diff_env, client)
    preview = anyio.run(gramps_apply_diff, ctx, session.id)
    result = anyio.run(
        gramps_apply_diff,
        ctx,
        session.id,
        False,
        True,
        False,
        preview["plan_hash"],
        "abort",
        True,
        False,
        False,
        None,
        False,
        None,
    )
    assert result["status"] == "applied"
    assert any(method == "DELETE" for method, _, _ in client.requests)

    referenced = Change(
        id=new_change_id(),
        action="delete",
        object_type="source",
        handle="s1",
        expected_etag='"v1"',
        impact={"total": 1},
        selected=True,
    )
    session2 = _apply_session(diff_env, [referenced])
    client2 = FakeClient(objects={"/api/sources/s1": dict(raw)})
    client2.etags["/api/sources/s1"] = '"v1"'
    ctx2 = make_ctx(diff_env, client2)
    preview2 = anyio.run(gramps_apply_diff, ctx2, session2.id)
    with pytest.raises(Exception, match="Cascade deletion is not supported"):
        anyio.run(
            gramps_apply_diff,
            ctx2,
            session2.id,
            False,
            True,
            False,
            preview2["plan_hash"],
            "abort",
            True,
            True,
            False,
            None,
            False,
            None,
        )
    assert not any(method == "DELETE" for method, _, _ in client2.requests)


def test_compensating_undo_skips_unexecuted_and_concurrent_ops(diff_env):
    from gramps_mcp.merge import record_fingerprint

    after_create = {
        "_class": "Note",
        "handle": "n" * 32,
        "text": {"_class": "StyledText", "string": "note"},
    }
    before_update = {
        "_class": "Person",
        "handle": "p1",
        "gender": 1,
        "primary_name": {"_class": "Name", "first_name": "Old"},
    }
    after_update = {
        "_class": "Person",
        "handle": "p1",
        "gender": 2,
        "primary_name": {"_class": "Name", "first_name": "New"},
    }
    concurrent = {
        "_class": "Person",
        "handle": "p2",
        "gender": 1,
        "primary_name": {"_class": "Name", "first_name": "Concurrent"},
    }
    session = make_session(diff_env, status="applied")
    session.apply = ApplyState(
        attempt_id="att_1234567890abcdef",
        started_at=datetime.now(timezone.utc).isoformat(),
        started_by="tester",
        plan_hash="sha256:abc",
        status="applied",
        operations=[
            PlannedOperation(
                order=1,
                op="create",
                object_type="note",
                planned_handle="n" * 32,
                status="applied",
                after=after_create,
            ),
            PlannedOperation(
                order=2,
                op="create",
                object_type="note",
                planned_handle="x" * 32,
                status="pending",
            ),
            PlannedOperation(
                order=3,
                op="update",
                object_type="person",
                handle="p1",
                status="applied",
                before=before_update,
                after=after_update,
            ),
            PlannedOperation(
                order=4,
                op="update",
                object_type="person",
                handle="p2",
                status="applied",
                before={"gender": 1},
                after={"gender": 2},
            ),
            PlannedOperation(
                order=5,
                op="update",
                object_type="person",
                handle="p3",
                status="failed",
                before={"gender": 1},
            ),
        ],
    )
    store_session(diff_env, session, [])
    client = FakeClient(
        objects={
            f"/api/notes/{'n' * 32}": after_create,
            f"/api/notes/{'x' * 32}": {
                "_class": "Note",
                "handle": "x" * 32,
                "text": {"_class": "StyledText", "string": "keep"},
            },
            "/api/people/p1": after_update,
            "/api/people/p2": concurrent,
            "/api/people/p3": concurrent,
        }
    )
    ctx = make_ctx(diff_env, client)
    result = anyio.run(
        gramps_undo_diff,
        ctx,
        session.id,
        False,
        True,
        False,
        "compensate",
        False,
        None,
        None,
    )
    assert result["status"] == "undo_partial"
    deleted = [
        path for method, path, _ in client.requests if method == "DELETE"
    ]
    assert deleted == [f"/api/notes/{'n' * 32}"]
    put_paths = [path for method, path, _ in client.requests if method == "PUT"]
    assert put_paths == ["/api/people/p1"]
    skipped = {item["order"]: item["reason"] for item in result["result"]["skipped"]}
    assert skipped == {2: "not_applied", 5: "not_applied"}
    manual = {item["order"]: item["reason"] for item in result["result"]["manual_restore_required"]}
    assert manual == {4: "concurrent_edit"}
    assert record_fingerprint(client.objects["/api/people/p1"]) == record_fingerprint(
        before_update
    )


def test_undo_steps_accumulate_multiple_merge_plans(diff_env):
    from gramps_mcp.diff_tools import _build_undo_steps

    session = make_session(diff_env, status="applied")
    session.apply = ApplyState(
        attempt_id="att_1234567890abcdef",
        started_at=datetime.now(timezone.utc).isoformat(),
        started_by="tester",
        plan_hash="sha256:abc",
        undo_plans=[
            {"steps": [{"order": 1, "transaction_id": 10}]},
            {"steps": [{"order": 1, "transaction_id": 20}]},
        ],
        operations=[],
    )
    steps = _build_undo_steps(session)
    assert [step["transaction_id"] for step in steps] == [20, 10]


def test_related_records_inherit_living_privacy(diff_env):
    from gramps_mcp.tree_model import CanonicalRecord

    person = CanonicalRecord(
        key="person:p1",
        object_type="person",
        handle="p1",
        data={"primary_name": {"first_name": "Living"}},
        refs={
            "event_ref_list": ["event:e1"],
            "note_list": ["note:n1"],
            "citation_list": ["citation:c1"],
            "media_list": ["media:m1"],
            "family_list": ["family:f1"],
        },
    )
    related = {
        "event": CanonicalRecord(
            key="event:e1",
            object_type="event",
            handle="e1",
            data={"description": "secret event", "private": False},
            refs={"place": ["place:pl1"]},
        ),
        "place": CanonicalRecord(
            key="place:pl1",
            object_type="place",
            handle="pl1",
            data={"name": {"value": "Secret place"}, "private": False},
        ),
        "family": CanonicalRecord(
            key="family:f1",
            object_type="family",
            handle="f1",
            data={"type": {"string": "Unknown"}, "private": False},
        ),
        "note": CanonicalRecord(
            key="note:n1",
            object_type="note",
            handle="n1",
            data={"text": {"string": "secret note"}, "private": False},
        ),
        "citation": CanonicalRecord(
            key="citation:c1",
            object_type="citation",
            handle="c1",
            data={"page": "secret page", "private": False},
        ),
        "media": CanonicalRecord(
            key="media:m1",
            object_type="media",
            handle="m1",
            data={"desc": "secret media", "private": False},
        ),
    }
    current = TreeSnapshot(records={"person:p1": person, **{
        record.key: record for record in related.values()
    }})
    changes = []
    for object_type, record in related.items():
        path = {
            "event": "description",
            "note": "text",
            "citation": "page",
            "media": "desc",
            "place": "name",
            "family": "type",
        }[object_type]
        changes.append(
            Change(
                id=new_change_id(),
                action="update",
                object_type=object_type,
                handle=record.handle,
                current_key=record.key,
                payload={
                    "_class": object_type.title(),
                    "handle": record.handle,
                    path: "secret",
                },
                fields=[
                    FieldChange(
                        path=path,
                        kind="change",
                        current="old",
                        incoming="secret",
                        base="old",
                        resolved_value="secret",
                    )
                ],
                selected=True,
            )
        )
    session = make_session(diff_env)
    store_session(diff_env, session, changes, current=current)
    ctx = make_ctx(diff_env)
    for change in changes:
        result = anyio.run(
            gramps_get_diff_change, ctx, session.id, change.id
        )
        assert result["payload"] == {
            "_class": change.object_type.title(),
            "handle": change.handle,
        }
        assert result["fields"][0]["current"] is None
        assert result["fields"][0]["incoming"] is None
        assert result["fields"][0]["base"] is None
        assert result["fields"][0]["resolved_value"] is None


def test_current_tree_read_issues_are_session_warnings(diff_env, monkeypatch):
    from gramps_mcp.tree_model import Issue

    async def fake_read(gramps, *, scope=None, max_objects=0):
        return TreeSnapshot(
            records={},
            issues=[Issue(message="current tree read issue", level="warning")],
        )

    monkeypatch.setattr("gramps_mcp.diff_tools.read_gramps_tree", fake_read)
    (diff_env / "imports" / "empty.ged").write_bytes(
        b"0 HEAD\n1 GEDC\n2 VERS 5.5.1\n1 CHAR UTF-8\n0 TRLR\n"
    )
    ctx = make_ctx(diff_env)
    result = anyio.run(gramps_compare_gedcom, ctx, "empty.ged")
    assert "current tree read issue" in result["warnings"]


def test_private_change_conflicts_are_fully_redacted(diff_env):
    change = Change(
        id=new_change_id(),
        action="update",
        object_type="person",
        handle="p1",
        payload={
            "_class": "Person",
            "handle": "p1",
            "private": True,
            "primary_name": {"first_name": "Secret"},
        },
        fields=[
            FieldChange(
                path="primary_name",
                kind="conflict",
                current={"first_name": "Old"},
                incoming={"first_name": "Secret"},
                base={"first_name": "Old"},
                resolved_value={"first_name": "Secret"},
                conflict_id="cfl_1234567890abcdef",
            )
        ],
        selected=True,
    )
    conflict = Conflict(
        id="cfl_1234567890abcdef",
        change_id=change.id,
        kind="field",
        path="primary_name",
        message="Name differs",
        candidates=[{"first_name": "Old"}, {"first_name": "Secret"}],
        resolution={"action": "custom", "value": {"first_name": "Secret"}},
    )
    session = make_session(diff_env)
    store_session(diff_env, session, [change], [conflict])
    ctx = make_ctx(diff_env)
    result = anyio.run(gramps_get_diff_session, ctx, session.id, 1, 50)
    assert result["changes"][0]["payload"] is None
    assert result["changes"][0]["fields"][0]["base"] is None
    assert result["conflicts"][0]["candidates"] == [None, None]
    assert result["conflicts"][0]["resolution"]["value"] is None


def test_compare_rereads_when_post_diff_capture_differs(diff_env, monkeypatch):
    from gramps_mcp.diff_tools import _compare_and_store
    from gramps_mcp.merge import record_fingerprint
    from gramps_mcp.tree_model import from_gramps_objects

    def raw_person(name: str, handle: str, gramps_id: str) -> dict[str, Any]:
        return {
            "_class": "Person",
            "handle": handle,
            "gramps_id": gramps_id,
            "gender": 1,
            "primary_name": {
                "_class": "Name",
                "first_name": name,
                "surname_list": [{"_class": "Surname", "surname": "Smith"}],
            },
        }

    raw_event = {
        "_class": "Event",
        "handle": "e1",
        "type": "Birth",
        "date": {
            "_class": "Date",
            "dateval": [1, 1, 1900, False],
            "modifier": 0,
            "quality": 0,
            "calendar": 0,
        },
    }
    raw_old = raw_person("Old", "p1", "I1")
    raw_new = raw_person("Concurrent", "p1", "I1")
    raw_incoming = raw_person("Incoming", "src1", "I1")
    for raw in (raw_old, raw_new, raw_incoming):
        raw["event_ref_list"] = [
            {"_class": "EventRef", "ref": "e1", "role": "Primary"}
        ]
    old_snapshot = from_gramps_objects(
        {"person": [raw_old], "event": [raw_event]}
    )
    old_snapshot.source_label = "old"
    new_snapshot = from_gramps_objects(
        {"person": [raw_new], "event": [raw_event]}
    )
    new_snapshot.source_label = "new"
    incoming = from_gramps_objects(
        {"person": [raw_incoming], "event": [raw_event]}
    )

    reads = {"count": 0}

    async def fake_read(gramps, *, scope=None, max_objects=0):
        reads["count"] += 1
        return old_snapshot if reads["count"] == 1 else new_snapshot

    async def fake_capture(ctx, targets):
        return (
            {"p1": '"v2"'},
            {"p1": record_fingerprint(raw_new)},
            {"p1": raw_new},
        )

    monkeypatch.setattr("gramps_mcp.diff_tools.read_gramps_tree", fake_read)
    monkeypatch.setattr(
        "gramps_mcp.diff_tools._capture_target_state", fake_capture
    )
    ctx = make_ctx(diff_env)

    async def run_compare():
        return await _compare_and_store(
            ctx,
            incoming=incoming,
            current=old_snapshot,
            source_info={"kind": "gedcom", "label": "test"},
            options=DiffOptions(),
            actor="tester",
        )

    session, _ = anyio.run(run_compare)
    assert reads["count"] == 2
    assert session.base_fingerprints["p1"] == record_fingerprint(raw_new)
    change = next(
        item for item in session.changes if item.handle == "p1"
    )
    assert change.base_fingerprint == record_fingerprint(raw_new)
    stored_current = DiffStore(diff_env / "diffs").load_snapshot(
        session.id, "current"
    )
    assert stored_current is not None
    assert stored_current.source_label == "new"


def test_fingerprint_only_update_rechecks_before_write(diff_env):
    from gramps_mcp.merge import record_fingerprint

    raw_old = {
        "_class": "Person",
        "handle": "p1",
        "gramps_id": "I1",
        "gender": 1,
        "primary_name": {
            "_class": "Name",
            "first_name": "Old",
            "surname_list": [{"_class": "Surname", "surname": "Smith"}],
        },
    }
    raw_new = {
        **raw_old,
        "primary_name": {
            "_class": "Name",
            "first_name": "Concurrent",
            "surname_list": [{"_class": "Surname", "surname": "Smith"}],
        },
    }

    class MutatingClient(FakeClient):
        reads = 0

        async def get_response(
            self,
            path: str,
            *,
            params: dict[str, Any] | None = None,
            use_cache: bool = True,
        ) -> FakeResponse:
            response = await super().get_response(
                path, params=params, use_cache=use_cache
            )
            if path == "/api/people/p1":
                self.reads += 1
                if self.reads == 1:
                    self.objects[path] = dict(raw_new)
            return response

    update = Change(
        id=new_change_id(),
        action="update",
        object_type="person",
        handle="p1",
        payload=raw_old,
        expected_etag=None,
        base_fingerprint=record_fingerprint(raw_old),
        selected=True,
    )
    session = _apply_session(diff_env, [update])
    client = MutatingClient(objects={"/api/people/p1": dict(raw_old)})
    ctx = make_ctx(diff_env, client)
    preview = anyio.run(gramps_apply_diff, ctx, session.id)
    result = anyio.run(
        gramps_apply_diff,
        ctx,
        session.id,
        False,
        True,
        False,
        preview["plan_hash"],
        "abort",
        False,
        False,
        False,
        None,
        False,
        None,
    )
    assert result["status"] == "failed"
    assert not any(method == "PUT" for method, _, _ in client.requests)


def test_reconcile_retry_refreshes_transaction_baseline(diff_env, monkeypatch):
    async def fake_latest(ctx):
        return 42

    monkeypatch.setattr(
        "gramps_mcp.diff_tools._latest_transaction_id", fake_latest
    )
    planned = "n" * 32
    change = Change(
        id=new_change_id(),
        action="add",
        object_type="note",
        incoming_key="note:N1",
        planned_handle=planned,
        payload={
            "_class": "Note",
            "handle": planned,
            "text": {"_class": "StyledText", "string": "note"},
            "type": {"_class": "NoteType", "string": "General"},
        },
        selected=True,
    )
    session = make_session(diff_env, status="needs_reconciliation")
    session.apply = ApplyState(
        attempt_id="att_1234567890abcdef",
        started_at=datetime.now(timezone.utc).isoformat(),
        started_by="tester",
        base_transaction_id=1,
        plan_hash="sha256:old",
        status="needs_reconciliation",
        post_started=True,
        operations=[
            PlannedOperation(
                order=1,
                op="create",
                object_type="note",
                planned_handle=planned,
                change_ids=[change.id],
                payload=change.payload,
                status="pending",
                post_started=True,
            )
        ],
    )
    store_session(diff_env, session, [change])
    session.changes = [change]
    plan_hash = compute_plan_hash(session)
    ctx = make_ctx(diff_env)
    result = anyio.run(
        gramps_apply_diff,
        ctx,
        session.id,
        False,
        True,
        False,
        plan_hash,
        "abort",
        False,
        False,
        False,
        None,
        True,
        None,
    )
    assert result["status"] == "applied"
    reloaded = DiffStore(diff_env / "diffs").get(session.id)
    assert reloaded is not None
    assert reloaded.apply is not None
    assert reloaded.apply.base_transaction_id == 42

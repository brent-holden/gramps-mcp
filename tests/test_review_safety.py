"""Regression tests for review-workflow safety fixes."""

from __future__ import annotations

import json
import os
import threading
import warnings
from datetime import datetime, timedelta, timezone

import anyio
import httpx
import mcp.types as mcp_types
import pytest
from mcp import Client

import gramps_mcp.review as review_module
import gramps_mcp.review_store as store_module
import gramps_mcp.server as server_module
from gramps_mcp.audit import _safe_arguments
from gramps_mcp.client import GrampsApiError, GrampsClient
from gramps_mcp.monitor_store import MonitorStore
from gramps_mcp.monitoring import SubscriptionFilter
from gramps_mcp.review import (
    _is_ambiguous_create_failure,
    _is_ambiguous_merge_failure,
)
from gramps_mcp.review_store import (
    LEGACY_HASH_PREFIX,
    ApplyAttemptError,
    IntegrityError,
    Proposal,
    ReviewStore,
    new_proposal_id,
)
from gramps_mcp.server import build_server

from test_review import connect, make_proposal, token_response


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


def _store(review_env) -> ReviewStore:
    return ReviewStore(review_env / "reviews")


def _old(minutes: int = 30) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()


def _note_created(handle: str) -> httpx.Response:
    return httpx.Response(
        201,
        json=[{"new": {"_class": "Note", "handle": handle, "gramps_id": "N1"}}],
    )


async def _approved_create(monkeypatch, handler) -> str:
    async with connect(monkeypatch, handler) as client:
        created = await client.call_tool(
            "gramps_propose_create",
            {"object_type": "note", "data": {"text": "Lead", "type": "Research"}},
        )
        assert created.is_error is False
        proposal_id = created.structured_content["proposal"]["id"]
        approved = await client.call_tool(
            "gramps_approve_proposal", {"proposal_id": proposal_id}
        )
        assert approved.is_error is False
    return proposal_id


# 1. Create idempotency ------------------------------------------------------


@pytest.mark.anyio
async def test_propose_create_persists_client_handle(review_env, monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return token_response(request) or httpx.Response(404, json={})

    proposal_id = await _approved_create(monkeypatch, handler)
    stored = _store(review_env).get(proposal_id)
    assert stored is not None
    handle = stored.data["handle"]
    assert isinstance(handle, str) and len(handle) == 32


@pytest.mark.anyio
async def test_ambiguous_create_requires_reconciliation_and_never_duplicates(
    review_env, monkeypatch
):
    state = {"posts": 0, "exists": False, "fail": True, "bodies": []}

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.method == "POST" and request.url.path == "/api/notes/":
            state["posts"] += 1
            body = json.loads(request.content)
            state["bodies"].append(body)
            # The write reaches Gramps but the response is lost.
            state["exists"] = True
            if state["fail"]:
                return httpx.Response(503, json={"message": "gateway timeout"})
            return _note_created(body["handle"])
        if request.method == "GET" and request.url.path.startswith("/api/notes/"):
            handle = request.url.path.rsplit("/", 1)[-1]
            if state["exists"] and handle == state["bodies"][0]["handle"]:
                return httpx.Response(
                    200,
                    json={"_class": "Note", "handle": handle, "gramps_id": "N1"},
                    headers={"ETag": '"v1"'},
                )
            return httpx.Response(404, json={"message": "not found"})
        return httpx.Response(404, json={"message": "unexpected"})

    proposal_id = await _approved_create(monkeypatch, handler)
    persisted_handle = _store(review_env).get(proposal_id).data["handle"]

    async with connect(monkeypatch, handler, writes=True) as client:
        first = await client.call_tool(
            "gramps_apply_proposal", {"proposal_id": proposal_id, "confirm": True}
        )
        assert first.is_error is True
        stored = _store(review_env).get(proposal_id)
        assert stored.status == "needs_reconciliation"
        assert state["bodies"][0]["handle"] == persisted_handle

        state["fail"] = False
        blocked = await client.call_tool(
            "gramps_apply_proposal", {"proposal_id": proposal_id, "confirm": True}
        )
        assert blocked.is_error is True
        assert "reconcile=true" in blocked.content[0].text
        assert state["posts"] == 1

        reconciled = await client.call_tool(
            "gramps_apply_proposal",
            {"proposal_id": proposal_id, "confirm": True, "reconcile": True},
        )
        assert reconciled.is_error is False
        assert reconciled.structured_content["reconciled"] is True
        assert reconciled.structured_content["proposal"]["status"] == "applied"
        assert reconciled.structured_content["result"]["handle"] == persisted_handle
        # GET returns a bare object; the summary must still carry gramps_id.
        assert reconciled.structured_content["result"]["gramps_id"] == "N1"

    # The record was created exactly once.
    assert state["posts"] == 1


@pytest.mark.anyio
async def test_reconcile_retries_with_same_handle_when_create_missing(
    review_env, monkeypatch
):
    state = {"bodies": [], "fail": True}

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.method == "POST" and request.url.path == "/api/notes/":
            body = json.loads(request.content)
            state["bodies"].append(body)
            if state["fail"]:
                raise httpx.ConnectError("connection reset")
            return _note_created(body["handle"])
        if request.method == "GET":
            return httpx.Response(404, json={"message": "not found"})
        return httpx.Response(404, json={"message": "unexpected"})

    proposal_id = await _approved_create(monkeypatch, handler)
    async with connect(monkeypatch, handler, writes=True) as client:
        failed = await client.call_tool(
            "gramps_apply_proposal", {"proposal_id": proposal_id, "confirm": True}
        )
        assert failed.is_error is True
        assert _store(review_env).get(proposal_id).status == "needs_reconciliation"

        state["fail"] = False
        applied = await client.call_tool(
            "gramps_apply_proposal",
            {"proposal_id": proposal_id, "confirm": True, "reconcile": True},
        )
        assert applied.is_error is False
        assert applied.structured_content["proposal"]["status"] == "applied"

    assert len(state["bodies"]) == 2
    assert state["bodies"][0]["handle"] == state["bodies"][1]["handle"]


@pytest.mark.anyio
async def test_failed_create_retry_reconciles_by_get_first(review_env, monkeypatch):
    """Even a definite 4xx failure is reconciled before a create retry."""

    state = {"posts": 0, "exists": False}

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.method == "POST" and request.url.path == "/api/notes/":
            state["posts"] += 1
            state["exists"] = True
            return httpx.Response(400, json={"message": "Error while adding"})
        if request.method == "GET" and state["exists"]:
            handle = request.url.path.rsplit("/", 1)[-1]
            return httpx.Response(
                200, json={"_class": "Note", "handle": handle, "gramps_id": "N9"}
            )
        return httpx.Response(404, json={"message": "not found"})

    proposal_id = await _approved_create(monkeypatch, handler)
    async with connect(monkeypatch, handler, writes=True) as client:
        first = await client.call_tool(
            "gramps_apply_proposal", {"proposal_id": proposal_id, "confirm": True}
        )
        assert first.is_error is True
        assert _store(review_env).get(proposal_id).status == "failed"

        retry = await client.call_tool(
            "gramps_apply_proposal", {"proposal_id": proposal_id, "confirm": True}
        )
        assert retry.is_error is False
        assert retry.structured_content["reconciled"] is True
    assert state["posts"] == 1


# 2. Stale applying recovery -------------------------------------------------


def test_recovery_never_overwrites_applied(review_env):
    store = _store(review_env)
    old = _old()
    proposal = make_proposal(
        review_env,
        status="applying",
        created_at=old,
        updated_at=old,
        apply={"attempt_id": "att_1", "attempted_at": old, "attempted_by": "t"},
    )
    store.create(proposal)
    stale_snapshot = store._read_path(store.path_for(proposal.id))

    def finish(item: Proposal) -> None:
        item.status = "applied"
        item.apply.applied_at = old

    store.update(proposal.id, finish, expected_attempt_id="att_1")

    recovered = store._recover_stale(stale_snapshot)
    assert recovered.status == "applied"
    assert store._read_path(store.path_for(proposal.id)).status == "applied"


def test_recovery_ignores_a_different_attempt(review_env):
    store = _store(review_env)
    old = _old()
    proposal = make_proposal(
        review_env,
        status="applying",
        created_at=old,
        updated_at=old,
        apply={"attempt_id": "att_old", "attempted_at": old, "attempted_by": "t"},
    )
    store.create(proposal)
    snapshot = store._read_path(store.path_for(proposal.id))

    # A new attempt takes over (with an already-expired lease for the test).
    def restart(item: Proposal) -> None:
        item.apply.attempt_id = "att_new"
        item.apply.lease_expires_at = old

    store.update(proposal.id, restart)
    result = store._recover_stale(snapshot)
    assert result.apply.attempt_id == "att_new"
    assert result.status == "applying"


def test_late_finisher_cannot_overwrite_recovered_state(review_env):
    store = _store(review_env)
    old = _old()
    proposal = make_proposal(
        review_env,
        operation="update",
        handle="n1",
        status="applying",
        created_at=old,
        updated_at=old,
        apply={"attempt_id": "att_1", "attempted_at": old, "attempted_by": "t"},
    )
    store.create(proposal)
    recovered = store.get(proposal.id)
    assert recovered.status == "failed"

    def mark_applied(item: Proposal) -> None:
        item.status = "applied"

    with pytest.raises(ApplyAttemptError):
        store.update(proposal.id, mark_applied, expected_attempt_id="att_1")
    assert store.get(proposal.id).status == "failed"


def test_fresh_lease_is_not_recovered_and_heartbeat_extends(review_env):
    store = _store(review_env)
    now = datetime.now(timezone.utc)
    soon = (now + timedelta(seconds=1)).isoformat()
    proposal = make_proposal(
        review_env,
        status="applying",
        created_at=_old(60),
        updated_at=_old(60),
        apply={
            "attempt_id": "att_1",
            "attempted_at": _old(60),
            "attempted_by": "t",
            "lease_expires_at": soon,
        },
    )
    store.create(proposal)
    # The lease, not updated_at, decides staleness.
    assert store.get(proposal.id).status == "applying"
    assert store.heartbeat(proposal.id, "att_1") is True
    assert store.heartbeat(proposal.id, "att_other") is False
    lease = store.get(proposal.id).apply.lease_expires_at
    assert datetime.fromisoformat(lease) > now + timedelta(minutes=10)


def test_naive_updated_at_does_not_crash_recovery(review_env):
    store = _store(review_env)
    naive_old = (datetime.utcnow() - timedelta(minutes=30)).isoformat()
    proposal = make_proposal(
        review_env,
        operation="update",
        handle="n1",
        status="applying",
        created_at=naive_old,
        updated_at=naive_old,
    )
    store.create(proposal)
    assert store.get(proposal.id).status == "failed"


@pytest.mark.anyio
async def test_concurrent_apply_is_refused_while_applying(review_env, monkeypatch):
    posts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.method == "POST":
            posts.append(request.url.path)
        return httpx.Response(404, json={"message": "unexpected"})

    store = _store(review_env)
    now = datetime.now(timezone.utc).isoformat()
    proposal = make_proposal(
        review_env,
        status="applying",
        apply={
            "attempt_id": "att_live",
            "attempted_at": now,
            "attempted_by": "other",
            "lease_expires_at": (
                datetime.now(timezone.utc) + timedelta(minutes=15)
            ).isoformat(),
        },
    )
    store.create(proposal)
    async with connect(monkeypatch, handler, writes=True) as client:
        result = await client.call_tool(
            "gramps_apply_proposal", {"proposal_id": proposal.id, "confirm": True}
        )
        assert result.is_error is True
        assert "applying" in result.content[0].text
    assert posts == []
    assert store.get(proposal.id).apply.attempt_id == "att_live"


@pytest.mark.anyio
async def test_apply_does_not_overwrite_state_changed_mid_request(
    review_env, monkeypatch
):
    store = _store(review_env)

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.method == "GET" and request.url.path == "/api/notes/n1":
            return httpx.Response(
                200,
                json={"_class": "Note", "handle": "n1", "text": {"string": "a"}},
                headers={"ETag": '"v1"'},
            )
        if request.method == "PUT":
            # Another process recovers this attempt while the PUT is in flight.
            proposal_id = next(store.root.glob("prop_*.json")).stem

            def recover(item: Proposal) -> None:
                item.status = "failed"
                item.apply.attempt_id = "att_recovered"

            store.update(proposal_id, recover)
            return httpx.Response(
                200, json=[{"new": {"_class": "Note", "handle": "n1"}}]
            )
        return httpx.Response(404, json={"message": "unexpected"})

    async with connect(monkeypatch, handler) as client:
        created = await client.call_tool(
            "gramps_propose_update",
            {"object_type": "note", "handle": "n1", "data": {"text": "b"}},
        )
        proposal_id = created.structured_content["proposal"]["id"]
        await client.call_tool("gramps_approve_proposal", {"proposal_id": proposal_id})

    async with connect(monkeypatch, handler, writes=True) as client:
        result = await client.call_tool(
            "gramps_apply_proposal", {"proposal_id": proposal_id, "confirm": True}
        )
        assert result.is_error is True
        assert "no longer active" in result.content[0].text
    final = store.get(proposal_id)
    assert final.status == "failed"
    assert final.apply.attempt_id == "att_recovered"


def test_store_updates_are_serialized_across_threads(review_env):
    store = _store(review_env)
    proposal = make_proposal(review_env)
    store.create(proposal)
    errors: list[BaseException] = []

    def worker(index: int) -> None:
        try:
            def mutate(item: Proposal) -> None:
                item.reason = (item.reason + f"{index},")

            store.update(proposal.id, mutate)
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(20)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    final = store.get(proposal.id)
    assert final.integrity_ok()
    assert sorted(int(x) for x in final.reason.rstrip(",").split(",")) == list(
        range(20)
    )


# 3. Integrity ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("status", "approved"),
        ("title", "Something else"),
        ("reason", "forged reason"),
        ("created_by", "mallory"),
        ("decision", {"status": "approved", "by": "mallory", "at": "x"}),
    ],
)
def test_integrity_covers_workflow_state(review_env, field, value):
    store = _store(review_env)
    proposal = make_proposal(review_env)
    store.create(proposal)
    path = store.path_for(proposal.id)
    payload = json.loads(path.read_text())
    payload[field] = value
    path.write_text(json.dumps(payload))

    tampered = store.get(proposal.id)
    assert tampered.integrity_ok() is False
    with pytest.raises(IntegrityError):
        store.update(proposal.id, lambda item: None)
    # The rejected update must not re-hash the tampered file.
    assert store.get(proposal.id).integrity_ok() is False


@pytest.mark.anyio
async def test_tampered_status_cannot_be_applied(review_env, monkeypatch):
    posts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.method == "POST":
            posts.append(request.url.path)
        return httpx.Response(404, json={})

    async with connect(monkeypatch, handler) as client:
        created = await client.call_tool(
            "gramps_propose_create",
            {"object_type": "note", "data": {"text": "x"}},
        )
        proposal_id = created.structured_content["proposal"]["id"]
    path = review_env / "reviews" / f"{proposal_id}.json"
    payload = json.loads(path.read_text())
    payload["status"] = "approved"
    path.write_text(json.dumps(payload))

    async with connect(monkeypatch, handler, writes=True) as client:
        applied = await client.call_tool(
            "gramps_apply_proposal", {"proposal_id": proposal_id, "confirm": True}
        )
        assert applied.is_error is True
        assert "integrity" in applied.content[0].text
    assert posts == []


def test_recovery_does_not_launder_tampered_file(review_env):
    store = _store(review_env)
    old = _old()
    proposal = make_proposal(
        review_env,
        status="applying",
        created_at=old,
        updated_at=old,
    )
    store.create(proposal)
    path = store.path_for(proposal.id)
    payload = json.loads(path.read_text())
    payload["title"] = "tampered"
    path.write_text(json.dumps(payload))

    result = store.get(proposal.id)
    assert result.status == "applying"
    assert result.integrity_ok() is False


def test_legacy_hash_is_accepted_then_upgraded(review_env):
    store = _store(review_env)
    proposal = make_proposal(review_env)
    store.create(proposal)
    path = store.path_for(proposal.id)
    payload = json.loads(path.read_text())
    loaded = Proposal.model_validate(payload)
    payload["content_hash"] = (
        f"{LEGACY_HASH_PREFIX}{loaded._digest(loaded.legacy_hash_payload())}"
    )
    path.write_text(json.dumps(payload))

    assert store.get(proposal.id).integrity_ok() is True
    updated = store.update(proposal.id, lambda item: None)
    assert updated.content_hash.startswith("sha256v2:")
    assert store.get(proposal.id).integrity_ok() is True


# 4. Merge TOCTOU ------------------------------------------------------------


@pytest.mark.anyio
async def test_merge_recheck_catches_change_between_preflight_and_post(
    review_env, monkeypatch
):
    reads = {"p1": 0}
    posts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.method == "GET":
            handle = request.url.path.rsplit("/", 1)[-1]
            etag = f'"{handle}-v1"'
            if handle == "p1":
                reads["p1"] += 1
                # Phase 1 propose (1) and apply preflight (2) see v1; the
                # final re-check right before POST sees a concurrent edit.
                if reads["p1"] >= 3:
                    etag = '"p1-v2"'
            return httpx.Response(
                200,
                json={"_class": "Note", "handle": handle, "gramps_id": "N"},
                headers={"ETag": etag},
            )
        if request.method == "POST":
            posts.append(request.url.path)
            return httpx.Response(200, json={})
        return httpx.Response(404, json={})

    async with connect(monkeypatch, handler) as client:
        created = await client.call_tool(
            "gramps_propose_merge",
            {"object_type": "note", "phoenix_handle": "p1", "titanic_handle": "p2"},
        )
        proposal_id = created.structured_content["proposal"]["id"]
        await client.call_tool("gramps_approve_proposal", {"proposal_id": proposal_id})

    async with connect(monkeypatch, handler, writes=True) as client:
        result = await client.call_tool(
            "gramps_apply_proposal", {"proposal_id": proposal_id, "confirm": True}
        )
        assert result.is_error is True
        assert "changed since" in result.content[0].text
    assert posts == []
    assert reads["p1"] == 3
    assert _store(review_env).get(proposal_id).status == "conflict"


@pytest.mark.anyio
async def test_ambiguous_merge_failure_requires_reconciliation(
    review_env, monkeypatch
):
    state = {"titanic_exists": True, "posts": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.method == "GET":
            handle = request.url.path.rsplit("/", 1)[-1]
            if handle == "p2" and not state["titanic_exists"]:
                return httpx.Response(404, json={"message": "gone"})
            return httpx.Response(
                200,
                json={"_class": "Note", "handle": handle},
                headers={"ETag": f'"{handle}"'},
            )
        if request.method == "POST":
            state["posts"] += 1
            state["titanic_exists"] = False
            return httpx.Response(502, json={"message": "bad gateway"})
        return httpx.Response(404, json={})

    async with connect(monkeypatch, handler) as client:
        created = await client.call_tool(
            "gramps_propose_merge",
            {"object_type": "note", "phoenix_handle": "p1", "titanic_handle": "p2"},
        )
        proposal_id = created.structured_content["proposal"]["id"]
        await client.call_tool("gramps_approve_proposal", {"proposal_id": proposal_id})

    async with connect(monkeypatch, handler, writes=True) as client:
        first = await client.call_tool(
            "gramps_apply_proposal", {"proposal_id": proposal_id, "confirm": True}
        )
        assert first.is_error is True
        assert _store(review_env).get(proposal_id).status == "needs_reconciliation"
        reconciled = await client.call_tool(
            "gramps_apply_proposal",
            {"proposal_id": proposal_id, "confirm": True, "reconcile": True},
        )
        assert reconciled.is_error is False
        assert reconciled.structured_content["proposal"]["status"] == "applied"
    assert state["posts"] == 1


# 5. Forced apply ------------------------------------------------------------


def _note_handler(state: dict, puts: list):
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
                    "text": {"_class": "StyledText", "string": state["text"]},
                    "type": state.get("type", "General"),
                },
                headers={"ETag": state["etag"]},
            )
        if request.method == "PUT":
            puts.append(json.loads(request.content))
            return httpx.Response(
                200, json=[{"new": {"_class": "Note", "handle": "n1"}}]
            )
        return httpx.Response(404, json={})

    return handler


async def _conflicted_update(monkeypatch, handler, state, *, merge=True) -> str:
    async with connect(monkeypatch, handler) as client:
        created = await client.call_tool(
            "gramps_propose_update",
            {
                "object_type": "note",
                "handle": "n1",
                "data": {"text": "reviewed"},
                "merge": merge,
            },
        )
        assert created.is_error is False, created.content[0].text
        proposal_id = created.structured_content["proposal"]["id"]
        await client.call_tool("gramps_approve_proposal", {"proposal_id": proposal_id})
    state["etag"] = '"v2"'
    state["type"] = "Research"
    return proposal_id


@pytest.mark.anyio
async def test_forced_apply_with_stale_token_reprompts(review_env, monkeypatch):
    state = {"etag": '"v1"', "text": "original"}
    puts: list = []
    handler = _note_handler(state, puts)
    proposal_id = await _conflicted_update(monkeypatch, handler, state)

    async with connect(monkeypatch, handler, writes=True) as client:
        preview = await client.call_tool(
            "gramps_apply_proposal",
            {"proposal_id": proposal_id, "confirm": True, "force": True},
        )
        assert preview.structured_content["requires_reconfirmation"] is True
        fresh = preview.structured_content["fresh_preview"]["object"]
        # The fresh diff is computed from current values, so the concurrent
        # change to "type" is preserved rather than reverted.
        assert fresh["type"] == "Research"
        token = preview.structured_content["force_token"]

        # Another edit lands after the preview.
        state["etag"] = '"v3"'
        again = await client.call_tool(
            "gramps_apply_proposal",
            {
                "proposal_id": proposal_id,
                "confirm": True,
                "force": True,
                "force_token": token,
            },
        )
        assert again.structured_content["requires_reconfirmation"] is True
        assert again.structured_content["token_stale"] is True
        assert puts == []

        applied = await client.call_tool(
            "gramps_apply_proposal",
            {
                "proposal_id": proposal_id,
                "confirm": True,
                "force": True,
                "force_token": again.structured_content["force_token"],
            },
        )
        assert applied.structured_content["proposal"]["status"] == "applied"
    assert len(puts) == 1
    assert puts[0]["type"] == "Research"


@pytest.mark.anyio
async def test_force_is_refused_for_replace_updates(review_env, monkeypatch):
    state = {"etag": '"v1"', "text": "original"}
    puts: list = []
    handler = _note_handler(state, puts)
    proposal_id = await _conflicted_update(
        monkeypatch, handler, state, merge=False
    )
    async with connect(monkeypatch, handler, writes=True) as client:
        conflict = await client.call_tool(
            "gramps_apply_proposal", {"proposal_id": proposal_id, "confirm": True}
        )
        assert conflict.is_error is True
        forced = await client.call_tool(
            "gramps_apply_proposal",
            {"proposal_id": proposal_id, "confirm": True, "force": True},
        )
        assert forced.is_error is True
        assert "merge=false" in forced.content[0].text
    assert puts == []


# 6. Annotations -------------------------------------------------------------


def test_apply_and_direct_merge_are_destructive(review_env):
    tools = {
        tool.name: tool
        for tool in anyio.run(
            build_server(
                enable_writes=True, toolsets=frozenset({"all"})
            ).list_tools
        )
    }
    for name in ("gramps_apply_proposal", "gramps_merge_objects"):
        annotations = tools[name].annotations
        assert annotations.destructive_hint is True
        assert annotations.read_only_hint is False
        assert annotations.idempotent_hint is False


# 7. Windows locking ---------------------------------------------------------


class _FakeMsvcrt:
    LK_NBLCK = 2
    LK_UNLCK = 0

    def __init__(self, fail: bool = False):
        self.calls: list[int] = []
        self.fail = fail

    def locking(self, fd: int, mode: int, nbytes: int) -> None:
        if self.fail and mode == self.LK_NBLCK:
            raise OSError("locked")
        self.calls.append(mode)


def test_windows_lock_uses_msvcrt(review_env, monkeypatch):
    fake = _FakeMsvcrt()
    monkeypatch.setattr(store_module, "fcntl", None)
    monkeypatch.setattr(store_module, "msvcrt", fake)
    store = _store(review_env)
    store.create(make_proposal(review_env))
    assert fake.calls == [fake.LK_NBLCK, fake.LK_UNLCK]


def test_windows_lock_times_out(review_env, monkeypatch):
    monkeypatch.setattr(store_module, "fcntl", None)
    monkeypatch.setattr(store_module, "msvcrt", _FakeMsvcrt(fail=True))
    monkeypatch.setattr(store_module, "LOCK_TIMEOUT_SECONDS", 0.1)
    with pytest.raises(TimeoutError):
        _store(review_env).create(make_proposal(review_env))


# 8. Attempt history ---------------------------------------------------------


@pytest.mark.anyio
async def test_apply_attempt_history_is_preserved(review_env, monkeypatch):
    state = {"fail": True}

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.method == "GET" and request.url.path == "/api/notes/n1":
            return httpx.Response(
                200,
                json={"_class": "Note", "handle": "n1", "text": {"string": "a"}},
                headers={"ETag": '"v1"'},
            )
        if request.method == "PUT":
            if state["fail"]:
                return httpx.Response(400, json={"message": "bad"})
            return httpx.Response(
                200, json=[{"new": {"_class": "Note", "handle": "n1"}}]
            )
        return httpx.Response(404, json={})

    async with connect(monkeypatch, handler) as client:
        created = await client.call_tool(
            "gramps_propose_update",
            {"object_type": "note", "handle": "n1", "data": {"text": "b"}},
        )
        proposal_id = created.structured_content["proposal"]["id"]
        await client.call_tool("gramps_approve_proposal", {"proposal_id": proposal_id})

    async with connect(monkeypatch, handler, writes=True) as client:
        failed = await client.call_tool(
            "gramps_apply_proposal", {"proposal_id": proposal_id, "confirm": True}
        )
        assert failed.is_error is True
        state["fail"] = False
        applied = await client.call_tool(
            "gramps_apply_proposal", {"proposal_id": proposal_id, "confirm": True}
        )
        assert applied.structured_content["proposal"]["apply_attempt_count"] == 2
        detail = await client.call_tool(
            "gramps_get_proposal", {"proposal_id": proposal_id}
        )
    history = detail.structured_content["apply_history"]
    assert len(history) == 1
    assert history[0]["error"]
    assert detail.structured_content["apply"]["applied_at"]
    assert history[0]["attempt_id"] != detail.structured_content["apply"]["attempt_id"]


# 9. Audit -------------------------------------------------------------------


def test_audit_safe_fields_include_merge_handles():
    safe = _safe_arguments(
        {
            "phoenix_handle": "p1",
            "titanic_handle": "p2",
            "family_merger": True,
            "data": {"secret": "x"},
        }
    )
    assert safe == {
        "phoenix_handle": "p1",
        "titanic_handle": "p2",
        "family_merger": True,
        "data": "<redacted>",
    }


def test_audit_safe_fields_include_monitor_identifiers():
    safe = _safe_arguments(
        {
            "subscription_id": "chg_0123456789abcdef",
            "after_event_id": 1,
            "through_event_id": 2,
            "delivery_id": "dlv_0123456789abcdef",
            "enabled": False,
            "filter": {"handles": ["secret"]},
            "policy": {"living": "include_all"},
            "webhook_url": "https://hooks.example/secret",
            "webhook_secret": "secret",
        }
    )
    assert safe == {
        "subscription_id": "chg_0123456789abcdef",
        "after_event_id": 1,
        "through_event_id": 2,
        "delivery_id": "dlv_0123456789abcdef",
        "enabled": False,
        "filter": "<redacted>",
        "policy": "<redacted>",
        "webhook_url": "<redacted>",
        "webhook_secret": "<redacted>",
    }


@pytest.mark.anyio
async def test_audit_logs_confirm_after_elicitation(
    review_env, monkeypatch, tmp_path
):
    audit_path = tmp_path / "audit.log"
    monkeypatch.setenv("GRAMPS_MCP_AUDIT_LOG", str(audit_path))

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.method == "GET" and request.url.path in {
            "/api/notes/p1",
            "/api/notes/p2",
        }:
            handle = request.url.path.rsplit("/", 1)[-1]
            return httpx.Response(
                200,
                json={
                    "_class": "Note",
                    "handle": handle,
                    "gramps_id": f"N-{handle}",
                    "text": {"_class": "StyledText", "string": "note"},
                },
                headers={"ETag": f'"{handle}-v1"'},
            )
        if request.method == "POST" and request.url.path.endswith("/merge/p2"):
            return httpx.Response(200, json=[])
        return httpx.Response(404, json={})

    real_client = GrampsClient

    def factory(settings):
        return real_client(settings, transport=httpx.MockTransport(handler))

    monkeypatch.setattr(server_module, "GrampsClient", factory)

    async def accept(_context, _params):
        return mcp_types.ElicitResult(action="accept", content={"confirm": True})

    async with Client(
        build_server(enable_writes=True, toolsets=frozenset({"all"})),
        elicitation_callback=accept,
        mode="legacy",
    ) as client:
        result = await client.call_tool(
            "gramps_merge_objects",
            {
                "object_type": "note",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
                "interactive_confirm": True,
            },
        )
        assert result.is_error is False

    event = json.loads(audit_path.read_text().splitlines()[-1])
    assert event["outcome"] == "ok"
    assert event["arguments"]["confirm"] is True
    assert event["arguments"]["confirmed_via"] == "elicitation"
    assert event["arguments"]["phoenix_handle"] == "p1"
    assert event["arguments"]["titanic_handle"] == "p2"


# 10. Resource gating ------------------------------------------------------


def _templates(toolsets: frozenset[str]) -> set[str]:
    server = build_server(enable_writes=False, toolsets=toolsets)
    return {
        item.uri_template for item in anyio.run(server.list_resource_templates)
    }


def test_review_resources_follow_toolsets(review_env):
    core = _templates(frozenset({"core"}))
    assert "gramps://review-queue/{status}" not in core
    assert "gramps://recent-changes/{after_id}" not in core
    assert "gramps://tree-summary/{tree_id}" in core

    review = _templates(frozenset({"review"}))
    assert "gramps://review-queue/{status}" in review
    assert "gramps://recent-changes/{after_id}" in review
    assert "gramps://changes/{subscription_id}" not in review

    monitor = _templates(frozenset({"monitor"}))
    assert "gramps://changes/{subscription_id}" in monitor
    assert "gramps://review-queue/{status}" not in monitor

    def _resources(toolsets: frozenset[str]) -> set[str]:
        server = build_server(enable_writes=False, toolsets=toolsets)
        return {
            str(item.uri) for item in anyio.run(server.list_resources)
        }

    assert "gramps://changes" not in _resources(frozenset({"core"}))
    assert "gramps://changes" in _resources(frozenset({"monitor"}))


# 10b. Monitoring integration -------------------------------------------


@pytest.mark.anyio
async def test_review_mutations_emit_monitor_events(review_env, monkeypatch):
    store = MonitorStore(review_env / "monitor.sqlite3")
    store.initialize("tree-1")
    subscription = store.create_subscription(
        name="Review events",
        filter_json=SubscriptionFilter().model_dump_json(),
    )
    store.close()

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.url.path == "/api/trees/-":
            return httpx.Response(200, json={"uuid": "tree-1"})
        return httpx.Response(404, json={})

    async with connect(monkeypatch, handler) as client:
        created = await client.call_tool(
            "gramps_propose_create",
            {"object_type": "note", "data": {"text": "monitored"}},
        )
        assert created.is_error is False
        proposal_id = created.structured_content["proposal"]["id"]
        commented = await client.call_tool(
            "gramps_comment_proposal",
            {"proposal_id": proposal_id, "text": "looks good"},
        )
        assert commented.is_error is False
        approved = await client.call_tool(
            "gramps_approve_proposal", {"proposal_id": proposal_id}
        )
        assert approved.is_error is False
        rejected = await client.call_tool(
            "gramps_reject_proposal", {"proposal_id": proposal_id}
        )
        assert rejected.is_error is False

    read_store = MonitorStore(review_env / "monitor.sqlite3")
    events = read_store.read_events(subscription["id"])["events"]
    assert [event["review"]["action"] for event in events] == [
        "created",
        "commented",
        "approved",
        "rejected",
    ]
    assert all(event["kind"] == "review.status" for event in events)


@pytest.mark.anyio
async def test_review_mutations_do_not_create_monitor_db(
    review_env, monkeypatch
):
    def handler(request: httpx.Request) -> httpx.Response:
        return token_response(request) or httpx.Response(404, json={})

    async with connect(monkeypatch, handler) as client:
        created = await client.call_tool(
            "gramps_propose_create",
            {"object_type": "note", "data": {"text": "unmonitored"}},
        )
        assert created.is_error is False
    assert not (review_env / "monitor.sqlite3").exists()


# 11. Directory permissions --------------------------------------------------


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions only")
def test_existing_review_dir_permissions_are_tightened(review_env):
    root = review_env / "reviews"
    root.mkdir(mode=0o755)
    os.chmod(root, 0o755)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        _store(review_env).create(make_proposal(review_env))
    assert root.stat().st_mode & 0o777 == 0o700
    assert any("Tightened" in str(item.message) for item in caught)


# 12. Comment limit and timestamps -------------------------------------------


@pytest.mark.anyio
async def test_comment_limit_is_enforced_inside_the_lock(review_env, monkeypatch):
    monkeypatch.setattr(review_module, "MAX_COMMENTS", 1)

    def handler(request: httpx.Request) -> httpx.Response:
        return token_response(request) or httpx.Response(404, json={})

    store = _store(review_env)
    proposal = make_proposal(review_env)
    store.create(proposal)

    real_get = ReviewStore.get

    def stale_get(self, proposal_id):
        # Simulate a pre-lock read that missed a concurrent comment.
        item = real_get(self, proposal_id)
        if item is not None:
            item.comments = []
            item.content_hash = item.compute_hash()
        return item

    async with connect(monkeypatch, handler) as client:
        first = await client.call_tool(
            "gramps_comment_proposal", {"proposal_id": proposal.id, "text": "a"}
        )
        assert first.is_error is False
        monkeypatch.setattr(ReviewStore, "get", stale_get)
        second = await client.call_tool(
            "gramps_comment_proposal", {"proposal_id": proposal.id, "text": "b"}
        )
        assert second.is_error is True
        assert "comment limit" in second.content[0].text
    monkeypatch.setattr(ReviewStore, "get", real_get)
    assert len(store.get(proposal.id).comments) == 1


@pytest.mark.anyio
async def test_list_proposals_sorts_mixed_naive_and_aware_timestamps(
    review_env, monkeypatch
):
    store = _store(review_env)
    newest = make_proposal(
        review_env, updated_at="2026-01-02T00:00:00", id=new_proposal_id()
    )
    oldest = make_proposal(
        review_env, updated_at="2026-01-01T12:00:00+00:00", id=new_proposal_id()
    )
    store.create(newest)
    store.create(oldest)

    def handler(request: httpx.Request) -> httpx.Response:
        return token_response(request) or httpx.Response(404, json={})

    async with connect(monkeypatch, handler) as client:
        listed = await client.call_tool("gramps_list_proposals", {"status": "all"})
        assert listed.is_error is False
        ids = [item["id"] for item in listed.structured_content["items"]]
    assert ids == [newest.id, oldest.id]


# Coordinator review regressions --------------------------------------------


@pytest.mark.anyio
async def test_merge_preflight_404_is_not_an_ambiguous_merge(
    review_env, monkeypatch
):
    state = {"titanic_present": True, "posts": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.method == "GET":
            handle = request.url.path.rsplit("/", 1)[-1]
            if handle == "p2" and not state["titanic_present"]:
                return httpx.Response(404, json={"message": "gone"})
            return httpx.Response(
                200,
                json={"_class": "Note", "handle": handle},
                headers={"ETag": f'"{handle}-v1"'},
            )
        if request.method == "POST":
            state["posts"] += 1
            return httpx.Response(200, json={})
        return httpx.Response(404, json={})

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
        await client.call_tool(
            "gramps_approve_proposal", {"proposal_id": proposal_id}
        )

    # Titanic disappears before apply. The preflight GET fails, so no merge
    # POST is sent and this must not enter needs_reconciliation.
    state["titanic_present"] = False
    async with connect(monkeypatch, handler, writes=True) as client:
        result = await client.call_tool(
            "gramps_apply_proposal", {"proposal_id": proposal_id, "confirm": True}
        )
        assert result.is_error is True
        assert "No merge request was sent" in result.content[0].text

    stored = _store(review_env).get(proposal_id)
    assert stored.status == "failed"
    assert stored.apply.post_started is False
    assert state["posts"] == 0


@pytest.mark.anyio
async def test_merge_reconciliation_requires_recorded_post(review_env, monkeypatch):
    store = _store(review_env)
    proposal = make_proposal(
        review_env,
        operation="merge",
        status="needs_reconciliation",
        handle="p1",
        related_handle="p2",
        apply={
            "attempt_id": "att_1",
            "attempted_at": _old(),
            "attempted_by": "tester",
            "post_started": False,
        },
    )
    store.create(proposal)

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.url.path.endswith("/p1"):
            return httpx.Response(200, json={"_class": "Note", "handle": "p1"})
        return httpx.Response(404, json={"message": "gone"})

    async with connect(monkeypatch, handler, writes=True) as client:
        result = await client.call_tool(
            "gramps_apply_proposal",
            {"proposal_id": proposal.id, "confirm": True, "reconcile": True},
        )
        assert result.is_error is True
        assert "no merge POST was" in result.content[0].text
    assert store.get(proposal.id).status == "needs_reconciliation"


@pytest.mark.anyio
async def test_merge_reconciliation_accepts_recorded_post(review_env, monkeypatch):
    store = _store(review_env)
    proposal = make_proposal(
        review_env,
        operation="merge",
        status="needs_reconciliation",
        handle="p1",
        related_handle="p2",
        apply={
            "attempt_id": "att_1",
            "attempted_at": _old(),
            "attempted_by": "tester",
            "post_started": True,
        },
    )
    store.create(proposal)

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.url.path.endswith("/p1"):
            return httpx.Response(200, json={"_class": "Note", "handle": "p1"})
        return httpx.Response(404, json={"message": "gone"})

    async with connect(monkeypatch, handler, writes=True) as client:
        result = await client.call_tool(
            "gramps_apply_proposal",
            {"proposal_id": proposal.id, "confirm": True, "reconcile": True},
        )
        assert result.is_error is False
        assert result.structured_content["proposal"]["status"] == "applied"
    assert store.get(proposal.id).status == "applied"


@pytest.mark.anyio
async def test_propose_create_rejects_caller_supplied_handle(
    review_env, monkeypatch
):
    def handler(request: httpx.Request) -> httpx.Response:
        return token_response(request) or httpx.Response(404, json={})

    async with connect(monkeypatch, handler) as client:
        result = await client.call_tool(
            "gramps_propose_create",
            {
                "object_type": "note",
                "data": {"text": "x", "handle": "preexisting"},
            },
        )
        assert result.is_error is True
        assert "caller-supplied handle" in result.content[0].text
    assert list((review_env / "reviews").glob("prop_*.json")) == []


def test_legacy_caller_handle_is_not_adopted_by_reconciliation(
    review_env, monkeypatch
):
    store = _store(review_env)
    proposal = make_proposal(
        review_env,
        status="needs_reconciliation",
        data={"_class": "Note", "handle": "preexisting", "text": "x"},
        apply={
            "attempt_id": "att_1",
            "attempted_at": _old(),
            "attempted_by": "tester",
        },
    )
    store.create(proposal)

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "_class": "Note",
                    "handle": "preexisting",
                    "gramps_id": "N1",
                },
            )
        return httpx.Response(404, json={})

    async def run() -> None:
        async with connect(monkeypatch, handler, writes=True) as client:
            result = await client.call_tool(
                "gramps_apply_proposal",
                {"proposal_id": proposal.id, "confirm": True, "reconcile": True},
            )
            assert result.is_error is True
            assert "no verified client-generated handle" in result.content[0].text

    anyio.run(lambda: run())
    assert store.get(proposal.id).status == "needs_reconciliation"


@pytest.mark.anyio
async def test_heartbeat_failure_does_not_change_apply_outcome(
    review_env, monkeypatch
):
    async def slow_create(ctx, object_type, data):
        await anyio.sleep(0.1)
        return {
            "operation": "created",
            "object_type": object_type,
            "handle": data["handle"],
            "gramps_id": "N1",
            "change_count": 1,
        }

    def broken_heartbeat(self, proposal_id, attempt_id, lease=None):
        raise OSError("heartbeat disk failure")

    monkeypatch.setattr(review_module, "_create", slow_create)
    monkeypatch.setattr(review_module, "STALE_APPLYING_AFTER", timedelta(seconds=0.03))
    monkeypatch.setattr(review_module, "HEARTBEAT_MIN_INTERVAL", 0.01)
    monkeypatch.setattr(ReviewStore, "heartbeat", broken_heartbeat)

    def handler(request: httpx.Request) -> httpx.Response:
        return token_response(request) or httpx.Response(404, json={})

    async with connect(monkeypatch, handler) as client:
        created = await client.call_tool(
            "gramps_propose_create",
            {"object_type": "note", "data": {"text": "x"}},
        )
        proposal_id = created.structured_content["proposal"]["id"]
        await client.call_tool(
            "gramps_approve_proposal", {"proposal_id": proposal_id}
        )

    async with connect(monkeypatch, handler, writes=True) as client:
        applied = await client.call_tool(
            "gramps_apply_proposal", {"proposal_id": proposal_id, "confirm": True}
        )
        assert applied.is_error is False
        assert applied.structured_content["proposal"]["status"] == "applied"
        assert applied.structured_content["result"]["gramps_id"] == "N1"


@pytest.mark.anyio
async def test_force_token_is_bound_to_the_proposal(review_env, monkeypatch):
    state = {"etag": '"v1"'}
    puts: list = []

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
                    "text": {"_class": "StyledText", "string": "original"},
                },
                headers={"ETag": state["etag"]},
            )
        if request.method == "PUT":
            puts.append(json.loads(request.content))
            return httpx.Response(
                200, json=[{"new": {"_class": "Note", "handle": "n1"}}]
            )
        return httpx.Response(404, json={})

    async def make(text: str) -> str:
        async with connect(monkeypatch, handler) as client:
            created = await client.call_tool(
                "gramps_propose_update",
                {
                    "object_type": "note",
                    "handle": "n1",
                    "data": {"text": text},
                },
            )
            proposal_id = created.structured_content["proposal"]["id"]
            await client.call_tool(
                "gramps_approve_proposal", {"proposal_id": proposal_id}
            )
            return proposal_id

    first = await make("first")
    second = await make("second")
    async with connect(monkeypatch, handler, writes=True) as client:
        preview = await client.call_tool(
            "gramps_apply_proposal",
            {"proposal_id": first, "confirm": True, "force": True},
        )
        stolen = preview.structured_content["force_token"]
        rejected = await client.call_tool(
            "gramps_apply_proposal",
            {
                "proposal_id": second,
                "confirm": True,
                "force": True,
                "force_token": stolen,
            },
        )
        assert rejected.structured_content["requires_reconfirmation"] is True
        assert rejected.structured_content["token_stale"] is True
        assert puts == []

        own = await client.call_tool(
            "gramps_apply_proposal",
            {"proposal_id": second, "confirm": True, "force": True},
        )
        applied = await client.call_tool(
            "gramps_apply_proposal",
            {
                "proposal_id": second,
                "confirm": True,
                "force": True,
                "force_token": own.structured_content["force_token"],
            },
        )
        assert applied.structured_content["proposal"]["status"] == "applied"
    assert len(puts) == 1


@pytest.mark.anyio
async def test_forced_apply_refuses_missing_etag(review_env, monkeypatch):
    state = {"etag": True}

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.method == "GET" and request.url.path == "/api/notes/n1":
            headers = {"ETag": '"v1"'} if state["etag"] else {}
            return httpx.Response(
                200,
                json={
                    "_class": "Note",
                    "handle": "n1",
                    "text": {"_class": "StyledText", "string": "original"},
                },
                headers=headers,
            )
        return httpx.Response(404, json={})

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
        await client.call_tool(
            "gramps_approve_proposal", {"proposal_id": proposal_id}
        )

    state["etag"] = False
    async with connect(monkeypatch, handler, writes=True) as client:
        result = await client.call_tool(
            "gramps_apply_proposal",
            {"proposal_id": proposal_id, "confirm": True, "force": True},
        )
        assert result.is_error is True
        assert "ETag" in result.content[0].text


def test_status_less_api_errors_are_not_ambiguous():
    error = GrampsApiError("No valid Gramps credentials")
    assert error.status_code is None
    assert _is_ambiguous_create_failure(error) is False
    assert _is_ambiguous_merge_failure(error) is False


@pytest.mark.anyio
async def test_status_less_create_error_is_failed_not_reconciliation(
    review_env, monkeypatch
):
    async def no_credentials(ctx, object_type, data):
        raise GrampsApiError("No valid Gramps credentials")

    monkeypatch.setattr(review_module, "_create", no_credentials)

    def handler(request: httpx.Request) -> httpx.Response:
        return token_response(request) or httpx.Response(404, json={})

    async with connect(monkeypatch, handler) as client:
        created = await client.call_tool(
            "gramps_propose_create",
            {"object_type": "note", "data": {"text": "x"}},
        )
        proposal_id = created.structured_content["proposal"]["id"]
        await client.call_tool(
            "gramps_approve_proposal", {"proposal_id": proposal_id}
        )

    async with connect(monkeypatch, handler, writes=True) as client:
        result = await client.call_tool(
            "gramps_apply_proposal", {"proposal_id": proposal_id, "confirm": True}
        )
        assert result.is_error is True
    stored = _store(review_env).get(proposal_id)
    assert stored.status == "failed"
    assert stored.status != "needs_reconciliation"


def test_live_force_test_uses_force_token():
    from pathlib import Path

    source = Path("tests/test_live_regression.py").read_text()
    assert "force_token" in source
    assert "requires_reconfirmation" in source


@pytest.mark.anyio
async def test_merge_preflight_network_error_is_not_ambiguous(
    review_env, monkeypatch
):
    state = {"fail_reads": False}
    posts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.method == "GET":
            if state["fail_reads"]:
                raise httpx.ConnectError("connection reset")
            handle = request.url.path.rsplit("/", 1)[-1]
            return httpx.Response(
                200,
                json={"_class": "Note", "handle": handle},
                headers={"ETag": f'"{handle}-v1"'},
            )
        if request.method == "POST":
            posts.append(request.url.path)
            return httpx.Response(200, json={})
        return httpx.Response(404, json={})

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
        await client.call_tool(
            "gramps_approve_proposal", {"proposal_id": proposal_id}
        )

    state["fail_reads"] = True
    async with connect(monkeypatch, handler, writes=True) as client:
        result = await client.call_tool(
            "gramps_apply_proposal", {"proposal_id": proposal_id, "confirm": True}
        )
        assert result.is_error is True
        assert "No merge request was sent" in result.content[0].text
    stored = _store(review_env).get(proposal_id)
    assert stored.status == "failed"
    assert stored.apply.post_started is False
    assert posts == []


@pytest.mark.anyio
async def test_merge_post_404_is_failed_even_with_post_started(
    review_env, monkeypatch
):
    posts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.method == "GET":
            handle = request.url.path.rsplit("/", 1)[-1]
            return httpx.Response(
                200,
                json={"_class": "Note", "handle": handle},
                headers={"ETag": f'"{handle}-v1"'},
            )
        if request.method == "POST":
            posts.append(request.url.path)
            return httpx.Response(404, json={"message": "no such merge route"})
        return httpx.Response(404, json={})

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
        await client.call_tool(
            "gramps_approve_proposal", {"proposal_id": proposal_id}
        )

    async with connect(monkeypatch, handler, writes=True) as client:
        result = await client.call_tool(
            "gramps_apply_proposal", {"proposal_id": proposal_id, "confirm": True}
        )
        assert result.is_error is True
        stored = _store(review_env).get(proposal_id)
        # The POST was attempted, but a 404 proves no merge ran.
        assert stored.apply.post_started is True
        assert stored.status == "failed"

        again = await client.call_tool(
            "gramps_apply_proposal",
            {"proposal_id": proposal_id, "confirm": True, "reconcile": True},
        )
        assert again.is_error is True
        stored = _store(review_env).get(proposal_id)
        assert stored.status == "failed"
        assert stored.status != "applied"
    assert len(posts) == 2


def test_audit_safe_fields_cover_workbench_arguments():
    safe = _safe_arguments(
        {
            "phoenix_handle": "p1",
            "titanic_handle": "p2",
            "family_merger": True,
            "preserve_non_surviving_names": True,
            "acknowledge_conflicts": True,
            "choices": {"primary_name": "titanic"},
            "workbench": True,
            "threshold": 0.8,
            "limit": 10,
            "scan_limit": 100,
            "merge_transaction_id": 1,
            "pre_merge_transaction_id": 2,
            "post_merge_transaction_id": 3,
            "plan": {"secret": "plan"},
            "merge_plan": {"secret": "merge plan"},
            "values": {"text": "secret value"},
        }
    )
    assert safe == {
        "phoenix_handle": "p1",
        "titanic_handle": "p2",
        "family_merger": True,
        "preserve_non_surviving_names": True,
        "acknowledge_conflicts": True,
        "choices": {"primary_name": "titanic"},
        "workbench": True,
        "threshold": 0.8,
        "limit": 10,
        "scan_limit": 100,
        "merge_transaction_id": 1,
        "pre_merge_transaction_id": 2,
        "post_merge_transaction_id": 3,
        "plan": "<redacted>",
        "merge_plan": "<redacted>",
        "values": "<redacted>",
    }

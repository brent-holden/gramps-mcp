from __future__ import annotations

import asyncio
import json
import mmap
import tracemalloc
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from mcp.server.mcpserver.exceptions import ToolError

import gramps_mcp.audit_tools as audit_tools_module
from gramps_mcp.audit import (
    iter_audit_events,
    iter_audit_events_reverse,
    read_audit_events,
    record as record_audit_event,
    redact_audit_event,
)
from gramps_mcp.audit_tools import gramps_audit_export, gramps_audit_search
from gramps_mcp.collaboration_store import CollaborationStore
from gramps_mcp.config import Settings
from gramps_mcp.identity import (
    UserId,
    resolved_context_scope,
    user_scope_segment,
)
from gramps_mcp.tenancy import audit_log_path
from test_tenant_isolation import make_scope, make_settings


def _local_ctx(settings: Settings) -> Any:
    return SimpleNamespace(
        request_context=SimpleNamespace(
            lifespan_context={
                "settings": settings,
                "identity_mode": "local",
            }
        )
    )


def _write_event(path: Path, **overrides: Any) -> None:
    event = {
        "timestamp": "2026-12-25T00:00:00+00:00",
        "tool": "gramps_test",
        "outcome": "ok",
        "tenant": "https://gramps.example.com#tree1",
        "authenticated_actor": "alice",
        "actor_issuer": "https://idp.example.com",
        "actor_subject": "alice",
        "arguments": {"object_type": "person"},
    }
    event.update(overrides)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(event, separators=(",", ":")) + "\n")


def test_search_reaches_tail_beyond_forward_scan_bound(tmp_path: Path) -> None:
    log = tmp_path / "audit.jsonl"
    with log.open("w", encoding="utf-8") as handle:
        for index in range(30_000):
            handle.write(
                json.dumps(
                    {
                        "timestamp": "2026-01-01T00:00:00+00:00",
                        "tool": "old",
                        "outcome": "ok",
                    }
                )
                + "\n"
            )
        handle.write(
            json.dumps(
                {
                    "timestamp": "2026-12-25T00:00:00+00:00",
                    "tool": "NEEDLE",
                    "outcome": "ok",
                }
            )
            + "\n"
        )
    settings = Settings(
        api_url="http://gramps.test",
        username="u",
        password="p",
        audit_log=log,
        enable_admin=True,
    )
    ctx = _local_ctx(settings)

    result = asyncio.run(gramps_audit_search(ctx, tool="NEEDLE"))
    assert result["count"] == 1
    assert result["events"][0]["tool"] == "NEEDLE"
    # The scan is bounded, but it starts at the tail, so the current event is
    # reachable and the caller is told older data was not scanned.
    assert result["truncated"] is True

    recent = asyncio.run(
        gramps_audit_search(ctx, since="2026-12-01T00:00:00+00:00")
    )
    assert recent["count"] == 1
    assert recent["events"][0]["tool"] == "NEEDLE"

    events, truncated = read_audit_events(log, limit=1)
    assert [event["tool"] for event in events] == ["NEEDLE"]
    assert truncated is True


def test_forward_reader_never_buffers_an_overlong_line(tmp_path: Path) -> None:
    log = tmp_path / "audit.jsonl"
    log.write_text(
        '{"payload":"' + "x" * 5_000_000 + '"}\n{"tool":"after"}\n',
        encoding="utf-8",
    )
    stats: dict[str, Any] = {}
    events = list(iter_audit_events(log, max_bytes=1024, stats=stats))
    assert events == []
    assert stats["truncated"] is True
    assert stats["bytes"] <= 1024


def test_reverse_reader_skips_overlong_line_without_loading_it(
    tmp_path: Path,
) -> None:
    log = tmp_path / "audit.jsonl"
    log.write_text(
        '{"tool":"before"}\n{"payload":"'
        + "x" * 5_000_000
        + '"}\n{"tool":"after"}\n',
        encoding="utf-8",
    )
    stats: dict[str, Any] = {}
    events = list(
        iter_audit_events_reverse(log, max_bytes=1024, stats=stats)
    )
    assert [event["tool"] for event in events] == ["after", "before"]
    assert stats["truncated"] is True
    assert stats["skipped"] == 1
    assert stats["bytes"] <= 1024


def test_owner_file_cap_is_reported_and_paginated(tmp_path: Path) -> None:
    settings = make_settings(
        tmp_path,
        collaboration_backend="sqlite",
        audit_log=tmp_path / "audit.jsonl",
    )
    ctx, resolved = make_scope(settings, "alice")
    store = CollaborationStore(settings, resolved.tenant_id)
    store.initialize(resolved.user_id)
    tenant_root = resolved.paths.root.parent

    scopes: list[str] = []
    for index in range(105):
        user = UserId("https://idp.example.com", f"user{index}")
        scope = user_scope_segment(user)
        scopes.append(scope)
        _write_event(
            tenant_root / scope / "state" / "audit.jsonl",
            tool=f"tool{index}",
            actor_subject=f"user{index}",
        )
    own_scope = user_scope_segment(resolved.user_id)
    _write_event(
        tenant_root / own_scope / "state" / "audit.jsonl",
        tool="alice-tool",
        actor_subject="alice",
    )

    with resolved_context_scope(resolved):
        first = asyncio.run(
            gramps_audit_search(ctx, limit=200, file_limit=100)
        )
        assert first["files_total"] == 106
        assert first["files_scanned"] == 100
        assert first["truncated"] is True
        assert first["files_truncated"] is True
        assert first["next_file_offset"] == 100
        assert len(first["user_scopes"]) == 100

        second = asyncio.run(
            gramps_audit_search(
                ctx,
                limit=200,
                file_offset=first["next_file_offset"],
                file_limit=100,
            )
        )
        assert second["files_total"] == 106
        assert second["files_scanned"] == 6
        assert second["truncated"] is False
        assert second["next_file_offset"] is None

        selected = asyncio.run(gramps_audit_search(ctx, user=scopes[104]))
        assert selected["count"] == 1
        assert selected["events"][0]["tool"] == "tool104"
        assert selected["files_total"] == 1
        assert selected["truncated"] is False


def test_owner_and_reviewer_authorization_matrix(tmp_path: Path) -> None:
    settings = make_settings(
        tmp_path,
        collaboration_backend="sqlite",
        audit_log=tmp_path / "audit.jsonl",
    )
    owner_ctx, owner = make_scope(settings, "alice")
    reviewer_ctx, reviewer = make_scope(settings, "bob")
    viewer_ctx, viewer = make_scope(settings, "carol")
    outsider_ctx, outsider = make_scope(settings, "dave")
    store = CollaborationStore(settings, owner.tenant_id)
    store.initialize(owner.user_id)
    store.grant_role(owner.user_id, reviewer.user_id, "reviewer")
    store.grant_role(owner.user_id, viewer.user_id, "viewer")

    tenant_root = owner.paths.root.parent
    _write_event(
        tenant_root
        / user_scope_segment(owner.user_id)
        / "state"
        / "audit.jsonl",
        tool="owner-tool",
        actor_subject="alice",
    )
    _write_event(
        tenant_root
        / user_scope_segment(reviewer.user_id)
        / "state"
        / "audit.jsonl",
        tool="reviewer-tool",
        actor_subject="bob",
    )

    with resolved_context_scope(owner):
        result = asyncio.run(gramps_audit_search(owner_ctx, limit=100))
        assert result["scope"] == "tenant"
        assert {event["tool"] for event in result["events"]} == {
            "owner-tool",
            "reviewer-tool",
        }
    with resolved_context_scope(reviewer):
        own = asyncio.run(gramps_audit_search(reviewer_ctx))
        assert own["scope"] == "self"
        assert [event["tool"] for event in own["events"]] == [
            "reviewer-tool"
        ]
        with pytest.raises(ToolError, match="only their own"):
            asyncio.run(
                gramps_audit_search(reviewer_ctx, actor_subject="alice")
            )
    for ctx, resolved in (
        (viewer_ctx, viewer),
        (outsider_ctx, outsider),
    ):
        with resolved_context_scope(resolved):
            with pytest.raises(ToolError):
                asyncio.run(gramps_audit_search(ctx))


def test_local_admin_and_redaction(tmp_path: Path) -> None:
    log = tmp_path / "audit.jsonl"
    log.write_text(
        json.dumps(
            {
                "timestamp": "2026-12-25T00:00:00+00:00",
                "tool": "gramps_apply_diff",
                "outcome": "ok",
                "tenant": "https://gramps.example.com#tree1",
                "authenticated_actor": "alice",
                "actor_issuer": "https://idp.example.com",
                "actor_subject": "alice",
                "arguments": {
                    "data": {"name": "secret payload"},
                    "force_token": "tok_secret",
                    "transaction_ids": list(range(5000)),
                    "unexpected": "drop",
                },
                "unknown_field": "drop",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    settings = Settings(
        api_url="http://gramps.test",
        username="u",
        password="p",
        audit_log=log,
        enable_admin=True,
    )
    ctx = _local_ctx(settings)

    result = asyncio.run(gramps_audit_search(ctx))
    assert result["count"] == 1
    event = result["events"][0]
    assert event["arguments"]["data"] == "<redacted>"
    assert "force_token" not in event["arguments"]
    assert "unknown_field" not in event
    assert "unexpected" not in event["arguments"]
    # Allowlisted lists are bounded at write/read time.
    assert len(event["arguments"]["transaction_ids"]) <= 101

    exported = asyncio.run(gramps_audit_export(ctx))
    assert exported["count"] == 1
    assert "tok_secret" not in exported["content"]
    assert "secret payload" not in exported["content"]

    denied = Settings(
        api_url="http://gramps.test",
        username="u",
        password="p",
        audit_log=log,
        enable_admin=False,
    )
    with pytest.raises(ToolError, match="ENABLE_ADMIN"):
        asyncio.run(gramps_audit_search(_local_ctx(denied)))


def test_cross_tenant_logs_are_not_visible(tmp_path: Path) -> None:
    settings = make_settings(
        tmp_path,
        collaboration_backend="sqlite",
        audit_log=tmp_path / "audit.jsonl",
    )
    ctx_a, resolved_a = make_scope(settings, "alice", tree="tree-a")
    ctx_b, resolved_b = make_scope(settings, "alice", tree="tree-b")
    store_a = CollaborationStore(settings, resolved_a.tenant_id)
    store_b = CollaborationStore(settings, resolved_b.tenant_id)
    store_a.initialize(resolved_a.user_id)
    store_b.initialize(resolved_b.user_id)

    _write_event(
        resolved_a.paths.root / "state" / "audit.jsonl",
        tenant="https://gramps.example.com#tree-a",
        tool="tree-a-tool",
    )
    _write_event(
        resolved_b.paths.root / "state" / "audit.jsonl",
        tenant="https://gramps.example.com#tree-b",
        tool="tree-b-tool",
    )

    with resolved_context_scope(resolved_a):
        result = asyncio.run(gramps_audit_search(ctx_a))
        assert [event["tool"] for event in result["events"]] == [
            "tree-a-tool"
        ]
    with resolved_context_scope(resolved_b):
        result = asyncio.run(gramps_audit_search(ctx_b))
        assert [event["tool"] for event in result["events"]] == [
            "tree-b-tool"
        ]

def test_mid_page_scan_budget_resumes_at_first_unscanned_file(
    tmp_path: Path,
) -> None:
    settings = make_settings(
        tmp_path,
        collaboration_backend="sqlite",
        audit_log=tmp_path / "audit.jsonl",
    )
    ctx, resolved = make_scope(settings, "alice")
    store = CollaborationStore(settings, resolved.tenant_id)
    store.initialize(resolved.user_id)
    tenant_root = resolved.paths.root.parent

    def write_lines(path: Path, count: int) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(
            {
                "timestamp": "2026-12-25T00:00:00+00:00",
                "tool": "needle",
                "outcome": "ok",
            },
            separators=(",", ":"),
        )
        with path.open("w", encoding="utf-8") as handle:
            for _ in range(count):
                handle.write(line + "\n")

    scopes: list[str] = []
    for index in range(105):
        user = UserId("https://idp.example.com", f"bulk{index}")
        scope = user_scope_segment(user)
        scopes.append(scope)
        write_lines(tenant_root / scope / "state" / "audit.jsonl", 3000)
    own_scope = user_scope_segment(resolved.user_id)
    write_lines(tenant_root / own_scope / "state" / "audit.jsonl", 3000)
    scopes.append(own_scope)

    seen: list[str] = []
    offset = 0
    pages = 0
    with resolved_context_scope(resolved):
        while True:
            result = asyncio.run(
                gramps_audit_search(
                    ctx,
                    limit=1,
                    file_limit=100,
                    file_offset=offset,
                )
            )
            pages += 1
            assert result["files_scanned"] > 0
            if pages == 1:
                assert result["files_scanned"] < 100
                assert (
                    result["next_file_offset"]
                    == result["files_scanned"]
                )
                assert result["files_truncated"] is True
            seen.extend(result["user_scopes"])
            if result["next_file_offset"] is None:
                break
            offset = result["next_file_offset"]
            assert pages < 5

    assert pages == 2
    assert len(seen) == 106
    assert len(set(seen)) == 106
    assert set(seen) == set(scopes)

    with resolved_context_scope(resolved):
        exported = asyncio.run(
            gramps_audit_export(ctx, limit=1, file_limit=100)
        )
    assert exported["files_scanned"] < 100
    assert exported["next_file_offset"] == exported["files_scanned"]
    assert len(exported["user_scopes"]) == exported["files_scanned"]


def test_uninitialized_and_file_backend_workspaces_are_denied(
    tmp_path: Path,
) -> None:
    settings = make_settings(
        tmp_path,
        collaboration_backend="sqlite",
        audit_log=tmp_path / "audit.jsonl",
    )
    ctx, resolved = make_scope(settings, "alice")
    with resolved_context_scope(resolved):
        with pytest.raises(ToolError, match="not initialized"):
            asyncio.run(gramps_audit_search(ctx))
        with pytest.raises(ToolError, match="not initialized"):
            asyncio.run(gramps_audit_export(ctx))

    file_settings = make_settings(
        tmp_path,
        collaboration_backend="file",
        audit_log=tmp_path / "audit.jsonl",
    )
    file_ctx, file_resolved = make_scope(file_settings, "alice")
    with resolved_context_scope(file_resolved):
        with pytest.raises(ToolError, match="shared collaboration role store"):
            asyncio.run(gramps_audit_search(file_ctx))
        with pytest.raises(ToolError, match="shared collaboration role store"):
            asyncio.run(gramps_audit_export(file_ctx))


def test_commenter_denied_and_reviewer_self_filters(tmp_path: Path) -> None:
    settings = make_settings(
        tmp_path,
        collaboration_backend="sqlite",
        audit_log=tmp_path / "audit.jsonl",
    )
    owner_ctx, owner = make_scope(settings, "alice")
    commenter_ctx, commenter = make_scope(settings, "bob")
    reviewer_ctx, reviewer = make_scope(settings, "carol")
    store = CollaborationStore(settings, owner.tenant_id)
    store.initialize(owner.user_id)
    store.grant_role(owner.user_id, commenter.user_id, "commenter")
    store.grant_role(owner.user_id, reviewer.user_id, "reviewer")

    tenant_root = owner.paths.root.parent
    _write_event(
        tenant_root
        / user_scope_segment(reviewer.user_id)
        / "state"
        / "audit.jsonl",
        tool="reviewer-tool",
        actor_subject="carol",
    )

    with resolved_context_scope(commenter):
        with pytest.raises(ToolError, match="does not grant audit:read"):
            asyncio.run(gramps_audit_search(commenter_ctx))
        with pytest.raises(ToolError, match="does not grant audit:read"):
            asyncio.run(gramps_audit_export(commenter_ctx))

    with resolved_context_scope(reviewer):
        for filters in (
            {"actor": "carol"},
            {"actor_subject": "carol"},
            {"actor_issuer": "https://idp.example.com"},
        ):
            result = asyncio.run(gramps_audit_search(reviewer_ctx, **filters))
            assert result["count"] == 1
            assert result["events"][0]["tool"] == "reviewer-tool"
        for filters in (
            {"actor": "alice"},
            {"actor_subject": "alice"},
            {"actor_issuer": "https://other.example.com"},
        ):
            with pytest.raises(ToolError, match="only their own"):
                asyncio.run(gramps_audit_search(reviewer_ctx, **filters))
        with pytest.raises(ToolError, match="tenant owner"):
            asyncio.run(gramps_audit_search(reviewer_ctx, user="0" * 16))

        exported = asyncio.run(gramps_audit_export(reviewer_ctx))
        assert [
            json.loads(line)["tool"]
            for line in exported["content"].splitlines()
        ] == ["reviewer-tool"]


def test_cross_tenant_access_denied_even_with_admin_gate(
    tmp_path: Path,
) -> None:
    settings = make_settings(
        tmp_path,
        collaboration_backend="sqlite",
        audit_log=tmp_path / "audit.jsonl",
        enable_admin=True,
    )
    ctx_a, resolved_a = make_scope(settings, "alice", tree="tree-a")
    ctx_b, resolved_b = make_scope(settings, "bob", tree="tree-b")
    store_a = CollaborationStore(settings, resolved_a.tenant_id)
    store_b = CollaborationStore(settings, resolved_b.tenant_id)
    store_a.initialize(resolved_a.user_id)
    store_b.initialize(resolved_b.user_id)

    _write_event(
        resolved_a.paths.root / "state" / "audit.jsonl",
        tenant="https://gramps.example.com#tree-a",
        tool="tree-a-tool",
        actor_subject="alice",
    )
    _write_event(
        resolved_b.paths.root / "state" / "audit.jsonl",
        tenant="https://gramps.example.com#tree-b",
        tool="tree-b-tool",
        actor_subject="bob",
    )
    other_tenant_scope = user_scope_segment(resolved_b.user_id)

    with resolved_context_scope(resolved_a):
        result = asyncio.run(gramps_audit_search(ctx_a, limit=100))
        assert [event["tool"] for event in result["events"]] == [
            "tree-a-tool"
        ]
        assert result["files_total"] == 1

        # The admin registration gate is not an authorization boundary: an
        # owner cannot select a user scope that exists only in tenant B.
        selected = asyncio.run(
            gramps_audit_search(ctx_a, user=other_tenant_scope)
        )
        assert selected["count"] == 0
        assert selected["events"] == []
        assert selected["user_not_found"] is True

        exported = asyncio.run(gramps_audit_export(ctx_a))
        assert "tree-b-tool" not in exported["content"]
        assert exported["count"] == 1


def test_local_mode_is_local_admin_only(tmp_path: Path) -> None:
    log = tmp_path / "audit.jsonl"
    _write_event(log, tool="local-tool")
    settings = Settings(
        api_url="http://gramps.test",
        username="u",
        password="p",
        audit_log=log,
        enable_admin=True,
    )
    ctx = _local_ctx(settings)

    result = asyncio.run(gramps_audit_search(ctx))
    assert result["scope"] == "local"
    assert result["role"] == "local_admin"
    assert [event["tool"] for event in result["events"]] == ["local-tool"]
    assert result["files_total"] == 1

    for kwargs in ({"user": "0" * 16}, {"user": "not-a-scope"}):
        with pytest.raises(ToolError, match="tenant owner"):
            asyncio.run(gramps_audit_search(ctx, **kwargs))
        with pytest.raises(ToolError, match="tenant owner"):
            asyncio.run(gramps_audit_export(ctx, **kwargs))

    # A per-user caller cannot fall back to the local admin source even when
    # it points at the same configured log.
    per_user_settings = make_settings(
        tmp_path,
        collaboration_backend="file",
        audit_log=log,
    )
    per_user_ctx, per_user = make_scope(per_user_settings, "alice")
    with resolved_context_scope(per_user):
        with pytest.raises(ToolError, match="shared collaboration role store"):
            asyncio.run(gramps_audit_search(per_user_ctx))


def test_redaction_drops_unknown_fields_and_bounds_values() -> None:
    event = {
        "timestamp": "2026-12-25T00:00:00+00:00",
        "tool": "gramps_apply_diff",
        "outcome": "ok",
        "tenant": "T" * 5000,
        "authenticated_actor": "A" * 5000,
        "actor_issuer": "I" * 5000,
        "actor_subject": "S" * 5000,
        "write_batch_id": "B" * 5000,
        "idempotency_key_hash": "H" * 5000,
        "arguments": {
            "object_type": "person",
            "handle": "h" * 5000,
            "transaction_ids": list(range(5000)),
            "choices": {"a": {"nested": "x" * 5000}},
            "data": {"secret": "payload"},
            "force_token": "tok_secret",
            "unexpected": "drop",
        },
        "unknown_field": "drop",
    }
    safe = redact_audit_event(event)

    assert set(safe) == {
        "timestamp",
        "tool",
        "outcome",
        "tenant",
        "authenticated_actor",
        "actor_issuer",
        "actor_subject",
        "write_batch_id",
        "idempotency_key_hash",
        "arguments",
    }
    for field in (
        "tenant",
        "authenticated_actor",
        "actor_issuer",
        "actor_subject",
        "write_batch_id",
        "idempotency_key_hash",
    ):
        assert len(safe[field]) == 1000
    assert safe["arguments"]["object_type"] == "person"
    assert safe["arguments"]["handle"] == "h" * 500
    assert len(safe["arguments"]["transaction_ids"]) == 50
    assert safe["arguments"]["choices"] == "<redacted>"
    assert safe["arguments"]["data"] == "<redacted>"
    assert "force_token" not in safe["arguments"]
    assert "unexpected" not in safe["arguments"]


def test_record_bounds_arguments_before_writing(tmp_path: Path) -> None:
    settings = make_settings(
        tmp_path,
        audit_log=tmp_path / "audit.jsonl",
    )
    ctx, resolved = make_scope(settings, "alice")
    with resolved_context_scope(resolved):
        record_audit_event(
            ctx,
            "gramps_test",
            {
                "data": {"secret": "payload"},
                "force_token": "tok_secret",
                "handle": "h" * 5000,
                "transaction_ids": list(range(250)),
                "unexpected": "drop",
            },
            "ok",
        )
        path = audit_log_path(ctx)
        assert path is not None
        event = json.loads(path.read_text(encoding="utf-8").strip())

    assert event["arguments"]["data"] == "<redacted>"
    assert len(event["arguments"]["handle"]) == 2000
    assert len(event["arguments"]["transaction_ids"]) == 101
    assert event["arguments"]["transaction_ids"][-1] == "<150 more>"
    assert "unexpected" not in event["arguments"]

    # The export view removes token-like arguments even though the local
    # audit trail keeps its allowlisted record of the call.
    safe = redact_audit_event(event)
    assert "force_token" not in safe["arguments"]
    assert "tok_secret" not in json.dumps(safe)


def test_search_and_export_limits_are_enforced(tmp_path: Path) -> None:
    log = tmp_path / "audit.jsonl"
    for index in range(10):
        _write_event(
            log,
            timestamp=f"2026-12-25T00:00:{index:02d}+00:00",
            tool=f"tool-{index}",
        )
    settings = Settings(
        api_url="http://gramps.test",
        username="u",
        password="p",
        audit_log=log,
        enable_admin=True,
    )
    ctx = _local_ctx(settings)

    result = asyncio.run(gramps_audit_search(ctx, limit=3))
    assert result["count"] == 3
    assert len(result["events"]) == 3
    assert result["truncated"] is True

    exported = asyncio.run(gramps_audit_export(ctx, limit=4))
    assert exported["count"] == 4
    assert len(exported["content"].splitlines()) == 4
    assert exported["truncated"] is True


def test_export_byte_budget_truncates(tmp_path: Path, monkeypatch) -> None:
    log = tmp_path / "audit.jsonl"
    for index in range(20):
        _write_event(
            log,
            timestamp=f"2026-12-25T00:00:{index:02d}+00:00",
            tool="t" * 200,
            tenant="T" * 1000,
            authenticated_actor="A" * 1000,
            actor_issuer="I" * 1000,
            actor_subject="S" * 1000,
            arguments={"handle": "h" * 500},
        )
    settings = Settings(
        api_url="http://gramps.test",
        username="u",
        password="p",
        audit_log=log,
        enable_admin=True,
    )
    ctx = _local_ctx(settings)
    monkeypatch.setattr(audit_tools_module, "MAX_EXPORT_BYTES", 10_000)

    exported = asyncio.run(gramps_audit_export(ctx))
    assert exported["truncated"] is True
    assert len(exported["content"].encode("utf-8")) <= 10_000
    assert exported["count"] == len(exported["content"].splitlines())
    assert 0 < exported["count"] < 20


def test_overlong_lines_do_not_materialize_in_memory(tmp_path: Path) -> None:
    log = tmp_path / "audit.jsonl"
    log.write_text(
        '{"tool":"' + "x" * 8_000_000 + '"}\n{"tool":"ok"}\n',
        encoding="utf-8",
    )

    tracemalloc.start()
    try:
        forward_stats: dict[str, Any] = {}
        forward = list(
            iter_audit_events(log, max_bytes=4096, stats=forward_stats)
        )
        reverse_stats: dict[str, Any] = {}
        reverse = list(
            iter_audit_events_reverse(
                log, max_bytes=4096, stats=reverse_stats
            )
        )
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert forward == []
    assert forward_stats["truncated"] is True
    assert forward_stats["bytes"] <= 4096
    assert [event["tool"] for event in reverse] == ["ok"]
    assert reverse_stats["skipped"] == 1
    assert reverse_stats["bytes"] <= 4096
    # The 8 MB line must not be sliced into Python memory.
    assert peak < 2 * 1024 * 1024


def test_reverse_reader_fallback_and_malformed_lines(
    tmp_path: Path, monkeypatch
) -> None:
    log = tmp_path / "audit.jsonl"
    log.write_bytes(
        b'{"tool":"first"}\nnot-json\n[]\n{"tool":"last"}'
    )

    stats: dict[str, Any] = {}
    events = list(iter_audit_events_reverse(log, stats=stats))
    assert [event["tool"] for event in events] == ["last", "first"]
    assert stats["skipped"] == 2

    def no_mmap(*args: Any, **kwargs: Any) -> Any:
        raise OSError("mmap unavailable")

    monkeypatch.setattr(mmap, "mmap", no_mmap)
    fallback_stats: dict[str, Any] = {}
    fallback = list(
        iter_audit_events_reverse(log, stats=fallback_stats)
    )
    assert [event["tool"] for event in fallback] == ["last", "first"]
    assert fallback_stats["skipped"] == 2


def test_owner_file_pagination_visits_every_log_once(
    tmp_path: Path,
) -> None:
    settings = make_settings(
        tmp_path,
        collaboration_backend="sqlite",
        audit_log=tmp_path / "audit.jsonl",
    )
    ctx, resolved = make_scope(settings, "alice")
    store = CollaborationStore(settings, resolved.tenant_id)
    store.initialize(resolved.user_id)
    tenant_root = resolved.paths.root.parent

    expected: set[str] = set()
    for index in range(105):
        user = UserId("https://idp.example.com", f"user{index}")
        scope = user_scope_segment(user)
        expected.add(scope)
        _write_event(
            tenant_root / scope / "state" / "audit.jsonl",
            tool=f"tool{index}",
            actor_subject=f"user{index}",
        )
    own_scope = user_scope_segment(resolved.user_id)
    expected.add(own_scope)
    _write_event(
        tenant_root / own_scope / "state" / "audit.jsonl",
        tool="alice-tool",
        actor_subject="alice",
    )

    seen: list[str] = []
    offset = 0
    pages = 0
    with resolved_context_scope(resolved):
        while True:
            result = asyncio.run(
                gramps_audit_search(
                    ctx,
                    limit=500,
                    file_limit=10,
                    file_offset=offset,
                )
            )
            pages += 1
            assert result["files_scanned"] == len(result["user_scopes"])
            seen.extend(result["user_scopes"])
            if result["next_file_offset"] is None:
                break
            offset = result["next_file_offset"]
            assert pages < 20

    assert pages == 11
    assert len(seen) == 106
    assert len(set(seen)) == 106
    assert set(seen) == expected


def test_read_audit_events_returns_chronological_tail(
    tmp_path: Path,
) -> None:
    log = tmp_path / "audit.jsonl"
    for index in range(10):
        _write_event(
            log,
            timestamp=f"2026-12-25T00:00:{index:02d}+00:00",
            tool=f"tool-{index}",
        )

    selected, truncated = read_audit_events(log, limit=3)
    assert [event["tool"] for event in selected] == [
        "tool-7",
        "tool-8",
        "tool-9",
    ]
    assert truncated is True

    selected, truncated = read_audit_events(log, limit=100)
    assert [event["tool"] for event in selected] == [
        f"tool-{index}" for index in range(10)
    ]
    assert truncated is False


def test_tenant_enumeration_rejects_symlinks_and_invalid_scopes(
    tmp_path: Path,
) -> None:
    settings = make_settings(
        tmp_path,
        collaboration_backend="sqlite",
        audit_log=tmp_path / "audit.jsonl",
    )
    ctx, resolved = make_scope(settings, "alice")
    store = CollaborationStore(settings, resolved.tenant_id)
    store.initialize(resolved.user_id)
    tenant_root = resolved.paths.root.parent

    _write_event(
        resolved.paths.root / "state" / "audit.jsonl",
        tool="own-tool",
    )
    _write_event(
        tenant_root / "not-a-user" / "state" / "audit.jsonl",
        tool="invalid-scope-tool",
    )
    _write_event(
        tenant_root / ("c" * 16) / "state" / "audit.jsonl",
        tool="valid-tool",
    )

    outside = tmp_path / "outside.jsonl"
    _write_event(outside, tool="symlink-file-tool")
    symlink_scope = tenant_root / ("d" * 16) / "state"
    symlink_scope.mkdir(parents=True)
    (symlink_scope / "audit.jsonl").symlink_to(outside)

    outside_dir = tmp_path / "outside-dir"
    _write_event(
        outside_dir / "state" / "audit.jsonl",
        tool="symlink-dir-tool",
    )
    (tenant_root / ("e" * 16)).symlink_to(
        outside_dir, target_is_directory=True
    )

    with resolved_context_scope(resolved):
        result = asyncio.run(gramps_audit_search(ctx, limit=100))

    assert {event["tool"] for event in result["events"]} == {
        "own-tool",
        "valid-tool",
    }
    assert result["files_total"] == 2
    assert result["files_scanned"] == 2
    assert result["files_skipped"] == 2
    assert result["files_truncated"] is True


def test_owner_user_validation_and_offset_beyond_total(
    tmp_path: Path,
) -> None:
    settings = make_settings(
        tmp_path,
        collaboration_backend="sqlite",
        audit_log=tmp_path / "audit.jsonl",
    )
    ctx, resolved = make_scope(settings, "alice")
    store = CollaborationStore(settings, resolved.tenant_id)
    store.initialize(resolved.user_id)
    _write_event(
        resolved.paths.root / "state" / "audit.jsonl",
        tool="own-tool",
    )

    with resolved_context_scope(resolved):
        with pytest.raises(ToolError, match="16-character user scope hash"):
            asyncio.run(gramps_audit_search(ctx, user="not-a-hash"))
        missing = asyncio.run(gramps_audit_search(ctx, user="0" * 16))
        assert missing["count"] == 0
        assert missing["user_not_found"] is True

        beyond = asyncio.run(
            gramps_audit_search(ctx, file_offset=50, file_limit=10)
        )
        assert beyond["count"] == 0
        assert beyond["files_scanned"] == 0
        assert beyond["next_file_offset"] is None
        assert beyond["user_scopes"] == []

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from gramps_mcp import audit, diff_tools, review, write_safety
from gramps_mcp.config import IdentityConfig, load_settings
from gramps_mcp.diff import DiffOptions, DiffSession, new_diff_id
from gramps_mcp.diff_store import DiffStore
from gramps_mcp.identity import (
    Principal,
    ResolvedContext,
    TenantContext,
    TenantId,
    TenantPaths,
    UserId,
    resolved_context_scope,
)
from gramps_mcp.server import gramps_get_capabilities
from gramps_mcp.migration import (
    MigrationConsentError,
    migrate_legacy_data,
    plan_migration,
)
from gramps_mcp.monitor_store import MonitorStore
from gramps_mcp.monitoring import (
    get_monitor_store,
    gramps_create_change_subscription,
    gramps_get_change_subscription,
    gramps_list_change_subscriptions,
    monitoring_enabled,
)
from gramps_mcp.resources import register_resources
from gramps_mcp.review_store import Proposal, ReviewStore, new_proposal_id
from gramps_mcp.semantic import (
    _path_for_tree,
    _resolve_tree_for_index,
    _resolve_tree_for_read,
    _verify_identity,
    gramps_semantic_search,
)
from gramps_mcp.semantic_store import SemanticStore
from gramps_mcp.tenancy import (
    audit_log_path,
    diff_store,
    download_directory,
    journal_store,
    monitor_store,
    privacy_audit_log_path,
    review_store,
    semantic_index_path,
    temp_directory,
    tenant_label,
    tenant_stores,
    user_label,
)
from gramps_mcp.tree_model import TreeSnapshot
from gramps_mcp.shared import tool_errors
from gramps_mcp.write_safety import journal_tool
from gramps_mcp.write_journal import (
    TreeIdentity,
    WriteBatch,
    WriteJournalStore,
    canonical_json,
    new_batch_id,
    sha256_bytes,
)
from gramps_mcp.writes import _make_create_tool


class FakeWriteClient:
    def __init__(self) -> None:
        self.posts: list[tuple[str, Any]] = []

    async def post_json(self, path: str, json: Any = None, **kwargs: Any) -> Any:
        self.posts.append((path, json))
        handle = (json or {}).get("handle") or "h1"
        return [{"new": {**(json or {}), "handle": handle}}]

    async def get_json(self, path: str, **kwargs: Any) -> Any:
        return {
            "_class": "Person",
            "handle": "h1",
            "primary_name": {
                "first_name": "Test",
                "surname_list": [{"surname": "User"}],
            },
        }

    async def get_response(self, path: str, **kwargs: Any) -> Any:
        class Response:
            headers: dict[str, str] = {}

            def json(self) -> Any:
                return {"_class": "Person", "handle": "h1"}

        return Response()

    async def cache_stats(self) -> dict[str, Any]:
        return {}

    async def aclose(self) -> None:
        return None


@pytest.mark.anyio
async def test_journaled_write_and_idempotency_are_isolated_per_user(
    tmp_path: Path,
) -> None:
    settings = make_settings(tmp_path)
    ctx_a, resolved_a = make_scope(settings, "alice")
    ctx_b, resolved_b = make_scope(settings, "bob")
    resolved_a = replace(resolved_a, client=FakeWriteClient())
    resolved_b = replace(resolved_b, client=FakeWriteClient())
    tool = tool_errors(journal_tool(origin="direct")(_make_create_tool("person")))
    data = {
        "primary_name": {
            "first_name": "Test",
            "surname_list": [{"surname": "User"}],
        }
    }
    with resolved_context_scope(resolved_a):
        first = await tool(ctx_a, data=data, idempotency_key="shared-key")
        replay = await tool(ctx_a, data=data, idempotency_key="shared-key")
        assert first["write_batch_id"] == replay["write_batch_id"]
        assert replay.get("idempotent_replay") is True
    with resolved_context_scope(resolved_b):
        other = await tool(ctx_b, data=data, idempotency_key="shared-key")
        assert other["write_batch_id"] != first["write_batch_id"]
        with pytest.raises(Exception):
            journal_store(ctx_b).load_batch(first["write_batch_id"])
    with resolved_context_scope(resolved_a):
        batch = journal_store(ctx_a).load_batch(first["write_batch_id"])
        assert batch.tenant == "https://gramps.example.com#tree1"
        assert batch.authenticated_actor == "alice"


def make_settings(tmp_path: Path, **overrides: Any):
    from gramps_mcp.config import Settings

    values = dict(
        api_url="https://gramps.example.com",
        username="service-user",
        password="service-password",
        data_dir=tmp_path / "data",
        journal_dir=tmp_path / "journal",
        review_dir=tmp_path / "reviews",
        diff_dir=tmp_path / "diffs",
        semantic_index_path=tmp_path / "semantic.sqlite3",
        monitor_db_path=tmp_path / "monitor.sqlite3",
        # WS7 made per-user review shared by default.  These G0 isolation
        # tests exercise the explicit private file backend; the WS7 suite
        # covers the shared SQLite default.
        collaboration_backend="file",
    )
    values.update(overrides)
    return Settings(**values)


def make_scope(
    settings: Any,
    subject: str,
    *,
    tree: str = "tree1",
    mode: str = "per-user",
    version: int = 1,
) -> tuple[Any, ResolvedContext]:
    tenant_id = TenantId(settings.api_url, tree)
    user_id = UserId("https://idp.example.com", subject)
    tenant = TenantContext(
        tenant_id=tenant_id,
        principal=Principal(
            user_id=user_id,
            client_id="client",
            auth_method="introspection",
        ),
        identity_mode=mode,
        credential_version=version,
    )
    paths = TenantPaths.for_scope(settings.data_dir, tenant_id, user_id)
    resolved = ResolvedContext(
        tenant=tenant,
        client=SimpleNamespace(),
        paths=paths,
    )
    ctx = SimpleNamespace(
        request_context=SimpleNamespace(
            lifespan_context={
                "settings": settings,
                "identity_mode": mode,
                "server_config": {"writes_enabled": True},
            }
        )
    )
    return ctx, resolved


def test_tenant_stores_are_per_user_and_token_rotation_stable(
    tmp_path: Path,
) -> None:
    settings = make_settings(tmp_path)
    ctx_a, resolved_a = make_scope(settings, "alice", version=1)
    ctx_b, resolved_b = make_scope(settings, "bob", version=1)
    ctx_a_rotated, resolved_a_rotated = make_scope(
        settings, "alice", version=2
    )

    with resolved_context_scope(resolved_a):
        stores_a = tenant_stores(ctx_a)
        assert stores_a.paths.root.is_relative_to(settings.data_dir)
        assert journal_store(ctx_a) is stores_a.journal
        assert review_store(ctx_a) is stores_a.review
        assert diff_store(ctx_a) is stores_a.diff
        assert monitor_store(ctx_a) is stores_a.monitor
        assert semantic_index_path(ctx_a) == stores_a.semantic_index_path
        assert tenant_stores(ctx_a) is stores_a
    with resolved_context_scope(resolved_b):
        stores_b = tenant_stores(ctx_b)
        assert stores_b.paths.root != stores_a.paths.root
        assert stores_b.journal.root != stores_a.journal.root
        assert stores_b.review.root != stores_a.review.root
        assert stores_b.diff.root != stores_a.diff.root
        assert stores_b.monitor.path != stores_a.monitor.path
        assert stores_b.semantic_index_path != stores_a.semantic_index_path
    with resolved_context_scope(resolved_a_rotated):
        rotated = tenant_stores(ctx_a_rotated)
        # Rotation changes only the credential/client key, never the
        # tenant store cache entry or any private path.
        assert rotated is stores_a
        assert rotated.paths.root == stores_a.paths.root
        assert rotated.journal.root == stores_a.journal.root
        assert rotated.monitor.path == stores_a.monitor.path
        assert rotated.semantic_index_path == stores_a.semantic_index_path


def test_two_trees_for_one_user_have_distinct_stores(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    ctx_one, resolved_one = make_scope(settings, "alice", tree="tree1")
    ctx_two, resolved_two = make_scope(settings, "alice", tree="tree2")
    with resolved_context_scope(resolved_one):
        first = tenant_stores(ctx_one)
    with resolved_context_scope(resolved_two):
        second = tenant_stores(ctx_two)
    assert first.paths.root != second.paths.root
    assert first.journal.root != second.journal.root
    assert first.monitor.path != second.monitor.path


def test_two_trees_for_one_user_isolate_every_private_store(
    tmp_path: Path,
) -> None:
    settings = make_settings(
        tmp_path,
        audit_log=tmp_path / "audit.log",
        privacy_audit_log=tmp_path / "privacy-audit.log",
        download_dir=tmp_path / "downloads",
    )
    ctx_one, resolved_one = make_scope(settings, "alice", tree="tree1")
    ctx_two, resolved_two = make_scope(settings, "alice", tree="tree2")
    with resolved_context_scope(resolved_one):
        first = tenant_stores(ctx_one)
    with resolved_context_scope(resolved_two):
        second = tenant_stores(ctx_two)

    assert first.paths.root != second.paths.root
    for name in (
        "journal_dir",
        "review_dir",
        "diff_dir",
        "semantic_index_path",
        "monitor_db_path",
        "audit_log",
        "privacy_audit_log",
        "temp_dir",
        "download_dir",
    ):
        left = getattr(first.paths, name)
        right = getattr(second.paths, name)
        assert left is not None, name
        assert right is not None, name
        assert left != right, name
    assert first.journal.root != second.journal.root
    assert first.review.root != second.review.root
    assert first.diff.root != second.diff.root
    assert first.monitor.path != second.monitor.path


def test_local_mode_keeps_legacy_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GRAMPS_MCP_JOURNAL_DIR", raising=False)
    settings = make_settings(tmp_path)
    ctx = SimpleNamespace(
        request_context=SimpleNamespace(
            lifespan_context={"settings": settings, "server_config": {}}
        )
    )
    stores = tenant_stores(ctx)
    assert stores.paths.local is True
    assert stores.journal.root == settings.journal_dir
    # The fallback journal must honor configured limits, not defaults.
    assert stores.journal.max_batches == settings.journal_max_batches
    assert stores.journal.max_batch_bytes == settings.journal_max_batch_bytes
    assert (
        stores.journal.max_snapshot_bytes
        == settings.journal_max_snapshot_bytes
    )
    assert stores.journal.max_operations == settings.journal_max_operations
    assert stores.journal.retention_days == settings.journal_retention_days
    assert (
        stores.journal.idempotency_days == settings.journal_idempotency_days
    )
    assert stores.journal.snapshot_mode == settings.journal_snapshot_mode
    assert stores.review.root == settings.review_dir
    assert stores.diff.root == settings.diff_dir
    assert stores.semantic_index_path == settings.semantic_index_path
    assert audit_log_path(ctx) is None
    assert privacy_audit_log_path(ctx) is None


def test_semantic_and_monitor_identity_use_tenant_context(
    tmp_path: Path,
) -> None:
    settings = make_settings(
        tmp_path,
        semantic_tree_id="local-tree",
        semantic_index_path=tmp_path / "local-semantic.sqlite3",
    )
    ctx_a, resolved_a = make_scope(settings, "alice", tree="tree-a")
    ctx_b, resolved_b = make_scope(settings, "bob", tree="tree-a")
    with resolved_context_scope(resolved_a):
        path_a = _path_for_tree(settings, "tree-a", ctx_a)
        index_a, tree_a, source_a, verified_a = _resolve_tree_for_read(
            settings, ctx_a
        )
        assert path_a == resolved_a.paths.semantic_index_path
        assert index_a == resolved_a.paths.semantic_index_path
        assert tree_a == "tree-a"
        assert source_a == "tenant"
        assert verified_a is True
        store_a = get_monitor_store(ctx_a)
        assert store_a.path == resolved_a.paths.monitor_db_path
        assert store_a.tree_id() == "tree-a"
        assert monitoring_enabled(ctx_a) is False
    with resolved_context_scope(resolved_b):
        assert (
            _path_for_tree(settings, "tree-a", ctx_b)
            == resolved_b.paths.semantic_index_path
        )
        assert (
            resolved_b.paths.semantic_index_path
            != resolved_a.paths.semantic_index_path
        )
        store_b = get_monitor_store(ctx_b)
        assert store_b.path == resolved_b.paths.monitor_db_path
        assert store_b.path != store_a.path
    # The configured local tree/path must not bleed into the tenant index.
    assert "local-tree" not in str(path_a)
    assert settings.semantic_index_path != path_a


@pytest.mark.anyio
async def test_semantic_index_resolution_ignores_local_settings(
    tmp_path: Path,
) -> None:
    settings = make_settings(
        tmp_path,
        semantic_tree_id="local-tree",
        semantic_index_path=tmp_path / "local-semantic.sqlite3",
    )
    ctx, resolved = make_scope(settings, "alice", tree="tenant-tree")
    with resolved_context_scope(resolved):
        tree_id, source, path, verified = await _resolve_tree_for_index(
            SimpleNamespace(), settings, ctx
        )
    assert tree_id == "tenant-tree"
    assert source == "tenant"
    assert path == resolved.paths.semantic_index_path
    assert verified is True


def test_journal_batches_are_private_and_carry_attribution(
    tmp_path: Path,
) -> None:
    settings = make_settings(tmp_path)
    ctx_a, resolved_a = make_scope(settings, "alice")
    ctx_b, resolved_b = make_scope(settings, "bob")
    batch = WriteBatch(
        id=new_batch_id(),
        tool="gramps_create_person",
        actor="alice",
        tenant="https://gramps.example.com#tree1",
        authenticated_actor="alice",
        tree={
            "api_url": "https://gramps.example.com",
            "account_id": "alice-hash",
            "tree_id": "tree1",
            "tree_identity_verified": True,
        },
    )
    with resolved_context_scope(resolved_a):
        store_a = journal_store(ctx_a)
        store_a.create_batch(batch)
        store_a.claim_idempotency(
            "gramps_create_person", "shared-key", "request-hash", batch.id
        )
        assert store_a.load_batch(batch.id).id == batch.id
        loaded = store_a.load_batch(batch.id)
        assert loaded.tenant == "https://gramps.example.com#tree1"
        assert loaded.authenticated_actor == "alice"
    with resolved_context_scope(resolved_b):
        store_b = journal_store(ctx_b)
        assert store_b.list_batches()[0] == []
        with pytest.raises(Exception):
            store_b.load_batch(batch.id)
        record, created = store_b.claim_idempotency(
            "gramps_create_person", "shared-key", "request-hash", "wb_other"
        )
        assert created is True
        assert record.batch_id == "wb_other"


@pytest.mark.anyio
async def test_capabilities_use_programmatic_identity_over_env(
    tmp_path: Path,
) -> None:
    settings = make_settings(tmp_path, semantic_tree_id="env-tree")
    identity_cfg = IdentityConfig(
        mode="per-user",
        tree_id="tree1",
        client_pool_max=7,
        client_pool_idle_ttl=99,
    )
    ctx, resolved = make_scope(settings, "alice", tree="tree1")
    resolved = replace(resolved, client=FakeWriteClient())
    ctx.request_context.lifespan_context["identity_config"] = identity_cfg
    ctx.request_context.lifespan_context["identity_mode"] = "per-user"
    with resolved_context_scope(resolved):
        payload = await gramps_get_capabilities(ctx)
    assert payload["identity"]["mode"] == "per-user"
    assert payload["identity"]["tree_id"] == "tree1"
    assert payload["identity"]["client_pool"] == {
        "max_clients": 7,
        "idle_ttl": 99,
    }
    assert payload["review"]["directory"] == str(
        resolved.paths.review_dir
    )
    assert payload["diff"]["directory"] == str(resolved.paths.diff_dir)
    assert payload["write_journal"]["directory"] == str(
        resolved.paths.journal_dir
    )
    assert payload["monitoring"]["enabled"] is False
    assert payload["monitoring"]["disabled_reason"]


@pytest.mark.anyio
async def test_capabilities_use_local_identity_over_env(
    tmp_path: Path,
) -> None:
    settings = make_settings(
        tmp_path,
        identity_mode="per-user",
        semantic_tree_id="env-tree",
        client_pool_max=5,
        client_pool_idle_ttl=11,
    )
    identity_cfg = IdentityConfig(
        mode="local",
        client_pool_max=3,
        client_pool_idle_ttl=7,
    )
    client = FakeWriteClient()
    ctx = SimpleNamespace(
        request_context=SimpleNamespace(
            lifespan_context={
                "settings": settings,
                "client": client,
                "identity_mode": "local",
                "identity_config": identity_cfg,
                "server_config": {"toolsets": ["essential"]},
            }
        )
    )
    payload = await gramps_get_capabilities(ctx)
    assert payload["identity"]["mode"] == "local"
    assert payload["identity"]["service_principal"] is None
    assert payload["identity"]["tree_id"] == "env-tree"
    assert payload["identity"]["client_pool"] == {
        "max_clients": 3,
        "idle_ttl": 7,
    }
    assert payload["review"]["directory"] == str(settings.review_dir)
    assert payload["diff"]["directory"] == str(settings.diff_dir)
    assert payload["monitoring"]["disabled_reason"] is None


def test_legacy_journal_record_without_attribution_still_verifies() -> None:
    batch = WriteBatch(
        id=new_batch_id(),
        tool="gramps_create_person",
        actor="local",
        tree={
            "api_url": "https://gramps.example.com",
            "account_id": "legacy",
            "tree_id": "tree1",
            "tree_identity_verified": True,
        },
    )
    payload = batch.model_dump(mode="json", exclude={"content_hash"})
    payload.pop("tenant", None)
    payload.pop("authenticated_actor", None)
    if payload.get("record_operations") is True:
        payload.pop("record_operations", None)
    backup = payload.get("backup")
    if isinstance(backup, dict) and backup.get("attempt_id") is None:
        backup.pop("attempt_id", None)
    payload["content_hash"] = sha256_bytes(canonical_json(payload))
    legacy = WriteBatch.model_validate(payload)
    assert legacy.tenant is None
    assert legacy.authenticated_actor is None
    assert legacy.integrity_ok() is True


def test_migration_rebinds_default_derived_semantic_monitor_and_journal(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True)
    semantic_source = data_dir / "semantic-deadbeef.sqlite3"
    monitor_source = data_dir / "monitor-deadbeef.sqlite3"
    store = SemanticStore(semantic_source)
    with store.connect(write=True) as connection:
        SemanticStore.initialize(connection)
        SemanticStore.set_meta(connection, "tree_id", "tree1")
        SemanticStore.set_meta(
            connection, "source_api_url", "https://gramps.example.com"
        )
        SemanticStore.set_meta(connection, "account_id", "local-account")
        SemanticStore.set_meta(connection, "tree_identity_source", "api")
        SemanticStore.set_meta(connection, "tree_identity_verified", "1")
    MonitorStore(monitor_source).initialize("tree1")

    settings = make_settings(
        tmp_path,
        data_dir=data_dir,
        semantic_index_path=semantic_source,
        monitor_db_path=monitor_source,
        semantic_tree_id="tree1",
    )
    journal = WriteJournalStore(settings.journal_dir)
    legacy_batch = WriteBatch(
        id=new_batch_id(),
        tool="gramps_create_person",
        actor="local",
        tree=TreeIdentity(
            api_url=settings.api_url,
            account_id="legacy-account",
            tree_id="tree1",
            tree_identity_verified=True,
        ),
    )
    journal.create_batch(legacy_batch)

    owner = UserId("https://idp.example.com", "alice")
    plan = plan_migration(settings, owner=owner, tree="tree1")
    semantic_items = [
        item for item in plan.items if item.kind == "semantic"
    ]
    monitor_items = [
        item for item in plan.items if item.kind == "monitor"
    ]
    assert semantic_items
    assert monitor_items
    assert {item.target for item in semantic_items} == {
        plan.paths.semantic_index_path
    }
    assert {item.target for item in monitor_items} == {
        plan.paths.monitor_db_path
    }
    assert all(
        item.source.name != "semantic.sqlite3"
        for item in semantic_items
    )
    assert plan.warnings == ()

    report = migrate_legacy_data(
        settings,
        owner=owner,
        tree="tree1",
        dry_run=False,
        consent=True,
    )
    assert report.ok is True, report.errors
    assert report.warnings == []
    assert semantic_source.is_file()
    assert monitor_source.is_file()

    ctx, resolved = make_scope(settings, "alice", tree="tree1")
    with resolved_context_scope(resolved):
        stores = tenant_stores(ctx)
        assert stores.semantic_index_path == plan.paths.semantic_index_path
        assert stores.semantic_index_path.is_file()
        assert stores.semantic_index_path.name == "semantic.sqlite3"
        with SemanticStore(stores.semantic_index_path).connect() as connection:
            identity = _verify_identity(
                connection,
                settings,
                "tree1",
                stores.semantic_index_path,
                ctx=ctx,
            )
        assert identity["account_id"] == user_label(owner)
        assert identity["source_api_url"] == "https://gramps.example.com"
        monitor = get_monitor_store(ctx)
        assert monitor.path == plan.paths.monitor_db_path
        assert monitor.tree_id() == "tree1"
        migrated = write_safety._store(ctx).load_batch(legacy_batch.id)
        write_safety._assert_same_tree(ctx, migrated)
        assert migrated.tree is not None
        assert migrated.tree.account_id == user_label(owner)
        assert migrated.tenant == tenant_label(resolved.tenant_id)
        assert migrated.authenticated_actor == "alice"


@pytest.mark.anyio
async def test_migration_uses_derived_paths_and_is_runtime_searchable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GRAMPS_MCP_CONFIG", str(tmp_path / "missing.env"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("GRAMPS_API_URL", "https://gramps.example.com")
    monkeypatch.setenv("GRAMPS_USERNAME", "legacy-user")
    monkeypatch.setenv("GRAMPS_PASSWORD", "legacy-password")
    monkeypatch.setenv("GRAMPS_MCP_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("GRAMPS_MCP_TREE_ID", "tree1")
    monkeypatch.setenv("GRAMPS_MCP_JOURNAL_DIR", str(tmp_path / "journal"))
    monkeypatch.setenv("GRAMPS_MCP_REVIEW_DIR", str(tmp_path / "reviews"))
    monkeypatch.setenv("GRAMPS_MCP_DIFF_DIR", str(tmp_path / "diffs"))
    monkeypatch.delenv("GRAMPS_MCP_SEMANTIC_INDEX_PATH", raising=False)
    monkeypatch.delenv("GRAMPS_MCP_MONITOR_DB", raising=False)
    monkeypatch.delenv("GRAMPS_MCP_DOWNLOAD_DIR", raising=False)
    monkeypatch.delenv("GRAMPS_MCP_AUDIT_LOG", raising=False)

    settings = load_settings()
    # load_settings derives account/tree-qualified names; migration must
    # select these sources and map them to the fixed tenant runtime names.
    assert settings.semantic_index_path.name.startswith("semantic-")
    assert settings.monitor_db_path.name.startswith("monitor-")
    semantic_source = settings.semantic_index_path
    monitor_source = settings.monitor_db_path

    store = SemanticStore(semantic_source)
    with store.connect(write=True) as connection:
        SemanticStore.initialize(connection)
        SemanticStore.set_meta(connection, "tree_id", "tree1")
        SemanticStore.set_meta(
            connection, "source_api_url", "https://gramps.example.com"
        )
        SemanticStore.set_meta(connection, "account_id", "legacy-account")
        SemanticStore.set_meta(connection, "tree_identity_source", "api")
        SemanticStore.set_meta(connection, "tree_identity_verified", "1")
        SemanticStore.insert_document(
            connection,
            {
                "object_type": "person",
                "handle": "p1",
                "gramps_id": "I1",
                "title": "Alice Example",
                "body": "Alice Example was born in Boston.",
                "content_hash": "legacy-hash",
                "private": False,
                "citations": {"count": 0, "items": []},
                "extra": {},
                "updated_at": 1.0,
            },
        )
    MonitorStore(monitor_source).initialize("tree1")
    legacy_batch = WriteBatch(
        id=new_batch_id(),
        tool="gramps_create_person",
        actor="local",
        tree=TreeIdentity(
            api_url=settings.api_url,
            account_id="legacy-account",
            tree_id="tree1",
            tree_identity_verified=True,
        ),
    )
    WriteJournalStore(settings.journal_dir).create_batch(legacy_batch)

    owner = UserId("https://idp.example.com", "alice")
    plan = plan_migration(settings, owner=owner, tree="tree1")
    semantic_items = [item for item in plan.items if item.kind == "semantic"]
    monitor_items = [item for item in plan.items if item.kind == "monitor"]
    assert [item.source for item in semantic_items] == [semantic_source]
    assert [item.target for item in semantic_items] == [
        plan.paths.semantic_index_path
    ]
    assert [item.source for item in monitor_items] == [monitor_source]
    assert [item.target for item in monitor_items] == [
        plan.paths.monitor_db_path
    ]
    assert plan.paths.semantic_index_path.name == "semantic.sqlite3"
    assert plan.paths.monitor_db_path.name == "monitor.sqlite3"

    report = migrate_legacy_data(
        settings,
        owner=owner,
        tree="tree1",
        dry_run=False,
        consent=True,
    )
    assert report.ok is True, report.errors

    # Prove the migrated index is usable through the tenant runtime, not
    # merely that bytes were copied.
    ctx, resolved = make_scope(settings, "alice", tree="tree1")
    with resolved_context_scope(resolved):
        payload = await gramps_semantic_search(
            ctx, "alice", mode="lexical"
        )
    assert payload["count"] == 1
    assert payload["results"][0]["handle"] == "p1"
    assert payload["tree_id"] == "tree1"
    assert payload["account_id"] == user_label(owner)


def test_migration_is_dry_run_first_and_consent_bound(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    settings.journal_dir.mkdir(parents=True)
    (settings.journal_dir / "batch.json").write_text('{"id": "wb_1"}')
    settings.review_dir.mkdir(parents=True)
    (settings.review_dir / "prop_1.json").write_text("{}")

    plan = plan_migration(settings, owner="local", tree="tree1")
    assert plan.items
    assert all(
        item.target.is_relative_to(plan.paths.root) for item in plan.items
    )
    assert not plan.paths.root.exists()

    dry = migrate_legacy_data(
        settings, owner="local", tree="tree1", dry_run=True
    )
    assert dry.dry_run is True
    assert dry.applied is False
    assert not plan.paths.root.exists()

    with pytest.raises(MigrationConsentError):
        migrate_legacy_data(
            settings,
            owner="local",
            tree="tree1",
            dry_run=False,
            consent=False,
        )

    report = migrate_legacy_data(
        settings,
        owner="local",
        tree="tree1",
        dry_run=False,
        consent=True,
    )
    assert report.ok is True
    assert report.applied is True
    assert report.backup_path is not None
    assert report.backup_path.is_file()
    assert report.report_path is not None
    assert report.report_path.is_file()
    payload = json.loads(report.report_path.read_text())
    assert payload["shared"] is False
    assert payload["owner"] == {"issuer": "local", "subject": "local"}
    assert all(item["integrity_ok"] for item in payload["items"])
    # Copy, never move/claim: the legacy source remains in place.
    assert (settings.journal_dir / "batch.json").is_file()
    assert (plan.paths.journal_dir / "batch.json").is_file()

def _resource_server() -> MCPServer:
    server = MCPServer("tenant-isolation-test")
    register_resources(
        server,
        toolsets=frozenset({"all"}),
        state={"identity_mode": "per-user"},
    )
    return server


async def _read_resource_text(
    server: MCPServer, ctx: Any, uri: str
) -> str:
    resource_ctx = Context(
        request_context=cast(
            Any,
            SimpleNamespace(
                lifespan_context=ctx.request_context.lifespan_context
            ),
        ),
        mcp_server=server,
    )
    contents = await server.read_resource(uri, context=resource_ctx)
    return "".join(
        content if isinstance(content, str) else ""
        for content in (getattr(item, "content", "") for item in contents)
    )


@pytest.mark.anyio
async def test_tool_and_resource_isolation_per_user(tmp_path: Path) -> None:
    settings = make_settings(
        tmp_path,
        audit_log=tmp_path / "audit.log",
        privacy_audit_log=tmp_path / "privacy-audit.log",
        download_dir=tmp_path / "downloads",
    )
    ctx_a, resolved_a = make_scope(settings, "alice")
    ctx_b, resolved_b = make_scope(settings, "bob")
    resolved_a = replace(resolved_a, client=FakeWriteClient())
    resolved_b = replace(resolved_b, client=FakeWriteClient())
    server = _resource_server()
    person = {
        "primary_name": {
            "first_name": "Test",
            "surname_list": [{"surname": "User"}],
        }
    }
    with resolved_context_scope(resolved_a):
        proposal_a = await review.gramps_propose_create(
            ctx_a, "person", person
        )
        subscription = await gramps_create_change_subscription(
            ctx_a, name="alice-sub", start="beginning"
        )
        now = datetime.now(timezone.utc).isoformat()
        session = DiffSession(
            id=new_diff_id(),
            status="open",
            created_at=now,
            updated_at=now,
            created_by="alice",
            source={"kind": "gedcom", "label": "alice.ged"},
            base={"tree_id": "tree1"},
            options=DiffOptions().to_dict(),
            stats={},
            revision=1,
        )
        DiffStore(tenant_stores(ctx_a).diff.root).create(
            session,
            changes=[],
            conflicts=[],
            incoming=TreeSnapshot(),
            current=TreeSnapshot(),
        )
        audit.record(ctx_a, "test_tool", {"handle": "a"}, "ok")
    with resolved_context_scope(resolved_b):
        proposal_b = await review.gramps_propose_create(
            ctx_b, "person", person
        )
        subscriptions_b = await gramps_list_change_subscriptions(ctx_b)
        assert subscriptions_b["count"] == 0
        subscription_b = await gramps_create_change_subscription(
            ctx_b, name="bob-secret", start="beginning"
        )
        with pytest.raises(Exception):
            await gramps_get_change_subscription(
                ctx_b, subscription["subscription"]["id"]
            )
        proposals_b = await review.gramps_list_proposals(
            ctx_b, status="all"
        )
        assert [item["id"] for item in proposals_b["items"]] == [
            proposal_b["proposal"]["id"]
        ]
        diffs_b = await diff_tools.gramps_list_diff_sessions(ctx_b)
        assert diffs_b["total"] == 0
        audit.record(ctx_b, "test_tool", {"handle": "b"}, "ok")
    with resolved_context_scope(resolved_a):
        proposals_a = await review.gramps_list_proposals(
            ctx_a, status="all"
        )
        assert [item["id"] for item in proposals_a["items"]] == [
            proposal_a["proposal"]["id"]
        ]
        diffs_a = await diff_tools.gramps_list_diff_sessions(ctx_a)
        assert diffs_a["total"] == 1
        subscriptions_a = await gramps_list_change_subscriptions(ctx_a)
        assert subscriptions_a["count"] == 1

        review_text = await _read_resource_text(
            server, ctx_a, "gramps://review-queue/all"
        )
        assert proposal_a["proposal"]["id"] in review_text
        assert proposal_b["proposal"]["id"] not in review_text
        diff_text = await _read_resource_text(
            server, ctx_a, "gramps://diff-sessions/all"
        )
        assert session.id in diff_text
        changes_text = await _read_resource_text(
            server, ctx_a, "gramps://changes"
        )
        assert "monitoring_disabled" in changes_text
        change_item = await _read_resource_text(
            server,
            ctx_a,
            f"gramps://changes/{subscription_b['subscription']['id']}",
        )
        assert "not_found" in change_item
        assert "bob-secret" not in change_item

        temp_a = temp_directory(ctx_a)
        download_a = download_directory(ctx_a)
        audit_a = audit_log_path(ctx_a)
        privacy_audit_a = privacy_audit_log_path(ctx_a)
        assert temp_a is not None
        assert temp_a.is_relative_to(resolved_a.paths.root)
        assert privacy_audit_a is not None
        assert privacy_audit_a.is_relative_to(resolved_a.paths.root)
    with resolved_context_scope(resolved_b):
        review_text_b = await _read_resource_text(
            server, ctx_b, "gramps://review-queue/all"
        )
        assert proposal_b["proposal"]["id"] in review_text_b
        assert proposal_a["proposal"]["id"] not in review_text_b
        diff_text_b = await _read_resource_text(
            server, ctx_b, "gramps://diff-sessions/all"
        )
        assert session.id not in diff_text_b
        change_item_b = await _read_resource_text(
            server,
            ctx_b,
            f"gramps://changes/{subscription['subscription']['id']}",
        )
        assert "not_found" in change_item_b
        assert "alice-sub" not in change_item_b
        temp_b = temp_directory(ctx_b)
        download_b = download_directory(ctx_b)
        audit_b = audit_log_path(ctx_b)
        privacy_audit_b = privacy_audit_log_path(ctx_b)
        assert temp_b is not None
        assert temp_b.is_relative_to(resolved_b.paths.root)
        assert temp_a != temp_b
        assert download_a != download_b
        assert privacy_audit_b is not None
        assert privacy_audit_b.is_relative_to(resolved_b.paths.root)
        assert privacy_audit_a != privacy_audit_b

    assert audit_a is not None and audit_b is not None
    assert audit_a != audit_b
    event_a = json.loads(audit_a.read_text().strip())
    event_b = json.loads(audit_b.read_text().strip())
    assert event_a["authenticated_actor"] == "alice"
    assert event_a["tenant"] == "https://gramps.example.com#tree1"
    assert event_b["authenticated_actor"] == "bob"
    assert event_b["tenant"] == "https://gramps.example.com#tree1"


@pytest.mark.anyio
async def test_review_read_and_comment_are_private_per_user(
    tmp_path: Path,
) -> None:
    settings = make_settings(tmp_path)
    ctx_a, resolved_a = make_scope(settings, "alice")
    ctx_b, resolved_b = make_scope(settings, "bob")
    person = {
        "primary_name": {
            "first_name": "Private",
            "surname_list": [{"surname": "Proposal"}],
        }
    }
    with resolved_context_scope(resolved_a):
        created = await review.gramps_propose_create(ctx_a, "person", person)
    proposal_id = created["proposal"]["id"]

    with resolved_context_scope(resolved_b):
        with pytest.raises(ToolError):
            await review.gramps_get_proposal(ctx_b, proposal_id)
        with pytest.raises(ToolError):
            await review.gramps_comment_proposal(
                ctx_b, proposal_id, "cross-user comment"
            )
        listed = await review.gramps_list_proposals(ctx_b, status="all")
        assert listed["total"] == 0

    with resolved_context_scope(resolved_a):
        detail = await review.gramps_get_proposal(ctx_a, proposal_id)
        assert detail["comments"] == []


def test_local_legacy_review_diff_journal_fixtures_remain_readable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("GRAMPS_MCP_JOURNAL_DIR", raising=False)
    settings = make_settings(tmp_path)
    now = datetime.now(timezone.utc).isoformat()
    proposal = Proposal(
        id=new_proposal_id(),
        operation="create",
        status="pending",
        object_type="person",
        title="Legacy proposal",
        created_at=now,
        updated_at=now,
        created_by="local",
    )
    ReviewStore(settings.review_dir).create(proposal)
    session = DiffSession(
        id=new_diff_id(),
        status="open",
        created_at=now,
        updated_at=now,
        created_by="local",
        source={"kind": "gedcom", "label": "legacy.ged"},
        base={"tree_id": "tree1"},
        options=DiffOptions().to_dict(),
        stats={},
        revision=1,
    )
    DiffStore(settings.diff_dir).create(
        session,
        changes=[],
        conflicts=[],
        incoming=TreeSnapshot(),
        current=TreeSnapshot(),
    )
    batch = WriteBatch(
        id=new_batch_id(),
        tool="gramps_create_person",
        actor="local",
        tree=TreeIdentity(
            api_url=settings.api_url,
            account_id="legacy",
            tree_id="tree1",
            tree_identity_verified=True,
        ),
    )
    WriteJournalStore(settings.journal_dir).create_batch(batch)

    ctx = SimpleNamespace(
        request_context=SimpleNamespace(
            lifespan_context={
                "settings": settings,
                "client": FakeWriteClient(),
                "server_config": {},
            }
        )
    )
    assert review._store(ctx).get(proposal.id) is not None
    assert diff_tools._store(ctx).get(session.id) is not None
    assert write_safety._store(ctx).load_batch(batch.id).id == batch.id


def test_local_legacy_v1_review_hash_fixture_remains_readable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pre-v2 proposal hash and unknown additive fields still load."""

    monkeypatch.delenv("GRAMPS_MCP_JOURNAL_DIR", raising=False)
    settings = make_settings(tmp_path)
    now = datetime.now(timezone.utc).isoformat()
    proposal = Proposal(
        id=new_proposal_id(),
        operation="create",
        status="pending",
        object_type="person",
        title="Legacy v1 proposal",
        created_at=now,
        updated_at=now,
        created_by="local",
    )
    legacy_payload = proposal.legacy_hash_payload()
    digest = hashlib.sha256(
        json.dumps(
            legacy_payload, sort_keys=True, separators=(",", ":")
        ).encode()
    ).hexdigest()
    payload = proposal.model_dump(mode="json")
    payload["content_hash"] = f"sha256:{digest}"
    # Schema-additive readers must ignore fields they do not know.
    payload["future_optional_field"] = {"ignored": True}
    settings.review_dir.mkdir(parents=True, exist_ok=True)
    (settings.review_dir / f"{proposal.id}.json").write_text(
        json.dumps(payload)
    )

    ctx = SimpleNamespace(
        request_context=SimpleNamespace(
            lifespan_context={
                "settings": settings,
                "client": FakeWriteClient(),
                "server_config": {},
            }
        )
    )
    loaded = review._store(ctx).get(proposal.id)
    assert loaded is not None
    assert loaded.integrity_ok() is True
    assert loaded.title == "Legacy v1 proposal"

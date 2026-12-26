"""Cross-tenant isolation security tests.

These tests exercise the same tenant/user model as the WS2 regression suite
from a security-consolidation angle: disjoint stores, fail-closed accessors,
and non-disclosure of another scope's identifiers.  They are hermetic.
"""

from __future__ import annotations

import base64
import os
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from gramps_mcp.client import GrampsApiError
from gramps_mcp.config import IdentityConfig, Settings
from gramps_mcp.extras_read import _download
from gramps_mcp.identity import (
    MissingResolvedContextError,
    Principal,
    ResolvedContext,
    TenantContext,
    TenantId,
    TenantPaths,
    UserId,
    resolved_context_scope,
)
from gramps_mcp.monitoring import gramps_get_change_subscription
from gramps_mcp.resources import register_resources
from gramps_mcp.review import gramps_get_proposal, gramps_propose_create
from gramps_mcp.server import build_server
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
    tenant_cache_key,
    tenant_stores,
)
from gramps_mcp.write_journal import WriteBatch, new_batch_id


def _settings(tmp_path: Path, **overrides: Any) -> Settings:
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
        # G0/WS6 private-store isolation; WS7 shared behavior is covered by
        # the collaboration suite.
        collaboration_backend="file",
    )
    values.update(overrides)
    return Settings(**values)


def _scope(
    settings: Settings,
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


def test_tenant_roots_and_cache_keys_are_disjoint_and_rotation_stable(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path)
    _ctx_a, alice = _scope(settings, "alice", tree="tree1", version=1)
    _ctx_b, bob = _scope(settings, "bob", tree="tree1", version=1)
    _ctx_a_rotated, alice_rotated = _scope(
        settings, "alice", tree="tree1", version=2
    )
    _ctx_a_tree2, alice_tree2 = _scope(
        settings, "alice", tree="tree2", version=1
    )

    assert len({alice.paths.root, bob.paths.root, alice_tree2.paths.root}) == 3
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
        assert getattr(alice.paths, name) != getattr(bob.paths, name), name

    key_alice = tenant_cache_key(
        "per-user", alice.tenant_id, alice.user_id, alice.paths
    )
    key_alice_rotated = tenant_cache_key(
        "per-user",
        alice_rotated.tenant_id,
        alice_rotated.user_id,
        alice_rotated.paths,
    )
    key_bob = tenant_cache_key(
        "per-user", bob.tenant_id, bob.user_id, bob.paths
    )
    key_tree2 = tenant_cache_key(
        "per-user",
        alice_tree2.tenant_id,
        alice_tree2.user_id,
        alice_tree2.paths,
    )
    assert key_alice == key_alice_rotated
    assert len({key_alice, key_bob, key_tree2}) == 3


@pytest.mark.anyio
async def test_download_does_not_fall_back_to_global_directory(
    tmp_path: Path,
) -> None:
    """A confined tenant download failure must not write globally."""

    if os.name == "nt":
        pytest.skip("symlink semantics require POSIX")
    global_dir = tmp_path / "global-downloads"
    global_dir.mkdir()
    settings = _settings(tmp_path, download_dir=global_dir)
    base = settings.data_dir
    base.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (base / "tenants").symlink_to(outside, target_is_directory=True)
    ctx, resolved = _scope(settings, "alice")

    class _Client:
        async def get_response(
            self, path: str, params: dict[str, Any] | None = None
        ) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"Content-Type": "application/octet-stream"},
                content=b"tenant-secret",
            )

    resolved = replace(resolved, client=_Client())
    with resolved_context_scope(resolved):
        with pytest.raises(ValueError):
            await _download(
                ctx,
                "/api/media/private/file",
                filename="private.bin",
            )

    assert list(global_dir.iterdir()) == []
    assert list(outside.rglob("*")) == []


@pytest.mark.anyio
async def test_download_without_global_setting_returns_inline_content(
    tmp_path: Path,
) -> None:
    """An unset global download dir must preserve the inline payload."""

    settings = _settings(tmp_path)
    assert settings.download_dir is None
    ctx, resolved = _scope(settings, "alice")

    class _Client:
        async def get_response(
            self, path: str, params: dict[str, Any] | None = None
        ) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"Content-Type": "application/octet-stream"},
                content=b"tenant-secret",
            )

    resolved = replace(resolved, client=_Client())
    with resolved_context_scope(resolved):
        result = await _download(
            ctx,
            "/api/media/private/file",
            filename="private.bin",
        )

    assert result["encoding"] == "base64"
    assert result["content"] == base64.b64encode(b"tenant-secret").decode(
        "ascii"
    )
    assert "saved_to" not in result
    tenant_download = resolved.paths.download_dir
    assert tenant_download is not None
    assert not tenant_download.exists()


def test_every_private_store_fails_closed_without_resolved_context(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path)
    ctx = SimpleNamespace(
        request_context=SimpleNamespace(
            lifespan_context={
                "settings": settings,
                "client": object(),
                "identity_mode": "per-user",
                "server_config": {},
            }
        )
    )
    accessors = (
        tenant_stores,
        journal_store,
        review_store,
        diff_store,
        monitor_store,
        semantic_index_path,
        temp_directory,
        download_directory,
        audit_log_path,
        privacy_audit_log_path,
    )
    for accessor in accessors:
        with pytest.raises(MissingResolvedContextError):
            accessor(ctx)


@pytest.mark.anyio
async def test_cross_user_journal_and_review_ids_are_not_readable(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path)
    ctx_a, alice = _scope(settings, "alice")
    ctx_b, bob = _scope(settings, "bob")
    person = {
        "primary_name": {
            "first_name": "Private",
            "surname_list": [{"surname": "Person"}],
        }
    }

    with resolved_context_scope(alice):
        created = await gramps_propose_create(ctx_a, "person", person)
        proposal_id = created["proposal"]["id"]
        batch = WriteBatch(
            id=new_batch_id(),
            tool="gramps_create_person",
            actor="alice",
            tenant="https://gramps.example.com#tree1",
            authenticated_actor="alice",
            tree={
                "api_url": "https://gramps.example.com",
                "account_id": "alice-account",
                "tree_id": "tree1",
                "tree_identity_verified": True,
            },
        )
        journal_store(ctx_a).create_batch(batch)

    with resolved_context_scope(bob):
        assert review_store(ctx_b).get(proposal_id) is None
        with pytest.raises(Exception):
            await gramps_get_proposal(ctx_b, proposal_id)
        with pytest.raises(Exception):
            journal_store(ctx_b).load_batch(batch.id)


@pytest.mark.anyio
async def test_cross_user_change_subscription_id_is_not_disclosed(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path)
    ctx_a, alice = _scope(settings, "alice")
    ctx_b, bob = _scope(settings, "bob")

    with resolved_context_scope(alice):
        store_a = monitor_store(ctx_a)
        store_a.initialize("tree1")
        record = store_a.create_subscription(
            name="alice-private-subscription",
            filter_json="{}",
        )
        subscription_id = record["id"]

    with resolved_context_scope(bob):
        store_b = monitor_store(ctx_b)
        store_b.initialize("tree1")
        assert store_b.get_subscription(subscription_id) is None
        with pytest.raises(Exception):
            await gramps_get_change_subscription(ctx_b, subscription_id)

        server = MCPServer("tenant-isolation-security")
        register_resources(
            server,
            toolsets=frozenset({"all"}),
            state={"identity_mode": "per-user"},
        )
        resource_ctx = Context(
            request_context=cast(
                Any,
                SimpleNamespace(
                    lifespan_context=ctx_b.request_context.lifespan_context
                ),
            ),
            mcp_server=server,
        )
        contents = await server.read_resource(
            f"gramps://changes/{subscription_id}", context=resource_ctx
        )
        text = "".join(
            content if isinstance(content, str) else ""
            for content in (
                getattr(item, "content", "") for item in contents
            )
        )
        assert "not_found" in text
        assert subscription_id not in text
        assert "alice-private-subscription" not in text

class _BackupClient:
    """Per-user Gramps double that only knows its owner's backup IDs."""

    def __init__(self, backups: dict[str, bytes]) -> None:
        self.backups = backups
        self.requests: list[str] = []

    async def get_json(self, path: str, **kwargs: Any) -> Any:
        self.requests.append(path)
        return [{"id": name} for name in self.backups]

    async def get_response(self, path: str, **kwargs: Any) -> httpx.Response:
        self.requests.append(path)
        backup_id = path.rsplit("/", 1)[-1]
        if backup_id not in self.backups:
            raise GrampsApiError("backup not found", status_code=404)
        return httpx.Response(
            200,
            content=self.backups[backup_id],
            headers={"Content-Type": "application/octet-stream"},
        )


def _admin_server(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> MCPServer:
    monkeypatch.setenv("GRAMPS_MCP_CONFIG", str(tmp_path / "missing.env"))
    monkeypatch.setenv(
        "GRAMPS_MCP_HTTP_INTROSPECTION_URL",
        "https://idp.example.com/introspect",
    )
    monkeypatch.setenv(
        "GRAMPS_MCP_HTTP_ISSUER_URL", "https://idp.example.com"
    )
    monkeypatch.setenv(
        "GRAMPS_MCP_HTTP_RESOURCE_URL", "https://mcp.example.com"
    )
    monkeypatch.setenv("GRAMPS_MCP_HTTP_INTROSPECTION_AUTH_METHOD", "none")
    monkeypatch.setenv("GRAMPS_MCP_HTTP_REQUIRE_SUBJECT", "true")
    return build_server(
        enable_writes=True,
        enable_admin=True,
        toolsets=frozenset({"admin"}),
        identity=IdentityConfig(mode="per-user", tree_id="tree1"),
        serving=False,
    )


def _tool_context(server: MCPServer, ctx: Any) -> Context:
    return Context(
        request_context=cast(
            Any,
            SimpleNamespace(
                lifespan_context=ctx.request_context.lifespan_context
            ),
        ),
        mcp_server=server,
    )


@pytest.mark.anyio
async def test_admin_tools_stay_within_the_callers_tenant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`GRAMPS_MCP_ENABLE_ADMIN` must not bypass per-user client/store scope."""

    server = _admin_server(monkeypatch, tmp_path)
    settings = _settings(tmp_path, download_dir=tmp_path / "downloads")
    ctx_a, alice = _scope(settings, "alice")
    ctx_b, bob = _scope(settings, "bob")
    alice = replace(
        alice, client=_BackupClient({"backup-a": b"alice-data"})
    )
    bob = replace(bob, client=_BackupClient({"backup-b": b"bob-data"}))

    with resolved_context_scope(alice):
        listed_a = cast(
            Any,
            await server.call_tool(
                "gramps_list_backups",
                {},
                context=_tool_context(server, ctx_a),
            ),
        )
        assert listed_a.is_error is False
        assert listed_a.structured_content == {
            "backups": [{"id": "backup-a"}]
        }

        # Alice's admin tool uses Alice's client. Bob's client is untouched,
        # and Bob's backup ID is not readable through Alice's credentials.
        with pytest.raises(ToolError, match="backup not found"):
            await server.call_tool(
                "gramps_download_backup",
                {"backup_id": "backup-b"},
                context=_tool_context(server, ctx_a),
            )
        assert "/api/backups/backup-b" in alice.client.requests
        assert bob.client.requests == []

        own_a = cast(
            Any,
            await server.call_tool(
                "gramps_download_backup",
                {"backup_id": "backup-a"},
                context=_tool_context(server, ctx_a),
            ),
        )
        assert own_a.is_error is False
        saved_a = Path(own_a.structured_content["saved_to"])
        assert saved_a.is_relative_to(alice.paths.download_dir)
        assert saved_a.read_bytes() == b"alice-data"

    with resolved_context_scope(bob):
        listed_b = cast(
            Any,
            await server.call_tool(
                "gramps_list_backups",
                {},
                context=_tool_context(server, ctx_b),
            ),
        )
        assert listed_b.is_error is False
        assert listed_b.structured_content == {
            "backups": [{"id": "backup-b"}]
        }
        own_b = cast(
            Any,
            await server.call_tool(
                "gramps_download_backup",
                {"backup_id": "backup-b"},
                context=_tool_context(server, ctx_b),
            ),
        )
        assert own_b.is_error is False
        saved_b = Path(own_b.structured_content["saved_to"])
        assert saved_b.is_relative_to(bob.paths.download_dir)
        assert saved_b != saved_a
        assert saved_b.read_bytes() == b"bob-data"

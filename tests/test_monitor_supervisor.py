"""WS2b per-tenant background monitor supervisor tests.

These tests exercise the supervisor with real monitor stores, the real
``TenantSubscriptionBus``, and fake pooled clients/credentials.  They cover
per-user isolation, scoped delivery, lifecycle cleanup, revocation, token
refresh, and the local-mode delete regression.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from urllib.parse import parse_qs

import httpx
import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from gramps_mcp.config import IdentityConfig, Settings
from gramps_mcp.identity import (
    CredentialRecord,
    IdentityResolutionError,
    Principal,
    ResolvedContext,
    TenantContext,
    TenantId,
    TenantPaths,
    UserId,
    resolved_context_scope,
)
from gramps_mcp.monitor_store import MonitorStore
from gramps_mcp.monitor_supervisor import MonitorSupervisor
from gramps_mcp.monitoring import (
    ChangeMonitor,
    SubscriptionFilter,
    gramps_create_change_subscription,
    gramps_delete_change_subscription,
    gramps_update_change_subscription,
    make_context,
)
from gramps_mcp.notifications import (
    NotificationScope,
    TenantSubscriptionBus,
)
from gramps_mcp.resources import register_resources
from gramps_mcp.tenancy import TenantStoreFactory
from support.fake_gramps import api_url, serve_http
from support.protocol import serve_app

ISSUER = "https://idp.example.com"
API = "https://gramps.example.com"


class FakeClient:
    """Minimal Gramps client double used by monitor polls."""

    def __init__(
        self,
        label: str,
        transactions: list[dict[str, Any]] | None = None,
        *,
        tree: str = "tree1",
    ) -> None:
        self.label = label
        self.transactions = list(transactions or [])
        self.tree = tree
        self.requests: list[tuple[str, Any]] = []
        self.closed = False

    async def get_list(
        self, path: str, params: dict[str, Any] | None = None, **kwargs: Any
    ) -> dict[str, Any]:
        self.requests.append((path, params))
        if path == "/api/transactions/history/":
            after = int((params or {}).get("after_id", 0))
            items = [
                item
                for item in self.transactions
                if int(item["id"]) > after
            ]
            return {"items": items, "total": len(items)}
        if path == "/api/tasks/":
            return {"items": [], "total": 0}
        return {"items": [], "total": 0}

    async def get_json(self, path: str, **kwargs: Any) -> Any:
        self.requests.append((path, kwargs))
        if path in {"/api/trees/-", "/api/trees/"}:
            return {"uuid": self.tree}
        return {}

    async def aclose(self) -> None:
        self.closed = True


class FakeProvider:
    def __init__(self) -> None:
        self.records: dict[tuple[str, str, str], CredentialRecord] = {}

    def put(
        self,
        subject: str,
        tree: str,
        version: int,
        *,
        generation: int = 1,
    ) -> CredentialRecord:
        record = CredentialRecord(
            issuer=ISSUER,
            subject=subject,
            api_instance=API,
            username=subject,
            password="pw",
            tree_id=tree,
            version=version,
            generation=generation,
        )
        self.records[(ISSUER, subject, API)] = record
        return record

    def remove(self, subject: str) -> None:
        self.records.pop((ISSUER, subject, API), None)

    async def load(
        self, *, issuer: str, subject: str, api_instance: str
    ) -> CredentialRecord | None:
        return self.records.get((issuer, subject, api_instance))


class FakePool:
    def __init__(self) -> None:
        self.listeners: list[Any] = []
        self.floors: dict[UserId, int] = {}
        self.released: list[tuple[UserId, int]] = []

    def add_eviction_listener(self, listener: Any) -> None:
        if listener not in self.listeners:
            self.listeners.append(listener)

    def remove_eviction_listener(self, listener: Any) -> None:
        if listener in self.listeners:
            self.listeners.remove(listener)

    def version_floor(self, user_id: UserId) -> int:
        return self.floors.get(user_id, 0)

    async def evict(
        self, user_id: UserId, version: int, reason: str = "evicted"
    ) -> None:
        self.floors[user_id] = max(version, self.floors.get(user_id, 0))
        for listener in list(self.listeners):
            result = listener(user_id, self.floors[user_id], reason)
            if hasattr(result, "__await__"):
                await result


class FakeResolver:
    """Resolve a monitor's own client from the owner's credential record."""

    def __init__(self, settings: Settings, provider: FakeProvider) -> None:
        self.settings = settings
        self.provider = provider
        self.api_instance = API
        self.clients: dict[tuple[str, int, str], FakeClient] = {}
        self.calls: list[UserId] = []
        self.released: list[tuple[UserId, int]] = []

    def client_for(
        self, subject: str, version: int, tree: str = "tree1"
    ) -> FakeClient:
        return self.clients.setdefault(
            (subject, version, tree), FakeClient(f"{subject}-v{version}")
        )

    async def resolve_principal(
        self, principal: Principal
    ) -> ResolvedContext:
        self.calls.append(principal.user_id)
        record = await self.provider.load(
            issuer=principal.user_id.issuer,
            subject=principal.user_id.subject,
            api_instance=self.api_instance,
        )
        if record is None or not record.has_material:
            raise IdentityResolutionError("no credentials")
        tree = record.tree_id or "tree1"
        tenant_id = TenantId(self.api_instance, tree)
        client = self.client_for(
            principal.user_id.subject, record.version, tree
        )

        async def release() -> None:
            client.closed = True
            self.released.append((principal.user_id, record.version))

        return ResolvedContext(
            tenant=TenantContext(
                tenant_id=tenant_id,
                principal=principal,
                identity_mode="per-user",
                credential_version=record.version,
            ),
            client=client,
            paths=TenantPaths.for_scope(
                self.settings.data_dir, tenant_id, principal.user_id
            ),
            release=release,
        )


def make_settings(tmp_path: Path) -> Settings:
    return Settings(
        api_url=API,
        username="service-user",
        password="service-password",
        data_dir=tmp_path / "data",
        monitor_db_path=tmp_path / "monitor.sqlite3",
        monitor_poll_interval=0,
        monitor_retention_events=100,
    )


def make_resolved(
    settings: Settings,
    subject: str,
    *,
    tree: str = "tree1",
    version: int = 1,
) -> ResolvedContext:
    tenant_id = TenantId(API, tree)
    user_id = UserId(ISSUER, subject)
    principal = Principal(
        user_id=user_id,
        client_id="client",
        auth_method="introspection",
    )
    return ResolvedContext(
        tenant=TenantContext(
            tenant_id=tenant_id,
            principal=principal,
            identity_mode="per-user",
            credential_version=version,
        ),
        client=FakeClient(f"request-{subject}"),
        paths=TenantPaths.for_scope(settings.data_dir, tenant_id, user_id),
    )


def build_supervisor(
    tmp_path: Path,
    provider: FakeProvider,
    *,
    enabled: bool = True,
    max_monitors: int = 256,
) -> tuple[
    MonitorSupervisor, Settings, FakeResolver, FakePool, TenantSubscriptionBus
]:
    settings = make_settings(tmp_path)
    pool = FakePool()
    resolver = FakeResolver(settings, provider)
    bus = TenantSubscriptionBus(mode="per-user")
    supervisor = MonitorSupervisor(
        settings=settings,
        identity=IdentityConfig(mode="per-user", tree_id="tree1"),
        resolver=resolver,
        pool=pool,
        bus=bus,
        credential_provider=provider,
        enabled=enabled,
        max_monitors=max_monitors,
    )
    return supervisor, settings, resolver, pool, bus


def seed_subscription(
    resolved: ResolvedContext,
    name: str,
    *,
    enabled: bool = True,
    webhook: bool = False,
) -> tuple[MonitorStore, dict[str, Any]]:
    store = MonitorStore(resolved.paths.monitor_db_path)
    store.initialize(resolved.tenant_id.tree_id)
    record = store.create_subscription(
        name=name,
        filter_json=SubscriptionFilter().model_dump_json(),
        transaction_cursor=0,
        webhook_url="https://hooks.example.com/change" if webhook else None,
        webhook_secret="secret" if webhook else None,
        enabled=enabled,
    )
    return store, record


def transaction(transaction_id: int, handle: str, user: str) -> dict[str, Any]:
    return {
        "id": transaction_id,
        "user": user,
        "timestamp": 1_700_000_000 + transaction_id,
        "changes": [
            {
                "_class": "Person",
                "handle": handle,
                "type": "add",
                "new": {
                    "_class": "Person",
                    "handle": handle,
                    "private": False,
                    "primary_name": {
                        "first_name": handle,
                        "surname_list": [],
                    },
                },
            }
        ],
    }


async def wait_for(predicate: Any, timeout: float = 1.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    assert predicate()


def resource_text(contents: Any) -> str:
    if hasattr(contents, "contents"):
        contents = contents.contents
    return "".join(
        getattr(item, "text", getattr(item, "content", ""))
        for item in contents
    )


@pytest.mark.anyio
async def test_two_users_have_independent_monitors_stores_events_and_deliveries(
    tmp_path: Path,
) -> None:
    provider = FakeProvider()
    provider.put("alice", "tree1", 1)
    provider.put("bob", "tree1", 1)
    supervisor, settings, resolver, _pool, _bus = build_supervisor(
        tmp_path, provider
    )
    await supervisor.start()
    alice = make_resolved(settings, "alice")
    bob = make_resolved(settings, "bob")
    store_a, sub_a = seed_subscription(alice, "alice-sub", webhook=True)
    store_b, sub_b = seed_subscription(bob, "bob-sub", webhook=True)
    resolver.clients[("alice", 1, "tree1")] = FakeClient(
        "alice-client", [transaction(1, "pa", "alice")]
    )
    resolver.clients[("bob", 1, "tree1")] = FakeClient(
        "bob-client", [transaction(2, "pb", "bob")]
    )

    monitor_a = await supervisor.ensure_for_resolved(alice)
    monitor_b = await supervisor.ensure_for_resolved(bob)
    assert monitor_a is not None and monitor_b is not None
    assert monitor_a.gramps is resolver.clients[("alice", 1, "tree1")]
    assert monitor_b.gramps is resolver.clients[("bob", 1, "tree1")]
    assert monitor_a.gramps is not monitor_b.gramps
    assert monitor_a.store is not None and monitor_b.store is not None
    assert monitor_a.store.path == alice.paths.monitor_db_path
    assert monitor_b.store.path == bob.paths.monitor_db_path
    assert monitor_a.store.path != monitor_b.store.path

    await monitor_a.poll_once()
    await monitor_b.poll_once()

    events_a = store_a.read_events(sub_a["id"])
    events_b = store_b.read_events(sub_b["id"])
    assert events_a["count"] == 1
    assert events_b["count"] == 1
    assert events_a["events"][0]["object"]["handle"] == "pa"
    assert events_b["events"][0]["object"]["handle"] == "pb"
    assert store_a.get_subscription(sub_b["id"]) is None
    assert store_b.get_subscription(sub_a["id"]) is None

    deliveries_a = store_a.list_deliveries(subscription_id=sub_a["id"])
    deliveries_b = store_b.list_deliveries(subscription_id=sub_b["id"])
    assert len(deliveries_a) == 1
    assert len(deliveries_b) == 1
    assert deliveries_a[0]["subscription_id"] == sub_a["id"]
    assert deliveries_b[0]["subscription_id"] == sub_b["id"]
    assert store_a.list_deliveries(subscription_id=sub_b["id"]) == []
    assert store_b.list_deliveries(subscription_id=sub_a["id"]) == []
    await supervisor.aclose()


@pytest.mark.anyio
async def test_monitor_events_do_not_cross_users_or_trees_and_resources_are_scoped(
    tmp_path: Path,
) -> None:
    provider = FakeProvider()
    provider.put("alice", "tree1", 1)
    provider.put("bob", "tree1", 1)
    provider.put("carol", "tree2", 1)
    supervisor, settings, resolver, _pool, bus = build_supervisor(
        tmp_path, provider
    )
    await supervisor.start()
    alice = make_resolved(settings, "alice", tree="tree1")
    bob = make_resolved(settings, "bob", tree="tree1")
    carol = make_resolved(settings, "carol", tree="tree2")
    _store_a, sub_a = seed_subscription(alice, "alice-sub")
    _store_b, sub_b = seed_subscription(bob, "bob-sub")
    _store_c, sub_c = seed_subscription(carol, "carol-sub")
    resolver.clients[("alice", 1, "tree1")] = FakeClient(
        "alice-client", [transaction(1, "pa", "alice")]
    )
    resolver.clients[("bob", 1, "tree1")] = FakeClient(
        "bob-client", [transaction(2, "pb", "bob")]
    )
    resolver.clients[("carol", 1, "tree2")] = FakeClient(
        "carol-client", [transaction(3, "pc", "carol")]
    )
    monitor_a = await supervisor.ensure_for_resolved(alice)
    monitor_b = await supervisor.ensure_for_resolved(bob)
    monitor_c = await supervisor.ensure_for_resolved(carol)
    assert monitor_a is not None
    assert monitor_b is not None
    assert monitor_c is not None

    seen_a: list[Any] = []
    seen_b: list[Any] = []
    seen_c: list[Any] = []
    with resolved_context_scope(alice):
        unsub_a = bus.subscribe(seen_a.append)
    with resolved_context_scope(bob):
        unsub_b = bus.subscribe(seen_b.append)
    with resolved_context_scope(carol):
        unsub_c = bus.subscribe(seen_c.append)
    try:
        await monitor_a.poll_once()
        await asyncio.sleep(0.05)
        assert [event.uri for event in seen_a] == [
            f"gramps://changes/{sub_a['id']}"
        ]
        assert seen_b == []
        assert seen_c == []

        await monitor_b.poll_once()
        await asyncio.sleep(0.05)
        assert [event.uri for event in seen_b] == [
            f"gramps://changes/{sub_b['id']}"
        ]
        assert len(seen_a) == 1
        assert seen_c == []
    finally:
        unsub_a()
        unsub_b()
        unsub_c()

    state = {
        "identity_mode": "per-user",
        "settings": settings,
        "monitor_supervisor": supervisor,
        "tenant_store_factory": TenantStoreFactory(settings),
        "server_config": {"toolsets": ["monitor"]},
    }
    server = MCPServer("ws2b-resource-test")
    register_resources(
        server, toolsets=frozenset({"monitor"}), state=state
    )
    ctx = Context(
        request_context=cast(
            Any, SimpleNamespace(lifespan_context=state)
        ),
        mcp_server=server,
    )
    with resolved_context_scope(alice):
        contents = await server.read_resource("gramps://changes", context=ctx)
        text = resource_text(contents)
        assert "alice-sub" in text
        assert "bob-sub" not in text
        assert "carol-sub" not in text

        own = await server.read_resource(
            f"gramps://changes/{sub_a['id']}", context=ctx
        )
        own_text = resource_text(own)
        own_payload = json.loads(own_text)
        assert own_payload["events"][0]["object"]["handle"] == "pa"
        assert "pb" not in own_text

        other = await server.read_resource(
            f"gramps://changes/{sub_b['id']}", context=ctx
        )
        other_text = resource_text(other)
        assert "not_found" in other_text
        assert "bob-sub" not in other_text
    await supervisor.aclose()


@pytest.mark.anyio
async def test_eviction_and_shutdown_close_clients_and_stores(
    tmp_path: Path,
) -> None:
    provider = FakeProvider()
    provider.put("alice", "tree1", 1)
    supervisor, settings, _resolver, pool, _bus = build_supervisor(
        tmp_path, provider
    )
    await supervisor.start()
    alice = make_resolved(settings, "alice")
    seed_subscription(alice, "alice-sub")
    monitor = await supervisor.ensure_for_resolved(alice)
    assert monitor is not None
    scope = supervisor.scope_for(alice)
    entry = supervisor.get(scope)
    assert entry is not None
    client = entry.resolved.client
    store = entry.store

    await pool.evict(alice.user_id, 2, "evicted")
    assert supervisor.get(scope) is None
    assert monitor.running is False
    assert store._closed is True
    assert client.closed is True

    # A fresh monitor is also closed by supervisor shutdown.
    monitor = await supervisor.ensure_for_resolved(alice)
    assert monitor is not None
    entry = supervisor.get(scope)
    assert entry is not None
    client = entry.resolved.client
    store = entry.store
    await supervisor.aclose()
    assert supervisor.get(scope) is None
    assert monitor.running is False
    assert store._closed is True
    assert client.closed is True


@pytest.mark.anyio
async def test_revoked_owner_credential_stops_without_fallback(
    tmp_path: Path,
) -> None:
    provider = FakeProvider()
    provider.put("alice", "tree1", 1)
    supervisor, settings, resolver, _pool, _bus = build_supervisor(
        tmp_path, provider
    )
    await supervisor.start()
    alice = make_resolved(settings, "alice")
    seed_subscription(alice, "alice-sub")
    monitor = await supervisor.ensure_for_resolved(alice)
    assert monitor is not None
    scope = supervisor.scope_for(alice)
    entry = supervisor.get(scope)
    assert entry is not None
    client = entry.resolved.client
    calls_before = len(resolver.calls)

    provider.remove("alice")
    assert await supervisor.reconcile() == 1
    assert supervisor.get(scope) is None
    assert monitor.running is False
    assert client.closed is True

    result = await monitor.poll_once()
    assert result.get("stopped") is True
    assert len(resolver.calls) == calls_before


@pytest.mark.anyio
async def test_token_refresh_restarts_but_explicit_eviction_does_not(
    tmp_path: Path,
) -> None:
    provider = FakeProvider()
    provider.put("alice", "tree1", 1, generation=1)
    supervisor, settings, resolver, pool, _bus = build_supervisor(
        tmp_path, provider
    )
    await supervisor.start()
    alice = make_resolved(settings, "alice")
    seed_subscription(alice, "alice-sub")
    monitor = await supervisor.ensure_for_resolved(alice)
    assert monitor is not None
    scope = supervisor.scope_for(alice)
    old_entry = supervisor.get(scope)
    assert old_entry is not None

    provider.put("alice", "tree1", 2, generation=1)
    await pool.evict(alice.user_id, 2, "token_refresh")

    def refreshed_version() -> int | None:
        entry = supervisor.get(scope)
        return entry.credential_version if entry is not None else None

    await wait_for(lambda: refreshed_version() == 2)
    new_entry = supervisor.get(scope)
    assert new_entry is not None
    assert new_entry.monitor.running is True
    assert old_entry.monitor.running is False
    assert old_entry.store._closed is True

    provider.put("alice", "tree1", 3, generation=1)
    await pool.evict(alice.user_id, 3, "evicted")
    await asyncio.sleep(0.05)
    assert supervisor.get(scope) is None

    # A generation-changing replacement is never treated as a refresh.
    monitor = await supervisor.ensure_for_resolved(alice)
    assert monitor is not None
    provider.put("alice", "tree1", 4, generation=2)
    await pool.evict(alice.user_id, 4, "credential_replaced")
    await asyncio.sleep(0.05)
    assert supervisor.get(scope) is None
    await supervisor.aclose()


@pytest.mark.anyio
async def test_resolver_distinguishes_version_refresh_from_replacement(
    tmp_path: Path,
) -> None:
    from gramps_mcp.identity import ClientPool, IdentityResolver

    class SequenceProvider:
        def __init__(self, records: list[CredentialRecord]) -> None:
            self.records = list(records)

        async def load(
            self, *, issuer: str, subject: str, api_instance: str
        ) -> CredentialRecord:
            if len(self.records) > 1:
                return self.records.pop(0)
            return self.records[0]

    async def tree_resolver(_client: Any, _settings: Any) -> str:
        return "tree1"

    def record(version: int, generation: int) -> CredentialRecord:
        return CredentialRecord(
            issuer=ISSUER,
            subject="alice",
            api_instance=API,
            username="alice",
            password="pw",
            tree_id="tree1",
            version=version,
            generation=generation,
        )

    async def resolve_with(
        provider: SequenceProvider,
    ) -> list[str]:
        settings = make_settings(tmp_path)
        pool = ClientPool(max_clients=8)
        reasons: list[str] = []
        pool.add_eviction_listener(
            lambda _user, _version, reason: reasons.append(reason)
        )
        resolver = IdentityResolver(
            settings=settings,
            identity=IdentityConfig(mode="per-user", tree_id="tree1"),
            pool=pool,
            credential_provider=provider,
            client_factory=lambda _settings, _credentials: FakeClient("c"),
            tree_resolver=tree_resolver,
        )
        principal = Principal(
            user_id=UserId(ISSUER, "alice"),
            client_id="client",
            auth_method="introspection",
        )
        context = await resolver.resolve_principal(principal)
        assert context.tenant.credential_version == 2
        if context.release is not None:
            await context.release()
        await pool.aclose()
        return reasons

    refreshed = await resolve_with(
        SequenceProvider([record(1, 1), record(2, 1), record(2, 1)])
    )
    assert "token_refresh" in refreshed

    replaced = await resolve_with(
        SequenceProvider([record(1, 1), record(2, 2), record(2, 2)])
    )
    assert "credential_replaced" in replaced


@pytest.mark.anyio
async def test_local_delete_does_not_start_a_stopped_monitor(
    tmp_path: Path,
) -> None:
    settings = make_settings(tmp_path)
    store = MonitorStore(tmp_path / "local-monitor.sqlite3")
    store.initialize("tree1")
    subscription = store.create_subscription(
        name="disabled",
        filter_json=SubscriptionFilter().model_dump_json(),
        enabled=False,
    )
    monitor = ChangeMonitor(
        gramps=cast(Any, FakeClient("local")),
        settings=settings,
        store=store,
        tree_id="tree1",
        delivery_interval=10,
    )
    ctx = make_context(cast(Any, FakeClient("local")), settings, store=store)
    # The local lifespan monitor must be attached: the pre-WS2b delete path
    # did not reconcile, so the old unconditional ensure_started() call would
    # start this monitor even though no subscriptions remain.
    ctx.request_context.lifespan_context["monitor"] = monitor
    assert monitor.running is False

    await gramps_delete_change_subscription(ctx, subscription["id"])

    assert monitor.running is False
    assert monitor._poll_task is None
    assert monitor._delivery_task is None

class ProtocolProvider:
    """Credential provider for the real streamable-HTTP monitor flow."""

    def __init__(
        self, records: dict[tuple[str, str, str], CredentialRecord]
    ) -> None:
        self._records = records

    async def load(
        self, *, issuer: str, subject: str, api_instance: str
    ) -> CredentialRecord | None:
        return self._records.get((issuer, subject, api_instance))


def protocol_client(url: str, token: str) -> Client:
    return Client(
        streamable_http_client(
            url,
            http_client=httpx2.AsyncClient(
                headers={"Authorization": f"Bearer {token}"}
            ),
        ),
        mode="auto",
    )


async def next_event(subscription: Any, timeout: float = 1.0) -> Any:
    try:
        return await asyncio.wait_for(
            subscription.__anext__(), timeout=timeout
        )
    except (asyncio.TimeoutError, TimeoutError):
        return None


@pytest.mark.anyio
async def test_real_listen_streams_receive_only_owner_monitor_events(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A transaction observed by B's monitor reaches only B's stream.

    Listeners A and B share a tree; C is on another tree.  The test drives the
    real MCP ``subscriptions/listen`` surface with the supervisor enabled, so
    it covers the monitor's scoped publish path, cross-user/cross-tree
    non-delivery, and caller-scoped ``gramps://changes`` reads.
    """

    from gramps_mcp import server as server_module
    from gramps_mcp.server import build_server

    transactions = {
        "alice": [],
        "bob": [transaction(2, "pb", "bob")],
        "carol": [],
    }
    trees = {"alice": "tree1", "bob": "tree1", "carol": "tree2"}
    subjects = {
        "token-alice": "alice",
        "token-bob": "bob",
        "token-carol": "carol",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/introspect":
            body = parse_qs(request.content.decode("utf-8"))
            token = (body.get("token") or [""])[0]
            subject = subjects.get(token)
            if subject is None:
                return httpx.Response(200, json={"active": False})
            return httpx.Response(
                200,
                json={
                    "active": True,
                    "client_id": "protocol-client",
                    "iss": ISSUER,
                    "sub": subject,
                    "aud": "https://mcp.example.com",
                    "scope": "gramps",
                },
            )
        if path == "/api/token/":
            payload = json.loads(request.content or b"{}")
            user = payload.get("username")
            return httpx.Response(
                200,
                json={
                    "access_token": f"access-{user}",
                    "refresh_token": f"refresh-{user}",
                },
            )
        auth = request.headers.get("Authorization", "")
        user = auth.removeprefix("Bearer access-")
        if path == "/api/trees/-":
            return httpx.Response(
                200, json={"uuid": trees.get(user, "tree1")}
            )
        if path == "/api/transactions/history/":
            after = int(request.url.params.get("after_id", 0))
            items = [
                item
                for item in transactions.get(user, [])
                if int(item["id"]) > after
            ]
            if request.url.params.get("sort") == "-id":
                items = sorted(items, key=lambda item: -int(item["id"]))
            return httpx.Response(
                200, json={"items": items, "total": len(items)}
            )
        if path == "/api/tasks/":
            return httpx.Response(200, json={"items": [], "total": 0})
        if path == "/api/metadata/":
            return httpx.Response(
                200,
                json={
                    "gramps_webapi": {"version": "3.27.0"},
                    "gramps": {"version": "6.0.0"},
                },
            )
        return httpx.Response(404, json={"error": "not found"})

    base, stop = serve_http(handler)
    try:
        api = api_url(base)
        monkeypatch.setenv("GRAMPS_API_URL", api)
        monkeypatch.setenv("GRAMPS_USERNAME", "service")
        monkeypatch.setenv("GRAMPS_PASSWORD", "servicepw")
        monkeypatch.setenv(
            "GRAMPS_MCP_CONFIG", str(tmp_path / "missing.env")
        )
        monkeypatch.setenv("GRAMPS_MCP_ENABLE_WRITES", "true")
        monkeypatch.setenv("GRAMPS_MCP_ENABLE_ADMIN", "false")
        monkeypatch.setenv("GRAMPS_MCP_IDENTITY_MODE", "per-user")
        monkeypatch.setenv("GRAMPS_MCP_TREE_ID", "tree1")
        monkeypatch.setenv(
            "GRAMPS_MCP_DATA_DIR", str(tmp_path / "data")
        )
        monkeypatch.setenv(
            "GRAMPS_MCP_HTTP_INTROSPECTION_URL", f"{base}/introspect"
        )
        monkeypatch.setenv("GRAMPS_MCP_HTTP_ISSUER_URL", ISSUER)
        monkeypatch.setenv(
            "GRAMPS_MCP_HTTP_RESOURCE_URL", "https://mcp.example.com"
        )
        monkeypatch.setenv(
            "GRAMPS_MCP_HTTP_INTROSPECTION_AUTH_METHOD", "none"
        )
        monkeypatch.setenv("GRAMPS_MCP_HTTP_REQUIRE_SUBJECT", "true")
        monkeypatch.setenv("GRAMPS_MCP_MONITOR_POLL_INTERVAL", "0")

        class TreeRouter(server_module.IdentityResolver):
            def __init__(self, **kwargs: Any) -> None:
                async def resolve_tree(
                    _client: Any, settings: Any
                ) -> str:
                    return trees[settings.username]

                kwargs["tree_resolver"] = resolve_tree
                super().__init__(**kwargs)

        monkeypatch.setattr(server_module, "IdentityResolver", TreeRouter)

        provider = ProtocolProvider(
            {
                (ISSUER, subject, api): CredentialRecord(
                    issuer=ISSUER,
                    subject=subject,
                    api_instance=api,
                    username=subject,
                    password="pw",
                    tree_id=trees[subject],
                    version=1,
                )
                for subject in ("alice", "bob", "carol")
            }
        )
        state: dict[str, Any] = {}
        app = build_server(
            enable_writes=True,
            transport="streamable-http",
            toolsets=frozenset({"monitor", "essential"}),
            identity=IdentityConfig(mode="per-user", tree_id="tree1"),
            credential_provider=provider,
            monitor_supervisor_enabled=True,
            state=state,
        ).streamable_http_app()
        async with serve_app(app) as port:
            url = f"http://127.0.0.1:{port}/mcp"
            async with (
                protocol_client(url, "token-alice") as alice,
                protocol_client(url, "token-bob") as bob,
                protocol_client(url, "token-carol") as carol,
            ):
                created: dict[str, str] = {}
                for name, client in (
                    ("alice", alice),
                    ("bob", bob),
                    ("carol", carol),
                ):
                    result = await client.call_tool(
                        "gramps_create_change_subscription",
                        {"name": f"{name}-sub", "start": "beginning"},
                    )
                    assert result.is_error is False
                    created[name] = result.structured_content[
                        "subscription"
                    ]["id"]

                capabilities = await bob.call_tool(
                    "gramps_get_capabilities", {}
                )
                assert capabilities.is_error is False
                monitoring = capabilities.structured_content["monitoring"]
                assert monitoring["enabled"] is True
                assert monitoring["supervisor"] == {
                    "enabled": True,
                    "healthy": True,
                    "active_monitors": 3,
                    "max_monitors": 256,
                }

                uri_b = f"gramps://changes/{created['bob']}"
                supervisor = state["monitor_supervisor"]
                scope_b = NotificationScope(
                    "per-user",
                    TenantId(api, "tree1"),
                    UserId(ISSUER, "bob"),
                )
                entry = supervisor.get(scope_b)
                assert entry is not None

                async with (
                    alice.listen(
                        resource_subscriptions=[uri_b]
                    ) as alice_sub,
                    bob.listen(resource_subscriptions=[uri_b]) as bob_sub,
                    carol.listen(
                        resource_subscriptions=[uri_b]
                    ) as carol_sub,
                ):
                    result = await entry.monitor.poll_once()
                    assert result["events"] == 1
                    event_b = await next_event(bob_sub)
                    event_a = await next_event(alice_sub, timeout=0.5)
                    event_c = await next_event(carol_sub, timeout=0.5)
                    assert event_b is not None
                    assert event_b.uri == uri_b
                    # Bounded-wait non-delivery: A (same tree) and C (other
                    # tree) see no event and no timing signal.
                    assert event_a is None
                    assert event_c is None

                own = await bob.read_resource(uri_b)
                own_payload = json.loads(resource_text(own))
                assert own_payload["events"][0]["object"]["handle"] == "pb"

                other = await alice.read_resource(uri_b)
                other_text = resource_text(other)
                assert "not_found" in other_text
                assert "bob-sub" not in other_text
                missing = await alice.call_tool(
                    "gramps_get_change_subscription",
                    {"subscription_id": created["bob"]},
                )
                assert missing.is_error is True
                listed = await alice.call_tool(
                    "gramps_list_change_subscriptions", {}
                )
                names = {
                    item["name"]
                    for item in listed.structured_content["subscriptions"]
                }
                assert names == {"alice-sub"}

                changes = await alice.read_resource("gramps://changes")
                changes_text = resource_text(changes)
                assert "alice-sub" in changes_text
                assert "bob-sub" not in changes_text
                assert "carol-sub" not in changes_text

                carol_changes = await carol.read_resource("gramps://changes")
                carol_text = resource_text(carol_changes)
                assert "carol-sub" in carol_text
                assert "alice-sub" not in carol_text
                assert "bob-sub" not in carol_text
    finally:
        stop()


@pytest.mark.anyio
async def test_multi_user_subscription_lifecycle_stops_monitor(
    tmp_path: Path,
) -> None:
    """Lazy start and stop follow the caller's enabled subscriptions."""

    provider = FakeProvider()
    provider.put("alice", "tree1", 1)
    supervisor, settings, _resolver, _pool, _bus = build_supervisor(
        tmp_path, provider
    )
    await supervisor.start()
    alice = make_resolved(settings, "alice")
    ctx = make_context(
        cast(Any, FakeClient("request")),
        settings,
        identity_mode="per-user",
        supervisor=supervisor,
    )
    ctx.request_context.lifespan_context["tenant_store_factory"] = (
        TenantStoreFactory(settings)
    )
    ctx.request_context.lifespan_context["server_config"] = {
        "toolsets": ["monitor"]
    }
    scope = supervisor.scope_for(alice)
    with resolved_context_scope(alice):
        created = await gramps_create_change_subscription(
            ctx, name="alice-sub", start="beginning", enabled=False
        )
        # A disabled subscription must not start a monitor.
        assert supervisor.get(scope) is None
        subscription_id = created["subscription"]["id"]

        await gramps_update_change_subscription(
            ctx, subscription_id, enabled=True
        )
        entry = supervisor.get(scope)
        assert entry is not None
        assert entry.monitor.running is True

        await gramps_update_change_subscription(
            ctx, subscription_id, enabled=False
        )
        # Disabling the last enabled subscription stops and closes it.
        assert supervisor.get(scope) is None
        assert entry.monitor.running is False
        assert entry.store._closed is True

        await gramps_update_change_subscription(
            ctx, subscription_id, enabled=True
        )
        entry = supervisor.get(scope)
        assert entry is not None
        await gramps_delete_change_subscription(ctx, subscription_id)
        # Deleting the last subscription also stops and closes it.
        assert supervisor.get(scope) is None
        assert entry.monitor.running is False
        assert entry.store._closed is True
    await supervisor.aclose()


@pytest.mark.anyio
async def test_capacity_eviction_closes_oldest_monitor(
    tmp_path: Path,
) -> None:
    provider = FakeProvider()
    provider.put("alice", "tree1", 1)
    provider.put("bob", "tree1", 1)
    supervisor, settings, _resolver, _pool, _bus = build_supervisor(
        tmp_path, provider, max_monitors=1
    )
    await supervisor.start()
    alice = make_resolved(settings, "alice")
    bob = make_resolved(settings, "bob")
    seed_subscription(alice, "alice-sub")
    seed_subscription(bob, "bob-sub")
    scope_a = supervisor.scope_for(alice)
    scope_b = supervisor.scope_for(bob)

    monitor_a = await supervisor.ensure_for_resolved(alice)
    entry_a = supervisor.get(scope_a)
    monitor_b = await supervisor.ensure_for_resolved(bob)

    assert monitor_a is not None and monitor_b is not None
    assert entry_a is not None
    # The oldest-idle monitor is evicted and its resources are released;
    # the other user's monitor is untouched.
    assert supervisor.get(scope_a) is None
    assert supervisor.get(scope_b) is not None
    assert monitor_a.running is False
    assert entry_a.store._closed is True
    assert entry_a.resolved.client.closed is True
    await supervisor.aclose()


@pytest.mark.anyio
async def test_monitor_never_uses_mismatched_owner_client(
    tmp_path: Path,
) -> None:
    """A resolver returning another identity is rejected and released."""

    provider = FakeProvider()
    provider.put("alice", "tree1", 1)
    supervisor, settings, _resolver, _pool, _bus = build_supervisor(
        tmp_path, provider
    )
    await supervisor.start()
    alice = make_resolved(settings, "alice")
    seed_subscription(alice, "alice-sub")
    released: list[bool] = []

    async def release() -> None:
        released.append(True)

    wrong = ResolvedContext(
        tenant=TenantContext(
            tenant_id=TenantId(API, "tree1"),
            principal=Principal(
                user_id=UserId(ISSUER, "bob"),
                client_id="client",
                auth_method="introspection",
            ),
            identity_mode="per-user",
            credential_version=1,
        ),
        client=FakeClient("bob-client"),
        paths=TenantPaths.for_scope(
            settings.data_dir,
            TenantId(API, "tree1"),
            UserId(ISSUER, "bob"),
        ),
        release=release,
    )

    class WrongResolver(FakeResolver):
        async def resolve_principal(
            self, principal: Principal
        ) -> ResolvedContext:
            return wrong

    stores: list[MonitorStore] = []

    def store_factory(resolved: ResolvedContext) -> MonitorStore:
        store = MonitorStore(resolved.paths.monitor_db_path)
        store.initialize(resolved.tenant_id.tree_id)
        stores.append(store)
        return store

    supervisor.resolver = WrongResolver(settings, provider)
    supervisor._store_factory = store_factory
    with pytest.raises(IdentityResolutionError):
        await supervisor.ensure_for_resolved(alice)
    # The mismatched checkout is released, the temporary store is closed,
    # and no monitor is installed for the caller.
    assert released == [True]
    assert stores and stores[0]._closed is True
    assert supervisor.get(supervisor.scope_for(alice)) is None
    await supervisor.aclose()


@pytest.mark.anyio
async def test_subscription_limit_is_per_user(tmp_path: Path) -> None:
    """One user's limit does not consume another user's allowance."""

    provider = FakeProvider()
    provider.put("alice", "tree1", 1)
    provider.put("bob", "tree1", 1)
    supervisor, settings, _resolver, _pool, _bus = build_supervisor(
        tmp_path, provider
    )
    await supervisor.start()
    limited = replace(settings, monitor_max_subscriptions=1)
    contexts: dict[str, tuple[Any, ResolvedContext]] = {}
    for subject in ("alice", "bob"):
        resolved = make_resolved(settings, subject)
        ctx = make_context(
            cast(Any, FakeClient(f"request-{subject}")),
            limited,
            identity_mode="per-user",
            supervisor=supervisor,
        )
        ctx.request_context.lifespan_context["tenant_store_factory"] = (
            TenantStoreFactory(limited)
        )
        ctx.request_context.lifespan_context["server_config"] = {
            "toolsets": ["monitor"]
        }
        contexts[subject] = (ctx, resolved)
    alice_ctx, alice = contexts["alice"]
    bob_ctx, bob = contexts["bob"]
    with resolved_context_scope(alice):
        await gramps_create_change_subscription(
            alice_ctx, name="alice-one", start="beginning"
        )
        with pytest.raises(ToolError):
            await gramps_create_change_subscription(
                alice_ctx, name="alice-two", start="beginning"
            )
    with resolved_context_scope(bob):
        created = await gramps_create_change_subscription(
            bob_ctx, name="bob-one", start="beginning"
        )
        assert created["subscription"]["name"] == "bob-one"
    await supervisor.aclose()


def test_monitor_toolset_requires_supervisor_opt_in(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from gramps_mcp.server import build_server

    monkeypatch.setenv("GRAMPS_MCP_CONFIG", str(tmp_path / "missing.env"))
    monkeypatch.setenv(
        "GRAMPS_MCP_HTTP_INTROSPECTION_URL",
        "https://idp.example.com/introspect",
    )
    monkeypatch.setenv("GRAMPS_MCP_HTTP_ISSUER_URL", ISSUER)
    monkeypatch.setenv(
        "GRAMPS_MCP_HTTP_RESOURCE_URL", "https://mcp.example.com"
    )
    monkeypatch.setenv("GRAMPS_MCP_HTTP_REQUIRE_SUBJECT", "true")
    monkeypatch.setenv(
        "GRAMPS_MCP_HTTP_INTROSPECTION_AUTH_METHOD", "none"
    )
    with pytest.raises(ValueError, match="MONITOR_SUPERVISOR_ENABLED"):
        build_server(
            enable_writes=False,
            serving=False,
            toolsets=frozenset({"monitor"}),
            identity=IdentityConfig(mode="per-user", tree_id="tree1"),
        )
    server = build_server(
        enable_writes=False,
        serving=False,
        toolsets=frozenset({"monitor"}),
        identity=IdentityConfig(mode="per-user", tree_id="tree1"),
        monitor_supervisor_enabled=True,
    )
    assert server is not None

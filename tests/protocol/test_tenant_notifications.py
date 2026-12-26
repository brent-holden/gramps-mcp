from __future__ import annotations

import asyncio
import os
import re
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs

import httpx
import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.server.subscriptions import ResourceUpdated

from gramps_mcp.config import IdentityConfig
from gramps_mcp.identity import (
    CredentialRecord,
    Principal,
    ResolvedContext,
    TenantContext,
    TenantId,
    TenantPaths,
    UserId,
    resolved_context_scope,
)
from gramps_mcp.server import build_server
from support.fake_gramps import serve_http
from support.protocol import serve_app
from gramps_mcp.notifications import (
    LOCAL_SCOPE,
    NotificationScope,
    SubscriptionLimitError,
    SubscriptionScopeError,
    TenantSubscriptionBus,
    change_subscription_uri,
    parse_change_subscription_uri,
    publish_scoped,
    review_queue_uri,
    scope_for_context,
)


def _resolved(subject: str, tree: str = "tree1") -> ResolvedContext:
    tenant_id = TenantId("https://gramps.example.com", tree)
    user_id = UserId("https://idp.example.com", subject)
    return ResolvedContext(
        tenant=TenantContext(
            tenant_id=tenant_id,
            principal=Principal(
                user_id=user_id,
                client_id="client",
                auth_method="introspection",
            ),
            identity_mode="per-user",
        ),
        client=object(),
        paths=TenantPaths.for_scope(Path("/tmp/tenant-test"), tenant_id, user_id),
    )


@pytest.mark.anyio
async def test_scoped_delivery_and_unscoped_drop() -> None:
    bus = TenantSubscriptionBus(mode="per-user")
    seen_a: list[ResourceUpdated] = []
    seen_b: list[ResourceUpdated] = []
    with resolved_context_scope(_resolved("alice")):
        unsubscribe_a = bus.subscribe(seen_a.append)
        scope_a = scope_for_context()
    with resolved_context_scope(_resolved("bob")):
        unsubscribe_b = bus.subscribe(seen_b.append)
        scope_b = scope_for_context()
    assert scope_a is not None and scope_b is not None
    assert scope_a != scope_b

    await bus.publish_scoped(scope_a, ResourceUpdated(uri="gramps://changes/a"))
    assert [event.uri for event in seen_a] == ["gramps://changes/a"]
    assert seen_b == []

    await bus.publish_scoped(scope_b, "gramps://changes/b")
    assert [event.uri for event in seen_b] == ["gramps://changes/b"]
    assert len(seen_a) == 1

    # No resolved context in multi-user mode: drop, never broadcast.
    await bus.publish(ResourceUpdated(uri="gramps://changes/leak"))
    assert len(seen_a) == 1
    assert len(seen_b) == 1

    with resolved_context_scope(_resolved("alice")):
        await bus.publish(ResourceUpdated(uri="gramps://changes/a2"))
    assert len(seen_a) == 2
    assert len(seen_b) == 1

    unsubscribe_a()
    unsubscribe_b()
    await bus.publish_scoped(scope_a, "gramps://changes/after")
    assert len(seen_a) == 2


@pytest.mark.anyio
async def test_local_bus_uses_single_scope() -> None:
    bus = TenantSubscriptionBus()
    seen: list[ResourceUpdated] = []
    bus.subscribe(seen.append)
    await bus.publish(ResourceUpdated(uri="gramps://changes/local"))
    assert [event.uri for event in seen] == ["gramps://changes/local"]
    assert LOCAL_SCOPE.is_local


def test_multi_user_subscribe_requires_resolved_scope() -> None:
    bus = TenantSubscriptionBus(mode="per-user")
    with pytest.raises(SubscriptionScopeError):
        bus.subscribe(lambda event: None)


def test_per_scope_listener_limit() -> None:
    bus = TenantSubscriptionBus(mode="per-user", max_listeners_per_scope=1)
    with resolved_context_scope(_resolved("alice")):
        bus.subscribe(lambda event: None)
        with pytest.raises(SubscriptionLimitError):
            bus.subscribe(lambda event: None)
    with resolved_context_scope(_resolved("bob")):
        # Another scope has its own allowance.
        bus.subscribe(lambda event: None)


def test_scope_is_stable_across_credential_versions() -> None:
    first = _resolved("alice")
    rotated = replace(
        first,
        tenant=replace(first.tenant, credential_version=2),
    )
    with resolved_context_scope(first):
        scope_one = scope_for_context()
    with resolved_context_scope(rotated):
        scope_two = scope_for_context()
    assert scope_one == scope_two


@pytest.mark.anyio
async def test_listener_scope_survives_credential_rotation() -> None:
    bus = TenantSubscriptionBus(mode="per-user")
    seen: list[ResourceUpdated] = []
    first = _resolved("alice")
    with resolved_context_scope(first):
        unsubscribe = bus.subscribe(seen.append)
        scope_one = scope_for_context()
    rotated = replace(
        first,
        tenant=replace(first.tenant, credential_version=7),
    )
    with resolved_context_scope(rotated):
        scope_two = scope_for_context()
    assert scope_one == scope_two
    delivered = await bus.publish_scoped(
        scope_two, ResourceUpdated(uri="gramps://changes/rotated")
    )
    assert delivered is True
    assert [event.uri for event in seen] == ["gramps://changes/rotated"]
    unsubscribe()


def test_opaque_uri_helpers() -> None:
    uri = change_subscription_uri("chg_0123456789abcdef")
    assert uri == "gramps://changes/chg_0123456789abcdef"
    assert parse_change_subscription_uri(uri) == "chg_0123456789abcdef"
    assert parse_change_subscription_uri("gramps://changes") is None
    assert parse_change_subscription_uri("gramps://changes/a/b") is None
    assert review_queue_uri() == "gramps://review-queue/active"
    assert NotificationScope("local") == LOCAL_SCOPE


@pytest.mark.anyio
async def test_publish_scoped_to_legacy_local_bus() -> None:
    from gramps_mcp.notifications import InMemorySubscriptionBus

    bus = InMemorySubscriptionBus()
    seen: list[ResourceUpdated] = []
    bus.subscribe(seen.append)
    delivered = await publish_scoped(
        LOCAL_SCOPE, ResourceUpdated(uri="gramps://changes/x"), bus=bus
    )
    assert delivered is True
    assert len(seen) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["per-user", "service"])
async def test_legacy_bus_drops_unscoped_multi_user_event(mode: str) -> None:
    from gramps_mcp.notifications import (
        InMemorySubscriptionBus,
        publish_to_bus,
    )

    bus = InMemorySubscriptionBus()
    seen: list[ResourceUpdated] = []
    bus.subscribe(seen.append)
    ctx = SimpleNamespace(
        request_context=SimpleNamespace(
            lifespan_context={"identity_mode": mode}
        )
    )
    delivered = await publish_to_bus(
        bus, ResourceUpdated(uri="gramps://changes/leak"), ctx=ctx
    )
    assert delivered is False
    assert seen == []

    # An explicitly scoped multi-user event is also refused by a bus that
    # cannot enforce scope.
    scope = NotificationScope(
        mode,
        TenantId("https://gramps.example.com", "tree1"),
        UserId("https://idp.example.com", "alice"),
    )
    delivered_scoped = await publish_to_bus(
        bus,
        ResourceUpdated(uri="gramps://changes/leak-scoped"),
        scope=scope,
        ctx=ctx,
    )
    assert delivered_scoped is False
    assert seen == []


def test_no_direct_bus_publish_outside_notifications() -> None:
    source_root = Path(__file__).resolve().parents[2] / "src" / "gramps_mcp"
    offenders: list[str] = []
    for path in source_root.glob("*.py"):
        if path.name == "notifications.py":
            continue
        text = path.read_text(encoding="utf-8")
        if re.search(r"\.publish\(", text):
            offenders.append(f"{path.name}: publish(")
        if "notify_resource_updated" in text:
            offenders.append(f"{path.name}: notify_resource_updated")
        if "InMemorySubscriptionBus" in text:
            offenders.append(f"{path.name}: InMemorySubscriptionBus")
    assert offenders == []

def _introspection_handler(subjects: dict[str, str]):
    def handler(request):
        if request.url.path != "/introspect":
            return httpx.Response(404, json={"error": "not found"})
        body = parse_qs(request.content.decode("utf-8"))
        token = (body.get("token") or [""])[0]
        if token not in subjects:
            return httpx.Response(200, json={"active": False})
        return httpx.Response(
            200,
            json={
                "active": True,
                "client_id": "protocol-client",
                "iss": "https://idp.example.com",
                "sub": subjects[token],
                "aud": "https://mcp.example.com",
                "scope": "gramps",
            },
        )

    return handler


class _Provider:
    def __init__(self, records: dict[tuple[str, str, str], CredentialRecord]):
        self._records = records

    async def load(
        self, *, issuer: str, subject: str, api_instance: str
    ) -> CredentialRecord | None:
        return self._records.get((issuer, subject, api_instance))


def _configure_introspection(monkeypatch, url: str) -> None:
    monkeypatch.setenv("GRAMPS_MCP_IDENTITY_MODE", "per-user")
    monkeypatch.setenv("GRAMPS_MCP_TREE_ID", "tree1")
    monkeypatch.setenv("GRAMPS_MCP_HTTP_INTROSPECTION_URL", url)
    monkeypatch.setenv(
        "GRAMPS_MCP_HTTP_ISSUER_URL", "https://idp.example.com"
    )
    monkeypatch.setenv(
        "GRAMPS_MCP_HTTP_RESOURCE_URL", "https://mcp.example.com"
    )
    monkeypatch.setenv("GRAMPS_MCP_HTTP_INTROSPECTION_AUTH_METHOD", "none")
    monkeypatch.setenv("GRAMPS_MCP_HTTP_REQUIRE_SUBJECT", "true")


def _provider_for(api_url: str, *subjects: str) -> _Provider:
    return _Provider(
        {
            ("https://idp.example.com", subject, api_url): CredentialRecord(
                issuer="https://idp.example.com",
                subject=subject,
                api_instance=api_url,
                username=subject,
                password="pw",
            )
            for subject in subjects
        }
    )


async def _next_event(subscription, timeout: float = 1.0):
    try:
        return await asyncio.wait_for(
            subscription.__anext__(), timeout=timeout
        )
    except (asyncio.TimeoutError, TimeoutError):
        return None


def _client(url: str, token: str) -> Client:
    return Client(
        streamable_http_client(
            url,
            http_client=httpx2.AsyncClient(
                headers={"Authorization": f"Bearer {token}"}
            ),
        ),
        mode="auto",
    )


@pytest.mark.anyio
async def test_listen_streams_do_not_cross_users_on_one_tree(
    fake_api, monkeypatch
) -> None:
    base, stop = serve_http(
        _introspection_handler(
            {"token-alice": "alice", "token-bob": "bob"}
        )
    )
    try:
        _configure_introspection(monkeypatch, f"{base}/introspect")
        api_url = os.environ["GRAMPS_API_URL"]
        state: dict = {}
        app = build_server(
            enable_writes=False,
            transport="streamable-http",
            credential_provider=_provider_for(api_url, "alice", "bob"),
            state=state,
        ).streamable_http_app()
        uri_alice = "gramps://changes/chg_aaaaaaaaaaaaaaaa"
        uri_bob = "gramps://changes/chg_bbbbbbbbbbbbbbbb"
        async with serve_app(app) as port:
            url = f"http://127.0.0.1:{port}/mcp"
            async with _client(url, "token-alice") as alice, _client(
                url, "token-bob"
            ) as bob:
                async with alice.listen(
                    resource_subscriptions=[uri_alice, uri_bob]
                ) as alice_sub, bob.listen(
                    resource_subscriptions=[uri_alice, uri_bob]
                ) as bob_sub:
                    bus = state["subscription_bus"]
                    tenant = TenantId(api_url, "tree1")
                    alice_scope = NotificationScope(
                        "per-user",
                        tenant,
                        UserId("https://idp.example.com", "alice"),
                    )
                    bob_scope = NotificationScope(
                        "per-user",
                        tenant,
                        UserId("https://idp.example.com", "bob"),
                    )
                    await bus.publish_scoped(
                        alice_scope, ResourceUpdated(uri=uri_alice)
                    )
                    event_a = await _next_event(alice_sub)
                    event_b = await _next_event(bob_sub, timeout=0.4)
                    assert event_a is not None
                    assert event_a.uri == uri_alice
                    assert event_b is None

                    await bus.publish_scoped(
                        bob_scope, ResourceUpdated(uri=uri_bob)
                    )
                    event_b = await _next_event(bob_sub)
                    event_a = await _next_event(alice_sub, timeout=0.4)
                    assert event_b is not None
                    assert event_b.uri == uri_bob
                    assert event_a is None
    finally:
        stop()


@pytest.mark.anyio
async def test_listen_streams_do_not_cross_trees(
    fake_api, monkeypatch
) -> None:
    from gramps_mcp import server as server_module

    class TreeRouter(server_module.IdentityResolver):
        def __init__(self, **kwargs):
            async def resolve_tree(_client, settings):
                return {
                    "alice": "tree-a",
                    "bob": "tree-b",
                }[settings.username]

            kwargs["tree_resolver"] = resolve_tree
            super().__init__(**kwargs)

    monkeypatch.setattr(server_module, "IdentityResolver", TreeRouter)
    base, stop = serve_http(
        _introspection_handler(
            {"token-alice": "alice", "token-bob": "bob"}
        )
    )
    try:
        _configure_introspection(monkeypatch, f"{base}/introspect")
        api_url = os.environ["GRAMPS_API_URL"]
        state: dict = {}
        app = build_server(
            enable_writes=False,
            transport="streamable-http",
            credential_provider=_provider_for(api_url, "alice", "bob"),
            state=state,
        ).streamable_http_app()
        uri = "gramps://changes/chg_cccccccccccccccc"
        async with serve_app(app) as port:
            url = f"http://127.0.0.1:{port}/mcp"
            async with _client(url, "token-alice") as alice, _client(
                url, "token-bob"
            ) as bob:
                async with alice.listen(
                    resource_subscriptions=[uri]
                ) as alice_sub, bob.listen(
                    resource_subscriptions=[uri]
                ) as bob_sub:
                    bus = state["subscription_bus"]
                    alice_scope = NotificationScope(
                        "per-user",
                        TenantId(api_url, "tree-a"),
                        UserId("https://idp.example.com", "alice"),
                    )
                    await bus.publish_scoped(
                        alice_scope, ResourceUpdated(uri=uri)
                    )
                    event_a = await _next_event(alice_sub)
                    event_b = await _next_event(bob_sub, timeout=0.4)
                    assert event_a is not None
                    assert event_a.uri == uri
                    assert event_b is None
    finally:
        stop()


@pytest.mark.anyio
async def test_listen_streams_do_not_cross_review_events(
    fake_api, monkeypatch
) -> None:
    """A real review tool call notifies only its own user's listeners."""

    base, stop = serve_http(
        _introspection_handler(
            {"token-alice": "alice", "token-bob": "bob"}
        )
    )
    try:
        _configure_introspection(monkeypatch, f"{base}/introspect")
        # Preserve the original private-review assertion under the explicit
        # file backend; WS7 shared delivery is tested separately.
        monkeypatch.setenv("GRAMPS_MCP_COLLABORATION_BACKEND", "file")
        api_url = os.environ["GRAMPS_API_URL"]
        app = build_server(
            enable_writes=True,
            transport="streamable-http",
            toolsets=frozenset({"review"}),
            credential_provider=_provider_for(api_url, "alice", "bob"),
        ).streamable_http_app()
        async with serve_app(app) as port:
            url = f"http://127.0.0.1:{port}/mcp"
            async with _client(url, "token-alice") as alice, _client(
                url, "token-bob"
            ) as bob:
                async with alice.listen(
                    resource_subscriptions=["gramps://review-queue/active"]
                ) as alice_sub, bob.listen(
                    resource_subscriptions=["gramps://review-queue/active"]
                ) as bob_sub:
                    result = await bob.call_tool(
                        "gramps_propose_create",
                        {
                            "object_type": "person",
                            "data": {
                                "primary_name": {
                                    "first_name": "Private",
                                    "surname_list": [
                                        {"surname": "Proposal"}
                                    ],
                                }
                            },
                        },
                    )
                    assert result.is_error is False
                    event_b = await _next_event(bob_sub)
                    event_a = await _next_event(alice_sub, timeout=0.4)
                    assert event_b is not None
                    assert event_b.uri == "gramps://review-queue/active"
                    assert event_a is None

                # The same isolation holds for the tool/resource surface.
                alice_list = await alice.call_tool(
                    "gramps_list_proposals", {"status": "all"}
                )
                assert alice_list.is_error is False
                assert (alice_list.structured_content or {})["total"] == 0
    finally:
        stop()


@pytest.mark.anyio
async def test_local_listen_receives_local_notifications(
    fake_api, monkeypatch
) -> None:
    monkeypatch.setenv("GRAMPS_MCP_IDENTITY_MODE", "local")
    state: dict = {}
    app = build_server(
        enable_writes=False,
        transport="streamable-http",
        state=state,
    ).streamable_http_app()
    async with serve_app(app) as port:
        url = f"http://127.0.0.1:{port}/mcp"
        async with Client(streamable_http_client(url), mode="auto") as client:
            async with client.listen(
                resource_subscriptions=["gramps://changes/local"]
            ) as subscription:
                bus = state["subscription_bus"]
                await bus.publish(
                    ResourceUpdated(uri="gramps://changes/local")
                )
                event = await _next_event(subscription)
                assert event is not None
                assert event.uri == "gramps://changes/local"


@pytest.mark.anyio
async def test_capabilities_use_programmatic_identity_over_env(
    fake_api, monkeypatch
) -> None:
    base, stop = serve_http(
        _introspection_handler({"token-alice": "alice"})
    )
    try:
        _configure_introspection(monkeypatch, f"{base}/introspect")
        # The env says local; the server is built programmatically per-user.
        monkeypatch.setenv("GRAMPS_MCP_IDENTITY_MODE", "local")
        api_url = os.environ["GRAMPS_API_URL"]
        app = build_server(
            enable_writes=False,
            transport="streamable-http",
            identity=IdentityConfig(
                mode="per-user",
                tree_id="tree1",
                client_pool_max=7,
                client_pool_idle_ttl=99,
            ),
            credential_provider=_provider_for(api_url, "alice"),
        ).streamable_http_app()
        async with serve_app(app) as port:
            url = f"http://127.0.0.1:{port}/mcp"
            async with _client(url, "token-alice") as client:
                result = await client.call_tool(
                    "gramps_get_capabilities", {}
                )
                assert result.is_error is False
                payload = result.structured_content or {}
                assert payload["identity"]["mode"] == "per-user"
                assert payload["identity"]["tree_id"] == "tree1"
                assert payload["identity"]["client_pool"] == {
                    "max_clients": 7,
                    "idle_ttl": 99,
                }
                assert "/tenants/" in payload["review"]["directory"]
                assert "/tenants/" in payload["diff"]["directory"]
                assert payload["monitoring"]["enabled"] is False
                assert payload["monitoring"]["disabled_reason"]
    finally:
        stop()


@pytest.mark.anyio
async def test_capabilities_use_programmatic_local_over_env(
    fake_api, monkeypatch
) -> None:
    base, stop = serve_http(
        _introspection_handler({"token-alice": "alice"})
    )
    try:
        # The env says per-user; the server is built programmatically local.
        _configure_introspection(monkeypatch, f"{base}/introspect")
        app = build_server(
            enable_writes=False,
            transport="streamable-http",
            identity=IdentityConfig(
                mode="local",
                client_pool_max=3,
                client_pool_idle_ttl=7,
            ),
        ).streamable_http_app()
        async with serve_app(app) as port:
            url = f"http://127.0.0.1:{port}/mcp"
            async with _client(url, "token-alice") as client:
                result = await client.call_tool(
                    "gramps_get_capabilities", {}
                )
                assert result.is_error is False
                payload = result.structured_content or {}
                assert payload["identity"]["mode"] == "local"
                assert payload["identity"]["service_principal"] is None
                assert payload["identity"]["client_pool"] == {
                    "max_clients": 3,
                    "idle_ttl": 7,
                }
                assert payload["monitoring"]["disabled_reason"] is None
    finally:
        stop()

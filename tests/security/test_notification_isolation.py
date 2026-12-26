"""Notification and subscription-ID isolation security tests.

Covers the WS6 requirements for cross-tenant subscription timing and
``gramps://changes/{subscription_id}`` non-delivery/non-disclosure.  The
protocol test uses a real subscription ID created in one user's tenant store;
the other user listens to the same URI and must receive nothing within a
bounded wait.
"""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path
from typing import Any, cast
from urllib.parse import parse_qs

import httpx
import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.server.context import ServerRequestContext
from mcp.server.subscriptions import ListenHandler, ResourceUpdated
from mcp_types import (
    SubscriptionFilter,
    SubscriptionsListenRequestParams,
)

from gramps_mcp.identity import (
    SERVICE_ISSUER,
    CredentialRecord,
    Principal,
    ResolvedContext,
    TenantContext,
    TenantId,
    TenantPaths,
    UserId,
    resolved_context_scope,
)
from gramps_mcp import server as server_module
from gramps_mcp.monitor_store import MonitorStore
from gramps_mcp.notifications import (
    NotificationScope,
    SubscriptionScopeError,
    TenantSubscriptionBus,
    change_subscription_uri,
    review_queue_uri,
    scope_for_context,
)
from gramps_mcp.server import build_server
from support.fake_gramps import FakeGrampsAPI, api_url, serve_http
from support.protocol import serve_app

pytestmark = [pytest.mark.timeout(60)]


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def fake_api(monkeypatch, tmp_path):
    fake = FakeGrampsAPI()
    base, stop = serve_http(fake.handler)
    monkeypatch.setenv("GRAMPS_API_URL", api_url(base))
    monkeypatch.setenv("GRAMPS_USERNAME", "tester")
    monkeypatch.setenv("GRAMPS_PASSWORD", "secret")
    monkeypatch.setenv("GRAMPS_MCP_CONFIG", str(tmp_path / "missing.env"))
    monkeypatch.setenv("GRAMPS_MCP_ENABLE_WRITES", "false")
    monkeypatch.setenv("GRAMPS_MCP_ENABLE_ADMIN", "false")
    monkeypatch.delenv("GRAMPS_MCP_HTTP_TOKEN", raising=False)
    try:
        yield fake
    finally:
        stop()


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
        paths=TenantPaths.for_scope(
            Path("/tmp/ws6-notification"), tenant_id, user_id
        ),
    )


@pytest.mark.anyio
async def test_cross_scope_publish_has_no_delivery_or_timing_signal() -> None:
    bus = TenantSubscriptionBus(mode="per-user")
    seen_a: list[ResourceUpdated] = []
    seen_b: list[ResourceUpdated] = []
    signal_a = asyncio.Event()

    def on_a(event: ResourceUpdated) -> None:
        seen_a.append(event)
        signal_a.set()

    with resolved_context_scope(_resolved("alice")):
        unsubscribe_a = bus.subscribe(on_a)
        scope_a = scope_for_context()
    with resolved_context_scope(_resolved("bob")):
        unsubscribe_b = bus.subscribe(seen_b.append)
        scope_b = scope_for_context()
    assert scope_a is not None and scope_b is not None
    assert scope_a != scope_b

    for index in range(3):
        await bus.publish_scoped(
            scope_b,
            ResourceUpdated(uri=f"gramps://changes/chg_bob{index}"),
        )
        started = time.monotonic()
        with pytest.raises((asyncio.TimeoutError, TimeoutError)):
            await asyncio.wait_for(signal_a.wait(), timeout=0.1)
        elapsed = time.monotonic() - started
        assert elapsed >= 0.09
        assert seen_a == []
        assert len(seen_b) == index + 1

    await bus.publish_scoped(
        scope_a, ResourceUpdated(uri="gramps://changes/chg_alice")
    )
    assert signal_a.is_set()
    assert [event.uri for event in seen_a] == [
        "gramps://changes/chg_alice"
    ]
    unsubscribe_a()
    unsubscribe_b()


def _introspection_handler(subjects: dict[str, str]):
    def handler(request: httpx.Request) -> httpx.Response:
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


def _configure(
    monkeypatch: pytest.MonkeyPatch, introspection_url: str, data_dir: Path
) -> None:
    monkeypatch.setenv("GRAMPS_MCP_IDENTITY_MODE", "per-user")
    monkeypatch.setenv("GRAMPS_MCP_TREE_ID", "tree1")
    monkeypatch.setenv("GRAMPS_MCP_DATA_DIR", str(data_dir))
    monkeypatch.setenv(
        "GRAMPS_MCP_HTTP_INTROSPECTION_URL", introspection_url
    )
    monkeypatch.setenv(
        "GRAMPS_MCP_HTTP_ISSUER_URL", "https://idp.example.com"
    )
    monkeypatch.setenv(
        "GRAMPS_MCP_HTTP_RESOURCE_URL", "https://mcp.example.com"
    )
    monkeypatch.setenv("GRAMPS_MCP_HTTP_INTROSPECTION_AUTH_METHOD", "none")
    monkeypatch.setenv("GRAMPS_MCP_HTTP_REQUIRE_SUBJECT", "true")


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


async def _next_event(subscription, timeout: float = 1.0):
    try:
        return await asyncio.wait_for(
            subscription.__anext__(), timeout=timeout
        )
    except (asyncio.TimeoutError, TimeoutError):
        return None


@pytest.mark.anyio
async def test_change_subscription_id_non_delivery_and_bounded_wait(
    fake_api, monkeypatch, tmp_path
) -> None:
    base, stop = serve_http(
        _introspection_handler(
            {"token-alice": "alice", "token-bob": "bob"}
        )
    )
    try:
        data_dir = tmp_path / "data"
        _configure(monkeypatch, f"{base}/introspect", data_dir)
        api_url = os.environ["GRAMPS_API_URL"]
        tenant = TenantId(api_url, "tree1")
        alice_user = UserId("https://idp.example.com", "alice")

        # Create a real subscription in Alice's tenant store.  Bob must not
        # receive its URI and must not be able to read it.
        paths = TenantPaths.for_scope(data_dir, tenant, alice_user)
        store = MonitorStore(paths.monitor_db_path)
        store.initialize("tree1")
        record = store.create_subscription(
            name="alice-private-subscription",
            filter_json="{}",
        )
        uri = change_subscription_uri(record["id"])
        assert uri == f"gramps://changes/{record['id']}"

        state: dict = {}
        app = build_server(
            enable_writes=False,
            transport="streamable-http",
            credential_provider=_provider_for(
                api_url, "alice", "bob"
            ),
            state=state,
        ).streamable_http_app()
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
                        "per-user", tenant, alice_user
                    )
                    started = time.monotonic()
                    delivered = await bus.publish_scoped(
                        alice_scope,
                        ResourceUpdated(uri=uri),
                    )
                    event_a = await _next_event(alice_sub)
                    event_b = await _next_event(bob_sub, timeout=0.5)
                    elapsed = time.monotonic() - started

                    assert delivered is True
                    assert event_a is not None
                    assert event_a.uri == uri
                    # Bounded-wait non-delivery: Bob's stream is silent for
                    # the full interval, so Alice's activity/timing is not
                    # observable through the shared URI.
                    assert event_b is None
                    assert elapsed >= 0.45
    finally:
        stop()

@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["per-user", "service"])
async def test_listen_handler_fails_closed_without_resolved_context(
    mode: str,
) -> None:
    """The SDK listen handler must not register a listener without identity."""

    bus = TenantSubscriptionBus(mode=mode)
    handler = ListenHandler(bus)
    ctx = ServerRequestContext(
        session=cast(Any, None),
        lifespan_context={"identity_mode": mode},
        protocol_version="2025-06-18",
        method="subscriptions/listen",
        params={},
        request_id=1,
    )
    params = SubscriptionsListenRequestParams(
        notifications=SubscriptionFilter(
            resource_subscriptions=["gramps://changes/chg_bypass"]
        )
    )

    with pytest.raises(SubscriptionScopeError):
        await handler(ctx, params)

    assert bus.listener_counts() == {}


def test_service_mode_bus_scope_uses_service_principal() -> None:
    bus = TenantSubscriptionBus(mode="service")
    with pytest.raises(SubscriptionScopeError):
        bus.subscribe(lambda event: None)

    tenant = TenantId("https://gramps.example.com", "tree1")
    user = UserId(SERVICE_ISSUER, "service:shared")
    principal = Principal(
        user_id=user,
        client_id="service",
        auth_method="static",
        service=True,
        service_principal="service:shared",
    )
    resolved = ResolvedContext(
        tenant=TenantContext(
            tenant_id=tenant,
            principal=principal,
            identity_mode="service",
        ),
        client=object(),
        paths=TenantPaths.for_scope(
            Path("/tmp/ws6-service-bus"), tenant, user
        ),
    )

    with resolved_context_scope(resolved):
        unsubscribe = bus.subscribe(lambda event: None)
        scope = scope_for_context()

    assert scope == NotificationScope("service", tenant, user)
    assert bus.listener_counts() == {scope.key: 1}
    unsubscribe()
    assert bus.listener_counts() == {}


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["per-user", "service"])
async def test_unscoped_publish_is_dropped_in_multi_user_modes(
    mode: str,
) -> None:
    """A publish with no resolved scope must not reach any listener."""

    bus = TenantSubscriptionBus(mode=mode)
    seen: list[ResourceUpdated] = []
    if mode == "per-user":
        resolved = _resolved("alice")
    else:
        tenant = TenantId("https://gramps.example.com", "tree1")
        user = UserId(SERVICE_ISSUER, "service:shared")
        resolved = ResolvedContext(
            tenant=TenantContext(
                tenant_id=tenant,
                principal=Principal(
                    user_id=user,
                    client_id="service",
                    auth_method="static",
                    service=True,
                    service_principal="service:shared",
                ),
                identity_mode="service",
            ),
            client=object(),
            paths=TenantPaths.for_scope(
                Path("/tmp/ws6-service-unscoped"), tenant, user
            ),
        )

    with resolved_context_scope(resolved):
        unsubscribe = bus.subscribe(seen.append)
        assert scope_for_context() is not None
    try:
        # No resolved context is installed for this call.  The bus must drop
        # the event rather than broadcast it to the registered listener.
        await bus.publish(ResourceUpdated(uri="gramps://changes/leak"))
        assert seen == []
        assert bus.listener_counts()
    finally:
        unsubscribe()


@pytest.mark.anyio
async def test_review_events_do_not_cross_trees(
    fake_api, monkeypatch, tmp_path
) -> None:
    """A real review action on tree B must not notify a tree-A listener."""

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
        _configure(monkeypatch, f"{base}/introspect", tmp_path / "data")
        # This G0 test asserts private per-user review delivery.  WS7's
        # shared tree semantics are covered by the collaboration suite.
        monkeypatch.setenv("GRAMPS_MCP_COLLABORATION_BACKEND", "file")
        api_url = os.environ["GRAMPS_API_URL"]
        app = build_server(
            enable_writes=True,
            transport="streamable-http",
            toolsets=frozenset({"review"}),
            credential_provider=_provider_for(api_url, "alice", "bob"),
        ).streamable_http_app()
        uri = review_queue_uri()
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
                    result = await bob.call_tool(
                        "gramps_propose_create",
                        {
                            "object_type": "person",
                            "data": {
                                "primary_name": {
                                    "first_name": "Tree",
                                    "surname_list": [
                                        {"surname": "Private"}
                                    ],
                                }
                            },
                        },
                    )
                    assert result.is_error is False
                    started = time.monotonic()
                    event_b = await _next_event(bob_sub)
                    event_a = await _next_event(alice_sub, timeout=0.5)
                    elapsed = time.monotonic() - started
                    assert event_b is not None
                    assert event_b.uri == uri
                    assert event_a is None
                    # The non-recipient's stream stays silent for the full
                    # bounded wait, so tree-B review activity is not observable
                    # through tree A's listener or through a timing side channel.
                    assert elapsed >= 0.45
    finally:
        stop()

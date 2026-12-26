from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, cast

import anyio
import pytest
from mcp.server.context import ServerRequestContext
from mcp.shared.exceptions import MCPError
from mcp_types import INVALID_REQUEST

from gramps_mcp.abuse import (
    IP_CHECKED_SCOPE_KEY,
    LIMIT_IP_CONCURRENCY,
    LIMIT_IP_RATE,
    LIMIT_STATE_CAPACITY,
    LIMIT_USER_BUDGET,
    LIMIT_USER_CONCURRENCY,
    LIMIT_USER_RATE,
    PRINCIPAL_METHODS,
    SCOPE_IP,
    SCOPE_USER,
    ConcurrencyLimiter,
    IPAbuseASGIMiddleware,
    IPAbuseMiddleware,
    PrincipalAbuseMiddleware,
    RequestBudgetLimiter,
    TokenBucketLimiter,
    _buffer_body,
    _classify_jsonrpc,
    build_abuse_policy,
    limit_error,
    parse_trusted_proxies,
    principal_key,
    resolve_client_ip,
)
from gramps_mcp.config import AbuseConfig
from gramps_mcp.identity import (
    SERVICE_ISSUER,
    Principal,
    ResolvedContext,
    TenantContext,
    TenantId,
    UserId,
    reset_resolved_context,
    set_resolved_context,
)


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeClient:
    def __init__(self, host: str) -> None:
        self.host = host


class FakeRequest:
    def __init__(self, host: str | None, headers: dict[str, str] | None = None):
        self.client = FakeClient(host) if host is not None else None
        self.headers = headers or {}
        self.scope: dict[str, Any] = {}


def make_ctx(
    method: str,
    *,
    request: Any = None,
    request_id: int | None = 1,
    params: dict[str, Any] | None = None,
) -> ServerRequestContext[Any, Any]:
    return ServerRequestContext(
        session=cast(Any, None),
        lifespan_context={},
        protocol_version="2025-06-18",
        method=method,
        params=params or {},
        request_id=request_id,
        request=request,
    )


def make_resolved(
    *,
    issuer: str = "https://idp.example.com",
    subject: str = "alice",
    service: bool = False,
    tree_id: str = "tree1",
) -> ResolvedContext:
    if service:
        principal = Principal(
            user_id=UserId(SERVICE_ISSUER, "service:test"),
            client_id="static",
            auth_method="static",
            service=True,
            service_principal="service:test",
        )
    else:
        principal = Principal(
            user_id=UserId(issuer, subject),
            client_id="client",
            auth_method="introspection",
            claims={"sub": subject, "access_token": "secret-token"},
        )
    tenant = TenantContext(
        tenant_id=TenantId("https://gramps.example.com", tree_id),
        principal=principal,
        identity_mode="service" if service else "per-user",
    )
    return ResolvedContext(tenant=tenant, client=object(), paths=None)  # type: ignore[arg-type]


async def run_chain(
    middlewares: list[Any],
    ctx: ServerRequestContext[Any, Any],
    terminal: Any,
) -> Any:
    async def call_next(current: ServerRequestContext[Any, Any]) -> Any:
        return await terminal(current)

    call = call_next
    for middleware in reversed(middlewares):
        previous = call

        async def call(
            current: ServerRequestContext[Any, Any],
            middleware: Any = middleware,
            previous: Any = previous,
        ) -> Any:
            return await middleware(current, previous)

    return await call(ctx)


# ---------------------------------------------------------------------------
# Token buckets


@pytest.mark.anyio
async def test_token_bucket_burst_and_refill() -> None:
    clock = FakeClock()
    limiter = TokenBucketLimiter(
        rate_per_minute=60, burst=3, clock=clock
    )
    assert (await limiter.check("alice")).allowed
    assert (await limiter.check("alice")).allowed
    assert (await limiter.check("alice")).allowed
    denied = await limiter.check("alice")
    assert not denied.allowed
    assert denied.limit == LIMIT_USER_RATE
    assert denied.scope == SCOPE_USER
    assert denied.retry_after_seconds == pytest.approx(1.0)

    clock.advance(1.0)
    assert (await limiter.check("alice")).allowed


@pytest.mark.anyio
async def test_token_bucket_is_isolated_per_key() -> None:
    clock = FakeClock()
    limiter = TokenBucketLimiter(
        rate_per_minute=60, burst=1, clock=clock
    )
    assert (await limiter.check("alice")).allowed
    assert not (await limiter.check("alice")).allowed
    assert (await limiter.check("bob")).allowed


@pytest.mark.anyio
async def test_token_bucket_is_bounded_and_expires_idle_keys() -> None:
    clock = FakeClock()
    limiter = TokenBucketLimiter(
        rate_per_minute=60,
        burst=1,
        max_keys=3,
        ttl=10.0,
        clock=clock,
    )
    for key in ("a", "b", "c", "d"):
        await limiter.check(key)
    assert len(limiter) == 3
    assert "a" not in limiter.keys()

    clock.advance(100.0)
    await limiter.sweep()
    assert len(limiter) == 0


# ---------------------------------------------------------------------------
# Concurrency


@pytest.mark.anyio
async def test_concurrency_release_and_isolation() -> None:
    clock = FakeClock()
    limiter = ConcurrencyLimiter(limit=1, clock=clock)
    assert (await limiter.acquire("alice")).allowed
    denied = await limiter.acquire("alice")
    assert not denied.allowed
    assert denied.limit == LIMIT_USER_CONCURRENCY
    assert (await limiter.acquire("bob")).allowed

    await limiter.release("alice")
    await limiter.release("alice")  # idempotent; never negative
    assert limiter.in_use("alice") == 0
    assert (await limiter.acquire("alice")).allowed


@pytest.mark.anyio
async def test_concurrency_state_is_bounded_and_fails_closed() -> None:
    clock = FakeClock()
    limiter = ConcurrencyLimiter(limit=1, max_keys=2, clock=clock)
    assert (await limiter.acquire("a")).allowed
    assert (await limiter.acquire("b")).allowed
    denied = await limiter.acquire("c")
    assert not denied.allowed
    assert denied.limit == LIMIT_STATE_CAPACITY

    await limiter.release("a")
    assert (await limiter.acquire("c")).allowed
    assert len(limiter) == 2


# ---------------------------------------------------------------------------
# Budgets


@pytest.mark.anyio
async def test_budget_is_per_user_and_resets_each_window() -> None:
    clock = FakeClock()
    limiter = RequestBudgetLimiter(limit=2, clock=clock)
    assert (await limiter.check("alice")).allowed
    assert (await limiter.check("alice")).allowed
    denied = await limiter.check("alice")
    assert not denied.allowed
    assert denied.limit == LIMIT_USER_BUDGET
    assert denied.retry_after_seconds == pytest.approx(3600.0)

    assert (await limiter.check("bob")).allowed

    clock.advance(3599.0)
    assert not (await limiter.check("alice")).allowed
    clock.advance(1.0)
    assert (await limiter.check("alice")).allowed


# ---------------------------------------------------------------------------
# Policy validation and proxy handling


def test_local_policy_defaults_disabled() -> None:
    policy = build_abuse_policy(AbuseConfig(), identity_mode="local")
    assert not policy.enabled
    assert policy.ip_rate is None
    assert policy.user_rate is None


def test_multi_user_defaults_are_safe_and_enabled() -> None:
    policy = build_abuse_policy(AbuseConfig(), identity_mode="service")
    assert policy.enabled
    assert policy.user_rate is not None
    assert policy.user_rate.burst == 20
    assert policy.user_concurrency is not None
    assert policy.user_concurrency.limit == 4
    assert policy.ip_rate is not None
    assert policy.ip_rate.rate_per_second == pytest.approx(2.0)
    assert policy.user_budget is not None
    assert policy.user_budget.limit == 2000


def test_multi_user_rejects_zero_policy() -> None:
    with pytest.raises(ValueError, match="non-zero"):
        build_abuse_policy(
            AbuseConfig(user_rate_per_minute=0),
            identity_mode="service",
        )
    with pytest.raises(ValueError, match="requires abuse controls"):
        build_abuse_policy(
            AbuseConfig(enabled=False), identity_mode="service"
        )


def test_multi_user_unlimited_override_warns(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING):
        policy = build_abuse_policy(
            AbuseConfig(
                user_rate_per_minute=0,
                allow_unlimited=True,
            ),
            identity_mode="service",
        )
    assert policy.enabled
    assert policy.user_rate is None
    assert policy.user_concurrency is not None
    assert "SECURITY WARNING" in caplog.text
    assert "user_rate_per_minute" in caplog.text


def test_trusted_proxy_requires_peer_cidr_and_parses_right_to_left() -> None:
    trusted = parse_trusted_proxies(["10.0.0.0/8", "192.168.1.1"])
    # Untrusted peer: spoofed forwarding header is ignored.
    spoofed = FakeRequest(
        "203.0.113.10", {"x-forwarded-for": "198.51.100.7"}
    )
    assert resolve_client_ip(spoofed, trusted) == "203.0.113.10"

    # Trusted peer: right-to-left, skipping trusted proxies.
    request = FakeRequest(
        "10.1.2.3",
        {"x-forwarded-for": "198.51.100.7, 10.2.3.4"},
    )
    assert resolve_client_ip(request, trusted) == "198.51.100.7"

    # Proxy-collapsed: no forwarding header -> the proxy peer is the key.
    collapsed = FakeRequest("192.168.1.1")
    assert resolve_client_ip(collapsed, trusted) == "192.168.1.1"

    # Malformed chain falls back to the socket peer.
    malformed = FakeRequest(
        "10.1.2.3", {"x-forwarded-for": "not-an-ip, 10.2.3.4"}
    )
    assert resolve_client_ip(malformed, trusted) == "10.1.2.3"


def test_principal_key_separates_users_and_unifies_service() -> None:
    tenant = TenantId("https://gramps.example.com", "tree1")
    alice = principal_key(tenant, UserId("https://idp.example.com", "alice"))
    bob = principal_key(tenant, UserId("https://idp.example.com", "bob"))
    assert alice != bob

    service_user = UserId(SERVICE_ISSUER, "service:test")
    assert principal_key(tenant, service_user) == principal_key(
        tenant, service_user
    )
    assert principal_key(None, service_user) == (
        "local",
        "local",
        SERVICE_ISSUER,
        "service:test",
    )


# ---------------------------------------------------------------------------
# Middleware ordering and error behavior


class FakeIdentityMiddleware:
    def __init__(self, resolver: Any) -> None:
        self.resolver = resolver
        self.calls = 0

    async def __call__(self, ctx: Any, call_next: Any) -> Any:
        self.calls += 1
        resolved = self.resolver(ctx)
        token = set_resolved_context(resolved)
        try:
            return await call_next(ctx)
        finally:
            reset_resolved_context(token)


@pytest.mark.anyio
async def test_ip_limiter_runs_before_identity_for_initialize() -> None:
    clock = FakeClock()
    policy = build_abuse_policy(
        AbuseConfig(
            enabled=True,
            ip_rate_per_minute=1,
            ip_concurrency=0,
            user_rate_per_minute=0,
            user_burst=0,
            user_concurrency=0,
            user_budget_per_hour=0,
            allow_unlimited=True,
        ),
        identity_mode="per-user",
        clock=clock,
    )
    identity = FakeIdentityMiddleware(lambda ctx: make_resolved())
    ip_middleware = IPAbuseMiddleware(policy)
    principal = PrincipalAbuseMiddleware(policy)
    ctx = make_ctx("initialize", request=FakeRequest("203.0.113.5"))

    async def terminal(_ctx: Any) -> str:
        return "ok"

    assert await run_chain([ip_middleware, identity, principal], ctx, terminal) == "ok"
    with pytest.raises(MCPError) as caught:
        await run_chain([ip_middleware, identity, principal], ctx, terminal)
    assert caught.value.data["limit"] == LIMIT_IP_RATE
    assert caught.value.data["scope"] == SCOPE_IP
    # The second request never reached identity resolution.
    assert identity.calls == 1


@pytest.mark.anyio
async def test_principal_limit_is_keyed_by_resolved_subject() -> None:
    clock = FakeClock()
    policy = build_abuse_policy(
        AbuseConfig(
            enabled=True,
            ip_rate_per_minute=0,
            ip_concurrency=0,
            user_rate_per_minute=1,
            user_burst=1,
            user_concurrency=0,
            user_budget_per_hour=0,
            allow_unlimited=True,
        ),
        identity_mode="per-user",
        clock=clock,
    )

    def resolve(ctx: Any) -> ResolvedContext:
        return make_resolved(subject=ctx.params["subject"])

    identity = FakeIdentityMiddleware(resolve)
    ip_middleware = IPAbuseMiddleware(policy)
    principal = PrincipalAbuseMiddleware(policy)

    async def terminal(_ctx: Any) -> str:
        return "ok"

    alice = make_ctx("tools/call", params={"subject": "alice"})
    bob = make_ctx("tools/call", params={"subject": "bob"})
    assert await run_chain([ip_middleware, identity, principal], alice, terminal) == "ok"
    with pytest.raises(MCPError):
        await run_chain([ip_middleware, identity, principal], alice, terminal)
    # Bob has an independent bucket even though Alice is exhausted.
    assert await run_chain([ip_middleware, identity, principal], bob, terminal) == "ok"


@pytest.mark.anyio
async def test_service_callers_share_service_principal_limit() -> None:
    clock = FakeClock()
    policy = build_abuse_policy(
        AbuseConfig(
            enabled=True,
            ip_rate_per_minute=0,
            ip_concurrency=0,
            user_rate_per_minute=1,
            user_burst=1,
            user_concurrency=0,
            user_budget_per_hour=0,
            allow_unlimited=True,
        ),
        identity_mode="service",
        clock=clock,
    )
    identity = FakeIdentityMiddleware(lambda ctx: make_resolved(service=True))
    ip_middleware = IPAbuseMiddleware(policy)
    principal = PrincipalAbuseMiddleware(policy)

    async def terminal(_ctx: Any) -> str:
        return "ok"

    # stdio has no socket peer, so the IP stage is a no-op; both callers
    # still share the resolved service principal's bucket.
    first = make_ctx("tools/list", request=None)
    second = make_ctx("tools/list", request=None)
    assert (
        await run_chain(
            [ip_middleware, identity, principal], first, terminal
        )
        == "ok"
    )
    with pytest.raises(MCPError):
        await run_chain(
            [ip_middleware, identity, principal], second, terminal
        )


@pytest.mark.anyio
async def test_concurrency_released_on_success_error_and_cancellation() -> None:
    clock = FakeClock()
    policy = build_abuse_policy(
        AbuseConfig(
            enabled=True,
            ip_rate_per_minute=0,
            ip_concurrency=0,
            user_rate_per_minute=0,
            user_burst=0,
            user_concurrency=1,
            user_budget_per_hour=0,
            allow_unlimited=True,
        ),
        identity_mode="local",
        clock=clock,
    )
    principal = PrincipalAbuseMiddleware(policy)
    ctx = make_ctx("tools/call")
    key = ("local", "local", "local", "local")

    async def ok(_ctx: Any) -> str:
        assert policy.user_concurrency is not None
        assert policy.user_concurrency.in_use(key) == 1
        return "ok"

    async def fail(_ctx: Any) -> str:
        raise RuntimeError("boom")

    async def cancel(_ctx: Any) -> str:
        raise asyncio.CancelledError

    assert await principal(ctx, ok) == "ok"
    assert policy.user_concurrency is not None
    assert policy.user_concurrency.in_use(key) == 0

    with pytest.raises(RuntimeError):
        await principal(ctx, fail)
    assert policy.user_concurrency.in_use(key) == 0

    with pytest.raises(asyncio.CancelledError):
        await principal(ctx, cancel)
    assert policy.user_concurrency.in_use(key) == 0
    assert await principal(ctx, ok) == "ok"


@pytest.mark.anyio
async def test_listen_stream_holds_principal_concurrency_slot() -> None:
    clock = FakeClock()
    policy = build_abuse_policy(
        AbuseConfig(
            enabled=True,
            ip_rate_per_minute=0,
            ip_concurrency=0,
            user_rate_per_minute=0,
            user_burst=0,
            user_concurrency=1,
            user_budget_per_hour=0,
            allow_unlimited=True,
        ),
        identity_mode="local",
        clock=clock,
    )
    principal = PrincipalAbuseMiddleware(policy)
    ctx = make_ctx("subscriptions/listen")

    async def stream(_ctx: Any) -> str:
        assert policy.user_concurrency is not None
        assert policy.user_concurrency.in_use(
            ("local", "local", "local", "local")
        ) == 1
        return "closed"

    assert await principal(ctx, stream) == "closed"
    assert policy.user_concurrency is not None
    assert policy.user_concurrency.in_use(
        ("local", "local", "local", "local")
    ) == 0


@pytest.mark.anyio
async def test_limit_errors_do_not_leak_tokens_or_subjects() -> None:
    clock = FakeClock()
    policy = build_abuse_policy(
        AbuseConfig(
            enabled=True,
            ip_rate_per_minute=0,
            ip_concurrency=0,
            user_rate_per_minute=1,
            user_burst=1,
            user_concurrency=0,
            user_budget_per_hour=0,
            allow_unlimited=True,
        ),
        identity_mode="per-user",
        clock=clock,
    )
    resolved = make_resolved(subject="alice-secret-subject")
    token = set_resolved_context(resolved)
    try:
        principal = PrincipalAbuseMiddleware(policy)
        ctx = make_ctx("tools/call")

        async def terminal(_ctx: Any) -> str:
            return "ok"

        assert await principal(ctx, terminal) == "ok"
        with pytest.raises(MCPError) as caught:
            await principal(ctx, terminal)
    finally:
        reset_resolved_context(token)

    error = caught.value
    assert error.data["limit"] == LIMIT_USER_RATE
    assert error.data["scope"] == SCOPE_USER
    assert isinstance(error.data["retry_after_seconds"], int)
    assert error.data["retry_after_seconds"] >= 1
    rendered = f"{error.message} {error.data!r}"
    assert "alice-secret-subject" not in rendered
    assert "secret-token" not in rendered


@pytest.mark.anyio
async def test_stdio_context_bypasses_ip_limiter_without_peer() -> None:
    policy = build_abuse_policy(
        AbuseConfig(
            enabled=True,
            ip_rate_per_minute=1,
            ip_concurrency=1,
            user_rate_per_minute=0,
            user_burst=0,
            user_concurrency=0,
            user_budget_per_hour=0,
            allow_unlimited=True,
        ),
        identity_mode="local",
    )
    middleware = IPAbuseMiddleware(policy)
    ctx = make_ctx("initialize", request=None)

    async def terminal(_ctx: Any) -> str:
        return "ok"

    assert await middleware(ctx, terminal) == "ok"


@pytest.mark.anyio
async def test_permit_release_is_idempotent_and_isolated() -> None:
    limiter = ConcurrencyLimiter(limit=1)
    first = await limiter.acquire("k")
    assert first.permit is not None
    await limiter.release(first.permit)
    assert limiter.in_use("k") == 0

    second = await limiter.acquire("k")
    assert second.permit is not None
    # A late duplicate release of the first request must not free the
    # second request's slot.
    await limiter.release(first.permit)
    assert limiter.in_use("k") == 1
    await limiter.release(second.permit)
    assert limiter.in_use("k") == 0


@pytest.mark.anyio
async def test_concurrency_release_survives_anyio_cancellation() -> None:
    limiter = ConcurrencyLimiter(limit=1)
    acquired = await limiter.acquire("k")
    assert acquired.permit is not None
    await limiter._lock.acquire()
    started = anyio.Event()

    async def releaser() -> None:
        with anyio.CancelScope() as scope:
            started.set()
            scope.cancel()
            await limiter.release(acquired.permit)

    async with anyio.create_task_group() as tg:
        tg.start_soon(releaser)
        await started.wait()
        # Let the cancelled task reach the contended lock, then release it.
        await anyio.sleep(0.05)
        limiter._lock.release()

    assert limiter.in_use("k") == 0


@pytest.mark.anyio
async def test_release_survives_raw_asyncio_cancellation() -> None:
    limiter = ConcurrencyLimiter(limit=1)
    acquired = await limiter.acquire("k")
    assert acquired.permit is not None
    await limiter._lock.acquire()
    task = asyncio.create_task(limiter.release(acquired.permit))
    await asyncio.sleep(0.01)
    task.cancel()
    await asyncio.sleep(0.01)
    limiter._lock.release()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert limiter.in_use("k") == 0


@pytest.mark.anyio
async def test_ip_middleware_release_survives_anyio_cancellation() -> None:
    policy = build_abuse_policy(
        AbuseConfig(
            enabled=True,
            ip_rate_per_minute=0,
            ip_concurrency=1,
            user_rate_per_minute=0,
            user_burst=0,
            user_concurrency=0,
            user_budget_per_hour=0,
            allow_unlimited=True,
        ),
        identity_mode="local",
    )
    middleware = IPAbuseMiddleware(policy)
    ctx = make_ctx("tools/call", request=FakeRequest("203.0.113.5"))
    started = anyio.Event()
    scope_box: dict[str, anyio.CancelScope] = {}

    async def terminal(_ctx: Any) -> str:
        started.set()
        await anyio.sleep_forever()
        return "unreachable"

    async def request() -> None:
        with anyio.CancelScope() as scope:
            scope_box["scope"] = scope
            await middleware(ctx, terminal)

    async with anyio.create_task_group() as tg:
        tg.start_soon(request)
        await started.wait()
        assert policy.ip_concurrency is not None
        await policy.ip_concurrency._lock.acquire()
        scope_box["scope"].cancel()
        await anyio.sleep(0.05)
        policy.ip_concurrency._lock.release()

    assert policy.ip_concurrency is not None
    assert policy.ip_concurrency.in_use("203.0.113.5") == 0


@pytest.mark.anyio
async def test_principal_middleware_release_survives_anyio_cancellation() -> None:
    policy = build_abuse_policy(
        AbuseConfig(
            enabled=True,
            ip_rate_per_minute=0,
            ip_concurrency=0,
            user_rate_per_minute=0,
            user_burst=0,
            user_concurrency=1,
            user_budget_per_hour=0,
            allow_unlimited=True,
        ),
        identity_mode="local",
    )
    middleware = PrincipalAbuseMiddleware(policy)
    ctx = make_ctx("tools/call")
    key = ("local", "local", "local", "local")
    started = anyio.Event()
    scope_box: dict[str, anyio.CancelScope] = {}

    async def terminal(_ctx: Any) -> str:
        started.set()
        await anyio.sleep_forever()
        return "unreachable"

    async def request() -> None:
        with anyio.CancelScope() as scope:
            scope_box["scope"] = scope
            await middleware(ctx, terminal)

    async with anyio.create_task_group() as tg:
        tg.start_soon(request)
        await started.wait()
        assert policy.user_concurrency is not None
        await policy.user_concurrency._lock.acquire()
        scope_box["scope"].cancel()
        await anyio.sleep(0.05)
        policy.user_concurrency._lock.release()

    assert policy.user_concurrency is not None
    assert policy.user_concurrency.in_use(key) == 0


@pytest.mark.anyio
async def test_ip_notifications_do_not_consume_tokens_or_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    policy = build_abuse_policy(
        AbuseConfig(
            enabled=True,
            ip_rate_per_minute=1,
            ip_concurrency=1,
            user_rate_per_minute=0,
            user_burst=0,
            user_concurrency=0,
            user_budget_per_hour=0,
            allow_unlimited=True,
        ),
        identity_mode="local",
    )
    middleware = IPAbuseMiddleware(policy)
    notification = make_ctx(
        "notifications/initialized",
        request=FakeRequest("203.0.113.5"),
        request_id=None,
    )

    async def terminal(_ctx: Any) -> str:
        return "ok"

    with caplog.at_level(logging.ERROR):
        assert await middleware(notification, terminal) == "ok"
    # The notification did not consume the only token.
    request = make_ctx(
        "initialize", request=FakeRequest("203.0.113.5")
    )
    assert await middleware(request, terminal) == "ok"
    assert not [
        record
        for record in caplog.records
        if record.levelno >= logging.ERROR
    ]


def test_caller_visible_policy_omits_proxy_and_override_details() -> None:
    policy = build_abuse_policy(
        AbuseConfig(
            trusted_proxies=("10.0.0.0/8",),
            allow_unlimited=True,
        ),
        identity_mode="service",
    )
    summary = policy.describe()
    assert summary["enabled"] is True
    assert summary["limits"]["user_rate_per_minute"] == 60
    assert "trusted_proxies" not in summary
    assert "allow_unlimited" not in summary
    assert "unlimited_limits" not in summary


@pytest.mark.anyio
async def test_buffer_body_hard_cap_stops_reading() -> None:
    chunk = b"x" * (256 * 1024)
    remaining = [chunk] * 9
    calls = 0

    async def receive() -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if remaining:
            return {
                "type": "http.request",
                "body": remaining.pop(0),
                "more_body": True,
            }
        return {"type": "http.request", "body": b"", "more_body": False}

    messages, body = await _buffer_body(receive, limit=1024 * 1024)
    assert body is None
    assert len(messages) == 4
    assert sum(len(item["body"]) for item in messages) == 1024 * 1024
    # The fifth chunk is never read.
    assert calls == 4


@pytest.mark.anyio
async def test_buffer_body_drops_oversized_chunk_without_retaining() -> None:
    async def receive() -> dict[str, Any]:
        return {
            "type": "http.request",
            "body": b"x" * (2 * 1024 * 1024),
            "more_body": False,
        }

    messages, body = await _buffer_body(receive, limit=1024 * 1024)
    assert messages == []
    assert body is None


def test_deeply_nested_json_is_not_a_notification() -> None:
    body = b"[" * 100_000 + b"]" * 100_000
    assert _classify_jsonrpc(body) == (False, None)


def _asgi_policy(**overrides: Any):
    values: dict[str, Any] = {
        "enabled": True,
        "ip_rate_per_minute": 1000,
        "ip_concurrency": 0,
        "user_rate_per_minute": 0,
        "user_burst": 0,
        "user_concurrency": 0,
        "user_budget_per_hour": 0,
        "allow_unlimited": True,
    }
    values.update(overrides)
    return build_abuse_policy(
        AbuseConfig(**values), identity_mode="service"
    )


class _RecordingApp:
    def __init__(self) -> None:
        self.calls = 0

    async def __call__(
        self,
        scope: dict[str, Any],
        receive: Any,
        send: Any,
    ) -> None:
        self.calls += 1
        await send(
            {"type": "http.response.start", "status": 200, "headers": []}
        )
        await send({"type": "http.response.body", "body": b"ok"})


def _http_scope(
    *,
    headers: list[tuple[bytes, bytes]],
    client: tuple[str, int] = ("203.0.113.5", 12345),
) -> dict[str, Any]:
    return {
        "type": "http",
        "path": "/mcp",
        "method": "POST",
        "headers": headers,
        "client": client,
    }


@pytest.mark.anyio
async def test_asgi_rejects_declared_oversized_body_without_reading() -> None:
    app = _RecordingApp()
    middleware = IPAbuseASGIMiddleware(
        app,
        policy=_asgi_policy(),
        paths=("/mcp",),
        max_body_size=1024,
    )
    scope = _http_scope(
        headers=[
            (b"content-type", b"application/json"),
            (b"content-length", b"100000000"),
        ]
    )
    reads = 0

    async def receive() -> dict[str, Any]:
        nonlocal reads
        reads += 1
        return {"type": "http.request", "body": b"", "more_body": False}

    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    await middleware(scope, receive, send)
    assert reads == 0
    assert app.calls == 0
    assert sent[0]["status"] == 413


@pytest.mark.anyio
async def test_asgi_chunked_body_stops_at_cap() -> None:
    app = _RecordingApp()
    middleware = IPAbuseASGIMiddleware(
        app,
        policy=_asgi_policy(),
        paths=("/mcp",),
        max_body_size=1024,
        body_timeout=1.0,
    )
    scope = _http_scope(
        headers=[(b"content-type", b"application/json")]
    )
    reads = 0

    async def receive() -> dict[str, Any]:
        nonlocal reads
        reads += 1
        return {
            "type": "http.request",
            "body": b"x" * 512,
            "more_body": True,
        }

    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    await middleware(scope, receive, send)
    assert reads == 2
    assert app.calls == 0
    assert sent[0]["status"] == 413


@pytest.mark.anyio
async def test_asgi_large_body_is_admitted_before_read() -> None:
    app = _RecordingApp()
    policy = _asgi_policy(ip_rate_per_minute=1)
    middleware = IPAbuseASGIMiddleware(
        app,
        policy=policy,
        paths=("/mcp",),
        max_body_size=4 * 1024 * 1024,
        body_timeout=1.0,
    )
    body = b"x" * (64 * 1024 + 1)
    scope = _http_scope(
        headers=[
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode("ascii")),
        ]
    )

    async def first_receive() -> dict[str, Any]:
        return {
            "type": "http.request",
            "body": body,
            "more_body": False,
        }

    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    await middleware(scope, first_receive, send)
    assert app.calls == 1

    # The IP bucket is now empty; the next large request is rejected before
    # its body is read.
    reads = 0

    async def second_receive() -> dict[str, Any]:
        nonlocal reads
        reads += 1
        return {"type": "http.request", "body": b"", "more_body": False}

    sent.clear()
    await middleware(scope, second_receive, send)
    assert reads == 0
    assert sent[0]["status"] == 429


@pytest.mark.anyio
async def test_asgi_slow_small_body_consumes_ip_capacity() -> None:
    app = _RecordingApp()
    policy = _asgi_policy(
        ip_rate_per_minute=1, ip_concurrency=1
    )
    middleware = IPAbuseASGIMiddleware(
        app,
        policy=policy,
        paths=("/mcp",),
        body_timeout=0.2,
    )
    scope = _http_scope(
        headers=[
            (b"content-type", b"application/json"),
            (b"content-length", b"100"),
        ]
    )

    async def slow_receive() -> dict[str, Any]:
        await anyio.sleep(1.0)
        return {
            "type": "http.request",
            "body": b"{",
            "more_body": True,
        }

    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    task = asyncio.create_task(middleware(scope, slow_receive, send))
    await anyio.sleep(0.05)
    # The slow body holds a concurrency permit while it is being read.
    assert policy.ip_concurrency is not None
    assert policy.ip_concurrency.in_use("203.0.113.5") == 1
    await task
    assert sent[0]["status"] == 408
    assert policy.ip_concurrency.in_use("203.0.113.5") == 0
    # The timed-out request still consumed the only rate token.
    assert policy.ip_rate is not None
    assert policy.ip_rate.keys() == ("203.0.113.5",)

    reads = 0

    async def normal_receive() -> dict[str, Any]:
        nonlocal reads
        reads += 1
        return {
            "type": "http.request",
            "body": b'{"jsonrpc":"2.0","id":1,"method":"initialize"}',
            "more_body": False,
        }

    sent.clear()
    await middleware(scope, normal_receive, send)
    assert reads == 0
    assert sent[0]["status"] == 429


@pytest.mark.anyio
async def test_asgi_notification_refunds_admission() -> None:
    app = _RecordingApp()
    policy = _asgi_policy(
        ip_rate_per_minute=1, ip_concurrency=1
    )
    middleware = IPAbuseASGIMiddleware(
        app,
        policy=policy,
        paths=("/mcp",),
    )
    notification = (
        b'{"jsonrpc":"2.0","method":"notifications/initialized"}'
    )
    scope = _http_scope(
        headers=[
            (b"content-type", b"application/json"),
            (b"content-length", str(len(notification)).encode("ascii")),
        ]
    )

    async def receive_notification() -> dict[str, Any]:
        return {
            "type": "http.request",
            "body": notification,
            "more_body": False,
        }

    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    await middleware(scope, receive_notification, send)
    assert app.calls == 1
    assert policy.ip_concurrency is not None
    assert policy.ip_concurrency.in_use("203.0.113.5") == 0

    # The rate token and concurrency permit were refunded, so a normal
    # request from the same IP still succeeds.
    request_body = (
        b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}'
    )
    request_scope = _http_scope(
        headers=[
            (b"content-type", b"application/json"),
            (b"content-length", str(len(request_body)).encode("ascii")),
        ]
    )

    async def receive_request() -> dict[str, Any]:
        return {
            "type": "http.request",
            "body": request_body,
            "more_body": False,
        }

    await middleware(request_scope, receive_request, send)
    assert app.calls == 2


@pytest.mark.anyio
async def test_asgi_receive_exception_releases_permit() -> None:
    app = _RecordingApp()
    policy = _asgi_policy(ip_concurrency=1)
    middleware = IPAbuseASGIMiddleware(
        app,
        policy=policy,
        paths=("/mcp",),
    )
    scope = _http_scope(
        headers=[
            (b"content-type", b"application/json"),
            (b"content-length", b"100"),
        ]
    )
    reads = 0

    async def receive() -> dict[str, Any]:
        nonlocal reads
        reads += 1
        if reads == 1:
            return {
                "type": "http.request",
                "body": b"{",
                "more_body": True,
            }
        raise RuntimeError("simulated transport failure")

    async def send(_message: dict[str, Any]) -> None:
        return None

    with pytest.raises(RuntimeError, match="simulated transport failure"):
        await middleware(scope, receive, send)
    assert policy.ip_concurrency is not None
    assert policy.ip_concurrency.in_use("203.0.113.5") == 0


@pytest.mark.anyio
async def test_asgi_send_exception_releases_permit() -> None:
    app = _RecordingApp()
    policy = _asgi_policy(ip_concurrency=1)
    middleware = IPAbuseASGIMiddleware(
        app,
        policy=policy,
        paths=("/mcp",),
        body_timeout=0.01,
    )
    scope = _http_scope(
        headers=[(b"content-type", b"application/json")]
    )

    async def receive() -> dict[str, Any]:
        await anyio.sleep(1.0)
        return {"type": "http.request", "body": b"{}", "more_body": False}

    async def send(_message: dict[str, Any]) -> None:
        raise RuntimeError("simulated send failure")

    with pytest.raises(RuntimeError, match="simulated send failure"):
        await middleware(scope, receive, send)
    assert policy.ip_concurrency is not None
    assert policy.ip_concurrency.in_use("203.0.113.5") == 0


@pytest.mark.anyio
async def test_asgi_body_read_times_out() -> None:
    app = _RecordingApp()
    middleware = IPAbuseASGIMiddleware(
        app,
        policy=_asgi_policy(),
        paths=("/mcp",),
        body_timeout=0.01,
    )
    scope = _http_scope(
        headers=[(b"content-type", b"application/json")]
    )

    async def receive() -> dict[str, Any]:
        await anyio.sleep(1.0)
        return {"type": "http.request", "body": b"{}", "more_body": False}

    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    started = time.monotonic()
    await middleware(scope, receive, send)
    elapsed = time.monotonic() - started
    assert elapsed < 0.5
    assert sent[0]["status"] == 408
    assert app.calls == 0


def test_server_import_disables_uvicorn_proxy_header_trust() -> None:
    import uvicorn

    from gramps_mcp import server as server_module  # noqa: F401

    config = uvicorn.Config(
        lambda _scope, _receive, _send: None,
        host="127.0.0.1",
        port=0,
    )
    assert config.proxy_headers is True
    assert config.forwarded_allow_ips == ""


# ---------------------------------------------------------------------------
# Additional WS5 independent coverage: policy, refund, and state bounds


@pytest.mark.parametrize(
    "field",
    [
        "user_rate_per_minute",
        "user_burst",
        "user_concurrency",
        "ip_rate_per_minute",
        "ip_concurrency",
        "user_budget_per_hour",
    ],
)
def test_multi_user_rejects_each_zero_limit(field: str) -> None:
    with pytest.raises(ValueError, match="non-zero"):
        build_abuse_policy(
            AbuseConfig(**{field: 0}), identity_mode="service"
        )


def test_multi_user_defaults_include_ip_concurrency() -> None:
    policy = build_abuse_policy(AbuseConfig(), identity_mode="service")
    assert policy.ip_concurrency is not None
    assert policy.ip_concurrency.limit == 32


def test_local_explicit_zero_limits_are_unlimited_without_error() -> None:
    policy = build_abuse_policy(
        AbuseConfig(
            enabled=True,
            user_rate_per_minute=0,
            user_burst=0,
            user_concurrency=0,
            ip_rate_per_minute=0,
            ip_concurrency=0,
            user_budget_per_hour=0,
        ),
        identity_mode="local",
    )
    assert policy.enabled
    assert policy.ip_rate is None
    assert policy.ip_concurrency is None
    assert policy.user_rate is None
    assert policy.user_concurrency is None
    assert policy.user_budget is None
    assert set(policy.describe()["limits"].values()) == {0}


@pytest.mark.parametrize("kwargs", [{"max_keys": 0}, {"key_ttl": 0}])
def test_invalid_state_bounds_rejected(kwargs: dict[str, int]) -> None:
    with pytest.raises(ValueError):
        build_abuse_policy(AbuseConfig(**kwargs), identity_mode="local")


def test_invalid_trusted_proxy_rejected_at_startup() -> None:
    with pytest.raises(ValueError, match="invalid trusted proxy CIDR"):
        build_abuse_policy(
            AbuseConfig(
                trusted_proxies=("10.0.0.0/8", "not-a-cidr")
            ),
            identity_mode="service",
        )


@pytest.mark.anyio
async def test_token_bucket_refund_restores_capacity_without_exceeding_burst() -> (
    None
):
    clock = FakeClock()
    limiter = TokenBucketLimiter(
        rate_per_minute=60, burst=2, clock=clock
    )
    assert (await limiter.check("k")).allowed
    assert (await limiter.check("k")).allowed
    assert not (await limiter.check("k")).allowed

    await limiter.refund("k")
    assert (await limiter.check("k")).allowed
    assert not (await limiter.check("k")).allowed

    # Refunds are capped at the burst size.
    await limiter.refund("k", amount=10)
    assert (await limiter.check("k")).allowed
    assert (await limiter.check("k")).allowed
    assert not (await limiter.check("k")).allowed


@pytest.mark.anyio
async def test_token_bucket_refund_unknown_key_is_noop() -> None:
    limiter = TokenBucketLimiter(rate_per_minute=60, burst=1)
    await limiter.refund("missing")
    assert limiter.keys() == ()


@pytest.mark.anyio
async def test_budget_retry_after_counts_down_and_keys_are_isolated() -> None:
    clock = FakeClock()
    limiter = RequestBudgetLimiter(
        limit=1, window_seconds=60, clock=clock
    )
    assert (await limiter.check("alice")).allowed
    denied = await limiter.check("alice")
    assert not denied.allowed
    assert denied.retry_after_seconds == pytest.approx(60.0)

    clock.advance(30.0)
    denied = await limiter.check("alice")
    assert denied.retry_after_seconds == pytest.approx(30.0)
    assert (await limiter.check("bob")).allowed

    clock.advance(30.0)
    assert (await limiter.check("alice")).allowed


@pytest.mark.anyio
async def test_budget_state_is_bounded_and_expired_windows_reaped() -> None:
    clock = FakeClock()
    limiter = RequestBudgetLimiter(
        limit=1,
        window_seconds=10,
        max_keys=2,
        ttl=10,
        clock=clock,
    )
    for key in ("a", "b", "c"):
        await limiter.check(key)
    assert len(limiter) == 2

    clock.advance(11.0)
    await limiter.sweep()
    assert len(limiter) == 0


@pytest.mark.anyio
async def test_active_concurrency_entries_survive_ttl_sweep() -> None:
    clock = FakeClock()
    limiter = ConcurrencyLimiter(limit=1, ttl=10, clock=clock)
    acquired = await limiter.acquire("stream")
    assert acquired.permit is not None

    clock.advance(100.0)
    await limiter.sweep()
    assert len(limiter) == 1
    assert limiter.in_use("stream") == 1

    await limiter.release(acquired.permit)
    clock.advance(100.0)
    await limiter.sweep()
    assert len(limiter) == 0


@pytest.mark.anyio
async def test_permit_from_another_limiter_does_not_release_slot() -> None:
    first = ConcurrencyLimiter(limit=1)
    second = ConcurrencyLimiter(limit=1)
    first_permit = await first.acquire("k")
    second_permit = await second.acquire("k")
    assert first_permit.permit is not None
    assert second_permit.permit is not None

    await second.release(first_permit.permit)
    assert second.in_use("k") == 1
    await second.release(second_permit.permit)
    assert second.in_use("k") == 0


# ---------------------------------------------------------------------------
# Additional proxy parsing coverage


def test_parse_trusted_proxies_rejects_invalid_entries() -> None:
    with pytest.raises(ValueError, match="invalid trusted proxy CIDR"):
        parse_trusted_proxies(["10.0.0.0/8", "bad"])
    assert parse_trusted_proxies(["", "  "]) == ()
    assert parse_trusted_proxies(["::1/128"])


def test_resolve_client_ip_handles_chain_edges_and_ipv6() -> None:
    trusted = parse_trusted_proxies(["10.0.0.0/8", "::1/128"])
    # Empty header from a trusted peer falls back to the peer.
    assert (
        resolve_client_ip(
            FakeRequest("10.1.1.1", {"x-forwarded-for": "  "}), trusted
        )
        == "10.1.1.1"
    )
    # Every hop trusted: the left-most entry is the original client.
    assert (
        resolve_client_ip(
            FakeRequest(
                "10.1.1.1",
                {"x-forwarded-for": "10.2.2.2, 10.3.3.3"},
            ),
            trusted,
        )
        == "10.2.2.2"
    )
    # The right-most untrusted hop wins over attacker-controlled left hops.
    assert (
        resolve_client_ip(
            FakeRequest(
                "10.1.1.1",
                {
                    "x-forwarded-for": (
                        "203.0.113.9, 198.51.100.7, 10.2.2.2"
                    )
                },
            ),
            trusted,
        )
        == "198.51.100.7"
    )
    # IPv6 trusted proxy.
    assert (
        resolve_client_ip(
            FakeRequest("::1", {"x-forwarded-for": "2001:db8::1"}),
            trusted,
        )
        == "2001:db8::1"
    )
    # Unknown socket formats are stable keys and are never trusted.
    assert (
        resolve_client_ip(
            FakeRequest(
                "unix-socket", {"x-forwarded-for": "198.51.100.7"}
            ),
            trusted,
        )
        == "unix-socket"
    )
    assert resolve_client_ip(FakeRequest(None), trusted) is None


# ---------------------------------------------------------------------------
# Additional middleware coverage


@pytest.mark.anyio
@pytest.mark.parametrize("method", sorted(PRINCIPAL_METHODS))
async def test_principal_limiter_covers_planned_methods(
    method: str,
) -> None:
    policy = build_abuse_policy(
        AbuseConfig(
            enabled=True,
            ip_rate_per_minute=0,
            ip_concurrency=0,
            user_rate_per_minute=1,
            user_burst=1,
            user_concurrency=0,
            user_budget_per_hour=0,
            allow_unlimited=True,
        ),
        identity_mode="local",
    )
    middleware = PrincipalAbuseMiddleware(policy)
    ctx = make_ctx(method)

    async def terminal(_ctx: Any) -> str:
        return "ok"

    assert await middleware(ctx, terminal) == "ok"
    with pytest.raises(MCPError) as caught:
        await middleware(ctx, terminal)
    assert caught.value.data["limit"] == LIMIT_USER_RATE


@pytest.mark.anyio
@pytest.mark.parametrize(
    "method",
    [
        "initialize",
        "ping",
        "logging/setLevel",
        "notifications/initialized",
        "notifications/cancelled",
    ],
)
async def test_principal_limiter_skips_non_request_methods(
    method: str,
) -> None:
    policy = build_abuse_policy(
        AbuseConfig(
            enabled=True,
            ip_rate_per_minute=0,
            ip_concurrency=0,
            user_rate_per_minute=1,
            user_burst=1,
            user_concurrency=0,
            user_budget_per_hour=0,
            allow_unlimited=True,
        ),
        identity_mode="local",
    )
    middleware = PrincipalAbuseMiddleware(policy)
    request_id = None if method.startswith("notifications/") else 1
    ctx = make_ctx(method, request_id=request_id)

    async def terminal(_ctx: Any) -> str:
        return "ok"

    for _ in range(2):
        assert await middleware(ctx, terminal) == "ok"
    assert policy.user_rate is not None
    assert policy.user_rate.keys() == ()


@pytest.mark.anyio
async def test_principal_limiter_fails_closed_without_identity_context() -> (
    None
):
    policy = build_abuse_policy(
        AbuseConfig(
            enabled=True,
            ip_rate_per_minute=0,
            ip_concurrency=0,
            user_rate_per_minute=1,
            user_burst=1,
            user_concurrency=0,
            user_budget_per_hour=0,
            allow_unlimited=True,
        ),
        identity_mode="service",
    )
    middleware = PrincipalAbuseMiddleware(policy)
    token = set_resolved_context(None)  # type: ignore[arg-type]

    async def terminal(_ctx: Any) -> str:
        return "ok"

    try:
        with pytest.raises(MCPError, match="Authorization failed"):
            await middleware(make_ctx("tools/call"), terminal)
    finally:
        reset_resolved_context(token)
    assert policy.user_rate is not None
    assert policy.user_rate.keys() == ()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "method", ["initialize", "tools/list", "tools/call"]
)
async def test_local_stdio_default_policy_passes_through(
    method: str,
) -> None:
    policy = build_abuse_policy(AbuseConfig(), identity_mode="local")
    assert not policy.enabled
    chain = [IPAbuseMiddleware(policy), PrincipalAbuseMiddleware(policy)]
    ctx = make_ctx(method, request=None)

    async def terminal(_ctx: Any) -> str:
        return "ok"

    for _ in range(3):
        assert await run_chain(chain, ctx, terminal) == "ok"


@pytest.mark.anyio
async def test_ip_middleware_skips_scope_marked_by_asgi_stage() -> None:
    policy = build_abuse_policy(
        AbuseConfig(
            enabled=True,
            ip_rate_per_minute=1,
            ip_concurrency=0,
            user_rate_per_minute=0,
            user_burst=0,
            user_concurrency=0,
            user_budget_per_hour=0,
            allow_unlimited=True,
        ),
        identity_mode="local",
    )
    middleware = IPAbuseMiddleware(policy)
    request = FakeRequest("203.0.113.5")
    request.scope = {"type": "http", IP_CHECKED_SCOPE_KEY: True}
    ctx = make_ctx("initialize", request=request)

    async def terminal(_ctx: Any) -> str:
        return "ok"

    for _ in range(2):
        assert await middleware(ctx, terminal) == "ok"
    assert policy.ip_rate is not None
    assert policy.ip_rate.keys() == ()


@pytest.mark.anyio
async def test_ip_concurrency_is_per_client_ip() -> None:
    policy = build_abuse_policy(
        AbuseConfig(
            enabled=True,
            ip_rate_per_minute=0,
            ip_concurrency=1,
            user_rate_per_minute=0,
            user_burst=0,
            user_concurrency=0,
            user_budget_per_hour=0,
            allow_unlimited=True,
        ),
        identity_mode="local",
    )
    middleware = IPAbuseMiddleware(policy)
    entered = anyio.Event()
    release = anyio.Event()

    async def blocking(_ctx: Any) -> str:
        entered.set()
        await release.wait()
        return "ok"

    async def quick(_ctx: Any) -> str:
        return "ok"

    first = make_ctx("tools/call", request=FakeRequest("203.0.113.5"))
    other = make_ctx("tools/call", request=FakeRequest("198.51.100.8"))
    result: dict[str, Any] = {}

    async def runner() -> None:
        result["value"] = await middleware(first, blocking)

    async with anyio.create_task_group() as tg:
        tg.start_soon(runner)
        await entered.wait()
        try:
            with pytest.raises(MCPError) as caught:
                await middleware(first, quick)
            assert caught.value.data["limit"] == LIMIT_IP_CONCURRENCY
            # A different client IP has independent concurrency capacity.
            assert await middleware(other, quick) == "ok"
        finally:
            release.set()

    assert result["value"] == "ok"
    assert policy.ip_concurrency is not None
    assert policy.ip_concurrency.in_use("203.0.113.5") == 0


@pytest.mark.anyio
async def test_principal_concurrency_is_per_user() -> None:
    policy = build_abuse_policy(
        AbuseConfig(
            enabled=True,
            ip_rate_per_minute=0,
            ip_concurrency=0,
            user_rate_per_minute=0,
            user_burst=0,
            user_concurrency=1,
            user_budget_per_hour=0,
            allow_unlimited=True,
        ),
        identity_mode="per-user",
    )
    middleware = PrincipalAbuseMiddleware(policy)
    entered = anyio.Event()
    release = anyio.Event()

    async def blocking(_ctx: Any) -> str:
        entered.set()
        await release.wait()
        return "ok"

    async def quick(_ctx: Any) -> str:
        return "ok"

    async def call_as(resolved: ResolvedContext, terminal: Any) -> Any:
        token = set_resolved_context(resolved)
        try:
            return await middleware(make_ctx("tools/call"), terminal)
        finally:
            reset_resolved_context(token)

    alice = make_resolved(subject="alice")
    bob = make_resolved(subject="bob")
    result: dict[str, Any] = {}

    async def runner() -> None:
        result["value"] = await call_as(alice, blocking)

    async with anyio.create_task_group() as tg:
        tg.start_soon(runner)
        await entered.wait()
        try:
            with pytest.raises(MCPError) as caught:
                await call_as(alice, quick)
            assert caught.value.data["limit"] == LIMIT_USER_CONCURRENCY
            # Bob has an independent concurrency slot.
            assert await call_as(bob, quick) == "ok"
        finally:
            release.set()

    assert result["value"] == "ok"
    assert policy.user_concurrency is not None
    assert policy.user_concurrency.in_use(
        ("https://gramps.example.com", "tree1", "https://idp.example.com", "alice")
    ) == 0


@pytest.mark.anyio
async def test_limit_error_contract_is_exact_and_non_identifying() -> None:
    policy = build_abuse_policy(
        AbuseConfig(
            enabled=True,
            ip_rate_per_minute=0,
            ip_concurrency=0,
            user_rate_per_minute=1,
            user_burst=1,
            user_concurrency=0,
            user_budget_per_hour=0,
            allow_unlimited=True,
        ),
        identity_mode="per-user",
    )
    middleware = PrincipalAbuseMiddleware(policy)
    alice = make_resolved(subject="alice-secret-subject")
    bob = make_resolved(subject="bob-secret-subject")

    async def call_as(resolved: ResolvedContext) -> Any:
        token = set_resolved_context(resolved)
        try:
            return await middleware(make_ctx("tools/call"), _terminal)
        finally:
            reset_resolved_context(token)

    async def _terminal(_ctx: Any) -> str:
        return "ok"

    assert await call_as(alice) == "ok"
    assert await call_as(bob) == "ok"
    with pytest.raises(MCPError) as caught:
        await call_as(alice)

    error = caught.value
    assert error.code == INVALID_REQUEST
    assert set(error.data) == {
        "error",
        "limit",
        "limit_name",
        "scope",
        "retry_after_seconds",
    }
    assert error.data["error"] == "rate_limited"
    assert error.data["limit"] == LIMIT_USER_RATE
    assert error.data["limit_name"] == LIMIT_USER_RATE
    assert error.data["scope"] == SCOPE_USER
    assert type(error.data["retry_after_seconds"]) is int
    assert error.data["retry_after_seconds"] >= 1

    rendered = f"{error.message} {error.data!r}"
    for secret in (
        "alice-secret-subject",
        "bob-secret-subject",
        "secret-token",
        "https://idp.example.com",
        "https://gramps.example.com",
        "tree1",
    ):
        assert secret not in rendered


@pytest.mark.anyio
async def test_ip_limit_error_does_not_leak_client_ip() -> None:
    policy = build_abuse_policy(
        AbuseConfig(
            enabled=True,
            ip_rate_per_minute=1,
            ip_concurrency=0,
            user_rate_per_minute=0,
            user_burst=0,
            user_concurrency=0,
            user_budget_per_hour=0,
            allow_unlimited=True,
        ),
        identity_mode="local",
    )
    middleware = IPAbuseMiddleware(policy)
    ctx = make_ctx("initialize", request=FakeRequest("203.0.113.5"))

    async def terminal(_ctx: Any) -> str:
        return "ok"

    assert await middleware(ctx, terminal) == "ok"
    with pytest.raises(MCPError) as caught:
        await middleware(ctx, terminal)

    error = caught.value
    assert set(error.data) == {
        "error",
        "limit",
        "limit_name",
        "scope",
        "retry_after_seconds",
    }
    assert error.data["limit"] == LIMIT_IP_RATE
    assert error.data["scope"] == SCOPE_IP
    assert type(error.data["retry_after_seconds"]) is int
    rendered = f"{error.message} {error.data!r}"
    assert "203.0.113.5" not in rendered


@pytest.mark.anyio
async def test_state_capacity_error_is_clear_and_non_identifying() -> None:
    limiter = ConcurrencyLimiter(limit=1, max_keys=1)
    first = await limiter.acquire("alice-secret")
    assert first.allowed
    denied = await limiter.acquire("bob-secret")
    assert not denied.allowed
    assert denied.limit == LIMIT_STATE_CAPACITY

    error = limit_error(denied)
    assert error.data["limit"] == LIMIT_STATE_CAPACITY
    assert error.data["scope"] == SCOPE_USER
    assert error.data["retry_after_seconds"] >= 1
    assert "capacity" in error.message
    rendered = f"{error.message} {error.data!r}"
    assert "alice-secret" not in rendered
    assert "bob-secret" not in rendered


# ---------------------------------------------------------------------------
# Additional ASGI-stage coverage


def _body_receiver(body: bytes) -> Any:
    sent = False

    async def receive() -> dict[str, Any]:
        nonlocal sent
        if sent:
            return {"type": "http.request", "body": b"", "more_body": False}
        sent = True
        return {
            "type": "http.request",
            "body": body,
            "more_body": False,
        }

    return receive


def _response_status(sent: list[dict[str, Any]]) -> int:
    return int(sent[0]["status"])


def _response_json(sent: list[dict[str, Any]]) -> dict[str, Any]:
    body = b"".join(
        message.get("body", b"")
        for message in sent
        if message.get("type") == "http.response.body"
    )
    return json.loads(body)


@pytest.mark.anyio
async def test_asgi_untrusted_spoofed_headers_collapse_to_one_key() -> None:
    app = _RecordingApp()
    policy = _asgi_policy(ip_rate_per_minute=1000)
    middleware = IPAbuseASGIMiddleware(
        app, policy=policy, paths=("/mcp",)
    )
    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    for index in range(50):
        scope = _http_scope(
            headers=[
                (b"content-type", b"application/json"),
                (
                    b"x-forwarded-for",
                    f"198.51.100.{index}".encode("ascii"),
                ),
            ]
        )
        body = b'{"jsonrpc":"2.0","id":1,"method":"initialize"}'
        await middleware(scope, _body_receiver(body), send)
        sent.clear()

    assert app.calls == 50
    assert policy.ip_rate is not None
    assert policy.ip_rate.keys() == ("203.0.113.5",)


@pytest.mark.anyio
async def test_asgi_trusted_proxy_key_cardinality_is_bounded() -> None:
    app = _RecordingApp()
    policy = _asgi_policy(
        ip_rate_per_minute=1000,
        max_keys=8,
        trusted_proxies=("127.0.0.0/8",),
    )
    middleware = IPAbuseASGIMiddleware(
        app, policy=policy, paths=("/mcp",)
    )
    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    for index in range(50):
        scope = _http_scope(
            headers=[
                (b"content-type", b"application/json"),
                (
                    b"x-forwarded-for",
                    f"198.51.100.{index}".encode("ascii"),
                ),
            ],
            client=("127.0.0.1", 12345),
        )
        body = b'{"jsonrpc":"2.0","id":1,"method":"initialize"}'
        await middleware(scope, _body_receiver(body), send)
        sent.clear()

    assert app.calls == 50
    assert policy.ip_rate is not None
    assert len(policy.ip_rate) == 8
    assert set(policy.ip_rate.keys()) == {
        f"198.51.100.{index}" for index in range(42, 50)
    }


@pytest.mark.anyio
async def test_asgi_large_notification_refunds_admission() -> None:
    app = _RecordingApp()
    policy = _asgi_policy(ip_rate_per_minute=1, ip_concurrency=1)
    middleware = IPAbuseASGIMiddleware(
        app, policy=policy, paths=("/mcp",)
    )
    notification = json.dumps(
        {
            "jsonrpc": "2.0",
            "method": "notifications/progress",
            "params": {"data": "x" * (64 * 1024 + 1024)},
        }
    ).encode("utf-8")
    assert len(notification) > 64 * 1024
    scope = _http_scope(
        headers=[
            (b"content-type", b"application/json"),
            (b"content-length", str(len(notification)).encode("ascii")),
        ]
    )
    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    await middleware(scope, _body_receiver(notification), send)
    assert app.calls == 1
    assert policy.ip_concurrency is not None
    assert policy.ip_concurrency.in_use("203.0.113.5") == 0

    # The large notification returned its rate token and permit, so a normal
    # request from the same IP still succeeds.
    request_body = (
        b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}'
    )
    request_scope = _http_scope(
        headers=[
            (b"content-type", b"application/json"),
            (b"content-length", str(len(request_body)).encode("ascii")),
        ]
    )
    sent.clear()
    await middleware(request_scope, _body_receiver(request_body), send)
    assert app.calls == 2


@pytest.mark.anyio
async def test_asgi_concurrency_denial_refunds_rate_token() -> None:
    policy = _asgi_policy(ip_rate_per_minute=2, ip_concurrency=1)
    entered = anyio.Event()
    release = anyio.Event()

    class BlockingFirstApp:
        def __init__(self) -> None:
            self.calls = 0

        async def __call__(
            self,
            _scope: dict[str, Any],
            _receive: Any,
            send: Any,
        ) -> None:
            self.calls += 1
            if self.calls == 1:
                entered.set()
                await release.wait()
            await send(
                {"type": "http.response.start", "status": 200, "headers": []}
            )
            await send({"type": "http.response.body", "body": b"ok"})

    app = BlockingFirstApp()
    middleware = IPAbuseASGIMiddleware(
        app, policy=policy, paths=("/mcp",)
    )
    body = b'{"jsonrpc":"2.0","id":1,"method":"initialize"}'
    scope = _http_scope(
        headers=[
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode("ascii")),
        ]
    )
    first_sent: list[dict[str, Any]] = []
    second_sent: list[dict[str, Any]] = []
    third_sent: list[dict[str, Any]] = []

    async def send_first(message: dict[str, Any]) -> None:
        first_sent.append(message)

    async def send_second(message: dict[str, Any]) -> None:
        second_sent.append(message)

    async def send_third(message: dict[str, Any]) -> None:
        third_sent.append(message)

    async def run_first() -> None:
        await middleware(scope, _body_receiver(body), send_first)

    async with anyio.create_task_group() as tg:
        tg.start_soon(run_first)
        await entered.wait()
        try:
            await middleware(scope, _body_receiver(body), send_second)
            assert _response_status(second_sent) == 429
            denied = _response_json(second_sent)
            assert denied["error"]["data"]["limit"] == LIMIT_IP_CONCURRENCY
        finally:
            release.set()

    await middleware(scope, _body_receiver(body), send_third)
    # The denied request refunded its rate token; this request is admitted.
    assert _response_status(third_sent) == 200
    assert app.calls == 2
    assert policy.ip_concurrency is not None
    assert policy.ip_concurrency.in_use("203.0.113.5") == 0


@pytest.mark.anyio
async def test_asgi_non_http_and_unmatched_paths_bypass() -> None:
    app = _RecordingApp()
    policy = _asgi_policy(ip_rate_per_minute=1)
    middleware = IPAbuseASGIMiddleware(
        app, policy=policy, paths=("/mcp",)
    )
    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    scopes = [
        {"type": "lifespan"},
        {
            "type": "http",
            "path": "/other",
            "method": "GET",
            "headers": [],
            "client": ("203.0.113.5", 12345),
        },
    ]
    for scope in scopes:
        await middleware(scope, _body_receiver(b""), send)
    assert app.calls == 2
    assert policy.ip_rate is not None
    assert policy.ip_rate.keys() == ()


@pytest.mark.anyio
async def test_asgi_missing_client_bypasses_limits() -> None:
    app = _RecordingApp()
    policy = _asgi_policy(ip_rate_per_minute=1)
    middleware = IPAbuseASGIMiddleware(
        app, policy=policy, paths=("/mcp",)
    )
    scope = _http_scope(headers=[(b"content-type", b"application/json")])
    scope["client"] = None
    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    await middleware(
        scope,
        _body_receiver(b'{"jsonrpc":"2.0","id":1,"method":"initialize"}'),
        send,
    )
    assert app.calls == 1
    assert scope[IP_CHECKED_SCOPE_KEY] is True
    assert policy.ip_rate is not None
    assert policy.ip_rate.keys() == ()


@pytest.mark.anyio
async def test_asgi_malformed_json_is_charged_as_request() -> None:
    app = _RecordingApp()
    policy = _asgi_policy(ip_rate_per_minute=1)
    middleware = IPAbuseASGIMiddleware(
        app, policy=policy, paths=("/mcp",)
    )
    scope = _http_scope(
        headers=[(b"content-type", b"application/json")]
    )
    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    await middleware(scope, _body_receiver(b"not json"), send)
    assert app.calls == 1
    sent.clear()
    await middleware(scope, _body_receiver(b"not json"), send)
    assert _response_status(sent) == 429


@pytest.mark.anyio
async def test_asgi_429_response_contract_headers_and_body() -> None:
    app = _RecordingApp()
    policy = _asgi_policy(ip_rate_per_minute=1)
    middleware = IPAbuseASGIMiddleware(
        app, policy=policy, paths=("/mcp",)
    )
    body = b'{"jsonrpc":"2.0","id":1,"method":"initialize"}'
    scope = _http_scope(
        headers=[
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode("ascii")),
        ]
    )
    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    await middleware(scope, _body_receiver(body), send)
    sent.clear()
    await middleware(scope, _body_receiver(body), send)

    assert _response_status(sent) == 429
    start = sent[0]
    headers = dict(start["headers"])
    assert headers[b"content-type"] == b"application/json"
    assert int(headers[b"retry-after"]) >= 1
    payload = _response_json(sent)
    assert payload["jsonrpc"] == "2.0"
    assert payload["id"] is None
    assert payload["error"]["code"] == INVALID_REQUEST
    assert set(payload["error"]["data"]) == {
        "error",
        "limit",
        "limit_name",
        "scope",
        "retry_after_seconds",
    }
    assert payload["error"]["data"]["limit"] == LIMIT_IP_RATE
    assert payload["error"]["data"]["scope"] == SCOPE_IP
    assert b"203.0.113.5" not in json.dumps(payload).encode("utf-8")


@pytest.mark.anyio
async def test_asgi_declared_body_at_limit_is_allowed() -> None:
    app = _RecordingApp()
    middleware = IPAbuseASGIMiddleware(
        app,
        policy=_asgi_policy(),
        paths=("/mcp",),
        max_body_size=1024,
    )
    body = b"x" * 1024
    scope = _http_scope(
        headers=[
            (b"content-type", b"application/json"),
            (b"content-length", b"1024"),
        ]
    )
    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    await middleware(scope, _body_receiver(body), send)
    assert app.calls == 1
    assert _response_status(sent) == 200


@pytest.mark.anyio
async def test_asgi_disabled_policy_passes_body_through() -> None:
    policy = build_abuse_policy(AbuseConfig(), identity_mode="local")
    assert not policy.enabled
    seen = b""

    async def app(
        _scope: dict[str, Any],
        receive: Any,
        send: Any,
    ) -> None:
        nonlocal seen
        message = await receive()
        seen = message.get("body", b"")
        await send(
            {"type": "http.response.start", "status": 200, "headers": []}
        )
        await send({"type": "http.response.body", "body": b"ok"})

    middleware = IPAbuseASGIMiddleware(
        app, policy=policy, paths=("/mcp",)
    )
    body = b'{"jsonrpc":"2.0","id":1,"method":"initialize"}'
    scope = _http_scope(
        headers=[
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode("ascii")),
        ]
    )
    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    await middleware(scope, _body_receiver(body), send)
    assert seen == body
    assert _response_status(sent) == 200
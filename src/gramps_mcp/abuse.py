"""Inbound abuse controls: bounded rate, concurrency, and budget limiters.

The limiters are deliberately process-local and in-memory.  They protect a
single MCP server process from one caller or network monopolising capacity;
they are not a distributed quota.  Multi-user deployments must configure a
validated, non-zero policy before the server starts.

Ordering is part of the security contract.  The IP limiter runs before
identity resolution so unauthenticated ``initialize`` floods are bounded.
The principal limiter runs after :class:`~gramps_mcp.identity.IdentityMiddleware`
so its key is the resolved ``(tenant_id, user_id)``, never a caller-supplied
value.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import math
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, Awaitable, Callable, Iterable, Mapping

import anyio
from mcp.server.context import (
    CallNext,
    HandlerResult,
    ServerMiddleware,
    ServerRequestContext,
)
from mcp.server.transport_security import DEFAULT_MAX_REQUEST_BODY_SIZE
from mcp.shared.exceptions import MCPError
from mcp_types import INVALID_REQUEST

from .config import AbuseConfig
from .identity import Principal, TenantId, UserId, current_resolved_context

logger = logging.getLogger(__name__)

Clock = Callable[[], float]

# Methods that consume principal-scoped capacity.  ``initialize`` is covered
# by the IP limiter; adding the principal key there would let an
# unauthenticated caller choose the bucket.
PRINCIPAL_METHODS = frozenset(
    {
        "tools/list",
        "tools/call",
        "resources/list",
        "resources/read",
        "resources/templates/list",
        "resources/subscribe",
        "resources/unsubscribe",
        "subscriptions/listen",
    }
)

# Limit names are stable, non-identifying labels surfaced in MCP error data.
LIMIT_IP_RATE = "ip_rate"
LIMIT_IP_CONCURRENCY = "ip_concurrency"
LIMIT_USER_RATE = "user_rate"
LIMIT_USER_CONCURRENCY = "user_concurrency"
LIMIT_USER_BUDGET = "user_budget"
LIMIT_STATE_CAPACITY = "state_capacity"

SCOPE_IP = "ip"
SCOPE_USER = "user"

# ASGI scope marker: the outer HTTP-level IP limiter has already accounted
# for this request, so the inner ServerMiddleware must not double-count it.
IP_CHECKED_SCOPE_KEY = "gramps_mcp.abuse.ip_checked"


@dataclass(frozen=True, slots=True, eq=False)
class ConcurrencyPermit:
    """One acquired concurrency slot.

    Identity-based (not value-based) so a duplicate or late release can only
    ever release the exact slot that was acquired.
    """

    key: Any


@dataclass(frozen=True, slots=True)
class LimitDecision:
    """Result of one limiter check."""

    allowed: bool
    limit: str = ""
    scope: str = ""
    retry_after_seconds: float = 0.0
    permit: ConcurrencyPermit | None = None

    @classmethod
    def allow(
        cls, permit: ConcurrencyPermit | None = None
    ) -> "LimitDecision":
        return cls(allowed=True, permit=permit)

    @classmethod
    def deny(
        cls, limit: str, scope: str, retry_after_seconds: float
    ) -> "LimitDecision":
        return cls(
            allowed=False,
            limit=limit,
            scope=scope,
            retry_after_seconds=max(0.0, float(retry_after_seconds)),
        )


def _retry_seconds(value: float) -> int:
    """Round a retry hint up to a whole second (minimum one second)."""

    if not math.isfinite(value) or value <= 0:
        return 1
    return max(1, int(math.ceil(value)))


def limit_error(decision: LimitDecision) -> MCPError:
    """Build a non-identifying MCP error for a denied limiter decision."""

    retry = _retry_seconds(decision.retry_after_seconds)
    label = {
        LIMIT_IP_RATE: "client IP request rate",
        LIMIT_IP_CONCURRENCY: "client IP concurrent requests",
        LIMIT_USER_RATE: "user request rate",
        LIMIT_USER_CONCURRENCY: "user concurrent requests",
        LIMIT_USER_BUDGET: "user request budget",
        LIMIT_STATE_CAPACITY: "limiter capacity",
    }.get(decision.limit, "request rate")
    message = f"{label} exceeded; retry after {retry}s"
    return MCPError(
        INVALID_REQUEST,
        message,
        data={
            "error": "rate_limited",
            "limit": decision.limit,
            "limit_name": decision.limit,
            "scope": decision.scope,
            "retry_after_seconds": retry,
        },
    )


class _LRUState:
    """Ordered mapping with LRU eviction and lazy TTL sweeping."""

    def __init__(
        self,
        *,
        max_entries: int,
        ttl: float,
        clock: Clock,
        sweep_interval: float | None = None,
    ) -> None:
        if max_entries < 1:
            raise ValueError("max_entries must be positive")
        if ttl <= 0:
            raise ValueError("ttl must be positive")
        self.max_entries = int(max_entries)
        self.ttl = float(ttl)
        self._clock = clock
        self._entries: OrderedDict[Any, Any] = OrderedDict()
        self._last_sweep = clock()
        self._sweep_interval = (
            sweep_interval
            if sweep_interval is not None
            else min(max(self.ttl / 2.0, 0.001), 60.0)
        )

    def __len__(self) -> int:
        return len(self._entries)

    def keys(self) -> tuple[Any, ...]:
        return tuple(self._entries)

    def get(self, key: Any) -> Any | None:
        entry = self._entries.get(key)
        if entry is not None:
            self._entries.move_to_end(key)
        return entry

    def peek(self, key: Any) -> Any | None:
        return self._entries.get(key)

    def put(self, key: Any, value: Any) -> None:
        self._entries[key] = value
        self._entries.move_to_end(key)
        self._evict_lru()

    def pop(self, key: Any) -> None:
        self._entries.pop(key, None)

    def _evict_lru(self) -> None:
        while len(self._entries) > self.max_entries:
            self._entries.popitem(last=False)

    def pop_oldest_matching(self, predicate: Callable[[Any], bool]) -> bool:
        """Evict the oldest entry matching ``predicate`` (LRU order)."""

        for key, entry in self._entries.items():
            if predicate(entry):
                self._entries.pop(key, None)
                return True
        return False

    def maybe_sweep(self, now: float, is_expired: Callable[[Any, float], bool]) -> None:
        if now - self._last_sweep < self._sweep_interval:
            return
        self._last_sweep = now
        expired = [
            key
            for key, entry in self._entries.items()
            if is_expired(entry, now)
        ]
        for key in expired:
            self._entries.pop(key, None)

    def sweep(
        self, now: float, is_expired: Callable[[Any, float], bool]
    ) -> None:
        """Force a TTL sweep (used by tests and explicit maintenance)."""

        self._last_sweep = now
        expired = [
            key
            for key, entry in self._entries.items()
            if is_expired(entry, now)
        ]
        for key in expired:
            self._entries.pop(key, None)


@dataclass(slots=True)
class _Bucket:
    tokens: float
    updated_at: float
    last_seen: float


class TokenBucketLimiter:
    """Bounded async-safe token buckets keyed by an arbitrary hashable key."""

    def __init__(
        self,
        *,
        rate_per_minute: float,
        burst: float,
        max_keys: int = 4096,
        ttl: float = 3600.0,
        clock: Clock = time.monotonic,
        limit_name: str = LIMIT_USER_RATE,
        scope: str = SCOPE_USER,
    ) -> None:
        if rate_per_minute <= 0:
            raise ValueError("rate_per_minute must be positive")
        if burst <= 0:
            raise ValueError("burst must be positive")
        self.rate_per_second = float(rate_per_minute) / 60.0
        self.burst = float(burst)
        self.limit_name = limit_name
        self.scope = scope
        self._clock = clock
        self._state = _LRUState(
            max_entries=max_keys, ttl=ttl, clock=clock
        )
        self._lock = asyncio.Lock()

    def __len__(self) -> int:
        return len(self._state)

    def keys(self) -> tuple[Any, ...]:
        return self._state.keys()

    async def check(self, key: Any, cost: float = 1.0) -> LimitDecision:
        if cost <= 0:
            return LimitDecision.allow()
        async with self._lock:
            now = self._clock()
            self._state.maybe_sweep(
                now,
                lambda entry, ts: ts - entry.last_seen >= self._state.ttl,
            )
            bucket = self._state.get(key)
            if bucket is None:
                bucket = _Bucket(
                    tokens=self.burst, updated_at=now, last_seen=now
                )
                self._state.put(key, bucket)
            else:
                elapsed = max(0.0, now - bucket.updated_at)
                bucket.tokens = min(
                    self.burst,
                    bucket.tokens + elapsed * self.rate_per_second,
                )
                bucket.updated_at = now
                bucket.last_seen = now
            if bucket.tokens >= cost:
                bucket.tokens -= cost
                return LimitDecision.allow()
            missing = cost - bucket.tokens
            return LimitDecision.deny(
                self.limit_name,
                self.scope,
                missing / self.rate_per_second,
            )

    async def refund(self, key: Any, amount: float = 1.0) -> None:
        """Return tokens to a bucket (used when a request is reclassified)."""

        if amount <= 0:
            return
        async with self._lock:
            now = self._clock()
            bucket = self._state.get(key)
            if bucket is None:
                return
            elapsed = max(0.0, now - bucket.updated_at)
            bucket.tokens = min(
                self.burst,
                bucket.tokens + elapsed * self.rate_per_second,
            )
            bucket.tokens = min(self.burst, bucket.tokens + amount)
            bucket.updated_at = now
            bucket.last_seen = now

    async def sweep(self) -> None:
        async with self._lock:
            self._state.sweep(
                self._clock(),
                lambda entry, ts: ts - entry.last_seen >= self._state.ttl,
            )


@dataclass(slots=True)
class _BudgetWindow:
    count: float
    reset_at: float
    last_seen: float


class RequestBudgetLimiter:
    """Fixed-window request budget per key (default: 2,000/hour/user)."""

    def __init__(
        self,
        *,
        limit: int,
        window_seconds: float = 3600.0,
        max_keys: int = 4096,
        ttl: float = 3600.0,
        clock: Clock = time.monotonic,
        limit_name: str = LIMIT_USER_BUDGET,
        scope: str = SCOPE_USER,
    ) -> None:
        if limit <= 0:
            raise ValueError("limit must be positive")
        if window_seconds <= 0:
            raise ValueError("window_seconds must be positive")
        self.limit = int(limit)
        self.window_seconds = float(window_seconds)
        self.limit_name = limit_name
        self.scope = scope
        self._clock = clock
        self._state = _LRUState(
            max_entries=max_keys, ttl=ttl, clock=clock
        )
        self._lock = asyncio.Lock()

    def __len__(self) -> int:
        return len(self._state)

    def keys(self) -> tuple[Any, ...]:
        return self._state.keys()

    def _expired(self, entry: _BudgetWindow, now: float) -> bool:
        # A window whose count no longer matters can always be discarded.
        return now >= entry.reset_at

    async def check(self, key: Any, cost: float = 1.0) -> LimitDecision:
        if cost <= 0:
            return LimitDecision.allow()
        async with self._lock:
            now = self._clock()
            self._state.maybe_sweep(now, self._expired)
            window = self._state.get(key)
            if window is None or now >= window.reset_at:
                window = _BudgetWindow(
                    count=0.0,
                    reset_at=now + self.window_seconds,
                    last_seen=now,
                )
                self._state.put(key, window)
            window.last_seen = now
            if window.count + cost <= self.limit:
                window.count += cost
                return LimitDecision.allow()
            return LimitDecision.deny(
                self.limit_name,
                self.scope,
                window.reset_at - now,
            )

    async def sweep(self) -> None:
        async with self._lock:
            self._state.sweep(self._clock(), self._expired)


@dataclass(slots=True)
class _ConcurrencyEntry:
    count: int
    last_seen: float
    permits: set[ConcurrencyPermit] = field(default_factory=set)


class ConcurrencyLimiter:
    """Bounded async-safe in-flight request counter per key."""

    def __init__(
        self,
        *,
        limit: int,
        max_keys: int = 4096,
        ttl: float = 3600.0,
        clock: Clock = time.monotonic,
        limit_name: str = LIMIT_USER_CONCURRENCY,
        scope: str = SCOPE_USER,
    ) -> None:
        if limit <= 0:
            raise ValueError("limit must be positive")
        self.limit = int(limit)
        self.limit_name = limit_name
        self.scope = scope
        self._clock = clock
        self._state = _LRUState(
            max_entries=max_keys, ttl=ttl, clock=clock
        )
        self._lock = asyncio.Lock()

    def __len__(self) -> int:
        return len(self._state)

    def keys(self) -> tuple[Any, ...]:
        return self._state.keys()

    def in_use(self, key: Any) -> int:
        entry = self._state.peek(key)
        return int(entry.count) if entry is not None else 0

    def _expired(self, entry: _ConcurrencyEntry, now: float) -> bool:
        # Never reap an active slot: listen streams may legitimately live
        # longer than the TTL.
        return entry.count == 0 and now - entry.last_seen >= self._state.ttl

    def _evict_idle_locked(self) -> bool:
        return self._state.pop_oldest_matching(
            lambda entry: entry.count == 0
        )

    async def acquire(self, key: Any) -> LimitDecision:
        async with self._lock:
            now = self._clock()
            self._state.maybe_sweep(now, self._expired)
            entry = self._state.get(key)
            if entry is None:
                if len(self._state) >= self._state.max_entries:
                    if not self._evict_idle_locked():
                        return LimitDecision.deny(
                            LIMIT_STATE_CAPACITY, self.scope, 1.0
                        )
                entry = _ConcurrencyEntry(count=0, last_seen=now)
                self._state.put(key, entry)
            if entry.count >= self.limit:
                return LimitDecision.deny(
                    self.limit_name, self.scope, 1.0
                )
            permit = ConcurrencyPermit(key)
            entry.permits.add(permit)
            entry.count = len(entry.permits)
            entry.last_seen = now
            return LimitDecision.allow(permit)

    async def release(self, permit_or_key: ConcurrencyPermit | Any) -> None:
        """Release one slot, safely under anyio cancellation.

        A permit releases only its own slot, so duplicate/late releases are
        no-ops.  The legacy raw-key form releases one arbitrary slot for
        callers that do not use permits.
        """

        async def _release_critical() -> None:
            async with self._lock:
                if isinstance(permit_or_key, ConcurrencyPermit):
                    permit = permit_or_key
                    entry = self._state.peek(permit.key)
                    if entry is None or permit not in entry.permits:
                        return
                    entry.permits.discard(permit)
                    entry.count = len(entry.permits)
                else:
                    entry = self._state.get(permit_or_key)
                    if entry is None:
                        return
                    if entry.permits:
                        entry.permits.pop()
                        entry.count = len(entry.permits)
                    elif entry.count > 0:
                        entry.count -= 1
                entry.last_seen = self._clock()

        # Shield against both anyio level-triggered cancellation (the SDK
        # transport) and raw asyncio task cancellation.  The inner task is
        # allowed to finish its decrement even if the caller goes away.
        task = asyncio.create_task(_release_critical())
        try:
            with anyio.CancelScope(shield=True):
                await asyncio.shield(task)
        except asyncio.CancelledError:
            while not task.done():
                try:
                    with anyio.CancelScope(shield=True):
                        await asyncio.shield(task)
                except asyncio.CancelledError:
                    continue
            raise

    async def sweep(self) -> None:
        async with self._lock:
            self._state.sweep(self._clock(), self._expired)


def parse_trusted_proxies(
    values: Iterable[str],
) -> tuple[ipaddress._BaseNetwork, ...]:
    """Parse CIDR/IP allowlist entries for trusted forwarding proxies."""

    networks: list[ipaddress._BaseNetwork] = []
    for raw in values:
        text = (raw or "").strip()
        if not text:
            continue
        try:
            if "/" in text:
                network = ipaddress.ip_network(text, strict=False)
            else:
                address = ipaddress.ip_address(text)
                network = ipaddress.ip_network(
                    f"{address}/{address.max_prefixlen}", strict=False
                )
        except ValueError as exc:
            raise ValueError(
                f"invalid trusted proxy CIDR: {text!r}"
            ) from exc
        networks.append(network)
    return tuple(networks)


def _as_address(value: str) -> ipaddress._BaseAddress | None:
    try:
        return ipaddress.ip_address(value.strip())
    except ValueError:
        return None


def _in_networks(
    address: ipaddress._BaseAddress,
    networks: tuple[ipaddress._BaseNetwork, ...],
) -> bool:
    return any(
        address.version == network.version and address in network
        for network in networks
    )


def resolve_client_ip(
    request: Any,
    trusted_proxies: tuple[ipaddress._BaseNetwork, ...] = (),
) -> str | None:
    """Resolve the client IP for a Starlette-like request.

    The socket peer is authoritative by default.  ``X-Forwarded-For`` is
    consulted only when the peer itself belongs to a configured trusted
    proxy CIDR; the header is then parsed right-to-left, skipping trusted
    proxies, so a client cannot spoof the left-most entry.  Malformed chains
    fall back to the socket peer.
    """

    if request is None:
        return None
    client = getattr(request, "client", None)
    peer_raw = getattr(client, "host", None) if client is not None else None
    if not isinstance(peer_raw, str) or not peer_raw.strip():
        return None
    peer_text = peer_raw.strip()
    peer = _as_address(peer_text)
    if peer is None:
        # Unknown socket formats are still stable keys, but never trusted.
        return peer_text
    if not trusted_proxies or not _in_networks(peer, trusted_proxies):
        return str(peer)

    headers = getattr(request, "headers", None)
    forwarded = None
    if headers is not None:
        try:
            forwarded = headers.get("x-forwarded-for")
            if forwarded is None:
                forwarded = headers.get("X-Forwarded-For")
        except AttributeError:
            forwarded = None
    if not forwarded:
        return str(peer)
    parts = [part.strip() for part in str(forwarded).split(",") if part.strip()]
    if not parts:
        return str(peer)
    parsed: list[ipaddress._BaseAddress] = []
    for part in parts:
        address = _as_address(part)
        if address is None:
            return str(peer)
        parsed.append(address)
    for address in reversed(parsed):
        if not _in_networks(address, trusted_proxies):
            return str(address)
    # Every hop was a trusted proxy: the left-most entry is the original
    # client as asserted by our own proxy chain.
    return str(parsed[0])


def client_ip_from_context(
    ctx: ServerRequestContext[Any, Any],
    trusted_proxies: tuple[ipaddress._BaseNetwork, ...] = (),
) -> str | None:
    """Extract the client IP from an MCP request context."""

    return resolve_client_ip(getattr(ctx, "request", None), trusted_proxies)


def principal_key(
    tenant_id: TenantId | None, user_id: UserId
) -> tuple[str, str, str, str]:
    """Return the non-secret ``(tenant, user)`` limiter key."""

    if tenant_id is None:
        return ("local", "local", user_id.issuer, user_id.subject)
    return (
        tenant_id.api_instance,
        tenant_id.tree_id,
        user_id.issuer,
        user_id.subject,
    )


@dataclass(slots=True)
class AbusePolicy:
    """Validated, immutable-by-convention abuse policy for one server."""

    enabled: bool
    identity_mode: str
    config: AbuseConfig
    trusted_proxies: tuple[ipaddress._BaseNetwork, ...] = ()
    unlimited: frozenset[str] = frozenset()
    ip_rate: TokenBucketLimiter | None = None
    ip_concurrency: ConcurrencyLimiter | None = None
    user_rate: TokenBucketLimiter | None = None
    user_concurrency: ConcurrencyLimiter | None = None
    user_budget: RequestBudgetLimiter | None = None
    clock: Clock = time.monotonic

    def describe(self) -> dict[str, Any]:
        """Return a non-sensitive summary for caller-visible diagnostics.

        Only the effective limits are exposed.  Proxy CIDRs,
        unlimited-override flags, and state-tuning details stay in local
        configuration/logs so a caller cannot map the protection surface.
        """

        def effective(limiter: Any, value: int) -> int:
            return int(value) if self.enabled and limiter is not None else 0

        return {
            "enabled": self.enabled,
            "limits": {
                "user_rate_per_minute": effective(
                    self.user_rate, self.config.user_rate_per_minute
                ),
                "user_burst": effective(
                    self.user_rate, self.config.user_burst
                ),
                "user_concurrency": effective(
                    self.user_concurrency,
                    self.config.user_concurrency,
                ),
                "ip_rate_per_minute": effective(
                    self.ip_rate, self.config.ip_rate_per_minute
                ),
                "ip_concurrency": effective(
                    self.ip_concurrency, self.config.ip_concurrency
                ),
                "user_budget_per_hour": effective(
                    self.user_budget,
                    self.config.user_budget_per_hour,
                ),
            },
        }


def _warn_unlimited(log: logging.Logger, names: Iterable[str]) -> None:
    log.warning(
        "SECURITY WARNING: multi-user abuse limits are disabled/unlimited "
        "for %s because GRAMPS_MCP_ABUSE_ALLOW_UNLIMITED=true. "
        "This permits resource-exhaustion abuse.",
        ", ".join(sorted(names)) or "all limits",
    )


def build_abuse_policy(
    config: AbuseConfig,
    *,
    identity_mode: str,
    clock: Clock = time.monotonic,
    log: logging.Logger | None = None,
) -> AbusePolicy:
    """Validate configuration and build the limiter set.

    Multi-user modes fail closed: an absent policy, an explicitly disabled
    policy, or any zero limit is a startup error unless
    ``GRAMPS_MCP_ABUSE_ALLOW_UNLIMITED=true`` is set.  The override is
    deliberately noisy.
    """

    log = log or logger
    if config.max_keys < 1:
        raise ValueError("GRAMPS_MCP_ABUSE_MAX_KEYS must be positive")
    if config.key_ttl <= 0:
        raise ValueError("GRAMPS_MCP_ABUSE_KEY_TTL must be positive")
    trusted = parse_trusted_proxies(config.trusted_proxies)

    enabled = (
        identity_mode != "local"
        if config.enabled is None
        else bool(config.enabled)
    )
    if not enabled:
        if identity_mode != "local":
            if not config.allow_unlimited:
                raise ValueError(
                    "multi-user identity mode requires abuse controls; "
                    "set GRAMPS_MCP_ABUSE_ENABLED=true or configure a "
                    "non-zero abuse policy (set "
                    "GRAMPS_MCP_ABUSE_ALLOW_UNLIMITED=true only for an "
                    "explicitly accepted unlimited policy)"
                )
            _warn_unlimited(log, ["all limits"])
        return AbusePolicy(
            enabled=False,
            identity_mode=identity_mode,
            config=config,
            trusted_proxies=trusted,
            clock=clock,
        )

    values = {
        "user_rate_per_minute": config.user_rate_per_minute,
        "user_burst": config.user_burst,
        "user_concurrency": config.user_concurrency,
        "ip_rate_per_minute": config.ip_rate_per_minute,
        "ip_concurrency": config.ip_concurrency,
        "user_budget_per_hour": config.user_budget_per_hour,
    }
    zero_names = sorted(name for name, value in values.items() if value <= 0)
    unlimited: frozenset[str] = frozenset()
    if zero_names:
        if identity_mode != "local" and not config.allow_unlimited:
            raise ValueError(
                "multi-user abuse policy requires non-zero limits: "
                + ", ".join(zero_names)
                + "; set positive values or explicitly set "
                "GRAMPS_MCP_ABUSE_ALLOW_UNLIMITED=true"
            )
        if identity_mode != "local":
            _warn_unlimited(log, zero_names)
            unlimited = frozenset(zero_names)

    def active(name: str) -> bool:
        return values[name] > 0

    ip_rate = None
    if active("ip_rate_per_minute"):
        ip_rate = TokenBucketLimiter(
            rate_per_minute=config.ip_rate_per_minute,
            burst=config.ip_rate_per_minute,
            max_keys=config.max_keys,
            ttl=config.key_ttl,
            clock=clock,
            limit_name=LIMIT_IP_RATE,
            scope=SCOPE_IP,
        )
    ip_concurrency = None
    if active("ip_concurrency"):
        ip_concurrency = ConcurrencyLimiter(
            limit=config.ip_concurrency,
            max_keys=config.max_keys,
            ttl=config.key_ttl,
            clock=clock,
            limit_name=LIMIT_IP_CONCURRENCY,
            scope=SCOPE_IP,
        )
    user_rate = None
    if active("user_rate_per_minute") and active("user_burst"):
        user_rate = TokenBucketLimiter(
            rate_per_minute=config.user_rate_per_minute,
            burst=config.user_burst,
            max_keys=config.max_keys,
            ttl=config.key_ttl,
            clock=clock,
            limit_name=LIMIT_USER_RATE,
            scope=SCOPE_USER,
        )
    user_concurrency = None
    if active("user_concurrency"):
        user_concurrency = ConcurrencyLimiter(
            limit=config.user_concurrency,
            max_keys=config.max_keys,
            ttl=config.key_ttl,
            clock=clock,
            limit_name=LIMIT_USER_CONCURRENCY,
            scope=SCOPE_USER,
        )
    user_budget = None
    if active("user_budget_per_hour"):
        user_budget = RequestBudgetLimiter(
            limit=config.user_budget_per_hour,
            window_seconds=3600.0,
            max_keys=config.max_keys,
            ttl=config.key_ttl,
            clock=clock,
            limit_name=LIMIT_USER_BUDGET,
            scope=SCOPE_USER,
        )
    return AbusePolicy(
        enabled=True,
        identity_mode=identity_mode,
        config=config,
        trusted_proxies=trusted,
        unlimited=unlimited,
        ip_rate=ip_rate,
        ip_concurrency=ip_concurrency,
        user_rate=user_rate,
        user_concurrency=user_concurrency,
        user_budget=user_budget,
        clock=clock,
    )


class IPAbuseMiddleware(ServerMiddleware[Any]):
    """Outer stage: per-client-IP limits before identity resolution."""

    def __init__(self, policy: AbusePolicy) -> None:
        self._policy = policy

    async def __call__(
        self,
        ctx: ServerRequestContext[Any, Any],
        call_next: CallNext,
    ) -> HandlerResult:
        policy = self._policy
        if not policy.enabled or (
            policy.ip_rate is None and policy.ip_concurrency is None
        ):
            return await call_next(ctx)
        # Notifications are not requests.  Rate-limiting them would make the
        # SDK log a handler exception/traceback for every dropped
        # notification, which is a log-amplification primitive.
        if ctx.request_id is None:
            return await call_next(ctx)
        request = getattr(ctx, "request", None)
        scope = getattr(request, "scope", None)
        if isinstance(scope, dict) and scope.get(IP_CHECKED_SCOPE_KEY):
            # The outer ASGI stage already accounted for this HTTP request.
            return await call_next(ctx)
        client_ip = client_ip_from_context(ctx, policy.trusted_proxies)
        if client_ip is None:
            # stdio has no peer address; principal limits still apply.
            return await call_next(ctx)
        if policy.ip_rate is not None:
            decision = await policy.ip_rate.check(client_ip)
            if not decision.allowed:
                raise limit_error(decision)
        permit: ConcurrencyPermit | None = None
        if policy.ip_concurrency is not None:
            decision = await policy.ip_concurrency.acquire(client_ip)
            if not decision.allowed:
                raise limit_error(decision)
            permit = decision.permit
        try:
            return await call_next(ctx)
        finally:
            if permit is not None and policy.ip_concurrency is not None:
                with anyio.CancelScope(shield=True):
                    await policy.ip_concurrency.release(permit)


class PrincipalAbuseMiddleware(ServerMiddleware[Any]):
    """Inner stage: limits keyed by the resolved ``(tenant, user)``."""

    def __init__(self, policy: AbusePolicy) -> None:
        self._policy = policy

    def _key(self, ctx: ServerRequestContext[Any, Any]) -> tuple[str, str, str, str]:
        policy = self._policy
        resolved = current_resolved_context()
        if resolved is not None:
            return principal_key(resolved.tenant_id, resolved.user_id)
        if policy.identity_mode == "local":
            principal: Principal = _local_principal()
            return principal_key(None, principal.user_id)
        # A multi-user request reached the principal limiter without an
        # identity context.  Fail closed rather than sharing a global bucket.
        raise MCPError(INVALID_REQUEST, "Authorization failed")

    async def __call__(
        self,
        ctx: ServerRequestContext[Any, Any],
        call_next: CallNext,
    ) -> HandlerResult:
        policy = self._policy
        if not policy.enabled or (
            policy.user_rate is None
            and policy.user_concurrency is None
            and policy.user_budget is None
        ):
            return await call_next(ctx)
        if ctx.request_id is None or ctx.method not in PRINCIPAL_METHODS:
            return await call_next(ctx)
        key = self._key(ctx)
        if policy.user_rate is not None:
            decision = await policy.user_rate.check(key)
            if not decision.allowed:
                raise limit_error(decision)
        if policy.user_budget is not None:
            decision = await policy.user_budget.check(key)
            if not decision.allowed:
                raise limit_error(decision)
        permit: ConcurrencyPermit | None = None
        if policy.user_concurrency is not None:
            decision = await policy.user_concurrency.acquire(key)
            if not decision.allowed:
                raise limit_error(decision)
            permit = decision.permit
        try:
            return await call_next(ctx)
        finally:
            if permit is not None and policy.user_concurrency is not None:
                with anyio.CancelScope(shield=True):
                    await policy.user_concurrency.release(permit)


class _ASGIRequest:
    """Minimal Starlette-like request for proxy/IP resolution."""

    def __init__(
        self, scope: Mapping[str, Any], headers: Mapping[str, str]
    ) -> None:
        self.headers = headers
        client = scope.get("client")
        self.client = (
            SimpleNamespace(host=client[0])
            if client
            else None
        )


def _header_map(scope: Mapping[str, Any]) -> dict[str, str]:
    headers: dict[str, str] = {}
    for raw_name, raw_value in scope.get("headers", []) or []:
        try:
            name = raw_name.decode("latin-1").lower()
            value = raw_value.decode("latin-1")
        except AttributeError:
            continue
        headers[name] = value
    return headers


def _is_json(headers: Mapping[str, str]) -> bool:
    content_type = headers.get("content-type", "")
    return content_type.split(";", 1)[0].strip().lower() in {
        "application/json",
        "application/json-rpc",
    }


def _content_length(headers: Mapping[str, str]) -> int | None:
    raw = headers.get("content-length")
    if raw is None:
        return None
    try:
        value = int(raw)
    except ValueError:
        return None
    return value if value >= 0 else None


async def _send_plain(
    send: Callable[[dict[str, Any]], Awaitable[None]],
    status: int,
    text: str,
) -> None:
    body = text.encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"text/plain; charset=utf-8"),
                (b"content-length", str(len(body)).encode("ascii")),
                (b"cache-control", b"no-store"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


async def _buffer_body(
    receive: Callable[[], Awaitable[dict[str, Any]]],
    *,
    limit: int = 1024 * 1024,
) -> tuple[list[dict[str, Any]], bytes | None]:
    """Buffer at most ``limit`` bytes, then stop reading.

    Returns ``(messages, body)`` where ``body`` is ``None`` when the body
    exceeded the cap, was incomplete at the cap, or the peer disconnected.
    Retained messages never exceed ``limit`` bytes.
    """

    messages: list[dict[str, Any]] = []
    chunks: list[bytes] = []
    size = 0
    while True:
        if size >= limit:
            return messages, None
        message = await receive()
        if message.get("type") == "http.disconnect":
            return messages, None
        if message.get("type") != "http.request":
            messages.append(message)
            continue
        chunk = message.get("body", b"") or b""
        if size + len(chunk) > limit:
            return messages, None
        messages.append(message)
        chunks.append(chunk)
        size += len(chunk)
        if not message.get("more_body", False):
            return messages, b"".join(chunks)


class _BodyReader:
    """Bounded, resumable HTTP request-body reader for the ASGI stage."""

    def __init__(
        self,
        receive: Callable[[], Awaitable[dict[str, Any]]],
        *,
        max_bytes: int,
    ) -> None:
        self.receive = receive
        self.max_bytes = max_bytes
        self.messages: list[dict[str, Any]] = []
        self.chunks: list[bytes] = []
        self.size = 0
        self.complete = False
        self.too_large = False
        self.disconnected = False

    async def read_to(self, limit: int) -> None:
        """Read until complete, disconnected, too large, or ``limit``."""

        limit = min(limit, self.max_bytes)
        while not (
            self.complete or self.too_large or self.disconnected
        ):
            if self.size >= limit:
                if self.size >= self.max_bytes and not self.complete:
                    self.too_large = True
                return
            message = await self.receive()
            if message.get("type") == "http.disconnect":
                self.disconnected = True
                return
            if message.get("type") != "http.request":
                self.messages.append(message)
                continue
            chunk = message.get("body", b"") or b""
            if self.size + len(chunk) > self.max_bytes:
                self.too_large = True
                return
            self.messages.append(message)
            self.chunks.append(chunk)
            self.size += len(chunk)
            if not message.get("more_body", False):
                self.complete = True
                return

    def body_bytes(self) -> bytes | None:
        if not self.complete:
            return None
        return b"".join(self.chunks)

    def replay(self) -> Callable[[], Awaitable[dict[str, Any]]]:
        return _replay_receive(self.receive, self.messages)


def _replay_receive(
    receive: Callable[[], Awaitable[dict[str, Any]]],
    messages: list[dict[str, Any]] | None,
) -> Callable[[], Awaitable[dict[str, Any]]]:
    if not messages:
        return receive
    pending = list(messages)

    async def replay() -> dict[str, Any]:
        if pending:
            return pending.pop(0)
        return await receive()

    return replay


def _classify_jsonrpc(body: bytes | None) -> tuple[bool, Any]:
    """Return (is_notification, request_id) for a JSON-RPC payload."""

    if body is None:
        return False, None
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeDecodeError, RecursionError):
        # Deeply nested JSON is still a request; let the SDK produce its
        # normal JSON-RPC parse error instead of escaping as a 500.
        return False, None
    if isinstance(payload, dict):
        return (
            "method" in payload and "id" not in payload,
            payload.get("id"),
        )
    if isinstance(payload, list):
        notification = bool(payload) and all(
            isinstance(item, dict)
            and "method" in item
            and "id" not in item
            for item in payload
        )
        request_id = None
        for item in payload:
            if isinstance(item, dict) and "id" in item:
                request_id = item["id"]
                break
        return notification, request_id
    return False, None


async def _send_limit_response(
    send: Callable[[dict[str, Any]], Awaitable[None]],
    decision: LimitDecision,
    request_id: Any,
) -> None:
    """Emit a JSON-RPC rate-limit error before the SDK auth layer."""

    error = limit_error(decision)
    payload = {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {
            "code": error.code,
            "message": error.message,
            "data": error.data,
        },
    }
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    retry = str(error.data["retry_after_seconds"]).encode("ascii")
    await send(
        {
            "type": "http.response.start",
            "status": 429,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
                (b"retry-after", retry),
                (b"cache-control", b"no-store"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


class IPAbuseASGIMiddleware:
    """HTTP-level IP limiter that runs before the SDK auth wrapper.

    The SDK's ``RequireAuthMiddleware`` rejects missing/invalid bearer tokens
    before ``ServerMiddleware`` runs.  This outer ASGI stage applies the same
    IP policy to those requests, then marks the scope so the inner
    :class:`IPAbuseMiddleware` does not double-count.  JSON-RPC notifications
    are passed through without consuming request tokens or raising into the
    SDK notification handler.
    """

    def __init__(
        self,
        app: Any,
        *,
        policy: AbusePolicy,
        paths: Iterable[str],
        max_body_size: int = DEFAULT_MAX_REQUEST_BODY_SIZE,
        body_timeout: float = 10.0,
    ) -> None:
        self.app = app
        self.policy = policy
        self.paths = tuple(paths)
        self.max_body_size = max(1, int(max_body_size))
        self.body_timeout = max(0.001, float(body_timeout))

    def _matches(self, path: str) -> bool:
        cleaned = path.rstrip("/") or "/"
        for base in self.paths:
            base_cleaned = base.rstrip("/") or "/"
            if cleaned == base_cleaned or cleaned.startswith(
                base_cleaned + "/"
            ):
                return True
        return False

    async def _admit(
        self,
        client_ip: str,
        request_id: Any,
        send: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> tuple[ConcurrencyPermit | None, bool] | None:
        """Apply IP rate/concurrency before reading a large body."""

        policy = self.policy
        rate_charged = False
        if policy.ip_rate is not None:
            decision = await policy.ip_rate.check(client_ip)
            if not decision.allowed:
                await _send_limit_response(send, decision, request_id)
                return None
            rate_charged = True
        permit: ConcurrencyPermit | None = None
        if policy.ip_concurrency is not None:
            decision = await policy.ip_concurrency.acquire(client_ip)
            if not decision.allowed:
                if rate_charged and policy.ip_rate is not None:
                    await policy.ip_rate.refund(client_ip)
                await _send_limit_response(send, decision, request_id)
                return None
            permit = decision.permit
        return permit, rate_charged

    async def _release(
        self,
        client_ip: str,
        permit: ConcurrencyPermit | None,
        rate_charged: bool,
        *,
        refund_rate: bool = False,
    ) -> None:
        policy = self.policy
        with anyio.CancelScope(shield=True):
            if permit is not None and policy.ip_concurrency is not None:
                await policy.ip_concurrency.release(permit)
            if (
                refund_rate
                and rate_charged
                and policy.ip_rate is not None
            ):
                await policy.ip_rate.refund(client_ip)

    async def _read_body(
        self,
        reader: _BodyReader,
        limit: int,
        send: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> bool:
        try:
            with anyio.fail_after(self.body_timeout):
                await reader.read_to(limit)
        except TimeoutError:
            await _send_plain(send, 408, "Request body timeout")
            return False
        if reader.too_large:
            await _send_plain(send, 413, "Request body too large")
            return False
        if reader.disconnected:
            return False
        return True

    async def __call__(
        self,
        scope: dict[str, Any],
        receive: Callable[[], Awaitable[dict[str, Any]]],
        send: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> None:
        if scope.get("type") != "http" or not self._matches(
            str(scope.get("path", ""))
        ):
            await self.app(scope, receive, send)
            return
        policy = self.policy
        if not policy.enabled or (
            policy.ip_rate is None and policy.ip_concurrency is None
        ):
            await self.app(scope, receive, send)
            return

        headers = _header_map(scope)
        max_body = self.max_body_size
        content_length = _content_length(headers)
        if content_length is not None and content_length > max_body:
            # Reject before reading any part of the body.
            await _send_plain(send, 413, "Request body too large")
            return

        client_ip = resolve_client_ip(
            _ASGIRequest(scope, headers), policy.trusted_proxies
        )
        if client_ip is None:
            scope[IP_CHECKED_SCOPE_KEY] = True
            await self.app(scope, receive, send)
            return

        method = str(scope.get("method", "GET")).upper()
        is_json_post = method == "POST" and _is_json(headers)
        if not is_json_post:
            admitted = await self._admit(client_ip, None, send)
            if admitted is None:
                return
            permit, rate_charged = admitted
            scope[IP_CHECKED_SCOPE_KEY] = True
            try:
                await self.app(scope, receive, send)
            finally:
                await self._release(client_ip, permit, rate_charged)
            return

        # Admit before reading any JSON body bytes.  Slow, timed-out, and
        # oversized bodies therefore cannot bypass IP rate/concurrency
        # accounting.  Notifications are refunded after classification.
        admitted = await self._admit(client_ip, None, send)
        if admitted is None:
            return
        permit, rate_charged = admitted
        refund_rate = False
        try:
            reader = _BodyReader(receive, max_bytes=max_body)
            if not await self._read_body(reader, max_body, send):
                return
            is_notification, _request_id = _classify_jsonrpc(
                reader.body_bytes()
            )
            if is_notification:
                refund_rate = True
            scope[IP_CHECKED_SCOPE_KEY] = True
            await self.app(scope, reader.replay(), send)
        finally:
            await self._release(
                client_ip,
                permit,
                rate_charged,
                refund_rate=refund_rate,
            )


ASGIIPRateLimitMiddleware = IPAbuseASGIMiddleware


def _local_principal() -> Principal:
    # Imported lazily so the module's import graph stays small and so tests
    # can monkeypatch the local principal if needed.
    from .identity import local_principal

    return local_principal()


# Descriptive aliases for callers that prefer the limiter/middleware names.
IPRateLimitMiddleware = IPAbuseMiddleware
PrincipalRateLimitMiddleware = PrincipalAbuseMiddleware
AbuseMiddleware = IPAbuseMiddleware
TokenBucket = TokenBucketLimiter
RequestBudget = RequestBudgetLimiter
"""Tenant/user-scoped resource-update notifications.

The SDK's default ``InMemorySubscriptionBus`` fans every event out to every
``subscriptions/listen`` stream and its URI filter is only a string match.
That is unsafe for a multi-user server.  :class:`TenantSubscriptionBus` tags
each listener with the :class:`NotificationScope` of the request that opened
it and delivers only to an exact scope match.  Background publishers must
pass an explicit scope to :func:`publish_scoped`; an unscoped multi-user
publish is dropped rather than broadcast.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from typing import Any

import anyio
from mcp.server.subscriptions import (
    InMemorySubscriptionBus,
    ResourceUpdated,
    ServerEvent,
    SubscriptionBus,
)

from .identity import (
    IDENTITY_MODES,
    TenantId,
    UserId,
    current_resolved_context,
)

logger = logging.getLogger(__name__)

CHANGES_RESOURCE = "gramps://changes"
REVIEW_QUEUE_RESOURCE = "gramps://review-queue"


class SubscriptionScopeError(RuntimeError):
    """A multi-user listener had no resolved identity scope."""


class SubscriptionLimitError(RuntimeError):
    """A listener limit was reached."""


@dataclass(frozen=True, slots=True)
class NotificationScope:
    """Delivery scope for resource-update events.

    Local mode uses the single ``local`` scope.  Multi-user modes carry the
    tenant and user from the request's ``TenantContext``; service mode is a
    distinct namespace even when a stable subject exists.
    """

    identity_mode: str
    tenant_id: TenantId | None = None
    user_id: UserId | None = None

    def __post_init__(self) -> None:
        if self.identity_mode not in IDENTITY_MODES:
            raise ValueError(
                f"unknown identity mode: {self.identity_mode!r}"
            )
        if self.identity_mode == "local":
            object.__setattr__(self, "tenant_id", None)
            object.__setattr__(self, "user_id", None)
            return
        if self.tenant_id is None or self.user_id is None:
            raise ValueError(
                "multi-user notification scopes require tenant and user"
            )

    @classmethod
    def local(cls) -> NotificationScope:
        return LOCAL_SCOPE

    @property
    def is_local(self) -> bool:
        return self.identity_mode == "local"

    @property
    def key(self) -> tuple[str, str, str, str, str]:
        if self.tenant_id is None or self.user_id is None:
            return (self.identity_mode, "", "", "", "")
        return (
            self.identity_mode,
            self.tenant_id.api_instance,
            self.tenant_id.tree_id,
            self.user_id.issuer,
            self.user_id.subject,
        )


LOCAL_SCOPE = NotificationScope("local")


def scope_for_context(ctx: Any | None = None) -> NotificationScope | None:
    """Return the delivery scope for the current request.

    A resolved context wins.  Local mode has one scope.  In multi-user mode a
    missing resolved context returns ``None`` so callers can fail closed.
    """

    resolved = current_resolved_context()
    if resolved is not None:
        if resolved.tenant.identity_mode == "local":
            return LOCAL_SCOPE
        return NotificationScope(
            resolved.tenant.identity_mode,
            resolved.tenant_id,
            resolved.user_id,
        )
    state: Any = None
    if ctx is not None:
        try:
            state = ctx.request_context.lifespan_context
        except Exception:
            state = None
    if state is None or not hasattr(state, "get"):
        return LOCAL_SCOPE
    mode = state.get("identity_mode", "local")
    if mode not in IDENTITY_MODES:
        return None
    if mode == "local":
        return LOCAL_SCOPE
    explicit = state.get("notification_scope")
    if isinstance(explicit, NotificationScope):
        return explicit
    return None


def change_subscription_uri(subscription_id: str) -> str:
    """Return the public URI for a caller-owned change subscription."""

    return f"{CHANGES_RESOURCE}/{subscription_id}"


def review_queue_uri(status: str = "active") -> str:
    """Return the public URI for a review-queue resource."""

    return f"{REVIEW_QUEUE_RESOURCE}/{status}"


def parse_change_subscription_uri(uri: str) -> str | None:
    """Extract an opaque subscription ID from a change resource URI."""

    prefix = f"{CHANGES_RESOURCE}/"
    if not isinstance(uri, str) or not uri.startswith(prefix):
        return None
    subscription_id = uri[len(prefix) :]
    if not subscription_id or "/" in subscription_id:
        return None
    return subscription_id


def is_scoped_resource_uri(uri: str) -> bool:
    """Return whether ``uri`` is a tenant-scoped resource family."""

    if not isinstance(uri, str):
        return False
    return uri == CHANGES_RESOURCE or uri.startswith(
        f"{CHANGES_RESOURCE}/"
    ) or uri == REVIEW_QUEUE_RESOURCE or uri.startswith(
        f"{REVIEW_QUEUE_RESOURCE}/"
    )


def _coerce_event(event: ServerEvent | str) -> ServerEvent:
    if isinstance(event, str):
        return ResourceUpdated(uri=event)
    return event


class TenantSubscriptionBus:
    """In-process subscription bus with exact tenant/user delivery.

    ``subscribe()`` is synchronous like the SDK protocol.  The listener scope
    is read from the request's resolved context, which the identity middleware
    has already installed when ``subscriptions/listen`` is dispatched.
    """

    def __init__(
        self,
        mode: str = "local",
        *,
        max_listeners: int = 1024,
        max_listeners_per_scope: int = 64,
    ) -> None:
        if mode not in IDENTITY_MODES:
            raise ValueError(f"unknown identity mode: {mode!r}")
        if max_listeners < 1 or max_listeners_per_scope < 1:
            raise ValueError("listener limits must be positive")
        self.mode = mode
        self._max_listeners = int(max_listeners)
        self._max_listeners_per_scope = int(max_listeners_per_scope)
        self._listeners: dict[
            object, tuple[NotificationScope, Any]
        ] = {}
        self._lock = threading.Lock()

    def _subscription_scope(self) -> NotificationScope:
        if self.mode == "local":
            return LOCAL_SCOPE
        scope = scope_for_context(None)
        if scope is None or scope.identity_mode != self.mode:
            raise SubscriptionScopeError(
                "a resolved identity is required for subscriptions"
            )
        return scope

    async def publish(self, event: ServerEvent) -> None:
        """Publish to the current request's scope, or drop in multi-user mode."""

        if self.mode == "local":
            scope = LOCAL_SCOPE
        else:
            resolved = scope_for_context(None)
            if resolved is None:
                logger.warning(
                    "dropped unscoped resource-update event (%s)",
                    type(event).__name__,
                )
                return
            scope = resolved
        await self.publish_scoped(scope, event)

    async def publish_scoped(
        self, scope: NotificationScope, event: ServerEvent | str
    ) -> bool:
        """Deliver ``event`` only to listeners with exactly ``scope``."""

        if not isinstance(scope, NotificationScope):
            raise TypeError("scope must be a NotificationScope")
        event = _coerce_event(event)
        with self._lock:
            listeners = [
                listener
                for listener_scope, listener in self._listeners.values()
                if listener_scope == scope
            ]
        for listener in listeners:
            try:
                listener(event)
            except Exception:  # fan-out boundary
                logger.exception("subscription listener raised; continuing")
        await anyio.lowlevel.checkpoint()
        return True

    def subscribe(self, listener: Any) -> Any:
        scope = self._subscription_scope()
        with self._lock:
            if len(self._listeners) >= self._max_listeners:
                raise SubscriptionLimitError("subscription limit reached")
            same_scope = sum(
                1
                for listener_scope in self._listeners.values()
                if listener_scope[0] == scope
            )
            if same_scope >= self._max_listeners_per_scope:
                raise SubscriptionLimitError(
                    "per-scope subscription limit reached"
                )
            token = object()
            self._listeners[token] = (scope, listener)

        def unsubscribe() -> None:
            with self._lock:
                self._listeners.pop(token, None)

        return unsubscribe

    def listener_counts(self) -> dict[tuple[str, str, str, str, str], int]:
        counts: dict[tuple[str, str, str, str, str], int] = {}
        with self._lock:
            for scope, _listener in self._listeners.values():
                counts[scope.key] = counts.get(scope.key, 0) + 1
        return counts


async def publish_scoped(
    scope: NotificationScope,
    event: ServerEvent | str,
    *,
    bus: SubscriptionBus | None = None,
    ctx: Any | None = None,
) -> bool:
    """Publish ``event`` to exactly ``scope``.

    ``bus`` is preferred for background publishers.  When only ``ctx`` is
    available, its lifespan bus is used.  A legacy (non-tenant-aware) bus is
    only allowed for the local scope; multi-user events are dropped rather
    than broadcast.
    """

    if not isinstance(scope, NotificationScope):
        raise TypeError("scope must be a NotificationScope")
    event = _coerce_event(event)
    target = bus
    if target is None and ctx is not None:
        try:
            state = ctx.request_context.lifespan_context
            if hasattr(state, "get"):
                target = state.get("subscription_bus")
        except Exception:
            target = None
    if isinstance(target, TenantSubscriptionBus):
        return await target.publish_scoped(scope, event)
    if target is not None:
        if not scope.is_local:
            logger.warning(
                "dropped scoped event for non-tenant subscription bus"
            )
            return False
        await target.publish(event)
        return True
    if ctx is not None and scope.is_local:
        # Legacy unit-fixture path: no bus was installed.
        uri = getattr(event, "uri", None)
        if not isinstance(uri, str):
            return False
        try:
            await ctx.notify_resource_updated(uri)
            return True
        except Exception:
            return False
    logger.warning("dropped resource-update event without a scoped bus")
    return False


async def publish_to_bus(
    bus: SubscriptionBus | None,
    event: ServerEvent | str,
    *,
    scope: NotificationScope | None = None,
    ctx: Any | None = None,
) -> bool:
    """Compatibility helper for callers that hold a bus directly.

    Existing local-mode tests inject an SDK ``InMemorySubscriptionBus``; that
    remains valid.  A multi-user scope is never delivered through a bus that
    cannot enforce it.
    """

    event = _coerce_event(event)
    if isinstance(bus, TenantSubscriptionBus):
        if scope is None:
            await bus.publish(event)
            return True
        return await bus.publish_scoped(scope, event)
    if scope is None:
        scope = scope_for_context(ctx)
    if scope is None:
        mode = "local"
        if ctx is not None:
            try:
                state = ctx.request_context.lifespan_context
            except Exception:
                state = None
            if hasattr(state, "get"):
                mode = str(state.get("identity_mode", "local"))
        if mode != "local":
            logger.warning(
                "dropped unscoped multi-user event for non-tenant "
                "subscription bus"
            )
            return False
        scope = LOCAL_SCOPE
    if not scope.is_local:
        logger.warning("dropped scoped event for non-tenant subscription bus")
        return False
    if bus is None:
        return await publish_scoped(scope, event, ctx=ctx)
    await bus.publish(event)
    return True


__all__ = [
    "CHANGES_RESOURCE",
    "LOCAL_SCOPE",
    "REVIEW_QUEUE_RESOURCE",
    "InMemorySubscriptionBus",
    "NotificationScope",
    "SubscriptionLimitError",
    "SubscriptionScopeError",
    "TenantSubscriptionBus",
    "change_subscription_uri",
    "is_scoped_resource_uri",
    "parse_change_subscription_uri",
    "publish_scoped",
    "publish_to_bus",
    "review_queue_uri",
    "scope_for_context",
]
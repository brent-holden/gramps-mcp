"""Per-tenant background change-monitor supervision (WS2b).

Multi-user background monitoring must never share a process-wide Gramps
client or monitor store.  :class:`MonitorSupervisor` owns one
:class:`~gramps_mcp.monitoring.ChangeMonitor` and one
:class:`~gramps_mcp.monitor_store.MonitorStore` per ``(tenant, user)`` scope.

Each monitor is started lazily from an explicit
:class:`~gramps_mcp.identity.ResolvedContext` whose client came from the
async per-user pool.  The monitor never uses the lifespan fallback client.
Credential eviction, subscription deletion, capacity eviction, and shutdown
stop the monitor and release its pooled checkout.  A monitor whose owner
credential is missing, unhealthy, or replaced stops rather than falling back
to another identity's client.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any, Callable

from .identity import (
    IdentityConfig,
    IdentityResolutionError,
    MissingResolvedContextError,
    Principal,
    ResolvedContext,
    TenantId,
    UserId,
    current_resolved_context,
)
from .monitor_store import MonitorStore
from .monitoring import ChangeMonitor
from .notifications import NotificationScope, TenantSubscriptionBus

logger = logging.getLogger(__name__)


StoreFactory = Callable[[ResolvedContext], MonitorStore]
MonitorFactory = Callable[..., ChangeMonitor]


@dataclass(slots=True)
class MonitorEntry:
    """One running monitor and the resources it exclusively owns."""

    scope: NotificationScope
    principal: Principal
    tenant_id: TenantId
    user_id: UserId
    credential_version: int
    resolved: ResolvedContext
    monitor: ChangeMonitor
    store: MonitorStore
    started_at: float
    last_used: float
    last_error: str | None = None


class MonitorSupervisor:
    """Own and bound the multi-user background monitors.

    The supervisor is inert unless ``enabled`` is true.  ``start()`` marks it
    healthy; callers must treat ``enabled and healthy`` as the only state in
    which multi-user monitoring is available.
    """

    def __init__(
        self,
        *,
        settings: Any,
        identity: IdentityConfig,
        resolver: Any,
        pool: Any,
        bus: TenantSubscriptionBus,
        privacy: Any = None,
        credential_provider: Any = None,
        enabled: bool = False,
        max_monitors: int = 256,
        store_factory: StoreFactory | None = None,
        monitor_factory: MonitorFactory | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_monitors < 1:
            raise ValueError("max_monitors must be positive")
        self.settings = settings
        self.identity = identity
        self.resolver = resolver
        self.pool = pool
        self.bus = bus
        self.privacy = privacy
        self.credential_provider = credential_provider
        self.enabled = bool(enabled)
        self.healthy = False
        self.max_monitors = int(max_monitors)
        self._store_factory = store_factory or self._default_store_factory
        self._monitor_factory = monitor_factory or self._default_monitor_factory
        self._clock = clock
        self._entries: dict[NotificationScope, MonitorEntry] = {}
        self._lock = asyncio.Lock()
        self._started = False
        self._closed = False

    # -- lifecycle ---------------------------------------------------------

    async def start(self) -> None:
        """Enable the supervisor when configuration allows it.

        Raises for an explicitly enabled but unusable configuration so the
        caller can mark the supervisor unhealthy and keep monitoring disabled.
        """

        if not self.enabled:
            self.healthy = False
            return
        if self.identity.mode == "local":
            self.healthy = False
            return
        if self.identity.mode == "per-user" and self.credential_provider is None:
            self.healthy = False
            raise IdentityResolutionError(
                "per-user monitoring requires a credential provider"
            )
        if self.identity.mode == "service" and not getattr(
            self.settings, "has_credentials", False
        ):
            self.healthy = False
            raise IdentityResolutionError(
                "service monitoring requires service credentials"
            )
        if self._started:
            return
        self._closed = False
        self._started = True
        self.healthy = True
        add_listener = getattr(self.pool, "add_eviction_listener", None)
        if callable(add_listener):
            add_listener(self._on_pool_eviction)

    def mark_unhealthy(self, reason: str) -> None:
        self.healthy = False
        logger.warning("Monitor supervisor unhealthy: %s", reason)

    async def aclose(self) -> None:
        """Stop every monitor and release all owned clients/stores."""

        self._closed = True
        remove_listener = getattr(self.pool, "remove_eviction_listener", None)
        if callable(remove_listener):
            remove_listener(self._on_pool_eviction)
        async with self._lock:
            entries = list(self._entries.values())
            self._entries.clear()
        for entry in entries:
            await self._stop_entry(entry, "shutdown")
        self.healthy = False
        self._started = False

    async def close(self) -> None:
        await self.aclose()

    # -- scope helpers -----------------------------------------------------

    @staticmethod
    def scope_for(resolved: ResolvedContext) -> NotificationScope:
        return NotificationScope(
            resolved.tenant.identity_mode,
            resolved.tenant_id,
            resolved.user_id,
        )

    def _default_store_factory(self, resolved: ResolvedContext) -> MonitorStore:
        store = MonitorStore(resolved.paths.monitor_db_path)
        store.initialize(resolved.tenant_id.tree_id)
        return store

    def _default_monitor_factory(self, **kwargs: Any) -> ChangeMonitor:
        return ChangeMonitor(**kwargs)

    @staticmethod
    def _has_enabled_subscriptions(store: MonitorStore) -> bool:
        try:
            return any(
                bool(item.get("enabled"))
                for item in store.list_subscriptions()
            )
        except Exception:
            return False

    def get(self, scope: NotificationScope) -> MonitorEntry | None:
        return self._entries.get(scope)

    def monitor_for(self, scope: NotificationScope) -> ChangeMonitor | None:
        entry = self._entries.get(scope)
        return entry.monitor if entry is not None else None

    def store_for(self, scope: NotificationScope) -> MonitorStore | None:
        entry = self._entries.get(scope)
        return entry.store if entry is not None else None

    def is_running(self, scope: NotificationScope) -> bool:
        entry = self._entries.get(scope)
        return bool(entry is not None and entry.monitor.running)

    def __len__(self) -> int:
        return len(self._entries)

    def status(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "healthy": self.healthy,
            "active_monitors": len(self._entries),
            "max_monitors": self.max_monitors,
        }

    # -- monitor lifecycle -------------------------------------------------

    async def ensure_for_context(self, ctx: Any) -> ChangeMonitor | None:
        """Start/refresh the caller's monitor when an enabled subscription exists."""

        if not self.enabled or not self.healthy:
            return None
        resolved = current_resolved_context()
        if resolved is None:
            raise MissingResolvedContextError(
                "no resolved identity for this request"
            )
        return await self.ensure_for_resolved(resolved)

    async def ensure_for_resolved(
        self, resolved: ResolvedContext
    ) -> ChangeMonitor | None:
        if not self.enabled or not self.healthy:
            return None
        if resolved.tenant.identity_mode == "local":
            return None
        scope = self.scope_for(resolved)
        async with self._lock:
            if self._closed:
                return None
            entry = self._entries.get(scope)
            if entry is not None:
                entry.last_used = self._clock()
                if entry.credential_version == resolved.tenant.credential_version:
                    if not self._has_enabled_subscriptions(entry.store):
                        self._entries.pop(scope, None)
                        await self._stop_entry(
                            entry, "no_enabled_subscriptions"
                        )
                        return None
                    await entry.monitor.ensure_started()
                    return entry.monitor
                self._entries.pop(scope, None)
                await self._stop_entry(entry, "credential_version_changed")
        # Resolve the monitor's own pooled client outside the supervisor lock:
        # credential resolution can evict stale pool entries, and the eviction
        # listener must be able to acquire this lock.
        store = self._store_factory(resolved)
        if not self._has_enabled_subscriptions(store):
            try:
                store.close()
            except Exception:
                pass
            return None
        try:
            monitor_resolved = await self.resolver.resolve_principal(
                resolved.principal
            )
        except Exception:
            try:
                store.close()
            except Exception:
                pass
            raise
        if (
            monitor_resolved.tenant_id != resolved.tenant_id
            or monitor_resolved.user_id != resolved.user_id
        ):
            release = monitor_resolved.release
            if callable(release):
                await release()
            try:
                store.close()
            except Exception:
                pass
            raise IdentityResolutionError(
                "monitor identity does not match its owner"
            )
        async with self._lock:
            if self._closed:
                release = monitor_resolved.release
                if callable(release):
                    await release()
                store.close()
                return None
            existing = self._entries.get(scope)
            if existing is not None:
                # A concurrent request installed the monitor first.
                release = monitor_resolved.release
                if callable(release):
                    await release()
                store.close()
                existing.last_used = self._clock()
                await existing.monitor.ensure_started()
                return existing.monitor
            await self._enforce_capacity_locked()
            monitor = self._monitor_factory(
                gramps=monitor_resolved.client,
                settings=self.settings,
                store=store,
                tree_id=monitor_resolved.tenant_id.tree_id,
                bus=self.bus,
                scope=scope,
                resolved=monitor_resolved,
                identity_mode=monitor_resolved.tenant.identity_mode,
                privacy=self.privacy,
                supervisor=self,
                validate=lambda: self._validate_entry(scope),
            )
            now = self._clock()
            entry = MonitorEntry(
                scope=scope,
                principal=resolved.principal,
                tenant_id=resolved.tenant_id,
                user_id=resolved.user_id,
                credential_version=monitor_resolved.tenant.credential_version,
                resolved=monitor_resolved,
                monitor=monitor,
                store=store,
                started_at=now,
                last_used=now,
            )
            self._entries[scope] = entry
            try:
                await monitor.start()
            except Exception as exc:
                self._entries.pop(scope, None)
                await self._stop_entry(entry, f"start_failed: {exc}")
                raise
            return monitor

    async def stop_scope(
        self, scope: NotificationScope, reason: str = "stopped"
    ) -> bool:
        async with self._lock:
            entry = self._entries.pop(scope, None)
            if entry is None:
                return False
            await self._stop_entry(entry, reason)
            return True

    async def stop_user(
        self, user_id: UserId, reason: str = "user_stopped"
    ) -> int:
        async with self._lock:
            victims = [
                entry
                for entry in self._entries.values()
                if entry.user_id == user_id
            ]
            for entry in victims:
                self._entries.pop(entry.scope, None)
            for entry in victims:
                await self._stop_entry(entry, reason)
            return len(victims)

    async def reconcile(self) -> int:
        """Stop monitors whose credential or subscriptions are no longer valid."""

        stopped = 0
        async with self._lock:
            entries = list(self._entries.values())
        if not self.enabled or not self.healthy:
            for entry in entries:
                if await self.stop_scope(entry.scope, "supervisor_unhealthy"):
                    stopped += 1
            return stopped
        for entry in entries:
            if not await self._credential_valid(entry):
                if await self.stop_scope(entry.scope, "credential_invalid"):
                    stopped += 1
                continue
            if not self._has_enabled_subscriptions(entry.store):
                if await self.stop_scope(
                    entry.scope, "no_enabled_subscriptions"
                ):
                    stopped += 1
                continue
            try:
                await entry.monitor.ensure_started()
            except Exception as exc:
                entry.last_error = f"{type(exc).__name__}: {exc}"[:500]
        return stopped

    async def _enforce_capacity_locked(self) -> None:
        while len(self._entries) >= self.max_monitors:
            oldest = min(
                self._entries.values(), key=lambda entry: entry.last_used
            )
            self._entries.pop(oldest.scope, None)
            await self._stop_entry(oldest, "capacity_evicted")

    async def _stop_entry(self, entry: MonitorEntry, reason: str) -> None:
        entry.last_error = reason
        try:
            await entry.monitor.stop()
        except Exception:  # shutdown boundary
            logger.exception("monitor stop failed for %s", entry.scope.key)
        try:
            entry.store.close()
        except Exception:
            pass
        release = entry.resolved.release
        if callable(release):
            try:
                await release()
            except Exception:
                logger.exception(
                    "monitor client release failed for %s", entry.scope.key
                )

    async def _validate_entry(self, scope: NotificationScope) -> bool:
        entry = self._entries.get(scope)
        if entry is None:
            return False
        if not self.enabled or not self.healthy:
            return False
        if not await self._credential_valid(entry):
            await self.stop_scope(scope, "credential_invalid")
            return False
        if not self._has_enabled_subscriptions(entry.store):
            await self.stop_scope(scope, "no_enabled_subscriptions")
            return False
        # Polling/delivery is activity: keep an actively used monitor from
        # being treated as idle by capacity eviction.
        entry.last_used = self._clock()
        return True

    async def _credential_valid(self, entry: MonitorEntry) -> bool:
        """Return whether the owner's credential is still the monitor's credential."""

        try:
            if self.identity.mode == "service":
                return bool(getattr(self.settings, "has_credentials", False))
            if self.identity.mode != "per-user":
                return False
            provider = self.credential_provider
            if provider is None:
                return False
            api_instance = getattr(self.resolver, "api_instance", None)
            if not isinstance(api_instance, str) or not api_instance:
                api_instance = str(
                    getattr(self.settings, "api_url", "") or ""
                )
            record = await provider.load(
                issuer=entry.user_id.issuer,
                subject=entry.user_id.subject,
                api_instance=api_instance,
            )
            if record is None or not record.has_material:
                return False
            if record.version != entry.credential_version:
                return False
            if record.tree_id and record.tree_id != entry.tenant_id.tree_id:
                return False
            floor = getattr(self.pool, "version_floor", None)
            if callable(floor) and floor(entry.user_id) > entry.credential_version:
                return False
            return True
        except Exception:
            return False

    async def _on_pool_eviction(
        self, user_id: UserId, version: int, reason: str = "evicted"
    ) -> None:
        async with self._lock:
            victims = [
                entry
                for entry in self._entries.values()
                if entry.user_id == user_id
                and (
                    reason == "pool_closed"
                    or entry.credential_version < version
                )
            ]
            for entry in victims:
                self._entries.pop(entry.scope, None)
            for entry in victims:
                await self._stop_entry(entry, f"pool_{reason}")
        if reason == "token_refresh":
            # A routine token rotation retires the old pooled client but the
            # owner is still valid.  Re-resolve the owner's new credential
            # instead of leaving monitoring stopped until the next request.
            # Revocation/explicit eviction never takes this path.
            for entry in victims:
                asyncio.create_task(self._restart_after_refresh(entry))

    async def _restart_after_refresh(self, entry: MonitorEntry) -> None:
        try:
            # Let the evicted poll/delivery stack finish before installing the
            # replacement monitor.
            await asyncio.sleep(0)
            await self.ensure_for_resolved(entry.resolved)
        except Exception as exc:
            logger.warning(
                "Monitor restart after token refresh failed for %s: %s",
                entry.scope.key,
                exc,
            )


__all__ = [
    "MonitorEntry",
    "MonitorFactory",
    "MonitorSupervisor",
    "StoreFactory",
]
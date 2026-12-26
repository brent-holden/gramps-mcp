"""Tenant-scoped store resolution and caching.

The authoritative tenant/user path layout lives in
:class:`gramps_mcp.identity.TenantPaths`; this module reuses it rather than
creating a second resolver.  Local mode keeps the v0.7.0 paths and lifespan
store instances.  Multi-user modes resolve every store from the request's
:class:`~gramps_mcp.identity.TenantContext`, keyed by
``(identity mode, tenant, user)`` and never by credential version, so token
rotation cannot move state.
"""

from __future__ import annotations

import threading
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .identity import (
    TenantId,
    TenantPaths,
    UserId,
    _safe_segment,
    api_instance_segment,
    current_resolved_context,
    user_scope_segment,
)


def safe_segment(value: str, *, label: str = "id") -> str:
    """Encode an identifier as one safe path segment (or a stable hash)."""

    return _safe_segment(value, label=label)


def tenant_label(tenant_id: TenantId) -> str:
    """Return a stable, non-credential tenant label for records."""

    return f"{tenant_id.api_instance}#{tenant_id.tree_id}"


def user_label(user_id: UserId) -> str:
    """Return a stable, non-reversible user label for records."""

    return user_scope_segment(user_id)


def tenant_cache_key(
    identity_mode: str,
    tenant_id: TenantId,
    user_id: UserId,
    paths: TenantPaths,
) -> tuple[str, str, str, str, str, str]:
    """Cache key for per-tenant stores.

    The private root is included so two server configurations (or test
    fixtures) that happen to use the same tenant/user IDs never share a store.
    Credential version is deliberately absent: token rotation must not move
    or duplicate tenant state.
    """

    return (
        identity_mode,
        tenant_id.api_instance,
        tenant_id.tree_id,
        user_id.issuer,
        user_id.subject,
        str(paths.root),
    )


@dataclass(slots=True)
class TenantStores:
    """The private stores and paths for one ``(tenant, user)`` scope."""

    settings: Any
    paths: TenantPaths
    tenant_id: TenantId
    user_id: UserId
    identity_mode: str
    journal: Any
    review: Any
    diff: Any
    monitor: Any

    @property
    def local(self) -> bool:
        return self.paths.local

    @property
    def semantic_index_path(self) -> Path:
        return self.paths.semantic_index_path

    @property
    def monitor_db_path(self) -> Path:
        return self.paths.monitor_db_path

    @property
    def audit_log(self) -> Path | None:
        return self.paths.audit_log

    @property
    def privacy_audit_log(self) -> Path | None:
        return self.paths.privacy_audit_log

    @property
    def temp_dir(self) -> Path | None:
        return self.paths.temp_dir

    @property
    def download_dir(self) -> Path | None:
        return self.paths.download_dir

    def close(self) -> None:
        close = getattr(self.monitor, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass


class TenantStoreFactory:
    """Bounded per-scope store factory/cache.

    Local mode deliberately bypasses the cache: existing local fixtures and
    lifespan singletons remain authoritative.  Multi-user stores are cached by
    tenant/user/private-root, never by credential version.
    """

    def __init__(self, settings: Any, *, max_scopes: int = 256) -> None:
        if max_scopes < 1:
            raise ValueError("max_scopes must be positive")
        self._settings = settings
        self._max_scopes = int(max_scopes)
        self._cache: OrderedDict[
            tuple[str, str, str, str, str, str], TenantStores
        ] = OrderedDict()
        self._lock = threading.Lock()

    def _local_stores(
        self,
        ctx: Any,
        paths: TenantPaths,
        tenant_id: TenantId,
        user_id: UserId,
        identity_mode: str,
    ) -> TenantStores:
        from .diff_store import DiffStore
        from .review_store import ReviewStore
        from .write_journal import WriteJournalStore

        runtime = self._settings
        lifespan: dict[str, Any] = {}
        if ctx is not None:
            try:
                candidate = ctx.request_context.lifespan_context
                if hasattr(candidate, "get"):
                    lifespan = candidate
            except Exception:
                lifespan = {}
            try:
                from .shared import settings as current_settings

                runtime = current_settings(ctx)
            except Exception:
                pass
        journal = lifespan.get("journal_store")
        if not isinstance(journal, WriteJournalStore):
            journal = WriteJournalStore(
                paths.journal_dir,
                max_batches=getattr(runtime, "journal_max_batches", 5000),
                max_batch_bytes=getattr(
                    runtime, "journal_max_batch_bytes", 16 * 1024 * 1024
                ),
                max_snapshot_bytes=getattr(
                    runtime, "journal_max_snapshot_bytes", 128 * 1024 * 1024
                ),
                max_operations=getattr(
                    runtime, "journal_max_operations", 1000
                ),
                retention_days=getattr(
                    runtime, "journal_retention_days", 30
                ),
                idempotency_days=getattr(
                    runtime, "journal_idempotency_days", 7
                ),
                snapshot_mode=getattr(
                    runtime, "journal_snapshot_mode", "full"
                ),
            )
        review_root = getattr(runtime, "review_dir", None) or paths.review_dir
        try:
            from .diff_tools import DiffRuntimeConfig

            diff_root = DiffRuntimeConfig.from_settings(runtime).root
        except Exception:
            diff_root = getattr(runtime, "diff_dir", None) or paths.diff_dir
        review = ReviewStore(review_root)
        diff = DiffStore(diff_root)
        monitor = lifespan.get("monitor_store")
        if monitor is None:
            from .monitor_store import MonitorStore

            monitor = MonitorStore(paths.monitor_db_path)
        return TenantStores(
            settings=runtime,
            paths=paths,
            tenant_id=tenant_id,
            user_id=user_id,
            identity_mode=identity_mode,
            journal=journal,
            review=review,
            diff=diff,
            monitor=monitor,
        )

    def _build(
        self,
        paths: TenantPaths,
        tenant_id: TenantId,
        user_id: UserId,
        identity_mode: str,
        runtime: Any,
    ) -> TenantStores:
        from .diff_store import DiffStore
        from .monitor_store import MonitorStore
        from .review_store import ReviewStore
        from .write_journal import WriteJournalStore
        journal = WriteJournalStore(
            paths.journal_dir,
            max_batches=getattr(runtime, "journal_max_batches", 5000),
            max_batch_bytes=getattr(
                runtime, "journal_max_batch_bytes", 16 * 1024 * 1024
            ),
            max_snapshot_bytes=getattr(
                runtime, "journal_max_snapshot_bytes", 128 * 1024 * 1024
            ),
            max_operations=getattr(runtime, "journal_max_operations", 1000),
            retention_days=getattr(runtime, "journal_retention_days", 30),
            idempotency_days=getattr(runtime, "journal_idempotency_days", 7),
            snapshot_mode=getattr(runtime, "journal_snapshot_mode", "full"),
        )
        return TenantStores(
            settings=runtime,
            paths=paths,
            tenant_id=tenant_id,
            user_id=user_id,
            identity_mode=identity_mode,
            journal=journal,
            review=ReviewStore(paths.review_dir),
            diff=DiffStore(paths.diff_dir),
            monitor=MonitorStore(paths.monitor_db_path),
        )

    def for_context(self, ctx: Any) -> TenantStores:
        """Resolve stores for the request's tenant/user scope."""

        from .identity import confine_tenant_path
        from .shared import tenant, tenant_paths

        paths = tenant_paths(ctx)
        tenant_ctx = tenant(ctx)
        # Reject a symlinked tenant ancestor before any store is built.
        confine_tenant_path(paths.root)
        for candidate in (
            paths.data_dir,
            paths.state_dir,
            paths.journal_dir,
            paths.review_dir,
            paths.diff_dir,
            paths.semantic_index_path,
            paths.monitor_db_path,
            paths.audit_log,
            paths.privacy_audit_log,
            paths.temp_dir,
            paths.download_dir,
        ):
            if candidate is not None:
                confine_tenant_path(candidate)
        if paths.local or tenant_ctx.identity_mode == "local":
            return self._local_stores(
                ctx,
                paths,
                tenant_ctx.tenant_id,
                tenant_ctx.user_id,
                tenant_ctx.identity_mode,
            )
        key = tenant_cache_key(
            tenant_ctx.identity_mode,
            tenant_ctx.tenant_id,
            tenant_ctx.user_id,
            paths,
        )
        with self._lock:
            existing = self._cache.get(key)
            if existing is not None:
                self._cache.move_to_end(key)
                return existing
            runtime = self._settings
            try:
                from .shared import settings as current_settings

                runtime = current_settings(ctx)
            except Exception:
                pass
            stores = self._build(
                paths,
                tenant_ctx.tenant_id,
                tenant_ctx.user_id,
                tenant_ctx.identity_mode,
                runtime,
            )
            self._cache[key] = stores
            while len(self._cache) > self._max_scopes:
                _old_key, old = self._cache.popitem(last=False)
                old.close()
            return stores

    def close(self) -> None:
        with self._lock:
            stores = list(self._cache.values())
            self._cache.clear()
        for item in stores:
            item.close()


_FALLBACK_FACTORY: TenantStoreFactory | None = None
_FALLBACK_LOCK = threading.Lock()


def store_factory(ctx: Any) -> TenantStoreFactory:
    """Return the lifespan factory, or a process-local fallback for fixtures."""

    if ctx is not None:
        try:
            state = ctx.request_context.lifespan_context
        except Exception:
            state = None
        if hasattr(state, "get"):
            factory = state.get("tenant_store_factory")
            if isinstance(factory, TenantStoreFactory):
                return factory
    global _FALLBACK_FACTORY
    with _FALLBACK_LOCK:
        if _FALLBACK_FACTORY is None:
            from .shared import settings

            try:
                runtime = settings(ctx)
            except Exception:
                runtime = None
            _FALLBACK_FACTORY = TenantStoreFactory(runtime)
        return _FALLBACK_FACTORY


def tenant_stores(ctx: Any) -> TenantStores:
    return store_factory(ctx).for_context(ctx)


def journal_store(ctx: Any) -> Any:
    return tenant_stores(ctx).journal


def review_store(ctx: Any) -> Any:
    return tenant_stores(ctx).review


def active_review_store(ctx: Any) -> Any:
    """Return the review backend for the request.

    WS7 makes review the one intentionally shared store in per-user mode.
    All review-producing/consuming paths (review tools, diff conversion,
    write-journal native state) must use this selector so they see the same
    proposals.  Local mode and the explicit file backend keep the private
    per-user JSON store.
    """

    from .collaboration import review_backend

    backend = review_backend(ctx)
    if backend is not None:
        return backend
    return review_store(ctx)


def diff_store(ctx: Any) -> Any:
    return tenant_stores(ctx).diff


def monitor_store(ctx: Any) -> Any:
    return tenant_stores(ctx).monitor


def semantic_index_path(ctx: Any) -> Path:
    from .identity import confine_tenant_path

    return confine_tenant_path(tenant_stores(ctx).semantic_index_path)


def audit_log_path(ctx: Any) -> Path | None:
    """Return the request's audit log, preserving the opt-in configuration."""

    stores = tenant_stores(ctx)
    if getattr(stores.settings, "audit_log", None) is None:
        return None
    from .identity import confine_tenant_path

    path = stores.paths.audit_log
    if path is None:
        return None
    return confine_tenant_path(path)


def privacy_audit_log_path(ctx: Any) -> Path | None:
    """Return the request's privacy audit log, preserving opt-in semantics."""

    stores = tenant_stores(ctx)
    if getattr(stores.settings, "privacy_audit_log", None) is None:
        return None
    from .identity import confine_tenant_path

    path = stores.paths.privacy_audit_log
    if path is None:
        return None
    return confine_tenant_path(path)


def temp_directory(ctx: Any) -> Path | None:
    """Return the private temp directory, or ``None`` for legacy local mode."""

    directory = tenant_stores(ctx).temp_dir
    if directory is None:
        return None
    from .identity import confine_tenant_path

    return confine_tenant_path(directory)


def download_directory(ctx: Any) -> Path | None:
    directory = tenant_stores(ctx).download_dir
    if directory is None:
        return None
    from .identity import confine_tenant_path

    return confine_tenant_path(directory)


def audit_identity(ctx: Any) -> dict[str, str]:
    """Return schema-additive tenant/actor fields for audit records."""

    from .shared import principal, tenant

    try:
        tenant_ctx = tenant(ctx)
        principal_ctx = principal(ctx)
    except Exception:
        return {}
    return {
        "tenant": tenant_label(tenant_ctx.tenant_id),
        "authenticated_actor": principal_ctx.audit_actor,
    }


def current_scope() -> tuple[TenantId, UserId] | None:
    """Return the request's tenant/user when a resolved context exists."""

    resolved = current_resolved_context()
    if resolved is None:
        return None
    return resolved.tenant_id, resolved.user_id


__all__ = [
    "TenantPaths",
    "TenantStores",
    "TenantStoreFactory",
    "active_review_store",
    "api_instance_segment",
    "audit_identity",
    "audit_log_path",
    "current_scope",
    "diff_store",
    "download_directory",
    "journal_store",
    "monitor_store",
    "privacy_audit_log_path",
    "review_store",
    "safe_segment",
    "semantic_index_path",
    "store_factory",
    "temp_directory",
    "tenant_cache_key",
    "tenant_label",
    "tenant_stores",
    "user_label",
    "user_scope_segment",
]
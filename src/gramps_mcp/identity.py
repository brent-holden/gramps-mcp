"""Async identity, tenant, and client-pool foundation.

A tenant is ``(normalized Gramps API instance, stable tree ID)`` and a user is
``(issuer, subject)``.  Neither key contains credential material, so token
rotation changes only the pooled client/cache key, never tenant paths.

The middleware resolves identity, credentials, tree, and a tenant-bound client
before tool dispatch.  Synchronous accessors in :mod:`gramps_mcp.shared` only
read the resulting request-scoped :class:`ResolvedContext`; they never perform
I/O and they fail closed outside local mode.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import logging
import os
import re
import time
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterator, Mapping, Protocol
from urllib.parse import urlsplit, urlunsplit

from mcp.server.auth.provider import AccessToken
from mcp.server.context import (
    CallNext,
    HandlerResult,
    ServerMiddleware,
    ServerRequestContext,
)
from mcp.shared.exceptions import MCPError
from mcp_types import INVALID_REQUEST

from .client import GrampsClient
from .config import IDENTITY_MODES, HttpAuthConfig, IdentityConfig, Settings

logger = logging.getLogger(__name__)

LOCAL_ISSUER = "local"
LOCAL_SUBJECT = "local"
SERVICE_ISSUER = "urn:gramps-mcp:service"
SUBJECT_AUTH_METHODS = frozenset({"introspection", "jwt"})
HTTP_TRANSPORTS = frozenset({"streamable-http", "sse"})
_MAX_SUBJECT_LENGTH = 512
_MAX_ISSUER_LENGTH = 512
_SAFE_SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_SAFE_CLAIM_KEYS = frozenset(
    {
        "iss",
        "sub",
        "aud",
        "scope",
        "scp",
        "client_id",
        "azp",
        "auth_method",
        "exp",
        "iat",
        "nbf",
    }
)


class IdentityError(RuntimeError):
    """Base class for fail-closed identity failures."""


class AuthenticationError(IdentityError):
    """The caller has no usable authenticated identity."""


class IdentityResolutionError(IdentityError):
    """Credentials, tree, or client resolution failed closed."""


class MissingResolvedContextError(IdentityError):
    """A multi-user request reached a sync accessor without middleware."""


class CredentialWriteBackError(IdentityError):
    """A refreshed credential could not be persisted."""


class StaleCredentialVersionError(IdentityResolutionError):
    """A credential/pool version is older than the eviction floor."""


def normalize_api_instance(url: str) -> str:
    """Normalize a Gramps API URL for stable tenant identity."""

    cleaned = (url or "").strip()
    try:
        parsed = urlsplit(cleaned)
    except ValueError:
        return cleaned.rstrip("/")
    if not parsed.scheme or not parsed.netloc:
        return cleaned.rstrip("/")
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        port = parsed.port
    except ValueError:
        port = None
    default_port = (scheme == "https" and port == 443) or (
        scheme == "http" and port == 80
    )
    netloc = host if port is None or default_port else f"{host}:{port}"
    return urlunsplit(
        (scheme, netloc, parsed.path.rstrip("/"), "", "")
    )


def _validate_identity_part(value: Any, label: str, maximum: int) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{label} must be a string")
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{label} must be non-empty")
    if len(cleaned) > maximum:
        raise ValueError(f"{label} is too long")
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in cleaned):
        raise ValueError(f"{label} contains control characters")
    return cleaned


@dataclass(frozen=True, slots=True)
class UserId:
    """Stable user identity ``(issuer, subject)``."""

    issuer: str
    subject: str

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "issuer",
            _validate_identity_part(self.issuer, "issuer", _MAX_ISSUER_LENGTH),
        )
        object.__setattr__(
            self,
            "subject",
            _validate_identity_part(
                self.subject, "subject", _MAX_SUBJECT_LENGTH
            ),
        )

    @property
    def key(self) -> str:
        return f"{self.issuer}\n{self.subject}"


@dataclass(frozen=True, slots=True)
class TenantId:
    """Stable tenant identity ``(Gramps API instance, tree ID)``."""

    api_instance: str
    tree_id: str

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "api_instance",
            normalize_api_instance(self.api_instance),
        )
        object.__setattr__(
            self,
            "tree_id",
            _validate_identity_part(self.tree_id, "tree_id", 256),
        )


@dataclass(frozen=True, slots=True)
class Principal:
    """Authenticated caller identity; never carries raw credentials."""

    user_id: UserId
    client_id: str
    scopes: tuple[str, ...] = ()
    auth_method: str = "unknown"
    claims: Mapping[str, Any] = field(default_factory=dict)
    service: bool = False
    service_principal: str | None = None

    @property
    def audit_actor(self) -> str:
        """Stable audit actor, or the explicit service principal."""

        if self.service_principal is not None:
            return self.service_principal
        return self.user_id.subject

    @property
    def has_stable_subject(self) -> bool:
        return self.service_principal is None


@dataclass(frozen=True, slots=True)
class TenantContext:
    """Tenant and caller identity for one request."""

    tenant_id: TenantId
    principal: Principal
    identity_mode: str
    credential_version: int = 0

    @property
    def user_id(self) -> UserId:
        return self.principal.user_id


def _safe_segment(value: str, *, label: str) -> str:
    cleaned = (value or "").strip()
    if not cleaned:
        raise ValueError(f"{label} must be non-empty")
    if cleaned not in {".", ".."} and _SAFE_SEGMENT.fullmatch(cleaned):
        return cleaned
    digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:16]
    return f"h-{digest}"


def api_instance_segment(api_instance: str) -> str:
    normalized = normalize_api_instance(api_instance)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


def user_scope_segment(user_id: UserId) -> str:
    """Hash the user key so subjects never appear in filesystem paths."""

    return hashlib.sha256(user_id.key.encode("utf-8")).hexdigest()[:16]


_TENANT_SEGMENT_RE = re.compile(r"^[0-9a-f]{16}$")


def _tenant_root_for(path: Path) -> tuple[Path, Path] | None:
    """Return ``(configured_base, tenant_root)`` for a tenant-scoped path.

    Tenant paths have the stable shape
    ``<base>/tenants/<api-hash>/<tree>/<user-hash>/...``.  The API and user
    segments are 16 lowercase hex characters, which lets store code recognize
    its own paths without changing local-mode behavior.
    """

    lexical = Path(os.path.abspath(os.fspath(path)))
    parts = lexical.parts
    for index in range(len(parts) - 3):
        if parts[index] != "tenants":
            continue
        api_segment, _tree_segment, user_segment = parts[
            index + 1 : index + 4
        ]
        if not (
            _TENANT_SEGMENT_RE.fullmatch(api_segment)
            and _TENANT_SEGMENT_RE.fullmatch(user_segment)
        ):
            continue
        # Use the outermost match.  A tenant-controlled suffix could itself
        # contain ``tenants/<api>/<tree>/<user>``; choosing that nested match
        # would move the inferred base below a symlinked ancestor and bypass
        # the component checks in ``confine_tenant_path``.
        return (
            Path(*parts[:index]),
            Path(*parts[: index + 4]),
        )
    return None


def confine_tenant_path(path: Path) -> Path:
    """Reject symlinked ancestors and escapes for tenant-scoped paths.

    Local paths are returned unchanged.  For a path under
    ``<base>/tenants/<api>/<tree>/<user>``, every component below ``base``
    must be a real directory/file (not a symlink), and the fully resolved
    path must remain below both the configured data directory and the tenant
    root.  This closes the case where a symlinked ``tenants`` ancestor makes
    the lexical path look confined while its resolved target is outside the
    configured data directory.
    """

    original = Path(path)
    lexical = Path(os.path.abspath(os.fspath(path)))
    found = _tenant_root_for(lexical)
    if found is None:
        return original
    base, root = found

    current = base
    for component in lexical.relative_to(base).parts:
        current = current / component
        if current.is_symlink():
            raise ValueError(
                "tenant path contains a symlinked path component"
            )

    resolved = lexical.resolve()
    base_resolved = base.resolve()
    root_resolved = root.resolve()
    if resolved != base_resolved and base_resolved not in resolved.parents:
        raise ValueError(
            "tenant path escapes its configured data directory"
        )
    if resolved != root_resolved and root_resolved not in resolved.parents:
        raise ValueError("tenant path escapes its private root")
    return original


@dataclass(frozen=True, slots=True)
class TenantPaths:
    """Private per-user paths, or the exact legacy local paths."""

    root: Path
    data_dir: Path
    state_dir: Path
    journal_dir: Path
    review_dir: Path
    diff_dir: Path
    semantic_index_path: Path
    monitor_db_path: Path
    audit_log: Path | None
    privacy_audit_log: Path | None
    temp_dir: Path | None
    download_dir: Path | None
    local: bool = False

    @classmethod
    def local_from_settings(cls, settings: Any) -> TenantPaths:
        data_dir = Path(getattr(settings, "data_dir", Path(".")))
        journal_dir = Path(
            getattr(settings, "journal_dir", data_dir / "journal")
        )
        return cls(
            root=data_dir,
            data_dir=data_dir,
            state_dir=journal_dir.parent,
            journal_dir=journal_dir,
            review_dir=Path(
                getattr(settings, "review_dir", data_dir / "reviews")
            ),
            diff_dir=Path(getattr(settings, "diff_dir", data_dir / "diffs")),
            semantic_index_path=Path(
                getattr(
                    settings,
                    "semantic_index_path",
                    data_dir / "semantic.sqlite3",
                )
            ),
            monitor_db_path=Path(
                getattr(
                    settings, "monitor_db_path", data_dir / "monitor.sqlite3"
                )
            ),
            audit_log=getattr(settings, "audit_log", None),
            privacy_audit_log=getattr(settings, "privacy_audit_log", None),
            temp_dir=None,
            download_dir=getattr(settings, "download_dir", None),
            local=True,
        )

    @classmethod
    def for_scope(
        cls,
        base_dir: Path,
        tenant_id: TenantId,
        user_id: UserId,
    ) -> TenantPaths:
        """Return ``<base>/tenants/<api-hash>/<tree>/<user-hash>/`` paths."""

        root = (
            Path(base_dir)
            / "tenants"
            / api_instance_segment(tenant_id.api_instance)
            / _safe_segment(tenant_id.tree_id, label="tree_id")
            / user_scope_segment(user_id)
        )
        data_dir = root / "data"
        state_dir = root / "state"
        return cls(
            root=root,
            data_dir=data_dir,
            state_dir=state_dir,
            journal_dir=state_dir / "journal",
            review_dir=state_dir / "reviews",
            diff_dir=state_dir / "diffs",
            semantic_index_path=data_dir / "semantic.sqlite3",
            monitor_db_path=data_dir / "monitor.sqlite3",
            audit_log=state_dir / "audit.jsonl",
            privacy_audit_log=state_dir / "privacy-audit.jsonl",
            temp_dir=root / "tmp",
            download_dir=root / "downloads",
            local=False,
        )

    def path(self, *parts: str) -> Path:
        """Resolve a path below ``root``, rejecting traversal/symlink escapes."""

        if not parts:
            confine_tenant_path(self.root)
            return self.root
        candidate = self.root.joinpath(*parts)
        confine_tenant_path(candidate)
        resolved = candidate.resolve()
        root = self.root.resolve()
        if resolved != root and root not in resolved.parents:
            raise ValueError("tenant path escapes its private root")
        return resolved


@dataclass(frozen=True, slots=True)
class CredentialRecord:
    """Credential material resolved for one caller (WS4 supplies the store)."""

    issuer: str
    subject: str
    api_instance: str
    username: str | None = None
    password: str | None = field(default=None, repr=False)
    access_token: str | None = field(default=None, repr=False)
    refresh_token: str | None = field(default=None, repr=False)
    tree_id: str | None = None
    version: int = 1
    generation: int = 0

    @property
    def has_material(self) -> bool:
        return bool(
            self.access_token
            or self.refresh_token
            or (self.username and self.password)
        )


class CredentialProvider(Protocol):
    """Async per-user credential lookup implemented by WS4."""

    async def load(
        self,
        *,
        issuer: str,
        subject: str,
        api_instance: str,
    ) -> CredentialRecord | None: ...


@dataclass(frozen=True, slots=True)
class TokenUpdate:
    """Refreshed token material to persist through the WS4 token sink."""

    access_token: str | None = field(default=None, repr=False)
    refresh_token: str | None = field(default=None, repr=False)


TokenSink = Callable[[TokenUpdate], Awaitable[int | None]]


@dataclass(frozen=True, slots=True)
class PoolKey:
    """Client-pool key.  ``tenant_id`` is None for a bootstrap client."""

    tenant_id: TenantId | None
    user_id: UserId
    credential_version: int


@dataclass(slots=True)
class _PoolEntry:
    key: PoolKey
    client: Any = field(repr=False)
    last_used: float
    leases: int = 0
    retired: bool = False
    closed: bool = False


@dataclass(slots=True)
class Checkout:
    """One caller's lease on one exact pool entry.

    Handles make checkout identity explicit.  ``promote()`` and ``release()``
    act only on the entry referenced by the handle, never on another caller's
    checkout or a newer generation that happens to reuse the same pool key.
    """

    entry: _PoolEntry = field(repr=False)
    client: Any = field(repr=False)
    released: bool = False


async def _safe_aclose(client: Any) -> None:
    close = getattr(client, "aclose", None)
    if close is None:
        return
    try:
        await close()
    except Exception as exc:  # pragma: no cover - defensive cleanup
        logger.warning("pooled client close failed: %s", type(exc).__name__)


class ClientPool:
    """Bounded async pool of per-user Gramps clients.

    ``get()`` returns a :class:`Checkout` handle and ``release(checkout)``
    returns that exact checkout.  ``promote(checkout, target)`` moves that
    exact lease, so overlapping bootstrap generations cannot close or retire
    another caller's active client.  Eviction, idle reaping, promotion, and
    shutdown only close entries with zero leases.  When every resident client
    is checked out, a new caller may temporarily exceed ``max_clients`` rather
    than closing an active client; idle clients are evicted back to the bound
    on release/reap.
    """

    def __init__(
        self,
        *,
        max_clients: int = 32,
        idle_ttl: float = 300.0,
        reaper_interval: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_clients < 1:
            raise ValueError("max_clients must be positive")
        self._max_clients = int(max_clients)
        self._idle_ttl = max(0.0, float(idle_ttl))
        self._reaper_interval = max(0.1, float(reaper_interval))
        self._clock = clock
        self._entries: dict[PoolKey, _PoolEntry] = {}
        self._retired: list[_PoolEntry] = []
        # Retained for the pool's lifetime: pruning a user's floor would let
        # an in-flight resolver re-insert an evicted credential version.  The
        # map is bounded by the authenticated user population.
        self._version_floors: dict[UserId, int] = {}
        self._lock = asyncio.Lock()
        self._reaper: asyncio.Task[None] | None = None
        self._closed = False
        # Credential-eviction listeners (WS2b).  Called with
        # ``(user_id, version_floor)`` after stale entries are retired so a
        # per-user background monitor can stop instead of falling back to a
        # different client.
        self._eviction_listeners: list[
            Callable[[UserId, int, str], Any]
        ] = []

    def __len__(self) -> int:
        return len(self._entries)

    def keys(self) -> tuple[PoolKey, ...]:
        return tuple(self._entries)

    def _take_client_locked(self, entry: _PoolEntry) -> Any | None:
        if entry.closed:
            return None
        entry.closed = True
        return entry.client

    def _purge_expired_locked(
        self, now: float, protect: frozenset[PoolKey] = frozenset()
    ) -> list[Any]:
        if self._idle_ttl <= 0:
            return []
        expired = [
            key
            for key, entry in self._entries.items()
            if key not in protect
            and entry.leases == 0
            and now - entry.last_used >= self._idle_ttl
        ]
        clients: list[Any] = []
        for key in expired:
            entry = self._entries.pop(key)
            client = self._take_client_locked(entry)
            if client is not None:
                clients.append(client)
        return clients

    def _enforce_bounds_locked(
        self, now: float, protect: frozenset[PoolKey] = frozenset()
    ) -> list[Any]:
        evicted = self._purge_expired_locked(now, protect)
        while len(self._entries) > self._max_clients:
            candidates = [
                entry
                for entry in self._entries.values()
                if entry.leases == 0 and entry.key not in protect
            ]
            if not candidates:
                break
            oldest = min(candidates, key=lambda entry: entry.last_used)
            entry = self._entries.pop(oldest.key)
            client = self._take_client_locked(entry)
            if client is not None:
                evicted.append(client)
        return evicted

    def _enforce_version_floor_locked(self, key: PoolKey) -> None:
        """Reject and prevent re-insertion of stale credential versions."""

        floor = self._version_floors.get(key.user_id, 0)
        if key.credential_version < floor:
            raise StaleCredentialVersionError(
                "credential version is older than the eviction floor"
            )
        if key.credential_version > floor:
            self._version_floors[key.user_id] = key.credential_version

    def version_floor(self, user_id: UserId) -> int:
        return self._version_floors.get(user_id, 0)

    def add_eviction_listener(
        self, listener: Callable[[UserId, int, str], Any]
    ) -> None:
        """Register a credential-eviction listener.

        Listeners may be sync or async.  They run after the pool lock is
        released and after stale clients are closed, so a listener may safely
        release its own checkout.  Listener failures are logged and never
        affect pool operations.
        """

        if listener not in self._eviction_listeners:
            self._eviction_listeners.append(listener)

    def remove_eviction_listener(
        self, listener: Callable[[UserId, int, str], Any]
    ) -> None:
        try:
            self._eviction_listeners.remove(listener)
        except ValueError:
            pass

    async def _notify_eviction(
        self, user_id: UserId, version: int, reason: str
    ) -> None:
        for listener in tuple(self._eviction_listeners):
            try:
                result = listener(user_id, version, reason)
                if inspect.isawaitable(result):
                    await result
            except Exception:  # listener boundary
                logger.exception("client-pool eviction listener failed")

    async def get(
        self,
        key: PoolKey,
        factory: Callable[[], Any],
    ) -> Checkout:
        """Check out one exact lease for ``key``, creating it if needed."""

        now = self._clock()
        async with self._lock:
            if self._closed:
                raise IdentityResolutionError("client pool is closed")
            self._enforce_version_floor_locked(key)
            entry = self._entries.get(key)
            if entry is not None:
                entry.leases += 1
                entry.last_used = now
                return Checkout(entry=entry, client=entry.client)

        client = factory()
        if inspect.isawaitable(client):
            client = await client
        evicted: list[Any] = []
        result: Checkout | None = None
        failure: Exception | None = None
        async with self._lock:
            if self._closed:
                evicted.append(client)
                failure = IdentityResolutionError("client pool is closed")
            else:
                try:
                    self._enforce_version_floor_locked(key)
                except StaleCredentialVersionError as exc:
                    evicted.append(client)
                    failure = exc
                else:
                    existing = self._entries.get(key)
                    if existing is not None:
                        existing.leases += 1
                        existing.last_used = self._clock()
                        evicted.append(client)
                        result = Checkout(
                            entry=existing, client=existing.client
                        )
                    else:
                        entry = _PoolEntry(
                            key=key,
                            client=client,
                            last_used=self._clock(),
                            leases=1,
                        )
                        self._entries[key] = entry
                        evicted.extend(
                            self._enforce_bounds_locked(
                                self._clock(), frozenset({key})
                            )
                        )
                        result = Checkout(entry=entry, client=client)
        for item in evicted:
            await _safe_aclose(item)
        if failure is not None:
            raise failure
        assert result is not None
        return result

    async def release(self, checkout: Checkout) -> None:
        """Release exactly ``checkout``; close its entry if retired and idle."""

        if checkout.released:
            return
        checkout.released = True
        to_close: list[Any] = []
        async with self._lock:
            entry = checkout.entry
            if entry.leases > 0:
                entry.leases -= 1
            entry.last_used = self._clock()
            if entry.leases == 0:
                if entry.retired:
                    try:
                        self._retired.remove(entry)
                    except ValueError:
                        pass
                    client = self._take_client_locked(entry)
                    if client is not None:
                        to_close.append(client)
                else:
                    to_close.extend(
                        self._enforce_bounds_locked(self._clock())
                    )
        for item in to_close:
            await _safe_aclose(item)

    async def promote(
        self, checkout: Checkout, target: PoolKey
    ) -> Checkout:
        """Move exactly ``checkout``'s lease to ``target``.

        The handle identifies one checkout on one entry, so a newer bootstrap
        generation or another caller's retired entry can never be decremented
        or closed on this caller's behalf.
        """

        if checkout.released:
            raise IdentityResolutionError("checkout already released")
        evicted: list[Any] = []
        async with self._lock:
            now = self._clock()
            source_entry = checkout.entry
            if (
                source_entry.key.user_id != target.user_id
                or source_entry.key.credential_version
                != target.credential_version
            ):
                raise StaleCredentialVersionError(
                    "source and target credential versions must match"
                )
            source_floor = self._version_floors.get(
                source_entry.key.user_id, 0
            )
            target_floor = self._version_floors.get(target.user_id, 0)
            if (
                source_entry.key.credential_version < source_floor
                or target.credential_version < target_floor
            ):
                raise StaleCredentialVersionError(
                    "credential version is older than the eviction floor"
                )
            if target.credential_version > target_floor:
                self._version_floors[target.user_id] = (
                    target.credential_version
                )
            target_entry = self._entries.get(target)
            if source_entry is target_entry and not source_entry.retired:
                source_entry.last_used = now
                return checkout
            if target_entry is None:
                # Move the exact entry this checkout references.
                if source_entry.retired:
                    try:
                        self._retired.remove(source_entry)
                    except ValueError:
                        pass
                    source_entry.retired = False
                else:
                    current = self._entries.get(source_entry.key)
                    if current is source_entry:
                        self._entries.pop(source_entry.key, None)
                source_entry.key = target
                source_entry.last_used = now
                self._entries[target] = source_entry
                evicted.extend(
                    self._enforce_bounds_locked(
                        now, frozenset({target})
                    )
                )
                result = checkout
            else:
                # Transfer only this checkout's lease to the existing target.
                if source_entry.leases > 0:
                    source_entry.leases -= 1
                target_entry.leases += 1
                target_entry.last_used = now
                if source_entry.leases == 0:
                    if source_entry.retired:
                        try:
                            self._retired.remove(source_entry)
                        except ValueError:
                            pass
                    else:
                        current = self._entries.get(source_entry.key)
                        if current is source_entry:
                            self._entries.pop(source_entry.key, None)
                    client = self._take_client_locked(source_entry)
                    if client is not None:
                        evicted.append(client)
                checkout.released = True
                result = Checkout(
                    entry=target_entry, client=target_entry.client
                )
                evicted.extend(
                    self._enforce_bounds_locked(
                        now, frozenset({target})
                    )
                )
        for item in evicted:
            await _safe_aclose(item)
        return result

    async def evict_credential_version(
        self,
        user_id: UserId,
        version: int,
        *,
        reason: str = "evicted",
    ) -> None:
        """Stop issuing and close clients older than ``version`` for a user.

        The version is a monotonic floor: later calls cannot lower it, and
        ``get()``/``promote()`` reject keys below it so an in-flight resolver
        cannot re-insert a stale client after this eviction.  ``reason`` lets
        listeners distinguish a routine token refresh (``token_refresh``)
        from an explicit eviction/revocation.
        """

        to_close: list[Any] = []
        async with self._lock:
            floor = self._version_floors.get(user_id, 0)
            if version > floor:
                self._version_floors[user_id] = version
            floor = self._version_floors.get(user_id, 0)
            stale = [
                key
                for key in self._entries
                if key.user_id == user_id
                and key.credential_version < floor
            ]
            for key in stale:
                entry = self._entries.pop(key)
                entry.retired = True
                if entry.leases == 0:
                    client = self._take_client_locked(entry)
                    if client is not None:
                        to_close.append(client)
                else:
                    self._retired.append(entry)
        for client in to_close:
            await _safe_aclose(client)
        if stale:
            await self._notify_eviction(user_id, floor, reason)

    async def write_back_tokens(
        self,
        *,
        user_id: UserId,
        credential_version: int,
        update: TokenUpdate,
        sink: TokenSink,
    ) -> int:
        """Persist refreshed tokens and invalidate old-version clients."""

        try:
            new_version = await sink(update)
        except Exception as exc:
            # The client that observed the rotation may hold stale material.
            # Retire it (and any older generation) so it is not reused.
            await self.evict_credential_version(
                user_id, credential_version + 1, reason="write_back_failed"
            )
            raise CredentialWriteBackError(
                "credential write-back failed"
            ) from exc
        if new_version is None:
            return credential_version
        if not isinstance(new_version, int) or new_version < 1:
            raise CredentialWriteBackError(
                "credential write-back returned an invalid version"
            )
        if new_version > credential_version:
            await self.evict_credential_version(
                user_id, new_version, reason="token_refresh"
            )
        return new_version

    async def reap_idle(self) -> None:
        async with self._lock:
            clients = self._enforce_bounds_locked(self._clock())
        for client in clients:
            await _safe_aclose(client)

    def start_reaper(self) -> None:
        if self._reaper is not None or self._closed:
            return

        async def _run() -> None:
            while True:
                await asyncio.sleep(self._reaper_interval)
                await self.reap_idle()

        self._reaper = asyncio.create_task(_run())

    async def stop_reaper(self) -> None:
        task = self._reaper
        self._reaper = None
        if task is None:
            return
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass

    async def aclose(self) -> None:
        await self.stop_reaper()
        to_close: list[Any] = []
        async with self._lock:
            self._closed = True
            entries = list(self._entries.values())
            self._entries.clear()
            for entry in entries:
                entry.retired = True
                if entry.leases == 0:
                    client = self._take_client_locked(entry)
                    if client is not None:
                        to_close.append(client)
                else:
                    self._retired.append(entry)
            remaining: list[_PoolEntry] = []
            for entry in self._retired:
                if entry.leases == 0:
                    client = self._take_client_locked(entry)
                    if client is not None:
                        to_close.append(client)
                else:
                    remaining.append(entry)
            self._retired = remaining
            users = {entry.key.user_id for entry in entries}
            users.update(self._version_floors)
        for client in to_close:
            await _safe_aclose(client)
        for user_id in users:
            await self._notify_eviction(
                user_id, self._version_floors.get(user_id, 0), "pool_closed"
            )


_RESOLVED_CONTEXT: ContextVar[ResolvedContext | None] = ContextVar(
    "gramps_mcp_resolved_context", default=None
)


def current_resolved_context() -> ResolvedContext | None:
    return _RESOLVED_CONTEXT.get()


def set_resolved_context(context: ResolvedContext) -> Token:
    return _RESOLVED_CONTEXT.set(context)


def reset_resolved_context(token: Token) -> None:
    _RESOLVED_CONTEXT.reset(token)


@contextmanager
def resolved_context_scope(context: ResolvedContext) -> Iterator[None]:
    token = set_resolved_context(context)
    try:
        yield
    finally:
        reset_resolved_context(token)


@dataclass(frozen=True, slots=True)
class ResolvedContext:
    """Request-scoped result of async identity/credential/tree resolution."""

    tenant: TenantContext
    client: Any = field(repr=False)
    paths: TenantPaths
    release: Callable[[], Awaitable[None]] | None = field(
        default=None, repr=False
    )

    @property
    def tenant_id(self) -> TenantId:
        return self.tenant.tenant_id

    @property
    def principal(self) -> Principal:
        return self.tenant.principal

    @property
    def user_id(self) -> UserId:
        return self.tenant.principal.user_id


def _safe_claims(claims: Mapping[str, Any] | None) -> dict[str, Any]:
    if not isinstance(claims, Mapping):
        return {}
    safe: dict[str, Any] = {}
    for key in _SAFE_CLAIM_KEYS:
        if key not in claims:
            continue
        value = claims[key]
        if isinstance(value, (str, int, float, bool)) or value is None:
            safe[key] = value
        elif isinstance(value, (list, tuple)) and all(
            isinstance(item, (str, int, float, bool)) for item in value
        ):
            safe[key] = list(value)
    return safe


def local_principal() -> Principal:
    return Principal(
        user_id=UserId(LOCAL_ISSUER, LOCAL_SUBJECT),
        client_id="local",
        scopes=(),
        auth_method="local",
        claims={"auth_method": "local"},
    )


def validate_identity_config(
    identity: IdentityConfig,
    auth_config: HttpAuthConfig,
    *,
    transport: str | None = None,
    service_credentials_available: bool = True,
    require_transport: bool = True,
) -> IdentityConfig:
    """Fail startup for unsafe identity/auth/transport combinations."""

    if identity.mode not in IDENTITY_MODES:
        raise ValueError(f"unknown identity mode: {identity.mode!r}")
    if identity.mode == "local":
        return identity
    if identity.mode == "service":
        if not service_credentials_available:
            raise ValueError(
                "service identity mode requires explicit Gramps service "
                "credentials"
            )
        return identity

    # per-user mode.  Serving without an explicit transport is treated as
    # stdio, which has no user subject.  Non-serving callers (doctor,
    # tool-docs) pass require_transport=False.  Explicit transports must be
    # exact HTTP transport names: case/whitespace variants are rejected.
    if transport is None:
        if require_transport:
            raise ValueError(
                "per-user identity mode requires an explicit HTTP transport "
                "with an authenticated subject"
            )
    elif transport == "stdio":
        raise ValueError(
            "per-user identity mode requires HTTP transport with an "
            "authenticated subject; stdio has no user identity"
        )
    elif transport not in HTTP_TRANSPORTS:
        raise ValueError(
            "per-user identity mode requires an HTTP transport "
            "(streamable-http or sse)"
        )
    if not getattr(auth_config, "enabled", False):
        raise ValueError(
            "per-user identity mode requires HTTP authentication"
        )
    if getattr(auth_config, "token", None):
        raise ValueError(
            "per-user identity mode does not allow static bearer tokens; "
            "use JWT or introspection with a stable subject"
        )

    subject_methods: list[str] = []
    introspection_url = getattr(auth_config, "introspection_url", None)
    if introspection_url:
        if not getattr(auth_config, "require_subject", False):
            raise ValueError(
                "per-user identity mode requires introspection subject "
                "enforcement (GRAMPS_MCP_HTTP_REQUIRE_SUBJECT=true)"
            )
        subject_methods.append("introspection")
    # WS3 adds JWT settings.  Recognize a subject-enforcing JWT verifier
    # without inventing the JWT implementation in this workstream.
    if getattr(auth_config, "jwt_enabled", False):
        if not getattr(auth_config, "jwt_require_subject", True):
            raise ValueError(
                "per-user identity mode requires JWT subject enforcement"
            )
        subject_methods.append("jwt")
    if not subject_methods:
        raise ValueError(
            "per-user identity mode requires JWT or introspection "
            "authentication that yields a stable subject"
        )
    return identity


class IdentityResolver:
    """Resolve a request's principal, credentials, tree, and client."""

    def __init__(
        self,
        *,
        settings: Settings,
        identity: IdentityConfig,
        pool: ClientPool,
        credential_provider: CredentialProvider | None = None,
        token_sink: TokenSink | None = None,
        token_sink_factory: (
            Callable[[CredentialRecord], TokenSink | None] | None
        ) = None,
        client_factory: Callable[[Settings, CredentialRecord], Any] | None = None,
        tree_resolver: Callable[[Any, Settings], Awaitable[str]] | None = None,
        clock: Callable[[], float] = time.monotonic,
        tree_cache_ttl: float = 300.0,
        tree_cache_max: int = 1024,
    ) -> None:
        self._settings = settings
        self._identity = identity
        self._pool = pool
        self._credential_provider = credential_provider
        self.token_sink = token_sink
        self._token_sink_factory = token_sink_factory
        self._client_factory = client_factory or self._default_client_factory
        self._tree_resolver = tree_resolver
        self._clock = clock
        self._tree_cache_ttl = max(0.0, float(tree_cache_ttl))
        self._tree_cache_max = max(1, int(tree_cache_max))
        self._tree_cache: dict[tuple[str, str, int], tuple[float, str]] = {}
        self._tree_lock = asyncio.Lock()

    def _default_client_factory(
        self, settings: Settings, credentials: CredentialRecord
    ) -> GrampsClient:
        sink: TokenSink | None = None
        if self._token_sink_factory is not None:
            sink = self._token_sink_factory(credentials)
        elif self.token_sink is not None:
            sink = self.token_sink
        return GrampsClient(settings, token_sink=sink)

    @property
    def api_instance(self) -> str:
        return normalize_api_instance(self._settings.api_url)

    def _principal_from_token(
        self, token: AccessToken | None
    ) -> Principal:
        if token is None:
            if self._identity.mode == "service":
                name = self._identity.service_principal
                return Principal(
                    user_id=UserId(SERVICE_ISSUER, name),
                    client_id="service",
                    auth_method="service",
                    claims={"auth_method": "service"},
                    service=True,
                    service_principal=name,
                )
            raise AuthenticationError("authentication required")

        claims = _safe_claims(token.claims)
        method = claims.get("auth_method")
        if not isinstance(method, str) or not method:
            method = "unknown"
        claims["auth_method"] = method
        issuer = claims.get("iss")
        subject = token.subject if token.subject is not None else claims.get("sub")
        stable = (
            isinstance(issuer, str)
            and bool(issuer.strip())
            and isinstance(subject, str)
            and bool(subject.strip())
        )
        if self._identity.mode == "per-user":
            if method not in SUBJECT_AUTH_METHODS or not stable:
                raise AuthenticationError(
                    "authenticated token has no stable subject"
                )
        if stable:
            assert isinstance(issuer, str) and isinstance(subject, str)
            user_id = UserId(issuer, subject)
            return Principal(
                user_id=user_id,
                client_id=str(token.client_id or "unknown"),
                scopes=tuple(
                    item for item in token.scopes if isinstance(item, str)
                ),
                auth_method=method,
                claims=claims,
                service=self._identity.mode == "service",
                service_principal=None,
            )
        if self._identity.mode != "service":
            raise AuthenticationError(
                "authenticated token has no stable subject"
            )
        name = self._identity.service_principal
        return Principal(
            user_id=UserId(SERVICE_ISSUER, name),
            client_id=str(token.client_id or "service"),
            scopes=tuple(
                item for item in token.scopes if isinstance(item, str)
            ),
            auth_method=method,
            claims=claims,
            service=True,
            service_principal=name,
        )

    def _service_credentials(self) -> CredentialRecord:
        return CredentialRecord(
            issuer=SERVICE_ISSUER,
            subject=self._identity.service_principal,
            api_instance=self.api_instance,
            username=self._settings.username,
            password=self._settings.password,
            access_token=self._settings.access_token,
            refresh_token=self._settings.refresh_token,
            tree_id=self._identity.tree_id
            or self._settings.semantic_tree_id,
            version=0,
        )

    async def _load_credentials(
        self, principal: Principal
    ) -> CredentialRecord:
        if self._credential_provider is None:
            raise IdentityResolutionError(
                "no credential store is configured for per-user mode"
            )
        record = await self._credential_provider.load(
            issuer=principal.user_id.issuer,
            subject=principal.user_id.subject,
            api_instance=self.api_instance,
        )
        if record is None or not record.has_material:
            raise IdentityResolutionError(
                "no Gramps credentials are registered for this caller"
            )
        if (
            record.issuer != principal.user_id.issuer
            or record.subject != principal.user_id.subject
            or normalize_api_instance(record.api_instance)
            != self.api_instance
        ):
            raise IdentityResolutionError(
                "credential record identity does not match the caller"
            )
        return record

    def _settings_for(
        self, credentials: CredentialRecord, tree_id: str | None
    ) -> Settings:
        return replace(
            self._settings,
            username=credentials.username,
            password=credentials.password,
            access_token=credentials.access_token,
            refresh_token=credentials.refresh_token,
            semantic_tree_id=tree_id,
        )

    async def _resolve_tree(
        self,
        client: Any,
        user_id: UserId,
        credential_version: int,
        settings: Settings,
    ) -> str:
        key = (self.api_instance, user_id.key, credential_version)
        now = self._clock()
        async with self._tree_lock:
            cached = self._tree_cache.get(key)
            if cached is not None:
                if cached[0] > now:
                    return cached[1]
                self._tree_cache.pop(key, None)
        if self._tree_resolver is not None:
            tree_id = await self._tree_resolver(client, settings)
        else:
            from .monitoring import resolve_monitor_tree

            tree_id = await resolve_monitor_tree(client, settings)
        if not isinstance(tree_id, str) or not tree_id.strip():
            raise IdentityResolutionError("Gramps tree identity is unresolved")
        tree_id = tree_id.strip()
        if self._tree_cache_ttl > 0:
            async with self._tree_lock:
                now = self._clock()
                expired = [
                    cached_key
                    for cached_key, (expires_at, _value)
                    in self._tree_cache.items()
                    if expires_at <= now
                ]
                for cached_key in expired:
                    self._tree_cache.pop(cached_key, None)
                while len(self._tree_cache) >= self._tree_cache_max:
                    oldest = min(
                        self._tree_cache.items(),
                        key=lambda item: item[1][0],
                    )[0]
                    self._tree_cache.pop(oldest, None)
                self._tree_cache[key] = (
                    now + self._tree_cache_ttl,
                    tree_id,
                )
        return tree_id

    async def _drop_tree_cache(
        self, user_id: UserId, credential_version: int
    ) -> None:
        if self._tree_cache_ttl <= 0:
            return
        async with self._tree_lock:
            self._tree_cache.pop(
                (self.api_instance, user_id.key, credential_version),
                None,
            )

    def _release_callback(
        self, checkout: Checkout
    ) -> Callable[[], Awaitable[None]]:
        async def _release() -> None:
            await self._pool.release(checkout)

        return _release

    async def _resolve_per_user(
        self, principal: Principal, configured_tree: str | None
    ) -> ResolvedContext:
        """Resolve one per-user request, retrying across credential changes.

        A token refresh or operator replacement can change the credential
        version while bootstrap tree resolution or tenant-client construction
        is in flight.  The tree is re-resolved with a fresh bootstrap client
        whenever the version changes, and the pool's monotonic version floor
        prevents a stale tenant client from being re-inserted after eviction.
        """

        for _attempt in range(3):
            credentials = await self._load_credentials(principal)
            credential_version = credentials.version
            bootstrap_settings = self._settings_for(
                credentials, configured_tree
            )
            bootstrap_key = PoolKey(
                None, principal.user_id, credential_version
            )
            try:
                bootstrap_checkout = await self._pool.get(
                    bootstrap_key,
                    lambda: self._client_factory(
                        bootstrap_settings, credentials
                    ),
                )
            except StaleCredentialVersionError:
                await self._drop_tree_cache(
                    principal.user_id, credential_version
                )
                continue
            bootstrap_held = True
            tenant_checkout: Checkout | None = None
            try:
                tree_id = await self._resolve_tree(
                    bootstrap_checkout.client,
                    principal.user_id,
                    credential_version,
                    bootstrap_settings,
                )
                latest = await self._load_credentials(principal)
                if latest.version != credential_version:
                    # The credential changed while the tree was being
                    # resolved.  It may now name a different Gramps account,
                    # so discard the old tree and retry with a fresh
                    # bootstrap client instead of migrating its cache entry.
                    # A version-only advance is a routine token refresh;
                    # a generation change is an operator replacement.
                    reason = (
                        "token_refresh"
                        if latest.version > credential_version
                        and latest.generation == credentials.generation
                        else "credential_replaced"
                    )
                    await self._drop_tree_cache(
                        principal.user_id, credential_version
                    )
                    await self._pool.evict_credential_version(
                        principal.user_id, latest.version, reason=reason
                    )
                    await self._pool.release(bootstrap_checkout)
                    bootstrap_held = False
                    continue
                if latest.tree_id and latest.tree_id != tree_id:
                    raise IdentityResolutionError(
                        "credential record is bound to a different tree"
                    )
                tenant_id = TenantId(self.api_instance, tree_id)
                paths = TenantPaths.for_scope(
                    self._settings.data_dir, tenant_id, principal.user_id
                )
                tenant_key = PoolKey(
                    tenant_id, principal.user_id, credential_version
                )
                if configured_tree:
                    tenant_checkout = await self._pool.promote(
                        bootstrap_checkout, tenant_key
                    )
                    bootstrap_held = False
                else:
                    user_settings = self._settings_for(latest, tree_id)
                    tenant_checkout = await self._pool.get(
                        tenant_key,
                        lambda: self._client_factory(
                            user_settings, latest
                        ),
                    )
                    await self._pool.release(bootstrap_checkout)
                    bootstrap_held = False
                # A concurrent refresh may have advanced the version while
                # the tenant client was being built.  Re-validate before
                # returning; the pool floor also rejects stale insertions.
                confirmed = await self._load_credentials(principal)
                if (
                    confirmed.version != credential_version
                    or self._pool.version_floor(principal.user_id)
                    > credential_version
                ):
                    if confirmed.version != credential_version:
                        reason = (
                            "token_refresh"
                            if confirmed.version > credential_version
                            and confirmed.generation
                            == credentials.generation
                            else "credential_replaced"
                        )
                    else:
                        # The pool floor advanced without a credential
                        # version change: explicit eviction, not a refresh.
                        reason = "evicted"
                    await self._drop_tree_cache(
                        principal.user_id, credential_version
                    )
                    await self._pool.evict_credential_version(
                        principal.user_id, confirmed.version, reason=reason
                    )
                    await self._pool.release(tenant_checkout)
                    tenant_checkout = None
                    continue
                return ResolvedContext(
                    tenant=TenantContext(
                        tenant_id=tenant_id,
                        principal=principal,
                        identity_mode=self._identity.mode,
                        credential_version=credential_version,
                    ),
                    client=tenant_checkout.client,
                    paths=paths,
                    release=self._release_callback(tenant_checkout),
                )
            except StaleCredentialVersionError:
                await self._drop_tree_cache(
                    principal.user_id, credential_version
                )
                if bootstrap_held:
                    await self._pool.release(bootstrap_checkout)
                    bootstrap_held = False
                if tenant_checkout is not None:
                    await self._pool.release(tenant_checkout)
                    tenant_checkout = None
                continue
            except BaseException:
                if bootstrap_held:
                    await self._pool.release(bootstrap_checkout)
                if tenant_checkout is not None:
                    await self._pool.release(tenant_checkout)
                raise
        raise IdentityResolutionError(
            "credential version changed repeatedly during resolution"
        )

    async def resolve(
        self,
        access_token: AccessToken | None = None,
        *,
        use_auth_context: bool = True,
    ) -> ResolvedContext:
        """Resolve the current request, failing closed on any ambiguity."""

        if self._identity.mode == "local":
            principal = local_principal()
            credentials = self._service_credentials()
            tree_id = (
                self._identity.tree_id
                or self._settings.semantic_tree_id
                or "local"
            )
            tenant_id = TenantId(self.api_instance, tree_id)
            user_settings = self._settings_for(credentials, tree_id)
            key = PoolKey(tenant_id, principal.user_id, 0)
            local_checkout = await self._pool.get(
                key,
                lambda: self._client_factory(user_settings, credentials),
            )
            return ResolvedContext(
                tenant=TenantContext(
                    tenant_id=tenant_id,
                    principal=principal,
                    identity_mode="local",
                    credential_version=0,
                ),
                client=local_checkout.client,
                paths=TenantPaths.local_from_settings(self._settings),
                release=self._release_callback(local_checkout),
            )

        token = access_token
        if token is None and use_auth_context:
            from mcp.server.auth.middleware.auth_context import get_access_token

            token = get_access_token()
        principal = self._principal_from_token(token)

        configured_tree = (
            self._identity.tree_id or self._settings.semantic_tree_id
        )
        if self._identity.mode == "per-user":
            return await self._resolve_per_user(principal, configured_tree)

        return await self._resolve_service(
            principal, configured_tree
        )

    async def _resolve_service(
        self, principal: Principal, configured_tree: str | None
    ) -> ResolvedContext:
        """Resolve the configured service principal's tenant client."""

        credentials = self._service_credentials()
        credential_version = 0
        bootstrap_settings = self._settings_for(
            credentials, configured_tree
        )
        bootstrap_key = PoolKey(
            None, principal.user_id, credential_version
        )
        bootstrap_checkout = await self._pool.get(
            bootstrap_key,
            lambda: self._client_factory(bootstrap_settings, credentials),
        )
        bootstrap_held = True
        tenant_checkout: Checkout | None = None
        try:
            tree_id = await self._resolve_tree(
                bootstrap_checkout.client,
                principal.user_id,
                credential_version,
                bootstrap_settings,
            )
            if credentials.tree_id and credentials.tree_id != tree_id:
                raise IdentityResolutionError(
                    "credential record is bound to a different tree"
                )
            tenant_id = TenantId(self.api_instance, tree_id)
            paths = TenantPaths.for_scope(
                self._settings.data_dir, tenant_id, principal.user_id
            )
            tenant_key = PoolKey(
                tenant_id, principal.user_id, credential_version
            )
            if configured_tree:
                tenant_checkout = await self._pool.promote(
                    bootstrap_checkout, tenant_key
                )
                bootstrap_held = False
            else:
                user_settings = self._settings_for(credentials, tree_id)
                tenant_checkout = await self._pool.get(
                    tenant_key,
                    lambda: self._client_factory(
                        user_settings, credentials
                    ),
                )
                await self._pool.release(bootstrap_checkout)
                bootstrap_held = False
            return ResolvedContext(
                tenant=TenantContext(
                    tenant_id=tenant_id,
                    principal=principal,
                    identity_mode=self._identity.mode,
                    credential_version=credential_version,
                ),
                client=tenant_checkout.client,
                paths=paths,
                release=self._release_callback(tenant_checkout),
            )
        except BaseException:
            if bootstrap_held:
                await self._pool.release(bootstrap_checkout)
            if tenant_checkout is not None:
                await self._pool.release(tenant_checkout)
            raise

    async def resolve_principal(
        self,
        principal: Principal,
        *,
        configured_tree: str | None = None,
    ) -> ResolvedContext:
        """Resolve an explicit owning principal for a background worker.

        Background monitors must never use the lifespan fallback client.  This
        method loads the owner's own credential record and checks out the
        owner's own pooled client, exactly like a request, and returns a
        releasable :class:`ResolvedContext`.
        """

        if self._identity.mode == "local":
            return await self.resolve()
        tree = configured_tree
        if tree is None:
            tree = self._identity.tree_id or self._settings.semantic_tree_id
        if self._identity.mode == "per-user":
            if principal.service:
                raise IdentityResolutionError(
                    "a service principal cannot own a per-user monitor"
                )
            return await self._resolve_per_user(principal, tree)
        if not principal.service:
            raise IdentityResolutionError(
                "a non-service principal cannot own a service monitor"
            )
        # Service mode may keep a stable caller subject as the audit actor;
        # its namespace is still resolved with the configured service
        # credentials, exactly like a request.
        return await self._resolve_service(principal, tree)



class IdentityMiddleware(ServerMiddleware[Any]):
    """Resolve identity before tool/resource dispatch in multi-user modes."""

    def __init__(self, lifespan_state: Mapping[str, Any]) -> None:
        self._state = lifespan_state

    async def __call__(
        self,
        ctx: ServerRequestContext[Any, Any],
        call_next: CallNext,
    ) -> HandlerResult:
        mode = self._state.get("identity_mode", "local")
        if mode == "local" or ctx.request_id is None:
            return await call_next(ctx)
        if mode not in IDENTITY_MODES:
            raise MCPError(INVALID_REQUEST, "Authentication failed")
        resolver = self._state.get("identity_resolver")
        if resolver is None or not callable(
            getattr(resolver, "resolve", None)
        ):
            raise MCPError(INVALID_REQUEST, "Authentication failed")
        try:
            resolved = await resolver.resolve()
        except IdentityError as exc:
            logger.info(
                "request identity rejected: %s", type(exc).__name__
            )
            raise MCPError(INVALID_REQUEST, "Authentication failed") from exc
        except Exception as exc:
            logger.info(
                "request identity failed: %s", type(exc).__name__
            )
            raise MCPError(INVALID_REQUEST, "Authentication failed") from exc
        token = set_resolved_context(resolved)
        try:
            return await call_next(ctx)
        finally:
            reset_resolved_context(token)
            if resolved.release is not None:
                try:
                    await resolved.release()
                except Exception as exc:
                    logger.info(
                        "request client release failed: %s",
                        type(exc).__name__,
                    )
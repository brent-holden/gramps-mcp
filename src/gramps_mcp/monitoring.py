from __future__ import annotations

import asyncio
import inspect
import json
import logging
import random
import secrets
import time
from dataclasses import dataclass, field
from functools import wraps
from datetime import datetime, timezone
from typing import Annotated, Any, Literal, Sequence
from urllib.parse import quote

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.subscriptions import ResourceUpdated, SubscriptionBus
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .audit import audit_tool
from .client import GrampsApiError, GrampsClient
from .config import Settings
from .identity import resolved_context_scope
from .monitor_store import (
    MonitorStore,
    TreeIdentityError,
    TreeIdentityUnresolvedError,
    new_delivery_id,
    new_event_id,
    new_subscription_id,
)
from .privacy import (
    PrivacyPolicy,
    _resolve_private_references,
    privacy_cache_scope,
    redact_record,
    resolve_living_status,
)
from .research_log import MARKER, RESULT_VALUES, parse_entry
from .shared import (
    CLASS_NAMES,
    LOCAL_WRITE,
    OBJECT_PATHS,
    READ_ONLY,
    client,
    settings,
    tool_errors,
)
from .tool_catalog import compose_description
from .toolsets import tool_enabled
from .webhooks import deliver_due_webhooks

logger = logging.getLogger(__name__)

CHANGES_RESOURCE = "gramps://changes"
MAX_PAGES = 10
MAX_TRANSACTIONS = 1000
MAX_EVENTS = 1000
MAX_EVENT_BYTES = 1024 * 1024
MAX_PRIVACY_LOOKUPS = 25
MAX_NOTE_LOOKUPS = 25
MAX_PAYLOAD_BYTES = 64 * 1024
OBJECTIVE_LIMIT = 500
EVENT_PAGE_SIZE = 100
PERMANENT_NOTE_HTTP_STATUSES = frozenset({400, 401, 403, 404, 405, 410, 422})


def _privacy_cached(func):
    """Run one poll inside a shared raw privacy/living cache."""

    @wraps(func)
    async def wrapper(*args, **kwargs):
        with privacy_cache_scope():
            return await func(*args, **kwargs)

    return wrapper


ChangeType = Literal["add", "update", "delete"]
EVENT_KINDS = frozenset(
    {
        "record.added",
        "record.updated",
        "record.deleted",
        "task.status",
        "review.status",
        "research_log.added",
        "research_log.updated",
        "research_log.removed",
    }
)
RECORD_KIND = {
    "add": "record.added",
    "update": "record.updated",
    "delete": "record.deleted",
}
CLASS_TO_OBJECT = {
    class_name.lower(): object_type for object_type, class_name in CLASS_NAMES.items()
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def change_resource_uri(subscription_id: str) -> str:
    return f"{CHANGES_RESOURCE}/{subscription_id}"


def _json_size(value: Any) -> int:
    return len(
        json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    )


def _truncate(value: Any, limit: int) -> str | None:
    if value is None:
        return None
    text = str(value)
    return text if len(text) <= limit else text[: limit - 1] + "…"


class SubscriptionFilter(BaseModel):
    """Server-side filter applied before an event is stored."""

    model_config = ConfigDict(extra="ignore")

    object_types: list[str] = Field(default_factory=list, max_length=50)
    change_types: list[ChangeType] = Field(default_factory=list, max_length=3)
    handles: list[str] = Field(default_factory=list, max_length=500)
    users: list[str] = Field(default_factory=list, max_length=100)
    include_tasks: bool = False
    task_states: list[str] = Field(default_factory=list, max_length=50)
    include_review: bool = True
    review_statuses: list[str] = Field(default_factory=list, max_length=50)
    include_research_log: bool = False
    research_log_results: list[str] = Field(default_factory=list, max_length=10)
    include_payload: bool = False
    policy: PrivacyPolicy = Field(default_factory=PrivacyPolicy)

    @field_validator("policy", mode="before")
    @classmethod
    def _default_policy(cls, value: Any) -> Any:
        return PrivacyPolicy() if value is None else value

    @field_validator("object_types")
    @classmethod
    def _known_object_types(cls, value: list[str]) -> list[str]:
        unknown = sorted(set(value) - set(OBJECT_PATHS))
        if unknown:
            raise ValueError("Unknown object type(s): " + ", ".join(unknown))
        return list(dict.fromkeys(value))

    @field_validator("handles")
    @classmethod
    def _valid_handles(cls, value: list[str]) -> list[str]:
        cleaned = []
        for handle in value:
            if not handle or len(handle) > 128:
                raise ValueError("Handles must be 1-128 characters")
            cleaned.append(handle)
        return list(dict.fromkeys(cleaned))

    @field_validator("users")
    @classmethod
    def _valid_users(cls, value: list[str]) -> list[str]:
        return list(dict.fromkeys(user.strip()[:100] for user in value if user.strip()))

    @field_validator("research_log_results")
    @classmethod
    def _known_results(cls, value: list[str]) -> list[str]:
        unknown = sorted(set(value) - set(RESULT_VALUES))
        if unknown:
            raise ValueError("Unknown research-log result(s): " + ", ".join(unknown))
        return list(dict.fromkeys(value))

    @classmethod
    def from_value(
        cls, value: SubscriptionFilter | dict[str, Any] | None
    ) -> SubscriptionFilter:
        if value is None:
            return cls()
        if isinstance(value, cls):
            return value
        return cls.model_validate(value)


class ChangeEvent(BaseModel):
    """Normalized event stored for a subscription."""

    model_config = ConfigDict(extra="ignore")

    id: int = 0
    event_id: str
    kind: str
    occurred_at: str
    transaction_id: int | None = None
    object: dict[str, Any] | None = None
    change_type: str | None = None
    user: str | None = None
    task: dict[str, Any] | None = None
    review: dict[str, Any] | None = None
    research_log: dict[str, Any] | None = None
    payload: dict[str, Any] | None = None
    payload_omitted: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json", exclude_none=True)


@dataclass(slots=True)
class NormalizedChange:
    transaction_id: int
    index: int
    object_type: str
    object_class: str
    handle: str
    gramps_id: str | None
    change_type: ChangeType
    user: str | None
    occurred_at: str
    old: dict[str, Any] | None
    new: dict[str, Any] | None

    def object_ref(self) -> dict[str, Any]:
        ref: dict[str, Any] = {
            "type": self.object_type,
            "handle": self.handle,
        }
        if self.gramps_id:
            ref["gramps_id"] = self.gramps_id
        return ref

    def record(self) -> dict[str, Any] | None:
        if self.change_type == "delete":
            return self.old
        return self.new if self.new is not None else self.old


@dataclass
class NoteLookup:
    """Bounded, cached note fetcher for research-log detection."""

    gramps: GrampsClient
    budget: int | None = None
    cache: dict[str, dict[str, Any] | None] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    unresolved: bool = False
    permanent_failure: bool = False
    budget_exhausted: bool = False

    def __post_init__(self) -> None:
        if self.budget is None:
            self.budget = MAX_NOTE_LOOKUPS

    async def get(self, handle: str) -> dict[str, Any] | None:
        if handle in self.cache:
            return self.cache[handle]
        assert self.budget is not None
        if self.budget <= 0:
            # Deterministic for this transaction set: retrying the same
            # poll would exhaust the budget at the same point. Warn and skip
            # rather than stalling the cursor forever.
            self.budget_exhausted = True
            self.warnings.append(
                "Research-log note lookup budget exhausted; skipped a note."
            )
            self.cache[handle] = None
            return None
        self.budget -= 1
        return await self._fetch_and_cache(handle)

    async def _fetch_and_cache(self, handle: str) -> dict[str, Any] | None:
        """Fetch one note and record the same warnings as ``get``."""

        try:
            payload = await self.gramps.get_json(
                f"/api/notes/{quote(handle, safe='')}",
                params={"strip": "true"},
            )
        except GrampsApiError as exc:
            if exc.status_code in PERMANENT_NOTE_HTTP_STATUSES:
                self.permanent_failure = True
                self.warnings.append(
                    "Could not fetch a note for research-log detection "
                    f"(HTTP {exc.status_code}); permanently skipping it."
                )
            else:
                self.unresolved = True
                self.warnings.append(
                    "Could not fetch a note for research-log detection: "
                    f"{type(exc).__name__}"
                )
            self.cache[handle] = None
            return None
        except Exception as exc:
            self.unresolved = True
            self.warnings.append(
                "Could not fetch a note for research-log detection: "
                f"{type(exc).__name__}"
            )
            self.cache[handle] = None
            return None
        if not isinstance(payload, dict):
            # A successful response with an unexpected shape is
            # deterministic; retrying will not make it a note.
            self.permanent_failure = True
            self.warnings.append(
                "A note returned an unexpected shape; skipping research-log detection."
            )
            self.cache[handle] = None
            return None
        self.cache[handle] = payload
        return payload

    async def prime(self, handles: Sequence[str]) -> None:
        """Batch-prefetch distinct notes while preserving lookup budgets.

        The list endpoint is used for the union of handles; only handles it
        omits fall back to individual GETs.  Budget is charged per distinct
        handle exactly as ``get`` would charge it, so exhaustion, warnings,
        permanent failures, and cursor blocking keep their behavior.
        """

        ordered: list[str] = []
        seen: set[str] = set()
        for handle in handles:
            if not isinstance(handle, str) or not handle or handle in seen:
                continue
            seen.add(handle)
            if handle in self.cache:
                continue
            assert self.budget is not None
            if self.budget <= 0:
                self.budget_exhausted = True
                self.warnings.append(
                    "Research-log note lookup budget exhausted; skipped a note."
                )
                self.cache[handle] = None
                continue
            self.budget -= 1
            ordered.append(handle)
        for start in range(0, len(ordered), 100):
            chunk = ordered[start : start + 100]
            payload: Any = None
            try:
                payload = await self.gramps.get_list(
                    "/api/notes/",
                    params={
                        "handles": ",".join(chunk),
                        "page": 1,
                        "pagesize": len(chunk),
                        "strip": "true",
                    },
                )
            except Exception:
                payload = None
            items = payload.get("items") if isinstance(payload, dict) else None
            found: dict[str, dict[str, Any]] = {}
            if isinstance(items, list):
                for item in items:
                    if not isinstance(item, dict) or not isinstance(
                        item.get("handle"), str
                    ):
                        continue
                    if set(item).issubset({"handle", "gramps_id", "private", "_class"}):
                        # Identity-only projection: fetch the full note.
                        continue
                    found[str(item["handle"])] = item
            for handle in chunk:
                if handle in found:
                    self.cache[handle] = found[handle]
                else:
                    # Missing from the list response (or list unsupported):
                    # fall back to the same individual read as ``get``.
                    await self._fetch_and_cache(handle)


@dataclass
class PrivacyLookupBudget:
    """Mutable per-poll privacy lookup allowance shared across subscriptions."""

    remaining: int | None = None

    def __post_init__(self) -> None:
        if self.remaining is None:
            self.remaining = MAX_PRIVACY_LOOKUPS


def _server_privacy(ctx: Context) -> Any:
    """Resolve the server-wide privacy configuration for a context."""

    from .privacy_mode import ServerPrivacy

    try:
        lifespan = ctx.request_context.lifespan_context
    except Exception:
        lifespan = {}
    server = lifespan.get("privacy")
    if isinstance(server, ServerPrivacy):
        return server
    settings_obj = lifespan.get("settings")
    if settings_obj is not None:
        return ServerPrivacy.from_settings(settings_obj)
    return ServerPrivacy.from_env()


def _effective_policy(
    ctx: Context, tool_name: str | None, policy: PrivacyPolicy
) -> tuple[PrivacyPolicy, str, list[str]]:
    """Clamp a stored subscription policy at use time."""

    from .privacy_mode import ENFORCED_MODES, clamp_policy

    server = _server_privacy(ctx)
    mode = server.mode_for(tool_name) if tool_name else server.mode
    if mode not in ENFORCED_MODES:
        return policy, mode, []
    clamped, warnings = clamp_policy(server.policy, policy)
    return clamped, mode, warnings


@dataclass
class PrivacyShaper:
    """Apply the existing privacy policy to old/new record payloads."""

    ctx: Context
    policy: PrivacyPolicy
    budget: int | None = None
    warnings: list[str] = field(default_factory=list)
    budget_state: PrivacyLookupBudget | None = None
    tool_name: str | None = None
    strict: bool = False

    def __post_init__(self) -> None:
        if self.budget is None:
            self.budget = MAX_PRIVACY_LOOKUPS
        self.policy, mode, warnings = _effective_policy(
            self.ctx, self.tool_name, self.policy
        )
        self.strict = mode == "strict"
        if warnings:
            self.warnings.extend(warnings)

    @staticmethod
    def _needs_lookup(
        object_type: str,
        records: Sequence[dict[str, Any]],
        policy: PrivacyPolicy,
    ) -> list[dict[str, Any]]:
        active = []
        for record in records:
            if not policy.include_private and record.get("private") is True:
                continue
            if object_type == "person" and policy.living != "include_all":
                active.append(record)
            elif not policy.include_private:
                active.append(record)
        return active

    async def shape(
        self,
        object_type: str,
        old: dict[str, Any] | None,
        new: dict[str, Any] | None,
        *,
        private_handles: set[str] | None = None,
        budget_charged: bool = False,
        private_lookup_failed: bool = False,
    ) -> tuple[dict[str, Any] | None, str | None]:
        records = [record for record in (old, new) if isinstance(record, dict)]
        if not records:
            return None, None
        active = self._needs_lookup(object_type, records, self.policy)
        if active and not budget_charged:
            if self.budget_state is not None:
                if self.budget_state.remaining is None:
                    self.budget_state.remaining = MAX_PRIVACY_LOOKUPS
                remaining = self.budget_state.remaining
            else:
                if self.budget is None:
                    self.budget = MAX_PRIVACY_LOOKUPS
                remaining = self.budget
            if remaining < len(active):
                return None, "privacy_lookup_budget"
            if self.budget_state is not None:
                self.budget_state.remaining = remaining - len(active)
            else:
                self.budget = remaining - len(active)
        if private_lookup_failed and active and not self.policy.include_private:
            return None, "privacy_lookup_failed"
        resolved_private = private_handles
        if resolved_private is None:
            resolved_private = set()
            if active and not self.policy.include_private:
                try:
                    resolved_private = await _resolve_private_references(
                        self.ctx, active, self.policy
                    )
                except Exception as exc:
                    self.warnings.append(
                        "Private-reference resolution failed; payload omitted: "
                        f"{type(exc).__name__}"
                    )
                    return None, "privacy_lookup_failed"

        payload: dict[str, Any] = {}
        omitted_reasons: list[str] = []
        for label, record in (("old", old), ("new", new)):
            if not isinstance(record, dict):
                continue
            living: bool | None = None
            preserve_family = False
            is_private = (
                not self.policy.include_private and record.get("private") is True
            )
            if (
                object_type == "person"
                and self.policy.living != "include_all"
                and not is_private
            ):
                living, _info = await resolve_living_status(
                    self.ctx, str(record.get("handle") or ""), self.policy
                )
                if self.strict and living is None:
                    omitted_reasons.append("living_unknown")
                    continue
                preserve_family = living is not False
            redacted = redact_record(
                record,
                object_type,
                self.policy,
                living=living,
                private_handles=resolved_private,
                preserve_family_refs=preserve_family,
            )
            if redacted is None:
                omitted_reasons.append("private" if is_private else "living")
                continue
            payload[label] = redacted
        if not payload:
            reason = (
                "private"
                if "private" in omitted_reasons
                else omitted_reasons[0]
                if omitted_reasons
                else "privacy"
            )
            return None, reason
        if _json_size(payload) > MAX_PAYLOAD_BYTES:
            return None, "too_large"
        return payload, None


def make_context(
    gramps: GrampsClient,
    runtime: Settings,
    *,
    store: MonitorStore | None = None,
    bus: SubscriptionBus | None = None,
    scope: Any | None = None,
    identity_mode: str | None = None,
    privacy: Any | None = None,
    supervisor: Any | None = None,
) -> Context:
    """Build the small lifespan context used by monitoring helpers.

    Multi-user monitor contexts carry the owner's explicit
    ``notification_scope`` and ``identity_mode``.  Callers that also install
    a ``ResolvedContext`` scope make every ``client(ctx)``/``tenant(ctx)``
    lookup use the owner's pooled client rather than a lifespan fallback.
    """

    lifespan: dict[str, Any] = {
        "client": gramps,
        "settings": runtime,
    }
    if store is not None:
        lifespan["monitor_store"] = store
    if bus is not None:
        lifespan["subscription_bus"] = bus
    if scope is not None:
        lifespan["notification_scope"] = scope
    if identity_mode is not None:
        lifespan["identity_mode"] = identity_mode
    if privacy is not None:
        lifespan["privacy"] = privacy
    if supervisor is not None:
        lifespan["monitor_supervisor"] = supervisor
    return type(
        "MonitorContext",
        (),
        {
            "request_context": type(
                "RequestContext",
                (),
                {"lifespan_context": lifespan},
            )()
        },
    )()


async def _refilter_webhook_event(
    ctx: Context, event: dict[str, Any]
) -> dict[str, Any] | None:
    """Re-apply the current server policy before webhook delivery."""

    from .privacy_mode import (
        LookupBudget,
        new_privacy_envelope,
        redact_payload,
        sanitize_derived_structure,
    )

    server = _server_privacy(ctx)
    mode = server.mode_for("gramps_poll_change_subscription")
    if mode == "off":
        return event
    policy = server.policy
    budget = LookupBudget(
        limit=server.max_lookups,
        timeout=server.timeout,
        max_concurrency=server.max_concurrency,
    )
    envelope = new_privacy_envelope(mode, policy, enforced=mode in {"redact", "strict"})
    result = dict(event)
    object_type = event.get("object_type")
    if not isinstance(object_type, str):
        object_type = None
    payload = result.get("payload")
    if isinstance(payload, (dict, list)):
        redacted = await redact_payload(
            ctx,
            payload,
            mode=mode,
            policy=policy,
            budget=budget,
            object_type=object_type,
            envelope=envelope,
        )
        if mode == "strict" and (
            redacted.root_omitted
            or envelope.get("records_omitted")
            or not envelope.get("complete", True)
        ):
            return None
        result["payload"] = redacted.value
    for key in ("object", "task", "review", "research_log"):
        value = result.get(key)
        if isinstance(value, (dict, list)):
            sanitized = await sanitize_derived_structure(
                ctx,
                value,
                mode=mode,
                policy=policy,
                budget=budget,
                envelope=envelope,
                object_type=object_type,
                drop_free_text=False,
            )
            if sanitized is None:
                if mode == "strict":
                    return None
                result[key] = None
            else:
                result[key] = sanitized
    return result


def monitor_store_exists(runtime: Settings) -> bool:
    """Return whether a monitor database already exists on disk.

    Derived paths include an API/account/tree digest, so an existing
    tree-scoped file is detected by its prefix without resolving the tree.
    """

    path = runtime.monitor_db_path
    try:
        if path.is_file():
            return True
        if runtime.monitor_db_path_explicit:
            return False
        return any(path.parent.glob(f"{path.stem}-*{path.suffix}"))
    except OSError:
        return False


def _attach_monitor_store(
    lifespan: dict[str, Any], store: MonitorStore, tree_id: str
) -> None:
    """Share a lazily opened store with the lifespan monitor, if present."""

    monitor = lifespan.get("monitor")
    if monitor is None:
        return
    if getattr(monitor, "store", None) is None:
        monitor.store = store
    monitor.tree_id = tree_id


def _mode(ctx: Context) -> str:
    try:
        state = ctx.request_context.lifespan_context
    except Exception:
        return "local"
    if not hasattr(state, "get"):
        return "local"
    return str(state.get("identity_mode", "local"))


def _tenant_monitor_store(ctx: Context) -> MonitorStore:
    """Return the request's private monitor store (multi-user modes)."""

    from .tenancy import tenant_stores

    stores = tenant_stores(ctx)
    store = stores.monitor
    tree_id = stores.tenant_id.tree_id
    try:
        existing_tree = store.tree_id()
    except FileNotFoundError:
        existing_tree = None
    if existing_tree is None:
        store.initialize(tree_id)
    elif existing_tree != tree_id:
        raise TreeIdentityError(existing_tree, tree_id)
    return store


def get_monitor_store(ctx: Context) -> MonitorStore:
    if _mode(ctx) != "local":
        # Never fall back to a process-wide monitor store in multi-user mode.
        return _tenant_monitor_store(ctx)
    lifespan = ctx.request_context.lifespan_context
    store = lifespan.get("monitor_store")
    if store is not None:
        return store
    runtime = settings(ctx)
    configured_tree = runtime.semantic_tree_id
    tree_id = configured_tree or lifespan.get("monitor_tree_id")
    if not tree_id or (tree_id == "default" and not configured_tree):
        raise TreeIdentityUnresolvedError(
            "The monitor tree has not been resolved for this context."
        )
    store = MonitorStore(runtime.monitor_path_for_tree(tree_id))
    store.initialize(tree_id)
    lifespan["monitor_store"] = store
    lifespan["monitor_tree_id"] = tree_id
    _attach_monitor_store(lifespan, store, tree_id)
    return store


async def ensure_monitor_store(ctx: Context) -> MonitorStore:
    """Return the lifespan store, resolving the API tree when necessary."""

    if _mode(ctx) != "local":
        return _tenant_monitor_store(ctx)
    lifespan = ctx.request_context.lifespan_context
    store = lifespan.get("monitor_store")
    if store is not None:
        return store
    runtime = settings(ctx)
    store, tree_id = await open_monitor_store(client(ctx), runtime)
    lifespan["monitor_store"] = store
    lifespan["monitor_tree_id"] = tree_id
    _attach_monitor_store(lifespan, store, tree_id)
    return store


def existing_tenant_monitor_store(ctx: Context) -> MonitorStore | None:
    """Return the caller's existing tenant store without creating a database."""

    from .tenancy import tenant_stores

    stores = tenant_stores(ctx)
    store = stores.monitor
    if not store.path.is_file():
        return None
    try:
        existing_tree = store.tree_id()
    except Exception:
        return None
    if existing_tree != stores.tenant_id.tree_id:
        return None
    return store


async def existing_monitor_store(ctx: Context) -> MonitorStore | None:
    """Return an existing store without creating an empty database.

    Review hooks use this so a tree with no monitoring state does not gain a
    database merely because a proposal changed.
    """

    if _mode(ctx) != "local":
        return existing_tenant_monitor_store(ctx)
    lifespan = ctx.request_context.lifespan_context
    store = lifespan.get("monitor_store")
    if store is not None:
        return store
    runtime = settings(ctx)
    if not monitor_store_exists(runtime):
        return None
    try:
        store, tree_id = await open_monitor_store(client(ctx), runtime)
    except Exception:
        return None
    lifespan["monitor_store"] = store
    lifespan["monitor_tree_id"] = tree_id
    _attach_monitor_store(lifespan, store, tree_id)
    return store


def monitoring_enabled(ctx: Context) -> bool:
    """Return whether monitoring tools are exposed by this server.

    Local mode keeps the v0.7.0 lifespan monitor.  Multi-user monitoring is
    available only when the WS2b supervisor is explicitly enabled, healthy,
    and the monitor toolset was selected; there is no process-wide fallback.
    """

    try:
        state = ctx.request_context.lifespan_context
    except Exception:
        state = None
    if _mode(ctx) != "local":
        if state is None or not hasattr(state, "get"):
            return False
        supervisor = state.get("monitor_supervisor")
        if supervisor is None:
            return False
        if not bool(getattr(supervisor, "enabled", False)):
            return False
        if not bool(getattr(supervisor, "healthy", False)):
            return False
        config = state.get("server_config")
        if isinstance(config, dict):
            toolsets = config.get("toolsets")
            if toolsets and not ("all" in toolsets or "monitor" in toolsets):
                return False
        return True
    if state is None or not hasattr(state, "get"):
        return True
    config = state.get("server_config")
    if not isinstance(config, dict):
        return True
    toolsets = config.get("toolsets")
    if not toolsets:
        return True
    return "all" in toolsets or "monitor" in toolsets


def subscription_filter(record: dict[str, Any]) -> SubscriptionFilter:
    try:
        value = json.loads(record.get("filter_json") or "{}")
    except (TypeError, ValueError):
        value = {}
    return SubscriptionFilter.from_value(value)


def public_subscription(
    record: dict[str, Any],
    *,
    store: MonitorStore | None = None,
    detail: bool = False,
) -> dict[str, Any]:
    """Return subscription state without the webhook secret."""

    result = {
        "id": record["id"],
        "name": record["name"],
        "enabled": bool(record["enabled"]),
        "filter": subscription_filter(record).model_dump(mode="json"),
        "transaction_cursor": int(record["transaction_cursor"]),
        "read_cursor": int(record["read_cursor"]),
        "webhook_url": record.get("webhook_url"),
        "webhook_secret_set": bool(record.get("webhook_secret")),
        "created_at": record["created_at"],
        "updated_at": record["updated_at"],
        "last_polled_at": record.get("last_polled_at"),
        "last_event_at": record.get("last_event_at"),
        "last_error": record.get("last_error"),
    }
    if store is not None:
        result["pending_count"] = store.pending_count(record["id"])
        if detail:
            result["deliveries"] = store.delivery_counts(record["id"])
    return result


def _transaction_id(transaction: dict[str, Any]) -> int | None:
    for key in ("id", "transaction_id"):
        value = transaction.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return None


def _transaction_user(transaction: dict[str, Any]) -> str | None:
    def from_value(value: Any) -> str | None:
        if isinstance(value, str) and value:
            return value
        if isinstance(value, dict):
            for nested in ("name", "username", "user_name", "full_name"):
                candidate = value.get(nested)
                if isinstance(candidate, str) and candidate:
                    return candidate
        return None

    for key in ("user", "user_name", "username"):
        found = from_value(transaction.get(key))
        if found:
            return found
    connection = transaction.get("connection")
    if isinstance(connection, dict):
        return from_value(connection.get("user"))
    return None


def _transaction_time(transaction: dict[str, Any]) -> str:
    for key in ("timestamp", "time", "date", "created_at"):
        value = transaction.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return datetime.fromtimestamp(value, timezone.utc).isoformat()
        if isinstance(value, str) and value:
            return value
    return _now()


def _change_record(change: dict[str, Any], key: str) -> dict[str, Any] | None:
    value = change.get(key)
    if isinstance(value, dict) and value:
        return value
    return None


def _change_type(change: dict[str, Any]) -> ChangeType:
    # Gramps transaction change types: 0 = add, 1 = update, 2 = delete.
    trans_type = change.get("trans_type")
    if trans_type in {0, "0"}:
        return "add"
    if trans_type in {1, "1"}:
        return "update"
    if trans_type in {2, "2"}:
        return "delete"
    raw = change.get("type") or change.get("action")
    if isinstance(raw, dict):
        raw = raw.get("value") or raw.get("string")
    if isinstance(raw, str) and raw.lower() in RECORD_KIND:
        return raw.lower()  # type: ignore[return-value]
    old = _change_record(change, "old")
    new = _change_record(change, "new")
    if old is None and new is not None:
        return "add"
    if old is not None and new is None:
        return "delete"
    if "old" in change and "new" not in change:
        return "delete"
    if "new" in change and "old" not in change:
        return "add"
    if "old_data" in change and "new_data" not in change:
        return "delete"
    if "new_data" in change and "old_data" not in change:
        return "add"
    return "update"


def _object_type(change: dict[str, Any]) -> tuple[str, str]:
    raw = change.get("_class") or change.get("obj_class") or change.get("class")
    if not isinstance(raw, str) or not raw or raw.isdigit():
        raw = None
        for key in ("new", "old", "new_data", "old_data"):
            record = change.get(key)
            if isinstance(record, dict):
                candidate = record.get("_class")
                if isinstance(candidate, str) and candidate and not candidate.isdigit():
                    raw = candidate
                    break
    class_name = raw if isinstance(raw, str) and raw else "Unknown"
    lowered = class_name.lower()
    if lowered in OBJECT_PATHS:
        return lowered, class_name
    return CLASS_TO_OBJECT.get(lowered, lowered), class_name


def normalize_transaction_changes(
    transactions: Sequence[dict[str, Any]],
) -> list[NormalizedChange]:
    """Normalize Gramps transaction ``changes[]`` entries."""

    normalized: list[NormalizedChange] = []
    for transaction in transactions:
        if not isinstance(transaction, dict):
            continue
        transaction_id = _transaction_id(transaction)
        if transaction_id is None:
            continue
        changes = transaction.get("changes")
        if not isinstance(changes, list):
            continue
        user = _transaction_user(transaction)
        occurred_at = _transaction_time(transaction)
        for index, change in enumerate(changes):
            if not isinstance(change, dict):
                continue
            object_type, object_class = _object_type(change)
            if object_type not in OBJECT_PATHS:
                # Reference-link rows (numeric obj_class) accompany the
                # actual object change and are not records themselves.
                continue
            old = _change_record(change, "old")
            if old is None:
                old = _change_record(change, "old_data")
            new = _change_record(change, "new")
            if new is None:
                new = _change_record(change, "new_data")
            handle = change.get("handle") or change.get("obj_handle")
            if not isinstance(handle, str) or not handle:
                source = new or old or {}
                handle = source.get("handle")
            if not isinstance(handle, str) or not handle:
                continue
            source = new or old or {}
            gramps_id = source.get("gramps_id")
            normalized.append(
                NormalizedChange(
                    transaction_id=transaction_id,
                    index=index,
                    object_type=object_type,
                    object_class=object_class,
                    handle=handle,
                    gramps_id=(str(gramps_id) if isinstance(gramps_id, str) else None),
                    change_type=_change_type(change),
                    user=user,
                    occurred_at=occurred_at,
                    old=old,
                    new=new,
                )
            )
    return normalized


def record_matches(change: NormalizedChange, filters: SubscriptionFilter) -> bool:
    if filters.object_types and change.object_type not in filters.object_types:
        return False
    if filters.change_types and change.change_type not in filters.change_types:
        return False
    if filters.handles and change.handle not in filters.handles:
        return False
    if filters.users and (change.user or "") not in filters.users:
        return False
    return True


def task_matches(task: dict[str, Any], filters: SubscriptionFilter) -> bool:
    if not filters.include_tasks:
        return False
    status = str(task.get("status") or "")
    if filters.task_states and status not in filters.task_states:
        return False
    if filters.users:
        user = str(task.get("user_name") or "")
        if user not in filters.users:
            return False
    return True


def review_matches(status: str, filters: SubscriptionFilter) -> bool:
    if not filters.include_review:
        return False
    return not filters.review_statuses or status in filters.review_statuses


def research_matches(result: str | None, filters: SubscriptionFilter) -> bool:
    if not filters.include_research_log:
        return False
    return not filters.research_log_results or (result in filters.research_log_results)


def _note_text(record: dict[str, Any] | None) -> str | None:
    if not isinstance(record, dict):
        return None
    text = record.get("text")
    if isinstance(text, dict):
        value = text.get("string")
        return value if isinstance(value, str) else None
    if isinstance(text, str):
        return text
    return None


def _parse_research_text(
    text: str | None,
) -> tuple[dict[str, Any] | None, str | None]:
    if not text or MARKER not in text:
        return None, None
    try:
        return parse_entry(text), None
    except ValueError as exc:
        return None, str(exc)


async def research_log_events(
    change: NormalizedChange,
    filters: SubscriptionFilter,
    *,
    note_lookup: NoteLookup,
) -> tuple[list[tuple[dict[str, Any], str]], list[str]]:
    """Detect research-log add/update/remove events for a note change."""

    events: list[tuple[dict[str, Any], str]] = []
    warnings: list[str] = []
    if change.object_type != "note":
        return events, warnings
    old_text = _note_text(change.old)
    new_text = _note_text(change.new)
    new_record = change.new
    if change.change_type != "delete" and (
        new_record is None or "text" not in new_record
    ):
        # The transaction did not carry the note body. Fetch it rather than
        # interpreting a partial payload as a research-log removal.
        fetched = await note_lookup.get(change.handle)
        if fetched is not None and "text" in fetched:
            new_record = fetched
            new_text = _note_text(fetched)
        else:
            if fetched is not None:
                # A note without a text field is a deterministic shape
                # problem, not a transient lookup failure.
                note_lookup.permanent_failure = True
            if note_lookup.budget_exhausted:
                warnings.append(
                    "Research-log detection for a note was skipped because "
                    "the note lookup budget is exhausted."
                )
            elif note_lookup.permanent_failure:
                warnings.append(
                    "Research-log detection for a note was skipped because "
                    "the note could not be read."
                )
            else:
                note_lookup.unresolved = True
                warnings.append(
                    "Could not read a note to determine research-log changes."
                )
            return events, warnings
    old_entry, old_error = _parse_research_text(old_text)
    new_entry, new_error = _parse_research_text(new_text)
    if old_error:
        warnings.append(
            "Malformed research-log payload in a note "
            f"(transaction {change.transaction_id}): {old_error}"
        )
    if new_error:
        warnings.append(
            "Malformed research-log payload in a note "
            f"(transaction {change.transaction_id}): {new_error}"
        )
    if old_error or new_error:
        return events, warnings

    actions: list[tuple[str, dict[str, Any], dict[str, Any] | None]] = []
    if old_entry is None and new_entry is not None:
        actions.append(("added", new_entry, new_record))
    elif old_entry is not None and new_entry is None:
        actions.append(("removed", old_entry, change.old))
    elif old_entry is not None and new_entry is not None:
        if old_entry.get("entry_id") == new_entry.get("entry_id"):
            if old_entry != new_entry:
                actions.append(("updated", new_entry, new_record))
        else:
            actions.append(("removed", old_entry, change.old))
            actions.append(("added", new_entry, new_record))

    for action, entry, record in actions:
        result = entry.get("result")
        if not research_matches(result if isinstance(result, str) else None, filters):
            continue
        note_private = bool(isinstance(record, dict) and record.get("private") is True)
        objective = entry.get("objective")
        if note_private and not filters.policy.include_private:
            objective = None
        else:
            objective = _truncate(objective, OBJECTIVE_LIMIT)
        research_log = {
            "note_handle": change.handle,
            "note_gramps_id": change.gramps_id,
            "entry_id": entry.get("entry_id"),
            "result": result,
            "created_at": entry.get("created_at"),
            "objective": objective,
        }
        payload = None
        payload_omitted = None
        if filters.include_payload:
            if note_private and not filters.policy.include_private:
                payload_omitted = "private"
            else:
                payload = {
                    "findings": entry.get("findings"),
                    "conclusion": entry.get("conclusion"),
                    "next_steps": entry.get("next_steps") or [],
                }
                if _json_size(payload) > MAX_PAYLOAD_BYTES:
                    payload = None
                    payload_omitted = "too_large"
        event = ChangeEvent(
            event_id=new_event_id(),
            kind=f"research_log.{action}",
            occurred_at=change.occurred_at,
            transaction_id=change.transaction_id,
            object=change.object_ref(),
            change_type={
                "added": "add",
                "updated": "update",
                "removed": "delete",
            }[action],
            user=change.user,
            research_log=research_log,
            payload=payload,
            payload_omitted=payload_omitted,
        ).as_dict()
        dedupe = (
            f"research_log:{change.transaction_id}:{change.index}:"
            f"{change.handle}:{entry.get('entry_id')}:{action}"
        )
        events.append((event, dedupe))
    return events, warnings


async def build_record_event(
    change: NormalizedChange,
    filters: SubscriptionFilter,
    *,
    shaper: PrivacyShaper | None,
    private_handles: set[str] | None = None,
    budget_charged: bool = False,
    private_lookup_failed: bool = False,
) -> tuple[dict[str, Any], str] | None:
    if not record_matches(change, filters):
        return None
    payload = None
    payload_omitted = None
    if filters.include_payload and shaper is not None:
        payload, payload_omitted = await shaper.shape(
            change.object_type,
            change.old,
            change.new,
            private_handles=private_handles,
            budget_charged=budget_charged,
            private_lookup_failed=private_lookup_failed,
        )
    event = ChangeEvent(
        event_id=new_event_id(),
        kind=RECORD_KIND[change.change_type],
        occurred_at=change.occurred_at,
        transaction_id=change.transaction_id,
        object=change.object_ref(),
        change_type=change.change_type,
        user=change.user,
        payload=payload,
        payload_omitted=payload_omitted,
    ).as_dict()
    dedupe = (
        f"record:{change.transaction_id}:{change.index}:"
        f"{change.object_type}:{change.handle}:{change.change_type}"
    )
    return event, dedupe


async def fetch_transactions(
    gramps: GrampsClient,
    *,
    after_id: int,
    include_old: bool,
    include_new: bool,
    max_pages: int | None = None,
    max_transactions: int | None = None,
) -> tuple[list[dict[str, Any]], bool, list[str]]:
    """Fetch a bounded, ascending batch of transactions."""

    page_limit = MAX_PAGES if max_pages is None else max_pages
    transaction_limit = (
        MAX_TRANSACTIONS if max_transactions is None else max_transactions
    )
    transactions: list[dict[str, Any]] = []
    warnings: list[str] = []
    has_more = False
    seen: set[int] = set()
    page = 1
    while page <= page_limit and len(transactions) < transaction_limit:
        payload = await gramps.get_list(
            "/api/transactions/history/",
            params={
                "page": page,
                "pagesize": EVENT_PAGE_SIZE,
                "sort": "id",
                "old": str(include_old).lower(),
                "new": str(include_new).lower(),
                "after_id": after_id,
            },
        )
        items = payload.get("items")
        if not isinstance(items, list) or not items:
            break
        total = payload.get("total")
        for item in items:
            if not isinstance(item, dict):
                continue
            transaction_id = _transaction_id(item)
            if transaction_id is None:
                warnings.append("Skipped a transaction without a numeric ID.")
                continue
            if transaction_id in seen:
                continue
            if len(transactions) >= transaction_limit:
                has_more = True
                break
            seen.add(transaction_id)
            transactions.append(item)
        if len(transactions) >= transaction_limit:
            if not (isinstance(total, int) and len(transactions) >= total):
                has_more = True
            break
        if isinstance(total, int) and len(transactions) >= total:
            break
        if len(items) < EVENT_PAGE_SIZE:
            break
        page += 1
        if page > page_limit:
            has_more = True
    transactions.sort(key=lambda item: _transaction_id(item) or 0)
    return transactions, has_more, warnings


async def latest_transaction_id(gramps: GrampsClient) -> int:
    payload = await gramps.get_list(
        "/api/transactions/history/",
        params={
            "page": 1,
            "pagesize": 1,
            "sort": "-id",
            "old": "false",
            "new": "false",
        },
    )
    ids = [
        value
        for item in payload.get("items") or []
        if isinstance(item, dict)
        for value in [_transaction_id(item)]
        if value is not None
    ]
    return max(ids) if ids else 0


async def fetch_task_snapshot(
    gramps: GrampsClient,
) -> tuple[dict[str, dict[str, Any]] | None, str | None]:
    try:
        payload = await gramps.get_list(
            "/api/tasks/",
            params={"include_state": "true", "limit": 100},
        )
    except GrampsApiError as exc:
        if exc.status_code in {404, 405}:
            # Do not replace the last good snapshot: a later successful poll
            # should still be able to detect changes across the outage.
            return None, "Task status polling is not supported by this server."
        raise
    items = payload.get("items")
    if not isinstance(items, list):
        return None, "Task status polling returned an unexpected response shape."
    snapshot: dict[str, dict[str, Any]] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        task_id = item.get("id") or item.get("uuid") or item.get("task_id")
        if task_id is None:
            continue
        user_name = (
            item.get("user_name")
            or item.get("user")
            or item.get("owner")
            or item.get("username")
        )
        if isinstance(user_name, dict):
            user_name = (
                user_name.get("name")
                or user_name.get("username")
                or user_name.get("user_name")
            )
        snapshot[str(task_id)] = {
            "id": str(task_id),
            "name": item.get("name"),
            "status": item.get("status"),
            "state": item.get("state"),
            "user_name": user_name if isinstance(user_name, str) else None,
        }
    return snapshot, None


def changed_tasks(
    previous: dict[str, dict[str, Any]],
    current: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    if not previous:
        return []
    changes = []
    for task_id, task in current.items():
        before = previous.get(task_id)
        if before is None:
            continue
        if before.get("status") == task.get("status") and before.get(
            "state"
        ) == task.get("state"):
            continue
        changes.append(
            {
                "task": task,
                "previous_status": before.get("status"),
                "previous_state": before.get("state"),
                "previous_updated_at": before.get("updated_at"),
            }
        )
    return changes


def build_task_event(
    change: dict[str, Any],
    filters: SubscriptionFilter,
) -> tuple[dict[str, Any], str] | None:
    task = change["task"]
    if not task_matches(task, filters):
        return None
    status = str(task.get("status") or "")
    state = task.get("state")
    occurred_at = _now()
    event = ChangeEvent(
        event_id=new_event_id(),
        kind="task.status",
        occurred_at=occurred_at,
        task={
            "id": task.get("id"),
            "name": task.get("name"),
            "status": task.get("status"),
            "previous_status": change.get("previous_status"),
            "state": state,
            "user_name": task.get("user_name"),
        },
    ).as_dict()
    state_digest = json.dumps(state, sort_keys=True, separators=(",", ":"), default=str)
    previous_digest = json.dumps(
        change.get("previous_state"),
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    dedupe = (
        f"task:{task.get('id')}:{change.get('previous_status')}:"
        f"{previous_digest}:{status}:{state_digest}:"
        f"{change.get('previous_updated_at')}"
    )
    return event, dedupe


def record_review_status(
    store: MonitorStore,
    *,
    proposal_id: str,
    action: str,
    status: str,
    previous_status: str | None = None,
    operation: str | None = None,
    object_type: str | None = None,
    handle: str | None = None,
    occurred_at: str | None = None,
    retention: int = 1000,
) -> list[tuple[str, dict[str, Any]]]:
    """Write review events to matching subscriptions in one transaction."""

    timestamp = occurred_at or _now()
    updates = []
    matched: list[tuple[str, dict[str, Any]]] = []
    for subscription in store.list_subscriptions():
        if not subscription["enabled"]:
            continue
        filters = subscription_filter(subscription)
        if not review_matches(status, filters):
            continue
        review = {
            "proposal_id": proposal_id,
            "action": action,
            "status": status,
            "previous_status": previous_status,
            "operation": operation,
            "object_type": object_type,
            "handle": handle,
        }
        event = ChangeEvent(
            event_id=new_event_id(),
            kind="review.status",
            occurred_at=timestamp,
            object=(
                {"type": object_type, "handle": handle}
                if object_type and handle
                else None
            ),
            review=review,
        ).as_dict()
        dedupe = f"review:{proposal_id}:{action}:{status}:{previous_status}:{timestamp}"
        updates.append(
            {
                "subscription_id": subscription["id"],
                "events": [{"event": event, "dedupe_key": dedupe}],
                "enqueue_webhook": bool(subscription.get("webhook_url")),
            }
        )
        matched.append((subscription["id"], event))
    if updates:
        store.commit_poll(updates, retention=retention)
    return matched


async def publish_resource_update(
    uri: str,
    *,
    ctx: Context | None = None,
    bus: SubscriptionBus | None = None,
    scope: Any | None = None,
) -> None:
    """Best-effort publish to a tenant/user-scoped subscription bus.

    Background publishers must pass an explicit ``scope``.  Request-scoped
    callers derive it from the resolved identity; an unscoped multi-user
    publish is dropped rather than broadcast.
    """

    from .notifications import publish_scoped, scope_for_context

    if bus is None and ctx is not None:
        try:
            bus = ctx.request_context.lifespan_context.get("subscription_bus")
        except Exception:
            bus = None
    if scope is None and ctx is not None:
        try:
            scope = ctx.request_context.lifespan_context.get(
                "notification_scope"
            )
        except Exception:
            scope = None
    if scope is None:
        scope = scope_for_context(ctx)
    if scope is None:
        return
    try:
        # Background monitor publishers always use the scoped entry point.
        # A multi-user event can therefore never fall through to an unscoped
        # bus broadcast.
        await publish_scoped(
            scope, ResourceUpdated(uri=uri), bus=bus, ctx=ctx
        )
    except Exception:
        pass


async def emit_review_status(
    ctx: Context,
    *,
    proposal_id: str,
    action: str,
    status: str,
    previous_status: str | None = None,
    operation: str | None = None,
    object_type: str | None = None,
    handle: str | None = None,
    occurred_at: str | None = None,
) -> list[dict[str, Any]]:
    """Best-effort review hook; never raises into the review workflow."""

    try:
        if not monitoring_enabled(ctx):
            return []
        store = await existing_monitor_store(ctx)
        if store is None:
            return []
        runtime = settings(ctx)
        matched = record_review_status(
            store,
            proposal_id=proposal_id,
            action=action,
            status=status,
            previous_status=previous_status,
            operation=operation,
            object_type=object_type,
            handle=handle,
            occurred_at=occurred_at,
            retention=runtime.monitor_retention_events,
        )
        for subscription_id, _event in matched:
            await publish_resource_update(change_resource_uri(subscription_id), ctx=ctx)
        return [event for _subscription_id, event in matched]
    except Exception:
        return []


async def gramps_poll_changes(
    ctx: Context,
    after_id: Annotated[
        int | None,
        Field(
            ge=0,
            description=(
                "Return transactions after this ID. Omit to initialize a "
                "cursor at the latest transaction."
            ),
        ),
    ] = None,
    object_types: list[str] | None = None,
    change_types: list[ChangeType] | None = None,
    handles: list[str] | None = None,
    users: list[str] | None = None,
    include_research_log: bool = False,
    research_log_results: list[str] | None = None,
    include_payload: bool = False,
    policy: PrivacyPolicy | dict[str, Any] | None = None,
    limit: Annotated[int, Field(ge=1, le=MAX_EVENTS)] = 100,
) -> dict[str, Any]:
    """Statelessly poll normalized Gramps transaction changes."""

    gramps = client(ctx)
    filters = SubscriptionFilter(
        object_types=object_types or [],
        change_types=change_types or [],
        handles=handles or [],
        users=users or [],
        include_research_log=include_research_log,
        research_log_results=research_log_results or [],
        include_payload=include_payload,
        policy=PrivacyPolicy.model_validate(policy or {}),
    )
    if after_id is None:
        latest = await latest_transaction_id(gramps)
        return {
            "events": [],
            "count": 0,
            "after_id": None,
            "next_after_id": latest,
            "has_more": False,
            "warnings": [],
        }

    include_records = filters.include_payload or filters.include_research_log
    transactions, has_more, warnings = await fetch_transactions(
        gramps,
        after_id=after_id,
        include_old=include_records,
        include_new=include_records,
    )
    changes = normalize_transaction_changes(transactions)
    note_lookup = NoteLookup(gramps)
    shaper = PrivacyShaper(ctx, filters.policy, tool_name="gramps_poll_changes")
    events: list[dict[str, Any]] = []
    total_bytes = 0
    last_transaction_id = after_id
    fetched_ids = [
        value
        for item in transactions
        for value in [_transaction_id(item)]
        if value is not None
    ]
    last_fetched_id = max([after_id, *fetched_ids])
    index = 0
    while index < len(changes):
        transaction_id = changes[index].transaction_id
        boundary = index
        while (
            boundary < len(changes)
            and changes[boundary].transaction_id == transaction_id
        ):
            boundary += 1
        transaction_events: list[dict[str, Any]] = []
        for change in changes[index:boundary]:
            built = await build_record_event(change, filters, shaper=shaper)
            if built is not None:
                transaction_events.append(built[0])
            if filters.include_research_log:
                found, found_warnings = await research_log_events(
                    change, filters, note_lookup=note_lookup
                )
                warnings.extend(found_warnings)
                transaction_events.extend(event for event, _ in found)
        if note_lookup.unresolved:
            # A transient note lookup failure must not advance past a
            # research-log change we could not classify.
            has_more = True
            break
        effective_limit = min(limit, MAX_EVENTS)
        over_budget = (
            len(events) + len(transaction_events) > effective_limit
            or total_bytes + _json_size(transaction_events) > MAX_EVENT_BYTES
        )
        if over_budget and events:
            has_more = True
            break
        if over_budget:
            # A single transaction larger than the whole poll budget must
            # still make progress; otherwise the same transaction would be
            # retried forever.
            warnings.append(
                f"Transaction {transaction_id} exceeds the per-poll event "
                "budget; processed it as a single oversized transaction."
            )
        events.extend(transaction_events)
        total_bytes += _json_size(transaction_events)
        last_transaction_id = transaction_id
        index = boundary
    if index >= len(changes):
        # Every fetched transaction was scanned, including transactions with
        # no changes at all (or only changes filtered out).
        last_transaction_id = max(last_transaction_id, last_fetched_id)
    if index < len(changes):
        has_more = True
    warnings.extend(note_lookup.warnings)
    return {
        "events": events,
        "count": len(events),
        "after_id": after_id,
        "next_after_id": last_transaction_id,
        "has_more": has_more,
        "warnings": warnings,
    }


@_privacy_cached
async def poll_subscriptions(
    ctx: Context,
    store: MonitorStore,
    *,
    subscription_id: str | None = None,
    publish: bool = True,
    deliver: bool = False,
    now: str | None = None,
    tool_name: str | None = None,
) -> dict[str, Any]:
    """Poll once and atomically persist events for one or all subscriptions."""

    runtime = settings(ctx)
    gramps = client(ctx)
    if subscription_id is not None:
        record = store.get_subscription(subscription_id)
        if record is None:
            raise ToolError(f"Subscription {subscription_id} not found")
        subscriptions = [record]
    else:
        subscriptions = [item for item in store.list_subscriptions() if item["enabled"]]
    if not subscriptions:
        return {
            "subscriptions": [],
            "events": 0,
            "has_more": False,
            "next_after_id": None,
            "warnings": [],
        }

    filters = {item["id"]: subscription_filter(item) for item in subscriptions}
    cursors = {item["id"]: int(item["transaction_cursor"]) for item in subscriptions}
    start_cursor = min(cursors.values())
    include_records = any(
        filters[item["id"]].include_payload or filters[item["id"]].include_research_log
        for item in subscriptions
    )
    transactions, has_more, warnings = await fetch_transactions(
        gramps,
        after_id=start_cursor,
        include_old=include_records,
        include_new=include_records,
    )
    # Stored subscription policies are never rewritten; clamp them to the
    # server floor at use time so a mode change takes effect immediately.
    for sub_id, sub_filter in list(filters.items()):
        effective_policy, _mode, policy_warnings = _effective_policy(
            ctx, tool_name, sub_filter.policy
        )
        if policy_warnings:
            warnings.extend(policy_warnings)
        if effective_policy != sub_filter.policy:
            filters[sub_id] = sub_filter.model_copy(update={"policy": effective_policy})
    changes = normalize_transaction_changes(transactions)
    fetched_ids = [
        value
        for item in transactions
        for value in [_transaction_id(item)]
        if value is not None
    ]
    last_fetched_id = max([start_cursor, *fetched_ids])
    note_lookup = NoteLookup(gramps)
    privacy_budget = PrivacyLookupBudget(MAX_PRIVACY_LOOKUPS)
    shapers = {
        item["id"]: PrivacyShaper(
            ctx,
            filters[item["id"]].policy,
            warnings=warnings,
            budget_state=privacy_budget,
            tool_name=tool_name,
        )
        for item in subscriptions
    }
    events_by_subscription: dict[str, list[tuple[dict[str, Any], str]]] = {
        item["id"]: [] for item in subscriptions
    }

    note_handles_by_transaction: dict[int, list[str]] = {}
    note_handles_seen: set[str] = set()
    for subscription in subscriptions:
        sub_id = subscription["id"]
        sub_filter = filters[sub_id]
        for change in changes:
            if change.transaction_id <= cursors[sub_id]:
                continue
            if (
                sub_filter.include_research_log
                and change.object_type == "note"
                and change.change_type != "delete"
                and (change.new is None or "text" not in change.new)
                and change.handle not in note_handles_seen
            ):
                note_handles_seen.add(change.handle)
                note_handles_by_transaction.setdefault(
                    change.transaction_id, []
                ).append(change.handle)

    async def plan_transaction(
        transaction_changes: list[NormalizedChange],
    ) -> tuple[
        dict[tuple[int, str], bool],
        set[str],
        bool,
    ]:
        """Charge the privacy budget and resolve refs for one transaction.

        The budget is debited here, in the same order ``shape`` would debit
        it, and only for shapes that will actually run.  ``shape`` receives
        ``budget_charged=True`` for those records so the lookup is not
        charged twice.  Transactions beyond the budget are never pre-read.
        """

        plans: dict[tuple[int, str], bool] = {}
        records: list[dict[str, Any]] = []
        seen_records: set[int] = set()
        remaining = privacy_budget.remaining
        if remaining is None:
            remaining = MAX_PRIVACY_LOOKUPS
            privacy_budget.remaining = remaining
        for change in transaction_changes:
            for subscription in subscriptions:
                sub_id = subscription["id"]
                if change.transaction_id <= cursors[sub_id]:
                    continue
                sub_filter = filters[sub_id]
                if not (
                    sub_filter.include_payload and record_matches(change, sub_filter)
                ):
                    continue
                shaper = shapers[sub_id]
                change_records = [
                    record
                    for record in (change.old, change.new)
                    if isinstance(record, dict)
                ]
                active = shaper._needs_lookup(
                    change.object_type, change_records, shaper.policy
                )
                key = (id(change), sub_id)
                if not active:
                    plans[key] = True
                    continue
                if remaining < len(active):
                    plans[key] = False
                    continue
                remaining -= len(active)
                plans[key] = True
                if not shaper.policy.include_private:
                    for record in active:
                        if id(record) not in seen_records:
                            seen_records.add(id(record))
                            records.append(record)
        privacy_budget.remaining = remaining

        private_handles: set[str] = set()
        resolution_failed = False
        if records:
            try:
                private_handles = await _resolve_private_references(
                    ctx,
                    records,
                    PrivacyPolicy(include_private=False),
                )
            except Exception as exc:
                resolution_failed = True
                warnings.append(
                    "Private-reference resolution failed; payload omitted: "
                    f"{type(exc).__name__}"
                )
        return plans, private_handles, resolution_failed

    total_events = 0
    total_bytes = 0
    processed_cursor = start_cursor
    index = 0
    while index < len(changes):
        transaction_id = changes[index].transaction_id
        boundary = index
        while (
            boundary < len(changes)
            and changes[boundary].transaction_id == transaction_id
        ):
            boundary += 1
        transaction_events: dict[str, list[tuple[dict[str, Any], str]]] = {
            item["id"]: [] for item in subscriptions
        }
        transaction_note_handles = note_handles_by_transaction.get(transaction_id, [])
        if transaction_note_handles:
            await note_lookup.prime(transaction_note_handles)
        plans, private_handles, private_lookup_failed = await plan_transaction(
            changes[index:boundary]
        )
        for change in changes[index:boundary]:
            for subscription in subscriptions:
                sub_id = subscription["id"]
                if change.transaction_id <= cursors[sub_id]:
                    # Fan-out scans from the minimum cursor; each
                    # subscription only receives changes newer than its own.
                    continue
                sub_filter = filters[sub_id]
                prepaid = plans.get((id(change), sub_id))
                include_private = shapers[sub_id].policy.include_private
                built = await build_record_event(
                    change,
                    sub_filter,
                    shaper=shapers[sub_id],
                    private_handles=(
                        private_handles if prepaid and not include_private else None
                    ),
                    budget_charged=bool(prepaid),
                    private_lookup_failed=(private_lookup_failed if prepaid else False),
                )
                if built is not None:
                    transaction_events[sub_id].append(built)
                if sub_filter.include_research_log:
                    found, found_warnings = await research_log_events(
                        change, sub_filter, note_lookup=note_lookup
                    )
                    if found_warnings:
                        warnings.extend(found_warnings)
                    transaction_events[sub_id].extend(found)
        if note_lookup.unresolved:
            # Do not advance the cursor past a research-log change whose
            # note body could not be read. Malformed markers are different:
            # they produce warnings and are considered resolved.
            has_more = True
            break
        batch_count = sum(len(items) for items in transaction_events.values())
        batch_bytes = sum(
            _json_size([event for event, _ in items])
            for items in transaction_events.values()
        )
        over_budget = (
            total_events + batch_count > MAX_EVENTS
            or total_bytes + batch_bytes > MAX_EVENT_BYTES
        )
        if over_budget and total_events:
            has_more = True
            break
        if over_budget:
            # Process one oversized transaction per poll so the cursor can
            # always advance past it.
            warnings.append(
                f"Transaction {transaction_id} exceeds the per-poll event "
                "budget; processed it as a single oversized transaction."
            )
        for sub_id, items in transaction_events.items():
            events_by_subscription[sub_id].extend(items)
        total_events += batch_count
        total_bytes += batch_bytes
        processed_cursor = transaction_id
        index = boundary
    if index >= len(changes):
        processed_cursor = max(processed_cursor, last_fetched_id)
    if index < len(changes):
        has_more = True

    task_states: dict[str, dict[str, Any]] | None = None
    if any(filters[item["id"]].include_tasks for item in subscriptions):
        previous = store.get_task_states(include_updated_at=True)
        try:
            current, task_warning = await fetch_task_snapshot(gramps)
        except Exception as exc:
            # Task polling is auxiliary: record polling must still commit.
            current = None
            task_warning = f"Task polling failed: {type(exc).__name__}: {exc}"
        if task_warning:
            warnings.append(task_warning)
        task_events: dict[str, list[tuple[dict[str, Any], str]]] = {
            item["id"]: [] for item in subscriptions
        }
        for task_change in changed_tasks(previous, current or {}):
            for subscription in subscriptions:
                built = build_task_event(task_change, filters[subscription["id"]])
                if built is not None:
                    task_events[subscription["id"]].append(built)
        task_event_count = sum(len(items) for items in task_events.values())
        if task_event_count == 0:
            task_states = current
        else:
            if total_events + task_event_count > MAX_EVENTS:
                # Task transitions must not starve behind record traffic or
                # be lost by leaving the snapshot unadvanced. Process the
                # batch once, even when it exceeds the remaining budget.
                warnings.append(
                    "Task status batch exceeds the remaining per-poll event "
                    "budget; processed it so the snapshot can advance."
                )
            for sub_id, items in task_events.items():
                events_by_subscription[sub_id].extend(items)
            total_events += task_event_count
            task_states = current

    updates = []
    new_cursors: dict[str, int] = {}
    for subscription in subscriptions:
        sub_id = subscription["id"]
        new_cursor = max(cursors[sub_id], processed_cursor)
        new_cursors[sub_id] = new_cursor
        update: dict[str, Any] = {
            "subscription_id": sub_id,
            "events": [
                {"event": event, "dedupe_key": dedupe}
                for event, dedupe in events_by_subscription[sub_id]
            ],
            "last_polled_at": now if now is not None else _now(),
            "last_error": None,
            "expected_transaction_cursor": cursors[sub_id],
            "enqueue_webhook": bool(
                subscription.get("webhook_url") and subscription["enabled"]
            ),
        }
        if new_cursor != cursors[sub_id]:
            update["transaction_cursor"] = new_cursor
        updates.append(update)
    inserted = store.commit_poll(
        updates,
        task_states=task_states,
        retention=runtime.monitor_retention_events,
        now=now,
    )
    actual_cursors: dict[str, int] = {}
    for subscription in subscriptions:
        refreshed = store.get_subscription(subscription["id"])
        actual = (
            int(refreshed["transaction_cursor"])
            if refreshed is not None
            else new_cursors[subscription["id"]]
        )
        actual_cursors[subscription["id"]] = actual
        if actual != new_cursors[subscription["id"]]:
            # A concurrent reset won the compare-and-swap; report that the
            # caller should poll again from the new cursor.
            has_more = True
    inserted_count = sum(len(items) for items in inserted.values())
    if publish:
        for sub_id, inserted_items in inserted.items():
            if inserted_items:
                await publish_resource_update(change_resource_uri(sub_id), ctx=ctx)
    if deliver:
        server = _server_privacy(ctx)
        mode = server.mode_for(tool_name or "gramps_poll_change_subscription")
        await deliver_due_webhooks(
            store,
            timeout=runtime.webhook_timeout,
            allowed_hosts=runtime.webhook_allowed_hosts,
            allow_private=runtime.webhook_allow_private,
            event_filter=(
                None
                if mode == "off"
                else lambda event: _refilter_webhook_event(ctx, event)
            ),
        )
    warnings.extend(note_lookup.warnings)
    return {
        "subscriptions": [
            {
                "subscription_id": item["id"],
                "events": len(inserted.get(item["id"], [])),
                "transaction_cursor": actual_cursors[item["id"]],
            }
            for item in subscriptions
        ],
        "events": inserted_count,
        "has_more": has_more,
        "next_after_id": min(actual_cursors.values()),
        "warnings": warnings,
    }


async def _ensure_monitor_running(ctx: Context) -> None:
    """Reconcile the caller's background monitor after a subscription change.

    Local mode keeps the lifespan monitor.  Multi-user mode delegates to the
    WS2b supervisor, which lazily starts a monitor when an enabled
    subscription exists and stops it when none remain.  This is also called
    after disable/delete so the monitor and its store are closed promptly.
    """

    lifespan: Any = None
    try:
        lifespan = ctx.request_context.lifespan_context
    except Exception:
        lifespan = None
    if _mode(ctx) == "local":
        monitor = lifespan.get("monitor") if hasattr(lifespan, "get") else None
        if monitor is not None:
            try:
                await monitor.ensure_started()
            except Exception:
                pass
        return
    supervisor = (
        lifespan.get("monitor_supervisor")
        if hasattr(lifespan, "get")
        else None
    )
    if supervisor is None:
        return
    try:
        await supervisor.ensure_for_context(ctx)
    except Exception:
        # Subscription writes must not fail because a background monitor
        # could not start; the supervisor records the failure.
        pass


async def _sync_monitor_state(ctx: Context) -> None:
    """Reconcile after a delete without changing local-mode behavior.

    Local mode keeps its pre-WS2b lifecycle: create/update may start the
    lifespan monitor, but deletion never starts a stopped one.  Multi-user
    mode delegates to the supervisor, which stops the monitor when the last
    enabled subscription is gone.
    """

    if _mode(ctx) == "local":
        return
    await _ensure_monitor_running(ctx)


async def gramps_create_change_subscription(
    ctx: Context,
    name: Annotated[str, Field(min_length=1, max_length=100)],
    object_types: list[str] | None = None,
    change_types: list[ChangeType] | None = None,
    handles: list[str] | None = None,
    users: list[str] | None = None,
    include_tasks: bool = False,
    task_states: list[str] | None = None,
    include_review: bool = True,
    review_statuses: list[str] | None = None,
    include_research_log: bool = False,
    research_log_results: list[str] | None = None,
    include_payload: bool = False,
    policy: PrivacyPolicy | dict[str, Any] | None = None,
    start: Literal["latest", "beginning"] = "latest",
    after_id: Annotated[int | None, Field(ge=0)] = None,
    webhook_url: str | None = None,
    webhook_secret: str | None = None,
    enabled: bool = True,
) -> dict[str, Any]:
    """Create a named local subscription with a server-held cursor."""

    runtime = settings(ctx)
    # ``ensure_monitor_store`` is the caller's private (tenant, user) store in
    # multi-user mode, so this limit is enforced per tenant/user scope, never
    # as a process-wide counter and never against another user's store.
    store = await ensure_monitor_store(ctx)
    if store.count_subscriptions() >= runtime.monitor_max_subscriptions:
        raise ToolError(
            "The monitor subscription limit "
            f"({runtime.monitor_max_subscriptions}) has been reached"
        )
    cleaned_name = name.strip()
    if not cleaned_name:
        raise ToolError("Subscription name cannot be empty")
    if len(cleaned_name) > 100:
        raise ToolError("Subscription name cannot exceed 100 characters")
    filters = SubscriptionFilter(
        object_types=object_types or [],
        change_types=change_types or [],
        handles=handles or [],
        users=users or [],
        include_tasks=include_tasks,
        task_states=task_states or [],
        include_review=include_review,
        review_statuses=review_statuses or [],
        include_research_log=include_research_log,
        research_log_results=research_log_results or [],
        include_payload=include_payload,
        policy=PrivacyPolicy.model_validate(policy or {}),
    )
    if start not in {"latest", "beginning"}:
        raise ToolError("start must be 'latest' or 'beginning'")
    if after_id is not None:
        cursor = after_id
    elif start == "latest":
        cursor = await latest_transaction_id(client(ctx))
    else:
        cursor = 0

    generated_secret = None
    stored_secret = webhook_secret
    if webhook_url:
        from .webhooks import validate_webhook_url

        try:
            validate_webhook_url(
                webhook_url,
                allowed_hosts=runtime.webhook_allowed_hosts,
                allow_private=runtime.webhook_allow_private,
            )
        except Exception as exc:
            raise ToolError(f"Invalid webhook URL: {exc}") from exc
        if not stored_secret:
            generated_secret = secrets.token_urlsafe(32)
            stored_secret = generated_secret
    elif webhook_secret is not None:
        raise ToolError("webhook_secret requires webhook_url")

    record = store.create_subscription(
        name=cleaned_name,
        filter_json=filters.model_dump_json(),
        transaction_cursor=cursor,
        webhook_url=webhook_url,
        webhook_secret=stored_secret,
        enabled=enabled,
    )
    await _ensure_monitor_running(ctx)
    return {
        "subscription": public_subscription(record, store=store, detail=True),
        "webhook_secret": generated_secret,
    }


async def gramps_list_change_subscriptions(
    ctx: Context,
) -> dict[str, Any]:
    """List local change subscriptions and their cursor state."""

    store = await ensure_monitor_store(ctx)
    items = [
        public_subscription(record, store=store)
        for record in store.list_subscriptions()
    ]
    return {"subscriptions": items, "count": len(items)}


async def gramps_get_change_subscription(
    ctx: Context,
    subscription_id: Annotated[str, Field(pattern=r"^chg_[0-9a-f]{16}$")],
) -> dict[str, Any]:
    """Get one subscription, including delivery counts but no secret."""

    store = await ensure_monitor_store(ctx)
    record = store.get_subscription(subscription_id)
    if record is None:
        raise ToolError(f"Subscription {subscription_id} not found")
    return {"subscription": public_subscription(record, store=store, detail=True)}


async def gramps_update_change_subscription(
    ctx: Context,
    subscription_id: Annotated[str, Field(pattern=r"^chg_[0-9a-f]{16}$")],
    name: Annotated[str | None, Field(min_length=1, max_length=100)] = None,
    enabled: bool | None = None,
    object_types: list[str] | None = None,
    change_types: list[ChangeType] | None = None,
    handles: list[str] | None = None,
    users: list[str] | None = None,
    include_tasks: bool | None = None,
    task_states: list[str] | None = None,
    include_review: bool | None = None,
    review_statuses: list[str] | None = None,
    include_research_log: bool | None = None,
    research_log_results: list[str] | None = None,
    include_payload: bool | None = None,
    policy: PrivacyPolicy | dict[str, Any] | None = None,
    start: Literal["latest", "beginning"] | None = None,
    after_id: Annotated[int | None, Field(ge=0)] = None,
    reset_cursor: bool = False,
    webhook_url: str | None = None,
    remove_webhook: bool = False,
    webhook_secret: str | None = None,
    rotate_webhook_secret: bool = False,
) -> dict[str, Any]:
    """Update a subscription; policy changes affect new events only.

    Disabling a subscription cancels its queued webhook deliveries.
    Re-enabling starts fresh and does not revive that backlog.
    """

    runtime = settings(ctx)
    store = await ensure_monitor_store(ctx)
    record = store.get_subscription(subscription_id)
    if record is None:
        raise ToolError(f"Subscription {subscription_id} not found")
    current_filter = subscription_filter(record)
    filter_values = current_filter.model_dump(mode="json")
    for key, value in (
        ("object_types", object_types),
        ("change_types", change_types),
        ("handles", handles),
        ("users", users),
        ("include_tasks", include_tasks),
        ("task_states", task_states),
        ("include_review", include_review),
        ("review_statuses", review_statuses),
        ("include_research_log", include_research_log),
        ("research_log_results", research_log_results),
        ("include_payload", include_payload),
    ):
        if value is not None:
            filter_values[key] = value
    if policy is not None:
        filter_values["policy"] = PrivacyPolicy.model_validate(policy).model_dump(
            mode="json"
        )
    updated_filter = SubscriptionFilter.from_value(filter_values)

    updates: dict[str, Any] = {"filter_json": updated_filter.model_dump_json()}
    if name is not None:
        if not name.strip():
            raise ToolError("Subscription name cannot be empty")
        if len(name.strip()) > 100:
            raise ToolError("Subscription name cannot exceed 100 characters")
        updates["name"] = name.strip()
    if enabled is not None:
        updates["enabled"] = enabled
    if start is not None and start not in {"latest", "beginning"}:
        raise ToolError("start must be 'latest' or 'beginning'")
    if after_id is not None:
        updates["transaction_cursor"] = after_id
    elif reset_cursor or start is not None:
        if start == "beginning":
            updates["transaction_cursor"] = 0
        else:
            updates["transaction_cursor"] = await latest_transaction_id(client(ctx))

    generated_secret = None
    if remove_webhook:
        updates["webhook_url"] = None
        updates["webhook_secret"] = None
    else:
        target_url = (
            webhook_url if webhook_url is not None else record.get("webhook_url")
        )
        if (webhook_secret is not None or rotate_webhook_secret) and not target_url:
            raise ToolError("A webhook secret requires a configured webhook_url")
        if webhook_url is not None:
            from .webhooks import validate_webhook_url

            try:
                validate_webhook_url(
                    webhook_url,
                    allowed_hosts=runtime.webhook_allowed_hosts,
                    allow_private=runtime.webhook_allow_private,
                )
            except Exception as exc:
                raise ToolError(f"Invalid webhook URL: {exc}") from exc
            updates["webhook_url"] = webhook_url
        if target_url and (
            rotate_webhook_secret
            or bool(webhook_secret)
            or (webhook_url is not None and not record.get("webhook_secret"))
        ):
            if webhook_secret and not rotate_webhook_secret:
                updates["webhook_secret"] = webhook_secret
            else:
                generated_secret = secrets.token_urlsafe(32)
                updates["webhook_secret"] = generated_secret
    updated = store.update_subscription(subscription_id, **updates)
    if updated is None:
        raise ToolError(f"Subscription {subscription_id} not found")
    # Starts lazily when enabled; stops and closes the monitor/store when the
    # last enabled subscription was disabled.
    await _ensure_monitor_running(ctx)
    return {
        "subscription": public_subscription(updated, store=store, detail=True),
        "webhook_secret": generated_secret,
    }


async def gramps_delete_change_subscription(
    ctx: Context,
    subscription_id: Annotated[str, Field(pattern=r"^chg_[0-9a-f]{16}$")],
) -> dict[str, Any]:
    """Delete a subscription and its stored events/deliveries."""

    store = await ensure_monitor_store(ctx)
    deleted = store.delete_subscription(subscription_id)
    if not deleted:
        raise ToolError(f"Subscription {subscription_id} not found")
    # Stop/close the caller's monitor when the last enabled subscription was
    # deleted (WS2b lifecycle contract).
    await _sync_monitor_state(ctx)
    return {"subscription_id": subscription_id, "deleted": True}


async def gramps_poll_change_subscription(
    ctx: Context,
    subscription_id: Annotated[str, Field(pattern=r"^chg_[0-9a-f]{16}$")],
    deliver_webhooks: bool = True,
) -> dict[str, Any]:
    """Force one poll for a subscription and persist matching events."""

    store = await ensure_monitor_store(ctx)
    try:
        result = await poll_subscriptions(
            ctx,
            store,
            subscription_id=subscription_id,
            publish=True,
            deliver=deliver_webhooks,
            tool_name="gramps_poll_change_subscription",
        )
    except Exception as exc:
        store.update_subscription(
            subscription_id,
            last_error=f"{type(exc).__name__}: {exc}"[:500],
        )
        raise
    return result


async def gramps_read_change_events(
    ctx: Context,
    subscription_id: Annotated[str, Field(pattern=r"^chg_[0-9a-f]{16}$")],
    after_event_id: Annotated[int | None, Field(ge=0)] = None,
    use_read_cursor: bool = True,
    limit: Annotated[int, Field(ge=1, le=1000)] = 100,
) -> dict[str, Any]:
    """Read stored events without advancing the subscription read cursor."""

    store = await ensure_monitor_store(ctx)
    if store.get_subscription(subscription_id) is None:
        raise ToolError(f"Subscription {subscription_id} not found")
    cursor = after_event_id
    if cursor is None and not use_read_cursor:
        cursor = 0
    return store.read_events(subscription_id, after_event_id=cursor, limit=limit)


async def gramps_ack_change_events(
    ctx: Context,
    subscription_id: Annotated[str, Field(pattern=r"^chg_[0-9a-f]{16}$")],
    through_event_id: Annotated[int, Field(ge=0)],
) -> dict[str, Any]:
    """Monotonically advance a subscription's read cursor."""

    store = await ensure_monitor_store(ctx)
    try:
        return store.ack_events(subscription_id, through_event_id)
    except KeyError as exc:
        raise ToolError(f"Subscription {subscription_id} not found") from exc


async def gramps_list_change_deliveries(
    ctx: Context,
    subscription_id: Annotated[str | None, Field(pattern=r"^chg_[0-9a-f]{16}$")] = None,
    status: Literal["pending", "delivering", "delivered", "failed", "dead"]
    | None = None,
    limit: Annotated[int, Field(ge=1, le=1000)] = 100,
) -> dict[str, Any]:
    """Inspect webhook delivery state and errors."""

    store = await ensure_monitor_store(ctx)
    deliveries = store.list_deliveries(
        subscription_id=subscription_id, status=status, limit=limit
    )
    return {"deliveries": deliveries, "count": len(deliveries)}


async def gramps_retry_change_delivery(
    ctx: Context,
    delivery_id: Annotated[str, Field(pattern=r"^dlv_[0-9a-f]{16}$")],
) -> dict[str, Any]:
    """Requeue a failed or dead webhook delivery."""

    store = await ensure_monitor_store(ctx)
    delivery = store.retry_delivery(delivery_id)
    if delivery is None:
        raise ToolError(f"Delivery {delivery_id} not found")
    return {"delivery": delivery}


def _extract_tree_id(payload: Any) -> str | None:
    if isinstance(payload, list):
        for item in payload:
            if isinstance(item, dict) and (
                item.get("is_current") or item.get("current") or item.get("selected")
            ):
                found = _extract_tree_id(item)
                if found:
                    return found
        if len(payload) == 1:
            return _extract_tree_id(payload[0])
        return None
    if not isinstance(payload, dict):
        return None
    for key in ("uuid", "tree_uuid", "tree_id", "id"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip() and value.strip() != "-":
            return value.strip()
        if isinstance(value, int) and not isinstance(value, bool):
            return str(value)
    for key in ("tree", "current_tree", "data", "items", "trees"):
        if key in payload:
            found = _extract_tree_id(payload[key])
            if found:
                return found
    return None


async def resolve_monitor_tree(gramps: GrampsClient, runtime: Settings) -> str:
    configured = runtime.semantic_tree_id
    api_tree = None
    try:
        api_tree = _extract_tree_id(await gramps.get_json("/api/trees/-"))
    except Exception:
        pass
    if not api_tree:
        try:
            api_tree = _extract_tree_id(await gramps.get_json("/api/trees/"))
        except Exception:
            pass
    if api_tree and api_tree.strip().lower() not in {"", "-", "default"}:
        if configured and configured != api_tree:
            raise ToolError(
                f"Configured GRAMPS_MCP_TREE_ID={configured!r} does not "
                f"match the current Gramps tree {api_tree!r}."
            )
        return api_tree
    if configured:
        # An explicitly configured tree is a deliberate assertion when the
        # API cannot identify the tree.
        return configured
    raise TreeIdentityUnresolvedError(
        "Could not resolve the current Gramps tree from /api/trees/- or "
        "/api/trees/. Refusing to bind the monitor database to an "
        "unverified tree. Set GRAMPS_MCP_TREE_ID (or "
        "GRAMPS_MCP_SEMANTIC_TREE_ID) and retry."
    )


async def open_monitor_store(
    gramps: GrampsClient,
    runtime: Settings,
    *,
    tree_id: str | None = None,
) -> tuple[MonitorStore, str]:
    resolved = tree_id or await resolve_monitor_tree(gramps, runtime)
    store = MonitorStore(runtime.monitor_path_for_tree(resolved))
    store.initialize(resolved)
    return store, resolved


class ChangeMonitor:
    """Background transaction/task poller and webhook delivery runner."""

    def __init__(
        self,
        *,
        gramps: GrampsClient,
        settings: Settings,
        store: MonitorStore | None = None,
        tree_id: str | None = None,
        bus: SubscriptionBus | None = None,
        scope: Any | None = None,
        resolved: Any | None = None,
        identity_mode: str | None = None,
        privacy: Any | None = None,
        supervisor: Any | None = None,
        validate: Any | None = None,
        webhook_transport: Any = None,
        webhook_resolver: Any = None,
        delivery_interval: float = 1.0,
        sleep: Any = None,
    ):
        self.gramps = gramps
        self.settings = settings
        self.store = store
        self.tree_id = tree_id
        self.bus = bus
        # Explicit owner scope for background publishes (WS2b supplies a
        # per-tenant scope; local mode uses the single local scope).
        self.scope = scope
        # WS2b: the monitor's own pooled client and explicit resolved context.
        # Background work runs inside ``resolved_context_scope`` so no helper
        # can fall back to a process-wide client.
        self.resolved = resolved
        self.identity_mode = identity_mode
        self.privacy = privacy
        self.supervisor = supervisor
        self._validate = validate
        self.webhook_transport = webhook_transport
        self.webhook_resolver = webhook_resolver
        self.delivery_interval = max(0.1, float(delivery_interval))
        self._sleep = sleep or asyncio.sleep
        self._poll_task: asyncio.Task[Any] | None = None
        self._delivery_task: asyncio.Task[Any] | None = None
        self._stopping = False
        self._started = False

    def _context(self) -> Context:
        return make_context(
            self.gramps,
            self.settings,
            store=self.store,
            bus=self.bus,
            scope=self.scope,
            identity_mode=self.identity_mode,
            privacy=self.privacy,
            supervisor=self.supervisor,
        )

    async def _validation_passed(self) -> bool:
        if self._validate is None:
            return True
        try:
            result = self._validate()
            if inspect.isawaitable(result):
                result = await result
            return bool(result)
        except Exception as exc:
            logger.warning("Change monitor owner validation failed: %s", exc)
            return False

    async def _run_scoped(self, operation: Any) -> Any:
        """Run one monitor operation with the owner's explicit context."""

        if self.resolved is None:
            return await operation()
        with resolved_context_scope(self.resolved):
            return await operation()

    @property
    def running(self) -> bool:
        return self._started and not self._stopping

    async def start(self) -> None:
        if self._started:
            return
        if self.store is None:
            self.store, self.tree_id = await open_monitor_store(
                self.gramps, self.settings, tree_id=self.tree_id
            )
        else:
            try:
                existing_tree = self.store.tree_id()
            except FileNotFoundError:
                existing_tree = None
            if self.tree_id:
                self.store.initialize(self.tree_id)
            elif self.settings.semantic_tree_id:
                self.tree_id = self.settings.semantic_tree_id
                self.store.initialize(self.tree_id)
            elif existing_tree is None or existing_tree == "default":
                raise TreeIdentityUnresolvedError(
                    "The monitor store has no verified tree identity. "
                    "Pass tree_id or configure GRAMPS_MCP_TREE_ID before "
                    "starting the monitor."
                )
            else:
                self.tree_id = existing_tree
        self._stopping = False
        self._started = True
        if (
            self.settings.monitor_poll_interval > 0
            and self._poll_task is None
            and any(item["enabled"] for item in self.store.list_subscriptions())
        ):
            self._poll_task = asyncio.create_task(self._poll_loop())
        if self._delivery_task is None:
            self._delivery_task = asyncio.create_task(self._delivery_loop())

    async def ensure_started(self) -> None:
        if not self._started:
            await self.start()
            return
        if (
            self.settings.monitor_poll_interval > 0
            and self._poll_task is None
            and self.store is not None
            and any(item["enabled"] for item in self.store.list_subscriptions())
        ):
            self._poll_task = asyncio.create_task(self._poll_loop())

    async def stop(self) -> None:
        self._stopping = True
        current = asyncio.current_task()
        tasks = [
            task
            for task in (self._poll_task, self._delivery_task)
            if task is not None and task is not current
        ]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._poll_task = None
        self._delivery_task = None
        self._started = False
        if self.store is not None:
            self.store.close()

    async def poll_once(
        self,
        *,
        subscription_id: str | None = None,
        deliver: bool = False,
    ) -> dict[str, Any]:
        if self.store is not None and getattr(self.store, "_closed", False):
            return {
                "subscriptions": [],
                "events": 0,
                "has_more": False,
                "next_after_id": None,
                "warnings": [],
                "stopped": True,
            }
        if not self._started:
            await self.start()
        assert self.store is not None
        if not await self._validation_passed():
            self._stopping = True
            await self.stop()
            return {
                "subscriptions": [],
                "events": 0,
                "has_more": False,
                "next_after_id": None,
                "warnings": [],
                "stopped": True,
            }
        ctx = self._context()
        return await self._run_scoped(
            lambda: poll_subscriptions(
                ctx,
                self.store,
                subscription_id=subscription_id,
                publish=True,
                deliver=deliver,
                tool_name="gramps_poll_change_subscription",
            )
        )

    async def deliver_due(self) -> dict[str, int]:
        if self.store is None or getattr(self.store, "_closed", False):
            return {
                "attempted": 0,
                "delivered": 0,
                "retry": 0,
                "dead": 0,
                "disabled": 0,
            }
        if not await self._validation_passed():
            self._stopping = True
            await self.stop()
            return {
                "attempted": 0,
                "delivered": 0,
                "retry": 0,
                "dead": 0,
                "disabled": 0,
            }
        ctx = self._context()
        server = _server_privacy(ctx)
        mode = server.mode_for("gramps_poll_change_subscription")
        event_filter = (
            None if mode == "off" else lambda event: _refilter_webhook_event(ctx, event)
        )
        return await self._run_scoped(
            lambda: deliver_due_webhooks(
                self.store,
                timeout=self.settings.webhook_timeout,
                allowed_hosts=self.settings.webhook_allowed_hosts,
                allow_private=self.settings.webhook_allow_private,
                resolver=self.webhook_resolver,
                transport=self.webhook_transport,
                event_filter=event_filter,
            )
        )

    async def _poll_loop(self) -> None:
        assert self.store is not None
        while not self._stopping:
            started = time.monotonic()
            outcome = "ok"
            try:
                result = await self.poll_once()
                if isinstance(result, dict) and result.get("stopped"):
                    outcome = "stopped"
            except asyncio.CancelledError:
                outcome = "cancelled"
                raise
            except Exception as exc:
                outcome = "error"
                logger.warning("Change monitor poll failed: %s", exc)
                for subscription in self.store.list_subscriptions():
                    if subscription["enabled"]:
                        self.store.update_subscription(
                            subscription["id"],
                            last_error=f"{type(exc).__name__}: {exc}"[:500],
                        )
            finally:
                try:
                    from .telemetry import emit_background_task

                    emit_background_task(
                        getattr(self.gramps, "telemetry", None),
                        "monitor.poll",
                        outcome,
                        time.monotonic() - started,
                    )
                except Exception:
                    pass
            interval = self.settings.monitor_poll_interval
            if interval <= 0:
                return
            jitter = interval * 0.2
            await self._sleep(interval + random.uniform(-jitter, jitter))

    async def _delivery_loop(self) -> None:
        while not self._stopping:
            started = time.monotonic()
            outcome = "ok"
            try:
                await self.deliver_due()
            except asyncio.CancelledError:
                outcome = "cancelled"
                raise
            except Exception as exc:
                outcome = "error"
                logger.warning("Webhook delivery pass failed: %s", exc)
            finally:
                try:
                    from .telemetry import emit_background_task

                    emit_background_task(
                        getattr(self.gramps, "telemetry", None),
                        "monitor.delivery",
                        outcome,
                        time.monotonic() - started,
                    )
                except Exception:
                    pass
            await self._sleep(self.delivery_interval)


MONITOR_TOOL_FUNCTIONS = [
    gramps_poll_changes,
    gramps_create_change_subscription,
    gramps_list_change_subscriptions,
    gramps_get_change_subscription,
    gramps_update_change_subscription,
    gramps_delete_change_subscription,
    gramps_poll_change_subscription,
    gramps_read_change_events,
    gramps_ack_change_events,
    gramps_list_change_deliveries,
    gramps_retry_change_delivery,
]

MONITOR_READ_TOOLS = [
    gramps_poll_changes,
    gramps_list_change_subscriptions,
    gramps_get_change_subscription,
    gramps_read_change_events,
    gramps_list_change_deliveries,
]

MONITOR_LOCAL_WRITE_TOOLS = [
    gramps_create_change_subscription,
    gramps_update_change_subscription,
    gramps_delete_change_subscription,
    gramps_poll_change_subscription,
    gramps_ack_change_events,
    gramps_retry_change_delivery,
]


def register_monitor_tools(
    mcp: MCPServer,
    *,
    toolsets: frozenset[str] = frozenset({"all"}),
    writes_enabled: bool = False,
    admin_enabled: bool = False,
    availability: Any | None = None,
) -> None:
    """Register monitoring tools when their toolset category is enabled.

    Subscription management is local state, so it remains available on the
    read-only server; only Gramps write tools use ``writes_enabled``.

    ``availability`` is an optional runtime gate (WS2b).  In multi-user mode
    the server passes :func:`monitoring_enabled`, so a registered tool still
    returns an explicit disabled error if the supervisor is not healthy.
    """

    from .privacy_mode import privacy_guard

    def enabled(name: str) -> bool:
        return tool_enabled(
            name,
            toolsets=toolsets,
            writes_enabled=writes_enabled,
            admin_enabled=admin_enabled,
            extra_write_names=frozenset(),
        )

    def guarded(handler: Any) -> Any:
        if availability is None:
            return handler

        @wraps(handler)
        async def wrapper(ctx: Context, *args: Any, **kwargs: Any) -> Any:
            if not availability(ctx):
                raise ToolError(
                    "monitoring_disabled: multi-user background monitoring "
                    "is not enabled or the monitor supervisor is unhealthy"
                )
            return await handler(ctx, *args, **kwargs)

        return wrapper

    for func in MONITOR_READ_TOOLS:
        if enabled(func.__name__):
            mcp.tool(
                name=func.__name__,
                title=MONITOR_TITLES[func.__name__],
                description=compose_description(func.__name__, func.__doc__),
                annotations=READ_ONLY,
            )(guarded(tool_errors(privacy_guard(func))))
    for func in MONITOR_LOCAL_WRITE_TOOLS:
        if enabled(func.__name__):
            mcp.tool(
                name=func.__name__,
                title=MONITOR_TITLES[func.__name__],
                description=compose_description(func.__name__, func.__doc__),
                annotations=LOCAL_WRITE,
            )(guarded(audit_tool(tool_errors(privacy_guard(func)))))


# Convenience aliases for callers that prefer shorter model names.
MonitorEvent = ChangeEvent
EventFilter = SubscriptionFilter
PrivacyBudget = PrivacyLookupBudget
MONITOR_TOOLS = MONITOR_TOOL_FUNCTIONS

MONITOR_TITLES = {
    "gramps_poll_changes": "Poll normalized tree changes",
    "gramps_create_change_subscription": "Create a change subscription",
    "gramps_list_change_subscriptions": "List change subscriptions",
    "gramps_get_change_subscription": "Get a change subscription",
    "gramps_update_change_subscription": "Update a change subscription",
    "gramps_delete_change_subscription": "Delete a change subscription",
    "gramps_poll_change_subscription": "Poll a change subscription",
    "gramps_read_change_events": "Read stored change events",
    "gramps_ack_change_events": "Acknowledge change events",
    "gramps_list_change_deliveries": "List change webhook deliveries",
    "gramps_retry_change_delivery": "Retry a change webhook delivery",
}

__all__ = [
    "CHANGES_RESOURCE",
    "ChangeMonitor",
    "ChangeEvent",
    "EventFilter",
    "MONITOR_TITLES",
    "MONITOR_LOCAL_WRITE_TOOLS",
    "MONITOR_READ_TOOLS",
    "MONITOR_TOOLS",
    "MONITOR_TOOL_FUNCTIONS",
    "MonitorEvent",
    "NormalizedChange",
    "PrivacyBudget",
    "PrivacyLookupBudget",
    "PrivacyShaper",
    "SubscriptionFilter",
    "TreeIdentityUnresolvedError",
    "ensure_monitor_store",
    "existing_monitor_store",
    "existing_tenant_monitor_store",
    "fetch_task_snapshot",
    "monitor_store_exists",
    "monitoring_enabled",
    "register_monitor_tools",
    "build_record_event",
    "change_resource_uri",
    "emit_review_status",
    "fetch_transactions",
    "get_monitor_store",
    "gramps_ack_change_events",
    "gramps_create_change_subscription",
    "gramps_delete_change_subscription",
    "gramps_get_change_subscription",
    "gramps_list_change_deliveries",
    "gramps_list_change_subscriptions",
    "gramps_poll_change_subscription",
    "gramps_poll_changes",
    "gramps_read_change_events",
    "gramps_retry_change_delivery",
    "gramps_update_change_subscription",
    "new_delivery_id",
    "new_event_id",
    "new_subscription_id",
    "normalize_transaction_changes",
    "open_monitor_store",
    "poll_subscriptions",
    "public_subscription",
    "record_review_status",
    "research_log_events",
    "resolve_monitor_tree",
]

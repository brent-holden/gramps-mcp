from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path
from dataclasses import replace
from typing import Annotated, Any, Literal, cast
from urllib.parse import quote

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import DEFAULT_MAX_REQUEST_BODY_SIZE
from pydantic import Field
from starlette.responses import JSONResponse

from . import __version__
from .abuse import (
    AbusePolicy,
    IPAbuseASGIMiddleware,
    IPAbuseMiddleware,
    PrincipalAbuseMiddleware,
    build_abuse_policy,
)
from .audit import audit_tool
from .client import GrampsClient
from .client_profiles import (
    ToolSelection,
    available_client_profiles,
    resolve_tool_selection,
)
from .discovery import register_discovery_tools
from .diff_tools import (
    DIFF_READ_TOOLS,
    DIFF_TITLES,
    DIFF_WRITE_TOOL_NAMES,
    register_diff_tools,
)
from .evidence import EVIDENCE_TITLES, EVIDENCE_TOOLS
from .csv_io import CSV_READ_TITLES, CSV_READ_TOOLS
from .extras_read import EXTRA_READ_TITLES, EXTRA_READ_TOOLS
from .extras_write import EXTRA_WRITE_TOOL_NAMES
from .merge import (
    MERGE_READ_TITLES,
    MERGE_READ_TOOLS,
    MERGE_WRITE_TOOL_NAMES,
    register_merge_write_tools,
)
from .monitoring import (
    ChangeMonitor,
    monitor_store_exists,
    monitoring_enabled,
    open_monitor_store,
    register_monitor_tools,
)
from .privacy import PRIVACY_TITLES, PRIVACY_TOOLS
from .privacy_mode import PrivacyRuntime, ServerPrivacy, privacy_guard
from .quality import QUALITY_TITLES, QUALITY_TOOLS
from .reporting import (
    MAX_REPORT_BYTES as MAX_REPORT_BYTES,
    build_report_options,
    generate_report,
)
from .research_assistant import (
    RESEARCH_ASSISTANT_TITLES,
    RESEARCH_ASSISTANT_TOOLS,
    RESEARCH_FEEDBACK_TITLES,
    RESEARCH_FEEDBACK_TOOLS,
)
from .audit_tools import register_audit_tools
from .collaboration import register_collaboration_tools
from .resources import register_resources
from .review import register_review_tools
from .semantic import SEMANTIC_TITLES, SEMANTIC_TOOLS
from .shared import LOCAL_INDEX
from .formatting import summarize_items, summarize_object
from .extras_write import register_extra_write_tools
from .compatibility import version_summary
from .config import (
    HttpAuthConfig,
    IdentityConfig,
    abuse_config,
    identity_config,
    load_settings,
    monitor_supervisor_enabled as configured_monitor_supervisor_enabled,
    writes_enabled,
)
from .identity import (
    ClientPool,
    IdentityMiddleware,
    IdentityResolver,
    validate_identity_config,
)
from .notifications import TenantSubscriptionBus
from .telemetry import (
    configure_telemetry,
    emit_background_task,
    shutdown_telemetry,
)
from .shared import (
    CLASS_NAMES,
    GRAMPS_ID_TYPES,
    OBJECT_PATHS,
    PROFILE_TYPES,
    READ_ONLY,
    SORT_TYPES,
    Extend,
    GrampsId,
    Handle,
    ObjectType,
    Page,
    PageSize,
    Profile,
    QueryText,
    SearchType,
    Sort,
    client,
    pagination,
    identity_mode,
    principal,
    settings,
    tenant,
    tenant_paths,
    tool_errors,
)
from .tool_catalog import (
    ToolCatalog,
    build_catalog,
    compose_description,
)
from .toolsets import (
    ADMIN_TOOL_NAMES,
    DISCOVERY_TOOL_NAMES,
    ESSENTIAL_TOOL_NAMES,
    JOURNAL_WRITE_TOOL_NAMES,
    KNOWN_TOOLSETS,
    is_write_tool,
    tool_enabled,
)
from .workflows import WORKFLOW_TOOL_NAMES, register_workflow_tools
from .write_journal import TreeIdentity, WriteJournalStore
from .write_safety import register_write_safety_tools
from .writes import register_write_tools


logger = logging.getLogger(__name__)

# Uvicorn (used by the MCP SDK runner and by external ASGI launchers) trusts
# localhost forwarding headers by default and rewrites the socket peer before
# application middleware sees it.  That would let a local proxy spoof client
# IPs regardless of our policy.  The explicit GRAMPS_MCP_TRUSTED_PROXIES
# allowlist in abuse.py is authoritative instead.
os.environ["FORWARDED_ALLOW_IPS"] = ""


def _tool_counts(catalog: ToolCatalog | None) -> dict[str, Any]:
    if catalog is None or not catalog.available:
        return {"enabled": 0, "total": 0, "by_safety": {}}
    enabled = [tool for tool in catalog.tools.values() if tool.enabled]
    by_safety: dict[str, int] = {}
    for tool in enabled:
        by_safety[tool.safety] = by_safety.get(tool.safety, 0) + 1
    return {
        "enabled": len(enabled),
        "total": len(catalog.tools),
        "by_safety": dict(sorted(by_safety.items())),
    }


def _make_lifespan(
    writes: bool,
    admin: bool,
    toolsets: frozenset[str],
    token_verifier: Any = None,
    bus: Any = None,
    state: dict[str, Any] | None = None,
    *,
    selection: ToolSelection | None = None,
    catalog: ToolCatalog | None = None,
    identity: IdentityConfig | None = None,
    credential_provider: Any = None,
    credential_store: Any = None,
    token_sink: Any = None,
    transport: str | None = None,
    abuse: AbusePolicy | None = None,
    monitor_supervisor_enabled: bool | None = None,
):
    @asynccontextmanager
    async def lifespan(_server: MCPServer):
        runtime = load_settings()
        if selection is not None:
            runtime = replace(
                runtime,
                toolsets=toolsets,
                client_profile=selection.profile_name,
                toolset_source=selection.source,
                base_toolsets=selection.base_toolsets,
            )
        identity_cfg = identity or IdentityConfig(
            mode=runtime.identity_mode,
            service_principal=runtime.service_principal,
            tree_id=runtime.semantic_tree_id,
            client_pool_max=runtime.client_pool_max,
            client_pool_idle_ttl=runtime.client_pool_idle_ttl,
            client_pool_reaper_interval=runtime.client_pool_reaper_interval,
        )
        auth_cfg = HttpAuthConfig(
            token=runtime.http_token,
            issuer_url=runtime.http_issuer_url,
            resource_url=runtime.http_resource_url,
            required_scopes=runtime.http_required_scopes,
            validate_token_resource=runtime.http_validate_token_resource,
            introspection_url=runtime.http_introspection_url,
            introspection_client_id=runtime.http_introspection_client_id,
            introspection_client_secret=runtime.http_introspection_client_secret,
            introspection_auth_method=runtime.http_introspection_auth_method,
            introspection_cache_ttl=runtime.http_introspection_cache_ttl,
            introspection_timeout=runtime.http_introspection_timeout,
            require_subject=runtime.http_require_subject,
            jwt_enabled=runtime.http_jwt_enabled,
            oidc_discovery_url=runtime.http_oidc_discovery_url,
            jwks_url=runtime.http_jwks_url,
            jwt_algorithms=runtime.http_jwt_algorithms,
            jwt_audience=runtime.http_jwt_audience,
            jwt_clock_skew=runtime.http_jwt_clock_skew,
            jwks_cache_ttl=runtime.http_jwks_cache_ttl,
            jwks_min_refresh_interval=(
                runtime.http_jwks_min_refresh_interval
            ),
            jwks_negative_ttl=runtime.http_jwks_negative_ttl,
        )
        validate_identity_config(
            identity_cfg,
            auth_cfg,
            transport=transport or os.environ.get("GRAMPS_MCP_TRANSPORT"),
            service_credentials_available=runtime.has_credentials,
            require_transport=True,
        )
        pool = ClientPool(
            max_clients=identity_cfg.client_pool_max,
            idle_ttl=identity_cfg.client_pool_idle_ttl,
            reaper_interval=identity_cfg.client_pool_reaper_interval,
        )
        provider = credential_provider
        token_sink_factory = None
        store = credential_store
        if identity_cfg.mode == "per-user":
            if store is None and provider is None:
                # Per-user mode is unusable without the encrypted store; fail
                # at lifespan startup with a clear key/configuration error.
                from .credentials import EncryptedFileCredentialStore

                store = EncryptedFileCredentialStore.from_env(
                    runtime.credential_store_path
                )
            if store is not None and provider is None:
                from .credentials import (
                    CredentialStoreProvider,
                    CredentialTokenSinkFactory,
                )

                provider = CredentialStoreProvider(
                    store,
                    allow_token_credentials=runtime.credential_write_back,
                )
                token_sink_factory = CredentialTokenSinkFactory(
                    store,
                    pool,
                    write_back_enabled=runtime.credential_write_back,
                )
        resolver = IdentityResolver(
            settings=runtime,
            identity=identity_cfg,
            pool=pool,
            credential_provider=provider,
            token_sink=token_sink,
            token_sink_factory=token_sink_factory,
        )
        is_local = identity_cfg.mode == "local"
        gramps = GrampsClient(runtime) if is_local else None
        privacy = ServerPrivacy.from_settings(runtime)
        privacy_runtime = PrivacyRuntime(privacy)
        journal_store = None
        tree_identity = None
        monitor = None
        if is_local:
            from .config import account_identity

            journal_store = WriteJournalStore(
                runtime.journal_dir,
                max_batches=runtime.journal_max_batches,
                max_batch_bytes=runtime.journal_max_batch_bytes,
                max_snapshot_bytes=runtime.journal_max_snapshot_bytes,
                max_operations=runtime.journal_max_operations,
                retention_days=runtime.journal_retention_days,
                idempotency_days=runtime.journal_idempotency_days,
                snapshot_mode=runtime.journal_snapshot_mode,
            )
            tree_identity = TreeIdentity(
                api_url=runtime.api_url,
                account_id=account_identity(
                    runtime.username,
                    runtime.access_token,
                    runtime.refresh_token,
                ),
                tree_id=runtime.semantic_tree_id,
                tree_identity_verified=bool(runtime.semantic_tree_id),
            )
        subscription_bus = bus or TenantSubscriptionBus(
            mode=identity_cfg.mode
        )
        if is_local and gramps is not None:
            monitor = ChangeMonitor(
                gramps=gramps,
                settings=runtime,
                bus=subscription_bus,
            )
        from .tenancy import TenantStoreFactory

        tenant_store_factory = TenantStoreFactory(runtime)
        monitor_requested = "all" in toolsets or "monitor" in toolsets
        supervisor_flag = (
            runtime.monitor_supervisor_enabled
            if monitor_supervisor_enabled is None
            else bool(monitor_supervisor_enabled)
        )
        monitor_supervisor = None
        if not is_local:
            from .monitor_supervisor import MonitorSupervisor

            monitor_supervisor = MonitorSupervisor(
                settings=runtime,
                identity=identity_cfg,
                resolver=resolver,
                pool=pool,
                bus=subscription_bus,
                privacy=privacy,
                credential_provider=provider,
                enabled=bool(supervisor_flag and monitor_requested),
                max_monitors=runtime.monitor_supervisor_max_monitors,
            )
        catalog_available = bool(catalog is not None and catalog.available)
        server_config: dict[str, Any] = {
            "writes_enabled": writes,
            "admin_enabled": admin,
            "toolsets": sorted(toolsets),
            "client_profile": (
                selection.profile_name if selection is not None else None
            ),
            "toolset_source": (
                selection.source if selection is not None else "unknown"
            ),
            "base_toolsets": sorted(
                selection.base_toolsets if selection is not None else toolsets
            ),
            "tool_counts": _tool_counts(catalog),
            "local_write_tools": sorted(
                tool.name
                for tool in (
                    catalog.tools.values()
                    if catalog is not None and catalog.available
                    else ()
                )
                if tool.enabled and tool.safety == "local_write"
            ),
            "available_toolsets": sorted(KNOWN_TOOLSETS),
            "available_client_profiles": list(available_client_profiles()),
            "identity": {
                "mode": identity_cfg.mode,
                "service_principal": (
                    identity_cfg.service_principal
                    if identity_cfg.mode != "local"
                    else None
                ),
                "tree_id": identity_cfg.tree_id,
                "client_pool": {
                    "max_clients": identity_cfg.client_pool_max,
                    "idle_ttl": identity_cfg.client_pool_idle_ttl,
                },
            },
            "abuse": (
                abuse.describe()
                if abuse is not None
                else {"enabled": False}
            ),
            "discovery": {
                "tools": sorted(DISCOVERY_TOOL_NAMES),
                "always_enabled": True,
                "catalog_available": catalog_available,
            },
            "catalog_available": catalog_available,
            "catalog_error": catalog.error if catalog is not None else None,
            "catalog_stale": None,
            "catalog_staleness": None,
        }
        lifespan_state = state if state is not None else {}
        lifespan_state.update(
            {
                "settings": runtime,
                "telemetry": None,
                "monitor": monitor,
                "subscription_bus": subscription_bus,
                "server_config": server_config,
                "privacy": privacy,
                "privacy_runtime": privacy_runtime,
                "identity_mode": identity_cfg.mode,
                "identity_config": identity_cfg,
                "client_pool": pool,
                "identity_resolver": resolver,
                "credential_store": store,
                "tenant_store_factory": tenant_store_factory,
                "monitor_supervisor": monitor_supervisor,
            }
        )
        if is_local:
            lifespan_state.update(
                {
                    "client": gramps,
                    "journal_store": journal_store,
                    "tree_identity": tree_identity,
                }
            )
        try:
            telemetry = configure_telemetry(runtime)
            if gramps is not None:
                gramps.set_telemetry(telemetry)
            lifespan_state["telemetry"] = telemetry
            pool.start_reaper()
            # Compare the registered surface with the manifest-derived
            # expectation. A mismatch means the generated catalog is stale.
            if catalog_available and catalog is not None:
                try:
                    registered = {
                        tool.name for tool in await _server.list_tools()
                    }
                    expected = {
                        name
                        for name, tool in catalog.tools.items()
                        if tool.enabled
                    }
                    missing = sorted(expected - registered)
                    unexpected = sorted(registered - expected)
                    version_mismatch = (
                        catalog.server_version is not None
                        and catalog.server_version != __version__
                    )
                    stale = bool(missing or unexpected or version_mismatch)
                    server_config["catalog_stale"] = stale
                    server_config["catalog_staleness"] = {
                        "missing": missing,
                        "unexpected": unexpected,
                        "manifest_version": catalog.server_version,
                        "server_version": __version__,
                    }
                    if stale:
                        logger.warning(
                            "Tool catalog may be stale: missing=%s "
                            "unexpected=%s manifest_version=%s "
                            "server_version=%s",
                            missing,
                            unexpected,
                            catalog.server_version,
                            __version__,
                        )
                except Exception as exc:
                    logger.warning("Could not verify tool catalog: %s", exc)
            # Resume persisted local subscriptions, but never create a monitor
            # database just by starting the server. The background loops
            # start lazily once an enabled subscription exists. Multi-user
            # monitors are owned by the WS2b supervisor below.
            monitor_enabled = is_local and (
                "all" in toolsets or "monitor" in toolsets
            )
            if (
                monitor_enabled
                and monitor is not None
                and gramps is not None
                and monitor_store_exists(runtime)
            ):
                monitor_started = time.monotonic()
                monitor_outcome = "ok"
                try:
                    store, tree_id = await open_monitor_store(gramps, runtime)
                    monitor.store = store
                    monitor.tree_id = tree_id
                    lifespan_state["monitor_store"] = store
                    lifespan_state["monitor_tree_id"] = tree_id
                    if any(
                        item["enabled"]
                        for item in store.list_subscriptions()
                    ):
                        await monitor.start()
                except Exception as exc:
                    monitor_outcome = "error"
                    logger.warning("Change monitor did not start: %s", exc)
                finally:
                    emit_background_task(
                        telemetry,
                        "monitor.start",
                        monitor_outcome,
                        time.monotonic() - monitor_started,
                    )
            # WS2b: multi-user monitors are supervised per (tenant, user).
            # An explicitly enabled but unusable supervisor stays unhealthy
            # and monitoring remains in the explicit disabled state.
            if monitor_supervisor is not None and monitor_supervisor.enabled:
                supervisor_started = time.monotonic()
                supervisor_outcome = "ok"
                try:
                    await monitor_supervisor.start()
                except Exception as exc:
                    supervisor_outcome = "error"
                    monitor_supervisor.mark_unhealthy(
                        f"{type(exc).__name__}: {exc}"
                    )
                    logger.warning(
                        "Monitor supervisor did not start: %s", exc
                    )
                finally:
                    emit_background_task(
                        telemetry,
                        "monitor_supervisor.start",
                        supervisor_outcome,
                        time.monotonic() - supervisor_started,
                    )
            yield lifespan_state
        finally:
            if monitor_supervisor is not None:
                await monitor_supervisor.aclose()
            if monitor is not None:
                await monitor.stop()
            lifespan_store = lifespan_state.get("monitor_store")
            if lifespan_store is not None and (
                monitor is None or lifespan_store is not monitor.store
            ):
                lifespan_store.close()
            if gramps is not None:
                await gramps.aclose()
            tenant_store_factory.close()
            await pool.aclose()
            await shutdown_telemetry()
            close = getattr(token_verifier, "aclose", None)
            if close is not None:
                try:
                    await close()
                except Exception:
                    pass

    return lifespan


@asynccontextmanager
async def lifespan(_server: MCPServer):
    settings = load_settings()
    gramps = GrampsClient(settings)
    privacy = ServerPrivacy.from_settings(settings)
    try:
        telemetry = configure_telemetry(settings)
        gramps.set_telemetry(telemetry)
        yield {
            "client": gramps,
            "settings": settings,
            "telemetry": telemetry,
            "privacy": privacy,
            "privacy_runtime": PrivacyRuntime(privacy),
        }
    finally:
        await gramps.aclose()
        await shutdown_telemetry()


async def gramps_search(
    ctx: Context,
    query: QueryText,
    types: list[SearchType] | None = None,
    page: Page = 1,
    pagesize: PageSize = 20,
    profile: Profile = "self",
    sort: Sort | None = None,
    concise: bool = False,
) -> dict[str, Any]:
    """Full-text search across people, families, events, places, sources, and more."""

    params: dict[str, Any] = {
        "query": query,
        "page": page,
        "pagesize": pagesize,
        "profile": profile,
        "strip": "true",
    }
    if types:
        params["type"] = ",".join(types)
    if sort:
        params["sort"] = sort
    payload = await client(ctx).get_list("/api/search/", params=params)
    result = {"query": query, **pagination(page, pagesize, payload)}
    if concise:
        result["items"] = summarize_items(
            types[0] if types and len(types) == 1 else "object",
            result["items"],
        )
    return result


async def gramps_list(
    ctx: Context,
    object_type: ObjectType,
    page: Page = 1,
    pagesize: PageSize = 50,
    sort: Sort | None = None,
    profile: Profile | None = "self",
    gramps_id: GrampsId | None = None,
    concise: bool = False,
) -> dict[str, Any]:
    """List one type of Gramps object with pagination and optional filtering."""

    params: dict[str, Any] = {
        "page": page,
        "pagesize": pagesize,
        "strip": "true",
    }
    if sort and object_type in SORT_TYPES:
        params["sort"] = sort
    if profile and object_type in PROFILE_TYPES:
        params["profile"] = profile
    if gramps_id and object_type in GRAMPS_ID_TYPES:
        params["gramps_id"] = gramps_id
    payload = await client(ctx).get_list(
        f"/api/{OBJECT_PATHS[object_type]}/", params=params
    )
    result = {
        "object_type": object_type,
        **pagination(page, pagesize, payload),
    }
    if concise:
        result["items"] = summarize_items(object_type, result["items"])
    return result


async def gramps_get(
    ctx: Context,
    object_type: ObjectType,
    handle: Handle,
    profile: Profile | None = "self",
    extend: Extend | None = None,
    backlinks: bool = False,
    concise: bool = False,
) -> dict[str, Any]:
    """Fetch one Gramps object by the handle returned from search or list."""

    params: dict[str, Any] = {"strip": "true"}
    if object_type in PROFILE_TYPES:
        if profile:
            params["profile"] = profile
        if extend:
            params["extend"] = extend
    if backlinks:
        params["backlinks"] = "true"
    path = f"/api/{OBJECT_PATHS[object_type]}/{quote(handle, safe='')}"
    payload = await client(ctx).get_json(path, params=params)
    if concise and isinstance(payload, dict):
        return summarize_object(object_type, payload)
    return payload


async def gramps_get_many(
    ctx: Context,
    object_type: ObjectType,
    handles: Annotated[
        list[Handle],
        Field(min_length=1, max_length=100, description="Handles to fetch."),
    ],
    profile: Profile | None = "self",
    extend: Extend | None = None,
    backlinks: bool = False,
    concise: bool = False,
) -> dict[str, Any]:
    """Fetch many Gramps objects of one type in a bounded read-only batch."""

    runtime = settings(ctx)
    limit = runtime.batch_max_items
    if len(handles) > limit:
        raise ToolError(
            f"Requested {len(handles)} handles, but "
            f"GRAMPS_MCP_BATCH_MAX_ITEMS is {limit}."
        )

    params: dict[str, Any] = {"strip": "true"}
    if object_type in PROFILE_TYPES:
        if profile:
            params["profile"] = profile
        if extend:
            params["extend"] = extend
    if backlinks:
        params["backlinks"] = "true"

    requests = [
        (
            f"/api/{OBJECT_PATHS[object_type]}/{quote(handle, safe='')}",
            dict(params),
        )
        for handle in handles
    ]
    batch = await client(ctx).get_many_json(requests)
    results: list[dict[str, Any]] = []
    succeeded = 0
    for handle, item in zip(handles, batch):
        if item.ok:
            obj = item.data
            if concise and isinstance(obj, dict):
                obj = summarize_object(object_type, obj)
            results.append({"handle": handle, "ok": True, "object": obj})
            succeeded += 1
        else:
            results.append(
                {
                    "handle": handle,
                    "ok": False,
                    "error": item.error,
                    "status_code": item.status_code,
                }
            )
    return {
        "object_type": object_type,
        "requested": len(handles),
        "succeeded": succeeded,
        "failed": len(handles) - succeeded,
        "results": results,
    }


async def gramps_get_relationship(
    ctx: Context,
    handle1: Handle,
    handle2: Handle,
    depth: Annotated[int, Field(ge=2, le=20)] = 15,
    all_paths: bool = False,
) -> dict[str, Any]:
    """Find the direct relationship, or all relationships, between two people."""

    suffix = "/all" if all_paths else ""
    path = (
        f"/api/relations/{quote(handle1, safe='')}/"
        f"{quote(handle2, safe='')}{suffix}"
    )
    payload = await client(ctx).get_json(path, params={"depth": depth})
    return {"handle1": handle1, "handle2": handle2, "result": payload}


async def gramps_get_relationship_paths(
    ctx: Context,
    handle1: Handle,
    handle2: Handle,
    depth: Annotated[int, Field(ge=1, le=15)] = 10,
    max_paths: Annotated[int, Field(ge=1, le=50)] = 5,
    blood_only: bool = False,
) -> dict[str, Any]:
    """Find chains of family links between two people, shortest first.

    Each step names the person, the link to the previous person, and the
    relationship to the first person. Use this when a single relationship
    label is not enough.
    """

    path = (
        f"/api/relations/{quote(handle1, safe='')}/"
        f"{quote(handle2, safe='')}/paths"
    )
    payload = await client(ctx).get_json(
        path,
        params={
            "depth": depth,
            "max": max_paths,
            "blood_only": str(blood_only).lower(),
        },
    )
    return {"handle1": handle1, "handle2": handle2, "paths": payload}


async def gramps_get_person_timeline(
    ctx: Context,
    handle: Handle,
    ancestors: Annotated[
        int,
        Field(
            ge=1,
            le=5,
            description="Generations of ancestors whose events to include (1-5).",
        ),
    ] = 1,
    offspring: Annotated[
        int,
        Field(
            ge=1,
            le=5,
            description="Generations of descendants whose events to include (1-5).",
        ),
    ] = 1,
    dates: Annotated[
        str | None,
        Field(
            max_length=64,
            description="Date range: -y/m/d, y/m/d-, or y/m/d-y/m/d.",
        ),
    ] = None,
    events: Annotated[
        str | None,
        Field(max_length=300, description="Comma-delimited event type names."),
    ] = None,
    event_classes: Annotated[
        str | None,
        Field(max_length=200, description="Comma-delimited event categories."),
    ] = None,
    discard_empty: bool = True,
    ratings: bool = False,
    page: Page = 1,
    pagesize: PageSize = 50,
) -> dict[str, Any]:
    """Get a person's timeline plus events of 1-5 generations of relatives.

    Gramps Web always includes at least one generation of ancestors and
    descendants; 0 is not accepted for either.
    """

    params: dict[str, Any] = {
        "ancestors": ancestors,
        "offspring": offspring,
        "discard_empty": str(discard_empty).lower(),
        "ratings": str(ratings).lower(),
        "page": page,
        "pagesize": pagesize,
        "strip": "true",
    }
    if dates:
        params["dates"] = dates
    if events:
        params["events"] = events
    if event_classes:
        params["event_classes"] = event_classes
    payload = await client(ctx).get_list(
        f"/api/people/{quote(handle, safe='')}/timeline", params=params
    )
    return {"handle": handle, **pagination(page, pagesize, payload)}


async def gramps_get_family_timeline(
    ctx: Context,
    handle: Handle,
    dates: Annotated[
        str | None,
        Field(
            max_length=64,
            description="Date range: -y/m/d, y/m/d-, or y/m/d-y/m/d.",
        ),
    ] = None,
    events: Annotated[
        str | None,
        Field(max_length=300, description="Comma-delimited event type names."),
    ] = None,
    event_classes: Annotated[
        str | None,
        Field(max_length=200, description="Comma-delimited event categories."),
    ] = None,
    discard_empty: bool = True,
    ratings: bool = False,
    page: Page = 1,
    pagesize: PageSize = 50,
) -> dict[str, Any]:
    """Get a combined timeline for the members of a family."""

    params: dict[str, Any] = {
        "discard_empty": str(discard_empty).lower(),
        "ratings": str(ratings).lower(),
        "page": page,
        "pagesize": pagesize,
        "strip": "true",
    }
    if dates:
        params["dates"] = dates
    if events:
        params["events"] = events
    if event_classes:
        params["event_classes"] = event_classes
    payload = await client(ctx).get_list(
        f"/api/families/{quote(handle, safe='')}/timeline", params=params
    )
    return {"handle": handle, **pagination(page, pagesize, payload)}


async def gramps_get_event_span(
    ctx: Context,
    handle1: Handle,
    handle2: Handle,
    as_age: bool = False,
    precision: Annotated[int, Field(ge=1, le=3)] = 2,
) -> dict[str, Any]:
    """Get the elapsed time between two events, optionally as an age."""

    path = f"/api/events/{quote(handle1, safe='')}/span/{quote(handle2, safe='')}"
    return await client(ctx).get_json(
        path,
        params={"as_age": str(as_age).lower(), "precision": precision},
    )


async def _people_by_rule(
    ctx: Context,
    rule_name: str,
    gramps_id: str,
    generations: int,
    page: int,
    pagesize: int,
    profile: str,
    concise: bool = False,
) -> dict[str, Any]:
    rules = {
        "function": "and",
        "rules": [
            {"name": rule_name, "values": [gramps_id, str(generations + 1)]}
        ],
    }
    payload = await client(ctx).get_list(
        "/api/people/",
        params={
            "rules": json.dumps(rules, separators=(",", ":")),
            "page": page,
            "pagesize": pagesize,
            "profile": profile,
            "strip": "true",
        },
    )
    result = {
        "gramps_id": gramps_id,
        "generations": generations,
        **pagination(page, pagesize, payload),
    }
    if concise:
        result["items"] = summarize_items("person", result["items"])
    return result


async def gramps_get_ancestors(
    ctx: Context,
    gramps_id: GrampsId,
    generations: Annotated[int, Field(ge=1, le=20)] = 5,
    page: Page = 1,
    pagesize: PageSize = 50,
    profile: Profile = "self",
    concise: bool = False,
) -> dict[str, Any]:
    """List a person's ancestors, including the anchor person.

    Uses Gramps' ancestor filter directly, so the result is structured JSON
    rather than a generated report. Use `gramps_generate_report` with
    `ancestor_report` when a formatted Ahnentafel report is wanted.
    """

    return await _people_by_rule(
        ctx,
        "IsLessThanNthGenerationAncestorOf",
        gramps_id,
        generations,
        page,
        pagesize,
        profile,
        concise,
    )


async def gramps_get_descendants(
    ctx: Context,
    gramps_id: GrampsId,
    generations: Annotated[int, Field(ge=1, le=20)] = 5,
    page: Page = 1,
    pagesize: PageSize = 50,
    profile: Profile = "self",
    concise: bool = False,
) -> dict[str, Any]:
    """List a person's descendants, including the anchor person.

    Uses Gramps' descendant filter directly, so the result is structured JSON
    rather than a generated report.
    """

    return await _people_by_rule(
        ctx,
        "IsLessThanNthGenerationDescendantOf",
        gramps_id,
        generations,
        page,
        pagesize,
        profile,
        concise,
    )


async def gramps_get_common_ancestors(
    ctx: Context,
    gramps_id: GrampsId,
    page: Page = 1,
    pagesize: PageSize = 50,
    profile: Profile = "self",
    concise: bool = False,
) -> dict[str, Any]:
    """List people who share at least one ancestor with the given person."""

    rules = {
        "function": "and",
        "rules": [{"name": "HasCommonAncestorWith", "values": [gramps_id]}],
    }
    payload = await client(ctx).get_list(
        "/api/people/",
        params={
            "rules": json.dumps(rules, separators=(",", ":")),
            "page": page,
            "pagesize": pagesize,
            "profile": profile,
            "strip": "true",
        },
    )
    result = {
        "gramps_id": gramps_id,
        **pagination(page, pagesize, payload),
    }
    if concise:
        result["items"] = summarize_items("person", result["items"])
    return result


def _query_body(
    where_expr: str | None,
    select: list[str] | None,
    order_by: list[str] | None,
    env: dict[str, Any] | None,
    limit: int,
    after: str | None,
    count: bool,
    locale: str | None,
) -> dict[str, Any]:
    body: dict[str, Any] = {"limit": limit}
    if where_expr:
        body["where_expr"] = where_expr
    if select:
        body["select"] = select
    if order_by:
        body["order_by"] = order_by
    if env:
        body["env"] = env
    if after:
        body["after"] = after
    if count:
        body["count"] = True
    if locale:
        body["locale"] = locale
    return body


async def gramps_query(
    ctx: Context,
    object_type: ObjectType,
    where_expr: Annotated[str, Field(min_length=1, max_length=4000)] | None = None,
    select: list[Annotated[str, Field(min_length=1, max_length=200)]] | None = None,
    order_by: list[Annotated[str, Field(min_length=1, max_length=200)]] | None = None,
    env: dict[str, Any] | None = None,
    limit: Annotated[int, Field(ge=1, le=1000)] = 50,
    after: Annotated[str, Field(min_length=1, max_length=200)] | None = None,
    count: bool = False,
    locale: Annotated[str | None, Field(min_length=1, max_length=5)] = None,
) -> dict[str, Any]:
    """Run Gramps' structured query language against any object type.

    Use `where_expr` for filters, `select` for returned columns, and `after`
    with the previous response's `next_after` cursor to paginate. Example:
    `where_expr="gender == Person.MALE and surname == 'Smith'"`.
    """

    body = _query_body(
        where_expr, select, order_by, env, limit, after, count, locale
    )
    return await client(ctx).post_json(
        f"/api/{OBJECT_PATHS[object_type]}/query/", json=body
    )


async def gramps_query_people(
    ctx: Context,
    where_expr: Annotated[str, Field(min_length=1, max_length=4000)] | None = None,
    select: list[Annotated[str, Field(min_length=1, max_length=200)]] | None = None,
    order_by: list[Annotated[str, Field(min_length=1, max_length=200)]] | None = None,
    limit: Annotated[int, Field(ge=1, le=200)] = 50,
    after: Annotated[str, Field(min_length=1, max_length=200)] | None = None,
    count: bool = False,
) -> dict[str, Any]:
    """Run Gramps' structured query language against people.

    This is the person-specific form of `gramps_query`, kept for convenience.
    """

    body = _query_body(
        where_expr, select, order_by, None, limit, after, count, None
    )
    return await client(ctx).post_json("/api/people/query/", json=body)


async def gramps_filter(
    ctx: Context,
    object_type: ObjectType,
    rules: Annotated[
        dict[str, Any],
        Field(
            description=(
                'Gramps filter JSON: {"function": "and"|"or"|"one", '
                '"invert": bool, "rules": [{"name": str, "values": [...]}]}.'
            )
        ),
    ],
    page: Page = 1,
    pagesize: PageSize = 50,
    profile: Profile | None = "self",
    sort: Sort | None = None,
) -> dict[str, Any]:
    """Filter any object type with Gramps' native filter-rule JSON."""

    if rules.get("function") not in {"and", "or", "one"}:
        raise ToolError('rules.function must be "and", "or", or "one"')
    if not isinstance(rules.get("rules"), list):
        raise ToolError("rules.rules must be a list of filter rules")
    params: dict[str, Any] = {
        "rules": json.dumps(rules, separators=(",", ":")),
        "page": page,
        "pagesize": pagesize,
        "strip": "true",
    }
    if profile and object_type in PROFILE_TYPES:
        params["profile"] = profile
    if sort and object_type in SORT_TYPES:
        params["sort"] = sort
    payload = await client(ctx).get_list(
        f"/api/{OBJECT_PATHS[object_type]}/", params=params
    )
    return {
        "object_type": object_type,
        **pagination(page, pagesize, payload),
    }


async def gramps_get_recent_changes(
    ctx: Context,
    page: Page = 1,
    pagesize: PageSize = 20,
    sort: Literal["id", "-id"] = "-id",
    old: bool = False,
    new: bool = False,
    before: Annotated[float | None, Field(gt=0)] = None,
    after: Annotated[float | None, Field(gt=0)] = None,
    user: list[Annotated[str, Field(min_length=1, max_length=100)]] | None = None,
) -> dict[str, Any]:
    """List recent transactions, newest first by default."""

    params: dict[str, Any] = {
        "page": page,
        "pagesize": pagesize,
        "sort": sort,
        "old": str(old).lower(),
        "new": str(new).lower(),
    }
    if before is not None:
        params["before"] = before
    if after is not None:
        params["after"] = after
    if user:
        params["user"] = ",".join(user)
    payload = await client(ctx).get_list(
        "/api/transactions/history/", params=params
    )
    return pagination(page, pagesize, payload)


async def gramps_get_object_history(
    ctx: Context,
    object_type: ObjectType,
    handle: Handle,
    page: Page = 1,
    pagesize: PageSize = 20,
    sort: Literal["id", "-id"] = "-id",
    old: bool = False,
    new: bool = False,
    change_type: list[Literal["add", "update", "delete"]] | None = None,
    user: list[Annotated[str, Field(min_length=1, max_length=100)]] | None = None,
) -> dict[str, Any]:
    """List the transaction history for one object."""

    params: dict[str, Any] = {
        "page": page,
        "pagesize": pagesize,
        "sort": sort,
        "old": str(old).lower(),
        "new": str(new).lower(),
    }
    if change_type:
        params["change_type"] = ",".join(change_type)
    if user:
        params["user"] = ",".join(user)
    class_name = CLASS_NAMES[object_type]
    payload = await client(ctx).get_list(
        f"/api/transactions/history/objects/{class_name}/{quote(handle, safe='')}",
        params=params,
    )
    return {
        "object_type": object_type,
        "handle": handle,
        **pagination(page, pagesize, payload),
    }


async def gramps_get_tree_stats(ctx: Context) -> dict[str, Any]:
    """Get object counts and version information for the active tree."""

    metadata = await client(ctx).get_json(
        "/api/metadata/", params={"surnames": "false"}
    )
    return {
        "database": metadata.get("database"),
        "object_counts": metadata.get("object_counts"),
        "gramps_version": (metadata.get("gramps") or {}).get("version"),
        "api_version": (metadata.get("gramps_webapi") or {}).get("version"),
        "default_person": metadata.get("default_person"),
    }


async def gramps_get_types(
    ctx: Context,
    scope: Literal["all", "default", "custom"] = "all",
    datatype: Annotated[
        str | None,
        Field(
            min_length=1,
            max_length=64,
            pattern=r"^[a-z_]+$",
            description="A type collection such as event_types or place_types.",
        ),
    ] = None,
    include_map: bool = False,
) -> dict[str, Any]:
    """List Gramps' default and custom type vocabularies."""

    if datatype and include_map and scope in {"all", "default"}:
        payload = await client(ctx).get_json(
            f"/api/types/default/{datatype}/map"
        )
        return {"scope": "default", "datatype": datatype, "map": payload}
    if datatype:
        if scope == "all":
            payload = await client(ctx).get_json("/api/types/")
            if not isinstance(payload, dict):
                return {"scope": scope, "datatype": datatype, "types": payload}
            return {
                "datatype": datatype,
                "default": (payload.get("default") or {}).get(datatype),
                "custom": (payload.get("custom") or {}).get(datatype),
            }
        payload = await client(ctx).get_json(f"/api/types/{scope}/{datatype}")
        return {"scope": scope, "datatype": datatype, "types": payload}
    if scope == "default":
        return {"scope": scope, "types": await client(ctx).get_json("/api/types/default/")}
    if scope == "custom":
        return {"scope": scope, "types": await client(ctx).get_json("/api/types/custom/")}
    return await client(ctx).get_json("/api/types/")


async def gramps_list_reports(
    ctx: Context,
    include_help: bool = False,
) -> dict[str, Any]:
    """List available Gramps reports and their option schemas."""

    payload = await client(ctx).get_json(
        "/api/reports/",
        params={"include_help": str(include_help).lower()},
    )
    return {"reports": payload}


async def gramps_generate_report(
    ctx: Context,
    report_id: Annotated[
        str,
        Field(
            min_length=1,
            max_length=80,
            pattern=r"^[a-z0-9_]+$",
            description="Report ID from gramps_list_reports, e.g. ancestor_report.",
        ),
    ],
    output_format: Literal["txt", "html", "tex", "pdf", "odt", "rtf", "ps"] = "txt",
    person_gramps_id: GrampsId | None = None,
    generations: Annotated[int | None, Field(ge=1, le=20)] = None,
    options: Annotated[
        dict[str, Any] | None,
        Field(
            description=(
                "Additional report options from options_help. Do not set 'of'; "
                "the server chooses the output file."
            )
        ),
    ] = None,
    background: Annotated[
        bool,
        Field(description="Start a background report task instead of waiting."),
    ] = False,
) -> dict[str, Any]:
    """Generate a Gramps report and return its content.

    Text formats are returned as UTF-8. Binary formats are base64-encoded.
    Reports are capped at 5 MiB. Use gramps_list_reports to discover IDs and
    options.
    """

    report_options = build_report_options(
        report_id,
        output_format,
        person_gramps_id,
        generations,
        options,
    )
    return await generate_report(
        ctx,
        report_id,
        output_format,
        report_options,
        background,
    )


async def gramps_get_dna_matches(
    ctx: Context,
    handle: Handle,
    raw: bool = False,
) -> dict[str, Any]:
    """Get DNA matches and segments for a person."""

    payload = await client(ctx).get_json(
        f"/api/people/{quote(handle, safe='')}/dna/matches",
        params={"raw": str(raw).lower()},
    )
    return {"handle": handle, "matches": payload}


async def gramps_get_living(
    ctx: Context,
    handle: Handle,
    include_dates: bool = False,
) -> dict[str, Any]:
    """Estimate whether a person is living, optionally with date ranges."""

    suffix = "/dates" if include_dates else ""
    payload = await client(ctx).get_json(
        f"/api/living/{quote(handle, safe='')}{suffix}"
    )
    return {"handle": handle, "result": payload}


def _collaboration_capabilities(
    runtime: Any, identity_mode: str
) -> dict[str, Any]:
    """Describe the effective review-sharing backend without opening it."""

    configured = str(
        getattr(runtime, "collaboration_backend", "auto") or "auto"
    )
    if identity_mode == "per-user":
        effective = "file" if configured == "file" else "sqlite"
    elif identity_mode == "service":
        effective = "sqlite" if configured == "sqlite" else "file"
    else:
        effective = "file"
    return {
        "configured_backend": configured,
        "backend": effective,
        "shared": effective == "sqlite",
        "bootstrap_owner_configured": bool(
            getattr(runtime, "collaboration_bootstrap_owner", None)
        ),
    }


def _journal_capabilities(ctx: Context) -> dict[str, Any]:
    """Return journal health/configuration for the capabilities tool."""

    from .tenancy import journal_store

    runtime = settings(ctx)
    store = journal_store(ctx)
    from .shared import identity_mode

    directory = (
        runtime.journal_dir
        if identity_mode(ctx) == "local"
        else getattr(store, "root", runtime.journal_dir)
    )
    status: dict[str, Any] = {
        "enabled": runtime.write_journal,
        "directory": str(directory),
        "exists": Path(directory).is_dir(),
        "snapshot_mode": runtime.journal_snapshot_mode,
        "capture_transactions": runtime.journal_capture_transactions,
        "retention_days": runtime.journal_retention_days,
        "idempotency_days": runtime.journal_idempotency_days,
        "max_batches": runtime.journal_max_batches,
        "max_operations": runtime.journal_max_operations,
        "auto_backup": runtime.write_auto_backup,
        "auto_backup_best_effort": runtime.write_auto_backup_best_effort,
        "auto_backup_timeout": runtime.write_auto_backup_timeout,
        "batches": 0,
        "protected": 0,
        "by_status": {},
        "skipped": [],
    }
    try:
        batches, skipped = store.list_batches(
            limit=runtime.journal_max_batches
        )
    except Exception as exc:
        status["error"] = f"{type(exc).__name__}: {exc}"
        return status
    counts: dict[str, int] = {}
    protected = 0
    for batch in batches:
        counts[batch.status] = counts.get(batch.status, 0) + 1
        if batch.is_protected:
            protected += 1
    status["batches"] = len(batches)
    status["protected"] = protected
    status["by_status"] = dict(sorted(counts.items()))
    status["skipped"] = skipped
    return status


async def gramps_get_capabilities(ctx: Context) -> dict[str, Any]:
    """Report server version, enabled toolsets, and write/admin gates."""

    lifespan_context = ctx.request_context.lifespan_context
    config = lifespan_context.get("server_config", {})
    runtime = settings(ctx)
    paths = tenant_paths(ctx)
    telemetry = lifespan_context.get("telemetry")
    toolsets = set(config.get("toolsets", []))
    effective_mode = identity_mode(ctx)
    multi_user = effective_mode != "local"
    identity_cfg = lifespan_context.get("identity_config")
    if not isinstance(identity_cfg, IdentityConfig):
        identity_cfg = None
    if multi_user:
        tenant_ctx = tenant(ctx)
        effective_tree = tenant_ctx.tenant_id.tree_id
        service_principal = (
            identity_cfg.service_principal
            if identity_cfg is not None
            else tenant_ctx.principal.service_principal
        )
    else:
        effective_tree = (
            identity_cfg.tree_id if identity_cfg is not None else None
        ) or runtime.semantic_tree_id
        service_principal = None
    pool_max = (
        identity_cfg.client_pool_max
        if identity_cfg is not None
        else runtime.client_pool_max
    )
    pool_idle_ttl = (
        identity_cfg.client_pool_idle_ttl
        if identity_cfg is not None
        else runtime.client_pool_idle_ttl
    )
    monitor_toolset = "all" in toolsets or "monitor" in toolsets
    supervisor = lifespan_context.get("monitor_supervisor")
    supervisor_status = (
        supervisor.status()
        if supervisor is not None and hasattr(supervisor, "status")
        else {
            "enabled": False,
            "healthy": False,
            "active_monitors": 0,
            "max_monitors": 0,
        }
    )
    if multi_user:
        monitor_enabled = bool(
            monitor_toolset
            and supervisor_status.get("enabled")
            and supervisor_status.get("healthy")
        )
    else:
        monitor_enabled = monitor_toolset
    privacy = lifespan_context.get("privacy")
    if not isinstance(privacy, ServerPrivacy):
        privacy = ServerPrivacy.from_settings(runtime)
    return {
        "server_version": __version__,
        "writes_enabled": bool(config.get("writes_enabled")),
        "admin_enabled": bool(config.get("admin_enabled")),
        "toolsets": config.get("toolsets", []),
        "client_profile": config.get("client_profile"),
        "toolset_source": config.get("toolset_source"),
        "base_toolsets": config.get("base_toolsets", []),
        "tool_counts": config.get(
            "tool_counts", {"enabled": 0, "total": 0, "by_safety": {}}
        ),
        "local_write_tools": config.get("local_write_tools", []),
        "available_toolsets": config.get(
            "available_toolsets", sorted(KNOWN_TOOLSETS)
        ),
        "available_client_profiles": config.get(
            "available_client_profiles", list(available_client_profiles())
        ),
        "discovery": config.get(
            "discovery",
            {
                "tools": sorted(DISCOVERY_TOOL_NAMES),
                "always_enabled": True,
                "catalog_available": False,
            },
        ),
        "catalog_available": bool(config.get("catalog_available")),
        "catalog_error": config.get("catalog_error"),
        "catalog_stale": config.get("catalog_stale"),
        "catalog_staleness": config.get("catalog_staleness"),
        "profile": runtime.profile_name,
        "available_profiles": list(runtime.available_profiles),
        "cache": await client(ctx).cache_stats(),
        "telemetry": {
            "enabled": bool(getattr(telemetry, "enabled", False)),
            "service_name": runtime.otel_service_name,
        },
        "http_auth": {
            "mode": runtime.http_auth_mode,
            "required_scopes": list(runtime.http_required_scopes),
        },
        "identity": {
            "mode": effective_mode,
            "service_principal": service_principal,
            "tree_id": effective_tree,
            "principal": {
                "issuer": principal(ctx).user_id.issuer,
                "subject": principal(ctx).user_id.subject,
                "auth_method": principal(ctx).auth_method,
                "service": principal(ctx).service,
            },
            "client_pool": {
                "max_clients": pool_max,
                "idle_ttl": pool_idle_ttl,
            },
        },
        "abuse": config.get("abuse", {"enabled": False}),
        "api_compatibility": version_summary(),
        "review": {
            "directory": str(paths.review_dir),
            "actor": runtime.review_actor,
        },
        "collaboration": _collaboration_capabilities(
            runtime, effective_mode
        ),
        "diff": {
            "directory": str(paths.diff_dir),
            "max_records": runtime.diff_max_records,
            "max_changes": runtime.diff_max_changes,
            "max_apply_changes": runtime.diff_max_apply_changes,
            "allow_deletions": runtime.diff_allow_deletions,
            "allowed_profiles": list(runtime.diff_allowed_profiles),
        },
        "write_journal": _journal_capabilities(ctx),
        "monitoring": {
            "enabled": monitor_enabled,
            "background_polling": bool(
                monitor_enabled and runtime.monitor_poll_interval > 0
            ),
            "poll_interval": runtime.monitor_poll_interval,
            "subscriptions": monitor_enabled,
            "webhooks": monitor_enabled,
            "supervisor": supervisor_status,
            "disabled_reason": (
                (
                    "the monitor toolset is not selected"
                    if not monitor_toolset
                    else "multi-user background monitoring is disabled; set "
                    "GRAMPS_MCP_MONITOR_SUPERVISOR_ENABLED=true"
                    if not supervisor_status.get("enabled")
                    else "the multi-user monitor supervisor is not healthy"
                )
                if multi_user and not monitor_enabled
                else None
            ),
            "push": {
                "subscriptions_listen": True,
                "legacy_resource_subscribe": False,
            },
        },
        "privacy": privacy.describe(),
    }


READ_TOOL_TITLES = {
    "gramps_search": "Search the family tree",
    "gramps_list": "List Gramps objects",
    "gramps_get": "Get a Gramps object",
    "gramps_get_many": "Get many Gramps objects",
    "gramps_get_relationship": "Find a relationship",
    "gramps_get_relationship_paths": "Find relationship paths",
    "gramps_get_person_timeline": "Get a person's timeline",
    "gramps_get_family_timeline": "Get a family timeline",
    "gramps_get_event_span": "Get time between events",
    "gramps_get_ancestors": "List ancestors",
    "gramps_get_descendants": "List descendants",
    "gramps_get_common_ancestors": "Find shared ancestors",
    "gramps_query": "Run a structured query",
    "gramps_query_people": "Run a structured people query",
    "gramps_filter": "Filter Gramps objects",
    "gramps_get_recent_changes": "Get recent changes",
    "gramps_get_object_history": "Get an object's history",
    "gramps_get_tree_stats": "Get tree statistics",
    "gramps_get_types": "List Gramps types",
    "gramps_list_reports": "List Gramps reports",
    "gramps_generate_report": "Generate a Gramps report",
    "gramps_get_dna_matches": "Get DNA matches",
    "gramps_get_living": "Estimate living status",
}
READ_TOOL_TITLES.update(CSV_READ_TITLES)
READ_TOOL_TITLES.update(EXTRA_READ_TITLES)
READ_TOOL_TITLES.update(QUALITY_TITLES)
READ_TOOL_TITLES.update(MERGE_READ_TITLES)
READ_TOOL_TITLES.update(EVIDENCE_TITLES)
READ_TOOL_TITLES.update(PRIVACY_TITLES)
READ_TOOL_TITLES.update(RESEARCH_ASSISTANT_TITLES)
READ_TOOL_TITLES.update(DIFF_TITLES)
READ_TOOL_TITLES["gramps_get_capabilities"] = "Get server capabilities"

READ_TOOLS = [
    gramps_search,
    gramps_list,
    gramps_get,
    gramps_get_many,
    gramps_get_relationship,
    gramps_get_relationship_paths,
    gramps_get_person_timeline,
    gramps_get_family_timeline,
    gramps_get_event_span,
    gramps_get_ancestors,
    gramps_get_descendants,
    gramps_get_common_ancestors,
    gramps_query,
    gramps_query_people,
    gramps_filter,
    gramps_get_recent_changes,
    gramps_get_object_history,
    gramps_get_tree_stats,
    gramps_get_types,
    gramps_list_reports,
    gramps_generate_report,
    gramps_get_dna_matches,
    gramps_get_living,
    gramps_get_capabilities,
]
READ_TOOLS.extend(CSV_READ_TOOLS)
READ_TOOLS.extend(EXTRA_READ_TOOLS)
READ_TOOLS.extend(QUALITY_TOOLS)
READ_TOOLS.extend(MERGE_READ_TOOLS)
READ_TOOLS.extend(EVIDENCE_TOOLS)
READ_TOOLS.extend(SEMANTIC_TOOLS)
READ_TOOLS.extend(PRIVACY_TOOLS)
READ_TOOLS.extend(RESEARCH_ASSISTANT_TOOLS)
READ_TOOLS.extend(RESEARCH_FEEDBACK_TOOLS)
READ_TOOLS.extend(DIFF_READ_TOOLS)
READ_TOOL_TITLES.update(SEMANTIC_TITLES)
READ_TOOL_TITLES.update(RESEARCH_FEEDBACK_TITLES)


def _read_tool_annotations(name: str):
    return (
        LOCAL_INDEX
        if name in {"gramps_semantic_index", "gramps_record_match_feedback"}
        else READ_ONLY
    )


def register_read_tools(mcp: MCPServer) -> None:
    for func in READ_TOOLS:
        mcp.tool(
            name=func.__name__,
            title=READ_TOOL_TITLES[func.__name__],
            description=compose_description(
                func.__name__, func.__doc__
            ),
            annotations=_read_tool_annotations(func.__name__),
        )(tool_errors(privacy_guard(func)))


def _build_instructions(
    *,
    selection: ToolSelection,
    toolsets: frozenset[str],
    writes: bool,
    admin: bool,
    catalog: ToolCatalog,
    privacy: ServerPrivacy | None = None,
) -> str:
    """Build client instructions from the active profile and tool surface."""

    if catalog.available:
        enabled_names = {
            name for name, tool in catalog.tools.items() if tool.enabled
        }
    else:
        enabled_names = set(DISCOVERY_TOOL_NAMES) | set(ESSENTIAL_TOOL_NAMES)
    profile_label = selection.profile_name or "explicit toolsets"
    parts = [
        "Use these tools to answer questions about the user's Gramps family "
        f"tree. Active client profile: {profile_label}. Active toolsets: "
        f"{', '.join(sorted(toolsets)) or '(none)'}. Only tools registered by "
        "this server can be called; never invent tool names.",
        "Start with gramps_search or gramps_list to find opaque object "
        "handles, then pass those handles to gramps_get, relationship, or "
        "timeline tools. Never invent handles. Results are paginated; use "
        "page and pagesize to continue.",
        "Always use gramps_find_tools to discover enabled and disabled tools, "
        "gramps_describe_tool for parameters and enable hints, and "
        "gramps://tool-guide for the active surface, safety rules, and "
        "recipes.",
    ]
    if "gramps_get_person_briefing" in enabled_names:
        parts.append(
            "For cited research, use gramps_get_person_briefing, "
            "gramps_get_person_evidence, and gramps_get_proof_summary; every "
            "factual statement must cite returned citation/source handles or "
            "narrative markers."
        )
    if "gramps_poll_changes" in enabled_names:
        parts.append(
            "For tree changes, use gramps_poll_changes for stateless polling "
            "or create a local subscription and read "
            "gramps://changes/{subscription_id} for stored events. "
            "Subscription management changes local state only."
        )
    write_surface = writes and any(
        is_write_tool(name) for name in enabled_names
    )
    if write_surface:
        parts.append(
            "Write tools are registered and require a Gramps user with write "
            "permissions. Prefer dry_run previews and explicit confirmation."
        )
    else:
        parts.append(
            "This server is read-only: write tools are not registered. Use "
            "gramps_find_tools to see how to enable them."
        )
    admin_surface = admin and any(
        name in ADMIN_TOOL_NAMES for name in enabled_names
    )
    if admin_surface:
        parts.append(
            "Administrative tools are registered and require "
            "GRAMPS_MCP_ENABLE_ADMIN=true plus a privileged Gramps user."
        )
    if privacy is not None:
        if privacy.mode == "off":
            parts.append(
                "Server-wide privacy mode is off; per-call privacy policies "
                "retain their existing behavior."
            )
        else:
            parts.append(
                f"Server-wide privacy mode is {privacy.mode} with policy "
                f"{privacy.policy.model_dump()}. Guarded responses include a "
                "privacy block; warn mode is observation-only and is not a "
                "security boundary."
            )
    return " ".join(parts)


class _PrivacyRegistrationProxy:
    """Wrap read-tool registration without editing the registering module.

    Some read tools are registered by modules that must remain untouched by
    the privacy integration.  The registering module hands us an already
    wrapped ``audit_tool(tool_errors(func))``; rebuild the chain as
    ``tool_errors(privacy_guard(audit_tool(func)))`` so the guard is inside
    telemetry/error handling and outside the audit wrapper.  Write/admin
    tools are passed through exactly as registered.
    """

    def __init__(self, mcp: MCPServer):
        self._mcp = mcp

    def tool(self, *args: Any, **kwargs: Any) -> Any:
        decorator = self._mcp.tool(*args, **kwargs)

        def wrap(func: Any) -> Any:
            from .privacy_mode import TOOL_STRATEGIES

            if func.__name__ in TOOL_STRATEGIES:
                raw = func
                while hasattr(raw, "__wrapped__"):
                    raw = raw.__wrapped__
                return decorator(
                    tool_errors(privacy_guard(audit_tool(raw)))
                )
            return decorator(func)

        return wrap

    def __getattr__(self, name: str) -> Any:
        return getattr(self._mcp, name)


class _AbuseProtectedMCPServer(MCPServer):
    """MCPServer that installs the pre-auth HTTP IP limiter.

    The SDK wraps its HTTP endpoints in ``RequireAuthMiddleware`` outside
    ``ServerMiddleware``.  Adding an app-level ASGI middleware here ensures
    missing/invalid-token requests still consume IP capacity before the 401.
    """

    _abuse_policy: AbusePolicy | None = None

    def _install_abuse(
        self,
        app: Any,
        paths: tuple[str, ...],
        max_body_size: int,
    ) -> Any:
        policy = self._abuse_policy
        if policy is not None and policy.enabled:
            app.add_middleware(
                IPAbuseASGIMiddleware,
                policy=policy,
                paths=paths,
                max_body_size=max_body_size,
            )
        return app

    def streamable_http_app(self, *args: Any, **kwargs: Any) -> Any:
        path = kwargs.get("streamable_http_path", "/mcp")
        max_body_size = kwargs.get(
            "max_request_body_size", DEFAULT_MAX_REQUEST_BODY_SIZE
        )
        app = super().streamable_http_app(*args, **kwargs)
        return self._install_abuse(app, (path,), max_body_size)

    def sse_app(self, *args: Any, **kwargs: Any) -> Any:
        sse_path = kwargs.get("sse_path", "/sse")
        message_path = kwargs.get("message_path", "/messages/")
        max_body_size = kwargs.get(
            "max_request_body_size", DEFAULT_MAX_REQUEST_BODY_SIZE
        )
        app = super().sse_app(*args, **kwargs)
        return self._install_abuse(
            app, (sse_path, message_path), max_body_size
        )


def _initialize_first_run_directories() -> None:
    """Best-effort local directory setup for the serving entrypoint.

    The UV/MCPB launcher invokes ``gramps-mcp`` through :func:`main`, which
    passes ``first_run=True``.  Failures are warnings: read-only tools can
    still start, and ``gramps-mcp-doctor --first-run`` provides the detailed
    redacted report.
    """

    try:
        from .config import identity_config
        from .first_run import build_first_run_report, redact_secrets

        if identity_config().mode != "local":
            return
        report = build_first_run_report(
            create=True,
            probe=False,
            include_uv=False,
        )
        if report["ok"]:
            return
        failed = [
            name
            for name, item in report["directories"].items()
            if not item["ok"]
        ]
        print(
            "warning: first-run directory initialization incomplete "
            f"({', '.join(failed)}); run gramps-mcp-doctor --first-run",
            file=sys.stderr,
        )
    except Exception as exc:
        try:
            detail = redact_secrets(f"{type(exc).__name__}: {exc}")
        except Exception:
            detail = type(exc).__name__
        print(
            "warning: first-run directory initialization failed "
            f"({detail}); run gramps-mcp-doctor --first-run",
            file=sys.stderr,
        )


def build_server(
    enable_writes: bool | None = None,
    *,
    enable_admin: bool | None = None,
    toolsets: frozenset[str] | None = None,
    client_profile: str | None = None,
    http_token: str | None = None,
    http_issuer_url: str | None = None,
    http_resource_url: str | None = None,
    transport: str | None = None,
    identity: IdentityConfig | None = None,
    credential_provider: Any = None,
    credential_store: Any = None,
    token_sink: Any = None,
    serving: bool = True,
    state: dict[str, Any] | None = None,
    monitor_supervisor_enabled: bool | None = None,
    first_run: bool = False,
) -> MCPServer:
    """Build a server with a client profile, toolsets, and write/admin gates.

    ``serving=False`` is for non-serving consumers such as doctor/tool-docs:
    per-user configuration still requires subject-capable auth, but an
    explicit transport is not required.

    ``first_run=True`` is used by the console entrypoint to create the local
    private directory set before serving.
    """

    if first_run:
        _initialize_first_run_directories()

    from .config import admin_enabled as configured_admin
    from .config import configured_toolsets, http_auth_config

    writes = enable_writes if enable_writes is not None else writes_enabled()
    admin = enable_admin if enable_admin is not None else configured_admin()
    # Load the env file before resolving the profile/toolset precedence.
    configured_toolsets()
    selection = resolve_tool_selection(
        toolsets=toolsets,
        client_profile=client_profile,
        writes_enabled=writes,
        admin_enabled=admin,
    )
    selected_toolsets = selection.toolsets
    auth_config = http_auth_config()
    privacy = ServerPrivacy.from_env()
    if http_token is not None:
        auth_config = replace(auth_config, token=http_token or None)
    if http_issuer_url:
        auth_config = replace(auth_config, issuer_url=http_issuer_url)
        if auth_config.jwt_enabled and not (
            os.environ.get("GRAMPS_MCP_HTTP_OIDC_DISCOVERY_URL") or ""
        ).strip():
            auth_config = replace(auth_config, oidc_discovery_url=None)
    if http_resource_url:
        auth_config = replace(auth_config, resource_url=http_resource_url)
        if auth_config.jwt_enabled and not (
            os.environ.get("GRAMPS_MCP_HTTP_JWT_AUDIENCE") or ""
        ).strip():
            auth_config = replace(auth_config, jwt_audience=None)
    identity_cfg = identity or identity_config()
    validate_identity_config(
        identity_cfg,
        auth_config,
        transport=(
            transport
            if transport is not None
            else os.environ.get("GRAMPS_MCP_TRANSPORT")
        ),
        require_transport=serving,
    )
    abuse_policy = build_abuse_policy(
        abuse_config(), identity_mode=identity_cfg.mode
    )
    monitor_requested = (
        "all" in selected_toolsets or "monitor" in selected_toolsets
    )
    if identity_cfg.mode != "local" and monitor_requested:
        # Avoid loading full Settings (which requires Gramps credentials and
        # derives identity mode from the environment) for non-serving
        # consumers and callers that supplied an explicit identity.
        supervisor_enabled = (
            configured_monitor_supervisor_enabled()
            if monitor_supervisor_enabled is None
            else bool(monitor_supervisor_enabled)
        )
        if not supervisor_enabled:
            raise ValueError(
                "multi-user identity mode requires "
                "GRAMPS_MCP_MONITOR_SUPERVISOR_ENABLED=true for the monitor "
                "toolset; remove 'monitor' (or 'all') from the selected "
                "toolsets or enable the WS2b supervisor"
            )
    extra_write_names = frozenset(
        EXTRA_WRITE_TOOL_NAMES
        | WORKFLOW_TOOL_NAMES
        | MERGE_WRITE_TOOL_NAMES
        | DIFF_WRITE_TOOL_NAMES
        | JOURNAL_WRITE_TOOL_NAMES
    )
    catalog = build_catalog(
        toolsets=selected_toolsets,
        writes_enabled=writes,
        admin_enabled=admin,
        extra_write_names=extra_write_names,
    )

    auth_settings = None
    token_verifier = None
    if auth_config.enabled:
        from .http_auth import build_http_auth

        auth_settings, token_verifier = build_http_auth(auth_config)

    subscription_bus = TenantSubscriptionBus(mode=identity_cfg.mode)
    runtime_state: dict[str, Any] = (
        state if state is not None else {}
    )
    runtime_state.update(
        {
            "identity_mode": identity_cfg.mode,
            "identity_config": identity_cfg,
            "abuse_policy": abuse_policy,
        }
    )
    identity_middleware = IdentityMiddleware(runtime_state)
    # Outermost-first: IP limits (including unauthenticated initialize),
    # then identity resolution, then per-principal limits.
    ip_abuse_middleware = IPAbuseMiddleware(abuse_policy)
    principal_abuse_middleware = PrincipalAbuseMiddleware(abuse_policy)
    server = _AbuseProtectedMCPServer(
        name="gramps",
        title="Gramps Web",
        description="Read, query, analyze, and optionally edit a Gramps Web tree.",
        instructions=_build_instructions(
            selection=selection,
            toolsets=selected_toolsets,
            writes=writes,
            admin=admin,
            catalog=catalog,
            privacy=privacy,
        ),
        version=__version__,
        lifespan=_make_lifespan(
            writes,
            admin,
            selected_toolsets,
            token_verifier,
            subscription_bus,
            runtime_state,
            selection=selection,
            catalog=catalog,
            identity=identity_cfg,
            credential_provider=credential_provider,
            credential_store=credential_store,
            token_sink=token_sink,
            transport=transport,
            abuse=abuse_policy,
            monitor_supervisor_enabled=monitor_supervisor_enabled,
        ),
        auth=auth_settings,
        token_verifier=token_verifier,
        subscriptions=subscription_bus,
        middleware=[
            ip_abuse_middleware,
            identity_middleware,
            principal_abuse_middleware,
        ],
    )
    server._abuse_policy = abuse_policy

    def enabled(name: str) -> bool:
        return tool_enabled(
            name,
            toolsets=selected_toolsets,
            writes_enabled=writes,
            admin_enabled=admin,
            extra_write_names=extra_write_names,
        )

    register_discovery_tools(server, catalog=catalog)
    for func in READ_TOOLS:
        if enabled(func.__name__):
            server.tool(
                name=func.__name__,
                title=READ_TOOL_TITLES[func.__name__],
                description=compose_description(
                    func.__name__, func.__doc__
                ),
                annotations=_read_tool_annotations(func.__name__),
            )(tool_errors(privacy_guard(func)))
    register_resources(
        server,
        toolsets=selected_toolsets,
        state=runtime_state,
        writes=writes,
        admin=admin,
        extra_write_names=extra_write_names,
        catalog=catalog,
        client_profile=selection.profile_name,
        toolset_source=selection.source,
        base_toolsets=selection.base_toolsets,
    )
    register_review_tools(
        server,
        toolsets=selected_toolsets,
        writes_enabled=writes,
        admin_enabled=admin,
    )
    register_collaboration_tools(
        server,
        toolsets=selected_toolsets,
        writes_enabled=writes,
        admin_enabled=admin,
    )
    register_audit_tools(
        server,
        toolsets=selected_toolsets,
        admin_enabled=admin,
    )
    register_diff_tools(
        server,
        toolsets=selected_toolsets,
        writes_enabled=writes,
        admin_enabled=admin,
        include_read=False,
    )
    register_monitor_tools(
        server,
        toolsets=selected_toolsets,
        writes_enabled=writes,
        admin_enabled=admin,
        availability=monitoring_enabled,
    )
    if writes:
        register_write_tools(
            server,
            toolsets=selected_toolsets,
            admin_enabled=admin,
            extra_write_names=extra_write_names,
        )
        register_extra_write_tools(
            server,
            include_admin=admin,
            toolsets=selected_toolsets,
            extra_write_names=extra_write_names,
        )
        register_merge_write_tools(
            server,
            toolsets=selected_toolsets,
            admin_enabled=admin,
            extra_write_names=extra_write_names,
        )
        register_workflow_tools(
            server,
            toolsets=selected_toolsets,
            admin_enabled=admin,
            extra_write_names=extra_write_names,
        )
    journal_toolsets = (
        selected_toolsets
        if "all" in selected_toolsets
        else frozenset({"writes"})
        if "writes" in selected_toolsets
        else frozenset()
    )
    register_write_safety_tools(
        cast(Any, _PrivacyRegistrationProxy(server)),
        toolsets=journal_toolsets,
        writes_enabled=writes,
        admin_enabled=admin,
    )

    @server.custom_route("/", ["GET"], include_in_schema=False)
    async def root(_request: Any) -> JSONResponse:
        tools = await server.list_tools()
        return JSONResponse(
            {
                "service": "Gramps MCP Server",
                "version": __version__,
                "mcp_endpoint": "/mcp",
                "tools": len(tools),
                "writes_enabled": writes,
                "admin_enabled": admin,
                "toolsets": sorted(selected_toolsets),
                "client_profile": selection.profile_name,
                "toolset_source": selection.source,
            }
        )

    @server.custom_route("/health", ["GET"], include_in_schema=False)
    async def health(_request: Any) -> JSONResponse:
        return JSONResponse({"status": "healthy", "version": __version__})

    @server.custom_route("/ready", ["GET"], include_in_schema=False)
    async def ready(_request: Any) -> JSONResponse:
        try:
            runtime = load_settings()
            probe = GrampsClient(runtime)
            try:
                metadata = await probe.get_json(
                    "/api/metadata/", params={"surnames": "false"}
                )
            finally:
                await probe.aclose()
        except Exception as exc:
            return JSONResponse(
                {
                    "status": "not_ready",
                    "error": f"{type(exc).__name__}: {exc}",
                },
                status_code=503,
            )
        return JSONResponse(
            {
                "status": "ready",
                "api_version": (metadata.get("gramps_webapi") or {}).get(
                    "version"
                ),
            }
        )

    return server


def _non_serving_import() -> bool:
    return os.environ.get(
        "GRAMPS_MCP_NON_SERVING", ""
    ).strip().lower() in {"1", "true", "yes", "on"}


# External launchers import this object.  It is a serving build by default,
# so per-user mode without an explicit HTTP transport fails at import.  The
# doctor/tool-docs import path sets GRAMPS_MCP_NON_SERVING for this line only.
mcp = build_server(serving=not _non_serving_import())


def main() -> None:
    parser = argparse.ArgumentParser(description="Gramps Web MCP server")
    parser.add_argument(
        "transport_arg",
        nargs="?",
        choices=["stdio", "streamable-http", "sse"],
        help="Transport to use (default: stdio).",
    )
    parser.add_argument(
        "--transport",
        choices=["stdio", "streamable-http", "sse"],
        help="Transport to use; overrides the positional argument.",
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("GRAMPS_MCP_HOST", "127.0.0.1"),
        help="HTTP bind address (default: 127.0.0.1).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("GRAMPS_MCP_PORT", "8000")),
        help="HTTP port (default: 8000).",
    )
    parser.add_argument(
        "--profile",
        metavar="NAME",
        help="Named connection profile from the profiles file.",
    )
    parser.add_argument(
        "--list-profiles",
        action="store_true",
        help="List configured connection profiles and exit.",
    )
    parser.add_argument(
        "--client-profile",
        metavar="NAME",
        help=(
            "Tool-surface profile: generic, claude-desktop, claude-code, "
            "hermes, or legacy."
        ),
    )
    parser.add_argument(
        "--list-client-profiles",
        action="store_true",
        help="List tool-surface profiles and exit.",
    )
    args = parser.parse_args()

    if args.list_client_profiles:
        from .client_profiles import profile_matrix

        print("Client profiles (tool surface; not connection profiles):")
        for item in profile_matrix():
            counts = item["counts"]
            print(
                f"  {item['name']}: base={','.join(item['base_toolsets'])} "
                f"read_only={counts['read_only']} writes={counts['writes']} "
                f"admin={counts['admin']}"
            )
        return

    if args.client_profile:
        from .client_profiles import get_client_profile

        try:
            get_client_profile(args.client_profile)
        except ValueError as exc:
            parser.error(str(exc))

    if args.list_profiles:
        from .profiles import load_profile_registry

        try:
            registry = load_profile_registry()
        except ValueError as exc:
            parser.exit(1, f"error: {exc}\n")
        print(f"Profile file: {registry.source}")
        if not (registry.source and registry.source.is_file()):
            print("  (not found)")
        if registry.permission_warning:
            print(f"Warning: {registry.permission_warning}")
        print(f"Default profile: {registry.default or '(none)'}")
        print("Available profiles:")
        for name in registry.names:
            print(f"  {name}")
        return

    if args.profile:
        from .profiles import load_profile_registry

        try:
            registry = load_profile_registry()
        except ValueError as exc:
            parser.exit(1, f"error: {exc}\n")
        if registry.get(args.profile) is None:
            available = ", ".join(registry.names) or "(none)"
            parser.error(
                f"unknown profile {args.profile!r}; "
                f"available profiles: {available}"
            )
        os.environ["GRAMPS_MCP_PROFILE"] = args.profile

    logging.basicConfig(
        level=os.environ.get("GRAMPS_MCP_LOG_LEVEL", "WARNING").upper(),
        stream=sys.stderr,
        format="%(levelname)s %(name)s: %(message)s",
    )
    transport = (
        args.transport
        or args.transport_arg
        or os.environ.get("GRAMPS_MCP_TRANSPORT", "stdio")
    )
    # Build after parsing CLI args so --client-profile and --profile affect
    # the served surface. The import-time ``mcp`` global remains available
    # for compatibility with existing launchers.
    server = build_server(
        client_profile=args.client_profile,
        transport=transport,
        serving=True,
        first_run=True,
    )
    if transport == "stdio":
        server.run(transport="stdio")
    elif transport == "streamable-http":
        server.run(
            transport="streamable-http",
            host=args.host,
            port=args.port,
            stateless_http=True,
            json_response=True,
        )
    else:
        server.run(transport="sse", host=args.host, port=args.port)


if __name__ == "__main__":
    main()
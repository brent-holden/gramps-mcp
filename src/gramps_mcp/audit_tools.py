"""Authorized, bounded audit-log search and export (WS8).

``audit:read`` is a collaboration-store permission derived from WS7 roles,
not an OAuth scope.  Tenant owners may read every user's audit log within
their tenant; reviewers may read only their own.  Local mode has no role
store, so it uses the single local principal gated by
``GRAMPS_MCP_ENABLE_ADMIN`` and can read only the configured local audit log.

Results are always bounded and redacted.  Raw payloads, credentials, tokens,
and unknown additive event fields are never returned.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from .audit import iter_audit_events_reverse, redact_audit_event
from .collaboration import AuditAccess, audit_access
from .collaboration_store import CollaborationError
from .identity import confine_tenant_path
from .shared import (
    READ_ONLY,
    identity_mode,
    principal as current_principal,
    settings as current_settings,
    tenant as current_tenant,
    tenant_paths,
    tool_errors,
)
from .tenancy import audit_log_path, tenant_label
from .tool_catalog import compose_description
from .toolsets import tool_enabled

MAX_AUDIT_FILES = 100
MAX_SEARCH_LIMIT = 500
MAX_EXPORT_LIMIT = 1000
MAX_EXPORT_BYTES = 1024 * 1024
MAX_SCAN_LINES = 20_000
MAX_SCAN_BYTES = 8 * 1024 * 1024
MAX_TOTAL_SCAN_LINES = 200_000
MAX_TOTAL_SCAN_BYTES = 32 * 1024 * 1024
_USER_SEGMENT = re.compile(r"^[0-9a-f]{16}$")


def _parse_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _local_audit_path(ctx: Any) -> tuple[Path | None, bool]:
    """Return the configured local audit log and whether auditing is on."""

    runtime = current_settings(ctx)
    configured = getattr(runtime, "audit_log", None)
    if configured is None:
        return None, False
    path = Path(configured).expanduser()
    try:
        confine_tenant_path(path)
    except ValueError as exc:
        raise ToolError("The local audit log path is not confined") from exc
    if path.is_symlink():
        raise ToolError("The local audit log must not be a symlink")
    return path, True


@dataclass(frozen=True, slots=True)
class AuditFilePage:
    """One bounded page of tenant audit logs."""

    paths: tuple[Path, ...]
    total: int
    offset: int
    limit: int
    skipped: int = 0
    unreadable: bool = False
    user_scopes: tuple[str, ...] = ()
    user_not_found: bool = False

    @property
    def has_more(self) -> bool:
        return self.offset + self.limit < self.total

    @property
    def next_offset(self) -> int | None:
        return self.offset + self.limit if self.has_more else None

    @property
    def truncated(self) -> bool:
        return self.has_more or self.skipped > 0 or self.unreadable

    def next_offset_after(self, files_scanned: int) -> int | None:
        """Return the resume cursor for a possibly partial page scan."""

        if files_scanned < len(self.paths):
            return self.offset + max(0, files_scanned)
        return self.next_offset


def _tenant_audit_logs(
    ctx: Any,
    *,
    offset: int = 0,
    limit: int = MAX_AUDIT_FILES,
    user: str | None = None,
) -> AuditFilePage:
    """Enumerate a bounded page of audit logs for the caller's tenant.

    Per-user logs live at ``<tenant-root>/<user-hash>/state/audit.jsonl``.
    Every candidate is checked for a 16-hex user segment, non-symlink
    components, and a resolved location below the tenant root.  The caller
    receives enumeration metadata so a capped page is never silent.
    """

    paths = tenant_paths(ctx)
    own = audit_log_path(ctx)
    if paths.local:
        local_paths = (own,) if own is not None else ()
        return AuditFilePage(
            paths=local_paths,
            total=len(local_paths),
            offset=0,
            limit=1,
            user_scopes=tuple(
                path.parent.parent.name for path in local_paths
            ),
        )
    try:
        confine_tenant_path(paths.root)
    except ValueError as exc:
        raise ToolError("The tenant audit path is not confined") from exc
    tenant_root = paths.root.parent
    if tenant_root.is_symlink():
        raise ToolError("The tenant audit directory must not be a symlink")
    try:
        root_resolved = tenant_root.resolve()
    except OSError as exc:
        raise ToolError("The tenant audit directory is unavailable") from exc

    def safe_candidate(candidate: Path | None) -> Path | None:
        if candidate is None:
            return None
        try:
            if candidate.is_symlink() or not candidate.is_file():
                return None
            resolved = candidate.resolve()
            resolved.relative_to(root_resolved)
        except (OSError, ValueError):
            return None
        return candidate

    if user is not None:
        if not _USER_SEGMENT.fullmatch(user):
            raise ToolError("user must be a 16-character user scope hash")
        candidate = safe_candidate(
            tenant_root / user / "state" / "audit.jsonl"
        )
        selected = (candidate,) if candidate is not None else ()
        return AuditFilePage(
            paths=selected,
            total=len(selected),
            offset=0,
            limit=1,
            user_scopes=(user,) if selected else (),
            user_not_found=not selected,
        )

    candidates: list[Path] = []
    seen: set[Path] = set()
    skipped = 0
    unreadable = False

    def add(candidate: Path | None, *, count_skipped: bool = False) -> None:
        nonlocal skipped
        if candidate is None:
            return
        safe = safe_candidate(candidate)
        if safe is None:
            if count_skipped:
                skipped += 1
            return
        resolved = safe.resolve()
        if resolved in seen:
            return
        seen.add(resolved)
        candidates.append(safe)

    add(own)
    try:
        children = sorted(tenant_root.iterdir(), key=lambda item: item.name)
    except OSError:
        children = []
        unreadable = True
    for child in children:
        try:
            if child.is_symlink():
                if _USER_SEGMENT.fullmatch(child.name):
                    skipped += 1
                continue
            if not child.is_dir():
                continue
        except OSError:
            skipped += 1
            continue
        if not _USER_SEGMENT.fullmatch(child.name):
            continue
        state = child / "state"
        if state.is_symlink():
            skipped += 1
            continue
        candidate = state / "audit.jsonl"
        if candidate.is_symlink():
            skipped += 1
            continue
        if candidate.exists():
            add(candidate, count_skipped=True)

    # Stable order: caller first, then user-scope hashes.
    own_resolved = None
    if own is not None:
        try:
            own_resolved = own.resolve()
        except OSError:
            own_resolved = None
    ordered: list[Path] = []
    if own_resolved is not None:
        for candidate in candidates:
            if candidate.resolve() == own_resolved:
                ordered.append(candidate)
                break
    ordered.extend(
        candidate
        for candidate in candidates
        if candidate not in ordered
    )
    total = len(ordered)
    start = max(0, int(offset))
    page_limit = max(1, min(int(limit), MAX_AUDIT_FILES))
    page_paths = tuple(ordered[start : start + page_limit])
    return AuditFilePage(
        paths=page_paths,
        total=total,
        offset=start,
        limit=page_limit,
        skipped=skipped,
        unreadable=unreadable,
        user_scopes=tuple(
            path.parent.parent.name for path in page_paths
        ),
    )


def _resolve_access(
    ctx: Any,
    *,
    file_offset: int = 0,
    file_limit: int = MAX_AUDIT_FILES,
    user: str | None = None,
) -> dict[str, Any]:
    mode = identity_mode(ctx)
    runtime = current_settings(ctx)
    if mode == "local":
        if not bool(getattr(runtime, "enable_admin", False)):
            raise ToolError(
                "Local audit tools require GRAMPS_MCP_ENABLE_ADMIN=true"
            )
        if user is not None:
            raise ToolError("user selection requires a tenant owner")
        path, enabled = _local_audit_path(ctx)
        local_paths = (path,) if path is not None else ()
        page = AuditFilePage(
            paths=local_paths,
            total=len(local_paths),
            offset=0,
            limit=1,
            user_scopes=tuple(
                item.parent.parent.name for item in local_paths
            ),
        )
        return {
            "scope": "local",
            "role": "local_admin",
            "actor": current_principal(ctx).user_id,
            "tenant": None,
            "paths": list(local_paths),
            "file_page": page,
            "audit_enabled": enabled,
        }
    try:
        access: AuditAccess = audit_access(ctx)
        expected_tenant = tenant_label(current_tenant(ctx).tenant_id)
    except CollaborationError as exc:
        raise ToolError(str(exc)) from exc
    if getattr(runtime, "audit_log", None) is None:
        empty = AuditFilePage(paths=(), total=0, offset=0, limit=1)
        return {
            "scope": access.scope,
            "role": access.role,
            "actor": access.actor,
            "tenant": expected_tenant,
            "paths": [],
            "file_page": empty,
            "audit_enabled": False,
        }
    if access.scope == "self":
        if user is not None:
            raise ToolError("user selection requires a tenant owner")
        own = audit_log_path(ctx)
        own_paths = (own,) if own is not None else ()
        page = AuditFilePage(
            paths=own_paths,
            total=len(own_paths),
            offset=0,
            limit=1,
            user_scopes=tuple(
                item.parent.parent.name for item in own_paths
            ),
        )
        paths = list(own_paths)
    else:
        page = _tenant_audit_logs(
            ctx,
            offset=file_offset,
            limit=file_limit,
            user=user,
        )
        paths = list(page.paths)
    return {
        "scope": access.scope,
        "role": access.role,
        "actor": access.actor,
        "tenant": expected_tenant,
        "paths": paths,
        "file_page": page,
        "audit_enabled": True,
    }


def _file_metadata(
    access: dict[str, Any],
    *,
    files_scanned: int | None = None,
) -> dict[str, Any]:
    page = access.get("file_page")
    if not isinstance(page, AuditFilePage):
        return {}
    scanned = len(page.paths) if files_scanned is None else files_scanned
    partial_page = scanned < len(page.paths)
    return {
        "files_total": page.total,
        "files_scanned": scanned,
        "file_offset": page.offset,
        "file_limit": page.limit,
        "next_file_offset": page.next_offset_after(scanned),
        "files_truncated": page.truncated or partial_page,
        "files_skipped": page.skipped,
        "files_unreadable": page.unreadable,
        "user_not_found": page.user_not_found,
        "user_scopes": list(page.user_scopes[:scanned]),
    }


def _self_filter_allowed(
    access: dict[str, Any],
    *,
    actor: str | None,
    actor_issuer: str | None,
    actor_subject: str | None,
) -> None:
    if access["scope"] != "self":
        return
    own = access["actor"]
    if actor_issuer is not None and actor_issuer != own.issuer:
        raise ToolError("Reviewers may read only their own audit entries")
    if actor_subject is not None and actor_subject != own.subject:
        raise ToolError("Reviewers may read only their own audit entries")
    if actor is not None and actor not in {own.subject, own.issuer}:
        raise ToolError("Reviewers may read only their own audit entries")


def _matches(
    event: dict[str, Any],
    *,
    tenant: str | None,
    tool: str | None,
    outcome: str | None,
    actor: str | None,
    actor_issuer: str | None,
    actor_subject: str | None,
    since: datetime | None,
    until: datetime | None,
) -> bool:
    if tenant is not None:
        recorded_tenant = event.get("tenant")
        if recorded_tenant is not None and recorded_tenant != tenant:
            return False
    if tool is not None and event.get("tool") != tool:
        return False
    if outcome is not None and event.get("outcome") != outcome:
        return False
    if actor is not None and actor not in {
        event.get("authenticated_actor"),
        event.get("actor_subject"),
    }:
        return False
    if actor_issuer is not None:
        recorded_issuer = event.get("actor_issuer")
        if recorded_issuer is not None and recorded_issuer != actor_issuer:
            return False
        if recorded_issuer is None and actor_subject is not None:
            # Legacy events have only the display/subject label.
            if event.get("authenticated_actor") != actor_subject:
                return False
    if actor_subject is not None and actor_subject not in {
        event.get("actor_subject"),
        event.get("authenticated_actor"),
    }:
        return False
    if since is not None or until is not None:
        timestamp = _parse_timestamp(event.get("timestamp"))
        if timestamp is None:
            return False
        if since is not None and timestamp < since:
            return False
        if until is not None and timestamp > until:
            return False
    return True


def _collect_events(
    access: dict[str, Any],
    *,
    tool: str | None,
    outcome: str | None,
    actor: str | None,
    actor_issuer: str | None,
    actor_subject: str | None,
    since: datetime | None,
    until: datetime | None,
    limit: int,
) -> tuple[list[dict[str, Any]], bool, int]:
    expected_tenant = access.get("tenant")
    collected: list[dict[str, Any]] = []
    page = access.get("file_page")
    truncated = bool(getattr(page, "truncated", False))
    remaining_lines = MAX_TOTAL_SCAN_LINES
    remaining_bytes = MAX_TOTAL_SCAN_BYTES
    files_scanned = 0
    for path in access["paths"]:
        if remaining_lines <= 0 or remaining_bytes <= 0:
            truncated = True
            break
        stats: dict[str, Any] = {}
        matched: list[dict[str, Any]] = []
        matched_count = 0
        for event in iter_audit_events_reverse(
            path,
            max_lines=min(MAX_SCAN_LINES, remaining_lines),
            max_bytes=min(MAX_SCAN_BYTES, remaining_bytes),
            stats=stats,
        ):
            if _matches(
                event,
                tenant=expected_tenant,
                tool=tool,
                outcome=outcome,
                actor=actor,
                actor_issuer=actor_issuer,
                actor_subject=actor_subject,
                since=since,
                until=until,
            ):
                matched_count += 1
                if len(matched) < limit:
                    matched.append(redact_audit_event(event))
        truncated = truncated or bool(stats.get("truncated"))
        if matched_count > limit:
            truncated = True
        collected.extend(matched)
        files_scanned += 1
        remaining_lines -= int(stats.get("lines", 0) or 0)
        remaining_bytes -= int(stats.get("bytes", 0) or 0)
    collected.sort(
        key=lambda item: str(item.get("timestamp") or ""),
        reverse=True,
    )
    if len(collected) > limit:
        truncated = True
        collected = collected[:limit]
    if files_scanned < len(access["paths"]):
        truncated = True
    return collected, truncated, files_scanned


def _filters(
    *,
    since: str | None,
    until: str | None,
) -> tuple[datetime | None, datetime | None]:
    parsed_since = _parse_timestamp(since)
    parsed_until = _parse_timestamp(until)
    if since is not None and parsed_since is None:
        raise ToolError("since must be an ISO 8601 timestamp")
    if until is not None and parsed_until is None:
        raise ToolError("until must be an ISO 8601 timestamp")
    return parsed_since, parsed_until


async def gramps_audit_search(
    ctx: Context,
    actor: Annotated[
        str | None,
        Field(
            min_length=1,
            max_length=500,
            description="Match authenticated_actor or actor subject.",
        ),
    ] = None,
    actor_issuer: Annotated[
        str | None, Field(min_length=1, max_length=500)
    ] = None,
    actor_subject: Annotated[
        str | None, Field(min_length=1, max_length=500)
    ] = None,
    tool: Annotated[
        str | None, Field(min_length=1, max_length=200)
    ] = None,
    outcome: Annotated[
        str | None, Field(min_length=1, max_length=100)
    ] = None,
    since: Annotated[
        str | None,
        Field(max_length=64, description="ISO 8601 lower timestamp bound."),
    ] = None,
    until: Annotated[
        str | None,
        Field(max_length=64, description="ISO 8601 upper timestamp bound."),
    ] = None,
    user: Annotated[
        str | None,
        Field(
            pattern=r"^[0-9a-f]{16}$",
            description="Owner-only: read one user scope hash.",
        ),
    ] = None,
    file_offset: Annotated[
        int,
        Field(ge=0, description="Owner-only: zero-based audit-log page."),
    ] = 0,
    file_limit: Annotated[
        int,
        Field(
            ge=1,
            le=MAX_AUDIT_FILES,
            description="Owner-only: audit logs per page.",
        ),
    ] = MAX_AUDIT_FILES,
    limit: Annotated[int, Field(ge=1, le=MAX_SEARCH_LIMIT)] = 100,
) -> dict[str, Any]:
    """Search the caller's authorized audit entries.

    Owners may search every user in the tenant.  Reviewers may search only
    their own entries.  Local mode reads only the configured local audit log.
    """

    access = _resolve_access(
        ctx,
        file_offset=file_offset,
        file_limit=file_limit,
        user=user,
    )
    _self_filter_allowed(
        access,
        actor=actor,
        actor_issuer=actor_issuer,
        actor_subject=actor_subject,
    )
    parsed_since, parsed_until = _filters(since=since, until=until)
    if not access["audit_enabled"]:
        return {
            "count": 0,
            "events": [],
            "scope": access["scope"],
            "role": access["role"],
            "audit_enabled": False,
            "truncated": False,
            **_file_metadata(access),
        }
    events, truncated, files_scanned = _collect_events(
        access,
        tool=tool,
        outcome=outcome,
        actor=actor,
        actor_issuer=actor_issuer,
        actor_subject=actor_subject,
        since=parsed_since,
        until=parsed_until,
        limit=limit,
    )
    return {
        "count": len(events),
        "events": events,
        "scope": access["scope"],
        "role": access["role"],
        "audit_enabled": True,
        "truncated": truncated,
        **_file_metadata(access, files_scanned=files_scanned),
    }


async def gramps_audit_export(
    ctx: Context,
    actor: Annotated[
        str | None,
        Field(
            min_length=1,
            max_length=500,
            description="Match authenticated_actor or actor subject.",
        ),
    ] = None,
    actor_issuer: Annotated[
        str | None, Field(min_length=1, max_length=500)
    ] = None,
    actor_subject: Annotated[
        str | None, Field(min_length=1, max_length=500)
    ] = None,
    tool: Annotated[
        str | None, Field(min_length=1, max_length=200)
    ] = None,
    outcome: Annotated[
        str | None, Field(min_length=1, max_length=100)
    ] = None,
    since: Annotated[
        str | None,
        Field(max_length=64, description="ISO 8601 lower timestamp bound."),
    ] = None,
    until: Annotated[
        str | None,
        Field(max_length=64, description="ISO 8601 upper timestamp bound."),
    ] = None,
    user: Annotated[
        str | None,
        Field(
            pattern=r"^[0-9a-f]{16}$",
            description="Owner-only: read one user scope hash.",
        ),
    ] = None,
    file_offset: Annotated[
        int,
        Field(ge=0, description="Owner-only: zero-based audit-log page."),
    ] = 0,
    file_limit: Annotated[
        int,
        Field(
            ge=1,
            le=MAX_AUDIT_FILES,
            description="Owner-only: audit logs per page.",
        ),
    ] = MAX_AUDIT_FILES,
    limit: Annotated[int, Field(ge=1, le=MAX_EXPORT_LIMIT)] = MAX_EXPORT_LIMIT,
) -> dict[str, Any]:
    """Export authorized audit entries as bounded, redacted JSONL."""

    access = _resolve_access(
        ctx,
        file_offset=file_offset,
        file_limit=file_limit,
        user=user,
    )
    _self_filter_allowed(
        access,
        actor=actor,
        actor_issuer=actor_issuer,
        actor_subject=actor_subject,
    )
    parsed_since, parsed_until = _filters(since=since, until=until)
    if not access["audit_enabled"]:
        return {
            "format": "jsonl",
            "count": 0,
            "content": "",
            "scope": access["scope"],
            "role": access["role"],
            "audit_enabled": False,
            "truncated": False,
            **_file_metadata(access),
        }
    events, truncated, files_scanned = _collect_events(
        access,
        tool=tool,
        outcome=outcome,
        actor=actor,
        actor_issuer=actor_issuer,
        actor_subject=actor_subject,
        since=parsed_since,
        until=parsed_until,
        limit=limit,
    )
    lines: list[str] = []
    size = 0
    for event in events:
        line = json.dumps(event, sort_keys=True, separators=(",", ":"))
        encoded = line.encode("utf-8")
        if size + len(encoded) + 1 > MAX_EXPORT_BYTES:
            truncated = True
            break
        lines.append(line)
        size += len(encoded) + 1
    return {
        "format": "jsonl",
        "count": len(lines),
        "content": "".join(f"{line}\n" for line in lines),
        "scope": access["scope"],
        "role": access["role"],
        "audit_enabled": True,
        "truncated": truncated,
        **_file_metadata(access, files_scanned=files_scanned),
    }


AUDIT_TOOL_FUNCTIONS = (gramps_audit_search, gramps_audit_export)
AUDIT_TOOL_TITLES = {
    "gramps_audit_search": "Search audit history",
    "gramps_audit_export": "Export audit history",
}


def register_audit_tools(
    mcp: MCPServer,
    *,
    toolsets: frozenset[str] = frozenset({"all"}),
    admin_enabled: bool = False,
) -> None:
    """Register audit tools when the admin registration gate is open.

    ``GRAMPS_MCP_ENABLE_ADMIN`` is deliberately only a registration gate.
    Runtime visibility is decided by ``audit_access`` (collaboration roles)
    or the separate local-admin source, never by OAuth scopes.
    """

    if not admin_enabled:
        return
    for func in AUDIT_TOOL_FUNCTIONS:
        if not tool_enabled(
            func.__name__,
            toolsets=toolsets,
            writes_enabled=False,
            admin_enabled=True,
            extra_write_names=frozenset(),
        ):
            continue
        mcp.tool(
            name=func.__name__,
            title=AUDIT_TOOL_TITLES[func.__name__],
            description=compose_description(func.__name__, func.__doc__),
            annotations=READ_ONLY,
        )(tool_errors(func))
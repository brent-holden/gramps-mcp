"""Shared collaboration services and MCP tools (WS7).

Local mode and the explicit ``file`` backend keep the private JSON review
store.  Per-user mode uses one tree-scoped collaboration database by default;
service mode opts in with ``GRAMPS_MCP_COLLABORATION_BACKEND=sqlite``.  This
module resolves the correct backend, enforces roles, fans review notifications
out to tree members only, and implements assignments, mentions, per-user
notifications/audit, and consent-based JSON migration.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal, Sequence

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from .collaboration_store import (
    AUDIT_READ_ALL_PERMISSION,
    AUDIT_READ_PERMISSION,
    AlreadyInitializedError,
    CollaborationReviewStore,
    CollaborationStore,
    MembershipRequiredError,
    PermissionDeniedError,
    WorkspaceNotInitializedError,
    parse_bootstrap_owner,
    permissions_for_role,
)
from .identity import SERVICE_ISSUER, TenantId, UserId
from .review_store import Proposal, ReviewStore
from .shared import (
    LOCAL_WRITE,
    READ_ONLY,
    principal as current_principal,
    settings as current_settings,
    tenant as current_tenant,
    tool_errors,
)
from .tool_catalog import compose_description
from .toolsets import (
    tool_enabled,
)

COLLABORATION_BACKENDS = ("auto", "file", "sqlite")
_MENTION_RE = re.compile(r"(?<![\w@])@([^\s@]+)")


def effective_backend(ctx: Any) -> str:
    """Return ``file`` or ``sqlite`` for the current identity mode."""

    mode = current_tenant(ctx).identity_mode
    if mode == "local":
        return "file"
    configured = str(
        getattr(current_settings(ctx), "collaboration_backend", "auto")
        or "auto"
    ).lower()
    if configured not in COLLABORATION_BACKENDS:
        raise ValueError(
            f"Invalid collaboration backend {configured!r}; expected one of "
            f"{', '.join(COLLABORATION_BACKENDS)}"
        )
    if mode == "per-user":
        return "file" if configured == "file" else "sqlite"
    # Service mode is opt-in: a shared service principal must be an explicit
    # deployment choice, never an accidental sharing of caller state.
    return "sqlite" if configured == "sqlite" else "file"


def collaboration_enabled(ctx: Any) -> bool:
    return effective_backend(ctx) == "sqlite"


def _session(ctx: Any) -> CollaborationReviewStore | None:
    """Return the caller's collaboration adapter, or ``None`` for file mode."""

    if not collaboration_enabled(ctx):
        return None
    tenant_ctx = current_tenant(ctx)
    principal = current_principal(ctx)
    runtime = current_settings(ctx)
    store = CollaborationStore(runtime, tenant_ctx.tenant_id)
    if not store.is_initialized():
        raise WorkspaceNotInitializedError(
            "Collaboration workspace not initialized for tree "
            f"{tenant_ctx.tenant_id.tree_id!r}. Run `gramps-mcp-collab init "
            f"--tree {tenant_ctx.tenant_id.tree_id} --owner <issuer> "
            "<subject>` before using shared review tools."
        )
    if tenant_ctx.identity_mode == "service":
        # Service mode has one collaboration member: the configured service
        # principal.  A stable caller subject is retained as the display/audit
        # actor, but never becomes a separate member.
        member = UserId(
            SERVICE_ISSUER,
            str(getattr(runtime, "service_principal", "service:local")),
        )
        return CollaborationReviewStore(
            store,
            member,
            actor_display=principal.audit_actor,
        )
    return CollaborationReviewStore(
        store,
        principal.user_id,
        actor_display=principal.audit_actor,
    )


def review_backend(ctx: Any) -> CollaborationReviewStore | None:
    """Return the collaboration review backend when it is active."""

    return _session(ctx)


@dataclass(frozen=True, slots=True)
class AuditAccess:
    """Resolved audit visibility for one authenticated caller."""

    scope: str  # "tenant" (owner) or "self" (reviewer)
    role: str
    actor: UserId


def audit_access(ctx: Any) -> AuditAccess:
    """Resolve ``audit:read`` from the collaboration role store.

    This is deliberately independent of OAuth scopes and of
    ``GRAMPS_MCP_ENABLE_ADMIN`` (which only controls tool registration).
    Uninitialized workspaces, non-members, and roles without ``audit:read``
    are denied.
    """

    if not collaboration_enabled(ctx):
        raise PermissionDeniedError(
            "Audit tools require the shared collaboration role store"
        )
    session = _session(ctx)
    if session is None:
        raise PermissionDeniedError(
            "Audit tools require the shared collaboration role store"
        )
    role = session.store.role_for(session.actor)
    if role is None:
        raise MembershipRequiredError(
            "The authenticated user is not a member of this tree's "
            "collaboration workspace"
        )
    permissions = permissions_for_role(role)
    if AUDIT_READ_PERMISSION not in permissions:
        raise PermissionDeniedError(
            f"Collaboration role {role!r} does not grant audit:read"
        )
    scope = (
        "tenant" if AUDIT_READ_ALL_PERMISSION in permissions else "self"
    )
    return AuditAccess(scope=scope, role=role, actor=session.actor)


def authenticated_actor_label(ctx: Any) -> str | None:
    """Return the authenticated actor in multi-user modes, else ``None``.

    Caller-supplied actor labels are a local single-user convenience; they are
    never allowed to spoof a shared collaboration identity.
    """

    if current_tenant(ctx).identity_mode == "local":
        return None
    return current_principal(ctx).audit_actor


def record_comment_mentions(
    ctx: Any,
    *,
    proposal: Proposal,
    comment_id: str,
    text: str,
) -> list[UserId]:
    """Resolve and persist @mentions for a new comment."""

    session = _session(ctx)
    if session is None:
        return []
    members = session.store.members(session.actor)
    mentioned = parse_mentions(text, members)
    if not mentioned:
        return []
    created = session.store.add_mentions(
        session.actor,
        proposal.id,
        comment_id,
        mentioned,
        actor_display=session.actor_display,
    )
    delivered = [
        UserId(item["mentioned"]["issuer"], item["mentioned"]["subject"])
        for item in created
    ]
    try:
        session.store.create_notifications(
            [user for user in delivered if user != session.actor],
            kind="mention",
            proposal_id=proposal.id,
            actor=session.actor,
            payload={"comment_id": comment_id},
        )
    except Exception:
        pass
    return delivered


def require_role(ctx: Any, minimum: str) -> None:
    """Enforce a collaboration role, or no-op for the local/file backend."""

    session = _session(ctx)
    if session is None:
        return
    session.store.require_role(session.actor, minimum)


def audit_action(
    ctx: Any,
    action: str,
    *,
    object_type: str = "",
    object_id: str = "",
    details: dict[str, Any] | None = None,
) -> None:
    """Best-effort per-user collaboration audit row."""

    try:
        session = _session(ctx)
        if session is None:
            return
        session.store.record_audit(
            session.actor,
            action,
            actor_display=session.actor_display,
            object_type=object_type,
            object_id=object_id,
            details=details,
        )
    except Exception:
        return


def parse_mentions(
    text: str, members: Sequence[dict[str, Any]]
) -> list[UserId]:
    """Resolve ``@subject``/``@display-name`` tokens to workspace members."""

    if not text or not members:
        return []
    by_subject: dict[str, UserId] = {}
    by_display: dict[str, UserId] = {}
    for member in members:
        user = UserId(str(member["issuer"]), str(member["subject"]))
        by_subject[user.subject.casefold()] = user
        display = str(member.get("display_name") or "").strip()
        if display:
            by_display[display.casefold()] = user
    found: list[UserId] = []
    seen: set[tuple[str, str]] = set()
    for match in _MENTION_RE.finditer(text):
        token = match.group(1).strip().casefold()
        matched = by_subject.get(token) or by_display.get(token)
        if matched is None:
            continue
        key = (matched.issuer, matched.subject)
        if key in seen:
            continue
        seen.add(key)
        found.append(matched)
    return found


async def notify_review_event(
    ctx: Any,
    *,
    proposal: Proposal,
    action: str,
    uris: Sequence[str],
) -> bool:
    """Fan a review event out to tree members, never to other scopes.

    Returns ``True`` when the collaboration backend handled delivery.  The
    caller falls back to the legacy per-user/local scope otherwise.
    """

    try:
        session = _session(ctx)
    except Exception:
        return False
    if session is None:
        return False
    try:
        from .notifications import NotificationScope, publish_scoped

        mode = current_tenant(ctx).identity_mode
        members = session.store.member_user_ids(session.actor, "viewer")
        # Private imports are visible only to their owner; do not fan their
        # events out to the rest of the tree.
        members = [
            user
            for user in members
            if session.store.proposal_visible_to(proposal.id, user)
        ]
        recipients = [user for user in members if user != session.actor]
        if recipients:
            session.store.create_notifications(
                recipients,
                kind=f"review.{action}",
                proposal_id=proposal.id,
                actor=session.actor,
                payload={
                    "action": action,
                    "status": proposal.status,
                    "title": proposal.title,
                },
            )
        for member in members:
            scope = NotificationScope(
                mode, session.store.tenant_id, member
            )
            for uri in uris:
                try:
                    await publish_scoped(scope, uri, ctx=ctx)
                except Exception:
                    continue
        return True
    except Exception:
        return False


def migrate_json_proposals(
    settings: Any,
    tenant_id: TenantId,
    owner: UserId,
    *,
    source_dir: Path,
    apply: bool = False,
    share: bool = False,
) -> dict[str, Any]:
    """Dry-run-first import of legacy JSON proposals into collaboration.

    The source directory is never modified or deleted.  Imports are private to
    ``owner`` unless ``share`` is true; sharing records explicit consent in
    the collaboration audit log.
    """

    store = CollaborationStore(settings, tenant_id)
    source = ReviewStore(Path(source_dir).expanduser())
    # Read-only scan: a dry run (and the import itself) must not recover or
    # rewrite source proposal files.
    proposals, skipped = source.list_all(recover=False)
    valid_proposals: list[Proposal] = []
    for proposal in proposals:
        if proposal.integrity_ok():
            valid_proposals.append(proposal)
        else:
            skipped.append(f"{proposal.id}.json")
    proposals = valid_proposals
    report: dict[str, Any] = {
        "dry_run": not apply,
        "source": str(source.root),
        "tree_id": tenant_id.tree_id,
        "api_instance": tenant_id.api_instance,
        "owner": {"issuer": owner.issuer, "subject": owner.subject},
        "share": share,
        "visibility": "tree" if share else "private",
        "found": len(proposals),
        "skipped_files": skipped,
        "imported": [],
        "already_present": [],
    }
    if not store.exists():
        if apply:
            raise WorkspaceNotInitializedError(
                "Initialize the collaboration workspace before migrating"
            )
        report["initialized"] = False
        report["would_import"] = [proposal.id for proposal in proposals]
        return report
    if not store.is_initialized():
        if apply:
            raise WorkspaceNotInitializedError(
                "Initialize the collaboration workspace before migrating"
            )
        report["initialized"] = False
        report["would_import"] = [proposal.id for proposal in proposals]
        return report
    role = store.role_for(owner)
    if role is None:
        if apply:
            raise MembershipRequiredError(
                "The migration owner is not a collaboration member"
            )
        report["owner_is_member"] = False
        report["would_import"] = [proposal.id for proposal in proposals]
        return report
    if not apply:
        report["would_import"] = [proposal.id for proposal in proposals]
        return report
    for proposal in proposals:
        if store.proposal_exists(proposal.id):
            report["already_present"].append(proposal.id)
            continue
        visibility = "tree" if share else "private"
        store.create_proposal(
            proposal,
            owner,
            visibility=visibility,
            private_owner=None if share else owner,
            actor_display=owner.subject,
            preserve_timestamps=True,
            trusted_import=True,
        )
        store.record_audit(
            owner,
            "migration_import",
            actor_display=owner.subject,
            object_type="proposal",
            object_id=proposal.id,
            details={
                "source": str(source.root),
                "visibility": visibility,
                "consent": "share" if share else "private",
            },
        )
        report["imported"].append(proposal.id)
    return report


# ----------------------------------------------------------------------
# MCP tools


async def gramps_collaboration_status(ctx: Context) -> dict[str, Any]:
    """Report the collaboration backend, workspace state, and caller role."""

    mode = current_tenant(ctx).identity_mode
    backend = effective_backend(ctx)
    result: dict[str, Any] = {
        "identity_mode": mode,
        "backend": backend,
        "shared": backend == "sqlite",
    }
    if backend != "sqlite":
        result["message"] = (
            "Review state uses the private per-user JSON store."
            if mode != "local"
            else "Local mode uses the private JSON review store."
        )
        return result
    tenant_ctx = current_tenant(ctx)
    principal = current_principal(ctx)
    store = CollaborationStore(current_settings(ctx), tenant_ctx.tenant_id)
    result["tree_id"] = tenant_ctx.tenant_id.tree_id
    result["api_instance"] = tenant_ctx.tenant_id.api_instance
    result["database"] = str(store.path)
    result["initialized"] = store.is_initialized()
    if not result["initialized"]:
        result["message"] = (
            "Workspace not initialized. Run `gramps-mcp-collab init --tree "
            f"{tenant_ctx.tenant_id.tree_id} --owner <issuer> <subject>`."
        )
        return result
    role_user = principal.user_id
    if mode == "service":
        role_user = UserId(
            SERVICE_ISSUER,
            str(
                getattr(
                    current_settings(ctx),
                    "service_principal",
                    "service:local",
                )
            ),
        )
    result["role"] = store.role_for(role_user)
    if result["role"] is None:
        result["message"] = (
            "The authenticated user is not a member of this collaboration "
            "workspace."
        )
    return result


def _require_session(ctx: Context) -> CollaborationReviewStore:
    session = _session(ctx)
    if session is None:
        raise ToolError(
            "Shared collaboration is not enabled. Local mode and the file "
            "backend keep review state in the private JSON store."
        )
    return session


async def gramps_list_collaboration_members(
    ctx: Context,
) -> dict[str, Any]:
    """List members and roles for this tree's collaboration workspace."""

    session = _require_session(ctx)
    members = session.store.members(session.actor)
    return {"count": len(members), "members": members}


async def gramps_grant_collaboration_role(
    ctx: Context,
    issuer: Annotated[str, Field(min_length=1, max_length=500)],
    subject: Annotated[str, Field(min_length=1, max_length=500)],
    role: Literal["viewer", "commenter", "reviewer", "owner"],
) -> dict[str, Any]:
    """Grant or change a member's role. Requires the owner role."""

    session = _require_session(ctx)
    target = UserId(issuer, subject)
    return session.store.grant_role(
        session.actor,
        target,
        role,
        actor_display=session.actor_display,
        target_display=subject,
    )


async def gramps_revoke_collaboration_role(
    ctx: Context,
    issuer: Annotated[str, Field(min_length=1, max_length=500)],
    subject: Annotated[str, Field(min_length=1, max_length=500)],
) -> dict[str, Any]:
    """Revoke a member's role. Requires owner; the last owner is protected."""

    session = _require_session(ctx)
    target = UserId(issuer, subject)
    return session.store.revoke_role(
        session.actor, target, actor_display=session.actor_display
    )


async def gramps_assign_proposal(
    ctx: Context,
    proposal_id: Annotated[str, Field(pattern=r"^prop_[0-9a-f]{16}$")],
    assignee_issuer: Annotated[str, Field(min_length=1, max_length=500)],
    assignee_subject: Annotated[str, Field(min_length=1, max_length=500)],
    note: Annotated[str, Field(max_length=1000)] = "",
) -> dict[str, Any]:
    """Assign a proposal to a tree member. Requires reviewer or owner."""

    session = _require_session(ctx)
    assignee = UserId(assignee_issuer, assignee_subject)
    assignment = session.store.create_assignment(
        session.actor,
        proposal_id,
        assignee,
        note=note,
        actor_display=session.actor_display,
    )
    try:
        session.store.create_notifications(
            [assignee],
            kind="assignment.created",
            proposal_id=proposal_id,
            actor=session.actor,
            payload={"assignment_id": assignment["id"], "note": note},
        )
    except Exception:
        pass
    return {"assignment": assignment}


async def gramps_list_assignments(
    ctx: Context,
    proposal_id: Annotated[
        str | None, Field(pattern=r"^prop_[0-9a-f]{16}$")
    ] = None,
    status: Literal["open", "done", "cancelled", "all"] = "all",
    mine: bool = True,
    assignee_issuer: Annotated[
        str | None, Field(min_length=1, max_length=500)
    ] = None,
    assignee_subject: Annotated[
        str | None, Field(min_length=1, max_length=500)
    ] = None,
) -> dict[str, Any]:
    """List assignments visible to the caller, defaulting to their own."""

    session = _require_session(ctx)
    assignee: UserId | None = None
    if assignee_subject is not None:
        assignee = UserId(
            assignee_issuer or session.actor.issuer, assignee_subject
        )
    elif mine:
        assignee = session.actor
    assignments = session.store.list_assignments(
        session.actor,
        proposal_id=proposal_id,
        assignee=assignee,
        status=None if status == "all" else status,
    )
    return {"count": len(assignments), "assignments": assignments}


async def gramps_update_assignment(
    ctx: Context,
    assignment_id: Annotated[str, Field(pattern=r"^asgn_[0-9a-f]{16}$")],
    status: Literal["open", "done", "cancelled"],
    expected_revision: Annotated[int | None, Field(ge=1)] = None,
) -> dict[str, Any]:
    """Update an assignment's status with optimistic concurrency."""

    session = _require_session(ctx)
    assignment = session.store.update_assignment(
        session.actor,
        assignment_id,
        status,
        expected_revision=expected_revision,
        actor_display=session.actor_display,
    )
    return {"assignment": assignment}


async def gramps_list_mentions(
    ctx: Context,
    unread_only: bool = False,
    limit: Annotated[int, Field(ge=1, le=1000)] = 100,
) -> dict[str, Any]:
    """List @mentions addressed to the authenticated user."""

    session = _require_session(ctx)
    mentions = session.store.list_mentions(
        session.actor, unread_only=unread_only, limit=limit
    )
    return {"count": len(mentions), "mentions": mentions}


async def gramps_ack_mentions(
    ctx: Context,
    mention_ids: list[Annotated[str, Field(max_length=100)]] | None = None,
) -> dict[str, Any]:
    """Acknowledge some or all of the caller's @mentions."""

    session = _require_session(ctx)
    acknowledged = session.store.acknowledge_mentions(
        session.actor, mention_ids
    )
    return {"acknowledged": acknowledged}


async def gramps_list_notifications(
    ctx: Context,
    unread_only: bool = False,
    limit: Annotated[int, Field(ge=1, le=1000)] = 100,
) -> dict[str, Any]:
    """List the caller's collaboration notifications."""

    session = _require_session(ctx)
    notifications = session.store.list_notifications(
        session.actor, unread_only=unread_only, limit=limit
    )
    return {
        "count": len(notifications),
        "notifications": notifications,
    }


async def gramps_ack_notifications(
    ctx: Context,
    notification_ids: list[Annotated[str, Field(max_length=100)]] | None = None,
) -> dict[str, Any]:
    """Mark some or all of the caller's notifications as read."""

    session = _require_session(ctx)
    acknowledged = session.store.acknowledge_notifications(
        session.actor, notification_ids
    )
    return {"acknowledged": acknowledged}


async def gramps_collaboration_audit(
    ctx: Context,
    actor_issuer: Annotated[
        str | None, Field(min_length=1, max_length=500)
    ] = None,
    actor_subject: Annotated[
        str | None, Field(min_length=1, max_length=500)
    ] = None,
    limit: Annotated[int, Field(ge=1, le=1000)] = 100,
) -> dict[str, Any]:
    """Read per-user collaboration audit history.

    Members read their own rows.  Owners may read another member's rows or the
    whole tree by supplying ``actor_issuer`` and ``actor_subject``.
    """

    session = _require_session(ctx)
    target = None
    if actor_subject is not None:
        target = UserId(actor_issuer or session.actor.issuer, actor_subject)
    events = session.store.audit_events(
        session.actor, target=target, limit=limit
    )
    return {"count": len(events), "events": events}


COLLABORATION_READ_TOOLS = (
    gramps_collaboration_status,
    gramps_list_collaboration_members,
    gramps_list_assignments,
    gramps_list_mentions,
    gramps_list_notifications,
    gramps_collaboration_audit,
)

COLLABORATION_LOCAL_WRITE_TOOLS = (
    gramps_assign_proposal,
    gramps_update_assignment,
    gramps_ack_mentions,
    gramps_ack_notifications,
    gramps_grant_collaboration_role,
    gramps_revoke_collaboration_role,
)

COLLABORATION_TITLES = {
    "gramps_collaboration_status": "Show collaboration status",
    "gramps_list_collaboration_members": "List collaboration members",
    "gramps_list_assignments": "List proposal assignments",
    "gramps_list_mentions": "List my mentions",
    "gramps_list_notifications": "List my notifications",
    "gramps_collaboration_audit": "Read collaboration audit history",
    "gramps_assign_proposal": "Assign a proposal",
    "gramps_update_assignment": "Update an assignment",
    "gramps_ack_mentions": "Acknowledge mentions",
    "gramps_ack_notifications": "Acknowledge notifications",
    "gramps_grant_collaboration_role": "Grant a collaboration role",
    "gramps_revoke_collaboration_role": "Revoke a collaboration role",
}


def register_collaboration_tools(
    mcp: MCPServer,
    *,
    toolsets: frozenset[str] = frozenset({"all"}),
    writes_enabled: bool = False,
    admin_enabled: bool = False,
) -> None:
    from .privacy_mode import privacy_guard

    def enabled(name: str) -> bool:
        return tool_enabled(
            name,
            toolsets=toolsets,
            writes_enabled=writes_enabled,
            admin_enabled=admin_enabled,
            extra_write_names=frozenset(),
        )

    for func in COLLABORATION_READ_TOOLS:
        if enabled(func.__name__):
            mcp.tool(
                name=func.__name__,
                title=COLLABORATION_TITLES[func.__name__],
                description=compose_description(
                    func.__name__, func.__doc__
                ),
                annotations=READ_ONLY,
            )(tool_errors(privacy_guard(func)))
    for write_func in COLLABORATION_LOCAL_WRITE_TOOLS:
        if enabled(write_func.__name__):
            mcp.tool(
                name=write_func.__name__,
                title=COLLABORATION_TITLES[write_func.__name__],
                description=compose_description(
                    write_func.__name__, write_func.__doc__
                ),
                annotations=LOCAL_WRITE,
            )(tool_errors(privacy_guard(write_func)))


# ----------------------------------------------------------------------
# CLI: gramps-mcp-collab


def _cli_settings(args: Any) -> Any:
    from types import SimpleNamespace

    from .config import _default_data_dir

    data_dir = Path(
        args.data_dir
        or os.environ.get("GRAMPS_MCP_DATA_DIR")
        or _default_data_dir()
    ).expanduser()
    collaboration_dir = os.environ.get("GRAMPS_MCP_COLLABORATION_DIR")
    return SimpleNamespace(
        data_dir=data_dir,
        collaboration_dir=(
            Path(collaboration_dir).expanduser()
            if collaboration_dir
            else None
        ),
        collaboration_bootstrap_owner=os.environ.get(
            "GRAMPS_MCP_COLLABORATION_BOOTSTRAP_OWNER"
        ),
    )


def _cli_tenant(args: Any) -> TenantId:
    api_instance = (
        args.api_instance
        or os.environ.get("GRAMPS_API_URL")
        or os.environ.get("GRAMPS_MCP_API_URL")
        or ""
    ).strip()
    if not api_instance:
        raise SystemExit(
            "--api-instance or GRAMPS_API_URL is required to locate the "
            "tree's collaboration database"
        )
    return TenantId(api_instance, args.tree)


def _cli_owner(args: Any) -> UserId:
    if getattr(args, "owner", None):
        return UserId(args.owner[0], args.owner[1])
    raw = os.environ.get("GRAMPS_MCP_COLLABORATION_BOOTSTRAP_OWNER")
    if raw:
        return parse_bootstrap_owner(raw)
    raise SystemExit(
        "--owner <issuer> <subject> or "
        "GRAMPS_MCP_COLLABORATION_BOOTSTRAP_OWNER is required"
    )


def _cmd_init(args: Any) -> int:
    settings = _cli_settings(args)
    tenant_id = _cli_tenant(args)
    owner = _cli_owner(args)
    store = CollaborationStore(settings, tenant_id)
    try:
        store.initialize(owner, display_name=owner.subject)
    except AlreadyInitializedError as exc:
        print(str(exc))
        return 1
    print(
        f"Initialized collaboration workspace for tree {tenant_id.tree_id!r} "
        f"with owner {owner.issuer} {owner.subject}."
    )
    print(f"Database: {store.path}")
    return 0


def _cmd_status(args: Any) -> int:
    settings = _cli_settings(args)
    tenant_id = _cli_tenant(args)
    store = CollaborationStore(settings, tenant_id)
    payload = {
        "tree_id": tenant_id.tree_id,
        "api_instance": tenant_id.api_instance,
        "database": str(store.path),
        "initialized": store.is_initialized(),
    }
    if payload["initialized"]:
        payload["members"] = len(store.member_user_ids_unchecked("viewer"))
    print(json.dumps(payload, indent=2, sort_keys=True))
    return 0


def _cmd_migrate(args: Any) -> int:
    settings = _cli_settings(args)
    tenant_id = _cli_tenant(args)
    owner = _cli_owner(args)
    source = Path(
        args.source
        or os.environ.get("GRAMPS_MCP_REVIEW_DIR")
        or Path(
            os.environ.get("XDG_STATE_HOME", "~/.local/state")
        ).expanduser()
        / "gramps-mcp"
        / "reviews"
    ).expanduser()
    report = migrate_json_proposals(
        settings,
        tenant_id,
        owner,
        source_dir=source,
        apply=bool(args.apply),
        share=bool(args.share),
    )
    print(json.dumps(report, indent=2, sort_keys=True))
    if not args.apply:
        print(
            "Dry run only. Re-run with --apply to import; add --share to "
            "make imported proposals visible to the whole tree."
        )
    return 0


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        prog="gramps-mcp-collab",
        description=(
            "Initialize and inspect the tree-scoped Gramps MCP collaboration "
            "workspace."
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def common(subparser: Any) -> None:
        subparser.add_argument("--tree", required=True, help="Gramps tree ID")
        subparser.add_argument(
            "--api-instance",
            help="Gramps API base URL (defaults to GRAMPS_API_URL)",
        )
        subparser.add_argument(
            "--data-dir",
            help="Data directory (defaults to GRAMPS_MCP_DATA_DIR)",
        )

    init_parser = sub.add_parser(
        "init", help="Initialize a workspace with its first owner"
    )
    common(init_parser)
    init_parser.add_argument(
        "--owner",
        nargs=2,
        metavar=("ISSUER", "SUBJECT"),
        help="Owner identity (defaults to the bootstrap-owner env var)",
    )
    init_parser.set_defaults(func=_cmd_init)

    status_parser = sub.add_parser(
        "status", help="Show workspace initialization state"
    )
    common(status_parser)
    status_parser.set_defaults(func=_cmd_status)

    migrate_parser = sub.add_parser(
        "migrate",
        help="Import legacy JSON proposals (dry-run unless --apply)",
    )
    common(migrate_parser)
    migrate_parser.add_argument(
        "--owner",
        nargs=2,
        metavar=("ISSUER", "SUBJECT"),
        help="Owning user for imported proposals",
    )
    migrate_parser.add_argument(
        "--source",
        help="Legacy review directory (defaults to GRAMPS_MCP_REVIEW_DIR)",
    )
    migrate_parser.add_argument(
        "--share",
        action="store_true",
        help="Make imported proposals tree-visible and record consent",
    )
    migrate_parser.add_argument(
        "--apply",
        action="store_true",
        help="Perform the import (default is a dry run)",
    )
    migrate_parser.set_defaults(func=_cmd_migrate)

    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())


__all__ = [
    "COLLABORATION_BACKENDS",
    "COLLABORATION_LOCAL_WRITE_TOOLS",
    "COLLABORATION_READ_TOOLS",
    "COLLABORATION_TITLES",
    "audit_action",
    "authenticated_actor_label",
    "collaboration_enabled",
    "effective_backend",
    "main",
    "migrate_json_proposals",
    "notify_review_event",
    "parse_mentions",
    "record_comment_mentions",
    "register_collaboration_tools",
    "require_role",
    "review_backend",
]
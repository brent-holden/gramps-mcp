from __future__ import annotations

import json
import secrets
from datetime import datetime, timezone
from typing import Annotated, Any, Literal, cast
from urllib.parse import quote

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from .audit import audit_tool
from .client import GrampsApiError
from .extras_write import MergeType, _merge_objects
from .review_store import (
    MAX_COMMENTS,
    MAX_DATA_BYTES,
    ApplyRecord,
    BaseState,
    Comment,
    Decision,
    HistoryEntry,
    Proposal,
    ReviewStore,
    new_proposal_id,
)
from .shared import (
    CLASS_NAMES,
    LOCAL_WRITE,
    OBJECT_PATHS,
    READ_ONLY,
    UPDATE,
    Handle,
    Page,
    PageSize,
    ProposalId,
    WritableObjectType,
    client,
    pagination,
    settings,
    tool_errors,
)
from .toolsets import tool_enabled
from .writes import (
    ETagConflictError,
    _READ_ONLY_FIELDS,
    _create,
    _diff,
    _merge,
    _normalize,
    _update,
)

REVIEW_READ_TOOL_NAMES = {
    "gramps_list_proposals",
    "gramps_get_proposal",
    "gramps_get_change_feed",
}
REVIEW_LOCAL_WRITE_TOOL_NAMES = {
    "gramps_propose_create",
    "gramps_propose_update",
    "gramps_propose_merge",
    "gramps_comment_proposal",
    "gramps_approve_proposal",
    "gramps_reject_proposal",
}
REVIEW_WRITE_TOOL_NAMES = {"gramps_apply_proposal"}
REVIEW_TOOL_NAMES = (
    REVIEW_READ_TOOL_NAMES
    | REVIEW_LOCAL_WRITE_TOOL_NAMES
    | REVIEW_WRITE_TOOL_NAMES
)

ProposalStatus = Literal[
    "pending",
    "approved",
    "applying",
    "applied",
    "rejected",
    "failed",
    "conflict",
    "all",
]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _store(ctx: Context) -> ReviewStore:
    return ReviewStore(settings(ctx).review_dir)


def _actor(ctx: Context, value: str | None) -> str:
    if value and value.strip():
        return value.strip()[:100]
    return settings(ctx).review_actor


def _title(operation: str, object_type: str, handle: str | None = None) -> str:
    suffix = f" {handle}" if handle else ""
    return f"{operation.title()} {object_type}{suffix}"


def _proposal_or_error(store: ReviewStore, proposal_id: str) -> Proposal:
    proposal = store.get(proposal_id)
    if proposal is None:
        raise ToolError(f"Proposal {proposal_id} not found")
    return proposal


def _check_integrity(proposal: Proposal) -> None:
    if not proposal.integrity_ok():
        raise ToolError(
            f"Proposal {proposal.id} failed its integrity check. "
            "Refusing to use a modified proposal file."
        )


def _summary(proposal: Proposal) -> dict[str, Any]:
    return {
        "id": proposal.id,
        "operation": proposal.operation,
        "status": proposal.status,
        "object_type": proposal.object_type,
        "handle": proposal.handle,
        "related_handle": proposal.related_handle,
        "title": proposal.title,
        "reason": proposal.reason,
        "created_at": proposal.created_at,
        "updated_at": proposal.updated_at,
        "created_by": proposal.created_by,
        "decision": proposal.decision.model_dump() if proposal.decision else None,
        "comment_count": len(proposal.comments),
        "integrity_ok": proposal.integrity_ok(),
    }


def _detail(proposal: Proposal) -> dict[str, Any]:
    return {
        **_summary(proposal),
        "data": proposal.data,
        "merge": proposal.merge,
        "merge_options": proposal.merge_options,
        "base": proposal.base.model_dump() if proposal.base else None,
        "preview": proposal.preview,
        "comments": [comment.model_dump() for comment in proposal.comments],
        "apply": proposal.apply.model_dump() if proposal.apply else None,
        "history": [entry.model_dump() for entry in proposal.history],
    }


def _check_data_size(data: dict[str, Any]) -> None:
    if len(json.dumps(data, separators=(",", ":")).encode()) > MAX_DATA_BYTES:
        raise ToolError("Proposal data exceeds the 256 KiB limit")


async def _notify(ctx: Context, *uris: str) -> None:
    for uri in uris:
        try:
            await ctx.notify_resource_updated(uri)
        except Exception:
            pass


def _current_etag(response: Any) -> str | None:
    return response.headers.get("ETag") if response is not None else None


def _strip_current(existing: dict[str, Any]) -> dict[str, Any]:
    current = dict(existing)
    for field_name in _READ_ONLY_FIELDS | {"_class"}:
        current.pop(field_name, None)
    return current


async def gramps_propose_create(
    ctx: Context,
    object_type: WritableObjectType,
    data: Annotated[
        dict[str, Any],
        Field(description="Gramps object fields; same shape as create tools."),
    ],
    title: Annotated[str | None, Field(max_length=200)] = None,
    reason: Annotated[str, Field(max_length=4000)] = "",
    actor: Annotated[str | None, Field(max_length=100)] = None,
) -> dict[str, Any]:
    """Propose creating a record without modifying the tree."""

    _check_data_size(data)
    normalized = _normalize(data, object_type, None)
    now = _now()
    author = _actor(ctx, actor)
    proposal = Proposal(
        id=new_proposal_id(),
        operation="create",
        status="pending",
        object_type=object_type,
        data=normalized,
        title=title or _title("create", object_type),
        reason=reason,
        created_at=now,
        updated_at=now,
        created_by=author,
        preview={"object": normalized},
        history=[HistoryEntry(at=now, action="created", actor=author)],
    )
    stored = _store(ctx).create(proposal)
    await _notify(ctx, "gramps://review-queue/active")
    return {"proposal": _summary(stored)}


async def gramps_propose_update(
    ctx: Context,
    object_type: WritableObjectType,
    handle: Handle,
    data: Annotated[
        dict[str, Any],
        Field(description="Fields to change; same shape as update tools."),
    ],
    merge: Annotated[
        bool,
        Field(description="Preserve omitted fields (true) or replace the object."),
    ] = True,
    title: Annotated[str | None, Field(max_length=200)] = None,
    reason: Annotated[str, Field(max_length=4000)] = "",
    actor: Annotated[str | None, Field(max_length=100)] = None,
) -> dict[str, Any]:
    """Propose an update, capturing the current ETag and a preview diff."""

    _check_data_size(data)
    updates = _normalize(data, object_type, handle)
    path = f"/api/{OBJECT_PATHS[object_type]}/{quote(handle, safe='')}"
    await ctx.report_progress(0, 2, "Reading current object")
    response = await client(ctx).get_response(path)
    existing = response.json()
    if not isinstance(existing, dict):
        raise ToolError(f"Could not read {object_type} {handle}")
    etag = _current_etag(response)
    if not etag:
        raise ToolError(
            "Gramps Web did not return an ETag for this object. "
            "Update proposals require ETag support."
        )
    current = _strip_current(existing)
    if merge:
        merged = _merge(current, updates)
        merged["_class"] = CLASS_NAMES[object_type]
        merged["handle"] = handle
    else:
        merged = updates
    changes = _diff(
        current,
        {key: value for key, value in merged.items() if key != "_class"},
    )
    if not changes:
        raise ToolError("The proposed update would not change the object")
    now = _now()
    author = _actor(ctx, actor)
    proposal = Proposal(
        id=new_proposal_id(),
        operation="update",
        status="pending",
        object_type=object_type,
        handle=handle,
        data=updates,
        merge=merge,
        title=title or _title("update", object_type, handle),
        reason=reason,
        created_at=now,
        updated_at=now,
        created_by=author,
        base=BaseState(
            captured_at=now,
            etag=etag,
            change=existing.get("change"),
        ),
        preview={"changes": changes, "object": merged},
        history=[HistoryEntry(at=now, action="created", actor=author)],
    )
    await ctx.report_progress(1, 2, "Saving proposal")
    stored = _store(ctx).create(proposal)
    await ctx.report_progress(2, 2, "Proposal saved")
    await _notify(ctx, "gramps://review-queue/active")
    return {"proposal": _summary(stored)}


async def gramps_propose_merge(
    ctx: Context,
    object_type: MergeType,
    phoenix_handle: Handle,
    titanic_handle: Handle,
    family_merger: Annotated[
        bool,
        Field(description="For people, merge duplicate spouse/parent families."),
    ] = True,
    phoenix_father_handle: Handle | None = None,
    phoenix_mother_handle: Handle | None = None,
    title: Annotated[str | None, Field(max_length=200)] = None,
    reason: Annotated[str, Field(max_length=4000)] = "",
    actor: Annotated[str | None, Field(max_length=100)] = None,
) -> dict[str, Any]:
    """Propose merging two records, capturing both current ETags."""

    if phoenix_handle == titanic_handle:
        raise ToolError("Phoenix and titanic handles must be different")
    await ctx.report_progress(0, 2, "Reading records to merge")
    states: dict[str, Any] = {}
    for label, handle in (
        ("phoenix", phoenix_handle),
        ("titanic", titanic_handle),
    ):
        response = await client(ctx).get_response(
            f"/api/{OBJECT_PATHS[object_type]}/{quote(handle, safe='')}"
        )
        payload = response.json()
        if not isinstance(payload, dict):
            raise ToolError(f"Could not read {object_type} {handle}")
        etag = _current_etag(response)
        if not etag:
            raise ToolError(
                "Gramps Web did not return an ETag for this object. "
                "Merge proposals require ETag support."
            )
        states[label] = {
            "handle": handle,
            "gramps_id": payload.get("gramps_id"),
            "change": payload.get("change"),
            "etag": etag,
        }
    now = _now()
    author = _actor(ctx, actor)
    proposal = Proposal(
        id=new_proposal_id(),
        operation="merge",
        status="pending",
        object_type=object_type,
        handle=phoenix_handle,
        related_handle=titanic_handle,
        merge_options={
            "family_merger": family_merger,
            "phoenix_father_handle": phoenix_father_handle,
            "phoenix_mother_handle": phoenix_mother_handle,
        },
        title=title or _title("merge", object_type, phoenix_handle),
        reason=reason,
        created_at=now,
        updated_at=now,
        created_by=author,
        base=BaseState(
            captured_at=now,
            phoenix_etag=states["phoenix"]["etag"],
            titanic_etag=states["titanic"]["etag"],
            phoenix_change=states["phoenix"]["change"],
            titanic_change=states["titanic"]["change"],
        ),
        preview={
            "phoenix": {
                "handle": phoenix_handle,
                "gramps_id": states["phoenix"]["gramps_id"],
            },
            "titanic": {
                "handle": titanic_handle,
                "gramps_id": states["titanic"]["gramps_id"],
            },
        },
        history=[HistoryEntry(at=now, action="created", actor=author)],
    )
    await ctx.report_progress(1, 2, "Saving proposal")
    stored = _store(ctx).create(proposal)
    await ctx.report_progress(2, 2, "Proposal saved")
    await _notify(ctx, "gramps://review-queue/active")
    return {"proposal": _summary(stored)}


async def gramps_list_proposals(
    ctx: Context,
    status: ProposalStatus = "pending",
    operation: Literal["create", "update", "merge", "all"] = "all",
    object_type: WritableObjectType | None = None,
    page: Page = 1,
    pagesize: PageSize = 50,
) -> dict[str, Any]:
    """List change proposals, defaulting to the pending review queue."""

    proposals, skipped = _store(ctx).list_all()
    counts: dict[str, int] = {}
    for proposal in proposals:
        counts[proposal.status] = counts.get(proposal.status, 0) + 1
    filtered = [
        proposal
        for proposal in proposals
        if (status == "all" or proposal.status == status)
        and (operation == "all" or proposal.operation == operation)
        and (object_type is None or proposal.object_type == object_type)
    ]
    filtered.sort(key=lambda item: item.updated_at, reverse=True)
    start = (page - 1) * pagesize
    page_items = filtered[start : start + pagesize]
    return {
        "counts": counts,
        "total": len(filtered),
        "page": page,
        "pagesize": pagesize,
        "skipped_files": skipped,
        "items": [_summary(proposal) for proposal in page_items],
    }


async def gramps_get_proposal(
    ctx: Context,
    proposal_id: ProposalId,
    check_current: Annotated[
        bool,
        Field(description="Fetch current ETags and report staleness."),
    ] = False,
) -> dict[str, Any]:
    """Get a proposal with its data, preview, comments, and history."""

    proposal = _proposal_or_error(_store(ctx), proposal_id)
    result = _detail(proposal)
    if check_current and proposal.operation == "update" and proposal.handle:
        response = await client(ctx).get_response(
            f"/api/{OBJECT_PATHS[proposal.object_type]}/{quote(proposal.handle, safe='')}"
        )
        current = _current_etag(response)
        expected = proposal.base.etag if proposal.base else None
        result["current"] = {"etag": current, "stale": current != expected}
    elif check_current and proposal.operation == "merge":
        states = {}
        for label, handle in (
            ("phoenix", proposal.handle),
            ("titanic", proposal.related_handle),
        ):
            if not handle:
                continue
            response = await client(ctx).get_response(
                f"/api/{OBJECT_PATHS[proposal.object_type]}/{quote(handle, safe='')}"
            )
            states[label] = {"handle": handle, "etag": _current_etag(response)}
        expected_phoenix = proposal.base.phoenix_etag if proposal.base else None
        expected_titanic = proposal.base.titanic_etag if proposal.base else None
        result["current"] = {
            **states,
            "stale": (
                states.get("phoenix", {}).get("etag") != expected_phoenix
                or states.get("titanic", {}).get("etag") != expected_titanic
            ),
        }
    return result


async def gramps_comment_proposal(
    ctx: Context,
    proposal_id: ProposalId,
    text: Annotated[str, Field(min_length=1, max_length=4000)],
    author: Annotated[str | None, Field(max_length=100)] = None,
) -> dict[str, Any]:
    """Add a local comment to a proposal."""

    store = _store(ctx)
    proposal = _proposal_or_error(store, proposal_id)
    _check_integrity(proposal)
    if len(proposal.comments) >= MAX_COMMENTS:
        raise ToolError("This proposal has reached the 500-comment limit")
    comment_author = _actor(ctx, author)
    now = _now()

    def mutate(item: Proposal) -> None:
        item.comments.append(
            Comment(
                id=f"cmt_{secrets.token_hex(8)}",
                author=comment_author,
                text=text,
                created_at=now,
            )
        )
        item.history.append(
            HistoryEntry(at=now, action="commented", actor=comment_author)
        )

    updated = store.update(proposal_id, mutate)
    await _notify(ctx, "gramps://review-queue/active")
    return {"proposal": _summary(updated)}


async def gramps_approve_proposal(
    ctx: Context,
    proposal_id: ProposalId,
    note: Annotated[str, Field(max_length=1000)] = "",
    actor: Annotated[str | None, Field(max_length=100)] = None,
) -> dict[str, Any]:
    """Mark a proposal approved for application."""

    store = _store(ctx)
    proposal = _proposal_or_error(store, proposal_id)
    _check_integrity(proposal)
    approver = _actor(ctx, actor)
    now = _now()
    if proposal.status == "approved":
        return {"proposal": _summary(proposal)}
    if proposal.status != "pending":
        raise ToolError(f"Cannot approve a proposal with status {proposal.status}")

    def mutate(item: Proposal) -> None:
        if item.status != "pending":
            raise ToolError(f"Cannot approve a proposal with status {item.status}")
        item.status = "approved"
        item.decision = Decision(
            status="approved", by=approver, at=now, note=note
        )
        item.history.append(
            HistoryEntry(at=now, action="approved", actor=approver)
        )

    updated = store.update(proposal_id, mutate)
    await _notify(ctx, "gramps://review-queue/active")
    return {"proposal": _summary(updated)}


async def gramps_reject_proposal(
    ctx: Context,
    proposal_id: ProposalId,
    note: Annotated[str, Field(max_length=1000)] = "",
    actor: Annotated[str | None, Field(max_length=100)] = None,
) -> dict[str, Any]:
    """Reject a proposal."""

    store = _store(ctx)
    proposal = _proposal_or_error(store, proposal_id)
    _check_integrity(proposal)
    rejecter = _actor(ctx, actor)
    now = _now()
    if proposal.status == "rejected":
        return {"proposal": _summary(proposal)}
    if proposal.status in {"applying", "applied"}:
        raise ToolError(f"Cannot reject a proposal with status {proposal.status}")

    def mutate(item: Proposal) -> None:
        if item.status in {"applying", "applied"}:
            raise ToolError(f"Cannot reject a proposal with status {item.status}")
        item.status = "rejected"
        item.decision = Decision(
            status="rejected", by=rejecter, at=now, note=note
        )
        item.history.append(
            HistoryEntry(at=now, action="rejected", actor=rejecter)
        )

    updated = store.update(proposal_id, mutate)
    await _notify(ctx, "gramps://review-queue/active")
    return {"proposal": _summary(updated)}


async def gramps_get_change_feed(
    ctx: Context,
    after_id: Annotated[
        int | None,
        Field(ge=1, description="Return transactions with IDs greater than this."),
    ] = None,
    before_id: Annotated[int | None, Field(ge=1)] = None,
    since: Annotated[
        float | None, Field(gt=0, description="Unix timestamp lower bound.")
    ] = None,
    until: Annotated[
        float | None, Field(gt=0, description="Unix timestamp upper bound.")
    ] = None,
    user: list[Annotated[str, Field(min_length=1, max_length=100)]] | None = None,
    page: Page = 1,
    pagesize: PageSize = 20,
    include_changes: Annotated[
        bool, Field(description="Include full old/new object states.")
    ] = False,
) -> dict[str, Any]:
    """Poll Gramps transaction history for changes."""

    params: dict[str, Any] = {
        "page": page,
        "pagesize": pagesize,
        "sort": "id" if after_id is not None else "-id",
        "old": str(include_changes).lower(),
        "new": str(include_changes).lower(),
    }
    if after_id is not None:
        params["after_id"] = after_id
    if before_id is not None:
        params["before_id"] = before_id
    if since is not None:
        params["after"] = since
    if until is not None:
        params["before"] = until
    if user:
        params["user"] = ",".join(user)
    payload = await client(ctx).get_list(
        "/api/transactions/history/", params=params
    )
    result = pagination(page, pagesize, payload)
    ids: list[int] = []
    for item in result["items"]:
        if isinstance(item, dict):
            value = item.get("id")
            if isinstance(value, int):
                ids.append(value)
    result["next_after_id"] = max(ids) if ids else after_id
    result["latest_id"] = max(ids) if ids else after_id
    return result


async def gramps_apply_proposal(
    ctx: Context,
    proposal_id: ProposalId,
    confirm: Annotated[
        bool,
        Field(description="Must be true after reviewing the proposal."),
    ] = False,
    interactive_confirm: Annotated[
        bool,
        Field(description="Ask the client to confirm interactively."),
    ] = False,
    force: Annotated[
        bool,
        Field(description="Apply even if the captured ETag no longer matches."),
    ] = False,
    actor: Annotated[str | None, Field(max_length=100)] = None,
) -> dict[str, Any]:
    """Apply an approved proposal to the tree. Requires write access."""

    config = ctx.request_context.lifespan_context.get("server_config", {})
    if not config.get("writes_enabled"):
        raise ToolError("Applying proposals requires GRAMPS_MCP_ENABLE_WRITES=true")
    if not confirm:
        raise ToolError(
            "Applying a proposal requires confirm=true after reviewing it."
        )
    store = _store(ctx)
    proposal = _proposal_or_error(store, proposal_id)
    _check_integrity(proposal)
    if proposal.status == "applied":
        return {
            "proposal": _summary(proposal),
            "already_applied": True,
        }
    if proposal.status == "conflict" and not force:
        raise ToolError(
            "This proposal conflicts with the current tree. "
            "Review it and retry with force=true, or create a new proposal."
        )
    if proposal.status not in {"approved", "failed", "conflict"}:
        raise ToolError(
            f"Proposal must be approved before applying (status: {proposal.status})"
        )
    applier = _actor(ctx, actor)
    now = _now()

    def mark_applying(item: Proposal) -> None:
        if item.status == "conflict" and not force:
            raise ToolError("This proposal has an unresolved conflict")
        if item.status not in {"approved", "failed", "conflict"}:
            raise ToolError(
                f"Proposal must be approved before applying (status: {item.status})"
            )
        item.status = "applying"
        item.apply = ApplyRecord(
            attempted_at=now,
            attempted_by=applier,
            forced=force,
        )
        item.history.append(
            HistoryEntry(at=now, action="apply_started", actor=applier)
        )

    proposal = store.update(proposal_id, mark_applying)
    await ctx.report_progress(0, 3, "Applying proposal")
    try:
        if proposal.operation == "create":
            result = await _create(
                ctx,
                cast(WritableObjectType, proposal.object_type),
                proposal.data,
            )
        elif proposal.operation == "update":
            if not proposal.handle:
                raise ToolError("Update proposal is missing its handle")
            result = await _update(
                ctx,
                cast(WritableObjectType, proposal.object_type),
                proposal.handle,
                proposal.data,
                proposal.merge,
                expected_etag=proposal.base.etag if proposal.base else None,
                force=force,
            )
        else:
            if not proposal.handle or not proposal.related_handle:
                raise ToolError("Merge proposal is missing its handles")
            result = await _merge_objects(
                ctx,
                proposal.object_type,  # type: ignore[arg-type]
                proposal.handle,
                proposal.related_handle,
                family_merger=bool(
                    proposal.merge_options.get("family_merger", True)
                ),
                phoenix_father_handle=proposal.merge_options.get(
                    "phoenix_father_handle"
                ),
                phoenix_mother_handle=proposal.merge_options.get(
                    "phoenix_mother_handle"
                ),
                expected_phoenix_etag=(
                    proposal.base.phoenix_etag if proposal.base else None
                ),
                expected_titanic_etag=(
                    proposal.base.titanic_etag if proposal.base else None
                ),
                force=force,
            )
    except ETagConflictError as exc:
        etag_error = exc

        def mark_conflict(item: Proposal) -> None:
            item.status = "conflict"
            if item.apply is None:
                item.apply = ApplyRecord(
                    attempted_at=now, attempted_by=applier, forced=force
                )
            item.apply.conflict = {
                "object_type": etag_error.object_type,
                "handle": etag_error.handle,
                "expected": etag_error.expected,
                "actual": etag_error.actual,
            }
            item.history.append(
                HistoryEntry(at=_now(), action="conflict", actor=applier)
            )

        store.update(proposal_id, mark_conflict)
        await _notify(ctx, "gramps://review-queue/active")
        raise ToolError(str(etag_error)) from etag_error
    except GrampsApiError as exc:
        api_error = exc
        if api_error.status_code in {409, 412}:
            def mark_api_conflict(item: Proposal) -> None:
                item.status = "conflict"
                if item.apply is None:
                    item.apply = ApplyRecord(
                        attempted_at=now, attempted_by=applier, forced=force
                    )
                item.apply.conflict = {"status_code": api_error.status_code}
                item.history.append(
                    HistoryEntry(at=_now(), action="conflict", actor=applier)
                )

            store.update(proposal_id, mark_api_conflict)
            await _notify(ctx, "gramps://review-queue/active")
        else:
            def mark_failed(item: Proposal) -> None:
                item.status = "failed"
                if item.apply is None:
                    item.apply = ApplyRecord(
                        attempted_at=now, attempted_by=applier, forced=force
                    )
                item.apply.error = str(api_error)
                item.history.append(
                    HistoryEntry(at=_now(), action="failed", actor=applier)
                )

            store.update(proposal_id, mark_failed)
            await _notify(ctx, "gramps://review-queue/active")
        raise
    except Exception as exc:
        unexpected = exc

        def mark_error(item: Proposal) -> None:
            item.status = "failed"
            if item.apply is None:
                item.apply = ApplyRecord(
                    attempted_at=now, attempted_by=applier, forced=force
                )
            item.apply.error = f"{type(unexpected).__name__}: {unexpected}"
            item.history.append(
                HistoryEntry(at=_now(), action="failed", actor=applier)
            )

        store.update(proposal_id, mark_error)
        await _notify(ctx, "gramps://review-queue/active")
        raise

    def mark_applied(item: Proposal) -> None:
        item.status = "applied"
        if item.apply is None:
            item.apply = ApplyRecord(
                attempted_at=now, attempted_by=applier, forced=force
            )
        item.apply.applied_at = _now()
        item.apply.result = result
        item.history.append(
            HistoryEntry(at=_now(), action="applied", actor=applier)
        )

    updated = store.update(proposal_id, mark_applied)
    await ctx.report_progress(3, 3, "Proposal applied")
    await _notify(ctx, "gramps://review-queue/active", "gramps://recent-changes/0")
    return {"proposal": _summary(updated), "result": result}


REVIEW_READ_TOOLS = [
    gramps_list_proposals,
    gramps_get_proposal,
    gramps_get_change_feed,
]
REVIEW_LOCAL_WRITE_TOOLS = [
    gramps_propose_create,
    gramps_propose_update,
    gramps_propose_merge,
    gramps_comment_proposal,
    gramps_approve_proposal,
    gramps_reject_proposal,
]
REVIEW_APPLY_TOOLS = [gramps_apply_proposal]

REVIEW_TITLES = {
    "gramps_propose_create": "Propose a new record",
    "gramps_propose_update": "Propose an update",
    "gramps_propose_merge": "Propose a merge",
    "gramps_list_proposals": "List change proposals",
    "gramps_get_proposal": "Get a change proposal",
    "gramps_comment_proposal": "Comment on a proposal",
    "gramps_approve_proposal": "Approve a proposal",
    "gramps_reject_proposal": "Reject a proposal",
    "gramps_get_change_feed": "Poll the change feed",
    "gramps_apply_proposal": "Apply a proposal",
}


def register_review_tools(
    mcp: MCPServer,
    *,
    toolsets: frozenset[str] = frozenset({"all"}),
    writes_enabled: bool = False,
    admin_enabled: bool = False,
) -> None:
    def enabled(name: str) -> bool:
        return tool_enabled(
            name,
            toolsets=toolsets,
            writes_enabled=writes_enabled,
            admin_enabled=admin_enabled,
            extra_write_names=REVIEW_WRITE_TOOL_NAMES,
        )

    for func in REVIEW_READ_TOOLS:
        if enabled(func.__name__):
            mcp.tool(
                name=func.__name__,
                title=REVIEW_TITLES[func.__name__],
                description=func.__doc__,
                annotations=READ_ONLY,
            )(tool_errors(func))
    for func in REVIEW_LOCAL_WRITE_TOOLS:
        if enabled(func.__name__):
            mcp.tool(
                name=func.__name__,
                title=REVIEW_TITLES[func.__name__],
                description=func.__doc__,
                annotations=LOCAL_WRITE,
            )(audit_tool(tool_errors(func)))
    for func in REVIEW_APPLY_TOOLS:
        if enabled(func.__name__):
            mcp.tool(
                name=func.__name__,
                title=REVIEW_TITLES[func.__name__],
                description=func.__doc__,
                annotations=UPDATE,
            )(audit_tool(tool_errors(func)))
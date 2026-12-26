"""Local review workflow.

Three tools are read-only (``list``, ``get``, change feed), six change only
local review state (propose/comment/approve/reject), and one applies a
proposal to Gramps. The local-write tools are available on the read-only
server; ``gramps_apply_proposal`` requires the write gate.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import secrets
from contextlib import suppress
from datetime import datetime, timezone
from typing import Annotated, Any, Literal, cast
from urllib.parse import quote

import httpx
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from .audit import audit_tool
from .client import GrampsApiError
from .extras_write import MergeType, _merge_objects
from .merge import (
    WORKBENCH_PLAN_KEY,
    _find_transaction_id,
    _plan_matches_records,
    build_undo_plan,
    execute_merge_plan,
    plan_from_records,
    prepare_from_plan,
    record_fingerprint,
    validate_plan_envelope,
)
from .review_store import (
    MAX_COMMENTS,
    MAX_DATA_BYTES,
    STALE_APPLYING_AFTER,
    ApplyAttemptError,
    ApplyRecord,
    BaseState,
    Comment,
    Decision,
    HistoryEntry,
    Proposal,
    ReviewStore,
    new_attempt_id,
    new_client_handle,
    new_proposal_id,
    sort_timestamp,
)
from .shared import (
    CLASS_NAMES,
    DESTRUCTIVE_WRITE,
    LOCAL_WRITE,
    OBJECT_PATHS,
    READ_ONLY,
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
from .tool_catalog import compose_description
from .toolsets import tool_enabled
from .write_journal import current_recorder
from .write_safety import journal_tool
from .writes import (
    ETagConflictError,
    _READ_ONLY_FIELDS,
    _create,
    _diff,
    _merge,
    _normalize,
    _summary as _write_summary,
    _update,
)

logger = logging.getLogger(__name__)

# Tests shorten this to exercise heartbeat failure handling.
HEARTBEAT_MIN_INTERVAL = 1.0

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
    "needs_reconciliation",
    "all",
]

# Applying can delete records (merge) or replace values (update), so it is
# destructive even though the proposal itself is reviewed locally first.
APPLY_ANNOTATIONS = DESTRUCTIVE_WRITE


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _store(ctx: Context) -> Any:
    from .tenancy import active_review_store

    return active_review_store(ctx)


def _actor(ctx: Context, value: str | None) -> str:
    from .collaboration import authenticated_actor_label

    authenticated = authenticated_actor_label(ctx)
    if authenticated is not None:
        return authenticated[:100]
    if value and value.strip():
        return value.strip()[:100]
    return settings(ctx).review_actor


def _title(operation: str, object_type: str, handle: str | None = None) -> str:
    suffix = f" {handle}" if handle else ""
    return f"{operation.title()} {object_type}{suffix}"


async def _proposal_or_error(
    ctx: Context, store: ReviewStore, proposal_id: str
) -> Proposal:
    proposal = store.get(proposal_id)
    if proposal is None:
        raise ToolError(f"Proposal {proposal_id} not found")
    await _emit_stale_recovery(ctx, proposal)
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
        "revision": proposal.revision,
        "decision": proposal.decision.model_dump() if proposal.decision else None,
        "comment_count": len(proposal.comments),
        "apply_attempt_count": len(proposal.apply_history)
        + (1 if proposal.apply is not None else 0),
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
        "apply_history": [entry.model_dump() for entry in proposal.apply_history],
        "history": [entry.model_dump() for entry in proposal.history],
    }


def _check_data_size(data: dict[str, Any]) -> None:
    if len(json.dumps(data, separators=(",", ":")).encode()) > MAX_DATA_BYTES:
        raise ToolError("Proposal data exceeds the 256 KiB limit")


async def _notify(
    ctx: Context,
    *uris: str,
    proposal: Proposal | None = None,
    action: str | None = None,
) -> None:
    from .notifications import publish_scoped, scope_for_context

    if proposal is not None and action is not None:
        from .collaboration import notify_review_event

        handled = await notify_review_event(
            ctx, proposal=proposal, action=action, uris=uris
        )
        if handled:
            return
    scope = scope_for_context(ctx)
    if scope is None:
        # Multi-user request without a resolved identity: never broadcast.
        return
    for uri in uris:
        try:
            await publish_scoped(scope, uri, ctx=ctx)
        except Exception:
            pass


async def _emit_review_event(
    ctx: Context,
    proposal: Proposal,
    *,
    action: str,
    status: str | None = None,
    previous_status: str | None = None,
    occurred_at: str | None = None,
) -> None:
    """Best-effort monitoring hook; never fails a review operation."""

    try:
        from .monitoring import emit_review_status

        await emit_review_status(
            ctx,
            proposal_id=proposal.id,
            action=action,
            status=status or proposal.status,
            previous_status=previous_status,
            operation=proposal.operation,
            object_type=proposal.object_type,
            handle=proposal.handle or proposal.client_handle,
            occurred_at=occurred_at,
        )
    except Exception:
        pass


async def _emit_stale_recovery(ctx: Context, proposal: Proposal) -> None:
    """Emit once for a recovery performed by ReviewStore's stale-lease check."""

    if not proposal.history:
        return
    entry = proposal.history[-1]
    if entry.action != "recovered_stale_apply":
        return
    await _emit_review_event(
        ctx,
        proposal,
        action="recovered_stale_apply",
        status=proposal.status,
        previous_status="applying",
        occurred_at=entry.at,
    )


def _current_etag(response: Any) -> str | None:
    return response.headers.get("ETag") if response is not None else None


def _strip_current(existing: dict[str, Any]) -> dict[str, Any]:
    current = dict(existing)
    for field_name in _READ_ONLY_FIELDS | {"_class"}:
        current.pop(field_name, None)
    return current


def _proposal_handle(proposal: Proposal) -> str | None:
    if proposal.client_handle:
        return proposal.client_handle
    handle = proposal.data.get("handle")
    return handle if isinstance(handle, str) and handle else None


async def _ensure_create_handle(
    store: ReviewStore, proposal: Proposal
) -> Proposal:
    """Persist a client-generated handle before the first create attempt.

    Handles that predate the ``client_handle`` marker are never adopted:
    doing so could reconcile a proposal to an unrelated pre-existing record.
    """

    if proposal.client_handle:
        if proposal.data.get("handle") == proposal.client_handle:
            return proposal

        def repair(item: Proposal) -> None:
            item.data["handle"] = item.client_handle
            item.history.append(
                HistoryEntry(
                    at=_now(),
                    action="client_handle_restored",
                    actor="system",
                )
            )

        return store.update(proposal.id, repair)

    if proposal.apply is not None:
        # A previous version may have stored a caller-supplied handle. We
        # cannot prove ownership, so leave it for manual reconciliation.
        return proposal

    def mutate(item: Proposal) -> None:
        if not item.client_handle:
            item.client_handle = new_client_handle()
            item.data["handle"] = item.client_handle
            item.history.append(
                HistoryEntry(
                    at=_now(),
                    action="client_handle_assigned",
                    actor="system",
                )
            )

    return store.update(proposal.id, mutate)


async def _get_optional(ctx: Context, path: str) -> Any:
    try:
        return await client(ctx).get_response(path, use_cache=False)
    except GrampsApiError as exc:
        if exc.status_code == 404:
            return None
        raise


def _mark_reconciled_applied(
    store: ReviewStore,
    proposal_id: str,
    *,
    result: dict[str, Any],
    actor: str,
    details: dict[str, Any],
) -> Proposal:
    now = _now()

    def mutate(item: Proposal) -> None:
        if item.status == "applied":
            return
        if item.status not in {"needs_reconciliation", "failed"}:
            raise ToolError(
                f"Cannot reconcile a proposal with status {item.status}"
            )
        item.status = "applied"
        if item.apply is None:
            item.apply = ApplyRecord(attempted_at=now, attempted_by=actor)
        item.apply.applied_at = now
        item.apply.result = result
        item.apply.error = None
        item.apply.lease_expires_at = None
        item.history.append(
            HistoryEntry(
                at=now,
                action="reconciled",
                actor=actor,
                details=details,
            )
        )

    return store.update(proposal_id, mutate)


def _mark_reconcile_retry(
    store: ReviewStore, proposal_id: str, *, actor: str, details: dict[str, Any]
) -> Proposal:
    now = _now()

    def mutate(item: Proposal) -> None:
        if item.status != "needs_reconciliation":
            raise ToolError(
                f"Cannot retry a proposal with status {item.status}"
            )
        item.status = "approved"
        item.history.append(
            HistoryEntry(
                at=now,
                action="reconcile_retry",
                actor=actor,
                details=details,
            )
        )

    return store.update(proposal_id, mutate)


def _record_matches_proposal(
    payload: Any, proposal: Proposal, handle: str
) -> bool:
    """Check that a fetched object is the record this proposal owns."""

    if not isinstance(payload, dict):
        return False
    if payload.get("handle") != handle:
        return False
    expected_class = CLASS_NAMES.get(proposal.object_type)
    return payload.get("_class") in {None, expected_class}


async def _reconcile_create(
    ctx: Context,
    store: ReviewStore,
    proposal: Proposal,
    *,
    actor: str,
) -> tuple[str, Proposal, dict[str, Any] | None]:
    """Look up the client-generated handle before any create retry.

    Only handles this server generated are reconciled automatically. A
    caller-supplied handle may already belong to an unrelated record, so it
    is never treated as proof that this proposal was applied.
    """

    handle = proposal.client_handle
    if not handle or proposal.data.get("handle") != handle:
        raise ToolError(
            "This create proposal has no verified client-generated handle, "
            "so an existing record cannot be attributed to it safely. "
            "Verify the tree manually or create a fresh proposal."
        )
    path = f"/api/{OBJECT_PATHS[proposal.object_type]}/{quote(handle, safe='')}"
    response = await _get_optional(ctx, path)
    if response is not None:
        payload = response.json()
        if not _record_matches_proposal(payload, proposal, handle):
            raise ToolError(
                f"A record exists at client handle {handle}, but it does not "
                "match this proposal. Refusing to mark the proposal applied."
            )
        # GET returns a bare object, while _write_summary expects the
        # transaction-shaped payload returned by writes.
        result = _write_summary(
            {"new": payload}, proposal.object_type, "created", handle=handle
        )
        updated = _mark_reconciled_applied(
            store,
            proposal.id,
            result=result,
            actor=actor,
            details={"handle": handle, "found": True},
        )
        return "applied", updated, result
    if proposal.status == "needs_reconciliation":
        updated = _mark_reconcile_retry(
            store,
            proposal.id,
            actor=actor,
            details={"handle": handle, "found": False},
        )
        return "retry", updated, None
    return "retry", proposal, None


async def _reconcile_merge(
    ctx: Context,
    store: ReviewStore,
    proposal: Proposal,
    *,
    actor: str,
) -> tuple[str, Proposal, dict[str, Any] | None]:
    """Reconcile a merge using positive evidence, never titanic absence alone.

    ``apply.post_started`` records intent immediately before the POST; it
    does not prove the request left the process. A crash after the marker
    write but before the POST can therefore leave the marker set with no
    merge. This narrow residual case requires manual verification of the
    tree; a POST 404 is a definite failure and is never reconciled as
    applied.
    """

    if not proposal.handle or not proposal.related_handle:
        raise ToolError("Merge proposal is missing its handles")
    phoenix_path = (
        f"/api/{OBJECT_PATHS[proposal.object_type]}/"
        f"{quote(proposal.handle, safe='')}"
    )
    titanic_path = (
        f"/api/{OBJECT_PATHS[proposal.object_type]}/"
        f"{quote(proposal.related_handle, safe='')}"
    )
    phoenix = await _get_optional(ctx, phoenix_path)
    titanic = await _get_optional(ctx, titanic_path)
    post_started = bool(proposal.apply and proposal.apply.post_started)
    if phoenix is not None and titanic is None:
        if not post_started:
            # Titanic absence alone is not evidence of a merge: the record
            # may have been deleted independently, or preflight may have
            # failed before any POST was sent.
            raise ToolError(
                "The titanic record is missing, but no merge POST was "
                "recorded for this proposal. Refusing to infer success from "
                "absence alone; verify the tree manually."
            )
        prior_result = (
            proposal.apply.result
            if proposal.apply and isinstance(proposal.apply.result, dict)
            else {}
        )
        prior_pre_raw = prior_result.get("pre_merge_update")
        prior_pre_known = isinstance(prior_pre_raw, dict)
        prior_pre: dict[str, Any] = (
            prior_pre_raw if isinstance(prior_pre_raw, dict) else {}
        )
        prior_post_raw = prior_result.get("post_merge_update")
        prior_post_known = isinstance(prior_post_raw, dict)
        prior_post: dict[str, Any] = (
            prior_post_raw if isinstance(prior_post_raw, dict) else {}
        )
        pre_transaction_id = prior_pre.get("transaction_id")
        if not isinstance(pre_transaction_id, int):
            pre_transaction_id = None
        post_transaction_id = prior_post.get("transaction_id")
        if not isinstance(post_transaction_id, int):
            post_transaction_id = None
        merge_transaction_id = await _find_transaction_id(
            ctx,
            proposal.object_type,
            proposal.related_handle,
            after_id=None,
            deleted=True,
        )
        pre_candidate: dict[str, Any] | None = None
        post_candidate: dict[str, Any] | None = None
        candidate_history_available = True
        if merge_transaction_id is not None:
            if not prior_pre_known:
                try:
                    candidate_id = await _find_transaction_id(
                        ctx,
                        proposal.object_type,
                        proposal.handle,
                        after_id=None,
                        deleted=False,
                        before_id=merge_transaction_id,
                        strict=True,
                    )
                except Exception:
                    candidate_history_available = False
                    candidate_id = None
                if candidate_id is not None:
                    pre_candidate = {
                        "transaction_id": candidate_id,
                        "role": "pre_merge_update",
                        "reason": (
                            "A phoenix update preceded the merge. It is not "
                            "included automatically because it may be an "
                            "unrelated edit; pass "
                            "pre_merge_transaction_id to include it."
                        ),
                    }
            if not prior_post_known:
                try:
                    candidate_id = await _find_transaction_id(
                        ctx,
                        proposal.object_type,
                        proposal.handle,
                        after_id=merge_transaction_id,
                        deleted=False,
                        strict=True,
                    )
                except Exception:
                    candidate_history_available = False
                    candidate_id = None
                if candidate_id is not None:
                    post_candidate = {
                        "transaction_id": candidate_id,
                        "role": "post_merge_update",
                        "reason": (
                            "A phoenix update followed the merge. It is not "
                            "included automatically because it may be an "
                            "unrelated edit; pass "
                            "post_merge_transaction_id to include it."
                        ),
                    }
        pre_performed = (
            bool(prior_pre.get("performed"))
            if prior_pre_known
            else pre_candidate is not None or not candidate_history_available
        )
        post_performed = (
            bool(prior_post.get("performed"))
            if prior_post_known
            else post_candidate is not None or not candidate_history_available
        )
        undo_plan = build_undo_plan(
            object_type=proposal.object_type,
            phoenix_handle=proposal.handle,
            titanic_handle=proposal.related_handle,
            history_available=merge_transaction_id is not None,
            merge_transaction_id=merge_transaction_id,
            pre_merge_transaction_id=pre_transaction_id,
            post_merge_transaction_id=post_transaction_id,
            pre_merge_performed=pre_performed,
            post_merge_performed=post_performed,
            pre_merge_candidate=pre_candidate,
            post_merge_candidate=post_candidate,
        )
        prior_merge_raw = prior_result.get("merge")
        prior_merge: dict[str, Any] = (
            prior_merge_raw if isinstance(prior_merge_raw, dict) else {}
        )
        phoenix_payload = phoenix.json()
        result = {
            **prior_result,
            "operation": "merged",
            "object_type": proposal.object_type,
            "phoenix_handle": proposal.handle,
            "titanic_handle": proposal.related_handle,
            "titanic_deleted": True,
            "merge": {
                "performed": True,
                "transaction_id": merge_transaction_id,
                "result": prior_merge.get("result"),
            },
            "pre_merge_update": prior_pre
            or {
                "performed": False,
                "fields": [],
                "transaction_id": None,
            },
            "post_merge_update": prior_post
            or {
                "performed": False,
                "fields": [],
                "transaction_id": None,
                "changes": [],
            },
            "phoenix": (
                phoenix_payload
                if isinstance(phoenix_payload, dict)
                else prior_result.get("phoenix")
            ),
            "undo_plan": undo_plan,
            "warnings": [],
            "reconciled": True,
        }
        for key in (
            "ambiguous",
            "retry_safe",
            "error",
            "reason",
            "conflict",
            "status_code",
        ):
            result.pop(key, None)
        updated = _mark_reconciled_applied(
            store,
            proposal.id,
            result=result,
            actor=actor,
            details={"titanic_present": False, "post_started": True},
        )
        return "applied", updated, result
    if phoenix is None:
        raise ToolError(
            "The surviving phoenix record is missing; refusing to retry the merge"
        )
    if titanic is not None:
        if proposal.status == "needs_reconciliation":
            updated = _mark_reconcile_retry(
                store,
                proposal.id,
                actor=actor,
                details={"titanic_present": True},
            )
            return "retry", updated, None
        return "retry", proposal, None
    raise ToolError("Could not reconcile the merge outcome")


async def _reconcile_proposal(
    ctx: Context,
    store: ReviewStore,
    proposal: Proposal,
    *,
    actor: str,
) -> tuple[str, Proposal, dict[str, Any] | None]:
    if proposal.operation == "create":
        return await _reconcile_create(ctx, store, proposal, actor=actor)
    if proposal.operation == "merge":
        return await _reconcile_merge(ctx, store, proposal, actor=actor)
    if proposal.status == "needs_reconciliation":
        updated = _mark_reconcile_retry(
            store, proposal.id, actor=actor, details={"operation": "update"}
        )
        return "retry", updated, None
    return "retry", proposal, None


def _force_token(*parts: str) -> str:
    digest = hashlib.sha256("\0".join(parts).encode()).hexdigest()
    return f"force_{digest}"


async def _force_preview(
    ctx: Context, proposal: Proposal
) -> tuple[str, dict[str, Any], dict[str, Any]]:
    """Fetch current state and build the diff a forced apply would write."""

    if proposal.operation == "update":
        if not proposal.handle:
            raise ToolError("Update proposal is missing its handle")
        path = (
            f"/api/{OBJECT_PATHS[proposal.object_type]}/"
            f"{quote(proposal.handle, safe='')}"
        )
        response = await client(ctx).get_response(path, use_cache=False)
        payload = response.json()
        if not isinstance(payload, dict):
            raise ToolError(
                f"Could not read {proposal.object_type} {proposal.handle}"
            )
        etag = _current_etag(response)
        if not etag:
            raise ToolError(
                "Gramps Web did not return an ETag for this object. "
                "Forced apply requires ETag support; create a fresh proposal."
            )
        current = _strip_current(payload)
        updates = _normalize(
            proposal.data,
            cast(WritableObjectType, proposal.object_type),
            proposal.handle,
        )
        if proposal.merge:
            merged = _merge(current, updates)
            merged["_class"] = CLASS_NAMES[proposal.object_type]
            merged["handle"] = proposal.handle
        else:
            merged = updates
        changes = _diff(
            current,
            {key: value for key, value in merged.items() if key != "_class"},
        )
        token = _force_token(
            "update",
            proposal.id,
            proposal.compute_hash(),
            proposal.handle,
            etag,
        )
        return (
            token,
            {"changes": changes, "object": merged},
            {"handle": proposal.handle, "etag": etag},
        )
    if proposal.operation == "merge":
        if not proposal.handle or not proposal.related_handle:
            raise ToolError("Merge proposal is missing its handles")
        states: dict[str, Any] = {}
        for label, handle in (
            ("phoenix", proposal.handle),
            ("titanic", proposal.related_handle),
        ):
            response = await client(ctx).get_response(
                f"/api/{OBJECT_PATHS[proposal.object_type]}/"
                f"{quote(handle, safe='')}",
                use_cache=False,
            )
            payload = response.json()
            if not isinstance(payload, dict):
                raise ToolError(
                    f"Could not read {proposal.object_type} {handle}"
                )
            etag = _current_etag(response)
            if not etag:
                raise ToolError(
                    "Gramps Web did not return an ETag for "
                    f"{proposal.object_type} {handle}. Forced apply requires "
                    "ETag support; create a fresh proposal."
                )
            states[label] = {
                "handle": handle,
                "gramps_id": payload.get("gramps_id"),
                "etag": etag,
            }
        token = _force_token(
            "merge",
            proposal.id,
            proposal.compute_hash(),
            proposal.handle,
            states["phoenix"]["etag"],
            proposal.related_handle,
            states["titanic"]["etag"],
        )
        preview = {
            "phoenix": states["phoenix"],
            "titanic": states["titanic"],
            "warning": (
                "Merging deletes the titanic record and rewrites references. "
                "Review the current records before re-confirming."
            ),
        }
        return token, preview, states
    raise ToolError("Force re-confirmation is only supported for update/merge")


def _is_ambiguous_create_failure(exc: Exception) -> bool:
    """Return whether a failed create POST might still have reached Gramps."""

    if isinstance(exc, GrampsApiError):
        code = exc.status_code
        if code is None:
            # No HTTP response means no request was sent (for example
            # missing credentials), so the write cannot have happened.
            return False
        if code in {408, 409, 425, 429}:
            return True
        return code >= 500
    if isinstance(exc, (httpx.HTTPError, OSError, TimeoutError)):
        return True
    if isinstance(exc, (ValueError, ToolError, ApplyAttemptError)):
        return False
    return True


def _is_ambiguous_merge_failure(exc: Exception) -> bool:
    if isinstance(exc, GrampsApiError):
        code = exc.status_code
        if code is None:
            return False
        # A 404 from the merge POST means the endpoint/record was not
        # there, so no merge ran. It is a definite failure, not an
        # ambiguous outcome.
        if code in {408, 425, 429}:
            return True
        return code >= 500
    if isinstance(exc, (httpx.HTTPError, OSError, TimeoutError)):
        return True
    if isinstance(exc, (ValueError, ToolError, ApplyAttemptError)):
        return False
    return True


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
    if normalized.get("handle"):
        raise ToolError(
            "Create proposals do not accept a caller-supplied handle. "
            "A client-generated handle is assigned automatically so retries "
            "cannot adopt a pre-existing record."
        )
    # Persist the handle now so an ambiguous POST can be reconciled by GET
    # and retried without creating a second record.
    client_handle = new_client_handle()
    normalized["handle"] = client_handle
    now = _now()
    author = _actor(ctx, actor)
    proposal = Proposal(
        id=new_proposal_id(),
        operation="create",
        status="pending",
        object_type=object_type,
        client_handle=client_handle,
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
    await _emit_review_event(
        ctx, stored, action="created", status="pending"
    )
    await _notify(
        ctx,
        "gramps://review-queue/active",
        proposal=stored,
        action="created",
    )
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
    response = await client(ctx).get_response(path, use_cache=False)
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
    await _emit_review_event(
        ctx, stored, action="created", status="pending"
    )
    await _notify(
        ctx,
        "gramps://review-queue/active",
        proposal=stored,
        action="created",
    )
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
    workbench: Annotated[
        bool,
        Field(
            description=(
                "Build a field-level plan and use the safe merge engine on apply."
            )
        ),
    ] = False,
    choices: Annotated[
        dict[str, Literal["phoenix", "titanic", "union"]] | None,
        Field(description="Field choices for a workbench merge."),
    ] = None,
    values: Annotated[
        dict[str, Any] | None,
        Field(description="Explicit field values; overrides choices."),
    ] = None,
    merge_plan: Annotated[
        dict[str, Any] | None,
        Field(description="Plan returned by gramps_plan_merge."),
    ] = None,
    preserve_non_surviving_names: bool = True,
) -> dict[str, Any]:
    """Propose merging two records, capturing both current ETags.

    With ``workbench=true`` (or choices/values/merge_plan), the proposal
    stores a field-level plan and applies it through the safe merge engine.
    """

    if phoenix_handle == titanic_handle:
        raise ToolError("Phoenix and titanic handles must be different")
    workbench_requested = bool(
        workbench or choices or values or merge_plan is not None
    )
    if merge_plan is not None and (choices or values):
        raise ToolError("merge_plan is mutually exclusive with choices and values")
    if merge_plan is not None and (
        family_merger is not True
        or phoenix_father_handle is not None
        or phoenix_mother_handle is not None
        or preserve_non_surviving_names is not True
    ):
        raise ToolError(
            "merge_plan already contains plan-level options; do not supply "
            "family_merger, parent handles, or preserve_non_surviving_names"
        )
    await ctx.report_progress(0, 2, "Reading records to merge")
    states: dict[str, Any] = {}
    for label, handle in (
        ("phoenix", phoenix_handle),
        ("titanic", titanic_handle),
    ):
        http_response = await client(ctx).get_response(
            f"/api/{OBJECT_PATHS[object_type]}/{quote(handle, safe='')}",
            use_cache=False,
        )
        payload = http_response.json()
        if not isinstance(payload, dict):
            raise ToolError(f"Could not read {object_type} {handle}")
        etag = _current_etag(http_response)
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
            "payload": payload,
        }
    now = _now()
    author = _actor(ctx, actor)
    merge_options: dict[str, Any] = {
        "family_merger": family_merger,
        "phoenix_father_handle": phoenix_father_handle,
        "phoenix_mother_handle": phoenix_mother_handle,
    }
    preview: dict[str, Any] = {
        "phoenix": {
            "handle": phoenix_handle,
            "gramps_id": states["phoenix"]["gramps_id"],
        },
        "titanic": {
            "handle": titanic_handle,
            "gramps_id": states["titanic"]["gramps_id"],
        },
    }
    response: dict[str, Any] = {}
    if workbench_requested:
        if merge_plan is not None:
            validate_plan_envelope(merge_plan)
            if merge_plan.get("object_type") != object_type:
                raise ToolError("merge_plan.object_type does not match object_type")
            if merge_plan.get("phoenix_handle") != phoenix_handle:
                raise ToolError(
                    "merge_plan.phoenix_handle does not match phoenix_handle"
                )
            if merge_plan.get("titanic_handle") != titanic_handle:
                raise ToolError(
                    "merge_plan.titanic_handle does not match titanic_handle"
                )
            if not _plan_matches_records(
                merge_plan,
                states["phoenix"]["payload"],
                states["titanic"]["payload"],
            ):
                for label in ("phoenix", "titanic"):
                    expected = merge_plan.get(f"{label}_fingerprint")
                    current = record_fingerprint(states[label]["payload"])
                    if expected != current:
                        raise ETagConflictError(
                            object_type,
                            states[label]["handle"],
                            merge_plan.get(f"{label}_etag"),
                            states[label]["etag"],
                        )
            prepared = prepare_from_plan(
                merge_plan,
                states["phoenix"]["payload"],
                states["titanic"]["payload"],
                phoenix_etag=states["phoenix"]["etag"],
                titanic_etag=states["titanic"]["etag"],
            )
        else:
            prepared = plan_from_records(
                object_type,
                states["phoenix"]["payload"],
                states["titanic"]["payload"],
                phoenix_etag=states["phoenix"]["etag"],
                titanic_etag=states["titanic"]["etag"],
                choices=choices,
                values=values,
                family_merger=family_merger,
                phoenix_father_handle=phoenix_father_handle,
                phoenix_mother_handle=phoenix_mother_handle,
                preserve_non_surviving_names=preserve_non_surviving_names,
            )
        merge_options[WORKBENCH_PLAN_KEY] = prepared.plan
        preview.update(
            {
                "workbench": True,
                "fields": prepared.fields,
                "changes": prepared.changes,
                "result_preview": prepared.result_preview,
                "warnings": prepared.warnings,
                "unresolved_conflicts": prepared.unresolved_conflicts,
                "acknowledgement_required": bool(
                    prepared.unresolved_conflicts
                ),
            }
        )
        _check_data_size(
            {"plan": prepared.plan, "preview": preview}
        )
        response = {
            "workbench": True,
            "plan": prepared.plan,
            "unresolved_conflicts": prepared.unresolved_conflicts,
        }
    proposal = Proposal(
        id=new_proposal_id(),
        operation="merge",
        status="pending",
        object_type=object_type,
        handle=phoenix_handle,
        related_handle=titanic_handle,
        merge_options=merge_options,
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
        preview=preview,
        history=[HistoryEntry(at=now, action="created", actor=author)],
    )
    await ctx.report_progress(1, 2, "Saving proposal")
    stored = _store(ctx).create(proposal)
    await ctx.report_progress(2, 2, "Proposal saved")
    await _emit_review_event(
        ctx, stored, action="created", status="pending"
    )
    await _notify(
        ctx,
        "gramps://review-queue/active",
        proposal=stored,
        action="created",
    )
    return {"proposal": _summary(stored), **response}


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
    for proposal in proposals:
        await _emit_stale_recovery(ctx, proposal)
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
    filtered.sort(key=lambda item: sort_timestamp(item.updated_at), reverse=True)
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

    proposal = await _proposal_or_error(ctx, _store(ctx), proposal_id)
    result = _detail(proposal)
    if check_current and proposal.operation == "update" and proposal.handle:
        response = await client(ctx).get_response(
            f"/api/{OBJECT_PATHS[proposal.object_type]}/{quote(proposal.handle, safe='')}",
            use_cache=False,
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
                f"/api/{OBJECT_PATHS[proposal.object_type]}/{quote(handle, safe='')}",
                use_cache=False,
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
    expected_revision: Annotated[int | None, Field(ge=1)] = None,
) -> dict[str, Any]:
    """Add a local comment to a proposal."""

    store = _store(ctx)
    proposal = await _proposal_or_error(ctx, store, proposal_id)
    _check_integrity(proposal)
    comment_author = _actor(ctx, author)
    now = _now()
    comment_id = f"cmt_{secrets.token_hex(8)}"

    def mutate(item: Proposal) -> None:
        if len(item.comments) >= MAX_COMMENTS:
            raise ToolError("This proposal has reached the 500-comment limit")
        item.comments.append(
            Comment(
                id=comment_id,
                author=comment_author,
                text=text,
                created_at=now,
            )
        )
        item.history.append(
            HistoryEntry(at=now, action="commented", actor=comment_author)
        )

    updated = store.update(
        proposal_id, mutate, expected_revision=expected_revision
    )
    from .collaboration import audit_action, record_comment_mentions

    try:
        record_comment_mentions(
            ctx, proposal=updated, comment_id=comment_id, text=text
        )
    except Exception:
        pass
    audit_action(
        ctx,
        "proposal_commented",
        object_type="proposal",
        object_id=proposal_id,
        details={"comment_id": comment_id},
    )
    await _emit_review_event(
        ctx, updated, action="commented", status=updated.status
    )
    await _notify(
        ctx,
        "gramps://review-queue/active",
        proposal=updated,
        action="commented",
    )
    return {"proposal": _summary(updated)}


async def gramps_approve_proposal(
    ctx: Context,
    proposal_id: ProposalId,
    note: Annotated[str, Field(max_length=1000)] = "",
    actor: Annotated[str | None, Field(max_length=100)] = None,
    expected_revision: Annotated[int | None, Field(ge=1)] = None,
) -> dict[str, Any]:
    """Mark a proposal approved for application."""

    from .collaboration import require_role

    require_role(ctx, "reviewer")
    store = _store(ctx)
    proposal = await _proposal_or_error(ctx, store, proposal_id)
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

    updated = store.update(
        proposal_id, mutate, expected_revision=expected_revision
    )
    from .collaboration import audit_action

    audit_action(
        ctx,
        "proposal_approved",
        object_type="proposal",
        object_id=proposal_id,
        details={"note": note},
    )
    await _emit_review_event(
        ctx,
        updated,
        action="approved",
        status="approved",
        previous_status="pending",
    )
    await _notify(
        ctx,
        "gramps://review-queue/active",
        proposal=updated,
        action="approved",
    )
    return {"proposal": _summary(updated)}


async def gramps_reject_proposal(
    ctx: Context,
    proposal_id: ProposalId,
    note: Annotated[str, Field(max_length=1000)] = "",
    actor: Annotated[str | None, Field(max_length=100)] = None,
    expected_revision: Annotated[int | None, Field(ge=1)] = None,
) -> dict[str, Any]:
    """Reject a proposal."""

    from .collaboration import require_role

    require_role(ctx, "reviewer")
    store = _store(ctx)
    proposal = await _proposal_or_error(ctx, store, proposal_id)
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

    updated = store.update(
        proposal_id, mutate, expected_revision=expected_revision
    )
    from .collaboration import audit_action

    audit_action(
        ctx,
        "proposal_rejected",
        object_type="proposal",
        object_id=proposal_id,
        details={"note": note},
    )
    await _emit_review_event(
        ctx,
        updated,
        action="rejected",
        status="rejected",
        previous_status=proposal.status,
    )
    await _notify(
        ctx,
        "gramps://review-queue/active",
        proposal=updated,
        action="rejected",
    )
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
    reconcile: Annotated[
        bool,
        Field(
            description=(
                "Verify an interrupted create/merge by GET before retrying."
            )
        ),
    ] = False,
    force_token: Annotated[
        str | None,
        Field(
            max_length=128,
            description=(
                "Token returned by a forced-apply preview. Required to "
                "re-confirm a forced apply after reviewing the fresh diff."
            ),
        ),
    ] = None,
    acknowledge_conflicts: Annotated[
        bool,
        Field(
            description=(
                "Apply a workbench merge plan that has unresolved field "
                "conflicts."
            )
        ),
    ] = False,
    actor: Annotated[str | None, Field(max_length=100)] = None,
    idempotency_key: Annotated[
        str | None,
        Field(
            max_length=128,
            description="Replay-safe key scoped to this tool.",
        ),
    ] = None,
    auto_backup: Annotated[
        bool | None,
        Field(
            description="Override GRAMPS_MCP_WRITE_AUTO_BACKUP for this call."
        ),
    ] = None,
    expected_revision: Annotated[int | None, Field(ge=1)] = None,
) -> dict[str, Any]:
    """Apply an approved proposal to the tree. Requires write access.

    Create proposals persist a client-generated handle before the first POST.
    If a create outcome is ambiguous, the proposal enters
    ``needs_reconciliation`` and automatic retries are refused until a GET
    confirms whether the record exists. Forced update/merge applies return a
    fresh diff and require a matching ``force_token`` before writing.
    """

    config = ctx.request_context.lifespan_context.get("server_config", {})
    if not config.get("writes_enabled"):
        raise ToolError("Applying proposals requires GRAMPS_MCP_ENABLE_WRITES=true")
    from .collaboration import require_role

    require_role(ctx, "reviewer")
    if not confirm:
        raise ToolError(
            "Applying a proposal requires confirm=true after reviewing it."
        )
    store = _store(ctx)
    proposal = await _proposal_or_error(ctx, store, proposal_id)
    _check_integrity(proposal)
    if proposal.status == "applied":
        return {
            "proposal": _summary(proposal),
            "already_applied": True,
        }
    applier = _actor(ctx, actor)

    if proposal.operation == "create" and proposal.status != "needs_reconciliation":
        proposal = await _ensure_create_handle(store, proposal)

    if proposal.status == "needs_reconciliation":
        if not reconcile:
            raise ToolError(
                "A previous apply had an ambiguous outcome. Verify the tree, "
                "then retry with reconcile=true."
            )
        previous_status = proposal.status
        outcome, proposal, reconciled_result = await _reconcile_proposal(
            ctx, store, proposal, actor=applier
        )
        if outcome == "applied":
            await _emit_review_event(
                ctx,
                proposal,
                action="reconciled",
                status="applied",
                previous_status=previous_status,
            )
            await _notify(
                ctx,
                "gramps://review-queue/active",
                "gramps://recent-changes/0",
                proposal=proposal,
                action="reconciled",
            )
            return {
                "proposal": _summary(proposal),
                "result": reconciled_result,
                "reconciled": True,
            }
        if proposal.status != previous_status:
            await _emit_review_event(
                ctx,
                proposal,
                action="reconcile_retry",
                status=proposal.status,
                previous_status=previous_status,
            )
    elif (
        proposal.operation == "create"
        and proposal.status == "failed"
        and proposal.apply is not None
    ):
        # Even a failed create may have reached Gramps (for example a lost
        # response after a 4xx). Reconcile by the persisted handle first.
        proposal = await _ensure_create_handle(store, proposal)
        previous_create_status = proposal.status
        outcome, proposal, reconciled_result = await _reconcile_create(
            ctx, store, proposal, actor=applier
        )
        if outcome == "applied":
            await _emit_review_event(
                ctx,
                proposal,
                action="reconciled",
                status="applied",
                previous_status=previous_create_status,
            )
            await _notify(
                ctx,
                "gramps://review-queue/active",
                "gramps://recent-changes/0",
                proposal=proposal,
                action="reconciled",
            )
            return {
                "proposal": _summary(proposal),
                "result": reconciled_result,
                "reconciled": True,
            }

    if proposal.status == "conflict" and not force:
        raise ToolError(
            "This proposal conflicts with the current tree. Review the current "
            "records and create a fresh proposal, or retry with force=true to "
            "receive a fresh diff for re-confirmation."
        )
    if proposal.status not in {"approved", "failed", "conflict"}:
        raise ToolError(
            f"Proposal must be approved before applying (status: {proposal.status})"
        )
    if force and proposal.operation == "update" and not proposal.merge:
        raise ToolError(
            "force=true is not supported for merge=false proposals because "
            "replacing the whole object would discard concurrent fields. "
            "Create a fresh proposal from the current object instead."
        )
    workbench_plan: dict[str, Any] | None = None
    if proposal.operation == "merge":
        candidate_plan = proposal.merge_options.get(WORKBENCH_PLAN_KEY)
        if candidate_plan is not None:
            workbench_plan = validate_plan_envelope(candidate_plan)
            if workbench_plan.get("phoenix_handle") != proposal.handle:
                raise ToolError("The stored merge plan has the wrong phoenix handle")
            if workbench_plan.get("titanic_handle") != proposal.related_handle:
                raise ToolError("The stored merge plan has the wrong titanic handle")
            if (
                workbench_plan.get("unresolved_conflicts")
                and not acknowledge_conflicts
            ):
                raise ToolError(
                    "This workbench merge has unresolved field conflicts: "
                    f"{', '.join(workbench_plan['unresolved_conflicts'])}. "
                    "Re-create the proposal with explicit choices or set "
                    "acknowledge_conflicts=true after review."
                )
    if force and proposal.operation in {"update", "merge"}:
        token, preview, current = await _force_preview(ctx, proposal)
        if force_token != token:
            return {
                "proposal": _summary(proposal),
                "requires_reconfirmation": True,
                "token_stale": force_token is not None,
                "force_token": token,
                "fresh_preview": preview,
                "current": current,
                "message": (
                    "Forced apply requires re-confirmation. Review "
                    "fresh_preview, then call again with force=true and this "
                    "force_token. Prefer creating a fresh proposal instead."
                ),
            }

    recorder = current_recorder()
    if recorder is not None:
        recorder.set_reference("proposal_id", proposal_id)
        recorder.set_reference("proposal_operation", proposal.operation)

    now = _now()
    attempt_id = new_attempt_id()
    lease_expires = (
        datetime.now(timezone.utc) + STALE_APPLYING_AFTER
    ).isoformat()

    def mark_applying(item: Proposal) -> None:
        if item.status == "conflict" and not force:
            raise ToolError("This proposal has an unresolved conflict")
        if item.status not in {"approved", "failed", "conflict"}:
            raise ToolError(
                f"Proposal must be approved before applying (status: {item.status})"
            )
        if item.operation == "create":
            if not item.client_handle:
                item.client_handle = new_client_handle()
            item.data["handle"] = item.client_handle
        if item.apply is not None:
            item.apply_history.append(item.apply)
        item.status = "applying"
        item.apply = ApplyRecord(
            attempt_id=attempt_id,
            attempted_at=now,
            attempted_by=applier,
            forced=force,
            lease_expires_at=lease_expires,
        )
        item.history.append(
            HistoryEntry(
                at=now,
                action="apply_started",
                actor=applier,
                details={"attempt_id": attempt_id},
            )
        )

    apply_previous_status = proposal.status
    proposal = store.update(
        proposal_id, mark_applying, expected_revision=expected_revision
    )
    from .collaboration import audit_action

    audit_action(
        ctx,
        "proposal_apply_started",
        object_type="proposal",
        object_id=proposal_id,
        details={"attempt_id": attempt_id, "forced": force},
    )
    await _emit_review_event(
        ctx,
        proposal,
        action="apply_started",
        status="applying",
        previous_status=apply_previous_status,
    )
    await ctx.report_progress(0, 3, "Applying proposal")

    def finish_attempt(mutator: Any) -> bool:
        # A stale-lease recovery may have superseded this attempt while the
        # network call was in flight. Never overwrite that newer state.
        try:
            store.update(
                proposal_id, mutator, expected_attempt_id=attempt_id
            )
            return True
        except ApplyAttemptError:
            return False

    async def mark_post_started() -> None:
        def mutate(item: Proposal) -> None:
            if item.apply is None:
                raise ApplyAttemptError("Apply attempt disappeared")
            item.apply.post_started = True
            item.apply.post_started_at = _now()

        store.update(proposal_id, mutate, expected_attempt_id=attempt_id)

    async def heartbeat() -> None:
        interval = max(
            STALE_APPLYING_AFTER.total_seconds() / 3, HEARTBEAT_MIN_INTERVAL
        )
        try:
            while True:
                await asyncio.sleep(interval)
                if not store.heartbeat(proposal_id, attempt_id):
                    return
        except asyncio.CancelledError:
            raise
        except Exception:
            # A heartbeat failure must never change the apply outcome.
            logger.exception(
                "Review apply heartbeat failed for %s", proposal_id
            )

    heartbeat_task = asyncio.create_task(heartbeat())
    workbench_outcome: str | None = None
    try:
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
                if workbench_plan is not None:
                    result = await execute_merge_plan(
                        ctx,
                        workbench_plan,
                        expected_phoenix_etag=(
                            proposal.base.phoenix_etag if proposal.base else None
                        ),
                        expected_titanic_etag=(
                            proposal.base.titanic_etag if proposal.base else None
                        ),
                        force=force,
                        dry_run=False,
                        acknowledge_conflicts=acknowledge_conflicts,
                        on_before_merge=mark_post_started,
                    )
                    operation = result.get("operation")
                    if operation == "aborted":
                        workbench_outcome = (
                            "conflict"
                            if result.get("conflict") is True
                            else "failed"
                        )
                    elif operation == "merge_failed":
                        if result.get("ambiguous") is True:
                            workbench_outcome = "needs_reconciliation"
                        elif result.get("conflict") is True:
                            workbench_outcome = "conflict"
                        else:
                            workbench_outcome = "failed"
                else:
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
                        before_post=mark_post_started,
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
                item.apply.lease_expires_at = None
                item.history.append(
                    HistoryEntry(at=_now(), action="conflict", actor=applier)
                )

            if finish_attempt(mark_conflict):
                await _emit_review_event(
                    ctx,
                    proposal,
                    action="conflict",
                    status="conflict",
                    previous_status="applying",
                )
            await _notify(
                ctx,
                "gramps://review-queue/active",
                proposal=proposal,
                action="conflict",
            )
            raise ToolError(str(etag_error)) from etag_error
        except GrampsApiError as exc:
            api_error = exc
            ambiguous = (
                proposal.operation == "create"
                and _is_ambiguous_create_failure(api_error)
            ) or (
                proposal.operation == "merge"
                and _is_ambiguous_merge_failure(api_error)
            )

            if ambiguous:

                def mark_unknown(item: Proposal) -> None:
                    item.status = "needs_reconciliation"
                    if item.apply is None:
                        item.apply = ApplyRecord(
                            attempted_at=now, attempted_by=applier, forced=force
                        )
                    item.apply.error = (
                        f"{api_error}. The write may have reached Gramps; "
                        "reconcile before retrying."
                    )
                    item.apply.lease_expires_at = None
                    item.history.append(
                        HistoryEntry(
                            at=_now(),
                            action="needs_reconciliation",
                            actor=applier,
                        )
                    )

                if finish_attempt(mark_unknown):
                    await _emit_review_event(
                        ctx,
                        proposal,
                        action="needs_reconciliation",
                        status="needs_reconciliation",
                        previous_status="applying",
                    )
                await _notify(
                ctx,
                "gramps://review-queue/active",
                proposal=proposal,
                action="needs_reconciliation",
            )
            elif api_error.status_code in {409, 412}:

                def mark_api_conflict(item: Proposal) -> None:
                    item.status = "conflict"
                    if item.apply is None:
                        item.apply = ApplyRecord(
                            attempted_at=now, attempted_by=applier, forced=force
                        )
                    item.apply.conflict = {"status_code": api_error.status_code}
                    item.apply.lease_expires_at = None
                    item.history.append(
                        HistoryEntry(at=_now(), action="conflict", actor=applier)
                    )

                if finish_attempt(mark_api_conflict):
                    await _emit_review_event(
                        ctx,
                        proposal,
                        action="conflict",
                        status="conflict",
                        previous_status="applying",
                    )
                await _notify(
                    ctx,
                    "gramps://review-queue/active",
                    proposal=proposal,
                    action="conflict",
                )
            else:

                def mark_failed(item: Proposal) -> None:
                    item.status = "failed"
                    if item.apply is None:
                        item.apply = ApplyRecord(
                            attempted_at=now, attempted_by=applier, forced=force
                        )
                    item.apply.error = str(api_error)
                    item.apply.lease_expires_at = None
                    item.history.append(
                        HistoryEntry(at=_now(), action="failed", actor=applier)
                    )

                if finish_attempt(mark_failed):
                    await _emit_review_event(
                        ctx,
                        proposal,
                        action="failed",
                        status="failed",
                        previous_status="applying",
                    )
                await _notify(
                    ctx,
                    "gramps://review-queue/active",
                    proposal=proposal,
                    action="failed",
                )
            raise
        except Exception as exc:
            unexpected = exc
            ambiguous = (
                proposal.operation == "create"
                and _is_ambiguous_create_failure(unexpected)
            ) or (
                proposal.operation == "merge"
                and _is_ambiguous_merge_failure(unexpected)
            )

            if ambiguous:

                def mark_unknown_error(item: Proposal) -> None:
                    item.status = "needs_reconciliation"
                    if item.apply is None:
                        item.apply = ApplyRecord(
                            attempted_at=now, attempted_by=applier, forced=force
                        )
                    item.apply.error = (
                        f"{type(unexpected).__name__}: {unexpected}. "
                        "The write may have reached Gramps; reconcile before "
                        "retrying."
                    )
                    item.apply.lease_expires_at = None
                    item.history.append(
                        HistoryEntry(
                            at=_now(),
                            action="needs_reconciliation",
                            actor=applier,
                        )
                    )

                if finish_attempt(mark_unknown_error):
                    await _emit_review_event(
                        ctx,
                        proposal,
                        action="needs_reconciliation",
                        status="needs_reconciliation",
                        previous_status="applying",
                    )
            else:

                def mark_error(item: Proposal) -> None:
                    item.status = "failed"
                    if item.apply is None:
                        item.apply = ApplyRecord(
                            attempted_at=now, attempted_by=applier, forced=force
                        )
                    item.apply.error = (
                        f"{type(unexpected).__name__}: {unexpected}"
                    )
                    item.apply.lease_expires_at = None
                    item.history.append(
                        HistoryEntry(at=_now(), action="failed", actor=applier)
                    )

                if finish_attempt(mark_error):
                    await _emit_review_event(
                        ctx,
                        proposal,
                        action="failed",
                        status="failed",
                        previous_status="applying",
                    )
            await _notify(
                ctx,
                "gramps://review-queue/active",
                proposal=proposal,
                action="failed",
            )
            raise
    finally:
        heartbeat_task.cancel()
        # A heartbeat error (including one raised while cancelling) must not
        # skip the apply result that the network call already produced.
        with suppress(asyncio.CancelledError, Exception):
            await heartbeat_task

    if workbench_outcome is not None:
        outcome = workbench_outcome

        def mark_workbench_outcome(item: Proposal) -> None:
            if outcome == "needs_reconciliation":
                item.status = "needs_reconciliation"
            elif outcome == "conflict":
                item.status = "conflict"
            else:
                item.status = "failed"
            if item.apply is None:
                item.apply = ApplyRecord(
                    attempted_at=now, attempted_by=applier, forced=force
                )
            item.apply.result = result
            item.apply.lease_expires_at = None
            if outcome == "conflict":
                item.apply.conflict = {
                    "reason": result.get("reason"),
                    "status_code": result.get("status_code"),
                    "error": result.get("error"),
                }
                action = "conflict"
            elif outcome == "needs_reconciliation":
                item.apply.error = (
                    f"{result.get('error') or 'The merge outcome is unknown'}. "
                    "The merge may have reached Gramps; reconcile before "
                    "retrying."
                )
                action = "needs_reconciliation"
            else:
                item.apply.error = str(
                    result.get("error") or "The merge failed"
                )
                action = "failed"
            item.history.append(
                HistoryEntry(at=_now(), action=action, actor=applier)
            )

        try:
            updated = store.update(
                proposal_id,
                mark_workbench_outcome,
                expected_attempt_id=attempt_id,
            )
        except ApplyAttemptError as exc:
            raise ToolError(str(exc)) from exc
        await _emit_review_event(
            ctx,
            updated,
            action=outcome,
            status=updated.status,
            previous_status="applying",
        )
        await _notify(
            ctx,
            "gramps://review-queue/active",
            proposal=updated,
            action=outcome,
        )
        response: dict[str, Any] = {
            "proposal": _summary(updated),
            "result": result,
        }
        if outcome == "conflict":
            response["conflict"] = True
        elif outcome == "needs_reconciliation":
            response["needs_reconciliation"] = True
            response["error"] = result.get("error") or (
                "The merge outcome is unknown"
            )
        else:
            response["error"] = result.get("error") or "The merge failed"
        return response

    def mark_applied(item: Proposal) -> None:
        item.status = "applied"
        if item.apply is None:
            item.apply = ApplyRecord(
                attempted_at=now, attempted_by=applier, forced=force
            )
        item.apply.applied_at = _now()
        item.apply.result = result
        item.apply.lease_expires_at = None
        item.history.append(
            HistoryEntry(at=_now(), action="applied", actor=applier)
        )

    try:
        updated = store.update(
            proposal_id, mark_applied, expected_attempt_id=attempt_id
        )
    except ApplyAttemptError as exc:
        raise ToolError(str(exc)) from exc
    await _emit_review_event(
        ctx,
        updated,
        action="applied",
        status="applied",
        previous_status="applying",
    )
    await ctx.report_progress(3, 3, "Proposal applied")
    await _notify(
        ctx,
        "gramps://review-queue/active",
        "gramps://recent-changes/0",
        proposal=updated,
        action="applied",
    )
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
    from .privacy_mode import privacy_guard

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
                description=compose_description(
                    func.__name__, func.__doc__
                ),
                annotations=READ_ONLY,
            )(tool_errors(privacy_guard(func)))
    for func in REVIEW_LOCAL_WRITE_TOOLS:
        if enabled(func.__name__):
            mcp.tool(
                name=func.__name__,
                title=REVIEW_TITLES[func.__name__],
                description=compose_description(
                    func.__name__, func.__doc__
                ),
                annotations=LOCAL_WRITE,
            )(audit_tool(tool_errors(privacy_guard(func))))
    for func in REVIEW_APPLY_TOOLS:
        if enabled(func.__name__):
            journaled = journal_tool(
                origin="review", destructive=True, requires_confirm=True
            )(func)
            mcp.tool(
                name=func.__name__,
                title=REVIEW_TITLES[func.__name__],
                description=compose_description(
                    func.__name__, func.__doc__
                ),
                annotations=APPLY_ANNOTATIONS,
            )(audit_tool(tool_errors(journaled)))
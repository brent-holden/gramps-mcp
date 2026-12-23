from __future__ import annotations

import inspect
import json
import os
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path
from typing import Any, cast

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, Field

from .shared import settings
from .write_journal import idempotency_key_hash

_SAFE_ARGUMENTS = {
    "object_type",
    "handle",
    "handles",
    "namespace",
    "transaction_id",
    "dry_run",
    "confirm",
    "interactive_confirm",
    "full",
    "extension",
    "bookmarked",
    "enabled",
    "update",
    "force",
    "background",
    "merge",
    "operation",
    "tree_id",
    "backup_id",
    "report_id",
    "format",
    "lang",
    "file_path",
    "proposal_id",
    "status",
    "actor",
    "after_id",
    "before_id",
    "include_changes",
    "check_current",
    "phoenix_handle",
    "titanic_handle",
    "phoenix_father_handle",
    "phoenix_mother_handle",
    "family_merger",
    "preserve_non_surviving_names",
    "acknowledge_conflicts",
    "choices",
    "workbench",
    "threshold",
    "limit",
    "scan_limit",
    "merge_transaction_id",
    "pre_merge_transaction_id",
    "post_merge_transaction_id",
    "reconcile",
    "confirmed_via",
    "subscription_id",
    "after_event_id",
    "through_event_id",
    "delivery_id",
    "session_id",
    "change_id",
    "change_ids",
    "plan_hash",
    "force_token",
    "source_mode",
    "source_profile",
    "detect_deletions",
    "auto_select",
    "allow_deletions",
    "allow_cascade",
    "on_conflict",
    "expected_revision",
    "include_dependencies",
    "selected",
    "action",
    "mode",
    "transaction_ids",
}


def _safe_arguments(arguments: dict[str, Any]) -> dict[str, Any]:
    safe: dict[str, Any] = {}
    for key, value in arguments.items():
        if key in _SAFE_ARGUMENTS:
            safe[key] = value
        elif key in {
            "data",
            "objects",
            "config",
            "metadata",
            "operations",
            "plan",
            "merge_plan",
            "values",
            "filter",
            "policy",
            "resolutions",
            "webhook_url",
            "webhook_secret",
        }:
            safe[key] = "<redacted>"
    return safe


def record(
    ctx: Any,
    tool: str,
    arguments: dict[str, Any],
    outcome: str,
    *,
    write_batch_id: str | None = None,
    idempotency_key_hash_value: str | None = None,
) -> None:
    """Append a redacted audit event when an audit log is configured."""

    try:
        runtime = settings(ctx)
        path = runtime.audit_log
        if path is None:
            return
        path = Path(path).expanduser()
        if path.parent and not path.parent.exists():
            path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        event = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "tool": tool,
            "arguments": _safe_arguments(arguments),
            "outcome": outcome,
        }
        if write_batch_id:
            event["write_batch_id"] = write_batch_id
        if idempotency_key_hash_value:
            event["idempotency_key_hash"] = idempotency_key_hash_value
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(event, separators=(",", ":")) + "\n")
    except Exception:
        # Auditing must never break a tool call.
        return


class _Confirmation(BaseModel):
    confirm: bool = Field(description="Approve this action?")


async def confirm_or_elicit(ctx: Any, action: str) -> None:
    """Ask the client for confirmation when interactive confirmation is on."""

    result = await ctx.elicit(
        f"Approve the Gramps write action {action!r}?", _Confirmation
    )
    if result.action != "accept" or not result.data or not result.data.confirm:
        raise ToolError("The action was not confirmed.")


def audit_tool(func):
    """Record write-tool invocations without logging payloads or secrets."""

    @wraps(func)
    async def wrapper(*args, **kwargs):
        ctx = args[0] if args else kwargs.get("ctx")
        dry_run = kwargs.get("dry_run")
        if dry_run is None:
            parameter = inspect.signature(func).parameters.get("dry_run")
            if parameter is not None and isinstance(parameter.default, bool):
                dry_run = parameter.default
        if (
            ctx is not None
            and kwargs.get("interactive_confirm")
            and not kwargs.get("confirm")
            and not dry_run
        ):
            try:
                await confirm_or_elicit(ctx, func.__name__)
            except Exception as exc:
                denied = dict(kwargs)
                denied.pop("ctx", None)
                record(ctx, func.__name__, denied, f"error:{type(exc).__name__}")
                raise
            kwargs["confirm"] = True
            kwargs_for_log = dict(kwargs)
            kwargs_for_log["confirmed_via"] = "elicitation"
        else:
            kwargs_for_log = dict(kwargs)
        # Log the effective arguments, including confirm=true set by
        # elicitation, so the audit trail matches what actually ran.
        arguments = kwargs_for_log
        arguments.pop("ctx", None)
        key_hash_value = None
        raw_key = kwargs.get("idempotency_key")
        if isinstance(raw_key, str) and raw_key:
            try:
                key_hash_value = idempotency_key_hash(
                    func.__name__, raw_key
                )
            except ValueError:
                key_hash_value = None
        try:
            result = await func(*args, **kwargs)
        except Exception as exc:
            if ctx is not None:
                record(
                    ctx,
                    func.__name__,
                    arguments,
                    f"error:{type(exc).__name__}",
                    idempotency_key_hash_value=key_hash_value,
                )
            raise
        if ctx is not None:
            outcome = "ok"
            write_batch_id = None
            if isinstance(result, dict):
                batch_id = result.get("write_batch_id")
                if isinstance(batch_id, str):
                    write_batch_id = batch_id
                operation = result.get("operation")
                if operation in {"merge_failed", "aborted"}:
                    outcome = cast(str, operation)
                elif result.get("conflict") is True:
                    outcome = "conflict"
                proposal = result.get("proposal")
                if isinstance(proposal, dict) and proposal.get("status") in {
                    "failed",
                    "conflict",
                }:
                    outcome = cast(str, proposal["status"])
            record(
                ctx,
                func.__name__,
                arguments,
                outcome,
                write_batch_id=write_batch_id,
                idempotency_key_hash_value=key_hash_value,
            )
        return result

    return wrapper

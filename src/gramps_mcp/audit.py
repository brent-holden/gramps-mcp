from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, Field

from .shared import settings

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
}


def _safe_arguments(arguments: dict[str, Any]) -> dict[str, Any]:
    safe: dict[str, Any] = {}
    for key, value in arguments.items():
        if key in _SAFE_ARGUMENTS:
            safe[key] = value
        elif key in {"data", "objects", "config", "metadata", "operations"}:
            safe[key] = "<redacted>"
    return safe


def record(ctx: Any, tool: str, arguments: dict[str, Any], outcome: str) -> None:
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
        arguments = dict(kwargs)
        arguments.pop("ctx", None)
        if (
            ctx is not None
            and kwargs.get("interactive_confirm")
            and not kwargs.get("confirm")
        ):
            await confirm_or_elicit(ctx, func.__name__)
            kwargs["confirm"] = True
        try:
            result = await func(*args, **kwargs)
        except Exception as exc:
            if ctx is not None:
                record(ctx, func.__name__, arguments, f"error:{type(exc).__name__}")
            raise
        if ctx is not None:
            record(ctx, func.__name__, arguments, "ok")
        return result

    return wrapper
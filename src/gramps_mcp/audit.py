from __future__ import annotations

import inspect
import json
import os
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path
from typing import Any, Iterator, cast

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


MAX_AUDIT_ARGUMENT_ITEMS = 100
MAX_AUDIT_ARGUMENT_STRING = 2000


def _bounded_audit_value(value: Any, *, depth: int = 0) -> Any:
    """Bound allowlisted argument values so one call cannot inflate a line."""

    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return value[:MAX_AUDIT_ARGUMENT_STRING]
    if depth >= 2:
        return "<redacted>"
    if isinstance(value, (list, tuple)):
        items = [
            _bounded_audit_value(item, depth=depth + 1)
            for item in list(value)[:MAX_AUDIT_ARGUMENT_ITEMS]
        ]
        if len(value) > MAX_AUDIT_ARGUMENT_ITEMS:
            items.append(f"<{len(value) - MAX_AUDIT_ARGUMENT_ITEMS} more>")
        return items
    if isinstance(value, dict):
        bounded: dict[str, Any] = {}
        for index, (child_key, child_value) in enumerate(value.items()):
            if index >= MAX_AUDIT_ARGUMENT_ITEMS:
                bounded["<truncated>"] = True
                break
            bounded[str(child_key)[:200]] = _bounded_audit_value(
                child_value, depth=depth + 1
            )
        return bounded
    return "<redacted>"


def _safe_arguments(arguments: dict[str, Any]) -> dict[str, Any]:
    safe: dict[str, Any] = {}
    for key, value in arguments.items():
        if key in _SAFE_ARGUMENTS:
            safe[key] = _bounded_audit_value(value)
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


_AUDIT_EVENT_FIELDS = (
    "timestamp",
    "tool",
    "outcome",
    "tenant",
    "authenticated_actor",
    "actor_issuer",
    "actor_subject",
    "write_batch_id",
    "idempotency_key_hash",
    "arguments",
)
# Safe for the on-disk audit trail but never returned by audit tools.
_AUDIT_EXPORT_ARGUMENT_DENYLIST = frozenset({"force_token"})


def _redact_value(value: Any, *, depth: int = 0) -> Any:
    """Keep primitives and bounded primitive lists; redact everything else."""

    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return value[:500]
    if depth >= 2:
        return "<redacted>"
    if isinstance(value, (list, tuple)):
        return [
            _redact_value(item, depth=depth + 1)
            for item in list(value)[:50]
            if isinstance(item, (str, int, float, bool))
        ]
    return "<redacted>"


def redact_audit_event(event: dict[str, Any]) -> dict[str, Any]:
    """Return the bounded, payload-free view exposed by audit tools.

    Unknown/additive fields are dropped rather than passed through, so a
    future writer cannot accidentally expose raw payloads or credentials.
    """

    safe: dict[str, Any] = {}
    for field in _AUDIT_EVENT_FIELDS:
        if field not in event:
            continue
        value = event[field]
        if field == "arguments":
            if isinstance(value, dict):
                safe[field] = {
                    str(key): _redact_value(item)
                    for key, item in _safe_arguments(value).items()
                    if key not in _AUDIT_EXPORT_ARGUMENT_DENYLIST
                }
            continue
        if isinstance(value, str):
            safe[field] = value[:1000]
        elif isinstance(value, (bool, int, float)) or value is None:
            safe[field] = value
    return safe


def iter_audit_events(
    path: str | Path,
    *,
    max_lines: int = 20_000,
    max_bytes: int = 8 * 1024 * 1024,
    stats: dict[str, Any] | None = None,
) -> Iterator[dict[str, Any]]:
    """Stream JSONL audit events forward with hard line/byte bounds.

    At most ``max_bytes`` of file content is consumed.  A line that would
    exceed the remaining budget is never buffered in full: the scan stops
    and reports ``truncated``.  Malformed lines and non-object JSON values
    are skipped.  ``stats`` is an optional mutable mapping updated with
    ``lines``, ``bytes``, ``skipped`` and ``truncated``.
    """

    target = Path(path)
    line_budget = max(1, int(max_lines))
    byte_budget = max(1, int(max_bytes))
    lines = 0
    bytes_read = 0
    skipped = 0
    truncated = False
    try:
        handle = target.open("rb")
    except OSError:
        if stats is not None:
            stats.update(
                {"lines": 0, "bytes": 0, "skipped": 0, "truncated": False}
            )
        return
    with handle:
        while lines < line_budget:
            remaining = byte_budget - bytes_read
            if remaining <= 0:
                truncated = bool(handle.read(1))
                break
            # readline(size) never buffers more than size bytes, so an
            # overlong line cannot exceed the remaining budget.
            raw = handle.readline(remaining + 1)
            if not raw:
                break
            if len(raw) > remaining:
                bytes_read = byte_budget
                truncated = True
                break
            lines += 1
            bytes_read += len(raw)
            try:
                event = json.loads(raw.decode("utf-8", "replace"))
            except (UnicodeError, json.JSONDecodeError):
                skipped += 1
                continue
            if not isinstance(event, dict):
                skipped += 1
                continue
            yield event
        else:
            # The line budget was reached; report whether more data remains.
            truncated = bool(handle.read(1))
    if stats is not None:
        stats.update(
            {
                "lines": lines,
                "bytes": bytes_read,
                "skipped": skipped,
                "truncated": truncated,
            }
        )


def _reverse_line_stats() -> dict[str, Any]:
    return {"lines": 0, "bytes": 0, "skipped": 0, "truncated": False}


def _reverse_lines_mmap(
    path: Path,
    *,
    max_lines: int,
    max_bytes: int,
    stats: dict[str, Any],
) -> Iterator[bytes]:
    """Yield lines newest-first using mmap, never loading an overlong line."""

    import mmap

    lines = 0
    bytes_read = 0
    skipped = 0
    truncated = False
    with path.open("rb") as handle:
        handle.seek(0, os.SEEK_END)
        size = handle.tell()
        if size <= 0:
            stats.update(_reverse_line_stats())
            return
        with mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as view:
            position = size
            if view[position - 1 : position] == b"\n":
                position -= 1
            while position > 0:
                if lines >= max_lines:
                    truncated = True
                    break
                newline = view.rfind(b"\n", 0, position)
                start = newline + 1
                length = position - start
                if length > max_bytes:
                    # Do not slice an overlong line into Python memory.
                    skipped += 1
                    truncated = True
                    lines += 1
                    position = newline if newline >= 0 else 0
                    continue
                terminator = 1 if newline >= 0 else 0
                if bytes_read + length + terminator > max_bytes:
                    truncated = True
                    break
                yield view[start:position]
                bytes_read += length + terminator
                lines += 1
                position = newline if newline >= 0 else 0
    stats.update(
        {
            "lines": lines,
            "bytes": bytes_read,
            "skipped": skipped,
            "truncated": truncated,
        }
    )


def _reverse_lines_fallback(
    path: Path,
    *,
    max_lines: int,
    max_bytes: int,
    stats: dict[str, Any],
) -> Iterator[bytes]:
    """Bounded tail read used when mmap is unavailable."""

    lines = 0
    bytes_read = 0
    skipped = 0
    truncated = False
    with path.open("rb") as handle:
        handle.seek(0, os.SEEK_END)
        size = handle.tell()
        start = max(0, size - max_bytes)
        handle.seek(start)
        data = handle.read(max_bytes)
    if start > 0:
        truncated = True
        # The first segment is a partial line unless it starts at a boundary.
        first_newline = data.find(b"\n")
        if first_newline < 0:
            stats.update(
                {
                    "lines": 0,
                    "bytes": len(data),
                    "skipped": 1,
                    "truncated": True,
                }
            )
            return
        data = data[first_newline + 1 :]
    parts = data.split(b"\n")
    if parts and parts[-1] == b"":
        parts.pop()
    for raw in reversed(parts):
        if lines >= max_lines:
            truncated = True
            break
        if len(raw) > max_bytes:
            skipped += 1
            truncated = True
            lines += 1
            continue
        if bytes_read + len(raw) + 1 > max_bytes:
            truncated = True
            break
        yield raw
        bytes_read += len(raw) + 1
        lines += 1
    stats.update(
        {
            "lines": lines,
            "bytes": bytes_read,
            "skipped": skipped,
            "truncated": truncated,
        }
    )


def iter_audit_events_reverse(
    path: str | Path,
    *,
    max_lines: int = 20_000,
    max_bytes: int = 8 * 1024 * 1024,
    stats: dict[str, Any] | None = None,
) -> Iterator[dict[str, Any]]:
    """Stream JSONL audit events newest-first with hard bounds.

    The reverse reader uses ``mmap.rfind`` so it can reach the current tail
    without scanning a large file from offset zero.  Overlong lines are
    skipped without being sliced into Python memory; the byte budget is
    enforced before any line is materialized.
    """

    target = Path(path)
    line_budget = max(1, int(max_lines))
    byte_budget = max(1, int(max_bytes))
    line_stats = _reverse_line_stats()
    parse_skipped = 0
    def parse(raw: bytes) -> dict[str, Any] | None:
        nonlocal parse_skipped
        try:
            event = json.loads(raw.decode("utf-8", "replace"))
        except (UnicodeError, json.JSONDecodeError):
            parse_skipped += 1
            return None
        if not isinstance(event, dict):
            parse_skipped += 1
            return None
        return event

    try:
        yielded = False
        try:
            lines: Iterator[bytes] = _reverse_lines_mmap(
                target,
                max_lines=line_budget,
                max_bytes=byte_budget,
                stats=line_stats,
            )
            for raw in lines:
                yielded = True
                event = parse(raw)
                if event is not None:
                    yield event
        except (OSError, ValueError):
            if yielded:
                # Never restart from the fallback after partial output.
                line_stats["truncated"] = True
            else:
                line_stats = _reverse_line_stats()
                for raw in _reverse_lines_fallback(
                    target,
                    max_lines=line_budget,
                    max_bytes=byte_budget,
                    stats=line_stats,
                ):
                    event = parse(raw)
                    if event is not None:
                        yield event
    except OSError:
        line_stats = _reverse_line_stats()
    if stats is not None:
        stats.update(
            {
                "lines": int(line_stats.get("lines", 0) or 0),
                "bytes": int(line_stats.get("bytes", 0) or 0),
                "skipped": int(line_stats.get("skipped", 0) or 0)
                + parse_skipped,
                "truncated": bool(line_stats.get("truncated")),
            }
        )


def read_audit_events(
    path: str | Path,
    *,
    limit: int = 100,
    max_lines: int = 20_000,
    max_bytes: int = 8 * 1024 * 1024,
) -> tuple[list[dict[str, Any]], bool]:
    """Return the most recent ``limit`` events and whether the read was bounded.

    Events are returned in chronological order (oldest of the selected tail
    first), preserving the historical forward-reader contract.
    """

    bounded = max(1, int(limit))
    selected: list[dict[str, Any]] = []
    stats: dict[str, Any] = {}
    total = 0
    for event in iter_audit_events_reverse(
        path,
        max_lines=max_lines,
        max_bytes=max_bytes,
        stats=stats,
    ):
        total += 1
        if len(selected) < bounded:
            selected.append(event)
    truncated = bool(stats.get("truncated")) or total > bounded
    selected.reverse()
    return selected, truncated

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
        if getattr(runtime, "audit_log", None) is None:
            return
        from .tenancy import audit_identity, audit_log_path

        path = audit_log_path(ctx)
        if path is None:
            return
        from .identity import confine_tenant_path

        path = confine_tenant_path(Path(path).expanduser())
        if path.parent and not path.parent.exists():
            path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        event = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "tool": tool,
            "arguments": _safe_arguments(arguments),
            "outcome": outcome,
        }
        event.update(audit_identity(ctx))
        # Schema-additive, non-spoofable actor identity.  The display label
        # (``authenticated_actor``) is convenient for humans; issuer/subject
        # are what cross-user audit filters compare.
        try:
            from .shared import principal

            actor = principal(ctx).user_id
            event["actor_issuer"] = actor.issuer
            event["actor_subject"] = actor.subject
        except Exception:
            pass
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


# Backwards-friendly alias for callers that name the streaming reader.
stream_audit_events = iter_audit_events

__all__ = [
    "audit_tool",
    "confirm_or_elicit",
    "iter_audit_events",
    "iter_audit_events_reverse",
    "read_audit_events",
    "record",
    "redact_audit_event",
    "stream_audit_events",
]

"""Unified write-safety: journaling wrapper, recorder, preflight, undo and recovery.

The module is designed to be imported by the existing write paths without
creating cycles.  ``writes``, ``merge``, ``review``, ``diff_tools`` and
``extras_write`` are imported lazily inside the functions that delegate to
them.  The context-local recorder lives in :mod:`write_journal`.
"""

from __future__ import annotations

import asyncio
import inspect
import os
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from functools import wraps
from typing import Any, Callable, cast
from urllib.parse import quote

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .audit import audit_tool
from .client import GrampsApiError
from .shared import (
    CLASS_NAMES,
    DESTRUCTIVE_WRITE,
    LOCAL_WRITE,
    OBJECT_PATHS,
    READ_ONLY,
    client,
    settings as get_settings,
    tool_errors,
)
from .write_journal import (
    TERMINAL_STATUSES,
    AffectedRecord,
    BackupRecord,
    BatchNotFoundError,
    IdempotencyConflictError,
    IntegrityError,
    JournalError,
    JournalFullError,
    JournalOperation,
    PreflightCheck,
    UndoState,
    UndoStep,
    WriteBatch,
    WriteJournalStore,
    build_request_hash,
    current_recorder,
    idempotency_key_hash,
    isoformat,
    journaling_suspended,
    new_attempt_id,
    new_batch_id,
    new_client_handle,
    parse_timestamp,
    record_fingerprint,
    reset_recorder,
    set_recorder,
    suspend_journaling,
    utcnow,
    validate_idempotency_key,
)

JOURNAL_READ_TOOL_NAMES = {
    "gramps_list_write_batches",
    "gramps_get_write_batch",
    "gramps_check_write_batch",
}
JOURNAL_WRITE_TOOL_NAMES = {
    "gramps_undo_write_batch",
    "gramps_recover_write_batch",
    "gramps_discard_write_batch",
}
JOURNAL_TOOL_NAMES = JOURNAL_READ_TOOL_NAMES | JOURNAL_WRITE_TOOL_NAMES

_DESTRUCTIVE_OPERATIONS = {
    "delete",
    "merge",
    "bulk_delete",
    "bulk_edit",
    "import",
    "restore",
    "media_replace",
    "tree_repair",
    "tree_migrate",
    "tree_delete",
}
_NATIVE_REPLAY_OPS = {"create", "update", "delete"}
_EXTRA_UNDO_KINDS = {
    "bookmark",
    "name_group",
    "filter_save",
    "filter_delete",
    "researcher_update",
}
_SUMMARY_KEYS = {
    "operation",
    "status",
    "object_type",
    "handle",
    "gramps_id",
    "change_count",
    "session_id",
    "proposal_id",
    "already_applied",
    "dry_run",
    "transaction_id",
    "task_id",
    "backup_id",
    "tree_id",
    "id",
    "revision",
    "plan_hash",
    "conflict",
    "partial",
    "needs_reconciliation",
    "error",
    "message",
    "warnings",
    "counts",
    "full",
    "lang",
    "format",
    "applied",
    "failed",
    "skipped",
    "total",
    "undone",
    "deleted",
    "created",
    "updated",
    "manual_restore_required",
    "semantic_index_stale",
    "idempotent_replay",
    "recovery_required",
}


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def journaling_enabled() -> bool:
    return _env_bool("GRAMPS_MCP_WRITE_JOURNAL", True)


def _lifespan(ctx: Context | None) -> dict[str, Any]:
    if ctx is None:
        return {}
    try:
        return ctx.request_context.lifespan_context
    except Exception:
        return {}


def _store(ctx: Context | None = None) -> WriteJournalStore:
    if ctx is None:
        return WriteJournalStore()
    from .tenancy import journal_store

    return journal_store(ctx)


def _actor(ctx: Context | None, value: str | None = None) -> str:
    if ctx is not None:
        try:
            from .shared import identity_mode, principal

            if identity_mode(ctx) != "local":
                return principal(ctx).audit_actor[:100]
        except Exception:
            pass
    if value and value.strip():
        return value.strip()[:100]
    try:
        configured = (
            getattr(get_settings(ctx), "review_actor", None)
            if ctx is not None
            else None
        )
    except Exception:
        configured = None
    return str(configured or "local")[:100]


def _attribution(ctx: Context | None) -> dict[str, str]:
    """Return tenant/authenticated-actor fields for journal records."""

    if ctx is None:
        return {}
    try:
        from .tenancy import audit_identity

        return audit_identity(ctx)
    except Exception:
        return {}


def _tree_identity(ctx: Context | None):
    from .write_journal import TreeIdentity

    if ctx is not None:
        try:
            from .shared import identity_mode, tenant

            if identity_mode(ctx) != "local":
                tenant_ctx = tenant(ctx)
                from .tenancy import user_label

                return TreeIdentity(
                    api_url=tenant_ctx.tenant_id.api_instance,
                    account_id=user_label(tenant_ctx.user_id),
                    tree_id=tenant_ctx.tenant_id.tree_id,
                    tree_identity_verified=True,
                )
        except Exception:
            # Fail closed: a multi-user request without a resolved tenant must
            # not fall back to lifespan/account identity.
            from .shared import identity_mode

            if identity_mode(ctx) != "local":
                raise
    lifespan = _lifespan(ctx)
    explicit = lifespan.get("tree_identity")
    if isinstance(explicit, TreeIdentity):
        return explicit
    if isinstance(explicit, dict):
        return TreeIdentity.model_validate(explicit)
    try:
        runtime = get_settings(ctx) if ctx is not None else None
    except Exception:
        runtime = None
    api_url = str(getattr(runtime, "api_url", "") or "")
    username = getattr(runtime, "username", None)
    access_token = getattr(runtime, "access_token", None)
    refresh_token = getattr(runtime, "refresh_token", None)
    account = ""
    try:
        from .config import account_identity

        account = account_identity(username, access_token, refresh_token)
    except Exception:
        account = username or ""
    tree_id = (
        lifespan.get("tree_id")
        or getattr(runtime, "semantic_tree_id", None)
        or os.environ.get("GRAMPS_MCP_TREE_ID")
        or None
    )
    verified = bool(
        lifespan.get("tree_identity_verified")
        or (
            tree_id
            and getattr(runtime, "semantic_tree_id", None)
            and tree_id == getattr(runtime, "semantic_tree_id", None)
        )
    )
    return TreeIdentity(
        api_url=api_url,
        account_id=str(account or ""),
        tree_id=str(tree_id) if tree_id else None,
        tree_identity_verified=verified,
    )


def _writes_enabled(ctx: Context | None) -> bool:
    config = _lifespan(ctx).get("server_config")
    if isinstance(config, dict) and "writes_enabled" in config:
        return bool(config.get("writes_enabled"))
    return _env_bool("GRAMPS_MCP_ENABLE_WRITES", False)


def _admin_enabled(ctx: Context | None) -> bool:
    config = _lifespan(ctx).get("server_config")
    if isinstance(config, dict) and "admin_enabled" in config:
        return bool(config.get("admin_enabled"))
    return _env_bool("GRAMPS_MCP_ENABLE_ADMIN", False)


def _require_writes(ctx: Context | None) -> None:
    if not _writes_enabled(ctx):
        raise ToolError("This operation requires GRAMPS_MCP_ENABLE_WRITES=true")


def _assert_same_tree(
    ctx: Context | None, batch: WriteBatch, *, force: bool = False
) -> None:
    stored = batch.tree
    if stored is None:
        if not force:
            raise ToolError(
                "The batch has no tree identity; pass force=true to override"
            )
        return
    current = _tree_identity(ctx)
    if stored.api_url and current.api_url and stored.api_url != current.api_url:
        raise ToolError(
            "Cross-tree operation refused: the Gramps API URL differs "
            f"({stored.api_url!r} != {current.api_url!r})"
        )
    if (
        stored.account_id
        and current.account_id
        and stored.account_id != current.account_id
    ):
        raise ToolError(
            "Cross-tree operation refused: the account differs"
        )
    if stored.tree_id and current.tree_id and stored.tree_id != current.tree_id:
        raise ToolError(
            "Cross-tree operation refused: the tree ID differs "
            f"({stored.tree_id!r} != {current.tree_id!r})"
        )
    if (
        not stored.tree_id
        or not current.tree_id
        or not stored.tree_identity_verified
        or not current.tree_identity_verified
    ):
        if not force:
            raise ToolError(
                "Tree identity is not verified for this batch; pass force=true "
                "to override"
            )


class TreeIdempotencyConflictError(IdempotencyConflictError, ToolError):
    """An idempotency key was reused against a different tree."""


def _assert_idempotency_tree(ctx: Context | None, batch: WriteBatch) -> None:
    """Refuse to replay a key recorded against a different tree."""

    try:
        _assert_same_tree(ctx, batch, force=False)
    except ToolError as exc:
        raise TreeIdempotencyConflictError(
            "idempotency_key belongs to a different tree or has no verified "
            f"tree identity: {exc}"
        ) from exc


def _result_summary(result: Any) -> dict[str, Any]:
    if not isinstance(result, dict):
        return {"value": result}
    summary: dict[str, Any] = {}
    for key in _SUMMARY_KEYS:
        if key not in result:
            continue
        value = result[key]
        if isinstance(value, (str, int, float, bool)) or value is None:
            summary[key] = value
        elif isinstance(value, list) and len(value) <= 20 and all(
            isinstance(item, (str, int, float, bool)) or item is None
            for item in value
        ):
            summary[key] = value
    proposal = result.get("proposal")
    if isinstance(proposal, dict):
        summary["proposal"] = {
            key: proposal.get(key)
            for key in ("id", "status", "operation", "object_type", "handle")
            if key in proposal
        }
    return summary


def _status_from_result(result: Any) -> str:
    if not isinstance(result, dict):
        return "applied"
    status = str(result.get("status") or "").lower()
    operation = str(result.get("operation") or "").lower()
    proposal = result.get("proposal")
    proposal_status = (
        str(proposal.get("status") or "").lower()
        if isinstance(proposal, dict)
        else ""
    )
    if (
        result.get("needs_reconciliation")
        or status == "needs_reconciliation"
        or proposal_status == "needs_reconciliation"
    ):
        return "needs_reconciliation"
    if result.get("partial") or status in {"partial", "undo_partial"}:
        return "partial"
    if (
        operation in {"merge_failed", "aborted"}
        or result.get("merge_failed") is True
        or result.get("aborted") is True
        or result.get("conflict") is True
        or status in {"failed", "conflict", "merge_failed", "aborted"}
        or proposal_status in {"failed", "conflict"}
    ):
        return "failed"
    if result.get("error") and result.get("success") is not True:
        return "failed"
    return "applied"


def _native_result_status(result: Any) -> str:
    """Map a delegated tool result to a journal batch status.

    Unlike :func:`_status_from_result`, this treats confirmation/preflight
    early returns as non-applied so recovery cannot silently mark an
    unexecuted native operation as done.
    """

    if not isinstance(result, dict):
        return "applied"
    if result.get("manual"):
        return "manual"
    if result.get("already_applied") or result.get("no_changes_remaining"):
        return "applied"
    if result.get("needs_reconciliation"):
        return "needs_reconciliation"
    if result.get("requires_force_confirmation") or result.get(
        "requires_plan_confirmation"
    ):
        return "needs_reconciliation"
    if result.get("conflict") or result.get("merge_failed"):
        return "failed"
    operation = str(result.get("operation") or "").lower()
    if operation == "merged":
        return "applied"
    if operation in {"merge_failed", "aborted"}:
        return (
            "needs_reconciliation"
            if result.get("ambiguous")
            else "failed"
        )
    status = str(result.get("status") or "").lower()
    if status in {"manual", "skipped"}:
        return status
    if status in {"applied", "success", "succeeded", "completed"}:
        return "applied"
    if status in {"partial", "undo_partial"}:
        return status
    if status in {"failed", "failure", "error", "conflict"}:
        return "failed"
    if status == "undone":
        return "undone"
    if status in {"abandoned", "discarded"}:
        return "abandoned"
    if status in {"needs_reconciliation", "applying", "undoing"}:
        return "needs_reconciliation"
    proposal = result.get("proposal")
    if isinstance(proposal, dict):
        proposal_status = str(proposal.get("status") or "").lower()
        if proposal_status == "applied":
            return "applied"
        if proposal_status in {"failed", "conflict"}:
            return "failed"
        if proposal_status in {"needs_reconciliation", "applying", "approved"}:
            return "needs_reconciliation"
        if proposal_status == "rejected":
            return "abandoned"
    if result.get("error") and result.get("success") is not True:
        return "failed"
    return "applied"


def _is_noop_result(result: Any) -> bool:
    if not isinstance(result, dict):
        return False
    if result.get("already_applied") or result.get("dry_run"):
        return True
    if result.get("changed") is False:
        return True
    operation = str(result.get("operation") or "").lower()
    status = str(result.get("status") or "").lower()
    return operation in {"noop", "skipped"} or status in {"noop", "skipped"}


def _ambiguous_operations(batch: WriteBatch) -> list[JournalOperation]:
    ambiguous: list[JournalOperation] = []
    for operation in batch.operations:
        if operation.status in {"post_started", "unknown"} or (
            operation.post_started
            and operation.status not in {"applied", "failed", "skipped"}
        ):
            ambiguous.append(operation)
            continue
        if operation.op == "merge" and operation.status not in {
            "applied",
            "skipped",
        }:
            phases = {
                phase.get("phase")
                for phase in operation.phases
                if isinstance(phase, dict)
            }
            if phases.intersection({"pre_update", "pre_update_committed", "merge_post"}):
                # A merge phase marker means a mutation may have reached
                # Gramps even if the final result was a failure.
                ambiguous.append(operation)
    return ambiguous


def _batch_has_ambiguous_operation(batch: WriteBatch) -> bool:
    return bool(_ambiguous_operations(batch))


_ENVELOPE_ONLY_TOOLS = {
    "gramps_undo_transaction",
    "gramps_reindex_search",
    "gramps_ocr_media",
    "gramps_create_media_archive",
    "gramps_create_backup",
}


def _is_envelope_batch(batch: WriteBatch) -> bool:
    """Whether a batch delegates its mutation to a native store/tool."""

    if not batch.record_operations:
        return True
    if batch.operations:
        return False
    if batch.origin in {"diff", "review", "merge"}:
        return True
    return (
        batch.tool in _ENVELOPE_ONLY_TOOLS
        or "undone_transaction_id" in batch.references
    )


def _batch_has_applied_operation(batch: WriteBatch) -> bool:
    return any(
        operation.status == "applied" for operation in batch.operations
    )


class BatchRecorder:
    """Context-local recorder used by the write-path integrations."""

    def __init__(
        self,
        store: WriteJournalStore,
        batch_id: str | WriteBatch | None = None,
        *,
        batch: WriteBatch | None = None,
        attempt_id: str | None = None,
        actor: str = "local",
        ctx: Context | None = None,
        record_operations: bool = True,
        destructive: bool = False,
        backup_excluded: bool = False,
        auto_backup: bool | None = None,
    ):
        if isinstance(batch_id, WriteBatch):
            batch = batch_id
            batch_id = batch.id
        if batch is not None:
            batch_id = batch.id
        if not batch_id:
            raise ValueError("BatchRecorder requires a batch ID")
        self.store = store
        self.batch_id = batch_id
        self.actor = actor
        self.ctx = ctx
        self.record_operations = record_operations
        self.destructive = destructive
        self.backup_excluded = backup_excluded
        self.auto_backup = auto_backup
        self.batch = batch or store.load_batch(batch_id)
        self.attempt_id = attempt_id or self.batch.attempt_id

    # -- internal --------------------------------------------------------

    def _refresh(self) -> WriteBatch:
        self.batch = self.store.load_batch(self.batch_id)
        return self.batch

    def _append(
        self,
        event: str,
        payload: dict[str, Any],
        *,
        operation_order: int | None = None,
    ) -> WriteBatch:
        self.batch = self.store.append_event(
            self.batch_id,
            event,
            operation_order=operation_order,
            payload=payload,
        )
        return self.batch

    def _operation(self, order: int) -> JournalOperation:
        self._refresh()
        operation = self.batch.operation(order)
        if operation is None:
            raise JournalError(
                f"Batch {self.batch_id} has no operation {order}"
            )
        return operation

    @staticmethod
    def _related_records(
        related: Any,
    ) -> list[AffectedRecord]:
        if not related:
            return []
        records: list[AffectedRecord] = []
        for item in related:
            if isinstance(item, AffectedRecord):
                records.append(item)
            elif isinstance(item, dict):
                records.append(AffectedRecord.model_validate(item))
            elif isinstance(item, str):
                raise ValueError(
                    "Related handles must include an object_type"
                )
        return records

    # -- recorder API ----------------------------------------------------

    def begin_operation(
        self,
        *,
        op: str,
        object_type: str,
        handle: str | None = None,
        planned_handle: str | None = None,
        request: dict[str, Any] | None = None,
        before: dict[str, Any] | None = None,
        before_etag: str | None = None,
        before_fingerprint: str | None = None,
        related: Any = None,
        undoable: bool = True,
        undo_kind: str | None = None,
        undo_note: str | None = None,
    ) -> JournalOperation:
        if not self.record_operations:
            return JournalOperation(
                order=0,
                op=op,
                object_type=object_type,
                handle=handle,
                planned_handle=planned_handle,
                status="skipped",
                undoable=undoable,
                undo_kind=undo_kind,
                undo_note=undo_note,
            )
        batch = self._refresh()
        order = max((item.order for item in batch.operations), default=0) + 1
        if op == "create" and not (handle or planned_handle):
            planned_handle = new_client_handle()
        now = isoformat()
        before_ref = None
        before_sha256 = None
        if before is not None:
            snapshot = self.store.write_snapshot(
                self.batch_id,
                order,
                "before",
                before,
                etag=before_etag,
                fingerprint=before_fingerprint,
                object_type=object_type,
                handle=handle or planned_handle,
            )
            before_ref = snapshot["ref"]
            before_sha256 = snapshot["sha256"]
            before_fingerprint = snapshot.get("fingerprint")
        operation = JournalOperation(
            order=order,
            op=op,
            object_type=object_type,
            handle=handle,
            planned_handle=planned_handle,
            status="pending",
            request=request or {},
            before_ref=before_ref,
            before_etag=before_etag,
            before_fingerprint=before_fingerprint,
            before_sha256=before_sha256,
            created_at=now,
            undoable=undoable,
            undo_kind=undo_kind,
            undo_note=undo_note,
        )
        role = cast(
            Any,
            {
                "create": "created",
                "delete": "deleted",
                "merge": "merge_phoenix",
            }.get(op, "target"),
        )
        affected = AffectedRecord(
            object_type=object_type,
            handle=handle or planned_handle or "",
            role=role,
            existed_before=False if op == "create" else True,
            before_ref=before_ref,
            before_etag=before_etag,
            before_fingerprint=before_fingerprint,
        )
        affected_list = [affected]
        affected_list.extend(self._related_records(related))
        self._append(
            "operation_intent",
            {
                "operation": operation.model_dump(mode="json"),
                "affected_list": [
                    item.model_dump(mode="json") for item in affected_list
                ],
                "batch": {
                    "status": "applying",
                    "started_at": batch.started_at or now,
                },
            },
            operation_order=order,
        )
        return self.batch.operation(order) or operation

    async def mark_post_started(
        self, order: int, *, phase: str | None = None
    ) -> JournalOperation | None:
        if not self.record_operations or order == 0:
            # Envelope-only batches (for example diff apply) still need
            # the lazy pre-write backup.
            await self.ensure_backup()
            return self.batch.operation(order)
        await self.ensure_backup()
        operation = self._operation(order)
        now = isoformat()
        operation.status = "post_started"
        operation.post_started = True
        operation.started_at = operation.started_at or now
        operation.phases.append({"phase": phase or "post", "at": now})
        self._append(
            "operation_post_started",
            {"operation": operation.model_dump(mode="json")},
            operation_order=order,
        )
        return self.batch.operation(order)

    def mark_phase(
        self, order: int, phase: str, **details: Any
    ) -> JournalOperation | None:
        if not self.record_operations or order == 0:
            return self.batch.operation(order)
        operation = self._operation(order)
        entry = {"phase": phase, "at": isoformat()}
        entry.update(details)
        operation.phases.append(entry)
        self._append(
            "operation_phase",
            {"operation": operation.model_dump(mode="json")},
            operation_order=order,
        )
        return self.batch.operation(order)

    def finish_operation(
        self,
        order: int,
        *,
        after: dict[str, Any] | None = None,
        after_etag: str | None = None,
        after_fingerprint: str | None = None,
        transaction_ids: list[int] | None = None,
        task_id: str | None = None,
        result: Any = None,
    ) -> JournalOperation | None:
        if not self.record_operations or order == 0:
            return self.batch.operation(order)
        operation = self._operation(order)
        now = isoformat()
        after_ref = None
        after_sha256 = None
        server_handle = None
        if isinstance(after, dict):
            candidate = after.get("handle")
            if isinstance(candidate, str) and candidate:
                server_handle = candidate
        if operation.op == "create" and server_handle is not None:
            # Creates may have been sent with a client-planned handle; adopt
            # the handle Gramps actually assigned so undo, reconciliation and
            # idempotent replay all target the real record.
            operation.handle = server_handle
        if after is not None:
            snapshot = self.store.write_snapshot(
                self.batch_id,
                order,
                "after",
                after,
                etag=after_etag,
                fingerprint=after_fingerprint,
                object_type=operation.object_type,
                handle=server_handle or operation.handle or operation.planned_handle,
            )
            after_ref = snapshot["ref"]
            after_sha256 = snapshot["sha256"]
            after_fingerprint = snapshot.get("fingerprint")
        operation.status = "applied"
        operation.finished_at = now
        operation.after_ref = after_ref
        operation.after_sha256 = after_sha256
        operation.after_etag = after_etag
        operation.after_fingerprint = after_fingerprint
        operation.task_id = task_id
        if result is not None:
            operation.result_summary = _result_summary(result)
        ids = [item for item in (transaction_ids or []) if isinstance(item, int)]
        for transaction_id in ids:
            if transaction_id not in operation.transaction_ids:
                operation.transaction_ids.append(transaction_id)
        payload: dict[str, Any] = {
            "operation": operation.model_dump(mode="json"),
            "transaction_ids": ids,
        }
        self._append(
            "operation_applied",
            payload,
            operation_order=order,
        )
        return self.batch.operation(order)

    def fail_operation(
        self,
        order: int,
        error: Any,
        *,
        ambiguous: bool | None = None,
    ) -> JournalOperation | None:
        if not self.record_operations or order == 0:
            return self.batch.operation(order)
        operation = self._operation(order)
        if ambiguous is None:
            # Once the post-started marker is durable, an exception may have
            # left a mutation behind.  Treat the outcome as unknown unless the
            # caller explicitly classified it.
            ambiguous = bool(operation.post_started) or operation.status in {
                "post_started",
                "unknown",
            }
        operation.status = "unknown" if ambiguous else "failed"
        operation.finished_at = isoformat()
        operation.error = f"{type(error).__name__}: {error}"
        self._append(
            "operation_failed",
            {"operation": operation.model_dump(mode="json")},
            operation_order=order,
        )
        return self.batch.operation(order)

    def add_affected(self, *records: AffectedRecord) -> None:
        if not self.record_operations or not records:
            return
        self._append(
            "affected_added",
            {
                "affected_list": [
                    record.model_dump(mode="json") for record in records
                ]
            },
        )

    def add_preflight(self, *checks: PreflightCheck) -> None:
        if not self.record_operations or not checks:
            return
        self._append(
            "preflight_recorded",
            {
                "preflight_list": [
                    check.model_dump(mode="json") for check in checks
                ]
            },
        )

    def set_reference(self, key: str, value: Any) -> None:
        batch = self._refresh()
        references = dict(batch.references)
        references[key] = value
        self._append(
            "reference_set",
            {"batch": {"references": references}},
        )

    async def ensure_backup(self) -> BackupRecord:
        batch = self._refresh()
        best_effort = _env_bool(
            "GRAMPS_MCP_WRITE_AUTO_BACKUP_BEST_EFFORT", False
        )
        if self.backup_excluded and self.auto_backup is not True:
            return batch.backup
        if batch.backup.requested and batch.backup.status in {
            "succeeded",
            "skipped",
        }:
            return batch.backup
        if batch.backup.requested and batch.backup.status == "failed":
            # A new attempt must not silently inherit a previous attempt's
            # failed backup.  Best-effort mode explicitly accepts that risk.
            if best_effort or batch.backup.attempt_id == self.attempt_id:
                return batch.backup
        if self.auto_backup is not None:
            requested = bool(self.auto_backup)
        else:
            mode = os.environ.get(
                "GRAMPS_MCP_WRITE_AUTO_BACKUP", "off"
            ).strip().lower()
            if mode == "all":
                requested = True
            elif mode == "destructive":
                requested = self.destructive
            else:
                requested = False
        if not requested:
            return batch.backup
        if not _admin_enabled(self.ctx):
            raise ToolError(
                "Automatic pre-write backup requires "
                "GRAMPS_MCP_ENABLE_ADMIN=true"
            )
        now = isoformat()
        backup = BackupRecord(
            requested=True,
            status="running",
            attempt_id=self.attempt_id,
            requested_at=now,
            started_at=now,
        )
        self._append(
            "backup_started",
            {"batch": {"backup": backup.model_dump(mode="json")}},
        )
        timeout = float(
            os.environ.get("GRAMPS_MCP_WRITE_AUTO_BACKUP_TIMEOUT", "300")
        )
        try:
            if self.ctx is None:
                raise ToolError("Backup requires a request context")
            before_ids = await self._backup_ids()
            payload = await client(self.ctx).post_json("/api/backups/")
            task_id = _extract_task_id(payload)
            backup.task_id = task_id
            if task_id:
                await _wait_for_task(self.ctx, task_id, timeout=timeout)
            backup_id = _extract_backup_id(payload)
            if backup_id is None:
                after_ids = await self._backup_ids()
                new_ids = [item for item in after_ids if item not in before_ids]
                if new_ids:
                    backup_id = new_ids[-1]
            backup.status = "succeeded"
            backup.backup_id = backup_id
            backup.finished_at = isoformat()
        except Exception as exc:
            backup.status = "failed"
            backup.error = f"{type(exc).__name__}: {exc}"
            backup.finished_at = isoformat()
            self._append(
                "backup_finished",
                {"batch": {"backup": backup.model_dump(mode="json")}},
            )
            if best_effort:
                return backup
            raise ToolError(
                f"Automatic pre-write backup failed: {exc}"
            ) from exc
        self._append(
            "backup_finished",
            {"batch": {"backup": backup.model_dump(mode="json")}},
        )
        return backup

    async def _backup_ids(self) -> list[str]:
        if self.ctx is None:
            return []
        try:
            payload = await client(self.ctx).get_json(
                "/api/backups/", use_cache=False
            )
            payload = payload if isinstance(payload, list) else payload.get(
                "backups", payload.get("items", [])
            )
        except Exception:
            return []
        ids: list[str] = []
        for item in payload:
            if isinstance(item, str):
                ids.append(item)
            elif isinstance(item, dict):
                value = item.get("id") or item.get("backup_id")
                if isinstance(value, str):
                    ids.append(value)
        return ids

    def finalize(
        self,
        status: str | None = None,
        *,
        result: Any = None,
        result_summary: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> WriteBatch:
        batch = self._refresh()
        if status is None:
            if _batch_has_ambiguous_operation(batch):
                status = "needs_reconciliation"
            elif _batch_has_applied_operation(batch):
                status = (
                    "partial"
                    if any(
                        operation.status in {"failed", "pending", "unknown"}
                        for operation in batch.operations
                    )
                    else "applied"
                )
            else:
                status = "applied"
        summary = result_summary
        if summary is None:
            summary = _result_summary(result)
        result_ref = batch.result_ref
        warnings = list(batch.warnings)
        if result is not None:
            # A retry may have reused this batch.  Always replace the stored
            # result and its digest; otherwise idempotent replay would keep
            # returning the previous attempt's failure.
            try:
                result_ref = self.store.write_result(self.batch_id, result)
            except JournalFullError as exc:
                warnings.append(str(exc))
                result_ref = None
        now = isoformat()
        patch: dict[str, Any] = {
            "status": status,
            "finished_at": now,
            "result_summary": summary,
            "result_ref": result_ref,
            "error": error,
            "warnings": warnings,
        }
        self._append("batch_finished", {"batch": patch})
        from .write_journal import record_batch_outcome

        record_batch_outcome(self.ctx, self.batch)
        return self.batch


def _extract_task_id(payload: Any) -> str | None:
    if isinstance(payload, str) and payload:
        return payload
    if not isinstance(payload, dict):
        return None
    for key in ("task_id", "task"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            return value
        if isinstance(value, dict):
            nested = value.get("id") or value.get("task_id")
            if isinstance(nested, str) and nested:
                return nested
    if any(key in payload for key in ("state", "status")):
        value = payload.get("id")
        if isinstance(value, str) and value:
            return value
    result = payload.get("result")
    if isinstance(result, (dict, str)):
        return _extract_task_id(result)
    return None


def _extract_backup_id(payload: Any) -> str | None:
    if isinstance(payload, dict):
        for key in ("backup_id", "backup"):
            value = payload.get(key)
            if isinstance(value, str) and value:
                return value
            if isinstance(value, dict):
                nested = value.get("id")
                if isinstance(nested, str) and nested:
                    return nested
    return None


async def _wait_for_task(
    ctx: Context, task_id: str, *, timeout: float
) -> dict[str, Any]:
    from .quality import wait_for_task

    return await wait_for_task(ctx, task_id, timeout=timeout)


async def _heartbeat_loop(
    store: WriteJournalStore,
    batch_id: str,
    attempt_id: str,
    *,
    interval: float,
) -> None:
    while True:
        await asyncio.sleep(interval)
        lease = isoformat(utcnow() + timedelta(seconds=15 * 60))
        try:
            store.heartbeat(batch_id, attempt_id, lease)
        except Exception:
            return


async def _replay_result(
    store: WriteJournalStore, batch: WriteBatch
) -> dict[str, Any]:
    result: Any = None
    if batch.result_ref:
        try:
            result = store.read_result(batch.id, batch.result_ref)
        except Exception:
            result = None
    if not isinstance(result, dict):
        result = dict(batch.result_summary)
    else:
        result = dict(result)
    result["idempotent_replay"] = True
    result["write_batch_id"] = batch.id
    result["write_batch_status"] = batch.status
    return result


def _action_request_hash(
    tool: str,
    *,
    batch_id: str,
    action: str | None = None,
    mode: str | None = None,
    force: bool = False,
    transaction_ids: list[int] | None = None,
) -> str:
    arguments: dict[str, Any] = {
        "batch_id": batch_id,
        "force": bool(force),
    }
    if action is not None:
        arguments["action"] = action
    if mode is not None:
        arguments["mode"] = mode
    if transaction_ids:
        arguments["transaction_ids"] = sorted(int(item) for item in transaction_ids)
    return build_request_hash(tool, arguments)


def _replay_action_result(
    store: WriteJournalStore, batch: WriteBatch
) -> dict[str, Any] | None:
    if not batch.result_ref:
        return None
    try:
        result = store.read_result(batch.id, batch.result_ref)
    except Exception:
        return None
    if not isinstance(result, dict):
        return None
    payload = dict(result)
    payload["idempotent_replay"] = True
    payload.setdefault("write_batch_id", batch.id)
    payload["write_batch_status"] = batch.status
    return payload


def _check_action_idempotency(
    ctx: Context | None,
    store: WriteJournalStore,
    tool: str,
    key: str,
    request_hash: str,
) -> dict[str, Any] | None:
    """Return a replay result for an existing action key, or None to proceed."""

    existing = store.get_idempotency(tool, key)
    if existing is None:
        return None
    if existing.request_hash != request_hash:
        raise IdempotencyConflictError(
            f"idempotency_key was already used for a different {tool} request"
        )
    try:
        action_batch = store.load_batch(existing.batch_id)
    except BatchNotFoundError:
        store.release_idempotency(
            tool,
            key,
            existing.batch_id,
            request_hash=existing.request_hash,
        )
        return None
    _assert_idempotency_tree(ctx, action_batch)
    if action_batch.status == "failed":
        # Match forward-write semantics: a failed attempt may be retried
        # under the same key.
        store.release_idempotency(
            tool,
            key,
            existing.batch_id,
            request_hash=existing.request_hash,
        )
        return None
    replay = _replay_action_result(store, action_batch)
    if replay is not None:
        return replay
    if (
        action_batch.status in {"prepared", "applying", "undoing"}
        and store.lease_is_live(action_batch)
    ):
        raise ToolError(
            f"Write batch {action_batch.id} is still in flight; wait for it "
            "to finish"
        )
    if action_batch.status in TERMINAL_STATUSES:
        return {
            "batch_id": action_batch.id,
            "status": action_batch.status,
            "idempotent_replay": True,
            "write_batch_id": action_batch.id,
            "write_batch_status": action_batch.status,
        }
    # A stale, non-terminal action left no result; allow a fresh attempt.
    store.release_idempotency(
        tool,
        key,
        existing.batch_id,
        request_hash=existing.request_hash,
    )
    return None


def _claim_action_idempotency(
    ctx: Context | None,
    store: WriteJournalStore,
    tool: str,
    key: str,
    request_hash: str,
    action_batch_id: str,
) -> dict[str, Any] | None:
    """Claim an action key; return a replay result if another writer won."""

    record, created = store.claim_idempotency(
        tool, key, request_hash, action_batch_id
    )
    if created:
        return None
    if record.request_hash != request_hash:
        raise IdempotencyConflictError(
            f"idempotency_key was already used for a different {tool} request"
        )
    try:
        winner = store.load_batch(record.batch_id)
    except BatchNotFoundError as exc:
        raise ToolError(
            f"Write batch {record.batch_id} for this idempotency key is missing"
        ) from exc
    _assert_idempotency_tree(ctx, winner)
    replay = _replay_action_result(store, winner)
    if replay is not None:
        return replay
    if (
        winner.status in {"prepared", "applying", "undoing"}
        and store.lease_is_live(winner)
    ):
        raise ToolError(
            f"Write batch {winner.id} is still in flight; wait for it to finish"
        )
    return {
        "batch_id": winner.id,
        "status": winner.status,
        "idempotent_replay": True,
        "write_batch_id": winner.id,
        "write_batch_status": winner.status,
    }


def _recovery_result(batch: WriteBatch) -> dict[str, Any]:
    return {
        "write_batch_id": batch.id,
        "write_batch_status": batch.status,
        "status": batch.status,
        "recovery_required": True,
        "result": dict(batch.result_summary),
    }


def _new_batch(
    *,
    tool: str,
    origin: str,
    actor: str,
    attempt_id: str,
    lease_expires_at: str,
    tree: Any,
    key_hash: str | None,
    request_hash: str,
    requires_admin: bool,
    record_operations: bool = True,
    attribution: dict[str, str] | None = None,
) -> WriteBatch:
    now = isoformat()
    attribution = attribution or {}
    return WriteBatch(
        id=new_batch_id(),
        tool=tool,
        origin=origin,  # type: ignore[arg-type]
        actor=actor,
        tenant=attribution.get("tenant"),
        authenticated_actor=attribution.get("authenticated_actor"),
        status="prepared",
        created_at=now,
        updated_at=now,
        attempt_id=attempt_id,
        lease_expires_at=lease_expires_at,
        tree=tree,
        record_operations=record_operations,
        idempotency_key_hash=key_hash,
        request_hash=request_hash,
        requires_admin=requires_admin,
    )


async def _run_journaled(
    func: Callable[..., Any],
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    arguments: dict[str, Any],
    *,
    origin: str,
    destructive: bool,
    requires_confirm: bool,
    record_operations: bool,
    backup_excluded: bool,
    requires_admin: bool,
    request_hasher: Callable[[str, dict[str, Any]], str] | None,
) -> Any:
    ctx = arguments.get("ctx")
    if ctx is None and args:
        ctx = args[0]
    store = _store(ctx)
    tool = func.__name__
    key = arguments.get("idempotency_key")
    auto_backup = arguments.get("auto_backup")
    actor = _actor(ctx, arguments.get("actor"))
    if key is not None:
        validate_idempotency_key(key)
    request_hash = (
        request_hasher(tool, arguments)
        if request_hasher is not None
        else build_request_hash(tool, arguments)
    )
    key_hash = idempotency_key_hash(tool, key) if key else None
    tree = _tree_identity(ctx)
    attempt_id = new_attempt_id()
    lease = isoformat(utcnow() + timedelta(seconds=15 * 60))

    batch: WriteBatch | None = None
    retry_batch: WriteBatch | None = None
    if key:
        existing = store.get_idempotency(tool, key)
        if existing is not None:
            expires = parse_timestamp(existing.expires_at)
            try:
                existing_batch = store.load_batch(existing.batch_id)
            except BatchNotFoundError:
                store.release_idempotency(
                    tool,
                    key,
                    existing.batch_id,
                    request_hash=existing.request_hash,
                )
                existing = None
                existing_batch = None
            if existing is not None and existing_batch is not None:
                _assert_idempotency_tree(ctx, existing_batch)
                if expires is not None and expires <= utcnow():
                    if existing_batch.status in TERMINAL_STATUSES:
                        store.release_idempotency(
                            tool,
                            key,
                            existing.batch_id,
                            request_hash=existing.request_hash,
                        )
                        existing = None
                    else:
                        if existing.request_hash != request_hash:
                            raise IdempotencyConflictError(
                                f"idempotency_key was already used for a "
                                f"different {tool} request"
                            )
                        return _recovery_result(existing_batch)
                if existing is not None:
                    if existing.request_hash != request_hash:
                        raise IdempotencyConflictError(
                            f"idempotency_key was already used for a different "
                            f"{tool} request"
                        )
                    if existing_batch.status == "applied":
                        return await _replay_result(store, existing_batch)
                    if existing_batch.status == "failed":
                        if _batch_has_ambiguous_operation(existing_batch):
                            return _recovery_result(existing_batch)
                        retry_batch = existing_batch
                    elif existing_batch.status in {"prepared", "applying"}:
                        if store.lease_is_live(existing_batch):
                            raise ToolError(
                                f"Write batch {existing_batch.id} is still "
                                "in flight; wait for it to finish"
                            )
                        retry_batch = existing_batch
                    elif existing_batch.status in {
                        "partial",
                        "needs_reconciliation",
                        "undo_partial",
                        "undoing",
                    }:
                        return _recovery_result(existing_batch)
                    elif existing_batch.status in {"undone", "abandoned"}:
                        raise IdempotencyConflictError(
                            f"Write batch {existing_batch.id} is "
                            f"{existing_batch.status}; use a new "
                            "idempotency_key"
                        )
    if retry_batch is not None:
        batch = retry_batch
        attempt_id = new_attempt_id()
        lease = isoformat(utcnow() + timedelta(seconds=15 * 60))
        batch = store.claim_attempt(
            batch.id,
            attempt_id,
            lease,
            expected_attempt_id=batch.attempt_id,
            force=True,
        )
    else:
        batch = _new_batch(
            tool=tool,
            origin=origin,
            actor=actor,
            attempt_id=attempt_id,
            lease_expires_at=lease,
            tree=tree,
            key_hash=key_hash,
            request_hash=request_hash,
            requires_admin=requires_admin,
            record_operations=record_operations,
            attribution=_attribution(ctx),
        )
        batch = store.create_batch(batch)
        if key:
            record, created = store.claim_idempotency(
                tool,
                key,
                request_hash,
                batch.id,
            )
            if not created:
                # Another writer won the claim race.  Drop our empty batch
                # and process the winner's state.
                store.delete_batch(batch.id, force=True)
                if record.request_hash != request_hash:
                    raise IdempotencyConflictError(
                        "idempotency_key was already used for a different "
                        f"{tool} request"
                    )
                winner = store.load_batch(record.batch_id)
                _assert_idempotency_tree(ctx, winner)
                if winner.status == "applied":
                    return await _replay_result(store, winner)
                if winner.status in {
                    "partial",
                    "needs_reconciliation",
                    "undo_partial",
                    "undoing",
                }:
                    return _recovery_result(winner)
                if winner.status in {"undone", "abandoned"}:
                    raise IdempotencyConflictError(
                        f"Write batch {winner.id} is {winner.status}; use a "
                        "new idempotency_key"
                    )
                if store.lease_is_live(winner):
                    raise ToolError(
                        f"Write batch {winner.id} is still in flight; wait "
                        "for it to finish"
                    )
                raise ToolError(
                    f"Write batch {winner.id} is {winner.status}; retry the "
                    "same request after it finishes"
                )

    batch = store.append_event(
        batch.id,
        "batch_started",
        payload={
            "batch": {
                "status": "applying",
                "started_at": batch.started_at or isoformat(),
                "attempt_id": attempt_id,
                "lease_expires_at": lease,
            }
        },
    )
    recorder = BatchRecorder(
        store,
        batch.id,
        attempt_id=attempt_id,
        actor=actor,
        ctx=ctx,
        record_operations=record_operations,
        destructive=destructive,
        backup_excluded=backup_excluded,
        auto_backup=auto_backup,
    )
    token = set_recorder(recorder)
    heartbeat_task = asyncio.create_task(
        _heartbeat_loop(
            store,
            batch.id,
            attempt_id,
            interval=60.0,
        )
    )
    try:
        if (
            backup_excluded
            and auto_backup is True
            or not backup_excluded
            and not record_operations
            and auto_backup is not False
        ):
            # Envelope-only and backup-excluded tools may never call
            # mark_post_started(), so honor an explicit/derived backup request
            # before the tool runs.
            await recorder.ensure_backup()
        result = await func(*args, **kwargs)
    except Exception as exc:
        try:
            current = store.load_batch(batch.id)
        except Exception:
            current = recorder.batch
        ambiguous = _batch_has_ambiguous_operation(current)
        applied = _batch_has_applied_operation(current)
        if ambiguous:
            status = "needs_reconciliation"
        elif applied:
            status = "partial"
        else:
            status = "failed"
        error_text = f"{type(exc).__name__}: {exc}"
        try:
            from .write_journal import record_batch_outcome

            record_batch_outcome(ctx, current, status=status)
        except Exception:
            pass
        if (
            not current.operations
            and not current.references
            and not current.backup.requested
            and record_operations
        ):
            # Nothing reached the journal and this is not an envelope-only
            # batch: remove it and let the caller retry normally.  Envelope
            # batches (references / record_operations=False) and batches with
            # a requested backup may already have mutated Gramps, so preserve
            # them for reconciliation even if no operation was recorded.
            try:
                store.delete_batch(batch.id, force=True)
            except Exception:
                pass
        else:
            try:
                store.append_event(
                    batch.id,
                    "batch_finished",
                    payload={
                        "batch": {
                            "status": status,
                            "finished_at": isoformat(),
                            "error": error_text,
                        }
                    },
                )
            except Exception:
                pass
        if isinstance(exc, JournalError) and ambiguous:
            # The mutation may have reached Gramps.  Returning a warning is
            # safer than raising an error that invites a blind retry.
            return {
                "write_batch_id": batch.id,
                "write_batch_status": status,
                "status": status,
                "warning": (
                    "The write may have reached Gramps but the journal "
                    f"could not be updated: {error_text}"
                ),
                "needs_reconciliation": True,
            }
        raise
    else:
        try:
            current = store.load_batch(batch.id)
            if not isinstance(result, dict):
                recorder.finalize("applied", result=result)
                return result
            status = _status_from_result(result)
            if (
                not current.operations
                and not current.references
                and (
                    not record_operations
                    or status == "applied"
                    or _is_noop_result(result)
                    or (
                        isinstance(result, dict)
                        and (
                            result.get("requires_force_confirmation")
                            or result.get("requires_plan_confirmation")
                            or result.get("no_changes_remaining")
                        )
                    )
                )
            ):
                # Empty/no-op batches are not worth retaining and must not
                # keep their idempotency key.  Envelope-only tools return
                # before setting references when they need confirmation, so
                # they are included here as well.
                store.delete_batch(batch.id, force=True)
                return result
            summary = _result_summary(result)
            recorder.finalize(status, result=result, result_summary=summary)
            response = dict(result)
            response["write_batch_id"] = batch.id
            response["write_batch_status"] = status
            return response
        except JournalError as exc:
            # The Gramps call already returned.  A journal failure here must
            # not turn into a blind retry; surface a reconciliation warning.
            return {
                "write_batch_id": batch.id,
                "write_batch_status": "needs_reconciliation",
                "status": "needs_reconciliation",
                "warning": (
                    "The write completed but the journal could not be "
                    f"finalized: {type(exc).__name__}: {exc}"
                ),
                "needs_reconciliation": True,
                "result": _result_summary(result),
            }
    finally:
        heartbeat_task.cancel()
        with suppress(asyncio.CancelledError):
            await heartbeat_task
        reset_recorder(token)


def journal_tool(
    func: Callable[..., Any] | None = None,
    *,
    origin: str = "direct",
    destructive: bool = False,
    requires_confirm: bool = False,
    record_operations: bool = True,
    backup_excluded: bool = False,
    requires_admin: bool = False,
    request_hasher: Callable[[str, dict[str, Any]], str] | None = None,
) -> Callable[..., Any]:
    """Journal a public write tool.

    The wrapper is additive: the wrapped function keeps its validation,
    confirmation, dry-run and result semantics.  It skips journaling for
    dry-runs, missing confirmations, disabled journaling and nested calls.
    """

    def decorate(inner: Callable[..., Any]) -> Callable[..., Any]:
        signature = inspect.signature(inner)

        @wraps(inner)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            bound = signature.bind_partial(*args, **kwargs)
            bound.apply_defaults()
            arguments = dict(bound.arguments)
            ctx = arguments.get("ctx")
            if ctx is None and args:
                ctx = args[0]
            if ctx is None:
                return await inner(*args, **kwargs)
            if requires_admin and not _admin_enabled(ctx):
                raise ToolError(
                    "This operation requires GRAMPS_MCP_ENABLE_ADMIN=true"
                )
            if not journaling_enabled():
                if arguments.get("idempotency_key"):
                    raise ToolError(
                        "idempotency_key requires the write journal; set "
                        "GRAMPS_MCP_WRITE_JOURNAL=true"
                    )
                if arguments.get("auto_backup"):
                    raise ToolError(
                        "auto_backup requires the write journal; set "
                        "GRAMPS_MCP_WRITE_JOURNAL=true"
                    )
                return await inner(*args, **kwargs)
            if journaling_suspended() or current_recorder() is not None:
                return await inner(*args, **kwargs)
            if arguments.get("dry_run"):
                return await inner(*args, **kwargs)
            if (
                requires_confirm
                and not arguments.get("confirm")
                and not arguments.get("interactive_confirm")
            ):
                return await inner(*args, **kwargs)
            return await _run_journaled(
                inner,
                args,
                kwargs,
                arguments,
                origin=origin,
                destructive=destructive,
                requires_confirm=requires_confirm,
                record_operations=record_operations,
                backup_excluded=backup_excluded,
                requires_admin=requires_admin,
                request_hasher=request_hasher,
            )

        return wrapper

    if func is not None:
        return decorate(func)
    return decorate


# ---------------------------------------------------------------------------
# Read-only inspection tools


def _load_batch_or_error(
    store: WriteJournalStore, batch_id: str
) -> WriteBatch:
    try:
        return store.load_batch(batch_id)
    except BatchNotFoundError as exc:
        raise ToolError(f"Write batch {batch_id} not found") from exc
    except (IntegrityError, JournalError) as exc:
        raise ToolError(f"Write batch {batch_id} is unusable: {exc}") from exc


async def gramps_list_write_batches(
    ctx: Context,
    status: str | None = None,
    tool: str | None = None,
    origin: str | None = None,
    limit: int = 100,
) -> dict[str, Any]:
    """List write batches with read-safe summaries."""

    store = _store(ctx)
    batches, skipped = store.list_batches(
        status=None if status in {None, "all"} else status,
        tool=tool,
        origin=origin,
        limit=max(1, min(int(limit), 500)),
    )
    return {
        "batches": [
            store.read_view(batch) for batch in batches
        ],
        "count": len(batches),
        "skipped": skipped,
    }


async def gramps_get_write_batch(
    ctx: Context,
    batch_id: str,
    include_snapshots: bool = False,
    include_events: bool = False,
) -> dict[str, Any]:
    """Return one write batch; snapshots/events require write access."""

    if (include_snapshots or include_events) and not _writes_enabled(ctx):
        raise ToolError(
            "Reading snapshots or events requires "
            "GRAMPS_MCP_ENABLE_WRITES=true"
        )
    store = _store(ctx)
    batch = _load_batch_or_error(store, batch_id)
    if (
        batch.requires_admin
        and (include_snapshots or include_events)
        and not _admin_enabled(ctx)
    ):
        raise ToolError(
            "Reading this batch's snapshots or events requires "
            "GRAMPS_MCP_ENABLE_ADMIN=true"
        )
    return {
        "batch": store.read_view(
            batch,
            include_snapshots=include_snapshots,
            include_events=include_events,
        )
    }


async def _fetch_record(
    ctx: Context, object_type: str, handle: str
) -> tuple[dict[str, Any] | None, str | None]:
    path = f"/api/{OBJECT_PATHS[object_type]}/{quote(handle, safe='')}"
    try:
        response = await client(ctx).get_response(path, use_cache=False)
    except GrampsApiError as exc:
        if exc.status_code == 404:
            return None, None
        raise
    payload = response.json()
    if not isinstance(payload, dict):
        raise ToolError(f"Could not read {object_type} {handle}")
    return payload, response.headers.get("ETag")


def _classify_against_snapshots(
    operation: JournalOperation,
    current: dict[str, Any] | None,
    *,
    etag: str | None = None,
) -> dict[str, Any]:
    fingerprint = record_fingerprint(current) if current is not None else None
    before_fp = operation.before_fingerprint
    after_fp = operation.after_fingerprint
    classification: str
    if operation.op == "create":
        if current is None:
            classification = "missing"
        elif after_fp is None:
            classification = "unverifiable"
        elif fingerprint == after_fp:
            classification = "unchanged"
        else:
            classification = "drifted"
    elif operation.op == "update":
        if current is None:
            classification = "missing"
        elif after_fp is not None and fingerprint == after_fp:
            classification = "unchanged"
        elif before_fp is not None and fingerprint == before_fp:
            classification = "already_reverted"
        elif before_fp is None and after_fp is None:
            classification = "unverifiable"
        else:
            classification = "drifted"
    elif operation.op == "delete":
        if current is None:
            classification = "already_applied"
        elif before_fp is not None and fingerprint == before_fp:
            classification = "already_reverted"
        elif before_fp is None:
            classification = "unverifiable"
        else:
            classification = "drifted"
    else:
        if current is None:
            classification = "missing"
        elif after_fp is not None and fingerprint == after_fp:
            classification = "unchanged"
        elif before_fp is not None and fingerprint == before_fp:
            classification = "already_reverted"
        else:
            classification = "unverifiable"
    undo_safe = classification in {
        "unchanged",
        "already_reverted",
        "already_applied",
        "missing",
    }
    if operation.op == "update" and classification == "missing":
        undo_safe = False
    if classification in {"drifted", "unverifiable"}:
        undo_safe = False
    return {
        "order": operation.order,
        "op": operation.op,
        "object_type": operation.object_type,
        "handle": operation.target_handle,
        "classification": classification,
        "undo_safe": undo_safe,
        "retry_safe": operation.status in {"pending", "failed", "skipped"}
        and not operation.post_started,
        "observed_etag": etag,
        "observed_fingerprint": fingerprint,
        "expected_before_fingerprint": before_fp,
        "expected_after_fingerprint": after_fp,
    }


async def _native_state(
    ctx: Context, batch: WriteBatch
) -> dict[str, Any]:
    """Delegate envelope state to the native review/diff stores."""

    result: dict[str, Any] = {"origin": batch.origin}
    if batch.origin == "diff":
        session_id = batch.references.get("diff_session_id")
        if isinstance(session_id, str):
            try:
                from . import diff_tools

                store = diff_tools._store(ctx)
                session = diff_tools._load_working(store, session_id)
                result["diff_session"] = {
                    "id": session.id,
                    "status": session.status,
                    "revision": session.revision,
                }
            except Exception as exc:
                result["diff_session"] = {
                    "id": session_id,
                    "error": f"{type(exc).__name__}: {exc}",
                }
    elif batch.origin == "review":
        proposal_id = batch.references.get("proposal_id")
        if isinstance(proposal_id, str):
            try:
                from .tenancy import active_review_store

                proposal = active_review_store(ctx).get(proposal_id)
                result["proposal"] = (
                    {
                        "id": proposal.id,
                        "status": proposal.status,
                        "operation": proposal.operation,
                    }
                    if proposal is not None
                    else {"id": proposal_id, "missing": True}
                )
            except Exception as exc:
                result["proposal"] = {
                    "id": proposal_id,
                    "error": f"{type(exc).__name__}: {exc}",
                }
    elif batch.origin == "merge":
        plan = batch.references.get("merge_undo_plan")
        result["merge_undo_plan"] = {
            "present": isinstance(plan, dict),
            "complete": bool(plan.get("complete")) if isinstance(plan, dict) else False,
        }
    return result


def _map_native_state_status(status: Any) -> str:
    value = str(status or "").lower()
    if value in {"applied", "success", "succeeded", "completed"}:
        return "applied"
    if value == "partial":
        return "partial"
    if value == "undo_partial":
        return "undo_partial"
    if value == "undone":
        return "undone"
    if value in {"failed", "failure", "error", "conflict", "rejected"}:
        return "failed"
    if value in {"abandoned", "discarded"}:
        return "abandoned"
    return "needs_reconciliation"


async def _envelope_native_status(
    ctx: Context, store: WriteJournalStore, batch: WriteBatch
) -> str:
    """Resolve an envelope-only batch from its native store or task state."""

    if batch.origin == "diff":
        session_id = batch.references.get("diff_session_id")
        if not isinstance(session_id, str):
            return "needs_reconciliation"
        try:
            from . import diff_tools

            native_store = diff_tools._store(ctx)
            session = diff_tools._load_working(native_store, session_id)
        except Exception:
            return "needs_reconciliation"
        return _map_native_state_status(session.status)
    if batch.origin == "review":
        proposal_id = batch.references.get("proposal_id")
        if not isinstance(proposal_id, str):
            return "needs_reconciliation"
        try:
            from .tenancy import active_review_store

            proposal = active_review_store(ctx).get(proposal_id)
        except Exception:
            return "needs_reconciliation"
        if proposal is None:
            return "needs_reconciliation"
        return _map_native_state_status(proposal.status)

    result: Any = None
    if batch.result_ref:
        try:
            result = store.read_result(batch.id, batch.result_ref)
        except Exception:
            result = None
    task_id = _extract_task_id(result) if result is not None else None
    if task_id is None:
        summary_task = batch.result_summary.get("task_id")
        if isinstance(summary_task, str) and summary_task:
            task_id = summary_task
    if task_id:
        state = await _task_state(ctx, task_id)
        if state in {"SUCCESS", "SUCCEEDED"}:
            return "applied"
        if state in {"FAILURE", "FAILED", "LOST"}:
            return "failed"
        return "needs_reconciliation"
    if isinstance(result, dict):
        return _native_result_status(result)
    if batch.status in TERMINAL_STATUSES or batch.status in {
        "partial",
        "needs_reconciliation",
        "undo_partial",
    }:
        return batch.status
    return "needs_reconciliation"


async def _task_result_status(
    ctx: Context, result: Any
) -> dict[str, Any]:
    task_id = _extract_task_id(result)
    if not task_id:
        return {"status": "applied", "result": result}
    state = await _task_state(ctx, task_id)
    if state in {"SUCCESS", "SUCCEEDED"}:
        status = "applied"
    elif state in {"FAILURE", "FAILED", "LOST"}:
        status = "failed"
    else:
        status = "needs_reconciliation"
    return {"status": status, "result": result, "task_id": task_id}


_RETRYABLE_MANUAL_OPS = {
    "backup_delete",
    "backup_restore",
    "backup_restore_upload",
    "restore",
    "import",
    "media_replace",
    "media_import",
}


async def _retry_manual_operation(
    ctx: Context, operation: JournalOperation, *, force: bool
) -> dict[str, Any] | None:
    """Re-execute a non-native extras operation from its stored request."""

    from . import extras_write

    request = operation.request or {}
    if operation.op == "backup_delete":
        backup_id = request.get("backup_id")
        if not isinstance(backup_id, str):
            raise ToolError("The stored backup delete has no backup_id")
        with suspend_journaling():
            result = await extras_write.gramps_delete_backup(
                ctx, backup_id, confirm=True
            )
    elif operation.op == "backup_restore":
        backup_id = request.get("backup_id")
        if not isinstance(backup_id, str):
            raise ToolError("The stored backup restore has no backup_id")
        with suspend_journaling():
            result = await extras_write.gramps_restore_backup(
                ctx,
                backup_id,
                dry_run=False,
                data=bool(request.get("data", True)),
                tree_settings=bool(request.get("tree_settings", True)),
                users=bool(request.get("users", True)),
                confirm=True,
            )
    elif operation.op == "backup_restore_upload":
        file_path = request.get("file_path")
        if not isinstance(file_path, str):
            raise ToolError("The stored backup restore has no file path")
        with suspend_journaling():
            result = await extras_write.gramps_restore_uploaded_backup(
                ctx,
                file_path,
                dry_run=False,
                data=bool(request.get("data", True)),
                tree_settings=bool(request.get("tree_settings", True)),
                users=bool(request.get("users", True)),
                confirm=True,
            )
    elif operation.op == "restore":
        extension = request.get("extension")
        file_path = request.get("file_path")
        if not isinstance(extension, str) or not isinstance(file_path, str):
            raise ToolError("The stored restore request is incomplete")
        with suspend_journaling():
            result = await extras_write.gramps_restore_file(
                ctx,
                extension,
                file_path,
                dry_run=False,
                confirm=True,
            )
    elif operation.op == "import":
        extension = request.get("extension")
        file_path = request.get("file_path")
        if not isinstance(extension, str) or not isinstance(file_path, str):
            raise ToolError("The stored import request is incomplete")
        with suspend_journaling():
            result = await extras_write.gramps_import_file(
                ctx,
                extension,
                file_path,
                dry_run=False,
                confirm=True,
            )
    elif operation.op == "media_replace":
        handle = request.get("handle")
        file_path = request.get("file_path")
        if not isinstance(handle, str) or not isinstance(file_path, str):
            raise ToolError("The stored media replacement is incomplete")
        with suspend_journaling():
            result = await extras_write.gramps_upload_media_file(
                ctx,
                handle,
                file_path,
                mime_type=request.get("mime_type"),
                upload_missing=bool(request.get("upload_missing", False)),
            )
    elif operation.op == "media_import":
        file_path = request.get("file_path")
        if not isinstance(file_path, str):
            raise ToolError("The stored media import has no file path")
        with suspend_journaling():
            result = await extras_write.gramps_upload_media_archive_zip(
                ctx, file_path, confirm=True
            )
    else:
        return None
    return await _task_result_status(ctx, result)


async def _retry_envelope_tool(
    ctx: Context, batch: WriteBatch, *, force: bool
) -> dict[str, Any]:
    """Re-execute an envelope-only tool that has no journal operations."""

    tool = batch.tool
    if tool == "gramps_undo_transaction":
        transaction_id = batch.references.get("undone_transaction_id")
        if not isinstance(transaction_id, int):
            raise ToolError("The batch has no transaction ID to retry")
        payload = await _undo_transaction(
            ctx,
            transaction_id,
            force=force,
            message=f"Retry undo for write batch {batch.id}",
        )
        return {"status": "applied", "result": payload}
    from . import extras_write

    if tool == "gramps_create_backup":
        with suspend_journaling():
            result = await extras_write.gramps_create_backup(ctx)
        return await _task_result_status(ctx, result)
    if tool == "gramps_reindex_search":
        full = bool(batch.result_summary.get("full", False))
        with suspend_journaling():
            result = await extras_write.gramps_reindex_search(
                ctx, full=full, confirm=True
            )
        return await _task_result_status(ctx, result)
    if tool == "gramps_ocr_media":
        handle = batch.result_summary.get("handle")
        if not isinstance(handle, str) or not handle:
            raise ToolError("The batch has no media handle to retry")
        lang = str(batch.result_summary.get("lang") or "eng")
        output_format = str(batch.result_summary.get("format") or "string")
        with suspend_journaling():
            result = await extras_write.gramps_ocr_media(
                ctx,
                handle,
                lang=lang,
                format=cast(Any, output_format),
            )
        return await _task_result_status(ctx, result)
    if tool == "gramps_create_media_archive":
        with suspend_journaling():
            result = await extras_write.gramps_create_media_archive(ctx)
        return await _task_result_status(ctx, result)
    return {
        "status": "manual",
        "manual": True,
        "issue": f"No retry implementation for {tool}",
    }


async def gramps_check_write_batch(
    ctx: Context,
    batch_id: str,
) -> dict[str, Any]:
    """Re-run read-only drift/preflight checks for a write batch."""

    store = _store(ctx)
    batch = _load_batch_or_error(store, batch_id)
    checks: list[dict[str, Any]] = []
    for operation in batch.operations:
        if operation.object_type not in OBJECT_PATHS:
            checks.append(
                {
                    "order": operation.order,
                    "op": operation.op,
                    "object_type": operation.object_type,
                    "classification": "unverifiable",
                    "undo_safe": False,
                    "retry_safe": operation.status
                    in {"pending", "failed", "skipped"},
                    "issue": "No Gramps object type for this operation",
                }
            )
            continue
        handle = operation.target_handle
        if not handle:
            checks.append(
                {
                    "order": operation.order,
                    "op": operation.op,
                    "object_type": operation.object_type,
                    "classification": "unverifiable",
                    "undo_safe": False,
                    "retry_safe": False,
                    "issue": "No target handle recorded",
                }
            )
            continue
        try:
            current, etag = await _fetch_record(
                ctx, operation.object_type, handle
            )
        except Exception as exc:
            checks.append(
                {
                    "order": operation.order,
                    "op": operation.op,
                    "object_type": operation.object_type,
                    "handle": handle,
                    "classification": "unverifiable",
                    "undo_safe": False,
                    "retry_safe": False,
                    "issue": (
                        f"{type(exc).__name__}: the target record could "
                        "not be read"
                    ),
                }
            )
            continue
        checks.append(
            _classify_against_snapshots(operation, current, etag=etag)
        )
    native = await _native_state(ctx, batch)
    undo_safe = all(check.get("undo_safe") for check in checks) if checks else True
    retry_safe = all(check.get("retry_safe") for check in checks) if checks else True
    return {
        "batch_id": batch.id,
        "status": batch.status,
        "origin": batch.origin,
        "checks": checks,
        "undo_safe": undo_safe,
        "retry_safe": retry_safe,
        "native": native,
        "tree": batch.tree.model_dump(mode="json") if batch.tree else None,
    }


# ---------------------------------------------------------------------------
# Transaction history helpers


def _transaction_changes(transaction: Any) -> list[dict[str, Any]]:
    if not isinstance(transaction, dict):
        return []
    changes = transaction.get("changes")
    if isinstance(changes, list):
        return [change for change in changes if isinstance(change, dict)]
    if any(
        key in transaction
        for key in ("handle", "obj_handle", "old", "new", "old_data", "new_data")
    ):
        return [transaction]
    return []


def _change_object(change: dict[str, Any], key: str) -> dict[str, Any] | None:
    value = change.get(key)
    return value if isinstance(value, dict) else None


def _change_handle(change: dict[str, Any]) -> str | None:
    for key in ("handle", "obj_handle"):
        direct = change.get(key)
        if isinstance(direct, str):
            return direct
    for key in ("new", "old", "new_data", "old_data"):
        obj = _change_object(change, key)
        if obj and isinstance(obj.get("handle"), str):
            return str(obj["handle"])
    return None


def _change_class(change: dict[str, Any]) -> str | None:
    for key in ("_class", "obj_class"):
        direct = change.get(key)
        if isinstance(direct, str):
            return direct
    for key in ("new", "old", "new_data", "old_data"):
        obj = _change_object(change, key)
        if obj and isinstance(obj.get("_class"), str):
            return str(obj["_class"])
    return None


def _change_type(change: dict[str, Any]) -> int | None:
    raw = change.get("trans_type")
    if raw in {0, 1, 2}:
        return int(raw)
    if raw in {"0", "1", "2"}:
        return int(raw)
    action = str(change.get("action") or change.get("type") or "").lower()
    if action in {"delete", "deleted", "remove", "removed"}:
        return 2
    if action in {"add", "added", "create", "created"}:
        return 0
    if action in {"update", "updated", "modify", "modified"}:
        return 1
    old = _change_object(change, "old_data") or _change_object(change, "old")
    new = _change_object(change, "new_data") or _change_object(change, "new")
    if old and not new:
        return 2
    if new and not old:
        return 0
    if old and new:
        return 1
    return None


def _transaction_timestamp(transaction: dict[str, Any]) -> datetime | None:
    for key in (
        "timestamp",
        "date",
        "time",
        "created_at",
        "change_time",
        "trans_date",
    ):
        value = transaction.get(key)
        if isinstance(value, (int, float)):
            try:
                return datetime.fromtimestamp(value, timezone.utc)
            except (OverflowError, OSError, ValueError):
                continue
        if isinstance(value, str):
            parsed = parse_timestamp(value)
            if parsed is not None:
                return parsed
    return None


def _change_fingerprint(
    change: dict[str, Any], key: str
) -> str | None:
    obj = _change_object(change, key)
    if not obj:
        return None
    return record_fingerprint(obj)


def _match_transaction(
    transactions: list[dict[str, Any]], operation: JournalOperation
) -> int | None:
    wanted_type = {"create": 0, "update": 1, "delete": 2}.get(operation.op)
    if wanted_type is None and operation.op != "merge":
        return None
    handles = {
        value
        for value in (operation.handle, operation.planned_handle)
        if value
    }
    if not handles:
        return None
    expected_class = CLASS_NAMES.get(operation.object_type or "")
    started = parse_timestamp(operation.started_at)
    finished = parse_timestamp(operation.finished_at)

    def collect(*, strict: bool) -> dict[int, datetime | None]:
        found: dict[int, datetime | None] = {}
        for transaction in transactions:
            transaction_id = transaction.get("id")
            if not isinstance(transaction_id, int):
                continue
            timestamp = _transaction_timestamp(transaction)
            lower_base = started or finished
            upper_base = finished or started
            if (
                timestamp is not None
                and lower_base is not None
                and upper_base is not None
            ):
                lower = lower_base - timedelta(minutes=5)
                upper = upper_base + timedelta(minutes=5)
                if not (lower <= timestamp <= upper):
                    continue
            for change in _transaction_changes(transaction):
                if _change_handle(change) not in handles:
                    continue
                change_class = _change_class(change)
                if (
                    expected_class
                    and change_class
                    and change_class != expected_class
                ):
                    continue
                change_type = _change_type(change)
                if (
                    wanted_type is not None
                    and change_type is not None
                    and change_type != wanted_type
                ):
                    continue
                if strict:
                    if operation.op == "create":
                        if operation.after_fingerprint:
                            new_fp = _change_fingerprint(
                                change, "new_data"
                            ) or _change_fingerprint(change, "new")
                            if (
                                new_fp is None
                                or new_fp != operation.after_fingerprint
                            ):
                                continue
                    elif operation.op == "update":
                        if operation.before_fingerprint:
                            old_fp = _change_fingerprint(
                                change, "old_data"
                            ) or _change_fingerprint(change, "old")
                            if (
                                old_fp is None
                                or old_fp != operation.before_fingerprint
                            ):
                                continue
                        if operation.after_fingerprint:
                            new_fp = _change_fingerprint(
                                change, "new_data"
                            ) or _change_fingerprint(change, "new")
                            if (
                                new_fp is None
                                or new_fp != operation.after_fingerprint
                            ):
                                continue
                    elif operation.op == "delete":
                        if operation.before_fingerprint:
                            old_fp = _change_fingerprint(
                                change, "old_data"
                            ) or _change_fingerprint(change, "old")
                            if (
                                old_fp is None
                                or old_fp != operation.before_fingerprint
                            ):
                                continue
                found.setdefault(transaction_id, timestamp)
                break
        return found

    unique = collect(strict=True)
    if not unique:
        # Gramps can resolve derived fields differently in history (for
        # example a note type's display string).  Fall back to the stable
        # identity fields, but only when they identify exactly one
        # transaction; ambiguity must not be resolved by guessing.
        fallback = collect(strict=False)
        if len(fallback) == 1:
            return next(iter(fallback))
        return None
    if len(unique) == 1:
        return next(iter(unique))
    reference = finished or started
    if reference is None:
        return None
    ranked = sorted(
        unique.items(),
        key=lambda item: (
            abs((item[1] - reference).total_seconds())
            if item[1] is not None
            else float("inf")
        ),
    )
    if len(ranked) == 1:
        return ranked[0][0]
    first_distance = (
        abs((ranked[0][1] - reference).total_seconds())
        if ranked[0][1] is not None
        else float("inf")
    )
    second_distance = (
        abs((ranked[1][1] - reference).total_seconds())
        if ranked[1][1] is not None
        else float("inf")
    )
    if first_distance < second_distance:
        return ranked[0][0]
    return None


async def _history(ctx: Context) -> list[dict[str, Any]]:
    payload = await client(ctx).get_json(
        "/api/transactions/history/",
        params={
            "pagesize": 100,
            "sort": "-id",
            "old": "true",
            "new": "true",
        },
        use_cache=False,
    )
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict) and isinstance(payload.get("items"), list):
        return [item for item in payload["items"] if isinstance(item, dict)]
    return []


async def resolve_transaction_ids(
    ctx: Context,
    batch: WriteBatch,
    *,
    operations: list[JournalOperation] | None = None,
) -> dict[int, list[int]]:
    """Resolve missing transaction IDs lazily from history."""

    targets = operations if operations is not None else batch.operations
    resolved: dict[int, list[int]] = {}
    history: list[dict[str, Any]] | None = None
    for operation in targets:
        if operation.transaction_ids:
            resolved[operation.order] = list(operation.transaction_ids)
            continue
        if operation.status != "applied":
            continue
        if operation.op not in {"create", "update", "delete"}:
            continue
        if history is None:
            try:
                history = await _history(ctx)
            except Exception:
                history = []
        transaction_id = _match_transaction(history, operation)
        if transaction_id is not None:
            resolved[operation.order] = [transaction_id]
    return resolved


async def _undo_check(ctx: Context, transaction_id: int) -> Any:
    try:
        return await client(ctx).get_json(
            f"/api/transactions/history/{transaction_id}/undo",
            use_cache=False,
        )
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}


async def _transaction_handles(
    ctx: Context, transaction_id: int
) -> set[str] | None:
    try:
        payload = await client(ctx).get_json(
            f"/api/transactions/history/{transaction_id}",
            params={"old": "true", "new": "true"},
            use_cache=False,
        )
    except Exception:
        return None
    transactions = payload if isinstance(payload, list) else [payload]
    handles: set[str] = set()
    for transaction in transactions:
        for change in _transaction_changes(transaction):
            handle = _change_handle(change)
            if handle:
                handles.add(handle)
    return handles


async def _undo_transaction(
    ctx: Context,
    transaction_id: int,
    *,
    force: bool = False,
    message: str | None = None,
) -> Any:
    params: dict[str, Any] = {"force": str(force).lower()}
    if message:
        params["message"] = message
    payload = await client(ctx).post_json(
        f"/api/transactions/history/{transaction_id}/undo",
        params=params,
    )
    task_id = _extract_task_id(payload)
    if task_id:
        await _wait_for_task(ctx, task_id, timeout=300.0)
    return payload


def _operation_before_record(
    store: WriteJournalStore, batch: WriteBatch, operation: JournalOperation
) -> dict[str, Any] | None:
    return store.read_snapshot_record(
        batch.id,
        operation.before_ref,
        expected_sha256=operation.before_sha256,
    )


def _operation_after_record(
    store: WriteJournalStore, batch: WriteBatch, operation: JournalOperation
) -> dict[str, Any] | None:
    return store.read_snapshot_record(
        batch.id,
        operation.after_ref,
        expected_sha256=operation.after_sha256,
    )


def _clean_for_write(record: dict[str, Any]) -> dict[str, Any]:
    read_only = {"backlinks", "change", "extended", "profile", "soundex"}
    return {
        key: value for key, value in record.items() if key not in read_only
    }


def _later_update_restores_handle(
    batch: WriteBatch, operation: JournalOperation
) -> bool:
    """Whether a later update of the same record is undone before this one.

    Compensation runs in reverse operation order, so a create/update pair on
    one handle must not treat the intermediate updated state as drift: the
    later update's restore puts the record back before this step executes.
    """

    handle = operation.target_handle
    if not handle:
        return False
    return any(
        other.order > operation.order
        and other.status == "applied"
        and other.op == "update"
        and other.undoable
        and other.target_handle == handle
        for other in batch.operations
    )


def _extra_compensation_preflight(
    store: WriteJournalStore,
    batch: WriteBatch,
    operation: JournalOperation,
    step: dict[str, Any],
) -> dict[str, Any] | None:
    """Build automatic compensation for extras that are not record writes."""

    kind = operation.undo_kind
    request = operation.request or {}
    if kind == "bookmark":
        namespace = request.get("namespace")
        handle = request.get("handle") or operation.target_handle
        if not isinstance(namespace, str) or not isinstance(handle, str):
            return None
        bookmarked = bool(request.get("bookmarked"))
        restore_bookmarked = not bookmarked
        before = _operation_before_record(store, batch, operation)
        if isinstance(before, dict) and isinstance(
            before.get("bookmarked"), bool
        ):
            restore_bookmarked = before["bookmarked"]
        step.update(
            {
                "kind": "bookmark",
                "namespace": namespace,
                "handle": handle,
                "bookmarked": bookmarked,
                "restore_bookmarked": restore_bookmarked,
            }
        )
        return step
    if kind == "name_group":
        surname = request.get("surname")
        if not isinstance(surname, str) or not surname:
            return None
        restore_group: str | None = None
        before = _operation_before_record(store, batch, operation)
        if isinstance(before, dict):
            candidate = before.get("group")
            if isinstance(candidate, str) and candidate:
                restore_group = candidate
        if restore_group is None:
            candidate = request.get("previous_group")
            if isinstance(candidate, str) and candidate:
                restore_group = candidate
        if restore_group is None:
            # Gramps returns the surname itself when no custom mapping
            # exists, so restoring that value removes the custom group.
            restore_group = surname
            step["note"] = "Restores the default surname grouping."
        step.update(
            {
                "kind": "name_group",
                "surname": surname,
                "group": restore_group,
            }
        )
        return step
    if kind in {"filter_save", "filter_delete"}:
        namespace = request.get("namespace")
        name = request.get("name")
        if not isinstance(namespace, str) or not isinstance(name, str):
            return None
        before = _operation_before_record(store, batch, operation)
        if kind == "filter_delete":
            if not isinstance(before, dict):
                return None
            step.update(
                {
                    "kind": "filter_restore",
                    "namespace": namespace,
                    "name": name,
                    "filter": before,
                    "method": "POST",
                }
            )
            return step
        if isinstance(before, dict):
            step.update(
                {
                    "kind": "filter_restore",
                    "namespace": namespace,
                    "name": name,
                    "filter": before,
                    "method": "PUT",
                }
            )
        else:
            step.update(
                {
                    "kind": "filter_delete",
                    "namespace": namespace,
                    "name": name,
                }
            )
        return step
    if kind == "researcher_update":
        before = _operation_before_record(store, batch, operation)
        if not isinstance(before, dict):
            return None
        step.update({"kind": "researcher_restore", "researcher": before})
        return step
    return None


async def _compensation_preflight(
    ctx: Context,
    store: WriteJournalStore,
    batch: WriteBatch,
    operation: JournalOperation,
) -> dict[str, Any]:
    step: dict[str, Any] = {
        "kind": "compensate",
        "operation_order": operation.order,
        "op": operation.op,
        "object_type": operation.object_type,
        "handle": operation.target_handle,
        "ok": True,
    }
    extra = _extra_compensation_preflight(store, batch, operation, step)
    if extra is not None:
        return extra
    if operation.op == "create":
        step["kind"] = "delete_created"
        current, _etag = await _fetch_record(
            ctx, operation.object_type or "", operation.target_handle or ""
        )
        if current is None:
            step["status"] = "already_reverted"
            return step
        if operation.after_fingerprint:
            if (
                record_fingerprint(current) != operation.after_fingerprint
                and not _later_update_restores_handle(batch, operation)
            ):
                step.update(
                    {
                        "ok": False,
                        "issue": "The created record changed after the write",
                    }
                )
        else:
            step.update(
                {
                    "kind": "manual",
                    "ok": False,
                    "manual": True,
                    "issue": "No after-snapshot is available to verify the "
                    "created record; snapshot compensation is disabled",
                }
            )
    elif operation.op == "update":
        step["kind"] = "restore_before"
        before = _operation_before_record(store, batch, operation)
        if before is None:
            step.update(
                {
                    "kind": "manual",
                    "ok": False,
                    "manual": True,
                    "issue": "No full before-snapshot is available",
                }
            )
            return step
        current, _etag = await _fetch_record(
            ctx, operation.object_type or "", operation.target_handle or ""
        )
        if current is None:
            step.update(
                {"ok": False, "issue": "The updated record is missing"}
            )
            return step
        if operation.after_fingerprint:
            if (
                record_fingerprint(current) != operation.after_fingerprint
                and not _later_update_restores_handle(batch, operation)
            ):
                step.update(
                    {
                        "ok": False,
                        "issue": "The record drifted after the write",
                    }
                )
        else:
            step.update(
                {
                    "ok": False,
                    "issue": "No after-fingerprint is available to verify "
                    "the update",
                }
            )
    elif operation.op == "delete":
        before = _operation_before_record(store, batch, operation)
        if before is None:
            step.update(
                {
                    "kind": "manual",
                    "ok": False,
                    "manual": True,
                    "issue": "No full before-snapshot is available to "
                    "recreate the deleted record",
                }
            )
            return step
        step["kind"] = "recreate"
        step["requires_force"] = True
        step["ok"] = False
        step["issue"] = (
            "Recreating a deleted record requires force=true and may not "
            "restore references from other records"
        )
    else:
        step.update(
            {
                "kind": "manual",
                "ok": False,
                "manual": True,
                "issue": f"No automatic compensation for {operation.op}",
            }
        )
    return step


async def _build_undo_plan(
    ctx: Context,
    store: WriteJournalStore,
    batch: WriteBatch,
    *,
    mode: str,
    force: bool,
    transaction_ids: list[int] | None,
) -> dict[str, Any]:
    steps: list[dict[str, Any]] = []
    checks: list[dict[str, Any]] = []
    manual_required = False
    if batch.origin == "system":
        raise ToolError("System batches are audit records and cannot be undone")
    if batch.origin == "diff":
        session_id = batch.references.get("diff_session_id")
        if not isinstance(session_id, str):
            raise ToolError("The diff batch has no diff_session_id")
        steps.append(
            {
                "kind": "diff_undo",
                "session_id": session_id,
                "mode": "transaction" if mode != "compensate" else "compensate",
            }
        )
        return {
            "steps": steps,
            "checks": checks,
            "manual_restore_required": False,
            "covers_all_applied": True,
            "uncovered_operations": [],
            "mode": mode,
        }
    merge_plan = batch.references.get("merge_undo_plan")
    if batch.origin == "merge" or isinstance(merge_plan, dict):
        if not isinstance(merge_plan, dict) or not merge_plan.get("steps"):
            manual_required = True
            steps.append(
                {
                    "kind": "manual",
                    "manual": True,
                    "issue": "The merge undo plan is missing or incomplete",
                }
            )
        else:
            for plan_step in merge_plan.get("steps", []):
                if not isinstance(plan_step, dict):
                    continue
                transaction_id = plan_step.get("transaction_id")
                step = {
                    "kind": "merge_undo_step",
                    "role": plan_step.get("role"),
                    "transaction_id": transaction_id,
                    "ok": isinstance(transaction_id, int),
                }
                if isinstance(transaction_id, int):
                    check = await _undo_check(ctx, transaction_id)
                    checks.append(
                        {"transaction_id": transaction_id, "check": check}
                    )
                    if isinstance(check, dict) and check.get("error"):
                        step["ok"] = False
                        step["issue"] = check["error"]
                else:
                    step["issue"] = "Missing transaction ID"
                    manual_required = True
                steps.append(step)
        return {
            "steps": steps,
            "checks": checks,
            "manual_restore_required": manual_required,
            "covers_all_applied": True,
            "uncovered_operations": [],
            "mode": mode,
        }
    if mode == "restore_backup":
        backup_id = batch.backup.backup_id
        steps.append(
            {
                "kind": "restore_backup",
                "backup_id": backup_id,
                "ok": bool(backup_id),
                "issue": None if backup_id else "The batch has no backup",
            }
        )
        return {
            "steps": steps,
            "checks": checks,
            "manual_restore_required": not bool(backup_id),
            "covers_all_applied": True,
            "uncovered_operations": [],
            "mode": mode,
        }

    applied = [
        operation
        for operation in batch.operations
        if operation.status == "applied"
    ]
    use_transaction = False
    resolved: dict[int, list[int]] = {}
    selected_ids: dict[int, list[int]] = {}
    if transaction_ids:
        wanted = {int(item) for item in transaction_ids}
        resolved = await resolve_transaction_ids(
            ctx, batch, operations=applied
        )
        for operation in applied:
            ids = [
                transaction_id
                for transaction_id in resolved.get(operation.order, [])
                if transaction_id in wanted
            ]
            if ids:
                selected_ids[operation.order] = ids
        if not selected_ids and len(applied) == 1:
            # The caller supplied explicit IDs for a single-operation
            # batch; use them even if history could not resolve them.
            selected_ids[applied[0].order] = sorted(wanted)
        if not selected_ids:
            raise ToolError(
                "None of the supplied transaction_ids belong to this batch"
            )
        use_transaction = True
    elif mode in {"auto", "transaction"} and applied:
        resolved = await resolve_transaction_ids(
            ctx, batch, operations=applied
        )
        missing = [
            operation.order
            for operation in applied
            if not resolved.get(operation.order)
        ]
        if mode == "transaction" and missing:
            raise ToolError(
                "Transaction IDs could not be resolved for operation(s) "
                f"{missing}; use mode='compensate' or supply transaction_ids"
            )
        use_transaction = not missing
        if use_transaction:
            selected_ids = {
                operation.order: resolved.get(operation.order, [])
                for operation in applied
            }
    if mode == "transaction":
        use_transaction = True
        if not selected_ids:
            selected_ids = {
                operation.order: resolved.get(operation.order, [])
                for operation in applied
            }
    if use_transaction:
        batch_handles = {
            operation.target_handle
            for operation in batch.operations
            if operation.target_handle
        }
        batch_handles.update(
            record.handle for record in batch.affected if record.handle
        )
        for operation in applied:
            for transaction_id in selected_ids.get(operation.order, []):
                check = await _undo_check(ctx, transaction_id)
                checks.append(
                    {"transaction_id": transaction_id, "check": check}
                )
                step = {
                    "kind": "transaction",
                    "operation_order": operation.order,
                    "transaction_id": transaction_id,
                    "object_type": operation.object_type,
                    "handle": operation.target_handle,
                    "ok": True,
                }
                if isinstance(check, dict) and check.get("error"):
                    step["ok"] = False
                    step["issue"] = check["error"]
                outside = await _transaction_handles(ctx, transaction_id)
                if outside is None:
                    if not force:
                        step["ok"] = False
                        step["issue"] = (
                            "Could not verify the transaction's affected "
                            "handles"
                        )
                else:
                    outside -= batch_handles
                    if outside:
                        step["outside_handles"] = sorted(outside)
                        if not force:
                            step["ok"] = False
                            step["issue"] = (
                                "Transaction also touches handles outside this "
                                f"batch: {sorted(outside)[:5]}"
                            )
                steps.append(step)
    else:
        for operation in applied:
            if (
                not operation.undoable
                and operation.undo_kind not in _EXTRA_UNDO_KINDS
            ):
                manual_required = True
                steps.append(
                    {
                        "kind": "manual",
                        "operation_order": operation.order,
                        "op": operation.op,
                        "object_type": operation.object_type,
                        "handle": operation.target_handle,
                        "manual": True,
                        "issue": operation.undo_note
                        or "This operation is not reversible",
                    }
                )
                continue
            step = await _compensation_preflight(
                ctx, store, batch, operation
            )
            if step.get("manual"):
                manual_required = True
            steps.append(step)
    if use_transaction:
        covered = {
            order for order, ids in selected_ids.items() if ids
        }
        uncovered = sorted(
            operation.order
            for operation in applied
            if operation.order not in covered
        )
    else:
        # Compensation plans are built for every applied operation.
        uncovered = []
    # Undo native operations in reverse order so a later update is restored
    # before an earlier create of the same record is removed.
    steps.reverse()
    return {
        "steps": steps,
        "checks": checks,
        "manual_restore_required": manual_required,
        "covers_all_applied": not uncovered,
        "uncovered_operations": uncovered,
        "mode": "transaction" if use_transaction else "compensate",
    }


async def _execute_compensation_step(
    ctx: Context,
    store: WriteJournalStore,
    batch: WriteBatch,
    step: dict[str, Any],
    *,
    force: bool,
) -> dict[str, Any]:
    kind = step.get("kind")
    operation = batch.operation(int(step.get("operation_order") or 0))
    if operation is None:
        raise ToolError("The batch operation for this undo step is missing")
    if kind == "delete_created":
        handle = operation.target_handle or ""
        current, etag = await _fetch_record(
            ctx, operation.object_type or "", handle
        )
        if current is None:
            return {"status": "already_reverted", "handle": handle}
        if operation.after_fingerprint and not force:
            if record_fingerprint(current) != operation.after_fingerprint:
                raise ToolError(
                    f"{operation.object_type} {handle} drifted after the "
                    "write; pass force=true to delete it"
                )
        path = (
            f"/api/{OBJECT_PATHS[operation.object_type or '']}/"
            f"{quote(handle, safe='')}"
        )
        gramps = client(ctx)
        if etag:
            # Close the fetch/delete TOCTOU: only delete the version we just
            # verified, not a concurrent replacement.
            response = await gramps._request(
                "DELETE", path, extra_headers={"If-Match": etag}
            )
            payload = gramps._decode(response)
        else:
            payload = await gramps.delete_json(path)
        return {"status": "deleted", "handle": handle, "result": payload}
    if kind == "restore_before":
        before = _operation_before_record(store, batch, operation)
        if before is None:
            raise ToolError("No full before-snapshot is available")
        handle = operation.target_handle or ""
        current, etag = await _fetch_record(
            ctx, operation.object_type or "", handle
        )
        if current is None:
            raise ToolError(f"{operation.object_type} {handle} is missing")
        if operation.after_fingerprint and not force:
            if record_fingerprint(current) != operation.after_fingerprint:
                raise ToolError(
                    f"{operation.object_type} {handle} drifted after the "
                    "write; pass force=true to restore it"
                )
        payload = await client(ctx).put_json(
            f"/api/{OBJECT_PATHS[operation.object_type or '']}/"
            f"{quote(handle, safe='')}",
            json=_clean_for_write(before),
            extra_headers={"If-Match": etag} if etag else None,
        )
        return {"status": "restored", "handle": handle, "result": payload}
    if kind == "recreate":
        if not force:
            raise ToolError(
                "Recreating a deleted record requires force=true"
            )
        before = _operation_before_record(store, batch, operation)
        if before is None:
            raise ToolError("No full before-snapshot is available")
        payload = await client(ctx).post_json(
            f"/api/{OBJECT_PATHS[operation.object_type or '']}/",
            json=_clean_for_write(before),
        )
        return {"status": "recreated", "result": payload}
    if kind == "manual":
        return {
            "status": "manual",
            "manual": True,
            "issue": step.get("issue") or "Manual recovery required",
        }
    raise ToolError(f"Unknown compensation step {kind}")


async def _execute_undo_step(
    ctx: Context,
    store: WriteJournalStore,
    batch: WriteBatch,
    step: dict[str, Any],
    *,
    force: bool,
    actor: str,
    transaction_ids: list[int] | None,
) -> dict[str, Any]:
    kind = step.get("kind")
    if kind == "transaction":
        transaction_id = step.get("transaction_id")
        if not isinstance(transaction_id, int):
            raise ToolError("Missing transaction ID")
        payload = await _undo_transaction(
            ctx,
            transaction_id,
            force=force,
            message=f"Undo write batch {batch.id}",
        )
        return {"status": "undone", "transaction_id": transaction_id, "result": payload}
    if kind == "merge_undo_step":
        transaction_id = step.get("transaction_id")
        if not isinstance(transaction_id, int):
            return {
                "status": "manual",
                "manual": True,
                "issue": step.get("issue") or "Missing transaction ID",
            }
        payload = await _undo_transaction(
            ctx,
            transaction_id,
            force=force,
            message=f"Undo merge batch {batch.id}",
        )
        return {
            "status": "undone",
            "role": step.get("role"),
            "transaction_id": transaction_id,
            "result": payload,
        }
    if kind == "diff_undo":
        from . import diff_tools

        with suspend_journaling():
            result = await diff_tools.gramps_undo_diff(
                ctx,
                step["session_id"],
                dry_run=False,
                confirm=True,
                mode=step.get("mode", "transaction"),
                force=force,
                transaction_ids=transaction_ids,
                actor=actor,
            )
        return {"status": "undone", "result": result}
    if kind == "restore_backup":
        if not force:
            raise ToolError("Backup restore requires force=true")
        if not _admin_enabled(ctx):
            raise ToolError("Backup restore requires admin access")
        backup_id = step.get("backup_id")
        if not isinstance(backup_id, str):
            raise ToolError("The batch has no backup to restore")
        payload = await client(ctx).post_json(
            f"/api/backups/{quote(backup_id, safe='')}/restore",
            params={
                "dry_run": "false",
                "data": "true",
                "tree_settings": "true",
                "users": "true",
            },
        )
        task_id = _extract_task_id(payload)
        if task_id:
            await _wait_for_task(ctx, task_id, timeout=300.0)
        return {"status": "restored_backup", "result": payload}
    if kind == "bookmark":
        namespace = step.get("namespace")
        handle = step.get("handle")
        if not isinstance(namespace, str) or not isinstance(handle, str):
            raise ToolError("The bookmark undo step is incomplete")
        path = (
            f"/api/bookmarks/{quote(namespace, safe='')}/"
            f"{quote(handle, safe='')}"
        )
        restore = step.get("restore_bookmarked")
        if restore is None:
            restore = not bool(step.get("bookmarked"))
        if restore:
            payload = await client(ctx).put_json(path, json=None)
        else:
            payload = await client(ctx).delete_json(path)
        return {"status": "restored", "handle": handle, "result": payload}
    if kind == "name_group":
        surname = step.get("surname")
        group = step.get("group")
        if not isinstance(surname, str) or not isinstance(group, str):
            raise ToolError("The name-group undo step is incomplete")
        payload = await client(ctx).post_json(
            f"/api/name-groups/{quote(surname, safe='')}/"
            f"{quote(group, safe='')}"
        )
        return {
            "status": "restored",
            "surname": surname,
            "group": group,
            "result": payload,
        }
    if kind == "filter_restore":
        namespace = step.get("namespace")
        name = step.get("name")
        filter_body = step.get("filter")
        if (
            not isinstance(namespace, str)
            or not isinstance(name, str)
            or not isinstance(filter_body, dict)
        ):
            raise ToolError("The filter undo step is incomplete")
        path = f"/api/filters/{quote(namespace, safe='')}"
        if step.get("method") == "POST":
            payload = await client(ctx).post_json(path, json=filter_body)
        else:
            payload = await client(ctx).put_json(path, json=filter_body)
        return {
            "status": "restored",
            "namespace": namespace,
            "name": name,
            "result": payload,
        }
    if kind == "filter_delete":
        namespace = step.get("namespace")
        name = step.get("name")
        if not isinstance(namespace, str) or not isinstance(name, str):
            raise ToolError("The filter undo step is incomplete")
        payload = await client(ctx).delete_json(
            f"/api/filters/{quote(namespace, safe='')}/{quote(name, safe='')}"
        )
        return {
            "status": "deleted",
            "namespace": namespace,
            "name": name,
            "result": payload,
        }
    if kind == "researcher_restore":
        researcher = step.get("researcher")
        if not isinstance(researcher, dict):
            raise ToolError("The researcher undo step is incomplete")
        payload = await client(ctx).put_json(
            "/api/metadata/researcher/", json=researcher
        )
        return {"status": "restored", "result": payload}
    if kind == "manual":
        return {
            "status": "manual",
            "manual": True,
            "issue": step.get("issue") or "Manual recovery required",
        }
    return await _execute_compensation_step(
        ctx, store, batch, step, force=force
    )


async def gramps_undo_write_batch(
    ctx: Context,
    batch_id: str,
    dry_run: bool = True,
    confirm: bool = False,
    mode: str = "auto",
    force: bool = False,
    transaction_ids: list[int] | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """Undo a journaled write batch through the appropriate native strategy."""

    _require_writes(ctx)
    if mode not in {"auto", "transaction", "compensate", "restore_backup"}:
        raise ToolError(f"Unknown undo mode: {mode}")
    store = _store(ctx)
    batch = _load_batch_or_error(store, batch_id)
    _assert_same_tree(ctx, batch, force=force)
    if batch.requires_admin and not _admin_enabled(ctx):
        raise ToolError(
            "This batch requires GRAMPS_MCP_ENABLE_ADMIN=true"
        )
    action_key = idempotency_key if not dry_run else None
    action_request_hash: str | None = None
    if action_key:
        validate_idempotency_key(action_key)
        action_request_hash = _action_request_hash(
            "gramps_undo_write_batch",
            batch_id=batch.id,
            mode=mode,
            force=force,
            transaction_ids=transaction_ids,
        )
        replay = _check_action_idempotency(
            ctx,
            store,
            "gramps_undo_write_batch",
            action_key,
            action_request_hash,
        )
        if replay is not None:
            return replay
    if batch.origin == "system":
        raise ToolError("System batches are audit records and cannot be undone")
    if batch.status == "undone" or (
        batch.status == "abandoned"
        and not _batch_has_applied_operation(batch)
        and not _batch_has_ambiguous_operation(batch)
    ):
        return {
            "batch_id": batch.id,
            "status": batch.status,
            "already_undone": True,
        }
    if batch.status in {"prepared", "applying", "undoing"}:
        # Never race a live writer.  A stale-active batch must be recovered
        # (or explicitly forced) before it can be undone.
        if store.lease_is_live(batch):
            raise ToolError(
                f"Write batch {batch.id} is {batch.status} with a live writer "
                "lease; wait for it to finish"
            )
        if not force:
            raise ToolError(
                f"Write batch {batch.id} is {batch.status}; recover it before "
                "undoing, or pass force=true to override"
            )
    if _batch_has_ambiguous_operation(batch) and not force:
        raise ToolError(
            "The batch has operations with unknown outcomes; reconcile it "
            "before undoing, or pass force=true to override"
        )
    plan = await _build_undo_plan(
        ctx,
        store,
        batch,
        mode=mode,
        force=force,
        transaction_ids=transaction_ids,
    )
    ambiguous_orders = [
        operation.order for operation in _ambiguous_operations(batch)
    ]
    uncovered_operations = sorted(
        set(plan.get("uncovered_operations", [])) | set(ambiguous_orders)
    )
    covers_all = (
        bool(plan.get("covers_all_applied", True)) and not ambiguous_orders
    )
    if dry_run:
        return {
            "batch_id": batch.id,
            "dry_run": True,
            "mode": plan["mode"],
            "steps": plan["steps"],
            "checks": plan["checks"],
            "manual_restore_required": plan["manual_restore_required"],
            "covers_all_applied": covers_all,
            "uncovered_operations": uncovered_operations,
        }
    if not confirm:
        raise ToolError(
            "Undo requires confirm=true after reviewing the dry-run plan"
        )
    if not force:
        unsafe = [
            step
            for step in plan["steps"]
            if step.get("ok") is False and not step.get("manual")
        ]
        if unsafe:
            raise ToolError(
                "Undo preflight failed for "
                f"{len(unsafe)} step(s): "
                + "; ".join(
                    str(step.get("issue") or step.get("kind"))
                    for step in unsafe[:3]
                )
                + "; pass force=true to override"
            )

    recorder = current_recorder()
    owns_recorder = recorder is None
    if recorder is None:
        system_batch = _new_batch(
            tool="gramps_undo_write_batch",
            origin="system",
            actor=_actor(ctx, None),
            attempt_id=new_attempt_id(),
            lease_expires_at=isoformat(
                utcnow() + timedelta(seconds=15 * 60)
            ),
            tree=_tree_identity(ctx),
            key_hash=None,
            request_hash=build_request_hash(
                "gramps_undo_write_batch",
                {"batch_id": batch_id, "mode": mode},
            ),
            requires_admin=batch.requires_admin,
            attribution=_attribution(ctx),
        )
        system_batch.parent_batch_id = batch.id
        system_batch.references = {"undo_of": batch.id}
        store.create_batch(system_batch)
        attempt_id = system_batch.attempt_id or new_attempt_id()
        store.append_event(
            system_batch.id,
            "batch_started",
            payload={
                "batch": {
                    "status": "applying",
                    "started_at": isoformat(),
                    "attempt_id": attempt_id,
                }
            },
        )
        recorder = BatchRecorder(
            store,
            system_batch.id,
            attempt_id=attempt_id,
            actor=_actor(ctx, None),
            ctx=ctx,
            record_operations=True,
            destructive=True,
            backup_excluded=True,
        )
        token = set_recorder(recorder)
    else:
        token = None
        recorder.set_reference("undo_of", batch.id)
        recorder.set_reference("parent_batch_id", batch.id)

    if action_key and action_request_hash:
        replay = _claim_action_idempotency(
            ctx,
            store,
            "gramps_undo_write_batch",
            action_key,
            action_request_hash,
            recorder.batch_id,
        )
        if replay is not None:
            if token is not None:
                reset_recorder(token)
            if owns_recorder:
                try:
                    store.delete_batch(recorder.batch_id, force=True)
                except Exception:
                    pass
            return replay

    undo_state = UndoState(
        attempt_id=recorder.attempt_id,
        status="undoing",
        mode=plan["mode"],
        started_at=isoformat(),
        transaction_ids=[
            step["transaction_id"]
            for step in plan["steps"]
            if isinstance(step.get("transaction_id"), int)
        ],
    )
    store.append_event(
        batch.id,
        "undo_started",
        payload={
            "undo": undo_state.model_dump(mode="json"),
            "batch": {"status": "undoing"},
        },
    )
    results: list[dict[str, Any]] = []
    manual_required = bool(plan["manual_restore_required"])
    failed = False
    try:
        for index, step in enumerate(plan["steps"], start=1):
            undo_step = UndoStep(
                order=index,
                kind=str(step.get("kind")),
                status="pending",
                operation_order=step.get("operation_order"),
                transaction_id=step.get("transaction_id"),
                object_type=step.get("object_type"),
                handle=step.get("handle"),
                started_at=isoformat(),
            )
            operation = recorder.begin_operation(
                op="undo_step",
                object_type=step.get("object_type") or "note",
                handle=step.get("handle"),
                planned_handle=None,
                request={"step": step},
                undoable=False,
                undo_kind="system",
            )
            await recorder.mark_post_started(operation.order, phase="undo_step")
            try:
                step_result = await _execute_undo_step(
                    ctx,
                    store,
                    batch,
                    step,
                    force=force,
                    actor=_actor(ctx, None),
                    transaction_ids=transaction_ids,
                )
            except Exception as exc:
                failed = True
                undo_step.status = "failed"
                undo_step.error = f"{type(exc).__name__}: {exc}"
                undo_step.finished_at = isoformat()
                recorder.fail_operation(
                    operation.order, exc, ambiguous=False
                )
                step_result = {
                    "status": "failed",
                    "error": undo_step.error,
                }
            else:
                step_status = str(step_result.get("status") or "applied")
                undo_step.status = (
                    "manual" if step_status == "manual" else "applied"
                )
                if step_status == "manual":
                    manual_required = True
                undo_step.result = step_result
                undo_step.finished_at = isoformat()
                recorder.finish_operation(
                    operation.order,
                    result=step_result,
                    transaction_ids=(
                        [step["transaction_id"]]
                        if isinstance(step.get("transaction_id"), int)
                        else None
                    ),
                )
            results.append({"step": step, "result": step_result})
            undo_state.steps.append(undo_step)
            store.append_event(
                batch.id,
                "undo_step_finished",
                payload={
                    "undo": undo_state.model_dump(mode="json"),
                    "undo_step": undo_step.model_dump(mode="json"),
                },
            )
            if failed and not force:
                # Do not run later compensating writes after a failure; the
                # batch stays non-terminal so an operator can inspect and
                # resume it.  force=true explicitly continues.
                break
    finally:
        if token is not None:
            reset_recorder(token)

    final_status = (
        "undo_partial"
        if failed or manual_required or not covers_all
        else "undone"
    )
    undo_state.status = cast(Any, final_status)
    undo_state.finished_at = isoformat()
    undo_state.result = {
        "steps": results,
        "manual_restore_required": manual_required,
        "semantic_index_stale": True,
    }
    store.append_event(
        batch.id,
        "undo_finished",
        payload={
            "undo": undo_state.model_dump(mode="json"),
            "batch": {
                "status": final_status,
                "finished_at": isoformat(),
            },
        },
    )
    response = {
        "batch_id": batch.id,
        "status": final_status,
        "mode": plan["mode"],
        "steps": results,
        "checks": plan["checks"],
        "manual_restore_required": manual_required,
        "covers_all_applied": covers_all,
        "uncovered_operations": uncovered_operations,
        "semantic_index_stale": True,
        "write_batch_id": recorder.batch_id,
    }
    if owns_recorder:
        recorder.finalize(
            "applied" if final_status == "undone" else "partial",
            result=response,
        )
        response["write_batch_status"] = (
            "applied" if final_status == "undone" else "partial"
        )
    return response


# ---------------------------------------------------------------------------
# Recovery


async def _reconcile_operation(
    ctx: Context, operation: JournalOperation
) -> tuple[JournalOperation, dict[str, Any]]:
    updated = operation.model_copy(deep=True)
    report: dict[str, Any] = {
        "order": operation.order,
        "op": operation.op,
        "handle": operation.target_handle,
        "previous_status": operation.status,
    }
    if operation.object_type not in OBJECT_PATHS:
        if operation.task_id:
            state = await _task_state(ctx, operation.task_id)
            report["task_state"] = state
            if state in {"SUCCESS", "SUCCEEDED"}:
                updated.status = "applied"
            elif state in {"FAILURE", "FAILED", "LOST"}:
                updated.status = "failed"
            else:
                updated.status = "unknown"
        elif operation.status not in {
            "applied",
            "failed",
            "pending",
            "skipped",
            "unknown",
        }:
            updated.status = "unknown"
        report["status"] = updated.status
        return updated, report
    handle = operation.target_handle
    if not handle:
        updated.status = "unknown"
        report["status"] = "unknown"
        return updated, report
    try:
        current, etag = await _fetch_record(
            ctx, operation.object_type, handle
        )
    except Exception as exc:
        updated.status = "unknown"
        updated.error = f"{type(exc).__name__}: {exc}"
        report["status"] = "unknown"
        report["error"] = updated.error
        return updated, report
    fingerprint = record_fingerprint(current) if current is not None else None
    if operation.op == "create":
        if current is not None:
            updated.status = "applied"
            updated.after_fingerprint = updated.after_fingerprint or fingerprint
            updated.after_etag = updated.after_etag or etag
        else:
            updated.status = "failed" if operation.post_started else "pending"
    elif operation.op == "update":
        if current is None:
            updated.status = "unknown"
        elif (
            operation.after_fingerprint
            and fingerprint == operation.after_fingerprint
        ):
            updated.status = "applied"
        elif (
            operation.before_fingerprint
            and fingerprint == operation.before_fingerprint
        ):
            updated.status = "failed"
        else:
            updated.status = "unknown"
    elif operation.op == "delete":
        if current is None:
            updated.status = "applied"
        elif (
            operation.before_fingerprint
            and fingerprint == operation.before_fingerprint
        ):
            updated.status = "failed"
        else:
            updated.status = "unknown"
    elif operation.op == "merge":
        phases = {
            phase.get("phase")
            for phase in operation.phases
            if isinstance(phase, dict)
        }
        merge_post = "merge_post" in phases
        pre_update = bool(
            phases.intersection({"pre_update", "pre_update_committed"})
        )
        history: list[dict[str, Any]] = []
        if merge_post:
            try:
                history = await _history(ctx)
            except Exception:
                history = []
        transaction_id = (
            _match_transaction(history, operation) if merge_post else None
        )
        if merge_post and transaction_id is not None:
            updated.status = "applied"
            if transaction_id not in updated.transaction_ids:
                updated.transaction_ids.append(transaction_id)
        elif merge_post or pre_update:
            # A phase marker proves a mutation was attempted; without a
            # matching merge transaction its outcome is unknown.
            updated.status = "unknown"
        elif operation.status == "applied" and not operation.phases:
            # Legacy batches may predate phase markers.
            updated.status = "applied"
        else:
            updated.status = "failed"
    else:
        if operation.task_id:
            state = await _task_state(ctx, operation.task_id)
            report["task_state"] = state
            if state in {"SUCCESS", "SUCCEEDED"}:
                updated.status = "applied"
            elif state in {"FAILURE", "FAILED", "LOST"}:
                updated.status = "failed"
            else:
                updated.status = "unknown"
        elif operation.status == "applied":
            updated.status = "applied"
        else:
            updated.status = "unknown" if operation.post_started else "failed"
    updated.finished_at = updated.finished_at or isoformat()
    report["status"] = updated.status
    report["observed_fingerprint"] = fingerprint
    return updated, report


async def _task_state(ctx: Context, task_id: str) -> str:
    try:
        payload = await client(ctx).get_json(
            f"/api/tasks/{task_id}", use_cache=False
        )
    except Exception as exc:
        return f"ERROR:{type(exc).__name__}"
    if isinstance(payload, dict):
        return str(payload.get("state") or payload.get("status") or "").upper()
    return ""


def _status_after_reconcile(operations: list[JournalOperation]) -> str:
    statuses = {operation.status for operation in operations}
    if "unknown" in statuses or "post_started" in statuses:
        return "needs_reconciliation"
    if statuses <= {"applied"}:
        return "applied"
    if "applied" in statuses:
        return "partial"
    if statuses <= {"failed", "pending", "skipped"}:
        return "failed"
    return "needs_reconciliation"


async def _reconcile_operations(
    ctx: Context,
    batch: WriteBatch,
    *,
    store: WriteJournalStore | None = None,
) -> tuple[list[JournalOperation], list[dict[str, Any]], str]:
    updated_operations: list[JournalOperation] = []
    reports: list[dict[str, Any]] = []
    for operation in batch.operations:
        updated, report = await _reconcile_operation(ctx, operation)
        updated_operations.append(updated)
        reports.append(report)
    if batch.operations:
        status = _status_after_reconcile(updated_operations)
    elif store is not None and _is_envelope_batch(batch):
        status = await _envelope_native_status(ctx, store, batch)
    else:
        # A batch that records operations but has none has nothing to
        # reconcile; preserve the historical no-op behavior.
        status = "applied"
    return (updated_operations, reports, status)


async def _reconcile_batch(
    ctx: Context,
    store: WriteJournalStore,
    batch: WriteBatch,
    *,
    dry_run: bool,
) -> dict[str, Any]:
    updated_operations, reports, new_status = await _reconcile_operations(
        ctx, batch, store=store
    )
    if not dry_run:
        store.append_event(
            batch.id,
            "batch_reconciled",
            payload={
                "operations": [
                    operation.model_dump(mode="json")
                    for operation in updated_operations
                ],
                "batch": {
                    "status": new_status,
                    "finished_at": isoformat(),
                },
            },
        )
    return {
        "batch_id": batch.id,
        "dry_run": dry_run,
        "status": new_status,
        "operations": reports,
    }


async def _replay_native_operation(
    ctx: Context,
    operation: JournalOperation,
    *,
    force: bool,
) -> dict[str, Any]:
    if operation.object_type not in OBJECT_PATHS:
        raise ToolError("Operation has no replayable Gramps object type")
    handle = operation.target_handle
    request = operation.request or {}
    body = request.get("object") or request.get("data")
    if operation.op == "create":
        if not isinstance(body, dict):
            raise ToolError("The stored create request has no object body")
        payload = await client(ctx).post_json(
            f"/api/{OBJECT_PATHS[operation.object_type]}/",
            json=body,
        )
        return {"status": "applied", "result": payload}
    if operation.op == "update":
        if not isinstance(body, dict):
            raise ToolError("The stored update request has no object body")
        if not handle:
            raise ToolError("The stored update has no handle")
        _current, etag = await _fetch_record(
            ctx, operation.object_type, handle
        )
        payload = await client(ctx).put_json(
            f"/api/{OBJECT_PATHS[operation.object_type]}/"
            f"{quote(handle, safe='')}",
            json=body,
            extra_headers={"If-Match": etag} if etag and not force else None,
        )
        return {"status": "applied", "result": payload}
    if operation.op == "delete":
        if not handle:
            raise ToolError("The stored delete has no handle")
        payload = await client(ctx).delete_json(
            f"/api/{OBJECT_PATHS[operation.object_type]}/"
            f"{quote(handle, safe='')}"
        )
        return {"status": "applied", "result": payload}
    raise ToolError(f"Operation {operation.op} is not natively replayable")


async def _retry_batch(
    ctx: Context,
    store: WriteJournalStore,
    batch: WriteBatch,
    *,
    dry_run: bool,
    force: bool,
) -> dict[str, Any]:
    updated_operations, _reports, reconciled_status = (
        await _reconcile_operations(ctx, batch, store=store)
    )
    if reconciled_status == "needs_reconciliation" and not force:
        raise ToolError(
            "Unknown operation outcomes remain; reconcile before retrying, "
            "or pass force=true to retry the unambiguous operations"
        )
    operations_by_order = {
        operation.order: operation for operation in updated_operations
    }
    steps: list[dict[str, Any]] = []
    for operation in updated_operations:
        if operation.status == "applied":
            continue
        if operation.op in _RETRYABLE_MANUAL_OPS:
            steps.append(
                {
                    "operation_order": operation.order,
                    "kind": "manual_retry",
                    "op": operation.op,
                }
            )
        elif not operation.undoable and operation.op not in _NATIVE_REPLAY_OPS:
            steps.append(
                {
                    "operation_order": operation.order,
                    "kind": "manual",
                    "issue": operation.undo_note
                    or "This operation cannot be replayed automatically",
                }
            )
        elif operation.op in _NATIVE_REPLAY_OPS:
            steps.append(
                {
                    "operation_order": operation.order,
                    "kind": "native",
                    "op": operation.op,
                    "handle": operation.target_handle,
                }
            )
        elif batch.origin == "diff":
            steps.append(
                {"kind": "diff_retry", "operation_order": operation.order}
            )
        elif batch.origin == "review":
            steps.append(
                {"kind": "review_retry", "operation_order": operation.order}
            )
        elif batch.origin == "merge":
            steps.append(
                {"kind": "merge_retry", "operation_order": operation.order}
            )
        else:
            steps.append(
                {
                    "operation_order": operation.order,
                    "kind": "manual",
                    "issue": f"No replay implementation for {operation.op}",
                }
            )
    if not steps and not batch.operations:
        if _is_envelope_batch(batch):
            if batch.origin == "diff":
                steps.append({"kind": "diff_retry"})
            elif batch.origin == "review":
                steps.append({"kind": "review_retry"})
            elif batch.origin == "merge":
                steps.append({"kind": "merge_retry"})
            elif batch.tool == "gramps_undo_transaction":
                steps.append({"kind": "undo_transaction_retry"})
            elif batch.tool in {
                "gramps_create_backup",
                "gramps_reindex_search",
                "gramps_ocr_media",
                "gramps_create_media_archive",
            }:
                steps.append({"kind": "envelope_tool_retry"})
            else:
                steps.append(
                    {
                        "kind": "manual",
                        "issue": f"No retry implementation for {batch.tool}",
                    }
                )
    if (
        not batch.operations
        and _is_envelope_batch(batch)
        and reconciled_status in {"applied", "undone"}
    ):
        # Native state already reached the desired terminal result.
        steps = []
    if dry_run:
        return {
            "batch_id": batch.id,
            "dry_run": True,
            "status": reconciled_status,
            "steps": steps,
        }
    attempt_id = new_attempt_id()
    store.append_event(
        batch.id,
        "batch_retry_started",
        payload={
            "batch": {
                "status": "applying",
                "attempt_id": attempt_id,
                "lease_expires_at": isoformat(
                    utcnow() + timedelta(seconds=15 * 60)
                ),
            }
        },
    )
    results: list[dict[str, Any]] = []
    retry_references = dict(batch.references)

    def apply_status(operation: JournalOperation, status: str) -> None:
        if status in {"applied", "undone"}:
            operation.status = "applied"
            operation.error = None
        elif status in {"failed", "abandoned"}:
            operation.status = "failed"
        else:
            operation.status = "unknown"
        operation.finished_at = isoformat()

    for step in steps:
        if step["kind"] == "manual":
            manual_operation = operations_by_order.get(
                int(step.get("operation_order") or 0)
            )
            if manual_operation is not None:
                manual_operation.status = "skipped"
            results.append({"step": step, "status": "manual"})
            continue
        try:
            step_status = "applied"
            if step["kind"] == "native":
                stored_operation = operations_by_order.get(
                    step["operation_order"]
                )
                if stored_operation is None:
                    raise ToolError("Operation is missing from the batch")
                result = await _replay_native_operation(
                    ctx, stored_operation, force=force
                )
                step_status = _native_result_status(result)
                apply_status(stored_operation, step_status)
                payload = result.get("result")
                changed = (
                    payload[0]
                    if isinstance(payload, list) and payload
                    else payload
                )
                if isinstance(changed, dict):
                    nested = changed.get("new")
                    if isinstance(nested, dict):
                        changed = nested
                    stored_operation.after_fingerprint = record_fingerprint(
                        changed
                    )
                    if isinstance(changed.get("handle"), str):
                        stored_operation.handle = changed["handle"]
            elif step["kind"] == "diff_retry":
                from . import diff_tools

                undo_session_id = batch.references.get(
                    "undo_diff_session_id"
                )
                with suspend_journaling():
                    if isinstance(undo_session_id, str):
                        undo_mode = (
                            batch.undo.mode
                            if batch.undo.mode in {"transaction", "compensate"}
                            else "transaction"
                        )
                        result = await diff_tools.gramps_undo_diff(
                            ctx,
                            undo_session_id,
                            dry_run=False,
                            confirm=True,
                            mode=cast(Any, undo_mode),
                            force=force,
                        )
                    else:
                        result = await diff_tools.gramps_apply_diff(
                            ctx,
                            batch.references["diff_session_id"],
                            dry_run=False,
                            confirm=True,
                            plan_hash=batch.references.get("plan_hash"),
                            reconcile=True,
                            force=force,
                        )
                step_status = _native_result_status(result)
                if isinstance(result, dict) and isinstance(
                    result.get("plan_hash"), str
                ):
                    retry_references["plan_hash"] = result["plan_hash"]
                for operation in operations_by_order.values():
                    apply_status(operation, step_status)
            elif step["kind"] == "review_retry":
                from . import review

                with suspend_journaling():
                    result = await review.gramps_apply_proposal(
                        ctx,
                        batch.references["proposal_id"],
                        confirm=True,
                        reconcile=True,
                        force=force,
                    )
                step_status = _native_result_status(result)
                for operation in operations_by_order.values():
                    apply_status(operation, step_status)
            elif step["kind"] == "merge_retry":
                from .merge import execute_merge_plan

                plan = batch.references.get("merge_plan")
                if not isinstance(plan, dict):
                    raise ToolError("The merge batch has no replayable plan")
                with suspend_journaling():
                    result = await execute_merge_plan(
                        ctx,
                        plan,
                        force=force,
                        dry_run=False,
                        acknowledge_conflicts=True,
                    )
                step_status = _native_result_status(result)
                target = operations_by_order.get(
                    int(step.get("operation_order") or 0)
                )
                if target is not None:
                    apply_status(target, step_status)
                    for key in (
                        "pre_merge_update",
                        "merge",
                        "post_merge_update",
                    ):
                        info = result.get(key)
                        if isinstance(info, dict):
                            transaction_id = info.get("transaction_id")
                            if (
                                isinstance(transaction_id, int)
                                and transaction_id not in target.transaction_ids
                            ):
                                target.transaction_ids.append(transaction_id)
                    phoenix = result.get("phoenix")
                    if isinstance(phoenix, dict):
                        target.after_fingerprint = record_fingerprint(phoenix)
                undo_plan = result.get("undo_plan")
                if isinstance(undo_plan, dict):
                    retry_references["merge_undo_plan"] = undo_plan
                    retry_references["merge_undo_plan_complete"] = bool(
                        undo_plan.get("complete")
                    )
            elif step["kind"] == "manual_retry":
                stored_operation = operations_by_order.get(
                    int(step.get("operation_order") or 0)
                )
                if stored_operation is None:
                    raise ToolError("Operation is missing from the batch")
                retry_result = await _retry_manual_operation(
                    ctx, stored_operation, force=force
                )
                if retry_result is None:
                    step_status = "manual"
                    result = {
                        "status": "manual",
                        "manual": True,
                        "issue": stored_operation.undo_note
                        or "This operation cannot be replayed automatically",
                    }
                else:
                    result = retry_result
                    step_status = _native_result_status(result)
                    apply_status(stored_operation, step_status)
            elif step["kind"] in {
                "undo_transaction_retry",
                "envelope_tool_retry",
            }:
                result = await _retry_envelope_tool(ctx, batch, force=force)
                step_status = _native_result_status(result)
            else:
                raise ToolError(f"Unknown retry step {step['kind']}")
        except Exception as exc:
            failed_operation = operations_by_order.get(
                int(step.get("operation_order") or 0)
            )
            if failed_operation is not None:
                failed_operation.status = "unknown"
                failed_operation.error = f"{type(exc).__name__}: {exc}"
            results.append(
                {
                    "step": step,
                    "status": "failed",
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
        else:
            results.append(
                {"step": step, "status": step_status, "result": result}
            )
    if operations_by_order:
        new_status = _status_after_reconcile(
            list(operations_by_order.values())
        )
    else:
        statuses = [
            str(item.get("status") or "")
            for item in results
            if isinstance(item, dict)
        ]
        if not statuses:
            new_status = reconciled_status
        elif "needs_reconciliation" in statuses:
            new_status = "needs_reconciliation"
        elif "failed" in statuses:
            new_status = "failed"
        elif "undo_partial" in statuses:
            new_status = "undo_partial"
        elif "partial" in statuses:
            new_status = "partial"
        elif "undone" in statuses:
            new_status = "undone"
        elif "abandoned" in statuses:
            new_status = "abandoned"
        elif "manual" in statuses:
            new_status = "partial"
        elif "skipped" in statuses:
            new_status = "failed"
        else:
            new_status = "applied"
    retry_result = {
        "batch_id": batch.id,
        "status": new_status,
        "steps": results,
    }
    try:
        result_ref = store.write_result(batch.id, retry_result)
    except JournalFullError:
        result_ref = None
    store.append_event(
        batch.id,
        "batch_retry_finished",
        payload={
            "operations": [
                operation.model_dump(mode="json")
                for operation in operations_by_order.values()
            ],
            "batch": {
                "status": new_status,
                "finished_at": isoformat(),
                "result_summary": _result_summary(retry_result),
                "result_ref": result_ref,
                "references": retry_references,
            },
        },
    )
    return retry_result


async def _execute_recovery_action(
    ctx: Context,
    store: WriteJournalStore,
    batch: WriteBatch,
    *,
    action: str,
    dry_run: bool,
    force: bool,
) -> dict[str, Any]:
    if action == "reconcile":
        return await _reconcile_batch(ctx, store, batch, dry_run=dry_run)
    if action == "retry":
        if (
            batch.status in {"prepared", "applying", "undoing"}
            and store.lease_is_live(batch)
        ):
            raise ToolError(
                f"Write batch {batch.id} still has a live writer lease; "
                "wait for it to finish"
            )
        if (
            batch.status in {"undoing", "undo_partial", "undone", "abandoned"}
            and not force
        ):
            raise ToolError(
                f"Write batch {batch.id} is {batch.status}; retry is not "
                "valid for that state"
            )
        return await _retry_batch(
            ctx, store, batch, dry_run=dry_run, force=force
        )
    # abandon
    if (
        batch.status in {"prepared", "applying", "undoing"}
        and store.lease_is_live(batch)
    ):
        raise ToolError(
            f"Write batch {batch.id} still has a live writer lease; "
            "wait for it to finish"
        )
    if _batch_has_ambiguous_operation(batch) and not force:
        raise ToolError(
            "The batch has operations with unknown outcomes; pass force=true "
            "to abandon it"
        )
    has_mutations = batch.status in {
        "applied",
        "partial",
    } or _batch_has_applied_operation(batch)
    if has_mutations and not force:
        raise ToolError(
            "The batch has applied mutations; abandoning does not undo them. "
            "Pass force=true to abandon it anyway (it can still be undone "
            "afterwards)."
        )
    warning = (
        "Abandoning leaves applied mutations in place; the batch remains "
        "undoable with gramps_undo_write_batch."
        if has_mutations
        else None
    )
    if dry_run:
        response = {
            "batch_id": batch.id,
            "dry_run": True,
            "status": "abandoned",
            "previous_status": batch.status,
        }
        if warning:
            response["warning"] = warning
        return response
    store.append_event(
        batch.id,
        "batch_abandoned",
        payload={
            "batch": {
                "status": "abandoned",
                "finished_at": isoformat(),
            }
        },
    )
    response = {
        "batch_id": batch.id,
        "status": "abandoned",
        "previous_status": batch.status,
    }
    if warning:
        response["warning"] = warning
    return response


async def gramps_recover_write_batch(
    ctx: Context,
    batch_id: str,
    action: str = "reconcile",
    dry_run: bool = True,
    confirm: bool = False,
    force: bool = False,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """Reconcile, retry or abandon an interrupted write batch."""

    _require_writes(ctx)
    if action not in {"reconcile", "retry", "abandon"}:
        raise ToolError(f"Unknown recovery action: {action}")
    store = _store(ctx)
    batch = _load_batch_or_error(store, batch_id)
    _assert_same_tree(ctx, batch, force=force)
    if batch.requires_admin and not _admin_enabled(ctx):
        raise ToolError(
            "This batch requires GRAMPS_MCP_ENABLE_ADMIN=true"
        )
    if not dry_run and not confirm:
        raise ToolError(
            "Recovery requires confirm=true after reviewing the dry-run"
        )
    if dry_run or not idempotency_key:
        return await _execute_recovery_action(
            ctx,
            store,
            batch,
            action=action,
            dry_run=dry_run,
            force=force,
        )

    validate_idempotency_key(idempotency_key)
    request_hash = _action_request_hash(
        "gramps_recover_write_batch",
        batch_id=batch.id,
        action=action,
        force=force,
    )
    replay = _check_action_idempotency(
        ctx,
        store,
        "gramps_recover_write_batch",
        idempotency_key,
        request_hash,
    )
    if replay is not None:
        return replay
    system_batch = _new_batch(
        tool="gramps_recover_write_batch",
        origin="system",
        actor=_actor(ctx, None),
        attempt_id=new_attempt_id(),
        lease_expires_at=isoformat(utcnow() + timedelta(seconds=15 * 60)),
        tree=_tree_identity(ctx),
        key_hash=None,
        request_hash=request_hash,
        requires_admin=batch.requires_admin,
        attribution=_attribution(ctx),
    )
    system_batch.parent_batch_id = batch.id
    system_batch.references = {
        "recovery_of": batch.id,
        "action": action,
    }
    store.create_batch(system_batch)
    attempt_id = system_batch.attempt_id or new_attempt_id()
    store.append_event(
        system_batch.id,
        "batch_started",
        payload={
            "batch": {
                "status": "applying",
                "started_at": isoformat(),
                "attempt_id": attempt_id,
            }
        },
    )
    replay = _claim_action_idempotency(
        ctx,
        store,
        "gramps_recover_write_batch",
        idempotency_key,
        request_hash,
        system_batch.id,
    )
    if replay is not None:
        store.delete_batch(system_batch.id, force=True)
        return replay
    recorder = BatchRecorder(
        store,
        system_batch.id,
        attempt_id=attempt_id,
        actor=_actor(ctx, None),
        ctx=ctx,
        record_operations=True,
        destructive=True,
        backup_excluded=True,
    )
    try:
        result = await _execute_recovery_action(
            ctx,
            store,
            batch,
            action=action,
            dry_run=False,
            force=force,
        )
    except Exception as exc:
        recorder.finalize(
            "failed",
            result={
                "status": "failed",
                "error": f"{type(exc).__name__}: {exc}",
            },
        )
        raise
    result_status = str(result.get("status") or "applied")
    recorder.finalize(
        "applied"
        if result_status in {"applied", "undone", "abandoned"}
        else "partial",
        result=result,
    )
    response = dict(result)
    response["recovery_batch_id"] = system_batch.id
    return response


async def gramps_discard_write_batch(
    ctx: Context,
    batch_id: str,
    confirm: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    """Delete terminal batch files; protected batches require force."""

    _require_writes(ctx)
    if not confirm:
        raise ToolError(
            "Discarding a write batch requires confirm=true"
        )
    store = _store(ctx)
    if force:
        # A forced discard must also work when batch.json is corrupt or its
        # schema is invalid; loading is only a presence check here.
        try:
            store.load_batch(batch_id)
        except BatchNotFoundError as exc:
            raise ToolError(f"Write batch {batch_id} not found") from exc
        except (IntegrityError, JournalError, ValueError):
            pass
        deleted = store.delete_batch(batch_id, force=True)
        return {"batch_id": batch_id, "deleted": deleted}
    batch = _load_batch_or_error(store, batch_id)
    if batch.is_protected:
        raise ToolError(
            f"Batch {batch_id} is {batch.status}; pass force=true to delete it"
        )
    deleted = store.delete_batch(batch_id)
    return {"batch_id": batch_id, "deleted": deleted}


def register_write_safety_tools(
    mcp: MCPServer,
    *,
    toolsets: frozenset[str] = frozenset({"all"}),
    writes_enabled: bool = False,
    admin_enabled: bool = False,
) -> None:
    """Register the unified journal tools.

    Integration may pass this through the normal toolset/gate machinery; the
    function itself keeps registration independent of the existing tool
    tables so it can be adopted incrementally.
    """

    read_enabled = "all" in toolsets or bool(
        toolsets.intersection({"core", "writes", "review", "research"})
    )
    write_enabled = writes_enabled and (
        "all" in toolsets or "writes" in toolsets
    )
    read_tools = (
        (gramps_list_write_batches, "List write batches", READ_ONLY),
        (gramps_get_write_batch, "Get a write batch", READ_ONLY),
        (gramps_check_write_batch, "Check a write batch", READ_ONLY),
    )
    write_tools = (
        (
            gramps_undo_write_batch,
            "Undo a write batch",
            DESTRUCTIVE_WRITE,
        ),
        (
            gramps_recover_write_batch,
            "Recover a write batch",
            DESTRUCTIVE_WRITE,
        ),
        (
            gramps_discard_write_batch,
            "Discard a write batch",
            LOCAL_WRITE,
        ),
    )
    if read_enabled:
        for func, title, tool_annotations in read_tools:
            mcp.tool(
                name=func.__name__,
                title=title,
                description=func.__doc__,
                annotations=tool_annotations,
            )(audit_tool(tool_errors(func)))
    if write_enabled:
        for func, title, tool_annotations in write_tools:
            mcp.tool(
                name=func.__name__,
                title=title,
                description=func.__doc__,
                annotations=tool_annotations,
            )(audit_tool(tool_errors(func)))


__all__ = [
    "BatchRecorder",
    "JOURNAL_READ_TOOL_NAMES",
    "JOURNAL_TOOL_NAMES",
    "JOURNAL_WRITE_TOOL_NAMES",
    "gramps_check_write_batch",
    "gramps_discard_write_batch",
    "gramps_get_write_batch",
    "gramps_list_write_batches",
    "gramps_recover_write_batch",
    "gramps_undo_write_batch",
    "journal_tool",
    "register_write_safety_tools",
    "resolve_transaction_ids",
]
"""Durable write-ahead journal for Gramps mutations.

This module is intentionally self-contained: it must not import ``writes``,
``merge``, ``review`` or ``diff_tools`` so the write paths can all depend on
it without creating import cycles.  It provides:

* Pydantic models for write batches, operations, snapshots and idempotency;
* a secure file-backed :class:`WriteJournalStore` with a hash-chained WAL;
* idempotency-key claims and snapshot/result storage;
* a context-local recorder interface used by the integration layer.

Storage layout (default ``~/.local/state/gramps-mcp/journal``)::

    journal/
      .lock
      wb_<16 hex>/
        .lock
        batch.json
        events.jsonl
        result.json
        snapshots/op-0001-before.json.gz
      idempotency/<sha256(tool\\0key)>.json

Files are ``0600``, directories ``0700``.  Writes use ``O_NOFOLLOW``, atomic
``os.replace``, file and directory ``fsync`` and advisory locking.
"""

from __future__ import annotations

import gzip
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import time
import warnings
import zlib
from contextlib import contextmanager
from contextvars import ContextVar, Token
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, ValidationError

SCHEMA_VERSION = 1
BATCH_ID_RE = re.compile(r"^wb_[0-9a-f]{16}$")
ATTEMPT_ID_RE = re.compile(r"^att_[0-9a-f]{16}$")
IMPORT_BATCH_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
IDEMPOTENCY_FILE_RE = re.compile(r"^[0-9a-f]{64}$")
SNAPSHOT_REF_RE = re.compile(
    r"^snapshots/op-(\d+)-(before|after)\.json\.gz$"
)
HASH_PREFIX = "sha256:"

DEFAULT_MAX_BATCHES = 5000
DEFAULT_MAX_BATCH_BYTES = 16 * 1024 * 1024
DEFAULT_MAX_RESULT_BYTES = 16 * 1024 * 1024
DEFAULT_MAX_SNAPSHOT_BYTES = 128 * 1024 * 1024
DEFAULT_MAX_OPERATIONS = 1000
DEFAULT_MAX_EVENT_BYTES = 1024 * 1024
DEFAULT_MAX_EVENTS_BYTES = 64 * 1024 * 1024
DEFAULT_RETENTION_DAYS = 30
DEFAULT_IDEMPOTENCY_DAYS = 7
DEFAULT_LEASE_SECONDS = 15 * 60
LOCK_TIMEOUT_SECONDS = 30.0

BatchStatus = Literal[
    "prepared",
    "applying",
    "applied",
    "partial",
    "failed",
    "needs_reconciliation",
    "undoing",
    "undone",
    "undo_partial",
    "abandoned",
]
OperationStatus = Literal[
    "pending",
    "post_started",
    "applied",
    "failed",
    "unknown",
    "skipped",
]
TERMINAL_STATUSES = frozenset({"applied", "failed", "undone", "abandoned"})
PROTECTED_STATUSES = frozenset(
    {
        "prepared",
        "applying",
        "partial",
        "needs_reconciliation",
        "undoing",
        "undo_partial",
    }
)
ACTIVE_STATUSES = frozenset({"prepared", "applying", "undoing"})

_READ_ONLY_FIELDS = {
    "backlinks",
    "change",
    "extended",
    "profile",
    "soundex",
}
_SENSITIVE_REQUEST_KEYS = {
    "after",
    "before",
    "config",
    "content",
    "data",
    "filter",
    "merge_plan",
    "metadata",
    "object",
    "objects",
    "payload",
    "plan",
    "policy",
    "resolutions",
    "updates",
    "values",
}

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None  # type: ignore[assignment]


class JournalError(RuntimeError):
    """Base class for journal failures."""


class IntegrityError(JournalError, ValueError):
    """A journal file failed its integrity check."""


class BatchNotFoundError(JournalError, FileNotFoundError):
    """The requested write batch does not exist."""


class IdempotencyConflictError(JournalError):
    """An idempotency key was reused for a different request."""


class AttemptConflictError(JournalError):
    """A stale writer tried to update a batch owned by another attempt."""


class ProtectedBatchError(JournalError):
    """A protected batch cannot be deleted or abandoned without force."""


class JournalFullError(JournalError):
    """A configured journal bound was exceeded."""


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def isoformat(value: datetime | None = None) -> str:
    return (value or utcnow()).isoformat()


def parse_timestamp(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def new_batch_id() -> str:
    return f"wb_{secrets.token_hex(8)}"


def new_attempt_id() -> str:
    return f"att_{secrets.token_hex(8)}"


def new_import_batch_id(prefix: str = "imp") -> str:
    """Return an opaque identifier for a DNA/media import batch."""

    cleaned = re.sub(r"[^A-Za-z0-9_-]", "", prefix or "imp")[:16] or "imp"
    return f"{cleaned}_{secrets.token_hex(8)}"


def new_client_handle() -> str:
    """Return an opaque handle safe to persist before the first create POST."""

    return secrets.token_hex(16)


def _json_default(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, (set, frozenset)):
        return sorted(value)
    if isinstance(value, datetime):
        return value.isoformat()
    raise TypeError(f"Cannot serialize {type(value).__name__}")


def canonical_json(payload: Any, *, indent: int | None = None) -> bytes:
    return json.dumps(
        payload,
        sort_keys=True,
        indent=indent,
        separators=(",", ":") if indent is None else None,
        ensure_ascii=False,
        default=_json_default,
    ).encode("utf-8")


def _fingerprint_json(payload: Any) -> str:
    # Match merge.record_fingerprint exactly so transaction matching and
    # merge/diff fingerprints agree.
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), default=str
    )


def sha256_bytes(data: bytes) -> str:
    return HASH_PREFIX + hashlib.sha256(data).hexdigest()


def record_fingerprint(record: dict[str, Any]) -> str:
    """SHA-256 of a record with read-only/derived fields removed."""

    cleaned = {
        key: value
        for key, value in record.items()
        if key not in _READ_ONLY_FIELDS
    }
    digest = hashlib.sha256(
        _fingerprint_json(cleaned).encode("utf-8")
    ).hexdigest()
    return f"{HASH_PREFIX}{digest}"


def validate_idempotency_key(key: str) -> str:
    if not isinstance(key, str):
        raise ValueError("idempotency_key must be a string")
    if not 1 <= len(key) <= 128:
        raise ValueError("idempotency_key must be 1-128 characters")
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in key):
        raise ValueError("idempotency_key must not contain control characters")
    return key


def idempotency_key_hash(tool: str, key: str) -> str:
    validate_idempotency_key(key)
    digest = hashlib.sha256(f"{tool}\0{key}".encode("utf-8")).hexdigest()
    return f"{HASH_PREFIX}{digest}"


def idempotency_filename(tool: str, key: str) -> str:
    return hashlib.sha256(f"{tool}\0{key}".encode("utf-8")).hexdigest()


DEFAULT_HASH_EXCLUDES = frozenset(
    {
        "ctx",
        "idempotency_key",
        "auto_backup",
        "dry_run",
        "confirm",
        "interactive_confirm",
        "actor",
        "force_token",
        "force_confirmation_token",
    }
)


def build_request_hash(
    tool: str,
    arguments: dict[str, Any],
    *,
    exclude: frozenset[str] | set[str] = DEFAULT_HASH_EXCLUDES,
    extra: dict[str, Any] | None = None,
) -> str:
    """Return a canonical hash of the effective, replayable arguments."""

    payload = {
        "tool": tool,
        "arguments": {
            key: value
            for key, value in arguments.items()
            if key not in exclude and not key.startswith("_")
        },
    }
    if extra:
        payload["extra"] = extra
    return sha256_bytes(canonical_json(payload))


def _redact(value: Any, *, key: str | None = None, depth: int = 0) -> Any:
    if depth > 8:
        return "<redacted>"
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for child_key, child_value in value.items():
            if child_key in _SENSITIVE_REQUEST_KEYS:
                result[child_key] = "<redacted>"
            else:
                result[child_key] = _redact(
                    child_value, key=child_key, depth=depth + 1
                )
        return result
    if isinstance(value, (list, tuple)):
        return [
            _redact(item, key=key, depth=depth + 1) for item in value[:100]
        ]
    if isinstance(value, str) and len(value) > 300:
        return value[:300] + "..."
    return value


def redact_request(request: dict[str, Any]) -> dict[str, Any]:
    """Return the read-safe view of a stored, replayable request."""

    redacted = _redact(request)
    return redacted if isinstance(redacted, dict) else {"value": redacted}


class TreeIdentity(BaseModel):
    model_config = ConfigDict(extra="ignore")

    api_url: str = ""
    account_id: str = ""
    tree_id: str | None = None
    tree_identity_verified: bool = False


class JournalOperation(BaseModel):
    model_config = ConfigDict(extra="ignore")

    order: int
    op: str
    object_type: str | None = None
    handle: str | None = None
    planned_handle: str | None = None
    status: OperationStatus = "pending"
    request: dict[str, Any] = Field(default_factory=dict)
    before_ref: str | None = None
    after_ref: str | None = None
    before_etag: str | None = None
    after_etag: str | None = None
    before_fingerprint: str | None = None
    after_fingerprint: str | None = None
    before_sha256: str | None = None
    after_sha256: str | None = None
    transaction_ids: list[int] = Field(default_factory=list)
    task_id: str | None = None
    post_started: bool = False
    phases: list[dict[str, Any]] = Field(default_factory=list)
    created_at: str | None = None
    started_at: str | None = None
    finished_at: str | None = None
    error: str | None = None
    undoable: bool = True
    undo_kind: str | None = None
    undo_note: str | None = None
    result_summary: dict[str, Any] = Field(default_factory=dict)

    @property
    def target_handle(self) -> str | None:
        return self.handle or self.planned_handle


class AffectedRecord(BaseModel):
    model_config = ConfigDict(extra="ignore")

    object_type: str
    handle: str
    role: Literal[
        "target",
        "created",
        "deleted",
        "merge_phoenix",
        "merge_titanic",
        "related",
    ] = "target"
    existed_before: bool | None = None
    before_ref: str | None = None
    after_ref: str | None = None
    before_etag: str | None = None
    after_etag: str | None = None
    before_fingerprint: str | None = None
    after_fingerprint: str | None = None
    transaction_id: int | None = None


class PreflightCheck(BaseModel):
    model_config = ConfigDict(extra="ignore")

    target: str
    object_type: str | None = None
    handle: str | None = None
    expected_etag: str | None = None
    observed_etag: str | None = None
    expected_fingerprint: str | None = None
    observed_fingerprint: str | None = None
    ok: bool = True
    issue: str | None = None
    checked_at: str = Field(default_factory=isoformat)


class BackupRecord(BaseModel):
    model_config = ConfigDict(extra="ignore")

    requested: bool = False
    status: Literal[
        "not_requested",
        "pending",
        "running",
        "succeeded",
        "failed",
        "skipped",
    ] = "not_requested"
    backup_id: str | None = None
    task_id: str | None = None
    attempt_id: str | None = None
    error: str | None = None
    requested_at: str | None = None
    started_at: str | None = None
    finished_at: str | None = None


class UndoStep(BaseModel):
    model_config = ConfigDict(extra="ignore")

    order: int
    kind: str
    status: Literal[
        "pending",
        "post_started",
        "applied",
        "failed",
        "unknown",
        "skipped",
        "manual",
    ] = "pending"
    operation_order: int | None = None
    transaction_id: int | None = None
    object_type: str | None = None
    handle: str | None = None
    result: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None
    started_at: str | None = None
    finished_at: str | None = None


class UndoState(BaseModel):
    model_config = ConfigDict(extra="ignore")

    attempt_id: str | None = None
    status: Literal[
        "not_started",
        "pending",
        "undoing",
        "undone",
        "undo_partial",
        "failed",
    ] = "not_started"
    mode: str | None = None
    steps: list[UndoStep] = Field(default_factory=list)
    transaction_ids: list[int] = Field(default_factory=list)
    result: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None
    started_at: str | None = None
    finished_at: str | None = None


class IdempotencyRecord(BaseModel):
    model_config = ConfigDict(extra="ignore")

    tool: str
    key_hash: str
    request_hash: str
    batch_id: str
    created_at: str
    expires_at: str


class JournalEvent(BaseModel):
    model_config = ConfigDict(extra="ignore")

    seq: int
    timestamp: str
    event: str
    batch_id: str
    operation_order: int | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
    prev_hash: str | None = None
    event_hash: str | None = None

    def compute_hash(self) -> str:
        payload = self.model_dump(mode="json", exclude={"event_hash"})
        return sha256_bytes(canonical_json(payload))

    def seal(self) -> JournalEvent:
        self.event_hash = self.compute_hash()
        return self

    def integrity_ok(self) -> bool:
        if not self.event_hash:
            return False
        return hmac.compare_digest(self.event_hash, self.compute_hash())


class WriteBatch(BaseModel):
    model_config = ConfigDict(extra="ignore")

    schema_version: int = SCHEMA_VERSION
    id: str
    tool: str
    origin: Literal[
        "direct",
        "workflow",
        "extras",
        "merge",
        "review",
        "diff",
        "system",
    ] = "direct"
    record_operations: bool = True
    idempotency_key_hash: str | None = None
    request_hash: str | None = None
    actor: str = "local"
    # Schema-additive tenant/user attribution.  Legacy readers ignore these
    # optional fields; token rotation never changes their values.
    tenant: str | None = None
    authenticated_actor: str | None = None
    # Schema-additive import provenance.  DNA/media imports record the
    # source format, source hash, and caller-visible import batch here so
    # the journal entry remains reviewable after the fact.
    import_batch: str | None = None
    provenance: dict[str, Any] | None = None
    status: BatchStatus = "prepared"
    created_at: str = Field(default_factory=isoformat)
    updated_at: str = Field(default_factory=isoformat)
    started_at: str | None = None
    finished_at: str | None = None
    attempt_id: str | None = None
    lease_expires_at: str | None = None
    tree: TreeIdentity | None = None
    operations: list[JournalOperation] = Field(default_factory=list)
    affected: list[AffectedRecord] = Field(default_factory=list)
    preflight: list[PreflightCheck] = Field(default_factory=list)
    transaction_ids: list[int] = Field(default_factory=list)
    backup: BackupRecord = Field(default_factory=BackupRecord)
    undo: UndoState = Field(default_factory=UndoState)
    references: dict[str, Any] = Field(default_factory=dict)
    result_summary: dict[str, Any] = Field(default_factory=dict)
    result_ref: str | None = None
    requires_admin: bool = False
    parent_batch_id: str | None = None
    last_event_seq: int = 0
    last_event_hash: str | None = None
    content_hash: str | None = None
    error: str | None = None
    warnings: list[str] = Field(default_factory=list)

    def _hash_payload(
        self, *, include_empty_provenance: bool
    ) -> dict[str, Any]:
        payload = self.model_dump(mode="json", exclude={"content_hash"})
        # Keep hashes stable for batches written before these optional fields
        # existed.  Defaults are omitted; non-default values are covered.
        if payload.get("record_operations") is True:
            payload.pop("record_operations", None)
        for optional in ("tenant", "authenticated_actor"):
            if payload.get(optional) is None:
                payload.pop(optional, None)
        if not include_empty_provenance:
            for optional in ("import_batch", "provenance"):
                if payload.get(optional) is None:
                    payload.pop(optional, None)
        backup = payload.get("backup")
        if isinstance(backup, dict) and backup.get("attempt_id") is None:
            backup.pop("attempt_id", None)
        return payload

    def compute_hash(self) -> str:
        return sha256_bytes(
            canonical_json(
                self._hash_payload(include_empty_provenance=False)
            )
        )

    def _integrity_candidates(self) -> list[str]:
        """Return hashes accepted by :meth:`integrity_ok`.

        WS9b added optional ``import_batch``/``provenance`` fields.  Records
        written by older versions do not contain those keys, so the primary
        hash omits them when empty.  A legacy-compatible alternate is accepted
        only while both fields are empty; this covers records serialized by a
        transitional writer that included the keys with null values.  Once
        either field has a value, only the primary hash is accepted, so the
        provenance is tamper-evident.
        """

        candidates = [self.compute_hash()]
        if self.import_batch is None and self.provenance is None:
            candidates.append(
                sha256_bytes(
                    canonical_json(
                        self._hash_payload(
                            include_empty_provenance=True
                        )
                    )
                )
            )
        return candidates

    def seal(self) -> WriteBatch:
        self.content_hash = self.compute_hash()
        return self

    def integrity_ok(self) -> bool:
        if not self.content_hash:
            return False
        return any(
            hmac.compare_digest(self.content_hash, candidate)
            for candidate in self._integrity_candidates()
        )

    @property
    def is_terminal(self) -> bool:
        return self.status in TERMINAL_STATUSES

    @property
    def is_protected(self) -> bool:
        return self.status in PROTECTED_STATUSES

    def operation(self, order: int) -> JournalOperation | None:
        for operation in self.operations:
            if operation.order == order:
                return operation
        return None


@runtime_checkable
class RecorderProtocol(Protocol):
    """The subset of the recorder used by write-path integrations."""

    batch_id: str
    record_operations: bool

    def begin_operation(self, **kwargs: Any) -> JournalOperation | None: ...

    async def mark_post_started(
        self, order: int, *, phase: str | None = None
    ) -> JournalOperation | None: ...

    def mark_phase(
        self, order: int, phase: str, **details: Any
    ) -> JournalOperation | None: ...

    def finish_operation(
        self, order: int, **kwargs: Any
    ) -> JournalOperation | None: ...

    def fail_operation(
        self, order: int, error: Any, *, ambiguous: bool | None = None
    ) -> JournalOperation | None: ...

    def add_affected(self, *records: AffectedRecord) -> None: ...

    def add_preflight(self, *checks: PreflightCheck) -> None: ...

    def set_reference(self, key: str, value: Any) -> None: ...

    async def ensure_backup(self) -> BackupRecord: ...

    def finalize(self, status: str | None = None, **kwargs: Any) -> WriteBatch: ...


_RECORDER: ContextVar[Any | None] = ContextVar(
    "gramps_write_recorder", default=None
)
_SUSPEND_DEPTH: ContextVar[int] = ContextVar(
    "gramps_write_journal_suspend_depth", default=0
)


def record_batch_outcome(
    ctx: Any,
    batch: Any,
    status: str | None = None,
) -> None:
    """Emit a terminal journal-batch outcome metric.

    The journal store has no request context, so this helper is called by the
    recorder/finalization path that does.  It is intentionally best-effort:
    metrics must never affect write durability.
    """

    if ctx is None:
        return
    try:
        from .telemetry import emit_write_outcome

        tool = str(getattr(batch, "tool", "") or "unknown")
        outcome = str(
            status or getattr(batch, "status", "") or "unknown"
        )
        emit_write_outcome(ctx, tool, outcome, source="journal")
    except Exception:
        return


def record_import_provenance(
    recorder: Any,
    *,
    import_batch: str,
    provenance: dict[str, Any],
) -> None:
    """Attach import provenance to a journal batch, best-effort.

    The provenance is also stored in ``references`` so older readers that do
    not know the schema-additive ``import_batch``/``provenance`` fields can
    still review the import.  Journal failures never mask the actual write.
    """

    if recorder is None:
        return
    batch_id = str(import_batch or "")
    if batch_id and not IMPORT_BATCH_RE.fullmatch(batch_id):
        raise ValueError("Invalid import batch identifier")
    payload = {"import_batch": batch_id, "provenance": dict(provenance)}
    try:
        recorder.set_reference("import_batch", batch_id)
        recorder.set_reference("provenance", dict(provenance))
    except Exception:
        pass
    store = getattr(recorder, "store", None)
    journal_batch_id = getattr(recorder, "batch_id", None)
    if store is None or journal_batch_id is None:
        return
    try:
        store.append_event(
            journal_batch_id,
            "import_provenance",
            payload={"batch": payload},
        )
    except Exception:
        return


def current_recorder() -> Any | None:
    if _SUSPEND_DEPTH.get() > 0:
        return None
    return _RECORDER.get()


def get_recorder() -> Any | None:
    """Alias for :func:`current_recorder` used by integrations."""

    return current_recorder()


@contextmanager
def use_recorder(recorder: Any | None) -> Iterator[None]:
    """Install ``recorder`` for the duration of a block."""

    token = set_recorder(recorder)
    try:
        yield
    finally:
        reset_recorder(token)


def set_recorder(recorder: Any | None) -> Token:
    return _RECORDER.set(recorder)


def reset_recorder(token: Token) -> None:
    _RECORDER.reset(token)


def journaling_suspended() -> bool:
    return _SUSPEND_DEPTH.get() > 0


@contextmanager
def suspend_journaling() -> Iterator[None]:
    """Prevent nested/internal calls from creating duplicate operations."""

    token = _SUSPEND_DEPTH.set(_SUSPEND_DEPTH.get() + 1)
    try:
        yield
    finally:
        _SUSPEND_DEPTH.reset(token)


def _env_int(name: str, default: int, minimum: int, maximum: int) -> int:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return max(minimum, min(value, maximum))


def default_journal_dir() -> Path:
    configured = os.environ.get("GRAMPS_MCP_JOURNAL_DIR")
    if configured:
        return Path(configured).expanduser()
    state_home = Path(
        os.environ.get("XDG_STATE_HOME", "~/.local/state")
    ).expanduser()
    return state_home / "gramps-mcp" / "journal"


class WriteJournalStore:
    """Secure file-backed write journal."""

    def __init__(
        self,
        root: Path | None = None,
        *,
        max_batches: int | None = None,
        max_batch_bytes: int | None = None,
        max_result_bytes: int | None = None,
        max_snapshot_bytes: int | None = None,
        max_operations: int | None = None,
        retention_days: int | None = None,
        idempotency_days: int | None = None,
        snapshot_mode: str | None = None,
    ):
        self.root = Path(root).expanduser() if root is not None else default_journal_dir()
        self.max_batches = max_batches or _env_int(
            "GRAMPS_MCP_JOURNAL_MAX_BATCHES", DEFAULT_MAX_BATCHES, 1, 1_000_000
        )
        self.max_batch_bytes = max_batch_bytes or _env_int(
            "GRAMPS_MCP_JOURNAL_MAX_BATCH_BYTES",
            DEFAULT_MAX_BATCH_BYTES,
            4096,
            1024**3,
        )
        self.max_result_bytes = max_result_bytes or _env_int(
            "GRAMPS_MCP_JOURNAL_MAX_RESULT_BYTES",
            DEFAULT_MAX_RESULT_BYTES,
            1024,
            1024**3,
        )
        self.max_snapshot_bytes = max_snapshot_bytes or _env_int(
            "GRAMPS_MCP_JOURNAL_MAX_SNAPSHOT_BYTES",
            DEFAULT_MAX_SNAPSHOT_BYTES,
            1024,
            1024**3,
        )
        self.max_operations = max_operations or _env_int(
            "GRAMPS_MCP_JOURNAL_MAX_OPERATIONS",
            DEFAULT_MAX_OPERATIONS,
            1,
            100_000,
        )
        self.retention_days = (
            retention_days
            if retention_days is not None
            else _env_int(
                "GRAMPS_MCP_JOURNAL_RETENTION_DAYS",
                DEFAULT_RETENTION_DAYS,
                0,
                3650,
            )
        )
        self.idempotency_days = (
            idempotency_days
            if idempotency_days is not None
            else _env_int(
                "GRAMPS_MCP_JOURNAL_IDEMPOTENCY_DAYS",
                DEFAULT_IDEMPOTENCY_DAYS,
                0,
                3650,
            )
        )
        mode = (
            snapshot_mode
            or os.environ.get("GRAMPS_MCP_JOURNAL_SNAPSHOT_MODE", "full")
        ).strip().lower()
        if mode not in {"full", "metadata"}:
            raise ValueError("journal snapshot mode must be full or metadata")
        self.snapshot_mode = mode

    # -- paths and permissions ------------------------------------------

    def ensure_dir(self) -> None:
        from .identity import confine_tenant_path

        confined = confine_tenant_path(self.root)
        confined.mkdir(parents=True, mode=0o700, exist_ok=True)
        if os.name == "nt":  # pragma: no cover - Windows ACLs are authoritative
            return
        info = os.lstat(confined)
        if not stat.S_ISDIR(info.st_mode):
            raise JournalError(f"Journal path {confined} is not a directory")
        mode = stat.S_IMODE(info.st_mode)
        if mode & 0o077:
            try:
                os.chmod(confined, 0o700)
            except OSError as exc:
                warnings.warn(
                    f"Journal directory {self.root} is accessible by "
                    f"group/other (mode {mode:o}) and could not be tightened: "
                    f"{exc}",
                    RuntimeWarning,
                    stacklevel=2,
                )
            else:
                warnings.warn(
                    f"Tightened journal directory {self.root} permissions "
                    f"from {mode:o} to 700.",
                    RuntimeWarning,
                    stacklevel=2,
                )

    def dir_for(self, batch_id: str) -> Path:
        if not BATCH_ID_RE.fullmatch(batch_id):
            raise ValueError("Invalid write batch ID")
        from .identity import confine_tenant_path

        return confine_tenant_path(self.root / batch_id)

    def batch_path(self, batch_id: str) -> Path:
        return self.dir_for(batch_id) / "batch.json"

    def events_path(self, batch_id: str) -> Path:
        return self.dir_for(batch_id) / "events.jsonl"

    def result_path(self, batch_id: str) -> Path:
        return self.dir_for(batch_id) / "result.json"

    def snapshots_dir(self, batch_id: str) -> Path:
        return self.dir_for(batch_id) / "snapshots"

    def snapshot_path(self, batch_id: str, order: int, phase: str) -> Path:
        if order < 1 or phase not in {"before", "after"}:
            raise ValueError("Invalid snapshot reference")
        return self.snapshots_dir(batch_id) / f"op-{order:04d}-{phase}.json.gz"

    def _ensure_batch_dir(self, batch_id: str) -> Path:
        directory = self.dir_for(batch_id)
        directory.mkdir(parents=True, mode=0o700, exist_ok=True)
        if os.name != "nt":
            info = os.lstat(directory)
            if not stat.S_ISDIR(info.st_mode):
                raise JournalError(
                    f"Journal batch path {directory} is not a directory"
                )
            mode = stat.S_IMODE(info.st_mode)
            if mode & 0o077:
                os.chmod(directory, 0o700)
        return directory

    def _ensure_snapshots_dir(self, batch_id: str) -> Path:
        directory = self.snapshots_dir(batch_id)
        directory.mkdir(parents=True, mode=0o700, exist_ok=True)
        if os.name != "nt":
            info = os.lstat(directory)
            if not stat.S_ISDIR(info.st_mode):
                raise JournalError("Snapshot path is not a directory")
        return directory

    def _is_real_dir(self, path: Path) -> bool:
        try:
            return stat.S_ISDIR(os.lstat(path).st_mode)
        except (FileNotFoundError, OSError):
            return False

    def _batch_dir_exists(self, batch_id: str) -> bool:
        try:
            return self._is_real_dir(self.dir_for(batch_id))
        except ValueError:
            return False

    # -- locking ---------------------------------------------------------

    @contextmanager
    def _locked(
        self, batch_id: str | None = None, *, create: bool = True
    ) -> Iterator[None]:
        self.ensure_dir()
        if batch_id is None:
            lock_path = self.root / ".lock"
        else:
            if not BATCH_ID_RE.fullmatch(batch_id):
                raise ValueError("Invalid write batch ID")
            if create:
                directory = self._ensure_batch_dir(batch_id)
            else:
                directory = self.dir_for(batch_id)
                if not self._is_real_dir(directory):
                    raise BatchNotFoundError(
                        f"Write batch {batch_id} not found"
                    )
            lock_path = directory / ".lock"
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(lock_path, flags, 0o600)
        except OSError as exc:
            raise JournalError(f"Could not open journal lock: {exc}") from exc
        locked = False
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX)
                locked = True
            elif msvcrt is not None:  # pragma: no cover - Windows
                if os.fstat(fd).st_size == 0:
                    os.write(fd, b"\0")
                    os.fsync(fd)
                deadline = time.monotonic() + LOCK_TIMEOUT_SECONDS
                while True:
                    try:
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                        locked = True
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise TimeoutError(
                                f"Timed out waiting for journal lock {lock_path}"
                            )
                        time.sleep(0.05)
            yield
        finally:
            if locked:
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                elif msvcrt is not None:  # pragma: no cover - Windows
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            os.close(fd)

    # -- low-level IO ----------------------------------------------------

    @staticmethod
    def _fsync_dir(path: Path) -> None:
        if os.name == "nt":
            return
        try:
            fd = os.open(path, os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    @classmethod
    def _atomic_write(cls, path: Path, data: bytes) -> None:
        temporary = path.parent / f".{path.name}.{secrets.token_hex(4)}.tmp"
        flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_NOFOLLOW", 0)
        )
        fd = os.open(temporary, flags, 0o600)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
            cls._fsync_dir(path.parent)
        finally:
            try:
                if temporary.exists():
                    temporary.unlink()
            except OSError:
                pass

    @staticmethod
    def _read_bytes(path: Path, *, max_bytes: int) -> bytes:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(path, flags)
        except OSError as exc:
            raise IntegrityError(f"Could not safely read {path.name}: {exc}") from exc
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise IntegrityError(f"{path} is not a regular file")
            if info.st_size > max_bytes:
                raise JournalFullError(f"{path.name} is too large")
            with os.fdopen(fd, "rb") as handle:
                fd = -1
                return handle.read()
        finally:
            if fd != -1:
                os.close(fd)

    @staticmethod
    def _append_bytes(path: Path, data: bytes) -> None:
        flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_APPEND
            | getattr(os, "O_NOFOLLOW", 0)
        )
        try:
            fd = os.open(path, flags, 0o600)
        except OSError as exc:
            raise JournalError(f"Could not append journal event: {exc}") from exc
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise JournalError("Journal event log is not a regular file")
            with os.fdopen(fd, "ab", closefd=False) as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
        finally:
            os.close(fd)

    # -- event application ----------------------------------------------

    def _upsert_operation(
        self, batch: WriteBatch, payload: dict[str, Any]
    ) -> None:
        operation = JournalOperation.model_validate(payload)
        for index, existing in enumerate(batch.operations):
            if existing.order == operation.order:
                batch.operations[index] = operation
                return
        if len(batch.operations) >= self.max_operations:
            raise JournalFullError(
                f"A write batch cannot contain more than "
                f"{self.max_operations} operations"
            )
        batch.operations.append(operation)
        batch.operations.sort(key=lambda item: item.order)

    @staticmethod
    def _upsert_affected(
        batch: WriteBatch, payload: dict[str, Any]
    ) -> None:
        record = AffectedRecord.model_validate(payload)
        for index, existing in enumerate(batch.affected):
            if (
                existing.object_type == record.object_type
                and existing.handle == record.handle
                and existing.role == record.role
            ):
                batch.affected[index] = record
                return
        if len(batch.affected) < 10_000:
            batch.affected.append(record)

    @staticmethod
    def _apply_batch_patch(
        batch: WriteBatch, patch: dict[str, Any]
    ) -> None:
        managed = {
            "content_hash",
            "last_event_seq",
            "last_event_hash",
            "operations",
            "affected",
            "preflight",
        }
        fields = type(batch).model_fields
        for key, value in patch.items():
            if key in managed or key not in fields:
                continue
            if key == "tree" and isinstance(value, dict):
                batch.tree = TreeIdentity.model_validate(value)
            elif key == "backup" and isinstance(value, dict):
                batch.backup = BackupRecord.model_validate(value)
            elif key == "undo" and isinstance(value, dict):
                batch.undo = UndoState.model_validate(value)
            else:
                setattr(batch, key, value)

    def _apply_event_payload(
        self, batch: WriteBatch, payload: dict[str, Any]
    ) -> WriteBatch:
        snapshot = payload.get("snapshot")
        if isinstance(snapshot, dict):
            try:
                batch = WriteBatch.model_validate(snapshot)
            except ValidationError as exc:
                raise IntegrityError(
                    "Journal event contains an invalid batch snapshot"
                ) from exc
        patch = payload.get("batch")
        if isinstance(patch, dict):
            self._apply_batch_patch(batch, patch)
        operation = payload.get("operation")
        if isinstance(operation, dict):
            self._upsert_operation(batch, operation)
        operations = payload.get("operations")
        if isinstance(operations, list):
            for item in operations:
                if isinstance(item, dict):
                    self._upsert_operation(batch, item)
        affected = payload.get("affected")
        if isinstance(affected, dict):
            self._upsert_affected(batch, affected)
        affected_list = payload.get("affected_list")
        if isinstance(affected_list, list):
            for item in affected_list:
                if isinstance(item, dict):
                    self._upsert_affected(batch, item)
        preflight = payload.get("preflight")
        if isinstance(preflight, dict):
            if len(batch.preflight) < 10_000:
                batch.preflight.append(
                    PreflightCheck.model_validate(preflight)
                )
        preflight_list = payload.get("preflight_list")
        if isinstance(preflight_list, list):
            for item in preflight_list:
                if isinstance(item, dict) and len(batch.preflight) < 10_000:
                    batch.preflight.append(PreflightCheck.model_validate(item))
        undo = payload.get("undo")
        if isinstance(undo, dict):
            batch.undo = UndoState.model_validate(undo)
        undo_step = payload.get("undo_step")
        if isinstance(undo_step, dict):
            step = UndoStep.model_validate(undo_step)
            for index, existing in enumerate(batch.undo.steps):
                if existing.order == step.order:
                    batch.undo.steps[index] = step
                    break
            else:
                batch.undo.steps.append(step)
                batch.undo.steps.sort(key=lambda item: item.order)
        transaction_ids = payload.get("transaction_ids")
        if isinstance(transaction_ids, list):
            for transaction_id in transaction_ids:
                if (
                    isinstance(transaction_id, int)
                    and transaction_id not in batch.transaction_ids
                ):
                    batch.transaction_ids.append(transaction_id)
        return batch

    # -- events ----------------------------------------------------------

    def _read_events_unlocked(self, batch_id: str) -> list[JournalEvent]:
        path = self.events_path(batch_id)
        if not os.path.lexists(path):
            return []
        if path.is_symlink():
            raise IntegrityError("Journal event log is a symlink")
        data = self._read_bytes(path, max_bytes=DEFAULT_MAX_EVENTS_BYTES)
        # A crash can leave an uncommitted partial final line.  Complete
        # lines are strictly validated; only a trailing fragment without a
        # newline is ignored.
        complete = data
        if data and not data.endswith(b"\n"):
            complete = data[: data.rfind(b"\n") + 1]
        events: list[JournalEvent] = []
        previous_hash: str | None = None
        for line_number, line in enumerate(complete.splitlines(), start=1):
            if not line.strip():
                continue
            try:
                payload = json.loads(line.decode("utf-8"))
                event = JournalEvent.model_validate(payload)
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                raise IntegrityError(
                    f"Event log for {batch_id} is corrupt at line {line_number}"
                ) from exc
            if event.batch_id != batch_id or event.seq != len(events) + 1:
                raise IntegrityError(
                    f"Event log for {batch_id} is out of sequence"
                )
            if event.prev_hash != previous_hash:
                raise IntegrityError(
                    f"Event log for {batch_id} has a broken hash chain"
                )
            if not event.integrity_ok():
                raise IntegrityError(
                    f"Event log for {batch_id} failed its integrity check"
                )
            events.append(event)
            previous_hash = event.event_hash
        return events

    def read_events(self, batch_id: str) -> list[JournalEvent]:
        with self._locked(batch_id, create=False):
            return self._read_events_unlocked(batch_id)

    def _append_event_unlocked(
        self,
        batch: WriteBatch,
        event_type: str,
        *,
        operation_order: int | None = None,
        payload: dict[str, Any] | None = None,
        expected_last_seq: int | None = None,
    ) -> WriteBatch:
        if (
            expected_last_seq is not None
            and batch.last_event_seq != expected_last_seq
        ):
            raise AttemptConflictError(
                f"Batch {batch.id} advanced past sequence {expected_last_seq}"
            )
        event_payload = payload or {}
        event = JournalEvent(
            seq=batch.last_event_seq + 1,
            timestamp=isoformat(),
            event=event_type,
            batch_id=batch.id,
            operation_order=operation_order,
            payload=event_payload,
            prev_hash=batch.last_event_hash,
        ).seal()
        encoded = canonical_json(event.model_dump(mode="json")) + b"\n"
        if len(encoded) > DEFAULT_MAX_EVENT_BYTES:
            raise JournalFullError("Journal event exceeds its size limit")
        events_path = self.events_path(batch.id)
        try:
            current_size = events_path.stat().st_size
        except FileNotFoundError:
            current_size = 0
        if current_size + len(encoded) > DEFAULT_MAX_EVENTS_BYTES:
            raise JournalFullError("Journal event log exceeds its size limit")
        # Apply to a copy first so a validation/limit failure cannot leave
        # an uncommittable event in the WAL.
        candidate = batch.model_copy(deep=True)
        candidate = self._apply_event_payload(candidate, event_payload)
        candidate.last_event_seq = event.seq
        candidate.last_event_hash = event.event_hash
        candidate.updated_at = event.timestamp
        candidate.content_hash = candidate.compute_hash()
        encoded_batch = canonical_json(
            candidate.model_dump(mode="json"), indent=2
        )
        if len(encoded_batch) > self.max_batch_bytes:
            raise JournalFullError("Write batch metadata exceeds its size limit")
        self._append_bytes(self.events_path(batch.id), encoded)
        self._atomic_write(self.batch_path(batch.id), encoded_batch)
        return candidate

    def append_event(
        self,
        batch_id: str,
        event_type: str,
        *,
        operation_order: int | None = None,
        payload: dict[str, Any] | None = None,
        expected_last_seq: int | None = None,
    ) -> WriteBatch:
        with self._locked(batch_id, create=False):
            batch = self._load_unlocked(batch_id)
            return self._append_event_unlocked(
                batch,
                event_type,
                operation_order=operation_order,
                payload=payload,
                expected_last_seq=expected_last_seq,
            )

    def _replay_events_unlocked(self, batch_id: str) -> WriteBatch:
        events = self._read_events_unlocked(batch_id)
        if not events:
            raise BatchNotFoundError(
                f"Write batch {batch_id} has no event log"
            )
        first = events[0]
        snapshot = first.payload.get("snapshot")
        if first.event != "batch_prepared" or not isinstance(snapshot, dict):
            raise IntegrityError(
                f"Event log for {batch_id} has no prepared batch header"
            )
        batch = WriteBatch.model_validate(snapshot)
        if batch.id != batch_id:
            raise IntegrityError("Batch ID does not match its directory")
        for event in events[1:]:
            batch = self._apply_event_payload(batch, event.payload)
        batch.last_event_seq = events[-1].seq
        batch.last_event_hash = events[-1].event_hash
        batch.content_hash = batch.compute_hash()
        return batch

    def replay_events(self, batch_id: str) -> WriteBatch:
        """Rebuild a batch from its event log."""

        with self._locked(batch_id, create=False):
            return self._replay_events_unlocked(batch_id)

    def _load_unlocked(self, batch_id: str) -> WriteBatch:
        path = self.batch_path(batch_id)
        batch: WriteBatch | None = None
        if os.path.lexists(path) and path.is_symlink():
            raise IntegrityError(f"Write batch {batch_id} is a symlink")
        if os.path.lexists(path):
            raw = self._read_bytes(path, max_bytes=self.max_batch_bytes)
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise IntegrityError(
                    f"Write batch {batch_id} is corrupt"
                ) from exc
            if not isinstance(payload, dict):
                raise IntegrityError(f"Write batch {batch_id} is corrupt")
            try:
                batch = WriteBatch.model_validate(payload)
            except ValidationError as exc:
                raise IntegrityError(
                    f"Write batch {batch_id} is corrupt"
                ) from exc
            if batch.schema_version != SCHEMA_VERSION:
                raise IntegrityError(
                    f"Unsupported write batch schema for {batch_id}"
                )
            if batch.id != batch_id:
                raise IntegrityError("Write batch ID does not match its directory")
            if not batch.integrity_ok():
                # A present but tampered batch.json is rejected, never
                # silently rebuilt from the event log.
                raise IntegrityError(
                    f"Write batch {batch_id} failed its integrity check"
                )
        events = self._read_events_unlocked(batch_id)
        if batch is None:
            if not events:
                raise BatchNotFoundError(f"Write batch {batch_id} not found")
            batch = self._replay_events_unlocked(batch_id)
            self._atomic_write(
                self.batch_path(batch_id),
                canonical_json(batch.model_dump(mode="json"), indent=2),
            )
            return batch
        if batch.last_event_seq:
            if len(events) < batch.last_event_seq:
                raise IntegrityError(
                    f"Event log for {batch_id} is shorter than the batch state"
                )
            anchor = events[batch.last_event_seq - 1]
            if anchor.event_hash != batch.last_event_hash:
                raise IntegrityError(
                    f"Event log for {batch_id} does not match the batch state"
                )
        if len(events) > batch.last_event_seq:
            for event in events[batch.last_event_seq :]:
                batch = self._apply_event_payload(batch, event.payload)
            batch.last_event_seq = events[-1].seq
            batch.last_event_hash = events[-1].event_hash
            batch.updated_at = events[-1].timestamp
            batch.content_hash = batch.compute_hash()
            self._atomic_write(
                self.batch_path(batch_id),
                canonical_json(batch.model_dump(mode="json"), indent=2),
            )
        return batch

    def load_batch(self, batch_id: str) -> WriteBatch:
        if not BATCH_ID_RE.fullmatch(batch_id):
            raise ValueError("Invalid write batch ID")
        if not self._is_real_dir(self.dir_for(batch_id)):
            raise BatchNotFoundError(f"Write batch {batch_id} not found")
        with self._locked(batch_id, create=False):
            return self._load_unlocked(batch_id)

    # -- batch CRUD ------------------------------------------------------

    def create_batch(self, batch: WriteBatch) -> WriteBatch:
        if not BATCH_ID_RE.fullmatch(batch.id):
            raise ValueError("Invalid write batch ID")
        self.ensure_dir()
        with self._locked():
            existing = sum(
                1
                for path in self.root.iterdir()
                if BATCH_ID_RE.fullmatch(path.name) and self._is_real_dir(path)
            )
            if existing >= self.max_batches:
                raise JournalFullError(
                    f"The write journal has reached {self.max_batches} batches"
                )
            directory = self.dir_for(batch.id)
            if directory.exists():
                if (
                    self.batch_path(batch.id).exists()
                    or self.events_path(batch.id).exists()
                ):
                    raise JournalError("Write batch ID already exists")
                self._remove_tree(directory)
            self._ensure_batch_dir(batch.id)
            # Write the genesis WAL event first.  ``batch.json`` is a
            # materialized view of that event, so a crash can never leave a
            # batch header that is absent from the hash-chained log.
            snapshot = batch.model_dump(mode="json", exclude={"content_hash"})
            batch = self._append_event_unlocked(
                batch,
                "batch_prepared",
                payload={"snapshot": snapshot},
            )
            return batch

    def save_batch(
        self,
        batch: WriteBatch,
        *,
        expected_attempt_id: str | None = None,
        expected_content_hash: str | None = None,
    ) -> WriteBatch:
        with self._locked(batch.id, create=False):
            current = self._load_unlocked(batch.id)
            if (
                expected_attempt_id is not None
                and current.attempt_id != expected_attempt_id
            ):
                raise AttemptConflictError(
                    f"Batch {batch.id} is owned by a different attempt"
                )
            if (
                expected_content_hash is not None
                and current.content_hash != expected_content_hash
            ):
                raise AttemptConflictError(
                    f"Batch {batch.id} changed since it was read"
                )
            batch.updated_at = isoformat()
            batch.content_hash = batch.compute_hash()
            encoded = canonical_json(batch.model_dump(mode="json"), indent=2)
            if len(encoded) > self.max_batch_bytes:
                raise JournalFullError("Write batch metadata exceeds its limit")
            self._atomic_write(self.batch_path(batch.id), encoded)
            return batch

    def claim_attempt(
        self,
        batch_id: str,
        attempt_id: str,
        lease_expires_at: str,
        *,
        expected_attempt_id: str | None = None,
        force: bool = False,
    ) -> WriteBatch:
        with self._locked(batch_id, create=False):
            batch = self._load_unlocked(batch_id)
            if (
                expected_attempt_id is not None
                and batch.attempt_id != expected_attempt_id
            ):
                raise AttemptConflictError(
                    f"Batch {batch_id} is owned by a different attempt"
                )
            if (
                not force
                and batch.attempt_id
                and batch.attempt_id != attempt_id
                and self.lease_is_live(batch)
            ):
                raise AttemptConflictError(
                    f"Batch {batch_id} has a live writer lease"
                )
            return self._append_event_unlocked(
                batch,
                "attempt_claimed",
                payload={
                    "batch": {
                        "attempt_id": attempt_id,
                        "lease_expires_at": lease_expires_at,
                        "status": "applying",
                        "started_at": batch.started_at or isoformat(),
                    }
                },
            )

    def heartbeat(
        self, batch_id: str, attempt_id: str, lease_expires_at: str
    ) -> WriteBatch:
        with self._locked(batch_id, create=False):
            batch = self._load_unlocked(batch_id)
            if batch.attempt_id != attempt_id:
                raise AttemptConflictError(
                    f"Batch {batch_id} is owned by a different attempt"
                )
            batch.lease_expires_at = lease_expires_at
            batch.content_hash = batch.compute_hash()
            self._atomic_write(
                self.batch_path(batch_id),
                canonical_json(batch.model_dump(mode="json"), indent=2),
            )
            return batch

    @staticmethod
    def lease_is_live(
        batch: WriteBatch, now: datetime | None = None
    ) -> bool:
        expires = parse_timestamp(batch.lease_expires_at)
        if expires is None:
            return False
        return expires > (now or utcnow())

    def recover_stale(
        self, batch_id: str, *, now: datetime | None = None
    ) -> tuple[WriteBatch, bool]:
        """Move an expired in-flight batch to a safe, reconcilable state.

        ``prepared``/``applying`` batches are classified from their operation
        outcomes.  An interrupted ``undoing`` batch becomes ``undo_partial``
        so the remaining undo steps can be resumed; an already
        ``undo_partial`` batch is left alone.
        """

        with self._locked(batch_id, create=False):
            batch = self._load_unlocked(batch_id)
            if batch.status == "undo_partial":
                return batch, False
            if batch.status not in {"prepared", "applying", "undoing"}:
                return batch, False
            if self.lease_is_live(batch, now):
                return batch, False
            if batch.status == "undoing":
                status: BatchStatus = "undo_partial"
            else:
                ambiguous = any(
                    operation.status in {"post_started", "unknown"}
                    or (
                        operation.post_started
                        and operation.status
                        not in {"applied", "failed", "skipped"}
                    )
                    for operation in batch.operations
                )
                statuses = {operation.status for operation in batch.operations}
                if ambiguous:
                    status = "needs_reconciliation"
                elif "applied" in statuses:
                    status = (
                        "partial"
                        if statuses.intersection({"pending", "failed", "skipped"})
                        else "applied"
                    )
                else:
                    status = "failed"
            batch = self._append_event_unlocked(
                batch,
                "batch_stale_recovered",
                payload={
                    "batch": {
                        "status": status,
                        "finished_at": isoformat(),
                        "error": "The writer lease expired before completion.",
                    }
                },
            )
            return batch, True

    def list_batches(
        self,
        *,
        status: str | None = None,
        tool: str | None = None,
        origin: str | None = None,
        limit: int = 100,
    ) -> tuple[list[WriteBatch], list[dict[str, Any]]]:
        self.ensure_dir()
        batches: list[WriteBatch] = []
        skipped: list[dict[str, Any]] = []
        with self._locked():
            for path in sorted(self.root.iterdir()):
                if not BATCH_ID_RE.fullmatch(path.name):
                    continue
                if not self._is_real_dir(path):
                    # Symlinked batch directories are never followed.
                    continue
                try:
                    batch = self.load_batch(path.name)
                except Exception as exc:
                    skipped.append(
                        {
                            "id": path.name,
                            "error": f"{type(exc).__name__}: {exc}",
                        }
                    )
                    continue
                if status and batch.status != status:
                    continue
                if tool and batch.tool != tool:
                    continue
                if origin and batch.origin != origin:
                    continue
                batches.append(batch)
        batches.sort(
            key=lambda item: (
                parse_timestamp(item.created_at)
                or datetime.min.replace(tzinfo=timezone.utc)
            ),
            reverse=True,
        )
        return batches[: max(1, limit)], skipped

    def delete_batch(self, batch_id: str, *, force: bool = False) -> bool:
        if not self._is_real_dir(self.dir_for(batch_id)):
            return False
        removed = False
        with self._locked(batch_id, create=False):
            try:
                batch = self._load_unlocked(batch_id)
            except BatchNotFoundError:
                if not force:
                    return False
                # The directory exists but has no readable batch header or
                # event log.  A forced discard may still remove it.
                self._remove_tree(self.dir_for(batch_id))
                removed = True
            except (IntegrityError, JournalError, ValueError):
                if not force:
                    raise
                # Corrupt or tampered batches cannot be classified, so only
                # an explicit forced discard may remove their files.
                self._remove_tree(self.dir_for(batch_id))
                removed = True
            else:
                if batch.is_protected and not force:
                    raise ProtectedBatchError(
                        f"Batch {batch_id} is {batch.status}; pass force=true "
                        "to delete it"
                    )
                self._remove_tree(self.dir_for(batch_id))
                removed = True
        if removed:
            self.delete_idempotency_for_batch(batch_id)
        return removed

    def _remove_tree(self, path: Path) -> None:
        """Remove a tree without following symlinks."""

        try:
            info = os.lstat(path)
        except FileNotFoundError:
            return
        if not stat.S_ISDIR(info.st_mode):
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            return
        for entry in os.scandir(path):
            child = Path(entry.path)
            if entry.is_dir(follow_symlinks=False):
                self._remove_tree(child)
            else:
                try:
                    child.unlink()
                except FileNotFoundError:
                    pass
        try:
            path.rmdir()
        except FileNotFoundError:
            pass

    # -- snapshots and results ------------------------------------------

    def write_snapshot(
        self,
        batch_id: str,
        order: int,
        phase: str,
        record: dict[str, Any] | None,
        *,
        etag: str | None = None,
        fingerprint: str | None = None,
        object_type: str | None = None,
        handle: str | None = None,
    ) -> dict[str, Any]:
        path = self.snapshot_path(batch_id, order, phase)
        self._ensure_snapshots_dir(batch_id)
        if record is not None:
            fingerprint = fingerprint or record_fingerprint(record)
            if object_type is None and isinstance(record.get("_class"), str):
                object_type = record["_class"]
            if handle is None and isinstance(record.get("handle"), str):
                handle = record["handle"]
        payload: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "mode": self.snapshot_mode,
            "order": order,
            "phase": phase,
            "object_type": object_type,
            "handle": handle,
            "etag": etag,
            "fingerprint": fingerprint,
        }
        if self.snapshot_mode == "full" and record is not None:
            payload["record"] = record
        raw = canonical_json(payload)
        if len(raw) > self.max_snapshot_bytes:
            raise JournalFullError("Snapshot exceeds its size limit")
        compressed = gzip.compress(raw, compresslevel=6, mtime=0)
        if len(compressed) > self.max_snapshot_bytes:
            raise JournalFullError("Compressed snapshot exceeds its size limit")
        self._atomic_write(path, compressed)
        return {
            "ref": f"snapshots/op-{order:04d}-{phase}.json.gz",
            "sha256": sha256_bytes(compressed),
            "size": len(compressed),
            "mode": self.snapshot_mode,
            "fingerprint": fingerprint,
        }

    def read_snapshot(
        self,
        batch_id: str,
        ref: str,
        *,
        max_bytes: int | None = None,
        expected_sha256: str | None = None,
    ) -> dict[str, Any]:
        match = SNAPSHOT_REF_RE.fullmatch(ref)
        if not match:
            raise ValueError("Invalid snapshot reference")
        path = self.dir_for(batch_id) / ref
        if path.parent != self.snapshots_dir(batch_id):
            raise ValueError("Invalid snapshot path")
        limit = max_bytes or self.max_snapshot_bytes
        compressed = self._read_bytes(path, max_bytes=limit)
        if expected_sha256 and not hmac.compare_digest(
            sha256_bytes(compressed), expected_sha256
        ):
            raise IntegrityError(
                f"Snapshot {ref} for {batch_id} failed its integrity check"
            )
        try:
            decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
            raw = decompressor.decompress(compressed, limit + 1)
            if len(raw) > limit:
                raise JournalFullError("Snapshot expands beyond its size limit")
            if decompressor.unconsumed_tail:
                raise JournalFullError("Snapshot expands beyond its size limit")
            raw += decompressor.flush()
            if not decompressor.eof:
                raise IntegrityError("Snapshot is truncated")
        except zlib.error as exc:
            raise IntegrityError("Snapshot is corrupt") from exc
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise IntegrityError("Snapshot is corrupt") from exc
        if not isinstance(payload, dict):
            raise IntegrityError("Snapshot is corrupt")
        return payload

    def read_snapshot_record(
        self,
        batch_id: str,
        ref: str | None,
        *,
        expected_sha256: str | None = None,
    ) -> dict[str, Any] | None:
        if not ref:
            return None
        payload = self.read_snapshot(
            batch_id, ref, expected_sha256=expected_sha256
        )
        if payload.get("mode") != "full":
            return None
        record = payload.get("record")
        return record if isinstance(record, dict) else None

    def write_result(self, batch_id: str, result: Any) -> str:
        encoded = canonical_json(result)
        if len(encoded) > self.max_result_bytes:
            raise JournalFullError("Result exceeds its size limit")
        self._atomic_write(self.result_path(batch_id), encoded)
        return sha256_bytes(encoded)

    def read_result(
        self, batch_id: str, expected_ref: str | None = None
    ) -> Any:
        path = self.result_path(batch_id)
        if not os.path.lexists(path):
            return None
        if path.is_symlink():
            raise IntegrityError(f"Result for {batch_id} is a symlink")
        raw = self._read_bytes(path, max_bytes=self.max_result_bytes)
        if expected_ref and not hmac.compare_digest(
            sha256_bytes(raw), expected_ref
        ):
            raise IntegrityError(f"Result for {batch_id} failed its integrity check")
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise IntegrityError(f"Result for {batch_id} is corrupt") from exc

    def batch_size(self, batch_id: str) -> int:
        directory = self.dir_for(batch_id)
        total = 0
        if not self._is_real_dir(directory):
            return 0
        for entry in os.scandir(directory):
            if entry.is_symlink():
                continue
            if entry.is_dir(follow_symlinks=False):
                for child in os.scandir(entry.path):
                    if child.is_file(follow_symlinks=False):
                        total += child.stat(follow_symlinks=False).st_size
            elif entry.is_file(follow_symlinks=False):
                total += entry.stat(follow_symlinks=False).st_size
        return total

    # -- idempotency -----------------------------------------------------

    def idempotency_dir(self) -> Path:
        self.ensure_dir()
        from .identity import confine_tenant_path

        directory = confine_tenant_path(self.root / "idempotency")
        directory.mkdir(parents=True, mode=0o700, exist_ok=True)
        if os.name != "nt":
            info = os.lstat(directory)
            if not stat.S_ISDIR(info.st_mode):
                raise JournalError("Idempotency path is not a directory")
        return directory

    def idempotency_path(self, tool: str, key: str) -> Path:
        return self.idempotency_dir() / f"{idempotency_filename(tool, key)}.json"

    def _read_idempotency_path(self, path: Path) -> IdempotencyRecord:
        raw = self._read_bytes(path, max_bytes=64 * 1024)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise IntegrityError("Idempotency record is corrupt") from exc
        try:
            return IdempotencyRecord.model_validate(payload)
        except ValidationError as exc:
            raise IntegrityError("Idempotency record is corrupt") from exc

    def _discard_invalid_idempotency(self, path: Path) -> bool:
        """Remove an unreadable claim while the caller holds the global lock.

        Claims are published with an atomic hard link, so a valid concurrent
        writer never exposes a partial file.  A zero-length or malformed file
        is therefore crash debris from an older writer and must not poison the
        key forever.
        """

        try:
            info = os.lstat(path)
        except FileNotFoundError:
            return False
        if not stat.S_ISREG(info.st_mode):
            return False
        try:
            path.unlink()
        except FileNotFoundError:
            return False
        self._fsync_dir(path.parent)
        return True

    def _read_idempotency_when_ready(
        self, path: Path
    ) -> IdempotencyRecord:
        """Read a just-claimed key, tolerating the writer's short window.

        ``O_EXCL`` makes the claim atomic, but a competing reader can open
        the file before the creator has written its JSON.  Retry briefly
        instead of reporting a spurious integrity failure.
        """

        last_error: IntegrityError | None = None
        for _ in range(100):
            try:
                return self._read_idempotency_path(path)
            except IntegrityError as exc:
                last_error = exc
                time.sleep(0.001)
        assert last_error is not None
        raise last_error

    def get_idempotency(
        self, tool: str, key: str
    ) -> IdempotencyRecord | None:
        path = self.idempotency_path(tool, key)
        with self._locked():
            if not os.path.lexists(path):
                return None
            try:
                return self._read_idempotency_when_ready(path)
            except IntegrityError:
                # Atomic publication means a malformed claim is crash debris,
                # not a writer still in progress.
                self._discard_invalid_idempotency(path)
                return None

    def _write_idempotency(
        self, path: Path, record: IdempotencyRecord
    ) -> bool:
        """Publish a complete claim atomically without replacing a winner.

        The record is written and fsynced in a temporary file, then hard-linked
        into place.  ``link`` fails if the destination exists, so readers see
        either no claim or the complete JSON document, never a zero-length
        file left by a crash between ``open(O_EXCL)`` and ``write``.
        """

        directory = path.parent
        temporary = directory / f".{path.name}.{secrets.token_hex(8)}.tmp"
        data = canonical_json(record.model_dump(mode="json"))
        flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_NOFOLLOW", 0)
        )
        fd = -1
        try:
            fd = os.open(temporary, flags, 0o600)
            with os.fdopen(fd, "wb") as handle:
                fd = -1
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.link(temporary, path)
            except FileExistsError:
                return False
            except OSError as exc:
                raise JournalError(
                    f"Could not claim idempotency key: {exc}"
                ) from exc
            self._fsync_dir(directory)
            return True
        except OSError as exc:
            raise JournalError(f"Could not claim idempotency key: {exc}") from exc
        finally:
            if fd != -1:
                try:
                    os.close(fd)
                except OSError:
                    pass
            try:
                temporary.unlink()
            except OSError:
                pass

    def claim_idempotency(
        self,
        tool: str,
        key: str,
        request_hash: str,
        batch_id: str,
        *,
        ttl_days: int | None = None,
        now: datetime | None = None,
    ) -> tuple[IdempotencyRecord, bool]:
        """Atomically claim ``(tool, key)``.

        Returns ``(record, created)``.  An expired key whose batch is
        terminal (or missing) may be replaced; protected batches keep their
        key until retention cleanup.  The read/replace/write sequence runs
        under the journal-wide lock so concurrent claimers cannot both win.
        """

        validate_idempotency_key(key)
        current = now or utcnow()
        ttl = self.idempotency_days if ttl_days is None else ttl_days
        record = IdempotencyRecord(
            tool=tool,
            key_hash=idempotency_key_hash(tool, key),
            request_hash=request_hash,
            batch_id=batch_id,
            created_at=isoformat(current),
            expires_at=isoformat(current + timedelta(days=ttl)),
        )
        path = self.idempotency_path(tool, key)
        self.idempotency_dir()
        with self._locked():
            if self._write_idempotency(path, record):
                return record, True
            try:
                existing = self._read_idempotency_when_ready(path)
            except IntegrityError:
                if not self._discard_invalid_idempotency(path):
                    raise
                if self._write_idempotency(path, record):
                    return record, True
                existing = self._read_idempotency_when_ready(path)
            expires = parse_timestamp(existing.expires_at)
            if expires is not None and expires <= current:
                batch: WriteBatch | None
                batch_dir_exists = self._batch_dir_exists(existing.batch_id)
                try:
                    batch = self.load_batch(existing.batch_id)
                except Exception:
                    batch = None
                if batch is None and batch_dir_exists:
                    # The batch exists but cannot be read.  Its protection
                    # status is unknown, so keep the key rather than risk
                    # reusing it for a protected batch.
                    if existing.request_hash != request_hash:
                        raise IdempotencyConflictError(
                            f"idempotency_key was already used for a different "
                            f"{tool} request"
                        )
                    return existing, False
                if batch is None or batch.status in TERMINAL_STATUSES:
                    try:
                        path.unlink()
                    except FileNotFoundError:
                        pass
                    if self._write_idempotency(path, record):
                        return record, True
                    existing = self._read_idempotency_when_ready(path)
            if existing.request_hash != request_hash:
                raise IdempotencyConflictError(
                    f"idempotency_key was already used for a different "
                    f"{tool} request"
                )
            return existing, False

    def release_idempotency(
        self,
        tool: str,
        key: str,
        batch_id: str | None = None,
        *,
        request_hash: str | None = None,
    ) -> bool:
        """Compare-and-delete a claim while holding the journal-wide lock.

        A caller that observed an older claim must pass its ``batch_id`` (and
        optionally ``request_hash``); a freshly published claim for a
        different batch is then left untouched.
        """

        path = self.idempotency_path(tool, key)
        with self._locked():
            if not os.path.lexists(path):
                return False
            try:
                record = self._read_idempotency_path(path)
            except IntegrityError:
                return False
            if batch_id is not None and record.batch_id != batch_id:
                return False
            if request_hash is not None and record.request_hash != request_hash:
                return False
            try:
                path.unlink()
            except FileNotFoundError:
                return False
            self._fsync_dir(path.parent)
            return True

    def delete_idempotency_for_batch(self, batch_id: str) -> int:
        directory = self.idempotency_dir()
        removed = 0
        with self._locked():
            for entry in os.scandir(directory):
                if not entry.is_file(follow_symlinks=False):
                    continue
                if not IDEMPOTENCY_FILE_RE.fullmatch(
                    entry.name.split(".")[0]
                ):
                    continue
                path = Path(entry.path)
                try:
                    record = self._read_idempotency_path(path)
                except Exception:
                    continue
                if record.batch_id == batch_id:
                    try:
                        path.unlink()
                        removed += 1
                    except FileNotFoundError:
                        pass
        return removed

    def cleanup_idempotency(
        self, *, now: datetime | None = None
    ) -> list[str]:
        current = now or utcnow()
        removed: list[str] = []
        directory = self.idempotency_dir()
        with self._locked():
            for entry in os.scandir(directory):
                if not entry.is_file(follow_symlinks=False):
                    continue
                if not IDEMPOTENCY_FILE_RE.fullmatch(
                    entry.name.split(".")[0]
                ):
                    continue
                path = Path(entry.path)
                try:
                    record = self._read_idempotency_path(path)
                except Exception:
                    continue
                expires = parse_timestamp(record.expires_at)
                if expires is None or expires > current:
                    continue
                try:
                    batch = self.load_batch(record.batch_id)
                except Exception:
                    batch = None
                if batch is not None and batch.status not in TERMINAL_STATUSES:
                    continue
                if batch is None and self._batch_dir_exists(record.batch_id):
                    # Unreadable batch: its protection status is unknown.
                    continue
                try:
                    path.unlink()
                    removed.append(record.batch_id)
                except FileNotFoundError:
                    pass
        return removed

    # -- retention -------------------------------------------------------

    def cleanup_retention(
        self, *, now: datetime | None = None
    ) -> list[str]:
        current = now or utcnow()
        cutoff = current - timedelta(days=self.retention_days)
        removed: list[str] = []
        batches, _skipped = self.list_batches(limit=self.max_batches)
        for batch in batches:
            if batch.status not in TERMINAL_STATUSES:
                continue
            updated = parse_timestamp(batch.updated_at) or parse_timestamp(
                batch.created_at
            )
            if updated is None or updated > cutoff:
                continue
            try:
                if self.delete_batch(batch.id):
                    removed.append(batch.id)
            except ProtectedBatchError:
                continue
        return removed

    # -- read-safe views -------------------------------------------------

    def read_view(
        self,
        batch: WriteBatch,
        *,
        include_snapshots: bool = False,
        include_events: bool = False,
        include_request: bool = False,
    ) -> dict[str, Any]:
        payload = batch.model_dump(mode="json")
        payload.pop("content_hash", None)
        privileged = include_snapshots or include_events or include_request
        operations: list[dict[str, Any]] = []
        for operation in batch.operations:
            item = operation.model_dump(mode="json")
            item["target_handle"] = operation.target_handle
            request = item.pop("request", {})
            if include_request:
                item["request"] = request
            else:
                item["request_summary"] = redact_request(request)
            if include_snapshots:
                if operation.before_ref:
                    item["before"] = self.read_snapshot(
                        batch.id,
                        operation.before_ref,
                        expected_sha256=operation.before_sha256,
                    )
                if operation.after_ref:
                    item["after"] = self.read_snapshot(
                        batch.id,
                        operation.after_ref,
                        expected_sha256=operation.after_sha256,
                    )
            operations.append(item)
        payload["operations"] = operations
        payload["references"] = _redact(batch.references)
        payload["result_ref"] = batch.result_ref
        if not privileged:
            # Undo step results can contain full records returned by Gramps.
            # Keep them out of the read-safe view; callers must opt into a
            # privileged projection (which is write-gated at the tool layer).
            undo = payload.get("undo")
            if isinstance(undo, dict):
                undo = dict(undo)
                undo.pop("result", None)
                steps: list[dict[str, Any]] = []
                for step in undo.get("steps", []):
                    if isinstance(step, dict):
                        step = dict(step)
                        step.pop("result", None)
                    steps.append(step)
                undo["steps"] = steps
                payload["undo"] = undo
        if include_events:
            payload["events"] = [
                event.model_dump(mode="json")
                for event in self.read_events(batch.id)
            ]
        return payload


# Convenience aliases matching the other local stores.
WriteJournalStore.create = WriteJournalStore.create_batch  # type: ignore[attr-defined]
WriteJournalStore.get = WriteJournalStore.load_batch  # type: ignore[attr-defined]
WriteJournalStore.save = WriteJournalStore.save_batch  # type: ignore[attr-defined]
WriteJournalStore.list = WriteJournalStore.list_batches  # type: ignore[attr-defined]
WriteJournalStore.read_batch = WriteJournalStore.read_view  # type: ignore[attr-defined]
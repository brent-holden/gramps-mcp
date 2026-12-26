from __future__ import annotations

import json
import os
import re
import secrets
import stat
import time
import warnings
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

REVIEW_SCHEMA_VERSION = 1

PROPOSAL_ID_RE = re.compile(r"^prop_[0-9a-f]{16}$")
MAX_PROPOSAL_BYTES = 4 * 1024 * 1024
MAX_DATA_BYTES = 256 * 1024
MAX_COMMENTS = 500
MAX_PROPOSALS = 10_000
STALE_APPLYING_AFTER = timedelta(minutes=15)
LOCK_TIMEOUT_SECONDS = 30.0
HASH_PREFIX = "sha256v2:"
LEGACY_HASH_PREFIX = "sha256:"

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None  # type: ignore[assignment]


class IntegrityError(ValueError):
    """A proposal file failed its integrity check."""


class ApplyAttemptError(RuntimeError):
    """An apply attempt was superseded or recovered before it finished."""


class CollaborationError(RuntimeError):
    """Base class for collaboration-store failures."""


class RevisionConflictError(CollaborationError):
    """An optimistic ``expected_revision`` did not match current state."""

    def __init__(
        self, proposal_id: str, expected_revision: int, actual_revision: int
    ) -> None:
        self.proposal_id = proposal_id
        self.expected_revision = expected_revision
        self.actual_revision = actual_revision
        super().__init__(
            f"Proposal {proposal_id} was modified concurrently: expected "
            f"revision {expected_revision}, current revision "
            f"{actual_revision}. Re-read the proposal and retry."
        )


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def new_proposal_id() -> str:
    return f"prop_{secrets.token_hex(8)}"


def new_attempt_id() -> str:
    return f"att_{secrets.token_hex(8)}"


def new_client_handle() -> str:
    """Return a handle that is safe to persist before the first create POST."""

    return secrets.token_hex(16)


class Comment(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str
    author: str
    text: str
    created_at: str


class Decision(BaseModel):
    model_config = ConfigDict(extra="ignore")

    status: Literal["approved", "rejected"]
    by: str
    at: str
    note: str = ""


class BaseState(BaseModel):
    model_config = ConfigDict(extra="ignore")

    captured_at: str
    etag: str | None = None
    change: int | None = None
    phoenix_etag: str | None = None
    titanic_etag: str | None = None
    phoenix_change: int | None = None
    titanic_change: int | None = None


class ApplyRecord(BaseModel):
    model_config = ConfigDict(extra="ignore")

    attempt_id: str = ""
    attempted_at: str
    attempted_by: str
    forced: bool = False
    lease_expires_at: str | None = None
    # Intent marker written immediately before the merge POST. It is not
    # proof that the POST was sent or succeeded: a crash between the marker
    # write and the request leaves it true with no merge. Reconciliation
    # therefore treats it as necessary but not sufficient evidence.
    post_started: bool = False
    post_started_at: str | None = None
    applied_at: str | None = None
    result: dict[str, Any] | None = None
    error: str | None = None
    conflict: dict[str, Any] | None = None


class HistoryEntry(BaseModel):
    model_config = ConfigDict(extra="ignore")

    at: str
    action: str
    actor: str
    details: dict[str, Any] = Field(default_factory=dict)


class Proposal(BaseModel):
    model_config = ConfigDict(extra="ignore")

    schema_version: int = REVIEW_SCHEMA_VERSION
    id: str = Field(pattern=r"^prop_[0-9a-f]{16}$")
    # Monotonic mutation counter used by the collaboration backend for
    # optimistic concurrency.  Local JSON stores also increment it, but it is
    # only included in the integrity hash once it leaves the legacy default
    # so v1/v2 fixtures keep validating.
    revision: int = 1
    operation: Literal["create", "update", "merge"]
    status: Literal[
        "pending",
        "approved",
        "applying",
        "applied",
        "rejected",
        "failed",
        "conflict",
        "needs_reconciliation",
    ]
    object_type: str
    client_handle: str | None = Field(
        default=None, pattern=r"^[A-Za-z0-9_-]{1,128}$"
    )
    handle: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,128}$")
    related_handle: str | None = Field(
        default=None, pattern=r"^[A-Za-z0-9_-]{1,128}$"
    )
    data: dict[str, Any] = Field(default_factory=dict)
    merge: bool = True
    merge_options: dict[str, Any] = Field(default_factory=dict)
    title: str
    reason: str = ""
    created_at: str
    updated_at: str
    created_by: str
    base: BaseState | None = None
    preview: dict[str, Any] = Field(default_factory=dict)
    comments: list[Comment] = Field(default_factory=list)
    decision: Decision | None = None
    apply: ApplyRecord | None = None
    apply_history: list[ApplyRecord] = Field(default_factory=list)
    history: list[HistoryEntry] = Field(default_factory=list)
    content_hash: str = ""

    def hash_payload(self) -> dict[str, Any]:
        """Return the security-relevant state covered by the integrity hash.

        This is an unkeyed corruption/tamper-evidence check, not a security
        boundary: an attacker who can rewrite a proposal can also recompute
        the hash. It does cover the workflow state (status, decision, title,
        reason, author, comments, apply attempts, and history) so accidental
        or unsophisticated edits to those fields are detected.
        """

        payload = {
            "schema_version": self.schema_version,
            "operation": self.operation,
            "status": self.status,
            "object_type": self.object_type,
            "client_handle": self.client_handle,
            "handle": self.handle,
            "related_handle": self.related_handle,
            "data": self.data,
            "merge": self.merge,
            "merge_options": self.merge_options,
            "title": self.title,
            "reason": self.reason,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "created_by": self.created_by,
            "base": self.base.model_dump() if self.base else None,
            "preview": self.preview,
            "comments": [comment.model_dump() for comment in self.comments],
            "decision": self.decision.model_dump() if self.decision else None,
            "apply": self.apply.model_dump() if self.apply else None,
            "apply_history": [entry.model_dump() for entry in self.apply_history],
            "history": [entry.model_dump() for entry in self.history],
        }
        if self.revision != 1:
            payload["revision"] = self.revision
        return payload

    def legacy_hash_payload(self) -> dict[str, Any]:
        """Payload covered by v1 hashes (payload corruption detection only)."""

        return {
            "schema_version": self.schema_version,
            "operation": self.operation,
            "object_type": self.object_type,
            "handle": self.handle,
            "related_handle": self.related_handle,
            "data": self.data,
            "merge": self.merge,
            "merge_options": self.merge_options,
            "base": self.base.model_dump() if self.base else None,
            "preview": self.preview,
        }

    @staticmethod
    def _digest(payload: dict[str, Any]) -> str:
        import hashlib

        canonical = json.dumps(
            payload, sort_keys=True, separators=(",", ":")
        ).encode()
        return hashlib.sha256(canonical).hexdigest()

    def compute_hash(self) -> str:
        return f"{HASH_PREFIX}{self._digest(self.hash_payload())}"

    def integrity_ok(self) -> bool:
        if not self.content_hash:
            return False
        if self.content_hash.startswith(HASH_PREFIX):
            return self.content_hash == self.compute_hash()
        if self.content_hash.startswith(LEGACY_HASH_PREFIX):
            # Files written before workflow state was hashed. They are
            # upgraded to the v2 hash on their next write.
            return self.content_hash == (
                f"{LEGACY_HASH_PREFIX}{self._digest(self.legacy_hash_payload())}"
            )
        return False


def _parse_timestamp(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def sort_timestamp(value: str) -> datetime:
    """Return an aware datetime for sorting; naive values are treated as UTC."""

    return _parse_timestamp(value) or _EPOCH


class ReviewStore:
    """File-backed proposal store with atomic writes and integrity checks."""

    def __init__(self, root: Path):
        self.root = Path(root).expanduser()

    def ensure_dir(self) -> None:
        from .identity import confine_tenant_path

        confined = confine_tenant_path(self.root)
        confined.mkdir(parents=True, mode=0o700, exist_ok=True)
        if os.name == "nt":  # pragma: no cover - Windows ACLs are authoritative
            return
        info = os.lstat(confined)
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"Review path {confined} is not a directory")
        mode = stat.S_IMODE(info.st_mode)
        if mode & 0o077:
            try:
                os.chmod(confined, 0o700)
            except OSError as exc:
                warnings.warn(
                    f"Review directory {self.root} is accessible by group/other "
                    f"(mode {mode:o}) and could not be tightened: {exc}",
                    RuntimeWarning,
                    stacklevel=2,
                )
            else:
                warnings.warn(
                    f"Tightened review directory {self.root} permissions "
                    f"from {mode:o} to 700.",
                    RuntimeWarning,
                    stacklevel=2,
                )

    def path_for(self, proposal_id: str) -> Path:
        if not PROPOSAL_ID_RE.fullmatch(proposal_id):
            raise ValueError("Invalid proposal ID")
        from .identity import confine_tenant_path

        return confine_tenant_path(self.root / f"{proposal_id}.json")

    @contextmanager
    def _locked(self) -> Iterator[None]:
        self.ensure_dir()
        from .identity import confine_tenant_path

        lock_path = confine_tenant_path(self.root / ".lock")
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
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
                                f"Timed out waiting for review lock {lock_path}"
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

    def _read_path(self, path: Path) -> Proposal:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags)
        try:
            size = os.fstat(fd).st_size
            if size > MAX_PROPOSAL_BYTES:
                raise ValueError("Proposal file is too large")
            with os.fdopen(fd, "r", encoding="utf-8") as handle:
                fd = -1
                payload = json.load(handle)
        finally:
            if fd != -1:
                os.close(fd)
        proposal = Proposal.model_validate(payload)
        if proposal.schema_version != REVIEW_SCHEMA_VERSION:
            raise ValueError("Unsupported proposal schema version")
        if path.stem != proposal.id:
            raise ValueError("Proposal ID does not match filename")
        return proposal

    @staticmethod
    def _lease_expiry(proposal: Proposal) -> datetime | None:
        if proposal.apply is not None:
            if proposal.apply.lease_expires_at:
                return _parse_timestamp(proposal.apply.lease_expires_at)
            attempted = _parse_timestamp(proposal.apply.attempted_at)
            if attempted is not None:
                return attempted + STALE_APPLYING_AFTER
        updated = _parse_timestamp(proposal.updated_at)
        if updated is None:
            return None
        return updated + STALE_APPLYING_AFTER

    @classmethod
    def _is_stale(cls, proposal: Proposal, now: datetime | None = None) -> bool:
        if proposal.status != "applying":
            return False
        expiry = cls._lease_expiry(proposal)
        if expiry is None:
            return False
        return (now or datetime.now(timezone.utc)) >= expiry

    def _recover_stale(self, proposal: Proposal) -> Proposal:
        """Recover an expired apply lease with a locked compare-and-swap.

        The fresh on-disk state must still be ``applying`` with the same
        attempt and timestamp observed by the caller. Terminal states are
        never overwritten.
        """

        if not self._is_stale(proposal):
            return proposal
        expected_attempt = proposal.apply.attempt_id if proposal.apply else None
        expected_updated_at = proposal.updated_at
        with self._locked():
            path = self.path_for(proposal.id)
            if not path.exists():
                return proposal
            current = self._read_path(path)
            if not current.integrity_ok():
                # Never re-hash (and so launder) a modified file.
                return current
            if current.status != "applying" or not self._is_stale(current):
                return current
            current_attempt = current.apply.attempt_id if current.apply else None
            if current_attempt != expected_attempt:
                return current
            if current.updated_at != expected_updated_at:
                return current
            now = _now()
            if current.operation in {"create", "merge"}:
                current.status = "needs_reconciliation"
                message = (
                    "Apply was interrupted and its outcome is unknown. "
                    "Verify the tree, then use reconcile=true before retrying."
                )
            else:
                current.status = "failed"
                message = (
                    "Apply was interrupted. Verify the tree before retrying; "
                    "the update may already have reached Gramps."
                )
            if current.apply is not None:
                current.apply.error = message
                current.apply.lease_expires_at = None
            current.history.append(
                HistoryEntry(
                    at=now,
                    action="recovered_stale_apply",
                    actor="system",
                    details={"status": current.status},
                )
            )
            current.updated_at = now
            current.revision += 1
            return self._write(current)

    def _write(self, proposal: Proposal) -> Proposal:
        self.ensure_dir()
        from .identity import confine_tenant_path

        path = self.path_for(proposal.id)
        proposal.content_hash = proposal.compute_hash()
        payload = proposal.model_dump(mode="json")
        encoded = json.dumps(payload, indent=2, sort_keys=True).encode()
        if len(encoded) > MAX_PROPOSAL_BYTES:
            raise ValueError("Proposal exceeds the 4 MiB file limit")
        temporary = confine_tenant_path(
            self.root / f".{proposal.id}.{secrets.token_hex(4)}.tmp"
        )
        fd = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            0o600,
        )
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
        finally:
            if temporary.exists():
                temporary.unlink()
        return proposal

    def create(self, proposal: Proposal) -> Proposal:
        with self._locked():
            if len(list(self.root.glob("prop_*.json"))) >= MAX_PROPOSALS:
                raise ValueError("The review store has reached 10,000 proposals")
            if self.path_for(proposal.id).exists():
                raise ValueError("Proposal ID already exists")
            proposal.revision = 1
            return self._write(proposal)

    def get(self, proposal_id: str) -> Proposal | None:
        path = self.path_for(proposal_id)
        if not path.exists():
            return None
        proposal = self._read_path(path)
        return self._recover_stale(proposal)

    def list_all(
        self, *, recover: bool = True
    ) -> tuple[list[Proposal], list[str]]:
        from .identity import confine_tenant_path

        confined = confine_tenant_path(self.root)
        if not confined.is_dir():
            return [], []
        proposals: list[Proposal] = []
        skipped: list[str] = []
        for path in sorted(confined.glob("prop_*.json")):
            try:
                proposal = self._read_path(path)
                proposals.append(
                    self._recover_stale(proposal) if recover else proposal
                )
            except Exception:
                skipped.append(path.name)
        return proposals, skipped

    def update(
        self,
        proposal_id: str,
        mutator: Callable[[Proposal], None],
        *,
        expected_attempt_id: str | None = None,
        expected_revision: int | None = None,
    ) -> Proposal:
        """Apply a mutation to freshly read, integrity-checked state.

        When ``expected_attempt_id`` is supplied, the update is a
        compare-and-swap on the active apply attempt. A recovered or
        superseded attempt can therefore never overwrite newer state.
        ``expected_revision`` provides the same optimistic check for the
        proposal's mutation counter.
        """

        with self._locked():
            path = self.path_for(proposal_id)
            if not path.exists():
                raise ValueError(f"Proposal {proposal_id} not found")
            proposal = self._read_path(path)
            if not proposal.integrity_ok():
                raise IntegrityError(
                    f"Proposal {proposal_id} failed its integrity check"
                )
            if (
                expected_revision is not None
                and proposal.revision != expected_revision
            ):
                raise RevisionConflictError(
                    proposal_id, expected_revision, proposal.revision
                )
            if expected_attempt_id is not None and (
                proposal.status != "applying"
                or proposal.apply is None
                or proposal.apply.attempt_id != expected_attempt_id
            ):
                raise ApplyAttemptError(
                    "This apply attempt is no longer active; verify the tree "
                    "before retrying."
                )
            before = proposal.model_copy(deep=True)
            mutator(proposal)
            if proposal.id != proposal_id:
                raise ValueError("Proposal ID is immutable")
            if not PROPOSAL_ID_RE.fullmatch(proposal.id):
                raise ValueError("Invalid proposal ID")
            for field_name in (
                "created_by",
                "created_at",
                "schema_version",
            ):
                if getattr(proposal, field_name) != getattr(
                    before, field_name
                ):
                    raise ValueError(
                        f"Proposal {field_name} is immutable"
                    )
            proposal.updated_at = _now()
            proposal.revision += 1
            return self._write(proposal)

    def heartbeat(
        self,
        proposal_id: str,
        attempt_id: str,
        lease: timedelta = STALE_APPLYING_AFTER,
    ) -> bool:
        """Extend an active apply lease. Return False if the attempt was lost."""

        with self._locked():
            path = self.path_for(proposal_id)
            if not path.exists():
                return False
            proposal = self._read_path(path)
            if not proposal.integrity_ok():
                return False
            if (
                proposal.status != "applying"
                or proposal.apply is None
                or proposal.apply.attempt_id != attempt_id
            ):
                return False
            proposal.apply.lease_expires_at = (
                datetime.now(timezone.utc) + lease
            ).isoformat()
            self._write(proposal)
            return True

@runtime_checkable
class ReviewBackend(Protocol):
    """Storage protocol shared by the JSON and collaboration backends.

    ``review.py`` only depends on this surface.  Implementations are bound to
    one caller (the collaboration adapter) or to the local single-user store,
    so callers never pass authorization context through this protocol.
    """

    def create(self, proposal: Proposal) -> Proposal: ...

    def get(self, proposal_id: str) -> Proposal | None: ...

    def list_all(self) -> tuple[list[Proposal], list[str]]: ...

    def update(
        self,
        proposal_id: str,
        mutator: Callable[[Proposal], None],
        *,
        expected_attempt_id: str | None = None,
        expected_revision: int | None = None,
    ) -> Proposal: ...

    def heartbeat(
        self,
        proposal_id: str,
        attempt_id: str,
        lease: timedelta = STALE_APPLYING_AFTER,
    ) -> bool: ...

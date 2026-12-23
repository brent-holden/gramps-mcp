from __future__ import annotations

import json
import os
import re
import secrets
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Literal

from pydantic import BaseModel, ConfigDict, Field

PROPOSAL_ID_RE = re.compile(r"^prop_[0-9a-f]{16}$")
MAX_PROPOSAL_BYTES = 4 * 1024 * 1024
MAX_DATA_BYTES = 256 * 1024
MAX_COMMENTS = 500
MAX_PROPOSALS = 10_000
STALE_APPLYING_AFTER = timedelta(minutes=15)

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def new_proposal_id() -> str:
    return f"prop_{secrets.token_hex(8)}"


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

    attempted_at: str
    attempted_by: str
    forced: bool = False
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

    schema_version: int = 1
    id: str = Field(pattern=r"^prop_[0-9a-f]{16}$")
    operation: Literal["create", "update", "merge"]
    status: Literal[
        "pending",
        "approved",
        "applying",
        "applied",
        "rejected",
        "failed",
        "conflict",
    ]
    object_type: str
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
    history: list[HistoryEntry] = Field(default_factory=list)
    content_hash: str = ""

    def hash_payload(self) -> dict[str, Any]:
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

    def compute_hash(self) -> str:
        import hashlib

        canonical = json.dumps(
            self.hash_payload(), sort_keys=True, separators=(",", ":")
        ).encode()
        return f"sha256:{hashlib.sha256(canonical).hexdigest()}"

    def integrity_ok(self) -> bool:
        return bool(self.content_hash) and self.content_hash == self.compute_hash()


def _parse_timestamp(value: str) -> datetime | None:
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None


class ReviewStore:
    """File-backed proposal store with atomic writes and integrity checks."""

    def __init__(self, root: Path):
        self.root = Path(root).expanduser()

    def ensure_dir(self) -> None:
        self.root.mkdir(parents=True, mode=0o700, exist_ok=True)

    def path_for(self, proposal_id: str) -> Path:
        if not PROPOSAL_ID_RE.fullmatch(proposal_id):
            raise ValueError("Invalid proposal ID")
        return self.root / f"{proposal_id}.json"

    @contextmanager
    def _locked(self) -> Iterator[None]:
        self.ensure_dir()
        lock_path = self.root / ".lock"
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_UN)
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
        if proposal.schema_version != 1:
            raise ValueError("Unsupported proposal schema version")
        if path.stem != proposal.id:
            raise ValueError("Proposal ID does not match filename")
        return proposal

    def _recover_stale(self, proposal: Proposal) -> Proposal:
        if proposal.status != "applying":
            return proposal
        updated = _parse_timestamp(proposal.updated_at)
        if updated is None or datetime.now(timezone.utc) - updated < STALE_APPLYING_AFTER:
            return proposal
        proposal.status = "failed"
        if proposal.apply is not None:
            proposal.apply.error = (
                "Apply was interrupted. Verify the tree before retrying; "
                "a create may already have succeeded."
            )
        proposal.history.append(
            HistoryEntry(
                at=_now(),
                action="recovered_stale_apply",
                actor="system",
            )
        )
        proposal.updated_at = _now()
        return self._write(proposal)

    def _write(self, proposal: Proposal) -> Proposal:
        self.ensure_dir()
        path = self.path_for(proposal.id)
        payload = proposal.model_dump(mode="json")
        encoded = json.dumps(payload, indent=2, sort_keys=True).encode()
        if len(encoded) > MAX_PROPOSAL_BYTES:
            raise ValueError("Proposal exceeds the 4 MiB file limit")
        temporary = self.root / f".{proposal.id}.{secrets.token_hex(4)}.tmp"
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
            proposal.content_hash = proposal.compute_hash()
            return self._write(proposal)

    def get(self, proposal_id: str) -> Proposal | None:
        path = self.path_for(proposal_id)
        if not path.exists():
            return None
        proposal = self._read_path(path)
        return self._recover_stale(proposal)

    def list_all(self) -> tuple[list[Proposal], list[str]]:
        if not self.root.is_dir():
            return [], []
        proposals: list[Proposal] = []
        skipped: list[str] = []
        for path in sorted(self.root.glob("prop_*.json")):
            try:
                proposal = self._read_path(path)
                proposals.append(self._recover_stale(proposal))
            except Exception:
                skipped.append(path.name)
        return proposals, skipped

    def update(
        self, proposal_id: str, mutator: Callable[[Proposal], None]
    ) -> Proposal:
        with self._locked():
            proposal = self.get(proposal_id)
            if proposal is None:
                raise ValueError(f"Proposal {proposal_id} not found")
            mutator(proposal)
            proposal.updated_at = _now()
            return self._write(proposal)
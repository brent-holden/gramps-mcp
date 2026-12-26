"""Secure file-backed store for diff sessions.

The layout and safety properties mirror :mod:`review_store`: atomic
``fsync``/``os.replace`` writes, ``0700`` directories, ``0600`` files,
``O_NOFOLLOW`` reads, advisory locking, integrity hashes, compare-and-swap
revisions, and stale apply-lease recovery.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import time
import warnings
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

from .diff import (
    Change,
    Conflict,
    DiffSession,
    new_change_id,
    new_conflict_id,
    new_diff_id,
)
from .review_store import (
    STALE_APPLYING_AFTER,
    ApplyAttemptError,
    IntegrityError,
)
from .tree_model import TreeSnapshot

DIFF_ID_RE = re.compile(r"^diff_[0-9a-f]{16}$")
CHANGE_ID_RE = re.compile(r"^chg_[0-9a-f]{16}$")
CONFLICT_ID_RE = re.compile(r"^cfl_[0-9a-f]{16}$")

# Session metadata stays small; apply/undo state (which can contain full
# before/after images) lives in its own bounded file so a large apply cannot
# make session.json unwritable after tree writes have already started.
MAX_SESSION_BYTES = 64 * 1024 * 1024
MAX_APPLY_BYTES = 128 * 1024 * 1024
MAX_CHANGES_BYTES = 128 * 1024 * 1024
MAX_SNAPSHOT_BYTES = 128 * 1024 * 1024
MAX_SOURCE_BYTES = 64 * 1024 * 1024
MAX_JOURNAL_BYTES = 32 * 1024 * 1024
MAX_SESSIONS = 1_000
LOCK_TIMEOUT_SECONDS = 30.0
HASH_PREFIX = "sha256v2:"
PROTECTED_STATUSES = frozenset(
    {
        "applied",
        "partial",
        "failed",
        "needs_reconciliation",
        "applying",
        "undoing",
        "undo_partial",
    }
)
_AUX_STATE_FILES = (
    ("apply", "apply.json", MAX_APPLY_BYTES),
    ("undo", "undo.json", MAX_APPLY_BYTES),
)

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None  # type: ignore[assignment]


class RevisionConflictError(RuntimeError):
    """The session changed since the caller's expected revision."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_timestamp(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _sha256(data: bytes) -> str:
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


def _json_bytes(payload: Any, *, indent: int | None = None) -> bytes:
    return json.dumps(
        payload,
        sort_keys=True,
        indent=indent,
        separators=(",", ":") if indent is None else None,
    ).encode("utf-8")


class DiffStore:
    """File-backed diff session store."""

    def __init__(self, root: Path):
        self.root = Path(root).expanduser()

    # -- paths and permissions ------------------------------------------

    def ensure_dir(self) -> None:
        from .identity import confine_tenant_path

        confined = confine_tenant_path(self.root)
        confined.mkdir(parents=True, mode=0o700, exist_ok=True)
        if os.name == "nt":  # pragma: no cover - Windows ACLs are authoritative
            return
        info = os.lstat(confined)
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"Diff path {confined} is not a directory")
        mode = stat.S_IMODE(info.st_mode)
        if mode & 0o077:
            try:
                os.chmod(confined, 0o700)
            except OSError as exc:
                warnings.warn(
                    f"Diff directory {self.root} is accessible by group/other "
                    f"(mode {mode:o}) and could not be tightened: {exc}",
                    RuntimeWarning,
                    stacklevel=2,
                )
            else:
                warnings.warn(
                    f"Tightened diff directory {self.root} permissions "
                    f"from {mode:o} to 700.",
                    RuntimeWarning,
                    stacklevel=2,
                )

    def dir_for(self, session_id: str) -> Path:
        if not DIFF_ID_RE.fullmatch(session_id):
            raise ValueError("Invalid diff session ID")
        from .identity import confine_tenant_path

        return confine_tenant_path(self.root / session_id)

    def session_path(self, session_id: str) -> Path:
        return self.dir_for(session_id) / "session.json"

    def path_for(self, session_id: str) -> Path:
        """Alias matching ReviewStore's path helper."""

        return self.session_path(session_id)

    def _ensure_session_dir(self, session_id: str) -> Path:
        directory = self.dir_for(session_id)
        directory.mkdir(parents=True, mode=0o700, exist_ok=True)
        if os.name != "nt":
            info = os.lstat(directory)
            if not stat.S_ISDIR(info.st_mode):
                raise ValueError(f"Diff session path {directory} is not a directory")
            mode = stat.S_IMODE(info.st_mode)
            if mode & 0o077:
                os.chmod(directory, 0o700)
        return directory

    # -- locking ---------------------------------------------------------

    @contextmanager
    def _locked(self, session_id: str | None = None) -> Iterator[None]:
        self.ensure_dir()
        if session_id is None:
            from .identity import confine_tenant_path

            lock_path = confine_tenant_path(self.root / ".lock")
        else:
            lock_path = self._ensure_session_dir(session_id) / ".lock"
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(lock_path, flags, 0o600)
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
                                f"Timed out waiting for diff lock {lock_path}"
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
    def _atomic_write(path: Path, data: bytes) -> None:
        temporary = path.parent / f".{path.name}.{secrets.token_hex(4)}.tmp"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(temporary, flags, 0o600)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
            if os.name != "nt":
                try:
                    dir_fd = os.open(path.parent, os.O_RDONLY)
                except OSError:
                    dir_fd = -1
                if dir_fd >= 0:
                    try:
                        os.fsync(dir_fd)
                    finally:
                        os.close(dir_fd)
        finally:
            if temporary.exists():
                temporary.unlink()

    @staticmethod
    def _read_bytes(path: Path, *, max_bytes: int) -> bytes:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise ValueError(f"{path} is not a regular file")
            if info.st_size > max_bytes:
                raise ValueError(f"{path.name} is too large")
            with os.fdopen(fd, "rb") as handle:
                fd = -1
                return handle.read()
        finally:
            if fd != -1:
                os.close(fd)

    def _read_session_unlocked(self, session_id: str) -> DiffSession:
        path = self.session_path(session_id)
        if not path.exists():
            raise ValueError(f"Diff session {session_id} not found")
        raw = self._read_bytes(path, max_bytes=MAX_SESSION_BYTES)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise IntegrityError(
                f"Diff session {session_id} is corrupt"
            ) from exc
        if not isinstance(payload, dict):
            raise IntegrityError(f"Diff session {session_id} is corrupt")
        manifest = payload.get("manifest")
        if not isinstance(manifest, dict):
            manifest = {}
        directory = self.dir_for(session_id)
        for field_name, filename, limit in _AUX_STATE_FILES:
            expected = manifest.get(filename)
            if expected is None:
                # A file without a manifest entry is an orphan from an
                # interrupted write; it is not part of this state.
                continue
            payload[field_name] = self._read_aux_state(
                directory, filename, expected, limit=limit
            )
        session = DiffSession.model_validate(payload)
        if session.schema_version != 1:
            raise ValueError("Unsupported diff session schema version")
        if session.id != session_id:
            raise IntegrityError("Diff session ID does not match its directory")
        if not session.integrity_ok():
            raise IntegrityError(
                f"Diff session {session_id} failed its integrity check"
            )
        return session

    @staticmethod
    def _pending_path(directory: Path, filename: str) -> Path:
        return directory / f"{filename}.pending"

    def _file_has_hash(self, path: Path, expected: str, limit: int) -> bool:
        try:
            data = self._read_bytes(path, max_bytes=limit)
        except (FileNotFoundError, ValueError):
            return False
        return _sha256(data) == expected

    def _read_generation(
        self,
        directory: Path,
        filename: str,
        expected: str,
        *,
        limit: int,
    ) -> bytes:
        """Read a file generation, recovering a pending commit if present.

        Writers stage the new generation in ``<filename>.pending`` and only
        promote it after the session manifest is committed.  Therefore a
        crash leaves either the old generation (old session) or a pending
        file whose hash matches the new session, never an unrecoverable
        mismatch.
        """

        state_path = directory / filename
        pending_path = self._pending_path(directory, filename)
        if state_path.exists() and self._file_has_hash(
            state_path, expected, limit
        ):
            if pending_path.exists():
                try:
                    pending_path.unlink()
                except Exception:
                    pass
            return self._read_bytes(state_path, max_bytes=limit)
        if pending_path.exists() and self._file_has_hash(
            pending_path, expected, limit
        ):
            data = self._read_bytes(pending_path, max_bytes=limit)
            try:
                os.replace(pending_path, state_path)
            except Exception:
                # The pending generation is still authoritative for this
                # read; a later write or read can retry the promotion.
                pass
            return data
        if not state_path.exists() and not pending_path.exists():
            raise IntegrityError(
                f"{filename} is missing from diff session {directory.name}"
            )
        raise IntegrityError(f"{filename} failed its integrity check")

    def _read_aux_state(
        self,
        directory: Path,
        filename: str,
        expected: str,
        *,
        limit: int,
    ) -> Any:
        data = self._read_generation(
            directory, filename, expected, limit=limit
        )
        try:
            return json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise IntegrityError(f"{filename} is corrupt") from exc

    def _write_session_unlocked(
        self,
        session: DiffSession,
        *,
        staged: list[tuple[Path, Path]] | None = None,
        extra_removals: list[Path] | None = None,
    ) -> DiffSession:
        directory = self.dir_for(session.id)
        payload = session.model_dump(mode="json")
        manifest = dict(session.manifest)
        pending_writes: list[tuple[Path, bytes]] = []
        promotions: list[tuple[Path, Path]] = list(staged or ())
        removals: list[Path] = list(extra_removals or ())
        for field_name, filename, limit in _AUX_STATE_FILES:
            value = payload.pop(field_name, None)
            # Keep the historical key with a null value so older readers
            # and schema-shape checks remain valid; the state itself lives
            # in the auxiliary file.
            payload[field_name] = None
            state_path = directory / filename
            pending_path = self._pending_path(directory, filename)
            if value is None:
                if filename in manifest:
                    manifest.pop(filename, None)
                    removals.append(state_path)
                removals.append(pending_path)
                continue
            encoded_state = _json_bytes(value, indent=2)
            if len(encoded_state) > limit:
                raise ValueError(f"{filename} exceeds its size limit")
            digest = _sha256(encoded_state)
            if self._file_has_hash(state_path, digest, limit):
                # The committed generation is already in place.
                removals.append(pending_path)
            else:
                pending_writes.append((pending_path, encoded_state))
                promotions.append((pending_path, state_path))
            manifest[filename] = digest
        session.manifest = manifest
        session.content_hash = session.compute_hash()
        payload["manifest"] = session.manifest
        payload["content_hash"] = session.content_hash
        encoded = _json_bytes(payload, indent=2)
        if len(encoded) > MAX_SESSION_BYTES:
            raise ValueError("Diff session metadata exceeds its size limit")
        # Two-phase commit: stage new generations, commit the session
        # manifest, then promote the staged files.  A crash before the
        # session commit leaves the old generation authoritative; a crash
        # after it leaves a pending file that matches the new manifest and
        # is recovered on the next read.
        for pending_path, encoded_state in pending_writes:
            self._atomic_write(pending_path, encoded_state)
        self._atomic_write(self.session_path(session.id), encoded)
        for pending_path, state_path in promotions:
            try:
                os.replace(pending_path, state_path)
            except Exception:
                # The committed session references the pending generation;
                # readers will recover and retry the promotion.
                pass
        for path in removals:
            try:
                path.unlink()
            except Exception:
                pass
        return session

    def _file_manifest(self, directory: Path) -> dict[str, str]:
        manifest: dict[str, str] = {}
        for path in sorted(directory.iterdir()):
            if path.name in {"session.json", ".lock"}:
                continue
            if path.name.startswith(".") and path.name.endswith(".tmp"):
                continue
            if path.name.endswith(".pending"):
                continue
            if not path.is_file():
                continue
            data = self._read_bytes(path, max_bytes=MAX_SNAPSHOT_BYTES)
            manifest[path.name] = _sha256(data)
        return manifest

    def _verify_manifest_file(
        self, session: DiffSession, filename: str, data: bytes
    ) -> None:
        expected = session.manifest.get(filename)
        if expected is None:
            raise IntegrityError(f"{filename} is missing from the session manifest")
        if _sha256(data) != expected:
            raise IntegrityError(f"{filename} failed its integrity check")

    def _read_data_file(
        self,
        session_id: str,
        filename: str,
        *,
        max_bytes: int,
        required: bool,
    ) -> tuple[DiffSession, bytes | None]:
        """Read a session and one of its data files under the session lock.

        The retry handles a reader that raced a multi-file writer before the
        lock was honored.  A mismatch that survives a fresh locked read is
        real corruption (or an interrupted write) and is reported.
        """

        if not self.session_path(session_id).exists():
            raise ValueError(f"Diff session {session_id} not found")
        last_error: IntegrityError | None = None
        for _ in range(2):
            with self._locked(session_id):
                session = self._read_session_unlocked(session_id)
                directory = self.dir_for(session_id)
                expected = session.manifest.get(filename)
                if expected is None:
                    if (directory / filename).exists():
                        raise IntegrityError(
                            f"{filename} is missing from the session manifest"
                        )
                    if required:
                        raise IntegrityError(
                            f"{filename} is missing from diff session {session_id}"
                        )
                    return session, None
                try:
                    data = self._read_generation(
                        directory,
                        filename,
                        expected,
                        limit=max_bytes,
                    )
                    self._verify_manifest_file(session, filename, data)
                except IntegrityError as exc:
                    last_error = exc
                    continue
                return session, data
        assert last_error is not None
        raise last_error

    # -- CRUD ------------------------------------------------------------

    def create(
        self,
        session: DiffSession,
        *,
        changes: list[Change],
        incoming: TreeSnapshot,
        current: TreeSnapshot,
        source_bytes: bytes | None = None,
        source_snapshot: TreeSnapshot | None = None,
        conflicts: list[Conflict] | None = None,
    ) -> DiffSession:
        self.ensure_dir()
        from .identity import confine_tenant_path

        if not DIFF_ID_RE.fullmatch(session.id):
            raise ValueError("Invalid diff session ID")
        with self._locked():
            existing = len(
                [
                    path
                    for path in confine_tenant_path(self.root).glob("diff_*")
                    if path.is_dir()
                ]
            )
            if existing >= MAX_SESSIONS:
                raise ValueError(
                    f"The diff store has reached {MAX_SESSIONS} sessions"
                )
            directory = self.dir_for(session.id)
            if directory.exists():
                if (directory / "session.json").exists():
                    raise ValueError("Diff session ID already exists")
                # A previous create crashed before committing its session.
                # Its staged files are unreferenced, so remove the orphan.
                shutil.rmtree(directory, ignore_errors=True)
            self._ensure_session_dir(session.id)
            try:
                staged: list[tuple[Path, Path]] = []
                manifest: dict[str, str] = {}

                def stage(filename: str, data: bytes) -> None:
                    pending = self._pending_path(directory, filename)
                    state = directory / filename
                    self._atomic_write(pending, data)
                    staged.append((pending, state))
                    manifest[filename] = _sha256(data)

                changes_payload = _json_bytes(
                    {
                        "changes": [
                            change.model_dump(mode="json") for change in changes
                        ],
                        "conflicts": [
                            conflict.model_dump(mode="json")
                            for conflict in (conflicts or [])
                        ],
                    }
                )
                if len(changes_payload) > MAX_CHANGES_BYTES:
                    raise ValueError("Diff changes exceed the size limit")
                stage(
                    "changes.json.gz",
                    gzip.compress(changes_payload, mtime=0),
                )
                for filename, snapshot in (
                    ("incoming.json.gz", incoming),
                    ("current.json.gz", current),
                ):
                    encoded = _json_bytes(snapshot.to_dict())
                    if len(encoded) > MAX_SNAPSHOT_BYTES:
                        raise ValueError(f"{filename} exceeds the size limit")
                    stage(filename, gzip.compress(encoded, mtime=0))
                if source_bytes is not None:
                    if len(source_bytes) > MAX_SOURCE_BYTES:
                        raise ValueError("Source GEDCOM exceeds the size limit")
                    stage("source.ged", source_bytes)
                if source_snapshot is not None:
                    encoded = _json_bytes(source_snapshot.to_dict())
                    if len(encoded) > MAX_SNAPSHOT_BYTES:
                        raise ValueError("source.json.gz exceeds the size limit")
                    stage(
                        "source.json.gz",
                        gzip.compress(encoded, mtime=0),
                    )
                stage("journal.json", b"[]")
                self._atomic_write(directory / ".lock", b"")
                session.manifest = manifest
                session.updated_at = _now()
                return self._write_session_unlocked(session, staged=staged)
            except Exception:
                # If the session commit did not happen, remove the
                # incomplete directory.  If it did happen, leave it for
                # pending-generation recovery rather than deleting a
                # committed session.
                if not (directory / "session.json").exists():
                    shutil.rmtree(directory, ignore_errors=True)
                raise

    def get(
        self, session_id: str, *, recover: bool = True
    ) -> DiffSession | None:
        if not DIFF_ID_RE.fullmatch(session_id):
            raise ValueError("Invalid diff session ID")
        if not self.session_path(session_id).exists():
            return None
        try:
            with self._locked(session_id):
                session = self._read_session_unlocked(session_id)
        except ValueError:
            if not self.session_path(session_id).exists():
                return None
            raise
        if recover:
            session = self._recover_stale(session)
        return session

    def list_all(self) -> tuple[list[DiffSession], list[str]]:
        from .identity import confine_tenant_path

        confined = confine_tenant_path(self.root)
        if not confined.is_dir():
            return [], []
        sessions: list[DiffSession] = []
        skipped: list[str] = []
        for path in sorted(confined.glob("diff_*")):
            if not path.is_dir():
                continue
            try:
                session = self.get(path.name)
                if session is not None:
                    sessions.append(session)
            except Exception:
                skipped.append(path.name)
        return sessions, skipped

    def update(
        self,
        session_id: str,
        mutator: Callable[[DiffSession], None],
        *,
        expected_revision: int | None = None,
        expected_attempt_id: str | None = None,
        bump_revision: bool = True,
    ) -> DiffSession:
        with self._locked(session_id):
            session = self._read_session_unlocked(session_id)
            if expected_revision is not None and session.revision != expected_revision:
                raise RevisionConflictError(
                    f"Diff session revision is {session.revision}, "
                    f"expected {expected_revision}"
                )
            if expected_attempt_id is not None and (
                session.status != "applying"
                or session.apply is None
                or session.apply.attempt_id != expected_attempt_id
            ):
                raise ApplyAttemptError(
                    "This apply attempt is no longer active; verify the tree "
                    "before retrying."
                )
            mutator(session)
            if bump_revision:
                session.revision += 1
            session.updated_at = _now()
            return self._write_session_unlocked(session)

    def delete(self, session_id: str, *, force: bool = False) -> None:
        with self._locked(session_id):
            session = self._read_session_unlocked(session_id)
            if self._is_protected(session) and not force:
                raise ValueError(
                    f"Diff session is {session.status}; undo it before discarding"
                )
            shutil.rmtree(self.dir_for(session_id))

    @staticmethod
    def _is_protected(session: DiffSession) -> bool:
        """Sessions whose tree writes may need recovery must not vanish."""

        # Completed undo/discard is a safe terminal state even though the
        # historical apply state still records post_started.
        if session.status in {"undone", "discarded"}:
            return False
        if session.status in PROTECTED_STATUSES:
            return True
        if session.apply is not None:
            if session.apply.post_started:
                return True
            if any(operation.post_started for operation in session.apply.operations):
                return True
        return False

    # -- changes and snapshots ------------------------------------------

    def load_changes(self, session_id: str) -> list[Change]:
        _, compressed = self._read_data_file(
            session_id,
            "changes.json.gz",
            max_bytes=MAX_CHANGES_BYTES,
            required=True,
        )
        assert compressed is not None
        try:
            payload = json.loads(gzip.decompress(compressed).decode("utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise IntegrityError("changes.json.gz is corrupt") from exc
        if isinstance(payload, dict):
            payload = payload.get("changes") or []
        if not isinstance(payload, list):
            raise IntegrityError("changes.json.gz does not contain a list")
        return [Change.model_validate(item) for item in payload]

    def load_conflicts(self, session_id: str) -> list[Conflict]:
        _, compressed = self._read_data_file(
            session_id,
            "changes.json.gz",
            max_bytes=MAX_CHANGES_BYTES,
            required=True,
        )
        assert compressed is not None
        try:
            payload = json.loads(gzip.decompress(compressed).decode("utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise IntegrityError("changes.json.gz is corrupt") from exc
        if not isinstance(payload, dict):
            return []
        return [
            Conflict.model_validate(item)
            for item in payload.get("conflicts") or []
        ]

    def save_changes(
        self,
        session_id: str,
        changes: list[Change],
        *,
        conflicts: list[Conflict] | None = None,
        expected_revision: int | None = None,
        bump_revision: bool = False,
    ) -> DiffSession:
        with self._locked(session_id):
            session = self._read_session_unlocked(session_id)
            if expected_revision is not None and session.revision != expected_revision:
                raise RevisionConflictError(
                    f"Diff session revision is {session.revision}, "
                    f"expected {expected_revision}"
                )
            directory = self.dir_for(session_id)
            preserved_conflicts = conflicts
            if preserved_conflicts is None:
                preserved_conflicts = []
                expected = session.manifest.get("changes.json.gz")
                if expected is not None:
                    try:
                        existing_raw = self._read_generation(
                            directory,
                            "changes.json.gz",
                            expected,
                            limit=MAX_CHANGES_BYTES,
                        )
                        existing_payload = json.loads(
                            gzip.decompress(existing_raw).decode("utf-8")
                        )
                        if isinstance(existing_payload, dict):
                            preserved_conflicts = [
                                Conflict.model_validate(item)
                                for item in existing_payload.get("conflicts") or []
                            ]
                    except Exception:
                        preserved_conflicts = []
                elif (directory / "changes.json.gz").exists():
                    raise IntegrityError(
                        "changes.json.gz is missing from the session manifest"
                    )
            encoded = _json_bytes(
                {
                    "changes": [
                        change.model_dump(mode="json") for change in changes
                    ],
                    "conflicts": [
                        conflict.model_dump(mode="json")
                        for conflict in preserved_conflicts
                    ],
                }
            )
            if len(encoded) > MAX_CHANGES_BYTES:
                raise ValueError("Diff changes exceed the size limit")
            compressed = gzip.compress(encoded, mtime=0)
            pending = self._pending_path(directory, "changes.json.gz")
            state = directory / "changes.json.gz"
            self._atomic_write(pending, compressed)
            session.manifest["changes.json.gz"] = _sha256(compressed)
            if bump_revision:
                session.revision += 1
            session.updated_at = _now()
            return self._write_session_unlocked(
                session, staged=[(pending, state)]
            )

    def save_working(
        self,
        session_id: str,
        changes: list[Change],
        conflicts: list[Conflict],
        *,
        mutator: Callable[[DiffSession], None] | None = None,
        expected_revision: int | None = None,
        bump_revision: bool = True,
    ) -> DiffSession:
        """Persist changes/conflicts and session metadata in one transaction."""

        with self._locked(session_id):
            session = self._read_session_unlocked(session_id)
            if expected_revision is not None and session.revision != expected_revision:
                raise RevisionConflictError(
                    f"Diff session revision is {session.revision}, "
                    f"expected {expected_revision}"
                )
            encoded = _json_bytes(
                {
                    "changes": [
                        change.model_dump(mode="json") for change in changes
                    ],
                    "conflicts": [
                        conflict.model_dump(mode="json")
                        for conflict in conflicts
                    ],
                }
            )
            if len(encoded) > MAX_CHANGES_BYTES:
                raise ValueError("Diff changes exceed the size limit")
            compressed = gzip.compress(encoded, mtime=0)
            directory = self.dir_for(session_id)
            pending = self._pending_path(directory, "changes.json.gz")
            state = directory / "changes.json.gz"
            self._atomic_write(pending, compressed)
            session.manifest["changes.json.gz"] = _sha256(compressed)
            if bump_revision:
                session.revision += 1
            if mutator is not None:
                mutator(session)
            session.updated_at = _now()
            return self._write_session_unlocked(
                session, staged=[(pending, state)]
            )

    def load_snapshot(
        self, session_id: str, kind: str = "incoming"
    ) -> TreeSnapshot | None:
        if kind not in {"incoming", "current", "source"}:
            raise ValueError("snapshot kind must be incoming, current, or source")
        filename = f"{kind}.json.gz"
        _, compressed = self._read_data_file(
            session_id,
            filename,
            max_bytes=MAX_SNAPSHOT_BYTES,
            required=kind in {"incoming", "current"},
        )
        if compressed is None:
            return None
        try:
            payload = json.loads(gzip.decompress(compressed).decode("utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise IntegrityError(f"{filename} is corrupt") from exc
        return TreeSnapshot.from_dict(payload)

    def save_snapshot(
        self,
        session_id: str,
        kind: str,
        snapshot: TreeSnapshot,
    ) -> DiffSession:
        if kind not in {"incoming", "current", "source"}:
            raise ValueError("snapshot kind must be incoming, current, or source")
        with self._locked(session_id):
            session = self._read_session_unlocked(session_id)
            encoded = _json_bytes(snapshot.to_dict())
            if len(encoded) > MAX_SNAPSHOT_BYTES:
                raise ValueError(f"{kind}.json.gz exceeds the size limit")
            compressed = gzip.compress(encoded, mtime=0)
            filename = f"{kind}.json.gz"
            directory = self.dir_for(session_id)
            pending = self._pending_path(directory, filename)
            state = directory / filename
            self._atomic_write(pending, compressed)
            session.manifest[filename] = _sha256(compressed)
            session.updated_at = _now()
            return self._write_session_unlocked(
                session, staged=[(pending, state)]
            )

    def read_source(self, session_id: str) -> bytes | None:
        _, data = self._read_data_file(
            session_id,
            "source.ged",
            max_bytes=MAX_SOURCE_BYTES,
            required=False,
        )
        return data

    def append_journal(
        self,
        session_id: str,
        entry: dict[str, Any],
        *,
        expected_attempt_id: str | None = None,
    ) -> dict[str, Any]:
        with self._locked(session_id):
            session = self._read_session_unlocked(session_id)
            if expected_attempt_id is not None and (
                session.status != "applying"
                or session.apply is None
                or session.apply.attempt_id != expected_attempt_id
            ):
                raise ApplyAttemptError(
                    "This apply attempt is no longer active; verify the tree "
                    "before retrying."
                )
            directory = self.dir_for(session_id)
            path = directory / "journal.json"
            expected = session.manifest.get("journal.json")
            if expected is not None:
                raw = self._read_generation(
                    directory,
                    "journal.json",
                    expected,
                    limit=MAX_JOURNAL_BYTES,
                )
                try:
                    journal = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise IntegrityError("journal.json is corrupt") from exc
            elif path.exists():
                raise IntegrityError(
                    "journal.json is missing from the session manifest"
                )
            else:
                journal = []
            if not isinstance(journal, list):
                raise IntegrityError("journal.json does not contain a list")
            journal.append(entry)
            encoded = _json_bytes(journal, indent=2)
            if len(encoded) > MAX_JOURNAL_BYTES:
                raise ValueError("Diff journal exceeds the size limit")
            pending = self._pending_path(directory, "journal.json")
            self._atomic_write(pending, encoded)
            session.manifest["journal.json"] = _sha256(encoded)
            session.updated_at = _now()
            self._write_session_unlocked(
                session, staged=[(pending, path)]
            )
            return entry

    def heartbeat(
        self,
        session_id: str,
        attempt_id: str,
        lease: timedelta = STALE_APPLYING_AFTER,
    ) -> bool:
        with self._locked(session_id):
            try:
                session = self._read_session_unlocked(session_id)
            except ValueError:
                return False
            if (
                session.status != "applying"
                or session.apply is None
                or session.apply.attempt_id != attempt_id
            ):
                return False
            session.apply.lease_expires_at = (
                datetime.now(timezone.utc) + lease
            ).isoformat()
            self._write_session_unlocked(session)
            return True

    # -- recovery and retention -----------------------------------------

    def _recover_stale(self, session: DiffSession) -> DiffSession:
        now = datetime.now(timezone.utc)
        if session.status == "applying" and session.apply is not None:
            expiry = _parse_timestamp(session.apply.lease_expires_at)
            if expiry is None:
                expiry = _parse_timestamp(session.updated_at)
                if expiry is not None:
                    expiry += STALE_APPLYING_AFTER
            if expiry is None or now < expiry:
                return session
            expected_attempt = session.apply.attempt_id
            expected_updated = session.updated_at
            with self._locked(session.id):
                current = self._read_session_unlocked(session.id)
                if current.status != "applying" or current.apply is None:
                    return current
                if current.apply.attempt_id != expected_attempt:
                    return current
                if current.updated_at != expected_updated:
                    return current
                post_started = bool(current.apply.post_started) or any(
                    operation.post_started for operation in current.apply.operations
                )
                current.status = (
                    "needs_reconciliation" if post_started else "failed"
                )
                current.apply.status = current.status
                current.apply.error = (
                    "Apply was interrupted and its outcome is unknown. "
                    "Verify the tree, then use reconcile=true before retrying."
                    if post_started
                    else "Apply was interrupted before a write was confirmed."
                )
                current.apply.lease_expires_at = None
                current.updated_at = _now()
                return self._write_session_unlocked(current)
        if session.status == "undoing":
            expiry = _parse_timestamp(session.updated_at)
            if expiry is not None and now >= expiry + STALE_APPLYING_AFTER:
                with self._locked(session.id):
                    current = self._read_session_unlocked(session.id)
                    if current.status != "undoing":
                        return current
                    current.status = "undo_partial"
                    if current.undo is not None:
                        current.undo.status = "undo_partial"
                        current.undo.error = "Undo was interrupted."
                    current.updated_at = _now()
                    return self._write_session_unlocked(current)
        return session

    def cleanup(
        self,
        *,
        retention_days: int = 30,
        now: datetime | None = None,
    ) -> list[str]:
        """Remove old terminal sessions; never silently drop undo state."""

        from .identity import confine_tenant_path

        confined = confine_tenant_path(self.root)
        if not confined.is_dir():
            return []
        cutoff = (now or datetime.now(timezone.utc)) - timedelta(
            days=max(0, retention_days)
        )
        removed: list[str] = []
        for path in sorted(confined.glob("diff_*")):
            if not path.is_dir() or path.is_symlink():
                continue
            if not (path / "session.json").exists():
                # A crash during create can leave staged files without a
                # session commit.  Nothing references them, so remove the
                # orphan once it is older than the retention cutoff.
                try:
                    modified = datetime.fromtimestamp(
                        path.stat().st_mtime, timezone.utc
                    )
                except OSError:
                    continue
                if modified < cutoff:
                    try:
                        shutil.rmtree(path)
                        removed.append(path.name)
                    except OSError:
                        continue
                continue
            try:
                session = self.get(path.name)
            except Exception:
                continue
            if session is None or self._is_protected(session):
                continue
            updated = _parse_timestamp(session.updated_at)
            if updated is not None and updated < cutoff:
                try:
                    self.delete(session.id, force=True)
                    removed.append(session.id)
                except OSError:
                    continue
        return removed


__all__ = [
    "ApplyAttemptError",
    "CHANGE_ID_RE",
    "CONFLICT_ID_RE",
    "DIFF_ID_RE",
    "DiffStore",
    "HASH_PREFIX",
    "IntegrityError",
    "MAX_APPLY_BYTES",
    "MAX_CHANGES_BYTES",
    "MAX_JOURNAL_BYTES",
    "MAX_SESSION_BYTES",
    "MAX_SESSIONS",
    "MAX_SNAPSHOT_BYTES",
    "MAX_SOURCE_BYTES",
    "PROTECTED_STATUSES",
    "RevisionConflictError",
    "new_change_id",
    "new_conflict_id",
    "new_diff_id",
]
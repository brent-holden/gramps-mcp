"""Media path-remap planning, checksum verification, and duplicate detection.

Media records are metadata; the files they point at are not.  This module
keeps those concerns separate:

* paths are confined to caller-configured roots (symlinks included), so a
  hostile record cannot make the planner read or propose writes outside the
  media root;
* checksums are computed read-only and compared with the value stored on the
  Gramps media record;
* duplicate media are reported for review, never merged or deleted here;
* applying a plan only updates media *record paths*.  It never moves,
  overwrites, or deletes a file, and every update goes through the existing
  dry-run/journal/undo path.

All planning functions are pure and default to ``dry_run=True``.  The only
mutating entry point, :func:`apply_media_sync`, requires ``confirm=true`` and
an active write-journal recorder.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Iterable, Mapping
from urllib.parse import quote

from .media import (
    ChecksumVerification,
    MediaPathError,
    checksum_hex,
    checksum_matches,
    classify_media_path,
    confine_media_path,
    file_checksum,
    normalize_checksum,
    verify_media_checksum,
)
from .write_journal import (
    build_request_hash,
    new_import_batch_id,
    record_import_provenance,
)

DEFAULT_MAX_MEDIA_FILES = 10_000
DEFAULT_MAX_CHECKSUM_BYTES = 512 * 1024 * 1024


class MediaSyncError(ValueError):
    """A media synchronization plan is invalid or cannot be applied."""


@dataclass(frozen=True, slots=True)
class MediaRemapEntry:
    """One media record's proposed path change."""

    handle: str
    gramps_id: str = ""
    old_path: str = ""
    new_path: str = ""
    source_path: str = ""
    target_path: str = ""
    expected_checksum: str = ""
    actual_checksum: str = ""
    checksum_status: str = "unverified"
    action: str = "skip"  # remap, noop, skip, conflict
    reason: str = ""
    size: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "handle": self.handle,
            "gramps_id": self.gramps_id,
            "old_path": self.old_path,
            "new_path": self.new_path,
            "source_path": self.source_path,
            "target_path": self.target_path,
            "expected_checksum": self.expected_checksum,
            "actual_checksum": self.actual_checksum,
            "checksum_status": self.checksum_status,
            "action": self.action,
            "reason": self.reason,
            "size": self.size,
        }

    @property
    def status(self) -> str:
        return self.checksum_status

    @property
    def ok(self) -> bool:
        return self.action in {"remap", "noop"}


@dataclass(frozen=True, slots=True)
class MediaRemapPlan:
    """A dry-run-first media path remap plan."""

    source_root: str
    target_root: str
    entries: tuple[MediaRemapEntry, ...] = ()
    warnings: tuple[str, ...] = ()
    dry_run: bool = True
    import_batch: str = ""

    @property
    def changes(self) -> tuple[MediaRemapEntry, ...]:
        return tuple(entry for entry in self.entries if entry.action == "remap")

    @property
    def conflicts(self) -> tuple[MediaRemapEntry, ...]:
        return tuple(entry for entry in self.entries if entry.action == "conflict")

    @property
    def skipped(self) -> tuple[MediaRemapEntry, ...]:
        return tuple(entry for entry in self.entries if entry.action == "skip")

    def to_dict(self) -> dict[str, Any]:
        return {
            "dry_run": self.dry_run,
            "operation": "media_path_remap",
            "source_root": self.source_root,
            "target_root": self.target_root,
            "import_batch": self.import_batch,
            "entries": [entry.to_dict() for entry in self.entries],
            "warnings": list(self.warnings),
            "counts": {
                "total": len(self.entries),
                "remap": len(self.changes),
                "conflicts": len(self.conflicts),
                "skipped": len(self.skipped),
            },
        }


@dataclass(frozen=True, slots=True)
class DuplicateMediaGroup:
    """Media records that share a checksum or normalized path."""

    key: str
    reason: str
    handles: tuple[str, ...] = ()
    gramps_ids: tuple[str, ...] = ()
    paths: tuple[str, ...] = ()
    checksum: str = ""
    size: int | None = None

    @property
    def count(self) -> int:
        return len(self.handles)

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "reason": self.reason,
            "handles": list(self.handles),
            "gramps_ids": list(self.gramps_ids),
            "paths": list(self.paths),
            "checksum": self.checksum,
            "size": self.size,
            "count": self.count,
        }


@dataclass(frozen=True, slots=True)
class MediaSyncPlan:
    """Combined checksum, duplicate, and path-remap review plan."""

    remap: MediaRemapPlan | None = None
    checksums: tuple[ChecksumVerification, ...] = ()
    duplicates: tuple[DuplicateMediaGroup, ...] = ()
    warnings: tuple[str, ...] = ()
    dry_run: bool = True

    @property
    def conflicts(self) -> tuple[MediaRemapEntry, ...]:
        return self.remap.conflicts if self.remap is not None else ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "dry_run": self.dry_run,
            "operation": "media_sync",
            "remap": self.remap.to_dict() if self.remap is not None else None,
            "checksums": [item.to_dict() for item in self.checksums],
            "duplicates": [group.to_dict() for group in self.duplicates],
            "warnings": list(self.warnings),
        }


def _iter_records(
    records: Iterable[Mapping[str, Any]] | Mapping[str, Any],
    *,
    max_files: int,
) -> list[tuple[int, Mapping[str, Any]]]:
    if isinstance(records, Mapping):
        unwrapped: Any = records
        for key in ("records", "items", "media"):
            value = records.get(key)
            if isinstance(value, list):
                unwrapped = value
                break
        if isinstance(unwrapped, Mapping):
            unwrapped = [unwrapped]
        records = unwrapped
    result: list[tuple[int, Mapping[str, Any]]] = []
    for index, record in enumerate(records):
        if len(result) >= max_files:
            raise MediaSyncError(f"Media plan exceeds the {max_files}-record limit")
        if not isinstance(record, Mapping):
            raise MediaSyncError(f"Media record {index} is not an object")
        result.append((index, record))
    return result


def _resolve_root(value: str | os.PathLike[str], *, label: str) -> tuple[Path, Path]:
    """Return ``(display_path, resolved_path)`` for a configured root.

    Empty/current-directory roots are rejected so a missing configuration
    value cannot silently expose the server's working directory.
    """

    if value is None:
        raise MediaSyncError(f"{label} is required")
    raw = os.fspath(value)
    if not raw or not str(raw).strip():
        raise MediaSyncError(f"{label} is required")
    if str(raw).strip() in {".", "./"}:
        raise MediaSyncError(
            f"{label} must be an explicit directory, not the current directory"
        )
    lexical = Path(raw).expanduser()
    try:
        if not lexical.is_dir():
            raise MediaSyncError(f"{label} is not a directory: {raw}")
        resolved = lexical.resolve()
    except MediaSyncError:
        raise
    except (OSError, RuntimeError) as exc:
        raise MediaSyncError(f"{label} cannot be resolved: {exc}") from exc
    return Path(os.path.abspath(os.fspath(lexical))), resolved


def _conflict_entry(
    *,
    handle: str,
    gramps_id: str,
    raw_path: str,
    expected: str,
    reason: str,
    source_path: str = "",
    target_path: str = "",
) -> MediaRemapEntry:
    return MediaRemapEntry(
        handle=handle,
        gramps_id=gramps_id,
        old_path=raw_path,
        new_path="",
        source_path=source_path,
        target_path=target_path,
        expected_checksum=expected,
        action="conflict",
        reason=reason,
        checksum_status="error",
    )


def _flag_duplicate_targets(
    entries: list[MediaRemapEntry],
) -> tuple[list[MediaRemapEntry], list[str]]:
    counts: dict[str, int] = {}
    for entry in entries:
        if entry.action == "remap" and entry.new_path:
            counts[entry.new_path] = counts.get(entry.new_path, 0) + 1
    duplicates = {path for path, count in counts.items() if count > 1}
    if not duplicates:
        return entries, []
    warnings = [
        "Multiple records map to the same target path: " + ", ".join(sorted(duplicates))
    ]
    flagged: list[MediaRemapEntry] = []
    for entry in entries:
        if entry.action == "remap" and entry.new_path in duplicates:
            entry = replace(
                entry,
                action="conflict",
                reason="duplicate target path in remap plan",
            )
        flagged.append(entry)
    return flagged, warnings


def _record_path(
    record: Mapping[str, Any],
    *,
    root: Path,
    must_exist: bool,
) -> Path:
    raw = str(record.get("path") or "")
    return confine_media_path(root, raw, must_exist=must_exist)


def plan_media_path_remap(
    records: Iterable[Mapping[str, Any]] | Mapping[str, Any],
    *,
    source_root: str | os.PathLike[str],
    target_root: str | os.PathLike[str] | None = None,
    old_prefix: str | None = None,
    new_prefix: str | None = None,
    verify_checksums: bool = True,
    algorithm: str | None = None,
    max_files: int = DEFAULT_MAX_MEDIA_FILES,
    max_checksum_bytes: int | None = DEFAULT_MAX_CHECKSUM_BYTES,
    import_batch: str | None = None,
) -> MediaRemapPlan:
    """Plan record-path changes without modifying records or files.

    Two modes are supported:

    * root remap: ``source_root`` to ``target_root`` (required), preserving
      each file's relative path;
    * prefix remap: ``old_prefix`` to ``new_prefix`` on the raw record path,
      confined to ``target_root`` (or ``source_root`` when omitted).

    A source checksum mismatch, an escaping path, or a target file with
    different content produces a ``conflict`` entry.  Applying the plan
    refuses conflicts, so nothing is silently overwritten.
    """

    if target_root is None and old_prefix is None:
        raise MediaSyncError(
            "target_root is required unless old_prefix/new_prefix are used"
        )
    if (old_prefix is None) != (new_prefix is None):
        raise MediaSyncError("old_prefix and new_prefix must be supplied together")
    source_root_display, source_root_path = _resolve_root(
        source_root, label="source_root"
    )
    if target_root is not None:
        target_root_display, target_root_path = _resolve_root(
            target_root, label="target_root"
        )
    else:
        target_root_display, target_root_path = (
            source_root_display,
            source_root_path,
        )
    entries: list[MediaRemapEntry] = []
    warnings: list[str] = []
    for index, record in _iter_records(records, max_files=max_files):
        handle = str(record.get("handle") or "")
        gramps_id = str(record.get("gramps_id") or "")
        raw_path = str(record.get("path") or "")
        expected = normalize_checksum(record.get("checksum"))
        if not raw_path:
            entries.append(
                MediaRemapEntry(
                    handle=handle,
                    gramps_id=gramps_id,
                    old_path=raw_path,
                    action="skip",
                    reason="media record has no path",
                    expected_checksum=expected,
                )
            )
            continue
        raw_candidate = Path(raw_path).expanduser()
        if raw_candidate.is_absolute():
            lexical_source = Path(os.path.abspath(os.fspath(raw_candidate)))
        else:
            lexical_source = Path(
                os.path.abspath(os.fspath(source_root_display / raw_candidate))
            )
        try:
            source_path = confine_media_path(
                source_root_path, raw_path, must_exist=False
            )
        except MediaPathError as exc:
            entries.append(
                _conflict_entry(
                    handle=handle,
                    gramps_id=gramps_id,
                    raw_path=raw_path,
                    expected=expected,
                    reason=f"source path escapes its root: {exc}",
                    source_path=str(lexical_source),
                )
            )
            continue
        if old_prefix is not None:
            if not raw_path.startswith(old_prefix):
                entries.append(
                    MediaRemapEntry(
                        handle=handle,
                        gramps_id=gramps_id,
                        old_path=raw_path,
                        action="skip",
                        reason="path does not start with old_prefix",
                        expected_checksum=expected,
                        source_path=str(source_path),
                    )
                )
                continue
            new_raw = str(new_prefix) + raw_path[len(old_prefix) :]
            new_candidate = Path(new_raw).expanduser()
            if new_candidate.is_absolute():
                target_lexical = Path(os.path.abspath(os.fspath(new_candidate)))
            else:
                target_lexical = Path(
                    os.path.abspath(os.fspath(target_root_display / new_candidate))
                )
        else:
            try:
                relative = lexical_source.relative_to(source_root_display)
            except ValueError:
                try:
                    relative = source_path.relative_to(source_root_path)
                except ValueError:
                    entries.append(
                        _conflict_entry(
                            handle=handle,
                            gramps_id=gramps_id,
                            raw_path=raw_path,
                            expected=expected,
                            reason="source path is not inside source_root",
                            source_path=str(source_path),
                        )
                    )
                    continue
            target_lexical = Path(
                os.path.abspath(os.fspath(target_root_display / relative))
            )
        try:
            target_path = confine_media_path(
                target_root_path, target_lexical, must_exist=False
            )
        except MediaPathError as exc:
            entries.append(
                _conflict_entry(
                    handle=handle,
                    gramps_id=gramps_id,
                    raw_path=raw_path,
                    expected=expected,
                    reason=f"target path escapes its root: {exc}",
                    source_path=str(source_path),
                    target_path=str(target_lexical),
                )
            )
            continue
        if not handle:
            entries.append(
                MediaRemapEntry(
                    handle=handle,
                    gramps_id=gramps_id,
                    old_path=raw_path,
                    new_path=str(target_lexical),
                    source_path=str(source_path),
                    target_path=str(target_path),
                    action="skip",
                    reason="media record has no handle",
                    expected_checksum=expected,
                )
            )
            continue
        entry = _remap_entry(
            handle=handle,
            gramps_id=gramps_id,
            raw_path=raw_path,
            new_path=str(target_lexical),
            source_path=source_path,
            target_path=target_path,
            expected=expected,
            verify_checksums=verify_checksums,
            algorithm=algorithm,
            max_checksum_bytes=max_checksum_bytes,
        )
        entries.append(entry)
    entries, duplicate_warnings = _flag_duplicate_targets(entries)
    warnings.extend(duplicate_warnings)
    return MediaRemapPlan(
        source_root=str(source_root_display),
        target_root=str(target_root_display),
        entries=tuple(entries),
        warnings=tuple(warnings),
        dry_run=True,
        import_batch=import_batch or "",
    )


def _remap_entry(
    *,
    handle: str,
    gramps_id: str,
    raw_path: str,
    new_path: str,
    source_path: Path,
    target_path: Path,
    expected: str,
    verify_checksums: bool,
    algorithm: str | None,
    max_checksum_bytes: int | None,
) -> MediaRemapEntry:
    base: dict[str, Any] = {
        "handle": handle,
        "gramps_id": gramps_id,
        "old_path": raw_path,
        "new_path": new_path,
        "source_path": str(source_path),
        "target_path": str(target_path),
        "expected_checksum": expected,
    }
    if source_path == target_path:
        return MediaRemapEntry(
            **base,
            action="noop",
            reason="source and target paths are identical",
            checksum_status="unverified",
        )
    if not source_path.is_file():
        return MediaRemapEntry(
            **base,
            action="skip",
            reason="source file is missing",
            checksum_status="missing",
        )
    size = source_path.stat().st_size
    if not verify_checksums:
        if target_path.exists():
            return MediaRemapEntry(
                **base,
                action="conflict",
                reason="target exists and checksum verification was disabled",
                checksum_status="unverified",
                size=size,
            )
        return MediaRemapEntry(
            **base,
            action="remap",
            reason="checksum verification disabled",
            checksum_status="unverified",
            size=size,
        )
    verification = verify_media_checksum(
        source_path,
        expected,
        algorithm=algorithm,
        handle=handle,
        max_bytes=max_checksum_bytes,
    )
    if verification.status == "mismatch":
        return MediaRemapEntry(
            **base,
            action="conflict",
            reason="source checksum does not match the media record",
            actual_checksum=verification.actual,
            checksum_status=verification.status,
            size=size,
        )
    if verification.status in {"unreadable", "unsupported", "error"}:
        return MediaRemapEntry(
            **base,
            action="conflict",
            reason=verification.error
            or f"source checksum verification failed: {verification.status}",
            actual_checksum=verification.actual,
            checksum_status=verification.status,
            size=size,
        )
    if target_path.exists():
        if not target_path.is_file():
            return MediaRemapEntry(
                **base,
                action="conflict",
                reason="target path exists and is not a regular file",
                actual_checksum=verification.actual,
                checksum_status=verification.status,
                size=size,
            )
        target_verification = verify_media_checksum(
            target_path,
            expected or verification.actual,
            algorithm=algorithm,
            handle=handle,
            max_bytes=max_checksum_bytes,
        )
        same_content = (
            verification.actual
            and target_verification.actual
            and checksum_matches(verification.actual, target_verification.actual)
        )
        if same_content:
            return MediaRemapEntry(
                **base,
                action="remap",
                reason="target already has identical content; path can be updated",
                actual_checksum=verification.actual,
                checksum_status=verification.status,
                size=size,
            )
        return MediaRemapEntry(
            **base,
            action="conflict",
            reason="target exists with different content",
            actual_checksum=verification.actual,
            checksum_status=verification.status,
            size=size,
        )
    return MediaRemapEntry(
        **base,
        action="remap",
        reason=(
            "source verified"
            if verification.status == "match"
            else "source checksum unavailable"
        ),
        actual_checksum=verification.actual,
        checksum_status=verification.status,
        size=size,
    )


def verify_media_checksums(
    records: Iterable[Mapping[str, Any]] | Mapping[str, Any],
    *,
    root: str | os.PathLike[str],
    algorithm: str | None = None,
    max_files: int = DEFAULT_MAX_MEDIA_FILES,
    max_checksum_bytes: int | None = DEFAULT_MAX_CHECKSUM_BYTES,
) -> list[ChecksumVerification]:
    """Verify each record's file against its stored checksum."""

    _display, root_path = _resolve_root(root, label="root")
    results: list[ChecksumVerification] = []
    for index, record in _iter_records(records, max_files=max_files):
        handle = str(record.get("handle") or "")
        raw_path = str(record.get("path") or "")
        if not raw_path:
            results.append(
                ChecksumVerification(
                    handle=handle,
                    path="",
                    expected=normalize_checksum(record.get("checksum")),
                    status="missing",
                )
            )
            continue
        try:
            path = confine_media_path(root_path, raw_path, must_exist=False)
        except MediaPathError as exc:
            results.append(
                ChecksumVerification(
                    handle=handle,
                    path=raw_path,
                    expected=normalize_checksum(record.get("checksum")),
                    status="error",
                    error=str(exc),
                )
            )
            continue
        results.append(
            verify_media_checksum(
                path,
                record.get("checksum"),
                algorithm=algorithm,
                handle=handle,
                max_bytes=max_checksum_bytes,
            )
        )
    return results


def _duplicate_group(
    key: str,
    reason: str,
    items: list[tuple[int, Mapping[str, Any]]],
    *,
    checksum: str = "",
    size: int | None = None,
) -> DuplicateMediaGroup:
    handles = tuple(str(record.get("handle") or "") for _, record in items)
    gramps_ids = tuple(str(record.get("gramps_id") or "") for _, record in items)
    paths = tuple(str(record.get("path") or "") for _, record in items)
    return DuplicateMediaGroup(
        key=key,
        reason=reason,
        handles=handles,
        gramps_ids=gramps_ids,
        paths=paths,
        checksum=checksum,
        size=size,
    )


def find_duplicate_media(
    records: Iterable[Mapping[str, Any]] | Mapping[str, Any],
    *,
    root: str | os.PathLike[str] | None = None,
    verify: bool | None = None,
    algorithm: str | None = None,
    max_files: int = DEFAULT_MAX_MEDIA_FILES,
    max_checksum_bytes: int | None = DEFAULT_MAX_CHECKSUM_BYTES,
) -> list[DuplicateMediaGroup]:
    """Return groups of likely duplicate media for review.

    With ``verify=True`` and a ``root``, files are hashed read-only and
    grouped by SHA-256 (plus size).  When ``verify`` is omitted, supplying
    ``root`` enables content verification.  Without verification, records are
    grouped by their stored checksum and by normalized path.  The function
    never merges or deletes anything.
    """

    if verify is None:
        verify = root is not None

    items = _iter_records(records, max_files=max_files)
    groups: list[DuplicateMediaGroup] = []
    seen_keys: set[tuple[str, tuple[str, ...]]] = set()
    checksum_buckets: dict[str, list[tuple[int, Mapping[str, Any]]]] = {}
    path_buckets: dict[str, list[tuple[int, Mapping[str, Any]]]] = {}
    computed_buckets: dict[tuple[str, int], list[tuple[int, Mapping[str, Any]]]] = {}
    root_path = _resolve_root(root, label="root")[1] if root is not None else None
    for index, record in items:
        raw_path = str(record.get("path") or "")
        checksum = normalize_checksum(record.get("checksum"))
        if checksum:
            # Group bare and algorithm-prefixed forms of the same digest.
            checksum_buckets.setdefault(checksum_hex(checksum), []).append(
                (index, record)
            )
        if raw_path:
            key = classify_media_path(raw_path).comparison_key
            path_buckets.setdefault(key, []).append((index, record))
        if root_path is not None and verify and raw_path:
            try:
                path = confine_media_path(root_path, raw_path, must_exist=True)
                digest = file_checksum(
                    path,
                    algorithm or "sha256",
                    max_bytes=max_checksum_bytes,
                )
                size = path.stat().st_size
            except (MediaPathError, OSError):
                continue
            computed_buckets.setdefault((digest, size), []).append((index, record))
    for checksum, bucket in sorted(checksum_buckets.items()):
        if len(bucket) < 2:
            continue
        identity = (
            f"checksum:{checksum}",
            tuple(sorted(str(record.get("handle") or "") for _, record in bucket)),
        )
        if identity in seen_keys:
            continue
        seen_keys.add(identity)
        groups.append(
            _duplicate_group(
                f"checksum:{checksum}",
                "checksum",
                bucket,
                checksum=checksum,
            )
        )
    for (digest, size), bucket in sorted(computed_buckets.items()):
        if len(bucket) < 2:
            continue
        identity = (
            f"file:{digest}:{size}",
            tuple(sorted(str(record.get("handle") or "") for _, record in bucket)),
        )
        if identity in seen_keys:
            continue
        seen_keys.add(identity)
        groups.append(
            _duplicate_group(
                f"file:{digest}:{size}",
                "file_checksum",
                bucket,
                checksum=digest,
                size=size,
            )
        )
    for path_key, bucket in sorted(path_buckets.items()):
        if len(bucket) < 2:
            continue
        identity = (
            f"path:{path_key}",
            tuple(sorted(str(record.get("handle") or "") for _, record in bucket)),
        )
        if identity in seen_keys:
            continue
        seen_keys.add(identity)
        groups.append(_duplicate_group(f"path:{path_key}", "path", bucket))
    groups.sort(key=lambda group: (-group.count, group.reason, group.key))
    return groups


def duplicate_handle_groups(
    groups: Iterable[DuplicateMediaGroup],
) -> list[list[str]]:
    """Return duplicate groups as plain handle lists."""

    return [list(group.handles) for group in groups]


def plan_media_sync(
    records: Iterable[Mapping[str, Any]] | Mapping[str, Any],
    *,
    source_root: str | os.PathLike[str],
    target_root: str | os.PathLike[str] | None = None,
    verify: bool = True,
    detect_duplicates: bool = True,
    algorithm: str | None = None,
    max_files: int = DEFAULT_MAX_MEDIA_FILES,
    max_checksum_bytes: int | None = DEFAULT_MAX_CHECKSUM_BYTES,
) -> MediaSyncPlan:
    """Build a combined checksum, duplicate, and remap review plan."""

    records_list = [record for _, record in _iter_records(records, max_files=max_files)]
    warnings: list[str] = []
    checksums: tuple[ChecksumVerification, ...] = ()
    if verify:
        checksums = tuple(
            verify_media_checksums(
                records_list,
                root=source_root,
                algorithm=algorithm,
                max_files=max_files,
                max_checksum_bytes=max_checksum_bytes,
            )
        )
    duplicates: tuple[DuplicateMediaGroup, ...] = ()
    if detect_duplicates:
        duplicates = tuple(
            find_duplicate_media(
                records_list,
                root=source_root if verify else None,
                verify=verify,
                algorithm=algorithm,
                max_files=max_files,
                max_checksum_bytes=max_checksum_bytes,
            )
        )
    remap = None
    if target_root is not None:
        remap = plan_media_path_remap(
            records_list,
            source_root=source_root,
            target_root=target_root,
            verify_checksums=verify,
            algorithm=algorithm,
            max_files=max_files,
            max_checksum_bytes=max_checksum_bytes,
        )
    return MediaSyncPlan(
        remap=remap,
        checksums=checksums,
        duplicates=duplicates,
        warnings=tuple(warnings),
        dry_run=True,
    )


def _media_request_hasher(tool: str, arguments: Mapping[str, Any]) -> str:
    plan = arguments.get("plan")
    if plan is not None and hasattr(plan, "to_dict"):
        plan = plan.to_dict()
    return build_request_hash(tool, {"plan": plan})


def _plan_source_hash(plan: MediaRemapPlan) -> str:
    payload = json.dumps(plan.to_dict(), sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


async def apply_media_sync(
    ctx: Any,
    plan: MediaRemapPlan | MediaSyncPlan,
    dry_run: bool = True,
    confirm: bool = False,
    idempotency_key: str | None = None,
    auto_backup: bool | None = None,
) -> dict[str, Any]:
    """Apply media record-path updates through the journal/undo path.

    Only entries with ``action == "remap"`` are written.  Conflicts are
    refused before any write, files are never moved or deleted, and undo
    restores each media record's previous path.
    """

    del idempotency_key, auto_backup  # consumed by the journal wrapper
    if isinstance(plan, MediaSyncPlan):
        if plan.remap is None:
            raise MediaSyncError("Media sync plan has no path-remap section")
        plan = plan.remap
    if not isinstance(plan, MediaRemapPlan):
        raise TypeError("plan must be a MediaRemapPlan or MediaSyncPlan")
    if dry_run:
        return {
            "dry_run": True,
            "operation": "media_path_remap",
            "planned": [entry.to_dict() for entry in plan.changes],
            "conflicts": [entry.to_dict() for entry in plan.conflicts],
            "counts": {
                "remap": len(plan.changes),
                "conflicts": len(plan.conflicts),
                "skipped": len(plan.skipped),
            },
        }
    if not confirm:
        raise MediaSyncError(
            "Applying a media sync plan requires confirm=true after "
            "reviewing the dry-run plan."
        )
    if plan.conflicts:
        raise MediaSyncError(
            f"Refusing to apply {len(plan.conflicts)} media conflict(s); "
            "resolve them and build a new plan."
        )
    from .write_journal import current_recorder

    recorder = current_recorder()
    if recorder is None:
        raise MediaSyncError(
            "Media sync requires the write journal; set GRAMPS_MCP_WRITE_JOURNAL=true"
        )
    batch = plan.import_batch or new_import_batch_id("media")
    _display, target_root_path = _resolve_root(plan.target_root, label="target_root")
    from .shared import client

    for entry in plan.changes:
        try:
            confine_media_path(target_root_path, entry.new_path, must_exist=False)
        except MediaPathError as exc:
            raise MediaSyncError(
                f"Media {entry.handle}: planned target escapes its root: {exc}"
            ) from exc
        current = await client(ctx).get_json(
            f"/api/media/{quote(entry.handle, safe='')}", use_cache=False
        )
        if not isinstance(current, dict):
            raise MediaSyncError(
                f"Media {entry.handle} could not be read for preflight"
            )
        if str(current.get("path") or "") != entry.old_path:
            raise MediaSyncError(
                f"Media {entry.handle} changed since the plan was built; "
                "re-run planning before applying"
            )
    provenance = {
        "format": "media_path_remap",
        "source_sha256": _plan_source_hash(plan),
        "import_batch": batch,
        "source_root": plan.source_root,
        "target_root": plan.target_root,
        "records": len(plan.entries),
        "changes": len(plan.changes),
    }
    record_import_provenance(recorder, import_batch=batch, provenance=provenance)
    from .writes import _update

    updated: list[dict[str, Any]] = []
    for entry in plan.changes:
        summary = await _update(
            ctx,
            "media",
            entry.handle,
            {"path": entry.new_path},
            merge=True,
            dry_run=False,
        )
        updated.append(summary)
    return {
        "dry_run": False,
        "operation": "media_path_remap",
        "import_batch": batch,
        "provenance": provenance,
        "updated": updated,
        "count": len(updated),
    }


from .write_safety import journal_tool  # noqa: E402

apply_media_sync = journal_tool(
    origin="extras",
    destructive=False,
    requires_confirm=True,
    request_hasher=_media_request_hasher,
)(apply_media_sync)

# Friendly aliases used by callers.
plan_media_remap = plan_media_path_remap
verify_checksums = verify_media_checksums
duplicate_media = find_duplicate_media
detect_duplicate_media = find_duplicate_media
confine_path = confine_media_path
compute_checksum = file_checksum
apply_media_plan = apply_media_sync
apply_media_path_remap = apply_media_sync


__all__ = [
    "DEFAULT_MAX_CHECKSUM_BYTES",
    "DEFAULT_MAX_MEDIA_FILES",
    "DuplicateMediaGroup",
    "MediaRemapEntry",
    "MediaRemapPlan",
    "MediaSyncError",
    "MediaSyncPlan",
    "apply_media_path_remap",
    "apply_media_plan",
    "apply_media_sync",
    "compute_checksum",
    "confine_path",
    "detect_duplicate_media",
    "duplicate_handle_groups",
    "duplicate_media",
    "find_duplicate_media",
    "plan_media_path_remap",
    "plan_media_remap",
    "plan_media_sync",
    "verify_checksums",
    "verify_media_checksums",
]

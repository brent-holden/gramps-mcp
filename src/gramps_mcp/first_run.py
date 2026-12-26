"""Idempotent first-run initialization for local and MCPB installs.

The local (single-user) profile keeps private state in five directories:

``data``
    Semantic indexes, monitor databases, and the encrypted credential store.
``review``
    Proposed-change review records.
``diff``
    GEDCOM/tree diff sessions.
``journal``
    Write-ahead batches, snapshots, and idempotency records.
``temp``
    Private temporary files (``<data>/tmp``).

POSIX directories are created and verified as mode ``0700``; writability
probes are created as mode ``0600`` and removed immediately.  Windows relies
on the user-profile ACL and reports whether the resulting ACL is user-only.

The report is deliberately redacted: it contains paths and non-secret status
only.  Credential values, tokens, and key material are never read into the
report.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import stat
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import __version__
from .config import (
    _default_data_dir,
    _default_journal_dir,
    _env_bool,
    _load_env_file,
    default_credential_store_path,
    identity_config,
)

DIRECTORY_MODE = 0o700
FILE_MODE = 0o600
FIRST_RUN_DIRECTORY_NAMES = ("data", "review", "diff", "journal", "temp")
SENSITIVE_ENV_NAMES = (
    "GRAMPS_PASSWORD",
    "GRAMPS_ACCESS_TOKEN",
    "GRAMPS_API_TOKEN",
    "GRAMPS_REFRESH_TOKEN",
    "GRAMPS_MCP_CREDENTIAL_KEY",
    "GRAMPS_MCP_HTTP_TOKEN",
    "GRAMPS_MCP_HTTP_INTROSPECTION_CLIENT_SECRET",
    "GRAMPS_MCP_EMBEDDING_API_KEY",
)


@dataclass(frozen=True, slots=True)
class FirstRunPaths:
    """Resolved local directories initialized on first run."""

    data: Path
    review: Path
    diff: Path
    journal: Path
    temp: Path

    def as_dict(self) -> dict[str, Path]:
        return {
            "data": self.data,
            "review": self.review,
            "diff": self.diff,
            "journal": self.journal,
            "temp": self.temp,
        }


def redact_secrets(text: str) -> str:
    """Replace configured secret values in ``text`` with ``[redacted]``."""

    redacted = text
    for name in SENSITIVE_ENV_NAMES:
        value = os.environ.get(name)
        if value and len(value) >= 4:
            redacted = redacted.replace(value, "[redacted]")
    return redacted


def _safe_error(exc: BaseException) -> str:
    return redact_secrets(f"{type(exc).__name__}: {exc}")


def _mode_string(mode: int | None) -> str | None:
    return None if mode is None else f"{mode:04o}"


def resolve_first_run_paths() -> FirstRunPaths:
    """Resolve the local first-run directories from the environment.

    This mirrors the server-wide path rules in :mod:`gramps_mcp.config` but
    deliberately does not require Gramps credentials, so it is safe to run
    before the MCPB configuration form has been completed.
    """

    _load_env_file()
    data_value = os.environ.get("GRAMPS_MCP_DATA_DIR")
    data_dir = (
        Path(data_value).expanduser() if data_value else _default_data_dir()
    )

    review_value = os.environ.get("GRAMPS_MCP_REVIEW_DIR")
    if review_value:
        review_dir = Path(review_value).expanduser()
    else:
        state_home = Path(
            os.environ.get("XDG_STATE_HOME", "~/.local/state")
        ).expanduser()
        review_dir = state_home / "gramps-mcp" / "reviews"

    diff_value = os.environ.get("GRAMPS_MCP_DIFF_DIR")
    if diff_value:
        diff_dir = Path(diff_value).expanduser()
    else:
        diff_state_home = Path(
            os.environ.get("XDG_STATE_HOME", "~/.local/state")
        ).expanduser()
        diff_dir = diff_state_home / "gramps-mcp" / "diffs"

    journal_value = os.environ.get("GRAMPS_MCP_JOURNAL_DIR")
    journal_dir = (
        Path(journal_value).expanduser()
        if journal_value
        else _default_journal_dir()
    )
    # TenantPaths.for_scope() places temporary files in ``<root>/tmp``;
    # local mode uses the data directory as its root.
    temp_dir = data_dir / "tmp"
    return FirstRunPaths(
        data=data_dir,
        review=review_dir,
        diff=diff_dir,
        journal=journal_dir,
        temp=temp_dir,
    )


def _create_directory(path: Path) -> None:
    """Create ``path`` and missing parents with mode 0700."""

    missing: list[Path] = []
    cursor = path
    while not cursor.exists() and cursor != cursor.parent:
        missing.append(cursor)
        cursor = cursor.parent
    for directory in reversed(missing):
        try:
            os.mkdir(directory, DIRECTORY_MODE)
        except FileExistsError:
            # A concurrent creator won the race; validation below still
            # rejects files and symbolic links.
            pass


def _tighten_directory(
    path: Path,
    *,
    repair: bool,
) -> tuple[int | None, bool, bool]:
    """Validate ``path`` and return ``(mode, repaired, drifted)``.

    ``repair=False`` is strictly read-only: it reports the actual mode and
    whether it differs from 0700 without changing it.  Windows leaves ACLs to
    the operating system and returns ``(None, False, False)``.
    """

    info = os.lstat(path)
    if stat.S_ISLNK(info.st_mode):
        raise OSError(f"{path} is a symbolic link")
    if not stat.S_ISDIR(info.st_mode):
        raise OSError(f"{path} is not a directory")
    if os.name == "nt":
        return None, False, False
    mode = stat.S_IMODE(info.st_mode)
    drifted = mode != DIRECTORY_MODE
    if not drifted or not repair:
        return mode, False, drifted
    try:
        os.chmod(path, DIRECTORY_MODE, follow_symlinks=False)
    except (NotImplementedError, OSError):
        os.chmod(path, DIRECTORY_MODE)
    final_mode = stat.S_IMODE(os.lstat(path).st_mode)
    return final_mode, True, final_mode != DIRECTORY_MODE


def _windows_acl_user_only(path: Path) -> bool | None:
    """Best-effort Windows ACL check; ``None`` when it cannot be determined."""

    if os.name != "nt":
        return None
    try:
        from .credentials import _windows_path_is_user_only

        return bool(_windows_path_is_user_only(path))
    except Exception:
        return None


def _write_probe(path: Path) -> dict[str, Any]:
    """Create, verify, and remove a private writability probe."""

    probe: dict[str, Any] = {
        "ok": False,
        "mode": None,
        "expected_mode": _mode_string(FILE_MODE),
        "removed": False,
        "error": None,
    }
    descriptor = -1
    probe_path: Path | None = None
    try:
        descriptor, raw_path = tempfile.mkstemp(
            prefix=".gramps-mcp-first-run-",
            suffix=".tmp",
            dir=path,
        )
        probe_path = Path(raw_path)
        os.write(descriptor, b"gramps-mcp first-run write probe\n")
        os.fsync(descriptor)
        os.close(descriptor)
        descriptor = -1
        if os.name == "nt":
            probe["mode"] = None
        else:
            mode = stat.S_IMODE(os.lstat(probe_path).st_mode)
            if mode != FILE_MODE:
                os.chmod(probe_path, FILE_MODE)
                mode = stat.S_IMODE(os.lstat(probe_path).st_mode)
            probe["mode"] = _mode_string(mode)
            if mode != FILE_MODE:
                raise OSError(
                    f"writability probe mode {mode:04o} is not 0600"
                )
        probe["ok"] = True
    except OSError as exc:
        probe["error"] = _safe_error(exc)
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        if probe_path is not None:
            try:
                probe_path.unlink()
                probe["removed"] = True
            except FileNotFoundError:
                probe["removed"] = True
            except OSError as exc:
                probe["ok"] = False
                probe["error"] = _safe_error(exc)
    return probe


def ensure_private_directory(
    path: str | Path,
    *,
    name: str | None = None,
    create: bool = True,
    probe: bool = True,
    repair: bool | None = None,
) -> dict[str, Any]:
    """Create, repair, or inspect one private directory.

    ``create=False`` is read-only unless ``repair=True`` is passed
    explicitly.  The default is ``repair=create``, so status checks report
    the actual mode and drift without mutating anything, while first-run
    initialization repairs it.
    """

    directory = Path(path).expanduser()
    repair = create if repair is None else repair
    result: dict[str, Any] = {
        "name": name or directory.name,
        "path": str(directory),
        "exists": False,
        "created": False,
        "repaired": False,
        "drifted": False,
        "permission_model": "acl" if os.name == "nt" else "posix",
        "mode": None,
        "expected_mode": _mode_string(DIRECTORY_MODE),
        "mode_ok": False,
        "writable": False,
        "probe": None,
        "ok": False,
        "error": None,
    }
    try:
        if not directory.exists():
            if not create:
                result["error"] = "missing"
                return result
            _create_directory(directory)
            result["created"] = True
        result["exists"] = True
        mode, repaired, drifted = _tighten_directory(
            directory,
            repair=repair,
        )
        result["mode"] = _mode_string(mode)
        result["repaired"] = repaired
        result["drifted"] = drifted
        result["mode_ok"] = os.name == "nt" or mode == DIRECTORY_MODE
        if os.name == "nt":
            result["acl_user_only"] = _windows_acl_user_only(directory)
        if probe:
            probe_result = _write_probe(directory)
            result["probe"] = probe_result
            result["writable"] = bool(probe_result["ok"])
        else:
            result["writable"] = os.access(
                directory, os.W_OK | os.X_OK
            )
        result["ok"] = bool(result["mode_ok"] and result["writable"])
        if result["error"] is None and not result["ok"]:
            if drifted and not repair:
                result["error"] = (
                    f"directory mode {result['mode']} is not 0700 "
                    "(read-only check)"
                )
            elif not result["writable"]:
                result["error"] = (
                    (result["probe"] or {}).get("error")
                    or "directory is not writable"
                )
    except OSError as exc:
        result["error"] = _safe_error(exc)
    return result


def uv_status() -> dict[str, Any]:
    """Return non-secret uv availability information for MCPB launches."""

    path = shutil.which("uv")
    status: dict[str, Any] = {
        "available": path is not None,
        "path": path,
        "version": None,
        "error": None,
    }
    if path is None:
        return status
    try:
        completed = subprocess.run(
            [path, "--version"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        status["error"] = _safe_error(exc)
        return status
    if completed.returncode != 0:
        status["error"] = f"uv --version exited {completed.returncode}"
        return status
    output = (completed.stdout or completed.stderr).strip()
    if output:
        status["version"] = output.splitlines()[0][:200]
    return status


def _identity_status() -> dict[str, Any]:
    try:
        identity = identity_config()
    except Exception as exc:
        return {"ok": False, "error": _safe_error(exc)}
    return {
        "ok": True,
        "mode": identity.mode,
        "service_principal": (
            identity.service_principal if identity.mode != "local" else None
        ),
        "tree_id": identity.tree_id,
    }


def _credential_status() -> dict[str, Any]:
    """Return credential-store paths and booleans, never secret material."""

    path = default_credential_store_path()
    key_file_value = os.environ.get("GRAMPS_MCP_CREDENTIAL_KEY_FILE")
    key_file = Path(key_file_value).expanduser() if key_file_value else None
    return {
        "store_path": str(path),
        "store_exists": path.is_file(),
        "directory": str(path.parent),
        "directory_exists": path.parent.is_dir(),
        "key_configured": bool(
            os.environ.get("GRAMPS_MCP_CREDENTIAL_KEY") or key_file
        ),
        "key_file": str(key_file) if key_file else None,
        "key_file_exists": key_file.is_file() if key_file else None,
        "write_back": _env_bool("GRAMPS_MCP_CREDENTIAL_WRITE_BACK", True),
    }


def build_first_run_report(
    *,
    create: bool,
    probe: bool,
    repair: bool | None = None,
    include_uv: bool = True,
) -> dict[str, Any]:
    """Create, repair, or inspect the local directory set.

    ``create=False`` defaults to ``repair=False`` so doctor/status paths are
    strictly read-only.  First-run initialization passes ``create=True`` and
    therefore repairs permission drift.
    """

    _load_env_file()
    repair = create if repair is None else repair
    paths = resolve_first_run_paths()
    directories = {
        name: ensure_private_directory(
            path,
            name=name,
            create=create,
            probe=probe,
            repair=repair,
        )
        for name, path in paths.as_dict().items()
    }
    missing = [
        name for name, item in directories.items() if not item["exists"]
    ]
    unwritable = [
        name
        for name, item in directories.items()
        if item["exists"] and not item["writable"]
    ]
    created = [
        name for name, item in directories.items() if item["created"]
    ]
    repaired = [
        name for name, item in directories.items() if item["repaired"]
    ]
    drifted = [
        name for name, item in directories.items() if item["drifted"]
    ]
    initialized = all(
        item["exists"] and item["mode_ok"] for item in directories.values()
    )
    ok = all(item["ok"] for item in directories.values())
    report: dict[str, Any] = {
        "ok": ok,
        "applied": create,
        "initialized": initialized,
        "created": created,
        "repaired": repaired,
        "drifted": drifted,
        "missing": missing,
        "unwritable": unwritable,
        "directories": directories,
        # Convenience alias for the ``tmp`` name used in the WS12 plan.
        "tmp": directories["temp"],
        "identity": _identity_status(),
        "credentials": _credential_status(),
    }
    if include_uv:
        report["uv"] = uv_status()
    return report


def first_run_status() -> dict[str, Any]:
    """Return the first-run section used by ``gramps-mcp-doctor``."""

    return build_first_run_report(create=False, probe=False)


def run_first_run() -> int:
    """Create/verify directories and print redacted JSON diagnostics."""

    report = build_first_run_report(create=True, probe=True)
    payload = {
        "ok": report["ok"],
        "server_version": __version__,
        "first_run": report,
    }
    print(json.dumps(payload, indent=2, sort_keys=True))
    return 0 if report["ok"] else 1


def main(argv: list[str] | None = None) -> int:
    """Command-line entry point for ``python -m gramps_mcp.first_run``."""

    parser = argparse.ArgumentParser(
        description="Initialize Gramps MCP private local directories"
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Report status without creating or repairing directories",
    )
    parser.add_argument(
        "--no-probe",
        action="store_true",
        help="Skip writability probes (status checks use access bits)",
    )
    args = parser.parse_args(argv)
    create = not args.check
    report = build_first_run_report(
        create=create,
        probe=create and not args.no_probe,
    )
    print(
        json.dumps(
            {
                "ok": report["ok"],
                "server_version": __version__,
                "first_run": report,
            },
            indent=2,
            sort_keys=True,
        )
    )
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
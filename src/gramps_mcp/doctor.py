from __future__ import annotations

import argparse
import json
import os
import stat
from typing import Any

import anyio

from . import __version__
from .client import GrampsClient
from .compatibility import (
    LATEST_TESTED_API_VERSION,
    MINIMUM_API_VERSION,
    TESTED_API_VERSIONS,
    is_compatible,
    version_status,
    version_tuple,
)
from .config import Settings, identity_config, load_settings
from .first_run import (
    build_first_run_report,
    first_run_status,
    redact_secrets,
)
from .profiles import ConnectionProfile, ProfileRegistry, load_profile_registry
from .telemetry import otel_dependencies_available
from .write_journal import WriteJournalStore


def _server_builder() -> Any:
    """Import the server through the non-serving path.

    Doctor never serves MCP traffic, so the module-level compatibility server
    must not require an explicit transport.  The environment override is
    scoped to the import and restored immediately.
    """

    previous = os.environ.get("GRAMPS_MCP_NON_SERVING")
    os.environ["GRAMPS_MCP_NON_SERVING"] = "1"
    try:
        from .server import build_server

        return build_server
    finally:
        if previous is None:
            os.environ.pop("GRAMPS_MCP_NON_SERVING", None)
        else:
            os.environ["GRAMPS_MCP_NON_SERVING"] = previous

TESTED_API_VERSION = LATEST_TESTED_API_VERSION


def _version_tuple(value: str | None) -> tuple[int, ...]:
    """Backward-compatible alias for the shared version parser."""

    return version_tuple(value)


def _telemetry_installed() -> bool:
    return otel_dependencies_available()


def _diff_status(settings: Settings) -> dict[str, Any]:
    """Return local diff-session directory status without creating it."""

    directory = settings.diff_dir
    status: dict[str, Any] = {
        "directory": str(directory),
        "exists": False,
        "sessions": 0,
        "allow_deletions": settings.diff_allow_deletions,
        "allowed_profiles": list(settings.diff_allowed_profiles),
        "max_records": settings.diff_max_records,
        "max_changes": settings.diff_max_changes,
        "max_apply_changes": settings.diff_max_apply_changes,
    }
    try:
        if directory.is_dir():
            status["exists"] = True
            status["sessions"] = sum(
                1
                for child in directory.iterdir()
                if child.is_dir() and child.name.startswith("diff_")
            )
    except OSError:
        pass
    return status


def _journal_status(settings: Settings) -> dict[str, Any]:
    """Return local write-journal status without creating the directory."""

    directory = settings.journal_dir
    status: dict[str, Any] = {
        "directory": str(directory),
        "exists": False,
        "batches": 0,
        "protected": 0,
        "by_status": {},
        "skipped": [],
        "snapshot_mode": settings.journal_snapshot_mode,
        "retention_days": settings.journal_retention_days,
        "idempotency_days": settings.journal_idempotency_days,
        "auto_backup": settings.write_auto_backup,
        "auto_backup_best_effort": settings.write_auto_backup_best_effort,
        "permission_warning": None,
    }
    try:
        if not directory.is_dir():
            return status
        status["exists"] = True
        if os.name != "nt":
            mode = stat.S_IMODE(os.lstat(directory).st_mode)
            if mode & 0o077:
                status["permission_warning"] = (
                    f"Journal directory {directory} is accessible by "
                    f"group/other (mode {mode:o}); chmod 700 is recommended."
                )
        store = WriteJournalStore(
            directory,
            snapshot_mode=settings.journal_snapshot_mode,
        )
        batches, skipped = store.list_batches(
            limit=settings.journal_max_batches
        )
    except OSError as exc:
        status["error"] = f"{type(exc).__name__}: {exc}"
        return status
    counts: dict[str, int] = {}
    protected = 0
    for batch in batches:
        counts[batch.status] = counts.get(batch.status, 0) + 1
        if batch.is_protected:
            protected += 1
    status["batches"] = len(batches)
    status["protected"] = protected
    status["by_status"] = dict(sorted(counts.items()))
    status["skipped"] = skipped
    return status


def _privacy_status(settings: Settings) -> dict[str, Any]:
    """Return the effective server-wide privacy configuration."""

    from .privacy_mode import ServerPrivacy

    try:
        return ServerPrivacy.from_settings(settings).describe()
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}


async def _credential_status(settings: Settings) -> dict[str, Any]:
    """Return non-secret credential-store health for diagnostics."""

    from .credentials import CredentialStoreError, EncryptedFileCredentialStore

    path = settings.credential_store_path
    try:
        store = EncryptedFileCredentialStore.from_env(path)
        status = await store.check()
        if settings.identity_mode == "per-user" and not status.get(
            "exists"
        ):
            status["ok"] = False
            status["error"] = "CredentialStoreNotInitialized"
    except CredentialStoreError as exc:
        return {
            "configured": False,
            "error": type(exc).__name__,
            "detail": str(exc),
            "ok": False,
            "path": str(path),
        }
    except Exception as exc:
        return {
            "configured": False,
            "error": type(exc).__name__,
            "ok": False,
            "path": str(path),
        }
    status["configured"] = True
    return status


def _warnings_for(settings: Settings, status: str) -> list[str]:
    warnings: list[str] = []
    if status == "newer":
        warnings.append(
            "The Gramps Web API is newer than the latest tested version "
            f"({LATEST_TESTED_API_VERSION}); some behavior may differ."
        )
    elif status == "untested":
        warnings.append(
            "The Gramps Web API version is supported but is not one of the "
            f"tested versions ({', '.join(TESTED_API_VERSIONS)})."
        )
    elif status == "unsupported":
        warnings.append(
            "The Gramps Web API is older than the minimum supported version "
            f"{'.'.join(str(part) for part in MINIMUM_API_VERSION)}."
        )
    if settings.otel_enabled and not _telemetry_installed():
        warnings.append(
            "OpenTelemetry is enabled but the SDK is not installed; "
            "install gramps-web-mcp[otel]."
        )
    if settings.write_auto_backup != "off" and not settings.enable_admin:
        warnings.append(
            "Automatic pre-write backups are enabled but the admin gate is "
            "disabled; backups will fail unless GRAMPS_MCP_ENABLE_ADMIN=true."
        )
    if not settings.write_journal and settings.write_auto_backup != "off":
        warnings.append(
            "Automatic pre-write backups require the write journal; enable "
            "GRAMPS_MCP_WRITE_JOURNAL or set GRAMPS_MCP_WRITE_AUTO_BACKUP=off."
        )
    if settings.privacy_mode == "warn":
        warnings.append(
            "Privacy mode 'warn' is observation-only and does not protect "
            "private or living-person data; use redact or strict for "
            "enforcement."
        )
    return warnings


async def _check_profile(
    profile: ConnectionProfile | None,
    tool_count: int,
    registry: ProfileRegistry,
) -> dict[str, Any]:
    settings = load_settings(profile=profile.name if profile else None)
    identity = identity_config()
    identity_status = {
        "mode": identity.mode,
        "service_principal": (
            identity.service_principal if identity.mode != "local" else None
        ),
        "tree_id": identity.tree_id,
        "client_pool": {
            "max_clients": identity.client_pool_max,
            "idle_ttl": identity.client_pool_idle_ttl,
        },
    }
    diff_status = _diff_status(settings)
    journal_status = _journal_status(settings)
    credential_status = await _credential_status(settings)
    try:
        first_run = await anyio.to_thread.run_sync(first_run_status)
    except Exception as exc:
        first_run = {
            "ok": False,
            "error": redact_secrets(f"{type(exc).__name__}: {exc}"),
        }
    if not settings.has_credentials and identity.mode == "per-user":
        warnings = [
            "Per-user mode resolves Gramps credentials per caller; "
            "the local connectivity check was skipped."
        ]
        if not credential_status.get("ok"):
            warnings.append(
                "The encrypted per-user credential store is not ready: "
                f"{credential_status.get('error', 'unknown error')}."
            )
        return {
            "ok": True,
            "server_version": __version__,
            "profile": settings.profile_name,
            "api_url": settings.api_url,
            "identity": identity_status,
            "credentials": credential_status,
            "connectivity": "skipped",
            "warnings": warnings,
            "http_auth": {
                "mode": settings.http_auth_mode,
                "required_scopes": list(settings.http_required_scopes),
            },
            "first_run": first_run,
        }
    client = GrampsClient(settings)
    try:
        metadata = await client.get_json(
            "/api/metadata/", params={"surnames": "false"}
        )
    finally:
        await client.aclose()
    api_version = (metadata.get("gramps_webapi") or {}).get("version")
    status = version_status(api_version)
    warnings = _warnings_for(settings, status)
    if registry.permission_warning:
        warnings.append(registry.permission_warning)
    if journal_status.get("permission_warning"):
        warnings.append(journal_status["permission_warning"])
    return {
        "ok": True,
        "server_version": __version__,
        "profile": settings.profile_name,
        "available_profiles": list(settings.available_profiles),
        "api_url": settings.api_url,
        "api_version": api_version,
        "tested_api_version": TESTED_API_VERSION,
        "tested_api_versions": list(TESTED_API_VERSIONS),
        "version_status": status,
        "version_match": api_version in TESTED_API_VERSIONS,
        "compatible": is_compatible(api_version),
        "warnings": warnings,
        "gramps_version": (metadata.get("gramps") or {}).get("version"),
        "writes_enabled": settings.enable_writes,
        "admin_enabled": settings.enable_admin,
        "toolsets": sorted(settings.toolsets),
        "tools": tool_count,
        "http_auth": {
            "mode": settings.http_auth_mode,
            "required_scopes": list(settings.http_required_scopes),
        },
        "identity": identity_status,
        "credentials": credential_status,
        "cache": {
            "enabled": settings.cache_enabled,
            "ttl": settings.cache_ttl,
            "max_entries": settings.cache_max_entries,
            "max_entry_bytes": settings.cache_max_entry_bytes,
            "max_bytes": settings.cache_max_bytes,
        },
        "telemetry": {
            "enabled": settings.otel_enabled,
            "service_name": settings.otel_service_name,
            "installed": _telemetry_installed(),
        },
        "profile_file": str(registry.source) if registry.source else None,
        "profile_permission_warning": registry.permission_warning,
        "media_root": str(settings.media_root) if settings.media_root else None,
        "import_root": str(settings.import_root) if settings.import_root else None,
        "download_dir": str(settings.download_dir) if settings.download_dir else None,
        "audit_log": str(settings.audit_log) if settings.audit_log else None,
        "review_dir": str(settings.review_dir),
        "review_actor": settings.review_actor,
        "diff_dir": str(settings.diff_dir),
        "diff_dir_exists": diff_status["exists"],
        "diff_sessions": diff_status["sessions"],
        "diff": diff_status,
        "journal_dir": str(settings.journal_dir),
        "journal_dir_exists": journal_status["exists"],
        "journal_batches": journal_status["batches"],
        "journal_protected_batches": journal_status["protected"],
        "journal": journal_status,
        "semantic_index_path": str(settings.semantic_index_path),
        "semantic_index_exists": settings.semantic_index_path.is_file(),
        "embeddings_configured": settings.embeddings_configured,
        "embedding_model": settings.embedding_model,
        "embedding_config_warning": settings.embedding_config_warning,
        "privacy": _privacy_status(settings),
        "first_run": first_run,
    }


async def _check(
    profile: str | None = None,
    all_profiles: bool = False,
) -> dict[str, Any]:
    registry = load_profile_registry()
    server = _server_builder()(serving=False)
    tools = await server.list_tools()
    tool_count = len(tools)

    if all_profiles:
        if not registry.profiles:
            raise ValueError(
                f"No connection profiles are configured in {registry.source}."
            )
        results: dict[str, Any] = {}
        for name in registry.names:
            try:
                results[name] = await _check_profile(
                    registry.profiles[name], tool_count, registry
                )
            except Exception as exc:
                results[name] = {
                    "ok": False,
                    "profile": name,
                    "error": f"{type(exc).__name__}: {exc}",
                }
        return {
            "ok": all(item.get("ok") for item in results.values()),
            "server_version": __version__,
            "profile_file": str(registry.source),
            "permission_warning": registry.permission_warning,
            "profiles": results,
        }

    selected: ConnectionProfile | None = None
    if profile:
        selected = registry.get(profile)
        if selected is None:
            available = ", ".join(registry.names) or "(none)"
            raise ValueError(
                f"Unknown profile {profile!r}. Available profiles: {available}."
            )
    return await _check_profile(selected, tool_count, registry)


def run_doctor(argv: list[str] | None = None) -> int:
    """Print configuration and connectivity diagnostics."""

    parser = argparse.ArgumentParser(description="Gramps MCP diagnostics")
    parser.add_argument("--profile", metavar="NAME", help="Check one profile")
    parser.add_argument(
        "--all-profiles",
        action="store_true",
        help="Check every configured connection profile",
    )
    parser.add_argument(
        "--first-run",
        action="store_true",
        help=(
            "Create/verify private data, review, diff, journal, and temp "
            "directories, then exit"
        ),
    )
    args = parser.parse_args(argv)

    if args.first_run:
        try:
            report = build_first_run_report(create=True, probe=True)
        except Exception as exc:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "server_version": __version__,
                        "error": redact_secrets(
                            f"{type(exc).__name__}: {exc}"
                        ),
                    },
                    indent=2,
                )
            )
            return 1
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

    try:
        result = anyio.run(_check, args.profile, args.all_profiles)
    except Exception as exc:
        print(
            json.dumps(
                {
                    "ok": False,
                    "server_version": __version__,
                    "error": f"{type(exc).__name__}: {exc}",
                },
                indent=2,
            )
        )
        return 1
    print(json.dumps(result, indent=2))
    if not result.get("ok", True):
        return 1
    if "profiles" in result:
        if any(
            not item.get("compatible", True)
            for item in result["profiles"].values()
        ):
            return 2
        return 0
    return 0 if result.get("compatible", True) else 2


if __name__ == "__main__":
    raise SystemExit(run_doctor())
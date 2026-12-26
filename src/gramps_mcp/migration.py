"""Explicit, dry-run-first migration of legacy local state.

Legacy v0.7.0 data belongs to the ``local`` user.  Moving it into a
tenant/user scope is an ownership decision, so migration requires an explicit
owner and tree, defaults to a dry run, and never shares or claims data
automatically.  Applying a migration copies (never moves) the legacy files,
writes a backup archive, and verifies SHA-256 integrity for every file.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence

from .identity import (
    LOCAL_ISSUER,
    LOCAL_SUBJECT,
    TenantId,
    TenantPaths,
    UserId,
)


class MigrationError(RuntimeError):
    """Base class for migration failures."""


class MigrationConsentError(MigrationError):
    """Applying a migration without explicit ownership/consent."""


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def parse_owner(
    owner: str | UserId,
    *,
    owner_issuer: str | None = None,
) -> UserId:
    """Resolve an explicit migration owner.

    Accepted forms: ``local``, a subject (with ``owner_issuer`` or the local
    issuer), ``issuer::subject``, ``issuer|subject``, or ``issuer`` followed
    by a newline and ``subject``.
    """

    if isinstance(owner, UserId):
        return owner
    if not isinstance(owner, str) or not owner.strip():
        raise MigrationConsentError("an explicit migration owner is required")
    value = owner.strip()
    if value == LOCAL_SUBJECT and owner_issuer is None:
        return UserId(LOCAL_ISSUER, LOCAL_SUBJECT)
    if owner_issuer is not None:
        return UserId(owner_issuer, value)
    for separator in ("\n", "::", "|"):
        if separator in value:
            issuer, subject = value.split(separator, 1)
            return UserId(issuer, subject)
    return UserId(LOCAL_ISSUER, value)


@dataclass(frozen=True, slots=True)
class MigrationItem:
    kind: str
    source: Path
    target: Path
    size: int
    sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "source": str(self.source),
            "target": str(self.target),
            "size": self.size,
            "sha256": self.sha256,
        }


@dataclass(slots=True)
class MigrationPlan:
    owner: UserId
    tenant_id: TenantId
    paths: TenantPaths
    items: tuple[MigrationItem, ...]
    backup_dir: Path
    created_at: str = field(default_factory=_utcnow)
    warnings: tuple[str, ...] = ()

    @property
    def tree_id(self) -> str:
        return self.tenant_id.tree_id

    def to_dict(self) -> dict[str, Any]:
        return {
            "dry_run": True,
            "owner": {
                "issuer": self.owner.issuer,
                "subject": self.owner.subject,
            },
            "tenant": {
                "api_instance": self.tenant_id.api_instance,
                "tree_id": self.tenant_id.tree_id,
            },
            "private_root": str(self.paths.root),
            "backup_dir": str(self.backup_dir),
            "items": [item.to_dict() for item in self.items],
            "warnings": list(self.warnings),
            "shared": False,
            "created_at": self.created_at,
        }


@dataclass(slots=True)
class MigrationReport:
    plan: MigrationPlan
    dry_run: bool
    applied: bool
    ok: bool
    items: list[dict[str, Any]]
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    backup_path: Path | None = None
    report_path: Path | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "dry_run": self.dry_run,
            "applied": self.applied,
            "ok": self.ok,
            "owner": {
                "issuer": self.plan.owner.issuer,
                "subject": self.plan.owner.subject,
            },
            "tenant": {
                "api_instance": self.plan.tenant_id.api_instance,
                "tree_id": self.plan.tenant_id.tree_id,
            },
            "private_root": str(self.plan.paths.root),
            "backup": str(self.backup_path) if self.backup_path else None,
            "report": str(self.report_path) if self.report_path else None,
            "shared": False,
            "items": self.items,
            "warnings": self.warnings,
            "errors": self.errors,
        }


def _files_under(root: Path) -> Iterable[Path]:
    if not root.is_dir():
        return ()
    return tuple(
        path
        for path in sorted(root.rglob("*"))
        if path.is_file() and not path.is_symlink()
    )


def _top_level_matches(directory: Path, patterns: Sequence[str]) -> list[Path]:
    if not directory.is_dir():
        return []
    found: dict[str, Path] = {}
    for pattern in patterns:
        for path in directory.glob(pattern):
            if path.is_file() and not path.is_symlink():
                found[str(path)] = path
    return [found[key] for key in sorted(found)]


def _add_file(
    items: list[MigrationItem],
    *,
    kind: str,
    source: Path,
    target: Path,
) -> None:
    if not source.is_file() or source.is_symlink():
        return
    items.append(
        MigrationItem(
            kind=kind,
            source=source,
            target=target,
            size=source.stat().st_size,
            sha256=_sha256(source),
        )
    )


def _add_tree(
    items: list[MigrationItem],
    *,
    kind: str,
    source_root: Path,
    target_root: Path,
) -> None:
    for source in _files_under(source_root):
        relative = source.relative_to(source_root)
        _add_file(
            items,
            kind=kind,
            source=source,
            target=target_root / relative,
        )


def _semantic_metadata(path: Path) -> dict[str, str]:
    try:
        from .semantic_store import SemanticStore

        store = SemanticStore(path)
        with store.connect() as connection:
            SemanticStore.validate(connection)
            return {
                key: SemanticStore.get_meta(connection, key) or ""
                for key in (
                    "tree_id",
                    "source_api_url",
                    "account_id",
                    "tree_identity_source",
                    "tree_identity_verified",
                )
            }
    except Exception:
        return {}


def _monitor_tree(path: Path) -> str | None:
    try:
        from .monitor_store import MonitorStore

        return MonitorStore(path).tree_id()
    except Exception:
        return None


def _dedupe_paths(paths: Iterable[Path]) -> list[Path]:
    unique: dict[str, Path] = {}
    for path in paths:
        if path.is_file() and not path.is_symlink():
            unique.setdefault(str(path), path)
    return [unique[key] for key in sorted(unique)]


def _semantic_candidates(settings: Any, data_dir: Path) -> list[Path]:
    configured = Path(
        getattr(settings, "semantic_index_path", data_dir / "semantic.sqlite3")
    ).expanduser()
    return _dedupe_paths(
        [configured, *data_dir.glob("semantic*.sqlite3")]
    )


def _monitor_candidates(settings: Any, data_dir: Path) -> list[Path]:
    configured = Path(
        getattr(settings, "monitor_db_path", data_dir / "monitor.sqlite3")
    ).expanduser()
    return _dedupe_paths(
        [configured, *data_dir.glob("monitor*.sqlite3")]
    )


def _select_tree_source(
    candidates: Sequence[Path],
    *,
    tree_id: str,
    kind: str,
    preferred: Path,
    settings: Any,
) -> tuple[Path | None, str | None]:
    """Select the source file whose stored tree identity matches ``tree_id``."""

    valid: list[tuple[Path, str | None]] = []
    for path in candidates:
        if kind == "semantic":
            metadata = _semantic_metadata(path)
            if not metadata:
                continue
            valid.append((path, metadata.get("tree_id") or None))
        else:
            # A monitor database without a tree id is only usable when the
            # caller's configured tree asserts the intended target.
            valid.append((path, _monitor_tree(path)))
    matches = [path for path, source_tree in valid if source_tree == tree_id]
    if matches:
        if preferred in matches:
            return preferred, None
        chosen = sorted(matches, key=str)[0]
        warning = None
        if len(matches) > 1:
            warning = (
                f"multiple {kind} sources match tree {tree_id!r}; "
                f"using {chosen}"
            )
        return chosen, warning
    configured_tree = getattr(settings, "semantic_tree_id", None)
    if preferred in {path for path, _tree in valid} and configured_tree == tree_id:
        return preferred, (
            f"{kind} source has no matching tree metadata; using the "
            f"configured tree {tree_id!r} for {preferred}"
        )
    return None, (
        f"no {kind} source matches tree {tree_id!r}; {kind} state was "
        "not migrated"
    )


def _add_sidecars(
    items: list[MigrationItem],
    *,
    kind: str,
    source: Path,
    target: Path,
) -> None:
    for suffix in ("-journal", "-wal", "-shm"):
        _add_file(
            items,
            kind=kind,
            source=Path(f"{source}{suffix}"),
            target=Path(f"{target}{suffix}"),
        )


def plan_migration(
    settings: Any,
    *,
    owner: str | UserId,
    tree: str,
    owner_issuer: str | None = None,
    base_dir: Path | None = None,
    backup_dir: Path | None = None,
) -> MigrationPlan:
    """Build a dry-run migration plan without writing anything."""

    if not isinstance(tree, str) or not tree.strip():
        raise MigrationConsentError("an explicit migration tree is required")
    owner_id = parse_owner(owner, owner_issuer=owner_issuer)
    tenant_id = TenantId(str(getattr(settings, "api_url", "")), tree.strip())
    base = Path(
        base_dir
        if base_dir is not None
        else getattr(settings, "data_dir", Path("."))
    ).expanduser()
    paths = TenantPaths.for_scope(base, tenant_id, owner_id)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup_root = Path(
        backup_dir
        if backup_dir is not None
        else base / "migration-backups" / stamp
    ).expanduser()

    items: list[MigrationItem] = []
    warnings: list[str] = []
    journal_dir = Path(
        getattr(settings, "journal_dir", base / "journal")
    ).expanduser()
    review_dir = Path(
        getattr(settings, "review_dir", base / "reviews")
    ).expanduser()
    diff_dir = Path(
        getattr(settings, "diff_dir", base / "diffs")
    ).expanduser()
    _add_tree(
        items, kind="journal", source_root=journal_dir,
        target_root=paths.journal_dir,
    )
    _add_tree(
        items, kind="review", source_root=review_dir,
        target_root=paths.review_dir,
    )
    _add_tree(
        items, kind="diff", source_root=diff_dir,
        target_root=paths.diff_dir,
    )

    data_dir = Path(getattr(settings, "data_dir", base)).expanduser()
    semantic_preferred = Path(
        getattr(settings, "semantic_index_path", data_dir / "semantic.sqlite3")
    ).expanduser()
    semantic_source, semantic_warning = _select_tree_source(
        _semantic_candidates(settings, data_dir),
        tree_id=tenant_id.tree_id,
        kind="semantic",
        preferred=semantic_preferred,
        settings=settings,
    )
    if semantic_warning:
        warnings.append(semantic_warning)
    if semantic_source is not None:
        _add_file(
            items,
            kind="semantic",
            source=semantic_source,
            target=paths.semantic_index_path,
        )
        _add_sidecars(
            items,
            kind="semantic",
            source=semantic_source,
            target=paths.semantic_index_path,
        )

    monitor_preferred = Path(
        getattr(settings, "monitor_db_path", data_dir / "monitor.sqlite3")
    ).expanduser()
    monitor_source, monitor_warning = _select_tree_source(
        _monitor_candidates(settings, data_dir),
        tree_id=tenant_id.tree_id,
        kind="monitor",
        preferred=monitor_preferred,
        settings=settings,
    )
    if monitor_warning:
        warnings.append(monitor_warning)
    if monitor_source is not None:
        _add_file(
            items,
            kind="monitor",
            source=monitor_source,
            target=paths.monitor_db_path,
        )
        _add_sidecars(
            items,
            kind="monitor",
            source=monitor_source,
            target=paths.monitor_db_path,
        )

    audit_log = getattr(settings, "audit_log", None)
    if audit_log is not None and paths.audit_log is not None:
        _add_file(
            items,
            kind="audit",
            source=Path(audit_log).expanduser(),
            target=paths.audit_log,
        )
    privacy_audit = getattr(settings, "privacy_audit_log", None)
    if privacy_audit is not None and paths.privacy_audit_log is not None:
        _add_file(
            items,
            kind="privacy-audit",
            source=Path(privacy_audit).expanduser(),
            target=paths.privacy_audit_log,
        )
    download_dir = getattr(settings, "download_dir", None)
    if download_dir is not None and paths.download_dir is not None:
        _add_tree(
            items,
            kind="downloads",
            source_root=Path(download_dir).expanduser(),
            target_root=paths.download_dir,
        )

    # De-duplicate by source path while preserving deterministic order.
    unique: dict[str, MigrationItem] = {}
    for item in items:
        unique.setdefault(str(item.source), item)
    return MigrationPlan(
        owner=owner_id,
        tenant_id=tenant_id,
        paths=paths,
        items=tuple(unique[key] for key in sorted(unique)),
        backup_dir=backup_root,
        warnings=tuple(warnings),
    )


def _rebind_semantic(
    path: Path, tenant_id: TenantId, owner: UserId
) -> None:
    from .semantic_store import SemanticStore
    from .tenancy import user_label

    store = SemanticStore(path)
    with store.connect(write=True) as connection:
        SemanticStore.initialize(connection)
        SemanticStore.set_meta(
            connection, "account_id", user_label(owner)
        )
        SemanticStore.set_meta(
            connection, "source_api_url", tenant_id.api_instance
        )
        SemanticStore.set_meta(connection, "tree_id", tenant_id.tree_id)
        SemanticStore.set_meta(
            connection, "tree_identity_source", "migration"
        )
        # The migration's explicit --tree is an ownership/tree assertion.
        SemanticStore.set_meta(
            connection, "tree_identity_verified", "1"
        )


def _rebind_monitor(path: Path, tree_id: str) -> None:
    from .monitor_store import MonitorStore

    store = MonitorStore(path)
    existing = store.tree_id()
    if existing is None:
        store.initialize(tree_id)
    elif existing != tree_id:
        raise MigrationError(
            f"monitor store belongs to tree {existing!r}, not {tree_id!r}"
        )


def _rebind_journal(
    root: Path, tenant_id: TenantId, owner: UserId
) -> int:
    from .tenancy import tenant_label, user_label
    from .write_journal import TreeIdentity, WriteJournalStore

    store = WriteJournalStore(root)
    batches, skipped = store.list_batches(limit=1_000_000)
    if skipped:
        raise MigrationError(
            f"journal contains unreadable batches: {skipped[:3]}"
        )
    for batch in batches:
        batch.tree = TreeIdentity(
            api_url=tenant_id.api_instance,
            account_id=user_label(owner),
            tree_id=tenant_id.tree_id,
            tree_identity_verified=True,
        )
        batch.tenant = tenant_label(tenant_id)
        batch.authenticated_actor = owner.subject
        store.save_batch(batch)
    return len(batches)


def _verify_runtime(
    plan: MigrationPlan, owner: UserId
) -> list[str]:
    from .tenancy import tenant_label, user_label
    from .write_journal import WriteJournalStore

    errors: list[str] = []
    kinds = {item.kind for item in plan.items}
    if "semantic" in kinds:
        metadata = _semantic_metadata(plan.paths.semantic_index_path)
        if metadata.get("tree_id") != plan.tenant_id.tree_id:
            errors.append("migrated semantic index has the wrong tree id")
        if metadata.get("account_id") != user_label(owner):
            errors.append("migrated semantic index has the wrong owner")
        if metadata.get("source_api_url") != plan.tenant_id.api_instance:
            errors.append("migrated semantic index has the wrong API instance")
    if "monitor" in kinds:
        monitor_tree = _monitor_tree(plan.paths.monitor_db_path)
        if monitor_tree != plan.tenant_id.tree_id:
            errors.append("migrated monitor store has the wrong tree id")
    if "journal" in kinds:
        store = WriteJournalStore(plan.paths.journal_dir)
        batches, skipped = store.list_batches(limit=1_000_000)
        if skipped:
            errors.append(f"migrated journal has unreadable batches: {skipped[:3]}")
        for batch in batches:
            if not batch.integrity_ok():
                errors.append(f"migrated journal batch {batch.id} is not sealed")
            batch_tree = batch.tree
            if (
                batch_tree is None
                or batch_tree.api_url != plan.tenant_id.api_instance
                or batch_tree.account_id != user_label(owner)
                or batch_tree.tree_id != plan.tenant_id.tree_id
                or not batch_tree.tree_identity_verified
            ):
                errors.append(
                    f"migrated journal batch {batch.id} has the wrong tree identity"
                )
            if batch.tenant != tenant_label(plan.tenant_id):
                errors.append(
                    f"migrated journal batch {batch.id} has the wrong tenant"
                )
            if batch.authenticated_actor != owner.subject:
                errors.append(
                    f"migrated journal batch {batch.id} has the wrong actor"
                )
    return errors


def _copy_item(item: MigrationItem) -> dict[str, Any]:
    # Migration writes tenant-scoped store data without going through
    # TenantStoreFactory, so apply the same ancestor-symlink confinement at
    # the write itself.  Local/non-tenant targets are returned unchanged.
    from .identity import confine_tenant_path

    target = confine_tenant_path(item.target)
    target.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    shutil.copyfile(item.source, target)
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass
    copied = _sha256(target)
    return {
        **item.to_dict(),
        "copied_sha256": copied,
        "integrity_ok": copied == item.sha256,
    }


def migrate_legacy_data(
    settings: Any,
    *,
    owner: str | UserId,
    tree: str,
    owner_issuer: str | None = None,
    base_dir: Path | None = None,
    backup_dir: Path | None = None,
    dry_run: bool = True,
    consent: bool = False,
    apply: bool | None = None,
) -> MigrationReport:
    """Plan or apply a legacy-data migration.

    ``dry_run`` is the default.  Applying requires both ``dry_run=False`` (or
    ``apply=True``) and ``consent=True``; the caller must have supplied an
    explicit owner and tree.  Legacy files are copied, never moved or shared.
    """

    if apply is not None:
        dry_run = not apply
    plan = plan_migration(
        settings,
        owner=owner,
        tree=tree,
        owner_issuer=owner_issuer,
        base_dir=base_dir,
        backup_dir=backup_dir,
    )
    if dry_run:
        return MigrationReport(
            plan=plan,
            dry_run=True,
            applied=False,
            ok=True,
            items=[item.to_dict() for item in plan.items],
            warnings=list(plan.warnings),
        )
    if not consent:
        raise MigrationConsentError(
            "applying a migration requires explicit consent=True"
        )

    errors: list[str] = []
    copied: list[dict[str, Any]] = []
    backup_path: Path | None = None
    report_path: Path | None = None
    try:
        plan.backup_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        backup_path = plan.backup_dir / "legacy-backup.zip"
        manifest = {
            "created_at": _utcnow(),
            "owner": {
                "issuer": plan.owner.issuer,
                "subject": plan.owner.subject,
            },
            "tenant": {
                "api_instance": plan.tenant_id.api_instance,
                "tree_id": plan.tenant_id.tree_id,
            },
            "items": [item.to_dict() for item in plan.items],
        }
        with zipfile.ZipFile(backup_path, "w") as archive:
            archive.writestr(
                "manifest.json",
                json.dumps(manifest, indent=2, sort_keys=True),
            )
            for item in plan.items:
                archive.write(
                    item.source,
                    f"{item.kind}/{item.sha256[:16]}-{item.source.name}",
                )
        for item in plan.items:
            try:
                copied.append(_copy_item(item))
            except OSError as exc:
                errors.append(f"{item.source}: {type(exc).__name__}: {exc}")
        kinds = {item.kind for item in plan.items}
        if "semantic" in kinds:
            try:
                _rebind_semantic(
                    plan.paths.semantic_index_path,
                    plan.tenant_id,
                    plan.owner,
                )
            except Exception as exc:
                errors.append(
                    f"semantic rebind failed: {type(exc).__name__}: {exc}"
                )
        if "monitor" in kinds:
            try:
                _rebind_monitor(
                    plan.paths.monitor_db_path, plan.tenant_id.tree_id
                )
            except Exception as exc:
                errors.append(
                    f"monitor rebind failed: {type(exc).__name__}: {exc}"
                )
        if "journal" in kinds:
            try:
                _rebind_journal(
                    plan.paths.journal_dir, plan.tenant_id, plan.owner
                )
            except Exception as exc:
                errors.append(
                    f"journal rebind failed: {type(exc).__name__}: {exc}"
                )
        errors.extend(_verify_runtime(plan, plan.owner))
        ok = not errors and all(
            entry.get("integrity_ok") for entry in copied
        )
        report = MigrationReport(
            plan=plan,
            dry_run=False,
            applied=True,
            ok=ok,
            items=copied,
            errors=errors,
            warnings=list(plan.warnings),
            backup_path=backup_path,
        )
        report_path = plan.backup_dir / "migration-report.json"
        report.report_path = report_path
        report_path.write_text(
            json.dumps(report.to_dict(), indent=2, sort_keys=True),
            encoding="utf-8",
        )
        try:
            os.chmod(report_path, 0o600)
        except OSError:
            pass
        return report
    except Exception as exc:
        errors.append(f"{type(exc).__name__}: {exc}")
        return MigrationReport(
            plan=plan,
            dry_run=False,
            applied=False,
            ok=False,
            items=copied,
            errors=errors,
            warnings=list(plan.warnings),
            backup_path=backup_path,
            report_path=report_path,
        )


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point.  Never invoked automatically by the server."""

    parser = argparse.ArgumentParser(
        description=(
            "Dry-run-first migration of legacy local Gramps MCP state into "
            "a private tenant/user scope."
        )
    )
    parser.add_argument("--owner", required=True, help="owner subject or identity")
    parser.add_argument("--tree", required=True, help="stable Gramps tree ID")
    parser.add_argument(
        "--owner-issuer",
        default=None,
        help="owner issuer (default: local, or parsed from --owner)",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="apply the migration (default is dry-run)",
    )
    parser.add_argument(
        "--consent",
        action="store_true",
        help="confirm that the owner may receive the legacy data",
    )
    parser.add_argument("--backup-dir", default=None)
    args = parser.parse_args(argv)

    from .config import load_settings

    settings = load_settings()
    report = migrate_legacy_data(
        settings,
        owner=args.owner,
        tree=args.tree,
        owner_issuer=args.owner_issuer,
        backup_dir=Path(args.backup_dir) if args.backup_dir else None,
        dry_run=not args.apply,
        consent=args.consent,
    )
    print(json.dumps(report.to_dict(), indent=2, sort_keys=True))
    return 0 if report.ok else 1


if __name__ == "__main__":  # pragma: no cover - CLI entry
    raise SystemExit(main())
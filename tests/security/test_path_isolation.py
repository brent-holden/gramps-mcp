from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from gramps_mcp.identity import (
    TenantId,
    TenantPaths,
    UserId,
    confine_tenant_path,
)
from gramps_mcp.migration import migrate_legacy_data
from gramps_mcp.monitor_store import MonitorStore


def test_tenant_path_segments_reject_traversal_and_overlong_ids(
    tmp_path: Path,
) -> None:
    tenant = TenantId("https://gramps.example.com", "../../etc/passwd")
    with pytest.raises(ValueError):
        UserId("https://idp.example.com", "a" * 5000)
    user = UserId("https://idp.example.com", "a" * 512)
    paths = TenantPaths.for_scope(tmp_path, tenant, user)
    assert paths.root.is_relative_to(tmp_path)
    assert ".." not in paths.root.parts
    assert paths.journal_dir.is_relative_to(paths.root)
    assert paths.semantic_index_path.is_relative_to(paths.root)
    assert paths.monitor_db_path.is_relative_to(paths.root)


def test_tenant_path_rejects_traversal_and_symlink_escape(
    tmp_path: Path,
) -> None:
    if os.name == "nt":
        pytest.skip("symlink semantics require POSIX")
    tenant = TenantId("https://gramps.example.com", "tree1")
    user = UserId("https://idp.example.com", "alice")
    paths = TenantPaths.for_scope(tmp_path, tenant, user)
    paths.root.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret").write_text("secret")

    with pytest.raises(ValueError):
        paths.path("..", "escape")
    with pytest.raises(ValueError):
        paths.path("state", "..", "..", "escape")

    link = paths.root / "linked"
    link.symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError):
        paths.path("linked", "secret")


def test_tenant_paths_do_not_embed_subject(tmp_path: Path) -> None:
    tenant = TenantId("https://gramps.example.com", "tree1")
    user = UserId("https://idp.example.com", "sensitive-subject")
    paths = TenantPaths.for_scope(tmp_path, tenant, user)
    assert "sensitive-subject" not in str(paths.root)
    assert "https://idp.example.com" not in str(paths.root)


def test_tenant_path_rejects_ancestor_symlink_escape(tmp_path: Path) -> None:
    """A symlinked ``tenants`` ancestor must not redirect tenant state.

    The existing descendant-symlink check resolves the candidate and the
    private root, but both resolve through the same attacker-controlled
    ancestor when the ancestor itself is a symlink.  The path must remain
    below the configured data directory.
    """

    if os.name == "nt":
        pytest.skip("symlink semantics require POSIX")
    base = tmp_path / "data"
    base.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (base / "tenants").symlink_to(outside, target_is_directory=True)
    tenant = TenantId("https://gramps.example.com", "tree1")
    user = UserId("https://idp.example.com", "alice")
    paths = TenantPaths.for_scope(base, tenant, user)

    assert paths.root.is_relative_to(base)
    assert not paths.root.resolve().is_relative_to(base.resolve())
    with pytest.raises(ValueError):
        paths.path("data", "monitor.sqlite3")


def test_monitor_store_does_not_follow_ancestor_symlink(
    tmp_path: Path,
) -> None:
    """Store construction must not write through a symlinked tenant root."""

    if os.name == "nt":
        pytest.skip("symlink semantics require POSIX")
    base = tmp_path / "data"
    base.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (base / "tenants").symlink_to(outside, target_is_directory=True)
    tenant = TenantId("https://gramps.example.com", "tree1")
    user = UserId("https://idp.example.com", "alice")
    paths = TenantPaths.for_scope(base, tenant, user)
    store = MonitorStore(paths.monitor_db_path)
    try:
        try:
            store.initialize("tree1")
        except Exception:
            # A confinement fix may reject the symlinked root with any
            # exception type; the security property is that nothing is
            # written outside the configured data directory.
            pass
    finally:
        store.close()

    assert not list(outside.rglob("*.sqlite3")), (
        "tenant monitor database escaped the configured data directory "
        f"through a symlinked ancestor: {sorted(outside.rglob('*'))}"
    )


def test_nested_tenant_shaped_suffix_cannot_move_confinement_root(
    tmp_path: Path,
) -> None:
    """A nested ``tenants/<api>/<tree>/<user>`` suffix must not re-root checks.

    ``_tenant_root_for`` must use the outermost tenant root.  Otherwise a
    crafted suffix moves the inferred base below a symlinked ``tenants``
    ancestor and the component check misses it.
    """

    if os.name == "nt":
        pytest.skip("symlink semantics require POSIX")
    base = tmp_path / "data"
    base.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (base / "tenants").symlink_to(outside, target_is_directory=True)
    tenant = TenantId("https://gramps.example.com", "tree1")
    user = UserId("https://idp.example.com", "alice")
    paths = TenantPaths.for_scope(base, tenant, user)
    nested = (
        paths.journal_dir
        / "tenants"
        / ("a" * 16)
        / "tree2"
        / ("b" * 16)
        / "payload"
    )

    with pytest.raises(ValueError):
        confine_tenant_path(nested)
    with pytest.raises(ValueError):
        paths.path(
            "state", "journal", "tenants", "a" * 16,
            "tree2", "b" * 16, "payload",
        )


def test_migration_does_not_follow_ancestor_symlink(tmp_path: Path) -> None:
    """Offline migration must not copy tenant state through a symlink."""

    if os.name == "nt":
        pytest.skip("symlink semantics require POSIX")
    base = tmp_path / "data"
    base.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (base / "tenants").symlink_to(outside, target_is_directory=True)
    legacy = tmp_path / "legacy"
    (legacy / "journal").mkdir(parents=True)
    (legacy / "journal" / "batch.json").write_text('{"id": "wb_1"}')
    # A crafted legacy tree must not be able to re-root confinement by
    # embedding another tenant-shaped path below the journal directory.
    nested = (
        legacy / "journal" / "tenants" / ("a" * 16) / "tree2" / ("b" * 16)
    )
    nested.mkdir(parents=True)
    (nested / "payload").write_text("payload")
    settings = SimpleNamespace(
        api_url="https://gramps.example.com",
        data_dir=base,
        journal_dir=legacy / "journal",
        review_dir=legacy / "reviews",
        diff_dir=legacy / "diffs",
        semantic_index_path=legacy / "semantic.sqlite3",
        monitor_db_path=legacy / "monitor.sqlite3",
        audit_log=None,
        privacy_audit_log=None,
        download_dir=None,
    )

    report = migrate_legacy_data(
        settings,
        owner="alice",
        tree="tree1",
        base_dir=base,
        dry_run=False,
        consent=True,
    )

    assert report.ok is False
    assert not list(outside.rglob("*")), (
        "migration copied tenant state through a symlinked ancestor: "
        f"{sorted(outside.rglob('*'))}"
    )
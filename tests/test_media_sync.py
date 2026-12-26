"""Independent WS9b tests for media synchronization.

All files and records are synthetic.  These tests exercise checksum
verification, root-confined lexical remapping, duplicate detection, and the
journal/undo safety path independently of the production test module.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from gramps_mcp.client import GrampsClient
from gramps_mcp.config import Settings
from gramps_mcp.media import (
    SUPPORTED_CHECKSUM_ALGORITHMS,
    MediaPathError,
    checksum_algorithm,
    checksum_hex,
    checksum_matches,
    confine_media_path,
    file_checksum,
    file_checksums,
    normalize_checksum,
    verify_media_checksum,
)
from gramps_mcp.matching import _exact_key, _generic_score, media_identity_keys
from gramps_mcp.media_sync import (
    MediaSyncError,
    apply_media_sync,
    duplicate_handle_groups,
    find_duplicate_media,
    plan_media_path_remap,
    plan_media_sync,
    verify_media_checksums,
)
from gramps_mcp.merge import SPECS as MERGE_SPECS
from gramps_mcp.merge import _warnings_for
from gramps_mcp.quality import (
    _component_series,
    _duplicate_evidence,
    _normalize_duplicate_record,
    media_checksum_duplicate_groups,
)
from gramps_mcp.tree_model import CanonicalRecord
from gramps_mcp.write_journal import TreeIdentity, WriteJournalStore
from gramps_mcp.write_safety import gramps_undo_write_batch


def _digest(algorithm: str, content: bytes) -> str:
    return hashlib.new(algorithm, content).hexdigest()


def _md5(content: bytes) -> str:
    return hashlib.md5(content).hexdigest()


# ---------------------------------------------------------------------------
# Checksum primitives.


def test_checksum_normalization_and_comparison() -> None:
    assert normalize_checksum("  SHA256:ABC  ") == "sha256:abc"
    assert normalize_checksum(None) == ""
    assert checksum_hex("sha256:ABC") == "abc"
    assert checksum_hex("ABC") == "abc"
    assert checksum_algorithm("sha1:abc") == "sha1"
    assert checksum_algorithm("abc") is None
    assert checksum_matches("ABC", "md5:abc")
    assert checksum_matches("md5:abc", "abc")
    assert not checksum_matches("md5:abc", "md5:abd")
    assert not checksum_matches("", "md5:abc")


def test_checksum_verification_reports_correct_algorithm_and_digest(
    tmp_path: Path,
) -> None:
    content = b"synthetic media payload\n"
    path = tmp_path / "media.bin"
    path.write_bytes(content)

    for algorithm in SUPPORTED_CHECKSUM_ALGORITHMS:
        digest = _digest(algorithm, content)
        bare = verify_media_checksum(path, digest)
        assert bare.status == "match"
        assert bare.algorithm == algorithm
        assert bare.actual == f"{algorithm}:{digest}"

        prefixed = verify_media_checksum(path, f"{algorithm}:{digest}")
        assert prefixed.status == "match"
        assert prefixed.algorithm == algorithm

        wrong = _digest(algorithm, b"different synthetic content")
        mismatch = verify_media_checksum(path, wrong)
        assert mismatch.status == "mismatch"
        assert mismatch.algorithm == algorithm
        assert mismatch.actual == f"{algorithm}:{digest}"

        explicit = verify_media_checksum(path, wrong, algorithm=algorithm)
        assert explicit.status == "mismatch"
        assert explicit.algorithm == algorithm
        assert explicit.actual == f"{algorithm}:{digest}"


def test_checksum_verification_status_edge_cases(tmp_path: Path) -> None:
    content = b"synthetic"
    path = tmp_path / "file.txt"
    path.write_bytes(content)

    assert verify_media_checksum(path, "").status == "unverified"
    assert verify_media_checksum(tmp_path / "missing.txt", "0" * 32).status == (
        "missing"
    )

    crc = verify_media_checksum(path, "crc32:1234")
    assert crc.status == "unsupported"
    assert crc.algorithm == "crc32"

    shake = verify_media_checksum(path, "shake_128:abcd")
    assert shake.status == "unsupported"
    assert shake.algorithm == "shake_128"

    explicit = verify_media_checksum(path, _md5(content), algorithm="crc32")
    assert explicit.status == "unsupported"
    assert explicit.algorithm == "crc32"

    # Unknown digest lengths fall back to all supported algorithms rather
    # than raising; the result is still a structured mismatch.
    odd = verify_media_checksum(path, "deadbeef")
    assert odd.status == "mismatch"
    assert odd.algorithm in SUPPORTED_CHECKSUM_ALGORITHMS
    assert odd.actual.startswith(f"{odd.algorithm}:")


def test_file_checksum_helpers_and_bounds(tmp_path: Path) -> None:
    content = b"synthetic checksum payload"
    path = tmp_path / "file.bin"
    path.write_bytes(content)

    assert file_checksum(path) == f"sha256:{_digest('sha256', content)}"
    assert file_checksum(path, "md5") == f"md5:{_md5(content)}"
    all_digests = file_checksums(path)
    assert set(all_digests) == set(SUPPORTED_CHECKSUM_ALGORITHMS)
    assert all_digests["sha1"] == _digest("sha1", content)

    with pytest.raises(MediaPathError, match="limit"):
        file_checksum(path, max_bytes=len(content) - 1)
    with pytest.raises(MediaPathError, match="limit"):
        file_checksums(path, max_bytes=1)

    for algorithm in ("crc32", "shake_128", ""):
        with pytest.raises(ValueError):
            file_checksum(path, algorithm)
    with pytest.raises(ValueError):
        file_checksums(path, ("md5", "shake_256"))


# ---------------------------------------------------------------------------
# Root confinement.


def test_confine_media_path_validation(tmp_path: Path) -> None:
    root = tmp_path / "media"
    root.mkdir()
    (root / "ok.txt").write_text("ok", encoding="utf-8")
    (root / "sub").mkdir()
    (root / "sub" / "real.txt").write_text("real", encoding="utf-8")
    os.symlink(root / "sub" / "real.txt", root / "alias.txt")
    outside = tmp_path / "outside.txt"
    outside.write_text("outside", encoding="utf-8")

    assert confine_media_path(root, "ok.txt", must_exist=True).name == "ok.txt"
    assert confine_media_path(root, root / "ok.txt", must_exist=True).name == "ok.txt"
    # A symlink that stays inside the root is allowed and resolves.
    assert (
        confine_media_path(root, "alias.txt", must_exist=True)
        == (root / "sub" / "real.txt").resolve()
    )

    for bad_root in ("", "   ", ".", "./", None, tmp_path / "missing", outside):
        with pytest.raises(MediaPathError):
            confine_media_path(bad_root, "ok.txt")

    for bad_candidate in ("", "a\x00b", "../outside.txt", outside):
        with pytest.raises(MediaPathError):
            confine_media_path(root, bad_candidate)
    with pytest.raises(MediaPathError):
        confine_media_path(root, "missing.txt", must_exist=True)
    with pytest.raises(MediaPathError, match="limit"):
        confine_media_path(root, "ok.txt", must_exist=True, max_bytes=1)

    # A symlink loop is a path error, not an uncaught RuntimeError.
    os.symlink("loop", root / "loop")
    with pytest.raises(MediaPathError):
        confine_media_path(root, "loop")


# ---------------------------------------------------------------------------
# Remap planning.


def test_remap_preserves_lexical_symlink_names_and_symlinked_target_root(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "sub").mkdir()
    real = source / "sub" / "real.txt"
    real.write_text("same", encoding="utf-8")
    os.symlink(real, source / "a.txt")
    os.symlink(real, source / "b.txt")
    os.symlink(real, source / "alias.txt")

    actual_target = tmp_path / "actual_target"
    actual_target.mkdir()
    target_link = tmp_path / "target_link"
    os.symlink(actual_target, target_link)

    plan = plan_media_path_remap(
        [
            {"handle": "a", "path": "a.txt"},
            {"handle": "b", "path": "b.txt"},
            {"handle": "alias", "path": "alias.txt"},
        ],
        source_root=source,
        target_root=target_link,
    )
    paths = {entry.handle: entry.new_path for entry in plan.entries}
    assert paths["a"] == str(target_link / "a.txt")
    assert paths["b"] == str(target_link / "b.txt")
    # The lexical alias name is preserved, not the resolved sub/real.txt.
    assert paths["alias"] == str(target_link / "alias.txt")
    assert paths["a"] != paths["b"]
    assert plan.target_root == str(target_link)
    assert plan.source_root == str(source)
    assert all(entry.action == "remap" for entry in plan.entries)


def test_duplicate_target_paths_are_conflicts(tmp_path: Path) -> None:
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.mkdir()
    target.mkdir()
    (source / "same.txt").write_text("same", encoding="utf-8")

    plan = plan_media_path_remap(
        [
            {"handle": "m1", "path": "same.txt"},
            {"handle": "m2", "path": "./same.txt"},
        ],
        source_root=source,
        target_root=target,
    )
    assert len(plan.entries) == 2
    assert all(entry.action == "conflict" for entry in plan.entries)
    assert all("duplicate target path" in entry.reason for entry in plan.entries)
    assert plan.changes == ()
    assert plan.warnings
    assert plan.to_dict()["counts"]["conflicts"] == 2


def test_escaping_paths_are_per_record_conflicts(tmp_path: Path) -> None:
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.mkdir()
    target.mkdir()
    (source / "ok.txt").write_text("ok", encoding="utf-8")

    plan = plan_media_path_remap(
        [
            {"handle": "bad", "path": "../outside.txt"},
            {"handle": "good", "path": "ok.txt"},
        ],
        source_root=source,
        target_root=target,
    )
    by_handle = {entry.handle: entry for entry in plan.entries}
    assert by_handle["bad"].action == "conflict"
    assert "source path escapes" in by_handle["bad"].reason
    assert by_handle["good"].action == "remap"

    # Prefix mode can produce a target-side escape; it must also be a
    # per-record conflict rather than an exception.
    prefix_plan = plan_media_path_remap(
        [{"handle": "bad-target", "path": "ok.txt"}],
        source_root=source,
        target_root=target,
        old_prefix="ok",
        new_prefix="../../escape",
    )
    assert prefix_plan.entries[0].action == "conflict"
    assert "target path escapes" in prefix_plan.entries[0].reason

    checks = verify_media_checksums(
        [{"handle": "bad", "path": "../outside.txt"}], root=source
    )
    assert checks[0].status == "error"


def test_remap_missing_noop_and_target_states(tmp_path: Path) -> None:
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.mkdir()
    target.mkdir()
    (source / "a.txt").write_text("alpha", encoding="utf-8")
    (source / "b.txt").write_text("beta", encoding="utf-8")
    (source / "c.txt").write_text("gamma", encoding="utf-8")
    (source / "d.txt").write_text("delta", encoding="utf-8")

    missing = plan_media_path_remap(
        [{"handle": "missing", "path": "missing.txt"}],
        source_root=source,
        target_root=target,
    )
    assert missing.entries[0].action == "skip"
    assert missing.entries[0].checksum_status == "missing"

    noop = plan_media_path_remap(
        [{"handle": "a", "path": "a.txt"}],
        source_root=source,
        target_root=source,
    )
    assert noop.entries[0].action == "noop"

    # Target already has identical content: remap is safe.
    (target / "a.txt").write_text("alpha", encoding="utf-8")
    same = plan_media_path_remap(
        [{"handle": "a", "path": "a.txt", "checksum": _md5(b"alpha")}],
        source_root=source,
        target_root=target,
    )
    assert same.entries[0].action == "remap"
    assert "identical content" in same.entries[0].reason

    # Target has different content: conflict.
    (target / "b.txt").write_text("different", encoding="utf-8")
    different = plan_media_path_remap(
        [{"handle": "b", "path": "b.txt", "checksum": _md5(b"beta")}],
        source_root=source,
        target_root=target,
    )
    assert different.entries[0].action == "conflict"
    assert "different content" in different.entries[0].reason

    # Target path is a directory: conflict.
    (target / "c.txt").mkdir()
    directory = plan_media_path_remap(
        [{"handle": "c", "path": "c.txt", "checksum": _md5(b"gamma")}],
        source_root=source,
        target_root=target,
    )
    assert directory.entries[0].action == "conflict"
    assert "not a regular file" in directory.entries[0].reason

    # With verification disabled, an existing target is a conflict and an
    # absent target is an unverified remap.
    (target / "d.txt").write_text("delta", encoding="utf-8")
    disabled_existing = plan_media_path_remap(
        [{"handle": "d", "path": "d.txt"}],
        source_root=source,
        target_root=target,
        verify_checksums=False,
    )
    assert disabled_existing.entries[0].action == "conflict"
    assert "verification was disabled" in disabled_existing.entries[0].reason

    (target / "d.txt").unlink()
    disabled_absent = plan_media_path_remap(
        [{"handle": "d", "path": "d.txt"}],
        source_root=source,
        target_root=target,
        verify_checksums=False,
    )
    assert disabled_absent.entries[0].action == "remap"
    assert disabled_absent.entries[0].checksum_status == "unverified"

    no_path = plan_media_path_remap(
        [{"handle": "no-path"}], source_root=source, target_root=target
    )
    assert no_path.entries[0].action == "skip"
    assert "no path" in no_path.entries[0].reason

    no_handle = plan_media_path_remap(
        [{"path": "a.txt"}], source_root=source, target_root=target
    )
    assert no_handle.entries[0].action == "skip"
    assert "no handle" in no_handle.entries[0].reason


def test_plan_record_limit(tmp_path: Path) -> None:
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.mkdir()
    target.mkdir()
    records = [
        {"handle": f"m{index}", "path": f"file{index}.txt"} for index in range(3)
    ]
    with pytest.raises(MediaSyncError, match="limit"):
        plan_media_path_remap(
            records, source_root=source, target_root=target, max_files=2
        )


def test_invalid_roots_are_rejected_by_all_entry_points(tmp_path: Path) -> None:
    records = [{"handle": "m", "path": "file.txt"}]
    nonexistent = tmp_path / "does-not-exist"
    for bad_root in ("", "   ", ".", "./", Path(""), nonexistent):
        with pytest.raises(MediaSyncError):
            plan_media_path_remap(records, source_root=bad_root, target_root=tmp_path)
        with pytest.raises(MediaSyncError):
            plan_media_path_remap(records, source_root=tmp_path, target_root=bad_root)
        with pytest.raises(MediaSyncError):
            verify_media_checksums(records, root=bad_root)
        with pytest.raises(MediaSyncError):
            find_duplicate_media(records, root=bad_root)

    with pytest.raises(MediaSyncError):
        plan_media_path_remap(records, source_root=tmp_path)
    with pytest.raises(MediaSyncError):
        plan_media_path_remap(
            records, source_root=tmp_path, old_prefix="a", new_prefix=None
        )


def test_verify_media_checksums_reports_each_record(tmp_path: Path) -> None:
    root = tmp_path / "media"
    root.mkdir()
    good = b"good"
    (root / "good.txt").write_bytes(good)
    (root / "bad.txt").write_bytes(b"bad")
    (root / "unsupported.txt").write_bytes(b"unsupported")
    records = [
        {"handle": "good", "path": "good.txt", "checksum": _md5(good)},
        {"handle": "bad", "path": "bad.txt", "checksum": "0" * 32},
        {
            "handle": "unsupported",
            "path": "unsupported.txt",
            "checksum": "crc32:1234",
        },
        {"handle": "escape", "path": "../outside.txt", "checksum": _md5(b"x")},
        {"handle": "no-path", "path": ""},
        {"handle": "missing", "path": "missing.txt", "checksum": _md5(b"x")},
    ]
    results = {item.handle: item for item in verify_media_checksums(records, root=root)}
    assert results["good"].status == "match"
    assert results["bad"].status == "mismatch"
    assert results["unsupported"].status == "unsupported"
    assert results["escape"].status == "error"
    assert results["no-path"].status == "missing"
    assert results["missing"].status == "missing"

    # An explicit unsupported algorithm is also per-record, not fatal.
    explicit = verify_media_checksums(
        [{"handle": "good", "path": "good.txt", "checksum": _md5(good)}],
        root=root,
        algorithm="crc32",
    )
    assert explicit[0].status == "unsupported"


# ---------------------------------------------------------------------------
# Duplicate detection.


def test_duplicate_detection_by_checksum_path_and_content(tmp_path: Path) -> None:
    root = tmp_path / "media"
    root.mkdir()
    alpha = b"alpha content"
    beta = b"beta content"
    (root / "alpha.txt").write_bytes(alpha)
    (root / "alpha_copy.txt").write_bytes(alpha)
    (root / "beta.txt").write_bytes(beta)

    records = [
        {"handle": "h1", "path": "alpha.txt", "checksum": _md5(alpha)},
        {
            "handle": "h2",
            "path": "./alpha_copy.txt",
            "checksum": f"md5:{_md5(alpha)}",
        },
        {"handle": "h3", "path": "beta.txt", "checksum": _md5(beta)},
        {"handle": "h4", "path": "odd-a.txt", "checksum": "crc32:1234"},
        {"handle": "h5", "path": "odd-b.txt", "checksum": "1234"},
    ]

    stored = find_duplicate_media(records, verify=False)
    checksum_groups = [group for group in stored if group.reason == "checksum"]
    assert any(set(group.handles) == {"h1", "h2"} for group in checksum_groups)
    # Unsupported algorithm prefixes still group by their digest portion.
    assert any(set(group.handles) == {"h4", "h5"} for group in checksum_groups)
    assert not [group for group in stored if group.reason == "file_checksum"]

    verified = find_duplicate_media(records, root=root, verify=True)
    file_groups = [group for group in verified if group.reason == "file_checksum"]
    assert any(set(group.handles) == {"h1", "h2"} for group in file_groups)
    assert not any("h3" in group.handles for group in file_groups)

    path_records = [
        {"handle": "p1", "path": "same.txt"},
        {"handle": "p2", "path": "./same.txt"},
    ]
    path_groups = [
        group
        for group in find_duplicate_media(path_records, verify=False)
        if group.reason == "path"
    ]
    assert path_groups
    assert set(path_groups[0].handles) == {"p1", "p2"}

    assert (
        find_duplicate_media(
            [{"handle": "unique", "path": "unique.txt", "checksum": _md5(b"u")}],
            verify=False,
        )
        == []
    )

    handle_groups = duplicate_handle_groups(verified)
    assert all(isinstance(group, list) for group in handle_groups)
    assert any(set(group) == {"h1", "h2"} for group in handle_groups)


def test_duplicate_detection_record_limit(tmp_path: Path) -> None:
    records = [
        {"handle": f"m{index}", "path": f"file{index}.txt"} for index in range(3)
    ]
    with pytest.raises(MediaSyncError, match="limit"):
        find_duplicate_media(records, verify=False, max_files=2)


def test_media_sync_plan_combines_sections(tmp_path: Path) -> None:
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.mkdir()
    target.mkdir()
    content = b"alpha"
    (source / "alpha.txt").write_bytes(content)
    (source / "alpha_copy.txt").write_bytes(content)
    records = [
        {"handle": "m1", "path": "alpha.txt", "checksum": _md5(content)},
        {"handle": "m2", "path": "alpha_copy.txt", "checksum": _md5(content)},
    ]

    plan = plan_media_sync(records, source_root=source, target_root=target)
    assert plan.dry_run is True
    assert plan.remap is not None
    assert plan.checksums
    assert plan.duplicates
    assert plan.to_dict()["operation"] == "media_sync"

    no_remap = plan_media_sync(records, source_root=source)
    assert no_remap.remap is None
    assert no_remap.checksums


# ---------------------------------------------------------------------------
# Journaled apply/undo with a fake Gramps Web API.


class _FakeMediaGramps:
    def __init__(self, media: dict[str, dict[str, Any]]) -> None:
        self.media = media
        self.requests: list[tuple[str, str, Any]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        method = request.method
        body = None
        if request.content:
            try:
                body = json.loads(request.content)
            except json.JSONDecodeError:
                body = request.content
        self.requests.append((method, path, body))
        if path in {"/api/token/", "/api/token/refresh/"}:
            return httpx.Response(200, json={"access_token": "a", "refresh_token": "r"})
        if path == "/api/transactions/history/":
            return httpx.Response(200, json=[])
        if path.startswith("/api/transactions/history/"):
            return httpx.Response(200, json={})
        if path == "/api/backups/":
            return httpx.Response(200, json=[])
        if path.startswith("/api/media/"):
            handle = path.rsplit("/", 1)[-1]
            if method == "GET":
                record = self.media.get(handle)
                if record is None:
                    return httpx.Response(404, json={"error": "missing"})
                return httpx.Response(
                    200, json=record, headers={"ETag": f'"{handle}-etag"'}
                )
            if method == "PUT":
                assert isinstance(body, dict)
                self.media[handle] = body
                return httpx.Response(200, json=[body])
        return httpx.Response(404, json={"error": f"unhandled {method} {path}"})


def _media_journal_ctx(
    tmp_path: Path,
    mock: _FakeMediaGramps,
    monkeypatch: pytest.MonkeyPatch,
) -> Any:
    monkeypatch.setenv("GRAMPS_MCP_CONFIG", str(tmp_path / "missing.env"))
    monkeypatch.setenv("GRAMPS_MCP_JOURNAL_DIR", str(tmp_path / "journal"))
    monkeypatch.setenv("GRAMPS_MCP_WRITE_JOURNAL", "true")
    monkeypatch.setenv("GRAMPS_MCP_ENABLE_WRITES", "true")
    monkeypatch.setenv("GRAMPS_MCP_WRITE_AUTO_BACKUP", "off")
    settings = Settings(
        api_url="http://gramps.test",
        username="user",
        password="pass",
        cache_ttl=0,
        review_actor="tester",
        review_dir=tmp_path / "reviews",
        diff_dir=tmp_path / "diffs",
        data_dir=tmp_path / "data",
        semantic_tree_id="tree1",
    )
    client = GrampsClient(settings, transport=httpx.MockTransport(mock.handler))
    store = WriteJournalStore(tmp_path / "journal")
    ctx = SimpleNamespace(
        request_context=SimpleNamespace(
            lifespan_context={
                "client": client,
                "settings": settings,
                "journal_store": store,
                "tree_identity": TreeIdentity(
                    api_url="http://gramps.test",
                    account_id="user",
                    tree_id="tree1",
                    tree_identity_verified=True,
                ),
                "server_config": {
                    "writes_enabled": True,
                    "admin_enabled": True,
                },
            }
        )
    )

    async def report_progress(*args: Any) -> None:
        return None

    ctx.report_progress = report_progress
    return ctx


def _media_record(
    content: bytes, *, handle: str = "m1", path: str = "a.txt"
) -> dict[str, Any]:
    return {
        "_class": "Media",
        "handle": handle,
        "gramps_id": f"M-{handle}",
        "path": path,
        "checksum": _md5(content),
        "mime": "text/plain",
    }


@pytest.mark.anyio
async def test_media_dry_run_and_missing_confirmation_make_no_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.mkdir()
    target.mkdir()
    (source / "a.txt").write_text("alpha", encoding="utf-8")
    mock = _FakeMediaGramps({"m1": _media_record(b"alpha")})
    ctx = _media_journal_ctx(tmp_path, mock, monkeypatch)
    plan = plan_media_path_remap(
        [mock.media["m1"]], source_root=source, target_root=target
    )

    dry = await apply_media_sync(ctx, plan)
    assert dry["dry_run"] is True
    assert dry["counts"]["remap"] == 1
    assert mock.requests == []

    with pytest.raises(MediaSyncError, match="confirm=true"):
        await apply_media_sync(ctx, plan, dry_run=False, confirm=False)
    assert mock.requests == []


@pytest.mark.anyio
async def test_media_apply_requires_active_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.mkdir()
    target.mkdir()
    (source / "a.txt").write_text("alpha", encoding="utf-8")
    mock = _FakeMediaGramps({"m1": _media_record(b"alpha")})
    ctx = _media_journal_ctx(tmp_path, mock, monkeypatch)
    plan = plan_media_path_remap(
        [mock.media["m1"]], source_root=source, target_root=target
    )
    monkeypatch.setenv("GRAMPS_MCP_WRITE_JOURNAL", "false")
    with pytest.raises(MediaSyncError, match="write journal"):
        await apply_media_sync(ctx, plan, dry_run=False, confirm=True)
    assert mock.requests == []
    assert mock.media["m1"]["path"] == "a.txt"


@pytest.mark.anyio
async def test_media_apply_refuses_conflicts_before_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.mkdir()
    target.mkdir()
    (source / "a.txt").write_text("alpha", encoding="utf-8")
    (source / "b.txt").write_text("beta", encoding="utf-8")
    mock = _FakeMediaGramps(
        {
            "m1": _media_record(b"alpha", handle="m1", path="a.txt"),
            "m2": {
                **_media_record(b"beta", handle="m2", path="b.txt"),
                "checksum": "0" * 32,
            },
        }
    )
    ctx = _media_journal_ctx(tmp_path, mock, monkeypatch)
    plan = plan_media_path_remap(
        [mock.media["m1"], mock.media["m2"]],
        source_root=source,
        target_root=target,
    )
    assert plan.conflicts
    with pytest.raises(MediaSyncError, match="conflict"):
        await apply_media_sync(ctx, plan, dry_run=False, confirm=True)
    assert mock.requests == []


@pytest.mark.anyio
async def test_media_apply_updates_only_record_path_and_undo_restores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.mkdir()
    target.mkdir()
    source_file = source / "a.txt"
    source_file.write_text("alpha", encoding="utf-8")
    mock = _FakeMediaGramps({"m1": _media_record(b"alpha")})
    ctx = _media_journal_ctx(tmp_path, mock, monkeypatch)
    store = ctx.request_context.lifespan_context["journal_store"]

    plan = plan_media_path_remap(
        [mock.media["m1"]],
        source_root=source,
        target_root=target,
        import_batch="media_test_batch-1",
    )
    result = await apply_media_sync(ctx, plan, dry_run=False, confirm=True)
    assert result["count"] == 1
    assert mock.media["m1"]["path"] == str(target / "a.txt")

    # Media sync updates records only; it never moves/copies/deletes files.
    assert source_file.is_file()
    assert not (target / "a.txt").exists()

    batch = store.load_batch(result["write_batch_id"])
    assert batch.status == "applied"
    assert batch.import_batch == "media_test_batch-1"
    assert batch.provenance is not None
    assert batch.provenance["format"] == "media_path_remap"
    assert batch.provenance["import_batch"] == "media_test_batch-1"
    assert batch.provenance["source_root"] == str(source)
    assert batch.provenance["target_root"] == str(target)
    assert batch.provenance["changes"] == 1
    assert batch.provenance["source_sha256"]
    assert batch.references["import_batch"] == "media_test_batch-1"
    assert any(
        event.event == "import_provenance" for event in store.read_events(batch.id)
    )

    await gramps_undo_write_batch(
        ctx, result["write_batch_id"], dry_run=False, confirm=True
    )
    assert mock.media["m1"]["path"] == "a.txt"
    assert source_file.is_file()
    assert not (target / "a.txt").exists()

    undone = store.load_batch(result["write_batch_id"])
    assert undone.status == "undone"
    assert undone.import_batch == "media_test_batch-1"
    assert undone.provenance is not None
    assert undone.provenance["format"] == "media_path_remap"


@pytest.mark.anyio
async def test_media_apply_rejects_stale_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.mkdir()
    target.mkdir()
    (source / "a.txt").write_text("alpha", encoding="utf-8")
    mock = _FakeMediaGramps({"m1": _media_record(b"alpha")})
    ctx = _media_journal_ctx(tmp_path, mock, monkeypatch)
    plan = plan_media_path_remap(
        [mock.media["m1"]], source_root=source, target_root=target
    )

    mock.media["m1"] = {**mock.media["m1"], "path": "changed-elsewhere.txt"}
    with pytest.raises(MediaSyncError, match="changed since"):
        await apply_media_sync(ctx, plan, dry_run=False, confirm=True)
    assert not any(method == "PUT" for method, _path, _body in mock.requests)
    assert mock.media["m1"]["path"] == "changed-elsewhere.txt"


@pytest.mark.anyio
async def test_media_apply_reconfines_tampered_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.mkdir()
    target.mkdir()
    (source / "a.txt").write_text("alpha", encoding="utf-8")
    mock = _FakeMediaGramps({"m1": _media_record(b"alpha")})
    ctx = _media_journal_ctx(tmp_path, mock, monkeypatch)
    plan = plan_media_path_remap(
        [mock.media["m1"]], source_root=source, target_root=target
    )

    tampered_entry = replace(plan.entries[0], new_path="/etc/passwd")
    tampered = replace(plan, entries=(tampered_entry,))
    with pytest.raises(MediaSyncError, match="escapes its root"):
        await apply_media_sync(ctx, tampered, dry_run=False, confirm=True)
    assert mock.media["m1"]["path"] == "a.txt"
    assert not any(method == "PUT" for method, _path, _body in mock.requests)


# ---------------------------------------------------------------------------
# WS9b integration in matching, quality, and merge.


def test_matching_media_identity_normalizes_checksums() -> None:
    bare = CanonicalRecord(
        key="media:1",
        object_type="media",
        data={"checksum": "ABC123", "path": "a.jpg"},
    )
    prefixed = CanonicalRecord(
        key="media:2",
        object_type="media",
        data={"checksum": "md5:abc123", "path": "b.jpg"},
    )
    assert media_identity_keys(bare) == [("checksum", "abc123")]
    assert media_identity_keys(prefixed) == [("checksum", "abc123")]
    assert _exact_key(bare) == ("checksum", "abc123")

    score, features = _generic_score(bare, prefixed)
    assert score == 1.0
    assert features["checksum"] == 1.0

    no_checksum = CanonicalRecord(
        key="media:3",
        object_type="media",
        data={"path": "Folder/A.jpg"},
    )
    assert media_identity_keys(no_checksum)[0][0] == "path"
    assert (
        media_identity_keys(
            CanonicalRecord(key="person:1", object_type="person", data={})
        )
        == []
    )


def test_quality_media_checksum_normalization_and_groups() -> None:
    normalized = _normalize_duplicate_record(
        "media", {"handle": "m", "checksum": "SHA256:ABC", "path": "a.jpg"}
    )
    assert normalized["checksum"] == "sha256:abc"

    series = _component_series(
        "media",
        "checksum",
        [{"checksum": "MD5:ABC"}, {"checksum": "abc"}, {}],
    )
    assert series == ["abc", "abc", None]

    score, evidence = _duplicate_evidence(
        "media",
        {
            "checksum": "ABC",
            "desc": "same",
            "path": "a.jpg",
            "mime": "image/jpeg",
        },
        {
            "checksum": "md5:abc",
            "desc": "same",
            "path": "b.jpg",
            "mime": "image/jpeg",
        },
    )
    assert evidence["checksum_match"] is True
    assert score >= 0.55

    groups = media_checksum_duplicate_groups(
        [
            {"handle": "m1", "path": "a.jpg", "checksum": "ABC"},
            {"handle": "m2", "path": "b.jpg", "checksum": "md5:abc"},
        ],
        verify=False,
    )
    assert any(set(group["handles"]) == {"m1", "m2"} for group in groups)


def test_merge_media_checksum_warnings_are_normalized() -> None:
    spec = MERGE_SPECS["media"]

    same_checksum = _warnings_for(
        spec,
        {},
        {"checksum": "ABC", "path": "a.jpg"},
        {"checksum": "md5:abc", "path": "b.jpg"},
    )
    assert any(
        "checksums match but the paths differ" in warning for warning in same_checksum
    )

    same_path = _warnings_for(
        spec,
        {},
        {"checksum": "ABC", "path": "same.jpg"},
        {"checksum": "def", "path": "same.jpg"},
    )
    assert any(
        "paths match but the checksums differ" in warning for warning in same_path
    )

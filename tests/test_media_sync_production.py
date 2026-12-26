"""Production tests for WS9b media synchronization (synthetic files only)."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from gramps_mcp.client import GrampsClient
from gramps_mcp.config import Settings
from gramps_mcp.media import (
    MediaPathError,
    confine_media_path,
    file_checksum,
    verify_media_checksum,
)
from gramps_mcp.media_sync import (
    MediaSyncError,
    apply_media_sync,
    find_duplicate_media,
    plan_media_path_remap,
    plan_media_sync,
    verify_media_checksums,
)
from gramps_mcp.write_journal import TreeIdentity, WriteJournalStore
from gramps_mcp.write_safety import gramps_undo_write_batch

FIXTURES = Path(__file__).parent / "fixtures" / "media_sync"


def _records() -> list[dict[str, object]]:
    return json.loads((FIXTURES / "records.json").read_text())


def test_checksum_verification_supports_gramps_md5_and_sha256() -> None:
    alpha = FIXTURES / "alpha.txt"
    md5 = hashlib.md5(alpha.read_bytes()).hexdigest()
    sha256 = hashlib.sha256(alpha.read_bytes()).hexdigest()
    assert verify_media_checksum(alpha, md5).status == "match"
    assert verify_media_checksum(alpha, f"sha256:{sha256}").status == "match"
    assert verify_media_checksum(alpha, sha256).status == "match"
    assert verify_media_checksum(alpha, "0" * 32).status == "mismatch"
    assert file_checksum(alpha).startswith("sha256:")


def test_paths_are_confined_to_roots(tmp_path: Path) -> None:
    root = tmp_path / "media"
    root.mkdir()
    (root / "ok.txt").write_text("ok", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("no", encoding="utf-8")
    assert confine_media_path(root, "ok.txt", must_exist=True).name == "ok.txt"
    with pytest.raises(MediaPathError):
        confine_media_path(root, "../outside.txt")
    with pytest.raises(MediaPathError):
        confine_media_path(root, outside)
    with pytest.raises(MediaPathError):
        confine_media_path(root, "missing.txt", must_exist=True)
    with pytest.raises(MediaPathError):
        confine_media_path("", "ok.txt")
    with pytest.raises(MediaPathError):
        confine_media_path(Path(""), "ok.txt")
    with pytest.raises(MediaPathError):
        confine_media_path(outside, "ok.txt")


def test_duplicate_detection_by_checksum_and_file_content() -> None:
    records = _records()
    groups = find_duplicate_media(records, root=FIXTURES, verify=True)
    assert groups
    checksum_group = next(group for group in groups if group.reason == "checksum")
    assert set(checksum_group.handles) == {"media_alpha", "media_alpha_copy"}
    file_groups = [group for group in groups if group.reason == "file_checksum"]
    assert any(
        set(group.handles) == {"media_alpha", "media_alpha_copy"}
        for group in file_groups
    )
    # media_beta and media_bad_checksum point at the same file, so their
    # content is also a duplicate group even though one record's stored
    # checksum is deliberately wrong.
    assert any(
        set(group.handles) == {"media_beta", "media_bad_checksum"}
        for group in file_groups
    )


def test_remap_plan_flags_checksum_conflicts_and_missing_files(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.mkdir()
    target.mkdir()
    (source / "alpha.txt").write_bytes((FIXTURES / "alpha.txt").read_bytes())
    (source / "alpha_copy.txt").write_bytes((FIXTURES / "alpha_copy.txt").read_bytes())
    (source / "beta.txt").write_bytes((FIXTURES / "beta.txt").read_bytes())
    records = _records()
    plan = plan_media_path_remap(records, source_root=source, target_root=target)
    by_handle = {entry.handle: entry for entry in plan.entries}
    assert by_handle["media_alpha"].action == "remap"
    assert by_handle["media_alpha_copy"].action == "remap"
    assert by_handle["media_beta"].action == "remap"
    assert by_handle["media_bad_checksum"].action == "conflict"
    assert plan.conflicts
    assert plan.to_dict()["counts"]["remap"] == 3


def test_media_sync_plan_combines_checksums_and_duplicates() -> None:
    plan = plan_media_sync(_records(), source_root=FIXTURES)
    assert plan.checksums
    assert plan.duplicates
    assert plan.to_dict()["operation"] == "media_sync"


@pytest.mark.anyio
async def test_apply_is_dry_run_by_default_and_refuses_conflicts(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.mkdir()
    target.mkdir()
    (source / "beta.txt").write_bytes((FIXTURES / "beta.txt").read_bytes())
    plan = plan_media_path_remap(
        [_records()[3]], source_root=source, target_root=target
    )
    result = await apply_media_sync(None, plan, dry_run=True)
    assert result["dry_run"] is True
    assert result["counts"]["conflicts"] == 1
    with pytest.raises(MediaSyncError):
        await apply_media_sync(None, plan, dry_run=False, confirm=True)
    with pytest.raises(MediaSyncError):
        await apply_media_sync(None, plan, dry_run=False, confirm=False)


def test_verify_media_checksums_reports_each_record() -> None:
    results = verify_media_checksums(_records(), root=FIXTURES)
    by_handle = {item.handle: item for item in results}
    assert by_handle["media_alpha"].status == "match"
    assert by_handle["media_bad_checksum"].status == "mismatch"


# ---------------------------------------------------------------------------
# Regression tests for the independent review blockers.


def test_root_remap_preserves_symlink_names_and_target_root(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    real = source / "real.txt"
    real.write_text("same", encoding="utf-8")
    os.symlink(real, source / "a.txt")
    os.symlink(real, source / "b.txt")
    actual_target = tmp_path / "actual_target"
    actual_target.mkdir()
    target_link = tmp_path / "target_link"
    os.symlink(actual_target, target_link)

    plan = plan_media_path_remap(
        [
            {"handle": "a", "path": "a.txt"},
            {"handle": "b", "path": "b.txt"},
        ],
        source_root=source,
        target_root=target_link,
    )
    paths = {entry.handle: entry.new_path for entry in plan.entries}
    assert paths["a"] == str(target_link / "a.txt")
    assert paths["b"] == str(target_link / "b.txt")
    assert paths["a"] != paths["b"]
    assert plan.target_root == str(target_link)


@pytest.mark.parametrize("algorithm", ["md5", "sha1", "sha256"])
def test_mismatch_reports_expected_algorithm(tmp_path: Path, algorithm: str) -> None:
    path = tmp_path / "file.txt"
    path.write_bytes(b"actual content")
    expected = hashlib.new(algorithm, b"different content").hexdigest()
    result = verify_media_checksum(path, expected)
    assert result.status == "mismatch"
    assert result.algorithm == algorithm
    assert result.actual == (
        f"{algorithm}:{hashlib.new(algorithm, b'actual content').hexdigest()}"
    )


def test_escaping_paths_are_per_record_conflicts(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    target = tmp_path / "target"
    target.mkdir()
    (source / "ok.txt").write_text("ok", encoding="utf-8")
    records = [
        {"handle": "bad", "path": "../outside.txt"},
        {"handle": "good", "path": "ok.txt"},
    ]
    plan = plan_media_path_remap(records, source_root=source, target_root=target)
    by_handle = {entry.handle: entry for entry in plan.entries}
    assert by_handle["bad"].action == "conflict"
    assert "escapes" in by_handle["bad"].reason
    assert by_handle["good"].action == "remap"
    checks = verify_media_checksums(records, root=source)
    assert checks[0].status == "error"
    assert checks[1].status == "unverified"


@pytest.mark.parametrize("checksum", ["crc32:1234", "shake_128:abcd"])
def test_unsupported_checksum_algorithms_do_not_abort(
    tmp_path: Path, checksum: str
) -> None:
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.mkdir()
    target.mkdir()
    path = source / "file.txt"
    path.write_text("content", encoding="utf-8")
    result = verify_media_checksum(path, checksum)
    assert result.status == "unsupported"
    plan = plan_media_path_remap(
        [{"handle": "m", "path": "file.txt", "checksum": checksum}],
        source_root=source,
        target_root=target,
    )
    assert plan.entries[0].action == "conflict"
    assert plan.entries[0].checksum_status == "unsupported"


@pytest.mark.parametrize("root", ["", "   ", ".", Path("")])
def test_empty_or_cwd_roots_are_rejected(tmp_path: Path, root: object) -> None:
    records = [{"handle": "m", "path": "file.txt"}]
    with pytest.raises(MediaSyncError):
        plan_media_path_remap(records, source_root=root, target_root=tmp_path)
    with pytest.raises(MediaSyncError):
        verify_media_checksums(records, root=root)
    with pytest.raises(MediaSyncError):
        find_duplicate_media(records, root=root)


class _FakeMediaGramps:
    def __init__(self, media: dict[str, Any]) -> None:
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
        if path == "/api/media/m1":
            if method == "GET":
                return httpx.Response(
                    200, json=self.media, headers={"ETag": '"m1-etag"'}
                )
            if method == "PUT":
                assert isinstance(body, dict)
                self.media = body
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
    ctx = SimpleNamespace(
        request_context=SimpleNamespace(
            lifespan_context={
                "client": client,
                "settings": settings,
                "journal_store": WriteJournalStore(tmp_path / "journal"),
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


@pytest.mark.anyio
async def test_media_apply_and_undo_round_trip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.mkdir()
    target.mkdir()
    (source / "a.txt").write_text("alpha", encoding="utf-8")
    media = {
        "_class": "Media",
        "handle": "m1",
        "gramps_id": "M1",
        "path": "a.txt",
        "checksum": hashlib.md5(b"alpha").hexdigest(),
        "mime": "text/plain",
    }
    mock = _FakeMediaGramps(media)
    ctx = _media_journal_ctx(tmp_path, mock, monkeypatch)
    plan = plan_media_path_remap([media], source_root=source, target_root=target)
    assert plan.changes
    result = await apply_media_sync(ctx, plan, dry_run=False, confirm=True)
    assert result["count"] == 1
    assert mock.media["path"] == str(target / "a.txt")
    assert result["write_batch_id"]

    await gramps_undo_write_batch(
        ctx,
        result["write_batch_id"],
        dry_run=False,
        confirm=True,
    )
    assert mock.media["path"] == "a.txt"


@pytest.mark.anyio
async def test_media_apply_rejects_stale_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.mkdir()
    target.mkdir()
    (source / "a.txt").write_text("alpha", encoding="utf-8")
    media = {
        "_class": "Media",
        "handle": "m1",
        "gramps_id": "M1",
        "path": "a.txt",
        "checksum": hashlib.md5(b"alpha").hexdigest(),
    }
    mock = _FakeMediaGramps(media)
    ctx = _media_journal_ctx(tmp_path, mock, monkeypatch)
    plan = plan_media_path_remap([media], source_root=source, target_root=target)
    mock.media = {**media, "path": "changed-elsewhere.txt"}
    with pytest.raises(MediaSyncError, match="changed since"):
        await apply_media_sync(ctx, plan, dry_run=False, confirm=True)

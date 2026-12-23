from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from gramps_mcp.diff import (
    ApplyState,
    Change,
    Conflict,
    DiffOptions,
    DiffSession,
    PlannedOperation,
    new_change_id,
    new_conflict_id,
)
from gramps_mcp.diff_store import (
    DiffStore,
    IntegrityError,
    RevisionConflictError,
    new_diff_id,
)
from gramps_mcp.review_store import ApplyAttemptError
from gramps_mcp.tree_model import CanonicalRecord, TreeSnapshot


def make_session(session_id: str | None = None, **overrides) -> DiffSession:
    now = datetime.now(timezone.utc).isoformat()
    values = {
        "id": session_id or new_diff_id(),
        "status": "open",
        "created_at": now,
        "updated_at": now,
        "created_by": "tester",
        "source": {"kind": "gedcom", "label": "test.ged"},
        "base": {"tree_id": "tree1"},
        "options": DiffOptions().to_dict(),
        "stats": {"by_action": {"add": 1}},
        "revision": 1,
    }
    values.update(overrides)
    return DiffSession(**values)


def make_change() -> Change:
    return Change(
        id=new_change_id(),
        action="add",
        object_type="person",
        incoming_key="person:I1",
        planned_handle="a" * 32,
        payload={"handle": "a" * 32, "primary_name": {"first_name": "Test"}},
        selected=True,
    )


def make_conflict(change_id: str) -> Conflict:
    return Conflict(
        id=new_conflict_id(),
        change_id=change_id,
        kind="field",
        path="primary_name",
        message="Name differs",
    )


def make_snapshot(label: str) -> TreeSnapshot:
    return TreeSnapshot(
        records={
            f"person:{label}": CanonicalRecord(
                key=f"person:{label}",
                object_type="person",
                data={"primary_name": {"first_name": label}},
            )
        },
        source_kind="gedcom",
        source_label=label,
    )


def create_session(store: DiffStore, session: DiffSession | None = None):
    session = session or make_session()
    change = make_change()
    conflict = make_conflict(change.id)
    store.create(
        session,
        changes=[change],
        conflicts=[conflict],
        incoming=make_snapshot("incoming"),
        current=make_snapshot("current"),
        source_bytes=b"0 HEAD\n0 TRLR\n",
        source_snapshot=make_snapshot("source"),
    )
    return session, change, conflict


def test_create_get_roundtrip_and_permissions(tmp_path: Path):
    store = DiffStore(tmp_path / "diffs")
    session, change, conflict = create_session(store)
    loaded = store.get(session.id)
    assert loaded is not None
    assert loaded.id == session.id
    assert loaded.integrity_ok()
    assert store.load_changes(session.id)[0].id == change.id
    assert store.load_conflicts(session.id)[0].id == conflict.id
    assert store.load_snapshot(session.id, "incoming").source_label == "incoming"
    assert store.load_snapshot(session.id, "current").source_label == "current"
    assert store.load_snapshot(session.id, "source").source_label == "source"
    assert store.read_source(session.id) == b"0 HEAD\n0 TRLR\n"
    if os.name != "nt":
        assert (tmp_path / "diffs").stat().st_mode & 0o777 == 0o700
        assert store.dir_for(session.id).stat().st_mode & 0o777 == 0o700
        for path in store.dir_for(session.id).iterdir():
            if path.is_file():
                assert path.stat().st_mode & 0o777 == 0o600


def test_manifest_detects_tampered_changes(tmp_path: Path):
    store = DiffStore(tmp_path / "diffs")
    session, _, _ = create_session(store)
    path = store.dir_for(session.id) / "changes.json.gz"
    path.write_bytes(b"tampered")
    with pytest.raises(IntegrityError):
        store.load_changes(session.id)


def test_session_integrity_detects_tampering(tmp_path: Path):
    store = DiffStore(tmp_path / "diffs")
    session, _, _ = create_session(store)
    path = store.session_path(session.id)
    payload = json.loads(path.read_text())
    payload["status"] = "applied"
    path.write_text(json.dumps(payload))
    with pytest.raises(IntegrityError):
        store.get(session.id)


def test_revision_compare_and_swap(tmp_path: Path):
    store = DiffStore(tmp_path / "diffs")
    session, _, _ = create_session(store)
    updated = store.update(
        session.id,
        lambda current: current.warnings.append("changed"),
        expected_revision=1,
    )
    assert updated.revision == 2
    with pytest.raises(RevisionConflictError):
        store.update(
            session.id,
            lambda current: current.warnings.append("stale"),
            expected_revision=1,
        )


def test_apply_attempt_compare_and_swap(tmp_path: Path):
    store = DiffStore(tmp_path / "diffs")
    session = make_session(
        status="applying",
        apply=ApplyState(
            attempt_id="att_1234567890abcdef",
            started_at=datetime.now(timezone.utc).isoformat(),
            started_by="tester",
            plan_hash="sha256:abc",
        ),
    )
    create_session(store, session)
    updated = store.update(
        session.id,
        lambda current: setattr(current, "warnings", ["ok"]),
        expected_attempt_id="att_1234567890abcdef",
        bump_revision=False,
    )
    assert updated.warnings == ["ok"]
    with pytest.raises(ApplyAttemptError):
        store.update(
            session.id,
            lambda current: None,
            expected_attempt_id="att_wrong",
            bump_revision=False,
        )


def test_stale_apply_recovery_with_and_without_post_started(tmp_path: Path):
    store = DiffStore(tmp_path / "diffs")
    past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    for post_started, expected in (
        (True, "needs_reconciliation"),
        (False, "failed"),
    ):
        session = make_session(
            status="applying",
            apply=ApplyState(
                attempt_id="att_1234567890abcdef",
                started_at=past,
                started_by="tester",
                lease_expires_at=past,
                plan_hash="sha256:abc",
                post_started=post_started,
            ),
        )
        create_session(store, session)
        recovered = store.get(session.id)
        assert recovered is not None
        assert recovered.status == expected


def test_heartbeat_extends_lease_and_rejects_wrong_attempt(tmp_path: Path):
    store = DiffStore(tmp_path / "diffs")
    old = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    session = make_session(
        status="applying",
        apply=ApplyState(
            attempt_id="att_1234567890abcdef",
            started_at=old,
            started_by="tester",
            lease_expires_at=old,
            plan_hash="sha256:abc",
        ),
    )
    create_session(store, session)
    assert store.heartbeat(session.id, "att_1234567890abcdef") is True
    refreshed = store.get(session.id)
    assert refreshed is not None
    assert refreshed.apply is not None
    assert refreshed.apply.lease_expires_at is not None
    assert refreshed.apply.lease_expires_at > old
    assert store.heartbeat(session.id, "att_wrong") is False


def test_delete_protection_and_force(tmp_path: Path):
    store = DiffStore(tmp_path / "diffs")
    session = make_session(status="applied")
    create_session(store, session)
    with pytest.raises(ValueError, match="undo"):
        store.delete(session.id)
    store.delete(session.id, force=True)
    assert store.get(session.id) is None


def test_list_all_skips_corrupt_sessions(tmp_path: Path):
    store = DiffStore(tmp_path / "diffs")
    good, _, _ = create_session(store)
    bad = make_session()
    create_session(store, bad)
    store.session_path(bad.id).write_text("{}")
    sessions, skipped = store.list_all()
    assert [session.id for session in sessions] == [good.id]
    assert bad.id in skipped


def test_cleanup_preserves_applied_sessions(tmp_path: Path, monkeypatch):
    store = DiffStore(tmp_path / "diffs")
    old = (datetime.now(timezone.utc) - timedelta(days=90)).isoformat()
    monkeypatch.setattr("gramps_mcp.diff_store._now", lambda: old)
    applied, _, _ = create_session(store, make_session(status="applied"))
    discarded, _, _ = create_session(store, make_session(status="discarded"))
    monkeypatch.undo()
    removed = store.cleanup(retention_days=30)
    assert discarded.id in removed
    assert applied.id not in removed
    assert store.get(applied.id) is not None
    assert store.get(discarded.id) is None


def test_oversized_changes_are_rejected(tmp_path: Path, monkeypatch):
    store = DiffStore(tmp_path / "diffs")
    monkeypatch.setattr("gramps_mcp.diff_store.MAX_CHANGES_BYTES", 10)
    session = make_session()
    with pytest.raises(ValueError, match="size limit"):
        store.create(
            session,
            changes=[make_change()],
            incoming=make_snapshot("in"),
            current=make_snapshot("cur"),
        )


def test_symlink_changes_are_not_followed(tmp_path: Path):
    if os.name == "nt":
        pytest.skip("symlink semantics differ on Windows")
    store = DiffStore(tmp_path / "diffs")
    session, _, _ = create_session(store)
    outside = tmp_path / "outside.json"
    outside.write_text("[]")
    path = store.dir_for(session.id) / "changes.json.gz"
    path.unlink()
    path.symlink_to(outside)
    with pytest.raises(OSError):
        store.load_changes(session.id)

def test_apply_state_lives_outside_session_metadata(tmp_path: Path):
    store = DiffStore(tmp_path / "diffs")
    blob = "x" * 2_000_000
    session = make_session(
        apply=ApplyState(
            attempt_id="att_1234567890abcdef",
            started_at=datetime.now(timezone.utc).isoformat(),
            started_by="tester",
            plan_hash="sha256:abc",
            operations=[
                PlannedOperation(
                    order=1,
                    op="update",
                    object_type="person",
                    handle="p1",
                    before={"blob": blob},
                    after={"blob": blob},
                )
            ],
        )
    )
    create_session(store, session)
    payload = json.loads(store.session_path(session.id).read_text())
    assert payload.get("apply") is None
    assert (store.dir_for(session.id) / "apply.json").is_file()
    loaded = store.get(session.id)
    assert loaded is not None
    assert loaded.integrity_ok()
    assert loaded.apply is not None
    assert loaded.apply.operations[0].before == {"blob": blob}


def test_missing_required_data_files_are_manifest_errors(tmp_path: Path):
    store = DiffStore(tmp_path / "diffs")
    session, _, _ = create_session(store)
    (store.dir_for(session.id) / "changes.json.gz").unlink()
    with pytest.raises(IntegrityError, match="missing"):
        store.load_changes(session.id)

    other, _, _ = create_session(store)
    (store.dir_for(other.id) / "incoming.json.gz").unlink()
    with pytest.raises(IntegrityError, match="missing"):
        store.load_snapshot(other.id, "incoming")


def test_optional_source_files_may_be_absent(tmp_path: Path):
    store = DiffStore(tmp_path / "diffs")
    session = make_session()
    store.create(
        session,
        changes=[make_change()],
        incoming=make_snapshot("in"),
        current=make_snapshot("cur"),
    )
    assert store.load_snapshot(session.id, "source") is None
    assert store.read_source(session.id) is None


def test_session_hash_covers_updated_at(tmp_path: Path):
    store = DiffStore(tmp_path / "diffs")
    session, _, _ = create_session(store)
    loaded = store.get(session.id)
    assert loaded is not None
    assert loaded.integrity_ok()
    loaded.updated_at = "2000-01-01T00:00:00+00:00"
    assert not loaded.integrity_ok()


def test_read_retry_recovers_transient_manifest_mismatch(
    tmp_path: Path, monkeypatch
):
    store = DiffStore(tmp_path / "diffs")
    session, change, _ = create_session(store)
    original = store._verify_manifest_file
    calls = {"count": 0}

    def flaky(session_arg, filename, data):
        calls["count"] += 1
        if calls["count"] == 1:
            raise IntegrityError("transient mismatch")
        return original(session_arg, filename, data)

    monkeypatch.setattr(store, "_verify_manifest_file", flaky)
    assert store.load_changes(session.id)[0].id == change.id
    assert calls["count"] >= 2


def test_delete_and_cleanup_protect_live_and_failed_sessions(tmp_path: Path):
    store = DiffStore(tmp_path / "diffs")
    for status in ("applying", "undoing", "failed"):
        session = make_session(status=status)
        create_session(store, session)
        with pytest.raises(ValueError, match="undo"):
            store.delete(session.id)
        store.delete(session.id, force=True)

    post_started = make_session(
        status="open",
        apply=ApplyState(
            attempt_id="att_1234567890abcdef",
            started_at=datetime.now(timezone.utc).isoformat(),
            started_by="tester",
            plan_hash="sha256:abc",
            post_started=True,
        ),
    )
    create_session(store, post_started)
    with pytest.raises(ValueError, match="undo"):
        store.delete(post_started.id)

    old = (datetime.now(timezone.utc) - timedelta(days=90)).isoformat()
    with store._locked(post_started.id):
        aged = store._read_session_unlocked(post_started.id)
        aged.updated_at = old
        store._write_session_unlocked(aged)
    removed = store.cleanup(retention_days=30)
    assert post_started.id not in removed
    assert store.get(post_started.id) is not None


def test_aux_state_two_phase_commit_survives_session_write_failure(
    tmp_path: Path, monkeypatch
):
    store = DiffStore(tmp_path / "diffs")
    session = make_session(
        apply=ApplyState(
            attempt_id="att_old",
            started_at=datetime.now(timezone.utc).isoformat(),
            started_by="tester",
            plan_hash="sha256:abc",
            operations=[
                PlannedOperation(
                    order=1,
                    op="update",
                    object_type="person",
                    handle="p1",
                    before={"version": "old"},
                )
            ],
        )
    )
    create_session(store, session)
    loaded = store.get(session.id)
    assert loaded is not None and loaded.apply is not None
    state_b = loaded.apply.model_copy(deep=True)
    state_b.attempt_id = "att_new"
    state_b.operations[0].after = {"version": "new"}
    loaded.apply = state_b

    original = store._atomic_write

    def fail_session(path, data):
        if path.name == "session.json":
            raise OSError("simulated crash")
        return original(path, data)

    monkeypatch.setattr(store, "_atomic_write", fail_session)
    with pytest.raises(OSError, match="simulated crash"):
        store._write_session_unlocked(loaded)
    monkeypatch.undo()

    # The old session and its old auxiliary generation remain authoritative.
    recovered = store.get(session.id)
    assert recovered is not None
    assert recovered.apply is not None
    assert recovered.apply.attempt_id == "att_old"

    # Retrying the same in-memory state completes the two-phase commit.
    store._write_session_unlocked(loaded)
    final = store.get(session.id)
    assert final is not None
    assert final.apply is not None
    assert final.apply.attempt_id == "att_new"
    assert final.apply.operations[0].after == {"version": "new"}
    assert not (store.dir_for(session.id) / "apply.json.pending").exists()


def test_aux_state_pending_generation_is_recovered(tmp_path: Path):
    from gramps_mcp.diff_store import _json_bytes, _sha256

    store = DiffStore(tmp_path / "diffs")
    session = make_session(
        apply=ApplyState(
            attempt_id="att_old",
            started_at=datetime.now(timezone.utc).isoformat(),
            started_by="tester",
            plan_hash="sha256:abc",
        )
    )
    create_session(store, session)
    loaded = store.get(session.id)
    assert loaded is not None and loaded.apply is not None

    state_b = loaded.apply.model_copy(deep=True)
    state_b.attempt_id = "att_new"
    encoded = _json_bytes(state_b.model_dump(mode="json"), indent=2)
    digest = _sha256(encoded)
    pending = store.dir_for(session.id) / "apply.json.pending"
    pending.write_bytes(encoded)

    # Simulate a crash after the new session manifest was committed but
    # before the pending generation was promoted.
    loaded.apply = state_b
    loaded.manifest["apply.json"] = digest
    loaded.content_hash = loaded.compute_hash()
    payload = loaded.model_dump(mode="json")
    payload["apply"] = None
    store.session_path(session.id).write_text(
        json.dumps(payload, sort_keys=True, indent=2)
    )

    recovered = store.get(session.id)
    assert recovered is not None
    assert recovered.apply is not None
    assert recovered.apply.attempt_id == "att_new"
    assert not pending.exists()
    assert (store.dir_for(session.id) / "apply.json").is_file()


def _fail_session_writes(monkeypatch, store):
    original = store._atomic_write

    def fail(path, data):
        if path.name == "session.json":
            raise OSError("simulated crash")
        return original(path, data)

    monkeypatch.setattr(store, "_atomic_write", fail)


def test_save_changes_two_phase_commit_recovers(tmp_path: Path, monkeypatch):
    store = DiffStore(tmp_path / "diffs")
    session, original_change, _ = create_session(store)
    replacement = make_change()
    with monkeypatch.context() as context:
        _fail_session_writes(context, store)
        with pytest.raises(OSError, match="simulated crash"):
            store.save_changes(session.id, [replacement])
    assert store.load_changes(session.id)[0].id == original_change.id

    store.save_changes(session.id, [replacement])
    assert store.load_changes(session.id)[0].id == replacement.id
    assert not (store.dir_for(session.id) / "changes.json.gz.pending").exists()


def test_save_working_two_phase_commit_recovers(tmp_path: Path, monkeypatch):
    store = DiffStore(tmp_path / "diffs")
    session, original_change, _ = create_session(store)
    replacement = make_change()
    with monkeypatch.context() as context:
        _fail_session_writes(context, store)
        with pytest.raises(OSError, match="simulated crash"):
            store.save_working(session.id, [replacement], [])
    assert store.load_changes(session.id)[0].id == original_change.id

    store.save_working(session.id, [replacement], [])
    assert store.load_changes(session.id)[0].id == replacement.id


def test_save_snapshot_two_phase_commit_recovers(tmp_path: Path, monkeypatch):
    store = DiffStore(tmp_path / "diffs")
    session, _, _ = create_session(store)
    with monkeypatch.context() as context:
        _fail_session_writes(context, store)
        with pytest.raises(OSError, match="simulated crash"):
            store.save_snapshot(session.id, "incoming", make_snapshot("new"))
    loaded = store.load_snapshot(session.id, "incoming")
    assert loaded is not None
    assert loaded.source_label == "incoming"

    store.save_snapshot(session.id, "incoming", make_snapshot("new"))
    loaded = store.load_snapshot(session.id, "incoming")
    assert loaded is not None
    assert loaded.source_label == "new"


def test_append_journal_two_phase_commit_recovers(tmp_path: Path, monkeypatch):
    from gramps_mcp.diff_store import MAX_JOURNAL_BYTES

    store = DiffStore(tmp_path / "diffs")
    session, _, _ = create_session(store)
    with monkeypatch.context() as context:
        _fail_session_writes(context, store)
        with pytest.raises(OSError, match="simulated crash"):
            store.append_journal(session.id, {"event": "failed"})

    def read_journal():
        _, raw = store._read_data_file(
            session.id,
            "journal.json",
            max_bytes=MAX_JOURNAL_BYTES,
            required=True,
        )
        assert raw is not None
        return json.loads(raw.decode("utf-8"))

    assert read_journal() == []
    store.append_journal(session.id, {"event": "committed"})
    assert read_journal() == [{"event": "committed"}]


def test_create_two_phase_commit_recovers(tmp_path: Path, monkeypatch):
    store = DiffStore(tmp_path / "diffs")
    session = make_session()
    with monkeypatch.context() as context:
        _fail_session_writes(context, store)
        with pytest.raises(OSError, match="simulated crash"):
            create_session(store, session)
    assert not store.dir_for(session.id).exists()

    # Simulate a crash that left staged files but no session commit.
    directory = store.dir_for(session.id)
    directory.mkdir(parents=True)
    (directory / "changes.json.gz.pending").write_bytes(b"orphan")
    create_session(store, session)
    assert store.get(session.id) is not None
    assert store.load_changes(session.id)


def test_data_file_pending_generation_recovers_after_commit(
    tmp_path: Path, monkeypatch
):
    store = DiffStore(tmp_path / "diffs")
    session, original_change, _ = create_session(store)
    replacement = make_change()
    real_replace = os.replace

    def fail_promotion(src, dst):
        if str(src).endswith("changes.json.gz.pending") and str(
            dst
        ).endswith("changes.json.gz"):
            raise OSError("simulated crash before promotion")
        return real_replace(src, dst)

    monkeypatch.setattr("gramps_mcp.diff_store.os.replace", fail_promotion)
    store.save_changes(session.id, [replacement])
    monkeypatch.undo()

    # The session manifest was committed, so the pending generation is
    # authoritative and must be recovered on read.
    assert store.load_changes(session.id)[0].id == replacement.id
    assert not (store.dir_for(session.id) / "changes.json.gz.pending").exists()


def test_cleanup_removes_old_sessionless_directories(tmp_path: Path):
    store = DiffStore(tmp_path / "diffs")
    store.ensure_dir()
    old_orphan = store.dir_for(new_diff_id())
    old_orphan.mkdir()
    (old_orphan / "changes.json.gz.pending").write_bytes(b"staged")
    old = datetime.now(timezone.utc) - timedelta(days=90)
    os.utime(old_orphan, (old.timestamp(), old.timestamp()))

    recent_orphan = store.dir_for(new_diff_id())
    recent_orphan.mkdir()
    (recent_orphan / "changes.json.gz.pending").write_bytes(b"staged")

    removed = store.cleanup(retention_days=30)
    assert old_orphan.name in removed
    assert not old_orphan.exists()
    # Recent crashes may still be retried/recovered; keep them.
    assert recent_orphan.exists()

from __future__ import annotations

import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path

import pytest

from gramps_mcp.write_journal import (
    BATCH_ID_RE,
    AffectedRecord,
    IdempotencyConflictError,
    IntegrityError,
    JournalFullError,
    JournalOperation,
    PreflightCheck,
    ProtectedBatchError,
    UndoState,
    UndoStep,
    WriteBatch,
    WriteJournalStore,
    canonical_json,
    idempotency_key_hash,
    new_attempt_id,
    new_batch_id,
    record_fingerprint,
    sha256_bytes,
    utcnow,
    validate_idempotency_key,
)


def make_batch(**overrides) -> WriteBatch:
    values = {
        "id": new_batch_id(),
        "tool": "gramps_create_note",
        "origin": "direct",
        "actor": "tester",
    }
    values.update(overrides)
    return WriteBatch(**values)


def append_operation(
    store: WriteJournalStore,
    batch_id: str,
    order: int,
    *,
    status: str = "pending",
    op: str = "create",
) -> None:
    operation = JournalOperation(
        order=order,
        op=op,
        object_type="note",
        planned_handle=f"handle{order}",
        status=status,  # type: ignore[arg-type]
    )
    store.append_event(
        batch_id,
        "operation_intent",
        operation_order=order,
        payload={
            "operation": operation.model_dump(mode="json"),
            "batch": {"status": "applying"},
        },
    )


def set_status(
    store: WriteJournalStore, batch_id: str, status: str
) -> None:
    store.append_event(
        batch_id,
        "test_status",
        payload={"batch": {"status": status}},
    )


def test_ids_and_idempotency_key_validation():
    assert BATCH_ID_RE.fullmatch(new_batch_id())
    assert validate_idempotency_key("a" * 128) == "a" * 128
    for bad in ("", "a" * 129, "bad\nkey", "bad\x00key"):
        with pytest.raises(ValueError):
            validate_idempotency_key(bad)
    first = idempotency_key_hash("gramps_create_note", "same")
    assert first == idempotency_key_hash("gramps_create_note", "same")
    assert first != idempotency_key_hash("gramps_update_note", "same")
    assert first.startswith("sha256:")


def test_store_permissions_and_roundtrip(tmp_path: Path):
    root = tmp_path / "journal"
    store = WriteJournalStore(root)
    batch = store.create_batch(make_batch())
    loaded = store.load_batch(batch.id)
    assert loaded.id == batch.id
    assert loaded.status == "prepared"
    assert loaded.integrity_ok()
    assert loaded.last_event_seq == 1

    before = store.write_snapshot(
        batch.id,
        1,
        "before",
        {"_class": "Note", "handle": "n1", "text": {"string": "old"}},
        etag='"etag-1"',
    )
    after = store.write_snapshot(
        batch.id,
        1,
        "after",
        {"_class": "Note", "handle": "n1", "text": {"string": "new"}},
        etag='"etag-2"',
    )
    assert before["ref"] == "snapshots/op-0001-before.json.gz"
    assert after["ref"] == "snapshots/op-0001-after.json.gz"
    assert store.read_snapshot(batch.id, before["ref"])["record"]["text"] == {
        "string": "old"
    }
    assert store.read_snapshot_record(batch.id, after["ref"]) == {
        "_class": "Note",
        "handle": "n1",
        "text": {"string": "new"},
    }

    result_ref = store.write_result(
        batch.id, {"operation": "created", "handle": "n1"}
    )
    assert store.read_result(batch.id, result_ref) == {
        "operation": "created",
        "handle": "n1",
    }

    if os.name != "nt":
        assert root.stat().st_mode & 0o777 == 0o700
        assert store.dir_for(batch.id).stat().st_mode & 0o777 == 0o700
        for path in store.dir_for(batch.id).iterdir():
            if path.is_file():
                assert path.stat().st_mode & 0o777 == 0o600
        snapshots = store.snapshots_dir(batch.id)
        assert snapshots.stat().st_mode & 0o777 == 0o700
        for path in snapshots.iterdir():
            assert path.stat().st_mode & 0o777 == 0o600


def test_symlink_rejection_and_listing_skips_symlinks(tmp_path: Path):
    root = tmp_path / "journal"
    store = WriteJournalStore(root)
    batch = store.create_batch(make_batch())
    outside = tmp_path / "outside.json"
    outside.write_text('{"secret": true}', encoding="utf-8")

    batch_path = store.batch_path(batch.id)
    batch_path.unlink()
    os.symlink(outside, batch_path)
    with pytest.raises(IntegrityError):
        store.load_batch(batch.id)

    # A symlinked batch directory is skipped by list/cleanup rather than
    # followed.
    other = store.create_batch(make_batch())
    link = root / new_batch_id()
    os.symlink(store.dir_for(other.id), link, target_is_directory=True)
    listed, skipped = store.list_batches()
    assert {item.id for item in listed} == {other.id}
    assert [item["id"] for item in skipped] == [batch.id]
    assert store.cleanup_retention() == []
    assert link.is_symlink()
    link.unlink()


def test_event_hash_chain_wal_replay_and_torn_tail(tmp_path: Path):
    store = WriteJournalStore(tmp_path / "journal")
    batch = store.create_batch(make_batch())
    original = store.batch_path(batch.id).read_bytes()

    append_operation(store, batch.id, 1, status="pending")
    append_operation(store, batch.id, 2, status="pending")
    events = store.read_events(batch.id)
    assert [event.seq for event in events] == [1, 2, 3]
    assert all(event.integrity_ok() for event in events)
    assert events[1].prev_hash == events[0].event_hash
    assert events[2].prev_hash == events[1].event_hash

    # Simulate a crash after events were fsynced but before batch.json was
    # replaced: the next read replays the delta.
    store.batch_path(batch.id).write_bytes(original)
    replayed = store.load_batch(batch.id)
    assert replayed.last_event_seq == 3
    assert [operation.order for operation in replayed.operations] == [1, 2]

    # A missing batch.json is rebuilt from a valid event log.
    store.batch_path(batch.id).unlink()
    rebuilt = store.load_batch(batch.id)
    assert rebuilt.last_event_seq == 3
    assert [operation.order for operation in rebuilt.operations] == [1, 2]
    assert rebuilt.integrity_ok()

    # A torn, uncommitted final line is ignored.
    with store.events_path(batch.id).open("ab") as handle:
        handle.write(b'{"seq": 4, "partial":')
    assert store.load_batch(batch.id).last_event_seq == 3


def test_corrupt_event_and_tampered_batch_are_rejected(tmp_path: Path):
    store = WriteJournalStore(tmp_path / "journal")
    batch = store.create_batch(make_batch())
    append_operation(store, batch.id, 1)

    events_path = store.events_path(batch.id)
    lines = events_path.read_text(encoding="utf-8").splitlines()
    tampered = json.loads(lines[-1])
    tampered["event"] = "operation_applied"
    lines[-1] = json.dumps(tampered, sort_keys=True, separators=(",", ":"))
    events_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    with pytest.raises(IntegrityError):
        store.load_batch(batch.id)

    # Restore the event log, then tamper only with batch.json.  A present
    # but invalid batch file must not be silently rebuilt.
    store2 = WriteJournalStore(tmp_path / "journal2")
    batch2 = store2.create_batch(make_batch())
    append_operation(store2, batch2.id, 1)
    payload = json.loads(store2.batch_path(batch2.id).read_text(encoding="utf-8"))
    payload["status"] = "applied"
    store2.batch_path(batch2.id).write_text(
        json.dumps(payload), encoding="utf-8"
    )
    with pytest.raises(IntegrityError):
        store2.load_batch(batch2.id)
    store2.batch_path(batch2.id).unlink()
    assert store2.load_batch(batch2.id).last_event_seq == 2


def test_idempotency_claim_race_scoping_and_conflict(tmp_path: Path):
    store = WriteJournalStore(tmp_path / "journal")
    batch = store.create_batch(make_batch())

    def claim(request_hash: str) -> tuple[str, bool]:
        record, created = store.claim_idempotency(
            "gramps_create_note", "shared-key", request_hash, batch.id
        )
        return record.batch_id, created

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(claim, ["same-request"] * 8))
    assert sum(1 for _batch_id, created in results if created) == 1
    assert {batch_id for batch_id, _created in results} == {batch.id}

    with pytest.raises(IdempotencyConflictError):
        store.claim_idempotency(
            "gramps_create_note", "shared-key", "different", batch.id
        )
    # Tool scoping: the same raw key under another tool is independent.
    _record, created = store.claim_idempotency(
        "gramps_update_note", "shared-key", "same-request", batch.id
    )
    assert created is True


def test_idempotency_ttl_cleanup_and_protected_keys(tmp_path: Path):
    store = WriteJournalStore(tmp_path / "journal", idempotency_days=7)
    terminal = store.create_batch(make_batch())
    set_status(store, terminal.id, "applied")
    record, created = store.claim_idempotency(
        "gramps_create_note",
        "expired",
        "request-a",
        terminal.id,
        ttl_days=-1,
    )
    assert created is True
    assert record.expires_at < utcnow().isoformat()

    # Expired + terminal: a new batch may take the key.
    replacement = store.create_batch(make_batch())
    set_status(store, replacement.id, "applied")
    record, created = store.claim_idempotency(
        "gramps_create_note",
        "expired",
        "request-b",
        replacement.id,
        ttl_days=1,
    )
    assert created is True
    assert record.batch_id == replacement.id

    protected = store.create_batch(make_batch())
    set_status(store, protected.id, "needs_reconciliation")
    _record, created = store.claim_idempotency(
        "gramps_create_note",
        "protected",
        "request-c",
        protected.id,
        ttl_days=-1,
    )
    assert created is True
    _record, created = store.claim_idempotency(
        "gramps_create_note",
        "protected",
        "request-c",
        protected.id,
        ttl_days=-1,
    )
    assert created is False

    removed = store.cleanup_idempotency(
        now=utcnow() + timedelta(days=2)
    )
    assert replacement.id in removed
    assert protected.id not in removed
    assert store.get_idempotency("gramps_create_note", "protected") is not None


def test_snapshot_metadata_mode_and_size_limits(tmp_path: Path):
    store = WriteJournalStore(
        tmp_path / "journal", snapshot_mode="metadata"
    )
    batch = store.create_batch(make_batch())
    snapshot = store.write_snapshot(
        batch.id,
        1,
        "before",
        {"_class": "Note", "handle": "n1", "text": {"string": "secret"}},
        etag='"e1"',
    )
    payload = store.read_snapshot(batch.id, snapshot["ref"])
    assert payload["mode"] == "metadata"
    assert "record" not in payload
    assert payload["fingerprint"] == record_fingerprint(
        {"_class": "Note", "handle": "n1", "text": {"string": "secret"}}
    )
    assert store.read_snapshot_record(batch.id, snapshot["ref"]) is None

    tiny = WriteJournalStore(
        tmp_path / "tiny", max_snapshot_bytes=1024, max_result_bytes=64
    )
    tiny_batch = tiny.create_batch(make_batch())
    with pytest.raises(JournalFullError):
        tiny.write_snapshot(
            tiny_batch.id,
            1,
            "before",
            {"_class": "Note", "handle": "n1", "blob": "x" * 5000},
        )
    with pytest.raises(JournalFullError):
        tiny.write_result(tiny_batch.id, {"blob": "x" * 5000})


def test_retention_removes_only_terminal_batches(tmp_path: Path):
    store = WriteJournalStore(tmp_path / "journal", retention_days=0)
    statuses = [
        "applied",
        "failed",
        "undone",
        "abandoned",
        "prepared",
        "applying",
        "partial",
        "needs_reconciliation",
        "undoing",
        "undo_partial",
    ]
    batches = {}
    for status in statuses:
        batch = store.create_batch(make_batch())
        if status != "prepared":
            set_status(store, batch.id, status)
        batches[status] = batch.id

    removed = set(
        store.cleanup_retention(now=utcnow() + timedelta(seconds=2))
    )
    assert removed == {
        batches["applied"],
        batches["failed"],
        batches["undone"],
        batches["abandoned"],
    }
    remaining, _skipped = store.list_batches(limit=100)
    assert {batch.id for batch in remaining} == {
        batches["prepared"],
        batches["applying"],
        batches["partial"],
        batches["needs_reconciliation"],
        batches["undoing"],
        batches["undo_partial"],
    }


def test_attempt_cas_heartbeat_and_stale_recovery(tmp_path: Path):
    store = WriteJournalStore(tmp_path / "journal")
    batch = store.create_batch(make_batch())
    first = new_attempt_id()
    second = new_attempt_id()
    future = (utcnow() + timedelta(minutes=5)).isoformat()

    claimed = store.claim_attempt(batch.id, first, future)
    assert claimed.attempt_id == first
    with pytest.raises(Exception):
        store.claim_attempt(
            batch.id, second, future, expected_attempt_id="att_wrong"
        )
    with pytest.raises(Exception):
        store.heartbeat(batch.id, second, future)

    # A live lease blocks another writer unless forced.
    with pytest.raises(Exception):
        store.claim_attempt(batch.id, second, future)
    claimed = store.claim_attempt(
        batch.id, second, future, expected_attempt_id=first, force=True
    )
    assert claimed.attempt_id == second
    assert store.heartbeat(batch.id, second, future).attempt_id == second

    # Stale recovery before post_started is a safe failure.
    safe = store.create_batch(make_batch())
    past = (utcnow() - timedelta(minutes=1)).isoformat()
    store.claim_attempt(safe.id, new_attempt_id(), past)
    append_operation(store, safe.id, 1, status="pending")
    recovered, changed = store.recover_stale(safe.id)
    assert changed is True
    assert recovered.status == "failed"

    # Stale recovery after post_started requires reconciliation.
    ambiguous = store.create_batch(make_batch())
    store.claim_attempt(ambiguous.id, new_attempt_id(), past)
    operation = JournalOperation(
        order=1,
        op="create",
        object_type="note",
        planned_handle="n1",
        status="post_started",
        post_started=True,
    )
    store.append_event(
        ambiguous.id,
        "operation_post_started",
        operation_order=1,
        payload={"operation": operation.model_dump(mode="json")},
    )
    recovered, changed = store.recover_stale(ambiguous.id)
    assert changed is True
    assert recovered.status == "needs_reconciliation"

    # A stale batch whose operation is known to have applied is finalized
    # as applied, not failed.
    applied = store.create_batch(make_batch())
    store.claim_attempt(applied.id, new_attempt_id(), past)
    operation = JournalOperation(
        order=1,
        op="create",
        object_type="note",
        planned_handle="n1",
        status="applied",
        post_started=True,
    )
    store.append_event(
        applied.id,
        "operation_applied",
        operation_order=1,
        payload={"operation": operation.model_dump(mode="json")},
    )
    recovered, changed = store.recover_stale(applied.id)
    assert changed is True
    assert recovered.status == "applied"


def test_batch_count_operation_limit_and_delete_protection(tmp_path: Path):
    store = WriteJournalStore(
        tmp_path / "journal", max_batches=1, max_operations=1
    )
    first = store.create_batch(make_batch())
    with pytest.raises(JournalFullError):
        store.create_batch(make_batch())

    append_operation(store, first.id, 1)
    with pytest.raises(JournalFullError):
        append_operation(store, first.id, 2)
    # The rejected event was not committed.
    assert store.load_batch(first.id).last_event_seq == 2

    set_status(store, first.id, "applying")
    with pytest.raises(ProtectedBatchError):
        store.delete_batch(first.id)
    assert store.delete_batch(first.id, force=True) is True
    assert store.delete_batch(first.id) is False


def test_read_view_redacts_requests_and_references(tmp_path: Path):
    store = WriteJournalStore(tmp_path / "journal")
    batch = store.create_batch(
        make_batch(references={"proposal_id": "prop_1", "plan": {"secret": 1}})
    )
    operation = JournalOperation(
        order=1,
        op="create",
        object_type="note",
        planned_handle="n1",
        request={
            "object": {"_class": "Note", "text": {"string": "secret"}},
            "handle": "n1",
        },
    )
    store.append_event(
        batch.id,
        "operation_intent",
        operation_order=1,
        payload={
            "operation": operation.model_dump(mode="json"),
            "affected_list": [
                AffectedRecord(
                    object_type="note", handle="n1", role="created"
                ).model_dump(mode="json")
            ],
            "preflight_list": [
                PreflightCheck(target="n1", ok=True).model_dump(mode="json")
            ],
        },
    )
    loaded = store.load_batch(batch.id)
    view = store.read_view(loaded)
    operation_view = view["operations"][0]
    assert "request" not in operation_view
    assert operation_view["request_summary"]["object"] == "<redacted>"
    assert operation_view["request_summary"]["handle"] == "n1"
    assert view["references"]["plan"] == "<redacted>"
    assert view["references"]["proposal_id"] == "prop_1"
    assert view["affected"][0]["handle"] == "n1"
    assert view["preflight"][0]["target"] == "n1"

    full = store.read_view(loaded, include_request=True)
    assert full["operations"][0]["request"]["object"]["text"]["string"] == "secret"


def test_expired_claim_race_has_one_winner_and_stale_release_is_safe(
    tmp_path: Path,
):
    store = WriteJournalStore(tmp_path / "journal")
    terminal = store.create_batch(make_batch())
    set_status(store, terminal.id, "applied")
    _old, created = store.claim_idempotency(
        "gramps_create_note",
        "race",
        "old-request",
        terminal.id,
        ttl_days=-1,
    )
    assert created is True

    contenders = [store.create_batch(make_batch()) for _ in range(8)]

    def claim(batch_id: str) -> tuple[str, bool]:
        record, created = store.claim_idempotency(
            "gramps_create_note",
            "race",
            "new-request",
            batch_id,
            ttl_days=1,
        )
        return record.batch_id, created

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(claim, [item.id for item in contenders]))
    assert sum(1 for _batch_id, created in results if created) == 1
    winners = {batch_id for batch_id, _created in results}
    assert len(winners) == 1
    winner = winners.pop()
    assert winner in {item.id for item in contenders}

    # A caller that observed the expired record must not delete the fresh
    # claim that replaced it.
    assert (
        store.release_idempotency(
            "gramps_create_note",
            "race",
            terminal.id,
            request_hash="old-request",
        )
        is False
    )
    current = store.get_idempotency("gramps_create_note", "race")
    assert current is not None
    assert current.batch_id == winner

    assert (
        store.release_idempotency(
            "gramps_create_note",
            "race",
            winner,
            request_hash="new-request",
        )
        is True
    )
    assert store.get_idempotency("gramps_create_note", "race") is None


def test_zero_length_claim_is_crash_debris_and_is_removed(tmp_path: Path):
    store = WriteJournalStore(tmp_path / "journal")
    path = store.idempotency_path("gramps_create_note", "poisoned")
    path.write_bytes(b"")

    assert store.get_idempotency("gramps_create_note", "poisoned") is None
    assert not path.exists()

    batch = store.create_batch(make_batch())
    _record, created = store.claim_idempotency(
        "gramps_create_note", "poisoned", "request", batch.id
    )
    assert created is True
    assert store.get_idempotency("gramps_create_note", "poisoned") is not None


def test_create_batch_appends_genesis_before_materializing_batch(
    tmp_path: Path, monkeypatch
):
    store = WriteJournalStore(tmp_path / "journal")
    batch = make_batch()
    events_path = store.events_path(batch.id)
    batch_path = store.batch_path(batch.id)
    original = store._append_bytes
    observed: dict[str, bool] = {}

    def spy(path, data):
        if path == events_path:
            observed["batch_json_exists"] = os.path.lexists(batch_path)
        original(path, data)

    monkeypatch.setattr(store, "_append_bytes", staticmethod(spy))
    created = store.create_batch(batch)
    assert observed["batch_json_exists"] is False
    assert store.load_batch(created.id).last_event_seq == 1
    assert store.batch_path(created.id).exists()


def test_corrupt_batch_validation_is_integrity_error_and_force_discard(
    tmp_path: Path,
):
    store = WriteJournalStore(tmp_path / "journal")
    batch = store.create_batch(make_batch())
    payload = json.loads(store.batch_path(batch.id).read_text(encoding="utf-8"))
    del payload["tool"]
    store.batch_path(batch.id).write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(IntegrityError):
        store.load_batch(batch.id)
    with pytest.raises(IntegrityError):
        store.delete_batch(batch.id)
    assert store.delete_batch(batch.id, force=True) is True
    assert not store.dir_for(batch.id).exists()


def test_stale_recovery_includes_undoing_and_undo_partial(tmp_path: Path):
    store = WriteJournalStore(tmp_path / "journal")
    past = (utcnow() - timedelta(minutes=1)).isoformat()

    undoing = store.create_batch(make_batch())
    store.claim_attempt(undoing.id, new_attempt_id(), past)
    set_status(store, undoing.id, "undoing")
    recovered, changed = store.recover_stale(undoing.id)
    assert changed is True
    assert recovered.status == "undo_partial"

    # Already-reconcilable undo state is left alone.
    again, changed_again = store.recover_stale(undoing.id)
    assert changed_again is False
    assert again.status == "undo_partial"

    undo_partial = store.create_batch(make_batch())
    store.claim_attempt(undo_partial.id, new_attempt_id(), past)
    set_status(store, undo_partial.id, "undo_partial")
    recovered, changed = store.recover_stale(undo_partial.id)
    assert changed is False
    assert recovered.status == "undo_partial"


def test_read_safe_view_omits_undo_results_unless_privileged(tmp_path: Path):
    store = WriteJournalStore(tmp_path / "journal")
    batch = store.create_batch(make_batch())
    undo = UndoState(
        status="undone",
        steps=[
            UndoStep(
                order=1,
                kind="transaction",
                status="applied",
                result={"secret": "step result"},
            )
        ],
        result={"secret": "undo summary"},
    )
    store.append_event(
        batch.id,
        "undo_finished",
        payload={
            "undo": undo.model_dump(mode="json"),
            "batch": {"status": "undone"},
        },
    )
    loaded = store.load_batch(batch.id)

    view = store.read_view(loaded)
    assert "result" not in view["undo"]
    assert "result" not in view["undo"]["steps"][0]

    privileged = store.read_view(loaded, include_snapshots=True)
    assert privileged["undo"]["result"] == {"secret": "undo summary"}
    assert privileged["undo"]["steps"][0]["result"] == {
        "secret": "step result"
    }

def _legacy_hash_payload(batch: WriteBatch) -> dict:
    """Reproduce the pre-WS9b serialization used by older journals."""

    payload = batch.model_dump(mode="json", exclude={"content_hash"})
    payload.pop("tenant", None)
    payload.pop("authenticated_actor", None)
    payload.pop("import_batch", None)
    payload.pop("provenance", None)
    if payload.get("record_operations") is True:
        payload.pop("record_operations", None)
    backup = payload.get("backup")
    if isinstance(backup, dict) and backup.get("attempt_id") is None:
        backup.pop("attempt_id", None)
    return payload


def test_legacy_batch_without_provenance_keys_still_verifies() -> None:
    batch = make_batch()
    payload = _legacy_hash_payload(batch)
    payload["content_hash"] = sha256_bytes(canonical_json(payload))
    legacy = WriteBatch.model_validate(payload)

    assert legacy.import_batch is None
    assert legacy.provenance is None
    assert legacy.integrity_ok() is True


def test_empty_provenance_accepts_transitional_null_key_hash() -> None:
    batch = make_batch()
    payload = batch.model_dump(mode="json", exclude={"content_hash"})
    payload.pop("tenant", None)
    payload.pop("authenticated_actor", None)
    if payload.get("record_operations") is True:
        payload.pop("record_operations", None)
    backup = payload.get("backup")
    if isinstance(backup, dict) and backup.get("attempt_id") is None:
        backup.pop("attempt_id", None)
    # A transitional writer serialized the new keys with null values.
    assert payload["import_batch"] is None
    assert payload["provenance"] is None
    payload["content_hash"] = sha256_bytes(canonical_json(payload))
    legacy = WriteBatch.model_validate(payload)

    assert legacy.integrity_ok() is True


def test_provenance_values_are_covered_by_integrity_hash() -> None:
    batch = make_batch(
        import_batch="imp_0123456789abcdef",
        provenance={
            "format": "ftdna_segments",
            "source_sha256": "abc123",
        },
    )
    batch.seal()
    assert batch.integrity_ok() is True

    # A legacy-style hash that omits the provenance fields must not verify.
    tampered = batch.model_copy(deep=True)
    tampered.content_hash = sha256_bytes(
        canonical_json(_legacy_hash_payload(batch))
    )
    assert tampered.integrity_ok() is False

    batch.provenance["format"] = "tampered"
    assert batch.integrity_ok() is False

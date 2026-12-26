"""Concurrency tests for WS7 shared collaboration storage.

Reviewers share one SQLite database per tree.  These tests prove that
concurrent decisions and assignment updates produce explicit optimistic
conflicts rather than lost updates, that comment appends serialize without
losing rows, and that the same guarantees hold across processes.
"""

from __future__ import annotations

import multiprocessing as mp
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from gramps_mcp.collaboration_store import (
    CollaborationStore,
    RevisionConflictError,
)
from gramps_mcp.config import Settings
from gramps_mcp.identity import TenantId, UserId
from gramps_mcp.review_store import (
    Comment,
    Decision,
    HistoryEntry,
    Proposal,
    new_proposal_id,
)


def make_settings(tmp_path: Path) -> Settings:
    return Settings(
        api_url="https://gramps.example.com",
        username="service-user",
        password="service-password",
        data_dir=tmp_path / "data",
        journal_dir=tmp_path / "journal",
        review_dir=tmp_path / "reviews",
        diff_dir=tmp_path / "diffs",
        semantic_index_path=tmp_path / "semantic.sqlite3",
        monitor_db_path=tmp_path / "monitor.sqlite3",
        identity_mode="per-user",
    )


def make_proposal(**overrides: Any) -> Proposal:
    now = datetime.now(timezone.utc).isoformat()
    values = dict(
        id=new_proposal_id(),
        operation="create",
        status="pending",
        object_type="person",
        title="Create person",
        created_at=now,
        updated_at=now,
        created_by="alice",
        data={"primary_name": {"first_name": "Test"}},
    )
    values.update(overrides)
    return Proposal(**values)


def _decision_mutator(status: str, actor: str) -> Any:
    now = datetime.now(timezone.utc).isoformat()

    def mutate(item: Proposal) -> None:
        item.status = status  # type: ignore[assignment]
        item.decision = Decision(status=status, by=actor, at=now)  # type: ignore[arg-type]
        item.history.append(
            HistoryEntry(at=now, action=status, actor=actor)
        )

    return mutate


def test_concurrent_decisions_produce_one_conflict_and_no_lost_update(
    tmp_path: Path,
) -> None:
    settings = make_settings(tmp_path)
    tenant_id = TenantId(settings.api_url, "tree1")
    alice = UserId("https://idp.example.com", "alice")
    bob = UserId("https://idp.example.com", "bob")
    carol = UserId("https://idp.example.com", "carol")
    store = CollaborationStore(settings, tenant_id)
    store.initialize(alice)
    store.grant_role(alice, bob, "reviewer")
    store.grant_role(alice, carol, "reviewer")
    proposal = store.create_proposal(make_proposal(), alice)

    barrier = threading.Barrier(3)
    results: list[tuple[str, str, int | None]] = []
    lock = threading.Lock()

    def decide(user: UserId, status: str) -> None:
        local = CollaborationStore(settings, tenant_id)
        barrier.wait(timeout=10)
        try:
            updated = local.update_proposal(
                proposal.id,
                _decision_mutator(status, user.subject),
                user,
                expected_revision=1,
            )
        except RevisionConflictError as exc:
            with lock:
                results.append((user.subject, "conflict", exc.actual_revision))
        else:
            with lock:
                results.append((user.subject, updated.status, updated.revision))

    threads = [
        threading.Thread(target=decide, args=(bob, "approved")),
        threading.Thread(target=decide, args=(carol, "rejected")),
    ]
    for thread in threads:
        thread.start()
    barrier.wait(timeout=10)
    for thread in threads:
        thread.join(timeout=30)
    assert all(not thread.is_alive() for thread in threads)

    assert sorted(item[1] for item in results) == ["approved", "conflict"] \
        or sorted(item[1] for item in results) == ["conflict", "rejected"]
    conflict = next(item for item in results if item[1] == "conflict")
    assert conflict[2] == 2
    winner = next(item for item in results if item[1] != "conflict")

    final = store.get_proposal(proposal.id, alice)
    assert final is not None
    assert final.revision == 2
    assert final.status == winner[1]
    assert final.decision is not None
    assert final.decision.by == winner[0]
    decision_actions = [
        entry.action
        for entry in final.history
        if entry.action in {"approved", "rejected"}
    ]
    assert decision_actions == [winner[1]]


def test_concurrent_comment_appends_are_not_lost(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    tenant_id = TenantId(settings.api_url, "tree1")
    alice = UserId("https://idp.example.com", "alice")
    store = CollaborationStore(settings, tenant_id)
    store.initialize(alice)
    commenters = [
        UserId("https://idp.example.com", f"commenter{index}")
        for index in range(6)
    ]
    for user in commenters:
        store.grant_role(alice, user, "commenter")
    proposal = store.create_proposal(make_proposal(), alice)

    barrier = threading.Barrier(len(commenters) + 1)
    errors: list[BaseException] = []
    lock = threading.Lock()

    def append_comment(user: UserId, index: int) -> None:
        local = CollaborationStore(settings, tenant_id)
        barrier.wait(timeout=10)
        now = datetime.now(timezone.utc).isoformat()

        def mutate(item: Proposal) -> None:
            item.comments.append(
                Comment(
                    id=f"cmt_{index:016d}",
                    author=user.subject,
                    text=f"comment {index}",
                    created_at=now,
                )
            )
            item.history.append(
                HistoryEntry(
                    at=now, action="commented", actor=user.subject
                )
            )

        try:
            local.update_proposal(proposal.id, mutate, user)
        except BaseException as exc:  # pragma: no cover - failure path
            with lock:
                errors.append(exc)

    threads = [
        threading.Thread(target=append_comment, args=(user, index))
        for index, user in enumerate(commenters)
    ]
    for thread in threads:
        thread.start()
    barrier.wait(timeout=10)
    for thread in threads:
        thread.join(timeout=60)
    assert all(not thread.is_alive() for thread in threads)
    assert errors == []

    final = store.get_proposal(proposal.id, alice)
    assert final is not None
    assert final.revision == len(commenters) + 1
    assert {comment.id for comment in final.comments} == {
        f"cmt_{index:016d}" for index in range(len(commenters))
    }
    assert {comment.author for comment in final.comments} == {
        user.subject for user in commenters
    }
    with store._read() as connection:
        count = connection.execute(
            "SELECT COUNT(*) AS count FROM comments "
            "WHERE api_instance = ? AND tree_id = ? AND proposal_id = ?",
            (store.api_instance, store.tree_id, proposal.id),
        ).fetchone()["count"]
    assert count == len(commenters)


def test_concurrent_assignment_updates_have_explicit_conflict(
    tmp_path: Path,
) -> None:
    settings = make_settings(tmp_path)
    tenant_id = TenantId(settings.api_url, "tree1")
    alice = UserId("https://idp.example.com", "alice")
    bob = UserId("https://idp.example.com", "bob")
    carol = UserId("https://idp.example.com", "carol")
    dave = UserId("https://idp.example.com", "dave")
    store = CollaborationStore(settings, tenant_id)
    store.initialize(alice)
    store.grant_role(alice, bob, "reviewer")
    store.grant_role(alice, carol, "reviewer")
    store.grant_role(alice, dave, "commenter")
    proposal = store.create_proposal(make_proposal(), alice)
    assignment = store.create_assignment(alice, proposal.id, dave)

    barrier = threading.Barrier(3)
    results: list[tuple[str, str, int | None]] = []
    lock = threading.Lock()

    def update(user: UserId, status: str) -> None:
        local = CollaborationStore(settings, tenant_id)
        barrier.wait(timeout=10)
        try:
            updated = local.update_assignment(
                user,
                assignment["id"],
                status,
                expected_revision=1,
            )
        except RevisionConflictError as exc:
            with lock:
                results.append((user.subject, "conflict", exc.actual_revision))
        else:
            with lock:
                results.append(
                    (user.subject, updated["status"], updated["revision"])
                )

    threads = [
        threading.Thread(target=update, args=(bob, "done")),
        threading.Thread(target=update, args=(carol, "cancelled")),
    ]
    for thread in threads:
        thread.start()
    barrier.wait(timeout=10)
    for thread in threads:
        thread.join(timeout=30)
    assert all(not thread.is_alive() for thread in threads)

    assert sorted(item[1] for item in results) in (
        ["cancelled", "conflict"],
        ["conflict", "done"],
    )
    conflict = next(item for item in results if item[1] == "conflict")
    assert conflict[2] == 2
    winner = next(item for item in results if item[1] != "conflict")
    with store._read() as connection:
        stored = connection.execute(
            "SELECT status, revision FROM assignments "
            "WHERE api_instance = ? AND tree_id = ? AND id = ?",
            (store.api_instance, store.tree_id, assignment["id"]),
        ).fetchone()
    assert stored is not None
    assert stored["revision"] == 2
    assert stored["status"] == winner[1]


def _process_decide(
    db_path: str,
    api_instance: str,
    tree_id: str,
    issuer: str,
    subject: str,
    proposal_id: str,
    status: str,
    queue: Any,
) -> None:
    """Worker for the cross-process optimistic-concurrency check."""

    try:
        from gramps_mcp.collaboration_store import (
            CollaborationStore,
            RevisionConflictError,
        )
        from gramps_mcp.identity import TenantId, UserId
        from gramps_mcp.review_store import Decision, HistoryEntry

        store = CollaborationStore.from_path(
            Path(db_path), TenantId(api_instance, tree_id)
        )
        user = UserId(issuer, subject)
        now = datetime.now(timezone.utc).isoformat()

        def mutate(item: Proposal) -> None:
            item.status = status  # type: ignore[assignment]
            item.decision = Decision(  # type: ignore[arg-type]
                status=status, by=subject, at=now
            )
            item.history.append(
                HistoryEntry(at=now, action=status, actor=subject)
            )

        updated = store.update_proposal(
            proposal_id, mutate, user, expected_revision=1
        )
        queue.put((subject, "ok", updated.status, updated.revision))
    except RevisionConflictError as exc:
        queue.put(
            (subject, "conflict", exc.expected_revision, exc.actual_revision)
        )
    except BaseException as exc:  # pragma: no cover - failure path
        queue.put((subject, "error", type(exc).__name__, str(exc)))


@pytest.mark.skipif(
    "fork" not in mp.get_all_start_methods(),
    reason="cross-process check requires fork",
)
def test_multiprocess_decisions_have_one_winner(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    tenant_id = TenantId(settings.api_url, "tree1")
    alice = UserId("https://idp.example.com", "alice")
    bob = UserId("https://idp.example.com", "bob")
    carol = UserId("https://idp.example.com", "carol")
    store = CollaborationStore(settings, tenant_id)
    store.initialize(alice)
    store.grant_role(alice, bob, "reviewer")
    store.grant_role(alice, carol, "reviewer")
    proposal = store.create_proposal(make_proposal(), alice)

    context = mp.get_context("fork")
    queue = context.Queue()
    processes = [
        context.Process(
            target=_process_decide,
            args=(
                str(store.path),
                tenant_id.api_instance,
                tenant_id.tree_id,
                user.issuer,
                user.subject,
                proposal.id,
                status,
                queue,
            ),
        )
        for user, status in ((bob, "approved"), (carol, "rejected"))
    ]
    for process in processes:
        process.start()
    for process in processes:
        process.join(timeout=60)
        if process.is_alive():  # pragma: no cover - failure path
            process.terminate()
            process.join(timeout=10)
    assert [process.exitcode for process in processes] == [0, 0]

    results = [queue.get(timeout=10) for _ in processes]
    assert sorted(item[1] for item in results) == ["conflict", "ok"]
    conflict = next(item for item in results if item[1] == "conflict")
    assert conflict[2] == 1
    assert conflict[3] == 2
    winner = next(item for item in results if item[1] == "ok")

    final = store.get_proposal(proposal.id, alice)
    assert final is not None
    assert final.revision == 2
    assert final.status == winner[2]
    assert final.decision is not None
    assert final.decision.by == winner[0]


if __name__ == "__main__":  # pragma: no cover
    sys.exit(pytest.main([__file__, "-q"]))
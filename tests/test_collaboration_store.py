"""Store-level WS7 collaboration tests.

These tests exercise the SQLite collaboration boundary directly: shared
visibility within one tree, isolation from other trees and private per-user
stores, owner bootstrap/role administration, role denials in store queries,
assignments/mentions/notifications/audit, migration, and file-backend
rollback.  Tool-level and concurrency coverage lives in
``test_collaboration.py`` and ``test_collaboration_concurrency.py``.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from gramps_mcp import collaboration, review
from gramps_mcp.collaboration_store import (
    CollaborationStore,
    MembershipRequiredError,
    PermissionDeniedError,
    RevisionConflictError,
    WorkspaceNotInitializedError,
    collaboration_db_path,
)
from gramps_mcp.config import Settings
from gramps_mcp.identity import (
    Principal,
    ResolvedContext,
    TenantContext,
    TenantId,
    TenantPaths,
    UserId,
    resolved_context_scope,
)
from gramps_mcp.review_store import (
    Comment,
    Decision,
    HistoryEntry,
    Proposal,
    ReviewStore,
    new_proposal_id,
)
from gramps_mcp.tenancy import (
    active_review_store,
    audit_log_path,
    diff_store,
    journal_store,
    monitor_store,
    review_store,
    semantic_index_path,
    tenant_stores,
)


@pytest.fixture
def anyio_backend():
    return "asyncio"


def make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    values = dict(
        api_url="https://gramps.example.com",
        username="service-user",
        password="service-password",
        data_dir=tmp_path / "data",
        journal_dir=tmp_path / "journal",
        review_dir=tmp_path / "reviews",
        diff_dir=tmp_path / "diffs",
        semantic_index_path=tmp_path / "semantic.sqlite3",
        monitor_db_path=tmp_path / "monitor.sqlite3",
        audit_log=tmp_path / "audit.jsonl",
        privacy_audit_log=tmp_path / "privacy-audit.jsonl",
        identity_mode="per-user",
    )
    values.update(overrides)
    return Settings(**values)


def make_scope(
    settings: Settings,
    subject: str,
    *,
    tree: str = "tree1",
    mode: str = "per-user",
) -> tuple[Any, ResolvedContext]:
    tenant_id = TenantId(settings.api_url, tree)
    user_id = UserId("https://idp.example.com", subject)
    principal = Principal(
        user_id=user_id,
        client_id="client",
        auth_method="jwt",
    )
    tenant = TenantContext(
        tenant_id=tenant_id,
        principal=principal,
        identity_mode=mode,
    )
    resolved = ResolvedContext(
        tenant=tenant,
        client=SimpleNamespace(),
        paths=TenantPaths.for_scope(settings.data_dir, tenant_id, user_id),
    )
    ctx = SimpleNamespace(
        request_context=SimpleNamespace(
            lifespan_context={
                "settings": settings,
                "identity_mode": mode,
                "server_config": {"writes_enabled": True},
            }
        )
    )
    return ctx, resolved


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


def test_two_reviewers_share_tree_and_other_tree_cannot_see(
    tmp_path: Path,
) -> None:
    settings = make_settings(tmp_path)
    tenant_id = TenantId(settings.api_url, "tree1")
    other_tenant = TenantId(settings.api_url, "tree2")
    alice = UserId("https://idp.example.com", "alice")
    bob = UserId("https://idp.example.com", "bob")
    mallory = UserId("https://idp.example.com", "mallory")
    store = CollaborationStore(settings, tenant_id)
    other_store = CollaborationStore(settings, other_tenant)
    store.initialize(alice)
    other_store.initialize(alice)
    store.grant_role(alice, bob, "reviewer")

    proposal = store.create_proposal(make_proposal(), alice)
    assert store.get_proposal(proposal.id, bob) is not None
    assert [item.id for item in store.list_proposals(bob)[0]] == [proposal.id]

    decided = store.update_proposal(
        proposal.id,
        lambda item: setattr(item, "status", "approved"),
        bob,
        expected_revision=1,
    )
    assert decided.status == "approved"
    assert decided.revision == 2
    # The second reviewer sees the decision and the new revision.
    reread = store.get_proposal(proposal.id, alice)
    assert reread is not None
    assert reread.status == "approved"
    assert reread.revision == 2

    # A different tree has a different DB and no visibility into tree1.
    assert other_store.path != store.path
    assert other_store.list_proposals(alice)[0] == []
    assert other_store.get_proposal(proposal.id, alice) is None
    assert other_store.proposal_exists(proposal.id) is False
    assert other_store.proposal_visible_to(proposal.id, alice) is False
    with pytest.raises(MembershipRequiredError):
        store.list_proposals(mallory)
    with pytest.raises(MembershipRequiredError):
        store.get_proposal(proposal.id, mallory)


def test_private_stores_remain_per_user_when_review_is_shared(
    tmp_path: Path,
) -> None:
    settings = make_settings(tmp_path)
    ctx_a, resolved_a = make_scope(settings, "alice")
    ctx_b, resolved_b = make_scope(settings, "bob")
    store = CollaborationStore(settings, resolved_a.tenant_id)
    store.initialize(resolved_a.user_id)
    store.grant_role(resolved_a.user_id, resolved_b.user_id, "reviewer")

    with resolved_context_scope(resolved_a):
        stores_a = tenant_stores(ctx_a)
        active_a = active_review_store(ctx_a)
        private_a = {
            "journal": journal_store(ctx_a).root,
            "diff": diff_store(ctx_a).root,
            "monitor": monitor_store(ctx_a).path,
            "semantic": semantic_index_path(ctx_a),
            "audit": audit_log_path(ctx_a),
            "review": review_store(ctx_a).root,
        }
    with resolved_context_scope(resolved_b):
        stores_b = tenant_stores(ctx_b)
        active_b = active_review_store(ctx_b)
        private_b = {
            "journal": journal_store(ctx_b).root,
            "diff": diff_store(ctx_b).root,
            "monitor": monitor_store(ctx_b).path,
            "semantic": semantic_index_path(ctx_b),
            "audit": audit_log_path(ctx_b),
            "review": review_store(ctx_b).root,
        }

    assert stores_a.paths.root != stores_b.paths.root
    for name in private_a:
        assert private_a[name] != private_b[name], name
        assert private_a[name] is not None, name
    # Review is the one intentionally shared store.
    assert active_a.store.path == active_b.store.path == store.path
    assert collaboration_db_path(
        settings, resolved_a.tenant_id
    ) == collaboration_db_path(settings, resolved_b.tenant_id)
    other_tree = TenantId(settings.api_url, "tree2")
    assert collaboration_db_path(settings, other_tree) != store.path

    proposal = active_a.create(make_proposal())
    assert active_b.get(proposal.id) is not None
    with resolved_context_scope(resolved_a):
        assert review_store(ctx_a).get(proposal.id) is None
    with resolved_context_scope(resolved_b):
        assert review_store(ctx_b).get(proposal.id) is None


@pytest.mark.anyio
async def test_uninitialized_workspace_rejects_tools_without_bootstrapping(
    tmp_path: Path,
) -> None:
    settings = make_settings(tmp_path)
    ctx_a, resolved_a = make_scope(settings, "alice")
    ctx_b, resolved_b = make_scope(settings, "bob")
    store = CollaborationStore(settings, resolved_a.tenant_id)

    with resolved_context_scope(resolved_b):
        status = await collaboration.gramps_collaboration_status(ctx_b)
        assert status["initialized"] is False
        assert status["shared"] is True
        with pytest.raises(WorkspaceNotInitializedError):
            await collaboration.gramps_list_collaboration_members(ctx_b)
        with pytest.raises(WorkspaceNotInitializedError):
            await review.gramps_propose_create(
                ctx_b,
                "person",
                {"primary_name": {"first_name": "First"}},
            )
        with pytest.raises(WorkspaceNotInitializedError):
            await collaboration.gramps_grant_collaboration_role(
                ctx_b,
                resolved_b.user_id.issuer,
                "mallory",
                "owner",
            )
    # Merely calling tools must not make the first caller an owner.
    assert store.is_initialized() is False
    with pytest.raises(WorkspaceNotInitializedError):
        store.role_for(resolved_b.user_id)

    store.initialize(resolved_a.user_id)
    with resolved_context_scope(resolved_b):
        status = await collaboration.gramps_collaboration_status(ctx_b)
        assert status["initialized"] is True
        assert status["role"] is None
        with pytest.raises(MembershipRequiredError):
            await collaboration.gramps_grant_collaboration_role(
                ctx_b,
                resolved_b.user_id.issuer,
                "mallory",
                "viewer",
            )
    assert store.role_for(resolved_b.user_id) is None


def test_only_owner_administers_roles_and_last_owner_is_protected(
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
    store.grant_role(alice, carol, "commenter")

    with pytest.raises(PermissionDeniedError):
        store.grant_role(bob, carol, "reviewer")
    with pytest.raises(PermissionDeniedError):
        store.revoke_role(bob, carol)

    store.grant_role(alice, bob, "owner")
    assert store.role_for(bob) == "owner"
    # With two owners, either may remove the other.
    store.revoke_role(alice, bob)
    assert store.role_for(bob) is None
    with pytest.raises(PermissionDeniedError):
        store.grant_role(alice, alice, "viewer")
    with pytest.raises(PermissionDeniedError):
        store.revoke_role(alice, alice)
    with pytest.raises(MembershipRequiredError):
        store.revoke_role(
            alice, UserId("https://idp.example.com", "nobody")
        )
    with pytest.raises(ValueError):
        store.grant_role(alice, carol, "superadmin")

    actions = [event["action"] for event in store.audit_events(alice)]
    assert "role_granted" in actions
    assert "role_revoked" in actions


def test_role_denials_are_enforced_in_store_queries(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    tenant_id = TenantId(settings.api_url, "tree1")
    alice = UserId("https://idp.example.com", "alice")
    bob = UserId("https://idp.example.com", "bob")
    carol = UserId("https://idp.example.com", "carol")
    dave = UserId("https://idp.example.com", "dave")
    mallory = UserId("https://idp.example.com", "mallory")
    store = CollaborationStore(settings, tenant_id)
    store.initialize(alice)
    store.grant_role(alice, bob, "reviewer")
    store.grant_role(alice, carol, "commenter")
    store.grant_role(alice, dave, "viewer")
    proposal = store.create_proposal(make_proposal(), alice)

    # Viewer is read-only even when calling the store directly.
    assert [item.id for item in store.list_proposals(dave)[0]] == [proposal.id]
    with pytest.raises(PermissionDeniedError):
        store.create_proposal(make_proposal(created_by="dave"), dave)
    with pytest.raises(PermissionDeniedError):
        store.update_proposal(
            proposal.id, lambda item: None, dave, expected_revision=1
        )
    with pytest.raises(PermissionDeniedError):
        store.create_assignment(dave, proposal.id, carol)

    # Commenter may append comments/history, but not workflow decisions.
    now = datetime.now(timezone.utc).isoformat()

    def comment(item: Proposal) -> None:
        item.comments.append(
            Comment(
                id="cmt_0000000000000001",
                author="carol",
                text="Looks reasonable",
                created_at=now,
            )
        )
        item.history.append(
            HistoryEntry(at=now, action="commented", actor="carol")
        )

    commented = store.update_proposal(proposal.id, comment, carol)
    assert commented.revision == 2
    with pytest.raises(PermissionDeniedError):
        store.update_proposal(
            proposal.id,
            lambda item: setattr(item, "status", "approved"),
            carol,
        )
    with pytest.raises(PermissionDeniedError):
        store.create_assignment(carol, proposal.id, dave)
    with pytest.raises(PermissionDeniedError):
        store.grant_role(carol, dave, "reviewer")

    # Reviewer can decide and assign, but cannot administer roles.
    decided = store.update_proposal(
        proposal.id,
        lambda item: setattr(item, "status", "approved"),
        bob,
        expected_revision=2,
    )
    assert decided.status == "approved"
    assignment = store.create_assignment(bob, proposal.id, carol)
    assert assignment["status"] == "open"
    with pytest.raises(PermissionDeniedError):
        store.grant_role(bob, dave, "reviewer")

    # Non-members are rejected by every query surface.
    for call in (
        lambda: store.list_proposals(mallory),
        lambda: store.list_assignments(mallory),
        lambda: store.list_mentions(mallory),
        lambda: store.list_notifications(mallory),
        lambda: store.audit_events(mallory),
        lambda: store.members(mallory),
    ):
        with pytest.raises(MembershipRequiredError):
            call()


@pytest.mark.anyio
async def test_assignment_lifecycle_and_notifications(
    tmp_path: Path,
) -> None:
    settings = make_settings(tmp_path)
    ctx_b, resolved_b = make_scope(settings, "bob")
    ctx_c, resolved_c = make_scope(settings, "carol")
    ctx_d, resolved_d = make_scope(settings, "dave")
    store = CollaborationStore(settings, resolved_b.tenant_id)
    alice = UserId("https://idp.example.com", "alice")
    store.initialize(alice)
    store.grant_role(alice, resolved_b.user_id, "reviewer")
    store.grant_role(alice, resolved_c.user_id, "commenter")
    store.grant_role(alice, resolved_d.user_id, "viewer")
    proposal = store.create_proposal(make_proposal(), alice)

    with resolved_context_scope(resolved_b):
        assigned = await collaboration.gramps_assign_proposal(
            ctx_b,
            proposal.id,
            resolved_c.user_id.issuer,
            resolved_c.user_id.subject,
            note="please review",
        )
        assignment_id = assigned["assignment"]["id"]
    with resolved_context_scope(resolved_c):
        notifications = await collaboration.gramps_list_notifications(ctx_c)
        assert {item["kind"] for item in notifications["notifications"]} == {
            "assignment.created"
        }
        done = await collaboration.gramps_update_assignment(
            ctx_c, assignment_id, "done", expected_revision=1
        )
        assert done["assignment"]["revision"] == 2
        with pytest.raises(RevisionConflictError):
            await collaboration.gramps_update_assignment(
                ctx_c, assignment_id, "done", expected_revision=1
            )
    with resolved_context_scope(resolved_d):
        with pytest.raises(PermissionDeniedError):
            await collaboration.gramps_update_assignment(
                ctx_d, assignment_id, "done"
            )
    with resolved_context_scope(resolved_b):
        # Reviewers may update any assignment on a visible proposal.
        cancelled = await collaboration.gramps_update_assignment(
            ctx_b, assignment_id, "cancelled", expected_revision=2
        )
        assert cancelled["assignment"]["status"] == "cancelled"

    with store._read() as connection:
        row = connection.execute(
            "SELECT status, revision FROM assignments "
            "WHERE api_instance = ? AND tree_id = ? AND id = ?",
            (store.api_instance, store.tree_id, assignment_id),
        ).fetchone()
    assert row is not None
    assert row["status"] == "cancelled"
    assert row["revision"] == 3


def test_list_assignments_query_executes(tmp_path: Path) -> None:
    """Regression: assignment listing must be valid SQL, not just updates."""

    settings = make_settings(tmp_path)
    tenant_id = TenantId(settings.api_url, "tree1")
    alice = UserId("https://idp.example.com", "alice")
    bob = UserId("https://idp.example.com", "bob")
    store = CollaborationStore(settings, tenant_id)
    store.initialize(alice)
    store.grant_role(alice, bob, "reviewer")
    proposal = store.create_proposal(make_proposal(), alice)
    assignment = store.create_assignment(alice, proposal.id, bob)

    listed = store.list_assignments(alice, proposal_id=proposal.id)
    assert [item["id"] for item in listed] == [assignment["id"]]
    mine = store.list_assignments(bob, assignee=bob)
    assert [item["id"] for item in mine] == [assignment["id"]]


@pytest.mark.anyio
async def test_mentions_notifications_and_per_user_audit(
    tmp_path: Path,
) -> None:
    settings = make_settings(tmp_path)
    ctx_a, resolved_a = make_scope(settings, "alice")
    ctx_c, resolved_c = make_scope(settings, "carol")
    ctx_d, resolved_d = make_scope(settings, "dave")
    ctx_m, resolved_m = make_scope(settings, "mallory")
    store = CollaborationStore(settings, resolved_a.tenant_id)
    store.initialize(resolved_a.user_id)
    store.grant_role(resolved_a.user_id, resolved_c.user_id, "commenter")
    store.grant_role(resolved_a.user_id, resolved_d.user_id, "viewer")
    proposal = store.create_proposal(make_proposal(), resolved_a.user_id)

    # A commenter's @mention creates a mention and notification only for the
    # mentioned member.
    with resolved_context_scope(resolved_c):
        await review.gramps_comment_proposal(
            ctx_c, proposal.id, "hello @dave"
        )
        assert (
            await collaboration.gramps_list_mentions(ctx_c)
        )["count"] == 0
    with resolved_context_scope(resolved_d):
        mentions = await collaboration.gramps_list_mentions(ctx_d)
        assert mentions["count"] == 1
        mention_id = mentions["mentions"][0]["id"]
        assert mentions["mentions"][0]["proposal_id"] == proposal.id
        notes = await collaboration.gramps_list_notifications(ctx_d)
        assert {item["kind"] for item in notes["notifications"]} >= {
            "mention",
            "review.commented",
        }
        notification_id = notes["notifications"][0]["id"]
    with resolved_context_scope(resolved_c):
        # Another member's IDs cannot be acknowledged.
        assert (
            await collaboration.gramps_ack_mentions(ctx_c, [mention_id])
        )["acknowledged"] == 0
        assert (
            await collaboration.gramps_ack_notifications(
                ctx_c, [notification_id]
            )
        )["acknowledged"] == 0
    with resolved_context_scope(resolved_d):
        assert (
            await collaboration.gramps_ack_mentions(ctx_d, [mention_id])
        )["acknowledged"] == 1
        assert (
            await collaboration.gramps_list_mentions(
                ctx_d, unread_only=True
            )
        )["count"] == 0
        assert (
            await collaboration.gramps_ack_notifications(
                ctx_d, [notification_id]
            )
        )["acknowledged"] == 1

    # Non-members cannot read mentions, notifications, or audit.
    with resolved_context_scope(resolved_m):
        for call in (
            lambda: collaboration.gramps_list_mentions(ctx_m),
            lambda: collaboration.gramps_list_notifications(ctx_m),
            lambda: collaboration.gramps_collaboration_audit(ctx_m),
        ):
            with pytest.raises(MembershipRequiredError):
                await call()

    # Members read their own audit rows; only owners may read another user's.
    with resolved_context_scope(resolved_c):
        own = await collaboration.gramps_collaboration_audit(ctx_c)
        assert own["count"] >= 1
        assert all(
            event["actor"]["subject"] == "carol"
            for event in own["events"]
        )
        with pytest.raises(PermissionDeniedError):
            await collaboration.gramps_collaboration_audit(
                ctx_c,
                actor_issuer=resolved_a.user_id.issuer,
                actor_subject="alice",
            )
    with resolved_context_scope(resolved_a):
        targeted = await collaboration.gramps_collaboration_audit(
            ctx_a,
            actor_issuer=resolved_c.user_id.issuer,
            actor_subject="carol",
        )
        assert targeted["count"] >= 1
        assert all(
            event["actor"]["subject"] == "carol"
            for event in targeted["events"]
        )
        everything = await collaboration.gramps_collaboration_audit(ctx_a)
        assert everything["count"] >= targeted["count"]


def test_migration_preserves_data_and_defaults_to_private_owner(
    tmp_path: Path,
) -> None:
    settings = make_settings(tmp_path)
    tenant_id = TenantId(settings.api_url, "tree1")
    alice = UserId("https://idp.example.com", "alice")
    bob = UserId("https://idp.example.com", "bob")
    source = ReviewStore(tmp_path / "legacy")
    created_at = "2020-01-02T03:04:05+00:00"
    proposal = Proposal(
        id=new_proposal_id(),
        operation="update",
        status="approved",
        object_type="person",
        title="Legacy update",
        created_at=created_at,
        updated_at=created_at,
        created_by="legacy-user",
        handle="handle1",
        data={"primary_name": {"first_name": "Legacy"}},
        comments=[
            Comment(
                id="cmt_legacy",
                author="legacy-user",
                text="original comment",
                created_at=created_at,
            )
        ],
        decision=Decision(
            status="approved",
            by="legacy-user",
            at=created_at,
            note="original decision",
        ),
        history=[
            HistoryEntry(
                at=created_at, action="created", actor="legacy-user"
            )
        ],
    )
    source.create(proposal)
    source_file = source.root / f"{proposal.id}.json"
    original_bytes = source_file.read_bytes()
    store = CollaborationStore(settings, tenant_id)

    dry_run = collaboration.migrate_json_proposals(
        settings,
        tenant_id,
        alice,
        source_dir=source.root,
        apply=False,
    )
    assert dry_run["dry_run"] is True
    assert dry_run["initialized"] is False
    assert dry_run["would_import"] == [proposal.id]
    assert store.exists() is False  # dry run creates no database
    with pytest.raises(WorkspaceNotInitializedError):
        collaboration.migrate_json_proposals(
            settings,
            tenant_id,
            alice,
            source_dir=source.root,
            apply=True,
        )

    store.initialize(alice)
    store.grant_role(alice, bob, "reviewer")
    report = collaboration.migrate_json_proposals(
        settings,
        tenant_id,
        alice,
        source_dir=source.root,
        apply=True,
        share=False,
    )
    assert report["imported"] == [proposal.id]
    assert report["visibility"] == "private"

    loaded = store.get_proposal(proposal.id, alice)
    assert loaded is not None
    assert loaded.created_at == created_at
    assert loaded.updated_at == created_at
    assert loaded.created_by == "legacy-user"
    assert loaded.title == "Legacy update"
    assert loaded.status == "approved"
    assert loaded.decision is not None
    assert loaded.decision.note == "original decision"
    assert [comment.text for comment in loaded.comments] == [
        "original comment"
    ]
    assert [entry.action for entry in loaded.history] == ["created"]
    # Private by default: the other tree member cannot see the import.
    assert store.get_proposal(proposal.id, bob) is None
    assert store.list_proposals(bob)[0] == []
    assert source_file.read_bytes() == original_bytes
    assert any(
        event["action"] == "migration_import"
        and event["details"].get("consent") == "private"
        for event in store.audit_events(alice)
    )


@pytest.mark.anyio
async def test_file_backend_rollback_leaves_shared_sqlite_untouched(
    tmp_path: Path,
) -> None:
    settings = make_settings(tmp_path)
    ctx_a, resolved_a = make_scope(settings, "alice")
    store = CollaborationStore(settings, resolved_a.tenant_id)
    store.initialize(resolved_a.user_id)
    shared = store.create_proposal(make_proposal(title="Shared"), resolved_a.user_id)

    file_settings = make_settings(tmp_path, collaboration_backend="file")
    ctx_file, resolved_file = make_scope(file_settings, "alice")
    with resolved_context_scope(resolved_file):
        assert collaboration.effective_backend(ctx_file) == "file"
        assert collaboration.review_backend(ctx_file) is None
        assert isinstance(active_review_store(ctx_file), ReviewStore)
        created = await review.gramps_propose_create(
            ctx_file,
            "person",
            {"primary_name": {"first_name": "Private"}},
        )
        private_id = created["proposal"]["id"]
        private = ReviewStore(resolved_file.paths.review_dir)
        assert private.get(private_id) is not None
    # Rollback leaves the shared database and its proposals in place.
    assert store.get_proposal(private_id, resolved_a.user_id) is None
    assert store.get_proposal(shared.id, resolved_a.user_id) is not None

    # Local mode always uses JSON, even if sqlite is requested; service mode
    # only opts in with an explicit sqlite backend.
    local_settings = make_settings(
        tmp_path, identity_mode="local", collaboration_backend="sqlite"
    )
    local_ctx, local_resolved = make_scope(
        local_settings, "alice", mode="local"
    )
    with resolved_context_scope(local_resolved):
        assert collaboration.effective_backend(local_ctx) == "file"
    service_auto = make_settings(
        tmp_path, identity_mode="service", collaboration_backend="auto"
    )
    service_ctx, service_resolved = make_scope(
        service_auto, "alice", mode="service"
    )
    with resolved_context_scope(service_resolved):
        assert collaboration.effective_backend(service_ctx) == "file"
    service_sqlite = make_settings(
        tmp_path, identity_mode="service", collaboration_backend="sqlite"
    )
    service_ctx, service_resolved = make_scope(
        service_sqlite, "alice", mode="service"
    )
    with resolved_context_scope(service_resolved):
        assert collaboration.effective_backend(service_ctx) == "sqlite"
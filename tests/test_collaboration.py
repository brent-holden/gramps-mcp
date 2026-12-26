from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from mcp.server.subscriptions import ResourceUpdated

from gramps_mcp import collaboration, review
from gramps_mcp.collaboration_store import (
    AlreadyInitializedError,
    CollaborationStore,
    MembershipRequiredError,
    PermissionDeniedError,
    RevisionConflictError,
    WorkspaceNotInitializedError,
)
from gramps_mcp.config import Settings
from gramps_mcp.diff import (
    ApplyPlan,
    Change,
    DiffSession,
    PlannedOperation,
    new_change_id,
    new_diff_id,
)
from gramps_mcp.diff_store import DiffStore
from gramps_mcp.diff_tools import (
    _preflight,
    _sync_proposal_status,
    gramps_diff_to_proposals,
)
from gramps_mcp.identity import (
    Principal,
    ResolvedContext,
    TenantContext,
    TenantId,
    TenantPaths,
    UserId,
    resolved_context_scope,
)
from gramps_mcp.notifications import (
    NotificationScope,
    TenantSubscriptionBus,
    publish_scoped,
)
from gramps_mcp.review_store import Comment, Proposal, ReviewStore, new_proposal_id
from gramps_mcp.tenancy import (
    active_review_store,
    review_store as private_review_store,
)
from gramps_mcp.tree_model import TreeSnapshot
from gramps_mcp.write_journal import WriteBatch
from gramps_mcp.write_safety import _envelope_native_status, _native_state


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


def test_owner_bootstrap_roles_and_audit(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    tenant_id = TenantId(settings.api_url, "tree1")
    alice = UserId("https://idp.example.com", "alice")
    bob = UserId("https://idp.example.com", "bob")
    store = CollaborationStore(settings, tenant_id)

    assert store.is_initialized() is False
    with pytest.raises(WorkspaceNotInitializedError):
        store.list_proposals(alice)

    store.initialize(alice)
    with pytest.raises(AlreadyInitializedError):
        store.initialize(bob)
    assert store.role_for(alice) == "owner"
    assert store.role_for(bob) is None

    store.grant_role(alice, bob, "reviewer", actor_display="alice")
    assert store.role_for(bob) == "reviewer"
    with pytest.raises(PermissionDeniedError):
        store.grant_role(bob, alice, "viewer")
    with pytest.raises(PermissionDeniedError):
        store.revoke_role(alice, alice)

    actions = [event["action"] for event in store.audit_events(alice)]
    assert "workspace_initialized" in actions
    assert "role_granted" in actions


def test_shared_tree_and_private_visibility(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    tenant_id = TenantId(settings.api_url, "tree1")
    other_tenant = TenantId(settings.api_url, "tree2")
    alice = UserId("https://idp.example.com", "alice")
    bob = UserId("https://idp.example.com", "bob")
    store = CollaborationStore(settings, tenant_id)
    other_store = CollaborationStore(settings, other_tenant)
    store.initialize(alice)
    other_store.initialize(alice)
    store.grant_role(alice, bob, "commenter")

    shared = make_proposal()
    private = make_proposal(title="Private import")
    store.create_proposal(shared, alice)
    store.create_proposal(
        private, alice, visibility="private", private_owner=alice
    )

    assert {p.id for p in store.list_proposals(bob)[0]} == {shared.id}
    assert store.get_proposal(private.id, bob) is None
    assert store.get_proposal(private.id, alice) is not None
    assert other_store.list_proposals(alice)[0] == []
    with pytest.raises(MembershipRequiredError):
        store.list_proposals(UserId("https://idp.example.com", "mallory"))
    # A commenter can append comments but cannot make workflow decisions,
    # even by calling the store directly rather than the review tool.
    with pytest.raises(PermissionDeniedError):
        store.update_proposal(
            shared.id,
            lambda item: setattr(item, "status", "approved"),
            bob,
        )


def test_optimistic_concurrency_and_comment_mirrors(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    tenant_id = TenantId(settings.api_url, "tree1")
    alice = UserId("https://idp.example.com", "alice")
    bob = UserId("https://idp.example.com", "bob")
    store = CollaborationStore(settings, tenant_id)
    store.initialize(alice)
    store.grant_role(alice, bob, "reviewer")
    proposal = store.create_proposal(make_proposal(), alice)

    now = datetime.now(timezone.utc).isoformat()

    def comment(item: Proposal) -> None:
        item.comments.append(
            Comment(
                id="cmt_0123456789abcdef",
                author="bob",
                text="Looks good",
                created_at=now,
            )
        )

    updated = store.update_proposal(
        proposal.id, comment, bob, expected_revision=1
    )
    assert updated.revision == 2
    with pytest.raises(RevisionConflictError) as excinfo:
        store.update_proposal(
            proposal.id, lambda item: None, bob, expected_revision=1
        )
    assert excinfo.value.actual_revision == 2

    with store._read() as connection:  # verify the SQL mirror, not just JSON
        row = connection.execute(
            "SELECT author, author_subject FROM comments WHERE id = ?",
            ("cmt_0123456789abcdef",),
        ).fetchone()
        assert row is not None
        assert row["author"] == "bob"
        assert row["author_subject"] == "bob"


@pytest.mark.anyio
async def test_review_tools_share_only_the_collaboration_store(
    tmp_path: Path,
) -> None:
    settings = make_settings(tmp_path)
    ctx_a, resolved_a = make_scope(settings, "alice")
    ctx_b, resolved_b = make_scope(settings, "bob")
    store = CollaborationStore(settings, resolved_a.tenant_id)
    store.initialize(resolved_a.user_id)
    store.grant_role(resolved_a.user_id, resolved_b.user_id, "reviewer")
    person = {
        "primary_name": {
            "first_name": "Shared",
            "surname_list": [{"surname": "Proposal"}],
        }
    }
    with resolved_context_scope(resolved_a):
        private_a = private_review_store(ctx_a).root
        created = await review.gramps_propose_create(ctx_a, "person", person)
        proposal_id = created["proposal"]["id"]
        assert created["proposal"]["created_by"] == "alice"
        await review.gramps_comment_proposal(
            ctx_a, proposal_id, "hello @bob"
        )
    with resolved_context_scope(resolved_b):
        private_b = private_review_store(ctx_b).root
        listed = await review.gramps_list_proposals(ctx_b, status="all")
        assert [item["id"] for item in listed["items"]] == [proposal_id]
        detail = await review.gramps_get_proposal(ctx_b, proposal_id)
        assert [comment["author"] for comment in detail["comments"]] == [
            "alice"
        ]
        mentions = await collaboration.gramps_list_mentions(ctx_b)
        assert mentions["count"] == 1
        notifications = await collaboration.gramps_list_notifications(ctx_b)
        assert {item["kind"] for item in notifications["notifications"]} >= {
            "review.created",
            "review.commented",
            "mention",
        }
        approved = await review.gramps_approve_proposal(
            ctx_b, proposal_id, expected_revision=2
        )
        assert approved["proposal"]["status"] == "approved"
        assert approved["proposal"]["revision"] == 3

    # Private stores remain per-user even though review is shared.
    assert private_a != private_b


@pytest.mark.anyio
async def test_review_notifications_only_reach_tree_members(
    tmp_path: Path,
) -> None:
    settings = make_settings(tmp_path)
    ctx_a, resolved_a = make_scope(settings, "alice")
    ctx_b, resolved_b = make_scope(settings, "bob")
    ctx_m, resolved_m = make_scope(settings, "mallory")
    ctx_other, resolved_other = make_scope(settings, "alice", tree="tree2")
    store = CollaborationStore(settings, resolved_a.tenant_id)
    store.initialize(resolved_a.user_id)
    store.grant_role(resolved_a.user_id, resolved_b.user_id, "reviewer")
    other_store = CollaborationStore(settings, resolved_other.tenant_id)
    other_store.initialize(resolved_other.user_id)

    bus = TenantSubscriptionBus(mode="per-user")
    for ctx in (ctx_a, ctx_b, ctx_m, ctx_other):
        ctx.request_context.lifespan_context["subscription_bus"] = bus
    seen: dict[str, list[str]] = {
        "alice": [],
        "bob": [],
        "mallory": [],
        "other": [],
    }
    with resolved_context_scope(resolved_a):
        unsubscribe_a = bus.subscribe(
            lambda event: seen["alice"].append(event.uri)
        )
    with resolved_context_scope(resolved_b):
        unsubscribe_b = bus.subscribe(
            lambda event: seen["bob"].append(event.uri)
        )
    with resolved_context_scope(resolved_m):
        unsubscribe_m = bus.subscribe(
            lambda event: seen["mallory"].append(event.uri)
        )
    with resolved_context_scope(resolved_other):
        unsubscribe_other = bus.subscribe(
            lambda event: seen["other"].append(event.uri)
        )
    try:
        proposal = store.create_proposal(make_proposal(), resolved_a.user_id)
        with resolved_context_scope(resolved_a):
            handled = await collaboration.notify_review_event(
                ctx_a,
                proposal=proposal,
                action="created",
                uris=["gramps://review-queue/active"],
            )
        assert handled is True
        assert seen["alice"] == ["gramps://review-queue/active"]
        assert seen["bob"] == ["gramps://review-queue/active"]
        assert seen["mallory"] == []
        assert seen["other"] == []

        private = store.create_proposal(
            make_proposal(title="Private"),
            resolved_a.user_id,
            visibility="private",
            private_owner=resolved_a.user_id,
        )
        with resolved_context_scope(resolved_a):
            await collaboration.notify_review_event(
                ctx_a,
                proposal=private,
                action="created",
                uris=["gramps://review-queue/active"],
            )
        assert seen["alice"] == ["gramps://review-queue/active"] * 2
        assert seen["bob"] == ["gramps://review-queue/active"]
        assert seen["mallory"] == []
        assert seen["other"] == []
    finally:
        unsubscribe_a()
        unsubscribe_b()
        unsubscribe_m()
        unsubscribe_other()


def test_migration_is_dry_run_first_private_and_consent_based(
    tmp_path: Path,
) -> None:
    settings = make_settings(tmp_path)
    tenant_id = TenantId(settings.api_url, "tree1")
    alice = UserId("https://idp.example.com", "alice")
    bob = UserId("https://idp.example.com", "bob")
    source = ReviewStore(tmp_path / "legacy")
    proposal = source.create(make_proposal(title="Legacy"))
    store = CollaborationStore(settings, tenant_id)
    store.initialize(alice)
    store.grant_role(alice, bob, "reviewer")

    dry_run = collaboration.migrate_json_proposals(
        settings,
        tenant_id,
        alice,
        source_dir=source.root,
        apply=False,
    )
    assert dry_run["dry_run"] is True
    assert dry_run["would_import"] == [proposal.id]
    assert store.list_proposals(alice)[0] == []

    private = collaboration.migrate_json_proposals(
        settings,
        tenant_id,
        alice,
        source_dir=source.root,
        apply=True,
        share=False,
    )
    assert private["imported"] == [proposal.id]
    assert store.get_proposal(proposal.id, alice) is not None
    assert store.get_proposal(proposal.id, bob) is None
    assert source.get(proposal.id) is not None  # never deleted

    other_tenant = TenantId(settings.api_url, "tree2")
    other_store = CollaborationStore(settings, other_tenant)
    other_store.initialize(alice)
    shared = collaboration.migrate_json_proposals(
        settings,
        other_tenant,
        alice,
        source_dir=source.root,
        apply=True,
        share=True,
    )
    assert shared["imported"] == [proposal.id]
    assert other_store.get_proposal(proposal.id, alice) is not None
    events = other_store.audit_events(alice)
    assert any(
        event["action"] == "migration_import"
        and event["details"].get("consent") == "share"
        for event in events
    )

def test_commenter_cannot_change_proposal_id(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    tenant_id = TenantId(settings.api_url, "tree1")
    alice = UserId("https://idp.example.com", "alice")
    bob = UserId("https://idp.example.com", "bob")
    store = CollaborationStore(settings, tenant_id)
    store.initialize(alice)
    store.grant_role(alice, bob, "commenter")
    victim = store.create_proposal(
        make_proposal(title="Victim"), alice
    )
    attacker = store.create_proposal(
        make_proposal(title="Attacker", created_by="bob"), bob
    )

    with pytest.raises(PermissionDeniedError):
        store.update_proposal(
            attacker.id,
            lambda item: setattr(item, "id", victim.id),
            bob,
        )

    assert store.get_proposal(victim.id, alice) is not None
    assert store.get_proposal(victim.id, alice).title == "Victim"
    assert store.get_proposal(attacker.id, bob) is not None
    assert store.get_proposal(attacker.id, bob).title == "Attacker"


def test_json_store_rejects_id_and_authorship_mutation(
    tmp_path: Path,
) -> None:
    store = ReviewStore(tmp_path / "reviews")
    victim = store.create(make_proposal(title="Victim"))
    attacker = store.create(make_proposal(title="Attacker"))

    with pytest.raises(ValueError):
        store.update(
            attacker.id,
            lambda item: setattr(item, "id", victim.id),
        )
    with pytest.raises(ValueError):
        store.update(
            attacker.id,
            lambda item: setattr(item, "created_by", "mallory"),
        )
    with pytest.raises(ValueError):
        store.update(
            attacker.id,
            lambda item: setattr(item, "created_at", "1999-01-01"),
        )

    assert store.get(victim.id) is not None
    assert store.get(victim.id).title == "Victim"
    assert store.get(attacker.id) is not None
    assert store.get(attacker.id).title == "Attacker"


def test_commenter_cannot_rewrite_authorship_or_timestamps(
    tmp_path: Path,
) -> None:
    settings = make_settings(tmp_path)
    tenant_id = TenantId(settings.api_url, "tree1")
    alice = UserId("https://idp.example.com", "alice")
    bob = UserId("https://idp.example.com", "bob")
    store = CollaborationStore(settings, tenant_id)
    store.initialize(alice)
    store.grant_role(alice, bob, "commenter")
    proposal = store.create_proposal(make_proposal(), alice)

    for field_name, value in (
        ("created_by", "mallory"),
        ("created_at", "1999-01-01T00:00:00+00:00"),
        ("schema_version", 2),
    ):
        with pytest.raises(PermissionDeniedError):
            store.update_proposal(
                proposal.id,
                lambda item, name=field_name, val=value: setattr(
                    item, name, val
                ),
                bob,
            )
    # The fields are immutable even for the owner.
    with pytest.raises(PermissionDeniedError):
        store.update_proposal(
            proposal.id,
            lambda item: setattr(item, "created_by", "mallory"),
            alice,
        )

    loaded = store.get_proposal(proposal.id, alice)
    assert loaded is not None
    assert loaded.created_by == "alice"
    assert loaded.created_at == proposal.created_at
    assert loaded.schema_version == 1


@pytest.mark.anyio
async def test_private_mentions_are_not_delivered(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    ctx_a, resolved_a = make_scope(settings, "alice")
    ctx_b, resolved_b = make_scope(settings, "bob")
    store = CollaborationStore(settings, resolved_a.tenant_id)
    store.initialize(resolved_a.user_id)
    store.grant_role(resolved_a.user_id, resolved_b.user_id, "commenter")
    private = store.create_proposal(
        make_proposal(title="Private"),
        resolved_a.user_id,
        visibility="private",
        private_owner=resolved_a.user_id,
    )

    with resolved_context_scope(resolved_a):
        delivered = collaboration.record_comment_mentions(
            ctx_a,
            proposal=private,
            comment_id="cmt_private",
            text="private hello @bob",
        )
        assert delivered == []
    with resolved_context_scope(resolved_b):
        mentions = await collaboration.gramps_list_mentions(ctx_b)
        assert mentions["count"] == 0
        notifications = await collaboration.gramps_list_notifications(ctx_b)
        assert notifications["count"] == 0

    shared = store.create_proposal(
        make_proposal(title="Shared"), resolved_a.user_id
    )
    with resolved_context_scope(resolved_a):
        delivered = collaboration.record_comment_mentions(
            ctx_a,
            proposal=shared,
            comment_id="cmt_shared",
            text="shared hello @bob",
        )
        assert len(delivered) == 1
    with resolved_context_scope(resolved_b):
        mentions = await collaboration.gramps_list_mentions(ctx_b)
        assert mentions["count"] == 1
        assert mentions["mentions"][0]["proposal_id"] == shared.id


@pytest.mark.anyio
async def test_diff_and_write_batch_use_shared_review_backend(
    tmp_path: Path,
) -> None:
    settings = make_settings(tmp_path)
    ctx_a, resolved_a = make_scope(settings, "alice")
    ctx_b, resolved_b = make_scope(settings, "bob")
    store = CollaborationStore(settings, resolved_a.tenant_id)
    store.initialize(resolved_a.user_id)
    store.grant_role(resolved_a.user_id, resolved_b.user_id, "reviewer")

    with resolved_context_scope(resolved_a):
        assert isinstance(
            active_review_store(ctx_a), type(store.for_actor(resolved_a.user_id))
        )
        diff_store = DiffStore(tenant_stores_diff_root(ctx_a))
        session = DiffSession(
            id=new_diff_id(),
            status="open",
            created_by="alice",
            source={"kind": "gedcom", "label": "test.ged"},
            base={"tree_id": "tree1"},
        )
        change = Change(
            id=new_change_id(),
            action="update",
            object_type="person",
            handle="p1",
            payload={"primary_name": {"first_name": "Updated"}},
            expected_etag='"v1"',
            selected=True,
        )
        diff_store.create(
            session,
            changes=[change],
            conflicts=[],
            incoming=TreeSnapshot(),
            current=TreeSnapshot(),
        )
        result = await gramps_diff_to_proposals(ctx_a, session.id)
        assert result["proposal_count"] == 1
        proposal_id = result["created"][0]["proposal_id"]

        # The proposal is in the shared collaboration store, not the
        # caller's private JSON review directory.
        assert store.get_proposal(proposal_id, resolved_b.user_id) is not None
        private = ReviewStore(resolved_a.paths.review_dir)
        assert private.get(proposal_id) is None
        session.changes = [change]
        change.proposal_id = proposal_id
        statuses = await _sync_proposal_status(ctx_a, session)
        assert statuses[change.id] == "pending"

        applied = store.update_proposal(
            proposal_id,
            lambda item: setattr(item, "status", "applied"),
            resolved_a.user_id,
            actor_display="alice",
        )
        assert applied.status == "applied"

    batch = WriteBatch(
        id="wb_review_collab",
        tool="gramps_apply_proposal",
        origin="review",
        references={"proposal_id": proposal_id},
    )
    with resolved_context_scope(resolved_a):
        native = await _native_state(ctx_a, batch)
        assert native["proposal"]["status"] == "applied"
        assert "missing" not in native["proposal"]
        assert (
            await _envelope_native_status(ctx_a, object(), batch)
            == "applied"
        )


def tenant_stores_diff_root(ctx: Any) -> Path:
    from gramps_mcp.tenancy import tenant_stores

    return tenant_stores(ctx).diff.root


@pytest.mark.anyio
async def test_review_notification_non_delivery_bounded_wait(
    tmp_path: Path,
) -> None:
    """Tree-X review events reach members only, with a bounded silence check."""

    settings = make_settings(tmp_path)
    ctx_a, resolved_a = make_scope(settings, "alice")
    ctx_b, resolved_b = make_scope(settings, "bob")
    ctx_m, resolved_m = make_scope(settings, "mallory")
    ctx_other, resolved_other = make_scope(
        settings, "alice", tree="tree2"
    )
    store = CollaborationStore(settings, resolved_a.tenant_id)
    store.initialize(resolved_a.user_id)
    store.grant_role(resolved_a.user_id, resolved_b.user_id, "reviewer")
    other_store = CollaborationStore(settings, resolved_other.tenant_id)
    other_store.initialize(resolved_other.user_id)

    bus = TenantSubscriptionBus(mode="per-user")
    for ctx in (ctx_a, ctx_b, ctx_m, ctx_other):
        ctx.request_context.lifespan_context["subscription_bus"] = bus
    seen: dict[str, list[str]] = {
        "alice": [],
        "bob": [],
        "mallory": [],
        "other": [],
    }
    signals = {name: asyncio.Event() for name in seen}

    def listener(name: str) -> Any:
        def on_event(event: Any) -> None:
            seen[name].append(event.uri)
            signals[name].set()

        return on_event

    with resolved_context_scope(resolved_a):
        unsubscribe_a = bus.subscribe(listener("alice"))
    with resolved_context_scope(resolved_b):
        unsubscribe_b = bus.subscribe(listener("bob"))
    with resolved_context_scope(resolved_m):
        unsubscribe_m = bus.subscribe(listener("mallory"))
    with resolved_context_scope(resolved_other):
        unsubscribe_other = bus.subscribe(listener("other"))

    # A local-mode listener lives in the distinct local scope.  A tree-scoped
    # publish must not match it, even if a caller supplies the local bus.
    local_bus = TenantSubscriptionBus(mode="local")
    local_seen: list[str] = []
    local_signal = asyncio.Event()

    def on_local(event: Any) -> None:
        local_seen.append(event.uri)
        local_signal.set()

    unsubscribe_local = local_bus.subscribe(on_local)

    async def assert_silent(name: str, timeout: float = 0.25) -> None:
        baseline = len(seen[name])
        started = time.monotonic()
        with pytest.raises((asyncio.TimeoutError, TimeoutError)):
            await asyncio.wait_for(signals[name].wait(), timeout=timeout)
        elapsed = time.monotonic() - started
        assert elapsed >= timeout * 0.8
        assert len(seen[name]) == baseline

    try:
        with resolved_context_scope(resolved_a):
            created = await review.gramps_propose_create(
                ctx_a,
                "person",
                {
                    "primary_name": {
                        "first_name": "Shared",
                        "surname_list": [{"surname": "Review"}],
                    }
                },
            )
        assert created["proposal"]["status"] == "pending"
        await asyncio.wait_for(signals["alice"].wait(), timeout=1.0)
        await asyncio.wait_for(signals["bob"].wait(), timeout=1.0)
        assert seen["alice"] == ["gramps://review-queue/active"]
        assert seen["bob"] == ["gramps://review-queue/active"]

        # Same-tree non-member and member of another tree stay silent for a
        # full bounded wait.
        await assert_silent("mallory")
        await assert_silent("other")

        # A tree-scoped event cannot be delivered to a local-mode listener.
        scope_bob = NotificationScope(
            "per-user", resolved_a.tenant_id, resolved_b.user_id
        )
        delivered = await publish_scoped(
            scope_bob,
            ResourceUpdated(uri="gramps://review-queue/active"),
            bus=local_bus,
        )
        assert delivered is True
        started = time.monotonic()
        with pytest.raises((asyncio.TimeoutError, TimeoutError)):
            await asyncio.wait_for(local_signal.wait(), timeout=0.25)
        assert time.monotonic() - started >= 0.2
        assert local_seen == []

        # Private proposals notify only their owner, not the other reviewer.
        signals["alice"].clear()
        signals["bob"].clear()
        private = store.create_proposal(
            make_proposal(title="Private"),
            resolved_a.user_id,
            visibility="private",
            private_owner=resolved_a.user_id,
        )
        with resolved_context_scope(resolved_a):
            handled = await collaboration.notify_review_event(
                ctx_a,
                proposal=private,
                action="created",
                uris=["gramps://review-queue/active"],
            )
        assert handled is True
        await asyncio.wait_for(signals["alice"].wait(), timeout=1.0)
        await assert_silent("bob")
        assert seen["mallory"] == []
        assert seen["other"] == []
    finally:
        unsubscribe_a()
        unsubscribe_b()
        unsubscribe_m()
        unsubscribe_other()
        unsubscribe_local()


@pytest.mark.anyio
async def test_diff_preflight_uses_shared_review_backend(
    tmp_path: Path,
) -> None:
    """The diff preflight must resolve proposal state from shared SQLite."""

    settings = make_settings(tmp_path)
    ctx_a, resolved_a = make_scope(settings, "alice")
    ctx_b, resolved_b = make_scope(settings, "bob")
    store = CollaborationStore(settings, resolved_a.tenant_id)
    store.initialize(resolved_a.user_id)
    store.grant_role(resolved_a.user_id, resolved_b.user_id, "reviewer")
    proposal = store.create_proposal(make_proposal(), resolved_a.user_id)

    session = DiffSession(
        id=new_diff_id(),
        status="open",
        created_by="alice",
        source={"kind": "gedcom", "label": "test.ged"},
        base={"tree_id": "tree1"},
    )
    change = Change(
        id=new_change_id(),
        action="update",
        object_type="person",
        handle="p1",
        payload={"primary_name": {"first_name": "Updated"}},
        expected_etag='"v1"',
        selected=True,
        proposal_id=proposal.id,
    )
    session.changes = [change]
    plan = ApplyPlan(
        session_id=session.id,
        revision=1,
        plan_hash="plan-hash",
        operations=[
            PlannedOperation(
                order=0,
                op="update",
                object_type="person",
                handle="p1",
                change_ids=[change.id],
                expected_etag='"v1"',
                payload=change.payload,
            )
        ],
    )
    for ctx in (ctx_a, ctx_b):
        with resolved_context_scope(
            resolved_a if ctx is ctx_a else resolved_b
        ):
            issues, _objects, _etags, _fingerprints = await _preflight(
                ctx, session, plan
            )
        proposal_issues = [
            issue for issue in issues if issue["kind"] == "proposal"
        ]
        assert len(proposal_issues) == 1
        assert proposal_issues[0]["change_id"] == change.id
        assert proposal.id in proposal_issues[0]["message"]

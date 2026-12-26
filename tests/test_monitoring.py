from __future__ import annotations

import hashlib
import hmac
import json
import stat
import time
from dataclasses import replace
from pathlib import Path
from urllib.parse import parse_qs

import anyio
import httpx
import pytest
from mcp.server.mcpserver import MCPServer

import gramps_mcp.monitoring as monitoring
import gramps_mcp.webhooks as webhooks_module
from gramps_mcp.notifications import InMemorySubscriptionBus
from gramps_mcp.client import GrampsApiError, GrampsClient
from gramps_mcp.config import Settings, load_settings
from gramps_mcp.monitor_store import (
    MonitorStore,
    SchemaVersionError,
    TreeIdentityError,
)
from gramps_mcp.monitoring import (
    ChangeMonitor,
    TreeIdentityUnresolvedError,
    fetch_task_snapshot,
    fetch_transactions,
    NoteLookup,
    PrivacyShaper,
    SubscriptionFilter,
    emit_review_status,
    get_monitor_store,
    open_monitor_store,
    resolve_monitor_tree,
    gramps_ack_change_events,
    gramps_create_change_subscription,
    gramps_delete_change_subscription,
    gramps_get_change_subscription,
    gramps_list_change_deliveries,
    gramps_list_change_subscriptions,
    gramps_poll_change_subscription,
    gramps_poll_changes,
    gramps_read_change_events,
    gramps_retry_change_delivery,
    gramps_update_change_subscription,
    make_context,
    normalize_transaction_changes,
    build_task_event,
    changed_tasks,
    poll_subscriptions,
    record_matches,
    record_review_status,
    register_monitor_tools,
    research_log_events,
)
from gramps_mcp.privacy import PrivacyPolicy
from gramps_mcp.research_log import MARKER, build_entry, render_entry
from gramps_mcp.toolsets import (
    MONITOR_LOCAL_WRITE_TOOL_NAMES,
    MONITOR_READ_TOOL_NAMES,
    MONITOR_TOOL_NAMES,
    category_for,
    tool_enabled,
)
from gramps_mcp.webhooks import (
    MAX_DELIVERY_ATTEMPTS,
    PinnedNetworkBackend,
    WebhookValidationError,
    deliver_due_webhooks,
    deliver_webhook,
    next_attempt_after,
    retry_delay,
    sign_webhook,
    validate_webhook_url,
)


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def monitor_env(monkeypatch, tmp_path):
    monkeypatch.setenv("GRAMPS_MCP_CONFIG", str(tmp_path / "missing.env"))
    monkeypatch.setenv("GRAMPS_API_URL", "http://gramps.test")
    monkeypatch.setenv("GRAMPS_USERNAME", "tester")
    monkeypatch.setenv("GRAMPS_PASSWORD", "secret")
    monkeypatch.setenv("GRAMPS_MCP_ENABLE_WRITES", "false")
    monkeypatch.setenv("GRAMPS_MCP_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("GRAMPS_MCP_MONITOR_DB", str(tmp_path / "monitor.sqlite3"))
    monkeypatch.setenv("GRAMPS_MCP_MONITOR_POLL_INTERVAL", "0")
    monkeypatch.setenv("GRAMPS_MCP_WEBHOOK_ALLOW_PRIVATE", "true")
    for name in (
        "GRAMPS_ACCESS_TOKEN",
        "GRAMPS_API_TOKEN",
        "GRAMPS_REFRESH_TOKEN",
        "GRAMPS_MCP_TREE_ID",
        "GRAMPS_MCP_SEMANTIC_TREE_ID",
        "GRAMPS_MCP_MONITOR_MAX_SUBSCRIPTIONS",
        "GRAMPS_MCP_MONITOR_RETENTION_EVENTS",
        "GRAMPS_MCP_WEBHOOK_TIMEOUT",
        "GRAMPS_MCP_WEBHOOK_ALLOWED_HOSTS",
    ):
        monkeypatch.delenv(name, raising=False)
    return tmp_path


def make_settings(tmp_path: Path, **overrides) -> Settings:
    settings = load_settings()
    values = {
        "access_token": "token",
        "username": None,
        "password": None,
        "cache_ttl": 0,
        "monitor_db_path": tmp_path / "monitor.sqlite3",
        "monitor_db_path_explicit": True,
        "monitor_poll_interval": 0,
    }
    values.update(overrides)
    return replace(settings, **values)


def make_store(tmp_path: Path, tree_id: str = "tree-1") -> MonitorStore:
    store = MonitorStore(tmp_path / "monitor.sqlite3")
    store.initialize(tree_id)
    return store


def make_client(settings: Settings, handler) -> GrampsClient:
    return GrampsClient(settings, transport=httpx.MockTransport(handler))


def person(handle="p1", *, private=False, **extra):
    record = {
        "_class": "Person",
        "handle": handle,
        "gramps_id": "I1",
        "gender": 1,
        "private": private,
        "primary_name": {
            "first_name": "Alice",
            "surname_list": [{"surname": "Example"}],
        },
    }
    record.update(extra)
    return record


def note(handle="n1", text="Note", *, private=False, gramps_id="N1"):
    return {
        "_class": "Note",
        "handle": handle,
        "gramps_id": gramps_id,
        "private": private,
        "text": {"string": text},
    }


def change(cls, handle, *, old=None, new=None, change_type=None):
    payload = {"_class": cls, "handle": handle}
    if change_type is None:
        if old is None and new is not None:
            change_type = "add"
        elif old is not None and new is None:
            change_type = "delete"
        else:
            change_type = "update"
    payload["type"] = change_type
    if old is not None:
        payload["old"] = old
    if new is not None:
        payload["new"] = new
    return payload


def transaction(transaction_id, changes, *, user="alice"):
    return {
        "id": transaction_id,
        "user": user,
        "timestamp": 1_700_000_000 + transaction_id,
        "changes": changes,
    }


class Api:
    """Small in-memory Gramps Web double for monitoring tests."""

    def __init__(self):
        self.transactions: list[dict] = []
        self.records: dict[str, dict] = {}
        self.tasks: list[dict] = []
        self.tasks_supported = True
        self.living: dict[str, bool | None] = {}
        self.requests: list[httpx.Request] = []

    def add_record(self, record: dict) -> None:
        self.records[record["handle"]] = record

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path == "/api/transactions/history/":
            return self._transactions(request)
        if path == "/api/tasks/":
            if not self.tasks_supported:
                return httpx.Response(404, json={"message": "not found"})
            return httpx.Response(200, json=list(self.tasks))
        if path == "/api/trees/-":
            return httpx.Response(200, json={"uuid": "tree-1"})
        if path == "/api/trees/":
            return httpx.Response(200, json=[{"uuid": "tree-1"}])
        if path.startswith("/api/living/"):
            handle = path.rsplit("/", 1)[-1]
            if path.endswith("/dates"):
                return httpx.Response(200, json={"death": "1900-01-01"})
            if handle not in self.living:
                return httpx.Response(404, json={"message": "unknown"})
            return httpx.Response(200, json={"living": self.living[handle]})
        for object_type, collection in (
            ("person", "people"),
            ("family", "families"),
            ("event", "events"),
            ("place", "places"),
            ("source", "sources"),
            ("citation", "citations"),
            ("note", "notes"),
            ("media", "media"),
            ("repository", "repositories"),
            ("tag", "tags"),
        ):
            if path == f"/api/{collection}/":
                handles = parse_qs(request.url.query.decode()).get("handles")
                items = [
                    record
                    for record in self.records.values()
                    if record.get("_class", "").lower() == object_type
                ]
                if handles:
                    wanted = set(handles[0].split(","))
                    items = [
                        record for record in items if record.get("handle") in wanted
                    ]
                return httpx.Response(
                    200,
                    json=[
                        {
                            "handle": record.get("handle"),
                            "private": record.get("private") is True,
                        }
                        for record in items
                    ],
                )
            if path.startswith(f"/api/{collection}/"):
                handle = path.rsplit("/", 1)[-1]
                record = self.records.get(handle)
                if record is None:
                    return httpx.Response(404, json={"message": "not found"})
                return httpx.Response(200, json=record)
        return httpx.Response(404, json={"message": path})

    def _transactions(self, request: httpx.Request) -> httpx.Response:
        params = request.url.params
        sort = params.get("sort", "id")
        after = int(params.get("after_id", "0"))
        include_old = params.get("old") == "true"
        include_new = params.get("new") == "true"
        items = sorted(
            (item for item in self.transactions if item["id"] > after),
            key=lambda item: item["id"],
            reverse=sort == "-id",
        )
        page = int(params.get("page", "1"))
        pagesize = int(params.get("pagesize", "100"))
        selected = items[(page - 1) * pagesize : page * pagesize]
        payload = []
        for item in selected:
            copied = {key: value for key, value in item.items() if key != "changes"}
            changes = []
            for entry in item.get("changes", []):
                change_copy = {
                    key: value
                    for key, value in entry.items()
                    if key not in {"old", "new"}
                }
                if include_old and "old" in entry:
                    change_copy["old"] = entry["old"]
                if include_new and "new" in entry:
                    change_copy["new"] = entry["new"]
                changes.append(change_copy)
            copied["changes"] = changes
            payload.append(copied)
        return httpx.Response(
            200,
            json=payload,
            headers={"X-Total-Count": str(len(items))},
        )


def make_ctx(settings, api, store=None, bus=None):
    client = make_client(settings, api.handler)
    return make_context(client, settings, store=store, bus=bus)


# -- configuration and toolsets -------------------------------------------


def test_monitor_config_defaults_and_overrides(monitor_env, monkeypatch):
    settings = load_settings()
    assert settings.monitor_poll_interval == 0
    assert settings.monitor_max_subscriptions == 100
    assert settings.monitor_retention_events == 1000
    assert settings.webhook_timeout == 10
    assert settings.webhook_allowed_hosts == ()
    assert settings.webhook_allow_private is True
    assert settings.monitor_db_path == monitor_env / "monitor.sqlite3"
    assert settings.monitor_db_path_explicit is True

    monkeypatch.delenv("GRAMPS_MCP_MONITOR_DB")
    monkeypatch.setenv("GRAMPS_MCP_DATA_DIR", str(monitor_env / "data"))
    derived = load_settings()
    assert derived.monitor_db_path_explicit is False
    assert derived.monitor_db_path.parent == monitor_env / "data"
    assert derived.monitor_db_path.name.startswith("monitor-")
    assert derived.monitor_db_path.suffix == ".sqlite3"
    first = derived.monitor_path_for_tree("tree-a")
    second = derived.monitor_path_for_tree("tree-b")
    assert first != second
    assert first.name.startswith("monitor-")

    monkeypatch.setenv("GRAMPS_MCP_MONITOR_MAX_SUBSCRIPTIONS", "3")
    monkeypatch.setenv("GRAMPS_MCP_MONITOR_RETENTION_EVENTS", "25")
    monkeypatch.setenv("GRAMPS_MCP_WEBHOOK_TIMEOUT", "2.5")
    monkeypatch.setenv(
        "GRAMPS_MCP_WEBHOOK_ALLOWED_HOSTS", "Hooks.Example, backup.example:8443"
    )
    monkeypatch.setenv("GRAMPS_MCP_MONITOR_POLL_INTERVAL", "15")
    overridden = load_settings()
    assert overridden.monitor_max_subscriptions == 3
    assert overridden.monitor_retention_events == 25
    assert overridden.webhook_timeout == 2.5
    assert overridden.webhook_allowed_hosts == (
        "hooks.example",
        "backup.example:8443",
    )
    assert overridden.monitor_poll_interval == 15


def test_monitor_toolset_category_and_gating():
    for name in MONITOR_TOOL_NAMES:
        assert category_for(name, frozenset()) == "monitor"
    for name in MONITOR_TOOL_NAMES:
        assert tool_enabled(
            name,
            toolsets=frozenset({"monitor"}),
            writes_enabled=False,
            admin_enabled=False,
            extra_write_names=frozenset(),
        )
        assert tool_enabled(
            name,
            toolsets=frozenset({"all"}),
            writes_enabled=False,
            admin_enabled=False,
            extra_write_names=frozenset(),
        )
        assert not tool_enabled(
            name,
            toolsets=frozenset({"core"}),
            writes_enabled=False,
            admin_enabled=False,
            extra_write_names=frozenset(),
        )
        assert not tool_enabled(
            name,
            toolsets=frozenset({"writes"}),
            writes_enabled=True,
            admin_enabled=False,
            extra_write_names=frozenset(),
        )
    assert MONITOR_READ_TOOL_NAMES | MONITOR_LOCAL_WRITE_TOOL_NAMES == (
        MONITOR_TOOL_NAMES
    )


def test_monitor_tool_registration_and_annotations():
    server = MCPServer(name="monitor-test")
    register_monitor_tools(
        server,
        toolsets=frozenset({"monitor"}),
        writes_enabled=False,
    )
    tools = {tool.name: tool for tool in anyio.run(server.list_tools)}
    assert set(tools) == MONITOR_TOOL_NAMES
    assert tools["gramps_poll_changes"].annotations.read_only_hint is True
    assert tools["gramps_list_change_deliveries"].annotations.read_only_hint is True
    assert (
        tools["gramps_create_change_subscription"].annotations.read_only_hint is False
    )
    assert (
        tools["gramps_create_change_subscription"].annotations.idempotent_hint is False
    )

    gated = MCPServer(name="monitor-gated")
    register_monitor_tools(
        gated,
        toolsets=frozenset({"core"}),
        writes_enabled=False,
    )
    assert anyio.run(gated.list_tools) == []


# -- store -----------------------------------------------------------------


def test_monitor_store_subscription_crud_and_permissions(tmp_path):
    root = tmp_path / "private-data"
    store = MonitorStore(root / "monitor.sqlite3")
    store.initialize("tree-1")
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600
    assert stat.S_IMODE(root.stat().st_mode) == 0o700

    created = store.create_subscription(
        name="Research", filter_json='{"include_review": true}'
    )
    assert created["id"].startswith("chg_")
    assert store.count_subscriptions() == 1
    fetched = store.get_subscription(created["id"])
    assert fetched is not None
    assert fetched["name"] == "Research"
    assert fetched["transaction_cursor"] == 0

    updated = store.update_subscription(
        created["id"],
        name="Renamed",
        enabled=False,
        transaction_cursor=12,
        last_error="temporary",
    )
    assert updated is not None
    assert updated["name"] == "Renamed"
    assert updated["enabled"] is False
    assert updated["transaction_cursor"] == 12
    assert updated["last_error"] == "temporary"
    assert store.update_subscription("chg_missing", name="x") is None
    assert store.delete_subscription(created["id"]) is True
    assert store.delete_subscription(created["id"]) is False
    assert store.count_subscriptions() == 0


def test_monitor_store_tree_identity_and_schema_version(tmp_path):
    store = make_store(tmp_path)
    with pytest.raises(TreeIdentityError):
        store.initialize("tree-2")
    with store.connect(write=True) as connection:
        store.set_meta(connection, "schema_version", "99")
    with pytest.raises(SchemaVersionError):
        store.initialize("tree-1")


def test_monitor_store_event_dedupe_cursor_and_read_ack(tmp_path):
    store = make_store(tmp_path)
    subscription = store.create_subscription(name="Changes", filter_json="{}")
    event = {
        "event_id": "evt_one",
        "kind": "record.added",
        "occurred_at": "2026-01-01T00:00:00+00:00",
        "transaction_id": 1,
        "object": {"type": "person", "handle": "p1"},
        "change_type": "add",
    }
    first = store.commit_poll(
        [
            {
                "subscription_id": subscription["id"],
                "events": [{"event": event, "dedupe_key": "one"}],
                "transaction_cursor": 1,
            }
        ]
    )
    assert [item["event_id"] for item in first[subscription["id"]]] == ["evt_one"]
    second = store.commit_poll(
        [
            {
                "subscription_id": subscription["id"],
                "events": [{"event": event, "dedupe_key": "one"}],
                "transaction_cursor": 2,
            }
        ]
    )
    assert second[subscription["id"]] == []
    stored = store.get_subscription(subscription["id"])
    assert stored["transaction_cursor"] == 2
    assert store.pending_count(subscription["id"]) == 1

    read = store.read_events(subscription["id"])
    assert read["count"] == 1
    assert read["events"][0]["id"] == 1
    assert read["truncated"] is False
    assert store.get_subscription(subscription["id"])["read_cursor"] == 0

    acked = store.ack_events(subscription["id"], 1)
    assert acked["read_cursor"] == 1
    assert acked["advanced"] is True
    again = store.ack_events(subscription["id"], 1)
    assert again["advanced"] is False
    backwards = store.ack_events(subscription["id"], 0)
    assert backwards["read_cursor"] == 1


def test_monitor_store_shared_event_object_gets_per_subscription_ids(tmp_path):
    store = make_store(tmp_path)
    first = store.create_subscription(name="First", filter_json="{}")
    second = store.create_subscription(name="Second", filter_json="{}")
    event = {
        "event_id": "evt_shared",
        "kind": "record.added",
        "occurred_at": "2026-01-01T00:00:00+00:00",
    }
    inserted = store.commit_poll(
        [
            {
                "subscription_id": first["id"],
                "events": [{"event": event, "dedupe_key": "same"}],
            },
            {
                "subscription_id": second["id"],
                "events": [{"event": event, "dedupe_key": "same"}],
            },
        ]
    )
    assert len(inserted[first["id"]]) == 1
    assert len(inserted[second["id"]]) == 1
    assert inserted[first["id"]][0]["event_id"] != inserted[second["id"]][0]["event_id"]


def test_monitor_store_retention_and_truncated_read(tmp_path):
    store = make_store(tmp_path)
    subscription = store.create_subscription(name="Keep", filter_json="{}")
    events = []
    for number in range(1, 6):
        events.append(
            {
                "event": {
                    "event_id": f"evt_{number}",
                    "kind": "record.updated",
                    "occurred_at": "2026-01-01T00:00:00+00:00",
                    "transaction_id": number,
                },
                "dedupe_key": f"key-{number}",
            }
        )
    store.commit_poll(
        [
            {
                "subscription_id": subscription["id"],
                "events": events,
                "transaction_cursor": 5,
            }
        ],
        retention=3,
    )
    read = store.read_events(subscription["id"], after_event_id=0)
    assert read["truncated"] is True
    assert read["oldest_event_id"] == 3
    assert [event["id"] for event in read["events"]] == [3, 4, 5]
    assert read["has_more"] is False


def test_monitor_store_delivery_lifecycle(tmp_path):
    store = make_store(tmp_path)
    subscription = store.create_subscription(
        name="Hook",
        filter_json="{}",
        webhook_url="http://127.0.0.1:9/hook",
        webhook_secret="secret",
    )
    event = {
        "event_id": "evt_hook",
        "kind": "record.added",
        "occurred_at": "2026-01-01T00:00:00+00:00",
    }
    store.commit_poll(
        [
            {
                "subscription_id": subscription["id"],
                "events": [{"event": event, "dedupe_key": "hook"}],
                "enqueue_webhook": True,
            }
        ]
    )
    deliveries = store.list_deliveries(subscription_id=subscription["id"])
    assert len(deliveries) == 1
    delivery = deliveries[0]
    assert delivery["status"] == "pending"
    assert delivery["attempts"] == 0
    assert store.delivery_counts(subscription["id"]) == {
        "pending": 1,
        "total": 1,
    }

    now = time.time()
    due = store.due_deliveries(now + 1)
    assert [item["id"] for item in due] == [delivery["id"]]
    assert store.claim_delivery(delivery["id"]) is True
    assert store.claim_delivery(delivery["id"]) is False
    retrying = store.mark_delivery(
        delivery["id"],
        status="pending",
        attempts=1,
        next_attempt_at=now + 30,
        last_error="HTTP 500",
    )
    assert retrying["status"] == "pending"
    assert store.due_deliveries(now + 1) == []
    assert len(store.due_deliveries(now + 31)) == 1

    dead = store.mark_delivery(
        delivery["id"], status="dead", attempts=10, last_error="gave up"
    )
    assert dead["status"] == "dead"
    requeued = store.retry_delivery(delivery["id"])
    assert requeued["status"] == "pending"
    assert requeued["attempts"] == 0


# -- normalization and stateless polling ----------------------------------


def test_transaction_normalization_and_filters():
    transactions = [
        transaction(
            2,
            [
                change("Person", "p1", new=person("p1")),
                change(
                    "Note",
                    "n1",
                    old=note("n1", "old"),
                    new=note("n1", "new"),
                ),
                change("Source", "s1", old={"handle": "s1"}, change_type="delete"),
            ],
            user="bob",
        )
    ]
    normalized = normalize_transaction_changes(transactions)
    assert [item.change_type for item in normalized] == [
        "add",
        "update",
        "delete",
    ]
    assert [item.object_type for item in normalized] == [
        "person",
        "note",
        "source",
    ]
    assert all(item.user == "bob" for item in normalized)
    assert normalized[0].gramps_id == "I1"

    filters = SubscriptionFilter(
        object_types=["person"],
        change_types=["add"],
        handles=["p1"],
        users=["bob"],
    )
    assert record_matches(normalized[0], filters)
    assert not record_matches(normalized[1], filters)
    assert not record_matches(normalized[0], SubscriptionFilter(users=["alice"]))
    assert not record_matches(normalized[0], SubscriptionFilter(handles=["other"]))


def test_real_gramps_transaction_shape():
    """Gramps Web returns obj_class/obj_handle/trans_type/*_data fields."""

    transactions = [
        {
            "id": 7,
            "connection": {"user": {"name": "alice"}},
            "timestamp": 1_700_000_000,
            "changes": [
                {
                    "obj_class": "Note",
                    "obj_handle": "n1",
                    "trans_type": 0,
                    "old_data": {},
                    "new_data": note("n1", "body"),
                },
                {
                    "obj_class": "Person",
                    "obj_handle": "p1",
                    "trans_type": 1,
                    "old_data": person("p1"),
                    "new_data": person("p1", private=True),
                },
                {
                    "obj_class": "Source",
                    "obj_handle": "s1",
                    "trans_type": 2,
                    "old_data": {
                        "_class": "Source",
                        "handle": "s1",
                        "gramps_id": "S1",
                    },
                    "new_data": {},
                },
                {
                    # Reference-link row; not a record change.
                    "obj_class": "7",
                    "obj_handle": "p1",
                    "trans_type": 0,
                    "old_data": {},
                    "new_data": ["p1", "Person", "n1", "Note"],
                },
            ],
        }
    ]
    normalized = normalize_transaction_changes(transactions)
    assert [(item.object_type, item.change_type) for item in normalized] == [
        ("note", "add"),
        ("person", "update"),
        ("source", "delete"),
    ]
    assert [item.handle for item in normalized] == ["n1", "p1", "s1"]
    assert all(item.user == "alice" for item in normalized)
    assert normalized[0].new is not None
    assert normalized[0].new["text"]["string"] == "body"


@pytest.mark.anyio
async def test_stateless_poll_and_cursor_initialization(monitor_env):
    settings = make_settings(monitor_env)
    api = Api()
    api.transactions = [
        transaction(1, [change("Person", "p1", new=person("p1"))]),
        transaction(
            2,
            [change("Note", "n1", old=note("n1", "a"), new=note("n1", "b"))],
        ),
        transaction(3, [change("Source", "s1", old={"handle": "s1"})]),
    ]
    ctx = make_ctx(settings, api)

    initialized = await gramps_poll_changes(ctx)
    assert initialized["events"] == []
    assert initialized["next_after_id"] == 3

    result = await gramps_poll_changes(ctx, after_id=0)
    assert [event["kind"] for event in result["events"]] == [
        "record.added",
        "record.updated",
        "record.deleted",
    ]
    assert result["next_after_id"] == 3
    assert result["has_more"] is False
    history_requests = [
        request
        for request in api.requests
        if request.url.path == "/api/transactions/history/"
    ]
    assert history_requests[-1].url.params["old"] == "false"
    assert history_requests[-1].url.params["new"] == "false"

    people_only = await gramps_poll_changes(ctx, after_id=0, object_types=["person"])
    assert [event["object"]["type"] for event in people_only["events"]] == ["person"]


@pytest.mark.anyio
async def test_fetch_transactions_bounds(monitor_env):
    settings = make_settings(monitor_env)
    api = Api()
    api.transactions = [transaction(1, []), transaction(2, []), transaction(3, [])]
    client = make_client(settings, api.handler)
    batch, has_more, _ = await fetch_transactions(
        client,
        after_id=0,
        include_old=False,
        include_new=False,
        max_transactions=2,
    )
    assert [item["id"] for item in batch] == [1, 2]
    assert has_more is True

    batch, has_more, _ = await fetch_transactions(
        client,
        after_id=0,
        include_old=False,
        include_new=False,
        max_transactions=3,
    )
    assert [item["id"] for item in batch] == [1, 2, 3]
    assert has_more is False


@pytest.mark.anyio
async def test_stateless_poll_limit_stops_at_transaction_boundary(monitor_env):
    settings = make_settings(monitor_env)
    api = Api()
    api.transactions = [
        transaction(1, [change("Person", "p1", new=person("p1"))]),
        transaction(2, [change("Person", "p2", new=person("p2"))]),
    ]
    ctx = make_ctx(settings, api)
    result = await gramps_poll_changes(ctx, after_id=0, limit=1)
    assert [event["transaction_id"] for event in result["events"]] == [1]
    assert result["next_after_id"] == 1
    assert result["has_more"] is True


# -- subscription tools and polling ---------------------------------------


@pytest.mark.anyio
async def test_subscription_crud_start_positions_and_secret(monitor_env):
    settings = make_settings(monitor_env)
    api = Api()
    api.transactions = [transaction(7, [])]
    store = make_store(monitor_env)
    ctx = make_ctx(settings, api, store=store)

    latest = await gramps_create_change_subscription(ctx, "Latest")
    latest_sub = latest["subscription"]
    assert latest_sub["transaction_cursor"] == 7
    assert latest_sub["webhook_secret_set"] is False
    assert latest["webhook_secret"] is None

    beginning = await gramps_create_change_subscription(
        ctx, "Beginning", start="beginning"
    )
    assert beginning["subscription"]["transaction_cursor"] == 0
    explicit = await gramps_create_change_subscription(ctx, "Explicit", after_id=4)
    assert explicit["subscription"]["transaction_cursor"] == 4

    created = await gramps_create_change_subscription(
        ctx,
        "Webhook",
        webhook_url="http://127.0.0.1:9/hook",
        include_payload=True,
    )
    assert created["webhook_secret"]
    assert created["subscription"]["webhook_secret_set"] is True
    assert "webhook_secret" not in created["subscription"]
    fetched = await gramps_get_change_subscription(ctx, created["subscription"]["id"])
    assert "webhook_secret" not in fetched["subscription"]
    assert fetched["subscription"]["deliveries"]["total"] == 0

    rotated = await gramps_update_change_subscription(
        ctx,
        created["subscription"]["id"],
        rotate_webhook_secret=True,
        enabled=False,
        review_statuses=["approved"],
    )
    assert rotated["webhook_secret"]
    assert rotated["webhook_secret"] != created["webhook_secret"]
    assert rotated["subscription"]["enabled"] is False
    assert rotated["subscription"]["filter"]["review_statuses"] == ["approved"]

    removed = await gramps_update_change_subscription(
        ctx, created["subscription"]["id"], remove_webhook=True
    )
    assert removed["subscription"]["webhook_url"] is None
    assert removed["subscription"]["webhook_secret_set"] is False

    listed = await gramps_list_change_subscriptions(ctx)
    assert listed["count"] == 4
    deleted = await gramps_delete_change_subscription(
        ctx, created["subscription"]["id"]
    )
    assert deleted["deleted"] is True
    assert (await gramps_list_change_subscriptions(ctx))["count"] == 3


@pytest.mark.anyio
async def test_poll_advances_cursor_over_empty_transactions(monitor_env):
    settings = make_settings(monitor_env)
    api = Api()
    api.transactions = [
        transaction(1, []),
        transaction(2, [change("Person", "p1", new=person("p1"))]),
        transaction(3, []),
    ]
    store = make_store(monitor_env)
    subscription = store.create_subscription(
        name="Changes", filter_json="{}", transaction_cursor=0
    )
    ctx = make_ctx(settings, api, store=store)
    result = await gramps_poll_change_subscription(
        ctx, subscription["id"], deliver_webhooks=False
    )
    assert result["events"] == 1
    assert result["next_after_id"] == 3
    assert store.get_subscription(subscription["id"])["transaction_cursor"] == 3

    stateless = await gramps_poll_changes(ctx, after_id=0)
    assert stateless["next_after_id"] == 3


@pytest.mark.anyio
async def test_fanout_respects_each_subscription_cursor(monitor_env):
    settings = make_settings(monitor_env)
    api = Api()
    api.transactions = [
        transaction(1, [change("Person", "p1", new=person("p1"))]),
        transaction(2, [change("Person", "p2", new=person("p2"))]),
        transaction(3, [change("Person", "p3", new=person("p3"))]),
    ]
    store = make_store(monitor_env)
    first = store.create_subscription(
        name="From start", filter_json="{}", transaction_cursor=0
    )
    second = store.create_subscription(
        name="From two", filter_json="{}", transaction_cursor=2
    )
    ctx = make_ctx(settings, api, store=store)
    result = await poll_subscriptions(ctx, store)
    assert result["events"] == 4
    assert store.get_subscription(first["id"])["transaction_cursor"] == 3
    assert store.get_subscription(second["id"])["transaction_cursor"] == 3
    assert store.read_events(first["id"])["count"] == 3
    assert [
        event["transaction_id"] for event in store.read_events(second["id"])["events"]
    ] == [3]


@pytest.mark.anyio
async def test_subscription_limit(monitor_env, monkeypatch):
    monkeypatch.setenv("GRAMPS_MCP_MONITOR_MAX_SUBSCRIPTIONS", "1")
    settings = make_settings(monitor_env)
    api = Api()
    store = make_store(monitor_env)
    ctx = make_ctx(settings, api, store=store)
    await gramps_create_change_subscription(ctx, "One")
    with pytest.raises(Exception, match="limit"):
        await gramps_create_change_subscription(ctx, "Two")


@pytest.mark.anyio
async def test_subscription_poll_dedupes_and_advances_cursor(monitor_env):
    settings = make_settings(monitor_env)
    api = Api()
    api.transactions = [
        transaction(1, [change("Person", "p1", new=person("p1"))]),
        transaction(2, [change("Note", "n1", new=note("n1", "new"))]),
    ]
    store = make_store(monitor_env)
    subscription = store.create_subscription(
        name="Changes", filter_json="{}", transaction_cursor=0
    )
    ctx = make_ctx(settings, api, store=store)

    first = await gramps_poll_change_subscription(
        ctx, subscription["id"], deliver_webhooks=False
    )
    assert first["events"] == 2
    assert first["next_after_id"] == 2
    assert store.get_subscription(subscription["id"])["transaction_cursor"] == 2
    assert store.get_subscription(subscription["id"])["last_polled_at"]

    second = await gramps_poll_change_subscription(
        ctx, subscription["id"], deliver_webhooks=False
    )
    assert second["events"] == 0
    events = await gramps_read_change_events(ctx, subscription["id"])
    assert events["count"] == 2


# -- privacy shaping -------------------------------------------------------


@pytest.mark.anyio
async def test_payload_redaction_private_living_and_unknown(monitor_env):
    settings = make_settings(monitor_env)
    api = Api()
    private_person = person("p_private", private=True)
    living_person = person("p_living")
    unknown_person = person("p_unknown")
    api.living = {"p_living": True, "p_unknown": None}
    api.transactions = [
        transaction(
            1,
            [
                change("Person", "p_private", new=private_person),
                change("Person", "p_living", new=living_person),
                change("Person", "p_unknown", new=unknown_person),
            ],
        )
    ]
    store = make_store(monitor_env)
    filters = SubscriptionFilter(include_payload=True)
    subscription = store.create_subscription(
        name="Payloads",
        filter_json=filters.model_dump_json(),
        transaction_cursor=0,
    )
    ctx = make_ctx(settings, api, store=store)
    await gramps_poll_change_subscription(
        ctx, subscription["id"], deliver_webhooks=False
    )
    events = store.read_events(subscription["id"])["events"]
    by_handle = {event["object"]["handle"]: event for event in events}
    assert by_handle["p_private"]["payload_omitted"] == "private"
    assert "payload" not in by_handle["p_private"]
    assert by_handle["p_living"]["payload_omitted"] == "living"
    assert by_handle["p_unknown"]["payload_omitted"] == "living"


@pytest.mark.anyio
async def test_payload_private_references_and_include_all(monitor_env):
    settings = make_settings(monitor_env)
    api = Api()
    api.add_record(note("n_private", "secret", private=True))
    api.add_record(note("n_public", "public"))
    record = person(
        "p1",
        note_list=["n_private", "n_public"],
        private=False,
    )
    api.transactions = [transaction(1, [change("Person", "p1", new=record)])]
    store = make_store(monitor_env)
    filters = SubscriptionFilter(
        include_payload=True,
        policy=PrivacyPolicy(living="include_all"),
    )
    subscription = store.create_subscription(
        name="Refs",
        filter_json=filters.model_dump_json(),
        transaction_cursor=0,
    )
    ctx = make_ctx(settings, api, store=store)
    await gramps_poll_change_subscription(
        ctx, subscription["id"], deliver_webhooks=False
    )
    event = store.read_events(subscription["id"])["events"][0]
    assert event["payload"]["new"]["note_list"] == ["n_public"]

    open_policy = SubscriptionFilter(
        include_payload=True,
        policy=PrivacyPolicy(include_private=True, living="include_all"),
    )
    subscription2 = store.create_subscription(
        name="Open",
        filter_json=open_policy.model_dump_json(),
        transaction_cursor=0,
    )
    await gramps_poll_change_subscription(
        ctx, subscription2["id"], deliver_webhooks=False
    )
    event2 = store.read_events(subscription2["id"])["events"][0]
    assert event2["payload"]["new"]["note_list"] == [
        "n_private",
        "n_public",
    ]


@pytest.mark.anyio
async def test_payload_too_large_and_lookup_budget(monitor_env):
    settings = make_settings(monitor_env)
    api = Api()
    huge = note("n_huge", "x" * (65 * 1024))
    api.transactions = [transaction(1, [change("Note", "n_huge", new=huge)])]
    store = make_store(monitor_env)
    filters = SubscriptionFilter(include_payload=True)
    subscription = store.create_subscription(
        name="Large",
        filter_json=filters.model_dump_json(),
        transaction_cursor=0,
    )
    ctx = make_ctx(settings, api, store=store)
    await gramps_poll_change_subscription(
        ctx, subscription["id"], deliver_webhooks=False
    )
    event = store.read_events(subscription["id"])["events"][0]
    assert event["payload_omitted"] == "too_large"

    shaper = PrivacyShaper(ctx, PrivacyPolicy(living="include_all"), budget=1)
    first, first_omitted = await shaper.shape("note", None, note("n1", "one"))
    second, second_omitted = await shaper.shape("note", None, note("n2", "two"))
    assert first is not None and first_omitted is None
    assert second is None
    assert second_omitted == "privacy_lookup_budget"


# -- research log ----------------------------------------------------------


def research_note(handle, entry, *, private=False):
    return note(handle, render_entry(entry), private=private)


@pytest.mark.anyio
async def test_research_log_add_update_remove_and_malformed(monitor_env):
    settings = make_settings(monitor_env)
    api = Api()
    entry = build_entry(
        objective="Find the mill",
        result="found",
        findings="A mill appears in the 1850 census.",
        conclusion="Likely the right family.",
        next_steps=["Check land records"],
    )
    updated = build_entry(
        objective="Find the mill",
        result="partial",
        findings="Census and a map.",
        entry_id=entry["entry_id"],
        created_at=entry["created_at"],
    )
    api.transactions = [
        transaction(
            1,
            [
                change(
                    "Note",
                    "n_add",
                    new=research_note("n_add", entry),
                ),
                change(
                    "Note",
                    "n_update",
                    old=research_note("n_update", entry),
                    new=research_note("n_update", updated),
                ),
                change(
                    "Note",
                    "n_remove",
                    old=research_note("n_remove", entry),
                    new=note("n_remove", "plain note"),
                ),
                change(
                    "Note",
                    "n_bad",
                    new=note("n_bad", f"{MARKER}\n{{not json"),
                ),
            ],
        )
    ]
    normalized = normalize_transaction_changes(api.transactions)
    filters = SubscriptionFilter(include_research_log=True)
    lookup = NoteLookup(make_client(settings, api.handler))
    kinds = []
    warnings = []
    for item in normalized:
        events, found_warnings = await research_log_events(
            item, filters, note_lookup=lookup
        )
        kinds.extend(event["kind"] for event, _ in events)
        warnings.extend(found_warnings)
    assert kinds == [
        "research_log.added",
        "research_log.updated",
        "research_log.removed",
    ]
    assert any("Malformed" in warning for warning in warnings)

    private_filters = SubscriptionFilter(
        include_research_log=True, include_payload=True
    )
    private_change = normalize_transaction_changes(
        [
            transaction(
                2,
                [
                    change(
                        "Note",
                        "n_private",
                        new=research_note("n_private", entry, private=True),
                    )
                ],
            )
        ]
    )[0]
    private_events, _ = await research_log_events(
        private_change, private_filters, note_lookup=lookup
    )
    event = private_events[0][0]
    assert event["research_log"]["objective"] is None
    assert event["payload_omitted"] == "private"


@pytest.mark.anyio
async def test_research_log_payload_and_result_filter(monitor_env):
    settings = make_settings(monitor_env)
    api = Api()
    entry = build_entry(
        objective="Objective",
        result="not_found",
        findings="Nothing here",
        conclusion="Try another county",
        next_steps=["Check probate"],
    )
    change_item = normalize_transaction_changes(
        [
            transaction(
                1,
                [
                    change(
                        "Note",
                        "n1",
                        new=research_note("n1", entry),
                    )
                ],
            )
        ]
    )[0]
    lookup = NoteLookup(make_client(settings, api.handler))
    events, _ = await research_log_events(
        change_item,
        SubscriptionFilter(include_research_log=True, include_payload=True),
        note_lookup=lookup,
    )
    event = events[0][0]
    assert event["research_log"]["objective"] == "Objective"
    assert event["payload"] == {
        "findings": "Nothing here",
        "conclusion": "Try another county",
        "next_steps": ["Check probate"],
    }

    filtered, _ = await research_log_events(
        change_item,
        SubscriptionFilter(
            include_research_log=True,
            research_log_results=["found"],
        ),
        note_lookup=lookup,
    )
    assert filtered == []


# -- tasks -----------------------------------------------------------------


@pytest.mark.anyio
async def test_task_snapshot_status_change_and_unsupported(monitor_env):
    settings = make_settings(monitor_env)
    api = Api()
    api.tasks = [
        {
            "id": "task-1",
            "name": "Import",
            "status": "running",
            "state": {"progress": 10},
            "user_name": "alice",
        }
    ]
    store = make_store(monitor_env)
    filters = SubscriptionFilter(include_tasks=True)
    subscription = store.create_subscription(
        name="Tasks",
        filter_json=filters.model_dump_json(),
        transaction_cursor=0,
    )
    ctx = make_ctx(settings, api, store=store)
    first = await gramps_poll_change_subscription(
        ctx, subscription["id"], deliver_webhooks=False
    )
    assert first["events"] == 0
    assert store.get_task_states()["task-1"]["status"] == "running"

    api.tasks = [
        {
            "id": "task-1",
            "name": "Import",
            "status": "completed",
            "state": {"progress": 100},
            "user_name": "alice",
        }
    ]
    second = await gramps_poll_change_subscription(
        ctx, subscription["id"], deliver_webhooks=False
    )
    assert second["events"] == 1
    event = store.read_events(subscription["id"])["events"][0]
    assert event["kind"] == "task.status"
    assert event["task"]["previous_status"] == "running"
    assert event["task"]["status"] == "completed"
    assert event["task"]["state"] == {"progress": 100}

    api.tasks_supported = False
    api.transactions = [transaction(1, [change("Person", "p1", new=person("p1"))])]
    other = store.create_subscription(
        name="Tasks unsupported", filter_json=filters.model_dump_json()
    )
    third = await gramps_poll_change_subscription(
        ctx, other["id"], deliver_webhooks=False
    )
    assert third["events"] == 1
    assert any("not supported" in warning for warning in third["warnings"])


# -- review events ---------------------------------------------------------


@pytest.mark.anyio
async def test_review_events_and_bus_notification(monitor_env):
    settings = make_settings(monitor_env)
    api = Api()
    store = make_store(monitor_env)
    enabled = store.create_subscription(
        name="Review",
        filter_json=SubscriptionFilter(include_review=True).model_dump_json(),
    )
    disabled = store.create_subscription(
        name="No review",
        filter_json=SubscriptionFilter(include_review=False).model_dump_json(),
    )
    matched = record_review_status(
        store,
        proposal_id="prop_0123456789abcdef",
        action="approved",
        status="approved",
        previous_status="pending",
        operation="update",
        object_type="person",
        handle="p1",
    )
    assert [item[0] for item in matched] == [enabled["id"]]
    events = store.read_events(enabled["id"])["events"]
    assert events[0]["kind"] == "review.status"
    assert events[0]["review"]["action"] == "approved"
    assert store.read_events(disabled["id"])["count"] == 0

    bus = InMemorySubscriptionBus()
    seen = []
    bus.subscribe(lambda event: seen.append(event))
    ctx = make_ctx(settings, api, store=store, bus=bus)
    emitted = await emit_review_status(
        ctx,
        proposal_id="prop_0123456789abcdef",
        action="applied",
        status="applied",
        previous_status="approved",
    )
    assert len(emitted) == 1
    assert any(
        getattr(event, "uri", None) == f"gramps://changes/{enabled['id']}"
        for event in seen
    )


@pytest.mark.anyio
async def test_review_hook_never_raises(monitor_env):
    settings = make_settings(monitor_env)
    api = Api()

    class BrokenStore:
        def list_subscriptions(self):
            raise RuntimeError("boom")

    ctx = make_context(
        make_client(settings, api.handler),
        settings,
        store=BrokenStore(),  # type: ignore[arg-type]
    )
    assert (
        await emit_review_status(
            ctx,
            proposal_id="prop_0123456789abcdef",
            action="commented",
            status="pending",
        )
        == []
    )


# -- webhooks --------------------------------------------------------------


def test_webhook_url_validation_and_signing():
    def public(host):
        return ["93.184.216.34"]

    target = validate_webhook_url("https://hooks.example/path", resolver=public)
    assert target.host == "hooks.example"
    assert target.port == 443

    with pytest.raises(WebhookValidationError, match="HTTPS"):
        validate_webhook_url("http://hooks.example/x", resolver=public)
    with pytest.raises(WebhookValidationError, match="credentials"):
        validate_webhook_url("https://user:pass@hooks.example/x", resolver=public)
    with pytest.raises(WebhookValidationError, match="fragment"):
        validate_webhook_url("https://hooks.example/x#frag", resolver=public)
    with pytest.raises(WebhookValidationError, match="non-public"):
        validate_webhook_url(
            "https://hooks.example/x", resolver=lambda host: ["10.0.0.5"]
        )
    with pytest.raises(WebhookValidationError, match="allowed-host"):
        validate_webhook_url(
            "https://hooks.example/x",
            allowed_hosts=["other.example"],
            resolver=public,
        )
    assert (
        validate_webhook_url("http://127.0.0.1:9/hook", allow_private=True).host
        == "127.0.0.1"
    )
    with pytest.raises(WebhookValidationError, match="resolve"):
        validate_webhook_url(
            "https://missing.example/x",
            resolver=lambda host: (_ for _ in ()).throw(OSError("no DNS")),
        )

    body = b'{"hello":"world"}'
    signature = sign_webhook("secret", body)
    expected = hmac.new(b"secret", body, hashlib.sha256).hexdigest()
    assert signature == f"sha256={expected}"


def test_webhook_retry_schedule():
    assert [retry_delay(attempt) for attempt in range(1, 8)] == [
        30,
        120,
        600,
        3600,
        21600,
        86400,
        86400,
    ]
    assert retry_delay(MAX_DELIVERY_ATTEMPTS) is None
    assert next_attempt_after(1, now=1000) == 1030
    assert next_attempt_after(MAX_DELIVERY_ATTEMPTS, now=1000) is None


@pytest.mark.anyio
async def test_webhook_delivery_signing_retry_and_gone(monitor_env):
    event = {
        "id": 1,
        "event_id": "evt_1",
        "kind": "record.added",
        "object": {"type": "person", "handle": "p1"},
    }
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/ok":
            return httpx.Response(204)
        if request.url.path == "/gone":
            return httpx.Response(410)
        return httpx.Response(500)

    transport = httpx.MockTransport(handler)
    delivered = await deliver_webhook(
        url="http://127.0.0.1:9/ok",
        secret="top-secret",
        delivery_id="dlv_0123456789abcdef",
        subscription_id="chg_0123456789abcdef",
        event=event,
        allow_private=True,
        transport=transport,
        now=1000,
    )
    assert delivered.status == "delivered"
    assert delivered.http_status == 204
    request = requests[-1]
    body = request.content
    assert request.headers["X-Gramps-MCP-Delivery"] == ("dlv_0123456789abcdef")
    assert request.headers["X-Gramps-MCP-Event"] == "record.added"
    assert request.headers["X-Gramps-MCP-Timestamp"] == "1000"
    assert request.headers["X-Gramps-MCP-Signature"] == sign_webhook("top-secret", body)
    decoded = json.loads(body)
    assert decoded["schema"] == "gramps-mcp.change-event/v1"
    assert decoded["delivery_id"] == "dlv_0123456789abcdef"
    assert decoded["event"] == event

    retrying = await deliver_webhook(
        url="http://127.0.0.1:9/retry",
        secret="top-secret",
        delivery_id="dlv_0123456789abcdef",
        subscription_id="chg_0123456789abcdef",
        event=event,
        allow_private=True,
        transport=transport,
        now=1000,
    )
    assert retrying.status == "retry"
    assert retrying.attempts == 1
    assert retrying.next_attempt_at == 1030

    gone = await deliver_webhook(
        url="http://127.0.0.1:9/gone",
        secret="top-secret",
        delivery_id="dlv_0123456789abcdef",
        subscription_id="chg_0123456789abcdef",
        event=event,
        allow_private=True,
        transport=transport,
        now=1000,
    )
    assert gone.status == "disabled"

    dead = await deliver_webhook(
        url="http://127.0.0.1:9/retry",
        secret="top-secret",
        delivery_id="dlv_0123456789abcdef",
        subscription_id="chg_0123456789abcdef",
        event=event,
        attempts=MAX_DELIVERY_ATTEMPTS - 1,
        allow_private=True,
        transport=transport,
        now=1000,
    )
    assert dead.status == "dead"
    assert dead.attempts == MAX_DELIVERY_ATTEMPTS


@pytest.mark.anyio
async def test_deliver_due_webhooks_and_disable_on_gone(monitor_env):
    store = make_store(monitor_env)
    subscription = store.create_subscription(
        name="Hook",
        filter_json="{}",
        webhook_url="http://127.0.0.1:9/hook",
        webhook_secret="secret",
    )
    event = {
        "event_id": "evt_hook",
        "kind": "record.added",
        "occurred_at": "2026-01-01T00:00:00+00:00",
        "object": {"type": "person", "handle": "p1"},
        "payload": {"new": {"handle": "p1"}},
    }
    store.commit_poll(
        [
            {
                "subscription_id": subscription["id"],
                "events": [{"event": event, "dedupe_key": "hook"}],
                "enqueue_webhook": True,
            }
        ]
    )
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(410)

    counts = await deliver_due_webhooks(
        store,
        allow_private=True,
        transport=httpx.MockTransport(handler),
        now=time.time() + 1,
    )
    assert counts["disabled"] == 1
    assert seen
    disabled = store.get_subscription(subscription["id"])
    assert disabled["webhook_url"] is None
    assert "410" in disabled["last_error"]
    delivery = store.list_deliveries(subscription_id=subscription["id"])[0]
    assert delivery["status"] == "dead"
    assert json.loads(seen[0].content)["event"]["payload"] == {"new": {"handle": "p1"}}


@pytest.mark.anyio
async def test_read_ack_and_delivery_tool_wrappers(monitor_env):
    settings = make_settings(monitor_env)
    api = Api()
    store = make_store(monitor_env)
    subscription = store.create_subscription(
        name="Hook",
        filter_json="{}",
        webhook_url="http://127.0.0.1:9/hook",
        webhook_secret="secret",
    )
    event = {
        "event_id": "evt_tool",
        "kind": "record.added",
        "occurred_at": "2026-01-01T00:00:00+00:00",
    }
    store.commit_poll(
        [
            {
                "subscription_id": subscription["id"],
                "events": [{"event": event, "dedupe_key": "tool"}],
                "enqueue_webhook": True,
            }
        ]
    )
    ctx = make_ctx(settings, api, store=store)

    read = await gramps_read_change_events(ctx, subscription["id"])
    assert read["count"] == 1
    assert read["read_cursor"] == 0
    acked = await gramps_ack_change_events(
        ctx, subscription["id"], read["events"][0]["id"]
    )
    assert acked["read_cursor"] == 1
    reread = await gramps_read_change_events(ctx, subscription["id"])
    assert reread["count"] == 0
    from_start = await gramps_read_change_events(
        ctx, subscription["id"], after_event_id=0
    )
    assert from_start["count"] == 1

    deliveries = await gramps_list_change_deliveries(ctx, subscription["id"])
    assert deliveries["count"] == 1
    delivery_id = deliveries["deliveries"][0]["id"]
    store.mark_delivery(delivery_id, status="dead", attempts=10, last_error="gave up")
    retried = await gramps_retry_change_delivery(ctx, delivery_id)
    assert retried["delivery"]["status"] == "pending"
    assert retried["delivery"]["attempts"] == 0


# -- lifecycle and notifications ------------------------------------------


@pytest.mark.anyio
async def test_monitor_lifecycle_start_stop(monitor_env):
    settings = make_settings(monitor_env)
    api = Api()
    store = make_store(monitor_env)
    monitor = ChangeMonitor(
        gramps=make_client(settings, api.handler),
        settings=settings,
        store=store,
        tree_id="tree-1",
        delivery_interval=10,
    )
    await monitor.start()
    assert monitor.running is True
    assert monitor._delivery_task is not None
    assert monitor._poll_task is None  # poll interval 0 disables polling
    await monitor.ensure_started()
    await monitor.stop()
    assert monitor.running is False
    assert monitor._delivery_task is None


@pytest.mark.anyio
async def test_monitor_poll_task_starts_lazily_with_subscription(monitor_env):
    settings = make_settings(monitor_env, monitor_poll_interval=60)
    api = Api()
    store = make_store(monitor_env)
    monitor = ChangeMonitor(
        gramps=make_client(settings, api.handler),
        settings=settings,
        store=store,
        tree_id="tree-1",
        delivery_interval=10,
    )
    await monitor.start()
    assert monitor._poll_task is None
    store.create_subscription(name="Active", filter_json="{}")
    await monitor.ensure_started()
    assert monitor._poll_task is not None
    await monitor.stop()
    assert monitor._poll_task is None


@pytest.mark.anyio
async def test_poll_publishes_resource_updated(monitor_env):
    settings = make_settings(monitor_env)
    api = Api()
    api.transactions = [transaction(1, [change("Person", "p1", new=person("p1"))])]
    store = make_store(monitor_env)
    subscription = store.create_subscription(
        name="Changes", filter_json="{}", transaction_cursor=0
    )
    bus = InMemorySubscriptionBus()
    seen = []
    bus.subscribe(lambda event: seen.append(event))
    ctx = make_ctx(settings, api, store=store, bus=bus)
    result = await poll_subscriptions(ctx, store)
    assert result["events"] == 1
    assert len(seen) == 1
    assert seen[0].uri == f"gramps://changes/{subscription['id']}"


def test_monitor_store_helper_uses_lifespan_store(monitor_env):
    settings = make_settings(monitor_env)
    api = Api()
    store = make_store(monitor_env)
    ctx = make_ctx(settings, api, store=store)
    assert get_monitor_store(ctx) is store


# -- review regressions -----------------------------------------------------


@pytest.mark.anyio
async def test_unresolved_tree_identity_does_not_bind_store(monitor_env):
    settings = make_settings(monitor_env)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"message": "no tree endpoint"})

    client = make_client(settings, handler)
    with pytest.raises(TreeIdentityUnresolvedError):
        await resolve_monitor_tree(client, settings)
    with pytest.raises(TreeIdentityUnresolvedError):
        await open_monitor_store(client, settings)
    assert not settings.monitor_db_path.exists()

    ctx = make_context(client, settings)
    with pytest.raises(TreeIdentityUnresolvedError):
        get_monitor_store(ctx)

    configured = make_settings(
        monitor_env,
        semantic_tree_id="tree-configured",
        monitor_db_path=monitor_env / "configured.sqlite3",
    )
    store, tree_id = await open_monitor_store(client, configured)
    assert tree_id == "tree-configured"
    assert store.tree_id() == "tree-configured"

    api = Api()
    api_client = make_client(settings, api.handler)
    store, tree_id = await open_monitor_store(api_client, settings)
    assert tree_id == "tree-1"
    assert store.tree_id() == "tree-1"


@pytest.mark.anyio
async def test_unverified_default_tree_binding_is_not_reused(monitor_env):
    settings = make_settings(monitor_env)
    api = Api()
    store = MonitorStore(monitor_env / "default.sqlite3")
    store.initialize("default")
    monitor = ChangeMonitor(
        gramps=make_client(settings, api.handler),
        settings=settings,
        store=store,
    )
    with pytest.raises(TreeIdentityUnresolvedError):
        await monitor.start()

    ctx = make_context(make_client(settings, api.handler), settings)
    ctx.request_context.lifespan_context["monitor_tree_id"] = "default"
    with pytest.raises(TreeIdentityUnresolvedError):
        get_monitor_store(ctx)


@pytest.mark.anyio
async def test_task_poll_errors_do_not_abort_record_polling(monitor_env):
    settings = make_settings(monitor_env)
    api = Api()
    api.transactions = [transaction(1, [change("Person", "p1", new=person("p1"))])]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tasks/":
            return httpx.Response(500, json={"message": "boom"})
        return api.handler(request)

    client = make_client(settings, handler)
    with pytest.raises(GrampsApiError):
        await fetch_task_snapshot(client)

    store = make_store(monitor_env)
    filters = SubscriptionFilter(include_tasks=True)
    subscription = store.create_subscription(
        name="Tasks and records",
        filter_json=filters.model_dump_json(),
        transaction_cursor=0,
    )
    ctx = make_context(client, settings, store=store)
    result = await poll_subscriptions(ctx, store)
    assert result["events"] == 1
    assert result["next_after_id"] == 1
    assert any("Task polling failed" in warning for warning in result["warnings"])
    assert store.get_subscription(subscription["id"])["transaction_cursor"] == 1


def test_disabling_subscription_cancels_queued_deliveries(tmp_path):
    store = make_store(tmp_path)
    subscription = store.create_subscription(
        name="Hook",
        filter_json="{}",
        webhook_url="http://127.0.0.1:9/hook",
        webhook_secret="secret",
    )
    event = {
        "event_id": "evt_disable",
        "kind": "record.added",
        "occurred_at": "2026-01-01T00:00:00+00:00",
    }
    store.commit_poll(
        [
            {
                "subscription_id": subscription["id"],
                "events": [{"event": event, "dedupe_key": "disable"}],
                "enqueue_webhook": True,
            }
        ]
    )
    delivery = store.list_deliveries(subscription_id=subscription["id"])[0]
    assert delivery["status"] == "pending"

    store.update_subscription(subscription["id"], enabled=False)
    cancelled = store.get_delivery(delivery["id"])
    assert cancelled["status"] == "dead"
    assert "disabled" in cancelled["last_error"]

    store.update_subscription(subscription["id"], enabled=True)
    assert store.get_delivery(delivery["id"])["status"] == "dead"


@pytest.mark.anyio
async def test_delivery_loop_skips_disabled_subscription(monitor_env):
    store = make_store(monitor_env)
    subscription = store.create_subscription(
        name="Hook",
        filter_json="{}",
        webhook_url="http://127.0.0.1:9/hook",
        webhook_secret="secret",
    )
    event = {
        "event_id": "evt_disabled",
        "kind": "record.added",
        "occurred_at": "2026-01-01T00:00:00+00:00",
    }
    store.commit_poll(
        [
            {
                "subscription_id": subscription["id"],
                "events": [{"event": event, "dedupe_key": "disabled"}],
                "enqueue_webhook": True,
            }
        ]
    )
    store.update_subscription(subscription["id"], enabled=False)
    # Simulate a row queued after the disable (e.g. an in-flight poll).
    store.commit_poll(
        [
            {
                "subscription_id": subscription["id"],
                "events": [
                    {
                        "event": {
                            **event,
                            "event_id": "evt_disabled_2",
                        },
                        "dedupe_key": "disabled-2",
                    }
                ],
                "enqueue_webhook": True,
            }
        ]
    )
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(204)

    counts = await deliver_due_webhooks(
        store,
        allow_private=True,
        transport=httpx.MockTransport(handler),
        now=time.time() + 1,
    )
    assert requests == []
    assert counts["dead"] >= 1
    for delivery in store.list_deliveries(subscription_id=subscription["id"]):
        assert delivery["status"] == "dead"
        assert "disabled" in (delivery["last_error"] or "")


def test_stale_delivering_lease_is_recovered(tmp_path):
    store = make_store(tmp_path)
    subscription = store.create_subscription(
        name="Hook",
        filter_json="{}",
        webhook_url="http://127.0.0.1:9/hook",
        webhook_secret="secret",
    )
    store.commit_poll(
        [
            {
                "subscription_id": subscription["id"],
                "events": [
                    {
                        "event": {
                            "event_id": "evt_lease",
                            "kind": "record.added",
                            "occurred_at": "2026-01-01T00:00:00+00:00",
                        },
                        "dedupe_key": "lease",
                    }
                ],
                "enqueue_webhook": True,
            }
        ]
    )
    delivery = store.list_deliveries(subscription_id=subscription["id"])[0]
    assert store.claim_delivery(delivery["id"]) is True
    assert store.get_delivery(delivery["id"])["status"] == "delivering"

    with store.connect(write=True) as connection:
        connection.execute(
            "UPDATE deliveries SET updated_at = ? WHERE id = ?",
            ("2000-01-01T00:00:00+00:00", delivery["id"]),
        )
    # due_deliveries performs lease recovery before selecting work.
    due = store.due_deliveries(time.time())
    assert [item["id"] for item in due] == [delivery["id"]]
    recovered = store.get_delivery(delivery["id"])
    assert recovered["status"] == "pending"
    assert recovered["next_attempt_at"] <= time.time()
    assert store.recover_stale_deliveries(now=time.time(), lease_seconds=60) == 0


@pytest.mark.anyio
async def test_delivery_loop_recovers_abandoned_claim(monitor_env):
    store = make_store(monitor_env)
    subscription = store.create_subscription(
        name="Hook",
        filter_json="{}",
        webhook_url="http://127.0.0.1:9/hook",
        webhook_secret="secret",
    )
    store.commit_poll(
        [
            {
                "subscription_id": subscription["id"],
                "events": [
                    {
                        "event": {
                            "event_id": "evt_lease_loop",
                            "kind": "record.added",
                            "occurred_at": "2026-01-01T00:00:00+00:00",
                        },
                        "dedupe_key": "lease-loop",
                    }
                ],
                "enqueue_webhook": True,
            }
        ]
    )
    delivery = store.list_deliveries(subscription_id=subscription["id"])[0]
    assert store.claim_delivery(delivery["id"]) is True
    with store.connect(write=True) as connection:
        connection.execute(
            "UPDATE deliveries SET updated_at = ? WHERE id = ?",
            ("2000-01-01T00:00:00+00:00", delivery["id"]),
        )
    counts = await deliver_due_webhooks(
        store,
        allow_private=True,
        transport=httpx.MockTransport(lambda request: httpx.Response(204)),
        now=time.time() + 1,
    )
    assert counts["delivered"] == 1
    assert store.get_delivery(delivery["id"])["status"] == "delivered"


@pytest.mark.anyio
async def test_unresolved_research_note_blocks_cursor(monitor_env):
    settings = make_settings(monitor_env)
    entry = build_entry(objective="Find", result="found")
    updated = build_entry(
        objective="Find",
        result="partial",
        entry_id=entry["entry_id"],
        created_at=entry["created_at"],
    )
    api = Api()
    api.transactions = [
        transaction(
            1,
            [
                change(
                    "Note",
                    "n1",
                    old=research_note("n1", entry),
                    change_type="update",
                )
            ],
        )
    ]

    def failing(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/notes/n1":
            return httpx.Response(503, json={"message": "temporary"})
        return api.handler(request)

    store = make_store(monitor_env)
    filters = SubscriptionFilter(object_types=["person"], include_research_log=True)
    subscription = store.create_subscription(
        name="Research",
        filter_json=filters.model_dump_json(),
        transaction_cursor=0,
    )
    ctx = make_context(make_client(settings, failing), settings, store=store)
    result = await poll_subscriptions(ctx, store)
    assert result["events"] == 0
    assert result["has_more"] is True
    assert store.get_subscription(subscription["id"])["transaction_cursor"] == 0

    def fixed(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/notes/n1":
            return httpx.Response(200, json=research_note("n1", updated))
        return api.handler(request)

    ctx = make_context(make_client(settings, fixed), settings, store=store)
    result = await poll_subscriptions(ctx, store)
    assert result["events"] == 1
    assert store.get_subscription(subscription["id"])["transaction_cursor"] == 1


@pytest.mark.anyio
async def test_malformed_research_marker_is_resolved_not_retried(monitor_env):
    settings = make_settings(monitor_env)
    api = Api()
    api.transactions = [
        transaction(
            1,
            [
                change(
                    "Note",
                    "n_bad",
                    new=note("n_bad", f"{MARKER}\n{{bad"),
                    change_type="add",
                )
            ],
        )
    ]
    store = make_store(monitor_env)
    filters = SubscriptionFilter(object_types=["person"], include_research_log=True)
    subscription = store.create_subscription(
        name="Research",
        filter_json=filters.model_dump_json(),
        transaction_cursor=0,
    )
    ctx = make_ctx(settings, api, store=store)
    result = await poll_subscriptions(ctx, store)
    assert result["events"] == 0
    assert result["has_more"] is False
    assert store.get_subscription(subscription["id"])["transaction_cursor"] == 1
    assert any("Malformed" in warning for warning in result["warnings"])


@pytest.mark.anyio
async def test_note_lookup_budget_is_a_deterministic_skip(monitor_env):
    settings = make_settings(monitor_env)
    api = Api()
    entry = build_entry(objective="Find", result="found")
    change_item = normalize_transaction_changes(
        [
            transaction(
                1,
                [
                    change(
                        "Note",
                        "n1",
                        old=research_note("n1", entry),
                        change_type="update",
                    )
                ],
            )
        ]
    )[0]
    lookup = NoteLookup(make_client(settings, api.handler), budget=0)
    events, _warnings = await research_log_events(
        change_item,
        SubscriptionFilter(include_research_log=True),
        note_lookup=lookup,
    )
    assert events == []
    assert lookup.unresolved is False
    assert lookup.budget_exhausted is True


@pytest.mark.anyio
async def test_privacy_lookup_budget_is_shared_per_poll(monitor_env, monkeypatch):
    monkeypatch.setattr(monitoring, "MAX_PRIVACY_LOOKUPS", 1)
    settings = make_settings(monitor_env)
    api = Api()
    api.add_record(note("n_public", "public"))
    api.transactions = [
        transaction(
            1,
            [
                change(
                    "Person",
                    "p1",
                    new=person("p1", note_list=["n_public"]),
                )
            ],
        )
    ]
    store = make_store(monitor_env)
    filters = SubscriptionFilter(
        object_types=["person"],
        include_payload=True,
        policy=PrivacyPolicy(living="include_all"),
    )
    first = store.create_subscription(
        name="First",
        filter_json=filters.model_dump_json(),
        transaction_cursor=0,
    )
    second = store.create_subscription(
        name="Second",
        filter_json=filters.model_dump_json(),
        transaction_cursor=0,
    )
    ctx = make_ctx(settings, api, store=store)
    result = await poll_subscriptions(ctx, store)
    assert result["events"] == 2
    first_event = store.read_events(first["id"])["events"][0]
    second_event = store.read_events(second["id"])["events"][0]
    omitted = {
        first_event.get("payload_omitted"),
        second_event.get("payload_omitted"),
    }
    assert "privacy_lookup_budget" in omitted
    assert any("payload" in event for event in (first_event, second_event))
    note_lookups = [
        request for request in api.requests if request.url.path == "/api/notes/"
    ]
    assert len(note_lookups) == 1


@pytest.mark.anyio
async def test_pinned_backend_connects_to_validated_address():
    class FakeBackend:
        def __init__(self):
            self.calls = []

        async def connect_tcp(
            self,
            host,
            port,
            timeout=None,
            local_address=None,
            socket_options=None,
        ):
            self.calls.append((host, port))
            return object()

        async def connect_unix_socket(self, path, timeout=None, socket_options=None):
            return object()

        async def sleep(self, seconds):
            return None

    fake = FakeBackend()
    backend = PinnedNetworkBackend("93.184.216.34", backend=fake)
    await backend.connect_tcp("hooks.example", 443)
    assert fake.calls == [("93.184.216.34", 443)]


@pytest.mark.anyio
async def test_delivery_pins_validated_address(monitor_env, monkeypatch):
    seen = []

    def fake_pinned(address, **kwargs):
        seen.append(address)
        return httpx.MockTransport(lambda request: httpx.Response(204))

    monkeypatch.setattr(webhooks_module, "PinnedHTTPTransport", fake_pinned)
    result = await deliver_webhook(
        url="https://hooks.example/hook",
        secret="secret",
        delivery_id="dlv_0123456789abcdef",
        subscription_id="chg_0123456789abcdef",
        event={"kind": "record.added"},
        resolver=lambda host: ["93.184.216.34"],
        transport=None,
        now=1000,
    )
    assert result.status == "delivered"
    assert seen == ["93.184.216.34"]


@pytest.mark.anyio
async def test_transient_dns_failure_retries_instead_of_dead(monitor_env):
    def resolver(host):
        raise OSError("temporary DNS failure")

    result = await deliver_webhook(
        url="https://hooks.example/hook",
        secret="secret",
        delivery_id="dlv_0123456789abcdef",
        subscription_id="chg_0123456789abcdef",
        event={"kind": "record.added"},
        resolver=resolver,
        transport=httpx.MockTransport(lambda request: httpx.Response(204)),
        now=1000,
    )
    assert result.status == "retry"
    assert result.attempts == 1
    assert result.next_attempt_at == 1030

    permanent = await deliver_webhook(
        url="http://hooks.example/hook",
        secret="secret",
        delivery_id="dlv_0123456789abcdef",
        subscription_id="chg_0123456789abcdef",
        event={"kind": "record.added"},
        resolver=lambda host: ["93.184.216.34"],
        transport=httpx.MockTransport(lambda request: httpx.Response(204)),
        now=1000,
    )
    assert permanent.status == "dead"


@pytest.mark.anyio
async def test_oversized_transaction_is_processed_to_guarantee_progress(
    monitor_env, monkeypatch
):
    monkeypatch.setattr(monitoring, "MAX_EVENTS", 2)
    settings = make_settings(monitor_env)
    api = Api()
    api.transactions = [
        transaction(
            1,
            [
                change("Person", "p1", new=person("p1")),
                change("Person", "p2", new=person("p2")),
                change("Person", "p3", new=person("p3")),
            ],
        )
    ]
    store = make_store(monitor_env)
    filters = SubscriptionFilter(object_types=["person"])
    subscription = store.create_subscription(
        name="Changes",
        filter_json=filters.model_dump_json(),
        transaction_cursor=0,
    )
    ctx = make_ctx(settings, api, store=store)
    result = await poll_subscriptions(ctx, store)
    assert result["events"] == 3
    assert result["has_more"] is False
    assert any("oversized" in warning for warning in result["warnings"])
    assert store.get_subscription(subscription["id"])["transaction_cursor"] == 1

    stateless = await gramps_poll_changes(ctx, after_id=0, limit=2)
    assert len(stateless["events"]) == 3
    assert stateless["next_after_id"] == 1
    assert stateless["has_more"] is False


@pytest.mark.anyio
async def test_multiple_oversized_transactions_progress_one_per_poll(
    monitor_env, monkeypatch
):
    monkeypatch.setattr(monitoring, "MAX_EVENTS", 2)
    settings = make_settings(monitor_env)
    api = Api()
    api.transactions = [
        transaction(
            1,
            [
                change("Person", "p1", new=person("p1")),
                change("Person", "p2", new=person("p2")),
                change("Person", "p3", new=person("p3")),
            ],
        ),
        transaction(
            2,
            [
                change("Person", "p4", new=person("p4")),
                change("Person", "p5", new=person("p5")),
                change("Person", "p6", new=person("p6")),
            ],
        ),
    ]
    store = make_store(monitor_env)
    filters = SubscriptionFilter(object_types=["person"])
    subscription = store.create_subscription(
        name="Changes",
        filter_json=filters.model_dump_json(),
        transaction_cursor=0,
    )
    ctx = make_ctx(settings, api, store=store)
    first = await poll_subscriptions(ctx, store)
    assert first["events"] == 3
    assert first["has_more"] is True
    assert store.get_subscription(subscription["id"])["transaction_cursor"] == 1

    second = await poll_subscriptions(ctx, store)
    assert second["events"] == 3
    assert second["has_more"] is False
    assert store.get_subscription(subscription["id"])["transaction_cursor"] == 2


@pytest.mark.anyio
async def test_oversized_task_batch_is_processed_to_guarantee_progress(
    monitor_env, monkeypatch
):
    monkeypatch.setattr(monitoring, "MAX_EVENTS", 1)
    settings = make_settings(monitor_env)
    api = Api()
    api.tasks = [
        {"id": f"task-{index}", "status": "running", "state": {}} for index in range(3)
    ]
    store = make_store(monitor_env)
    filters = SubscriptionFilter(object_types=["person"], include_tasks=True)
    store.create_subscription(
        name="Tasks",
        filter_json=filters.model_dump_json(),
        transaction_cursor=0,
    )
    ctx = make_ctx(settings, api, store=store)
    first = await poll_subscriptions(ctx, store)
    assert first["events"] == 0

    api.tasks = [
        {"id": f"task-{index}", "status": "completed", "state": {}}
        for index in range(3)
    ]
    second = await poll_subscriptions(ctx, store)
    assert second["events"] == 3
    assert second["has_more"] is False
    assert any("Task status batch" in warning for warning in second["warnings"])
    assert {
        task_id: state["status"] for task_id, state in store.get_task_states().items()
    } == {f"task-{index}": "completed" for index in range(3)}

    third = await poll_subscriptions(ctx, store)
    assert third["events"] == 0


@pytest.mark.anyio
async def test_permanent_note_404_is_skipped_and_advances(monitor_env):
    settings = make_settings(monitor_env)
    entry = build_entry(objective="Find", result="found")
    api = Api()
    api.transactions = [
        transaction(
            1,
            [
                change(
                    "Note",
                    "n1",
                    old=research_note("n1", entry),
                    change_type="update",
                )
            ],
        )
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/notes/n1":
            return httpx.Response(404, json={"message": "gone"})
        return api.handler(request)

    store = make_store(monitor_env)
    filters = SubscriptionFilter(object_types=["person"], include_research_log=True)
    subscription = store.create_subscription(
        name="Research",
        filter_json=filters.model_dump_json(),
        transaction_cursor=0,
    )
    ctx = make_context(make_client(settings, handler), settings, store=store)
    result = await poll_subscriptions(ctx, store)
    assert result["events"] == 0
    assert result["has_more"] is False
    assert store.get_subscription(subscription["id"])["transaction_cursor"] == 1
    assert any("skipping" in warning.lower() for warning in result["warnings"])

    change_item = normalize_transaction_changes(api.transactions)[0]
    lookup = NoteLookup(make_client(settings, handler))
    events, _warnings = await research_log_events(
        change_item,
        SubscriptionFilter(include_research_log=True),
        note_lookup=lookup,
    )
    assert events == []
    assert lookup.permanent_failure is True
    assert lookup.unresolved is False


@pytest.mark.anyio
async def test_note_budget_exhaustion_does_not_stall_cursor(monitor_env, monkeypatch):
    monkeypatch.setattr(monitoring, "MAX_NOTE_LOOKUPS", 1)
    settings = make_settings(monitor_env)
    entry = build_entry(objective="Find", result="found")
    api = Api()
    api.add_record(note("n1", "plain note"))
    api.add_record(note("n2", "plain note"))
    api.transactions = [
        transaction(
            1,
            [
                change(
                    "Note",
                    "n1",
                    old=research_note("n1", entry),
                    change_type="update",
                ),
                change(
                    "Note",
                    "n2",
                    old=research_note("n2", entry),
                    change_type="update",
                ),
            ],
        )
    ]
    store = make_store(monitor_env)
    filters = SubscriptionFilter(object_types=["person"], include_research_log=True)
    subscription = store.create_subscription(
        name="Research",
        filter_json=filters.model_dump_json(),
        transaction_cursor=0,
    )
    ctx = make_ctx(settings, api, store=store)
    result = await poll_subscriptions(ctx, store)
    # n1 was readable (a genuine removal); n2 was skipped by the
    # deterministic budget limit, but the cursor still advances.
    assert result["events"] == 1
    assert result["has_more"] is False
    assert store.get_subscription(subscription["id"])["transaction_cursor"] == 1
    assert any("budget" in warning.lower() for warning in result["warnings"])


def test_cas_skip_does_not_update_task_state(tmp_path):
    store = make_store(tmp_path)
    subscription = store.create_subscription(
        name="Changes", filter_json="{}", transaction_cursor=5
    )
    running = {
        "task-1": {
            "status": "running",
            "state": {"progress": 1},
            "user_name": "alice",
        }
    }
    store.commit_poll([], task_states=running, now="2026-01-01T00:00:00+00:00")
    assert store.get_task_states()["task-1"]["status"] == "running"

    store.update_subscription(subscription["id"], transaction_cursor=0)
    completed = {
        "task-1": {
            "status": "completed",
            "state": {"progress": 100},
            "user_name": "alice",
        }
    }
    skipped = store.commit_poll(
        [
            {
                "subscription_id": subscription["id"],
                "events": [],
                "transaction_cursor": 6,
                "expected_transaction_cursor": 5,
            }
        ],
        task_states=completed,
        now="2026-01-01T00:01:00+00:00",
    )
    assert skipped[subscription["id"]] == []
    assert store.get_subscription(subscription["id"])["transaction_cursor"] == 0
    assert store.get_task_states()["task-1"]["status"] == "running"
    assert (
        store.get_task_states(include_updated_at=True)["task-1"]["updated_at"]
        == "2026-01-01T00:00:00+00:00"
    )

    store.commit_poll(
        [
            {
                "subscription_id": subscription["id"],
                "events": [],
                "transaction_cursor": 1,
                "expected_transaction_cursor": 0,
            }
        ],
        task_states=completed,
        now="2026-01-01T00:02:00+00:00",
    )
    assert store.get_task_states()["task-1"]["status"] == "completed"


@pytest.mark.anyio
async def test_cas_skipped_poll_does_not_lose_task_transitions(
    monitor_env, monkeypatch
):
    settings = make_settings(monitor_env)
    api = Api()
    api.tasks = [{"id": "task-1", "status": "running", "state": {}, "user_name": "a"}]
    store = make_store(monitor_env)
    filters = SubscriptionFilter(object_types=["person"], include_tasks=True)
    first = store.create_subscription(
        name="First",
        filter_json=filters.model_dump_json(),
        transaction_cursor=0,
    )
    second = store.create_subscription(
        name="Second",
        filter_json=filters.model_dump_json(),
        transaction_cursor=0,
    )
    ctx = make_ctx(settings, api, store=store)
    assert (await poll_subscriptions(ctx, store))["events"] == 0

    api.tasks = [
        {
            "id": "task-1",
            "status": "completed",
            "state": {},
            "user_name": "a",
        }
    ]
    original_commit = store.commit_poll

    def racing_commit(updates, **kwargs):
        # Simulate a concurrent cursor reset for the second subscription
        # after the poll read its starting cursor.
        store.update_subscription(second["id"], transaction_cursor=5)
        return original_commit(updates, **kwargs)

    monkeypatch.setattr(store, "commit_poll", racing_commit)
    raced = await poll_subscriptions(ctx, store)
    assert raced["has_more"] is True
    assert store.read_events(first["id"])["count"] == 1
    assert store.read_events(second["id"])["count"] == 0
    assert store.get_task_states()["task-1"]["status"] == "running"

    monkeypatch.setattr(store, "commit_poll", original_commit)
    retried = await poll_subscriptions(ctx, store)
    assert retried["events"] == 1
    assert store.read_events(first["id"])["count"] == 1
    assert store.read_events(second["id"])["count"] == 1
    assert store.get_task_states()["task-1"]["status"] == "completed"


def test_task_state_updated_at_is_stable_and_dedupe_is_deterministic(tmp_path):
    store = make_store(tmp_path)
    running = {
        "task-1": {
            "status": "running",
            "state": {"progress": 1},
            "user_name": "alice",
        }
    }
    store.commit_poll([], task_states=running, now="2026-01-01T00:00:00+00:00")
    store.commit_poll([], task_states=running, now="2026-01-01T00:05:00+00:00")
    previous = store.get_task_states(include_updated_at=True)
    assert previous["task-1"]["updated_at"] == "2026-01-01T00:00:00+00:00"

    current = {
        "task-1": {
            "id": "task-1",
            "status": "completed",
            "state": {"progress": 100},
            "user_name": "alice",
        }
    }
    changes = changed_tasks(previous, current)
    assert changes[0]["previous_updated_at"] == ("2026-01-01T00:00:00+00:00")
    filters = SubscriptionFilter(include_tasks=True)
    _first, dedupe_first = build_task_event(changes[0], filters)
    _second, dedupe_second = build_task_event(changes[0], filters)
    assert dedupe_first == dedupe_second


def test_commit_poll_cas_protects_cursor_reset(tmp_path):
    store = make_store(tmp_path)
    subscription = store.create_subscription(
        name="Changes", filter_json="{}", transaction_cursor=5
    )
    first_event = {
        "event_id": "evt_cas_1",
        "kind": "record.added",
        "occurred_at": "2026-01-01T00:00:00+00:00",
    }
    inserted = store.commit_poll(
        [
            {
                "subscription_id": subscription["id"],
                "events": [{"event": first_event, "dedupe_key": "cas-1"}],
                "transaction_cursor": 6,
                "expected_transaction_cursor": 5,
            }
        ]
    )
    assert len(inserted[subscription["id"]]) == 1
    assert store.get_subscription(subscription["id"])["transaction_cursor"] == 6

    # A user resets the cursor while a poll that started at 6 is in flight.
    store.update_subscription(subscription["id"], transaction_cursor=0)
    second_event = {
        "event_id": "evt_cas_2",
        "kind": "record.added",
        "occurred_at": "2026-01-01T00:00:00+00:00",
    }
    skipped = store.commit_poll(
        [
            {
                "subscription_id": subscription["id"],
                "events": [{"event": second_event, "dedupe_key": "cas-2"}],
                "transaction_cursor": 7,
                "expected_transaction_cursor": 6,
            }
        ]
    )
    assert skipped[subscription["id"]] == []
    assert store.get_subscription(subscription["id"])["transaction_cursor"] == 0
    assert store.read_events(subscription["id"])["count"] == 1


@pytest.mark.anyio
async def test_payload_private_refs_include_old_and_new_records(monitor_env):
    settings = make_settings(monitor_env)
    api = Api()
    api.add_record(note("n_old", "old", private=True))
    api.add_record(note("n_new", "new", private=False))
    api.transactions = [
        transaction(
            1,
            [
                change(
                    "Person",
                    "p1",
                    old=person("p1", note_list=["n_old"]),
                    new=person("p1", note_list=["n_new"]),
                )
            ],
        )
    ]
    store = make_store(monitor_env)
    filters = SubscriptionFilter(
        object_types=["person"],
        include_payload=True,
        policy=PrivacyPolicy(living="include_all"),
    )
    subscription = store.create_subscription(
        name="Payload",
        filter_json=filters.model_dump_json(),
        transaction_cursor=0,
    )
    ctx = make_ctx(settings, api, store=store)
    await poll_subscriptions(ctx, store)
    event = store.read_events(subscription["id"])["events"][0]
    assert event["payload"]["old"]["note_list"] == []
    assert event["payload"]["new"]["note_list"] == ["n_new"]


@pytest.mark.anyio
async def test_pre_resolution_stops_when_privacy_budget_is_exhausted(
    monitor_env, monkeypatch
):
    monkeypatch.setattr(monitoring, "MAX_PRIVACY_LOOKUPS", 1)
    settings = make_settings(monitor_env)
    api = Api()
    api.add_record(note("n1", "one"))
    api.add_record(note("n2", "two"))
    api.transactions = [
        transaction(
            1,
            [
                change(
                    "Person",
                    "p1",
                    new=person("p1", note_list=["n1"]),
                )
            ],
        ),
        transaction(
            2,
            [
                change(
                    "Person",
                    "p2",
                    new=person("p2", note_list=["n2"]),
                )
            ],
        ),
    ]
    store = make_store(monitor_env)
    filters = SubscriptionFilter(
        object_types=["person"],
        include_payload=True,
        policy=PrivacyPolicy(living="include_all"),
    )
    subscription = store.create_subscription(
        name="Budget",
        filter_json=filters.model_dump_json(),
        transaction_cursor=0,
    )
    ctx = make_ctx(settings, api, store=store)
    await poll_subscriptions(ctx, store)
    events = store.read_events(subscription["id"])["events"]
    assert len(events) == 2
    assert events[0].get("payload") is not None
    assert events[1].get("payload_omitted") == "privacy_lookup_budget"
    note_requests = [
        request for request in api.requests if request.url.path == "/api/notes/"
    ]
    handles = [request.url.params.get("handles", "") for request in note_requests]
    assert any("n1" in value for value in handles)
    assert all("n2" not in value for value in handles)


@pytest.mark.anyio
async def test_background_poll_uses_per_tool_privacy_mode(monitor_env, monkeypatch):
    settings = make_settings(monitor_env)
    api = Api()
    store = make_store(monitor_env)
    captured: dict[str, object] = {}

    async def fake_poll(ctx, store, **kwargs):
        captured.update(kwargs)
        return {
            "subscriptions": [],
            "events": 0,
            "has_more": False,
            "next_after_id": None,
            "warnings": [],
        }

    monkeypatch.setattr(monitoring, "poll_subscriptions", fake_poll)
    monitor = ChangeMonitor(
        gramps=make_client(settings, api.handler),
        settings=settings,
        store=store,
    )
    monitor._started = True
    await monitor.poll_once()
    assert captured["tool_name"] == "gramps_poll_change_subscription"


@pytest.mark.anyio
async def test_webhook_refilter_uses_per_tool_privacy_mode(monitor_env, monkeypatch):
    from gramps_mcp.privacy_mode import ServerPrivacy
    import gramps_mcp.privacy_mode as privacy_mode

    monkeypatch.setattr(
        monitoring,
        "_server_privacy",
        lambda ctx: ServerPrivacy(
            mode="off",
            tool_modes={"gramps_poll_change_subscription": "redact"},
        ),
    )
    captured: dict[str, object] = {}

    class FakeRedacted:
        value = {"redacted": True}
        root_omitted = False

    async def fake_redact(ctx, payload, *, mode, policy, budget, object_type, envelope):
        captured["mode"] = mode
        return FakeRedacted()

    monkeypatch.setattr(privacy_mode, "redact_payload", fake_redact)
    event = {
        "object_type": "person",
        "payload": {"new": {"handle": "p1", "private": True}},
    }
    result = await monitoring._refilter_webhook_event(None, event)
    assert captured["mode"] == "redact"
    assert result is not None
    assert result["payload"] == {"redacted": True}

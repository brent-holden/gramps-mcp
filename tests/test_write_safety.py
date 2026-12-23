from __future__ import annotations

import gzip
import json
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from gramps_mcp.client import GrampsClient
from gramps_mcp.config import Settings
from gramps_mcp.merge import execute_merge_plan
from gramps_mcp.write_journal import (
    BackupRecord,
    BatchNotFoundError,
    IdempotencyConflictError,
    IntegrityError,
    JournalOperation,
    TreeIdentity,
    WriteBatch,
    WriteJournalStore,
    canonical_json,
    current_recorder,
    new_attempt_id,
    new_batch_id,
    new_client_handle,
    record_fingerprint,
    suspend_journaling,
    utcnow,
)
from gramps_mcp.write_safety import (
    BatchRecorder,
    gramps_check_write_batch,
    gramps_discard_write_batch,
    gramps_get_write_batch,
    gramps_list_write_batches,
    gramps_recover_write_batch,
    gramps_undo_write_batch,
    journal_tool,
    register_write_safety_tools,
)


class FakeCtx:
    def __init__(self, lifespan_context: dict[str, Any]):
        self.request_context = SimpleNamespace(
            lifespan_context=lifespan_context
        )
        self.progress: list[tuple[Any, ...]] = []

    async def report_progress(self, current: Any, total: Any, message: str):
        self.progress.append((current, total, message))


class GrampsMock:
    """Small in-memory Gramps Web double used through httpx.MockTransport."""

    def __init__(self) -> None:
        self.objects: dict[str, dict[str, Any]] = {}
        self.etags: dict[str, str] = {}
        self.requests: list[dict[str, Any]] = []
        self.transactions: list[dict[str, Any]] = []
        self.backups: list[dict[str, Any]] = [{"id": "b0"}]
        self.undo_calls: list[int] = []
        self.fail_backups = False
        self.backup_posts = 0
        self.fail_delete_paths: set[str] = set()

    def seed(self, object_type: str, obj: dict[str, Any], etag: str) -> None:
        self.objects[f"/api/{object_type}/{obj['handle']}"] = obj
        self.etags[obj["handle"]] = etag

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        method = request.method
        if path in {"/api/token/", "/api/token/refresh/"}:
            return httpx.Response(
                200,
                json={"access_token": "access", "refresh_token": "refresh"},
            )
        body = None
        if request.content:
            try:
                body = json.loads(request.content)
            except json.JSONDecodeError:
                body = request.content
        self.requests.append(
            {
                "method": method,
                "path": path,
                "json": body,
                "params": dict(request.url.params),
                "headers": dict(request.headers),
            }
        )
        if path == "/api/backups/":
            if method == "GET":
                return httpx.Response(200, json=list(self.backups))
            if method == "POST":
                self.backup_posts += 1
                if self.fail_backups:
                    return httpx.Response(500, json={"error": "backup failed"})
                self.backups.append({"id": f"b{self.backup_posts}"})
                return httpx.Response(200, json={"task_id": "task1"})
        if path.startswith("/api/backups/") and path.endswith("/restore"):
            return httpx.Response(200, json={"task_id": "restore-task"})
        if path.startswith("/api/backups/") and method == "DELETE":
            return httpx.Response(200, json={})
        if path == "/api/tasks/task1":
            return httpx.Response(200, json={"state": "SUCCESS"})
        if path == "/api/tasks/restore-task":
            return httpx.Response(200, json={"state": "SUCCESS"})
        if path == "/api/transactions/history/":
            return httpx.Response(200, json=list(self.transactions))
        if path.startswith("/api/transactions/history/"):
            suffix = path[len("/api/transactions/history/") :]
            if suffix.endswith("/undo"):
                transaction_id = int(suffix.split("/")[0])
                if method == "GET":
                    return httpx.Response(200, json={})
                self.undo_calls.append(transaction_id)
                return httpx.Response(200, json={"undone": transaction_id})
            if suffix.isdigit():
                transaction_id = int(suffix)
                transaction = next(
                    (
                        item
                        for item in self.transactions
                        if item.get("id") == transaction_id
                    ),
                    None,
                )
                if transaction is None:
                    return httpx.Response(404, json={"error": "missing"})
                return httpx.Response(200, json=transaction)
        if path == "/api/notes/" and method == "POST":
            assert isinstance(body, dict)
            handle = body["handle"]
            self.objects[f"/api/notes/{handle}"] = body
            self.etags[handle] = f"etag-{len(self.requests)}"
            return httpx.Response(200, json=[body])
        if path.startswith("/api/notes/"):
            handle = path.rsplit("/", 1)[-1]
            key = f"/api/notes/{handle}"
            if method == "GET":
                if key not in self.objects:
                    return httpx.Response(404, json={"error": "not found"})
                return httpx.Response(
                    200,
                    json=self.objects[key],
                    headers={"ETag": self.etags.get(handle, "")},
                )
            if method == "PUT":
                assert isinstance(body, dict)
                self.objects[key] = body
                self.etags[handle] = f"etag-{len(self.requests)}"
                return httpx.Response(200, json=[body])
            if method == "DELETE":
                if path in self.fail_delete_paths:
                    return httpx.Response(
                        500, json={"error": "delete failed"}
                    )
                self.objects.pop(key, None)
                self.etags.pop(handle, None)
                return httpx.Response(200, json={})
        if path.startswith("/api/bookmarks/"):
            return httpx.Response(200, json={})
        if path.startswith("/api/name-groups/") and method == "POST":
            return httpx.Response(201, json={})
        if path.startswith("/api/filters/"):
            if method == "GET":
                return httpx.Response(200, json=[])
            return httpx.Response(200, json={})
        if path == "/api/metadata/researcher/":
            return httpx.Response(200, json={})
        if path == "/api/search/index/" and method == "POST":
            return httpx.Response(200, json={"task_id": "task1"})
        if (
            path.startswith("/api/media/")
            and path.endswith("/ocr")
            and method == "POST"
        ):
            return httpx.Response(200, json={"task_id": "task1"})
        if path == "/api/media/archive/" and method == "POST":
            return httpx.Response(200, json={"task_id": "task1"})
        return httpx.Response(
            404, json={"error": f"unhandled {method} {path}"}
        )

    def count(self, method: str, path: str) -> int:
        return sum(
            1
            for request in self.requests
            if request["method"] == method and request["path"] == path
        )

    def paths(self) -> list[str]:
        return [request["path"] for request in self.requests]


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("GRAMPS_MCP_CONFIG", str(tmp_path / "missing.env"))
    monkeypatch.setenv("GRAMPS_MCP_JOURNAL_DIR", str(tmp_path / "journal"))
    monkeypatch.setenv("GRAMPS_MCP_WRITE_JOURNAL", "true")
    monkeypatch.setenv("GRAMPS_MCP_ENABLE_WRITES", "true")
    monkeypatch.setenv("GRAMPS_MCP_ENABLE_ADMIN", "true")
    monkeypatch.setenv("GRAMPS_MCP_WRITE_AUTO_BACKUP", "off")
    monkeypatch.delenv("GRAMPS_MCP_WRITE_AUTO_BACKUP_BEST_EFFORT", raising=False)
    monkeypatch.delenv("GRAMPS_MCP_WRITE_AUTO_BACKUP_TIMEOUT", raising=False)
    return tmp_path


def make_settings(tmp_path: Path) -> Settings:
    return Settings(
        api_url="http://gramps.test",
        username="tester",
        password="secret",
        cache_ttl=0,
        review_actor="tester",
        review_dir=tmp_path / "reviews",
        diff_dir=tmp_path / "diffs",
        data_dir=tmp_path / "data",
        semantic_tree_id="tree1",
    )


def make_ctx(
    tmp_path: Path,
    mock: GrampsMock,
    *,
    writes: bool = True,
    admin: bool = True,
    tree: TreeIdentity | None = None,
) -> FakeCtx:
    settings = make_settings(tmp_path)
    client = GrampsClient(
        settings, transport=httpx.MockTransport(mock.handler)
    )
    return FakeCtx(
        {
            "client": client,
            "settings": settings,
            "journal_store": WriteJournalStore(tmp_path / "journal"),
            "tree_identity": tree
            or TreeIdentity(
                api_url="http://gramps.test",
                account_id="tester",
                tree_id="tree1",
                tree_identity_verified=True,
            ),
            "server_config": {
                "writes_enabled": writes,
                "admin_enabled": admin,
            },
        }
    )


def note(handle: str, text: str) -> dict[str, Any]:
    return {
        "_class": "Note",
        "handle": handle,
        "gramps_id": f"N-{handle}",
        "text": {"_class": "StyledText", "string": text},
        "private": False,
    }


@journal_tool(origin="direct")
async def create_note(
    ctx: FakeCtx,
    data: dict[str, Any],
    dry_run: bool = False,
    idempotency_key: str | None = None,
    auto_backup: bool | None = None,
) -> dict[str, Any]:
    recorder = current_recorder()
    handle = data.get("handle") or new_client_handle()
    obj = note(handle, data["text"])
    if dry_run:
        return {"dry_run": True, "operation": "created", "handle": handle}
    if recorder is None:
        payload = await ctx.request_context.lifespan_context[
            "client"
        ].post_json("/api/notes/", json=obj)
        return {"operation": "created", "handle": payload[0]["handle"]}
    operation = recorder.begin_operation(
        op="create",
        object_type="note",
        planned_handle=handle,
        request={"object": obj},
    )
    await recorder.mark_post_started(operation.order)
    payload = await ctx.request_context.lifespan_context[
        "client"
    ].post_json("/api/notes/", json=obj)
    created = payload[0]
    recorder.finish_operation(
        operation.order,
        after=created,
        after_fingerprint=record_fingerprint(created),
        result={"handle": handle},
    )
    return {
        "operation": "created",
        "object_type": "note",
        "handle": handle,
        "gramps_id": created.get("gramps_id"),
    }


@journal_tool(origin="direct")
async def update_note(
    ctx: FakeCtx,
    handle: str,
    data: dict[str, Any],
    dry_run: bool = False,
    idempotency_key: str | None = None,
    auto_backup: bool | None = None,
) -> dict[str, Any]:
    gramps = ctx.request_context.lifespan_context["client"]
    response = await gramps.get_response(
        f"/api/notes/{handle}", use_cache=False
    )
    existing = response.json()
    etag = response.headers.get("ETag")
    updated = {**existing, **data, "_class": "Note", "handle": handle}
    recorder = current_recorder()
    if recorder is None:
        payload = await gramps.put_json(
            f"/api/notes/{handle}",
            json=updated,
            extra_headers={"If-Match": etag} if etag else None,
        )
        return {"operation": "updated", "handle": payload[0]["handle"]}
    operation = recorder.begin_operation(
        op="update",
        object_type="note",
        handle=handle,
        request={"object": updated},
        before=existing,
        before_etag=etag,
        before_fingerprint=record_fingerprint(existing),
    )
    await recorder.mark_post_started(operation.order)
    payload = await gramps.put_json(
        f"/api/notes/{handle}",
        json=updated,
        extra_headers={"If-Match": etag} if etag else None,
    )
    result = payload[0]
    recorder.finish_operation(
        operation.order,
        after=result,
        after_etag=f'"{etag}"' if etag else None,
        after_fingerprint=record_fingerprint(result),
        result={"handle": handle},
    )
    return {"operation": "updated", "object_type": "note", "handle": handle}


@journal_tool(origin="direct", destructive=True, requires_confirm=True)
async def delete_note(
    ctx: FakeCtx,
    handle: str,
    confirm: bool = False,
    idempotency_key: str | None = None,
    auto_backup: bool | None = None,
) -> dict[str, Any]:
    if not confirm:
        raise ToolError("Deletion requires confirm=true")
    gramps = ctx.request_context.lifespan_context["client"]
    response = await gramps.get_response(
        f"/api/notes/{handle}", use_cache=False
    )
    existing = response.json()
    etag = response.headers.get("ETag")
    recorder = current_recorder()
    if recorder is None:
        await gramps.delete_json(f"/api/notes/{handle}")
        return {"operation": "deleted", "handle": handle}
    operation = recorder.begin_operation(
        op="delete",
        object_type="note",
        handle=handle,
        request={"handle": handle},
        before=existing,
        before_etag=etag,
        before_fingerprint=record_fingerprint(existing),
    )
    await recorder.mark_post_started(operation.order)
    await gramps.delete_json(f"/api/notes/{handle}")
    recorder.finish_operation(
        operation.order,
        after=None,
        after_fingerprint=None,
        result={"handle": handle},
    )
    return {"operation": "deleted", "object_type": "note", "handle": handle}


@journal_tool(origin="workflow")
async def create_two_notes(
    ctx: FakeCtx,
    texts: list[str],
    fail_after_first: bool = False,
    idempotency_key: str | None = None,
    auto_backup: bool | None = None,
) -> dict[str, Any]:
    recorder = current_recorder()
    handles: list[str] = []
    for index, text in enumerate(texts):
        handle = new_client_handle()
        obj = note(handle, text)
        operation = recorder.begin_operation(
            op="create",
            object_type="note",
            planned_handle=handle,
            request={"object": obj},
        )
        await recorder.mark_post_started(operation.order)
        payload = await ctx.request_context.lifespan_context[
            "client"
        ].post_json("/api/notes/", json=obj)
        created = payload[0]
        recorder.finish_operation(
            operation.order,
            after=created,
            after_fingerprint=record_fingerprint(created),
        )
        handles.append(handle)
        if fail_after_first and index == 0:
            raise RuntimeError("workflow failed after the first create")
    return {"operation": "created", "handles": handles}


@journal_tool(origin="direct")
async def create_note_ambiguous(
    ctx: FakeCtx,
    data: dict[str, Any],
    fail_after_post: bool = True,
    idempotency_key: str | None = None,
    auto_backup: bool | None = None,
) -> dict[str, Any]:
    recorder = current_recorder()
    handle = data.get("handle") or new_client_handle()
    obj = note(handle, data["text"])
    operation = recorder.begin_operation(
        op="create",
        object_type="note",
        planned_handle=handle,
        request={"object": obj},
    )
    await recorder.mark_post_started(operation.order)
    payload = await ctx.request_context.lifespan_context[
        "client"
    ].post_json("/api/notes/", json=obj)
    if fail_after_post:
        raise RuntimeError("response lost after POST")
    created = payload[0]
    recorder.finish_operation(
        operation.order,
        after=created,
        after_fingerprint=record_fingerprint(created),
    )
    return {"operation": "created", "handle": handle}


@journal_tool(origin="direct")
async def noop_tool(
    ctx: FakeCtx,
    idempotency_key: str | None = None,
    auto_backup: bool | None = None,
) -> dict[str, Any]:
    return {"already_applied": True, "status": "applied"}


@journal_tool(origin="direct")
async def outer_tool(
    ctx: FakeCtx,
    idempotency_key: str | None = None,
    auto_backup: bool | None = None,
) -> dict[str, Any]:
    first = await create_note(ctx, {"text": "one"})
    with suspend_journaling():
        second = await create_note(ctx, {"text": "two"})
    return {
        "operation": "created",
        "handles": [first["handle"], second["handle"]],
    }


@pytest.mark.anyio
async def test_direct_create_idempotency_replays_one_post(env, tmp_path):
    mock = GrampsMock()
    ctx = make_ctx(tmp_path, mock)

    first = await create_note(
        ctx, {"text": "hello"}, idempotency_key="create-key"
    )
    second = await create_note(
        ctx, {"text": "hello"}, idempotency_key="create-key"
    )

    assert first["handle"] == second["handle"]
    assert second["idempotent_replay"] is True
    assert first["write_batch_id"] == second["write_batch_id"]
    assert mock.count("POST", "/api/notes/") == 1

    store = ctx.request_context.lifespan_context["journal_store"]
    batch = store.load_batch(first["write_batch_id"])
    assert batch.status == "applied"
    assert len(batch.operations) == 1
    assert batch.operations[0].after_ref
    assert batch.idempotency_key_hash is not None

    with pytest.raises(IdempotencyConflictError):
        await create_note(
            ctx, {"text": "different"}, idempotency_key="create-key"
        )


@pytest.mark.anyio
async def test_expired_terminal_key_allows_a_new_request(env, tmp_path):
    mock = GrampsMock()
    ctx = make_ctx(tmp_path, mock)
    first = await create_note(
        ctx, {"text": "first"}, idempotency_key="expiring-key"
    )
    store = ctx.request_context.lifespan_context["journal_store"]
    record = store.get_idempotency("create_note", "expiring-key")
    assert record is not None
    record.expires_at = (
        utcnow() - timedelta(days=1)
    ).isoformat()
    store._atomic_write(
        store.idempotency_path("create_note", "expiring-key"),
        canonical_json(record.model_dump(mode="json")),
    )

    second = await create_note(
        ctx, {"text": "different"}, idempotency_key="expiring-key"
    )
    assert second["write_batch_id"] != first["write_batch_id"]
    assert mock.count("POST", "/api/notes/") == 2


@pytest.mark.anyio
async def test_dry_run_and_confirmation_do_not_create_batches(env, tmp_path):
    mock = GrampsMock()
    ctx = make_ctx(tmp_path, mock)

    result = await create_note(
        ctx, {"text": "preview"}, dry_run=True, idempotency_key="dry"
    )
    assert result["operation"] == "created"
    store = ctx.request_context.lifespan_context["journal_store"]
    assert store.list_batches()[0] == []
    assert mock.count("POST", "/api/notes/") == 0

    with pytest.raises(ToolError):
        await delete_note(ctx, "missing", confirm=False)
    assert store.list_batches()[0] == []


@pytest.mark.anyio
async def test_update_snapshots_and_compensation_undo(env, tmp_path):
    mock = GrampsMock()
    original = note("n1", "before")
    mock.seed("notes", original, '"v1"')
    ctx = make_ctx(tmp_path, mock)

    result = await update_note(
        ctx, "n1", {"text": {"_class": "StyledText", "string": "after"}}
    )
    store = ctx.request_context.lifespan_context["journal_store"]
    batch = store.load_batch(result["write_batch_id"])
    operation = batch.operations[0]
    assert store.read_snapshot_record(batch.id, operation.before_ref) == original
    assert store.read_snapshot_record(batch.id, operation.after_ref)["text"] == {
        "_class": "StyledText",
        "string": "after",
    }

    check = await gramps_check_write_batch(ctx, batch.id)
    assert check["checks"][0]["classification"] == "unchanged"
    assert check["undo_safe"] is True

    preview = await gramps_undo_write_batch(ctx, batch.id, dry_run=True)
    assert preview["steps"][0]["kind"] == "restore_before"
    with pytest.raises(ToolError):
        await gramps_undo_write_batch(
            ctx, batch.id, dry_run=False, confirm=False
        )
    undo = await gramps_undo_write_batch(
        ctx, batch.id, dry_run=False, confirm=True, mode="compensate"
    )
    assert undo["status"] == "undone"
    assert undo["semantic_index_stale"] is True
    assert mock.objects["/api/notes/n1"]["text"]["string"] == "before"
    assert store.load_batch(batch.id).status == "undone"
    system_batches, _ = store.list_batches(origin="system")
    assert len(system_batches) == 1
    assert system_batches[0].references["undo_of"] == batch.id


@pytest.mark.anyio
async def test_delete_snapshot_transaction_undo_and_compensation(env, tmp_path):
    mock = GrampsMock()
    doomed = note("n1", "delete me")
    mock.seed("notes", doomed, '"v1"')
    now = utcnow()
    mock.transactions = [
        {
            "id": 7,
            "timestamp": now.isoformat(),
            "changes": [
                {
                    "obj_class": "Note",
                    "obj_handle": "n1",
                    "trans_type": 2,
                    "old_data": doomed,
                    "new_data": {},
                }
            ],
        }
    ]
    ctx = make_ctx(tmp_path, mock)

    result = await delete_note(ctx, "n1", confirm=True)
    store = ctx.request_context.lifespan_context["journal_store"]
    batch = store.load_batch(result["write_batch_id"])
    assert store.read_snapshot_record(
        batch.id, batch.operations[0].before_ref
    ) == doomed

    undo = await gramps_undo_write_batch(
        ctx, batch.id, dry_run=False, confirm=True
    )
    assert undo["status"] == "undone"
    assert mock.undo_calls == [7]

    # Explicit transaction IDs are used even when the operation did not
    # capture them at write time.
    mock.seed("notes", doomed, '"v3"')
    result_explicit = await delete_note(ctx, "n1", confirm=True)
    explicit = await gramps_undo_write_batch(
        ctx,
        result_explicit["write_batch_id"],
        dry_run=False,
        confirm=True,
        transaction_ids=[7],
    )
    assert explicit["status"] == "undone"
    assert mock.undo_calls == [7, 7]

    # Compensation for a delete requires force and recreates from snapshot.
    mock.seed("notes", doomed, '"v2"')
    result2 = await delete_note(ctx, "n1", confirm=True)
    batch2 = store.load_batch(result2["write_batch_id"])
    preview = await gramps_undo_write_batch(
        ctx, batch2.id, dry_run=True, mode="compensate"
    )
    assert preview["steps"][0]["kind"] == "recreate"
    with pytest.raises(ToolError):
        await gramps_undo_write_batch(
            ctx,
            batch2.id,
            dry_run=False,
            confirm=True,
            mode="compensate",
        )
    undo2 = await gramps_undo_write_batch(
        ctx,
        batch2.id,
        dry_run=False,
        confirm=True,
        mode="compensate",
        force=True,
    )
    assert undo2["status"] == "undone"
    assert mock.objects["/api/notes/n1"]["text"]["string"] == "delete me"


@pytest.mark.anyio
async def test_workflow_batch_and_partial_failure_undo(env, tmp_path):
    mock = GrampsMock()
    ctx = make_ctx(tmp_path, mock)

    result = await create_two_notes(ctx, ["one", "two"])
    store = ctx.request_context.lifespan_context["journal_store"]
    batch = store.load_batch(result["write_batch_id"])
    assert batch.origin == "workflow"
    assert len(batch.operations) == 2
    undo = await gramps_undo_write_batch(
        ctx, batch.id, dry_run=False, confirm=True, mode="compensate"
    )
    assert undo["status"] == "undone"
    assert mock.objects == {}

    with pytest.raises(RuntimeError):
        await create_two_notes(ctx, ["one", "two"], fail_after_first=True)
    batches, _ = store.list_batches(origin="workflow")
    failed = next(item for item in batches if item.status == "partial")
    assert len([op for op in failed.operations if op.status == "applied"]) == 1
    undo = await gramps_undo_write_batch(
        ctx, failed.id, dry_run=False, confirm=True, mode="compensate"
    )
    assert undo["status"] == "undone"
    assert len(mock.objects) == 0


@pytest.mark.anyio
async def test_failed_batch_retries_same_idempotency_key(env, tmp_path):
    mock = GrampsMock()
    ctx = make_ctx(tmp_path, mock)

    class Boom(RuntimeError):
        pass

    state = {"fail": True}

    @journal_tool(origin="direct")
    async def failing_create(
        ctx: FakeCtx,
        data: dict[str, Any],
        dry_run: bool = False,
        idempotency_key: str | None = None,
        auto_backup: bool | None = None,
    ) -> dict[str, Any]:
        recorder = current_recorder()
        handle = new_client_handle()
        obj = note(handle, data["text"])
        operation = recorder.begin_operation(
            op="create",
            object_type="note",
            planned_handle=handle,
            request={"object": obj},
        )
        if state["fail"]:
            state["fail"] = False
            raise Boom("validation failed before POST")
        await recorder.mark_post_started(operation.order)
        payload = await ctx.request_context.lifespan_context[
            "client"
        ].post_json("/api/notes/", json=obj)
        recorder.finish_operation(
            operation.order,
            after=payload[0],
            after_fingerprint=record_fingerprint(payload[0]),
        )
        return {"operation": "created", "handle": handle}

    with pytest.raises(Boom):
        await failing_create(
            ctx,
            {"text": "retry"},
            idempotency_key="retry-key",
        )
    store = ctx.request_context.lifespan_context["journal_store"]
    batches, _ = store.list_batches()
    assert len(batches) == 1
    assert batches[0].status == "failed"
    first_attempt = batches[0].attempt_id

    result = await failing_create(
        ctx, {"text": "retry"}, idempotency_key="retry-key"
    )
    assert result["operation"] == "created"
    batch = store.load_batch(batches[0].id)
    assert batch.status == "applied"
    assert batch.attempt_id != first_attempt
    assert mock.count("POST", "/api/notes/") == 1


@pytest.mark.anyio
async def test_ambiguous_create_reconciles_and_abandons(env, tmp_path):
    mock = GrampsMock()
    ctx = make_ctx(tmp_path, mock)
    with pytest.raises(RuntimeError):
        await create_note_ambiguous(ctx, {"text": "maybe"})
    store = ctx.request_context.lifespan_context["journal_store"]
    batches, _ = store.list_batches()
    batch = batches[0]
    assert batch.status == "needs_reconciliation"
    assert batch.operations[0].status == "post_started"

    preview = await gramps_recover_write_batch(
        ctx, batch.id, action="reconcile", dry_run=True
    )
    assert preview["status"] == "applied"
    assert store.load_batch(batch.id).status == "needs_reconciliation"

    result = await gramps_recover_write_batch(
        ctx,
        batch.id,
        action="reconcile",
        dry_run=False,
        confirm=True,
    )
    assert result["status"] == "applied"
    assert store.load_batch(batch.id).status == "applied"

    # Abandoning an ambiguous batch requires force.
    with pytest.raises(RuntimeError):
        await create_note_ambiguous(ctx, {"text": "again"})
    batches, _ = store.list_batches()
    ambiguous = next(
        item for item in batches if item.status == "needs_reconciliation"
    )
    with pytest.raises(ToolError):
        await gramps_recover_write_batch(
            ctx,
            ambiguous.id,
            action="abandon",
            dry_run=False,
            confirm=True,
        )
    abandoned = await gramps_recover_write_batch(
        ctx,
        ambiguous.id,
        action="abandon",
        dry_run=False,
        confirm=True,
        force=True,
    )
    assert abandoned["status"] == "abandoned"


@pytest.mark.anyio
async def test_transaction_resolution_falls_back_when_derived_type_differs(
    env, tmp_path
):
    now = utcnow()
    typed = {
        **note("n1", "delete me"),
        "type": {"_class": "NoteType", "string": "Research", "value": 2},
    }
    history_old = {
        **typed,
        "type": {"_class": "NoteType", "string": "", "value": 2},
    }
    mock = GrampsMock()
    mock.seed("notes", typed, '"v1"')
    mock.transactions = [
        {
            "id": 7,
            "timestamp": now.isoformat(),
            "changes": [
                {
                    "obj_class": "Note",
                    "obj_handle": "n1",
                    "trans_type": 2,
                    "old_data": history_old,
                    "new_data": {},
                }
            ],
        }
    ]
    ctx = make_ctx(tmp_path, mock)

    deleted = await delete_note(ctx, "n1", confirm=True)
    undo = await gramps_undo_write_batch(
        ctx,
        deleted["write_batch_id"],
        dry_run=False,
        confirm=True,
    )
    assert undo["status"] == "undone"
    assert mock.undo_calls == [7]

    # Update matching has the same derived-field problem in both old and new
    # fingerprints.
    updated_typed = {
        **typed,
        "text": {"_class": "StyledText", "string": "after"},
    }
    mock2 = GrampsMock()
    mock2.seed("notes", typed, '"v1"')
    mock2.transactions = [
        {
            "id": 8,
            "timestamp": now.isoformat(),
            "changes": [
                {
                    "obj_class": "Note",
                    "obj_handle": "n1",
                    "trans_type": 1,
                    "old_data": history_old,
                    "new_data": {
                        **updated_typed,
                        "type": {
                            "_class": "NoteType",
                            "string": "",
                            "value": 2,
                        },
                    },
                }
            ],
        }
    ]
    ctx2 = make_ctx(tmp_path, mock2)
    updated = await update_note(
        ctx2,
        "n1",
        {"text": {"_class": "StyledText", "string": "after"}},
    )
    undo2 = await gramps_undo_write_batch(
        ctx2,
        updated["write_batch_id"],
        dry_run=False,
        confirm=True,
    )
    assert undo2["status"] == "undone"
    assert mock2.undo_calls == [8]


@pytest.mark.anyio
async def test_recover_retry_replays_native_create(env, tmp_path):
    mock = GrampsMock()
    ctx = make_ctx(tmp_path, mock)

    @journal_tool(origin="direct")
    async def fail_before_post(
        ctx: FakeCtx,
        data: dict[str, Any],
        dry_run: bool = False,
        idempotency_key: str | None = None,
        auto_backup: bool | None = None,
    ) -> dict[str, Any]:
        recorder = current_recorder()
        handle = new_client_handle()
        obj = note(handle, data["text"])
        operation = recorder.begin_operation(
            op="create",
            object_type="note",
            planned_handle=handle,
            request={"object": obj},
        )
        await recorder.mark_post_started(operation.order)
        raise RuntimeError("failed before the POST was sent")

    with pytest.raises(RuntimeError):
        await fail_before_post(ctx, {"text": "replay me"})
    store = ctx.request_context.lifespan_context["journal_store"]
    batch = store.list_batches()[0][0]
    assert batch.status == "needs_reconciliation"

    preview = await gramps_recover_write_batch(
        ctx, batch.id, action="retry", dry_run=True
    )
    assert preview["steps"][0]["kind"] == "native"
    result = await gramps_recover_write_batch(
        ctx,
        batch.id,
        action="retry",
        dry_run=False,
        confirm=True,
    )
    assert result["status"] == "applied"
    assert mock.count("POST", "/api/notes/") == 1


@pytest.mark.anyio
async def test_preflight_detects_drift_and_undo_requires_force(env, tmp_path):
    mock = GrampsMock()
    mock.seed("notes", note("n1", "before"), '"v1"')
    ctx = make_ctx(tmp_path, mock)
    result = await update_note(
        ctx, "n1", {"text": {"_class": "StyledText", "string": "after"}}
    )
    store = ctx.request_context.lifespan_context["journal_store"]
    batch = store.load_batch(result["write_batch_id"])

    # Concurrent edit after the journaled write.
    mock.objects["/api/notes/n1"] = note("n1", "concurrent")
    mock.etags["n1"] = '"v2"'
    check = await gramps_check_write_batch(ctx, batch.id)
    assert check["checks"][0]["classification"] == "drifted"
    assert check["undo_safe"] is False

    preview = await gramps_undo_write_batch(
        ctx, batch.id, dry_run=True, mode="compensate"
    )
    assert preview["steps"][0]["ok"] is False
    with pytest.raises(ToolError):
        await gramps_undo_write_batch(
            ctx,
            batch.id,
            dry_run=False,
            confirm=True,
            mode="compensate",
        )
    undo = await gramps_undo_write_batch(
        ctx,
        batch.id,
        dry_run=False,
        confirm=True,
        mode="compensate",
        force=True,
    )
    assert undo["status"] == "undone"
    assert mock.objects["/api/notes/n1"]["text"]["string"] == "before"


@pytest.mark.anyio
async def test_auto_backup_ordering_modes_and_admin_gate(env, tmp_path, monkeypatch):
    mock = GrampsMock()
    ctx = make_ctx(tmp_path, mock)
    monkeypatch.setenv("GRAMPS_MCP_WRITE_AUTO_BACKUP", "all")

    result = await create_note(ctx, {"text": "backed up"})
    paths = mock.paths()
    assert paths.index("/api/backups/") < paths.index("/api/notes/")
    store = ctx.request_context.lifespan_context["journal_store"]
    batch = store.load_batch(result["write_batch_id"])
    assert batch.backup.status == "succeeded"
    assert batch.backup.backup_id == "b1"
    assert batch.backup.task_id == "task1"

    mock2 = GrampsMock()
    ctx2 = make_ctx(tmp_path, mock2)
    await create_note(ctx2, {"text": "no backup"}, auto_backup=False)
    assert mock2.backup_posts == 0

    # destructive mode covers deletes but not ordinary creates.
    monkeypatch.setenv("GRAMPS_MCP_WRITE_AUTO_BACKUP", "destructive")
    mock3 = GrampsMock()
    mock3.seed("notes", note("n1", "x"), '"v1"')
    ctx3 = make_ctx(tmp_path, mock3)
    await create_note(ctx3, {"text": "plain"})
    assert mock3.backup_posts == 0
    await delete_note(ctx3, "n1", confirm=True)
    assert mock3.backup_posts == 1

    # Admin is required when a backup is requested.
    monkeypatch.setenv("GRAMPS_MCP_WRITE_AUTO_BACKUP", "all")
    mock4 = GrampsMock()
    ctx4 = make_ctx(tmp_path, mock4, admin=False)
    with pytest.raises(ToolError):
        await create_note(ctx4, {"text": "blocked"})
    assert mock4.count("POST", "/api/notes/") == 0


@pytest.mark.anyio
async def test_auto_backup_failure_aborts_before_mutation(env, tmp_path, monkeypatch):
    monkeypatch.setenv("GRAMPS_MCP_WRITE_AUTO_BACKUP", "all")
    mock = GrampsMock()
    mock.fail_backups = True
    ctx = make_ctx(tmp_path, mock)
    with pytest.raises(ToolError):
        await create_note(ctx, {"text": "blocked"})
    assert mock.count("POST", "/api/notes/") == 0

    monkeypatch.setenv("GRAMPS_MCP_WRITE_AUTO_BACKUP_BEST_EFFORT", "true")
    mock2 = GrampsMock()
    mock2.fail_backups = True
    ctx2 = make_ctx(tmp_path, mock2)
    result = await create_note(ctx2, {"text": "best effort"})
    assert result["write_batch_status"] == "applied"
    store = ctx2.request_context.lifespan_context["journal_store"]
    batch = store.load_batch(result["write_batch_id"])
    assert batch.backup.status == "failed"
    assert mock2.count("POST", "/api/notes/") == 1


@pytest.mark.anyio
async def test_cross_tree_and_unverified_identity_refusals(env, tmp_path):
    mock = GrampsMock()
    ctx = make_ctx(tmp_path, mock)
    result = await create_note(ctx, {"text": "tree1"})
    store = ctx.request_context.lifespan_context["journal_store"]
    batch = store.load_batch(result["write_batch_id"])

    other_tree = TreeIdentity(
        api_url="http://gramps.test",
        account_id="tester",
        tree_id="tree2",
        tree_identity_verified=True,
    )
    other_ctx = make_ctx(tmp_path, mock, tree=other_tree)
    with pytest.raises(ToolError):
        await gramps_undo_write_batch(
            other_ctx, batch.id, dry_run=False, confirm=True
        )

    unverified = TreeIdentity(
        api_url="http://gramps.test",
        account_id="tester",
        tree_id="tree1",
        tree_identity_verified=False,
    )
    unverified_ctx = make_ctx(tmp_path, mock, tree=unverified)
    with pytest.raises(ToolError):
        await gramps_undo_write_batch(
            unverified_ctx, batch.id, dry_run=False, confirm=True
        )


@pytest.mark.anyio
async def test_snapshot_read_gating_and_batch_tools(env, tmp_path):
    mock = GrampsMock()
    ctx = make_ctx(tmp_path, mock)
    result = await create_note(ctx, {"text": "secret"})
    store = ctx.request_context.lifespan_context["journal_store"]
    batch_id = result["write_batch_id"]

    read_only_ctx = make_ctx(tmp_path, mock, writes=False)
    with pytest.raises(ToolError):
        await gramps_get_write_batch(
            read_only_ctx, batch_id, include_snapshots=True
        )
    view = await gramps_get_write_batch(read_only_ctx, batch_id)
    assert "request" not in view["batch"]["operations"][0]

    listed = await gramps_list_write_batches(ctx)
    assert listed["count"] == 1
    assert listed["batches"][0]["id"] == batch_id

    with pytest.raises(ToolError):
        await gramps_discard_write_batch(ctx, batch_id, confirm=False)
    discarded = await gramps_discard_write_batch(
        ctx, batch_id, confirm=True
    )
    assert discarded["deleted"] is True
    assert store.list_batches()[0] == []


@pytest.mark.anyio
async def test_noop_batch_is_deleted_and_key_released(env, tmp_path):
    mock = GrampsMock()
    ctx = make_ctx(tmp_path, mock)
    result = await noop_tool(ctx, idempotency_key="noop-key")
    assert result == {"already_applied": True, "status": "applied"}
    store = ctx.request_context.lifespan_context["journal_store"]
    assert store.list_batches()[0] == []
    assert store.get_idempotency("noop_tool", "noop-key") is None


@pytest.mark.anyio
async def test_journal_disabled_rejects_key_and_skips_batch(env, tmp_path, monkeypatch):
    monkeypatch.setenv("GRAMPS_MCP_WRITE_JOURNAL", "false")
    mock = GrampsMock()
    ctx = make_ctx(tmp_path, mock)
    with pytest.raises(ToolError):
        await create_note(ctx, {"text": "x"}, idempotency_key="key")
    result = await create_note(ctx, {"text": "x"})
    assert result["operation"] == "created"
    store = ctx.request_context.lifespan_context["journal_store"]
    assert store.list_batches()[0] == []
    assert mock.count("POST", "/api/notes/") == 1


@pytest.mark.anyio
async def test_nested_calls_share_one_batch(env, tmp_path):
    mock = GrampsMock()
    ctx = make_ctx(tmp_path, mock)
    result = await outer_tool(ctx, idempotency_key="outer-key")
    store = ctx.request_context.lifespan_context["journal_store"]
    batches, _ = store.list_batches()
    assert len(batches) == 1
    # The suspended nested call executed but did not add a duplicate
    # operation to the outer batch.
    assert len(batches[0].operations) == 1
    assert result["write_batch_id"] == batches[0].id


@pytest.mark.anyio
async def test_metadata_snapshot_mode_disables_compensation(env, tmp_path):
    mock = GrampsMock()
    mock.seed("notes", note("n1", "before"), '"v1"')
    ctx = make_ctx(tmp_path, mock)
    metadata_store = WriteJournalStore(
        tmp_path / "journal", snapshot_mode="metadata"
    )
    ctx.request_context.lifespan_context["journal_store"] = metadata_store

    result = await update_note(
        ctx, "n1", {"text": {"_class": "StyledText", "string": "after"}}
    )
    batch = metadata_store.load_batch(result["write_batch_id"])
    assert batch.operations[0].before_ref
    assert (
        metadata_store.read_snapshot_record(
            batch.id, batch.operations[0].before_ref
        )
        is None
    )
    preview = await gramps_undo_write_batch(
        ctx, batch.id, dry_run=True, mode="compensate"
    )
    assert preview["steps"][0]["kind"] == "manual"
    assert preview["manual_restore_required"] is True
    undo = await gramps_undo_write_batch(
        ctx, batch.id, dry_run=False, confirm=True, mode="compensate"
    )
    assert undo["status"] == "undo_partial"
    assert mock.objects["/api/notes/n1"]["text"]["string"] == "after"


@pytest.mark.anyio
async def test_merge_undo_plan_executes_stored_steps(env, tmp_path):
    mock = GrampsMock()
    mock.transactions = [
        {"id": 11, "changes": []},
        {"id": 12, "changes": []},
    ]
    ctx = make_ctx(tmp_path, mock)
    store = ctx.request_context.lifespan_context["journal_store"]
    batch = store.create_batch(
        WriteBatch(
            id=new_batch_id(),
            tool="gramps_merge_records",
            origin="merge",
            status="applied",
            tree=TreeIdentity(
                api_url="http://gramps.test",
                account_id="tester",
                tree_id="tree1",
                tree_identity_verified=True,
            ),
            references={
                "merge_undo_plan": {
                    "complete": True,
                    "steps": [
                        {
                            "order": 1,
                            "role": "post_merge_update",
                            "transaction_id": 11,
                        },
                        {
                            "order": 2,
                            "role": "merge",
                            "transaction_id": 12,
                        },
                    ],
                }
            },
        )
    )
    result = await gramps_undo_write_batch(
        ctx, batch.id, dry_run=False, confirm=True
    )
    assert result["status"] == "undone"
    assert mock.undo_calls == [11, 12]
    assert store.load_batch(batch.id).status == "undone"


@pytest.mark.anyio
async def test_recover_retry_refuses_unknown_outcomes(env, tmp_path):
    mock = GrampsMock()
    mock.seed("notes", note("n1", "before"), '"v1"')
    ctx = make_ctx(tmp_path, mock)

    @journal_tool(origin="direct")
    async def update_ambiguous(
        ctx: FakeCtx,
        handle: str,
        dry_run: bool = False,
        idempotency_key: str | None = None,
        auto_backup: bool | None = None,
    ) -> dict[str, Any]:
        recorder = current_recorder()
        gramps = ctx.request_context.lifespan_context["client"]
        response = await gramps.get_response(
            f"/api/notes/{handle}", use_cache=False
        )
        existing = response.json()
        operation = recorder.begin_operation(
            op="update",
            object_type="note",
            handle=handle,
            request={"object": existing},
            before=existing,
            before_etag=response.headers.get("ETag"),
            before_fingerprint=record_fingerprint(existing),
        )
        await recorder.mark_post_started(operation.order)
        await gramps.put_json(f"/api/notes/{handle}", json=existing)
        raise RuntimeError("response lost after update")

    with pytest.raises(RuntimeError):
        await update_ambiguous(ctx, "n1")
    store = ctx.request_context.lifespan_context["journal_store"]
    batch = store.list_batches()[0][0]
    # Removing the object makes an update outcome genuinely unknowable.
    mock.objects.clear()
    with pytest.raises(ToolError):
        await gramps_recover_write_batch(
            ctx, batch.id, action="retry", dry_run=False, confirm=True
        )


@pytest.mark.anyio
async def test_discard_protected_batch_requires_force(env, tmp_path):
    mock = GrampsMock()
    ctx = make_ctx(tmp_path, mock)
    store = ctx.request_context.lifespan_context["journal_store"]
    batch = store.create_batch(
        WriteBatch(
            id=new_batch_id(),
            tool="gramps_create_note",
            origin="direct",
            status="applying",
            attempt_id=new_attempt_id(),
            lease_expires_at=(utcnow() + timedelta(minutes=5)).isoformat(),
        )
    )
    with pytest.raises(ToolError):
        await gramps_discard_write_batch(
            ctx, batch.id, confirm=True, force=False
        )
    result = await gramps_discard_write_batch(
        ctx, batch.id, confirm=True, force=True
    )
    assert result["deleted"] is True
    with pytest.raises(BatchNotFoundError):
        store.load_batch(batch.id)


@pytest.mark.anyio
async def test_fail_operation_infers_ambiguity_from_post_started(env, tmp_path):
    store = WriteJournalStore(tmp_path / "journal")

    async def fail_at(order_marker: bool, *, explicit: bool | None = None):
        batch = store.create_batch(
            WriteBatch(
                id=new_batch_id(),
                tool="gramps_update_note",
                origin="direct",
            )
        )
        recorder = BatchRecorder(store, batch.id)
        operation = recorder.begin_operation(
            op="update", object_type="note", handle="n1"
        )
        if order_marker:
            await recorder.mark_post_started(operation.order)
        if explicit is None:
            recorder.fail_operation(operation.order, RuntimeError("boom"))
        else:
            recorder.fail_operation(
                operation.order, RuntimeError("boom"), ambiguous=explicit
            )
        return store.load_batch(batch.id).operations[0].status

    assert await fail_at(True) == "unknown"
    assert await fail_at(False) == "failed"
    assert await fail_at(True, explicit=False) == "failed"


@pytest.mark.anyio
async def test_finish_operation_adopts_server_assigned_create_handle(
    env, tmp_path
):
    store = WriteJournalStore(tmp_path / "journal")
    batch = store.create_batch(
        WriteBatch(
            id=new_batch_id(),
            tool="gramps_create_note",
            origin="direct",
        )
    )
    recorder = BatchRecorder(store, batch.id)
    operation = recorder.begin_operation(
        op="create", object_type="note", planned_handle="client-handle"
    )
    await recorder.mark_post_started(operation.order)
    recorder.finish_operation(
        operation.order,
        after={
            "_class": "Note",
            "handle": "server-handle",
            "text": {"string": "created"},
        },
    )
    stored = store.load_batch(batch.id).operations[0]
    assert stored.handle == "server-handle"
    assert stored.target_handle == "server-handle"
    assert stored.after_ref is not None


@pytest.mark.anyio
async def test_retry_replaces_stale_result_for_idempotent_replay(env, tmp_path):
    mock = GrampsMock()
    ctx = make_ctx(tmp_path, mock)
    state = {"fail": True}

    @journal_tool(origin="direct")
    async def flaky_create(
        ctx: FakeCtx,
        text: str,
        idempotency_key: str | None = None,
        auto_backup: bool | None = None,
    ) -> dict[str, Any]:
        if state["fail"]:
            state["fail"] = False
            return {"status": "failed", "error": "temporary failure"}
        recorder = current_recorder()
        handle = new_client_handle()
        obj = note(handle, text)
        operation = recorder.begin_operation(
            op="create",
            object_type="note",
            planned_handle=handle,
            request={"object": obj},
        )
        await recorder.mark_post_started(operation.order)
        payload = await ctx.request_context.lifespan_context[
            "client"
        ].post_json("/api/notes/", json=obj)
        created = payload[0]
        recorder.finish_operation(
            operation.order,
            after=created,
            after_fingerprint=record_fingerprint(created),
        )
        return {"operation": "created", "handle": handle}

    first = await flaky_create(ctx, "hello", idempotency_key="flaky-key")
    assert first["write_batch_status"] == "failed"
    store = ctx.request_context.lifespan_context["journal_store"]
    batch = store.load_batch(first["write_batch_id"])
    old_ref = batch.result_ref
    assert old_ref is not None
    assert store.read_result(batch.id, old_ref)["error"] == "temporary failure"

    second = await flaky_create(ctx, "hello", idempotency_key="flaky-key")
    assert second["write_batch_status"] == "applied"
    batch = store.load_batch(second["write_batch_id"])
    assert batch.result_ref is not None
    assert batch.result_ref != old_ref
    assert store.read_result(batch.id, batch.result_ref)["handle"] == second[
        "handle"
    ]

    replayed = await flaky_create(ctx, "hello", idempotency_key="flaky-key")
    assert replayed["idempotent_replay"] is True
    assert replayed["handle"] == second["handle"]
    assert "error" not in replayed
    assert mock.count("POST", "/api/notes/") == 1


@pytest.mark.anyio
async def test_recover_retry_replaces_stale_replay_result(env, tmp_path):
    mock = GrampsMock()
    ctx = make_ctx(tmp_path, mock)

    @journal_tool(origin="direct")
    async def fails_once(
        ctx: FakeCtx,
        idempotency_key: str | None = None,
        auto_backup: bool | None = None,
    ) -> dict[str, Any]:
        return {"status": "failed", "error": "old failure"}

    first = await fails_once(ctx, idempotency_key="recover-replay")
    store = ctx.request_context.lifespan_context["journal_store"]
    batch = store.load_batch(first["write_batch_id"])
    assert batch.result_ref is not None
    assert store.read_result(batch.id, batch.result_ref)["error"] == "old failure"

    recovered = await gramps_recover_write_batch(
        ctx,
        batch.id,
        action="retry",
        dry_run=False,
        confirm=True,
    )
    assert recovered["status"] == "applied"
    batch = store.load_batch(batch.id)
    assert batch.result_ref is not None
    assert store.read_result(batch.id, batch.result_ref)["status"] == "applied"

    replayed = await fails_once(ctx, idempotency_key="recover-replay")
    assert replayed["idempotent_replay"] is True
    assert replayed["status"] == "applied"
    assert "error" not in replayed


@pytest.mark.anyio
async def test_envelope_only_failures_are_preserved(env, tmp_path):
    mock = GrampsMock()
    ctx = make_ctx(tmp_path, mock)

    @journal_tool(origin="diff", record_operations=False)
    async def envelope_with_reference(
        ctx: FakeCtx,
        idempotency_key: str | None = None,
        auto_backup: bool | None = None,
    ) -> dict[str, Any]:
        recorder = current_recorder()
        recorder.set_reference("diff_session_id", "diff-1")
        raise RuntimeError("failed after the delegated mutation")

    @journal_tool(origin="diff", record_operations=False)
    async def envelope_without_operations(
        ctx: FakeCtx,
        idempotency_key: str | None = None,
        auto_backup: bool | None = None,
    ) -> dict[str, Any]:
        raise RuntimeError("failed before recording anything")

    @journal_tool(origin="direct")
    async def backup_then_fail(
        ctx: FakeCtx,
        idempotency_key: str | None = None,
        auto_backup: bool | None = None,
    ) -> dict[str, Any]:
        recorder = current_recorder()
        await recorder.mark_post_started(0)
        raise RuntimeError("failed after the pre-write backup")

    @journal_tool(origin="direct")
    async def empty_failure(
        ctx: FakeCtx,
        idempotency_key: str | None = None,
        auto_backup: bool | None = None,
    ) -> dict[str, Any]:
        raise RuntimeError("validation failed before journaling")

    with pytest.raises(RuntimeError):
        await envelope_with_reference(ctx, idempotency_key="env-ref")
    with pytest.raises(RuntimeError):
        await envelope_without_operations(ctx, idempotency_key="env-bare")
    with pytest.raises(RuntimeError):
        await backup_then_fail(
            ctx, idempotency_key="env-backup", auto_backup=True
        )
    with pytest.raises(RuntimeError):
        await empty_failure(ctx, idempotency_key="env-empty")

    store = ctx.request_context.lifespan_context["journal_store"]
    batches, _ = store.list_batches()
    by_key = {
        batch.idempotency_key_hash: batch
        for batch in batches
        if batch.idempotency_key_hash
    }
    assert len(batches) == 3
    assert any(
        batch.references.get("diff_session_id") == "diff-1"
        for batch in batches
    )
    assert any(batch.backup.requested for batch in batches)
    assert len(by_key) == 3
    assert store.get_idempotency("empty_failure", "env-empty") is None


@pytest.mark.anyio
async def test_snapshot_tamper_is_detected_before_undo(env, tmp_path):
    mock = GrampsMock()
    mock.seed("notes", note("n1", "before"), '"v1"')
    ctx = make_ctx(tmp_path, mock)
    result = await update_note(
        ctx, "n1", {"text": {"_class": "StyledText", "string": "after"}}
    )
    store = ctx.request_context.lifespan_context["journal_store"]
    batch = store.load_batch(result["write_batch_id"])
    operation = batch.operations[0]

    tampered = {
        "schema_version": 1,
        "mode": "full",
        "order": operation.order,
        "phase": "before",
        "object_type": "Note",
        "handle": "n1",
        "etag": '"v1"',
        "fingerprint": None,
        "record": note("n1", "tampered"),
    }
    store._atomic_write(
        store.snapshot_path(batch.id, operation.order, "before"),
        gzip.compress(canonical_json(tampered), mtime=0),
    )
    with pytest.raises(IntegrityError):
        await gramps_undo_write_batch(
            ctx, batch.id, dry_run=True, mode="compensate"
        )


@pytest.mark.anyio
async def test_subset_transaction_undo_leaves_batch_non_terminal(env, tmp_path):
    mock = GrampsMock()
    ctx = make_ctx(tmp_path, mock)
    result = await create_two_notes(ctx, ["one", "two"])
    store = ctx.request_context.lifespan_context["journal_store"]
    batch = store.load_batch(result["write_batch_id"])
    for operation, transaction_id in zip(batch.operations, (101, 102)):
        operation.transaction_ids = [transaction_id]
        store.append_event(
            batch.id,
            "test_transaction_id",
            operation_order=operation.order,
            payload={"operation": operation.model_dump(mode="json")},
        )
    mock.transactions = [
        {"id": 101, "changes": []},
        {"id": 102, "changes": []},
    ]

    undo = await gramps_undo_write_batch(
        ctx,
        batch.id,
        dry_run=False,
        confirm=True,
        transaction_ids=[101],
    )
    assert undo["status"] == "undo_partial"
    assert undo["covers_all_applied"] is False
    assert undo["uncovered_operations"] == [2]
    assert mock.undo_calls == [101]
    assert store.load_batch(batch.id).status == "undo_partial"


@pytest.mark.anyio
async def test_undo_stops_after_failure_unless_forced(env, tmp_path):
    mock = GrampsMock()
    ctx = make_ctx(tmp_path, mock)
    result = await create_two_notes(ctx, ["one", "two"])
    store = ctx.request_context.lifespan_context["journal_store"]
    batch = store.load_batch(result["write_batch_id"])
    first, second = [op.target_handle for op in batch.operations]
    assert first and second
    # Compensation runs in reverse operation order, so the second create is
    # attempted first.
    mock.fail_delete_paths.add(f"/api/notes/{second}")

    stopped = await gramps_undo_write_batch(
        ctx, batch.id, dry_run=False, confirm=True, mode="compensate"
    )
    assert stopped["status"] == "undo_partial"
    assert len(stopped["steps"]) == 1
    assert f"/api/notes/{first}" in mock.objects

    continued = await gramps_undo_write_batch(
        ctx,
        batch.id,
        dry_run=False,
        confirm=True,
        mode="compensate",
        force=True,
    )
    assert continued["status"] == "undo_partial"
    assert len(continued["steps"]) == 2
    assert f"/api/notes/{first}" not in mock.objects


@pytest.mark.anyio
async def test_active_lease_blocks_undo_retry_and_abandon(env, tmp_path):
    mock = GrampsMock()
    ctx = make_ctx(tmp_path, mock)
    store = ctx.request_context.lifespan_context["journal_store"]
    tree = TreeIdentity(
        api_url="http://gramps.test",
        account_id="tester",
        tree_id="tree1",
        tree_identity_verified=True,
    )
    batch = store.create_batch(
        WriteBatch(
            id=new_batch_id(),
            tool="gramps_create_note",
            origin="direct",
            status="applying",
            attempt_id=new_attempt_id(),
            lease_expires_at=(utcnow() + timedelta(minutes=5)).isoformat(),
            tree=tree,
        )
    )

    with pytest.raises(ToolError):
        await gramps_undo_write_batch(ctx, batch.id, dry_run=True)
    with pytest.raises(ToolError):
        await gramps_recover_write_batch(
            ctx,
            batch.id,
            action="retry",
            dry_run=False,
            confirm=True,
        )
    with pytest.raises(ToolError):
        await gramps_recover_write_batch(
            ctx,
            batch.id,
            action="abandon",
            dry_run=False,
            confirm=True,
        )


@pytest.mark.anyio
async def test_ambiguous_batch_undo_requires_force(env, tmp_path):
    mock = GrampsMock()
    ctx = make_ctx(tmp_path, mock)
    with pytest.raises(RuntimeError):
        await create_note_ambiguous(ctx, {"text": "maybe"})
    store = ctx.request_context.lifespan_context["journal_store"]
    batch = store.list_batches()[0][0]
    assert batch.status == "needs_reconciliation"
    with pytest.raises(ToolError):
        await gramps_undo_write_batch(ctx, batch.id, dry_run=True)
    preview = await gramps_undo_write_batch(
        ctx, batch.id, dry_run=True, force=True
    )
    assert preview["dry_run"] is True
    assert preview["covers_all_applied"] is False

    # Forcing past an ambiguous operation must not mark the batch fully
    # undone: the unknown mutation was not covered by the undo plan.
    forced = await gramps_undo_write_batch(
        ctx,
        batch.id,
        dry_run=False,
        confirm=True,
        mode="compensate",
        force=True,
    )
    assert forced["status"] == "undo_partial"
    assert forced["covers_all_applied"] is False
    assert forced["uncovered_operations"] == [1]
    assert store.load_batch(batch.id).status == "undo_partial"


@pytest.mark.anyio
async def test_requires_admin_is_enforced_by_journal_tool(env, tmp_path):
    mock = GrampsMock()

    @journal_tool(origin="extras", requires_admin=True)
    async def admin_only(
        ctx: FakeCtx,
        idempotency_key: str | None = None,
        auto_backup: bool | None = None,
    ) -> dict[str, Any]:
        return {"ok": True}

    denied = make_ctx(tmp_path, mock, admin=False)
    with pytest.raises(ToolError):
        await admin_only(denied)

    allowed = make_ctx(tmp_path, mock, admin=True)
    result = await admin_only(allowed)
    assert result["ok"] is True


@journal_tool(origin="workflow")
async def create_then_update_note(
    ctx: FakeCtx,
    text: str,
    updated_text: str,
    idempotency_key: str | None = None,
    auto_backup: bool | None = None,
) -> dict[str, Any]:
    created = await create_note(ctx, {"text": text})
    return await update_note(
        ctx,
        created["handle"],
        {"text": {"_class": "StyledText", "string": updated_text}},
    )


@pytest.mark.anyio
async def test_workflow_compensation_runs_in_reverse_order(env, tmp_path):
    mock = GrampsMock()
    ctx = make_ctx(tmp_path, mock)
    result = await create_then_update_note(ctx, "before", "after")
    store = ctx.request_context.lifespan_context["journal_store"]
    batch = store.load_batch(result["write_batch_id"])
    assert [operation.op for operation in batch.operations] == [
        "create",
        "update",
    ]

    preview = await gramps_undo_write_batch(
        ctx, batch.id, dry_run=True, mode="compensate"
    )
    assert [step["operation_order"] for step in preview["steps"]] == [2, 1]
    assert all(step["ok"] for step in preview["steps"])

    undo = await gramps_undo_write_batch(
        ctx, batch.id, dry_run=False, confirm=True, mode="compensate"
    )
    assert undo["status"] == "undone"
    assert mock.objects == {}


@pytest.mark.anyio
async def test_empty_envelope_early_return_deletes_batch(env, tmp_path):
    mock = GrampsMock()
    ctx = make_ctx(tmp_path, mock)

    @journal_tool(origin="diff", record_operations=False)
    async def needs_force_confirmation(
        ctx: FakeCtx,
        idempotency_key: str | None = None,
        auto_backup: bool | None = None,
    ) -> dict[str, Any]:
        return {"requires_force_confirmation": True, "force_token": "token"}

    result = await needs_force_confirmation(
        ctx, idempotency_key="empty-envelope"
    )
    assert result == {
        "requires_force_confirmation": True,
        "force_token": "token",
    }
    store = ctx.request_context.lifespan_context["journal_store"]
    assert store.list_batches()[0] == []
    assert (
        store.get_idempotency("needs_force_confirmation", "empty-envelope")
        is None
    )


def record_extra_operation(
    store: WriteJournalStore,
    *,
    op: str,
    request: dict[str, Any],
    before: dict[str, Any] | None = None,
    handle: str | None = None,
) -> WriteBatch:
    batch = store.create_batch(
        WriteBatch(
            id=new_batch_id(),
            tool=f"gramps_{op}",
            origin="extras",
            tree=TreeIdentity(
                api_url="http://gramps.test",
                account_id="tester",
                tree_id="tree1",
                tree_identity_verified=True,
            ),
        )
    )
    recorder = BatchRecorder(store, batch.id)
    operation = recorder.begin_operation(
        op=op,
        object_type="unknown",
        handle=handle,
        request=request,
        before=before,
        undoable=False,
        undo_kind=op,
        undo_note="manual fallback",
    )
    recorder.finish_operation(operation.order, result={"ok": True})
    recorder.finalize("applied", result={"ok": True})
    return store.load_batch(batch.id)


@pytest.mark.anyio
async def test_extras_bookmark_and_name_group_compensation(env, tmp_path):
    mock = GrampsMock()
    ctx = make_ctx(tmp_path, mock)
    store = ctx.request_context.lifespan_context["journal_store"]

    bookmark = record_extra_operation(
        store,
        op="bookmark",
        handle="n1",
        request={
            "namespace": "notes",
            "handle": "n1",
            "bookmarked": True,
        },
    )
    undo = await gramps_undo_write_batch(
        ctx, bookmark.id, dry_run=False, confirm=True, mode="compensate"
    )
    assert undo["status"] == "undone"
    assert undo["steps"][0]["step"]["kind"] == "bookmark"
    assert mock.requests[-1]["method"] == "DELETE"
    assert mock.requests[-1]["path"] == "/api/bookmarks/notes/n1"

    name_group = record_extra_operation(
        store,
        op="name_group",
        request={"surname": "Smith", "group": "Smyth"},
    )
    undo = await gramps_undo_write_batch(
        ctx, name_group.id, dry_run=False, confirm=True, mode="compensate"
    )
    assert undo["status"] == "undone"
    assert undo["steps"][0]["step"]["kind"] == "name_group"
    assert mock.requests[-1]["method"] == "POST"
    assert mock.requests[-1]["path"] == "/api/name-groups/Smith/Smith"


@pytest.mark.anyio
async def test_extras_filter_and_researcher_compensation(env, tmp_path):
    mock = GrampsMock()
    ctx = make_ctx(tmp_path, mock)
    store = ctx.request_context.lifespan_context["journal_store"]
    before_filter = {
        "name": "MyFilter",
        "comment": "old",
        "rules": [{"rule": "x"}],
        "function": "and",
        "invert": False,
    }

    created = record_extra_operation(
        store,
        op="filter_save",
        request={"namespace": "notes", "name": "MyFilter", "update": False},
    )
    undo = await gramps_undo_write_batch(
        ctx, created.id, dry_run=False, confirm=True, mode="compensate"
    )
    assert undo["status"] == "undone"
    assert undo["steps"][0]["step"]["kind"] == "filter_delete"
    assert mock.requests[-1]["method"] == "DELETE"
    assert mock.requests[-1]["path"] == "/api/filters/notes/MyFilter"

    updated = record_extra_operation(
        store,
        op="filter_save",
        request={"namespace": "notes", "name": "MyFilter", "update": True},
        before=before_filter,
    )
    undo = await gramps_undo_write_batch(
        ctx, updated.id, dry_run=False, confirm=True, mode="compensate"
    )
    assert undo["status"] == "undone"
    assert undo["steps"][0]["step"]["kind"] == "filter_restore"
    assert mock.requests[-1]["method"] == "PUT"
    assert mock.requests[-1]["path"] == "/api/filters/notes"
    assert mock.requests[-1]["json"] == before_filter

    deleted = record_extra_operation(
        store,
        op="filter_delete",
        request={"namespace": "notes", "name": "MyFilter", "force": False},
        before=before_filter,
    )
    undo = await gramps_undo_write_batch(
        ctx, deleted.id, dry_run=False, confirm=True, mode="compensate"
    )
    assert undo["status"] == "undone"
    assert undo["steps"][0]["step"]["kind"] == "filter_restore"
    assert mock.requests[-1]["method"] == "POST"
    assert mock.requests[-1]["path"] == "/api/filters/notes"
    assert mock.requests[-1]["json"] == before_filter

    researcher = {"name": "Old Name", "email": "old@example.test"}
    updated_researcher = record_extra_operation(
        store,
        op="researcher_update",
        request={"fields": ["name"]},
        before=researcher,
    )
    undo = await gramps_undo_write_batch(
        ctx,
        updated_researcher.id,
        dry_run=False,
        confirm=True,
        mode="compensate",
    )
    assert undo["status"] == "undone"
    assert undo["steps"][0]["step"]["kind"] == "researcher_restore"
    assert mock.requests[-1]["method"] == "PUT"
    assert mock.requests[-1]["path"] == "/api/metadata/researcher/"
    assert mock.requests[-1]["json"] == researcher


@pytest.mark.anyio
async def test_compensation_delete_sends_if_match(env, tmp_path):
    mock = GrampsMock()
    ctx = make_ctx(tmp_path, mock)
    result = await create_note(ctx, {"text": "delete me"})
    handle = result["handle"]
    etag = mock.etags[handle]

    undo = await gramps_undo_write_batch(
        ctx,
        result["write_batch_id"],
        dry_run=False,
        confirm=True,
        mode="compensate",
    )
    assert undo["status"] == "undone"
    deletes = [
        request
        for request in mock.requests
        if request["method"] == "DELETE"
    ]
    assert deletes
    assert deletes[-1]["headers"].get("if-match") == etag


@journal_tool(origin="merge")
async def run_merge_plan(
    ctx: FakeCtx,
    plan: dict[str, Any],
    idempotency_key: str | None = None,
    auto_backup: bool | None = None,
) -> dict[str, Any]:
    return await execute_merge_plan(ctx, plan)


@pytest.mark.anyio
async def test_merge_preflight_failure_is_not_ambiguous(env, tmp_path):
    mock = GrampsMock()
    mock.seed("notes", note("p1", "one"), '"e1"')
    mock.seed("notes", note("p2", "two"), '"e2"')
    ctx = make_ctx(tmp_path, mock)
    plan = {
        "version": 1,
        "object_type": "note",
        "phoenix_handle": "p1",
        "titanic_handle": "p2",
        "choices": {},
        "values": {},
        "family_merger": True,
        "preserve_non_surviving_names": True,
        "phoenix_father_handle": None,
        "phoenix_mother_handle": None,
        "explicit_choices": [],
        "unresolved_conflicts": [],
        "phoenix_fingerprint": "sha256:phoenix",
        "titanic_fingerprint": "sha256:titanic",
    }
    with pytest.raises(Exception):
        await run_merge_plan(ctx, plan)
    store = ctx.request_context.lifespan_context["journal_store"]
    batch = store.list_batches()[0][0]
    assert batch.status == "failed"
    assert batch.operations[0].status == "failed"
    assert batch.operations[0].status != "unknown"


def make_tree() -> TreeIdentity:
    return TreeIdentity(
        api_url="http://gramps.test",
        account_id="tester",
        tree_id="tree1",
        tree_identity_verified=True,
    )


@pytest.mark.anyio
async def test_diff_retry_passes_plan_hash_and_routes_undo(
    env, tmp_path, monkeypatch
):
    calls: list[tuple[str, str, dict[str, Any]]] = []

    async def fake_apply(ctx, session_id, **kwargs):
        calls.append(("apply", session_id, kwargs))
        return {"status": "applied"}

    async def fake_undo(ctx, session_id, **kwargs):
        calls.append(("undo", session_id, kwargs))
        return {"status": "undone"}

    monkeypatch.setattr("gramps_mcp.diff_tools.gramps_apply_diff", fake_apply)
    monkeypatch.setattr("gramps_mcp.diff_tools.gramps_undo_diff", fake_undo)
    mock = GrampsMock()
    ctx = make_ctx(tmp_path, mock)
    store = ctx.request_context.lifespan_context["journal_store"]

    apply_batch = store.create_batch(
        WriteBatch(
            id=new_batch_id(),
            tool="gramps_apply_diff",
            origin="diff",
            record_operations=False,
            status="failed",
            tree=make_tree(),
            references={
                "diff_session_id": "ds1",
                "plan_hash": "plan-hash-1",
            },
        )
    )
    applied = await gramps_recover_write_batch(
        ctx,
        apply_batch.id,
        action="retry",
        dry_run=False,
        confirm=True,
        force=True,
    )
    assert applied["status"] == "applied"
    assert calls[0][0] == "apply"
    assert calls[0][1] == "ds1"
    assert calls[0][2]["plan_hash"] == "plan-hash-1"

    undo_batch = store.create_batch(
        WriteBatch(
            id=new_batch_id(),
            tool="gramps_undo_diff",
            origin="diff",
            record_operations=False,
            status="failed",
            tree=make_tree(),
            references={
                "diff_session_id": "ds1",
                "undo_diff_session_id": "ds1",
            },
        )
    )
    undone = await gramps_recover_write_batch(
        ctx,
        undo_batch.id,
        action="retry",
        dry_run=False,
        confirm=True,
        force=True,
    )
    assert undone["status"] == "undone"
    assert calls[1][0] == "undo"
    assert calls[1][1] == "ds1"


@pytest.mark.anyio
async def test_envelope_retry_reexecutes_native_tools(env, tmp_path):
    mock = GrampsMock()
    ctx = make_ctx(tmp_path, mock)
    store = ctx.request_context.lifespan_context["journal_store"]

    def envelope(tool: str, **kwargs) -> WriteBatch:
        return store.create_batch(
            WriteBatch(
                id=new_batch_id(),
                tool=tool,
                origin="extras",
                record_operations=False,
                status="failed",
                tree=make_tree(),
                **kwargs,
            )
        )

    backup = envelope("gramps_create_backup")
    result = await gramps_recover_write_batch(
        ctx, backup.id, action="retry", dry_run=False, confirm=True
    )
    assert result["status"] == "applied"
    assert mock.count("POST", "/api/backups/") == 1

    reindex = envelope(
        "gramps_reindex_search", result_summary={"full": True}
    )
    result = await gramps_recover_write_batch(
        ctx, reindex.id, action="retry", dry_run=False, confirm=True
    )
    assert result["status"] == "applied"
    assert mock.count("POST", "/api/search/index/") == 1

    ocr = envelope(
        "gramps_ocr_media",
        result_summary={"handle": "m1", "lang": "eng", "format": "string"},
    )
    result = await gramps_recover_write_batch(
        ctx, ocr.id, action="retry", dry_run=False, confirm=True
    )
    assert result["status"] == "applied"
    assert mock.count("POST", "/api/media/m1/ocr") == 1

    archive = envelope("gramps_create_media_archive")
    result = await gramps_recover_write_batch(
        ctx, archive.id, action="retry", dry_run=False, confirm=True
    )
    assert result["status"] == "applied"
    assert mock.count("POST", "/api/media/archive/") == 1

    undo_transaction = envelope(
        "gramps_undo_transaction",
        references={"undone_transaction_id": 5},
    )
    result = await gramps_recover_write_batch(
        ctx,
        undo_transaction.id,
        action="retry",
        dry_run=False,
        confirm=True,
    )
    assert result["status"] == "applied"
    assert mock.undo_calls == [5]


@pytest.mark.anyio
async def test_merge_retry_marks_operation_applied(
    env, tmp_path, monkeypatch
):
    async def fake_merge(ctx, plan, **kwargs):
        return {
            "operation": "merged",
            "phoenix": {"handle": "p1"},
            "merge": {"transaction_id": 5},
        }

    monkeypatch.setattr("gramps_mcp.merge.execute_merge_plan", fake_merge)
    mock = GrampsMock()
    ctx = make_ctx(tmp_path, mock)
    store = ctx.request_context.lifespan_context["journal_store"]
    batch = store.create_batch(
        WriteBatch(
            id=new_batch_id(),
            tool="gramps_merge_records",
            origin="merge",
            status="failed",
            tree=make_tree(),
            references={
                "merge_plan": {
                    "object_type": "note",
                    "phoenix_handle": "p1",
                    "titanic_handle": "p2",
                }
            },
        )
    )
    operation = JournalOperation(
        order=1,
        op="merge",
        object_type="note",
        handle="p1",
        status="failed",
    )
    store.append_event(
        batch.id,
        "operation_intent",
        operation_order=1,
        payload={"operation": operation.model_dump(mode="json")},
    )

    result = await gramps_recover_write_batch(
        ctx, batch.id, action="retry", dry_run=False, confirm=True
    )
    assert result["status"] == "applied"
    stored = store.load_batch(batch.id)
    assert stored.status == "applied"
    assert stored.operations[0].status == "applied"
    assert stored.operations[0].transaction_ids == [5]


@pytest.mark.anyio
async def test_abandon_applied_requires_force_and_remains_undoable(
    env, tmp_path
):
    mock = GrampsMock()
    ctx = make_ctx(tmp_path, mock)
    created = await create_note(ctx, {"text": "keep me"})

    with pytest.raises(ToolError):
        await gramps_recover_write_batch(
            ctx,
            created["write_batch_id"],
            action="abandon",
            dry_run=False,
            confirm=True,
        )
    abandoned = await gramps_recover_write_batch(
        ctx,
        created["write_batch_id"],
        action="abandon",
        dry_run=False,
        confirm=True,
        force=True,
    )
    assert abandoned["status"] == "abandoned"
    assert "warning" in abandoned

    undo = await gramps_undo_write_batch(
        ctx,
        created["write_batch_id"],
        dry_run=False,
        confirm=True,
        mode="compensate",
    )
    assert undo.get("already_undone") is not True
    assert undo["status"] == "undone"
    assert mock.objects == {}


@pytest.mark.anyio
async def test_interactive_confirm_is_journaled(env, tmp_path):
    mock = GrampsMock()
    ctx = make_ctx(tmp_path, mock)

    @journal_tool(origin="direct", requires_confirm=True)
    async def interactive_tool(
        ctx: FakeCtx,
        confirm: bool = False,
        interactive_confirm: bool = False,
        idempotency_key: str | None = None,
        auto_backup: bool | None = None,
    ) -> dict[str, Any]:
        recorder = current_recorder()
        if recorder is not None:
            recorder.begin_operation(
                op="update",
                object_type="note",
                handle="n1",
                request={},
            )
        return {"ok": True}

    result = await interactive_tool(
        ctx, confirm=False, interactive_confirm=True
    )
    store = ctx.request_context.lifespan_context["journal_store"]
    batch = store.load_batch(result["write_batch_id"])
    assert batch.operations


@pytest.mark.anyio
async def test_failed_backup_is_retried_on_new_attempt(
    env, tmp_path, monkeypatch
):
    mock = GrampsMock()
    ctx = make_ctx(tmp_path, mock)
    store = ctx.request_context.lifespan_context["journal_store"]
    batch = store.create_batch(
        WriteBatch(
            id=new_batch_id(),
            tool="gramps_create_note",
            origin="direct",
            tree=make_tree(),
        )
    )
    failed_backup = BackupRecord(
        requested=True,
        status="failed",
        attempt_id="att_previous",
        error="boom",
    )
    store.append_event(
        batch.id,
        "backup_finished",
        payload={"batch": {"backup": failed_backup.model_dump(mode="json")}},
    )
    recorder = BatchRecorder(
        store,
        batch.id,
        attempt_id=new_attempt_id(),
        ctx=ctx,
        auto_backup=True,
    )
    backup = await recorder.ensure_backup()
    assert backup.status == "succeeded"
    assert mock.backup_posts == 1

    monkeypatch.setenv("GRAMPS_MCP_WRITE_AUTO_BACKUP_BEST_EFFORT", "true")
    other = store.create_batch(
        WriteBatch(
            id=new_batch_id(),
            tool="gramps_create_note",
            origin="direct",
            tree=make_tree(),
        )
    )
    store.append_event(
        other.id,
        "backup_finished",
        payload={"batch": {"backup": failed_backup.model_dump(mode="json")}},
    )
    best_effort = BatchRecorder(
        store,
        other.id,
        attempt_id=new_attempt_id(),
        ctx=ctx,
        auto_backup=True,
    )
    backup = await best_effort.ensure_backup()
    assert backup.status == "failed"
    assert mock.backup_posts == 1


@pytest.mark.anyio
async def test_backup_excluded_tool_honors_explicit_auto_backup(env, tmp_path):
    mock = GrampsMock()
    ctx = make_ctx(tmp_path, mock)

    @journal_tool(origin="extras", backup_excluded=True)
    async def excluded_tool(
        ctx: FakeCtx,
        idempotency_key: str | None = None,
        auto_backup: bool | None = None,
    ) -> dict[str, Any]:
        return {"ok": True}

    result = await excluded_tool(ctx, auto_backup=True)
    assert result["ok"] is True
    assert mock.backup_posts == 1


@pytest.mark.anyio
async def test_undo_and_recover_idempotency_keys(env, tmp_path):
    mock = GrampsMock()
    ctx = make_ctx(tmp_path, mock)
    created = await create_note(ctx, {"text": "once"})
    handle = created["handle"]

    first = await gramps_undo_write_batch(
        ctx,
        created["write_batch_id"],
        dry_run=False,
        confirm=True,
        mode="compensate",
        idempotency_key="undo-key",
    )
    delete_count = mock.count("DELETE", f"/api/notes/{handle}")
    second = await gramps_undo_write_batch(
        ctx,
        created["write_batch_id"],
        dry_run=False,
        confirm=True,
        mode="compensate",
        idempotency_key="undo-key",
    )
    assert first["status"] == "undone"
    assert second["idempotent_replay"] is True
    assert mock.count("DELETE", f"/api/notes/{handle}") == delete_count

    @journal_tool(origin="direct")
    async def fail_before_post(
        ctx: FakeCtx,
        data: dict[str, Any],
        dry_run: bool = False,
        idempotency_key: str | None = None,
        auto_backup: bool | None = None,
    ) -> dict[str, Any]:
        recorder = current_recorder()
        handle = new_client_handle()
        obj = note(handle, data["text"])
        operation = recorder.begin_operation(
            op="create",
            object_type="note",
            planned_handle=handle,
            request={"object": obj},
        )
        await recorder.mark_post_started(operation.order)
        raise RuntimeError("failed before the POST was sent")

    with pytest.raises(RuntimeError):
        await fail_before_post(ctx, {"text": "retry me"})
    store = ctx.request_context.lifespan_context["journal_store"]
    failed = next(
        item
        for item in store.list_batches()[0]
        if item.tool == "fail_before_post"
    )
    first_retry = await gramps_recover_write_batch(
        ctx,
        failed.id,
        action="retry",
        dry_run=False,
        confirm=True,
        idempotency_key="recover-key",
    )
    post_count = mock.count("POST", "/api/notes/")
    second_retry = await gramps_recover_write_batch(
        ctx,
        failed.id,
        action="retry",
        dry_run=False,
        confirm=True,
        idempotency_key="recover-key",
    )
    assert first_retry["status"] == "applied"
    assert second_retry["idempotent_replay"] is True
    assert mock.count("POST", "/api/notes/") == post_count


@pytest.mark.anyio
async def test_idempotency_replay_is_tree_scoped(env, tmp_path):
    mock = GrampsMock()
    ctx = make_ctx(tmp_path, mock)
    await create_note(ctx, {"text": "tree one"}, idempotency_key="shared")

    other_tree = TreeIdentity(
        api_url="http://gramps.test",
        account_id="tester",
        tree_id="tree2",
        tree_identity_verified=True,
    )
    other_ctx = make_ctx(tmp_path, mock, tree=other_tree)
    with pytest.raises(IdempotencyConflictError):
        await create_note(
            other_ctx, {"text": "tree one"}, idempotency_key="shared"
        )


@pytest.mark.anyio
async def test_merge_phase_markers_drive_reconciliation(env, tmp_path):
    mock = GrampsMock()
    ctx = make_ctx(tmp_path, mock)
    store = ctx.request_context.lifespan_context["journal_store"]
    batch = store.create_batch(
        WriteBatch(
            id=new_batch_id(),
            tool="gramps_merge_records",
            origin="merge",
            status="failed",
            tree=make_tree(),
        )
    )
    operation = JournalOperation(
        order=1,
        op="merge",
        object_type="note",
        handle="p1",
        status="failed",
        post_started=True,
        phases=[{"phase": "pre_update", "at": utcnow().isoformat()}],
    )
    store.append_event(
        batch.id,
        "operation_intent",
        operation_order=1,
        payload={"operation": operation.model_dump(mode="json")},
    )

    reconciled = await gramps_recover_write_batch(
        ctx, batch.id, action="reconcile", dry_run=True
    )
    assert reconciled["status"] == "needs_reconciliation"
    with pytest.raises(ToolError):
        await gramps_recover_write_batch(
            ctx,
            batch.id,
            action="abandon",
            dry_run=False,
            confirm=True,
        )


def test_journal_read_tools_registered_for_read_toolsets():
    class FakeMCP:
        def __init__(self) -> None:
            self.names: list[str] = []

        def tool(self, *, name, title=None, description=None, annotations=None):
            def decorator(func):
                self.names.append(name)
                return func

            return decorator

    for toolset in ("core", "review", "research"):
        mcp = FakeMCP()
        register_write_safety_tools(
            mcp,
            toolsets=frozenset({toolset}),
            writes_enabled=False,
            admin_enabled=False,
        )
        assert "gramps_list_write_batches" in mcp.names
        assert "gramps_get_write_batch" in mcp.names
        assert "gramps_check_write_batch" in mcp.names
        assert "gramps_undo_write_batch" not in mcp.names


@pytest.mark.anyio
async def test_retry_reexecutes_backup_operations(env, tmp_path):
    mock = GrampsMock()
    ctx = make_ctx(tmp_path, mock)
    store = ctx.request_context.lifespan_context["journal_store"]

    def failed_operation_batch(op: str, request: dict[str, Any]) -> WriteBatch:
        batch = store.create_batch(
            WriteBatch(
                id=new_batch_id(),
                tool=f"gramps_{op}",
                origin="extras",
                status="failed",
                tree=make_tree(),
            )
        )
        operation = JournalOperation(
            order=1,
            op=op,
            object_type="unknown",
            status="failed",
            request=request,
            undoable=False,
            undo_kind=op,
        )
        store.append_event(
            batch.id,
            "operation_intent",
            operation_order=1,
            payload={"operation": operation.model_dump(mode="json")},
        )
        return batch

    deleted = failed_operation_batch(
        "backup_delete", {"backup_id": "b1"}
    )
    result = await gramps_recover_write_batch(
        ctx,
        deleted.id,
        action="retry",
        dry_run=False,
        confirm=True,
        force=True,
    )
    assert result["status"] == "applied"
    assert mock.count("DELETE", "/api/backups/b1") == 1

    restored = failed_operation_batch(
        "backup_restore",
        {
            "backup_id": "b1",
            "data": True,
            "tree_settings": True,
            "users": True,
        },
    )
    result = await gramps_recover_write_batch(
        ctx,
        restored.id,
        action="retry",
        dry_run=False,
        confirm=True,
        force=True,
    )
    assert result["status"] == "applied"
    assert mock.count("POST", "/api/backups/b1/restore") == 1

@pytest.mark.anyio
async def test_check_write_batch_errors_include_object_type_without_handle_text(
    env, tmp_path, monkeypatch
):
    mock = GrampsMock()
    ctx = make_ctx(tmp_path, mock)
    created = await create_note(ctx, {"text": "check me"})
    batch = ctx.request_context.lifespan_context[
        "journal_store"
    ].load_batch(created["write_batch_id"])
    handle = batch.operations[0].target_handle

    async def fail_fetch(ctx, object_type, handle):
        raise RuntimeError(f"could not read {handle}")

    monkeypatch.setattr(
        "gramps_mcp.write_safety._fetch_record", fail_fetch
    )
    check = await gramps_check_write_batch(ctx, created["write_batch_id"])
    entry = check["checks"][0]
    assert entry["classification"] == "unverifiable"
    assert entry["object_type"] == "note"
    assert entry["handle"] == handle
    assert handle not in entry["issue"]

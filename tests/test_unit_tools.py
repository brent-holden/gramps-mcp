from __future__ import annotations

import json

import anyio
import httpx
import pytest
from mcp import Client

from gramps_mcp.client import GrampsClient
from gramps_mcp.server import READ_TOOLS, build_server
from gramps_mcp.extras_write import EXTRA_WRITE_TOOLS
from gramps_mcp.merge import MERGE_WRITE_TOOL_NAMES
from gramps_mcp.workflows import WORKFLOW_TOOL_NAMES
from gramps_mcp.review import (
    REVIEW_LOCAL_WRITE_TOOL_NAMES,
    REVIEW_READ_TOOL_NAMES,
    REVIEW_WRITE_TOOL_NAMES,
)
from gramps_mcp.research_assistant import RESEARCH_ASSISTANT_TOOL_NAMES
from gramps_mcp.shared import CLASS_NAMES
from gramps_mcp.write_journal import WriteJournalStore
from gramps_mcp.toolsets import (
    AUDIT_TOOL_NAMES,
    COLLABORATION_LOCAL_WRITE_TOOL_NAMES,
    COLLABORATION_READ_TOOL_NAMES,
    DIFF_LOCAL_WRITE_TOOL_NAMES,
    DIFF_READ_TOOL_NAMES,
    DIFF_WRITE_TOOL_NAMES,
    DISCOVERY_TOOL_NAMES,
    JOURNAL_READ_TOOL_NAMES,
    JOURNAL_WRITE_TOOL_NAMES,
    MONITOR_LOCAL_WRITE_TOOL_NAMES,
    MONITOR_TOOL_NAMES,
)
import gramps_mcp.server as server_module


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def gramps_env(monkeypatch, tmp_path):
    monkeypatch.setenv("GRAMPS_MCP_CONFIG", str(tmp_path / "missing.env"))
    monkeypatch.setenv("GRAMPS_API_URL", "http://gramps.test")
    monkeypatch.setenv("GRAMPS_USERNAME", "tester")
    monkeypatch.setenv("GRAMPS_PASSWORD", "secret")
    monkeypatch.setenv("GRAMPS_MCP_ENABLE_WRITES", "false")
    monkeypatch.delenv("GRAMPS_MCP_MEDIA_ROOT", raising=False)
    return tmp_path


def connect(monkeypatch, handler, *, writes: bool = False, admin: bool = False):
    real_client = GrampsClient

    def factory(settings):
        return real_client(settings, transport=httpx.MockTransport(handler))

    monkeypatch.setattr(server_module, "GrampsClient", factory)
    return Client(
        build_server(
            enable_writes=writes,
            enable_admin=admin,
            toolsets=frozenset({"all"}),
        )
    )


def token_response(request: httpx.Request) -> httpx.Response | None:
    if request.url.path == "/api/token/":
        return httpx.Response(
            200, json={"access_token": "access", "refresh_token": "refresh"}
        )
    return None


def test_write_tools_are_opt_in(gramps_env):
    read_only = {
        tool.name
        for tool in anyio.run(
            build_server(
                enable_writes=False, toolsets=frozenset({"all"})
            ).list_tools
        )
    }
    with_writes = {
        tool.name
        for tool in anyio.run(
            build_server(
                enable_writes=True,
                enable_admin=True,
                toolsets=frozenset({"all"}),
            ).list_tools
        )
    }
    expected_writes = {
        f"gramps_{operation}_{object_type}"
        for object_type in CLASS_NAMES
        for operation in ("create", "update")
    } | {
        "gramps_delete_object",
        "gramps_upload_media",
        "gramps_undo_transaction",
        *(func.__name__ for func in EXTRA_WRITE_TOOLS),
        *WORKFLOW_TOOL_NAMES,
        *REVIEW_WRITE_TOOL_NAMES,
        *MERGE_WRITE_TOOL_NAMES,
        *DIFF_WRITE_TOOL_NAMES,
        *JOURNAL_WRITE_TOOL_NAMES,
        *AUDIT_TOOL_NAMES,
    }
    assert read_only == (
        {func.__name__ for func in READ_TOOLS}
        | DISCOVERY_TOOL_NAMES
        | REVIEW_READ_TOOL_NAMES
        | REVIEW_LOCAL_WRITE_TOOL_NAMES
        | DIFF_READ_TOOL_NAMES
        | DIFF_LOCAL_WRITE_TOOL_NAMES
        | MONITOR_TOOL_NAMES
        | JOURNAL_READ_TOOL_NAMES
        | COLLABORATION_READ_TOOL_NAMES
        | COLLABORATION_LOCAL_WRITE_TOOL_NAMES
    )
    assert with_writes - read_only == expected_writes
    assert "gramps_create_person" not in read_only
    assert "gramps_create_change_subscription" in read_only
    assert "gramps_delete_object" not in read_only
    assert "gramps_create_person" in with_writes
    assert "gramps_merge_objects" in with_writes
    assert "gramps_import_file" in with_writes
    assert "gramps_create_person_with_birth_death" in with_writes


@pytest.mark.anyio
async def test_read_tools_are_annotated_read_only(gramps_env, monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return token_response(request) or httpx.Response(404, json={})

    async with connect(monkeypatch, handler, writes=False) as client:
        tools = await client.list_tools()
        assert tools.tools
        for tool in tools.tools:
            if tool.name in REVIEW_LOCAL_WRITE_TOOL_NAMES | (
                COLLABORATION_LOCAL_WRITE_TOOL_NAMES
            ) | MONITOR_LOCAL_WRITE_TOOL_NAMES | (
                DIFF_LOCAL_WRITE_TOOL_NAMES
            ) | {
                "gramps_semantic_index",
                "gramps_record_match_feedback",
            }:
                assert tool.annotations.read_only_hint is False
                assert tool.annotations.destructive_hint is False
            else:
                assert tool.annotations.read_only_hint is True
                assert tool.annotations.destructive_hint is False


@pytest.mark.anyio
async def test_write_annotations_describe_risk(gramps_env, monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return token_response(request) or httpx.Response(404, json={})

    async with connect(monkeypatch, handler, writes=True) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        assert tools["gramps_create_person"].annotations.read_only_hint is False
        assert tools["gramps_create_person"].annotations.destructive_hint is False
        assert tools["gramps_update_person"].annotations.idempotent_hint is True
        assert tools["gramps_delete_object"].annotations.destructive_hint is True
        assert tools["gramps_merge_records"].annotations.destructive_hint is True
        assert tools["gramps_merge_records"].annotations.idempotent_hint is False
        assert tools["gramps_merge_objects"].annotations.destructive_hint is True
        assert tools["gramps_apply_proposal"].annotations.destructive_hint is True
        assert tools["gramps_apply_diff"].annotations.destructive_hint is True
        assert tools["gramps_undo_diff"].annotations.destructive_hint is True


@pytest.mark.anyio
async def test_create_and_update_person_payload(gramps_env, monkeypatch):
    requests: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        body = json.loads(request.content or b"{}")
        requests.append((request.method, body))
        if request.method == "POST" and request.url.path == "/api/people/":
            assert body["_class"] == "Person"
            assert body["gender"] == 0
            assert body["primary_name"]["first_name"] == "Ada"
            assert body["primary_name"]["surname_list"] == [{"surname": "Lovelace"}]
            return httpx.Response(
                201,
                json=[
                    {
                        "new": {
                            **body,
                            "handle": "person1",
                            "gramps_id": "I0001",
                        }
                    }
                ],
            )
        if request.method == "GET" and request.url.path == "/api/people/person1":
            return httpx.Response(
                200,
                json={
                    "_class": "Person",
                    "handle": "person1",
                    "gramps_id": "I0001",
                    "gender": 1,
                    "primary_name": {"first_name": "Ada", "surname_list": []},
                    "note_list": ["note1"],
                },
                headers={"ETag": '"person-v1"'},
            )
        if request.method == "PUT" and request.url.path == "/api/people/person1":
            assert request.headers["If-Match"] == '"person-v1"'
            assert body["note_list"] == ["note1"]
            assert body["gender"] == 0
            assert body["primary_name"]["first_name"] == "Ada"
            assert body["primary_name"]["surname_list"] == [{"surname": "Byron"}]
            return httpx.Response(
                200,
                json=[
                    {
                        "new": {
                            **body,
                            "handle": "person1",
                            "gramps_id": "I0001",
                        }
                    }
                ],
            )
        return httpx.Response(404, json={"message": "unexpected"})

    async with connect(monkeypatch, handler, writes=True) as client:
        created = await client.call_tool(
            "gramps_create_person",
            {"data": {"given_name": "Ada", "surname": "Lovelace", "gender": "female"}},
        )
        assert created.is_error is False
        assert created.structured_content["handle"] == "person1"
        assert created.structured_content["operation"] == "created"

        updated = await client.call_tool(
            "gramps_update_person",
            {
                "handle": "person1",
                "data": {"gender": "female", "surname": "Byron"},
            },
        )
        assert updated.is_error is False
        assert updated.structured_content["operation"] == "updated"
        assert [method for method, _ in requests] == [
            "POST",
            "GET",
            "GET",
            "PUT",
            "GET",
        ]


@pytest.mark.anyio
async def test_delete_requires_confirmation(gramps_env, monkeypatch):
    methods: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        methods.append(request.method)
        return httpx.Response(
            200,
            json=[
                {
                    "old": {
                        "_class": "Note",
                        "handle": "note1",
                        "gramps_id": "N0001",
                    }
                }
            ],
        )

    async with connect(monkeypatch, handler, writes=True) as client:
        rejected = await client.call_tool(
            "gramps_delete_object",
            {"object_type": "note", "handle": "note1"},
        )
        assert rejected.is_error is True
        assert "confirm=true" in rejected.content[0].text
        assert methods == []

        deleted = await client.call_tool(
            "gramps_delete_object",
            {"object_type": "note", "handle": "note1", "confirm": True},
        )
        assert deleted.is_error is False
        assert deleted.structured_content["operation"] == "deleted"
        assert methods == ["GET", "DELETE"]


@pytest.mark.anyio
async def test_ancestor_and_report_requests(gramps_env, monkeypatch):
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.url.path == "/api/people/":
            seen["rules"] = json.loads(request.url.params["rules"])
            return httpx.Response(
                200,
                json=[{"handle": "p1", "gramps_id": "I1"}],
                headers={"X-Total-Count": "1"},
            )
        if request.url.path == "/api/reports/ancestor_report/file":
            options = json.loads(request.url.params["options"])
            seen["report_options"] = options
            assert all(isinstance(value, str) for value in options.values())
            return httpx.Response(
                200, text="Ahnentafel", headers={"Content-Type": "text/plain"}
            )
        return httpx.Response(404, json={"message": "unexpected"})

    async with connect(monkeypatch, handler) as client:
        ancestors = await client.call_tool(
            "gramps_get_ancestors", {"gramps_id": "I1", "generations": 2}
        )
        assert ancestors.is_error is False
        assert ancestors.structured_content["total"] == 1
        assert seen["rules"] == {
            "function": "and",
            "rules": [
                {
                    "name": "IsLessThanNthGenerationAncestorOf",
                    "values": ["I1", "3"],
                }
            ],
        }

        report = await client.call_tool(
            "gramps_generate_report",
            {
                "report_id": "ancestor_report",
                "person_gramps_id": "I1",
                "generations": 2,
                "options": {"incl_private": True},
            },
        )
        assert report.is_error is False
        assert report.structured_content["content"] == "Ahnentafel"
        assert report.structured_content["encoding"] == "utf-8"
        assert seen["report_options"]["maxgen"] == "2"
        assert seen["report_options"]["incl_private"] == "True"


@pytest.mark.anyio
async def test_media_upload_is_confined_to_media_root(
    gramps_env, monkeypatch, tmp_path
):
    media_root = tmp_path / "media"
    media_root.mkdir()
    (media_root / "photo.jpg").write_bytes(b"jpeg-data")
    (tmp_path / "outside.jpg").write_bytes(b"outside")
    monkeypatch.setenv("GRAMPS_MCP_MEDIA_ROOT", str(media_root))
    uploaded: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.method == "POST" and request.url.path == "/api/media/":
            uploaded.append(request.content)
            assert request.headers["Content-Type"] == "image/jpeg"
            return httpx.Response(
                201,
                json=[
                    {
                        "new": {
                            "_class": "Media",
                            "handle": "media1",
                            "gramps_id": "M0001",
                            "path": "photo.jpg",
                            "mime": "image/jpeg",
                            "desc": "photo.jpg",
                        }
                    }
                ],
            )
        if request.method == "PUT" and request.url.path == "/api/media/media1":
            body = json.loads(request.content)
            assert body["desc"] == "A test photo"
            return httpx.Response(
                200,
                json=[
                    {
                        "new": {
                            "_class": "Media",
                            "handle": "media1",
                            "gramps_id": "M0001",
                            "desc": "A test photo",
                        }
                    }
                ],
            )
        return httpx.Response(404, json={"message": "unexpected"})

    async with connect(monkeypatch, handler, writes=True) as client:
        result = await client.call_tool(
            "gramps_upload_media",
            {"file_path": "photo.jpg", "description": "A test photo"},
        )
        assert result.is_error is False
        assert result.structured_content["operation"] == "uploaded"
        assert uploaded == [b"jpeg-data"]

        rejected = await client.call_tool(
            "gramps_upload_media", {"file_path": "../outside.jpg"}
        )
        assert rejected.is_error is True
        assert "must stay inside" in rejected.content[0].text

def test_relationship_path_depth_matches_api(gramps_env):
    tools = {
        tool.name: tool
        for tool in anyio.run(
            build_server(
                enable_writes=False, toolsets=frozenset({"all"})
            ).list_tools
        )
    }
    schema = tools["gramps_get_relationship_paths"].input_schema
    assert schema["properties"]["depth"]["maximum"] == 15


@pytest.mark.anyio
async def test_extra_read_endpoints(gramps_env, monkeypatch):
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.url.path == "/api/timelines/people/":
            seen["handles"] = request.url.params["handles"]
            return httpx.Response(
                200,
                json=[{"handle": "event1"}],
                headers={"X-Total-Count": "1"},
            )
        if request.url.path == "/api/exporters/ged/file":
            seen["private"] = request.url.params["private"]
            return httpx.Response(
                200,
                text="0 HEAD",
                headers={"Content-Type": "application/x-gedcom"},
            )
        if request.url.path == "/api/trees/-/verify":
            seen["verify"] = request.url.params["oldage"]
            return httpx.Response(202, json={"task": {"id": "task1"}})
        return httpx.Response(404, json={"message": "unexpected"})

    async with connect(monkeypatch, handler) as client:
        timeline = await client.call_tool(
            "gramps_get_people_timeline", {"handles": ["p1", "p2"]}
        )
        assert timeline.is_error is False
        assert timeline.structured_content["total"] == 1
        assert seen["handles"] == "p1,p2"

        exported = await client.call_tool(
            "gramps_export_tree",
            {"extension": "ged", "options": {"private": True}},
        )
        assert exported.is_error is False
        assert exported.structured_content["encoding"] == "utf-8"
        assert exported.structured_content["content"] == "0 HEAD"
        assert seen["private"] == "true"

        verified = await client.call_tool(
            "gramps_verify_tree", {"options": {"oldage": 100}}
        )
        assert verified.is_error is False
        assert verified.structured_content["result"] == {"task": {"id": "task1"}}
        assert seen["verify"] == "100"


@pytest.mark.anyio
async def test_extra_write_endpoints(gramps_env, monkeypatch):
    requests: list[tuple[str, str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        body = json.loads(request.content or b"{}")
        requests.append((request.method, request.url.path, body))
        if request.method == "GET" and request.url.path.startswith(
            "/api/notes/"
        ):
            handle = request.url.path.rsplit("/", 1)[-1]
            return httpx.Response(
                200,
                json={
                    "_class": "Note",
                    "handle": handle,
                    "gramps_id": f"N-{handle}",
                    "text": {"_class": "StyledText", "string": "note"},
                },
                headers={"ETag": f'"{handle}-v1"'},
            )
        if request.url.path == "/api/objects/":
            assert body[0]["_class"] == "Note"
            return httpx.Response(201, json=[{"new": {"_class": "Note"}}])
        if request.url.path == "/api/notes/p1/merge/p2":
            return httpx.Response(200, json={})
        if request.method == "GET" and request.url.path == "/api/bookmarks/notes":
            return httpx.Response(200, json=[])
        if request.url.path == "/api/bookmarks/notes/n1":
            return httpx.Response(200, json={})
        if request.url.path == "/api/objects/edit-by-handle/":
            assert body["operations"] == [{"op": "set_private", "value": True}]
            return httpx.Response(200, json=[])
        if request.url.path == "/api/objects/delete-by-handle/":
            assert body["handles"] == ["n1", "n2"]
            return httpx.Response(200, json=[])
        return httpx.Response(404, json={"message": "unexpected"})

    async with connect(monkeypatch, handler, writes=True) as client:
        created = await client.call_tool(
            "gramps_create_objects",
            {
                "objects": [
                    {
                        "_class": "Note",
                        "text": {"_class": "StyledText", "string": "Bulk"},
                        "type": "Research",
                    }
                ],
                "confirm": True,
            },
        )
        assert created.is_error is False
        assert created.structured_content["requested"] == 1

        merged = await client.call_tool(
            "gramps_merge_objects",
            {
                "object_type": "note",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
                "confirm": True,
            },
        )
        assert merged.is_error is False
        assert merged.structured_content["operation"] == "merged"

        bookmarked = await client.call_tool(
            "gramps_set_bookmark",
            {"namespace": "notes", "handle": "n1", "bookmarked": True},
        )
        assert bookmarked.is_error is False

        edited = await client.call_tool(
            "gramps_edit_objects_by_handle",
            {
                "object_type": "note",
                "handles": ["n1"],
                "operations": [{"op": "set_private", "value": True}],
                "confirm": True,
            },
        )
        assert edited.is_error is False

        deleted = await client.call_tool(
            "gramps_delete_objects_by_handle",
            {
                "object_type": "note",
                "handles": ["n1", "n2"],
                "confirm": True,
            },
        )
        assert deleted.is_error is False
        created_handle = requests[0][2][0]["handle"]
        assert [entry[1] for entry in requests] == [
            "/api/objects/",
            f"/api/notes/{created_handle}",
            "/api/notes/p1",
            "/api/notes/p2",
            "/api/notes/p1/merge/p2",
            "/api/notes/p1",
            "/api/bookmarks/notes",
            "/api/bookmarks/notes/n1",
            "/api/notes/n1",
            "/api/objects/edit-by-handle/",
            "/api/notes/n1",
            "/api/notes/n1",
            "/api/notes/n2",
            "/api/objects/delete-by-handle/",
        ]


@pytest.mark.anyio
async def test_import_requires_confirmation_and_import_root(
    gramps_env, monkeypatch, tmp_path
):
    import_root = tmp_path / "imports"
    import_root.mkdir()
    (import_root / "tree.ged").write_text("0 HEAD\n")
    monkeypatch.setenv("GRAMPS_MCP_IMPORT_ROOT", str(import_root))
    uploads: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.url.path == "/api/importers/ged/file":
            uploads.append(request.content)
            return httpx.Response(201, json={"ok": True})
        return httpx.Response(404, json={"message": "unexpected"})

    async with connect(monkeypatch, handler, writes=True, admin=True) as client:
        preview = await client.call_tool(
            "gramps_import_file",
            {"extension": "ged", "file_path": "tree.ged", "dry_run": True},
        )
        assert preview.is_error is False
        assert preview.structured_content["dry_run"] is True

        rejected = await client.call_tool(
            "gramps_import_file",
            {"extension": "ged", "file_path": "tree.ged", "dry_run": False},
        )
        assert rejected.is_error is True
        assert "confirm=true" in rejected.content[0].text
        assert uploads == [b"0 HEAD\n"]

        imported = await client.call_tool(
            "gramps_import_file",
            {
                "extension": "ged",
                "file_path": "tree.ged",
                "dry_run": False,
                "confirm": True,
            },
        )
        assert imported.is_error is False
        assert uploads == [b"0 HEAD\n", b"0 HEAD\n"]


def test_admin_gate_and_toolsets(gramps_env, monkeypatch):
    monkeypatch.setenv("GRAMPS_MCP_ENABLE_WRITES", "true")
    monkeypatch.setenv("GRAMPS_MCP_ENABLE_ADMIN", "false")
    writes_only = {
        tool.name
        for tool in anyio.run(
            build_server(
                enable_writes=True,
                enable_admin=False,
                toolsets=frozenset({"all"}),
            ).list_tools
        )
    }
    assert "gramps_create_person" in writes_only
    assert "gramps_import_file" not in writes_only

    everything = {
        tool.name
        for tool in anyio.run(
            build_server(
                enable_writes=True,
                enable_admin=True,
                toolsets=frozenset({"all"}),
            ).list_tools
        )
    }
    assert "gramps_import_file" in everything

    core = {
        tool.name
        for tool in anyio.run(
            build_server(
                enable_writes=True,
                enable_admin=True,
                toolsets=frozenset({"core"}),
            ).list_tools
        )
    }
    assert "gramps_search" in core
    assert "gramps_get_ancestors" not in core
    assert "gramps_create_person" not in core

    writes = {
        tool.name
        for tool in anyio.run(
            build_server(
                enable_writes=True,
                enable_admin=True,
                toolsets=frozenset({"writes"}),
            ).list_tools
        )
    }
    assert "gramps_create_person" in writes
    assert "gramps_search" not in writes


def test_research_assistant_toolset_surface(gramps_env):
    def tool_names(toolsets):
        return {
            tool.name
            for tool in anyio.run(
                build_server(
                    enable_writes=False,
                    toolsets=frozenset(toolsets),
                ).list_tools
            )
        }

    research = tool_names({"research"})
    core = tool_names({"core"})
    everything = tool_names({"all"})
    registered = {func.__name__ for func in READ_TOOLS}
    for name in RESEARCH_ASSISTANT_TOOL_NAMES:
        assert name in registered
        assert name in research
        assert name in everything
        assert name not in core


@pytest.mark.anyio
async def test_audit_log_redacts_payloads(gramps_env, monkeypatch, tmp_path):
    audit_path = tmp_path / "audit.log"
    monkeypatch.setenv("GRAMPS_MCP_AUDIT_LOG", str(audit_path))

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.method == "POST" and request.url.path == "/api/notes/":
            return httpx.Response(
                201,
                json=[
                    {
                        "new": {
                            "_class": "Note",
                            "handle": "note1",
                            "gramps_id": "N1",
                        }
                    }
                ],
            )
        return httpx.Response(404, json={"message": "unexpected"})

    async with connect(monkeypatch, handler, writes=True) as client:
        result = await client.call_tool(
            "gramps_create_note",
            {"data": {"text": "sensitive note text", "type": "Research"}},
        )
        assert result.is_error is False

    lines = audit_path.read_text().splitlines()
    assert len(lines) == 1
    event = json.loads(lines[0])
    assert event["tool"] == "gramps_create_note"
    assert event["outcome"] == "ok"
    assert event["arguments"]["data"] == "<redacted>"
    assert "sensitive note text" not in lines[0]


@pytest.mark.anyio
async def test_admin_extra_batches_are_marked_requires_admin(
    gramps_env, monkeypatch, tmp_path
):
    monkeypatch.setenv("GRAMPS_MCP_JOURNAL_DIR", str(tmp_path / "journal"))

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.url.path == "/api/metadata/researcher/":
            if request.method == "GET":
                return httpx.Response(200, json={"name": "old"})
            return httpx.Response(200, json={"name": "new"})
        return httpx.Response(404, json={})

    async with connect(monkeypatch, handler, writes=True, admin=True) as client:
        result = await client.call_tool(
            "gramps_update_researcher", {"data": {"name": "new"}}
        )
        assert result.is_error is False
        batch_id = result.structured_content["write_batch_id"]

    batch = WriteJournalStore(tmp_path / "journal").load_batch(batch_id)
    assert batch.requires_admin is True


@pytest.mark.anyio
async def test_bookmark_undo_restores_prior_state(
    gramps_env, monkeypatch, tmp_path
):
    monkeypatch.setenv("GRAMPS_MCP_JOURNAL_DIR", str(tmp_path / "journal"))
    bookmarked = {"n1"}

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.url.path == "/api/bookmarks/notes":
            return httpx.Response(200, json=sorted(bookmarked))
        if request.url.path == "/api/bookmarks/notes/n1":
            if request.method == "PUT":
                bookmarked.add("n1")
            elif request.method == "DELETE":
                bookmarked.discard("n1")
            return httpx.Response(200, json={})
        return httpx.Response(404, json={})

    async with connect(monkeypatch, handler, writes=True) as client:
        result = await client.call_tool(
            "gramps_set_bookmark",
            {"namespace": "notes", "handle": "n1", "bookmarked": False},
        )
        assert result.is_error is False
        batch_id = result.structured_content["write_batch_id"]
        batch = WriteJournalStore(tmp_path / "journal").load_batch(batch_id)
        operation = batch.operations[0]
        assert (
            WriteJournalStore(tmp_path / "journal").read_snapshot_record(
                batch.id, operation.before_ref
            )
            == {"bookmarked": True}
        )

        undo = await client.call_tool(
            "gramps_undo_write_batch",
            {
                "batch_id": batch_id,
                "dry_run": False,
                "confirm": True,
                "mode": "compensate",
                "force": True,
            },
        )
        assert undo.is_error is False
        assert undo.structured_content["status"] == "undone"
        assert "n1" in bookmarked


@pytest.mark.anyio
async def test_name_group_undo_restores_prior_state(
    gramps_env, monkeypatch, tmp_path
):
    monkeypatch.setenv("GRAMPS_MCP_JOURNAL_DIR", str(tmp_path / "journal"))
    groups = {"Smith": "Smyth"}

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.url.path == "/api/name-groups/Smith":
            return httpx.Response(200, json=groups["Smith"])
        if request.url.path.startswith("/api/name-groups/Smith/"):
            groups["Smith"] = request.url.path.rsplit("/", 1)[-1]
            return httpx.Response(201, json={})
        return httpx.Response(404, json={})

    async with connect(monkeypatch, handler, writes=True) as client:
        result = await client.call_tool(
            "gramps_set_name_group", {"surname": "Smith", "group": "Smith"}
        )
        assert result.is_error is False
        batch_id = result.structured_content["write_batch_id"]
        batch = WriteJournalStore(tmp_path / "journal").load_batch(batch_id)
        operation = batch.operations[0]
        assert (
            WriteJournalStore(tmp_path / "journal").read_snapshot_record(
                batch.id, operation.before_ref
            )
            == {"surname": "Smith", "group": "Smyth"}
        )

        undo = await client.call_tool(
            "gramps_undo_write_batch",
            {
                "batch_id": batch_id,
                "dry_run": False,
                "confirm": True,
                "mode": "compensate",
                "force": True,
            },
        )
        assert undo.is_error is False
        assert undo.structured_content["status"] == "undone"
        assert groups["Smith"] == "Smyth"

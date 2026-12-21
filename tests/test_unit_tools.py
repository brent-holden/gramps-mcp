from __future__ import annotations

import json

import anyio
import httpx
import pytest
from mcp import Client

from gramps_mcp.client import GrampsClient
from gramps_mcp.server import build_server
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


def connect(monkeypatch, handler, *, writes: bool = False):
    real_client = GrampsClient

    def factory(settings):
        return real_client(settings, transport=httpx.MockTransport(handler))

    monkeypatch.setattr(server_module, "GrampsClient", factory)
    return Client(build_server(enable_writes=writes))


def token_response(request: httpx.Request) -> httpx.Response | None:
    if request.url.path == "/api/token/":
        return httpx.Response(
            200, json={"access_token": "access", "refresh_token": "refresh"}
        )
    return None


def test_write_tools_are_opt_in(gramps_env):
    read_only = {
        tool.name
        for tool in anyio.run(build_server(enable_writes=False).list_tools)
    }
    with_writes = {
        tool.name for tool in anyio.run(build_server(enable_writes=True).list_tools)
    }
    assert len(read_only) == 22
    assert len(with_writes) == 45
    assert not any(name.startswith("gramps_create_") for name in read_only)
    assert "gramps_delete_object" not in read_only
    assert "gramps_create_person" in with_writes
    assert "gramps_update_tag" in with_writes
    assert "gramps_upload_media" in with_writes


@pytest.mark.anyio
async def test_read_tools_are_annotated_read_only(gramps_env, monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return token_response(request) or httpx.Response(404, json={})

    async with connect(monkeypatch, handler, writes=False) as client:
        tools = await client.list_tools()
        assert tools.tools
        for tool in tools.tools:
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
            )
        if request.method == "PUT" and request.url.path == "/api/people/person1":
            assert body["note_list"] == ["note1"]
            assert body["gender"] == 0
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
                "data": {"gender": "female", "primary_name": {"surname_list": [{"surname": "Byron"}]}},
            },
        )
        assert updated.is_error is False
        assert updated.structured_content["operation"] == "updated"
        assert [method for method, _ in requests] == ["POST", "GET", "PUT"]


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
        assert methods == ["DELETE"]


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
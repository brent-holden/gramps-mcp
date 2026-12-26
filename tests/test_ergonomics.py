from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from mcp import Client
from mcp import types as mcp_types

import gramps_mcp.doctor as doctor_module
import gramps_mcp.server as server_module
from gramps_mcp.client import GrampsClient
from gramps_mcp.http_auth import StaticTokenVerifier
from gramps_mcp.server import build_server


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
    monkeypatch.delenv("GRAMPS_MCP_DOWNLOAD_DIR", raising=False)
    monkeypatch.delenv("GRAMPS_MCP_AUDIT_LOG", raising=False)
    return tmp_path


def token_response(request: httpx.Request) -> httpx.Response | None:
    if request.url.path == "/api/token/":
        return httpx.Response(
            200, json={"access_token": "access", "refresh_token": "refresh"}
        )
    return None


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


@pytest.mark.anyio
async def test_concise_list_and_get(gramps_env, monkeypatch):
    person = {
        "handle": "p1",
        "gramps_id": "I1",
        "private": False,
        "primary_name": {
            "first_name": "Ada",
            "surname_list": [{"surname": "Lovelace"}],
        },
    }

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.url.path == "/api/people/":
            return httpx.Response(
                200, json=[person], headers={"X-Total-Count": "1"}
            )
        if request.url.path == "/api/people/p1":
            return httpx.Response(200, json=person)
        return httpx.Response(404, json={"message": "unexpected"})

    async with connect(monkeypatch, handler) as client:
        listing = await client.call_tool(
            "gramps_list", {"object_type": "person", "concise": True}
        )
        assert listing.is_error is False
        assert listing.structured_content["items"][0]["name"] == "Ada Lovelace"
        assert "primary_name" not in listing.structured_content["items"][0]

        fetched = await client.call_tool(
            "gramps_get",
            {"object_type": "person", "handle": "p1", "concise": True},
        )
        assert fetched.is_error is False
        assert fetched.structured_content["name"] == "Ada Lovelace"


@pytest.mark.anyio
async def test_write_validation_rejects_bad_gender(gramps_env, monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        raise AssertionError("The API must not be called for invalid data")

    async with connect(monkeypatch, handler, writes=True) as client:
        result = await client.call_tool(
            "gramps_create_person",
            {"data": {"given_name": "Ada", "surname": "Lovelace", "gender": 9}},
        )
        assert result.is_error is True
        assert "gender" in result.content[0].text


@pytest.mark.anyio
async def test_dry_run_update_returns_diff_without_writing(gramps_env, monkeypatch):
    methods: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        methods.append(request.method)
        if request.method == "GET" and request.url.path == "/api/people/p1":
            return httpx.Response(
                200,
                json={
                    "_class": "Person",
                    "handle": "p1",
                    "gramps_id": "I1",
                    "primary_name": {
                        "first_name": "Ada",
                        "surname_list": [{"surname": "Lovelace"}],
                    },
                },
                headers={"ETag": '"v1"'},
            )
        return httpx.Response(500, json={"message": "should not write"})

    async with connect(monkeypatch, handler, writes=True) as client:
        result = await client.call_tool(
            "gramps_update_person",
            {"handle": "p1", "data": {"surname": "Byron"}, "dry_run": True},
        )
        assert result.is_error is False
        assert result.structured_content["dry_run"] is True
        paths = {change["path"] for change in result.structured_content["changes"]}
        assert "primary_name.surname_list" in paths
        assert "primary_name.first_name" not in paths
        assert methods == ["GET"]


@pytest.mark.anyio
async def test_download_directory_saves_file(gramps_env, monkeypatch, tmp_path):
    monkeypatch.setenv("GRAMPS_MCP_DOWNLOAD_DIR", str(tmp_path / "downloads"))

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.url.path == "/api/exporters/ged/file":
            return httpx.Response(
                200,
                text="0 HEAD",
                headers={"Content-Type": "application/x-gedcom"},
            )
        return httpx.Response(404, json={"message": "unexpected"})

    async with connect(monkeypatch, handler) as client:
        result = await client.call_tool(
            "gramps_export_tree", {"extension": "ged"}
        )
        assert result.is_error is False
        saved = Path(result.structured_content["saved_to"])
        assert saved.is_file()
        assert saved.read_text() == "0 HEAD"


@pytest.mark.anyio
async def test_quality_tools(gramps_env, monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.url.path == "/api/people/query/":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "handle": "p1",
                            "gramps_id": "I1",
                            "primary_name.first_name": "John",
                            "primary_name.surname_list[0].surname": "Smith",
                            "birth.date": {"year": 1900},
                            "death.date": None,
                            "birth.place.title": "Boston",
                        },
                        {
                            "handle": "p2",
                            "gramps_id": "I2",
                            "primary_name.first_name": "John",
                            "primary_name.surname_list[0].surname": "Smith",
                            "birth.date": {"year": 1900},
                            "death.date": None,
                            "birth.place.title": "Boston",
                        },
                    ]
                },
            )
        if request.url.path == "/api/families/query/":
            return httpx.Response(
                200,
                json={"items": [{"handle": "f1", "gramps_id": "F1"}]},
            )
        if request.url.path == "/api/media/":
            return httpx.Response(
                200, json=[], headers={"X-Total-Count": "0"}
            )
        if request.url.path == "/api/trees/-/verify":
            return httpx.Response(202, json={"task": {"id": "task1"}})
        if request.url.path == "/api/tasks/task1":
            return httpx.Response(
                200,
                json={
                    "state": "SUCCESS",
                    "info": json.dumps(
                        [
                            {"severity": "error", "message": "Bad date"},
                            {"severity": "warning", "message": "Old age"},
                        ]
                    ),
                },
            )
        return httpx.Response(404, json={"message": "unexpected"})

    async with connect(monkeypatch, handler) as client:
        duplicates = await client.call_tool(
            "gramps_find_duplicate_people", {"threshold": 0.8}
        )
        assert duplicates.is_error is False
        assert duplicates.structured_content["candidates"]

        uncited = await client.call_tool(
            "gramps_find_uncited_records", {"object_type": "family"}
        )
        assert uncited.is_error is False
        assert uncited.structured_content["count"] == 1

        broken = await client.call_tool("gramps_find_broken_media", {})
        assert broken.is_error is False
        assert broken.structured_content["total"] == 0

        report = await client.call_tool(
            "gramps_get_data_quality_report", {"poll_interval": 0.2}
        )
        assert report.is_error is False
        assert report.structured_content["counts"] == {"error": 1, "warning": 1}


@pytest.mark.anyio
async def test_resources_and_prompts(gramps_env):
    async with Client(
        build_server(enable_writes=False, toolsets=frozenset({"all"}))
    ) as client:
        resources = await client.list_resources()
        assert {str(item.uri) for item in resources.resources} == {
            "gramps://query-language",
            "gramps://object-schemas",
            "gramps://evidence-model",
            "gramps://research-log-schema",
            "gramps://research-assistant-guide",
            "gramps://research-schemas",
            "gramps://changes",
            "gramps://tool-guide",
            "gramps://tool-catalog",
            "gramps://tool-reference",
            "gramps://client-profiles",
        }
        guide = await client.read_resource("gramps://query-language")
        assert "where_expr" in guide.contents[0].text

        assistant_guide = await client.read_resource(
            "gramps://research-assistant-guide"
        )
        assert "gramps_research_query" in assistant_guide.contents[0].text
        assert "include_private=false" in assistant_guide.contents[0].text

        schemas = await client.read_resource("gramps://research-schemas")
        schema_payload = json.loads(schemas.contents[0].text)
        assert set(schema_payload) == {
            "gramps_get_person_briefing",
            "gramps_get_family_group_sheet",
            "gramps_get_source_backed_biography",
            "gramps_suggest_research_questions",
            "gramps_recommend_next_records",
            "gramps_research_query",
            "gramps_suggest_matches",
            "gramps_research_plan",
            "gramps_suggest_source_quality",
            "gramps_explain_conflicts",
        }

        changes = await client.read_resource("gramps://changes")
        changes_payload = json.loads(changes.contents[0].text)
        assert changes_payload["subscriptions"] == []
        assert changes_payload["count"] == 0
        assert changes_payload["generated_at"]

        prompts = await client.list_prompts()
        prompt_names = {prompt.name for prompt in prompts.prompts}
        assert "gramps_research_person" in prompt_names
        assert "gramps_proof_summary" in prompt_names
        assert "gramps_getting_started" in prompt_names
        assert "gramps_find_tool_for_task" in prompt_names
        assert {
            "gramps_person_briefing",
            "gramps_family_group_sheet",
            "gramps_source_backed_biography",
            "gramps_unresolved_questions",
            "gramps_next_records",
            "gramps_natural_language_research",
        } <= prompt_names
        prompt = await client.get_prompt(
            "gramps_research_person", {"handle": "p1"}
        )
        assert "p1" in prompt.messages[0].content.text
        proof = await client.get_prompt(
            "gramps_proof_summary", {"handle": "p1"}
        )
        assert "gramps_get_proof_summary" in proof.messages[0].content.text

        briefing = await client.get_prompt(
            "gramps_person_briefing", {"handle": "p1"}
        )
        briefing_text = briefing.messages[0].content.text
        assert "gramps_get_person_briefing" in briefing_text
        assert "p1" in briefing_text
        assert "Do not modify the tree" in briefing_text
        assert "needs_disambiguation" in briefing_text

        family = await client.get_prompt(
            "gramps_family_group_sheet",
            {"family_handle": "f1", "person_handle": ""},
        )
        assert "f1" in family.messages[0].content.text

        biography = await client.get_prompt(
            "gramps_source_backed_biography", {"handle": "p1"}
        )
        assert "gramps_get_source_backed_biography" in (
            biography.messages[0].content.text
        )

        questions = await client.get_prompt(
            "gramps_unresolved_questions", {"handle": "p1"}
        )
        assert "gramps_suggest_research_questions" in (
            questions.messages[0].content.text
        )

        records = await client.get_prompt(
            "gramps_next_records", {"handle": "p1"}
        )
        assert "gramps_recommend_next_records" in (
            records.messages[0].content.text
        )

        natural = await client.get_prompt(
            "gramps_natural_language_research",
            {"question": "Who were Ada's parents?"},
        )
        natural_text = natural.messages[0].content.text
        assert "gramps_research_query" in natural_text
        assert "Who were Ada's parents?" in natural_text
        assert "do not compose" in natural_text


@pytest.mark.anyio
async def test_research_assistant_resources_and_prompts_are_toolset_gated(
    gramps_env,
):
    async with Client(
        build_server(
            enable_writes=False,
            toolsets=frozenset({"core"}),
        )
    ) as client:
        resources = await client.list_resources()
        assert "gramps://research-assistant-guide" not in {
            str(item.uri) for item in resources.resources
        }
        assert "gramps://research-schemas" not in {
            str(item.uri) for item in resources.resources
        }
        prompts = await client.list_prompts()
        assert not {
            "gramps_person_briefing",
            "gramps_family_group_sheet",
            "gramps_source_backed_biography",
            "gramps_unresolved_questions",
            "gramps_next_records",
            "gramps_natural_language_research",
        } & {prompt.name for prompt in prompts.prompts}

    async with Client(
        build_server(
            enable_writes=False,
            toolsets=frozenset({"research"}),
        )
    ) as client:
        resources = await client.list_resources()
        assert {
            "gramps://research-assistant-guide",
            "gramps://research-schemas",
        } <= {str(item.uri) for item in resources.resources}
        prompts = await client.list_prompts()
        assert {
            "gramps_person_briefing",
            "gramps_family_group_sheet",
            "gramps_source_backed_biography",
            "gramps_unresolved_questions",
            "gramps_next_records",
            "gramps_natural_language_research",
        } <= {prompt.name for prompt in prompts.prompts}


@pytest.mark.anyio
async def test_static_token_verifier():
    verifier = StaticTokenVerifier("secret")
    accepted = await verifier.verify_token("secret")
    assert accepted is not None
    assert accepted.client_id == "gramps-mcp"
    assert await verifier.verify_token("wrong") is None


@pytest.mark.anyio
async def test_interactive_elicitation_confirmation(gramps_env, monkeypatch):
    methods: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        methods.append(request.method)
        if request.method == "DELETE" and request.url.path == "/api/notes/n1":
            return httpx.Response(
                200,
                json=[
                    {
                        "old": {
                            "_class": "Note",
                            "handle": "n1",
                            "gramps_id": "N1",
                        }
                    }
                ],
            )
        return httpx.Response(404, json={"message": "unexpected"})

    real_client = GrampsClient

    def factory(settings):
        return real_client(settings, transport=httpx.MockTransport(handler))

    monkeypatch.setattr(server_module, "GrampsClient", factory)

    async def accept(_context, _params):
        return mcp_types.ElicitResult(
            action="accept", content={"confirm": True}
        )

    async with Client(
        build_server(enable_writes=True, toolsets=frozenset({"all"})),
        elicitation_callback=accept,
        mode="legacy",
    ) as client:
        result = await client.call_tool(
            "gramps_delete_object",
            {
                "object_type": "note",
                "handle": "n1",
                "interactive_confirm": True,
            },
        )
        assert result.is_error is False
        assert methods == ["GET", "DELETE"]


@pytest.mark.anyio
async def test_doctor_reports_version(gramps_env, monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.url.path == "/api/metadata/":
            return httpx.Response(
                200,
                json={
                    "gramps_webapi": {"version": "3.27.2"},
                    "gramps": {"version": "6.0.8"},
                },
            )
        return httpx.Response(404, json={"message": "unexpected"})

    real_client = GrampsClient

    def factory(settings):
        return real_client(settings, transport=httpx.MockTransport(handler))

    monkeypatch.setattr(doctor_module, "GrampsClient", factory)
    result = await doctor_module._check()
    assert result["ok"] is True
    assert result["api_version"] == "3.27.2"
    assert result["version_match"] is True
    assert result["compatible"] is True


def test_mcpb_manifest_is_valid_json():
    from gramps_mcp import __version__

    manifest = json.loads(Path("mcpb/manifest.json").read_text())
    assert manifest["name"] == "gramps-mcp"
    assert manifest["server"]["type"] == "uv"
    assert manifest["version"] == __version__


@pytest.mark.anyio
async def test_type_map_report_background_and_undo_check(gramps_env, monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.url.path == "/api/types/default/event_types/map":
            return httpx.Response(200, json={"Birth": 1})
        if request.url.path == "/api/reports/ancestor_report/file":
            return httpx.Response(202, json={"task": {"id": "report-task"}})
        if request.url.path == "/api/transactions/history/7/undo":
            return httpx.Response(
                200,
                json={
                    "transaction_id": 7,
                    "can_undo_without_force": True,
                    "conflicts": [],
                },
            )
        return httpx.Response(404, json={"message": "unexpected"})

    async with connect(monkeypatch, handler) as client:
        types = await client.call_tool(
            "gramps_get_types",
            {"scope": "default", "datatype": "event_types", "include_map": True},
        )
        assert types.is_error is False
        assert types.structured_content["map"] == {"Birth": 1}

        report = await client.call_tool(
            "gramps_generate_report",
            {"report_id": "ancestor_report", "background": True},
        )
        assert report.is_error is False
        assert report.structured_content["task"] == {"task": {"id": "report-task"}}

        undo = await client.call_tool(
            "gramps_check_undo_transaction", {"transaction_id": 7}
        )
        assert undo.is_error is False
        assert undo.structured_content["result"]["can_undo_without_force"] is True

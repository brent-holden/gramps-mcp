from __future__ import annotations

import json
import sqlite3
import stat
from pathlib import Path
from types import SimpleNamespace

import anyio
import httpx
import pytest
from mcp import Client

import gramps_mcp.semantic as semantic_module
import gramps_mcp.server as server_module
from gramps_mcp.client import GrampsClient
from gramps_mcp.config import load_settings
from gramps_mcp.server import build_server


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def semantic_env(monkeypatch, tmp_path):
    monkeypatch.setenv("GRAMPS_MCP_CONFIG", str(tmp_path / "missing.env"))
    monkeypatch.setenv("GRAMPS_API_URL", "http://gramps.test")
    monkeypatch.setenv("GRAMPS_USERNAME", "tester")
    monkeypatch.setenv("GRAMPS_PASSWORD", "secret")
    monkeypatch.setenv("GRAMPS_MCP_ENABLE_WRITES", "false")
    monkeypatch.setenv("GRAMPS_MCP_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv(
        "GRAMPS_MCP_SEMANTIC_INDEX_PATH", str(tmp_path / "semantic.sqlite3")
    )
    monkeypatch.delenv("GRAMPS_MCP_EMBEDDING_API_URL", raising=False)
    monkeypatch.delenv("GRAMPS_MCP_EMBEDDING_MODEL", raising=False)
    monkeypatch.delenv("GRAMPS_MCP_EMBEDDING_API_KEY", raising=False)
    return tmp_path


def token_response(request: httpx.Request) -> httpx.Response | None:
    if request.url.path == "/api/token/":
        return httpx.Response(
            200, json={"access_token": "access", "refresh_token": "refresh"}
        )
    return None


class Tree:
    def __init__(self) -> None:
        self.notes = [
            {
                "handle": "n1",
                "gramps_id": "N1",
                "type": {"string": "Research"},
                "text": {
                    "string": "The Battle of Hastings was fought in 1066. "
                    "William the Conqueror defeated Harold."
                },
                "citation_list": ["c1"],
                "private": False,
            },
            {
                "handle": "n2",
                "gramps_id": "N2",
                "type": "Transcript",
                "text": {"string": "A gristmill stood beside the river."},
                "citation_list": [],
                "private": True,
            },
        ]
        self.sources = [
            {
                "handle": "s1",
                "gramps_id": "S1",
                "title": "Domesday Book",
                "author": "Royal scribes",
                "pubinfo": "1086",
            }
        ]
        self.citations = [
            {
                "handle": "c1",
                "gramps_id": "C1",
                "page": "folio 12",
                "confidence": 3,
                "source_handle": "s1",
                "note_list": ["n1"],
            }
        ]
        self.people = [
            {
                "handle": "p1",
                "gramps_id": "I1",
                "gender": 1,
                "primary_name": {
                    "first_name": "William",
                    "surname_list": [{"surname": "Hastings"}],
                },
                "profile": {
                    "name": "William Hastings",
                    "birth": {"date": {"year": 1020}, "place": "Normandy"},
                    "death": {"date": {"year": 1087}, "place": "Rouen"},
                },
                "citation_list": ["c1"],
            }
        ]
        self.events = [
            {
                "handle": "e1",
                "gramps_id": "E1",
                "type": {"string": "Battle"},
                "date": {"text": "14 Oct 1066", "year": 1066},
                "description": "Battle of Hastings",
                "citation_list": ["c1"],
            }
        ]
        self.places = [
            {
                "handle": "pl1",
                "gramps_id": "P1",
                "name": {"value": "Hastings"},
                "place_type": {"string": "City"},
                "lat": "50.85",
                "long": "0.57",
            }
        ]

    def handler(self, request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        collections = {
            "/api/notes/": self.notes,
            "/api/sources/": self.sources,
            "/api/citations/": self.citations,
            "/api/people/": self.people,
            "/api/events/": self.events,
            "/api/places/": self.places,
        }
        if request.url.path not in collections:
            return httpx.Response(404, json={"message": request.url.path})
        items = collections[request.url.path]
        page = int(request.url.params.get("page", "1"))
        pagesize = int(request.url.params.get("pagesize", "200"))
        start = (page - 1) * pagesize
        page_items = items[start : start + pagesize]
        return httpx.Response(
            200,
            json=page_items,
            headers={"X-Total-Count": str(len(items))},
        )


def connect(monkeypatch, handler, *, toolsets=None):
    real_client = GrampsClient

    def factory(settings):
        return real_client(settings, transport=httpx.MockTransport(handler))

    monkeypatch.setattr(server_module, "GrampsClient", factory)
    return Client(build_server(enable_writes=False, toolsets=toolsets))


def install_embeddings(monkeypatch, handler):
    real_client = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(
        semantic_module,
        "httpx",
        SimpleNamespace(AsyncClient=factory),
    )


def test_embedding_configuration_validation(semantic_env, monkeypatch):
    monkeypatch.setenv("GRAMPS_MCP_EMBEDDING_API_URL", "ftp://embed.test/v1")
    with pytest.raises(ValueError, match=r"http\(s\) URL"):
        load_settings()

    monkeypatch.setenv("GRAMPS_MCP_EMBEDDING_API_URL", "http://embed.test/v1/")
    monkeypatch.delenv("GRAMPS_MCP_EMBEDDING_MODEL", raising=False)
    settings = load_settings()
    assert settings.embeddings_configured is False
    assert settings.embedding_config_warning
    assert settings.embedding_api_url == "http://embed.test/v1"

    monkeypatch.setenv("GRAMPS_MCP_EMBEDDING_MODEL", "embed-model")
    settings = load_settings()
    assert settings.embeddings_configured is True
    assert settings.embedding_config_warning is None
    assert settings.semantic_index_path == (
        Path(semantic_env) / "semantic.sqlite3"
    )


def test_semantic_tools_in_core_and_research_toolsets(semantic_env):
    for toolset in ("core", "research", "all"):
        names = {
            tool.name
            for tool in anyio.run(
                build_server(
                    enable_writes=False, toolsets=frozenset({toolset})
                ).list_tools
            )
        }
        assert "gramps_semantic_index" in names
        assert "gramps_semantic_search" in names
        assert "gramps_semantic_index_status" in names
    media_names = {
        tool.name
        for tool in anyio.run(
            build_server(
                enable_writes=False, toolsets=frozenset({"media"})
            ).list_tools
        )
    }
    assert "gramps_semantic_search" not in media_names


@pytest.mark.anyio
async def test_full_index_lexical_search_and_status(semantic_env, monkeypatch):
    tree = Tree()
    async with connect(monkeypatch, tree.handler) as client:
        indexed = await client.call_tool("gramps_semantic_index", {"full": True})
        assert indexed.is_error is False
        payload = indexed.structured_content
        assert payload["status"] == "ok"
        assert payload["full_rebuild"] is True
        assert payload["complete"] is True
        assert payload["counts"] == {
            "inserted": 7,
            "updated": 0,
            "unchanged": 0,
            "deleted": 0,
        }
        assert payload["counts_by_type"] == {
            "note": 2,
            "source": 1,
            "citation": 1,
            "person": 1,
            "event": 1,
            "place": 1,
        }
        assert payload["total_embeddings"] == 0
        assert payload["embeddings_configured"] is False

        status = await client.call_tool("gramps_semantic_index_status", {})
        assert status.is_error is False
        status_payload = status.structured_content
        assert status_payload["exists"] is True
        assert status_payload["total_documents"] == 7
        assert status_payload["index_complete"] is True
        assert status_payload["last_full_at"]
        assert status_payload["size_bytes"] > 0

        search = await client.call_tool(
            "gramps_semantic_search",
            {"query": "hastings battle", "mode": "lexical", "limit": 5},
        )
        assert search.is_error is False
        result = search.structured_content
        assert result["mode_used"] == "lexical"
        assert result["count"] >= 2
        handles = {item["handle"] for item in result["results"]}
        assert "n1" in handles
        assert "p1" in handles
        assert all(item["snippet"] for item in result["results"])
        note = next(item for item in result["results"] if item["handle"] == "n1")
        assert note["citations"] == {"count": 1, "items": ["c1"]}
        assert note["object_type"] == "note"
        assert note["gramps_id"] == "N1"

        hybrid = await client.call_tool(
            "gramps_semantic_search", {"query": "gristmill"}
        )
        assert hybrid.is_error is False
        assert hybrid.structured_content["mode_used"] == "lexical"
        assert any(
            "Embeddings are not configured" in warning
            for warning in hybrid.structured_content["warnings"]
        )
        assert hybrid.structured_content["results"][0]["handle"] == "n2"

    index_path = Path(semantic_env) / "semantic.sqlite3"
    assert stat.S_IMODE(index_path.stat().st_mode) == 0o600


@pytest.mark.anyio
async def test_incremental_refresh_updates_and_deletes(semantic_env, monkeypatch):
    tree = Tree()
    async with connect(monkeypatch, tree.handler) as client:
        first = await client.call_tool("gramps_semantic_index", {"full": True})
        assert first.is_error is False
        tree.notes[0]["text"]["string"] = "William won at Hastings in 1066."
        del tree.notes[1]
        second = await client.call_tool("gramps_semantic_index", {})
        assert second.is_error is False
        payload = second.structured_content
        assert payload["full_rebuild"] is False
        assert payload["complete"] is True
        assert payload["counts"]["updated"] == 1
        assert payload["counts"]["deleted"] == 1
        assert payload["total_documents"] == 6
        assert payload["counts_by_type"]["note"] == 1

        search = await client.call_tool(
            "gramps_semantic_search",
            {"query": "gristmill", "mode": "lexical"},
        )
        assert search.is_error is False, search.content
        assert search.structured_content["count"] == 0


@pytest.mark.anyio
async def test_embeddings_semantic_search_and_model_change(
    semantic_env, monkeypatch
):
    tree = Tree()
    tree.notes.append(
        {
            "handle": "n3",
            "gramps_id": "N3",
            "type": "Research",
            "text": {"string": "Completely different words about a watermill."},
            "citation_list": [],
        }
    )

    def embedding_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert request.url.path == "/v1/embeddings"
        assert request.headers["Authorization"] == "Bearer embed-secret"
        vectors = []
        for index, text in enumerate(body["input"]):
            lowered = text.lower()
            if "different" in lowered or "alpha" in lowered:
                vector = [1.0, 0.0, 0.0]
            else:
                vector = [0.0, 1.0, 0.0]
            vectors.append({"index": index, "embedding": vector})
        return httpx.Response(200, json={"data": vectors})

    install_embeddings(monkeypatch, embedding_handler)
    monkeypatch.setenv("GRAMPS_MCP_EMBEDDING_API_URL", "http://embed.test/v1")
    monkeypatch.setenv("GRAMPS_MCP_EMBEDDING_MODEL", "test-embed")
    monkeypatch.setenv("GRAMPS_MCP_EMBEDDING_API_KEY", "embed-secret")

    async with connect(monkeypatch, tree.handler) as client:
        indexed = await client.call_tool("gramps_semantic_index", {"full": True})
        assert indexed.is_error is False
        payload = indexed.structured_content
        assert payload["embeddings_configured"] is True
        assert payload["embeddings_added"] == 8
        assert payload["total_embeddings"] == 8

        search = await client.call_tool(
            "gramps_semantic_search",
            {"query": "alpha", "mode": "semantic", "limit": 3},
        )
        assert search.is_error is False
        result = search.structured_content
        assert result["mode_used"] == "semantic"
        assert result["results"][0]["handle"] == "n3"
        assert result["results"][0]["semantic_score"] == 1.0
        assert result["results"][0]["lexical_score"] is None

        status = await client.call_tool("gramps_semantic_index_status", {})
        assert status.structured_content["embeddings_match_config"] is True
        assert status.structured_content["embedding_model"] == "test-embed"

    monkeypatch.setenv("GRAMPS_MCP_EMBEDDING_MODEL", "new-model")
    async with connect(monkeypatch, tree.handler) as client:
        rejected = await client.call_tool(
            "gramps_semantic_search",
            {"query": "alpha", "mode": "semantic"},
        )
        assert rejected.is_error is True
        assert "differs" in rejected.content[0].text

        refreshed = await client.call_tool("gramps_semantic_index", {})
        assert refreshed.is_error is False
        assert refreshed.structured_content["total_embeddings"] == 8
        status = await client.call_tool("gramps_semantic_index_status", {})
        assert status.structured_content["embeddings_match_config"] is True


@pytest.mark.anyio
async def test_embedding_failures_keep_lexical_index(semantic_env, monkeypatch):
    tree = Tree()

    def bad_embeddings(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.0]}]})

    install_embeddings(monkeypatch, bad_embeddings)
    monkeypatch.setenv("GRAMPS_MCP_EMBEDDING_API_URL", "http://embed.test/v1")
    monkeypatch.setenv("GRAMPS_MCP_EMBEDDING_MODEL", "test-embed")

    async with connect(monkeypatch, tree.handler) as client:
        indexed = await client.call_tool("gramps_semantic_index", {"full": True})
        assert indexed.is_error is False
        payload = indexed.structured_content
        assert payload["total_documents"] == 7
        assert payload["total_embeddings"] == 0
        assert any("Embedding" in warning for warning in payload["warnings"])
        search = await client.call_tool(
            "gramps_semantic_search", {"query": "hastings", "mode": "lexical"}
        )
        assert search.is_error is False
        assert search.structured_content["count"] >= 1


@pytest.mark.anyio
async def test_pagination_and_object_type_filter(semantic_env, monkeypatch):
    monkeypatch.setenv("GRAMPS_MCP_SEMANTIC_PAGE_SIZE", "10")
    tree = Tree()
    tree.notes = [
        {
            "handle": f"n{i}",
            "gramps_id": f"N{i}",
            "type": "Research",
            "text": {"string": f"Research note number {i} about a watermill."},
            "citation_list": [],
        }
        for i in range(25)
    ]
    async with connect(monkeypatch, tree.handler) as client:
        indexed = await client.call_tool("gramps_semantic_index", {"full": True})
        assert indexed.is_error is False
        assert indexed.structured_content["counts_by_type"]["note"] == 25

        search = await client.call_tool(
            "gramps_semantic_search",
            {
                "query": "watermill",
                "object_types": ["note"],
                "mode": "lexical",
                "limit": 5,
            },
        )
        assert search.is_error is False
        result = search.structured_content
        assert result["count"] == 5
        assert result["has_more"] is True
        assert {item["object_type"] for item in result["results"]} == {"note"}


@pytest.mark.anyio
async def test_global_limit_does_not_delete_unseen_records(
    semantic_env, monkeypatch
):
    tree = Tree()
    async with connect(monkeypatch, tree.handler) as client:
        first = await client.call_tool("gramps_semantic_index", {"full": True})
        assert first.is_error is False
    monkeypatch.setenv("GRAMPS_MCP_SEMANTIC_MAX_OBJECTS", "1")
    async with connect(monkeypatch, tree.handler) as client:
        second = await client.call_tool("gramps_semantic_index", {})
        assert second.is_error is False
        assert second.structured_content["complete"] is False
        assert second.structured_content["counts_by_type"]["note"] == 2


@pytest.mark.anyio
async def test_like_fallback_and_query_safety(semantic_env, monkeypatch):
    tree = Tree()
    async with connect(monkeypatch, tree.handler) as client:
        indexed = await client.call_tool("gramps_semantic_index", {"full": True})
        assert indexed.is_error is False
        index_path = Path(semantic_env) / "semantic.sqlite3"
        with sqlite3.connect(index_path) as connection:
            connection.execute(
                "UPDATE metadata SET value = '0' WHERE key = 'fts_enabled'"
            )
        result = await client.call_tool(
            "gramps_semantic_search",
            {"query": 'hastings" OR *', "mode": "lexical"},
        )
        assert result.is_error is False
        assert result.structured_content["count"] >= 1
        assert any(
            "LIKE fallback" in warning
            for warning in result.structured_content["warnings"]
        )


@pytest.mark.anyio
async def test_limits_mark_index_incomplete(semantic_env, monkeypatch):
    monkeypatch.setenv("GRAMPS_MCP_SEMANTIC_MAX_OBJECTS_PER_TYPE", "1")
    tree = Tree()
    async with connect(monkeypatch, tree.handler) as client:
        indexed = await client.call_tool("gramps_semantic_index", {"full": True})
        assert indexed.is_error is False
        payload = indexed.structured_content
        assert payload["complete"] is False
        assert payload["total_documents"] == 6
        status = await client.call_tool("gramps_semantic_index_status", {})
        assert status.structured_content["index_complete"] is False


@pytest.mark.anyio
async def test_search_requires_index(semantic_env, monkeypatch):
    tree = Tree()
    async with connect(monkeypatch, tree.handler) as client:
        result = await client.call_tool(
            "gramps_semantic_search", {"query": "anything"}
        )
        assert result.is_error is True
        assert "gramps_semantic_index" in result.content[0].text
        status = await client.call_tool("gramps_semantic_index_status", {})
        assert status.is_error is False
        assert status.structured_content["exists"] is False


@pytest.mark.anyio
async def test_search_is_offline_after_indexing(semantic_env, monkeypatch):
    tree = Tree()
    async with connect(monkeypatch, tree.handler) as client:
        indexed = await client.call_tool("gramps_semantic_index", {"full": True})
        assert indexed.is_error is False

    def offline(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        raise AssertionError("semantic search must not call Gramps Web")

    async with connect(monkeypatch, offline) as client:
        result = await client.call_tool(
            "gramps_semantic_search", {"query": "hastings", "mode": "lexical"}
        )
        assert result.is_error is False
        assert result.structured_content["count"] >= 1


@pytest.mark.anyio
async def test_invalid_object_type_is_rejected(semantic_env, monkeypatch):
    tree = Tree()
    async with connect(monkeypatch, tree.handler) as client:
        result = await client.call_tool(
            "gramps_semantic_index",
            {"full": True, "object_types": ["family"]},
        )
        assert result.is_error is True
        assert "object_types" in result.content[0].text
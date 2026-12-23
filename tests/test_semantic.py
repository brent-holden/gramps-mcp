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
from gramps_mcp.config import account_identity, load_settings
from gramps_mcp.semantic_store import InvalidIndexError, SemanticStore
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
    monkeypatch.delenv("GRAMPS_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv("GRAMPS_API_TOKEN", raising=False)
    monkeypatch.delenv("GRAMPS_REFRESH_TOKEN", raising=False)
    monkeypatch.delenv("GRAMPS_MCP_SEMANTIC_INCLUDE_PRIVATE", raising=False)
    monkeypatch.delenv("GRAMPS_MCP_TREE_ID", raising=False)
    monkeypatch.delenv("GRAMPS_MCP_SEMANTIC_TREE_ID", raising=False)
    monkeypatch.delenv("GRAMPS_MCP_SEMANTIC_MAX_OBJECTS", raising=False)
    monkeypatch.delenv("GRAMPS_MCP_SEMANTIC_MAX_OBJECTS_PER_TYPE", raising=False)
    monkeypatch.delenv("GRAMPS_MCP_SEMANTIC_MAX_INDEX_CHARS", raising=False)
    monkeypatch.delenv("GRAMPS_MCP_SEMANTIC_MAX_EMBEDDINGS", raising=False)
    monkeypatch.delenv("GRAMPS_MCP_SEMANTIC_EMBEDDING_CHARS", raising=False)
    monkeypatch.delenv("GRAMPS_MCP_EMBEDDING_BATCH_SIZE", raising=False)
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
        page_items = items[start : start + pagesize]  # type: ignore[index]
        return httpx.Response(
            200,
            json=page_items,
            headers={"X-Total-Count": str(len(items))},  # type: ignore[arg-type]
        )


def connect(monkeypatch, handler, *, toolsets=None):
    real_client = GrampsClient

    def factory(settings):
        return real_client(settings, transport=httpx.MockTransport(handler))

    monkeypatch.setattr(server_module, "GrampsClient", factory)
    return Client(
        build_server(
            enable_writes=False,
            toolsets=(
                frozenset({"all"}) if toolsets is None else toolsets
            ),
        )
    )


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
            "inserted": 6,
            "updated": 0,
            "unchanged": 0,
            "deleted": 0,
        }
        assert payload["counts_by_type"] == {
            "note": 1,
            "source": 1,
            "citation": 1,
            "person": 1,
            "event": 1,
            "place": 1,
        }
        assert payload["include_private"] is False
        assert payload["excluded_private"] == 1
        assert payload["total_embeddings"] == 0
        assert payload["embeddings_configured"] is False

        status = await client.call_tool("gramps_semantic_index_status", {})
        assert status.is_error is False
        status_payload = status.structured_content
        assert status_payload["exists"] is True
        assert status_payload["total_documents"] == 6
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
            "gramps_semantic_search", {"query": "Domesday"}
        )
        assert hybrid.is_error is False
        assert hybrid.structured_content["mode_used"] == "lexical"
        assert any(
            "Embeddings are not configured" in warning
            for warning in hybrid.structured_content["warnings"]
        )
        assert hybrid.structured_content["results"][0]["handle"] == "s1"

    index_path = Path(semantic_env) / "semantic.sqlite3"
    assert stat.S_IMODE(index_path.stat().st_mode) == 0o600


@pytest.mark.anyio
async def test_incremental_refresh_updates_and_deletes(semantic_env, monkeypatch):
    tree = Tree()
    tree.notes.append(
        {
            "handle": "n3",
            "gramps_id": "N3",
            "type": "Research",
            "text": {"string": "A temporary note about a watermill."},
            "citation_list": [],
            "private": False,
        }
    )
    async with connect(monkeypatch, tree.handler) as client:
        first = await client.call_tool("gramps_semantic_index", {"full": True})
        assert first.is_error is False
        tree.notes[0]["text"]["string"] = "William won at Hastings in 1066."
        tree.notes = [note for note in tree.notes if note["handle"] != "n3"]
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
        assert payload["embeddings_added"] == 7
        assert payload["total_embeddings"] == 7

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
        assert refreshed.structured_content["total_embeddings"] == 7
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
        assert payload["total_documents"] == 6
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
        assert second.structured_content["counts_by_type"]["note"] == 1


@pytest.mark.anyio
async def test_like_fallback_and_query_safety(semantic_env, monkeypatch):
    tree = Tree()
    async with connect(monkeypatch, tree.handler) as client:
        indexed = await client.call_tool("gramps_semantic_index", {"full": True})
        assert indexed.is_error is False
        index_path = Path(semantic_env) / "semantic.sqlite3"
        with sqlite3.connect(index_path) as connection:
            connection.execute("DROP TABLE documents_fts")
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
    monkeypatch.setenv("GRAMPS_MCP_SEMANTIC_INCLUDE_PRIVATE", "true")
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


class IdentifiedTree(Tree):
    def __init__(self, tree_id: str) -> None:
        super().__init__()
        self.tree_id = tree_id

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/trees/-":
            return httpx.Response(
                200,
                json={"id": self.tree_id, "name": f"Tree {self.tree_id}"},
            )
        return super().handler(request)


def notes_only(tree: Tree, notes: list[dict]) -> None:
    tree.notes = notes
    tree.sources = []
    tree.citations = []
    tree.people = []
    tree.events = []
    tree.places = []


def test_private_configuration_defaults_to_false(semantic_env, monkeypatch):
    monkeypatch.delenv("GRAMPS_MCP_SEMANTIC_INCLUDE_PRIVATE", raising=False)
    assert load_settings().semantic_include_private is False
    monkeypatch.setenv("GRAMPS_MCP_SEMANTIC_INCLUDE_PRIVATE", "true")
    assert load_settings().semantic_include_private is True


def test_default_index_path_includes_account(semantic_env, monkeypatch):
    monkeypatch.delenv("GRAMPS_MCP_SEMANTIC_INDEX_PATH", raising=False)
    monkeypatch.setenv("GRAMPS_USERNAME", "alice")
    alice_path = load_settings().semantic_index_path
    monkeypatch.setenv("GRAMPS_USERNAME", "bob")
    bob_path = load_settings().semantic_index_path
    assert alice_path != bob_path
    assert alice_path.parent == Path(semantic_env) / "data"
    assert bob_path.parent == Path(semantic_env) / "data"


def test_configured_tree_id_changes_default_index_path(
    semantic_env, monkeypatch
):
    monkeypatch.delenv("GRAMPS_MCP_SEMANTIC_INDEX_PATH", raising=False)
    monkeypatch.setenv("GRAMPS_MCP_TREE_ID", "tree-a")
    path_a = load_settings().semantic_index_path
    monkeypatch.setenv("GRAMPS_MCP_TREE_ID", "tree-b")
    path_b = load_settings().semantic_index_path
    assert path_a != path_b
    assert path_a.parent == Path(semantic_env) / "data"
    assert path_b.parent == Path(semantic_env) / "data"


@pytest.mark.anyio
async def test_incremental_keeps_fts_schema_idempotent(semantic_env, monkeypatch):
    tree = Tree()
    async with connect(monkeypatch, tree.handler) as client:
        first = await client.call_tool("gramps_semantic_index", {"full": True})
        assert first.is_error is False
        second = await client.call_tool("gramps_semantic_index", {})
        assert second.is_error is False
        assert second.structured_content["fts_enabled"] is True
        search = await client.call_tool(
            "gramps_semantic_search",
            {"query": "hastings", "mode": "lexical"},
        )
        assert search.is_error is False
        assert search.structured_content["count"] >= 1

    index_path = Path(semantic_env) / "semantic.sqlite3"
    store = SemanticStore(index_path)
    with store.connect(write=True) as connection:
        assert SemanticStore.initialize(connection) is True
        assert SemanticStore.initialize(connection) is True
        assert SemanticStore.fts_enabled(connection) is True


@pytest.mark.anyio
async def test_full_subset_is_rejected_and_incremental_subset_preserves_types(
    semantic_env, monkeypatch
):
    tree = Tree()
    async with connect(monkeypatch, tree.handler) as client:
        rejected = await client.call_tool(
            "gramps_semantic_index",
            {"full": True, "object_types": ["note"]},
        )
        assert rejected.is_error is True
        assert "all object types" in rejected.content[0].text

        rejected_empty = await client.call_tool(
            "gramps_semantic_index",
            {"full": True, "object_types": []},
        )
        assert rejected_empty.is_error is True
        assert "all object types" in rejected_empty.content[0].text

        full = await client.call_tool("gramps_semantic_index", {"full": True})
        assert full.is_error is False
        incremental = await client.call_tool(
            "gramps_semantic_index", {"object_types": ["note"]}
        )
        assert incremental.is_error is False
        counts = incremental.structured_content["counts_by_type"]
        assert counts["note"] == 1
        assert counts["source"] == 1
        assert counts["person"] == 1


@pytest.mark.anyio
async def test_private_records_are_not_indexed_or_embedded_by_default(
    semantic_env, monkeypatch
):
    seen_texts: list[str] = []

    def embedding_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen_texts.extend(body["input"])
        return httpx.Response(
            200,
            json={
                "data": [
                    {"index": index, "embedding": [1.0, 0.0]}
                    for index, _text in enumerate(body["input"])
                ]
            },
        )

    install_embeddings(monkeypatch, embedding_handler)
    monkeypatch.setenv("GRAMPS_MCP_EMBEDDING_API_URL", "http://embed.test/v1")
    monkeypatch.setenv("GRAMPS_MCP_EMBEDDING_MODEL", "test-embed")
    tree = Tree()

    async with connect(monkeypatch, tree.handler) as client:
        indexed = await client.call_tool(
            "gramps_semantic_index", {"full": True}
        )
        assert indexed.is_error is False
        payload = indexed.structured_content
        assert payload["include_private"] is False
        assert payload["counts_by_type"]["note"] == 1
        assert payload["excluded_private"] == 1
        assert payload["total_embeddings"] == 6
        assert not any("gristmill" in text.lower() for text in seen_texts)

        search = await client.call_tool(
            "gramps_semantic_search",
            {"query": "gristmill", "mode": "lexical"},
        )
        assert search.is_error is False
        assert search.structured_content["count"] == 0

    monkeypatch.setenv("GRAMPS_MCP_SEMANTIC_INCLUDE_PRIVATE", "true")
    async with connect(monkeypatch, tree.handler) as client:
        indexed = await client.call_tool(
            "gramps_semantic_index", {"full": True}
        )
        assert indexed.is_error is False
        payload = indexed.structured_content
        assert payload["include_private"] is True
        assert payload["counts_by_type"]["note"] == 2
        assert payload["total_embeddings"] == 7
        assert any("gristmill" in text.lower() for text in seen_texts)

        search = await client.call_tool(
            "gramps_semantic_search",
            {"query": "gristmill", "mode": "lexical"},
        )
        assert search.is_error is False
        assert search.structured_content["results"][0]["handle"] == "n2"

    monkeypatch.setenv("GRAMPS_MCP_SEMANTIC_INCLUDE_PRIVATE", "false")
    async with connect(monkeypatch, tree.handler) as client:
        purged = await client.call_tool(
            "gramps_semantic_index", {"object_types": ["source"]}
        )
        assert purged.is_error is False
        assert purged.structured_content["counts_by_type"]["note"] == 1
        assert purged.structured_content["counts_by_type"]["source"] == 1
        search = await client.call_tool(
            "gramps_semantic_search",
            {"query": "gristmill", "mode": "lexical"},
        )
        assert search.is_error is False
        assert search.structured_content["count"] == 0


@pytest.mark.anyio
async def test_global_object_limit_allows_replacement_at_capacity(
    semantic_env, monkeypatch
):
    monkeypatch.setenv("GRAMPS_MCP_SEMANTIC_MAX_OBJECTS", "1")
    tree = Tree()
    notes_only(
        tree,
        [
            {
                "handle": "n1",
                "gramps_id": "N1",
                "type": "Research",
                "text": {"string": "alpha original record"},
                "citation_list": [],
            }
        ],
    )
    async with connect(monkeypatch, tree.handler) as client:
        first = await client.call_tool("gramps_semantic_index", {"full": True})
        assert first.is_error is False
        assert first.structured_content["total_documents"] == 1

        tree.notes = [
            {
                "handle": "n2",
                "gramps_id": "N2",
                "type": "Research",
                "text": {"string": "beta replacement record"},
                "citation_list": [],
            }
        ]
        second = await client.call_tool("gramps_semantic_index", {})
        assert second.is_error is False
        payload = second.structured_content
        assert payload["complete"] is True
        assert payload["counts"]["deleted"] == 1
        assert payload["counts"]["inserted"] == 1
        assert payload["total_documents"] == 1

        search = await client.call_tool(
            "gramps_semantic_search",
            {"query": "beta", "mode": "lexical"},
        )
        assert search.is_error is False
        assert search.structured_content["results"][0]["handle"] == "n2"


@pytest.mark.anyio
async def test_per_type_limit_allows_replacement_at_capacity(
    semantic_env, monkeypatch
):
    monkeypatch.setenv("GRAMPS_MCP_SEMANTIC_MAX_OBJECTS_PER_TYPE", "1")
    tree = Tree()
    notes_only(
        tree,
        [
            {
                "handle": "n1",
                "gramps_id": "N1",
                "type": "Research",
                "text": {"string": "alpha original record"},
                "citation_list": [],
            }
        ],
    )
    async with connect(monkeypatch, tree.handler) as client:
        first = await client.call_tool("gramps_semantic_index", {"full": True})
        assert first.is_error is False
        assert first.structured_content["complete"] is True

        tree.notes = [
            {
                "handle": "n2",
                "gramps_id": "N2",
                "type": "Research",
                "text": {"string": "beta replacement record"},
                "citation_list": [],
            }
        ]
        second = await client.call_tool("gramps_semantic_index", {})
        assert second.is_error is False
        payload = second.structured_content
        assert payload["complete"] is True
        assert payload["counts"]["deleted"] == 1
        assert payload["counts"]["inserted"] == 1
        assert payload["total_documents"] == 1


@pytest.mark.anyio
async def test_character_limit_allows_replacement_at_capacity(
    semantic_env, monkeypatch
):
    monkeypatch.setenv("GRAMPS_MCP_SEMANTIC_MAX_INDEX_CHARS", "1000")
    tree = Tree()
    notes_only(
        tree,
        [
            {
                "handle": "n1",
                "gramps_id": "N1",
                "type": "Research",
                "text": {"string": "alpha " * 100},
                "citation_list": [],
            }
        ],
    )
    async with connect(monkeypatch, tree.handler) as client:
        first = await client.call_tool("gramps_semantic_index", {"full": True})
        assert first.is_error is False
        assert first.structured_content["complete"] is True
        assert first.structured_content["total_documents"] == 1

        tree.notes = [
            {
                "handle": "n2",
                "gramps_id": "N2",
                "type": "Research",
                "text": {"string": "bravo " * 100},
                "citation_list": [],
            }
        ]
        second = await client.call_tool("gramps_semantic_index", {})
        assert second.is_error is False
        payload = second.structured_content
        assert payload["complete"] is True
        assert payload["counts"]["deleted"] == 1
        assert payload["counts"]["inserted"] == 1
        assert payload["total_documents"] == 1

        search = await client.call_tool(
            "gramps_semantic_search",
            {"query": "bravo", "mode": "lexical"},
        )
        assert search.is_error is False
        assert search.structured_content["results"][0]["handle"] == "n2"


@pytest.mark.anyio
async def test_embedding_queue_is_bounded_and_client_is_reused(
    semantic_env, monkeypatch
):
    tree = Tree()
    notes_only(
        tree,
        [
            {
                "handle": f"n{i}",
                "gramps_id": f"N{i}",
                "type": "Research",
                "text": {"string": f"note number {i} about watermills"},
                "citation_list": [],
            }
            for i in range(12)
        ],
    )
    monkeypatch.setenv("GRAMPS_MCP_SEMANTIC_MAX_EMBEDDINGS", "3")
    monkeypatch.setenv("GRAMPS_MCP_EMBEDDING_BATCH_SIZE", "2")
    monkeypatch.setenv("GRAMPS_MCP_EMBEDDING_API_URL", "http://embed.test/v1")
    monkeypatch.setenv("GRAMPS_MCP_EMBEDDING_MODEL", "test-embed")

    def embedding_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "data": [
                    {"index": index, "embedding": [1.0, 0.0]}
                    for index, _text in enumerate(body["input"])
                ]
            },
        )

    real_client = httpx.AsyncClient
    client_count = 0

    def client_factory(*args, **kwargs):
        nonlocal client_count
        client_count += 1
        kwargs["transport"] = httpx.MockTransport(embedding_handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(
        semantic_module,
        "httpx",
        SimpleNamespace(AsyncClient=client_factory),
    )

    batch_limits: list[int] = []
    original_batch = SemanticStore.embedding_batch

    def recording_batch(
        connection,
        *,
        after_rowid,
        limit,
        include_private=True,
    ):
        batch_limits.append(limit)
        return original_batch(
            connection,
            after_rowid=after_rowid,
            limit=limit,
            include_private=include_private,
        )

    monkeypatch.setattr(
        SemanticStore, "embedding_batch", staticmethod(recording_batch)
    )

    async with connect(monkeypatch, tree.handler) as client:
        indexed = await client.call_tool(
            "gramps_semantic_index", {"full": True}
        )
        assert indexed.is_error is False
        payload = indexed.structured_content
        assert payload["embeddings_added"] == 3
        assert payload["embeddings_skipped"] == 9
        assert payload["total_embeddings"] == 3
        assert any("Embedding limit" in warning for warning in payload["warnings"])
    assert client_count == 1
    assert batch_limits
    assert all(0 < limit <= 2 for limit in batch_limits)


@pytest.mark.anyio
async def test_embedding_character_budget_refreshes_embeddings(
    semantic_env, monkeypatch
):
    seen_lengths: list[int] = []

    def embedding_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen_lengths.extend(len(text) for text in body["input"])
        return httpx.Response(
            200,
            json={
                "data": [
                    {"index": index, "embedding": [1.0, 0.0]}
                    for index, _text in enumerate(body["input"])
                ]
            },
        )

    install_embeddings(monkeypatch, embedding_handler)
    monkeypatch.setenv("GRAMPS_MCP_EMBEDDING_API_URL", "http://embed.test/v1")
    monkeypatch.setenv("GRAMPS_MCP_EMBEDDING_MODEL", "test-embed")
    monkeypatch.setenv("GRAMPS_MCP_SEMANTIC_EMBEDDING_CHARS", "100")
    tree = Tree()
    notes_only(
        tree,
        [
            {
                "handle": "n1",
                "gramps_id": "N1",
                "type": "Research",
                "text": {"string": "word " * 100},
                "citation_list": [],
            }
        ],
    )
    async with connect(monkeypatch, tree.handler) as client:
        first = await client.call_tool("gramps_semantic_index", {"full": True})
        assert first.is_error is False
        assert seen_lengths[-1] == 100

    monkeypatch.setenv("GRAMPS_MCP_SEMANTIC_EMBEDDING_CHARS", "200")
    async with connect(monkeypatch, tree.handler) as client:
        second = await client.call_tool("gramps_semantic_index", {})
        assert second.is_error is False
        assert second.structured_content["embeddings_added"] == 1
        assert second.structured_content["total_embeddings"] == 1
        assert seen_lengths[-1] == 200
        status = await client.call_tool("gramps_semantic_index_status", {})
        assert status.structured_content["embeddings_match_config"] is True


@pytest.mark.anyio
async def test_semantic_stopword_query_uses_semantic_mode(
    semantic_env, monkeypatch
):
    def embedding_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "data": [
                    {"index": index, "embedding": [1.0, 0.0]}
                    for index, _text in enumerate(body["input"])
                ]
            },
        )

    install_embeddings(monkeypatch, embedding_handler)
    monkeypatch.setenv("GRAMPS_MCP_EMBEDDING_API_URL", "http://embed.test/v1")
    monkeypatch.setenv("GRAMPS_MCP_EMBEDDING_MODEL", "test-embed")
    tree = Tree()
    async with connect(monkeypatch, tree.handler) as client:
        indexed = await client.call_tool(
            "gramps_semantic_index", {"full": True}
        )
        assert indexed.is_error is False

        semantic = await client.call_tool(
            "gramps_semantic_search", {"query": "the", "mode": "semantic"}
        )
        assert semantic.is_error is False
        assert semantic.structured_content["mode_used"] == "semantic"
        assert semantic.structured_content["count"] >= 1
        assert all(
            item["snippet"] for item in semantic.structured_content["results"]
        )

        hybrid = await client.call_tool(
            "gramps_semantic_search", {"query": "the", "mode": "hybrid"}
        )
        assert hybrid.is_error is False
        assert hybrid.structured_content["mode_used"] == "semantic"
        assert hybrid.structured_content["count"] >= 1

        lexical = await client.call_tool(
            "gramps_semantic_search", {"query": "the", "mode": "lexical"}
        )
        assert lexical.is_error is True
        assert "lexical" in lexical.content[0].text


@pytest.mark.anyio
async def test_embedding_transient_errors_are_retried(semantic_env, monkeypatch):
    attempts = 0

    def flaky_embeddings(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise httpx.ConnectError("temporary", request=request)
        body = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "data": [
                    {"index": index, "embedding": [1.0, 0.0]}
                    for index, _text in enumerate(body["input"])
                ]
            },
        )

    async def no_sleep(_seconds):
        return None

    install_embeddings(monkeypatch, flaky_embeddings)
    monkeypatch.setattr(
        semantic_module, "asyncio", SimpleNamespace(sleep=no_sleep)
    )
    monkeypatch.setenv("GRAMPS_MCP_EMBEDDING_API_URL", "http://embed.test/v1")
    monkeypatch.setenv("GRAMPS_MCP_EMBEDDING_MODEL", "test-embed")
    tree = Tree()
    async with connect(monkeypatch, tree.handler) as client:
        indexed = await client.call_tool(
            "gramps_semantic_index", {"full": True}
        )
        assert indexed.is_error is False
        assert indexed.structured_content["total_embeddings"] == 6
        assert attempts == 3


@pytest.mark.anyio
async def test_embedding_errors_are_not_reported_as_gramps_web_errors(
    semantic_env, monkeypatch
):
    state = {"broken": True}

    def embedding_handler(request: httpx.Request) -> httpx.Response:
        if state["broken"]:
            raise httpx.ConnectError("embedding offline", request=request)
        body = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "data": [
                    {"index": index, "embedding": [1.0, 0.0]}
                    for index, _text in enumerate(body["input"])
                ]
            },
        )

    async def no_sleep(_seconds):
        return None

    install_embeddings(monkeypatch, embedding_handler)
    monkeypatch.setattr(
        semantic_module, "asyncio", SimpleNamespace(sleep=no_sleep)
    )
    monkeypatch.setenv("GRAMPS_MCP_EMBEDDING_API_URL", "http://embed.test/v1")
    monkeypatch.setenv("GRAMPS_MCP_EMBEDDING_MODEL", "test-embed")
    tree = Tree()
    async with connect(monkeypatch, tree.handler) as client:
        indexed = await client.call_tool(
            "gramps_semantic_index", {"full": True}
        )
        assert indexed.is_error is False
        assert any(
            "Embedding endpoint request failed" in warning
            for warning in indexed.structured_content["warnings"]
        )
        assert not any(
            "Could not reach Gramps Web" in warning
            for warning in indexed.structured_content["warnings"]
        )

    state["broken"] = False
    async with connect(monkeypatch, tree.handler) as client:
        refreshed = await client.call_tool("gramps_semantic_index", {})
        assert refreshed.is_error is False
        assert refreshed.structured_content["total_embeddings"] == 6

    state["broken"] = True
    async with connect(monkeypatch, tree.handler) as client:
        search = await client.call_tool(
            "gramps_semantic_search", {"query": "hastings", "mode": "semantic"}
        )
        assert search.is_error is True
        assert "Embedding endpoint request failed" in search.content[0].text
        assert "Could not reach Gramps Web" not in search.content[0].text


@pytest.mark.anyio
async def test_search_warns_about_incomplete_index_and_embedding_coverage(
    semantic_env, monkeypatch
):
    def embedding_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "data": [
                    {"index": index, "embedding": [1.0, 0.0]}
                    for index, _text in enumerate(body["input"])
                ]
            },
        )

    install_embeddings(monkeypatch, embedding_handler)
    monkeypatch.setenv("GRAMPS_MCP_EMBEDDING_API_URL", "http://embed.test/v1")
    monkeypatch.setenv("GRAMPS_MCP_EMBEDDING_MODEL", "test-embed")
    monkeypatch.setenv("GRAMPS_MCP_SEMANTIC_MAX_EMBEDDINGS", "1")
    tree = Tree()
    async with connect(monkeypatch, tree.handler) as client:
        indexed = await client.call_tool(
            "gramps_semantic_index", {"full": True}
        )
        assert indexed.is_error is False
        assert indexed.structured_content["complete"] is True
        search = await client.call_tool(
            "gramps_semantic_search", {"query": "hastings", "mode": "hybrid"}
        )
        assert search.is_error is False
        payload = search.structured_content
        assert payload["index_complete"] is True
        assert payload["embedding_coverage"]["total_documents"] == 6
        assert payload["embedding_coverage"]["embedded_documents"] == 1
        assert payload["embedding_coverage"]["complete"] is False
        assert payload["embedding_coverage"]["ratio"] == round(1 / 6, 6)
        assert any(
            "Embedding coverage is partial" in warning
            for warning in payload["warnings"]
        )

    monkeypatch.setenv("GRAMPS_MCP_SEMANTIC_MAX_OBJECTS_PER_TYPE", "1")
    monkeypatch.setenv("GRAMPS_MCP_SEMANTIC_INCLUDE_PRIVATE", "true")
    async with connect(monkeypatch, tree.handler) as client:
        indexed = await client.call_tool(
            "gramps_semantic_index", {"full": True}
        )
        assert indexed.is_error is False
        assert indexed.structured_content["complete"] is False
        search = await client.call_tool(
            "gramps_semantic_search", {"query": "hastings", "mode": "lexical"}
        )
        assert search.is_error is False
        assert search.structured_content["index_complete"] is False
        assert any(
            "incomplete" in warning
            for warning in search.structured_content["warnings"]
        )


@pytest.mark.anyio
async def test_event_place_name_comes_from_profile_not_handle(
    semantic_env, monkeypatch
):
    tree = Tree()
    tree.events[0]["place"] = "pl1"
    tree.events[0]["profile"] = {"place_name": "Senlac Hill"}
    async with connect(monkeypatch, tree.handler) as client:
        indexed = await client.call_tool(
            "gramps_semantic_index", {"full": True}
        )
        assert indexed.is_error is False
        search = await client.call_tool(
            "gramps_semantic_search",
            {
                "query": "senlac",
                "mode": "lexical",
                "object_types": ["event"],
            },
        )
        assert search.is_error is False
        result = search.structured_content["results"][0]
        assert result["handle"] == "e1"
        assert "Place: Senlac Hill" in result["snippet"]
        assert "pl1" not in result["snippet"]


@pytest.mark.anyio
async def test_search_uses_one_connection_for_candidates_and_rows(
    semantic_env, monkeypatch
):
    tree = Tree()
    async with connect(monkeypatch, tree.handler) as client:
        indexed = await client.call_tool(
            "gramps_semantic_index", {"full": True}
        )
        assert indexed.is_error is False

        seen_connections: list[int] = []
        original_lexical = SemanticStore.lexical_search
        original_fetch = SemanticStore.fetch_rows

        def recording_lexical(connection, *args, **kwargs):
            seen_connections.append(id(connection))
            return original_lexical(connection, *args, **kwargs)

        def recording_fetch(connection, *args, **kwargs):
            seen_connections.append(id(connection))
            return original_fetch(connection, *args, **kwargs)

        monkeypatch.setattr(
            SemanticStore, "lexical_search", staticmethod(recording_lexical)
        )
        monkeypatch.setattr(
            SemanticStore, "fetch_rows", staticmethod(recording_fetch)
        )
        search = await client.call_tool(
            "gramps_semantic_search",
            {"query": "hastings", "mode": "lexical"},
        )
        assert search.is_error is False
        assert len(seen_connections) == 2
        assert seen_connections[0] == seen_connections[1]


@pytest.mark.anyio
async def test_same_server_different_trees_use_distinct_indexes(
    semantic_env, monkeypatch
):
    monkeypatch.delenv("GRAMPS_MCP_SEMANTIC_INDEX_PATH", raising=False)
    tree_a = IdentifiedTree("tree-a")
    tree_a.notes[0]["text"]["string"] = "alphatree unique record"
    tree_b = IdentifiedTree("tree-b")
    tree_b.notes[0]["text"]["string"] = "betatree unique record"

    async with connect(monkeypatch, tree_a.handler) as client:
        indexed_a = await client.call_tool(
            "gramps_semantic_index", {"full": True}
        )
        assert indexed_a.is_error is False
        path_a = Path(indexed_a.structured_content["index_path"])
        status_a = await client.call_tool("gramps_semantic_index_status", {})
        assert status_a.structured_content["tree_id"] == "tree-a"
        assert status_a.structured_content["identity_matches"] is True

    async with connect(monkeypatch, tree_b.handler) as client:
        indexed_b = await client.call_tool(
            "gramps_semantic_index", {"full": True}
        )
        assert indexed_b.is_error is False
        path_b = Path(indexed_b.structured_content["index_path"])
        assert path_a != path_b
        assert path_a.is_file()
        assert path_b.is_file()
        search_b = await client.call_tool(
            "gramps_semantic_search",
            {"query": "betatree", "mode": "lexical"},
        )
        assert search_b.is_error is False
        assert search_b.structured_content["tree_id"] == "tree-b"
        assert search_b.structured_content["results"][0]["handle"] == "n1"

    def offline(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        raise AssertionError("offline search must not call Gramps Web")

    monkeypatch.setenv("GRAMPS_MCP_TREE_ID", "tree-a")
    async with connect(monkeypatch, offline) as client:
        search_a = await client.call_tool(
            "gramps_semantic_search",
            {"query": "alphatree", "mode": "lexical"},
        )
        assert search_a.is_error is False
        assert search_a.structured_content["tree_id"] == "tree-a"
        assert search_a.structured_content["results"][0]["handle"] == "n1"


@pytest.mark.anyio
async def test_explicit_index_path_rejects_a_different_tree(
    semantic_env, monkeypatch
):
    tree_a = IdentifiedTree("tree-a")
    tree_b = IdentifiedTree("tree-b")
    async with connect(monkeypatch, tree_a.handler) as client:
        first = await client.call_tool("gramps_semantic_index", {"full": True})
        assert first.is_error is False

    async with connect(monkeypatch, tree_b.handler) as client:
        second = await client.call_tool(
            "gramps_semantic_index", {"full": True}
        )
        assert second.is_error is True
        assert "belongs to tree" in second.content[0].text


@pytest.mark.anyio
async def test_mid_run_failure_rolls_back_documents_and_marks_status(
    semantic_env, monkeypatch
):
    tree = Tree()
    async with connect(monkeypatch, tree.handler) as client:
        first = await client.call_tool("gramps_semantic_index", {"full": True})
        assert first.is_error is False

    original_handler = tree.handler
    failure = {"enabled": False, "people_calls": 0}

    def failing_handler(request: httpx.Request) -> httpx.Response:
        # Incremental refresh is a single listing scan, so fail on the
        # events page (after notes/sources/citations/people) to exercise a
        # mid-run rollback of already-written documents.
        if failure["enabled"] and request.url.path == "/api/events/":
            failure["people_calls"] += 1
            if failure["people_calls"] >= 1:
                raise RuntimeError("boom")
        return original_handler(request)

    tree.notes[0]["text"]["string"] = "zanzibar should roll back"
    failure["enabled"] = True
    async with connect(monkeypatch, failing_handler) as client:
        failed = await client.call_tool("gramps_semantic_index", {})
        assert failed.is_error is True
        assert "boom" in failed.content[0].text

    async with connect(monkeypatch, tree.handler) as client:
        status = await client.call_tool("gramps_semantic_index_status", {})
        assert status.is_error is False
        payload = status.structured_content
        assert payload["run_state"] == "error"
        assert payload["index_complete"] is False
        assert "boom" in payload["last_error"]

        search = await client.call_tool(
            "gramps_semantic_search",
            {"query": "zanzibar", "mode": "lexical"},
        )
        assert search.is_error is False
        assert search.structured_content["count"] == 0
        assert any(
            "did not finish successfully" in warning
            for warning in search.structured_content["warnings"]
        )


@pytest.mark.anyio
@pytest.mark.parametrize("content", [b"", b"not a sqlite database"])
async def test_empty_or_corrupt_index_requires_full_rebuild(
    semantic_env, monkeypatch, content
):
    index_path = Path(semantic_env) / "semantic.sqlite3"
    index_path.write_bytes(content)
    tree = Tree()
    async with connect(monkeypatch, tree.handler) as client:
        status = await client.call_tool("gramps_semantic_index_status", {})
        assert status.is_error is False
        assert status.structured_content["valid"] is False
        assert status.structured_content["requires_full_rebuild"] is True

        search = await client.call_tool(
            "gramps_semantic_search", {"query": "hastings", "mode": "lexical"}
        )
        assert search.is_error is True
        assert "full=true" in search.content[0].text
        assert "DatabaseError" not in search.content[0].text
        assert "file is not a database" not in search.content[0].text

        rebuilt = await client.call_tool(
            "gramps_semantic_index", {"full": True}
        )
        assert rebuilt.is_error is False
        assert rebuilt.structured_content["total_documents"] == 6


@pytest.mark.anyio
async def test_schema_version_mismatch_requires_full_rebuild(
    semantic_env, monkeypatch
):
    tree = Tree()
    async with connect(monkeypatch, tree.handler) as client:
        indexed = await client.call_tool(
            "gramps_semantic_index", {"full": True}
        )
        assert indexed.is_error is False

    index_path = Path(semantic_env) / "semantic.sqlite3"
    with sqlite3.connect(index_path) as connection:
        connection.execute(
            "UPDATE metadata SET value = '999' WHERE key = 'schema_version'"
        )

    async with connect(monkeypatch, tree.handler) as client:
        status = await client.call_tool("gramps_semantic_index_status", {})
        assert status.is_error is False
        assert status.structured_content["valid"] is False
        assert status.structured_content["requires_full_rebuild"] is True
        assert "schema version" in status.structured_content["error"]

        incremental = await client.call_tool("gramps_semantic_index", {})
        assert incremental.is_error is True
        assert "full=true" in incremental.content[0].text

        search = await client.call_tool(
            "gramps_semantic_search", {"query": "hastings", "mode": "lexical"}
        )
        assert search.is_error is True
        assert "full=true" in search.content[0].text

        rebuilt = await client.call_tool(
            "gramps_semantic_index", {"full": True}
        )
        assert rebuilt.is_error is False


@pytest.mark.anyio
async def test_read_only_index_uri_escapes_special_characters(
    semantic_env, monkeypatch
):
    index_path = Path(semantic_env) / "semantic ?#%.sqlite3"
    monkeypatch.setenv("GRAMPS_MCP_SEMANTIC_INDEX_PATH", str(index_path))
    tree = Tree()
    async with connect(monkeypatch, tree.handler) as client:
        indexed = await client.call_tool(
            "gramps_semantic_index", {"full": True}
        )
        assert indexed.is_error is False
        assert indexed.structured_content["index_path"] == str(index_path)
        search = await client.call_tool(
            "gramps_semantic_search",
            {"query": "hastings", "mode": "lexical"},
        )
        assert search.is_error is False
        assert search.structured_content["count"] >= 1
        status = await client.call_tool("gramps_semantic_index_status", {})
        assert status.structured_content["exists"] is True
        assert status.structured_content["valid"] is True


@pytest.mark.anyio
async def test_unchanged_incremental_does_not_rewrite_title_body_or_fts(
    semantic_env, monkeypatch
):
    tree = Tree()
    async with connect(monkeypatch, tree.handler) as client:
        first = await client.call_tool("gramps_semantic_index", {"full": True})
        assert first.is_error is False

    index_path = Path(semantic_env) / "semantic.sqlite3"
    with sqlite3.connect(index_path) as connection:
        before = connection.execute(
            "SELECT rowid, updated_at FROM documents ORDER BY rowid"
        ).fetchall()
        connection.execute("CREATE TABLE rewrite_probe (count INTEGER)")
        connection.execute("INSERT INTO rewrite_probe VALUES (0)")
        connection.execute(
            """
            CREATE TRIGGER rewrite_probe_trigger
            AFTER UPDATE OF title, body ON documents
            BEGIN
                UPDATE rewrite_probe SET count = count + 1;
            END
            """
        )

    async with connect(monkeypatch, tree.handler) as client:
        second = await client.call_tool("gramps_semantic_index", {})
        assert second.is_error is False
        assert second.structured_content["counts"]["unchanged"] == 6

    with sqlite3.connect(index_path) as connection:
        assert connection.execute(
            "SELECT count FROM rewrite_probe"
        ).fetchone()[0] == 0
        after = connection.execute(
            "SELECT rowid, updated_at FROM documents ORDER BY rowid"
        ).fetchall()
        assert before == after


@pytest.mark.anyio
async def test_configured_tree_id_is_verified_against_api(
    semantic_env, monkeypatch
):
    monkeypatch.setenv("GRAMPS_MCP_TREE_ID", "tree-a")
    tree_a = IdentifiedTree("tree-a")
    tree_a.notes[0]["text"]["string"] = "alphatree configured record"
    tree_b = IdentifiedTree("tree-b")

    async with connect(monkeypatch, tree_a.handler) as client:
        indexed = await client.call_tool(
            "gramps_semantic_index", {"full": True}
        )
        assert indexed.is_error is False
        assert indexed.structured_content["tree_id"] == "tree-a"
        assert indexed.structured_content["tree_identity_source"] == "api"
        assert indexed.structured_content["tree_identity_verified"] is True

    async with connect(monkeypatch, tree_b.handler) as client:
        rejected = await client.call_tool(
            "gramps_semantic_index", {"full": True}
        )
        assert rejected.is_error is True
        assert "does not match" in rejected.content[0].text
        assert "tree-b" in rejected.content[0].text

    async with connect(monkeypatch, tree_a.handler) as client:
        status = await client.call_tool("gramps_semantic_index_status", {})
        assert status.is_error is False
        assert status.structured_content["valid"] is True
        assert status.structured_content["tree_id"] == "tree-a"
        search = await client.call_tool(
            "gramps_semantic_search",
            {"query": "alphatree", "mode": "lexical"},
        )
        assert search.is_error is False
        assert search.structured_content["results"][0]["handle"] == "n1"


@pytest.mark.anyio
async def test_configured_tree_id_is_fallback_when_api_cannot_identify(
    semantic_env, monkeypatch
):
    monkeypatch.setenv("GRAMPS_MCP_TREE_ID", "tree-a")
    tree = Tree()
    async with connect(monkeypatch, tree.handler) as client:
        indexed = await client.call_tool(
            "gramps_semantic_index", {"full": True}
        )
        assert indexed.is_error is False
        assert indexed.structured_content["tree_id"] == "tree-a"
        assert indexed.structured_content["tree_identity_source"] == "config"
        assert indexed.structured_content["tree_identity_verified"] is True

        status = await client.call_tool("gramps_semantic_index_status", {})
        assert status.is_error is False
        assert status.structured_content["tree_id"] == "tree-a"
        assert status.structured_content["tree_identity_source"] == "config"
        assert status.structured_content["tree_identity_verified"] is True


@pytest.mark.anyio
async def test_unverified_fallback_identity_can_be_rebound_by_full_rebuild(
    semantic_env, monkeypatch
):
    unknown_tree = Tree()
    async with connect(monkeypatch, unknown_tree.handler) as client:
        first = await client.call_tool(
            "gramps_semantic_index", {"full": True}
        )
        assert first.is_error is False
        assert first.structured_content["tree_id"] == "default"
        assert first.structured_content["tree_identity_verified"] is False

        status = await client.call_tool("gramps_semantic_index_status", {})
        assert status.is_error is False
        assert status.structured_content["tree_identity_verified"] is False
        assert any(
            "unverified" in warning
            for warning in status.structured_content["warnings"]
        )

    identified = IdentifiedTree("tree-a")
    async with connect(monkeypatch, identified.handler) as client:
        rebound = await client.call_tool(
            "gramps_semantic_index", {"full": True}
        )
        assert rebound.is_error is False
        assert rebound.structured_content["tree_id"] == "tree-a"
        assert rebound.structured_content["tree_identity_verified"] is True

        status = await client.call_tool("gramps_semantic_index_status", {})
        assert status.is_error is False
        assert status.structured_content["valid"] is True
        assert status.structured_content["tree_id"] == "tree-a"
        assert status.structured_content["tree_identity_verified"] is True
        assert status.structured_content["tree_identity_source"] == "api"


def test_account_identity_hashes_token_only_credentials():
    first = account_identity(None, "token-a", None)
    second = account_identity(None, "token-b", None)
    assert first != second
    assert first.startswith("token:")
    assert "token-a" not in first
    assert "token-b" not in second
    assert account_identity("alice", "token-a", None) == "alice"


@pytest.mark.anyio
async def test_token_only_accounts_use_isolated_indexes(
    semantic_env, monkeypatch
):
    monkeypatch.delenv("GRAMPS_MCP_SEMANTIC_INDEX_PATH", raising=False)
    monkeypatch.delenv("GRAMPS_USERNAME", raising=False)
    monkeypatch.delenv("GRAMPS_PASSWORD", raising=False)
    monkeypatch.delenv("GRAMPS_REFRESH_TOKEN", raising=False)
    monkeypatch.setenv("GRAMPS_ACCESS_TOKEN", "token-a")
    tree = IdentifiedTree("shared-tree")

    async with connect(monkeypatch, tree.handler) as client:
        indexed_a = await client.call_tool(
            "gramps_semantic_index", {"full": True}
        )
        assert indexed_a.is_error is False
        path_a = Path(indexed_a.structured_content["index_path"])
        account_a = indexed_a.structured_content["account_id"]
        assert account_a.startswith("token:")
        assert "token-a" not in account_a

    monkeypatch.setenv("GRAMPS_ACCESS_TOKEN", "token-b")
    async with connect(monkeypatch, tree.handler) as client:
        indexed_b = await client.call_tool(
            "gramps_semantic_index", {"full": True}
        )
        assert indexed_b.is_error is False
        path_b = Path(indexed_b.structured_content["index_path"])
        account_b = indexed_b.structured_content["account_id"]
        assert path_a != path_b
        assert account_b != account_a
        assert "token-b" not in account_b

        search = await client.call_tool(
            "gramps_semantic_search",
            {"query": "hastings", "mode": "lexical"},
        )
        assert search.is_error is False
        assert search.structured_content["account_id"] == account_b

    pointer_texts = [
        path.read_text(encoding="utf-8")
        for path in (Path(semantic_env) / "data").glob(
            ".semantic-tree-*.json"
        )
    ]
    assert pointer_texts
    assert all("token-a" not in text for text in pointer_texts)
    assert all("token-b" not in text for text in pointer_texts)

    def offline(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        raise AssertionError("offline search must not call Gramps Web")

    monkeypatch.setenv("GRAMPS_ACCESS_TOKEN", "token-a")
    async with connect(monkeypatch, offline) as client:
        status = await client.call_tool("gramps_semantic_index_status", {})
        assert status.is_error is False
        assert status.structured_content["tree_id"] == "shared-tree"
        assert status.structured_content["account_id"] == account_a
        search = await client.call_tool(
            "gramps_semantic_search",
            {"query": "hastings", "mode": "lexical"},
        )
        assert search.is_error is False
        assert search.structured_content["account_id"] == account_a


@pytest.mark.anyio
@pytest.mark.parametrize(
    "column",
    [
        "gramps_id",
        "citations_json",
        "extra_json",
        "embedding_model",
        "updated_at",
    ],
)
async def test_missing_required_columns_require_full_rebuild(
    semantic_env, monkeypatch, column
):
    tree = Tree()
    async with connect(monkeypatch, tree.handler) as client:
        indexed = await client.call_tool(
            "gramps_semantic_index", {"full": True}
        )
        assert indexed.is_error is False

    index_path = Path(semantic_env) / "semantic.sqlite3"
    with sqlite3.connect(index_path) as connection:
        connection.execute(f"ALTER TABLE documents DROP COLUMN {column}")

    store = SemanticStore(index_path)
    with store.connect(write=True) as connection:
        with pytest.raises(InvalidIndexError):
            SemanticStore.initialize(connection)

    async with connect(monkeypatch, tree.handler) as client:
        status = await client.call_tool("gramps_semantic_index_status", {})
        assert status.is_error is False
        assert status.structured_content["valid"] is False
        assert status.structured_content["requires_full_rebuild"] is True
        assert "schema is incomplete" in status.structured_content["error"]

        search = await client.call_tool(
            "gramps_semantic_search", {"query": "hastings", "mode": "lexical"}
        )
        assert search.is_error is True
        assert "full=true" in search.content[0].text
        assert "KeyError" not in search.content[0].text

        incremental = await client.call_tool("gramps_semantic_index", {})
        assert incremental.is_error is True
        assert "full=true" in incremental.content[0].text

        rebuilt = await client.call_tool(
            "gramps_semantic_index", {"full": True}
        )
        assert rebuilt.is_error is False
        assert rebuilt.structured_content["total_documents"] == 6


@pytest.mark.anyio
async def test_local_index_os_errors_are_index_specific(
    semantic_env, monkeypatch
):
    tree = Tree()
    async with connect(monkeypatch, tree.handler) as client:
        indexed = await client.call_tool(
            "gramps_semantic_index", {"full": True}
        )
        assert indexed.is_error is False

    index_path = Path(semantic_env) / "semantic.sqlite3"
    original_stat = Path.stat

    def failing_stat(self, *args, **kwargs):
        if self == index_path:
            raise OSError("permission denied")
        return original_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", failing_stat)
    async with connect(monkeypatch, tree.handler) as client:
        calls = [
            ("gramps_semantic_index", {}),
            (
                "gramps_semantic_search",
                {"query": "hastings", "mode": "lexical"},
            ),
            ("gramps_semantic_index_status", {}),
        ]
        for tool_name, arguments in calls:
            result = await client.call_tool(tool_name, arguments)
            assert result.is_error is True
            message = result.content[0].text
            assert "local semantic index" in message
            assert "Could not reach Gramps Web" not in message


@pytest.mark.anyio
async def test_index_directory_os_error_is_index_specific(
    semantic_env, monkeypatch
):
    blocker = Path(semantic_env) / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")
    monkeypatch.setenv(
        "GRAMPS_MCP_SEMANTIC_INDEX_PATH", str(blocker / "index.sqlite3")
    )
    monkeypatch.setenv("GRAMPS_MCP_TREE_ID", "tree-a")
    tree = Tree()
    async with connect(monkeypatch, tree.handler) as client:
        result = await client.call_tool(
            "gramps_semantic_index", {"full": True}
        )
        assert result.is_error is True
        message = result.content[0].text
        assert "local semantic index" in message
        assert "directory" in message
        assert "Could not reach Gramps Web" not in message


@pytest.mark.anyio
async def test_legacy_empty_account_requires_full_rebind_for_token_auth(
    semantic_env, monkeypatch
):
    monkeypatch.delenv("GRAMPS_USERNAME", raising=False)
    monkeypatch.delenv("GRAMPS_PASSWORD", raising=False)
    monkeypatch.delenv("GRAMPS_REFRESH_TOKEN", raising=False)
    monkeypatch.setenv("GRAMPS_ACCESS_TOKEN", "token-a")
    tree = IdentifiedTree("shared-tree")

    async with connect(monkeypatch, tree.handler) as client:
        indexed = await client.call_tool(
            "gramps_semantic_index", {"full": True}
        )
        assert indexed.is_error is False
        account_a = indexed.structured_content["account_id"]
        assert account_a.startswith("token:")

    index_path = Path(semantic_env) / "semantic.sqlite3"
    with sqlite3.connect(index_path) as connection:
        connection.execute(
            "UPDATE metadata SET value = '' WHERE key = 'account_id'"
        )

    async with connect(monkeypatch, tree.handler) as client:
        search = await client.call_tool(
            "gramps_semantic_search",
            {"query": "hastings", "mode": "lexical"},
        )
        assert search.is_error is True
        assert "full=true" in search.content[0].text
        assert "account" in search.content[0].text

        status = await client.call_tool("gramps_semantic_index_status", {})
        assert status.is_error is False
        status_payload = status.structured_content
        assert status_payload["valid"] is False
        assert status_payload["identity_matches"] is False
        assert status_payload["requires_full_rebuild"] is True
        assert "full=true" in status_payload["error"]

        incremental = await client.call_tool("gramps_semantic_index", {})
        assert incremental.is_error is True
        assert "full=true" in incremental.content[0].text

    monkeypatch.setenv("GRAMPS_ACCESS_TOKEN", "token-b")
    async with connect(monkeypatch, tree.handler) as client:
        rebound = await client.call_tool(
            "gramps_semantic_index", {"full": True}
        )
        assert rebound.is_error is False
        account_b = rebound.structured_content["account_id"]
        assert account_b.startswith("token:")
        assert account_b != account_a

        status = await client.call_tool("gramps_semantic_index_status", {})
        assert status.is_error is False
        assert status.structured_content["valid"] is True
        assert status.structured_content["account_id"] == account_b
        assert (
            status.structured_content["account_identity_verified"] is True
        )

        search = await client.call_tool(
            "gramps_semantic_search",
            {"query": "hastings", "mode": "lexical"},
        )
        assert search.is_error is False
        assert search.structured_content["account_id"] == account_b
        assert search.structured_content["account_identity_verified"] is True

    monkeypatch.setenv("GRAMPS_ACCESS_TOKEN", "token-a")
    async with connect(monkeypatch, tree.handler) as client:
        rejected = await client.call_tool(
            "gramps_semantic_search",
            {"query": "hastings", "mode": "lexical"},
        )
        assert rejected.is_error is True
        assert "different Gramps account" in rejected.content[0].text
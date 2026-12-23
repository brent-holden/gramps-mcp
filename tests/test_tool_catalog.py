from __future__ import annotations

import json

import anyio
import httpx
import pytest
from mcp import Client

import gramps_mcp.server as server_module
import gramps_mcp.tool_catalog as tool_catalog
from gramps_mcp.client import GrampsClient
from gramps_mcp.server import build_server
from gramps_mcp.tool_catalog import (
    build_catalog,
    describe_catalog_tool,
    example_for,
    load_manifest,
    search_catalog,
)
from gramps_mcp.toolsets import (
    DISCOVERY_TOOL_NAMES,
    ESSENTIAL_TOOL_NAMES,
    LOCAL_WRITE_TOOL_NAMES,
)


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _all_tools():
    return anyio.run(
        build_server(
            enable_writes=True,
            enable_admin=True,
            toolsets=frozenset({"all"}),
        ).list_tools
    )


def _generic_catalog():
    return build_catalog(
        toolsets=frozenset({"essential"}),
        writes_enabled=False,
        admin_enabled=False,
        extra_write_names=frozenset(),
    )


def test_manifest_matches_live_all_tools_surface():
    manifest = load_manifest()
    assert manifest is not None
    live = {tool.name for tool in _all_tools()}
    assert set(manifest["tools"]) == live
    assert len(live) == 192


def test_manifest_entries_have_required_metadata():
    manifest = load_manifest()
    assert manifest is not None
    for name, entry in manifest["tools"].items():
        assert entry["title"], name
        assert entry["description"], name
        assert entry["primary_category"], name
        assert entry["categories"], name
        assert entry["safety"] in {"read_only", "local_write", "write", "admin"}
        assert entry["input_schema"]["type"] == "object"
        assert entry["example"]["arguments"] is not None
        json.dumps(entry["example"])


def test_manifest_entries_have_content_hashes():
    manifest = load_manifest()
    assert manifest is not None
    for name, entry in manifest["tools"].items():
        assert entry["schema_hash"].startswith("sha256:"), name
        assert entry["description_hash"].startswith("sha256:"), name
        assert entry["schema_hash"] == tool_catalog.schema_content_hash(
            entry["input_schema"]
        ), name
        assert entry[
            "description_hash"
        ] == tool_catalog.description_content_hash(entry["description"]), name


def test_manifest_staleness_detects_schema_and_description_drift():
    manifest = load_manifest()
    assert manifest is not None
    live = [
        {
            "name": name,
            "description": entry["description"],
            "input_schema": entry["input_schema"],
        }
        for name, entry in manifest["tools"].items()
    ]
    clean = tool_catalog.manifest_staleness(manifest, live)
    assert clean["stale"] is False
    assert clean["changed"] == []
    assert clean["missing_hashes"] == []

    catalog = tool_catalog.build_catalog(
        toolsets=frozenset({"essential"}),
        writes_enabled=False,
        admin_enabled=False,
    )
    from_catalog = tool_catalog.catalog_staleness(catalog, live)
    assert from_catalog["stale"] is False

    live[0]["description"] += " changed"
    changed = tool_catalog.manifest_staleness(manifest, live)
    assert changed["stale"] is True
    assert live[0]["name"] in changed["changed"]

    added = tool_catalog.manifest_staleness(
        manifest,
        [
            *live,
            {
                "name": "gramps_new_tool",
                "description": "new",
                "input_schema": {},
            },
        ],
    )
    assert added["stale"] is True
    assert "gramps_new_tool" in added["added"]


def test_category_all_disables_filtering_and_unknown_message_is_clear():
    catalog = _generic_catalog()
    unfiltered = search_catalog(catalog, "person", limit=25)
    all_categories = search_catalog(catalog, "person", category="all", limit=25)
    assert all_categories["category"] == "all"
    assert all_categories["results"] == unfiltered["results"]

    unknown = search_catalog(catalog, "person", category="unknown")
    assert unknown["error"] == "unknown_category"
    assert "essential" in unknown["message"]
    assert "monitor" in unknown["message"]
    assert "Use 'all' to disable category filtering." in unknown["message"]


def test_every_example_includes_required_schema_keys():
    manifest = load_manifest()
    assert manifest is not None
    for name, entry in manifest["tools"].items():
        required = set(entry["input_schema"].get("required", []))
        arguments = entry["example"]["arguments"]
        assert required <= set(arguments), (
            f"{name}: missing required example keys {required - set(arguments)}"
        )
        json.dumps(arguments)


def test_essential_tools_have_curated_guidance_and_examples():
    for name in ESSENTIAL_TOOL_NAMES:
        guidance = tool_catalog.TOOL_GUIDANCE[name]
        assert guidance.use_when
        assert guidance.examples
        assert guidance.examples[0].arguments is not None


def test_essential_surface_is_exact_and_read_only():
    tools = anyio.run(build_server(enable_writes=False).list_tools)
    assert {tool.name for tool in tools} == (
        ESSENTIAL_TOOL_NAMES | DISCOVERY_TOOL_NAMES
    )
    assert len(tools) == 24
    for tool in tools:
        assert tool.annotations is not None
        assert tool.annotations.read_only_hint is True
        assert tool.name not in LOCAL_WRITE_TOOL_NAMES


@pytest.mark.parametrize(
    "toolsets",
    [
        None,
        frozenset({"all"}),
        frozenset({"essential"}),
        frozenset({"core"}),
        frozenset({"research"}),
        frozenset({"media"}),
        frozenset({"writes"}),
        frozenset({"review"}),
        frozenset({"monitor"}),
        frozenset({"admin"}),
    ],
)
@pytest.mark.parametrize(
    ("writes", "admin"),
    [(False, False), (True, False), (True, True)],
)
def test_discovery_tools_are_always_registered(toolsets, writes, admin):
    tools = anyio.run(
        build_server(
            enable_writes=writes,
            enable_admin=admin,
            toolsets=toolsets,
        ).list_tools
    )
    assert DISCOVERY_TOOL_NAMES <= {tool.name for tool in tools}


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("duplicate people", "gramps_find_duplicate_people"),
        ("export GEDCOM", "gramps_export_tree"),
        ("add a source", "gramps_create_source"),
        ("monitor changes", "gramps_poll_changes"),
    ],
)
def test_intent_searches_return_expected_leader(query, expected):
    result = search_catalog(_generic_catalog(), query, limit=5)
    assert result["results"][0]["name"] == expected


def test_disabled_results_include_specific_enable_hints():
    catalog = _generic_catalog()
    read = describe_catalog_tool(catalog, "gramps_get_relationship_paths")
    assert read["found"] is True
    assert read["enabled"] is False
    assert read["safety"] == "read_only"
    assert "research" in read["enable_hint"]
    assert "GRAMPS_MCP_TOOLSETS" in read["enable_hint"]

    local = describe_catalog_tool(catalog, "gramps_propose_create")
    assert local["safety"] == "local_write"
    assert "review" in local["enable_hint"]
    assert "local state" in local["enable_hint"]

    write = describe_catalog_tool(catalog, "gramps_create_person")
    assert write["safety"] == "write"
    assert "GRAMPS_MCP_ENABLE_WRITES=true" in write["enable_hint"]
    assert "writes" in write["enable_hint"]

    admin = describe_catalog_tool(catalog, "gramps_import_file")
    assert admin["safety"] == "admin"
    assert "GRAMPS_MCP_ENABLE_ADMIN=true" in admin["enable_hint"]
    assert "admin" in admin["enable_hint"]

    read_admin = describe_catalog_tool(catalog, "gramps_list_backups")
    assert read_admin["safety"] == "read_only"
    assert "does not require GRAMPS_MCP_ENABLE_ADMIN" in read_admin[
        "enable_hint"
    ]


def test_describe_tool_works_for_disabled_and_unknown_names():
    catalog = _generic_catalog()
    described = describe_catalog_tool(catalog, "gramps_create_person")
    assert described["found"] is True
    assert described["enabled"] is False
    assert described["parameters"]
    assert described["example"]["arguments"]
    assert "data" in {row["name"] for row in described["parameters"]}

    unknown = describe_catalog_tool(catalog, "gramps_create_persn")
    assert unknown["found"] is False
    assert "gramps_create_person" in unknown["suggestions"]


def test_example_for_derives_required_placeholders():
    manifest = load_manifest()
    assert manifest is not None
    for name, entry in manifest["tools"].items():
        derived = example_for(name, entry["input_schema"])
        required = set(entry["input_schema"].get("required", []))
        assert required <= set(derived.arguments), name
        json.dumps(derived.arguments)


def test_missing_manifest_degrades_gracefully(monkeypatch):
    monkeypatch.setattr(tool_catalog, "load_manifest", lambda: None)
    catalog = build_catalog(
        toolsets=frozenset({"essential"}),
        writes_enabled=False,
        admin_enabled=False,
    )
    assert catalog.available is False
    assert "unavailable" in (catalog.error or "")
    found = search_catalog(catalog, "duplicate people")
    assert found["error"] == "catalog_unavailable"
    assert found["results"] == []
    described = describe_catalog_tool(catalog, "gramps_search")
    assert described["found"] is False
    assert described["error"] == "catalog_unavailable"


@pytest.mark.anyio
async def test_missing_manifest_server_still_serves_discovery_and_capabilities(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(tool_catalog, "load_manifest", lambda: None)
    monkeypatch.setenv("GRAMPS_MCP_CONFIG", str(tmp_path / "missing.env"))
    monkeypatch.setenv("GRAMPS_API_URL", "http://gramps.test")
    monkeypatch.setenv("GRAMPS_USERNAME", "tester")
    monkeypatch.setenv("GRAMPS_PASSWORD", "secret")
    async with Client(build_server(enable_writes=False)) as client:
        tools = await client.list_tools()
        assert DISCOVERY_TOOL_NAMES <= {tool.name for tool in tools.tools}
        found = await client.call_tool(
            "gramps_find_tools", {"query": "duplicate people"}
        )
        assert found.is_error is False
        assert found.structured_content["error"] == "catalog_unavailable"
        capabilities = await client.call_tool(
            "gramps_get_capabilities", {}
        )
        assert capabilities.is_error is False
        assert capabilities.structured_content["catalog_available"] is False
        assert capabilities.structured_content["catalog_error"]


@pytest.mark.anyio
async def test_discovery_tools_make_no_http_requests(monkeypatch, tmp_path):
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(500, json={"error": "unexpected"})

    real_client = GrampsClient

    def factory(settings):
        return real_client(settings, transport=httpx.MockTransport(handler))

    monkeypatch.setattr(server_module, "GrampsClient", factory)
    monkeypatch.setenv("GRAMPS_MCP_CONFIG", str(tmp_path / "missing.env"))
    monkeypatch.setenv("GRAMPS_API_URL", "http://gramps.test")
    monkeypatch.setenv("GRAMPS_USERNAME", "tester")
    monkeypatch.setenv("GRAMPS_PASSWORD", "secret")

    async with Client(build_server(enable_writes=False)) as client:
        found = await client.call_tool(
            "gramps_find_tools", {"query": "duplicate people"}
        )
        assert found.is_error is False
        assert found.structured_content["results"]
        described = await client.call_tool(
            "gramps_describe_tool", {"name": "gramps_create_person"}
        )
        assert described.is_error is False
        assert described.structured_content["found"] is True
    assert calls == []
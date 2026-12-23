from __future__ import annotations

import anyio
import pytest
from mcp import Client

from gramps_mcp.client_profiles import (
    CLIENT_PROFILES,
    DOCUMENTED_COUNTS,
    get_client_profile,
    profile_matrix,
    resolve_tool_selection,
)
from gramps_mcp.server import build_server
from gramps_mcp.toolsets import DISCOVERY_TOOL_NAMES, ESSENTIAL_TOOL_NAMES


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def credentials(monkeypatch, tmp_path):
    monkeypatch.setenv("GRAMPS_MCP_CONFIG", str(tmp_path / "missing.env"))
    monkeypatch.setenv("GRAMPS_API_URL", "http://gramps.test")
    monkeypatch.setenv("GRAMPS_USERNAME", "tester")
    monkeypatch.setenv("GRAMPS_PASSWORD", "secret")


def _names(server):
    return {tool.name for tool in anyio.run(server.list_tools)}


def test_resolution_precedence_explicit_argument_wins():
    selection = resolve_tool_selection(
        toolsets=frozenset({"core"}),
        client_profile="hermes",
        env={
            "GRAMPS_MCP_TOOLSETS": "research",
            "GRAMPS_MCP_CLIENT_PROFILE": "legacy",
            "CLAUDECODE": "1",
        },
    )
    assert selection.source == "argument"
    assert selection.toolsets == frozenset({"core"})
    assert selection.client_profile is None


def test_resolution_precedence_environment_toolsets_win_over_profiles():
    selection = resolve_tool_selection(
        client_profile="hermes",
        env={
            "GRAMPS_MCP_TOOLSETS": "research",
            "GRAMPS_MCP_CLIENT_PROFILE": "legacy",
        },
    )
    assert selection.source == "environment"
    assert selection.toolsets == frozenset({"research"})
    assert selection.client_profile is None


def test_empty_environment_toolsets_means_unset():
    selection = resolve_tool_selection(
        env={
            "GRAMPS_MCP_TOOLSETS": "   ",
            "GRAMPS_MCP_CLIENT_PROFILE": "hermes",
        }
    )
    assert selection.source == "client_profile_environment"
    assert selection.client_profile is not None
    assert selection.client_profile.name == "hermes"
    assert selection.toolsets == frozenset(
        {"essential", "research", "monitor"}
    )


def test_client_profile_argument_beats_environment_profile():
    selection = resolve_tool_selection(
        client_profile="claude-code",
        env={"GRAMPS_MCP_CLIENT_PROFILE": "legacy"},
    )
    assert selection.source == "client_profile_argument"
    assert selection.client_profile is not None
    assert selection.client_profile.name == "claude-code"


def test_claudecode_auto_detection_and_generic_default():
    auto = resolve_tool_selection(env={"CLAUDECODE": "1"})
    assert auto.source == "auto_claude_code"
    assert auto.client_profile is not None
    assert auto.client_profile.name == "claude-code"

    default = resolve_tool_selection(env={})
    assert default.source == "default"
    assert default.client_profile is not None
    assert default.client_profile.name == "generic"
    assert default.toolsets == frozenset({"essential"})


def test_invalid_profile_error_lists_available_profiles():
    with pytest.raises(ValueError) as excinfo:
        get_client_profile("does-not-exist")
    message = str(excinfo.value)
    assert "does-not-exist" in message
    for name in CLIENT_PROFILES:
        assert name in message


def test_profile_derived_write_and_admin_expansion():
    writes = resolve_tool_selection(
        client_profile="generic", writes_enabled=True, admin_enabled=False
    )
    assert writes.toolsets == frozenset({"essential", "writes"})
    assert writes.writes_expanded is True
    assert writes.admin_expanded is False

    admin = resolve_tool_selection(
        client_profile="generic", writes_enabled=True, admin_enabled=True
    )
    assert admin.toolsets == frozenset({"essential", "writes", "admin"})
    assert admin.admin_expanded is True

    # Admin alone does not add the admin category because the write gate is
    # also required for administrative writes.
    admin_without_writes = resolve_tool_selection(
        client_profile="generic", writes_enabled=False, admin_enabled=True
    )
    assert admin_without_writes.toolsets == frozenset({"essential"})


@pytest.mark.parametrize(
    ("profile", "expected"),
    [
        ("generic", 24),
        ("claude-desktop", 24),
        ("claude-code", 73),
        ("hermes", 84),
        ("legacy", 129),
    ],
)
def test_profile_read_only_surfaces(profile, expected):
    names = _names(build_server(enable_writes=False, client_profile=profile))
    assert len(names) == expected
    assert DISCOVERY_TOOL_NAMES <= names
    if profile in {"generic", "claude-desktop"}:
        assert names == ESSENTIAL_TOOL_NAMES | DISCOVERY_TOOL_NAMES


@pytest.mark.parametrize(
    ("profile", "writes_expected", "admin_expected"),
    [
        ("generic", 75, 93),
        ("claude-desktop", 75, 93),
        ("claude-code", 124, 142),
        ("hermes", 135, 153),
        ("legacy", 177, 192),
    ],
)
def test_profile_write_and_admin_surfaces(
    profile, writes_expected, admin_expected
):
    writes = _names(
        build_server(
            enable_writes=True, enable_admin=False, client_profile=profile
        )
    )
    assert len(writes) == writes_expected
    admin = _names(
        build_server(
            enable_writes=True, enable_admin=True, client_profile=profile
        )
    )
    assert len(admin) == admin_expected


def test_explicit_toolsets_do_not_auto_expand_for_writes():
    names = _names(
        build_server(
            enable_writes=True,
            enable_admin=True,
            toolsets=frozenset({"essential"}),
        )
    )
    assert names == ESSENTIAL_TOOL_NAMES | DISCOVERY_TOOL_NAMES


def test_explicit_environment_toolsets_do_not_auto_expand(monkeypatch):
    monkeypatch.setenv("GRAMPS_MCP_TOOLSETS", "core")
    monkeypatch.setenv("GRAMPS_MCP_ENABLE_WRITES", "true")
    monkeypatch.setenv("GRAMPS_MCP_ENABLE_ADMIN", "true")
    names = _names(build_server(enable_writes=True, enable_admin=True))
    assert "gramps_search" in names
    assert "gramps_create_person" not in names
    assert "gramps_get_ancestors" not in names
    assert DISCOVERY_TOOL_NAMES <= names


def test_empty_environment_toolsets_uses_profile(monkeypatch):
    monkeypatch.setenv("GRAMPS_MCP_TOOLSETS", "")
    monkeypatch.setenv("GRAMPS_MCP_CLIENT_PROFILE", "hermes")
    names = _names(build_server(enable_writes=False))
    assert len(names) == 84


def test_claudecode_environment_selects_claude_code(monkeypatch):
    monkeypatch.delenv("GRAMPS_MCP_TOOLSETS", raising=False)
    monkeypatch.delenv("GRAMPS_MCP_CLIENT_PROFILE", raising=False)
    monkeypatch.setenv("CLAUDECODE", "1")
    names = _names(build_server(enable_writes=False))
    assert len(names) == 73


def test_profile_matrix_matches_documented_counts():
    matrix = {item["name"]: item for item in profile_matrix()}
    for name, expected in DOCUMENTED_COUNTS.items():
        assert matrix[name]["counts"] == expected


@pytest.mark.anyio
@pytest.mark.parametrize(
    "profile",
    ["generic", "claude-desktop", "claude-code", "hermes", "legacy"],
)
async def test_mcp_client_mode_per_profile(profile, credentials):
    server = build_server(enable_writes=False, client_profile=profile)
    instructions = server.instructions or ""
    assert profile in instructions
    assert "gramps_find_tools" in instructions
    assert "gramps_describe_tool" in instructions
    assert "gramps://tool-guide" in instructions

    async with Client(server) as client:
        tools = await client.list_tools()
        assert DISCOVERY_TOOL_NAMES <= {tool.name for tool in tools.tools}
        found = await client.call_tool(
            "gramps_find_tools", {"query": "duplicate people", "limit": 3}
        )
        assert found.is_error is False
        top = found.structured_content["results"][0]
        assert top["name"] == "gramps_find_duplicate_people"
        if profile in {"generic", "claude-desktop"}:
            assert top["enabled"] is False
            assert "enable_hint" in top
        else:
            assert top["enabled"] is True

        described = await client.call_tool(
            "gramps_describe_tool", {"name": "gramps_create_person"}
        )
        assert described.is_error is False
        assert described.structured_content["found"] is True
        assert described.structured_content["enabled"] is False

        capabilities = await client.call_tool("gramps_get_capabilities", {})
        assert capabilities.is_error is False
        payload = capabilities.structured_content
        assert payload["client_profile"] == profile
        assert payload["toolset_source"] == "client_profile_argument"
        assert payload["tool_counts"]["enabled"] == len(tools.tools)
        assert payload["discovery"]["always_enabled"] is True
        assert payload["catalog_available"] is True
        assert payload["catalog_stale"] is False
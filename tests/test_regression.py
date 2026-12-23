from __future__ import annotations

from pathlib import Path

import anyio

from gramps_mcp.server import build_server
from gramps_mcp.toolsets import DISCOVERY_TOOL_NAMES, ESSENTIAL_TOOL_NAMES

FIXTURES = Path(__file__).parent / "fixtures"


def _tool_names(
    *,
    writes: bool,
    admin: bool,
    toolsets: frozenset[str] = frozenset({"all"}),
) -> set[str]:
    return {
        tool.name
        for tool in anyio.run(
            build_server(
                enable_writes=writes,
                enable_admin=admin,
                toolsets=toolsets,
            ).list_tools
        )
    }


def test_default_surface_is_essential_and_read_only():
    tools = anyio.run(build_server(enable_writes=False).list_tools)
    assert len(tools) == 24
    assert {tool.name for tool in tools} == (
        ESSENTIAL_TOOL_NAMES | DISCOVERY_TOOL_NAMES
    )
    assert all(
        tool.annotations and tool.annotations.read_only_hint for tool in tools
    )


def test_read_tool_surface_is_stable():
    expected = set((FIXTURES / "read_tools.txt").read_text().splitlines())
    assert _tool_names(writes=False, admin=False) == expected


def test_write_tool_surface_is_stable():
    read = set((FIXTURES / "read_tools.txt").read_text().splitlines())
    expected = set((FIXTURES / "write_tools.txt").read_text().splitlines())
    assert _tool_names(writes=True, admin=True) - read == expected


def test_admin_tools_are_a_subset_of_writes():
    read = set((FIXTURES / "read_tools.txt").read_text().splitlines())
    writes_only = _tool_names(writes=True, admin=False) - read
    with_admin = _tool_names(writes=True, admin=True) - read
    assert writes_only < with_admin
    assert "gramps_import_file" in with_admin
    assert "gramps_import_file" not in writes_only
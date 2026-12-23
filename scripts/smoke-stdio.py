#!/usr/bin/env python3
"""Smoke-test an installed Gramps MCP server over stdio.

Launches the given server command through the MCP stdio client, initializes a
session, lists tools, and compares the exposed surface with the checked-in
regression fixtures for read-only, write, and write+admin modes.

Examples:

    python scripts/smoke-stdio.py --expect read -- /tmp/venv/bin/gramps-mcp
    python scripts/smoke-stdio.py --expect admin \
        --env GRAMPS_MCP_ENABLE_WRITES=true \
        --env GRAMPS_MCP_ENABLE_ADMIN=true \
        -- /tmp/venv/bin/gramps-mcp
    python scripts/smoke-stdio.py --expect read -- \
        uv run --directory /tmp/mcpb-smoke gramps-mcp
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures"


def fixture_names(name: str) -> set[str]:
    return set((FIXTURES / name).read_text(encoding="utf-8").splitlines())


def expected_surfaces() -> dict[str, set[str]]:
    """Derive expected surfaces from the regression fixtures.

    ``write_tools.txt`` is the set added when writes and admin are both
    enabled. Admin-only tools are removed for write-only mode; the three
    admin-named read tools (list/download backups, get tree config) remain.
    """

    read = fixture_names("read_tools.txt")
    admin_extra = fixture_names("write_tools.txt")
    from gramps_mcp.toolsets import ADMIN_TOOL_NAMES

    admin_only = set(ADMIN_TOOL_NAMES) & admin_extra
    return {
        "read": read,
        "write": (read | admin_extra) - admin_only,
        "admin": read | admin_extra,
    }


def clean_environment(extra: list[str]) -> dict[str, str]:
    """Keep host Gramps configuration from changing the tool surface."""

    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("GRAMPS_MCP_")
        and key
        not in {
            "GRAMPS_API_URL",
            "GRAMPS_USERNAME",
            "GRAMPS_PASSWORD",
            "GRAMPS_ACCESS_TOKEN",
        }
    }
    scratch = Path(os.environ.get("RUNNER_TEMP", "/tmp"))
    env["GRAMPS_MCP_PROFILES_FILE"] = str(
        scratch / "gramps-smoke-no-profiles.json"
    )
    env["GRAMPS_MCP_CONFIG"] = str(scratch / "gramps-smoke-no-config.env")
    env["GRAMPS_MCP_CACHE_TTL"] = "0"
    env["GRAMPS_MCP_MONITOR_POLL_INTERVAL"] = "0"
    # Server startup validates credentials even though listing tools never
    # calls Gramps. Use an unreachable local URL and dummy credentials.
    env.setdefault("GRAMPS_API_URL", "http://127.0.0.1:59999")
    env.setdefault("GRAMPS_USERNAME", "smoke")
    env.setdefault("GRAMPS_PASSWORD", "smoke")
    # The fixtures describe the full catalog, not the small default
    # "essential" client profile.
    env["GRAMPS_MCP_TOOLSETS"] = "all"
    for item in extra:
        key, separator, value = item.partition("=")
        if not separator or not key:
            raise SystemExit(f"--env must be KEY=VALUE, got {item!r}")
        env[key] = value
    return env


async def list_tools(command: list[str], env: dict[str, str], timeout: float):
    parameters = StdioServerParameters(
        command=command[0], args=command[1:], env=env
    )
    with anyio.fail_after(timeout):
        async with stdio_client(parameters) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                initialized = await session.initialize()
                result = await session.list_tools()
                return initialized, result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--expect",
        choices=("read", "write", "admin"),
        default="read",
        help="expected tool surface (default: read)",
    )
    parser.add_argument(
        "--env",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="extra environment for the server (repeatable)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=180.0,
        help="seconds to wait for initialize/list_tools (default: 180)",
    )
    parser.add_argument(
        "command",
        nargs=argparse.REMAINDER,
        help="server command, usually after '--'",
    )
    args = parser.parse_args()

    command = list(args.command)
    if command and command[0] == "--":
        command.pop(0)
    if not command:
        parser.error("a server command is required after '--'")

    env = clean_environment(args.env)
    initialized, result = anyio.run(list_tools, command, env, args.timeout)
    names = {tool.name for tool in result.tools}

    surfaces = expected_surfaces()
    expected = surfaces[args.expect]
    problems: list[str] = []

    if len(names) != len(expected):
        problems.append(f"expected {len(expected)} tools, got {len(names)}")
    if names != expected:
        problems.append(f"missing tools: {sorted(expected - names)}")
        problems.append(f"unexpected tools: {sorted(names - expected)}")
    if args.expect == "write" and "gramps_import_file" in names:
        problems.append("admin-only gramps_import_file exposed in write mode")

    server_info = getattr(initialized, "server_info", None) or getattr(
        initialized, "serverInfo", None
    )
    label = getattr(server_info, "name", "unknown")
    version = getattr(server_info, "version", "unknown")
    if problems:
        print(
            f"stdio smoke failed for {label} {version} "
            f"({args.expect} mode):",
            file=sys.stderr,
        )
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        return 1
    print(
        f"stdio smoke passed: {label} {version} exposes "
        f"{len(names)} tools ({args.expect} mode)."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
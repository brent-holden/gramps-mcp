#!/usr/bin/env python3
"""Initialize an MCP server over stdio or HTTP and call a safe tool."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

import httpx2
from mcp import Client
from mcp.client.sse import sse_client
from mcp.client.stdio import StdioServerParameters
from mcp.client.streamable_http import streamable_http_client

REPO_ROOT = Path(__file__).resolve().parents[1]


async def run(args: argparse.Namespace) -> dict[str, object]:
    if args.transport == "stdio":
        env = dict(os.environ)
        pythonpath = str(REPO_ROOT / "src")
        if env.get("PYTHONPATH"):
            pythonpath += os.pathsep + env["PYTHONPATH"]
        env["PYTHONPATH"] = pythonpath
        if args.api_url:
            env["GRAMPS_API_URL"] = args.api_url
        if args.token:
            env["GRAMPS_MCP_HTTP_TOKEN"] = args.token
        # The server requires credentials at startup even for local-only
        # tools such as gramps_get_capabilities; no API call is made here.
        env.setdefault("GRAMPS_USERNAME", "smoke")
        env.setdefault("GRAMPS_PASSWORD", "smoke")
        server = StdioServerParameters(
            command=sys.executable,
            args=["-m", "gramps_mcp.server", "stdio"],
            env=env,
            cwd=str(REPO_ROOT),
        )
        client_context = Client(server, mode="legacy")
    elif args.transport == "streamable-http":
        if not args.url:
            raise SystemExit("--url is required for streamable-http")
        http_client = (
            httpx2.AsyncClient(
                headers={"Authorization": f"Bearer {args.token}"}
            )
            if args.token
            else None
        )
        client_context = Client(
            streamable_http_client(args.url, http_client=http_client),
            mode="legacy",
        )
    else:
        if not args.url:
            raise SystemExit("--url is required for sse")
        headers = (
            {"Authorization": f"Bearer {args.token}"} if args.token else None
        )
        client_context = Client(
            sse_client(args.url, headers=headers), mode="legacy"
        )

    async with client_context as client:
        tools = await client.list_tools()
        result = await client.call_tool("gramps_get_capabilities", {})
        return {
            "protocol_version": client.protocol_version,
            "server_info": client.server_info.model_dump()
            if client.server_info
            else None,
            "tool_count": len(tools.tools),
            "capabilities": result.structured_content,
            "is_error": result.is_error,
        }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--transport",
        choices=["stdio", "streamable-http", "sse"],
        default="stdio",
    )
    parser.add_argument("--url", help="HTTP/SSE endpoint URL")
    parser.add_argument("--api-url", help="Gramps Web API base URL for stdio")
    parser.add_argument("--token", help="HTTP bearer token for the MCP server")
    args = parser.parse_args()
    payload = asyncio.run(run(args))
    print(json.dumps(payload, indent=2, sort_keys=True))
    return 1 if payload.get("is_error") else 0


if __name__ == "__main__":
    raise SystemExit(main())
"""Helpers for MCP transport/protocol compatibility tests."""

from __future__ import annotations

import asyncio
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

import uvicorn
from mcp import Client
from mcp.client.stdio import StdioServerParameters

REPO_ROOT = Path(__file__).resolve().parents[2]


@asynccontextmanager
async def serve_app(app) -> AsyncIterator[int]:
    """Run a Starlette app on an ephemeral localhost port."""

    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=0,
        log_level="critical",
        access_log=False,
        # Keep the socket peer authoritative; abuse controls parse
        # X-Forwarded-For only through GRAMPS_MCP_TRUSTED_PROXIES.
        proxy_headers=False,
    )
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    try:
        while not server.started:
            if task.done():
                await task
            await asyncio.sleep(0.005)
        sockets = server.servers[0].sockets
        yield sockets[0].getsockname()[1]
    finally:
        server.should_exit = True
        await task


def stdio_parameters(extra_env: dict[str, str] | None = None) -> StdioServerParameters:
    env = dict(os.environ)
    pythonpath = str(REPO_ROOT / "src")
    if env.get("PYTHONPATH"):
        pythonpath = pythonpath + os.pathsep + env["PYTHONPATH"]
    env["PYTHONPATH"] = pythonpath
    if extra_env:
        env.update(extra_env)
    return StdioServerParameters(
        command=sys.executable,
        args=["-m", "gramps_mcp.server", "stdio"],
        env=env,
        cwd=str(REPO_ROOT),
    )


async def probe_client(client: Client) -> dict[str, Any]:
    """Collect a transport-independent view of server behavior."""

    tools_result = await client.list_tools()
    tools = [
        {
            "name": tool.name,
            "input_schema": tool.input_schema,
            "annotations": tool.annotations.model_dump(exclude_none=True)
            if tool.annotations is not None
            else None,
        }
        for tool in tools_result.tools
    ]
    resources_result = await client.list_resources()
    resources = sorted(
        (
            str(resource.uri),
            resource.name,
            resource.mime_type,
        )
        for resource in resources_result.resources
    )
    templates_result = await client.list_resource_templates()
    templates = sorted(
        (
            template.uri_template,
            template.name,
            template.mime_type,
        )
        for template in templates_result.resource_templates
    )
    capabilities = await client.call_tool("gramps_get_capabilities", {})
    assert capabilities.is_error is False
    capability_payload = capabilities.structured_content or {}
    capability_summary = {
        key: capability_payload.get(key)
        for key in (
            "server_version",
            "writes_enabled",
            "admin_enabled",
            "toolsets",
            "base_toolsets",
            "tool_counts",
            "http_auth",
            "api_compatibility",
        )
    }
    page1 = await client.call_tool(
        "gramps_list", {"object_type": "person", "pagesize": 1, "page": 1}
    )
    page2 = await client.call_tool(
        "gramps_list", {"object_type": "person", "pagesize": 1, "page": 2}
    )
    assert page1.is_error is False
    assert page2.is_error is False
    invalid = await client.call_tool(
        "gramps_get", {"object_type": "person", "handle": "../../etc/passwd"}
    )
    invalid_args = await client.call_tool(
        "gramps_get_person_timeline", {"handle": "p1", "ancestors": 0}
    )
    unknown = await client.call_tool("no_such_tool", {})
    resource = await client.read_resource("gramps://query-language")
    resource_text = ""
    if resource.contents:
        resource_text = getattr(resource.contents[0], "text", "") or ""

    def content_text(result) -> str:
        if not result.content:
            return ""
        return getattr(result.content[0], "text", "") or ""

    return {
        "tools": tools,
        "server_info": client.server_info.model_dump() if client.server_info else None,
        "protocol_version": client.protocol_version,
        "capabilities": client.server_capabilities.model_dump(),
        "resources": resources,
        "resource_templates": templates,
        "capability_summary": capability_summary,
        "page1": page1.structured_content,
        "page2": page2.structured_content,
        "invalid_error": invalid.is_error,
        "invalid_text": content_text(invalid),
        "invalid_args_error": invalid_args.is_error,
        "invalid_args_text": content_text(invalid_args),
        "unknown_error": unknown.is_error,
        "unknown_text": content_text(unknown),
        "resource_text": resource_text,
    }


def assert_no_stack_traces(probe: dict[str, Any]) -> None:
    for key in ("invalid_text", "invalid_args_text", "unknown_text"):
        assert "Traceback" not in probe[key]
        assert "File \"" not in probe[key]


__all__ = [
    "REPO_ROOT",
    "assert_no_stack_traces",
    "probe_client",
    "serve_app",
    "stdio_parameters",
]
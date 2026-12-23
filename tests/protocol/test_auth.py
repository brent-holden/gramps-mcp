from __future__ import annotations

import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from gramps_mcp.server import build_server
from support.protocol import serve_app, stdio_parameters

pytestmark = [pytest.mark.protocol, pytest.mark.timeout(60)]


@pytest.mark.anyio
async def test_http_requires_bearer_token_when_configured(fake_api):
    app = build_server(enable_writes=False, http_token="secret").streamable_http_app()
    async with serve_app(app) as port:
        url = f"http://127.0.0.1:{port}/mcp"
        async with httpx2.AsyncClient() as raw_client:
            response = await raw_client.get(url)
        assert response.status_code == 401

        with pytest.raises(Exception):
            async with Client(streamable_http_client(url), mode="legacy") as client:
                await client.list_tools()

        wrong_client = httpx2.AsyncClient(
            headers={"Authorization": "Bearer wrong"}
        )
        with pytest.raises(Exception):
            async with Client(
                streamable_http_client(url, http_client=wrong_client),
                mode="legacy",
            ) as client:
                await client.list_tools()

        authed_client = httpx2.AsyncClient(
            headers={"Authorization": "Bearer secret"}
        )
        async with Client(
            streamable_http_client(url, http_client=authed_client),
            mode="legacy",
        ) as client:
            tools = await client.list_tools()
        assert tools.tools


@pytest.mark.anyio
async def test_stdio_remains_usable_with_http_auth_configured(
    fake_api, monkeypatch
):
    monkeypatch.setenv("GRAMPS_MCP_HTTP_TOKEN", "secret")
    async with Client(stdio_parameters(), mode="legacy") as client:
        tools = await client.list_tools()
    assert tools.tools
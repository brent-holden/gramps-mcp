from __future__ import annotations

from urllib.parse import parse_qs

import httpx
import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from gramps_mcp.server import build_server
from support.fake_gramps import serve_http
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

@pytest.mark.anyio
async def test_introspection_required_scopes_are_enforced(
    fake_api, monkeypatch
):
    """A valid introspection token without the required scope gets 403."""

    scopes = {"token-read": "read", "token-gramps": "gramps"}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path != "/introspect":
            return httpx.Response(404, json={"error": "not found"})
        body = parse_qs(request.content.decode("utf-8"))
        token = (body.get("token") or [""])[0]
        scope = scopes.get(token)
        if scope is None:
            return httpx.Response(200, json={"active": False})
        return httpx.Response(
            200,
            json={
                "active": True,
                "client_id": "protocol-client",
                "iss": "https://idp.example.com",
                "sub": "user-1",
                "aud": "https://mcp.example.com",
                "scope": scope,
            },
        )

    base, stop = serve_http(handler)
    try:
        monkeypatch.setenv(
            "GRAMPS_MCP_HTTP_INTROSPECTION_URL", f"{base}/introspect"
        )
        monkeypatch.setenv(
            "GRAMPS_MCP_HTTP_ISSUER_URL", "https://idp.example.com"
        )
        monkeypatch.setenv(
            "GRAMPS_MCP_HTTP_RESOURCE_URL", "https://mcp.example.com"
        )
        monkeypatch.setenv(
            "GRAMPS_MCP_HTTP_INTROSPECTION_AUTH_METHOD", "none"
        )
        monkeypatch.setenv("GRAMPS_MCP_HTTP_REQUIRED_SCOPES", "gramps")
        app = build_server(
            enable_writes=False, transport="streamable-http"
        ).streamable_http_app()
        async with serve_app(app) as port:
            url = f"http://127.0.0.1:{port}/mcp"
            read_client = httpx2.AsyncClient(
                headers={"Authorization": "Bearer token-read"}
            )
            with pytest.raises(Exception):
                async with Client(
                    streamable_http_client(url, http_client=read_client),
                    mode="legacy",
                ) as client:
                    await client.list_tools()

            # Assert the actual authorization response, not just that the
            # client failed for some transport reason.
            async with httpx2.AsyncClient() as raw_client:
                response = await raw_client.post(
                    url,
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {
                            "protocolVersion": "2025-06-18",
                            "capabilities": {},
                            "clientInfo": {
                                "name": "scope-test",
                                "version": "1",
                            },
                        },
                    },
                    headers={
                        "Authorization": "Bearer token-read",
                        "Accept": "application/json, text/event-stream",
                    },
                )
            assert response.status_code == 403
            assert "insufficient_scope" in response.text

            ok_client = httpx2.AsyncClient(
                headers={"Authorization": "Bearer token-gramps"}
            )
            async with Client(
                streamable_http_client(url, http_client=ok_client),
                mode="legacy",
            ) as client:
                tools = await client.list_tools()
            assert tools.tools
    finally:
        stop()

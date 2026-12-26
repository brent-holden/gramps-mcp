from __future__ import annotations

import os
from urllib.parse import parse_qs

import httpx
import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from gramps_mcp.identity import CredentialRecord, TenantId, UserId
from gramps_mcp.server import build_server
from support.fake_gramps import serve_http
from support.protocol import serve_app

pytestmark = [pytest.mark.protocol, pytest.mark.timeout(60)]


def _introspection_handler(subjects: dict[str, str | None]):
    def handler(request):
        if request.url.path != "/introspect":
            return httpx.Response(404, json={"error": "not found"})
        body = parse_qs(request.content.decode("utf-8"))
        token = (body.get("token") or [""])[0]
        if token not in subjects:
            return httpx.Response(200, json={"active": False})
        payload = {
            "active": True,
            "client_id": "protocol-client",
            "iss": "https://idp.example.com",
            "aud": "https://mcp.example.com",
            "scope": "gramps",
        }
        subject = subjects[token]
        if subject is not None:
            payload["sub"] = subject
        return httpx.Response(200, json=payload)

    return handler


async def _capabilities(
    url: str, token: str, state: dict | None = None
) -> tuple[dict, tuple]:
    http_client = httpx2.AsyncClient(
        headers={"Authorization": f"Bearer {token}"}
    )
    async with Client(
        streamable_http_client(url, http_client=http_client),
        mode="legacy",
    ) as client:
        result = await client.call_tool("gramps_get_capabilities", {})
        assert result.is_error is False
        keys = (
            tuple(state["client_pool"].keys())
            if state is not None
            else ()
        )
        return result.structured_content or {}, keys


@pytest.mark.anyio
async def test_service_mode_static_token_resolves_service_principal(
    fake_api, monkeypatch
):
    monkeypatch.setenv("GRAMPS_MCP_IDENTITY_MODE", "service")
    monkeypatch.setenv("GRAMPS_MCP_SERVICE_PRINCIPAL", "service:protocol")
    monkeypatch.setenv("GRAMPS_MCP_TREE_ID", "tree1")

    app = build_server(
        enable_writes=False,
        http_token="secret",
        transport="streamable-http",
    ).streamable_http_app()
    async with serve_app(app) as port:
        payload, _keys = await _capabilities(
            f"http://127.0.0.1:{port}/mcp", "secret"
        )

    assert payload["identity"]["mode"] == "service"
    assert payload["identity"]["principal"] == {
        "issuer": "urn:gramps-mcp:service",
        "subject": "service:protocol",
        "auth_method": "static",
        "service": True,
    }
    assert payload["identity"]["tree_id"] == "tree1"


@pytest.mark.anyio
async def test_per_user_two_tokens_are_isolated(
    fake_api, monkeypatch
):
    base, stop = serve_http(
        _introspection_handler(
            {"token-alice": "alice", "token-bob": "bob"}
        )
    )
    try:
        monkeypatch.setenv("GRAMPS_MCP_IDENTITY_MODE", "per-user")
        monkeypatch.setenv("GRAMPS_MCP_TREE_ID", "tree1")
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
        monkeypatch.setenv("GRAMPS_MCP_HTTP_REQUIRE_SUBJECT", "true")
        gramps_url = os.environ["GRAMPS_API_URL"]
        provider = {
            ("https://idp.example.com", "alice", gramps_url): CredentialRecord(
                issuer="https://idp.example.com",
                subject="alice",
                api_instance=gramps_url,
                username="alice",
                password="pw",
            ),
            ("https://idp.example.com", "bob", gramps_url): CredentialRecord(
                issuer="https://idp.example.com",
                subject="bob",
                api_instance=gramps_url,
                username="bob",
                password="pw",
            ),
        }

        class Provider:
            async def load(
                self, *, issuer: str, subject: str, api_instance: str
            ) -> CredentialRecord | None:
                return provider.get((issuer, subject, api_instance))

        state: dict = {}
        app = build_server(
            enable_writes=False,
            transport="streamable-http",
            credential_provider=Provider(),
            state=state,
        ).streamable_http_app()
        async with serve_app(app) as port:
            url = f"http://127.0.0.1:{port}/mcp"
            alice, alice_keys = await _capabilities(
                url, "token-alice", state
            )
            bob, bob_keys = await _capabilities(
                url, "token-bob", state
            )
    finally:
        stop()

    assert alice["identity"]["mode"] == "per-user"
    assert alice["identity"]["principal"]["subject"] == "alice"
    assert bob["identity"]["principal"]["subject"] == "bob"
    assert alice["identity"]["principal"] != bob["identity"]["principal"]
    assert alice["identity"]["principal"]["service"] is False

    # Protocol-level proof that the two subjects did not share a pooled
    # Gramps client/cache on the same tenant.
    tenant_keys = [
        key
        for key in (*alice_keys, *bob_keys)
        if key.tenant_id is not None
    ]
    assert {key.user_id for key in tenant_keys} == {
        UserId("https://idp.example.com", "alice"),
        UserId("https://idp.example.com", "bob"),
    }
    assert {key.tenant_id for key in tenant_keys} == {
        TenantId(os.environ["GRAMPS_API_URL"], "tree1")
    }


@pytest.mark.anyio
async def test_per_user_rejects_introspection_without_subject(
    fake_api, monkeypatch
):
    base, stop = serve_http(
        _introspection_handler({"token-nosub": None})
    )
    try:
        monkeypatch.setenv("GRAMPS_MCP_IDENTITY_MODE", "per-user")
        monkeypatch.setenv("GRAMPS_MCP_TREE_ID", "tree1")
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
        monkeypatch.setenv("GRAMPS_MCP_HTTP_REQUIRE_SUBJECT", "true")

        app = build_server(
            enable_writes=False,
            transport="streamable-http",
            credential_provider=object(),
        ).streamable_http_app()
        async with serve_app(app) as port:
            url = f"http://127.0.0.1:{port}/mcp"
            with pytest.raises(Exception):
                await _capabilities(url, "token-nosub")
    finally:
        stop()


@pytest.mark.anyio
async def test_local_mode_legacy_client_serves_protocol(
    fake_api, monkeypatch
):
    """Default local mode keeps serving through the lifespan client."""

    monkeypatch.delenv("GRAMPS_MCP_IDENTITY_MODE", raising=False)
    app = build_server(
        enable_writes=False,
        transport="streamable-http",
    ).streamable_http_app()
    async with serve_app(app) as port:
        payload, _keys = await _capabilities(
            f"http://127.0.0.1:{port}/mcp", "unused"
        )

    assert payload["identity"]["mode"] == "local"
    assert payload["identity"]["principal"] == {
        "issuer": "local",
        "subject": "local",
        "auth_method": "local",
        "service": False,
    }
from __future__ import annotations

import json
import os
import time
from typing import Any

import httpx
import httpx2
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from gramps_mcp.identity import CredentialRecord
from gramps_mcp.server import build_server
from support.fake_gramps import serve_http
from support.protocol import serve_app

pytestmark = [pytest.mark.protocol, pytest.mark.timeout(60)]

ISSUER = "https://idp.example.com"
RESOURCE = "https://mcp.example.com"


def _key_material(kid: str = "protocol-key") -> tuple[bytes, dict[str, Any]]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    jwk.update({"kid": kid, "use": "sig", "alg": "RS256"})
    return private_pem, jwk


def _token(private_pem: bytes, *, kid: str = "protocol-key", **overrides):
    now = int(time.time())
    claims: dict[str, Any] = {
        "iss": ISSUER,
        "sub": "alice",
        "aud": RESOURCE,
        "exp": now + 300,
        "iat": now,
        "nbf": now - 1,
        "scope": "gramps",
    }
    claims.update(overrides)
    return jwt.encode(
        claims, private_pem, algorithm="RS256", headers={"kid": kid}
    )


def _oidc_handler(jwk: dict[str, Any]):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/.well-known/openid-configuration":
            return httpx.Response(
                200,
                json={
                    "issuer": ISSUER,
                    "jwks_uri": str(request.url.copy_with(path="/jwks")),
                },
            )
        if request.url.path == "/jwks":
            return httpx.Response(200, json={"keys": [jwk]})
        return httpx.Response(404, json={})

    return handler


async def _capabilities(url: str, token: str) -> dict[str, Any]:
    http_client = httpx2.AsyncClient(
        headers={"Authorization": f"Bearer {token}"}
    )
    async with Client(
        streamable_http_client(url, http_client=http_client),
        mode="legacy",
    ) as client:
        result = await client.call_tool("gramps_get_capabilities", {})
        assert result.is_error is False
        return result.structured_content or {}


@pytest.mark.anyio
async def test_jwt_bearer_reaches_ws1_principal(fake_api, monkeypatch):
    private_pem, jwk = _key_material()
    other_private, _ = _key_material("other-key")
    base, stop = serve_http(_oidc_handler(jwk))
    try:
        monkeypatch.setenv("GRAMPS_MCP_IDENTITY_MODE", "per-user")
        monkeypatch.setenv("GRAMPS_MCP_TREE_ID", "tree1")
        monkeypatch.setenv("GRAMPS_MCP_HTTP_JWT_ENABLED", "true")
        monkeypatch.setenv(
            "GRAMPS_MCP_HTTP_OIDC_DISCOVERY_URL",
            f"{base}/.well-known/openid-configuration",
        )
        monkeypatch.setenv("GRAMPS_MCP_HTTP_ISSUER_URL", ISSUER)
        monkeypatch.setenv("GRAMPS_MCP_HTTP_RESOURCE_URL", RESOURCE)
        monkeypatch.setenv(
            "GRAMPS_MCP_HTTP_VALIDATE_TOKEN_RESOURCE", "true"
        )
        gramps_url = os.environ.get("GRAMPS_API_URL") or ""
        provider = {
            (ISSUER, "alice", gramps_url): CredentialRecord(
                issuer=ISSUER,
                subject="alice",
                api_instance=gramps_url,
                username="alice",
                password="pw",
            )
        }

        class Provider:
            async def load(
                self, *, issuer: str, subject: str, api_instance: str
            ) -> CredentialRecord | None:
                return provider.get((issuer, subject, api_instance))

        app = build_server(
            enable_writes=False,
            transport="streamable-http",
            credential_provider=Provider(),
        ).streamable_http_app()
        async with serve_app(app) as port:
            url = f"http://127.0.0.1:{port}/mcp"
            payload = await _capabilities(url, _token(private_pem))
            with pytest.raises(Exception):
                await _capabilities(
                    url, _token(other_private, kid="other-key")
                )
            with pytest.raises(Exception):
                await _capabilities(
                    url, _token(private_pem, scope="read")
                )
            with pytest.raises(Exception):
                await _capabilities(
                    url, _token(private_pem, scope=None)
                )
            with pytest.raises(Exception):
                await _capabilities(url, _token(private_pem, sub=""))
            with pytest.raises(Exception):
                await _capabilities(url, _token(private_pem, sub="   "))
            with pytest.raises(Exception):
                await _capabilities(url, _token(private_pem, sub=None))
    finally:
        stop()

    assert payload["identity"]["mode"] == "per-user"
    assert payload["identity"]["principal"] == {
        "issuer": ISSUER,
        "subject": "alice",
        "auth_method": "jwt",
        "service": False,
    }
    assert payload["http_auth"] == {
        "mode": "jwt",
        "required_scopes": ["gramps"],
    }


@pytest.mark.anyio
async def test_jwt_only_protected_resource_metadata_route(
    fake_api, monkeypatch
):
    monkeypatch.setenv("GRAMPS_MCP_HTTP_JWT_ENABLED", "true")
    monkeypatch.setenv("GRAMPS_MCP_HTTP_JWKS_URL", f"{ISSUER}/jwks")
    monkeypatch.setenv("GRAMPS_MCP_HTTP_ISSUER_URL", ISSUER)
    monkeypatch.setenv("GRAMPS_MCP_HTTP_RESOURCE_URL", RESOURCE)

    app = build_server(
        enable_writes=False, transport="streamable-http"
    ).streamable_http_app()
    paths = [getattr(route, "path", "") for route in app.routes]
    assert "/.well-known/oauth-protected-resource" in paths

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as client:
        response = await client.get(
            "/.well-known/oauth-protected-resource"
        )
    assert response.status_code == 200
    metadata = response.json()
    assert metadata["resource"].rstrip("/") == RESOURCE
    assert [
        item.rstrip("/") for item in metadata["authorization_servers"]
    ] == [ISSUER]


@pytest.mark.anyio
async def test_no_auth_has_no_protected_resource_metadata_route(
    fake_api, monkeypatch
):
    monkeypatch.delenv("GRAMPS_MCP_HTTP_JWT_ENABLED", raising=False)
    monkeypatch.delenv("GRAMPS_MCP_HTTP_TOKEN", raising=False)
    monkeypatch.delenv("GRAMPS_MCP_HTTP_INTROSPECTION_URL", raising=False)
    app = build_server(
        enable_writes=False, transport="streamable-http"
    ).streamable_http_app()
    paths = [getattr(route, "path", "") for route in app.routes]
    assert not any("oauth-protected-resource" in path for path in paths)
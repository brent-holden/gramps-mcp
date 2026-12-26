from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from typing import Any
from urllib.parse import parse_qs

import httpx
import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from gramps_mcp.identity import CredentialRecord
from gramps_mcp.server import build_server
from support.fake_gramps import FakeGrampsAPI, api_url, serve_http
from support.protocol import serve_app

pytestmark = [pytest.mark.timeout(60)]


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def fake_api(monkeypatch, tmp_path):
    fake = FakeGrampsAPI()
    base, stop = serve_http(fake.handler)
    monkeypatch.setenv("GRAMPS_API_URL", api_url(base))
    monkeypatch.setenv("GRAMPS_USERNAME", "tester")
    monkeypatch.setenv("GRAMPS_PASSWORD", "secret")
    monkeypatch.setenv("GRAMPS_MCP_CONFIG", str(tmp_path / "missing.env"))
    monkeypatch.setenv("GRAMPS_MCP_ENABLE_WRITES", "false")
    monkeypatch.setenv("GRAMPS_MCP_ENABLE_ADMIN", "false")
    monkeypatch.delenv("GRAMPS_MCP_HTTP_TOKEN", raising=False)
    try:
        yield fake
    finally:
        stop()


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


def _configure_per_user(monkeypatch, introspection_url: str) -> None:
    monkeypatch.setenv("GRAMPS_MCP_IDENTITY_MODE", "per-user")
    monkeypatch.setenv("GRAMPS_MCP_TREE_ID", "tree1")
    monkeypatch.setenv(
        "GRAMPS_MCP_HTTP_INTROSPECTION_URL", introspection_url
    )
    monkeypatch.setenv(
        "GRAMPS_MCP_HTTP_ISSUER_URL", "https://idp.example.com"
    )
    monkeypatch.setenv(
        "GRAMPS_MCP_HTTP_RESOURCE_URL", "https://mcp.example.com"
    )
    monkeypatch.setenv("GRAMPS_MCP_HTTP_INTROSPECTION_AUTH_METHOD", "none")
    monkeypatch.setenv("GRAMPS_MCP_HTTP_REQUIRE_SUBJECT", "true")


def _provider_for(subjects: dict[str, str]):
    gramps_url = os.environ["GRAMPS_API_URL"]
    records = {
        ("https://idp.example.com", subject, gramps_url): CredentialRecord(
            issuer="https://idp.example.com",
            subject=subject,
            api_instance=gramps_url,
            username=subject,
            password="pw",
        )
        for subject in subjects.values()
    }

    class Provider:
        async def load(
            self, *, issuer: str, subject: str, api_instance: str
        ) -> CredentialRecord | None:
            return records.get((issuer, subject, api_instance))

    return Provider()


async def _call_capabilities(url: str, token: str) -> dict[str, Any]:
    http_client = httpx2.AsyncClient(
        headers={"Authorization": f"Bearer {token}"}
    )
    async with Client(
        streamable_http_client(url, http_client=http_client),
        mode="legacy",
    ) as client:
        # Cache tool schemas so call_tool does not consume an extra
        # tools/list request from the principal bucket.
        await client.list_tools()
        result = await client.call_tool("gramps_get_capabilities", {})
        assert result.is_error is False
        return result.structured_content or {}


def _exception_text(exc: BaseException) -> str:
    if isinstance(exc, BaseExceptionGroup):
        return " ".join(
            _exception_text(item) for item in exc.exceptions
        )
    return str(exc)


def _rpc_error(response: httpx.Response) -> dict[str, Any]:
    content_type = response.headers.get("content-type", "")
    if content_type.startswith("application/json"):
        payload = response.json()
        return payload.get("error") or {}
    for line in response.text.splitlines():
        if line.startswith("data:"):
            payload = json.loads(line[len("data:") :].strip())
            return payload.get("error") or {}
    return {}


async def _initialize_response(
    client: httpx.AsyncClient,
    url: str,
    *,
    forwarded_for: str | None = None,
    token: str | None = None,
) -> httpx.Response:
    headers = {"Accept": "application/json, text/event-stream"}
    if forwarded_for is not None:
        headers["X-Forwarded-For"] = forwarded_for
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    return await client.post(
        url,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "abuse-test", "version": "1"},
            },
        },
        headers=headers,
    )


async def _initialize(
    client: httpx.AsyncClient,
    url: str,
    *,
    forwarded_for: str | None = None,
    token: str | None = None,
) -> dict[str, Any]:
    response = await _initialize_response(
        client,
        url,
        forwarded_for=forwarded_for,
        token=token,
    )
    assert response.status_code in {200, 401, 429}
    return _rpc_error(response)


def test_multi_user_startup_rejects_zero_abuse_policy(monkeypatch) -> None:
    monkeypatch.setenv("GRAMPS_MCP_CONFIG", "/nonexistent/gramps.env")
    monkeypatch.setenv("GRAMPS_MCP_IDENTITY_MODE", "service")
    monkeypatch.setenv("GRAMPS_MCP_ABUSE_USER_RATE_PER_MINUTE", "0")
    with pytest.raises(ValueError, match="non-zero"):
        build_server(transport="streamable-http")


def test_multi_user_startup_accepts_explicit_unlimited(
    monkeypatch, caplog
) -> None:
    monkeypatch.setenv("GRAMPS_MCP_CONFIG", "/nonexistent/gramps.env")
    monkeypatch.setenv("GRAMPS_MCP_IDENTITY_MODE", "service")
    monkeypatch.setenv("GRAMPS_MCP_ABUSE_USER_RATE_PER_MINUTE", "0")
    monkeypatch.setenv("GRAMPS_MCP_ABUSE_ALLOW_UNLIMITED", "true")
    with caplog.at_level(logging.WARNING):
        server = build_server(transport="streamable-http")
    assert server is not None
    assert "SECURITY WARNING" in caplog.text


@pytest.mark.anyio
async def test_unauthenticated_initialize_is_ip_limited_before_identity(
    fake_api, monkeypatch
) -> None:
    base, stop = serve_http(
        _introspection_handler({"token-nosub": None})
    )
    try:
        _configure_per_user(monkeypatch, f"{base}/introspect")
        monkeypatch.setenv("GRAMPS_MCP_ABUSE_IP_RATE_PER_MINUTE", "1")
        monkeypatch.setenv("GRAMPS_MCP_ABUSE_IP_CONCURRENCY", "0")
        monkeypatch.setenv("GRAMPS_MCP_ABUSE_ALLOW_UNLIMITED", "true")
        app = build_server(
            enable_writes=False,
            transport="streamable-http",
            credential_provider=object(),
        ).streamable_http_app()
        async with serve_app(app) as port:
            url = f"http://127.0.0.1:{port}/mcp"
            async with httpx.AsyncClient() as client:
                # HTTP auth accepts the active token, but identity resolution
                # rejects it because it has no stable subject.
                first = await _initialize(
                    client, url, token="token-nosub"
                )
                second = await _initialize(
                    client, url, token="token-nosub"
                )
    finally:
        stop()

    # The first request reached identity and failed authentication. The
    # second was rejected by the outer IP limiter before identity ran.
    assert first.get("message") == "Authentication failed"
    assert second["data"]["limit"] == "ip_rate"
    assert second["data"]["scope"] == "ip"
    assert second["data"]["retry_after_seconds"] >= 1


@pytest.mark.anyio
@pytest.mark.parametrize("token", [None, "invalid-token"])
async def test_http_auth_rejections_consume_ip_budget(
    fake_api, monkeypatch, token
) -> None:
    """The outer ASGI limiter runs before SDK bearer-auth 401s."""

    base, stop = serve_http(
        _introspection_handler({"token-alice": "alice"})
    )
    try:
        _configure_per_user(monkeypatch, f"{base}/introspect")
        monkeypatch.setenv("GRAMPS_MCP_ABUSE_IP_RATE_PER_MINUTE", "1")
        monkeypatch.setenv("GRAMPS_MCP_ABUSE_IP_CONCURRENCY", "0")
        monkeypatch.setenv("GRAMPS_MCP_ABUSE_ALLOW_UNLIMITED", "true")
        app = build_server(
            enable_writes=False,
            transport="streamable-http",
            credential_provider=object(),
        ).streamable_http_app()
        async with serve_app(app) as port:
            url = f"http://127.0.0.1:{port}/mcp"
            async with httpx.AsyncClient() as client:
                statuses = []
                bodies = []
                for _ in range(3):
                    response = await _initialize_response(
                        client, url, token=token
                    )
                    statuses.append(response.status_code)
                    bodies.append(response.text)
                valid = await _initialize_response(
                    client, url, token="token-alice"
                )
                valid_error = _rpc_error(valid)
    finally:
        stop()

    # First request reaches the SDK auth layer and is rejected there.
    # Subsequent requests, including one with a valid token, are stopped by
    # the outer IP limiter before auth runs.
    assert statuses[0] == 401
    assert statuses[1:] == [429, 429]
    assert valid.status_code == 429
    assert valid_error["data"]["limit"] == "ip_rate"
    assert valid_error["data"]["scope"] == "ip"
    assert int(valid.headers["retry-after"]) >= 1
    # Neither the rejected bearer token nor the valid token is echoed.
    if token is not None:
        for body in bodies:
            assert token not in body
        assert token not in valid.text
    assert "token-alice" not in valid.text


@pytest.mark.anyio
async def test_declared_oversized_body_gets_413_without_body(
    fake_api, monkeypatch
) -> None:
    monkeypatch.setenv("GRAMPS_MCP_IDENTITY_MODE", "service")
    monkeypatch.setenv("GRAMPS_MCP_TREE_ID", "tree1")
    app = build_server(
        enable_writes=False, transport="streamable-http"
    ).streamable_http_app()
    async with serve_app(app) as port:
        started = time.monotonic()
        reader, writer = await asyncio.open_connection(
            "127.0.0.1", port
        )
        writer.write(
            b"POST /mcp HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\n"
            b"Content-Type: application/json\r\n"
            b"Content-Length: 100000000\r\n"
            b"Connection: close\r\n\r\n"
        )
        await writer.drain()
        status_line = await asyncio.wait_for(
            reader.readline(), timeout=2.0
        )
        elapsed = time.monotonic() - started
        writer.close()
        await writer.wait_closed()

    assert b"413" in status_line
    assert elapsed < 2.0


@pytest.mark.anyio
async def test_deeply_nested_json_gets_sdk_parse_error(
    fake_api, monkeypatch
) -> None:
    monkeypatch.setenv("GRAMPS_MCP_IDENTITY_MODE", "service")
    monkeypatch.setenv("GRAMPS_MCP_TREE_ID", "tree1")
    app = build_server(
        enable_writes=False, transport="streamable-http"
    ).streamable_http_app()
    body = b"[" * 100_000 + b"]" * 100_000
    async with serve_app(app) as port:
        url = f"http://127.0.0.1:{port}/mcp"
        async with httpx.AsyncClient() as client:
            response = await client.post(
                url,
                content=body,
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json, text/event-stream",
                },
            )

    # The outer ASGI stage must not turn RecursionError into a 500; the
    # SDK's own parser produces its normal JSON-RPC parse error.
    assert response.status_code == 400
    payload = response.json()
    assert payload["error"]["code"] == -32700
    assert payload["error"]["message"] == "Parse error"


@pytest.mark.anyio
async def test_asgi_and_middleware_do_not_double_count_ip(
    fake_api, monkeypatch
) -> None:
    monkeypatch.setenv("GRAMPS_MCP_IDENTITY_MODE", "service")
    monkeypatch.setenv("GRAMPS_MCP_TREE_ID", "tree1")
    monkeypatch.setenv("GRAMPS_MCP_ABUSE_IP_RATE_PER_MINUTE", "2")
    monkeypatch.setenv("GRAMPS_MCP_ABUSE_IP_CONCURRENCY", "0")
    monkeypatch.setenv("GRAMPS_MCP_ABUSE_ALLOW_UNLIMITED", "true")
    app = build_server(
        enable_writes=False, transport="streamable-http"
    ).streamable_http_app()
    async with serve_app(app) as port:
        url = f"http://127.0.0.1:{port}/mcp"
        async with httpx.AsyncClient() as client:
            first = await _initialize_response(client, url)
            second = await _initialize_response(client, url)
            third = await _initialize_response(client, url)

    # Two tokens means two requests, not one request charged twice.
    assert first.status_code == 200
    assert second.status_code == 200
    assert third.status_code == 429


@pytest.mark.anyio
async def test_rate_limited_notifications_do_not_log_or_consume(
    fake_api, monkeypatch, caplog
) -> None:
    monkeypatch.setenv("GRAMPS_MCP_IDENTITY_MODE", "service")
    monkeypatch.setenv("GRAMPS_MCP_TREE_ID", "tree1")
    monkeypatch.setenv("GRAMPS_MCP_ABUSE_IP_RATE_PER_MINUTE", "1")
    monkeypatch.setenv("GRAMPS_MCP_ABUSE_IP_CONCURRENCY", "0")
    monkeypatch.setenv("GRAMPS_MCP_ABUSE_ALLOW_UNLIMITED", "true")
    app = build_server(
        enable_writes=False, transport="streamable-http"
    ).streamable_http_app()
    async with serve_app(app) as port:
        url = f"http://127.0.0.1:{port}/mcp"
        async with httpx.AsyncClient() as client:
            with caplog.at_level(logging.ERROR, logger="mcp.server.runner"):
                await client.post(
                    url,
                    json={
                        "jsonrpc": "2.0",
                        "method": "notifications/initialized",
                    },
                    headers={
                        "Accept": "application/json, text/event-stream"
                    },
                )
            initialized = await _initialize_response(client, url)

    # The notification did not consume the only IP token and did not raise
    # into the SDK notification handler.
    assert initialized.status_code == 200
    assert "notification handler" not in caplog.text


@pytest.mark.anyio
async def test_large_notification_does_not_consume_ip_budget(
    fake_api, monkeypatch
) -> None:
    monkeypatch.setenv("GRAMPS_MCP_IDENTITY_MODE", "service")
    monkeypatch.setenv("GRAMPS_MCP_TREE_ID", "tree1")
    monkeypatch.setenv("GRAMPS_MCP_ABUSE_IP_RATE_PER_MINUTE", "1")
    monkeypatch.setenv("GRAMPS_MCP_ABUSE_IP_CONCURRENCY", "1")
    monkeypatch.setenv("GRAMPS_MCP_ABUSE_ALLOW_UNLIMITED", "true")
    app = build_server(
        enable_writes=False, transport="streamable-http"
    ).streamable_http_app()
    notification = json.dumps(
        {
            "jsonrpc": "2.0",
            "method": "notifications/progress",
            "params": {"data": "x" * (70 * 1024)},
        }
    ).encode("utf-8")
    assert len(notification) > 64 * 1024
    async with serve_app(app) as port:
        url = f"http://127.0.0.1:{port}/mcp"
        async with httpx.AsyncClient() as client:
            response = await client.post(
                url,
                content=notification,
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json, text/event-stream",
                },
            )
            initialized = await _initialize_response(client, url)

    # A notification larger than the old sniff window is admitted (not
    # rate-limited), then refunded; it must not consume the only IP token or
    # concurrency slot.  The SDK may still reject the notification itself.
    assert response.status_code != 429
    assert initialized.status_code == 200


@pytest.mark.anyio
async def test_spoofed_forwarding_header_is_ignored_by_default(
    fake_api, monkeypatch
) -> None:
    monkeypatch.setenv("GRAMPS_MCP_IDENTITY_MODE", "service")
    monkeypatch.setenv("GRAMPS_MCP_TREE_ID", "tree1")
    monkeypatch.setenv("GRAMPS_MCP_ABUSE_IP_RATE_PER_MINUTE", "1")
    monkeypatch.setenv("GRAMPS_MCP_ABUSE_IP_CONCURRENCY", "0")
    monkeypatch.setenv("GRAMPS_MCP_ABUSE_ALLOW_UNLIMITED", "true")
    app = build_server(
        enable_writes=False, transport="streamable-http"
    ).streamable_http_app()
    async with serve_app(app) as port:
        url = f"http://127.0.0.1:{port}/mcp"
        async with httpx.AsyncClient() as client:
            first = await _initialize(
                client, url, forwarded_for="198.51.100.1"
            )
            second = await _initialize(
                client, url, forwarded_for="198.51.100.2"
            )
    assert "data" not in first or first.get("data", {}).get("limit") != "ip_rate"
    # Both requests collapse to the socket peer; the spoofed header does
    # not create a fresh bucket or leak the peer address.
    assert second["data"]["limit"] == "ip_rate"
    assert "127.0.0.1" not in second.get("message", "")
    assert "127.0.0.1" not in json.dumps(second.get("data", {}))


@pytest.mark.anyio
async def test_untrusted_proxy_cidr_ignores_forwarding_header(
    fake_api, monkeypatch
) -> None:
    monkeypatch.setenv("GRAMPS_MCP_IDENTITY_MODE", "service")
    monkeypatch.setenv("GRAMPS_MCP_TREE_ID", "tree1")
    monkeypatch.setenv("GRAMPS_MCP_ABUSE_IP_RATE_PER_MINUTE", "1")
    monkeypatch.setenv("GRAMPS_MCP_ABUSE_IP_CONCURRENCY", "0")
    monkeypatch.setenv("GRAMPS_MCP_ABUSE_ALLOW_UNLIMITED", "true")
    # The socket peer is 127.0.0.1, which is not inside this allowlist.
    monkeypatch.setenv("GRAMPS_MCP_TRUSTED_PROXIES", "10.0.0.0/8")
    app = build_server(
        enable_writes=False, transport="streamable-http"
    ).streamable_http_app()
    async with serve_app(app) as port:
        url = f"http://127.0.0.1:{port}/mcp"
        async with httpx.AsyncClient() as client:
            first = await _initialize(
                client, url, forwarded_for="198.51.100.1"
            )
            second = await _initialize(
                client, url, forwarded_for="198.51.100.2"
            )
    assert "data" not in first or first.get("data", {}).get("limit") != "ip_rate"
    # A configured but non-matching CIDR does not make the peer trusted.
    assert second["data"]["limit"] == "ip_rate"


@pytest.mark.anyio
async def test_trusted_proxy_uses_right_to_left_client_ip(
    fake_api, monkeypatch
) -> None:
    monkeypatch.setenv("GRAMPS_MCP_IDENTITY_MODE", "service")
    monkeypatch.setenv("GRAMPS_MCP_TREE_ID", "tree1")
    monkeypatch.setenv("GRAMPS_MCP_ABUSE_IP_RATE_PER_MINUTE", "1")
    monkeypatch.setenv("GRAMPS_MCP_ABUSE_IP_CONCURRENCY", "0")
    monkeypatch.setenv("GRAMPS_MCP_ABUSE_ALLOW_UNLIMITED", "true")
    monkeypatch.setenv("GRAMPS_MCP_TRUSTED_PROXIES", "127.0.0.1/32")
    app = build_server(
        enable_writes=False, transport="streamable-http"
    ).streamable_http_app()
    async with serve_app(app) as port:
        url = f"http://127.0.0.1:{port}/mcp"
        async with httpx.AsyncClient() as client:
            first = await _initialize(
                client, url, forwarded_for="198.51.100.1"
            )
            other_client = await _initialize(
                client, url, forwarded_for="198.51.100.2"
            )
            # The left-most value is attacker-controlled; the right-most
            # untrusted hop is the key, so this repeats the first bucket.
            spoofed_left = await _initialize(
                client,
                url,
                forwarded_for="203.0.113.99, 198.51.100.1",
            )
    assert "data" not in first or first.get("data", {}).get("limit") != "ip_rate"
    assert (
        "data" not in other_client
        or other_client.get("data", {}).get("limit") != "ip_rate"
    )
    assert spoofed_left["data"]["limit"] == "ip_rate"


@pytest.mark.anyio
async def test_principal_limit_uses_resolved_subject_not_caller_value(
    fake_api, monkeypatch
) -> None:
    base, stop = serve_http(
        _introspection_handler({"token-alice": "alice", "token-bob": "bob"})
    )
    try:
        _configure_per_user(monkeypatch, f"{base}/introspect")
        monkeypatch.setenv("GRAMPS_MCP_ABUSE_IP_RATE_PER_MINUTE", "0")
        monkeypatch.setenv("GRAMPS_MCP_ABUSE_IP_CONCURRENCY", "0")
        monkeypatch.setenv("GRAMPS_MCP_ABUSE_USER_RATE_PER_MINUTE", "1")
        monkeypatch.setenv("GRAMPS_MCP_ABUSE_USER_BURST", "3")
        monkeypatch.setenv("GRAMPS_MCP_ABUSE_USER_CONCURRENCY", "0")
        monkeypatch.setenv("GRAMPS_MCP_ABUSE_USER_BUDGET_PER_HOUR", "0")
        monkeypatch.setenv("GRAMPS_MCP_ABUSE_ALLOW_UNLIMITED", "true")
        app = build_server(
            enable_writes=False,
            transport="streamable-http",
            credential_provider=_provider_for(
                {"token-alice": "alice", "token-bob": "bob"}
            ),
        ).streamable_http_app()
        async with serve_app(app) as port:
            url = f"http://127.0.0.1:{port}/mcp"
            alice = await _call_capabilities(url, "token-alice")
            # Alice's bucket is exhausted; Bob is unaffected. The key is the
            # resolved (issuer, subject), not a caller-supplied tool value.
            with pytest.raises(Exception) as caught:
                await _call_capabilities(url, "token-alice")
            bob = await _call_capabilities(url, "token-bob")
    finally:
        stop()

    assert alice["identity"]["principal"]["subject"] == "alice"
    assert bob["identity"]["principal"]["subject"] == "bob"
    error_text = _exception_text(caught.value)
    assert "user request rate exceeded" in error_text
    assert "token-alice" not in error_text
    assert "token-bob" not in error_text


@pytest.mark.anyio
async def test_static_service_callers_share_service_principal_limit(
    fake_api, monkeypatch
) -> None:
    monkeypatch.setenv("GRAMPS_MCP_IDENTITY_MODE", "service")
    monkeypatch.setenv("GRAMPS_MCP_SERVICE_PRINCIPAL", "service:shared")
    monkeypatch.setenv("GRAMPS_MCP_TREE_ID", "tree1")
    monkeypatch.setenv("GRAMPS_MCP_ABUSE_IP_RATE_PER_MINUTE", "0")
    monkeypatch.setenv("GRAMPS_MCP_ABUSE_IP_CONCURRENCY", "0")
    monkeypatch.setenv("GRAMPS_MCP_ABUSE_USER_RATE_PER_MINUTE", "1")
    monkeypatch.setenv("GRAMPS_MCP_ABUSE_USER_BURST", "3")
    monkeypatch.setenv("GRAMPS_MCP_ABUSE_USER_CONCURRENCY", "0")
    monkeypatch.setenv("GRAMPS_MCP_ABUSE_USER_BUDGET_PER_HOUR", "0")
    monkeypatch.setenv("GRAMPS_MCP_ABUSE_ALLOW_UNLIMITED", "true")
    app = build_server(
        enable_writes=False,
        http_token="static-secret",
        transport="streamable-http",
    ).streamable_http_app()
    async with serve_app(app) as port:
        url = f"http://127.0.0.1:{port}/mcp"
        first = await _call_capabilities(url, "static-secret")
        with pytest.raises(Exception) as caught:
            await _call_capabilities(url, "static-secret")

    assert first["identity"]["principal"]["subject"] == "service:shared"
    assert "trusted_proxies" not in first["abuse"]
    assert "allow_unlimited" not in first["abuse"]
    assert "unlimited_limits" not in first["abuse"]
    assert "user request rate exceeded" in _exception_text(
        caught.value
    )


@pytest.mark.anyio
async def test_service_mode_stable_subjects_have_independent_state_and_limits(
    fake_api, monkeypatch
) -> None:
    """Stable subjects in service mode share Gramps, not state or quotas."""

    base, stop = serve_http(
        _introspection_handler({"token-alice": "alice", "token-bob": "bob"})
    )
    try:
        monkeypatch.setenv("GRAMPS_MCP_IDENTITY_MODE", "service")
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
        monkeypatch.setenv("GRAMPS_MCP_HTTP_INTROSPECTION_AUTH_METHOD", "none")
        monkeypatch.setenv("GRAMPS_MCP_ABUSE_IP_RATE_PER_MINUTE", "0")
        monkeypatch.setenv("GRAMPS_MCP_ABUSE_IP_CONCURRENCY", "0")
        monkeypatch.setenv("GRAMPS_MCP_ABUSE_USER_RATE_PER_MINUTE", "1")
        monkeypatch.setenv("GRAMPS_MCP_ABUSE_USER_BURST", "3")
        monkeypatch.setenv("GRAMPS_MCP_ABUSE_USER_CONCURRENCY", "0")
        monkeypatch.setenv("GRAMPS_MCP_ABUSE_USER_BUDGET_PER_HOUR", "0")
        monkeypatch.setenv("GRAMPS_MCP_ABUSE_ALLOW_UNLIMITED", "true")
        app = build_server(
            enable_writes=False,
            transport="streamable-http",
        ).streamable_http_app()
        async with serve_app(app) as port:
            url = f"http://127.0.0.1:{port}/mcp"
            alice = await _call_capabilities(url, "token-alice")
            with pytest.raises(Exception) as caught:
                await _call_capabilities(url, "token-alice")
            # Bob has an independent principal bucket and private state.
            bob = await _call_capabilities(url, "token-bob")
    finally:
        stop()

    assert alice["identity"]["principal"] == {
        "issuer": "https://idp.example.com",
        "subject": "alice",
        "auth_method": "introspection",
        "service": True,
    }
    assert bob["identity"]["principal"]["subject"] == "bob"
    assert alice["review"]["directory"] != bob["review"]["directory"]
    assert alice["diff"]["directory"] != bob["diff"]["directory"]
    assert "user request rate exceeded" in _exception_text(caught.value)
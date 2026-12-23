from __future__ import annotations

import pytest
from mcp import Client
from mcp.client.sse import sse_client
from mcp.client.streamable_http import streamable_http_client
from mcp_types.version import HANDSHAKE_PROTOCOL_VERSIONS

from gramps_mcp.server import build_server
from support.protocol import (
    assert_no_stack_traces,
    probe_client,
    serve_app,
    stdio_parameters,
)

pytestmark = [pytest.mark.protocol, pytest.mark.timeout(90)]


@pytest.mark.anyio
async def test_all_transports_expose_identical_contract(fake_api):
    probes: dict[str, dict] = {}

    async with Client(build_server(enable_writes=False), mode="legacy") as client:
        probes["memory"] = await probe_client(client)

    async with Client(stdio_parameters(), mode="legacy") as client:
        probes["stdio"] = await probe_client(client)

    http_app = build_server(enable_writes=False).streamable_http_app()
    async with serve_app(http_app) as port:
        url = f"http://127.0.0.1:{port}/mcp"
        async with Client(streamable_http_client(url), mode="legacy") as client:
            probes["streamable_http"] = await probe_client(client)

    sse_app = build_server(enable_writes=False).sse_app()
    async with serve_app(sse_app) as port:
        url = f"http://127.0.0.1:{port}/sse"
        async with Client(sse_client(url), mode="legacy") as client:
            probes["sse"] = await probe_client(client)

    baseline = probes["memory"]
    assert baseline["protocol_version"] in HANDSHAKE_PROTOCOL_VERSIONS
    assert baseline["tools"]
    assert any(
        resource[0] == "gramps://query-language"
        for resource in baseline["resources"]
    )
    assert "gramps_get_capabilities" in {
        tool["name"] for tool in baseline["tools"]
    }
    assert_no_stack_traces(baseline)

    for transport, probe in probes.items():
        assert probe["protocol_version"] == baseline["protocol_version"], transport
        assert probe["server_info"] == baseline["server_info"], transport
        assert probe["capabilities"] == baseline["capabilities"], transport
        assert probe["tools"] == baseline["tools"], transport
        assert probe["resources"] == baseline["resources"], transport
        assert probe["resource_templates"] == baseline["resource_templates"], transport
        assert probe["capability_summary"] == baseline["capability_summary"], transport
        assert probe["page1"] == baseline["page1"], transport
        assert probe["page2"] == baseline["page2"], transport
        assert probe["invalid_error"] is True, transport
        assert probe["invalid_args_error"] is True, transport
        assert probe["unknown_error"] is True, transport
        assert probe["resource_text"] == baseline["resource_text"], transport
        assert_no_stack_traces(probe)

    assert baseline["page2"]["items"][0]["primary_name"]["first_name"] == "Zoë"
    assert baseline["page1"]["items"][0]["primary_name"]["first_name"] == "Ada"
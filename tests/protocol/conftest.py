from __future__ import annotations

import logging

import pytest

from support.fake_gramps import FakeGrampsAPI, api_url, serve_http


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def _quiet_protocol_logs():
    logging.disable(logging.CRITICAL)
    yield
    logging.disable(logging.NOTSET)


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
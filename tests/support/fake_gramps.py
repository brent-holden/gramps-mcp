"""Reusable fake Gramps Web HTTP backend for hermetic tests."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

import httpx
from mcp import Client

from gramps_mcp.client import GrampsClient
from gramps_mcp.server import build_server
import gramps_mcp.server as server_module

Handler = Callable[[httpx.Request], httpx.Response]


def token_response(request: httpx.Request) -> httpx.Response | None:
    if request.url.path == "/api/token/":
        return httpx.Response(
            200, json={"access_token": "access", "refresh_token": "refresh"}
        )
    return None


def connect(monkeypatch, handler: Handler, *, writes: bool = False, admin: bool = False):
    """Connect an in-memory MCP client to a fake Gramps Web backend."""

    real_client = GrampsClient

    def factory(settings):
        return real_client(settings, transport=httpx.MockTransport(handler))

    monkeypatch.setattr(server_module, "GrampsClient", factory)
    return Client(build_server(enable_writes=writes, enable_admin=admin))


class FakeGrampsAPI:
    """Small stateful fake covering the read endpoints used by MCP tools."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, str, dict[str, Any]]] = []
        self.people = [
            {
                "_class": "Person",
                "handle": "p1",
                "gramps_id": "I0001",
                "gender": 1,
                "primary_name": {
                    "_class": "Name",
                    "first_name": "Ada",
                    "surname_list": [{"_class": "Surname", "surname": "Lovelace"}],
                },
                "private": False,
            },
            {
                "_class": "Person",
                "handle": "p2",
                "gramps_id": "I0002",
                "gender": 0,
                "primary_name": {
                    "_class": "Name",
                    "first_name": "Zoë",
                    "surname_list": [{"_class": "Surname", "surname": "Byron"}],
                },
                "private": False,
            },
        ]

    def handler(self, request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token is not None:
            return token
        path = request.url.path
        if request.method == "GET" and path == "/api/metadata/":
            return httpx.Response(
                200,
                json={
                    "gramps_webapi": {"version": "3.27.0"},
                    "gramps": {"version": "6.0.0"},
                },
            )
        if request.method == "GET" and path == "/api/people/":
            page = int(request.url.params.get("page", "1"))
            pagesize = int(request.url.params.get("pagesize", "20"))
            start = (page - 1) * pagesize
            return httpx.Response(
                200, json=self.people[start : start + pagesize]
            )
        if request.method == "GET" and path.startswith("/api/people/"):
            handle = path.rsplit("/", 1)[-1]
            for person in self.people:
                if person["handle"] == handle:
                    return httpx.Response(200, json=person)
            return httpx.Response(404, json={"error": "not found"})
        if request.method == "GET" and path == "/api/tree/":
            return httpx.Response(200, json={"name": "Fake Tree"})
        return httpx.Response(404, json={"error": "not found"})


class _ThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def serve_http(handler: Handler) -> tuple[str, Callable[[], None]]:
    """Serve a fake API on an ephemeral localhost port in a daemon thread."""

    class RequestHandler(BaseHTTPRequestHandler):
        def _handle(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            url = (
                f"http://127.0.0.1:{self.server.server_address[1]}{self.path}"  # type: ignore[index]
            )
            request = httpx.Request(
                self.command,
                url,
                headers=dict(self.headers.items()),
                content=body,
            )
            response = handler(request)
            payload = response.content
            self.send_response(response.status_code)
            for key, value in response.headers.items():
                if key.lower() not in {"content-length", "transfer-encoding"}:
                    self.send_header(key, value)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        do_GET = _handle
        do_POST = _handle
        do_PUT = _handle
        do_DELETE = _handle
        do_PATCH = _handle

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = _ThreadingHTTPServer(("127.0.0.1", 0), RequestHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def stop() -> None:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    return f"http://127.0.0.1:{server.server_port}", stop


def api_url(base: str) -> str:
    # GrampsClient joins the ``/api/...`` route onto the configured base URL.
    return base.rstrip("/")


def json_body(request: httpx.Request) -> dict[str, Any]:
    try:
        value = json.loads(request.content or b"{}")
    except json.JSONDecodeError:
        return {}
    return value if isinstance(value, dict) else {}


__all__ = [
    "FakeGrampsAPI",
    "api_url",
    "connect",
    "json_body",
    "serve_http",
    "token_response",
]
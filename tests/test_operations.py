from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from contextlib import contextmanager
from email.utils import formatdate
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import httpx
import pytest
from mcp import Client

import gramps_mcp.doctor as doctor_module
import gramps_mcp.server as server_module
import gramps_mcp.telemetry as telemetry_module
from gramps_mcp.cache import ResponseCache, cacheable_path, freeze_params
from gramps_mcp.client import GrampsClient
from gramps_mcp.compatibility import (
    LATEST_TESTED_API_VERSION,
    TESTED_API_VERSIONS,
    is_compatible,
    version_status,
    version_tuple,
)
from gramps_mcp.config import Settings, http_auth_config, load_settings
from gramps_mcp.extras_read import gramps_get_task, gramps_list_tasks
from gramps_mcp.http_auth import (
    CompositeTokenVerifier,
    IntrospectionTokenVerifier,
    JwtTokenVerifier,
    StaticTokenVerifier,
    build_http_auth,
)
from gramps_mcp.profiles import load_profile_registry, validate_api_url
from gramps_mcp.quality import wait_for_task
from gramps_mcp.server import build_server
from gramps_mcp.shared import tool_errors
from gramps_mcp.telemetry import (
    NullTelemetry,
    OTelTelemetry,
    _safe_attributes,
    configure_telemetry,
    reset_telemetry_for_tests,
)
from gramps_mcp.toolsets import CORE_TOOL_NAMES


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def gramps_env(monkeypatch, tmp_path):
    monkeypatch.setenv("GRAMPS_MCP_CONFIG", str(tmp_path / "missing.env"))
    monkeypatch.setenv("GRAMPS_API_URL", "http://gramps.test")
    monkeypatch.setenv("GRAMPS_USERNAME", "tester")
    monkeypatch.setenv("GRAMPS_PASSWORD", "secret")
    monkeypatch.setenv("GRAMPS_MCP_ENABLE_WRITES", "false")
    return tmp_path


def make_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "api_url": "http://gramps.test",
        "username": "tester",
        "password": "secret",
        "cache_ttl": 60.0,
    }
    values.update(overrides)
    return Settings(**values)


def token_response(request: httpx.Request) -> httpx.Response | None:
    if request.url.path == "/api/token/":
        return httpx.Response(
            200, json={"access_token": "access", "refresh_token": "refresh"}
        )
    return None


def connect(monkeypatch, handler, *, writes: bool = False, admin: bool = False):
    real_client = GrampsClient

    def factory(settings):
        return real_client(settings, transport=httpx.MockTransport(handler))

    monkeypatch.setattr(server_module, "GrampsClient", factory)
    return Client(
        build_server(
            enable_writes=writes,
            enable_admin=admin,
            toolsets=frozenset({"all"}),
        )
    )


def write_profiles(path: Path, payload: dict[str, Any]) -> Path:
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def profile_payload() -> dict[str, Any]:
    return {
        "default": "home",
        "profiles": {
            "home": {
                "api_url": "https://gramps.example.com/",
                "username": "reader",
                "password": "home-secret",
            },
            "archive": {
                "api_url": "http://localhost:5001",
                "access_token": "archive-token",
            },
        },
    }


# ---------------------------------------------------------------------------
# Response cache
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_cache_fresh_hit_and_parameter_keying():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        calls.append(str(request.url))
        return httpx.Response(200, json={"handle": "p1"})

    client = GrampsClient(
        make_settings(), transport=httpx.MockTransport(handler)
    )
    try:
        first = await client.get_json(
            "/api/people/p1", params={"profile": "self", "strip": "true"}
        )
        second = await client.get_json(
            "/api/people/p1", params={"strip": "true", "profile": "self"}
        )
        other = await client.get_json(
            "/api/people/p1", params={"profile": "all", "strip": "true"}
        )
    finally:
        await client.aclose()

    assert first == second == {"handle": "p1"}
    assert other == {"handle": "p1"}
    assert len(calls) == 2


@pytest.mark.anyio
async def test_cache_etag_revalidation_uses_304():
    clock = [0.0]
    seen_validators: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        seen_validators.append(request.headers.get("If-None-Match"))
        if request.headers.get("If-None-Match") == '"v1"':
            return httpx.Response(304, headers={"ETag": '"v1"'})
        return httpx.Response(
            200, json={"handle": "p1"}, headers={"ETag": '"v1"'}
        )

    client = GrampsClient(
        make_settings(), transport=httpx.MockTransport(handler)
    )
    client._cache = ResponseCache(
        ttl=60,
        max_entries=10,
        max_entry_bytes=1000,
        max_bytes=10000,
        clock=lambda: clock[0],
    )
    try:
        assert await client.get_json("/api/people/p1") == {"handle": "p1"}
        clock[0] = 61.0
        assert await client.get_json("/api/people/p1") == {"handle": "p1"}
        stats = await client.cache_stats()
    finally:
        await client.aclose()

    assert seen_validators == [None, '"v1"']
    assert stats["revalidations"] == 1
    assert stats["not_modified"] == 1


@pytest.mark.anyio
async def test_cache_last_modified_revalidation_and_full_refresh():
    clock = [0.0]
    validators: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        validators.append(request.headers.get("If-Modified-Since"))
        if request.headers.get("If-Modified-Since"):
            return httpx.Response(
                304, headers={"Last-Modified": "Wed, 01 Jan 2025 00:00:00 GMT"}
            )
        return httpx.Response(
            200,
            json={"handle": "p1"},
            headers={"Last-Modified": "Wed, 01 Jan 2025 00:00:00 GMT"},
        )

    client = GrampsClient(
        make_settings(), transport=httpx.MockTransport(handler)
    )
    client._cache = ResponseCache(
        ttl=10,
        max_entries=10,
        max_entry_bytes=1000,
        max_bytes=10000,
        clock=lambda: clock[0],
    )
    try:
        await client.get_json("/api/people/p1")
        clock[0] = 11.0
        assert await client.get_json("/api/people/p1") == {"handle": "p1"}
    finally:
        await client.aclose()
    assert validators[-1] == "Wed, 01 Jan 2025 00:00:00 GMT"


@pytest.mark.anyio
async def test_cache_stale_without_validators_refetches():
    clock = [0.0]
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        calls["count"] += 1
        return httpx.Response(200, json={"version": calls["count"]})

    client = GrampsClient(
        make_settings(), transport=httpx.MockTransport(handler)
    )
    client._cache = ResponseCache(
        ttl=10,
        max_entries=10,
        max_entry_bytes=1000,
        max_bytes=10000,
        clock=lambda: clock[0],
    )
    try:
        assert await client.get_json("/api/people/p1") == {"version": 1}
        clock[0] = 11.0
        assert await client.get_json("/api/people/p1") == {"version": 2}
    finally:
        await client.aclose()
    assert calls["count"] == 2


@pytest.mark.anyio
async def test_cache_preserves_total_and_allowlisted_headers():
    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        return httpx.Response(
            200,
            json=[{"handle": "p1"}],
            headers={
                "X-Total-Count": "1",
                "Content-Type": "application/json",
                "Set-Cookie": "session=secret",
                "X-Internal": "drop-me",
            },
        )

    client = GrampsClient(
        make_settings(), transport=httpx.MockTransport(handler)
    )
    try:
        first = await client.get_list("/api/people/")
        second = await client.get_list("/api/people/")
        raw = await client.get_response("/api/people/")
    finally:
        await client.aclose()

    assert first == second == {"items": [{"handle": "p1"}], "total": 1}
    assert raw.headers["X-Total-Count"] == "1"
    assert raw.headers["Content-Type"] == "application/json"
    assert "Set-Cookie" not in raw.headers
    assert "X-Internal" not in raw.headers


@pytest.mark.anyio
async def test_cache_no_store_vary_star_and_oversized_are_not_stored():
    responses = [
        httpx.Response(200, json={"n": 1}, headers={"Cache-Control": "no-store"}),
        httpx.Response(200, json={"n": 2}, headers={"Vary": "*"}),
        httpx.Response(200, content=b"x" * 2000),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        return responses.pop(0)

    client = GrampsClient(
        make_settings(cache_max_entry_bytes=1024),
        transport=httpx.MockTransport(handler),
    )
    try:
        for _ in range(3):
            await client.get_json("/api/people/p1")
        stats = await client.cache_stats()
    finally:
        await client.aclose()
    assert stats["stores"] == 0
    assert stats["entries"] == 0


@pytest.mark.anyio
async def test_cache_lru_and_total_byte_eviction():
    clock = [0.0]
    cache = ResponseCache(
        ttl=100,
        max_entries=2,
        max_entry_bytes=100,
        max_bytes=10,
        clock=lambda: clock[0],
    )
    assert await cache.put(("a",), httpx.Response(200, content=b"12345"))
    clock[0] = 1
    assert await cache.put(("b",), httpx.Response(200, content=b"67890"))
    clock[0] = 2
    # Refresh a, then insert c; b is least recently used and the byte budget
    # forces another eviction.
    assert (await cache.get(("a",))) is not None
    clock[0] = 3
    assert await cache.put(("c",), httpx.Response(200, content=b"abcde"))
    stats = await cache.stats()
    assert stats["entries"] <= 2
    assert stats["bytes"] <= 10
    assert stats["evictions"] >= 1


@pytest.mark.anyio
async def test_cache_disabled_and_explicit_bypass():
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        calls["count"] += 1
        return httpx.Response(200, json={"n": calls["count"]})

    disabled = GrampsClient(
        make_settings(cache_ttl=0), transport=httpx.MockTransport(handler)
    )
    try:
        await disabled.get_json("/api/people/p1")
        await disabled.get_json("/api/people/p1")
        assert (await disabled.cache_stats())["enabled"] is False
    finally:
        await disabled.aclose()

    calls["count"] = 0
    enabled = GrampsClient(
        make_settings(), transport=httpx.MockTransport(handler)
    )
    try:
        await enabled.get_json("/api/people/p1")
        await enabled.get_json("/api/people/p1")
        await enabled.get_json("/api/people/p1", use_cache=False)
    finally:
        await enabled.aclose()
    assert calls["count"] == 2


@pytest.mark.anyio
async def test_cache_write_invalidation_and_safe_posts():
    calls = {"get": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.method == "GET":
            calls["get"] += 1
            return httpx.Response(200, json={"n": calls["get"]})
        return httpx.Response(200, json={"ok": True})

    client = GrampsClient(
        make_settings(), transport=httpx.MockTransport(handler)
    )
    try:
        await client.get_json("/api/people/p1")
        await client.post_json("/api/people/query/", json={"limit": 1})
        await client.get_json("/api/people/p1")
        assert calls["get"] == 1  # safe POST did not invalidate

        await client.post_json("/api/people/", json={"handle": "p2"})
        await client.get_json("/api/people/p1")
        assert calls["get"] == 2  # mutating POST invalidated

        await client.put_json("/api/people/p1", json={"handle": "p1"})
        await client.get_json("/api/people/p1")
        assert calls["get"] == 3

        await client.delete_json("/api/people/p1")
        await client.get_json("/api/people/p1")
        assert calls["get"] == 4
        stats = await client.cache_stats()
    finally:
        await client.aclose()
    assert stats["invalidations"] == 3


@pytest.mark.anyio
async def test_cache_task_and_transaction_paths_bypass():
    calls = {"tasks": 0, "transactions": 0, "people": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.url.path.startswith("/api/tasks"):
            calls["tasks"] += 1
        elif request.url.path.startswith("/api/transactions"):
            calls["transactions"] += 1
        else:
            calls["people"] += 1
        return httpx.Response(200, json={"ok": True})

    client = GrampsClient(
        make_settings(), transport=httpx.MockTransport(handler)
    )
    try:
        for _ in range(2):
            await client.get_json("/api/tasks/abc")
            await client.get_json("/api/transactions/history/")
            await client.get_json("/api/people/p1")
    finally:
        await client.aclose()
    assert calls == {"tasks": 2, "transactions": 2, "people": 1}
    assert cacheable_path("/api/tasks/abc") is False
    assert cacheable_path("/api/transactions/history/") is False
    assert cacheable_path("/api/people/p1") is True


@pytest.mark.anyio
async def test_cache_stats_and_clear():
    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        return httpx.Response(200, json={"ok": True})

    client = GrampsClient(
        make_settings(), transport=httpx.MockTransport(handler)
    )
    try:
        await client.get_json("/api/people/p1")
        await client.get_json("/api/people/p1")
        stats = await client.cache_stats()
        assert stats["hits"] == 1
        assert stats["misses"] == 1
        assert stats["stores"] == 1
        await client.cache_clear()
        cleared = await client.cache_stats()
        assert cleared["entries"] == 0
        assert cleared["bytes"] == 0
    finally:
        await client.aclose()


def test_freeze_params_is_order_independent_and_type_aware():
    assert freeze_params({"a": 1, "b": [2, 3]}) == freeze_params(
        {"b": [2, 3], "a": 1}
    )
    assert freeze_params({"a": [1, 2]}) != freeze_params({"a": [2, 1]})
    assert freeze_params({"a": True}) != freeze_params({"a": 1})
    assert freeze_params(None) != freeze_params({})


@pytest.mark.anyio
async def test_wait_for_task_bypasses_and_clears_cache():
    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.url.path == "/api/tasks/task-1":
            return httpx.Response(200, json={"state": "SUCCESS"})
        return httpx.Response(200, json={"handle": "p1"})

    settings = make_settings()
    client = GrampsClient(
        settings, transport=httpx.MockTransport(handler)
    )
    ctx = SimpleNamespace(
        request_context=SimpleNamespace(
            lifespan_context={"client": client, "settings": settings}
        )
    )

    async def report_progress(*args, **kwargs):
        return None

    ctx.report_progress = report_progress
    try:
        await client.get_json("/api/people/p1")
        assert (await client.cache_stats())["entries"] == 1
        result = await wait_for_task(ctx, "task-1")
        assert result["state"] == "SUCCESS"
        assert (await client.cache_stats())["entries"] == 0
    finally:
        await client.aclose()


# ---------------------------------------------------------------------------
# Batch reads
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_get_many_respects_concurrency_limit_and_order():
    in_flight = 0
    max_in_flight = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal in_flight, max_in_flight
        if request.url.path == "/api/token/":
            return httpx.Response(200, json={"access_token": "access"})
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        await asyncio.sleep(0.01)
        in_flight -= 1
        handle = request.url.path.rsplit("/", 1)[-1]
        return httpx.Response(200, json={"handle": handle})

    client = GrampsClient(
        make_settings(max_concurrency=2),
        transport=httpx.MockTransport(handler),
    )
    try:
        requests = [(f"/api/people/p{i}", None) for i in range(6)]
        results = await client.get_many_json(requests, max_concurrency=2)
    finally:
        await client.aclose()

    assert max_in_flight <= 2
    assert [item.data["handle"] for item in results] == [
        f"p{i}" for i in range(6)
    ]
    assert all(item.ok for item in results)


@pytest.mark.anyio
async def test_get_many_partial_failure_and_cached_members():
    calls = {"p1": 0, "p2": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        handle = request.url.path.rsplit("/", 1)[-1]
        if handle == "missing":
            return httpx.Response(404, json={"message": "not found"})
        calls[handle] += 1
        return httpx.Response(200, json={"handle": handle})

    client = GrampsClient(
        make_settings(), transport=httpx.MockTransport(handler)
    )
    try:
        requests = [
            ("/api/people/p1", None),
            ("/api/people/missing", None),
            ("/api/people/p2", None),
        ]
        first = await client.get_many_json(requests)
        second = await client.get_many_json(requests)
    finally:
        await client.aclose()

    assert [item.ok for item in first] == [True, False, True]
    assert first[1].status_code == 404
    assert "Not found" in (first[1].error or "")
    assert [item.ok for item in second] == [True, False, True]
    assert calls == {"p1": 1, "p2": 1}


@pytest.mark.anyio
async def test_gramps_get_many_tool_shape_and_params(gramps_env, monkeypatch):
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        seen.append(request)
        handle = request.url.path.rsplit("/", 1)[-1]
        if handle == "bad":
            return httpx.Response(404, json={"message": "missing"})
        return httpx.Response(
            200,
            json={
                "handle": handle,
                "primary_name": {
                    "first_name": "Ada",
                    "surname_list": [{"surname": "Lovelace"}],
                },
            },
        )

    async with connect(monkeypatch, handler) as client:
        result = await client.call_tool(
            "gramps_get_many",
            {
                "object_type": "person",
                "handles": ["p1", "bad"],
                "profile": "self",
                "extend": "family",
                "backlinks": True,
                "concise": True,
            },
        )
    assert result.is_error is False
    payload = result.structured_content
    assert payload["requested"] == 2
    assert payload["succeeded"] == 1
    assert payload["failed"] == 1
    assert payload["results"][0]["handle"] == "p1"
    assert payload["results"][0]["ok"] is True
    assert payload["results"][0]["object"]["name"] == "Ada Lovelace"
    assert payload["results"][1]["ok"] is False
    assert payload["results"][1]["status_code"] == 404
    query = dict(seen[0].url.params)
    assert query["profile"] == "self"
    assert query["extend"] == "family"
    assert query["backlinks"] == "true"


@pytest.mark.anyio
async def test_gramps_get_many_batch_limit_and_empty_schema(
    gramps_env, monkeypatch
):
    monkeypatch.setenv("GRAMPS_MCP_BATCH_MAX_ITEMS", "2")

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        return httpx.Response(200, json={"handle": "p1"})

    async with connect(monkeypatch, handler) as client:
        too_many = await client.call_tool(
            "gramps_get_many",
            {"object_type": "person", "handles": ["p1", "p2", "p3"]},
        )
        empty = await client.call_tool(
            "gramps_get_many", {"object_type": "person", "handles": []}
        )
    assert too_many.is_error is True
    assert "GRAMPS_MCP_BATCH_MAX_ITEMS" in too_many.content[0].text
    assert empty.is_error is True
    assert "handles" in empty.content[0].text


# ---------------------------------------------------------------------------
# Connection profiles
# ---------------------------------------------------------------------------


def test_profile_registry_loads_and_hides_secrets(tmp_path):
    path = write_profiles(tmp_path / "profiles.json", profile_payload())
    registry = load_profile_registry(path)
    assert registry.names == ("archive", "home")
    assert registry.default == "home"
    home = registry.get("home")
    assert home is not None
    assert home.api_url == "https://gramps.example.com"
    assert home.password == "home-secret"
    assert "home-secret" not in repr(home)
    assert "archive-token" not in repr(registry.get("archive"))


def test_profile_legacy_env_only_configuration(gramps_env, monkeypatch):
    monkeypatch.setenv("GRAMPS_MCP_PROFILES_FILE", str(gramps_env / "none.json"))
    monkeypatch.delenv("GRAMPS_MCP_PROFILE", raising=False)
    settings = load_settings()
    assert settings.profile_name is None
    assert settings.available_profiles == ()
    assert settings.api_url == "http://gramps.test"


def test_diff_settings_from_environment(gramps_env, monkeypatch):
    monkeypatch.setenv("GRAMPS_MCP_DIFF_DIR", str(gramps_env / "diffs"))
    monkeypatch.setenv("GRAMPS_MCP_DIFF_MAX_BYTES", "1048576")
    monkeypatch.setenv("GRAMPS_MCP_DIFF_MAX_RECORDS", "1234")
    monkeypatch.setenv("GRAMPS_MCP_DIFF_MAX_CHANGES", "2345")
    monkeypatch.setenv("GRAMPS_MCP_DIFF_MAX_SESSIONS", "34")
    monkeypatch.setenv("GRAMPS_MCP_DIFF_MAX_APPLY_CHANGES", "45")
    monkeypatch.setenv("GRAMPS_MCP_DIFF_RETENTION_DAYS", "7")
    monkeypatch.setenv("GRAMPS_MCP_DIFF_FUZZY_THRESHOLD", "0.8")
    monkeypatch.setenv("GRAMPS_MCP_DIFF_AUTO_MATCH_THRESHOLD", "0.95")
    monkeypatch.setenv("GRAMPS_MCP_DIFF_MATCH_MARGIN", "0.1")
    monkeypatch.setenv("GRAMPS_MCP_DIFF_MAX_CANDIDATES", "5")
    monkeypatch.setenv("GRAMPS_MCP_DIFF_DELETION_MIN_MATCH_RATIO", "0.75")
    monkeypatch.setenv(
        "GRAMPS_MCP_DIFF_ALLOWED_PROFILES", "home, archive"
    )
    monkeypatch.setenv("GRAMPS_MCP_DIFF_ALLOW_DELETIONS", "true")

    settings = load_settings()
    assert settings.diff_dir == gramps_env / "diffs"
    assert settings.diff_max_bytes == 1048576
    assert settings.diff_max_records == 1234
    assert settings.diff_max_changes == 2345
    assert settings.diff_max_sessions == 34
    assert settings.diff_max_apply_changes == 45
    assert settings.diff_retention_days == 7
    assert settings.diff_fuzzy_threshold == 0.8
    assert settings.diff_auto_match_threshold == 0.95
    assert settings.diff_match_margin == 0.1
    assert settings.diff_max_candidates == 5
    assert settings.diff_deletion_min_match_ratio == 0.75
    assert settings.diff_allowed_profiles == ("home", "archive")
    assert settings.diff_allow_deletions is True


def test_diff_audit_arguments_are_safe_and_redacted():
    from gramps_mcp.audit import _safe_arguments

    safe = _safe_arguments(
        {
            "session_id": "diff_0123456789abcdef",
            "change_ids": ["chg_0123456789abcdef"],
            "plan_hash": "sha256:abc",
            "allow_deletions": True,
            "resolutions": [
                {"change_id": "chg_0123456789abcdef", "value": "secret"}
            ],
            "data": {"text": "private payload"},
            "unexpected": "drop me",
        }
    )
    assert safe == {
        "session_id": "diff_0123456789abcdef",
        "change_ids": ["chg_0123456789abcdef"],
        "plan_hash": "sha256:abc",
        "allow_deletions": True,
        "resolutions": "<redacted>",
        "data": "<redacted>",
    }
    assert "secret" not in json.dumps(safe)


def test_profile_selection_precedence(gramps_env, monkeypatch):
    path = write_profiles(gramps_env / "profiles.json", profile_payload())
    monkeypatch.setenv("GRAMPS_MCP_PROFILES_FILE", str(path))

    monkeypatch.delenv("GRAMPS_MCP_PROFILE", raising=False)
    assert load_settings().profile_name == "home"

    monkeypatch.setenv("GRAMPS_MCP_PROFILE", "archive")
    assert load_settings().profile_name == "archive"
    assert load_settings(profile="home").profile_name == "home"


def test_profile_unknown_and_missing_file_errors(gramps_env, monkeypatch):
    missing = gramps_env / "missing-profiles.json"
    monkeypatch.setenv("GRAMPS_MCP_PROFILES_FILE", str(missing))
    with pytest.raises(ValueError, match="no profile file"):
        load_settings(profile="home")

    path = write_profiles(gramps_env / "profiles.json", profile_payload())
    monkeypatch.setenv("GRAMPS_MCP_PROFILES_FILE", str(path))
    with pytest.raises(ValueError, match="Available profiles: archive, home"):
        load_settings(profile="unknown")


def test_profile_invalid_files_do_not_leak_secrets(gramps_env):
    cases = [
        ("{not json", "invalid JSON"),
        (
            json.dumps(
                {
                    "profiles": {
                        "Bad Name": {
                            "api_url": "http://example.com",
                            "password": "super-secret-value",
                        }
                    }
                }
            ),
            "profile name",
        ),
        (
            json.dumps(
                {
                    "default": "missing",
                    "profiles": {
                        "home": {
                            "api_url": "http://example.com",
                            "password": "super-secret-value",
                        }
                    },
                }
            ),
            "default profile",
        ),
        (
            json.dumps(
                {
                    "profiles": {
                        "home": {
                            "api_url": "ftp://example.com",
                            "password": "super-secret-value",
                        }
                    }
                }
            ),
            "api_url",
        ),
        (
            json.dumps(
                {
                    "profiles": {
                        "home": {
                            "api_url": "http://example.com",
                            "password": "super-secret-value",
                            "unknown": "super-secret-value",
                        }
                    }
                }
            ),
            "unknown",
        ),
    ]
    for index, (content, expected) in enumerate(cases):
        path = gramps_env / f"invalid-{index}.json"
        path.write_text(content, encoding="utf-8")
        with pytest.raises(ValueError) as caught:
            load_profile_registry(path)
        message = str(caught.value)
        assert expected in message
        assert "super-secret-value" not in message


def test_profile_permission_warning_and_example_file(tmp_path):
    example = Path(__file__).parent.parent / "profiles.example.json"
    registry = load_profile_registry(example)
    assert "home" in registry.names
    assert "archive" in registry.names

    path = write_profiles(tmp_path / "profiles.json", profile_payload())
    path.chmod(0o644)
    warned = load_profile_registry(path)
    if os.name == "posix":
        assert warned.permission_warning is not None
        assert "chmod 600" in warned.permission_warning
    path.chmod(0o600)
    assert load_profile_registry(path).permission_warning is None


@pytest.mark.anyio
async def test_capabilities_reports_profile_cache_telemetry_and_auth(
    gramps_env, monkeypatch
):
    path = write_profiles(gramps_env / "profiles.json", profile_payload())
    monkeypatch.setenv("GRAMPS_MCP_PROFILES_FILE", str(path))
    monkeypatch.setenv("GRAMPS_MCP_PROFILE", "archive")
    monkeypatch.setenv("GRAMPS_MCP_HTTP_TOKEN", "static-token")
    monkeypatch.setenv("GRAMPS_MCP_DIFF_DIR", str(gramps_env / "diffs"))
    monkeypatch.setenv("GRAMPS_MCP_DIFF_ALLOW_DELETIONS", "true")
    monkeypatch.setenv("GRAMPS_MCP_DIFF_ALLOWED_PROFILES", "archive,home")

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        return httpx.Response(404, json={})

    async with connect(monkeypatch, handler) as client:
        result = await client.call_tool("gramps_get_capabilities", {})
    payload = result.structured_content
    assert payload["profile"] == "archive"
    assert payload["available_profiles"] == ["archive", "home"]
    assert payload["http_auth"] == {
        "mode": "static",
        "required_scopes": ["gramps"],
    }
    assert payload["diff"] == {
        "directory": str(gramps_env / "diffs"),
        "max_records": 50_000,
        "max_changes": 100_000,
        "max_apply_changes": 5_000,
        "allow_deletions": True,
        "allowed_profiles": ["archive", "home"],
    }
    assert payload["cache"]["enabled"] is False  # conftest sets TTL 0
    assert payload["telemetry"] == {
        "enabled": False,
        "service_name": "gramps-mcp",
    }
    assert payload["api_compatibility"]["latest_tested"] == (
        LATEST_TESTED_API_VERSION
    )
    assert payload["api_compatibility"]["tested"] == list(TESTED_API_VERSIONS)


@pytest.mark.anyio
async def test_doctor_all_profiles(gramps_env, monkeypatch):
    path = write_profiles(gramps_env / "profiles.json", profile_payload())
    path.chmod(0o600)
    monkeypatch.setenv("GRAMPS_MCP_PROFILES_FILE", str(path))
    diff_dir = gramps_env / "diffs"
    (diff_dir / "diff_0123456789abcdef").mkdir(parents=True)
    monkeypatch.setenv("GRAMPS_MCP_DIFF_DIR", str(diff_dir))
    seen_hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/token/":
            return httpx.Response(
                200, json={"access_token": "access", "refresh_token": "refresh"}
            )
        if request.url.path == "/api/metadata/":
            seen_hosts.append(request.url.host)
            return httpx.Response(
                200,
                json={
                    "gramps_webapi": {"version": "3.27.2"},
                    "gramps": {"version": "6.0.8"},
                },
            )
        return httpx.Response(404, json={})

    real_client = GrampsClient

    def factory(settings):
        return real_client(settings, transport=httpx.MockTransport(handler))

    monkeypatch.setattr(doctor_module, "GrampsClient", factory)
    result = await doctor_module._check(all_profiles=True)
    assert result["ok"] is True
    assert set(result["profiles"]) == {"archive", "home"}
    assert result["profiles"]["home"]["version_match"] is True
    assert result["profiles"]["home"]["compatible"] is True
    assert result["profiles"]["home"]["version_status"] == "tested"
    assert result["profiles"]["home"]["tested_api_versions"] == list(
        TESTED_API_VERSIONS
    )
    assert result["profiles"]["archive"]["profile"] == "archive"
    home = result["profiles"]["home"]
    assert home["diff_dir"] == str(diff_dir)
    assert home["diff_dir_exists"] is True
    assert home["diff_sessions"] == 1
    assert home["diff"]["allow_deletions"] is False
    assert seen_hosts == ["localhost", "gramps.example.com"]


def test_cli_profile_listing_and_selection(gramps_env, monkeypatch, capsys):
    path = write_profiles(gramps_env / "profiles.json", profile_payload())
    path.chmod(0o600)
    monkeypatch.setenv("GRAMPS_MCP_PROFILES_FILE", str(path))
    monkeypatch.setattr(
        "sys.argv", ["gramps-mcp", "--list-profiles"]
    )
    server_module.main()
    output = capsys.readouterr().out
    assert "home" in output
    assert "archive" in output
    assert str(path) in output
    assert "home-secret" not in output

    run_calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        server_module, "build_server", lambda **kwargs: server_module.mcp
    )
    monkeypatch.setattr(
        server_module.mcp,
        "run",
        lambda **kwargs: run_calls.append(kwargs),
    )
    monkeypatch.setattr(
        "sys.argv", ["gramps-mcp", "--profile", "archive"]
    )
    server_module.main()
    assert os.environ["GRAMPS_MCP_PROFILE"] == "archive"
    assert run_calls and run_calls[0]["transport"] == "stdio"

    monkeypatch.setattr(
        "sys.argv", ["gramps-mcp", "--profile", "unknown"]
    )
    with pytest.raises(SystemExit) as caught:
        server_module.main()
    assert caught.value.code == 2


# ---------------------------------------------------------------------------
# HTTP authentication
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_static_token_verifier_supports_scopes_and_non_ascii():
    verifier = StaticTokenVerifier(
        "tökén", scopes=["gramps", "read"], client_id="static-client"
    )
    accepted = await verifier.verify_token("tökén")
    assert accepted is not None
    assert accepted.client_id == "static-client"
    assert accepted.scopes == ["gramps", "read"]
    assert await verifier.verify_token("wrong") is None
    assert await verifier.verify_token("") is None


@pytest.mark.anyio
async def test_introspection_active_token_and_request_shape():
    clock = [1000.0]
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json={
                "active": True,
                "scope": "gramps read",
                "exp": 4600,
                "iss": "https://idp.example.com",
                "sub": "user-1",
                "client_id": "client-1",
                "aud": ["https://other.example.com", "https://mcp.example.com"],
            },
        )

    verifier = IntrospectionTokenVerifier(
        "https://idp.example.com/introspect",
        client_id="mcp-client",
        client_secret="mcp-secret",
        issuer_url="https://idp.example.com",
        resource_url="https://mcp.example.com",
        cache_ttl=60,
        transport=httpx.MockTransport(handler),
        clock=lambda: clock[0],
    )
    try:
        token = await verifier.verify_token("opaque-token")
    finally:
        await verifier.aclose()

    assert token is not None
    assert token.client_id == "client-1"
    assert token.scopes == ["gramps", "read"]
    assert token.expires_at == 4600
    assert token.subject == "user-1"
    assert token.resource == "https://mcp.example.com"
    assert token.claims == {
        "iss": "https://idp.example.com",
        "sub": "user-1",
        "aud": ["https://other.example.com", "https://mcp.example.com"],
        "auth_method": "introspection",
    }

    request = seen[0]
    assert request.url == "https://idp.example.com/introspect"
    form = request.content.decode()
    assert "token=opaque-token" in form
    assert "token_type_hint=access_token" in form
    assert request.headers["Authorization"].startswith("Basic ")


@pytest.mark.anyio
async def test_introspection_client_secret_post_and_none():
    bodies: list[str] = []
    auth_headers: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(request.content.decode())
        auth_headers.append(request.headers.get("Authorization"))
        return httpx.Response(200, json={"active": True, "sub": "user"})

    post_verifier = IntrospectionTokenVerifier(
        "https://idp.example.com/introspect",
        client_id="client",
        client_secret="secret",
        auth_method="client_secret_post",
        transport=httpx.MockTransport(handler),
    )
    none_verifier = IntrospectionTokenVerifier(
        "https://idp.example.com/introspect",
        auth_method="none",
        transport=httpx.MockTransport(handler),
    )
    try:
        assert await post_verifier.verify_token("one") is not None
        assert await none_verifier.verify_token("two") is not None
    finally:
        await post_verifier.aclose()
        await none_verifier.aclose()

    assert "client_id=client" in bodies[0]
    assert "client_secret=secret" in bodies[0]
    assert auth_headers[0] is None
    assert "client_id" not in bodies[1]
    assert auth_headers[1] is None


@pytest.mark.anyio
async def test_introspection_failures_return_none():
    clock = [1000.0]
    cases = [
        (200, {"active": False}),
        (500, {"active": True}),
        (200, {"active": True, "exp": 999}),
        (200, {"active": True, "iss": "https://wrong.example.com"}),
    ]
    for status_code, payload in cases:
        calls = {"count": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["count"] += 1
            return httpx.Response(status_code, json=payload)

        verifier = IntrospectionTokenVerifier(
            "https://idp.example.com/introspect",
            auth_method="none",
            issuer_url="https://idp.example.com",
            transport=httpx.MockTransport(handler),
            clock=lambda: clock[0],
        )
        try:
            assert await verifier.verify_token("token") is None
        finally:
            await verifier.aclose()
        if status_code == 500:
            assert calls["count"] == 2  # one retry

    def malformed(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"not-json")

    verifier = IntrospectionTokenVerifier(
        "https://idp.example.com/introspect",
        auth_method="none",
        transport=httpx.MockTransport(malformed),
        clock=lambda: clock[0],
    )
    try:
        assert await verifier.verify_token("token") is None
    finally:
        await verifier.aclose()


@pytest.mark.anyio
async def test_introspection_scope_and_audience_variants():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "active": True,
                "scp": ["read", "write"],
                "aud": "https://mcp.example.com",
            },
        )

    verifier = IntrospectionTokenVerifier(
        "https://idp.example.com/introspect",
        auth_method="none",
        transport=httpx.MockTransport(handler),
    )
    try:
        token = await verifier.verify_token("token")
    finally:
        await verifier.aclose()
    assert token is not None
    assert token.scopes == ["read", "write"]
    assert token.resource == "https://mcp.example.com"


@pytest.mark.anyio
async def test_introspection_positive_and_negative_caching():
    clock = [1000.0]
    calls = {"active": 0, "inactive": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        form = request.content.decode()
        if "token=good" in form:
            calls["active"] += 1
            return httpx.Response(
                200, json={"active": True, "exp": 5000, "scope": "gramps"}
            )
        calls["inactive"] += 1
        return httpx.Response(200, json={"active": False})

    verifier = IntrospectionTokenVerifier(
        "https://idp.example.com/introspect",
        auth_method="none",
        cache_ttl=60,
        transport=httpx.MockTransport(handler),
        clock=lambda: clock[0],
    )
    try:
        assert await verifier.verify_token("good") is not None
        assert await verifier.verify_token("good") is not None
        assert calls["active"] == 1
        clock[0] += 61
        assert await verifier.verify_token("good") is not None
        assert calls["active"] == 2

        assert await verifier.verify_token("bad") is None
        assert await verifier.verify_token("bad") is None
        assert calls["inactive"] == 1
        clock[0] += 6
        assert await verifier.verify_token("bad") is None
        assert calls["inactive"] == 2
    finally:
        await verifier.aclose()


@pytest.mark.anyio
async def test_composite_verifier_static_first_then_introspection():
    calls = {"introspection": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["introspection"] += 1
        if "token=opaque-token" in request.content.decode():
            return httpx.Response(200, json={"active": True, "sub": "opaque"})
        return httpx.Response(200, json={"active": False})

    introspection = IntrospectionTokenVerifier(
        "https://idp.example.com/introspect",
        auth_method="none",
        transport=httpx.MockTransport(handler),
    )
    composite = CompositeTokenVerifier(
        [StaticTokenVerifier("static-token"), introspection]
    )
    try:
        static = await composite.verify_token("static-token")
        opaque = await composite.verify_token("opaque-token")
        rejected = await composite.verify_token("bad-token")
    finally:
        await composite.aclose()

    assert static is not None
    assert static.client_id == "gramps-mcp"
    assert opaque is not None
    assert opaque.subject == "opaque"
    assert rejected is None
    assert calls["introspection"] == 2


def test_build_http_auth_settings_and_composite():
    from gramps_mcp.config import HttpAuthConfig

    config = HttpAuthConfig(
        token="static",
        issuer_url="https://idp.example.com",
        resource_url="https://mcp.example.com",
        required_scopes=("gramps", "read"),
        introspection_url="https://idp.example.com/introspect",
        introspection_client_id="client",
        introspection_client_secret="secret",
    )
    auth_settings, verifier = build_http_auth(config)
    assert str(auth_settings.issuer_url).rstrip("/") == "https://idp.example.com"
    assert (
        str(auth_settings.resource_server_url).rstrip("/")
        == "https://mcp.example.com"
    )
    assert auth_settings.required_scopes == ["gramps", "read"]
    assert isinstance(verifier, CompositeTokenVerifier)


def test_http_auth_config_modes_and_validation(monkeypatch):
    for name in (
        "GRAMPS_MCP_HTTP_TOKEN",
        "GRAMPS_MCP_HTTP_ISSUER_URL",
        "GRAMPS_MCP_HTTP_RESOURCE_URL",
        "GRAMPS_MCP_HTTP_INTROSPECTION_URL",
        "GRAMPS_MCP_HTTP_INTROSPECTION_CLIENT_ID",
        "GRAMPS_MCP_HTTP_INTROSPECTION_CLIENT_SECRET",
        "GRAMPS_MCP_HTTP_INTROSPECTION_AUTH_METHOD",
        "GRAMPS_MCP_HTTP_REQUIRED_SCOPES",
    ):
        monkeypatch.delenv(name, raising=False)

    monkeypatch.setenv("GRAMPS_MCP_HTTP_TOKEN", "static")
    static = http_auth_config()
    assert static.mode == "static"
    assert static.required_scopes == ("gramps",)

    monkeypatch.delenv("GRAMPS_MCP_HTTP_TOKEN")
    monkeypatch.setenv(
        "GRAMPS_MCP_HTTP_INTROSPECTION_URL",
        "https://idp.example.com/introspect",
    )
    monkeypatch.setenv("GRAMPS_MCP_HTTP_ISSUER_URL", "https://idp.example.com")
    monkeypatch.setenv(
        "GRAMPS_MCP_HTTP_RESOURCE_URL", "https://mcp.example.com"
    )
    monkeypatch.setenv("GRAMPS_MCP_HTTP_INTROSPECTION_CLIENT_ID", "client")
    monkeypatch.setenv("GRAMPS_MCP_HTTP_INTROSPECTION_CLIENT_SECRET", "secret")
    introspection = http_auth_config()
    assert introspection.mode == "introspection"
    assert introspection.required_scopes == ()

    monkeypatch.setenv("GRAMPS_MCP_HTTP_TOKEN", "static")
    assert http_auth_config().mode == "static+introspection"

    monkeypatch.setenv(
        "GRAMPS_MCP_HTTP_INTROSPECTION_URL", "http://example.com/introspect"
    )
    with pytest.raises(ValueError, match="HTTPS"):
        http_auth_config()

    monkeypatch.setenv(
        "GRAMPS_MCP_HTTP_INTROSPECTION_URL", "http://localhost:8080/introspect"
    )
    assert http_auth_config().introspection_url is not None

    monkeypatch.delenv("GRAMPS_MCP_HTTP_ISSUER_URL")
    with pytest.raises(ValueError, match="ISSUER"):
        http_auth_config()

    monkeypatch.setenv("GRAMPS_MCP_HTTP_ISSUER_URL", "https://idp.example.com")
    monkeypatch.setenv(
        "GRAMPS_MCP_HTTP_INTROSPECTION_AUTH_METHOD", "invalid"
    )
    with pytest.raises(ValueError, match="AUTH_METHOD"):
        http_auth_config()

    monkeypatch.setenv(
        "GRAMPS_MCP_HTTP_INTROSPECTION_AUTH_METHOD", "client_secret_basic"
    )
    monkeypatch.delenv("GRAMPS_MCP_HTTP_INTROSPECTION_CLIENT_SECRET")
    with pytest.raises(ValueError, match="CLIENT_ID"):
        http_auth_config()

    monkeypatch.setenv("GRAMPS_MCP_HTTP_INTROSPECTION_CLIENT_SECRET", "secret")
    monkeypatch.setenv("GRAMPS_MCP_HTTP_REQUIRED_SCOPES", "bad scope")
    with pytest.raises(ValueError, match="invalid scope"):
        http_auth_config()


def test_http_auth_config_jwt_modes_and_validation(monkeypatch):
    monkeypatch.setenv("GRAMPS_API_URL", "https://gramps.example.com")
    monkeypatch.setenv("GRAMPS_USERNAME", "test-user")
    monkeypatch.setenv("GRAMPS_PASSWORD", "test-password")
    for name in (
        "GRAMPS_MCP_HTTP_TOKEN",
        "GRAMPS_MCP_HTTP_INTROSPECTION_URL",
        "GRAMPS_MCP_HTTP_INTROSPECTION_CLIENT_ID",
        "GRAMPS_MCP_HTTP_INTROSPECTION_CLIENT_SECRET",
        "GRAMPS_MCP_HTTP_ISSUER_URL",
        "GRAMPS_MCP_HTTP_RESOURCE_URL",
        "GRAMPS_MCP_HTTP_JWT_ENABLED",
        "GRAMPS_MCP_HTTP_OIDC_DISCOVERY_URL",
        "GRAMPS_MCP_HTTP_JWKS_URL",
        "GRAMPS_MCP_HTTP_JWT_ALGORITHMS",
        "GRAMPS_MCP_HTTP_JWT_AUDIENCE",
        "GRAMPS_MCP_HTTP_REQUIRED_SCOPES",
    ):
        monkeypatch.delenv(name, raising=False)

    monkeypatch.setenv("GRAMPS_MCP_HTTP_JWT_ENABLED", "true")
    monkeypatch.setenv(
        "GRAMPS_MCP_HTTP_ISSUER_URL", "https://idp.example.com"
    )
    monkeypatch.setenv(
        "GRAMPS_MCP_HTTP_RESOURCE_URL", "https://mcp.example.com"
    )
    config = http_auth_config()
    assert config.enabled is True
    assert config.mode == "jwt"
    assert config.jwt_discovery_url == (
        "https://idp.example.com/.well-known/openid-configuration"
    )
    assert config.jwt_audience_value == "https://mcp.example.com"
    assert config.required_scopes == ("gramps",)
    assert load_settings().http_auth_mode == "jwt"

    monkeypatch.setenv("GRAMPS_MCP_HTTP_TOKEN", "static")
    assert http_auth_config().mode == "static+jwt"
    monkeypatch.delenv("GRAMPS_MCP_HTTP_TOKEN")

    monkeypatch.setenv(
        "GRAMPS_MCP_HTTP_INTROSPECTION_URL",
        "https://idp.example.com/introspect",
    )
    monkeypatch.setenv(
        "GRAMPS_MCP_HTTP_INTROSPECTION_CLIENT_ID", "client"
    )
    monkeypatch.setenv(
        "GRAMPS_MCP_HTTP_INTROSPECTION_CLIENT_SECRET", "secret"
    )
    assert http_auth_config().mode == "introspection+jwt"
    monkeypatch.setenv("GRAMPS_MCP_HTTP_TOKEN", "static")
    assert (
        http_auth_config().mode == "static+introspection+jwt"
    )

    monkeypatch.setenv("GRAMPS_MCP_HTTP_JWT_ALGORITHMS", "HS256")
    with pytest.raises(ValueError, match="asymmetric"):
        http_auth_config()
    monkeypatch.setenv("GRAMPS_MCP_HTTP_JWT_ALGORITHMS", "none")
    with pytest.raises(ValueError, match="asymmetric"):
        http_auth_config()
    monkeypatch.setenv(
        "GRAMPS_MCP_HTTP_JWT_ALGORITHMS", "RS256, ES256"
    )
    assert http_auth_config().jwt_algorithms == ("RS256", "ES256")


def test_settings_http_auth_mode_jwt_composites():
    assert make_settings().http_auth_mode == "none"
    assert make_settings(http_jwt_enabled=True).http_auth_mode == "jwt"
    assert (
        make_settings(
            http_token="static", http_jwt_enabled=True
        ).http_auth_mode
        == "static+jwt"
    )
    assert (
        make_settings(
            http_introspection_url="https://idp.example.com/introspect",
            http_jwt_enabled=True,
        ).http_auth_mode
        == "introspection+jwt"
    )
    assert (
        make_settings(
            http_token="static",
            http_introspection_url="https://idp.example.com/introspect",
            http_jwt_enabled=True,
        ).http_auth_mode
        == "static+introspection+jwt"
    )


def test_http_auth_config_jwt_endpoints_and_cache_settings(monkeypatch):
    for name in (
        "GRAMPS_MCP_HTTP_TOKEN",
        "GRAMPS_MCP_HTTP_INTROSPECTION_URL",
        "GRAMPS_MCP_HTTP_OIDC_DISCOVERY_URL",
        "GRAMPS_MCP_HTTP_JWKS_URL",
        "GRAMPS_MCP_HTTP_JWT_AUDIENCE",
        "GRAMPS_MCP_HTTP_CLOCK_SKEW",
        "GRAMPS_MCP_HTTP_JWKS_CACHE_TTL",
        "GRAMPS_MCP_HTTP_JWKS_MIN_REFRESH_INTERVAL",
        "GRAMPS_MCP_HTTP_JWKS_NEGATIVE_TTL",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GRAMPS_MCP_HTTP_JWT_ENABLED", "true")
    monkeypatch.setenv(
        "GRAMPS_MCP_HTTP_ISSUER_URL", "https://idp.example.com"
    )
    monkeypatch.setenv(
        "GRAMPS_MCP_HTTP_RESOURCE_URL", "https://mcp.example.com"
    )
    monkeypatch.setenv(
        "GRAMPS_MCP_HTTP_JWKS_URL", "https://idp.example.com/jwks"
    )
    monkeypatch.setenv("GRAMPS_MCP_HTTP_CLOCK_SKEW", "12.5")
    monkeypatch.setenv("GRAMPS_MCP_HTTP_JWKS_CACHE_TTL", "120")
    monkeypatch.setenv("GRAMPS_MCP_HTTP_JWKS_MIN_REFRESH_INTERVAL", "7")
    monkeypatch.setenv("GRAMPS_MCP_HTTP_JWKS_NEGATIVE_TTL", "9")

    config = http_auth_config()
    assert config.jwks_url == "https://idp.example.com/jwks"
    assert config.jwt_clock_skew == 12.5
    assert config.jwks_cache_ttl == 120.0
    assert config.jwks_min_refresh_interval == 7.0
    assert config.jwks_negative_ttl == 9.0
    # Discovery remains the default when only an explicit JWKS URL is set.
    assert config.jwt_discovery_url == (
        "https://idp.example.com/.well-known/openid-configuration"
    )

    monkeypatch.setenv(
        "GRAMPS_MCP_HTTP_JWKS_URL", "http://idp.example.com/jwks"
    )
    with pytest.raises(ValueError, match="HTTPS"):
        http_auth_config()

    monkeypatch.setenv(
        "GRAMPS_MCP_HTTP_JWKS_URL", "https://idp.example.com/jwks"
    )
    monkeypatch.setenv(
        "GRAMPS_MCP_HTTP_OIDC_DISCOVERY_URL",
        "http://idp.example.com/.well-known/openid-configuration",
    )
    with pytest.raises(ValueError, match="HTTPS"):
        http_auth_config()


def test_build_server_jwt_overrides_ignore_whitespace_env(monkeypatch):
    monkeypatch.setenv("GRAMPS_MCP_HTTP_JWT_ENABLED", "true")
    monkeypatch.setenv(
        "GRAMPS_MCP_HTTP_ISSUER_URL", "https://old.example.com"
    )
    monkeypatch.setenv(
        "GRAMPS_MCP_HTTP_RESOURCE_URL",
        "https://old-resource.example.com",
    )
    monkeypatch.setenv("GRAMPS_MCP_HTTP_OIDC_DISCOVERY_URL", "   ")
    monkeypatch.setenv("GRAMPS_MCP_HTTP_JWT_AUDIENCE", "   ")

    server = build_server(
        enable_writes=False,
        http_issuer_url="https://new.example.com",
        http_resource_url="https://new-resource.example.com",
        transport="streamable-http",
    )
    verifier = server._token_verifier
    assert isinstance(verifier, JwtTokenVerifier)
    assert verifier._issuer == "https://new.example.com"
    assert verifier._discovery_url == (
        "https://new.example.com/.well-known/openid-configuration"
    )
    assert verifier._audience == ("https://new-resource.example.com",)


def test_build_http_auth_jwt_only_and_composite_order():
    from gramps_mcp.config import HttpAuthConfig

    jwt_only = HttpAuthConfig(
        jwt_enabled=True,
        issuer_url="https://idp.example.com",
        resource_url="https://mcp.example.com",
    )
    _, verifier = build_http_auth(jwt_only)
    assert isinstance(verifier, JwtTokenVerifier)

    composite_config = HttpAuthConfig(
        token="static",
        jwt_enabled=True,
        issuer_url="https://idp.example.com",
        resource_url="https://mcp.example.com",
    )
    _, composite = build_http_auth(composite_config)
    assert isinstance(composite, CompositeTokenVerifier)
    assert isinstance(composite._verifiers[0], StaticTokenVerifier)
    assert isinstance(composite._verifiers[1], JwtTokenVerifier)


@pytest.mark.anyio
async def test_capabilities_reports_jwt_only_auth(gramps_env, monkeypatch):
    monkeypatch.setenv("GRAMPS_MCP_HTTP_JWT_ENABLED", "true")
    monkeypatch.setenv(
        "GRAMPS_MCP_HTTP_ISSUER_URL", "https://idp.example.com"
    )
    monkeypatch.setenv(
        "GRAMPS_MCP_HTTP_RESOURCE_URL", "https://mcp.example.com"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        return httpx.Response(404, json={})

    async with connect(monkeypatch, handler) as client:
        result = await client.call_tool("gramps_get_capabilities", {})
    assert result.structured_content["http_auth"] == {
        "mode": "jwt",
        "required_scopes": ["gramps"],
    }


@pytest.mark.anyio
async def test_doctor_reports_jwt_only_auth(gramps_env, monkeypatch):
    monkeypatch.setenv("GRAMPS_MCP_HTTP_JWT_ENABLED", "true")
    monkeypatch.setenv(
        "GRAMPS_MCP_HTTP_ISSUER_URL", "https://idp.example.com"
    )
    monkeypatch.setenv(
        "GRAMPS_MCP_HTTP_RESOURCE_URL", "https://mcp.example.com"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.url.path == "/api/metadata/":
            return httpx.Response(
                200,
                json={
                    "gramps_webapi": {"version": "3.27.2"},
                    "gramps": {"version": "6.0.8"},
                },
            )
        return httpx.Response(404, json={})

    real_client = GrampsClient

    def factory(settings):
        return real_client(settings, transport=httpx.MockTransport(handler))

    monkeypatch.setattr(doctor_module, "GrampsClient", factory)
    result = await doctor_module._check()
    assert result["http_auth"] == {
        "mode": "jwt",
        "required_scopes": ["gramps"],
    }


@pytest.mark.anyio
async def test_introspection_does_not_log_tokens(caplog):
    caplog.set_level(logging.DEBUG)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"active": True})

    verifier = IntrospectionTokenVerifier(
        "https://idp.example.com/introspect",
        auth_method="none",
        transport=httpx.MockTransport(handler),
    )
    try:
        await verifier.verify_token("super-secret-bearer-token")
    finally:
        await verifier.aclose()
    assert "super-secret-bearer-token" not in caplog.text


# ---------------------------------------------------------------------------
# Telemetry
# ---------------------------------------------------------------------------


class RecordingTelemetry(NullTelemetry):
    enabled = True

    def __init__(self) -> None:
        self.tool_spans: list[str] = []
        self.outcomes: list[tuple[str, str, str | None]] = []
        self.http_spans: list[tuple[str, str, str, str | None]] = []
        self.http_records: list[tuple[str, int | None, str | None]] = []
        self.cache_events: list[str] = []

    @contextmanager
    def tool_span(self, name: str):
        self.tool_spans.append(name)
        yield None

    @contextmanager
    def http_span(self, method, path, server_address, profile):
        self.http_spans.append((method, path, server_address, profile))
        yield None

    def record_tool_call(self, name, outcome, duration, error_type=None):
        self.outcomes.append((name, outcome, error_type))

    def record_http_request(
        self, method, status_code, duration, error_type=None
    ):
        self.http_records.append((method, status_code, error_type))

    def record_cache_event(self, event: str) -> None:
        self.cache_events.append(event)


def test_telemetry_disabled_is_null_and_enabled_without_sdk_fails():
    reset_telemetry_for_tests()
    try:
        telemetry = configure_telemetry(make_settings(otel_enabled=False))
        assert isinstance(telemetry, NullTelemetry)
        assert telemetry.enabled is False

        reset_telemetry_for_tests()
        try:
            import opentelemetry.sdk  # noqa: F401
        except ImportError:
            with pytest.raises(RuntimeError, match=r"gramps-web-mcp\[otel\]"):
                configure_telemetry(make_settings(otel_enabled=True))
        else:
            pytest.skip("OpenTelemetry SDK is installed")
    finally:
        reset_telemetry_for_tests()


def test_safe_attributes_drop_payloads_and_non_primitives():
    safe = _safe_attributes(
        {
            "mcp.tool.name": "gramps_get",
            "query": "secret",
            "authorization": "Bearer x",
            "nested": {"a": 1},
            "count": 2,
            "ratio": 0.5,
            "ok": True,
            "nothing": None,
        }
    )
    assert safe == {
        "mcp.tool.name": "gramps_get",
        "count": 2,
        "ratio": 0.5,
        "ok": True,
    }


@pytest.mark.anyio
async def test_tool_errors_records_success_and_failure_without_messages():
    recorder = RecordingTelemetry()
    ctx = SimpleNamespace(
        request_context=SimpleNamespace(lifespan_context={"telemetry": recorder})
    )

    @tool_errors
    async def succeeds(ctx):
        return "ok"

    @tool_errors
    async def fails(ctx):
        raise ValueError("sensitive genealogy payload")

    assert await succeeds(ctx) == "ok"
    with pytest.raises(Exception) as caught:
        await fails(ctx)
    assert "sensitive genealogy payload" in str(caught.value)
    assert recorder.tool_spans == ["succeeds", "fails"]
    assert recorder.outcomes[0] == ("succeeds", "success", None)
    assert recorder.outcomes[1] == ("fails", "error", "ValueError")


@pytest.mark.anyio
async def test_client_http_telemetry_never_receives_query_values():
    recorder = RecordingTelemetry()
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        seen.append(request)
        return httpx.Response(200, json={"ok": True})

    client = GrampsClient(
        make_settings(), transport=httpx.MockTransport(handler)
    )
    client.set_telemetry(recorder)
    try:
        await client.get_json(
            "/api/people/p1", params={"query": "secret-surname"}
        )
        await client.post_json("/api/people/", json={"name": "secret-name"})
    finally:
        await client.aclose()

    api_spans = [
        span for span in recorder.http_spans if span[1] != "/api/token/"
    ]
    assert api_spans[0][1] == "/api/people/p1"
    assert api_spans[1][1] == "/api/people/"
    flattened = repr(recorder.http_spans) + repr(recorder.http_records)
    assert "secret-surname" not in flattened
    assert "secret-name" not in flattened
    assert recorder.cache_events  # GET store is observed


def test_otel_in_memory_spans_and_metrics_when_sdk_available():
    pytest.importorskip("opentelemetry.sdk")
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
        InMemorySpanExporter,
    )

    exporter = InMemorySpanExporter()
    tracer_provider = TracerProvider()
    tracer_provider.add_span_processor(SimpleSpanProcessor(exporter))
    reader = InMemoryMetricReader()
    meter_provider = MeterProvider(metric_readers=[reader])
    telemetry = OTelTelemetry(
        tracer_provider.get_tracer("test"),
        meter_provider.get_meter("test"),
        providers=(tracer_provider, meter_provider),
    )

    with telemetry.tool_span("gramps_get"):
        pass
    with telemetry.http_span(
        "GET", "/api/people/p1", "gramps.test", "home"
    ) as span:
        telemetry.set_attribute(span, "http.response.status_code", 200)
    telemetry.record_tool_call("gramps_get", "success", 0.01)
    telemetry.record_http_request("GET", 200, 0.02)
    telemetry.record_cache_event("hit")

    spans = exporter.get_finished_spans()
    assert {span.name for span in spans} == {"mcp.tool", "gramps.http.request"}
    for span in spans:
        attributes = dict(span.attributes or {})
        assert "url.query" not in attributes
        assert not any("token" in key or "secret" in key for key in attributes)
        assert all(not isinstance(value, (dict, list)) for value in attributes.values())

    metric_names: set[str] = set()
    data = reader.get_metrics_data()
    if data is not None:
        for resource_metrics in data.resource_metrics:
            for scope_metrics in resource_metrics.scope_metrics:
                for metric in scope_metrics.metrics:
                    metric_names.add(metric.name)
    assert {
        "gramps_mcp.tool.calls",
        "gramps_mcp.tool.duration",
        "gramps_mcp.http.requests",
        "gramps_mcp.http.duration",
        "gramps_mcp.cache.events",
    } <= metric_names


# ---------------------------------------------------------------------------
# Compatibility and version policy
# ---------------------------------------------------------------------------


def test_version_policy_statuses():
    assert version_tuple("3.27.2") == (3, 27, 2)
    assert version_tuple("3.27.2-rc1") == (3, 27, 2)
    assert version_tuple("not-a-version") == ()
    assert is_compatible("3.27.0") is True
    assert is_compatible("3.26.9") is False
    assert is_compatible(None) is False
    assert version_status("3.27.0") == "tested"
    assert version_status("3.27.2") == "tested"
    assert version_status("3.27.1") == "untested"
    assert version_status("3.28.0") == "newer"
    assert version_status("3.26.0") == "unsupported"
    assert version_status(None) == "unknown"


def test_get_many_is_registered_as_read_only_core_tool():
    tools = {
        tool.name: tool
        for tool in anyio.run(
            build_server(
                enable_writes=False, toolsets=frozenset({"all"})
            ).list_tools
        )
    }
    assert "gramps_get_many" in tools
    assert "gramps_get_many" in CORE_TOOL_NAMES
    assert tools["gramps_get_many"].annotations.read_only_hint is True
    assert tools["gramps_get_many"].annotations.destructive_hint is False
    read_fixture = (
        Path(__file__).parent / "fixtures" / "read_tools.txt"
    ).read_text()
    write_fixture = (
        Path(__file__).parent / "fixtures" / "write_tools.txt"
    ).read_text()
    assert "gramps_get_many" in read_fixture.splitlines()
    assert "gramps_get_many" not in write_fixture.splitlines()


# ---------------------------------------------------------------------------
# Review regressions: identity isolation, auth policy, and cache hygiene
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_cache_isolated_by_api_url_and_effective_identity():
    seen: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.host, request.headers.get("Authorization")))
        return httpx.Response(
            200,
            json={
                "host": request.url.host,
                "auth": request.headers.get("Authorization"),
            },
        )

    client = GrampsClient(
        make_settings(api_url="http://one.test", access_token="token-a"),
        transport=httpx.MockTransport(handler),
    )
    try:
        first = await client.get_json("/api/people/p1")
        await client._set_access_token("token-b")
        assert (await client.cache_stats())["entries"] == 0
        second = await client.get_json("/api/people/p1")
        assert (await client.cache_stats())["entries"] == 1

        client.settings = make_settings(
            api_url="http://two.test", access_token="token-b"
        )
        third = await client.get_json("/api/people/p1")
    finally:
        await client.aclose()

    assert first["auth"] == "Bearer token-a"
    assert second["auth"] == "Bearer token-b"
    assert third["host"] == "two.test"
    assert len(seen) == 3


def test_introspection_requires_scope_or_audience_policy(monkeypatch):
    monkeypatch.setenv(
        "GRAMPS_MCP_HTTP_INTROSPECTION_URL",
        "https://idp.example.com/introspect",
    )
    monkeypatch.setenv("GRAMPS_MCP_HTTP_ISSUER_URL", "https://idp.example.com")
    monkeypatch.setenv(
        "GRAMPS_MCP_HTTP_RESOURCE_URL", "https://mcp.example.com"
    )
    monkeypatch.setenv("GRAMPS_MCP_HTTP_INTROSPECTION_CLIENT_ID", "client")
    monkeypatch.setenv("GRAMPS_MCP_HTTP_INTROSPECTION_CLIENT_SECRET", "secret")
    monkeypatch.delenv("GRAMPS_MCP_HTTP_REQUIRED_SCOPES", raising=False)
    monkeypatch.delenv(
        "GRAMPS_MCP_HTTP_VALIDATE_TOKEN_RESOURCE", raising=False
    )

    config = http_auth_config()
    assert config.required_scopes == ()
    assert config.validate_token_resource is True

    monkeypatch.setenv("GRAMPS_MCP_HTTP_REQUIRED_SCOPES", "")
    monkeypatch.setenv("GRAMPS_MCP_HTTP_VALIDATE_TOKEN_RESOURCE", "false")
    with pytest.raises(ValueError, match="access restriction"):
        http_auth_config()

    monkeypatch.setenv("GRAMPS_MCP_HTTP_REQUIRED_SCOPES", "gramps")
    config = http_auth_config()
    assert config.required_scopes == ("gramps",)
    assert config.validate_token_resource is False


@pytest.mark.anyio
@pytest.mark.parametrize(
    "state", ["SUCCESS", "SUCCEEDED", "FAILURE", "FAILED", "LOST"]
)
async def test_get_task_terminal_states_clear_cache(state):
    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.url.path == "/api/tasks/task-1":
            return httpx.Response(200, json={"state": state})
        return httpx.Response(200, json={"handle": "p1"})

    settings = make_settings()
    client = GrampsClient(
        settings, transport=httpx.MockTransport(handler)
    )
    ctx = SimpleNamespace(
        request_context=SimpleNamespace(
            lifespan_context={"client": client, "settings": settings}
        )
    )
    try:
        await client.get_json("/api/people/p1")
        assert (await client.cache_stats())["entries"] == 1
        result = await gramps_get_task(ctx, "task-1")
        assert result["task"]["state"] == state
        assert (await client.cache_stats())["entries"] == 0
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_task_listing_terminal_state_clears_cache_but_pending_does_not():
    terminal = True

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.url.path == "/api/tasks/":
            state = "SUCCESS" if terminal else "PENDING"
            return httpx.Response(200, json=[{"state": state}])
        return httpx.Response(200, json={"handle": "p1"})

    settings = make_settings()
    client = GrampsClient(
        settings, transport=httpx.MockTransport(handler)
    )
    ctx = SimpleNamespace(
        request_context=SimpleNamespace(
            lifespan_context={"client": client, "settings": settings}
        )
    )
    try:
        await client.get_json("/api/people/p1")
        await gramps_list_tasks(ctx)
        assert (await client.cache_stats())["entries"] == 0

        terminal = False
        await client.get_json("/api/people/p1")
        assert (await client.cache_stats())["entries"] == 1
        await gramps_list_tasks(ctx)
        assert (await client.cache_stats())["entries"] == 1
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_introspection_cache_is_bounded_and_purges_expired():
    clock = [1000.0]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"active": True, "exp": 5000})

    verifier = IntrospectionTokenVerifier(
        "https://idp.example.com/introspect",
        auth_method="none",
        cache_ttl=10,
        cache_max_entries=2,
        transport=httpx.MockTransport(handler),
        clock=lambda: clock[0],
    )
    try:
        for index in range(3):
            assert await verifier.verify_token(f"token-{index}") is not None
        assert len(verifier._cache) <= 2

        clock[0] += 20
        assert await verifier.verify_token("fresh-token") is not None
        assert len(verifier._cache) <= 2
        assert all(
            expires_at > clock[0]
            for expires_at, _ in verifier._cache.values()
        )
    finally:
        await verifier.aclose()


@pytest.mark.anyio
async def test_static_token_carries_resource_for_validation():
    verifier = StaticTokenVerifier(
        "secret", scopes=["gramps"], resource="https://mcp.example.com"
    )
    accepted = await verifier.verify_token("secret")
    assert accepted is not None
    assert accepted.resource == "https://mcp.example.com"

    from gramps_mcp.config import HttpAuthConfig

    config = HttpAuthConfig(
        token="secret",
        issuer_url="https://idp.example.com",
        resource_url="https://mcp.example.com",
        required_scopes=("gramps",),
        validate_token_resource=True,
    )
    _, built = build_http_auth(config)
    accepted = await built.verify_token("secret")
    assert accepted is not None
    assert accepted.resource == "https://mcp.example.com"


def test_profile_urls_reject_userinfo_query_and_fragment(tmp_path):
    for url in (
        "https://user:pass@example.com",
        "https://example.com/api?token=secret",
        "https://example.com/#fragment",
    ):
        with pytest.raises(ValueError) as caught:
            validate_api_url(url)
        message = str(caught.value)
        assert "user:pass" not in message
        assert "token=secret" not in message
        assert "#fragment" not in message

    payload = profile_payload()
    payload["profiles"]["home"]["api_url"] = (
        "https://user:pass@example.com"
    )
    path = write_profiles(tmp_path / "profiles.json", payload)
    with pytest.raises(ValueError) as caught:
        load_profile_registry(path)
    assert "user:pass" not in str(caught.value)


def test_legacy_api_url_rejects_userinfo(gramps_env, monkeypatch):
    monkeypatch.setenv("GRAMPS_API_URL", "https://user:pass@example.com")
    with pytest.raises(ValueError) as caught:
        load_settings()
    assert "user:pass" not in str(caught.value)


@pytest.mark.anyio
async def test_introspection_audience_url_variants_are_normalized():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "active": True,
                "aud": [
                    "https://other.example.com",
                    "https://MCP.EXAMPLE.COM/",
                ],
            },
        )

    verifier = IntrospectionTokenVerifier(
        "https://idp.example.com/introspect",
        auth_method="none",
        resource_url="https://mcp.example.com",
        transport=httpx.MockTransport(handler),
    )
    try:
        token = await verifier.verify_token("token")
    finally:
        await verifier.aclose()
    assert token is not None
    assert token.resource == "https://mcp.example.com"
    assert token.claims is not None
    assert token.claims["aud"] == [
        "https://other.example.com",
        "https://MCP.EXAMPLE.COM/",
    ]


@pytest.mark.anyio
async def test_introspection_missing_client_id_uses_neutral_value():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"active": True})

    verifier = IntrospectionTokenVerifier(
        "https://idp.example.com/introspect",
        client_id="introspection-client",
        client_secret="secret",
        transport=httpx.MockTransport(handler),
    )
    try:
        token = await verifier.verify_token("token")
    finally:
        await verifier.aclose()
    assert token is not None
    assert token.client_id == "introspection"


def test_profile_permission_warning_is_logged(
    gramps_env, monkeypatch, caplog
):
    if os.name != "posix":
        pytest.skip("POSIX permission bits are required")
    path = write_profiles(gramps_env / "profiles.json", profile_payload())
    path.chmod(0o644)
    monkeypatch.setenv("GRAMPS_MCP_PROFILES_FILE", str(path))
    monkeypatch.setenv("GRAMPS_MCP_PROFILE", "home")
    with caplog.at_level(logging.WARNING, logger="gramps_mcp.config"):
        load_settings()
    assert "chmod 600" in caplog.text


@pytest.mark.anyio
@pytest.mark.parametrize(
    "headers",
    [
        {"Cache-Control": "no-cache", "ETag": '"v1"'},
        {"Cache-Control": "max-age=0", "ETag": '"v1"'},
        {"Cache-Control": "max-age=60, no-cache", "ETag": '"v1"'},
        {"Cache-Control": "no-cache, max-age=60", "ETag": '"v1"'},
    ],
)
async def test_cache_control_forces_revalidation(headers):
    validators: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        validators.append(request.headers.get("If-None-Match"))
        if request.headers.get("If-None-Match") == '"v1"':
            return httpx.Response(304, headers={"ETag": '"v1"'})
        return httpx.Response(200, json={"ok": True}, headers=headers)

    client = GrampsClient(
        make_settings(access_token="token"),
        transport=httpx.MockTransport(handler),
    )
    try:
        await client.get_json("/api/people/p1")
        await client.get_json("/api/people/p1")
    finally:
        await client.aclose()
    assert validators == [None, '"v1"']


@pytest.mark.anyio
async def test_expired_expires_header_forces_full_refetch():
    calls = {"count": 0}
    expired = formatdate(time.time() - 60, usegmt=True)

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return httpx.Response(
            200, json={"n": calls["count"]}, headers={"Expires": expired}
        )

    client = GrampsClient(
        make_settings(access_token="token"),
        transport=httpx.MockTransport(handler),
    )
    try:
        assert await client.get_json("/api/people/p1") == {"n": 1}
        assert await client.get_json("/api/people/p1") == {"n": 2}
    finally:
        await client.aclose()
    assert calls["count"] == 2


def test_telemetry_dependency_check_includes_exporters(monkeypatch):
    def fail_imports() -> tuple[Any, ...]:
        raise ImportError("exporter missing")

    monkeypatch.setattr(telemetry_module, "_load_otel_types", fail_imports)
    assert telemetry_module.otel_dependencies_available() is False
    monkeypatch.setattr(telemetry_module, "_load_otel_types", lambda: ())
    assert telemetry_module.otel_dependencies_available() is True


@pytest.mark.anyio
async def test_introspection_cache_does_not_store_raw_token():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"active": True})

    verifier = IntrospectionTokenVerifier(
        "https://idp.example.com/introspect",
        auth_method="none",
        cache_ttl=60,
        transport=httpx.MockTransport(handler),
    )
    try:
        first = await verifier.verify_token("raw-bearer-token")
        assert first is not None
        assert first.token == "raw-bearer-token"
        assert verifier._cache
        for _, cached in verifier._cache.values():
            assert cached is not None
            assert cached.token == ""
        second = await verifier.verify_token("raw-bearer-token")
        assert second is not None
        assert second.token == "raw-bearer-token"
    finally:
        await verifier.aclose()

# ---------------------------------------------------------------------------
# Scale phase 1: identity keys, single-flight, dedupe, operation memo,
# pagination, and cache diagnostics
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_cache_key_uses_cached_identity_hash(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True})

    client = GrampsClient(
        make_settings(access_token="token-a"),
        transport=httpx.MockTransport(handler),
    )
    try:
        assert (
            client._cache_key("/api/people/p1", None)[1]
            == client._cache_identity_hash
        )

        def fail() -> str:
            raise AssertionError("identity hash recomputed")

        monkeypatch.setattr(client, "_compute_cache_identity", fail)
        assert await client.get_json("/api/people/p1") == {"ok": True}
        assert await client.get_json("/api/people/p1") == {"ok": True}
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_access_token_change_refreshes_identity_hash():
    client = GrampsClient(
        make_settings(access_token="token-a"),
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={})
        ),
    )
    try:
        original = client._cache_identity_hash
        await client._set_access_token("token-b")
        assert client._cache_identity_hash != original
        assert (
            client._cache_key("/api/people/p1", None)[1]
            == client._cache_identity_hash
        )
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_single_flight_shares_concurrent_identical_gets():
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.01)
        return httpx.Response(200, json={"handle": "p1"})

    client = GrampsClient(
        make_settings(access_token="token"),
        transport=httpx.MockTransport(handler),
    )
    client._min_interval = 0
    try:
        results = await asyncio.gather(
            *(client.get_json("/api/people/p1") for _ in range(20))
        )
        await client.get_json("/api/people/p1")
        stats = await client.cache_stats()
    finally:
        await client.aclose()

    assert calls == 1
    assert results == [{"handle": "p1"}] * 20
    assert stats["inflight_shares"] == 19
    assert stats["misses"] == 1
    assert stats["hits"] == 1
    assert stats["hit_ratio"] == 0.5


@pytest.mark.anyio
async def test_use_cache_false_bypasses_single_flight():
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.01)
        return httpx.Response(200, json={"n": calls})

    client = GrampsClient(
        make_settings(access_token="token"),
        transport=httpx.MockTransport(handler),
    )
    client._min_interval = 0
    try:
        await asyncio.gather(
            *(
                client.get_json("/api/people/p1", use_cache=False)
                for _ in range(5)
            )
        )
    finally:
        await client.aclose()
    assert calls == 5


@pytest.mark.anyio
async def test_get_many_dedupes_requests_and_preserves_order():
    calls = {"p1": 0, "p2": 0, "p3": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        handle = request.url.path.rsplit("/", 1)[-1]
        calls[handle] += 1
        return httpx.Response(200, json={"handle": handle})

    client = GrampsClient(
        make_settings(access_token="token", cache_ttl=0),
        transport=httpx.MockTransport(handler),
    )
    client._min_interval = 0
    try:
        requests = [
            ("/api/people/p1", None),
            ("/api/people/p2", None),
            ("/api/people/p1", None),
            ("/api/people/p1", {}),
            ("/api/people/p3", None),
            ("/api/people/p2", None),
        ]
        results = await client.get_many_json(requests)
        stats = await client.cache_stats()
    finally:
        await client.aclose()

    assert [item.data["handle"] for item in results] == [
        "p1",
        "p2",
        "p1",
        "p1",
        "p3",
        "p2",
    ]
    assert calls == {"p1": 1, "p2": 1, "p3": 1}
    assert stats["deduped_requests"] == 3


@pytest.mark.anyio
async def test_get_many_use_cache_passthrough():
    calls = {"p1": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["p1"] += 1
        return httpx.Response(200, json={"n": calls["p1"]})

    client = GrampsClient(
        make_settings(access_token="token"),
        transport=httpx.MockTransport(handler),
    )
    client._min_interval = 0
    requests = [("/api/people/p1", None)]
    try:
        await client.get_many_json(requests)
        await client.get_many_json(requests)
        assert calls["p1"] == 1
        await client.get_many_json(requests, use_cache=False)
    finally:
        await client.aclose()
    assert calls["p1"] == 2


@pytest.mark.anyio
async def test_tool_errors_activates_operation_memo_and_writes_clear_it():
    calls: list[tuple[str, str]] = []
    clock = [0.0]

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        return httpx.Response(200, json={"path": request.url.path})

    settings = make_settings(access_token="token", cache_ttl=10)
    client = GrampsClient(
        settings, transport=httpx.MockTransport(handler)
    )
    client._cache = ResponseCache(
        ttl=10,
        max_entries=10,
        max_entry_bytes=10000,
        max_bytes=100000,
        clock=lambda: clock[0],
    )
    client._min_interval = 0
    ctx = SimpleNamespace(
        request_context=SimpleNamespace(
            lifespan_context={
                "client": client,
                "settings": settings,
                "telemetry": NullTelemetry(),
            }
        )
    )

    @tool_errors
    async def tool(ctx):
        await client.get_json("/api/people/a")
        clock[0] = 11.0  # stale response-cache entry; the memo still serves it
        await client.get_json("/api/people/a")
        await client.get_json("/api/people/a", use_cache=False)
        await client.post_json("/api/people/", json={"handle": "b"})
        await client.get_json("/api/people/a")
        return "ok"

    try:
        assert await tool(ctx) == "ok"
        clock[0] = 22.0  # stale again; tool completion dropped the memo
        await client.get_json("/api/people/a")
    finally:
        await client.aclose()

    assert calls == [
        ("GET", "/api/people/a"),
        ("GET", "/api/people/a"),
        ("POST", "/api/people/"),
        ("GET", "/api/people/a"),
        ("GET", "/api/people/a"),
    ]


@pytest.mark.anyio
async def test_nested_tool_errors_share_operation_memo():
    calls: list[str] = []
    clock = [0.0]

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, json={"path": request.url.path})

    settings = make_settings(access_token="token", cache_ttl=10)
    client = GrampsClient(
        settings, transport=httpx.MockTransport(handler)
    )
    client._cache = ResponseCache(
        ttl=10,
        max_entries=10,
        max_entry_bytes=10000,
        max_bytes=100000,
        clock=lambda: clock[0],
    )
    client._min_interval = 0
    ctx = SimpleNamespace(
        request_context=SimpleNamespace(
            lifespan_context={
                "client": client,
                "settings": settings,
                "telemetry": NullTelemetry(),
            }
        )
    )

    @tool_errors
    async def inner(ctx):
        await client.get_json("/api/people/a")

    @tool_errors
    async def outer(ctx):
        await client.get_json("/api/people/a")
        clock[0] = 11.0  # stale response-cache entry; the shared memo serves it
        await inner(ctx)
        await client.get_json("/api/people/a")

    try:
        await outer(ctx)
    finally:
        await client.aclose()
    assert calls == ["/api/people/a"]


@pytest.mark.anyio
async def test_operation_memo_is_disabled_with_the_response_cache():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, json={"path": request.url.path})

    settings = make_settings(access_token="token", cache_ttl=0)
    client = GrampsClient(
        settings, transport=httpx.MockTransport(handler)
    )
    client._min_interval = 0
    ctx = SimpleNamespace(
        request_context=SimpleNamespace(
            lifespan_context={
                "client": client,
                "settings": settings,
                "telemetry": NullTelemetry(),
            }
        )
    )

    @tool_errors
    async def tool(ctx):
        await client.get_json("/api/people/a")
        await client.get_json("/api/people/a")

    try:
        await tool(ctx)
    finally:
        await client.aclose()
    assert calls == ["/api/people/a", "/api/people/a"]


@pytest.mark.anyio
async def test_iter_list_pages_uses_total_without_empty_trailing_page():
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["page"])
        pagesize = int(request.url.params["pagesize"])
        calls.append(page)
        total = 250
        start = (page - 1) * pagesize
        items = [
            {"handle": f"p{index}"}
            for index in range(start, min(start + pagesize, total))
        ]
        return httpx.Response(
            200, json=items, headers={"X-Total-Count": str(total)}
        )

    client = GrampsClient(
        make_settings(access_token="token", cache_ttl=0),
        transport=httpx.MockTransport(handler),
    )
    client._min_interval = 0
    try:
        pages = [
            payload
            async for payload in client.iter_list_pages(
                "/api/people/", page_size=100, use_cache=False
            )
        ]
    finally:
        await client.aclose()

    assert calls == [1, 2, 3]
    assert [len(payload["items"]) for payload in pages] == [100, 100, 50]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("total", "expected_pages"),
    [(200, [1, 2]), (100, [1]), (0, [1])],
)
async def test_iter_list_pages_stops_at_exact_total(total, expected_pages):
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["page"])
        pagesize = int(request.url.params["pagesize"])
        calls.append(page)
        start = (page - 1) * pagesize
        items = [
            {"handle": f"p{index}"}
            for index in range(start, min(start + pagesize, total))
        ]
        return httpx.Response(
            200, json=items, headers={"X-Total-Count": str(total)}
        )

    client = GrampsClient(
        make_settings(access_token="token", cache_ttl=0),
        transport=httpx.MockTransport(handler),
    )
    client._min_interval = 0
    try:
        pages = [
            payload
            async for payload in client.iter_list_pages(
                "/api/people/", page_size=100, use_cache=False
            )
        ]
    finally:
        await client.aclose()

    assert calls == expected_pages
    assert sum(len(payload["items"]) for payload in pages) == total


@pytest.mark.anyio
async def test_iter_list_pages_falls_back_to_short_pages_without_total():
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["page"])
        calls.append(page)
        start = (page - 1) * 100
        items = [
            {"handle": f"p{index}"}
            for index in range(start, min(start + 100, 250))
        ]
        return httpx.Response(200, json=items)

    client = GrampsClient(
        make_settings(access_token="token", cache_ttl=0),
        transport=httpx.MockTransport(handler),
    )
    client._min_interval = 0
    try:
        pages = [
            payload
            async for payload in client.iter_list_pages(
                "/api/people/", page_size=100, use_cache=False
            )
        ]
    finally:
        await client.aclose()

    assert calls == [1, 2, 3]
    assert [len(payload["items"]) for payload in pages] == [100, 100, 50]


@pytest.mark.anyio
async def test_capabilities_expose_scale_cache_stats(gramps_env, monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        return httpx.Response(404, json={})

    async with connect(monkeypatch, handler) as client:
        result = await client.call_tool("gramps_get_capabilities", {})
    cache = result.structured_content["cache"]
    assert "hit_ratio" in cache
    assert "inflight_shares" in cache
    assert "deduped_requests" in cache


@pytest.mark.anyio
async def test_iter_list_pages_respects_server_page_size_cap():
    calls: list[int] = []
    cap = 50
    total = 120

    def handler(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["page"])
        calls.append(page)
        start = (page - 1) * cap
        items = [
            {"handle": f"p{index}"}
            for index in range(start, min(start + cap, total))
        ]
        return httpx.Response(
            200, json=items, headers={"X-Total-Count": str(total)}
        )

    client = GrampsClient(
        make_settings(access_token="token", cache_ttl=0),
        transport=httpx.MockTransport(handler),
    )
    client._min_interval = 0
    try:
        pages = [
            payload
            async for payload in client.iter_list_pages(
                "/api/people/", page_size=100, use_cache=False
            )
        ]
    finally:
        await client.aclose()

    assert calls == [1, 2, 3]
    assert [len(payload["items"]) for payload in pages] == [50, 50, 20]


@pytest.mark.anyio
async def test_single_flight_and_operation_memo_handle_compressed_bodies():
    import gzip

    body = gzip.compress(b'{"handle": "p1"}')

    async def handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.01)
        return httpx.Response(
            200,
            content=body,
            headers={
                "Content-Encoding": "gzip",
                "Content-Type": "application/json",
            },
        )

    client = GrampsClient(
        make_settings(access_token="token"),
        transport=httpx.MockTransport(handler),
    )
    client._min_interval = 0
    try:
        shared = await asyncio.gather(
            *(client.get_json("/api/people/p1") for _ in range(5))
        )
        with client.operation_scope():
            first = await client.get_json("/api/people/p1")
            second = await client.get_json("/api/people/p1")
    finally:
        await client.aclose()

    assert shared == [{"handle": "p1"}] * 5
    assert first == second == {"handle": "p1"}

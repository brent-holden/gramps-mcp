from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from mcp.server.mcpserver import Context, MCPServer

from gramps_mcp.config import HttpAuthConfig, IdentityConfig, Settings
from gramps_mcp.identity import (
    MissingResolvedContextError,
    validate_identity_config,
)
from gramps_mcp.resources import register_resources
from gramps_mcp.server import build_server, gramps_get_capabilities
from gramps_mcp.shared import tool_errors
from gramps_mcp.writes import _make_create_tool
from gramps_mcp.write_safety import journal_tool


class FakeClient:
    def __init__(self) -> None:
        self.closed = 0

    async def aclose(self) -> None:
        self.closed += 1

    async def cache_stats(self) -> dict[str, Any]:
        return {"entries": 0, "bytes": 0}

    async def get_json(self, path: str, **_kwargs: Any) -> dict[str, Any]:
        return {"path": path}


def make_settings(tmp_path: Path) -> Settings:
    return Settings(
        api_url="https://gramps.example.com",
        username="service-user",
        password="service-password",
        data_dir=tmp_path / "data",
        journal_dir=tmp_path / "journal",
        review_dir=tmp_path / "reviews",
        diff_dir=tmp_path / "diffs",
        semantic_index_path=tmp_path / "semantic.sqlite3",
        monitor_db_path=tmp_path / "monitor.sqlite3",
    )


def test_build_server_rejects_per_user_static_token(monkeypatch) -> None:
    monkeypatch.setenv("GRAMPS_MCP_CONFIG", "/nonexistent/gramps.env")
    with pytest.raises(ValueError, match="static bearer"):
        build_server(
            http_token="static-secret",
            identity=IdentityConfig(mode="per-user"),
            transport="streamable-http",
        )


def _configure_subject_introspection(monkeypatch) -> None:
    monkeypatch.setenv("GRAMPS_MCP_CONFIG", "/nonexistent/gramps.env")
    monkeypatch.setenv(
        "GRAMPS_MCP_HTTP_INTROSPECTION_URL",
        "https://idp.example.com/introspect",
    )
    monkeypatch.setenv(
        "GRAMPS_MCP_HTTP_ISSUER_URL", "https://idp.example.com"
    )
    monkeypatch.setenv(
        "GRAMPS_MCP_HTTP_RESOURCE_URL", "https://mcp.example.com"
    )
    monkeypatch.setenv("GRAMPS_MCP_HTTP_INTROSPECTION_AUTH_METHOD", "none")
    monkeypatch.setenv("GRAMPS_MCP_HTTP_REQUIRE_SUBJECT", "true")


def test_build_server_rejects_per_user_stdio(monkeypatch) -> None:
    _configure_subject_introspection(monkeypatch)
    with pytest.raises(ValueError, match="stdio"):
        build_server(
            identity=IdentityConfig(mode="per-user"),
            transport="stdio",
        )


def test_per_user_unknown_transport_fails_closed(monkeypatch) -> None:
    _configure_subject_introspection(monkeypatch)
    monkeypatch.delenv("GRAMPS_MCP_TRANSPORT", raising=False)

    with pytest.raises(ValueError, match="explicit HTTP transport"):
        build_server(identity=IdentityConfig(mode="per-user"))

    # Doctor/tool-docs use the non-serving path.
    server = build_server(
        identity=IdentityConfig(mode="per-user"), serving=False
    )
    assert isinstance(server, MCPServer)


@pytest.mark.parametrize(
    "transport",
    ["stdio", "", "Streamable-HTTP", " streamable-http ", "websocket"],
)
def test_per_user_rejects_non_http_transport_variants(
    monkeypatch, transport: str
) -> None:
    _configure_subject_introspection(monkeypatch)
    with pytest.raises(ValueError):
        build_server(
            identity=IdentityConfig(mode="per-user"),
            transport=transport,
        )


def test_per_user_accepts_sse_transport(monkeypatch) -> None:
    _configure_subject_introspection(monkeypatch)
    server = build_server(
        identity=IdentityConfig(mode="per-user"),
        transport="sse",
    )
    assert isinstance(server, MCPServer)


def test_module_level_mcp_fails_closed_for_per_user_stdio(
    tmp_path: Path,
) -> None:
    repo_root = Path(__file__).resolve().parents[2]
    env = os.environ.copy()
    env.update(
        {
            "GRAMPS_MCP_CONFIG": str(tmp_path / "missing.env"),
            "GRAMPS_MCP_IDENTITY_MODE": "per-user",
            "GRAMPS_MCP_HTTP_INTROSPECTION_URL": (
                "https://idp.example.com/introspect"
            ),
            "GRAMPS_MCP_HTTP_ISSUER_URL": "https://idp.example.com",
            "GRAMPS_MCP_HTTP_RESOURCE_URL": "https://mcp.example.com",
            "GRAMPS_MCP_HTTP_INTROSPECTION_AUTH_METHOD": "none",
            "GRAMPS_MCP_HTTP_REQUIRE_SUBJECT": "true",
            "PYTHONPATH": os.pathsep.join(
                filter(
                    None,
                    [
                        str(repo_root / "src"),
                        env.get("PYTHONPATH", ""),
                    ],
                )
            ),
        }
    )
    env.pop("GRAMPS_MCP_TRANSPORT", None)
    env.pop("GRAMPS_MCP_NON_SERVING", None)

    failed = subprocess.run(
        [sys.executable, "-c", "import gramps_mcp.server"],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert failed.returncode != 0
    assert "explicit HTTP transport" in failed.stderr

    # The non-serving path used by doctor/tool-docs remains importable.
    env["GRAMPS_MCP_NON_SERVING"] = "1"
    non_serving = subprocess.run(
        [sys.executable, "-c", "import gramps_mcp.server"],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert non_serving.returncode == 0, non_serving.stderr


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["per-user", "service"])
async def test_tool_and_resource_fail_closed_when_middleware_is_bypassed(
    tmp_path: Path, mode: str
) -> None:
    settings = make_settings(tmp_path)
    lifespan_context = {
        "client": FakeClient(),
        "settings": settings,
        "identity_mode": mode,
        "server_config": {},
    }
    ctx = SimpleNamespace(
        request_context=SimpleNamespace(lifespan_context=lifespan_context)
    )

    with pytest.raises(MissingResolvedContextError):
        await gramps_get_capabilities(ctx)

    server = MCPServer("bypass-test")
    register_resources(
        server,
        toolsets=frozenset({"all"}),
        state={"identity_mode": mode},
    )
    resource_ctx = Context(
        request_context=cast(
            Any,
            SimpleNamespace(lifespan_context=lifespan_context),
        ),
        mcp_server=server,
    )
    for uri in (
        "gramps://tree-summary/tree1",
        "gramps://changes",
        "gramps://changes/sub-1",
        "gramps://review-queue/active",
    ):
        with pytest.raises(Exception) as excinfo:
            await server.read_resource(uri, context=resource_ctx)
        assert isinstance(
            excinfo.value.__cause__, MissingResolvedContextError
        ) or isinstance(excinfo.value, MissingResolvedContextError)


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["per-user", "service"])
async def test_journaled_write_fails_closed_when_middleware_is_bypassed(
    tmp_path: Path, monkeypatch, mode: str
) -> None:
    monkeypatch.setenv(
        "GRAMPS_MCP_JOURNAL_DIR", str(tmp_path / "journal")
    )
    settings = make_settings(tmp_path)
    ctx = SimpleNamespace(
        request_context=SimpleNamespace(
            lifespan_context={
                "client": FakeClient(),
                "settings": settings,
                "identity_mode": mode,
                "server_config": {},
            }
        )
    )
    create_person = _make_create_tool("person")
    tool = tool_errors(journal_tool(origin="direct")(create_person))

    with pytest.raises(Exception) as excinfo:
        await tool(
            ctx,
            data={
                "primary_name": {
                    "first_name": "Test",
                    "surname_list": [{"surname": "User"}],
                }
            },
        )
    assert type(excinfo.value).__name__ == "ToolError"
    assert str(excinfo.value) == "Authorization failed"
    assert "resolved identity" not in str(excinfo.value)


# Independent WS1 regression tests (test-engineer pass).


class PoisonedClient:
    """Fail the test if any fallback path touches the lifespan client."""

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"lifespan client accessed: {name}")


def _subject_auth() -> HttpAuthConfig:
    return HttpAuthConfig(
        introspection_url="https://idp.example.com/introspect",
        require_subject=True,
    )


@pytest.mark.parametrize("transport", ["streamable-http", "sse"])
def test_per_user_accepts_exact_http_transports(transport: str) -> None:
    identity = IdentityConfig(mode="per-user")
    assert (
        validate_identity_config(
            identity, _subject_auth(), transport=transport
        )
        is identity
    )


@pytest.mark.parametrize(
    "transport",
    [
        None,
        "",
        " ",
        "stdio",
        "stdio ",
        "STDIO",
        "Streamable-HTTP",
        " streamable-http ",
        "streamable-http ",
        "SSE",
        "http",
        "websocket",
        "bogus",
    ],
)
def test_per_user_rejects_non_allowlisted_transports(
    transport: str | None,
) -> None:
    with pytest.raises(ValueError):
        validate_identity_config(
            IdentityConfig(mode="per-user"),
            _subject_auth(),
            transport=transport,
        )


def test_non_serving_transport_rules() -> None:
    identity = IdentityConfig(mode="per-user")
    assert (
        validate_identity_config(
            identity,
            _subject_auth(),
            transport=None,
            require_transport=False,
        )
        is identity
    )
    for transport in ("", "stdio", "bogus"):
        with pytest.raises(ValueError):
            validate_identity_config(
                identity,
                _subject_auth(),
                transport=transport,
                require_transport=False,
            )


@pytest.mark.parametrize("mode", ["local", "service"])
@pytest.mark.parametrize("transport", [None, "", "stdio", "bogus"])
def test_non_per_user_modes_do_not_require_http_transport(
    mode: str, transport: str | None
) -> None:
    identity = IdentityConfig(mode=mode)
    assert (
        validate_identity_config(
            identity,
            HttpAuthConfig(),
            transport=transport,
            service_credentials_available=True,
        )
        is identity
    )


def test_hermetic_fixture_clears_identity_environment(
    tmp_path: Path,
) -> None:
    import importlib.util

    conftest_path = Path(__file__).resolve().parents[1] / "conftest.py"
    spec = importlib.util.spec_from_file_location(
        "ws01_tests_conftest", conftest_path
    )
    assert spec is not None and spec.loader is not None
    conftest = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(conftest)

    required = {
        "GRAMPS_MCP_HTTP_REQUIRE_SUBJECT",
        "GRAMPS_MCP_IDENTITY_MODE",
        "GRAMPS_MCP_SERVICE_PRINCIPAL",
        "GRAMPS_MCP_CLIENT_POOL_MAX",
        "GRAMPS_MCP_CLIENT_POOL_IDLE_TTL",
        "GRAMPS_MCP_CLIENT_POOL_REAPER_INTERVAL",
        "GRAMPS_MCP_TRANSPORT",
        "GRAMPS_MCP_TREE_ID",
        "GRAMPS_MCP_SEMANTIC_TREE_ID",
        "GRAMPS_MCP_NON_SERVING",
    }
    assert required <= set(conftest._CLEARED_ENV)

    monkeypatch = pytest.MonkeyPatch()
    for name in required:
        monkeypatch.setenv(name, "polluted")
    monkeypatch.delenv("GRAMPS_MCP_LIVE_TESTS", raising=False)
    generator = conftest._hermetic_operations_env._fixture_function(
        monkeypatch, tmp_path
    )
    next(generator)
    try:
        for name in required:
            assert os.environ.get(name) is None, name
        assert os.environ["GRAMPS_MCP_JOURNAL_DIR"] == str(
            tmp_path / "journal"
        )
    finally:
        try:
            next(generator)
        except StopIteration:
            pass
        monkeypatch.undo()


@pytest.mark.anyio
async def test_service_mode_journaled_write_never_touches_lifespan_client(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv(
        "GRAMPS_MCP_JOURNAL_DIR", str(tmp_path / "journal")
    )
    settings = make_settings(tmp_path)
    ctx = SimpleNamespace(
        request_context=SimpleNamespace(
            lifespan_context={
                "client": PoisonedClient(),
                "settings": settings,
                "identity_mode": "service",
                "server_config": {},
            }
        )
    )
    create_person = _make_create_tool("person")
    tool = tool_errors(journal_tool(origin="direct")(create_person))

    with pytest.raises(Exception) as excinfo:
        await tool(
            ctx,
            data={
                "primary_name": {
                    "first_name": "Test",
                    "surname_list": [{"surname": "User"}],
                }
            },
        )
    assert type(excinfo.value).__name__ == "ToolError"
    assert str(excinfo.value) == "Authorization failed"


@pytest.mark.anyio
async def test_local_legacy_lifespan_context_serves_tool_and_resource(
    tmp_path: Path,
) -> None:
    settings = make_settings(tmp_path)
    lifespan_context = {
        "client": FakeClient(),
        "settings": settings,
        "server_config": {},
    }
    ctx = SimpleNamespace(
        request_context=SimpleNamespace(lifespan_context=lifespan_context)
    )

    payload = await gramps_get_capabilities(ctx)

    assert payload["identity"]["mode"] == "local"
    assert payload["identity"]["principal"] == {
        "issuer": "local",
        "subject": "local",
        "auth_method": "local",
        "service": False,
    }
    assert payload["cache"] == {"entries": 0, "bytes": 0}

    server = MCPServer("local-compat")
    register_resources(server, toolsets=frozenset({"all"}), state={})
    resource_ctx = Context(
        request_context=cast(
            Any,
            SimpleNamespace(
                lifespan_context=lifespan_context
            ),
        ),
        mcp_server=server,
    )
    result = await server.read_resource(
        "gramps://tree-summary/tree1", context=resource_ctx
    )
    assert result is not None
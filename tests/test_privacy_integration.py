from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from mcp import Client

import gramps_mcp.server as server_module
from gramps_mcp.client import GrampsClient
from gramps_mcp.config import load_settings
from gramps_mcp.privacy import PrivacyPolicy
from gramps_mcp.privacy_mode import ServerPrivacy
from gramps_mcp.server import build_server


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def privacy_env(monkeypatch, tmp_path):
    monkeypatch.setenv("GRAMPS_MCP_CONFIG", str(tmp_path / "missing.env"))
    monkeypatch.setenv("GRAMPS_API_URL", "http://gramps.test")
    monkeypatch.setenv("GRAMPS_USERNAME", "tester")
    monkeypatch.setenv("GRAMPS_PASSWORD", "secret")
    monkeypatch.setenv("GRAMPS_MCP_ENABLE_WRITES", "false")
    monkeypatch.setenv("GRAMPS_MCP_TOOLSETS", "all")
    return tmp_path


def _person(handle: str, *, private: bool = False, name: str = "Alice") -> dict[str, Any]:
    return {
        "_class": "Person",
        "handle": handle,
        "gramps_id": f"I-{handle}",
        "gender": 1,
        "private": private,
        "primary_name": {
            "first_name": name,
            "surname_list": [{"surname": "Smith"}],
        },
        "alternate_names": [],
        "event_ref_list": [],
        "attribute_list": [],
        "family_list": [],
        "parent_family_list": [],
        "note_list": [],
        "citation_list": [],
    }


def _handler(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if path == "/api/token/":
        return httpx.Response(
            200, json={"access_token": "access", "refresh_token": "refresh"}
        )
    records = {
        "private": _person("private", private=True, name="Hidden"),
        "public": _person("public", name="Visible"),
    }
    if path == "/api/people/":
        handles = request.url.params.get("handles")
        if handles:
            items = [
                {
                    "handle": handle,
                    "private": records[handle]["private"],
                }
                for handle in handles.split(",")
                if handle in records
            ]
            return httpx.Response(200, json={"items": items, "total": len(items)})
        return httpx.Response(
            200,
            json={"items": list(records.values()), "total": len(records)},
        )
    for handle, record in records.items():
        if path == f"/api/people/{handle}":
            return httpx.Response(200, json=record)
    if path.startswith("/api/living/"):
        return httpx.Response(200, json={"living": False})
    if path == "/api/metadata/":
        return httpx.Response(200, json={"object_counts": {"people": 2}})
    return httpx.Response(404, json={"error": "not found"})


def _connect(monkeypatch):
    real_client = GrampsClient

    def factory(settings):
        return real_client(settings, transport=httpx.MockTransport(_handler))

    monkeypatch.setattr(server_module, "GrampsClient", factory)
    return Client(build_server(enable_writes=False))


def test_settings_privacy_fields_and_validation(privacy_env, monkeypatch):
    monkeypatch.setenv("GRAMPS_MCP_PRIVACY_MODE", "redact")
    monkeypatch.setenv("GRAMPS_MCP_PRIVACY_INCLUDE_PRIVATE", "false")
    monkeypatch.setenv("GRAMPS_MCP_PRIVACY_LIVING", "last_name_only")
    monkeypatch.setenv("GRAMPS_MCP_PRIVACY_YEARS_AFTER_DEATH", "7")
    monkeypatch.setenv(
        "GRAMPS_MCP_PRIVACY_TOOL_MODES", "gramps_get=warn"
    )
    monkeypatch.setenv("GRAMPS_MCP_PRIVACY_MAX_LOOKUPS", "5")
    monkeypatch.setenv("GRAMPS_MCP_PRIVACY_TIMEOUT", "2.5")

    settings = load_settings()
    assert settings.privacy_mode == "redact"
    assert settings.privacy_living == "last_name_only"
    assert settings.privacy_years_after_death == 7
    assert settings.privacy_tool_modes == {"gramps_get": "warn"}
    assert settings.privacy_max_lookups == 5
    assert settings.privacy_timeout == 2.5

    server = ServerPrivacy.from_settings(settings)
    assert server.mode_for("gramps_get") == "warn"
    assert server.mode_for("gramps_list") == "redact"

    monkeypatch.setenv("GRAMPS_MCP_PRIVACY_MODE", "sometimes")
    with pytest.raises(ValueError):
        load_settings()
    monkeypatch.setenv("GRAMPS_MCP_PRIVACY_MODE", "redact")
    monkeypatch.setenv(
        "GRAMPS_MCP_PRIVACY_TOOL_MODES", "gramps_create_person=redact"
    )
    with pytest.raises(ValueError):
        load_settings()


def test_semantic_include_private_is_clamped_per_call():
    from gramps_mcp import semantic

    config = SimpleNamespace(semantic_include_private=True)
    ctx = SimpleNamespace(
        request_context=SimpleNamespace(
            lifespan_context={
                "privacy": ServerPrivacy(mode="redact"),
            }
        )
    )
    assert (
        semantic._effective_include_private(
            ctx, config, "gramps_semantic_search"
        )
        is False
    )
    token = semantic._PRIVACY_MODE_OVERRIDE.set("redact")
    try:
        assert (
            semantic._effective_include_private(
                SimpleNamespace(
                    request_context=SimpleNamespace(lifespan_context={})
                ),
                config,
                "gramps_semantic_search",
            )
            is False
        )
    finally:
        semantic._PRIVACY_MODE_OVERRIDE.reset(token)
    assert (
        semantic._effective_include_private(
            SimpleNamespace(
                request_context=SimpleNamespace(lifespan_context={})
            ),
            config,
            "gramps_semantic_search",
        )
        is True
    )


def test_monitoring_policy_floor_is_applied_at_use_time():
    from gramps_mcp.monitoring import PrivacyShaper

    ctx = SimpleNamespace(
        request_context=SimpleNamespace(
            lifespan_context={
                "privacy": ServerPrivacy(
                    mode="strict",
                    policy=PrivacyPolicy(
                        include_private=False, living="exclude_all"
                    ),
                )
            }
        )
    )
    shaper = PrivacyShaper(
        ctx,
        PrivacyPolicy(include_private=True, living="include_all"),
        tool_name="gramps_poll_change_subscription",
    )
    assert shaper.policy.include_private is False
    assert shaper.policy.living == "exclude_all"
    assert shaper.strict is True


def test_diff_policy_is_clamped_at_read_time():
    from gramps_mcp.diff_tools import _clamp_policy_for_context

    ctx = SimpleNamespace(
        request_context=SimpleNamespace(
            lifespan_context={
                "privacy": ServerPrivacy(
                    mode="redact",
                    policy=PrivacyPolicy(
                        include_private=False, living="exclude_all"
                    ),
                )
            }
        )
    )
    policy = _clamp_policy_for_context(
        ctx,
        "gramps_get_diff_session",
        PrivacyPolicy(include_private=True, living="include_all"),
    )
    assert policy.include_private is False
    assert policy.living == "exclude_all"


@pytest.mark.anyio
async def test_capabilities_report_privacy_configuration(privacy_env, monkeypatch):
    monkeypatch.setenv("GRAMPS_MCP_PRIVACY_MODE", "redact")
    async with _connect(monkeypatch) as client:
        result = await client.call_tool("gramps_get_capabilities", {})
        assert result.is_error is False
        privacy = result.structured_content["privacy"]
        assert privacy["mode"] == "redact"
        assert privacy["policy"]["living"] == "exclude_all"
        assert privacy["audit_enabled"] is False


@pytest.mark.anyio
async def test_warn_redact_and_strict_guard_read_tools(privacy_env, monkeypatch):
    monkeypatch.setenv("GRAMPS_MCP_PRIVACY_MODE", "warn")
    async with _connect(monkeypatch) as client:
        result = await client.call_tool(
            "gramps_get", {"object_type": "person", "handle": "private"}
        )
        assert result.is_error is False
        payload = result.structured_content
        assert payload["private"] is True
        assert payload["privacy"]["enforced"] is False
        assert payload["privacy"]["would_omit"] == 1

    monkeypatch.setenv("GRAMPS_MCP_PRIVACY_MODE", "redact")
    async with _connect(monkeypatch) as client:
        result = await client.call_tool(
            "gramps_get", {"object_type": "person", "handle": "private"}
        )
        assert result.is_error is False
        payload = result.structured_content
        assert payload["privacy_omitted"] is True
        assert payload["privacy"]["records_omitted"] == 1

        listing = await client.call_tool(
            "gramps_list", {"object_type": "person", "pagesize": 10}
        )
        assert listing.is_error is False
        listed = listing.structured_content
        assert [item["handle"] for item in listed["items"]] == ["public"]
        assert listed["privacy"]["records_omitted"] == 1

    monkeypatch.setenv("GRAMPS_MCP_PRIVACY_MODE", "strict")
    async with _connect(monkeypatch) as client:
        result = await client.call_tool(
            "gramps_get", {"object_type": "person", "handle": "private"}
        )
        assert result.is_error is True
        assert "Privacy" in result.content[0].text

def test_privacy_config_helper_and_doctor_reporting():
    from gramps_mcp.config import Settings, privacy_config
    from gramps_mcp.doctor import _privacy_status, _warnings_for

    settings = Settings(
        api_url="http://gramps.test",
        privacy_mode="redact",
        privacy_living="last_name_only",
        privacy_tool_modes={"gramps_get": "warn"},
    )
    privacy = privacy_config(settings)
    assert privacy.mode == "redact"
    assert privacy.mode_for("gramps_get") == "warn"
    assert privacy.policy.living == "last_name_only"

    report = _privacy_status(settings)
    assert report["mode"] == "redact"
    assert report["tool_modes"] == {"gramps_get": "warn"}
    assert _warnings_for(settings, "supported") == []

    warn_settings = Settings(api_url="http://gramps.test", privacy_mode="warn")
    assert any(
        "observation-only" in warning
        for warning in _warnings_for(warn_settings, "supported")
    )

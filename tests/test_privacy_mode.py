from __future__ import annotations

import asyncio
import json
import stat
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from gramps_mcp.client import GrampsApiError
from gramps_mcp.privacy import LIVING_NAME, PRIVATE_NAME, PrivacyPolicy
from gramps_mcp.privacy_bundles import filter_bundle_for_privacy
from gramps_mcp.privacy_mode import (
    ADAPTERS,
    TOOL_STRATEGIES,
    WRITE_ADMIN_TOOL_NAMES,
    LookupBudget,
    PrivacyRuntime,
    ServerPrivacy,
    clamp_policy,
    collect_record_slots,
    is_fully_permissive,
    is_write_or_admin_tool,
    parse_tool_modes,
    privacy_guard,
    redact_payload,
    sanitize_derived_structure,
    strategy_for,
)


@pytest.fixture
def anyio_backend():
    return "asyncio"


class FakeGramps:
    """Small in-memory Gramps Web double for privacy tests."""

    def __init__(
        self,
        *,
        records: dict[tuple[str, str], dict[str, Any]] | None = None,
        living: dict[str, Any] | None = None,
        death_dates: dict[str, Any] | None = None,
    ) -> None:
        self.records = records or {}
        self.living = living or {}
        self.death_dates = death_dates or {}
        self.calls: list[tuple[str, str, dict[str, Any] | None]] = []

    async def get_json(self, path: str, params: dict[str, Any] | None = None) -> Any:
        self.calls.append(("GET", path, params))
        parts = path.strip("/").split("/")
        if len(parts) >= 3 and parts[0] == "api" and parts[1] == "living":
            handle = parts[2]
            if len(parts) >= 4 and parts[3] == "dates":
                if handle not in self.death_dates:
                    raise GrampsApiError("Not found", 404)
                return {"death": self.death_dates[handle]}
            if handle not in self.living:
                raise GrampsApiError("Not found", 404)
            value = self.living[handle]
            if isinstance(value, Exception):
                raise value
            return {"living": value}
        if len(parts) >= 3 and parts[0] == "api":
            collection, handle = parts[1], parts[2]
            record = self.records.get((collection, handle))
            if record is None:
                raise GrampsApiError("Not found", 404)
            return record
        raise AssertionError(f"unexpected GET {path}")

    async def get_list(
        self, path: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        self.calls.append(("LIST", path, params))
        parts = path.strip("/").split("/")
        if len(parts) < 2 or parts[0] != "api":
            raise AssertionError(f"unexpected LIST {path}")
        collection = parts[1]
        params = params or {}
        handles = params.get("handles")
        keys = params.get("keys")
        items: list[dict[str, Any]] = []
        if isinstance(handles, str) and handles:
            for handle in handles.split(","):
                record = self.records.get((collection, handle))
                if record is None:
                    continue
                if keys == "handle,private":
                    items.append(
                        {
                            "handle": handle,
                            "private": record.get("private") is True,
                        }
                    )
                else:
                    items.append(record)
        else:
            items = [
                record
                for (record_collection, _handle), record in self.records.items()
                if record_collection == collection
            ]
        return {"items": items, "total": len(items)}


def make_ctx(
    api: FakeGramps,
    *,
    server: ServerPrivacy | None = None,
    runtime: PrivacyRuntime | None = None,
    settings: Any = None,
) -> Any:
    lifespan: dict[str, Any] = {"client": api}
    if runtime is not None:
        lifespan["privacy_runtime"] = runtime
    elif server is not None:
        lifespan["privacy"] = server
    if settings is not None:
        lifespan["settings"] = settings
    return SimpleNamespace(request_context=SimpleNamespace(lifespan_context=lifespan))


def person(handle: str = "p1", name: str = "Alice", **overrides: Any) -> dict[str, Any]:
    record = {
        "_class": "Person",
        "handle": handle,
        "gramps_id": f"I-{handle}",
        "gender": 1,
        "private": False,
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
    record.update(overrides)
    return record


def test_server_privacy_defaults_and_env_parsing():
    defaults = ServerPrivacy.from_env({})
    assert defaults.mode == "off"
    assert defaults.policy == PrivacyPolicy()
    assert defaults.tool_modes == {}
    assert defaults.audit_enabled is False

    parsed = ServerPrivacy.from_env(
        {
            "GRAMPS_MCP_PRIVACY_MODE": "redact",
            "GRAMPS_MCP_PRIVACY_INCLUDE_PRIVATE": "true",
            "GRAMPS_MCP_PRIVACY_LIVING": "last_name_only",
            "GRAMPS_MCP_PRIVACY_YEARS_AFTER_DEATH": "7",
            "GRAMPS_MCP_PRIVACY_TOOL_MODES": (
                "gramps_get=warn, gramps_download_backup=off"
            ),
            "GRAMPS_MCP_PRIVACY_MAX_LOOKUPS": "5",
            "GRAMPS_MCP_PRIVACY_TIMEOUT": "2.5",
            "GRAMPS_MCP_PRIVACY_AUDIT_LOG": "~/audit.jsonl",
        }
    )
    assert parsed.mode == "redact"
    assert parsed.policy.include_private is True
    assert parsed.policy.living == "last_name_only"
    assert parsed.policy.years_after_death == 7
    assert parsed.max_lookups == 5
    assert parsed.timeout == 2.5
    assert parsed.audit_log == Path("~/audit.jsonl").expanduser()
    assert parsed.mode_for("gramps_get") == "warn"
    assert parsed.mode_for("gramps_download_backup") == "off"
    assert parsed.mode_for("gramps_list") == "redact"

    with pytest.raises(ValueError):
        ServerPrivacy.from_env({"GRAMPS_MCP_PRIVACY_MODE": "sometimes"})
    with pytest.raises(ValueError):
        ServerPrivacy.from_env({"GRAMPS_MCP_PRIVACY_LIVING": "sometimes"})
    with pytest.raises(ValueError):
        ServerPrivacy(mode="bogus")  # type: ignore[arg-type]


def test_tool_mode_validation_rejects_unknown_and_write_tools():
    with pytest.raises(ValueError):
        parse_tool_modes("gramps_get")
    with pytest.raises(ValueError):
        parse_tool_modes("gramps_get=sometimes")
    with pytest.raises(ValueError):
        parse_tool_modes("gramps_not_a_tool=redact")
    with pytest.raises(ValueError):
        parse_tool_modes("gramps_create_person=redact")
    assert is_write_or_admin_tool("gramps_create_person")
    assert is_write_or_admin_tool("gramps_apply_proposal")
    assert not is_write_or_admin_tool("gramps_get")


def test_policy_clamping_and_fully_permissive():
    server = PrivacyPolicy(
        include_private=False, living="last_name_only", years_after_death=5
    )
    requested = PrivacyPolicy(
        include_private=True, living="include_all", years_after_death=2
    )
    clamped, warnings = clamp_policy(server, requested)
    assert clamped.include_private is False
    assert clamped.living == "last_name_only"
    assert clamped.years_after_death == 5
    assert warnings

    stricter = PrivacyPolicy(
        include_private=False, living="exclude_all", years_after_death=10
    )
    clamped_strict, warnings_strict = clamp_policy(server, stricter)
    assert clamped_strict == stricter
    assert warnings_strict == []

    unchanged, warnings_none = clamp_policy(server, None)
    assert unchanged == server
    assert warnings_none == []

    assert is_fully_permissive(
        PrivacyPolicy(include_private=True, living="include_all")
    )
    assert not is_fully_permissive(
        PrivacyPolicy(include_private=True, living="full_name_only")
    )
    assert not is_fully_permissive(
        PrivacyPolicy(include_private=False, living="include_all")
    )


def test_strategy_registry_covers_registered_read_tools():
    from gramps_mcp.diff_tools import DIFF_READ_TOOLS
    from gramps_mcp.monitoring import MONITOR_LOCAL_WRITE_TOOLS, MONITOR_READ_TOOLS
    from gramps_mcp.review import REVIEW_READ_TOOLS
    from gramps_mcp.server import READ_TOOLS

    required = {
        func.__name__
        for func in [
            *READ_TOOLS,
            *MONITOR_READ_TOOLS,
            *MONITOR_LOCAL_WRITE_TOOLS,
            *REVIEW_READ_TOOLS,
            *DIFF_READ_TOOLS,
        ]
    }
    missing = required - set(TOOL_STRATEGIES)
    assert not missing, f"missing privacy strategies: {sorted(missing)}"
    assert set(TOOL_STRATEGIES.values()) <= set(ADAPTERS)
    for name in (
        "gramps_create_person",
        "gramps_update_family",
        "gramps_delete_object",
        "gramps_merge_records",
        "gramps_apply_diff",
        "gramps_apply_proposal",
    ):
        assert name not in TOOL_STRATEGIES
        assert name in WRITE_ADMIN_TOOL_NAMES

    fixture = Path(__file__).parent / "fixtures" / "read_tools.txt"
    read_surface = {
        line.strip() for line in fixture.read_text().splitlines() if line.strip()
    }
    uncovered = read_surface - set(TOOL_STRATEGIES) - WRITE_ADMIN_TOOL_NAMES
    assert not uncovered, f"read-surface tools without strategy: {uncovered}"

    write_fixture = Path(__file__).parent / "fixtures" / "write_tools.txt"
    write_surface = {
        line.strip() for line in write_fixture.read_text().splitlines() if line.strip()
    }
    assert write_surface <= WRITE_ADMIN_TOOL_NAMES
    assert not (write_surface & set(TOOL_STRATEGIES))


@pytest.mark.anyio
async def test_off_mode_has_no_lookups_or_envelope():
    api = FakeGramps()
    payload = {
        "object_type": "person",
        "count": 1,
        "total": 1,
        "items": [person(private=True)],
    }

    async def gramps_list(ctx, object_type="person"):
        return payload

    wrapped = privacy_guard(gramps_list, server=ServerPrivacy(mode="off"))
    result = await wrapped(make_ctx(api))
    assert result is payload
    assert "privacy" not in result
    assert api.calls == []


@pytest.mark.anyio
async def test_warn_mode_returns_same_payload_and_counts():
    api = FakeGramps(
        records={
            ("notes", "n_private"): {
                "_class": "Note",
                "handle": "n_private",
                "private": True,
            },
            ("notes", "n_public"): {
                "_class": "Note",
                "handle": "n_public",
                "private": False,
            },
        },
        living={"p_dead": False, "p_live": True},
    )
    payload = {
        "object_type": "person",
        "count": 3,
        "total": 3,
        "items": [
            person("p_private", private=True),
            person(
                "p_dead",
                alternate_names=[{"first_name": "Secret", "private": True}],
                note_list=["n_private", "n_public"],
            ),
            person("p_live"),
        ],
    }

    async def gramps_list(ctx, object_type="person"):
        return payload

    server = ServerPrivacy(mode="warn", policy=PrivacyPolicy(living="exclude_all"))
    result = await privacy_guard(gramps_list, server=server)(make_ctx(api))
    assert result is payload
    assert len(result["items"]) == 3
    privacy = result["privacy"]
    assert privacy["enforced"] is False
    assert privacy["would_omit"] == 2
    assert privacy["would_redact"] == 1
    assert privacy["lookups"]["used"] > 0


@pytest.mark.anyio
async def test_redact_record_tree_omits_and_strips_without_mutation():
    api = FakeGramps(
        records={
            ("notes", "n_private"): {
                "_class": "Note",
                "handle": "n_private",
                "private": True,
            },
            ("notes", "n_public"): {
                "_class": "Note",
                "handle": "n_public",
                "private": False,
            },
        },
        living={"p_dead": False, "p_live": True},
    )
    original = {
        "object_type": "person",
        "count": 3,
        "total": 3,
        "items": [
            person("p_private", private=True),
            person(
                "p_dead",
                alternate_names=[{"first_name": "Secret", "private": True}],
                note_list=["n_private", "n_public"],
            ),
            person("p_live"),
        ],
    }

    async def gramps_list(ctx, object_type="person"):
        return original

    server = ServerPrivacy(mode="redact", policy=PrivacyPolicy(living="exclude_all"))
    result = await privacy_guard(gramps_list, server=server)(make_ctx(api))
    assert [item["handle"] for item in result["items"]] == ["p_dead"]
    assert result["count"] == 1
    assert result["total"] == 3
    assert result["omitted"] == 2
    assert result["redacted"] == 1
    assert result["items"][0]["note_list"] == ["n_public"]
    assert result["items"][0]["alternate_names"] == []
    privacy = result["privacy"]
    assert privacy["enforced"] is True
    assert privacy["records_seen"] == 3
    assert privacy["records_omitted"] == 2
    assert privacy["private_entries_removed"] == 1
    assert privacy["private_references_removed"] == 1
    # The tool's raw payload must not be mutated.
    assert original["items"][1]["note_list"] == ["n_private", "n_public"]
    assert original["items"][1]["alternate_names"][0]["private"] is True


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("living_mode", "expected"),
    [
        ("include_all", "Alice"),
        ("full_name_only", "Alice"),
        ("last_name_only", LIVING_NAME),
        ("initials", "A."),
        ("replace_complete_name", LIVING_NAME),
        ("exclude_all", None),
    ],
)
async def test_redact_applies_every_living_mode(living_mode, expected):
    api = FakeGramps(living={"p1": True})
    payload = {
        "object_type": "person",
        "count": 1,
        "total": 1,
        "items": [person("p1", "Alice")],
    }
    result = await redact_payload(
        make_ctx(api),
        payload,
        mode="redact",
        policy=PrivacyPolicy(living=living_mode),
        budget=LookupBudget(),
        object_type="person",
    )
    items = result.value["items"]
    if expected is None:
        assert items == []
        assert result.envelope["records_omitted"] == 1
        return
    assert len(items) == 1
    assert items[0]["primary_name"]["first_name"] == expected


@pytest.mark.anyio
async def test_strict_omits_unknown_living_and_fails_single_record():
    api = FakeGramps(living={"p_unknown": "not-a-bool", "p_dead": False})
    payload = {
        "object_type": "person",
        "count": 2,
        "total": 2,
        "items": [person("p_unknown", "Mystery"), person("p_dead", "Dead")],
    }

    async def gramps_list(ctx, object_type="person"):
        return payload

    redact_server = ServerPrivacy(
        mode="redact", policy=PrivacyPolicy(living="full_name_only")
    )
    redacted = await privacy_guard(gramps_list, server=redact_server)(make_ctx(api))
    assert [item["handle"] for item in redacted["items"]] == [
        "p_unknown",
        "p_dead",
    ]
    assert redacted["privacy"]["unknown_living"] == 1
    assert redacted["privacy"]["complete"] is False

    strict_server = ServerPrivacy(
        mode="strict", policy=PrivacyPolicy(living="full_name_only")
    )
    strict = await privacy_guard(gramps_list, server=strict_server)(make_ctx(api))
    assert [item["handle"] for item in strict["items"]] == ["p_dead"]
    assert strict["privacy"]["complete"] is False

    async def gramps_get(ctx, object_type="person", handle="p_unknown"):
        return person("p_unknown", "Mystery")

    with pytest.raises(ToolError):
        await privacy_guard(gramps_get, server=strict_server)(
            make_ctx(api), object_type="person", handle="p_unknown"
        )

    redacted_single = await privacy_guard(gramps_get, server=redact_server)(
        make_ctx(api), object_type="person", handle="p_unknown"
    )
    # Redact treats unknown living status as living; full_name_only still
    # returns the name, so the record is restricted rather than omitted.
    assert redacted_single["primary_name"]["first_name"] == "Mystery"
    assert redacted_single["privacy"]["unknown_living"] == 1

    omit_server = ServerPrivacy(
        mode="redact", policy=PrivacyPolicy(living="exclude_all")
    )
    omitted_single = await privacy_guard(gramps_get, server=omit_server)(
        make_ctx(api), object_type="person", handle="p_unknown"
    )
    assert omitted_single["privacy_omitted"] is True


@pytest.mark.anyio
async def test_warn_analyzes_concise_summaries_without_changing_them():
    api = FakeGramps(living={"p_dead": False, "p_live": True})
    payload = {
        "object_type": "person",
        "count": 3,
        "total": 3,
        "items": [
            {
                "object_type": "person",
                "handle": "p_private",
                "gramps_id": "I-p_private",
                "name": "Secret",
                "private": True,
            },
            {
                "object_type": "person",
                "handle": "p_dead",
                "gramps_id": "I-p_dead",
                "name": "Dead",
                "private": False,
            },
            {
                "object_type": "person",
                "handle": "p_live",
                "gramps_id": "I-p_live",
                "name": "Living",
                "private": False,
            },
        ],
    }

    async def gramps_list(ctx, object_type="person", concise=False):
        assert concise is True
        return payload

    server = ServerPrivacy(mode="warn", policy=PrivacyPolicy(living="exclude_all"))
    result = await privacy_guard(gramps_list, server=server)(
        make_ctx(api), object_type="person", concise=True
    )
    assert result is payload
    assert result["privacy"]["would_omit"] == 2
    assert result["privacy"]["enforced"] is False


@pytest.mark.anyio
async def test_concise_is_forced_off_then_resummarized():
    api = FakeGramps(living={"p1": False})
    seen: dict[str, Any] = {}

    async def gramps_list(ctx, object_type="person", concise=False):
        seen["concise"] = concise
        if concise:
            return {"items": [{"handle": "p1", "name": "Alice"}]}
        return {
            "object_type": "person",
            "count": 1,
            "total": 1,
            "items": [person("p1", "Alice")],
        }

    server = ServerPrivacy(mode="redact", policy=PrivacyPolicy(living="exclude_all"))
    result = await privacy_guard(gramps_list, server=server)(
        make_ctx(api), object_type="person", concise=True
    )
    assert seen["concise"] is False
    assert result["items"] == [
        {
            "object_type": "person",
            "handle": "p1",
            "gramps_id": "I-p1",
            "name": "Alice Smith",
            "private": False,
            "gender": 1,
        }
    ]


@pytest.mark.anyio
async def test_projection_query_redacts_then_projects():
    api = FakeGramps(
        records={
            ("people", "p1"): person("p1", "Alice"),
            ("people", "p2"): person("p2", "Secret", private=True),
        },
        living={"p1": False},
    )

    async def gramps_query(ctx, object_type="person", select=None, **kwargs):
        return {
            "items": [
                {
                    "handle": "p1",
                    "primary_name.first_name": "Alice",
                    "primary_name.surname_list[0].surname": "Smith",
                },
                {
                    "handle": "p2",
                    "primary_name.first_name": "Secret",
                    "primary_name.surname_list[0].surname": "Smith",
                },
            ],
            "next_after": None,
        }

    server = ServerPrivacy(mode="redact", policy=PrivacyPolicy(living="exclude_all"))
    result = await privacy_guard(gramps_query, server=server)(
        make_ctx(api),
        object_type="person",
        select=["handle", "primary_name.first_name"],
    )
    assert result["items"] == [{"handle": "p1", "primary_name.first_name": "Alice"}]
    assert result["count"] == 1


@pytest.mark.anyio
async def test_projection_quality_candidates_drop_private_records():
    api = FakeGramps(
        records={
            ("people", "p1"): person("p1", "Alice"),
            ("people", "p2"): person("p2", "Secret", private=True),
        },
        living={"p1": False},
    )

    async def gramps_find_duplicate_people(ctx, **kwargs):
        return {
            "threshold": 0.8,
            "examined": 2,
            "candidates": [
                {
                    "score": 0.9,
                    "left": {"handle": "p1", "given_name": "Alice"},
                    "right": {"handle": "p2", "given_name": "Secret"},
                }
            ],
        }

    server = ServerPrivacy(mode="redact", policy=PrivacyPolicy(living="exclude_all"))
    result = await privacy_guard(gramps_find_duplicate_people, server=server)(
        make_ctx(api)
    )
    assert result["candidates"] == []
    assert result.get("candidate_count", 0) == 0


@pytest.mark.anyio
async def test_per_tool_overrides_take_precedence():
    api = FakeGramps(living={"p1": True})
    payload = {
        "object_type": "person",
        "count": 1,
        "total": 1,
        "items": [person("p1")],
    }

    async def gramps_list(ctx, object_type="person"):
        return payload

    async def gramps_get(ctx, object_type="person", handle="p1"):
        return person("p1")

    server = ServerPrivacy(mode="off", tool_modes={"gramps_list": "redact"})
    guarded_list = await privacy_guard(gramps_list, server=server)(make_ctx(api))
    assert guarded_list["privacy"]["mode"] == "redact"
    assert guarded_list["items"] == []
    guarded_get = await privacy_guard(gramps_get, server=server)(make_ctx(api))
    assert "privacy" not in guarded_get

    server_off = ServerPrivacy(mode="redact", tool_modes={"gramps_list": "off"})
    api.calls.clear()
    off_result = await privacy_guard(gramps_list, server=server_off)(make_ctx(api))
    assert off_result is payload
    assert "privacy" not in off_result
    assert api.calls == []


@pytest.mark.anyio
async def test_budget_exhaustion_is_safe_in_all_modes():
    api = FakeGramps(
        records={
            ("notes", "n_private"): {
                "_class": "Note",
                "handle": "n_private",
                "private": True,
            }
        },
        living={"p1": True},
    )
    payload = {
        "object_type": "person",
        "count": 1,
        "total": 1,
        "items": [person("p1", note_list=["n_private"])],
    }

    async def gramps_list(ctx, object_type="person"):
        return payload

    for mode in ("warn", "redact", "strict"):
        server = ServerPrivacy(
            mode=mode,  # type: ignore[arg-type]
            policy=PrivacyPolicy(living="exclude_all"),
            max_lookups=0,
        )
        result = await privacy_guard(gramps_list, server=server)(make_ctx(api))
        assert result["privacy"]["complete"] is False
        assert result["privacy"]["lookups"]["exhausted"] is True
        if mode == "warn":
            assert result is payload
            assert len(result["items"]) == 1
        else:
            assert result["items"] == []


@pytest.mark.anyio
async def test_opaque_tools_blocked_unless_fully_permissive_or_safe():
    api = FakeGramps()
    called = False

    async def gramps_download_backup(ctx, backup_id="b1"):
        nonlocal called
        called = True
        return {"backup_id": backup_id, "content": "secret"}

    server = ServerPrivacy(mode="redact", policy=PrivacyPolicy(living="exclude_all"))
    with pytest.raises(ToolError):
        await privacy_guard(gramps_download_backup, server=server)(make_ctx(api))
    assert called is False

    permissive = ServerPrivacy(
        mode="redact",
        policy=PrivacyPolicy(include_private=True, living="include_all"),
    )
    result = await privacy_guard(gramps_download_backup, server=permissive)(
        make_ctx(api)
    )
    assert called is True
    assert result["backup_id"] == "b1"

    runtime = PrivacyRuntime(server)
    runtime.mark_safe("file", "export.ged")

    async def gramps_download_export(ctx, extension="ged", filename="export.ged"):
        return {"extension": extension, "filename": filename, "content": "safe"}

    safe = await privacy_guard(gramps_download_export, server=runtime)(
        make_ctx(api), filename="export.ged"
    )
    assert safe["filename"] == "export.ged"


@pytest.mark.anyio
async def test_audit_log_contains_counts_but_no_identifiers(tmp_path):
    audit_path = tmp_path / "privacy-audit.jsonl"
    api = FakeGramps(living={"p_private": True})
    payload = {
        "object_type": "person",
        "count": 1,
        "total": 1,
        "items": [person("p_private", "AliceSecret", private=True)],
    }

    async def gramps_list(ctx, object_type="person"):
        return payload

    server = ServerPrivacy(
        mode="redact",
        policy=PrivacyPolicy(living="exclude_all"),
        audit_log=audit_path,
    )
    await privacy_guard(gramps_list, server=server)(make_ctx(api))
    mode = stat.S_IMODE(audit_path.stat().st_mode)
    assert mode == 0o600
    raw = audit_path.read_text()
    assert "p_private" not in raw
    assert "AliceSecret" not in raw
    entry = json.loads(raw.strip())
    assert entry["tool"] == "gramps_list"
    assert entry["mode"] == "redact"
    assert entry["counts"]["records_omitted"] == 1
    assert entry["lookups"]["budget"] == 100
    assert "duration_ms" in entry


@pytest.mark.anyio
async def test_source_enforced_facts_and_export_options():
    api = FakeGramps()
    seen: dict[str, Any] = {}

    async def gramps_get_facts(ctx, private=False, living="IncludeAll"):
        seen["facts"] = {"private": private, "living": living}
        return {"facts": {}}

    server = ServerPrivacy(mode="redact", policy=PrivacyPolicy(living="exclude_all"))
    await privacy_guard(gramps_get_facts, server=server)(make_ctx(api))
    assert seen["facts"] == {"private": True, "living": "ExcludeAll"}

    async def gramps_export_tree(ctx, extension="ged", options=None, background=False):
        seen["export"] = options
        return {"extension": extension, "content": "data"}

    strict = ServerPrivacy(mode="strict", policy=PrivacyPolicy(living="full_name_only"))
    await privacy_guard(gramps_export_tree, server=strict)(make_ctx(api))
    assert seen["export"]["private"] is True
    assert seen["export"]["living"] == "ExcludeAll"
    assert seen["export"]["years_after_death"] == 0


@pytest.mark.anyio
async def test_media_and_dna_strategies_block_protected_output():
    api = FakeGramps(
        records={
            ("media", "m_public"): {
                "_class": "Media",
                "handle": "m_public",
                "private": False,
            },
            ("media", "m_private"): {
                "_class": "Media",
                "handle": "m_private",
                "private": True,
            },
            ("people", "p_dead"): person("p_dead"),
            ("people", "p_live"): person("p_live"),
        },
        living={"p_dead": False, "p_live": True},
    )

    async def gramps_get_media_file(ctx, handle):
        return {"handle": handle, "content": "data"}

    server = ServerPrivacy(mode="redact", policy=PrivacyPolicy(living="exclude_all"))
    public = await privacy_guard(gramps_get_media_file, server=server)(
        make_ctx(api), handle="m_public"
    )
    assert public["content"] == "data"
    with pytest.raises(ToolError):
        await privacy_guard(gramps_get_media_file, server=server)(
            make_ctx(api), handle="m_private"
        )

    async def gramps_get_dna_matches(ctx, handle, raw=False):
        return {"handle": handle, "matches": []}

    with pytest.raises(ToolError):
        await privacy_guard(gramps_get_dna_matches, server=server)(
            make_ctx(api), handle="p_dead"
        )

    async def gramps_get_person_ydna(ctx, handle, raw=False, locale=None):
        return {"handle": handle, "ydna": {}}

    with pytest.raises(ToolError):
        await privacy_guard(gramps_get_person_ydna, server=server)(
            make_ctx(api), handle="p_live"
        )
    ydna = await privacy_guard(gramps_get_person_ydna, server=server)(
        make_ctx(api), handle="p_dead"
    )
    assert ydna["handle"] == "p_dead"


@pytest.mark.anyio
async def test_capabilities_and_tree_stats_metadata():
    api = FakeGramps()

    async def gramps_get_capabilities(ctx):
        return {"server_version": "test"}

    server = ServerPrivacy(
        mode="redact",
        policy=PrivacyPolicy(living="last_name_only"),
        tool_modes={"gramps_get": "warn"},
        max_lookups=42,
    )
    result = await privacy_guard(gramps_get_capabilities, server=server)(make_ctx(api))
    assert result["privacy"]["mode"] == "redact"
    assert result["privacy"]["policy"]["living"] == "last_name_only"
    assert result["privacy"]["tool_modes"] == {"gramps_get": "warn"}
    assert result["privacy"]["max_lookups"] == 42
    assert result["privacy"]["audit_enabled"] is False
    assert "enforced" not in result["privacy"]

    async def gramps_get_tree_stats(ctx):
        return {"default_person": "p1", "object_counts": {}}

    stats = await privacy_guard(gramps_get_tree_stats, server=server)(make_ctx(api))
    assert "default_person" not in stats

    permissive = ServerPrivacy(
        mode="redact",
        policy=PrivacyPolicy(include_private=True, living="include_all"),
    )
    stats_open = await privacy_guard(gramps_get_tree_stats, server=permissive)(
        make_ctx(api)
    )
    assert stats_open["default_person"] == "p1"


# ---------------------------------------------------------------------------
# Bundle-level filter parity and strict behavior


def _bundle_fixture() -> tuple[FakeGramps, dict[str, Any]]:
    records: dict[tuple[str, str], dict[str, Any]] = {}

    def put(collection: str, record: dict[str, Any]) -> None:
        records[(collection, record["handle"])] = record

    p1 = person(
        "p1",
        "John",
        alternate_names=[
            {"first_name": "Johnny", "surname_list": [{"surname": "Smith"}]},
            {
                "first_name": "Secret",
                "surname_list": [{"surname": "Name"}],
                "private": True,
            },
        ],
        event_ref_list=[
            {"ref": "e1"},
            {"ref": "e_private", "private": True},
        ],
        attribute_list=[
            {"type": "Occupation", "value": "Teacher", "private": True},
            {"type": "Religion", "value": "None"},
        ],
        family_list=["f1"],
        note_list=["n1"],
        citation_list=["c1"],
    )
    put("people", p1)
    put("people", person("p2", "Mary"))
    put("people", person("p3", "Child"))
    put("people", person("p_private", "Hidden", private=True))
    put(
        "families",
        {
            "_class": "Family",
            "handle": "f1",
            "gramps_id": "F1",
            "private": False,
            "father_handle": "p1",
            "mother_handle": "p2",
            "child_ref_list": [{"ref": "p3"}],
            "event_ref_list": [{"ref": "e2"}],
            "citation_list": ["c2"],
            "attribute_list": [],
            "lds_ord_list": [],
            "media_list": [],
        },
    )
    put(
        "events",
        {
            "_class": "Event",
            "handle": "e1",
            "gramps_id": "E1",
            "private": False,
            "citation_list": ["c1"],
            "note_list": ["n1"],
            "place": "pl1",
        },
    )
    put(
        "events",
        {
            "_class": "Event",
            "handle": "e2",
            "gramps_id": "E2",
            "private": False,
            "citation_list": ["c2"],
            "note_list": [],
            "place": None,
        },
    )
    put(
        "events",
        {
            "_class": "Event",
            "handle": "e_private",
            "gramps_id": "E3",
            "private": True,
            "citation_list": [],
            "note_list": [],
        },
    )
    put(
        "citations",
        {
            "_class": "Citation",
            "handle": "c1",
            "gramps_id": "C1",
            "private": False,
            "source_handle": "s1",
            "page": "1",
            "confidence": 2,
        },
    )
    put(
        "citations",
        {
            "_class": "Citation",
            "handle": "c2",
            "gramps_id": "C2",
            "private": False,
            "source_handle": "s1",
            "page": "2",
            "confidence": 2,
        },
    )
    put(
        "citations",
        {
            "_class": "Citation",
            "handle": "c_private",
            "gramps_id": "C3",
            "private": True,
            "source_handle": "s1",
        },
    )
    put(
        "sources",
        {
            "_class": "Source",
            "handle": "s1",
            "gramps_id": "S1",
            "private": False,
            "title": "Source",
            "reporef_list": [{"ref": "r1"}],
        },
    )
    put(
        "repositories",
        {
            "_class": "Repository",
            "handle": "r1",
            "gramps_id": "R1",
            "private": False,
        },
    )
    put(
        "notes",
        {
            "_class": "Note",
            "handle": "n1",
            "gramps_id": "N1",
            "private": False,
            "text": {"string": "note"},
        },
    )
    put(
        "notes",
        {
            "_class": "Note",
            "handle": "n_private",
            "gramps_id": "N2",
            "private": True,
            "text": {"string": "secret"},
        },
    )
    put(
        "places",
        {
            "_class": "Place",
            "handle": "pl1",
            "gramps_id": "P1",
            "private": False,
            "name": {"value": "Place"},
        },
    )

    def citation_summary(citation: dict[str, Any]) -> dict[str, Any]:
        return {
            "citation_handle": citation["handle"],
            "citation_gramps_id": citation["gramps_id"],
            "page": citation.get("page"),
            "confidence": citation.get("confidence"),
            "confidence_label": None,
            "source_handle": citation.get("source_handle"),
            "source_title": "Source",
            "source_status": "fetched",
        }

    c1 = citation_summary(records[("citations", "c1")])
    c2 = citation_summary(records[("citations", "c2")])
    c_private = citation_summary(records[("citations", "c_private")])
    source_summary = {
        "handle": "s1",
        "gramps_id": "S1",
        "title": "Source",
        "author": None,
        "pubinfo": None,
        "repository_handles": ["r1"],
    }

    def fact(fact_key: str, value: str, citation: dict[str, Any]) -> dict[str, Any]:
        handle = citation["citation_handle"]
        return {
            "fact_key": fact_key,
            "value": value,
            "direct_citations": [citation],
            "inherited_citations": [],
            "citations": [citation],
            "direct_citation_handles": [handle],
            "inherited_citation_handles": [],
            "citation_handles": [handle],
            "citation_count": 1,
            "direct_citation_count": 1,
            "inherited_citation_count": 0,
            "missing_citation_handles": [],
            "direct_missing_citation_handles": [],
            "inherited_missing_citation_handles": [],
            "requires_citation": True,
            "citations_truncated": False,
            "evidence_status": "cited",
            "source_handles": ["s1"],
            "source_count": 1,
            "confidence": 2,
            "confidence_label": "Normal",
        }

    bundle = {
        "person": p1,
        "person_summary": {
            "handle": "p1",
            "gramps_id": "I-p1",
            "name": "John Smith",
        },
        "facts": [
            fact("person", "John Smith", c1),
            fact("event:e1", "1900", c1),
            fact("event:e_private", "secret", c_private),
            fact("attribute:0", "Teacher", c1),
            fact("name:alternate:1", "Secret Name", c1),
        ],
        "citations": [c1, c2, c_private],
        "citation_map": {
            "c1": c1,
            "c2": c2,
            "c_private": c_private,
        },
        "sources": [source_summary],
        "notes": [records[("notes", "n1")], records[("notes", "n_private")]],
        "media": [],
        "event_infos": [
            {
                "handle": "e1",
                "gramps_id": "E1",
                "fact_key": "event:e1",
                "date_value": "1900",
                "place_handle": "pl1",
                "place_status": "fetched",
                "place_value": "Place",
                "place_details": {},
                "place_complete": True,
            },
            {
                "handle": "e_private",
                "gramps_id": "E3",
                "fact_key": "event:e_private",
                "date_value": None,
                "place_handle": None,
                "place_status": "missing",
                "place_value": None,
                "place_details": None,
                "place_complete": True,
            },
        ],
        "family_event_infos": [
            {
                "handle": "e2",
                "gramps_id": "E2",
                "fact_key": "event:e2",
                "family_handle": "f1",
                "date_value": None,
                "place_handle": None,
                "place_status": "missing",
                "place_value": None,
                "place_details": None,
                "place_complete": True,
            }
        ],
        "families": [records[("families", "f1")]],
        "parent_families": [],
        "place_map": {"pl1": records[("places", "pl1")]},
        "events_complete": True,
        "missing": {},
        "truncated": False,
    }
    api = FakeGramps(
        records=records,
        living={"p1": False, "p2": False, "p3": False, "p_private": True},
    )
    return api, bundle


@pytest.mark.anyio
async def test_privacy_bundles_matches_research_assistant_filter():
    from gramps_mcp.research_assistant import (
        _filter_bundle_for_privacy as original_filter,
    )

    api, bundle = _bundle_fixture()
    policy = PrivacyPolicy(include_private=False, living="exclude_all")
    original = await original_filter(make_ctx(api), bundle, policy, include_family=True)
    copied = await filter_bundle_for_privacy(
        make_ctx(api), bundle, policy, include_family=True
    )
    assert copied == original
    # Private facts/citations/notes/related people must not survive.
    assert all(
        fact["fact_key"] not in {"event:e_private", "attribute:0", "name:alternate:1"}
        for fact in copied["facts"]
    )
    assert "c_private" not in copied["citation_map"]
    assert all(note.get("handle") != "n_private" for note in copied["notes"])
    assert "p_private" not in copied["related_people"]


@pytest.mark.anyio
async def test_privacy_bundles_strict_omits_unknown_living_anchor():
    api, bundle = _bundle_fixture()
    api.living["p1"] = "unknown"
    policy = PrivacyPolicy(include_private=False, living="full_name_only")
    filtered = await filter_bundle_for_privacy(
        make_ctx(api), bundle, policy, strict=True
    )
    assert filtered["anchor_excluded"] is True
    assert filtered["privacy"]["anchor_exclusion_reason"] == "living"
    assert filtered["facts"] == []


@pytest.mark.anyio
async def test_relationship_labels_are_dropped_in_enforced_modes():
    api = FakeGramps(
        records={
            ("people", "p1"): person("p1", "Alice"),
            ("people", "p2"): person("p2", "Bob"),
        },
        living={"p1": False, "p2": False},
    )

    async def gramps_get_relationship(ctx, handle1, handle2, depth=15, all_paths=False):
        return {
            "handle1": handle1,
            "handle2": handle2,
            "result": {
                "relationship": "spouse",
                "relationship_string": "Spouse",
                "label": "spouse label",
            },
        }

    server = ServerPrivacy(mode="redact", policy=PrivacyPolicy(living="exclude_all"))
    result = await privacy_guard(gramps_get_relationship, server=server)(
        make_ctx(api), handle1="p1", handle2="p2"
    )
    assert result["result"] == {}


@pytest.mark.anyio
async def test_ydna_blocked_for_living_anchor_even_in_name_modes():
    api = FakeGramps(
        records={("people", "p_live"): person("p_live")},
        living={"p_live": True},
    )

    async def gramps_get_person_ydna(ctx, handle, raw=False, locale=None):
        return {"handle": handle, "ydna": {}}

    server = ServerPrivacy(mode="redact", policy=PrivacyPolicy(living="full_name_only"))
    with pytest.raises(ToolError):
        await privacy_guard(gramps_get_person_ydna, server=server)(
            make_ctx(api), handle="p_live"
        )


@pytest.mark.anyio
async def test_monitoring_strict_drops_only_the_unverified_event():
    api = FakeGramps(living={"p_dead": False})

    async def gramps_poll_changes(ctx, policy=None, **kwargs):
        return {
            "events": [
                {
                    "object_type": "person",
                    "payload": {"new": person("p_private", private=True)},
                },
                {
                    "object_type": "person",
                    "payload": {"new": person("p_dead")},
                },
            ],
            "count": 2,
        }

    server = ServerPrivacy(mode="strict", policy=PrivacyPolicy(living="exclude_all"))
    result = await privacy_guard(gramps_poll_changes, server=server)(make_ctx(api))
    assert result["count"] == 1
    assert result["events"][0]["payload"]["new"]["handle"] == "p_dead"


@pytest.mark.anyio
async def test_policy_defaults_are_clamped_for_policy_tools():
    api = FakeGramps()

    async def gramps_export_tree_redacted(ctx, policy=None):
        return {"policy": policy.model_dump() if policy else None}

    server = ServerPrivacy(
        mode="strict",
        policy=PrivacyPolicy(
            include_private=False,
            living="exclude_all",
            years_after_death=5,
        ),
    )
    result = await privacy_guard(gramps_export_tree_redacted, server=server)(
        make_ctx(api)
    )
    assert result["policy"] == {
        "include_private": False,
        "living": "exclude_all",
        "years_after_death": 5,
    }

    async def gramps_get_person_briefing(ctx, handle="p1", policy=None):
        return {"policy": policy.model_dump() if policy else None}

    briefing = await privacy_guard(gramps_get_person_briefing, server=server)(
        make_ctx(api),
        policy={"include_private": True, "living": "include_all"},
    )
    assert briefing["policy"] == {
        "include_private": False,
        "living": "exclude_all",
        "years_after_death": 5,
    }
    assert briefing["privacy"]["mode"] == "strict"


def test_guard_preserves_tool_metadata():
    async def gramps_list(ctx, object_type="person"):
        """List objects."""
        return {}

    wrapped = privacy_guard(gramps_list, server=ServerPrivacy(mode="off"))
    assert wrapped.__name__ == "gramps_list"
    assert wrapped.__doc__ == "List objects."


def test_collect_record_slots_ignores_private_metadata_dicts():
    payload = {
        "private": True,
        "nested": {"private": True, "value": 1},
        "summary": {
            "object_type": "person",
            "handle": "p_summary",
            "gramps_id": "I-p_summary",
            "private": True,
            "private_record": True,
            "policy": {"include_private": False},
            "action": "omit_private",
        },
        "items": [
            {"_class": "Person", "handle": "p1", "primary_name": {}},
        ],
    }
    slots = collect_record_slots(payload)
    assert [slot.record.get("handle") for slot in slots] == ["p1"]
    assert strategy_for("gramps_get") == "record_tree"


# ---------------------------------------------------------------------------
# Review-finding regressions (items 1-8, 10-12)


def _evidence_tree() -> FakeGramps:
    records: dict[tuple[str, str], dict[str, Any]] = {}

    def put(collection: str, record: dict[str, Any]) -> None:
        records[(collection, record["handle"])] = record

    put(
        "people",
        person(
            "p1",
            "John",
            event_ref_list=[
                {"ref": "e1"},
                {"ref": "e_private", "private": True},
            ],
            family_list=["f1"],
            note_list=["n1", "n_private"],
            citation_list=["c1", "c_private"],
            media_list=[{"ref": "m_private"}],
        ),
    )
    put("people", person("p2", "Mary"))
    put("people", person("p3", "Child"))
    put(
        "families",
        {
            "_class": "Family",
            "handle": "f1",
            "gramps_id": "F1",
            "private": False,
            "father_handle": "p1",
            "mother_handle": "p2",
            "child_ref_list": [{"ref": "p3"}],
            "event_ref_list": [{"ref": "e2"}],
            "citation_list": ["c2"],
            "attribute_list": [],
            "lds_ord_list": [],
            "media_list": [],
        },
    )
    for handle, private, citations, place in (
        ("e1", False, ["c1"], "pl1"),
        ("e2", False, ["c2"], None),
        ("e_private", True, [], None),
    ):
        put(
            "events",
            {
                "_class": "Event",
                "handle": handle,
                "gramps_id": handle.upper(),
                "private": private,
                "citation_list": citations,
                "note_list": [],
                "place": place,
                "date": {},
                "type": {"string": "Birth"},
            },
        )
    put(
        "citations",
        {
            "_class": "Citation",
            "handle": "c1",
            "gramps_id": "C1",
            "private": False,
            "source_handle": "s1",
            "page": "1",
            "confidence": 2,
        },
    )
    put(
        "citations",
        {
            "_class": "Citation",
            "handle": "c2",
            "gramps_id": "C2",
            "private": False,
            "source_handle": "s1",
            "page": "2",
            "confidence": 2,
        },
    )
    put(
        "citations",
        {
            "_class": "Citation",
            "handle": "c_private",
            "gramps_id": "C3",
            "private": True,
            "source_handle": "s_private",
            "page": "secret page",
            "confidence": 3,
        },
    )
    put(
        "sources",
        {
            "_class": "Source",
            "handle": "s1",
            "gramps_id": "S1",
            "private": False,
            "title": "Parish Register",
            "reporef_list": [],
        },
    )
    put(
        "sources",
        {
            "_class": "Source",
            "handle": "s_private",
            "gramps_id": "S2",
            "private": True,
            "title": "Secret Source",
            "reporef_list": [],
        },
    )
    put(
        "notes",
        {
            "_class": "Note",
            "handle": "n1",
            "gramps_id": "N1",
            "private": False,
            "text": {"string": "public note"},
        },
    )
    put(
        "notes",
        {
            "_class": "Note",
            "handle": "n_private",
            "gramps_id": "N2",
            "private": True,
            "text": {"string": "secret note"},
        },
    )
    put(
        "places",
        {
            "_class": "Place",
            "handle": "pl1",
            "gramps_id": "PL1",
            "private": False,
            "name": {"value": "Boston"},
        },
    )
    put(
        "media",
        {"_class": "Media", "handle": "m_private", "private": True},
    )
    return FakeGramps(
        records=records,
        living={"p1": False, "p2": False, "p3": False},
    )


_PRIVATE_MARKERS = (
    "e_private",
    "c_private",
    "s_private",
    "n_private",
    "m_private",
    "Secret Source",
    "secret page",
    "secret note",
)


def _payload_text(result: dict[str, Any]) -> str:
    return json.dumps({key: value for key, value in result.items() if key != "privacy"})


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("tool_name", "kwargs"),
    [
        ("gramps_get_person_evidence", {"handle": "p1"}),
        ("gramps_get_proof_summary", {"handle": "p1"}),
        ("gramps_find_evidence_conflicts", {"handle": "p1"}),
        (
            "gramps_get_fact_evidence",
            {"object_type": "person", "handle": "p1"},
        ),
        (
            "gramps_get_fact_evidence",
            {"object_type": "event", "handle": "e_private"},
        ),
    ],
)
async def test_real_evidence_outputs_do_not_leak_private_data(tool_name, kwargs):
    import gramps_mcp.evidence as evidence

    tool = getattr(evidence, tool_name)
    api = _evidence_tree()
    raw = await tool(make_ctx(api), **kwargs)
    raw_text = json.dumps(raw)
    # The unguarded tool does leak, proving the fixture exercises the path.
    if tool_name != "gramps_find_evidence_conflicts":
        assert any(marker in raw_text for marker in _PRIVATE_MARKERS)

    server = ServerPrivacy(mode="redact", policy=PrivacyPolicy(living="exclude_all"))
    guarded = await privacy_guard(tool, server=server)(make_ctx(api), **kwargs)
    text = _payload_text(guarded)
    for marker in _PRIVATE_MARKERS:
        assert marker not in text, (tool_name, marker)


@pytest.mark.anyio
async def test_real_research_log_filters_private_notes_and_origins():
    from gramps_mcp.evidence import gramps_get_research_log
    from gramps_mcp.research_log import build_entry, render_entry

    api = _evidence_tree()
    public_entry = build_entry(objective="Public search", result="found")
    secret_entry = build_entry(
        objective="Secret search",
        result="found",
        citation_handle="c_private",
    )
    api.records[("notes", "n1")]["text"] = {"string": render_entry(public_entry)}
    api.records[("notes", "n_private")]["text"] = {"string": render_entry(secret_entry)}
    api.records[("notes", "n_cites_private")] = {
        "_class": "Note",
        "handle": "n_cites_private",
        "private": False,
        "text": {"string": render_entry(secret_entry)},
    }
    api.records[("people", "p1")]["note_list"].append("n_cites_private")

    raw = await gramps_get_research_log(
        make_ctx(api), object_type="person", handle="p1"
    )
    assert raw["count"] == 3

    server = ServerPrivacy(mode="redact", policy=PrivacyPolicy(living="exclude_all"))
    guarded = await privacy_guard(gramps_get_research_log, server=server)(
        make_ctx(api), object_type="person", handle="p1"
    )
    assert guarded["count"] == 1
    assert [entry["objective"] for entry in guarded["entries"]] == ["Public search"]
    assert "Secret search" not in _payload_text(guarded)


@pytest.mark.anyio
async def test_research_log_for_living_anchor_is_omitted():
    from gramps_mcp.evidence import gramps_get_research_log

    api = _evidence_tree()
    api.living["p1"] = True
    server = ServerPrivacy(mode="redact", policy=PrivacyPolicy(living="exclude_all"))
    guarded = await privacy_guard(gramps_get_research_log, server=server)(
        make_ctx(api), object_type="person", handle="p1"
    )
    assert guarded["omitted"] is True
    assert guarded["entries"] == []
    assert guarded["handle"] is None

    strict = ServerPrivacy(mode="strict", policy=PrivacyPolicy(living="exclude_all"))
    with pytest.raises(ToolError):
        await privacy_guard(gramps_get_research_log, server=strict)(
            make_ctx(api), object_type="person", handle="p1"
        )


def _timeline_payload() -> dict[str, Any]:
    # Shape follows Gramps Web TimelineEventProfileSchema: profiles have no
    # ``_class`` and embed person/place profiles plus derived labels.
    return {
        "handle": "p1",
        "count": 3,
        "total": 3,
        "items": [
            {
                "handle": "e1",
                "gramps_id": "E1",
                "type": "Birth",
                "date": "1900",
                "label": "Birth of Alice Smith",
                "age": "0",
                "person": {
                    "handle": "p1",
                    "gramps_id": "I-p1",
                    "name_display": "Alice Smith",
                    "name_given": "Alice",
                    "name_surname": "Smith",
                    "relationship": "self",
                    "birth": {"date": "1900", "place": "Secret Town"},
                    "alternate_names_display": ["Hidden Alias"],
                },
                "place": {
                    "gramps_id": "PL_PRIVATE",
                    "name": "Secret Town",
                    "lat": 1.0,
                    "long": 2.0,
                },
                "media": ["m_private", "m_public"],
            },
            {
                "handle": "e_private",
                "gramps_id": "E2",
                "type": "Death",
                "date": "1990",
                "description": "Secret death",
                "person": {"handle": "p1", "name_display": "Alice Smith"},
            },
            {
                "handle": "e3",
                "gramps_id": "E3",
                "type": "Birth",
                "date": "1990",
                "label": "Birth of Son",
                "person": {
                    "handle": "p_living",
                    "name_display": "Living Son",
                    "name_given": "Living",
                    "name_surname": "Son",
                },
            },
        ],
    }


@pytest.mark.anyio
async def test_timeline_profiles_are_verified_and_sanitized():
    api = FakeGramps(
        records={
            ("events", "e1"): {"_class": "Event", "handle": "e1", "private": False},
            ("events", "e_private"): {
                "_class": "Event",
                "handle": "e_private",
                "private": True,
            },
            ("events", "e3"): {"_class": "Event", "handle": "e3", "private": False},
            ("people", "p1"): person("p1", "Alice"),
            ("people", "p_living"): person("p_living", "Living"),
            ("places", "pl_private"): {
                "_class": "Place",
                "handle": "pl_private",
                "gramps_id": "PL_PRIVATE",
                "private": True,
            },
            ("media", "m_private"): {
                "_class": "Media",
                "handle": "m_private",
                "private": True,
            },
            ("media", "m_public"): {
                "_class": "Media",
                "handle": "m_public",
                "private": False,
            },
        },
        living={"p1": False, "p_living": True},
    )

    async def gramps_get_person_timeline(ctx, handle="p1", **kwargs):
        return _timeline_payload()

    # FakeGramps.get_list filters by handles; teach it gramps_id lookup.
    original_get_list = api.get_list

    async def get_list(path, params=None):
        params = params or {}
        if path == "/api/places/" and params.get("gramps_id"):
            api.calls.append(("LIST", path, params))
            items = [
                record
                for (collection, _h), record in api.records.items()
                if collection == "places"
                and record.get("gramps_id") == params["gramps_id"]
            ]
            return {"items": items}
        return await original_get_list(path, params)

    api.get_list = get_list  # type: ignore[method-assign]

    for mode in ("redact", "strict"):
        server = ServerPrivacy(
            mode=mode,  # type: ignore[arg-type]
            policy=PrivacyPolicy(living="exclude_all"),
        )
        result = await privacy_guard(gramps_get_person_timeline, server=server)(
            make_ctx(api), handle="p1"
        )
        text = _payload_text(result)
        assert [item["handle"] for item in result["items"]] == ["e1"]
        for marker in (
            "Secret Town",
            "Hidden Alias",
            "m_private",
            "Living Son",
            "Secret death",
            "Birth of",
            "relationship",
        ):
            assert marker not in text, (mode, marker)
        assert result["items"][0]["media"] == ["m_public"]
        assert result["privacy"]["complete"] is False


@pytest.mark.anyio
async def test_timeline_living_name_modes_rewrite_profile_names():
    api = FakeGramps(
        records={
            ("events", "e3"): {"_class": "Event", "handle": "e3", "private": False},
            ("people", "p_living"): person("p_living", "Living"),
        },
        living={"p_living": True},
    )

    async def gramps_get_people_timeline(ctx, **kwargs):
        return {"items": [_timeline_payload()["items"][2]], "count": 1}

    server = ServerPrivacy(
        mode="redact", policy=PrivacyPolicy(living="replace_complete_name")
    )
    result = await privacy_guard(gramps_get_people_timeline, server=server)(
        make_ctx(api)
    )
    profile = result["items"][0]["person"]
    assert profile["name_display"] == LIVING_NAME
    assert "Living Son" not in _payload_text(result)


def _merge_plan_payload() -> dict[str, Any]:
    # Mirrors merge.gramps_plan_merge: summaries with labels, field entries,
    # structural diff changes, and a result_preview with a full record.
    return {
        "object_type": "person",
        "phoenix": {"handle": "p1", "gramps_id": "I-p1", "label": "Alice Smith"},
        "titanic": {"handle": "p2", "gramps_id": "I-p2", "label": "Bob Smith"},
        "plan": {"object_type": "person", "phoenix_handle": "p1"},
        "fields": {
            "note_list": {"phoenix": ["n_private"], "titanic": ["n_public"]},
            "primary_name": {
                "phoenix": {"first_name": "Alice", "private": True},
                "titanic": {"first_name": "Bob"},
            },
        },
        "changes": [{"path": "note_list", "old": ["n_private"], "new": ["n_public"]}],
        "result_preview": {
            "object_type": "person",
            "handle": "p1",
            "gramps_id": "I-p1",
            "label": "Alice Smith",
            "changed_fields": ["note_list"],
            "object": {
                "_class": "Person",
                "handle": "p1",
                "private": False,
                "primary_name": {
                    "first_name": "Alice",
                    "surname_list": [{"surname": "Smith"}],
                },
                "alternate_names": [{"first_name": "Secret Alias", "private": True}],
                "note_list": ["n_private", "n_public"],
            },
        },
        "warnings": ["Merged private record n_private"],
        "conflicts": [],
        "unresolved_conflicts": [],
    }


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["redact", "strict"])
async def test_merge_plan_redacts_nested_entries_references_and_labels(mode):
    api = FakeGramps(
        records={
            ("people", "p1"): person("p1", "Alice"),
            ("people", "p2"): person("p2", "Bob"),
            ("notes", "n_private"): {
                "_class": "Note",
                "handle": "n_private",
                "private": True,
            },
            ("notes", "n_public"): {
                "_class": "Note",
                "handle": "n_public",
                "private": False,
            },
        },
        living={"p1": False, "p2": False},
    )

    async def gramps_plan_merge(ctx, object_type, phoenix_handle, titanic_handle):
        return _merge_plan_payload()

    server = ServerPrivacy(
        mode=mode,  # type: ignore[arg-type]
        policy=PrivacyPolicy(living="exclude_all"),
    )
    result = await privacy_guard(gramps_plan_merge, server=server)(
        make_ctx(api),
        object_type="person",
        phoenix_handle="p1",
        titanic_handle="p2",
    )
    text = _payload_text(result)
    for marker in ("n_private", "Secret Alias", '"label"', "warnings"):
        assert marker not in text, marker
    assert result["changes"][0]["new"] == ["n_public"]
    assert result["result_preview"]["object"]["note_list"] == ["n_public"]


def _diff_change_output() -> dict[str, Any]:
    from gramps_mcp.diff import Change, FieldChange, redact_change_for_output

    change = Change(
        action="update",
        object_type="person",
        handle="p1",
        fields=[
            FieldChange(
                path="note_list",
                kind="change",
                current=["n_private"],
                incoming=["n_public"],
                base=["n_private"],
                current_meta={"note:n_private": {"role": "private"}},
                incoming_meta={"note:n_public": {"role": "public"}},
            )
        ],
        payload={
            "_class": "Person",
            "handle": "p1",
            "private": False,
            "primary_name": {"first_name": "Alice"},
            "note_list": ["n_private", "n_public"],
            "alternate_names": [{"first_name": "Secret Alias", "private": True}],
        },
        impact={
            "referenced_by": {"person": ["p_private", "p1"], "event": ["e1"]},
            "counts": {"person": 2, "event": 1},
            "total": 3,
        },
        merge_plan={"phoenix_handle": "p1", "titanic_handle": "p_private"},
        resolution={"value": ["n_private"]},
    )
    # Use the diff module's own output redaction (as diff_tools does) with a
    # permissive-ish session policy, so the guard must do the real work.
    redacted = redact_change_for_output(
        change,
        PrivacyPolicy(include_private=True, living="include_all"),
        False,
    )
    return json.loads(json.dumps(redacted))


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["redact", "strict"])
async def test_diff_change_payload_and_side_channels_are_redacted(mode):
    api = FakeGramps(
        records={
            ("people", "p1"): person("p1", "Alice"),
            ("people", "p_private"): person("p_private", "Hidden", private=True),
            ("notes", "n_private"): {
                "_class": "Note",
                "handle": "n_private",
                "private": True,
            },
            ("notes", "n_public"): {
                "_class": "Note",
                "handle": "n_public",
                "private": False,
            },
            ("events", "e1"): {"_class": "Event", "handle": "e1", "private": False},
        },
        living={"p1": False},
    )
    output = _diff_change_output()
    assert "n_private" in json.dumps(output)

    async def gramps_get_diff_change(ctx, session_id, change_id, privacy=None):
        return json.loads(json.dumps(output))

    server = ServerPrivacy(
        mode=mode,  # type: ignore[arg-type]
        policy=PrivacyPolicy(living="exclude_all"),
    )
    result = await privacy_guard(gramps_get_diff_change, server=server)(
        make_ctx(api),
        session_id="diff_0000000000000000",
        change_id="chg_0000000000000000",
    )
    text = _payload_text(result)
    for marker in ("n_private", "p_private", "Secret Alias"):
        assert marker not in text, marker
    assert result["payload"]["note_list"] == ["n_public"]
    assert result["impact"]["referenced_by"] == {
        "person": ["p1"],
        "event": ["e1"],
    }
    assert result["impact"]["total"] == 2


@pytest.mark.anyio
async def test_diff_change_for_private_record_fails_closed_in_strict():
    output = _diff_change_output()
    output["handle"] = "p_private"
    output["payload"]["handle"] = "p_private"
    output["payload"]["private"] = True
    api = FakeGramps(
        records={
            ("people", "p_private"): person("p_private", "Hidden", private=True),
        },
    )

    async def gramps_get_diff_change(ctx, session_id, change_id, privacy=None):
        return json.loads(json.dumps(output))

    strict = ServerPrivacy(mode="strict", policy=PrivacyPolicy(living="exclude_all"))
    with pytest.raises(ToolError):
        await privacy_guard(gramps_get_diff_change, server=strict)(
            make_ctx(api),
            session_id="diff_0000000000000000",
            change_id="chg_0000000000000000",
        )
    redact = ServerPrivacy(mode="redact", policy=PrivacyPolicy(living="exclude_all"))
    result = await privacy_guard(gramps_get_diff_change, server=redact)(
        make_ctx(api),
        session_id="diff_0000000000000000",
        change_id="chg_0000000000000000",
    )
    assert result["privacy_omitted"] is True
    assert "Hidden" not in _payload_text(result)


@pytest.mark.anyio
async def test_metadata_handles_are_resolved_and_sanitized():
    api = FakeGramps(
        records={
            ("notes", "n_private"): {
                "_class": "Note",
                "handle": "n_private",
                "private": True,
            },
            ("notes", "n_public"): {
                "_class": "Note",
                "handle": "n_public",
                "private": False,
            },
            ("people", "p1"): person("p1"),
            ("people", "p_private"): person("p_private", private=True),
        },
        living={"p1": False},
    )
    server = ServerPrivacy(mode="redact", policy=PrivacyPolicy(living="exclude_all"))

    async def gramps_get_recent_changes(ctx, **kwargs):
        return {
            "count": 2,
            "items": [
                {
                    "id": 1,
                    "changes": [
                        {
                            "obj_class": "Note",
                            "obj_handle": "n_private",
                            "trans_type": 1,
                        },
                        {
                            "obj_class": "Note",
                            "obj_handle": "n_public",
                            "trans_type": 1,
                        },
                    ],
                }
            ],
        }

    changes = await privacy_guard(gramps_get_recent_changes, server=server)(
        make_ctx(api)
    )
    assert "n_private" not in _payload_text(changes)
    assert changes["items"][0]["changes"][0]["obj_handle"] == "n_public"

    async def gramps_list_proposals(ctx, **kwargs):
        return {
            "items": [
                {
                    "id": "prop_1",
                    "object_type": "person",
                    "handle": "p_private",
                    "title": "Update person p_private",
                },
                {
                    "id": "prop_2",
                    "operation": "merge",
                    "object_type": "person",
                    "handle": "p1",
                    "related_handle": "p_private",
                    "title": "Merge person p1",
                },
                {"id": "prop_3", "object_type": "person", "handle": "p1"},
            ]
        }

    proposals = await privacy_guard(gramps_list_proposals, server=server)(make_ctx(api))
    assert [item["id"] for item in proposals["items"]] == ["prop_3"]

    async def gramps_list_write_batches(ctx, **kwargs):
        return {
            "batches": [
                {
                    "id": "wb1",
                    "operations": [
                        {"object_type": "note", "target_handle": "n_private"},
                        {"object_type": "note", "target_handle": "n_public"},
                    ],
                }
            ]
        }

    batches = await privacy_guard(gramps_list_write_batches, server=server)(
        make_ctx(api)
    )
    assert "n_private" not in _payload_text(batches)

    async def gramps_get_object_history(ctx, object_type, handle, **kwargs):
        return {"object_type": object_type, "handle": handle, "items": [{"id": 9}]}

    history = await privacy_guard(gramps_get_object_history, server=server)(
        make_ctx(api), object_type="person", handle="p_private"
    )
    assert history["items"] == []
    assert history["privacy_omitted"] is True


@pytest.mark.anyio
async def test_semantic_titles_and_snippets_come_from_redacted_records():
    api = FakeGramps(
        records={
            ("people", "p1"): person(
                "p1",
                "Alice",
                primary_name={
                    "first_name": "Secretname",
                    "surname_list": [{"surname": "Smith"}],
                    "private": True,
                },
            ),
            ("people", "p_living"): person("p_living", "Livia"),
        },
        living={"p1": False, "p_living": True},
    )

    async def gramps_semantic_search(ctx, query, **kwargs):
        return {
            "query": query,
            "count": 2,
            "results": [
                {
                    "object_type": "person",
                    "handle": "p1",
                    "title": "Secretname Smith",
                    "snippet": "Name: Secretname Smith",
                    "private": False,
                    "citations": {"count": 0, "items": []},
                    "extra": {},
                },
                {
                    "object_type": "person",
                    "handle": "p_living",
                    "title": "Livia Smith",
                    "snippet": "Name: Livia Smith",
                    "private": False,
                    "citations": {"count": 0, "items": []},
                    "extra": {},
                },
            ],
        }

    server = ServerPrivacy(mode="redact", policy=PrivacyPolicy(living="exclude_all"))
    result = await privacy_guard(gramps_semantic_search, server=server)(
        make_ctx(api), query="smith"
    )
    text = _payload_text(result)
    assert "Secretname" not in text
    assert "Livia" not in text
    assert [item["handle"] for item in result["results"]] == ["p1"]
    assert PRIVATE_NAME in result["results"][0]["title"]


@pytest.mark.anyio
async def test_metadata_sanitization_applies_to_all_metadata_tools():
    api = FakeGramps()
    server = ServerPrivacy(mode="redact", policy=PrivacyPolicy(living="exclude_all"))

    async def gramps_get_metadata(ctx, **kwargs):
        return {
            "metadata": {
                "default_person": "p_home",
                "database": {"name": "tree"},
            }
        }

    result = await privacy_guard(gramps_get_metadata, server=server)(make_ctx(api))
    assert "p_home" not in _payload_text(result)
    assert result["metadata"]["database"] == {"name": "tree"}

    async def gramps_get_tree(ctx, tree_id="-"):
        return {"tree": {"id": "t", "default_person": "p_home"}}

    tree = await privacy_guard(gramps_get_tree, server=server)(make_ctx(api))
    assert "p_home" not in _payload_text(tree)


@pytest.mark.anyio
async def test_bundle_filter_respects_server_budget_and_deadline():
    api, bundle = _bundle_fixture()
    budget = LookupBudget(limit=0)
    filtered = await filter_bundle_for_privacy(
        make_ctx(api),
        bundle,
        PrivacyPolicy(include_private=False, living="full_name_only"),
        budget=budget,
    )
    # No lookups may be issued, and unresolved references fail closed.
    assert not [
        call
        for call in api.calls
        if call[0] in {"GET", "LIST"} and "/living/" in call[1]
    ]
    assert budget.used == 0
    assert "c1" not in filtered["citation_map"]

    class SlowGramps(FakeGramps):
        async def get_list(self, path, params=None):
            await asyncio.sleep(5)
            return await super().get_list(path, params)

        async def get_json(self, path, params=None):
            await asyncio.sleep(5)
            return await super().get_json(path, params)

    slow = SlowGramps(records=api.records, living=api.living)
    deadline = LookupBudget(limit=100, timeout=0.05)
    started = asyncio.get_event_loop().time()
    from gramps_mcp.privacy_mode import resolve_private_references_budgeted

    private, complete = await resolve_private_references_budgeted(
        make_ctx(slow),
        [{"note_list": ["n1"]}],
        PrivacyPolicy(),
        deadline,
    )
    assert asyncio.get_event_loop().time() - started < 2
    assert complete is False
    assert private == {"n1"}


@pytest.mark.anyio
async def test_review_proposal_wrappers_are_not_over_redacted():
    api = FakeGramps(records={("people", "p1"): person("p1")}, living={"p1": False})

    async def gramps_get_proposal(ctx, proposal_id):
        return {
            "id": proposal_id,
            "operation": "update",
            "object_type": "person",
            "handle": "p1",
            "data": {"gender": 0},
            "preview": {
                "changes": [{"path": "gender", "old": 1, "new": 0}],
                "object": {**person("p1"), "gender": 0},
            },
            "merge": True,
            "comments": [],
            "history": [],
        }

    server = ServerPrivacy(mode="redact", policy=PrivacyPolicy(living="exclude_all"))
    result = await privacy_guard(gramps_get_proposal, server=server)(
        make_ctx(api), proposal_id="prop_0000000000000000"
    )
    # Deceased target: partial update data and wrappers stay intact.
    assert result["data"] == {"gender": 0}
    assert result["merge"] is True
    assert result["preview"]["changes"] == [{"path": "gender", "old": 1, "new": 0}]
    assert result["preview"]["object"]["primary_name"]["first_name"] == "Alice"


@pytest.mark.anyio
async def test_update_subscription_without_policy_keeps_stored_policy():
    api = FakeGramps()
    seen: dict[str, Any] = {}

    async def gramps_update_change_subscription(
        ctx, subscription_id, policy=None, **kwargs
    ):
        seen["policy"] = policy
        return {"id": subscription_id}

    server = ServerPrivacy(mode="redact", policy=PrivacyPolicy(living="exclude_all"))
    await privacy_guard(gramps_update_change_subscription, server=server)(
        make_ctx(api), subscription_id="chg_0000000000000000"
    )
    assert seen["policy"] is None

    await privacy_guard(gramps_update_change_subscription, server=server)(
        make_ctx(api),
        subscription_id="chg_0000000000000000",
        policy={"include_private": True, "living": "include_all"},
    )
    # Subscription policies are stored unchanged; monitoring.py clamps them
    # at use time, so the guard must not rewrite the caller's value.
    assert seen["policy"] == {
        "include_private": True,
        "living": "include_all",
    }


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("tool_name", "kwargs"),
    [
        (
            "gramps_plan_merge",
            {"object_type": "person", "phoenix_handle": "p1", "titanic_handle": "p2"},
        ),
        ("gramps_get_diff_session", {"session_id": "diff_0000000000000000"}),
        ("gramps_get_privacy_summary", {"object_type": "person", "handle": "p1"}),
        ("gramps_get_metadata", {}),
    ],
)
async def test_warn_mode_reports_not_analyzed_outputs(tool_name, kwargs):
    async def tool(ctx, **call_kwargs):
        return {"object_type": "person"}

    tool.__name__ = tool_name
    server = ServerPrivacy(mode="warn", policy=PrivacyPolicy(living="exclude_all"))
    result = await privacy_guard(tool, server=server)(make_ctx(FakeGramps()), **kwargs)
    privacy = result["privacy"]
    assert privacy["enforced"] is False
    assert privacy["warnings"], tool_name


@pytest.mark.anyio
async def test_derived_handle_collection_covers_citations_repositories_missing_and_refs():
    api = FakeGramps(
        records={
            ("citations", "c_private"): {
                "_class": "Citation",
                "handle": "c_private",
                "private": True,
            },
            ("citations", "c_public"): {
                "_class": "Citation",
                "handle": "c_public",
                "private": False,
            },
            ("sources", "s1"): {
                "_class": "Source",
                "handle": "s1",
                "private": False,
            },
            ("repositories", "r_private"): {
                "_class": "Repository",
                "handle": "r_private",
                "private": True,
            },
            ("repositories", "r_public"): {
                "_class": "Repository",
                "handle": "r_public",
                "private": False,
            },
            ("notes", "n_private"): {
                "_class": "Note",
                "handle": "n_private",
                "private": True,
            },
            ("notes", "n_public"): {
                "_class": "Note",
                "handle": "n_public",
                "private": False,
            },
            ("people", "p_private"): person("p_private", private=True),
            ("people", "p_public"): person("p_public"),
        },
        living={"p_public": False},
    )
    payload = {
        "object_type": "source",
        "source": {
            "handle": "s1",
            "repository_handles": ["r_private", "r_public"],
        },
        "citation_list": ["c_private", "c_public"],
        "missing_handles": {
            "citation": ["c_private", "c_public"],
            "note": ["n_private", "n_public"],
        },
        "related_ref": {"object_type": "person", "ref_handle": "p_private"},
        "child_ref_list": [
            {"ref_handle": "p_private"},
            {"ref_handle": "p_public"},
        ],
    }
    sanitized = await sanitize_derived_structure(
        make_ctx(api),
        payload,
        mode="redact",
        policy=PrivacyPolicy(living="exclude_all"),
        budget=LookupBudget(),
        envelope={"complete": True},
        object_type="source",
    )
    text = json.dumps(sanitized)
    for marker in ("r_private", "c_private", "n_private", "p_private"):
        assert marker not in text, marker
    assert sanitized["source"]["repository_handles"] == ["r_public"]
    assert sanitized["citation_list"] == ["c_public"]
    assert sanitized["missing_handles"] == {
        "citation": ["c_public"],
        "note": ["n_public"],
    }
    assert sanitized["child_ref_list"] == [{"ref_handle": "p_public"}]


@pytest.mark.anyio
async def test_diff_current_incoming_dependencies_and_referenced_by_keys():
    output = _diff_change_output()
    output["current_key"] = "person:p_private"
    output["incoming_key"] = "person:p1"
    output["dependencies"] = ["note:n_private", "note:n_public"]
    output["impact"]["referenced_by"] = {
        "person": ["person:p_private", "person:p1"],
        "event": ["event:e1"],
    }
    api = FakeGramps(
        records={
            ("people", "p1"): person("p1", "Alice"),
            ("people", "p_private"): person("p_private", "Hidden", private=True),
            ("notes", "n_private"): {
                "_class": "Note",
                "handle": "n_private",
                "private": True,
            },
            ("notes", "n_public"): {
                "_class": "Note",
                "handle": "n_public",
                "private": False,
            },
            ("events", "e1"): {"_class": "Event", "handle": "e1", "private": False},
        },
        living={"p1": False},
    )

    async def gramps_get_diff_change(ctx, session_id, change_id, privacy=None):
        return json.loads(json.dumps(output))

    server = ServerPrivacy(mode="redact", policy=PrivacyPolicy(living="exclude_all"))
    result = await privacy_guard(gramps_get_diff_change, server=server)(
        make_ctx(api),
        session_id="diff_0000000000000000",
        change_id="chg_0000000000000000",
    )
    text = _payload_text(result)
    assert "p_private" not in text
    assert "n_private" not in text
    assert result["fields"][0]["incoming_meta"] == {"note:n_public": {"role": "public"}}
    assert result["incoming_key"] == "person:p1"
    assert "current_key" not in result
    assert result["dependencies"] == ["note:n_public"]
    assert result["impact"]["referenced_by"]["person"] == ["person:p1"]
    assert result["impact"]["referenced_by"]["event"] == ["event:e1"]
    assert result["impact"]["total"] == 2


@pytest.mark.anyio
async def test_bundle_budget_skips_data_fetches():
    api, bundle = _bundle_fixture()
    budget = LookupBudget(limit=0)
    filtered = await filter_bundle_for_privacy(
        make_ctx(api),
        bundle,
        PrivacyPolicy(include_private=False, living="full_name_only"),
        budget=budget,
    )
    # All data and privacy lookups share the budget; nothing may be fetched.
    assert api.calls == []
    assert budget.used == 0
    assert "c1" not in filtered["citation_map"]


@pytest.mark.anyio
async def test_media_privacy_check_uses_timeout_budget():
    class SlowGramps(FakeGramps):
        async def get_json(self, path, params=None):
            await asyncio.sleep(5)
            return await super().get_json(path, params)

    async def gramps_get_media_file(ctx, handle):
        return {"handle": handle, "content": "data"}

    slow = SlowGramps()
    server = ServerPrivacy(
        mode="redact",
        policy=PrivacyPolicy(living="exclude_all"),
        timeout=0.05,
    )
    started = asyncio.get_event_loop().time()
    with pytest.raises(ToolError):
        await privacy_guard(gramps_get_media_file, server=server)(
            make_ctx(slow), handle="m1"
        )
    assert asyncio.get_event_loop().time() - started < 2


@pytest.mark.anyio
async def test_metadata_surnames_are_filtered_for_private_and_living_people():
    def named(handle, surname, private=False):
        record = person(handle, "Given")
        record["private"] = private
        record["primary_name"]["surname_list"] = [{"surname": surname}]
        return record

    api = FakeGramps(
        records={
            ("people", "p_private"): named("p_private", "SecretSurname", True),
            ("people", "p_living"): named("p_living", "LivingSurname"),
            ("people", "p_dead"): named("p_dead", "PublicSurname"),
        },
        living={"p_private": True, "p_living": True, "p_dead": False},
    )
    server = ServerPrivacy(mode="redact", policy=PrivacyPolicy(living="exclude_all"))

    async def gramps_get_metadata(ctx, include_surnames=False):
        return {
            "surnames": [
                "SecretSurname",
                "LivingSurname",
                "PublicSurname",
            ]
        }

    metadata = await privacy_guard(gramps_get_metadata, server=server)(
        make_ctx(api), include_surnames=True
    )
    assert metadata["surnames"] == ["PublicSurname"]

    async def gramps_get_name_groups(ctx, **kwargs):
        return {
            "name_groups": {
                "SecretSurname": "G1",
                "LivingSurname": "G2",
                "PublicSurname": "G3",
            }
        }

    groups = await privacy_guard(gramps_get_name_groups, server=server)(make_ctx(api))
    assert groups["name_groups"] == {"PublicSurname": "G3"}

    async def gramps_get_name_group_list(ctx, **kwargs):
        return {
            "name_groups": [
                {"surname": "SecretSurname", "group": "G1"},
                {"surname": "PublicSurname", "group": "G3"},
            ]
        }

    group_list = await privacy_guard(
        gramps_get_name_group_list,
        tool_name="gramps_get_name_groups",
        server=server,
    )(make_ctx(api))
    assert group_list["name_groups"] == [{"surname": "PublicSurname", "group": "G3"}]

    async def gramps_get_name_group_one(ctx, **kwargs):
        return {"name_groups": {"surname": "SecretSurname", "group": "G1"}}

    one = await privacy_guard(
        gramps_get_name_group_one,
        tool_name="gramps_get_name_groups",
        server=server,
    )(make_ctx(api))
    assert one["name_groups"] is None

    # full_name_only permits living surnames but still hides private ones.
    permissive_living = ServerPrivacy(
        mode="redact", policy=PrivacyPolicy(living="full_name_only")
    )
    metadata2 = await privacy_guard(gramps_get_metadata, server=permissive_living)(
        make_ctx(api), include_surnames=True
    )
    assert metadata2["surnames"] == ["LivingSurname", "PublicSurname"]


@pytest.mark.anyio
async def test_warn_mode_reports_timeline_and_review_handle_blind_spots():
    api = FakeGramps()
    server = ServerPrivacy(mode="warn", policy=PrivacyPolicy(living="exclude_all"))

    async def gramps_get_person_timeline(ctx, handle="p1", **kwargs):
        return {"handle": handle, "items": []}

    timeline = await privacy_guard(gramps_get_person_timeline, server=server)(
        make_ctx(api), handle="p1"
    )
    assert any(
        "Timeline profiles" in warning for warning in timeline["privacy"]["warnings"]
    )

    async def gramps_list_proposals(ctx, **kwargs):
        return {"items": []}

    proposals = await privacy_guard(gramps_list_proposals, server=server)(make_ctx(api))
    assert any(
        "Transaction, proposal, and write-batch handles" in warning
        for warning in proposals["privacy"]["warnings"]
    )


@pytest.mark.anyio
async def test_semantic_privacy_override_is_per_call():
    from gramps_mcp import semantic as semantic_module

    settings = SimpleNamespace(semantic_include_private=True)

    async def gramps_semantic_index(ctx, **kwargs):
        before = semantic_module._PRIVACY_MODE_OVERRIDE.get()
        await asyncio.sleep(0.05)
        after = semantic_module._PRIVACY_MODE_OVERRIDE.get()
        return {
            "before": before,
            "after": after,
            "settings_value": settings.semantic_include_private,
        }

    api = FakeGramps()
    ctx = make_ctx(api, settings=settings)
    redacted = privacy_guard(
        gramps_semantic_index,
        server=ServerPrivacy(mode="redact", policy=PrivacyPolicy(living="exclude_all")),
    )
    off = privacy_guard(gramps_semantic_index, server=ServerPrivacy(mode="off"))
    redacted_result, off_result = await asyncio.gather(redacted(ctx), off(ctx))
    assert redacted_result["before"] == "redact"
    assert redacted_result["after"] == "redact"
    assert off_result["before"] is None
    assert off_result["after"] is None
    # No shared settings mutation: the ContextVar is per-call.
    assert settings.semantic_include_private is True


@pytest.mark.anyio
async def test_privacy_native_strict_filters_unknown_living():
    api = FakeGramps(living={"p_unknown": "not-a-bool"})
    unknown_person = person("p_unknown", "Mystery")

    async def gramps_get_redacted_records(ctx, object_type="person", **kwargs):
        return {
            "object_type": "person",
            "items": [unknown_person],
            "count": 1,
            "total": 1,
            "omitted": 0,
            "redacted": 0,
            "unknown_living": 1,
        }

    strict = ServerPrivacy(mode="strict", policy=PrivacyPolicy(living="full_name_only"))
    result = await privacy_guard(gramps_get_redacted_records, server=strict)(
        make_ctx(api), object_type="person"
    )
    assert result["items"] == []
    assert result["count"] == 0
    assert result["omitted"] == 1
    assert result["privacy"]["complete"] is False

    async def gramps_preview_redaction(ctx, **kwargs):
        return {
            "items": [{"object_type": "person", "record": unknown_person}],
            "counts": {
                "person": {
                    "fetched": 1,
                    "included": 1,
                    "omitted": 0,
                    "redacted": 0,
                }
            },
            "count": 1,
            "total": 1,
            "omitted": 0,
            "redacted": 0,
            "unknown_living": 1,
        }

    preview = await privacy_guard(gramps_preview_redaction, server=strict)(
        make_ctx(api)
    )
    assert preview["items"] == []
    assert preview["counts"]["person"]["omitted"] == 1
    assert preview["counts"]["person"]["included"] == 0
    assert preview["privacy"]["complete"] is False

    async def gramps_get_privacy_summary(
        ctx, object_type="person", handle="p_unknown", policy=None
    ):
        return {
            "object_type": "person",
            "handle": handle,
            "private_record": False,
            "excluded": False,
            "living": None,
            "living_known": False,
            "redacted_record": unknown_person,
        }

    with pytest.raises(ToolError):
        await privacy_guard(gramps_get_privacy_summary, server=strict)(
            make_ctx(api), object_type="person", handle="p_unknown"
        )


@pytest.mark.anyio
async def test_privacy_native_exports_force_exclude_all_in_strict():
    seen: dict[str, Any] = {}

    async def gramps_export_tree_redacted(ctx, policy=None, **kwargs):
        seen["export_policy"] = policy
        return {"task": {"id": "task1"}}

    strict = ServerPrivacy(mode="strict", policy=PrivacyPolicy(living="full_name_only"))
    runtime = PrivacyRuntime(strict)
    await privacy_guard(gramps_export_tree_redacted, server=runtime)(
        make_ctx(FakeGramps())
    )
    assert seen["export_policy"].living == "exclude_all"
    assert runtime.is_safe("task", "task1")

    async def gramps_generate_report_redacted(ctx, policy=None, **kwargs):
        seen["report_policy"] = policy
        return {"task": {"id": "task2"}}

    await privacy_guard(gramps_generate_report_redacted, server=runtime)(
        make_ctx(FakeGramps())
    )
    assert seen["report_policy"].living == "exclude_all"
    assert runtime.is_safe("task", "task2")

    permissive = ServerPrivacy(
        mode="strict",
        policy=PrivacyPolicy(include_private=True, living="include_all"),
    )
    await privacy_guard(gramps_export_tree_redacted, server=permissive)(
        make_ctx(FakeGramps()),
        policy=PrivacyPolicy(include_private=True, living="include_all"),
    )
    assert seen["export_policy"].living == "include_all"


@pytest.mark.anyio
async def test_warn_mode_does_not_mark_artifacts_safe_for_enforced_modes():
    runtime = PrivacyRuntime(
        ServerPrivacy(mode="warn", policy=PrivacyPolicy(living="exclude_all"))
    )

    async def gramps_export_tree(ctx, extension="ged", **kwargs):
        return {"task": {"id": "warn-task"}, "filename": "warn.ged"}

    await privacy_guard(gramps_export_tree, server=runtime)(make_ctx(FakeGramps()))
    assert not runtime.is_safe("task", "warn-task")
    assert not runtime.is_safe("file", "warn.ged")

    async def gramps_get_task(ctx, task_id):
        return {"task": {"id": task_id, "result": {"filename": "warn.ged"}}}

    await privacy_guard(gramps_get_task, server=runtime)(
        make_ctx(FakeGramps()), task_id="warn-task"
    )
    assert not runtime.is_safe("file", "warn.ged")

    # An unrelated task result must not become downloadable provenance.
    runtime.server = ServerPrivacy(
        mode="redact", policy=PrivacyPolicy(living="exclude_all")
    )
    with pytest.raises(ToolError):
        await privacy_guard(gramps_get_task, server=runtime)(
            make_ctx(FakeGramps()), task_id="unrelated-task"
        )
    assert not runtime.is_safe("file", "warn.ged")


@pytest.mark.anyio
async def test_enforced_safe_task_marks_downloadable_filename():
    runtime = PrivacyRuntime(
        ServerPrivacy(mode="redact", policy=PrivacyPolicy(living="exclude_all"))
    )
    runtime.mark_safe("task", "safe-task")

    async def gramps_get_task(ctx, task_id):
        return {"task": {"id": task_id, "result": {"filename": "safe.ged"}}}

    await privacy_guard(gramps_get_task, server=runtime)(
        make_ctx(FakeGramps()), task_id="safe-task"
    )
    assert runtime.is_safe("file", "safe.ged")

    async def gramps_download_export(ctx, extension="ged", filename="safe.ged"):
        return {"filename": filename, "content": "safe"}

    result = await privacy_guard(gramps_download_export, server=runtime)(
        make_ctx(FakeGramps()), filename="safe.ged"
    )
    assert result["filename"] == "safe.ged"


@pytest.mark.anyio
async def test_inherited_source_handles_are_rebuilt_from_surviving_citations():
    api = FakeGramps(
        records={
            ("events", "e1"): {
                "_class": "Event",
                "handle": "e1",
                "private": False,
            },
            ("citations", "c_direct"): {
                "_class": "Citation",
                "handle": "c_direct",
                "private": False,
                "source_handle": "s_public",
            },
            ("citations", "c_inherited"): {
                "_class": "Citation",
                "handle": "c_inherited",
                "private": False,
                "source_handle": "s_private",
            },
            ("sources", "s_public"): {
                "_class": "Source",
                "handle": "s_public",
                "private": False,
            },
            ("sources", "s_private"): {
                "_class": "Source",
                "handle": "s_private",
                "private": True,
            },
        }
    )
    payload = {
        "facts": [
            {
                "fact_key": "event:e1",
                "direct_citations": [
                    {"citation_handle": "c_direct", "source_handle": "s_public"}
                ],
                "inherited_citations": [
                    {
                        "citation_handle": "c_inherited",
                        "source_handle": "s_private",
                    }
                ],
                "citations": [
                    {"citation_handle": "c_direct", "source_handle": "s_public"},
                    {
                        "citation_handle": "c_inherited",
                        "source_handle": "s_private",
                    },
                ],
                "direct_citation_handles": ["c_direct"],
                "inherited_citation_handles": ["c_inherited"],
                "citation_handles": ["c_direct", "c_inherited"],
                "source_handles": ["s_public", "s_private"],
                "inherited_source_handles": ["s_private"],
            }
        ]
    }
    sanitized = await sanitize_derived_structure(
        make_ctx(api),
        payload,
        mode="redact",
        policy=PrivacyPolicy(living="exclude_all"),
        budget=LookupBudget(),
        envelope={"complete": True},
    )
    text = json.dumps(sanitized)
    assert "s_private" not in text
    fact = sanitized["facts"][0]
    assert fact["inherited_source_handles"] == []
    assert fact["source_handles"] == ["s_public"]
    assert fact["inherited_citation_handles"] == []


@pytest.mark.anyio
async def test_phoenix_parent_handles_are_sanitized():
    api = FakeGramps(
        records={
            ("people", "p_private"): person("p_private", private=True),
            ("people", "p_public"): person("p_public"),
        },
        living={"p_public": False},
    )
    payload = {
        "object_type": "person",
        "phoenix_father_handle": "p_private",
        "phoenix_mother_handle": "p_public",
    }
    sanitized = await sanitize_derived_structure(
        make_ctx(api),
        payload,
        mode="redact",
        policy=PrivacyPolicy(living="exclude_all"),
        budget=LookupBudget(),
        envelope={"complete": True},
        object_type="person",
    )
    assert "p_private" not in json.dumps(sanitized)
    assert sanitized["phoenix_mother_handle"] == "p_public"
    assert "phoenix_father_handle" not in sanitized


@pytest.mark.anyio
async def test_undo_conflicts_are_classified_and_sanitized():
    from gramps_mcp.privacy_mode import strategy_for

    assert strategy_for("gramps_check_undo_transaction") == "review"
    api = FakeGramps(
        records={
            ("people", "p_private"): person("p_private", private=True),
            ("people", "p_public"): person("p_public"),
        },
        living={"p_public": False},
    )

    async def gramps_check_undo_transaction(ctx, transaction_id):
        return {
            "transaction_id": transaction_id,
            "result": {
                "can_undo_without_force": False,
                "conflicts": [
                    {
                        "change_index": 0,
                        "object_class": "Person",
                        "handle": "p_private",
                        "conflict_type": "object_changed",
                        "description": "Object Person with handle p_private changed",
                    },
                    {
                        "change_index": 1,
                        "object_class": "Person",
                        "handle": "p_public",
                        "conflict_type": "object_changed",
                        "description": "Object Person with handle p_public changed",
                    },
                ],
            },
        }

    server = ServerPrivacy(mode="redact", policy=PrivacyPolicy(living="exclude_all"))
    result = await privacy_guard(gramps_check_undo_transaction, server=server)(
        make_ctx(api), transaction_id=1
    )
    text = _payload_text(result)
    assert "p_private" not in text
    assert "description" not in text
    assert result["result"]["conflicts"] == [
        {
            "change_index": 1,
            "object_class": "Person",
            "handle": "p_public",
            "conflict_type": "object_changed",
        }
    ]


@pytest.mark.anyio
async def test_metadata_surnames_pagination_without_total():
    people = {}
    living = {}
    for index in range(101):
        handle = f"p{index}"
        record = person(handle, "Given")
        record["primary_name"]["surname_list"] = [{"surname": f"Surname{index}"}]
        if index == 0:
            record["private"] = True
        people[("people", handle)] = record
        living[handle] = False

    class PagedGramps(FakeGramps):
        async def get_list(self, path, params=None):
            params = params or {}
            if path == "/api/people/":
                self.calls.append(("LIST", path, params))
                page = int(params.get("page", 1))
                size = int(params.get("pagesize", 100))
                ordered = [
                    record
                    for (collection, _handle), record in self.records.items()
                    if collection == "people"
                ]
                start = (page - 1) * size
                # Deliberately omit `total`.
                return {"items": ordered[start : start + size]}
            return await super().get_list(path, params)

    api = PagedGramps(records=people, living=living)

    async def gramps_get_metadata(ctx, include_surnames=False):
        return {
            "surnames": [
                "Surname0",
                *[f"Surname{index}" for index in range(1, 101)],
            ]
        }

    server = ServerPrivacy(
        mode="redact",
        policy=PrivacyPolicy(living="exclude_all"),
        max_lookups=300,
    )
    result = await privacy_guard(gramps_get_metadata, server=server)(
        make_ctx(api), include_surnames=True
    )
    assert "Surname0" not in result["surnames"]
    assert "Surname100" in result["surnames"]
    assert len(result["surnames"]) == 100


@pytest.mark.anyio
async def test_warn_mode_does_not_mutate_record_tree_payloads():
    api = FakeGramps(living={"p1": False})
    server = ServerPrivacy(mode="warn", policy=PrivacyPolicy(living="exclude_all"))

    seen: dict[str, Any] = {}

    async def gramps_get_many(ctx, object_type="person", handles=None, concise=False):
        payload = {
            "object_type": object_type,
            "requested": 1,
            "succeeded": 1,
            "failed": 0,
            "results": [
                {
                    "handle": "p1",
                    "ok": True,
                    "object": person("p1", "Alice"),
                }
            ],
        }
        seen["many"] = payload
        return payload

    result = await privacy_guard(gramps_get_many, server=server)(
        make_ctx(api), handles=["p1"], concise=True
    )
    assert result is seen["many"]
    assert result["results"][0]["object"]["primary_name"]["first_name"] == "Alice"
    assert result["succeeded"] == 1
    assert "privacy_omitted" not in result["results"][0]

    async def gramps_search(ctx, query, **kwargs):
        payload = {
            "query": query,
            "count": 1,
            "total": 1,
            "items": [
                {
                    "object_type": "person",
                    "handle": "p1",
                    "name": "Alice Smith",
                    "private": False,
                }
            ],
        }
        seen["search"] = payload
        return payload

    search_result = await privacy_guard(gramps_search, server=server)(
        make_ctx(api), query="alice", concise=True
    )
    assert search_result is seen["search"]
    assert len(search_result["items"]) == 1
    assert "omitted" not in search_result
    assert "redacted" not in search_result


def test_diff_local_write_tools_accept_overrides():
    assert strategy_for("gramps_compare_gedcom") == "diff"
    assert strategy_for("gramps_discard_diff_session") == "diff"
    assert not is_write_or_admin_tool("gramps_compare_gedcom")
    assert not is_write_or_admin_tool("gramps_discard_diff_session")
    parsed = parse_tool_modes("gramps_compare_gedcom=warn,gramps_resolve_diff=redact")
    assert parsed["gramps_compare_gedcom"] == "warn"
    assert parsed["gramps_resolve_diff"] == "redact"
    assert is_write_or_admin_tool("gramps_apply_diff")
    with pytest.raises(ValueError):
        parse_tool_modes("gramps_apply_diff=redact")


@pytest.mark.anyio
async def test_compare_tool_policy_is_clamped_at_creation():
    seen: dict[str, Any] = {}

    async def gramps_compare_gedcom(ctx, privacy=None, **kwargs):
        seen["privacy"] = privacy
        return {"session_id": "diff_0000000000000000"}

    server = ServerPrivacy(mode="redact", policy=PrivacyPolicy(living="exclude_all"))
    await privacy_guard(gramps_compare_gedcom, server=server)(
        make_ctx(FakeGramps()),
        privacy={"include_private": True, "living": "include_all"},
    )
    assert seen["privacy"] == {
        "include_private": False,
        "living": "exclude_all",
        "years_after_death": 0,
    }


@pytest.mark.anyio
async def test_guard_bounds_evidence_bundle_retrieval():
    api = FakeGramps(
        records={
            ("people", "p1"): person(
                "p1", family_list=["f1"], event_ref_list=[{"ref": "e1"}]
            ),
            ("families", "f1"): {
                "_class": "Family",
                "handle": "f1",
                "private": False,
                "event_ref_list": [{"ref": "e1"}],
            },
            ("events", "e1"): {
                "_class": "Event",
                "handle": "e1",
                "private": False,
            },
        },
        living={"p1": False},
    )

    async def gramps_get_person_evidence(ctx, handle, **kwargs):
        return {"person": {"handle": handle}, "facts": []}

    server = ServerPrivacy(
        mode="redact",
        policy=PrivacyPolicy(living="exclude_all"),
        max_lookups=1,
    )
    result = await privacy_guard(gramps_get_person_evidence, server=server)(
        make_ctx(api), handle="p1"
    )
    assert result["privacy"]["complete"] is False
    assert len(api.calls) <= 1


@pytest.mark.anyio
async def test_bookmark_handles_are_filtered_by_namespace():
    api = FakeGramps(
        records={
            ("people", "p_private"): person("p_private", private=True),
            ("people", "p_public"): person("p_public"),
        },
        living={"p_public": False},
    )

    async def gramps_get_bookmarks(ctx, namespace=None):
        return {"bookmarks": ["p_private", "p_public"]}

    server = ServerPrivacy(mode="redact", policy=PrivacyPolicy(living="exclude_all"))
    result = await privacy_guard(gramps_get_bookmarks, server=server)(
        make_ctx(api), namespace="people"
    )
    assert result["bookmarks"] == ["p_public"]

    async def gramps_get_bookmarks_all(ctx, namespace=None):
        return {
            "bookmarks": {
                "people": ["p_private", "p_public"],
                "notes": [],
            }
        }

    result = await privacy_guard(
        gramps_get_bookmarks_all,
        tool_name="gramps_get_bookmarks",
        server=server,
    )(make_ctx(api))
    assert result["bookmarks"]["people"] == ["p_public"]


@pytest.mark.anyio
async def test_relationship_paths_and_common_ancestors_drop_private_handles():
    api = FakeGramps(
        records={
            ("people", "p1"): person("p1"),
            ("people", "p_private"): person("p_private", private=True),
            ("people", "p_public"): person("p_public"),
        },
        living={"p1": False, "p_public": False},
    )
    server = ServerPrivacy(mode="redact", policy=PrivacyPolicy(living="exclude_all"))

    async def gramps_get_relationship_paths(ctx, handle1, handle2, **kwargs):
        return {
            "handle1": handle1,
            "handle2": handle2,
            "paths": [
                {
                    "steps": [
                        {"handle": "p1", "link": None},
                        {"handle": "p_private", "link": "parent"},
                    ]
                }
            ],
        }

    paths = await privacy_guard(gramps_get_relationship_paths, server=server)(
        make_ctx(api), handle1="p1", handle2="p_public"
    )
    assert paths["paths"] == [{"steps": [{"handle": "p1", "link": None}]}]

    async def gramps_get_relationship(ctx, handle1, handle2, depth=15, all_paths=False):
        return {
            "handle1": handle1,
            "handle2": handle2,
            "result": [
                {
                    "relationship_string": "ancestor",
                    "common_ancestors": ["p_private", "p_public"],
                }
            ],
        }

    relationship = await privacy_guard(gramps_get_relationship, server=server)(
        make_ctx(api), handle1="p1", handle2="p_public", all_paths=True
    )
    assert relationship["result"][0]["common_ancestors"] == ["p_public"]


@pytest.mark.anyio
async def test_monitoring_research_log_drops_orphaned_gramps_id():
    api = FakeGramps(
        records={
            ("notes", "n_private"): {
                "_class": "Note",
                "handle": "n_private",
                "private": True,
            }
        }
    )

    async def gramps_poll_changes(ctx, **kwargs):
        return {
            "events": [
                {
                    "object_type": "note",
                    "payload": {
                        "new": {
                            "_class": "Note",
                            "handle": "n_private",
                            "private": True,
                        }
                    },
                    "research_log": {
                        "note_handle": "n_private",
                        "note_gramps_id": "N-private",
                        "entry_id": "entry-1",
                    },
                }
            ]
        }

    server = ServerPrivacy(mode="redact", policy=PrivacyPolicy(living="exclude_all"))
    result = await privacy_guard(gramps_poll_changes, server=server)(make_ctx(api))
    research_log = result["events"][0]["research_log"]
    assert "note_handle" not in research_log
    assert "note_gramps_id" not in research_log


@pytest.mark.anyio
async def test_monitoring_warnings_do_not_contain_note_handles():
    from gramps_mcp.monitoring import NoteLookup

    class FailingGramps(FakeGramps):
        async def get_json(self, path, params=None):
            raise GrampsApiError("boom", 500)

    lookup = NoteLookup(FailingGramps())
    await lookup.get("secret_handle")
    assert lookup.warnings
    assert all("secret_handle" not in warning for warning in lookup.warnings)


def test_privacy_registration_proxy_rebuilds_wrapper_order():
    import inspect

    from gramps_mcp.audit import audit_tool
    from gramps_mcp.server import _PrivacyRegistrationProxy
    from gramps_mcp.shared import tool_errors

    class FakeMCP:
        def tool(self, *args, **kwargs):
            def decorator(func):
                return func

            return decorator

    async def gramps_list_write_batches(ctx):
        return {"ok": True}

    raw = gramps_list_write_batches
    proxy = _PrivacyRegistrationProxy(FakeMCP())
    wrapped = proxy.tool()(audit_tool(tool_errors(raw)))
    chain = []
    current = wrapped
    while hasattr(current, "__wrapped__"):
        chain.append(current)
        current = current.__wrapped__
    chain.append(current)
    assert chain[-1] is raw
    assert len(chain) == 4
    assert "func" in inspect.getclosurevars(chain[0]).nonlocals
    assert "inner" in inspect.getclosurevars(chain[1]).nonlocals
    assert "func" in inspect.getclosurevars(chain[2]).nonlocals


@pytest.mark.anyio
async def test_budgeted_fetch_falls_back_for_thin_list_rows():
    from types import SimpleNamespace

    from gramps_mcp.privacy_bundles import _fetch_many_budgeted
    from gramps_mcp.privacy_mode import LookupBudget

    full_person = {
        "_class": "Person",
        "handle": "p1",
        "private": False,
        "primary_name": {"first_name": "Alice"},
    }

    class ThinClient:
        async def get_list(self, path, *, params=None, use_cache=True):
            return {
                "items": [{"handle": "p1", "private": False}],
                "total": 1,
            }

        async def get_json(self, path, *, params=None, use_cache=True):
            return full_person

    ctx = SimpleNamespace(
        request_context=SimpleNamespace(lifespan_context={"client": ThinClient()})
    )
    budget = LookupBudget(limit=10)
    items, truncated, missing = await _fetch_many_budgeted(
        ctx, "person", ["p1"], 1, budget
    )
    assert items == [full_person]
    assert truncated is False
    assert missing == []
    assert budget.used == 2

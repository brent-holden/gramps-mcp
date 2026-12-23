from __future__ import annotations

import json
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import anyio
import httpx
import pytest
from mcp import Client
from pydantic import ValidationError

import gramps_mcp.server as server_module
from gramps_mcp.client import GrampsClient
from gramps_mcp.config import load_settings
from gramps_mcp.privacy import (
    PrivacyPolicy,
    _death_year,
    export_policy_params,
    redact_record,
    report_policy_options,
    resolve_living_status,
)
from gramps_mcp.server import build_server
from gramps_mcp.toolsets import category_for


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


def connect(monkeypatch, handler, *, writes: bool = False):
    real_client = GrampsClient

    def factory(settings):
        return real_client(settings, transport=httpx.MockTransport(handler))

    monkeypatch.setattr(server_module, "GrampsClient", factory)
    return Client(
        build_server(enable_writes=writes, toolsets=frozenset({"all"}))
    )


def token_response(request: httpx.Request) -> httpx.Response | None:
    if request.url.path == "/api/token/":
        return httpx.Response(
            200, json={"access_token": "access", "refresh_token": "refresh"}
        )
    return None


def person(handle: str = "p1", **overrides: Any) -> dict[str, Any]:
    record = {
        "_class": "Person",
        "handle": handle,
        "gramps_id": "I1",
        "gender": 1,
        "private": False,
        "primary_name": {
            "first_name": "Alice",
            "group_as": "Smith",
            "sort_as": 0,
            "surname_list": [
                {"surname": "Smith", "origintype": "Inherited"}
            ],
            "citation_list": ["c_name"],
        },
        "alternate_names": [
            {
                "first_name": "Ally",
                "surname_list": [{"surname": "Smith"}],
                "private": True,
            },
            {"first_name": "Alice B", "surname_list": [{"surname": "Smith"}]},
        ],
        "event_ref_list": [
            {"ref": "e_private", "role": "Primary", "private": True},
            {"ref": "e_public", "role": "Primary"},
        ],
        "attribute_list": [
            {"type": "Occupation", "value": "Teacher", "private": True},
            {"type": "Religion", "value": "None"},
        ],
        "family_list": ["f1"],
        "parent_family_list": ["f2"],
        "note_list": ["n1"],
    }
    record.update(overrides)
    return record


def test_policy_defaults_and_validation():
    policy = PrivacyPolicy()
    assert policy.include_private is False
    assert policy.living == "exclude_all"
    assert policy.years_after_death == 0

    with pytest.raises(ValidationError):
        PrivacyPolicy(years_after_death=101)
    with pytest.raises(ValidationError):
        PrivacyPolicy(living="sometimes")


def test_export_policy_mappings():
    params, warnings = export_policy_params(PrivacyPolicy())
    assert params == {
        "private": True,
        "living": "ExcludeAll",
        "years_after_death": 0,
    }
    assert warnings == []

    params, _ = export_policy_params(
        PrivacyPolicy(include_private=True, years_after_death=12)
    )
    assert params["private"] is False
    assert params["years_after_death"] == 12

    expected = {
        "exclude_all": "ExcludeAll",
        "full_name_only": "FullNameOnly",
        "last_name_only": "LastNameOnly",
        "replace_complete_name": "ReplaceCompleteName",
        "include_all": "IncludeAll",
    }
    for mode, api_mode in expected.items():
        params, warnings = export_policy_params(PrivacyPolicy(living=mode))
        assert params["living"] == api_mode
        assert warnings == []

    params, warnings = export_policy_params(PrivacyPolicy(living="initials"))
    assert params["living"] == "ReplaceCompleteName"
    assert warnings and "initials" in warnings[0]


def test_report_policy_mappings():
    options, warnings = report_policy_options(PrivacyPolicy())
    assert options == {
        "incl_private": "False",
        "living_people": "0",
        "years_past_death": "0",
    }
    assert warnings == []

    options, _ = report_policy_options(
        PrivacyPolicy(include_private=True, years_after_death=7)
    )
    assert options["incl_private"] == "True"
    assert options["years_past_death"] == "7"

    expected = {
        "exclude_all": "0",
        "last_name_only": "1",
        "full_name_only": "2",
        "replace_complete_name": "3",
        "include_all": "99",
    }
    for mode, value in expected.items():
        options, warnings = report_policy_options(PrivacyPolicy(living=mode))
        assert options["living_people"] == value
        assert warnings == []

    options, warnings = report_policy_options(PrivacyPolicy(living="initials"))
    assert options["living_people"] == "3"
    assert warnings and "initials" in warnings[0]


def test_local_redaction_of_private_record_and_nested_entries():
    private_person = person("p_private", private=True)
    assert (
        redact_record(private_person, "person", PrivacyPolicy(living="include_all"))
        is None
    )

    record = person()
    redacted = redact_record(
        record, "person", PrivacyPolicy(living="include_all")
    )
    assert redacted is not None
    assert redacted["alternate_names"] == [
        {"first_name": "Alice B", "surname_list": [{"surname": "Smith"}]}
    ]
    assert redacted["event_ref_list"] == [
        {"ref": "e_public", "role": "Primary"}
    ]
    assert redacted["attribute_list"] == [{"type": "Religion", "value": "None"}]
    assert redacted["primary_name"]["citation_list"] == ["c_name"]

    named_private = person()
    named_private["primary_name"]["private"] = True
    redacted = redact_record(
        named_private, "person", PrivacyPolicy(living="include_all")
    )
    assert redacted is not None
    assert redacted["primary_name"] == {
        "first_name": "",
        "surname_list": [{"surname": "Private"}],
    }
    assert redacted["primary_name"]["first_name"] != "Alice"


@pytest.mark.parametrize(
    "origin",
    ["Patronymic", "Matronymic", {"value": 5}, {"value": 6}],
)
def test_patronymic_and_matronymic_surnames_are_replaced(origin):
    record = person()
    record["primary_name"]["surname_list"] = [
        {"surname": "Patronym", "origintype": origin}
    ]
    redacted = redact_record(
        record,
        "person",
        PrivacyPolicy(living="last_name_only"),
        living=True,
    )
    assert redacted is not None
    assert redacted["primary_name"]["surname_list"] == [
        {"surname": "[Living]", "origintype": origin}
    ]


def test_group_as_is_omitted_when_the_surname_is_hidden():
    record = person()
    for mode in ("initials", "replace_complete_name"):
        redacted = redact_record(
            record, "person", PrivacyPolicy(living=mode), living=True
        )
        assert redacted is not None
        assert "group_as" not in redacted["primary_name"]
        assert "Smith" not in json.dumps(redacted["primary_name"])

    for mode in ("full_name_only", "last_name_only"):
        redacted = redact_record(
            record, "person", PrivacyPolicy(living=mode), living=True
        )
        assert redacted is not None
        assert redacted["primary_name"]["group_as"] == "Smith"


@pytest.mark.parametrize(
    "death",
    [
        "about 1900",
        "after 1900",
        "from 1900",
        "before 1900",
        "between 1900 and 1910",
        "abt 1900",
        "circa 1900",
        "nach 1900",
        "um 1900",
        "c. 1900",
        "1900s",
        "AFT1900",
        "1900?",
        "1900~",
        "1900/1910",
        "1900",
        "3 MAR 1900",
        "March 3, 1900",
        "03/03/1900",
        "1900-02-30",
        "1900-13-01",
        "1900-00-00",
        "1900-03-03T00:00:00",
    ],
)
def test_non_exact_death_dates_fail_closed(death):
    assert _death_year({"death": death}) is None


@pytest.mark.parametrize(
    ("death", "expected"),
    [
        ("1900-03-03", 1900),
        ("2000-02-29", 2000),
    ],
)
def test_strict_iso_death_dates_are_used(death, expected):
    assert _death_year({"death": death}) == expected


def test_include_private_keeps_private_records_and_entries():
    record = person(private=True)
    record["primary_name"]["private"] = True
    redacted = redact_record(
        record,
        "person",
        PrivacyPolicy(include_private=True, living="include_all"),
    )
    assert redacted is not None
    assert redacted["private"] is True
    assert redacted["primary_name"]["first_name"] == "Alice"
    assert len(redacted["alternate_names"]) == 2
    assert len(redacted["event_ref_list"]) == 2
    assert len(redacted["attribute_list"]) == 2


def test_local_living_name_modes_and_preserved_fields():
    record = person()
    base = {
        key: record[key]
        for key in (
            "handle",
            "gramps_id",
            "gender",
            "family_list",
            "parent_family_list",
        )
    }

    assert (
        redact_record(record, "person", PrivacyPolicy(living="exclude_all"), living=True)
        is None
    )

    full = redact_record(
        record, "person", PrivacyPolicy(living="full_name_only"), living=True
    )
    assert full is not None
    assert full["primary_name"]["first_name"] == "Alice"
    assert full["primary_name"]["surname_list"] == [
        {"surname": "Smith", "origintype": "Inherited"}
    ]
    for key, value in base.items():
        assert full[key] == value
    assert "event_ref_list" not in full
    assert "alternate_names" not in full
    assert "note_list" not in full

    last = redact_record(
        record, "person", PrivacyPolicy(living="last_name_only"), living=True
    )
    assert last is not None
    assert last["primary_name"]["first_name"] == "[Living]"
    assert last["primary_name"]["surname_list"] == [
        {"surname": "Smith", "origintype": "Inherited"}
    ]

    initials = redact_record(
        record, "person", PrivacyPolicy(living="initials"), living=True
    )
    assert initials is not None
    assert initials["primary_name"]["first_name"] == "A."
    assert initials["primary_name"]["surname_list"] == [{"surname": "S."}]

    replaced = redact_record(
        record,
        "person",
        PrivacyPolicy(living="replace_complete_name"),
        living=True,
    )
    assert replaced is not None
    assert replaced["primary_name"]["first_name"] == "[Living]"
    assert replaced["primary_name"]["surname_list"] == [
        {"surname": "[Living]"}
    ]
    assert "group_as" not in replaced["primary_name"]

    included = redact_record(
        record, "person", PrivacyPolicy(living="include_all"), living=True
    )
    assert included is not None
    assert included["primary_name"]["first_name"] == "Alice"
    assert "event_ref_list" in included

    dead = redact_record(
        record, "person", PrivacyPolicy(living="exclude_all"), living=False
    )
    assert dead is not None
    assert dead["primary_name"]["first_name"] == "Alice"


@pytest.mark.anyio
async def test_unknown_living_fails_closed(gramps_env, monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.url.path == "/api/people/":
            return httpx.Response(
                200,
                json=[person()],
                headers={"X-Total-Count": "1"},
            )
        if request.url.path == "/api/living/p1":
            return httpx.Response(500, json={"message": "unknown"})
        return httpx.Response(404, json={"message": "unexpected"})

    async with connect(monkeypatch, handler) as client:
        restricted = await client.call_tool(
            "gramps_get_redacted_records",
            {"object_type": "person", "policy": {"living": "full_name_only"}},
        )
        assert restricted.is_error is False
        payload = restricted.structured_content
        assert payload["unknown_living"] == 1
        assert payload["items"][0]["primary_name"]["first_name"] == "Alice"
        assert "event_ref_list" not in payload["items"][0]

        omitted = await client.call_tool(
            "gramps_get_redacted_records",
            {"object_type": "person", "policy": {"living": "exclude_all"}},
        )
        assert omitted.is_error is False
        assert omitted.structured_content["count"] == 0
        assert omitted.structured_content["omitted"] == 1


@pytest.mark.anyio
async def test_years_after_death_uses_dates_conservatively(gramps_env, monkeypatch):
    current_year = datetime.now().year
    seen: list[str] = []
    date_formats: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        seen.append(request.url.path)
        if request.url.path.endswith("/dates"):
            date_formats.append(request.url.params.get("date_format", ""))
        if request.url.path == "/api/living/p_recent":
            return httpx.Response(200, json={"living": False})
        if request.url.path == "/api/living/p_recent/dates":
            return httpx.Response(
                200, json={"death": f"{current_year - 1}-03-03"}
            )
        if request.url.path == "/api/living/p_old":
            return httpx.Response(200, json={"living": False})
        if request.url.path == "/api/living/p_old/dates":
            return httpx.Response(200, json={"death": "1900-03-03"})
        if request.url.path == "/api/living/p_unknown":
            return httpx.Response(200, json={"living": False})
        if request.url.path == "/api/living/p_unknown/dates":
            return httpx.Response(200, json={"birth": "1 JAN 1900"})
        for handle, death in (
            ("p_about", "about 1900"),
            ("p_after", "after 1900"),
            ("p_from", "from 1900"),
        ):
            if request.url.path == f"/api/living/{handle}":
                return httpx.Response(200, json={"living": False})
            if request.url.path == f"/api/living/{handle}/dates":
                return httpx.Response(200, json={"death": death})
        return httpx.Response(404, json={"message": "unexpected"})

    api = GrampsClient(
        load_settings(), transport=httpx.MockTransport(handler)
    )
    ctx = SimpleNamespace(
        request_context=SimpleNamespace(lifespan_context={"client": api})
    )
    try:
        recent, _ = await resolve_living_status(
            ctx, "p_recent", PrivacyPolicy(years_after_death=5)
        )
        old, _ = await resolve_living_status(
            ctx, "p_old", PrivacyPolicy(years_after_death=5)
        )
        unknown, info = await resolve_living_status(
            ctx, "p_unknown", PrivacyPolicy(years_after_death=5)
        )
        modified = []
        for handle in ("p_about", "p_after", "p_from"):
            modified.append(
                await resolve_living_status(
                    ctx, handle, PrivacyPolicy(years_after_death=5)
                )
            )
    finally:
        await api.aclose()
    assert recent is True
    assert old is False
    assert unknown is None
    assert info["known"] is False
    assert info["death_year"] is None
    for living, modified_info in modified:
        assert living is None
        assert modified_info["known"] is False
        assert modified_info["death_year"] is None

    assert "/api/living/p_recent/dates" in seen
    assert "/api/living/p_old/dates" in seen
    assert date_formats and set(date_formats) == {"0"}


@pytest.mark.anyio
async def test_privacy_summary(gramps_env, monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.url.path == "/api/people/p1":
            return httpx.Response(200, json=person())
        if request.url.path == "/api/living/p1":
            return httpx.Response(200, json={"living": True})
        if request.url.path == "/api/notes/n1":
            return httpx.Response(
                200,
                json={
                    "_class": "Note",
                    "handle": "n1",
                    "gramps_id": "N1",
                    "private": True,
                    "text": {"string": "secret"},
                },
            )
        return httpx.Response(404, json={"message": "unexpected"})

    async with connect(monkeypatch, handler) as client:
        summary = await client.call_tool(
            "gramps_get_privacy_summary",
            {
                "object_type": "person",
                "handle": "p1",
                "policy": {"living": "full_name_only"},
            },
        )
        assert summary.is_error is False
        payload = summary.structured_content
        assert payload["private"] is False
        assert payload["living"] is True
        assert payload["living_known"] is True
        assert payload["living_restricted"] is True
        assert payload["private_entries"] == 3
        assert payload["would_redact"] is True
        assert payload["action"] == "restrict_living"

        note = await client.call_tool(
            "gramps_get_privacy_summary",
            {"object_type": "note", "handle": "n1"},
        )
        assert note.is_error is False
        assert note.structured_content["private"] is True
        assert note.structured_content["action"] == "omit_private"


@pytest.mark.anyio
async def test_preview_redaction(gramps_env, monkeypatch):
    private_note = {
        "_class": "Note",
        "handle": "n_private",
        "gramps_id": "N2",
        "private": True,
        "text": {"string": "secret"},
    }
    public_note = {
        "_class": "Note",
        "handle": "n_public",
        "gramps_id": "N3",
        "private": False,
        "text": {"string": "public"},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.url.path == "/api/people/":
            return httpx.Response(
                200, json=[person()], headers={"X-Total-Count": "1"}
            )
        if request.url.path == "/api/notes/":
            return httpx.Response(
                200,
                json=[private_note, public_note],
                headers={"X-Total-Count": "2"},
            )
        if request.url.path == "/api/living/p1":
            return httpx.Response(200, json={"living": True})
        return httpx.Response(404, json={"message": "unexpected"})

    async with connect(monkeypatch, handler) as client:
        preview = await client.call_tool(
            "gramps_preview_redaction",
            {
                "policy": {"living": "last_name_only"},
                "object_types": ["person", "note"],
                "limit": 10,
            },
        )
        assert preview.is_error is False
        payload = preview.structured_content
        assert payload["counts"]["person"] == {
            "fetched": 1,
            "included": 1,
            "omitted": 0,
            "redacted": 1,
        }
        assert payload["counts"]["note"] == {
            "fetched": 2,
            "included": 1,
            "omitted": 1,
            "redacted": 0,
        }
        assert payload["count"] == 2
        person_item = next(
            item for item in payload["items"] if item["object_type"] == "person"
        )
        assert person_item["record"]["primary_name"]["first_name"] == "[Living]"
        assert "event_ref_list" not in person_item["record"]
        note_item = next(
            item for item in payload["items"] if item["object_type"] == "note"
        )
        assert note_item["record"]["handle"] == "n_public"


@pytest.mark.anyio
async def test_export_redacted_applies_policy_and_rejects_overrides(
    gramps_env, monkeypatch
):
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.url.path == "/api/exporters/ged/file":
            seen.update(request.url.params)
            return httpx.Response(
                200,
                text="0 HEAD",
                headers={"Content-Type": "application/x-gedcom"},
            )
        return httpx.Response(404, json={"message": "unexpected"})

    async with connect(monkeypatch, handler) as client:
        exported = await client.call_tool(
            "gramps_export_tree_redacted",
            {
                "policy": {
                    "include_private": True,
                    "living": "last_name_only",
                    "years_after_death": 9,
                },
                "person": "Descendants",
                "gramps_id": "I1",
            },
        )
        assert exported.is_error is False
        assert seen["private"] == "false"
        assert seen["living"] == "LastNameOnly"
        assert seen["years_after_death"] == "9"
        assert seen["person"] == "Descendants"
        assert seen["gramps_id"] == "I1"
        assert exported.structured_content["content"] == "0 HEAD"
        assert exported.structured_content["warnings"] == []

        for options in (
            {"private": True},
            {"living": "IncludeAll"},
            {"years_after_death": 0},
            {"sequence": "living,privacy"},
            {"current_year": 2020},
            {"incl_private": True},
            {"living_people": 99},
            {"years_past_death": 0},
        ):
            rejected = await client.call_tool(
                "gramps_export_tree_redacted", {"options": options}
            )
            assert rejected.is_error is True
            assert "privacy" in rejected.content[0].text.lower()


@pytest.mark.anyio
async def test_export_redacted_background_and_initials_warning(
    gramps_env, monkeypatch
):
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.method == "POST" and request.url.path == "/api/exporters/ged/file":
            seen.update(request.url.params)
            return httpx.Response(202, json={"task": {"id": "export-task"}})
        return httpx.Response(404, json={"message": "unexpected"})

    async with connect(monkeypatch, handler) as client:
        result = await client.call_tool(
            "gramps_export_tree_redacted",
            {"policy": {"living": "initials"}, "background": True},
        )
        assert result.is_error is False
        assert seen["living"] == "ReplaceCompleteName"
        assert result.structured_content["task"] == {
            "task": {"id": "export-task"}
        }
        assert result.structured_content["warnings"]


@pytest.mark.anyio
async def test_report_redacted_preflight_and_options(gramps_env, monkeypatch):
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.url.path == "/api/reports/ancestor_report":
            return httpx.Response(
                200,
                json={
                    "options_dict": {
                        "incl_private": True,
                        "living_people": 99,
                        "years_past_death": 0,
                    }
                },
            )
        if request.url.path == "/api/reports/ancestor_report/file":
            seen.update(json.loads(request.url.params["options"]))
            return httpx.Response(
                200, text="Ahnentafel", headers={"Content-Type": "text/plain"}
            )
        return httpx.Response(404, json={"message": "unexpected"})

    async with connect(monkeypatch, handler) as client:
        report = await client.call_tool(
            "gramps_generate_report_redacted",
            {
                "report_id": "ancestor_report",
                "person_gramps_id": "I1",
                "generations": 2,
                "policy": {
                    "include_private": True,
                    "living": "full_name_only",
                    "years_after_death": 4,
                },
                "options": {"incl_private": False},
            },
        )
        assert report.is_error is True
        assert "privacy" in report.content[0].text.lower()

        report = await client.call_tool(
            "gramps_generate_report_redacted",
            {
                "report_id": "ancestor_report",
                "person_gramps_id": "I1",
                "generations": 2,
                "policy": {
                    "include_private": True,
                    "living": "full_name_only",
                    "years_after_death": 4,
                },
            },
        )
        assert report.is_error is False
        assert seen["incl_private"] == "True"
        assert seen["living_people"] == "2"
        assert seen["years_past_death"] == "4"
        assert seen["pid"] == "I1"
        assert seen["maxgen"] == "2"
        assert report.structured_content["content"] == "Ahnentafel"


@pytest.mark.anyio
async def test_report_redacted_fails_closed_without_privacy_options(
    gramps_env, monkeypatch
):
    file_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal file_calls
        token = token_response(request)
        if token:
            return token
        if request.url.path == "/api/reports/graph_report":
            return httpx.Response(
                200, json={"options_dict": {"incl_private": True}}
            )
        if request.url.path == "/api/reports/graph_report/file":
            file_calls += 1
            return httpx.Response(200, text="should not happen")
        return httpx.Response(404, json={"message": "unexpected"})

    async with connect(monkeypatch, handler) as client:
        report = await client.call_tool(
            "gramps_generate_report_redacted",
            {"report_id": "graph_report"},
        )
        assert report.is_error is True
        assert "living_people" in report.content[0].text
        assert file_calls == 0


@pytest.mark.anyio
async def test_report_redacted_retries_rejected_name_mode(
    gramps_env, monkeypatch
):
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.url.path == "/api/reports/ancestor_report":
            return httpx.Response(
                200,
                json={
                    "options_dict": {
                        "incl_private": True,
                        "living_people": 99,
                        "years_past_death": 0,
                    }
                },
            )
        if request.url.path == "/api/reports/ancestor_report/file":
            options = json.loads(request.url.params["options"])
            seen.append(options)
            if options["living_people"] != "0":
                return httpx.Response(
                    400, json={"message": "living_people value not supported"}
                )
            return httpx.Response(
                200, text="Ahnentafel", headers={"Content-Type": "text/plain"}
            )
        return httpx.Response(404, json={"message": "unexpected"})

    async with connect(monkeypatch, handler) as client:
        report = await client.call_tool(
            "gramps_generate_report_redacted",
            {
                "report_id": "ancestor_report",
                "policy": {"living": "full_name_only"},
            },
        )
        assert report.is_error is False
        assert len(seen) == 2
        assert seen[0]["living_people"] == "2"
        assert seen[1]["living_people"] == "0"
        assert report.structured_content["warnings"]


@pytest.mark.anyio
async def test_get_redacted_records_by_handle(gramps_env, monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.url.path == "/api/people/p1":
            return httpx.Response(200, json=person())
        if request.url.path == "/api/people/p2":
            return httpx.Response(
                200, json=person("p2", gramps_id="I2", private=True)
            )
        if request.url.path == "/api/living/p1":
            return httpx.Response(200, json={"living": True})
        return httpx.Response(404, json={"message": "unexpected"})

    async with connect(monkeypatch, handler) as client:
        result = await client.call_tool(
            "gramps_get_redacted_records",
            {
                "object_type": "person",
                "handles": ["p1", "p2"],
                "policy": {"living": "replace_complete_name"},
            },
        )
        assert result.is_error is False
        payload = result.structured_content
        assert payload["total"] == 2
        assert payload["count"] == 1
        assert payload["omitted"] == 1
        assert payload["items"][0]["primary_name"] == {
            "sort_as": 0,
            "first_name": "[Living]",
            "surname_list": [{"surname": "[Living]"}],
        }


@pytest.mark.anyio
async def test_empty_handles_returns_no_records(gramps_env, monkeypatch):
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        calls.append(request.url.path)
        return httpx.Response(500, json={"message": "unexpected"})

    async with connect(monkeypatch, handler) as client:
        result = await client.call_tool(
            "gramps_get_redacted_records",
            {"object_type": "person", "handles": []},
        )
        assert result.is_error is False
        assert result.structured_content["count"] == 0
        assert result.structured_content["total"] == 0
    assert calls == []


@pytest.mark.anyio
async def test_private_references_are_filtered(gramps_env, monkeypatch):
    private_handles = {
        "n_private",
        "c_private",
        "f_private",
        "e_private",
        "m_private",
        "p_private",
    }
    record = person()
    record["note_list"] = ["n_private", "n_public"]
    record["citation_list"] = ["c_private", "c_public"]
    record["family_list"] = ["f_private", "f_public"]
    record["event_ref_list"] = [
        {"ref": "e_private", "role": "Primary"},
        {"ref": "e_public", "role": "Primary"},
    ]
    record["media_list"] = [
        {"ref": "m_private"},
        {"ref": "m_public"},
    ]
    record["person_ref_list"] = [
        {"ref": "p_private", "rel": "Friend"},
        {"ref": "p_public", "rel": "Friend"},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        path = request.url.path
        if path == "/api/people/p1":
            return httpx.Response(200, json=record)
        if path == "/api/living/p1":
            return httpx.Response(200, json={"living": True})
        for plural in (
            "notes",
            "citations",
            "families",
            "events",
            "media",
            "people",
        ):
            if path == f"/api/{plural}/":
                requested = [
                    handle
                    for handle in request.url.params.get("handles", "").split(",")
                    if handle
                ]
                return httpx.Response(
                    200,
                    json=[
                        {
                            "handle": handle,
                            "private": handle in private_handles,
                        }
                        for handle in requested
                    ],
                    headers={"X-Total-Count": str(len(requested))},
                )
        return httpx.Response(404, json={"message": "unexpected"})

    async with connect(monkeypatch, handler) as client:
        included = await client.call_tool(
            "gramps_get_redacted_records",
            {
                "object_type": "person",
                "handles": ["p1"],
                "policy": {"living": "include_all"},
            },
        )
        assert included.is_error is False
        item = included.structured_content["items"][0]
        assert item["note_list"] == ["n_public"]
        assert item["citation_list"] == ["c_public"]
        assert item["family_list"] == ["f_public"]
        assert item["event_ref_list"] == [
            {"ref": "e_public", "role": "Primary"}
        ]
        assert item["media_list"] == [{"ref": "m_public"}]
        assert item["person_ref_list"] == [
            {"ref": "p_public", "rel": "Friend"}
        ]

        restricted = await client.call_tool(
            "gramps_get_redacted_records",
            {
                "object_type": "person",
                "handles": ["p1"],
                "policy": {"living": "full_name_only"},
            },
        )
        assert restricted.is_error is False
        restricted_item = restricted.structured_content["items"][0]
        assert restricted_item["family_list"] == ["f_public"]


@pytest.mark.anyio
async def test_redacted_text_export_disables_compression(
    gramps_env, monkeypatch
):
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.url.path == "/api/exporters/xml/file":
            seen.update(request.url.params)
            return httpx.Response(
                200,
                text="<xml/>",
                headers={"Content-Type": "application/xml"},
            )
        return httpx.Response(404, json={"message": "unexpected"})

    async with connect(monkeypatch, handler) as client:
        result = await client.call_tool(
            "gramps_export_tree_redacted",
            {"extension": "xml", "options": {"compress": True}},
        )
        assert result.is_error is False
        assert seen["compress"] == "false"
        assert result.structured_content["content"] == "<xml/>"


@pytest.mark.anyio
async def test_unresolvable_private_references_are_dropped(
    gramps_env, monkeypatch
):
    record = person()
    record["note_list"] = ["n_public", "n_private", "n_unknown"]
    record["citation_list"] = []
    record["family_list"] = []
    record["parent_family_list"] = []
    record["event_ref_list"] = []
    record["alternate_names"] = []
    record["attribute_list"] = []
    record["primary_name"]["citation_list"] = []

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        path = request.url.path
        if path == "/api/people/p1":
            return httpx.Response(200, json=record)
        if path == "/api/notes/":
            return httpx.Response(500, json={"message": "unavailable"})
        if path == "/api/notes/n_public":
            return httpx.Response(
                200, json={"handle": "n_public", "private": False}
            )
        if path == "/api/notes/n_private":
            return httpx.Response(
                200, json={"handle": "n_private", "private": True}
            )
        if path == "/api/notes/n_unknown":
            return httpx.Response(500, json={"message": "unavailable"})
        for plural in (
            "citations",
            "families",
            "events",
            "media",
            "people",
            "tags",
            "repositories",
            "places",
            "sources",
        ):
            if path == f"/api/{plural}/":
                return httpx.Response(200, json=[])
        return httpx.Response(404, json={"message": "unexpected"})

    async with connect(monkeypatch, handler) as client:
        result = await client.call_tool(
            "gramps_get_redacted_records",
            {
                "object_type": "person",
                "handles": ["p1"],
                "policy": {"living": "include_all"},
            },
        )
        assert result.is_error is False
        assert result.structured_content["items"][0]["note_list"] == [
            "n_public"
        ]


@pytest.mark.anyio
async def test_privacy_summary_counts_private_references(
    gramps_env, monkeypatch
):
    record = person()
    record["event_ref_list"] = [
        {"ref": "e_private", "role": "Primary"}
    ]
    record["note_list"] = []
    record["citation_list"] = []
    record["family_list"] = []
    record["parent_family_list"] = []
    record["alternate_names"] = []
    record["attribute_list"] = []
    record["primary_name"]["citation_list"] = []

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        path = request.url.path
        if path == "/api/people/p1":
            return httpx.Response(200, json=record)
        if path == "/api/living/p1":
            return httpx.Response(200, json={"living": False})
        if path == "/api/events/":
            return httpx.Response(
                200,
                json=[{"handle": "e_private", "private": True}],
                headers={"X-Total-Count": "1"},
            )
        for plural in (
            "notes",
            "citations",
            "families",
            "media",
            "people",
            "tags",
            "repositories",
            "places",
            "sources",
        ):
            if path == f"/api/{plural}/":
                return httpx.Response(200, json=[])
        return httpx.Response(404, json={"message": "unexpected"})

    async with connect(monkeypatch, handler) as client:
        summary = await client.call_tool(
            "gramps_get_privacy_summary",
            {
                "object_type": "person",
                "handle": "p1",
                "policy": {"living": "include_all"},
            },
        )
        assert summary.is_error is False
        payload = summary.structured_content
        assert payload["private_references"] == 1
        assert payload["would_redact"] is True
        assert payload["redacted"] is True
        assert payload["action"] == "remove_private_references"
        assert payload["redacted_record"]["event_ref_list"] == []


def test_privacy_tools_are_in_research_category():
    for name in (
        "gramps_get_privacy_summary",
        "gramps_preview_redaction",
        "gramps_export_tree_redacted",
        "gramps_generate_report_redacted",
        "gramps_get_redacted_records",
    ):
        assert category_for(name, frozenset()) == "research"

    research = {
        tool.name
        for tool in anyio.run(
            build_server(
                enable_writes=False, toolsets=frozenset({"research"})
            ).list_tools
        )
    }
    assert "gramps_get_privacy_summary" in research
    assert "gramps_export_tree_redacted" in research

@pytest.mark.anyio
async def test_monitor_payload_shaping_uses_privacy_policy(gramps_env):
    from gramps_mcp.monitoring import PrivacyShaper, make_context

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.url.path == "/api/living/p1":
            return httpx.Response(500, json={"message": "unknown"})
        return httpx.Response(404, json={})

    api = GrampsClient(
        load_settings(), transport=httpx.MockTransport(handler)
    )
    ctx = make_context(api, load_settings())
    try:
        private_record = {
            "_class": "Note",
            "handle": "n1",
            "private": True,
            "text": {"string": "secret"},
        }
        payload, reason = await PrivacyShaper(
            ctx, PrivacyPolicy()
        ).shape("note", None, private_record)
        assert payload is None
        assert reason == "private"

        unknown_person = {
            "_class": "Person",
            "handle": "p1",
            "private": False,
            "primary_name": {
                "first_name": "Alice",
                "surname_list": [{"surname": "Smith"}],
            },
        }
        payload, reason = await PrivacyShaper(
            ctx, PrivacyPolicy(living="exclude_all")
        ).shape("person", None, unknown_person)
        assert payload is None
        assert reason == "living"

        payload, reason = await PrivacyShaper(
            ctx, PrivacyPolicy(living="include_all")
        ).shape("person", None, unknown_person)
        assert reason is None
        assert payload is not None
        assert payload["new"]["primary_name"]["first_name"] == "Alice"
        assert payload["new"]["primary_name"]["surname_list"][0][
            "surname"
        ] == "Smith"
    finally:
        await api.aclose()

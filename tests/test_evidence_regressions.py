from __future__ import annotations

import json
from datetime import date
from typing import Any

import httpx
import pytest

import gramps_mcp.evidence as evidence_module
from gramps_mcp.evidence import (
    _conflicts_for_group,
    _date_interval,
    _dates_compatible,
    _finalize_facts,
    _norm,
    _parse_text_date,
    _places_same,
    _research_gaps,
)
from gramps_mcp.research_log import (
    MARKER,
    SCHEMA,
    build_entry,
    parse_entry,
    render_entry,
)
from gramps_mcp.resources import EVIDENCE_MODEL
from test_evidence import Tree, connect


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


def _research_note(handle: str, entry: dict[str, Any]) -> dict[str, Any]:
    return {
        "_class": "Note",
        "handle": handle,
        "gramps_id": handle.upper(),
        "type": "Research",
        "text": {"_class": "StyledText", "string": render_entry(entry)},
    }


def test_date_intervals_are_half_open_calendar_ranges():
    year_1900 = {"dateval": [0, 0, 1900, False]}
    year_1901 = {"dateval": [0, 0, 1901, False]}
    january = {"dateval": [0, 1, 1900, False]}
    february = {"dateval": [0, 2, 1900, False]}
    assert _date_interval(year_1900) == (
        date(1900, 1, 1).toordinal(),
        date(1901, 1, 1).toordinal(),
    )
    assert not _dates_compatible(year_1900, year_1901, 0)
    assert not _dates_compatible(january, february, 0)
    assert _dates_compatible(year_1900, january, 0)

    assert _dates_compatible(
        {"text": "12 Mar 1880"}, {"dateval": [12, 3, 1880, False]}, 0
    )
    assert not _dates_compatible(
        {"text": "12 Mar 1880"}, {"text": "13 Sep 1880"}, 0
    )
    assert _dates_compatible(
        {"text": "between 1899 and 1901"},
        {"dateval": [1, 1, 1900, False]},
        0,
    )
    assert _dates_compatible(
        {"text": "before 1900"}, {"dateval": [1, 1, 1850, False]}, 0
    )
    assert not _dates_compatible(
        {"text": "before 1900"}, {"dateval": [1, 1, 1950, False]}, 0
    )
    assert _dates_compatible(
        {"text": "after 1900"}, {"dateval": [1, 1, 1950, False]}, 0
    )
    assert not _dates_compatible(
        {"text": "after 1900"}, {"dateval": [1, 1, 1850, False]}, 0
    )
    assert _dates_compatible(
        {"text": "about 1900"}, {"dateval": [1, 1, 1901, False]}, 0
    )
    assert _dates_compatible(
        {"text": "from 1890 to 1900"}, {"dateval": [1, 1, 1900, False]}, 0
    )
    assert _dates_compatible(
        {"text": "to 1900"}, {"dateval": [1, 1, 1851, False]}, 0
    )
    assert _dates_compatible(
        {"text": "to 1900"}, {"dateval": [31, 12, 1900, False]}, 0
    )
    assert _dates_compatible(
        {"text": "12 février 1900"}, {"dateval": [12, 2, 1900, False]}, 0
    )
    assert (
        _dates_compatible(
            {"text": "somewhere in the old country"},
            {"dateval": [1, 1, 1900, False]},
            0,
        )
        is None
    )
    assert (
        _dates_compatible(
            {"text": "Boston, 1900"}, {"text": "Boston, 1900"}, 0
        )
        is None
    )


def test_structured_date_modifiers_quality_and_calendar():
    before = {"modifier": 1, "dateval": [0, 0, 1900, False]}
    assert _dates_compatible(before, {"dateval": [1, 1, 1850, False]}, 0)
    assert not _dates_compatible(before, {"dateval": [1, 1, 1900, False]}, 0)

    after = {"modifier": 2, "dateval": [0, 0, 1900, False]}
    assert _dates_compatible(after, {"dateval": [1, 1, 1950, False]}, 0)
    assert not _dates_compatible(after, {"dateval": [31, 12, 1900, False]}, 0)

    about = {"modifier": 3, "dateval": [0, 0, 1900, False]}
    assert _dates_compatible(about, {"dateval": [1, 1, 1901, False]}, 0)
    estimated = {"quality": 1, "dateval": [0, 0, 1900, False]}
    assert _dates_compatible(estimated, {"dateval": [1, 1, 1901, False]}, 0)

    span = {
        "modifier": 5,
        "dateval": [1, 1, 1890, False, 31, 12, 1900, False],
    }
    assert _dates_compatible(span, {"dateval": [1, 1, 1900, False]}, 0)

    julian = {"calendar": 1, "dateval": [1, 1, 1900, False]}
    assert _dates_compatible(julian, {"dateval": [13, 1, 1900, False]}, 0)
    assert not _dates_compatible(julian, {"dateval": [1, 1, 1900, False]}, 0)

    hebrew = {"calendar": 2, "dateval": [1, 1, 5700, False]}
    assert _dates_compatible(hebrew, hebrew, 0) is None


@pytest.mark.anyio
async def test_fact_evidence_filters_citations_sources_and_attached_to(
    gramps_env, monkeypatch
):
    tree = Tree()
    async with connect(monkeypatch, tree.handler) as client:
        exact = await client.call_tool(
            "gramps_get_fact_evidence",
            {
                "object_type": "person",
                "handle": "p1",
                "fact_key": "event:e_birth1",
            },
        )
        assert exact.is_error is False
        payload = exact.structured_content
        assert [c["citation_handle"] for c in payload["citations"]] == ["c1"]
        assert [s["handle"] for s in payload["sources"]] == ["s1"]
        assert payload["citations"][0]["attached_to"] == ["event:e_birth1"]
        assert payload["facts"][0]["citations"][0]["attached_to"] == [
            "event:e_birth1"
        ]

        births = await client.call_tool(
            "gramps_get_fact_evidence",
            {"object_type": "person", "handle": "p1", "fact_key": "birth"},
        )
        payload = births.structured_content
        assert {c["citation_handle"] for c in payload["citations"]} == {
            "c1",
            "c2",
        }
        assert {s["handle"] for s in payload["sources"]} == {"s1", "s2"}
        by_handle = {
            citation["citation_handle"]: citation
            for citation in payload["citations"]
        }
        assert by_handle["c1"]["attached_to"] == ["event:e_birth1"]
        assert by_handle["c2"]["attached_to"] == ["event:e_birth2"]


def test_parse_entry_fails_on_malformed_newest_and_validates_schema():
    old = render_entry(
        build_entry(
            objective="Old",
            result="found",
            entry_id="old",
            created_at="2026-01-01T00:00:00+00:00",
        )
    )
    with pytest.raises(ValueError, match="JSON"):
        parse_entry(f"{old}\n\n{MARKER}\n{{not json")
    with pytest.raises(ValueError, match="missing required"):
        parse_entry(
            f"{old}\n\n{MARKER}\n{json.dumps({'schema': SCHEMA})}"
        )

    bad_result = build_entry(
        objective="Bad result",
        result="found",
        entry_id="bad-result",
        created_at="2026-01-01T00:00:00+00:00",
    )
    bad_result["result"] = "unknown"
    with pytest.raises(ValueError, match="result"):
        parse_entry(render_entry(bad_result))

    bad_steps = build_entry(
        objective="Bad steps",
        result="found",
        entry_id="bad-steps",
        created_at="2026-01-01T00:00:00+00:00",
    )
    bad_steps["next_steps"] = "not-a-list"
    with pytest.raises(ValueError, match="next_steps"):
        parse_entry(render_entry(bad_steps))

    bad_created = build_entry(
        objective="Bad created",
        result="found",
        entry_id="bad-created",
        created_at="2026-01-01T00:00:00+00:00",
    )
    bad_created["created_at"] = "yesterday"
    with pytest.raises(ValueError, match="created_at"):
        parse_entry(render_entry(bad_created))

    missing_objective = build_entry(
        objective="Missing",
        result="found",
        entry_id="missing",
        created_at="2026-01-01T00:00:00+00:00",
    )
    del missing_objective["objective"]
    with pytest.raises(ValueError, match="objective"):
        parse_entry(render_entry(missing_objective))


@pytest.mark.anyio
async def test_list_research_logs_max_scan_uses_constant_page_size(
    gramps_env, monkeypatch
):
    tree = Tree()
    for index in range(250):
        entry = build_entry(
            objective=f"Bulk {index}",
            result="found",
            entry_id=f"bulk{index}",
            created_at=f"2026-01-{index % 28 + 1:02d}T00:00:00+00:00",
        )
        tree.notes[f"n_bulk_{index}"] = _research_note(
            f"n_bulk_{index}", entry
        )
    seen: list[str] = []
    async with connect(monkeypatch, tree.handler) as client:
        for page in (1, 2, 3):
            result = await client.call_tool(
                "gramps_list_research_logs",
                {"page": page, "pagesize": 50, "max_scan": 150},
            )
            assert result.is_error is False
            payload = result.structured_content
            assert payload["scanned"] == 150
            assert payload["total"] == 147
            assert payload["truncated"] is True
            seen.extend(
                entry["note_handle"] for entry in payload["entries"]
            )
    assert len(seen) == 147
    assert len(set(seen)) == 147
    assert "n_bulk_120" in seen
    assert "n_bulk_200" not in seen


def test_truncated_citations_are_unknown_not_cited_or_missing_source():
    specs = [
        {
            "fact_key": "event:e1",
            "fact_type": "Birth",
            "label": "Birth",
            "value": "",
            "related": "e1",
            "requires_citation": True,
            "_direct_citation_handles": ["c1"],
            "_inherited_citation_handles": [],
        }
    ]
    facts, _, _ = _finalize_facts(specs, [], {}, {"c1"})
    assert facts[0]["evidence_status"] == "unknown"
    assert facts[0]["citation_count"] == 0
    assert facts[0]["citations_truncated"] is True

    facts, _, _ = _finalize_facts(specs, [], {}, set())
    assert facts[0]["evidence_status"] == "uncited"
    assert facts[0]["missing_citation_handles"] == ["c1"]

    citations = [{"handle": "c1", "source_handle": "s1", "confidence": 2}]
    facts, citation_list, _ = _finalize_facts(
        specs, citations, {}, set(), frozenset({"s1"})
    )
    assert facts[0]["citations"][0]["source_status"] == "truncated"
    gaps, _ = _research_gaps(
        {"parent_family_list": ["f"]},
        [],
        citation_list,
        [],
        [],
        None,
        [],
        include_research_log=False,
    )
    assert not any(gap["type"] == "citation_without_source" for gap in gaps)

    facts, citation_list, _ = _finalize_facts(
        specs, citations, {}, set(), frozenset()
    )
    assert facts[0]["citations"][0]["source_status"] == "missing"
    gaps, _ = _research_gaps(
        {"parent_family_list": ["f"]},
        [],
        citation_list,
        [],
        [],
        None,
        [],
        include_research_log=False,
    )
    assert any(gap["type"] == "citation_without_source" for gap in gaps)


@pytest.mark.anyio
async def test_direct_and_inherited_family_citations(gramps_env, monkeypatch):
    tree = Tree()
    async with connect(monkeypatch, tree.handler) as client:
        default = await client.call_tool(
            "gramps_get_person_evidence", {"handle": "p1"}
        )
        inherited = await client.call_tool(
            "gramps_get_person_evidence",
            {"handle": "p1", "include_inherited": True},
        )
    facts = {
        fact["fact_key"]: fact for fact in default.structured_content["facts"]
    }
    marriage = facts["event:e_marr"]
    assert marriage["citation_count"] == 1
    assert marriage["direct_citation_count"] == 1
    assert marriage["inherited_citation_count"] == 1
    assert marriage["confidence"] == 2
    assert {citation["inherited"] for citation in marriage["citations"]} == {
        False,
        True,
    }
    inherited_facts = {
        fact["fact_key"]: fact
        for fact in inherited.structured_content["facts"]
    }
    assert inherited_facts["event:e_marr"]["citation_count"] == 2
    assert inherited_facts["event:e_marr"]["source_count"] == 1

    tree.events["e_marr"]["citation_list"] = []
    async with connect(monkeypatch, tree.handler) as client:
        default = await client.call_tool(
            "gramps_get_person_evidence", {"handle": "p1"}
        )
        inherited = await client.call_tool(
            "gramps_get_person_evidence",
            {"handle": "p1", "include_inherited": True},
        )
    facts = {
        fact["fact_key"]: fact for fact in default.structured_content["facts"]
    }
    assert facts["event:e_marr"]["evidence_status"] == "uncited"
    assert facts["event:e_marr"]["inherited_citation_count"] == 1
    assert facts["event:e_marr"]["citations"][0]["inherited"] is True
    inherited_facts = {
        fact["fact_key"]: fact
        for fact in inherited.structured_content["facts"]
    }
    assert inherited_facts["event:e_marr"]["evidence_status"] == "cited"
    assert inherited_facts["event:e_marr"]["citation_count"] == 1


@pytest.mark.anyio
async def test_related_research_logs_filter_child_refs_and_include_event_ref_notes(
    gramps_env, monkeypatch
):
    tree = Tree()
    tree.families["f2"]["child_ref_list"][0]["note_list"] = ["n_match"]
    tree.families["f2"]["child_ref_list"].append(
        {"ref": "p_sibling", "citation_list": [], "note_list": ["n_sibling"]}
    )
    tree.families["f1"]["event_ref_list"][0]["note_list"] = [
        "n_family_event_ref"
    ]
    tree.people["p1"]["event_ref_list"][0]["note_list"] = [
        "n_person_event_ref"
    ]
    entries = {
        "n_match": build_entry(
            objective="Matching child",
            result="found",
            entry_id="match",
            created_at="2026-01-01T00:00:00+00:00",
        ),
        "n_sibling": build_entry(
            objective="Sibling",
            result="found",
            entry_id="sibling",
            created_at="2026-01-02T00:00:00+00:00",
        ),
        "n_family_event_ref": build_entry(
            objective="Family event ref",
            result="found",
            entry_id="family-event-ref",
            created_at="2026-01-03T00:00:00+00:00",
        ),
        "n_person_event_ref": build_entry(
            objective="Person event ref",
            result="found",
            entry_id="person-event-ref",
            created_at="2026-01-04T00:00:00+00:00",
        ),
    }
    for handle, entry in entries.items():
        tree.notes[handle] = _research_note(handle, entry)

    async with connect(monkeypatch, tree.handler) as client:
        result = await client.call_tool(
            "gramps_get_research_log",
            {
                "object_type": "person",
                "handle": "p1",
                "include_related": True,
            },
        )
    assert result.is_error is False
    payload = result.structured_content
    objectives = {entry["objective"] for entry in payload["entries"]}
    assert {"Matching child", "Family event ref", "Person event ref"} <= objectives
    assert "Sibling" not in objectives
    origins = {
        entry["objective"]: entry["origin"] for entry in payload["entries"]
    }
    assert origins["Matching child"]["object_type"] == "family"
    assert origins["Family event ref"]["object_type"] == "family"
    assert origins["Person event ref"]["object_type"] == "person"


@pytest.mark.anyio
async def test_related_research_logs_propagate_truncation(
    gramps_env, monkeypatch
):
    tree = Tree()
    monkeypatch.setattr(evidence_module, "MAX_FAMILIES", 1)
    async with connect(monkeypatch, tree.handler) as client:
        result = await client.call_tool(
            "gramps_get_research_log",
            {
                "object_type": "person",
                "handle": "p1",
                "include_related": True,
            },
        )
    assert result.is_error is False
    assert result.structured_content["truncated"] is True


@pytest.mark.anyio
async def test_proof_summary_include_family_controls_logs_and_returns_notes_media(
    gramps_env, monkeypatch
):
    tree = Tree()
    family_entry = build_entry(
        objective="Family log",
        result="found",
        entry_id="family-log",
        created_at="2026-01-05T00:00:00+00:00",
    )
    tree.notes["n_family_log"] = _research_note("n_family_log", family_entry)
    tree.families["f1"]["note_list"] = ["n_family_log"]

    async with connect(monkeypatch, tree.handler) as client:
        with_family = await client.call_tool(
            "gramps_get_proof_summary",
            {
                "handle": "p1",
                "include_family": True,
                "include_notes": True,
                "include_media": True,
            },
        )
        without_family = await client.call_tool(
            "gramps_get_proof_summary",
            {
                "handle": "p1",
                "include_family": False,
                "include_notes": False,
                "include_media": False,
            },
        )
    assert with_family.is_error is False
    with_payload = with_family.structured_content
    assert "Family log" in {
        entry["objective"] for entry in with_payload["research_log"]["entries"]
    }
    assert any(
        note["handle"] == "n_family_log" for note in with_payload["notes"]
    )
    assert any(item["handle"] == "m1" for item in with_payload["media"])
    assert with_payload["totals"]["notes"] == len(with_payload["notes"])
    assert with_payload["totals"]["media"] == len(with_payload["media"])

    without_payload = without_family.structured_content
    assert "Family log" not in {
        entry["objective"]
        for entry in without_payload["research_log"]["entries"]
    }
    assert without_payload["notes"] == []
    assert without_payload["media"] == []
    assert without_payload["totals"]["notes"] == 0
    assert without_payload["totals"]["media"] == 0


def test_research_gaps_prioritize_conflicts_and_skip_incomplete_events():
    facts = [
        {
            "fact_key": f"attribute:{index}",
            "label": "Attribute",
            "requires_citation": True,
            "evidence_status": "uncited",
            "source_count": 0,
            "confidence": None,
        }
        for index in range(205)
    ]
    conflict = {
        "fact_keys": ["event:e1"],
        "reason": "Conflicting Birth dates",
        "severity": "conflict",
        "certainty": "different",
    }
    gaps, truncated = _research_gaps(
        {"parent_family_list": ["f"]},
        facts,
        [],
        [conflict],
        [],
        None,
        [],
        include_research_log=False,
    )
    assert truncated is True
    assert len(gaps) == 200
    assert gaps[0]["type"] == "conflicting_fact"
    assert any(gap["type"] == "conflicting_fact" for gap in gaps)

    gaps, _ = _research_gaps(
        {"parent_family_list": ["f"]},
        [],
        [],
        [],
        [],
        None,
        [],
        include_research_log=False,
        events_complete=False,
    )
    assert not any(
        gap["type"] in {"missing_birth", "missing_death"} for gap in gaps
    )
    assert any(gap["type"] == "incomplete_event_data" for gap in gaps)


@pytest.mark.anyio
async def test_research_log_append_retries_etag_conflict(
    gramps_env, monkeypatch
):
    tree = Tree()
    state = {"reads": 0, "version": 1}

    def handler(request: httpx.Request) -> httpx.Response:
        if (
            request.method == "GET"
            and request.url.path == "/api/people/p1"
            and not request.url.params.get("strip")
        ):
            state["reads"] += 1
            if state["reads"] == 2:
                state["version"] = 2
            response = tree.handler(request)
            response.headers["ETag"] = f'"p1-v{state["version"]}"'
            return response
        return tree.handler(request)

    async with connect(monkeypatch, handler, writes=True) as client:
        created = await client.call_tool(
            "gramps_add_research_log_entry",
            {
                "object_type": "person",
                "handle": "p1",
                "objective": "Race test",
                "result": "found",
            },
        )
    assert created.is_error is False
    note_handle = created.structured_content["note"]["handle"]
    assert tree.person_note_lists["p1"].count(note_handle) == 1
    assert state["reads"] >= 3


@pytest.mark.anyio
async def test_research_log_attachment_failure_deletes_orphan_note(
    gramps_env, monkeypatch
):
    tree = Tree()
    deleted: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT" and request.url.path == "/api/people/p1":
            return httpx.Response(500, json={"message": "boom"})
        if request.method == "DELETE" and request.url.path.startswith(
            "/api/notes/"
        ):
            note_handle = request.url.path.rsplit("/", 1)[-1]
            deleted.append(note_handle)
            tree.notes.pop(note_handle, None)
            return httpx.Response(200, json={})
        return tree.handler(request)

    async with connect(monkeypatch, handler, writes=True) as client:
        result = await client.call_tool(
            "gramps_add_research_log_entry",
            {
                "object_type": "person",
                "handle": "p1",
                "objective": "Orphan test",
                "result": "found",
            },
        )
    assert result.is_error is True
    assert deleted == ["n_new_1"]
    assert "n_new_1" not in tree.notes


def test_place_comparison_uses_coordinates_and_hierarchy():
    assert _places_same("pl1", "Springfield", "pl2", "Springfield") is None
    assert (
        _places_same(
            "pl1", "Boston", "pl2", "Boston, Suffolk, Massachusetts"
        )
        is True
    )
    assert _places_same("pl1", "Boston", "pl2", "Cambridge") is False
    assert _places_same("pl1", "München", "pl2", "Munchen") is None
    assert _places_same("pl1", "München", "pl1", "Munchen") is True

    left = {
        "lat": "42.36",
        "long": "-71.06",
        "place_type": "City",
        "name": {"value": "Boston"},
    }
    right = {
        "lat": "42.36",
        "long": "-71.06",
        "place_type": "City",
        "name": {"value": "Boston"},
    }
    assert (
        _places_same(
            "pl1",
            "Boston",
            "pl2",
            "Boston",
            left_place=left,
            right_place=right,
        )
        is True
    )
    assert (
        _places_same(
            "pl1",
            "Boston",
            "pl2",
            "Boston",
            left_place=left,
            right_place={**right, "lat": "40.0"},
        )
        is False
    )


def test_conflict_reports_only_incompatible_pairs():
    infos = [
        {
            "handle": "e1",
            "gramps_id": "E1",
            "fact_key": "event:e1",
            "type": "Birth",
            "type_key": "birth",
            "date_value": "1900-01-01",
            "date": {"dateval": [1, 1, 1900, False]},
            "place_value": None,
            "place_handle": None,
            "direct_citation_handles": [],
            "inherited_citation_handles": [],
        },
        {
            "handle": "e2",
            "gramps_id": "E2",
            "fact_key": "event:e2",
            "type": "Birth",
            "type_key": "birth",
            "date_value": "1900-01-02",
            "date": {"dateval": [2, 1, 1900, False]},
            "place_value": None,
            "place_handle": None,
            "direct_citation_handles": [],
            "inherited_citation_handles": [],
        },
        {
            "handle": "e3",
            "gramps_id": "E3",
            "fact_key": "event:e3",
            "type": "Birth",
            "type_key": "birth",
            "date_value": "1900-01-03",
            "date": {"dateval": [3, 1, 1900, False]},
            "place_value": None,
            "place_handle": None,
            "direct_citation_handles": [],
            "inherited_citation_handles": [],
        },
    ]
    conflicts = _conflicts_for_group(
        infos,
        {"birth"},
        scope="person",
        family_handle=None,
        citation_map={},
        tolerance_days=1,
    )
    assert len(conflicts) == 1
    assert conflicts[0]["fact_keys"] == ["event:e1", "event:e3"]
    assert len(conflicts[0]["assertions"]) == 2
    assert conflicts[0]["conflicting_pairs"] == [
        {
            "fact_keys": ["event:e1", "event:e3"],
            "values": ["1900-01-01", "1900-01-03"],
        }
    ]


def test_place_conflicts_include_ambiguous_same_title_places():
    infos = [
        {
            "handle": "e1",
            "gramps_id": "E1",
            "fact_key": "event:e1",
            "type": "Birth",
            "type_key": "birth",
            "date_value": None,
            "date": None,
            "place_value": "Springfield",
            "place_handle": "pl1",
            "place_details": None,
            "direct_citation_handles": [],
            "inherited_citation_handles": [],
        },
        {
            "handle": "e2",
            "gramps_id": "E2",
            "fact_key": "event:e2",
            "type": "Birth",
            "type_key": "birth",
            "date_value": None,
            "date": None,
            "place_value": "Springfield",
            "place_handle": "pl2",
            "place_details": None,
            "direct_citation_handles": [],
            "inherited_citation_handles": [],
        },
    ]
    conflicts = _conflicts_for_group(
        infos,
        {"birth"},
        scope="person",
        family_handle=None,
        citation_map={},
        tolerance_days=0,
    )
    place = [
        conflict for conflict in conflicts if conflict["dimension"] == "place"
    ]
    assert len(place) == 1
    assert place[0]["certainty"] == "unknown"
    assert place[0]["severity"] == "possible"
    assert place[0]["fact_keys"] == ["event:e1", "event:e2"]


def test_unicode_normalization_for_places_and_event_types():
    assert _norm("München") == "munchen"
    assert _norm("Élodie") == "elodie"
    assert _norm("Москва") == "москва"
    assert _norm("北京市") == "北京市"
    assert _places_same("pl1", "München", "pl1", "Munchen") is True
    assert _places_same("pl1", "Москва", "pl2", "москва") is None
    assert _norm("Décès") == _norm("Deces")

    infos = [
        {
            "handle": "e1",
            "gramps_id": "E1",
            "fact_key": "event:e1",
            "type": "Décès",
            "type_key": _norm("Décès"),
            "date_value": "1900-01-01",
            "date": {"dateval": [1, 1, 1900, False]},
            "place_value": None,
            "place_handle": None,
            "direct_citation_handles": [],
            "inherited_citation_handles": [],
        },
        {
            "handle": "e2",
            "gramps_id": "E2",
            "fact_key": "event:e2",
            "type": "Deces",
            "type_key": _norm("Deces"),
            "date_value": "1901-01-01",
            "date": {"dateval": [1, 1, 1901, False]},
            "place_value": None,
            "place_handle": None,
            "direct_citation_handles": [],
            "inherited_citation_handles": [],
        },
    ]
    conflicts = _conflicts_for_group(
        infos,
        {_norm("Décès")},
        scope="person",
        family_handle=None,
        citation_map={},
        tolerance_days=0,
    )
    assert len(conflicts) == 1
    assert conflicts[0]["dimension"] == "date"


@pytest.mark.anyio
async def test_place_truncation_suppresses_missing_place_gaps_and_conflicts(
    gramps_env, monkeypatch
):
    tree = Tree()
    monkeypatch.setattr(evidence_module, "MAX_PLACES", 0)
    async with connect(monkeypatch, tree.handler) as client:
        evidence = await client.call_tool(
            "gramps_get_person_evidence", {"handle": "p1"}
        )
        conflicts = await client.call_tool(
            "gramps_find_evidence_conflicts", {"handle": "p1"}
        )
        proof = await client.call_tool(
            "gramps_get_proof_summary", {"handle": "p1"}
        )
    assert evidence.is_error is False
    payload = evidence.structured_content
    assert payload["truncated"] is True
    birth = next(
        fact
        for fact in payload["facts"]
        if fact["fact_key"] == "event:e_birth1"
    )
    assert birth["place_status"] == "truncated"
    assert birth["place_complete"] is False

    assert conflicts.is_error is False
    assert conflicts.structured_content["place_data_complete"] is False
    assert not any(
        conflict["dimension"] == "place"
        for conflict in conflicts.structured_content["conflicts"]
    )

    assert proof.is_error is False
    gap_types = {
        gap["type"] for gap in proof.structured_content["research_gaps"]
    }
    assert "missing_birth_place" not in gap_types
    assert "missing_death_place" not in gap_types


@pytest.mark.anyio
async def test_dangling_place_is_exposed_and_truncated(gramps_env, monkeypatch):
    tree = Tree()
    tree.events["e_birth1"]["place"] = "pl_dangling"
    async with connect(monkeypatch, tree.handler) as client:
        result = await client.call_tool(
            "gramps_get_person_evidence", {"handle": "p1"}
        )
    assert result.is_error is False
    payload = result.structured_content
    assert payload["truncated"] is True
    assert "pl_dangling" in payload["missing_handles"]["place"]
    birth = next(
        fact
        for fact in payload["facts"]
        if fact["fact_key"] == "event:e_birth1"
    )
    assert birth["place_status"] == "missing"
    assert birth["place_complete"] is False


def test_research_log_gaps_mark_unknown_when_incomplete():
    gaps, _ = _research_gaps(
        {"parent_family_list": ["f"]},
        [],
        [],
        [],
        [],
        None,
        [],
        include_research_log=True,
        research_log_complete=False,
    )
    no_log = [gap for gap in gaps if gap["type"] == "no_research_log"]
    assert len(no_log) == 1
    assert no_log[0]["certainty"] == "unknown"

    gaps, _ = _research_gaps(
        {"parent_family_list": ["f"]},
        [],
        [],
        [],
        [],
        None,
        [],
        include_research_log=True,
        research_log_complete=True,
    )
    no_log = [gap for gap in gaps if gap["type"] == "no_research_log"]
    assert len(no_log) == 1
    assert "certainty" not in no_log[0]


@pytest.mark.anyio
async def test_malformed_only_research_log_is_unknown_not_missing(
    gramps_env, monkeypatch
):
    tree = Tree()
    tree.notes["n_bad"] = {
        "_class": "Note",
        "handle": "n_bad",
        "gramps_id": "N50",
        "type": "Research",
        "text": {
            "_class": "StyledText",
            "string": f"{MARKER}\n{{not json",
        },
    }
    tree.person_note_lists["p1"] = ["n_bad"]
    async with connect(monkeypatch, tree.handler) as client:
        proof = await client.call_tool(
            "gramps_get_proof_summary", {"handle": "p1"}
        )
    assert proof.is_error is False
    payload = proof.structured_content
    assert payload["research_log"]["malformed"]
    no_log = [
        gap
        for gap in payload["research_gaps"]
        if gap["type"] == "no_research_log"
    ]
    assert len(no_log) == 1
    assert no_log[0]["certainty"] == "unknown"


@pytest.mark.anyio
async def test_dangling_handles_are_exposed_and_truncate(
    gramps_env, monkeypatch
):
    tree = Tree()
    tree.people["p1"]["event_ref_list"].append(
        {"ref": "e_dangling", "role": "Primary"}
    )
    tree.people["p1"]["citation_list"].append("c_dangling")
    tree.events["e_birth1"]["place"] = "pl_dangling"
    tree.citations["c1"]["source_handle"] = "s_dangling"
    async with connect(monkeypatch, tree.handler) as client:
        result = await client.call_tool(
            "gramps_get_person_evidence", {"handle": "p1"}
        )
    assert result.is_error is False
    payload = result.structured_content
    assert payload["truncated"] is True
    assert "e_dangling" in payload["missing_handles"]["event"]
    assert "c_dangling" in payload["missing_handles"]["citation"]
    assert "pl_dangling" in payload["missing_handles"]["place"]
    assert "s_dangling" in payload["missing_handles"]["source"]
    person = next(
        fact for fact in payload["facts"] if fact["fact_key"] == "person"
    )
    assert "c_dangling" in person["missing_citation_handles"]


def test_text_dates_require_unambiguous_numeric_forms():
    for text in (
        "12 03 1880",
        "03 12 1880",
        "1880 03 12",
        "12/03/1880",
        "1900/03/12",
        "1900.03.12",
        "123",
        "12 Mar 80",
    ):
        assert _parse_text_date(text) is None
        assert (
            _dates_compatible(
                {"text": text}, {"dateval": [12, 3, 1880, False]}, 0
            )
            is None
        )

    assert _parse_text_date("1880-03-12") is not None
    assert _parse_text_date("1880-03") is not None
    assert _parse_text_date("12 Mar 1880") is not None
    assert _parse_text_date("Mar 12 1880") is not None
    assert _parse_text_date("1880 Mar 12") is not None
    assert _dates_compatible(
        {"text": "1880-03-12"}, {"dateval": [12, 3, 1880, False]}, 0
    )
    assert _dates_compatible(
        {"text": "1880-03"}, {"dateval": [0, 3, 1880, False]}, 0
    )
    assert _dates_compatible(
        {"text": "12 Mar 1880"}, {"dateval": [12, 3, 1880, False]}, 0
    )


def test_unicode_marks_are_preserved_for_non_latin_scripts():
    assert _norm("München") == "munchen"
    assert _norm("Élodie") == "elodie"
    assert _norm("Москва") == "москва"
    assert _norm("が") != _norm("か")
    assert _norm("कि") != _norm("क")
    assert _places_same("pl1", "が", "pl2", "か") is False
    assert _places_same("pl1", "कि", "pl2", "क") is False
    assert _places_same("pl1", "München", "pl2", "Munchen") is None
    assert _places_same("pl1", "München", "pl1", "Munchen") is True


def test_place_metadata_conflicts_block_equality_and_prefix():
    city = {
        "place_type": "City",
        "name": {"value": "Boston"},
        "lat": "42.36",
        "long": "-71.06",
    }
    town = {
        "place_type": "Town",
        "name": {"value": "Boston"},
        "lat": "42.36",
        "long": "-71.06",
    }
    assert (
        _places_same(
            "pl1",
            "Boston",
            "pl2",
            "Boston",
            left_place=city,
            right_place=town,
        )
        is None
    )
    assert (
        _places_same(
            "pl1",
            "Boston",
            "pl2",
            "Boston, Suffolk",
            left_place=city,
            right_place=town,
        )
        is None
    )
    assert (
        _places_same(
            "pl1",
            "Boston",
            "pl2",
            "Boston",
            left_place=city,
            right_place={**town, "lat": "40.0"},
        )
        is False
    )
    consistent = {
        "place_type": "City",
        "name": {"value": "Boston"},
        "lat": "42.36",
        "long": "-71.06",
    }
    assert (
        _places_same(
            "pl1",
            "Boston",
            "pl2",
            "Boston, Suffolk",
            left_place=consistent,
            right_place=consistent,
        )
        is True
    )


@pytest.mark.anyio
async def test_child_facts_are_scoped_by_family(gramps_env, monkeypatch):
    tree = Tree()
    tree.citations["c_child2"] = {
        "_class": "Citation",
        "handle": "c_child2",
        "source_handle": "s2",
        "confidence": 2,
    }
    tree.citations["c_family3"] = {
        "_class": "Citation",
        "handle": "c_family3",
        "source_handle": "s1",
        "confidence": 2,
    }
    tree.families["f3"] = {
        "_class": "Family",
        "handle": "f3",
        "gramps_id": "F3",
        "type": "Married",
        "father_handle": "p1",
        "mother_handle": "p_other",
        "child_ref_list": [
            {
                "ref": "p_child",
                "citation_list": ["c_child2"],
                "note_list": [],
            }
        ],
        "event_ref_list": [],
        "citation_list": ["c_family3"],
        "note_list": [],
    }
    tree.people["p1"]["family_list"] = ["f1", "f3"]

    async with connect(monkeypatch, tree.handler) as client:
        result = await client.call_tool(
            "gramps_get_person_evidence", {"handle": "p1"}
        )
    assert result.is_error is False
    facts = {
        fact["fact_key"]: fact for fact in result.structured_content["facts"]
    }
    assert "child:p_child" not in facts
    assert facts["child:f1:p_child"]["direct_citation_handles"] == ["c_child"]
    assert facts["child:f1:p_child"]["inherited_citation_handles"] == [
        "c_family"
    ]
    assert facts["child:f3:p_child"]["direct_citation_handles"] == [
        "c_child2"
    ]
    assert facts["child:f3:p_child"]["inherited_citation_handles"] == [
        "c_family3"
    ]


def test_slash_year_interval_is_single_year():
    assert _date_interval(
        {"dateval": [0, 0, 1530, True]}
    ) == _date_interval({"dateval": [0, 0, 1530, False]})
    assert _dates_compatible(
        {"dateval": [0, 0, 1530, True]},
        {"dateval": [0, 0, 1530, False]},
        0,
    )
    assert _date_interval({"dateval": [10, 5, 1530, True]}) == (
        date(1530, 5, 10).toordinal(),
        date(1530, 5, 11).toordinal(),
    )


@pytest.mark.anyio
async def test_research_log_sorting_uses_utc(gramps_env, monkeypatch):
    older_utc = build_entry(
        objective="Older UTC",
        result="found",
        entry_id="older",
        created_at="2026-01-01T00:00:00+05:00",
    )
    newer_utc = build_entry(
        objective="Newer UTC",
        result="found",
        entry_id="newer",
        created_at="2025-12-31T20:00:00+00:00",
    )
    tree = Tree()
    tree.notes = {
        "n_a": _research_note("n_a", older_utc),
        "n_b": _research_note("n_b", newer_utc),
    }
    tree.person_note_lists["p1"] = ["n_a", "n_b"]
    async with connect(monkeypatch, tree.handler) as client:
        log = await client.call_tool(
            "gramps_get_research_log",
            {"object_type": "person", "handle": "p1"},
        )
        listed = await client.call_tool(
            "gramps_list_research_logs", {"max_scan": 10}
        )
    assert [entry["entry_id"] for entry in log.structured_content["entries"]] == [
        "newer",
        "older",
    ]
    assert [
        entry["entry_id"] for entry in listed.structured_content["entries"]
    ] == ["newer", "older"]


def test_render_entry_validates_before_rendering():
    with pytest.raises(ValueError, match="missing required"):
        render_entry({})
    entry = build_entry(
        objective="Valid",
        result="found",
        entry_id="valid",
        created_at="2026-01-01T00:00:00+00:00",
    )
    assert parse_entry(render_entry(entry))["entry_id"] == "valid"
    entry["next_steps"] = "not-a-list"
    with pytest.raises(ValueError, match="next_steps"):
        render_entry(entry)


@pytest.mark.anyio
async def test_append_reference_retries_final_put_412(gramps_env, monkeypatch):
    tree = Tree()
    state = {"put_count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT" and request.url.path == "/api/people/p1":
            state["put_count"] += 1
            if state["put_count"] == 1:
                return httpx.Response(412, json={"message": "precondition failed"})
        return tree.handler(request)

    async with connect(monkeypatch, handler, writes=True) as client:
        created = await client.call_tool(
            "gramps_add_research_log_entry",
            {
                "object_type": "person",
                "handle": "p1",
                "objective": "Retry 412",
                "result": "found",
            },
        )
    assert created.is_error is False
    note_handle = created.structured_content["note"]["handle"]
    assert state["put_count"] == 2
    assert tree.person_note_lists["p1"].count(note_handle) == 1


@pytest.mark.anyio
async def test_append_reference_requires_etag(gramps_env, monkeypatch):
    tree = Tree()
    state = {"put_count": 0, "deleted": []}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT" and request.url.path == "/api/people/p1":
            state["put_count"] += 1
            return tree.handler(request)
        if request.method == "DELETE" and request.url.path.startswith(
            "/api/notes/"
        ):
            note_handle = request.url.path.rsplit("/", 1)[-1]
            state["deleted"].append(note_handle)
            tree.notes.pop(note_handle, None)
            return httpx.Response(200, json={})
        response = tree.handler(request)
        if request.method == "GET" and request.url.path == "/api/people/p1":
            if "ETag" in response.headers:
                del response.headers["ETag"]
        return response

    async with connect(monkeypatch, handler, writes=True) as client:
        result = await client.call_tool(
            "gramps_add_research_log_entry",
            {
                "object_type": "person",
                "handle": "p1",
                "objective": "No ETag",
                "result": "found",
            },
        )
    assert result.is_error is True
    assert "ETag" in result.content[0].text
    assert state["put_count"] == 0
    assert state["deleted"] == ["n_new_1"]
    assert "n_new_1" not in tree.notes


@pytest.mark.anyio
async def test_cleanup_failure_is_surfaced(gramps_env, monkeypatch):
    tree = Tree()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT" and request.url.path == "/api/people/p1":
            return httpx.Response(500, json={"message": "boom"})
        if request.method == "DELETE" and request.url.path.startswith(
            "/api/notes/"
        ):
            return httpx.Response(500, json={"message": "cleanup boom"})
        return tree.handler(request)

    async with connect(monkeypatch, handler, writes=True) as client:
        result = await client.call_tool(
            "gramps_add_research_log_entry",
            {
                "object_type": "person",
                "handle": "p1",
                "objective": "Cleanup failure",
                "result": "found",
            },
        )
    assert result.is_error is True
    message = result.content[0].text
    assert "additionally failed to delete orphaned note" in message
    assert "cleanup boom" in message


def test_evidence_model_matches_current_response_fields():
    assert "unknown" in EVIDENCE_MODEL["fact"]["evidence_status"]
    assert "direct_citation_handles" in EVIDENCE_MODEL["fact"]["fields"]
    assert "inherited_citation_handles" in EVIDENCE_MODEL["fact"]["fields"]
    assert "source_status" in EVIDENCE_MODEL["citation"]["fields"]
    assert "certainty" in EVIDENCE_MODEL["conflict"]["fields"]
    assert "conflicting_pairs" in EVIDENCE_MODEL["conflict"]["fields"]
    assert "ambiguous_pairs" in EVIDENCE_MODEL["conflict"]["fields"]
    assert "notes" in EVIDENCE_MODEL["proof_summary"]["fields"]
    assert "media" in EVIDENCE_MODEL["proof_summary"]["fields"]
    assert "missing_handles" in EVIDENCE_MODEL["proof_summary"]["fields"]
    assert "incomplete_event_data" in EVIDENCE_MODEL["research_gaps"]
    assert (
        EVIDENCE_MODEL["research_gaps"]["conflicting_fact"]["different"]
        == "high"
    )
    assert (
        EVIDENCE_MODEL["research_gaps"]["conflicting_fact"]["unknown"]
        == "medium"
    )
    assert "child:<family>:<child>" in EVIDENCE_MODEL["fact"]["fact_keys"]
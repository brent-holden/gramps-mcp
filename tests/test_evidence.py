from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from mcp import Client

import gramps_mcp.server as server_module
from gramps_mcp.client import GrampsClient
from gramps_mcp.evidence import (
    _dates_compatible,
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
from gramps_mcp.server import build_server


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


def handles_param(request: httpx.Request) -> list[str]:
    raw = request.url.params.get("handles", "")
    return [handle for handle in raw.split(",") if handle]


class Tree:
    """Small in-memory Gramps Web double used by the evidence tests."""

    def __init__(self) -> None:
        self.notes: dict[str, dict[str, Any]] = {}
        self.person_note_lists: dict[str, list[str]] = {"p1": ["n1"]}
        self.created_notes: list[dict[str, Any]] = []
        self.writes: list[tuple[str, str]] = []
        self.living_status = 200
        self.people = {
            "p1": {
                "_class": "Person",
                "handle": "p1",
                "gramps_id": "I1",
                "gender": 1,
                "primary_name": {
                    "first_name": "John",
                    "surname_list": [{"surname": "Smith"}],
                    "citation_list": ["c_name"],
                },
                "alternate_names": [
                    {
                        "first_name": "Johnny",
                        "surname_list": [{"surname": "Smith"}],
                        "citation_list": [],
                    }
                ],
                "event_ref_list": [
                    {"ref": "e_birth1", "role": "Primary"},
                    {"ref": "e_birth2", "role": "Primary"},
                    {"ref": "e_death", "role": "Primary"},
                ],
                "family_list": ["f1"],
                "parent_family_list": ["f2"],
                "citation_list": ["c_person"],
                "note_list": ["n1"],
                "attribute_list": [
                    {
                        "type": "Occupation",
                        "value": "Farmer",
                        "citation_list": ["c_attr"],
                    }
                ],
                "address_list": [{"city": "Boston", "citation_list": []}],
                "lds_ord_list": [],
                "person_ref_list": [
                    {"ref": "p3", "rel": "Friend", "citation_list": ["c_assoc"]}
                ],
                "media_list": [{"ref": "m1", "citation_list": ["c_media"]}],
            },
            "p_missing": {
                "_class": "Person",
                "handle": "p_missing",
                "gramps_id": "I9",
                "gender": 2,
                "primary_name": {
                    "first_name": "No",
                    "surname_list": [{"surname": "Dates"}],
                },
                "event_ref_list": [
                    {"ref": "e_missing_birth", "role": "Primary"}
                ],
                "family_list": [],
                "parent_family_list": [],
                "citation_list": [],
                "note_list": [],
            },
        }
        self.families = {
            "f1": {
                "_class": "Family",
                "handle": "f1",
                "gramps_id": "F1",
                "type": "Married",
                "father_handle": "p1",
                "mother_handle": "p_mom",
                "child_ref_list": [
                    {
                        "ref": "p_child",
                        "citation_list": ["c_child"],
                        "note_list": ["n_child"],
                    }
                ],
                "event_ref_list": [{"ref": "e_marr", "role": "Family"}],
                "citation_list": ["c_family"],
                "note_list": ["n_family"],
            },
            "f2": {
                "_class": "Family",
                "handle": "f2",
                "gramps_id": "F2",
                "type": "Married",
                "father_handle": "p_dad",
                "mother_handle": "p_mom",
                "child_ref_list": [
                    {"ref": "p1", "citation_list": ["c_parent_child"]}
                ],
                "event_ref_list": [],
                "citation_list": ["c_parent_family"],
                "note_list": [],
            },
        }
        self.events = {
            "e_birth1": {
                "_class": "Event",
                "handle": "e_birth1",
                "gramps_id": "E1",
                "type": "Birth",
                "date": {
                    "dateval": [1, 1, 1900, False],
                    "sortval": 19000101,
                    "text": "",
                },
                "place": "pl_boston",
                "citation_list": ["c1"],
                "note_list": ["n_event"],
            },
            "e_birth2": {
                "_class": "Event",
                "handle": "e_birth2",
                "gramps_id": "E2",
                "type": "Birth",
                "date": {
                    "dateval": [2, 2, 1901, False],
                    "sortval": 19010202,
                    "text": "",
                },
                "place": "pl_cambridge",
                "citation_list": ["c2"],
                "note_list": [],
            },
            "e_death": {
                "_class": "Event",
                "handle": "e_death",
                "gramps_id": "E3",
                "type": "Death",
                "date": {
                    "dateval": [3, 3, 1970, False],
                    "sortval": 19700303,
                    "text": "",
                },
                "place": "pl_boston",
                "citation_list": [],
                "note_list": [],
            },
            "e_marr": {
                "_class": "Event",
                "handle": "e_marr",
                "gramps_id": "E4",
                "type": "Marriage",
                "date": {
                    "dateval": [1, 6, 1920, False],
                    "sortval": 19200601,
                    "text": "",
                },
                "place": "pl_boston",
                "citation_list": ["c3"],
                "note_list": [],
            },
            "e_missing_birth": {
                "_class": "Event",
                "handle": "e_missing_birth",
                "gramps_id": "E9",
                "type": "Birth",
                "date": {},
                "place": "",
                "citation_list": [],
                "note_list": [],
            },
        }
        self.places = {
            "pl_boston": {
                "_class": "Place",
                "handle": "pl_boston",
                "gramps_id": "P1",
                "title": "Boston",
                "citation_list": ["c_place_boston"],
            },
            "pl_cambridge": {
                "_class": "Place",
                "handle": "pl_cambridge",
                "gramps_id": "P2",
                "title": "Cambridge",
                "citation_list": [],
            },
        }
        self.citations = {
            "c1": {
                "_class": "Citation",
                "handle": "c1",
                "gramps_id": "C1",
                "source_handle": "s1",
                "page": "1",
                "confidence": 3,
                "note_list": [],
                "media_list": [],
            },
            "c2": {
                "_class": "Citation",
                "handle": "c2",
                "gramps_id": "C2",
                "source_handle": "s2",
                "page": "2",
                "confidence": 2,
                "note_list": [],
                "media_list": [],
            },
            "c3": {
                "_class": "Citation",
                "handle": "c3",
                "gramps_id": "C3",
                "source_handle": "s1",
                "page": "3",
                "confidence": 2,
                "note_list": [],
                "media_list": [],
            },
            "c_name": {
                "_class": "Citation",
                "handle": "c_name",
                "source_handle": "s1",
                "confidence": 2,
            },
            "c_person": {
                "_class": "Citation",
                "handle": "c_person",
                "source_handle": "s1",
                "confidence": 2,
            },
            "c_attr": {
                "_class": "Citation",
                "handle": "c_attr",
                "source_handle": "s2",
                "confidence": 1,
            },
            "c_assoc": {
                "_class": "Citation",
                "handle": "c_assoc",
                "source_handle": "s1",
                "confidence": 2,
            },
            "c_media": {
                "_class": "Citation",
                "handle": "c_media",
                "source_handle": "s2",
                "confidence": 2,
            },
            "c_family": {
                "_class": "Citation",
                "handle": "c_family",
                "source_handle": "s1",
                "confidence": 2,
            },
            "c_child": {
                "_class": "Citation",
                "handle": "c_child",
                "source_handle": "s2",
                "confidence": 2,
            },
            "c_parent_child": {
                "_class": "Citation",
                "handle": "c_parent_child",
                "source_handle": "s1",
                "confidence": 2,
            },
            "c_parent_family": {
                "_class": "Citation",
                "handle": "c_parent_family",
                "source_handle": "s2",
                "confidence": 2,
            },
            "c_place_boston": {
                "_class": "Citation",
                "handle": "c_place_boston",
                "source_handle": "s1",
                "confidence": 2,
            },
        }
        self.sources = {
            "s1": {
                "_class": "Source",
                "handle": "s1",
                "gramps_id": "S1",
                "title": "Parish Register",
                "author": "A. Author",
                "pubinfo": "Boston, 1900",
                "reporef_list": [{"ref": "r1"}],
            },
            "s2": {
                "_class": "Source",
                "handle": "s2",
                "gramps_id": "S2",
                "title": "Family Bible",
                "author": "",
                "pubinfo": "",
                "reporef_list": [],
            },
        }
        self.repositories = {
            "r1": {
                "_class": "Repository",
                "handle": "r1",
                "gramps_id": "R1",
                "name": "Archive",
            }
        }
        self.media = {
            "m1": {
                "_class": "Media",
                "handle": "m1",
                "gramps_id": "M1",
                "desc": "Photo",
            }
        }
        entry = build_entry(
            objective="Find birth",
            result="found",
            findings="Two records",
            conclusion="Both are indexed",
            next_steps=["Check probate"],
            researcher="Tester",
            entry_id="entry1",
            created_at="2026-01-01T00:00:00+00:00",
        )
        self.notes = {
            "n1": {
                "_class": "Note",
                "handle": "n1",
                "gramps_id": "N1",
                "type": "Research",
                "text": {"_class": "StyledText", "string": render_entry(entry)},
            },
            "n_event": {
                "_class": "Note",
                "handle": "n_event",
                "gramps_id": "N2",
                "type": "General",
                "text": {"_class": "StyledText", "string": "Event note"},
            },
            "n_family": {
                "_class": "Note",
                "handle": "n_family",
                "gramps_id": "N3",
                "type": "General",
                "text": {"_class": "StyledText", "string": "Family note"},
            },
            "n_child": {
                "_class": "Note",
                "handle": "n_child",
                "gramps_id": "N4",
                "type": "General",
                "text": {"_class": "StyledText", "string": "Child note"},
            },
        }

    def handler(self, request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        path = request.url.path
        method = request.method
        if method == "GET" and path == "/api/people/p1":
            person = dict(self.people["p1"])
            person["note_list"] = list(self.person_note_lists["p1"])
            return httpx.Response(200, json=person, headers={"ETag": '"p1-v1"'})
        if method == "GET" and path == "/api/people/p_missing":
            return httpx.Response(200, json=self.people["p_missing"])
        if method == "GET" and path == "/api/families/":
            return self._list(self.families, request)  # type: ignore[arg-type]
        if method == "GET" and path.startswith("/api/families/"):
            return self._single(self.families, path)
        if method == "GET" and path == "/api/events/":
            return self._list(self.events, request)
        if method == "GET" and path.startswith("/api/events/"):
            return self._single(self.events, path)
        if method == "GET" and path == "/api/places/":
            return self._list(self.places, request)
        if method == "GET" and path.startswith("/api/places/"):
            return self._single(self.places, path)
        if method == "GET" and path == "/api/citations/":
            return self._list(self.citations, request)
        if method == "GET" and path.startswith("/api/citations/"):
            return self._single(self.citations, path)
        if method == "GET" and path == "/api/sources/":
            return self._list(self.sources, request)  # type: ignore[arg-type]
        if method == "GET" and path == "/api/notes/":
            return self._list(self.notes, request)
        if method == "GET" and path.startswith("/api/notes/"):
            return self._single(self.notes, path)
        if method == "GET" and path == "/api/media/":
            return self._list(self.media, request)
        if method == "GET" and path.startswith("/api/media/"):
            return self._single(self.media, path)
        if method == "GET" and path == "/api/living/p1":
            if self.living_status != 200:
                return httpx.Response(self.living_status, json={"message": "no"})
            return httpx.Response(200, json={"living": False})
        if method == "GET" and path == "/api/living/p_missing":
            return httpx.Response(200, json={"living": True})
        if method == "GET" and path == "/api/sources/s1":
            return httpx.Response(200, json=self.sources["s1"])
        if method == "GET" and path == "/api/sources/s2":
            return httpx.Response(200, json=self.sources["s2"])
        if method == "GET" and path == "/api/citations/c1":
            return httpx.Response(200, json=self.citations["c1"])
        if method == "GET" and path == "/api/citations/c2":
            return httpx.Response(200, json=self.citations["c2"])
        if method == "GET" and path == "/api/repositories/r1":
            return httpx.Response(200, json=self.repositories["r1"])
        if method == "POST" and path == "/api/notes/":
            body = json.loads(request.content or b"{}")
            note = {
                "_class": "Note",
                "handle": f"n_new_{len(self.created_notes) + 1}",
                "gramps_id": "N100",
                "type": body.get("type"),
                "text": body.get("text"),
            }
            self.created_notes.append(note)
            self.notes[note["handle"]] = note
            self.writes.append((method, path))
            return httpx.Response(201, json=[{"new": note}])
        if method == "PUT" and path == "/api/people/p1":
            body = json.loads(request.content or b"{}")
            self.person_note_lists["p1"] = list(body.get("note_list") or [])
            self.writes.append((method, path))
            return httpx.Response(
                200,
                json=[
                    {
                        "new": {
                            "_class": "Person",
                            "handle": "p1",
                            "gramps_id": "I1",
                            **body,
                        }
                    }
                ],
            )
        return httpx.Response(404, json={"message": f"unexpected {method} {path}"})

    @staticmethod
    def _single(objects: dict[str, dict[str, Any]], path: str):
        handle = path.rsplit("/", 1)[-1]
        if handle in objects:
            return httpx.Response(200, json=objects[handle])
        return httpx.Response(404, json={"message": "not found"})

    @staticmethod
    def _list(objects: dict[str, dict[str, Any]], request: httpx.Request):
        handles = handles_param(request)
        if handles:
            items = [objects[handle] for handle in handles if handle in objects]
        else:
            items = list(objects.values())
            page = int(request.url.params.get("page", "1"))
            pagesize = int(request.url.params.get("pagesize", "50"))
            start = (page - 1) * pagesize
            items = items[start : start + pagesize]
        return httpx.Response(
            200,
            json=items,
            headers={"X-Total-Count": str(len(objects))},
        )


def test_research_log_round_trip_marker_collision_and_bad_schema():
    first = build_entry(
        objective="First",
        result="found",
        next_steps=["One"],
        entry_id="first",
        created_at="2026-01-01T00:00:00+00:00",
    )
    second = build_entry(
        objective="Second",
        result="partial",
        findings="More",
        entry_id="second",
        created_at="2026-01-02T00:00:00+00:00",
    )
    rendered = render_entry(first)
    assert MARKER in rendered
    assert "Research log: First" in rendered
    assert parse_entry(rendered) == first

    combined = f"{rendered}\n\n{render_entry(second)}"
    assert parse_entry(combined)["entry_id"] == "second"

    marker_in_text = build_entry(
        objective="Quoted marker",
        result="found",
        findings=f"An older note quoted {MARKER} inline",
        entry_id="quoted",
        created_at="2026-01-03T00:00:00+00:00",
    )
    assert parse_entry(render_entry(marker_in_text))["entry_id"] == "quoted"

    bad = rendered.replace(SCHEMA, "example.com/other/v1")
    with pytest.raises(ValueError, match="schema"):
        parse_entry(bad)
    with pytest.raises(ValueError, match="marker"):
        parse_entry("plain text")


def test_date_and_place_compatibility_helpers():
    point = {"dateval": [10, 5, 1900, False], "sortval": 100}
    same = {"dateval": [10, 5, 1900, False], "sortval": 100}
    nearby = {"dateval": [12, 5, 1900, False], "sortval": 102}
    other = {"dateval": [10, 5, 1901, False], "sortval": 400}
    assert _dates_compatible(point, same, 0)
    assert not _dates_compatible(point, nearby, 0)
    assert _dates_compatible(point, nearby, 2)
    assert not _dates_compatible(point, other, 2)
    no_sortval = {"dateval": [10, 5, 1900, False]}
    no_sortval_nearby = {"dateval": [12, 5, 1900, False]}
    assert not _dates_compatible(no_sortval, no_sortval_nearby, 0)
    assert _dates_compatible(no_sortval, no_sortval_nearby, 2)

    span = {
        "modifier": 4,
        "dateval": [1, 5, 1900, False, 31, 5, 1900, False],
        "sortval": 100,
    }
    inside = {"dateval": [15, 5, 1900, False], "sortval": 115}
    assert _dates_compatible(span, inside, 0)
    assert _dates_compatible(
        {"text": "about 1900"}, {"dateval": [1, 1, 1900, False]}, 0
    )
    assert not _dates_compatible({"text": "1901"}, {"text": "1902"}, 0)
    assert (
        _dates_compatible(
            {"text": "Boston, 1900"}, {"text": "boston 1900"}, 0
        )
        is None
    )

    assert _places_same("pl1", "Boston", "pl1", "Elsewhere")
    assert _places_same("pl1", "Boston", "pl2", "boston,") is None
    assert not _places_same("pl1", "Boston", "pl2", "Cambridge")


@pytest.mark.anyio
async def test_person_evidence_aggregates_facts_and_citations(gramps_env, monkeypatch):
    tree = Tree()
    async with connect(monkeypatch, tree.handler) as client:
        result = await client.call_tool(
            "gramps_get_person_evidence",
            {"handle": "p1", "include_media": True},
        )
    assert result.is_error is False
    payload = result.structured_content
    assert payload["person"] == {
        "handle": "p1",
        "gramps_id": "I1",
        "name": "John Smith",
    }
    facts = {fact["fact_key"]: fact for fact in payload["facts"]}
    assert set(facts) >= {
        "person",
        "name:primary",
        "name:alternate:0",
        "gender",
        "attribute:0",
        "address:0",
        "event:e_birth1",
        "event:e_birth2",
        "event:e_death",
        "family:f1",
        "event:e_marr",
        "child:f1:p_child",
        "parent_family:f2",
        "association:0",
        "media:0",
    }
    birth1 = facts["event:e_birth1"]
    assert birth1["fact_type"] == "Birth"
    assert birth1["evidence_status"] == "cited"
    assert birth1["citation_count"] == 1
    assert birth1["source_handles"] == ["s1"]
    assert birth1["confidence"] == 3
    assert birth1["confidence_label"] == "High"
    assert birth1["citations"][0]["source"]["title"] == "Parish Register"
    assert birth1["citations"][0]["attached_to"] == ["event:e_birth1"]

    assert facts["event:e_birth2"]["source_handles"] == ["s2"]
    assert facts["event:e_marr"]["citation_count"] == 1
    assert facts["event:e_marr"]["direct_citation_count"] == 1
    assert facts["event:e_marr"]["inherited_citation_count"] == 1
    assert facts["child:f1:p_child"]["citation_count"] == 1
    assert facts["child:f1:p_child"]["inherited_citation_count"] == 1
    assert facts["parent_family:f2"]["citation_count"] == 1
    assert facts["parent_family:f2"]["inherited_citation_count"] == 1
    assert facts["gender"]["evidence_status"] == "not_applicable"
    assert facts["address:0"]["evidence_status"] == "uncited"

    assert {source["title"] for source in payload["sources"]} == {
        "Parish Register",
        "Family Bible",
    }
    assert payload["totals"]["facts"] == len(payload["facts"])
    assert any(note["handle"] == "n1" for note in payload["notes"])
    assert any(item["handle"] == "m1" for item in payload["media"])


@pytest.mark.anyio
async def test_person_evidence_flags_and_caps(gramps_env, monkeypatch):
    tree = Tree()
    async with connect(monkeypatch, tree.handler) as client:
        no_family = await client.call_tool(
            "gramps_get_person_evidence",
            {"handle": "p1", "include_family": False},
        )
        keys = {fact["fact_key"] for fact in no_family.structured_content["facts"]}
        assert not any(
            key.startswith(("family:", "parent_family:", "child:"))
            for key in keys
        )
        assert "event:e_marr" not in keys
        assert no_family.structured_content["media"] == []

        no_notes = await client.call_tool(
            "gramps_get_person_evidence",
            {"handle": "p1", "include_notes": False},
        )
        assert no_notes.structured_content["notes"] == []

        capped = await client.call_tool(
            "gramps_get_person_evidence",
            {"handle": "p1", "max_citations": 1},
        )
    assert capped.is_error is False
    assert capped.structured_content["truncated"] is True
    assert any(
        fact["citations_truncated"] for fact in capped.structured_content["facts"]
    )


@pytest.mark.anyio
async def test_fact_evidence_exact_and_alias(gramps_env, monkeypatch):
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
        assert exact.structured_content["count"] == 1
        assert exact.structured_content["facts"][0]["fact_key"] == "event:e_birth1"

        births = await client.call_tool(
            "gramps_get_fact_evidence",
            {"object_type": "person", "handle": "p1", "fact_key": "birth"},
        )
        assert births.structured_content["count"] == 2
        assert {
            fact["fact_type"] for fact in births.structured_content["facts"]
        } == {"Birth"}

        names = await client.call_tool(
            "gramps_get_fact_evidence",
            {"object_type": "person", "handle": "p1", "fact_key": "name"},
        )
        assert names.structured_content["count"] == 2
        assert {
            fact["fact_key"] for fact in names.structured_content["facts"]
        } == {"name:primary", "name:alternate:0"}

        marriage = await client.call_tool(
            "gramps_get_fact_evidence",
            {
                "object_type": "family",
                "handle": "f1",
                "fact_key": "marriage",
            },
        )
        assert marriage.structured_content["count"] == 1
        assert marriage.structured_content["facts"][0]["fact_key"] == "event:e_marr"

        event_facts = await client.call_tool(
            "gramps_get_fact_evidence",
            {"object_type": "event", "handle": "e_birth1"},
        )
        assert event_facts.structured_content["count"] == 1
        assert event_facts.structured_content["facts"][0]["fact_key"] == (
            "event:e_birth1"
        )

        place_object = await client.call_tool(
            "gramps_get_fact_evidence",
            {"object_type": "place", "handle": "pl_boston"},
        )
        assert place_object.structured_content["facts"][0]["fact_key"] == "place"


@pytest.mark.anyio
async def test_conflicts_dates_places_and_missing_values(gramps_env, monkeypatch):
    tree = Tree()
    async with connect(monkeypatch, tree.handler) as client:
        result = await client.call_tool(
            "gramps_find_evidence_conflicts", {"handle": "p1"}
        )
        assert result.is_error is False
        conflicts = result.structured_content["conflicts"]
        birth = [c for c in conflicts if c["event_type"] == "Birth"]
        assert {c["dimension"] for c in birth} == {"date", "place"}
        for conflict in birth:
            assert conflict["scope"] == "person"
            assert conflict["severity"] == "conflict"
            assert conflict["fact_keys"] == ["event:e_birth1", "event:e_birth2"]
            assert len(conflict["assertions"]) == 2
            assert conflict["assertions"][0]["citation_count"] == 1
            assert conflict["assertions"][0]["source_handles"] == ["s1"]

        missing = await client.call_tool(
            "gramps_find_evidence_conflicts", {"handle": "p_missing"}
        )
        assert missing.structured_content["count"] == 0


@pytest.mark.anyio
async def test_research_log_write_read_and_proof_round_trip(gramps_env, monkeypatch):
    tree = Tree()
    async with connect(monkeypatch, tree.handler, writes=True) as client:
        created = await client.call_tool(
            "gramps_add_research_log_entry",
            {
                "object_type": "person",
                "handle": "p1",
                "objective": "Locate probate",
                "result": "found",
                "findings": "Estate file exists",
                "conclusion": "Order the file",
                "next_steps": ["Request estate packet"],
                "repository_handle": "r1",
                "source_handle": "s1",
                "citation_handle": "c1",
                "search_date": "2026-02-01",
                "search_location": "Boston",
                "query": "Smith probate",
                "researcher": "Tester",
                "tags": ["probate"],
            },
        )
        assert created.is_error is False
        payload = created.structured_content
        assert payload["dry_run"] is False
        note_handle = payload["note"]["handle"]
        assert note_handle in tree.person_note_lists["p1"]
        assert "Request estate packet" in payload["text"]
        assert tree.writes[-1] == ("PUT", "/api/people/p1")

        log = await client.call_tool(
            "gramps_get_research_log",
            {"object_type": "person", "handle": "p1"},
        )
        assert log.is_error is False
        assert log.structured_content["count"] == 2
        objectives = {
            entry["objective"] for entry in log.structured_content["entries"]
        }
        assert objectives == {"Find birth", "Locate probate"}
        new_entry = next(
            entry
            for entry in log.structured_content["entries"]
            if entry["objective"] == "Locate probate"
        )
        assert new_entry["repository"] == {"handle": "r1", "name": "Archive"}
        assert new_entry["source"] == {
            "handle": "s1",
            "title": "Parish Register",
        }
        assert new_entry["citation"] == {
            "handle": "c1",
            "page": "1",
            "confidence": 3,
        }

        listed = await client.call_tool("gramps_list_research_logs", {})
        assert listed.is_error is False
        assert listed.structured_content["total"] == 2
        assert listed.structured_content["scanned"] >= 2

        proof = await client.call_tool(
            "gramps_get_proof_summary", {"handle": "p1"}
        )
        assert proof.is_error is False
        assert proof.structured_content["research_log"]["count"] == 2
        assert "Request estate packet" in proof.structured_content[
            "research_log"
        ]["next_steps"]

        before = len(tree.created_notes)
        preview = await client.call_tool(
            "gramps_add_research_log_entry",
            {
                "object_type": "person",
                "handle": "p1",
                "objective": "Dry run",
                "result": "inconclusive",
                "dry_run": True,
            },
        )
        assert preview.is_error is False
        assert preview.structured_content["dry_run"] is True
        assert len(tree.created_notes) == before

        mismatch = await client.call_tool(
            "gramps_add_research_log_entry",
            {
                "object_type": "person",
                "handle": "p1",
                "objective": "Bad refs",
                "result": "found",
                "source_handle": "s1",
                "citation_handle": "c2",
            },
        )
        assert mismatch.is_error is True
        assert "does not reference source" in mismatch.content[0].text
        assert len(tree.created_notes) == before

        missing = await client.call_tool(
            "gramps_add_research_log_entry",
            {
                "object_type": "person",
                "handle": "nope",
                "objective": "Bad target",
                "result": "found",
            },
        )
        assert missing.is_error is True
        assert len(tree.created_notes) == before


@pytest.mark.anyio
async def test_malformed_logs_and_global_scan_limit(gramps_env, monkeypatch):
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
    tree.notes["n_schema"] = {
        "_class": "Note",
        "handle": "n_schema",
        "gramps_id": "N51",
        "type": "Research",
        "text": {
            "_class": "StyledText",
            "string": f'{MARKER}\n{{"schema": "other/v1"}}',
        },
    }
    tree.person_note_lists["p1"].extend(["n_bad", "n_schema"])
    async with connect(monkeypatch, tree.handler) as client:
        log = await client.call_tool(
            "gramps_get_research_log",
            {"object_type": "person", "handle": "p1"},
        )
        assert log.is_error is False
        assert log.structured_content["count"] == 1
        assert len(log.structured_content["malformed"]) == 2

        listed = await client.call_tool(
            "gramps_list_research_logs", {"max_scan": 2}
        )
        assert listed.is_error is False
        assert listed.structured_content["scanned"] == 2
        assert listed.structured_content["truncated"] is True
        assert listed.structured_content["total"] == 1

        found_only = await client.call_tool(
            "gramps_list_research_logs", {"result": "not_found"}
        )
        assert found_only.structured_content["total"] == 0


@pytest.mark.anyio
async def test_proof_summary_structure_gaps_and_no_prose(gramps_env, monkeypatch):
    tree = Tree()
    tree.living_status = 500
    async with connect(monkeypatch, tree.handler) as client:
        proof = await client.call_tool(
            "gramps_get_proof_summary", {"handle": "p1"}
        )
    assert proof.is_error is False
    payload = proof.structured_content
    assert "summary" not in payload
    assert payload["person"]["handle"] == "p1"
    assert payload["living_estimate"] is None
    assert payload["facts"]
    assert payload["citations"]
    assert payload["sources"]
    assert payload["conflicts"]
    gap_types = {gap["type"] for gap in payload["research_gaps"]}
    assert "conflicting_fact" in gap_types
    assert "uncited_fact" in gap_types
    assert "missing_death" not in gap_types
    assert payload["totals"]["research_log_entries"] == 1
    assert payload["research_log"]["next_steps"] == ["Check probate"]

    gaps, truncated = _research_gaps(
        {"parent_family_list": []},
        [
            {
                "fact_key": f"attribute:{index}",
                "label": "Attribute",
                "requires_citation": True,
                "evidence_status": "uncited",
                "source_count": 0,
                "confidence": None,
            }
            for index in range(205)
        ],
        [],
        [],
        [],
        None,
        [],
        include_research_log=False,
    )
    assert truncated is True
    assert len(gaps) == 200


@pytest.mark.anyio
async def test_evidence_api_errors_are_tool_errors(gramps_env, monkeypatch):
    tree = Tree()
    async with connect(monkeypatch, tree.handler) as client:
        result = await client.call_tool(
            "gramps_get_person_evidence", {"handle": "missing"}
        )
        assert result.is_error is True
        assert "Not found" in result.content[0].text

        proof = await client.call_tool(
            "gramps_get_proof_summary", {"handle": "p1"}
        )
        assert proof.is_error is False
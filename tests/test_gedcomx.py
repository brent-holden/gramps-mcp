"""Independent WS9c tests for the documented GEDCOM X subset.

These tests are deliberately separate from the implementer's production
smoke tests.  They exercise the public contract end to end: the documented
subset must round-trip, local-extension-only data must make ``complete``
false without changing ``exact``, unsupported input must be reported, and
the FamilySearch boundary must stay fail-closed.
"""

from __future__ import annotations

import copy
import importlib.util
import json
import socket
import sys
from pathlib import Path
from typing import Any

import pytest

from gramps_mcp.gedcomx import (
    CANONICAL_KEY_IDENTIFIER,
    LOCAL_EXTENSION_URI,
    FamilySearchNotConfiguredError,
    FamilySearchSyncClient,
    GedcomXError,
    UnconfiguredFamilySearchSync,
    compare_gedcomx_fidelity,
    export_gedcomx,
    get_familysearch_sync_client,
    import_gedcomx,
    roundtrip_gedcomx,
    sync_with_familysearch,
)
from gramps_mcp.tree_model import CanonicalRecord, IdentifierSet, TreeSnapshot

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "gedcomx"


# ---------------------------------------------------------------------------
# Canonical record builders


def _name(first: str, surname: str, **extra: Any) -> dict[str, Any]:
    name: dict[str, Any] = {
        "_class": "Name",
        "first_name": first,
        "surname_list": (
            [{"_class": "Surname", "surname": surname}] if surname else []
        ),
    }
    name.update(extra)
    return name


def _person(
    key: str,
    first: str,
    surname: str,
    *,
    gender: int = 1,
    private: bool = False,
    gramps_id: str | None = None,
    identifiers: IdentifierSet | None = None,
    name_extra: dict[str, Any] | None = None,
    alternate_names: list[dict[str, Any]] | None = None,
    event_refs: list[tuple[str, dict[str, Any]]] | None = None,
    citations: list[str] | None = None,
    notes: list[str] | None = None,
    birth_ref_index: int = -1,
    death_ref_index: int = -1,
) -> CanonicalRecord:
    event_refs = event_refs or []
    return CanonicalRecord(
        key=key,
        object_type="person",
        gramps_id=gramps_id,
        private=private,
        identifiers=identifiers or IdentifierSet(),
        data={
            "primary_name": _name(first, surname, **(name_extra or {})),
            "alternate_names": alternate_names or [],
            "gender": gender,
            "private": private,
            "event_ref_list": [dict(meta) for _, meta in event_refs],
            "birth_ref_index": birth_ref_index,
            "death_ref_index": death_ref_index,
        },
        refs={
            "event_ref_list": [target for target, _ in event_refs],
            "citation_list": list(citations or []),
            "note_list": list(notes or []),
        },
    )


def _event(
    key: str,
    event_type: str,
    *,
    date: dict[str, Any] | None = None,
    description: str = "",
    private: bool = False,
    identifiers: IdentifierSet | None = None,
    place: str | None = None,
    place_title: str = "",
    citations: list[str] | None = None,
    notes: list[str] | None = None,
) -> CanonicalRecord:
    return CanonicalRecord(
        key=key,
        object_type="event",
        private=private,
        identifiers=identifiers or IdentifierSet(),
        data={
            "type": {"_class": "EventType", "string": event_type},
            "date": date,
            "description": description,
            "private": private,
        },
        refs={
            "place": [place] if place else [],
            "citation_list": list(citations or []),
            "note_list": list(notes or []),
        },
        facts={"place": place_title},
    )


def _place(
    key: str,
    title: str,
    *,
    place_type: str = "City",
    lat: str = "",
    long: str = "",
    private: bool = False,
    identifiers: IdentifierSet | None = None,
    citations: list[str] | None = None,
    notes: list[str] | None = None,
) -> CanonicalRecord:
    return CanonicalRecord(
        key=key,
        object_type="place",
        private=private,
        identifiers=identifiers or IdentifierSet(),
        data={
            "name": {"_class": "PlaceName", "value": title},
            "title": title,
            "place_type": {"_class": "PlaceType", "string": place_type},
            "lat": lat,
            "long": long,
            "private": private,
        },
        refs={
            "citation_list": list(citations or []),
            "note_list": list(notes or []),
        },
    )


def _source(
    key: str,
    title: str,
    *,
    author: str = "",
    pubinfo: str = "",
    abbrev: str = "",
    private: bool = False,
    identifiers: IdentifierSet | None = None,
    repository: str | None = None,
    call_number: str = "",
    media_type: str = "",
    notes: list[str] | None = None,
) -> CanonicalRecord:
    repo_refs = [repository] if repository else []
    repo_data = (
        [
            {
                "_class": "RepoRef",
                "call_number": call_number,
                "media_type": media_type,
            }
        ]
        if repository
        else []
    )
    return CanonicalRecord(
        key=key,
        object_type="source",
        private=private,
        identifiers=identifiers or IdentifierSet(),
        data={
            "title": title,
            "author": author,
            "pubinfo": pubinfo,
            "abbrev": abbrev,
            "private": private,
            "reporef_list": repo_data,
        },
        refs={
            "reporef_list": repo_refs,
            "note_list": list(notes or []),
        },
    )


def _citation(
    key: str,
    source: str,
    *,
    page: str = "",
    confidence: int = 2,
    date: dict[str, Any] | None = None,
    private: bool = False,
    identifiers: IdentifierSet | None = None,
    notes: list[str] | None = None,
) -> CanonicalRecord:
    return CanonicalRecord(
        key=key,
        object_type="citation",
        private=private,
        identifiers=identifiers or IdentifierSet(),
        data={
            "page": page,
            "confidence": confidence,
            "date": date,
            "private": private,
        },
        refs={
            "source_handle": [source],
            "note_list": list(notes or []),
        },
    )


def _note(
    key: str,
    text: str,
    *,
    note_type: str = "General",
    fmt: int = 0,
    private: bool = False,
    identifiers: IdentifierSet | None = None,
    citations: list[str] | None = None,
) -> CanonicalRecord:
    return CanonicalRecord(
        key=key,
        object_type="note",
        private=private,
        identifiers=identifiers or IdentifierSet(),
        data={
            "text": {"_class": "StyledText", "string": text, "tags": []},
            "type": {"_class": "NoteType", "string": note_type},
            "format": fmt,
            "private": private,
        },
        refs={
            "citation_list": list(citations or []),
            "note_list": [],
            "tag_list": [],
        },
    )


def _repository(
    key: str,
    name: str,
    *,
    repo_type: str = "Library",
    private: bool = False,
    identifiers: IdentifierSet | None = None,
    notes: list[str] | None = None,
) -> CanonicalRecord:
    return CanonicalRecord(
        key=key,
        object_type="repository",
        private=private,
        identifiers=identifiers or IdentifierSet(),
        data={
            "name": name,
            "type": {"_class": "RepositoryType", "string": repo_type},
            "private": private,
        },
        refs={"note_list": list(notes or [])},
    )


def _family(
    key: str,
    *,
    father: str | None = None,
    mother: str | None = None,
    children: list[tuple[str, dict[str, Any]]] | None = None,
    family_type: str = "Married",
    private: bool = False,
    identifiers: IdentifierSet | None = None,
    event_refs: list[tuple[str, dict[str, Any]]] | None = None,
    citations: list[str] | None = None,
    notes: list[str] | None = None,
) -> CanonicalRecord:
    children = children or []
    event_refs = event_refs or []
    return CanonicalRecord(
        key=key,
        object_type="family",
        private=private,
        identifiers=identifiers or IdentifierSet(),
        data={
            "type": {"_class": "FamilyType", "string": family_type},
            "private": private,
            "child_ref_list": [dict(meta) for _, meta in children],
            "event_ref_list": [dict(meta) for _, meta in event_refs],
        },
        refs={
            "father_handle": [father] if father else [],
            "mother_handle": [mother] if mother else [],
            "child_ref_list": [target for target, _ in children],
            "event_ref_list": [target for target, _ in event_refs],
            "citation_list": list(citations or []),
            "note_list": list(notes or []),
        },
    )


def _date(**overrides: Any) -> dict[str, Any]:
    value: dict[str, Any] = {
        "_class": "Date",
        "modifier": 0,
        "dateval": [10, 12, 1815, False, 0, 0, 0],
        "quality": 0,
        "calendar": 0,
        "text": "",
    }
    value.update(overrides)
    return value


# ---------------------------------------------------------------------------
# Documented subset round trips


def test_person_names_gender_and_every_identifier_kind_roundtrip():
    identifiers = IdentifierSet(
        gramps_id="I1",
        refn=("REFN-1",),
        rin=("RIN-1",),
        uid=("UID-1",),
        afn=("AFN-1",),
        rfn=("RFN-1",),
        exid=("BARE-EXID", "TYPED-EXID"),
        exid_types=("", "https://example.invalid/exid-type"),
    )
    person = _person(
        "person:ada",
        "Ada",
        "Example",
        gender=0,
        private=True,
        gramps_id="I1",
        identifiers=identifiers,
        name_extra={
            "title": "Dr.",
            "suffix": "Jr.",
            "nick": "Countess",
            "surname_list": [
                {
                    "_class": "Surname",
                    "surname": "Example",
                    "prefix": "von",
                }
            ],
        },
        alternate_names=[_name("Ada", "Byron", type="MarriedName")],
        event_refs=[("event:birth", {"_class": "EventRef", "role": "Primary"})],
        citations=["citation:c1"],
        notes=["note:n1"],
        birth_ref_index=0,
    )
    event = _event(
        "event:birth",
        "Birth",
        date=_date(modifier=4, dateval=[1, 1, 1900, False, 2, 1, 1900]),
        identifiers=IdentifierSet(
            refn=("EVENT-REF",),
            exid=("EVENT-BARE",),
            exid_types=("",),
        ),
        citations=["citation:c1"],
        notes=["note:n1"],
    )
    source = _source("source:s", "Synthetic Source")
    citation = _citation("citation:c1", "source:s", page="p. 1")
    note = _note("note:n1", "Synthetic note", citations=["citation:c1"])
    snapshot = TreeSnapshot(
        records={
            record.key: record for record in (person, event, source, citation, note)
        }
    )

    result = roundtrip_gedcomx(snapshot)

    assert result.report.exact, result.report.losses
    assert not result.report.complete
    assert result.snapshot.records.keys() == snapshot.records.keys()
    imported = result.snapshot.records["person:ada"]
    assert imported.private is True
    assert imported.gramps_id == "I1"
    assert imported.identifiers == identifiers
    assert imported.data["gender"] == 0
    assert imported.data["birth_ref_index"] == 0
    assert imported.data["primary_name"] == person.data["primary_name"]
    assert imported.data["alternate_names"] == person.data["alternate_names"]
    assert imported.refs["event_ref_list"] == ["event:birth"]
    assert imported.refs["citation_list"] == ["citation:c1"]
    assert imported.refs["note_list"] == ["note:n1"]
    imported_event = result.snapshot.records["event:birth"]
    assert imported_event.identifiers.refn == ("EVENT-REF",)
    assert imported_event.identifiers.exid == ("EVENT-BARE",)
    assert imported_event.identifiers.exid_types == ("",)


def test_couple_parent_child_family_facts_and_reference_metadata_roundtrip():
    dad = _person("person:dad", "John", "Example", gender=1, gramps_id="I1")
    mom = _person("person:mom", "Jane", "Example", gender=0, gramps_id="I2")
    child = _person("person:child", "Child", "Example", gender=2, gramps_id="I3")
    marriage = _event(
        "event:marriage",
        "Marriage",
        date=_date(dateval=[2, 6, 1920, False, 0, 0, 0]),
        description="Synthetic wedding",
    )
    family = _family(
        "family:f1",
        father=dad.key,
        mother=mom.key,
        children=[
            (
                child.key,
                {"_class": "ChildRef", "mrel": "Birth", "frel": "Step"},
            )
        ],
        family_type="Married",
        private=True,
        identifiers=IdentifierSet(refn=("FAM-REF",), uid=("FAM-UID",)),
        event_refs=[("event:marriage", {"_class": "EventRef", "role": "Family"})],
        citations=["citation:c1"],
        notes=["note:family"],
    )
    snapshot = TreeSnapshot(
        records={
            record.key: record
            for record in (
                dad,
                mom,
                child,
                marriage,
                family,
                _source("source:s", "Source"),
                _citation("citation:c1", "source:s", page="p. 2"),
                _note("note:family", "Family note"),
            )
        }
    )

    result = roundtrip_gedcomx(snapshot)

    assert result.report.exact, result.report.losses
    imported = result.snapshot.records["family:f1"]
    assert imported.private is True
    assert imported.identifiers.refn == ("FAM-REF",)
    assert imported.identifiers.uid == ("FAM-UID",)
    assert imported.data["type"] == {
        "_class": "FamilyType",
        "string": "Married",
    }
    assert imported.refs["father_handle"] == [dad.key]
    assert imported.refs["mother_handle"] == [mom.key]
    assert imported.refs["child_ref_list"] == [child.key]
    assert imported.data["child_ref_list"] == [
        {"_class": "ChildRef", "mrel": "Birth", "frel": "Step"}
    ]
    assert imported.refs["event_ref_list"] == [marriage.key]
    assert imported.data["event_ref_list"] == [{"_class": "EventRef", "role": "Family"}]
    assert imported.refs["citation_list"] == ["citation:c1"]
    assert imported.refs["note_list"] == ["note:family"]
    assert result.snapshot.records[dad.key].refs["family_list"] == [family.key]
    assert result.snapshot.records[mom.key].refs["family_list"] == [family.key]
    assert result.snapshot.records[child.key].refs["parent_family_list"] == [family.key]


def test_place_source_citation_repository_and_note_roundtrip():
    place = _place(
        "place:boston",
        "Boston, Massachusetts",
        lat="42.3",
        long="-71.0",
        private=True,
        identifiers=IdentifierSet(uid=("PLACE-UID",)),
        citations=["citation:c1"],
        notes=["note:place"],
    )
    repository = _repository(
        "repository:archive",
        "Synthetic Archive",
        private=True,
        identifiers=IdentifierSet(uid=("REPO-UID",)),
    )
    source = _source(
        "source:diary",
        "Synthetic Diary",
        author="A. Synthetic Author",
        pubinfo="Synthetic Press, 1901",
        abbrev="Synth. Diary",
        private=True,
        identifiers=IdentifierSet(refn=("SOURCE-REF",)),
        repository=repository.key,
        call_number="SYN-42",
        media_type="Book",
        notes=["note:source"],
    )
    citation = _citation(
        "citation:c1",
        source.key,
        page="p. 7",
        confidence=3,
        date=_date(),
        private=True,
        identifiers=IdentifierSet(uid=("CITATION-UID",)),
        notes=["note:citation"],
    )
    note = _note(
        "note:source",
        "Source note",
        note_type="Research",
        fmt=1,
        private=True,
        identifiers=IdentifierSet(refn=("NOTE-REF",)),
        citations=[citation.key],
    )
    snapshot = TreeSnapshot(
        records={
            record.key: record
            for record in (
                place,
                repository,
                source,
                citation,
                note,
                _note("note:place", "Place note"),
                _note("note:repository", "Repository note"),
                _note("note:citation", "Citation note"),
            )
        }
    )

    result = roundtrip_gedcomx(snapshot)

    assert result.report.exact, result.report.losses
    imported_place = result.snapshot.records[place.key]
    assert imported_place.data["title"] == "Boston, Massachusetts"
    assert imported_place.data["place_type"] == {
        "_class": "PlaceType",
        "string": "City",
    }
    assert imported_place.data["lat"] == "42.3"
    assert imported_place.data["long"] == "-71.0"
    assert imported_place.private is True
    assert imported_place.identifiers.uid == ("PLACE-UID",)
    assert imported_place.refs["citation_list"] == [citation.key]
    assert imported_place.refs["note_list"] == ["note:place"]

    imported_source = result.snapshot.records[source.key]
    assert imported_source.data["title"] == "Synthetic Diary"
    assert imported_source.data["author"] == "A. Synthetic Author"
    assert imported_source.data["pubinfo"] == "Synthetic Press, 1901"
    assert imported_source.data["abbrev"] == "Synth. Diary"
    assert imported_source.private is True
    assert imported_source.identifiers.refn == ("SOURCE-REF",)
    assert imported_source.refs["reporef_list"] == [repository.key]
    assert imported_source.data["reporef_list"] == [
        {
            "_class": "RepoRef",
            "call_number": "SYN-42",
            "media_type": "Book",
        }
    ]
    assert imported_source.refs["note_list"] == ["note:source"]

    imported_citation = result.snapshot.records[citation.key]
    assert imported_citation.data["page"] == "p. 7"
    assert imported_citation.data["confidence"] == 3
    assert imported_citation.data["date"] == _date()
    assert imported_citation.private is True
    assert imported_citation.identifiers.uid == ("CITATION-UID",)
    assert imported_citation.refs["source_handle"] == [source.key]
    assert imported_citation.refs["note_list"] == ["note:citation"]

    imported_note = result.snapshot.records[note.key]
    assert imported_note.data["format"] == 1
    assert imported_note.data["type"] == {
        "_class": "NoteType",
        "string": "Research",
    }
    assert imported_note.identifiers.refn == ("NOTE-REF",)
    assert imported_note.refs["citation_list"] == [citation.key]

    imported_repo = result.snapshot.records[repository.key]
    assert imported_repo.data["name"] == "Synthetic Archive"
    assert imported_repo.data["type"] == {
        "_class": "RepositoryType",
        "string": "Library",
    }
    assert imported_repo.private is True


def test_standard_only_external_document_can_be_complete():
    document = {
        "persons": [
            {
                "id": "p",
                "identifiers": {"http://gedcomx.org/Primary": ["I1"]},
                "gender": {"type": "http://gedcomx.org/Female"},
                "names": [
                    {
                        "nameForms": [
                            {
                                "fullText": "Standard Person",
                                "parts": [
                                    {
                                        "type": "http://gedcomx.org/Given",
                                        "value": "Standard",
                                    },
                                    {
                                        "type": "http://gedcomx.org/Surname",
                                        "value": "Person",
                                    },
                                ],
                            }
                        ]
                    }
                ],
            }
        ]
    }
    result = import_gedcomx(document)
    assert result.report.exact
    assert result.report.complete
    assert result.report.unsupported == []
    assert result.report.local_extension == []


# ---------------------------------------------------------------------------
# External family reconstruction


def _external_person(person_id: str, gender: int | None) -> dict[str, Any]:
    person: dict[str, Any] = {
        "id": person_id,
        "names": [{"nameForms": [{"fullText": person_id}]}],
    }
    if gender is not None:
        person["gender"] = {
            "type": {
                0: "http://gedcomx.org/Female",
                1: "http://gedcomx.org/Male",
                2: "http://gedcomx.org/Unknown",
            }[gender]
        }
    return person


def _external_family_document(*, couple: bool) -> dict[str, Any]:
    relationships: list[dict[str, Any]] = []
    if couple:
        relationships.append(
            {
                "id": "couple",
                "type": "http://gedcomx.org/Couple",
                "person1": {"resource": "#dad"},
                "person2": {"resource": "#mom"},
            }
        )
    relationships.extend(
        [
            {
                "id": "dad-child",
                "type": "http://gedcomx.org/ParentChild",
                "person1": {"resource": "#dad"},
                "person2": {"resource": "#kid"},
            },
            {
                "id": "mom-child",
                "type": "http://gedcomx.org/ParentChild",
                "person1": {"resource": "#mom"},
                "person2": {"resource": "#kid"},
            },
        ]
    )
    return {
        "persons": [
            _external_person("dad", 1),
            _external_person("mom", 0),
            _external_person("kid", 1),
        ],
        "relationships": relationships,
    }


def test_external_standard_couple_and_parent_child_form_one_family():
    result = import_gedcomx(_external_family_document(couple=True))
    assert result.report.exact
    assert result.report.complete
    families = result.snapshot.by_type("family")
    assert len(families) == 1
    family = families[0]
    assert family.refs["father_handle"] == ["person:dad"]
    assert family.refs["mother_handle"] == ["person:mom"]
    assert family.refs["child_ref_list"] == ["person:kid"]
    child = result.snapshot.records["person:kid"]
    assert child.refs["parent_family_list"] == [family.key]


def test_external_parent_child_without_couple_still_forms_one_family():
    result = import_gedcomx(_external_family_document(couple=False))
    families = result.snapshot.by_type("family")
    assert len(families) == 1
    assert families[0].refs["father_handle"] == ["person:dad"]
    assert families[0].refs["mother_handle"] == ["person:mom"]
    assert families[0].refs["child_ref_list"] == ["person:kid"]


def test_external_gender_zero_is_female_for_parent_roles():
    # person1 is female; she must become the mother, not be treated as
    # unknown because 0 is falsy.
    document = {
        "persons": [
            _external_person("female", 0),
            _external_person("male", 1),
            _external_person("kid", 2),
        ],
        "relationships": [
            {
                "id": "couple",
                "type": "http://gedcomx.org/Couple",
                "person1": {"resource": "#female"},
                "person2": {"resource": "#male"},
            },
            {
                "id": "pc",
                "type": "http://gedcomx.org/ParentChild",
                "person1": {"resource": "#female"},
                "person2": {"resource": "#kid"},
            },
        ],
    }
    result = import_gedcomx(document)
    family = result.snapshot.by_type("family")[0]
    assert family.refs["mother_handle"] == ["person:female"]
    assert family.refs["father_handle"] == ["person:male"]
    assert not any(
        finding.code == "family-parent-role" for finding in result.report.unsupported
    )


@pytest.mark.parametrize(
    ("document", "expected_code"),
    [
        (
            {
                "persons": [_external_person("kid", 1)],
                "relationships": [
                    {
                        "id": "pc",
                        "type": "http://gedcomx.org/ParentChild",
                        "person2": {"resource": "#kid"},
                    }
                ],
            },
            "family-grouping-ambiguous",
        ),
        (
            {
                "persons": [
                    _external_person("parent", None),
                    _external_person("kid", 1),
                ],
                "relationships": [
                    {
                        "id": "pc",
                        "type": "http://gedcomx.org/ParentChild",
                        "person1": {"resource": "#parent"},
                        "person2": {"resource": "#kid"},
                    }
                ],
            },
            "family-parent-role",
        ),
    ],
    ids=["missing-parent", "unknown-gender-parent"],
)
def test_external_family_ambiguity_is_reported(
    document: dict[str, Any], expected_code: str
):
    result = import_gedcomx(document)
    assert any(finding.code == expected_code for finding in result.report.unsupported)
    assert not result.report.complete


def test_parent_with_multiple_couple_families_is_ambiguous():
    document = {
        "persons": [
            _external_person("dad", 1),
            _external_person("mom1", 0),
            _external_person("mom2", 0),
            _external_person("kid", 1),
        ],
        "relationships": [
            {
                "id": "c1",
                "type": "http://gedcomx.org/Couple",
                "person1": {"resource": "#dad"},
                "person2": {"resource": "#mom1"},
            },
            {
                "id": "c2",
                "type": "http://gedcomx.org/Couple",
                "person1": {"resource": "#dad"},
                "person2": {"resource": "#mom2"},
            },
            {
                "id": "pc",
                "type": "http://gedcomx.org/ParentChild",
                "person1": {"resource": "#dad"},
                "person2": {"resource": "#kid"},
            },
        ],
    }
    result = import_gedcomx(document)
    assert any(
        finding.code == "family-grouping-ambiguous"
        for finding in result.report.unsupported
    )


def test_third_parent_overflow_is_reported_not_silently_dropped():
    document = {
        "persons": [
            _external_person("dad", 1),
            _external_person("mom", 0),
            _external_person("extra", 1),
            _external_person("kid", 1),
        ],
        "relationships": [
            {
                "id": "pc1",
                "type": "http://gedcomx.org/ParentChild",
                "person1": {"resource": "#dad"},
                "person2": {"resource": "#kid"},
            },
            {
                "id": "pc2",
                "type": "http://gedcomx.org/ParentChild",
                "person1": {"resource": "#mom"},
                "person2": {"resource": "#kid"},
            },
            {
                "id": "pc3",
                "type": "http://gedcomx.org/ParentChild",
                "person1": {"resource": "#extra"},
                "person2": {"resource": "#kid"},
            },
        ],
    }
    result = import_gedcomx(document)
    assert any(
        finding.code == "family-parent-overflow"
        for finding in result.report.unsupported
    )
    family = result.snapshot.by_type("family")[0]
    assert family.refs["child_ref_list"] == ["person:kid"]


# ---------------------------------------------------------------------------
# complete / exact contract


def _local_extension_snapshot() -> TreeSnapshot:
    dad = _person(
        "person:dad",
        "John",
        "Example",
        gender=1,
        private=True,
        gramps_id="I1",
        identifiers=IdentifierSet(gramps_id="I1"),
        event_refs=[("event:birth", {"_class": "EventRef", "role": "Primary"})],
        notes=["note:person"],
        birth_ref_index=0,
    )
    mom = _person("person:mom", "Jane", "Example", gender=0, gramps_id="I2")
    child = _person("person:child", "Child", "Example", gender=2)
    event = _event(
        "event:birth",
        "Birth",
        date=_date(modifier=4, dateval=[1, 1, 1900, False, 2, 1, 1900]),
        private=True,
        identifiers=IdentifierSet(refn=("EVENT-REF",)),
        place="place:p",
        place_title="Boston",
        citations=["citation:c1"],
        notes=["note:event"],
    )
    family = _family(
        "family:f",
        father=dad.key,
        mother=mom.key,
        children=[
            (
                child.key,
                {"_class": "ChildRef", "mrel": "Birth", "frel": "Birth"},
            )
        ],
        private=True,
        identifiers=IdentifierSet(refn=("FAM-REF",)),
        event_refs=[("event:birth", {"_class": "EventRef", "role": "Family"})],
        citations=["citation:c1"],
        notes=["note:family"],
    )
    return TreeSnapshot(
        records={
            record.key: record
            for record in (
                dad,
                mom,
                child,
                event,
                family,
                _place(
                    "place:p",
                    "Boston",
                    private=True,
                    citations=["citation:c1"],
                    notes=["note:place"],
                ),
                _source(
                    "source:s",
                    "Source",
                    private=True,
                    repository="repository:r",
                    call_number="C1",
                    media_type="Book",
                    notes=["note:source"],
                ),
                _citation(
                    "citation:c1",
                    "source:s",
                    page="p. 1",
                    confidence=3,
                    date=_date(),
                    private=True,
                    notes=["note:citation"],
                ),
                _repository(
                    "repository:r",
                    "Archive",
                    private=True,
                ),
                _note(
                    "note:person",
                    "Person note",
                    note_type="Research",
                    fmt=1,
                    private=True,
                    citations=["citation:c1"],
                ),
                _note("note:event", "Event note", private=True),
                _note("note:family", "Family note", private=True),
                _note("note:place", "Place note", private=True),
                _note("note:source", "Source note", private=True),
                _note("note:citation", "Citation note", private=True),
                _note(
                    "note:repository",
                    "Repository note",
                    private=True,
                    citations=["citation:c1"],
                ),
            )
        }
    )


def test_local_extension_preservation_makes_complete_false_and_exact_true():
    result = roundtrip_gedcomx(_local_extension_snapshot())
    assert result.report.exact, result.report.losses
    assert not result.report.complete
    assert result.export_report.exact
    assert result.import_report.exact
    paths = "\n".join(finding.path for finding in result.report.local_extension)
    for expected in (
        "private",
        "grampsDate",
        "canonical-key",
        "familyKey",
        "familyType",
        "fatherKey",
        "motherKey",
        "childRef",
        "eventRef",
        "confidence",
        "recordType",
        "noteType",
        "format",
    ):
        assert expected in paths, expected


def test_exact_date_with_modifiers_is_preserved_and_reported():
    date = _date(
        modifier=4,
        dateval=[1, 1, 1900, False, 2, 1, 1901],
        quality=2,
        calendar=1,
        text="circa range",
    )
    event = _event("event:e", "Census", date=date)
    person = _person(
        "person:p",
        "Person",
        "Example",
        event_refs=[(event.key, {"_class": "EventRef", "role": "Primary"})],
    )
    result = roundtrip_gedcomx(
        TreeSnapshot(records={event.key: event, person.key: person})
    )
    assert result.report.exact, result.report.losses
    assert result.snapshot.records[event.key].data["date"] == date
    assert any(
        "grampsDate" in finding.path for finding in result.report.local_extension
    )
    assert not result.report.complete


def test_private_flags_survive_for_every_supported_record_type():
    snapshot = _local_extension_snapshot()
    result = roundtrip_gedcomx(snapshot)
    assert result.report.exact, result.report.losses
    for key, record in snapshot.records.items():
        assert result.snapshot.records[key].private == record.private, key
    private_paths = [
        finding.path
        for finding in result.report.local_extension
        if finding.path.endswith("/private")
    ]
    assert private_paths


def test_canonical_keys_and_family_grouping_are_local_extension_gaps():
    result = roundtrip_gedcomx(_local_extension_snapshot())
    paths = [finding.path for finding in result.report.local_extension]
    assert any(CANONICAL_KEY_IDENTIFIER in path for path in paths)
    assert any("familyKey" in path for path in paths)
    assert any("fatherKey" in path for path in paths)
    assert any("motherKey" in path for path in paths)
    assert any("familyType" in path for path in paths)


# ---------------------------------------------------------------------------
# Supported-field preservation and comparison


def test_note_format_and_identifier_changes_are_detected():
    note = _note(
        "note:n",
        "Note",
        note_type="Research",
        fmt=1,
        identifiers=IdentifierSet(refn=("NOTE-REF",)),
        citations=["citation:c"],
    )
    snapshot = TreeSnapshot(
        records={
            note.key: note,
            "source:s": _source("source:s", "Source"),
            "citation:c": _citation("citation:c", "source:s"),
        }
    )
    result = roundtrip_gedcomx(snapshot)
    assert result.report.exact, result.report.losses
    assert result.snapshot.records[note.key].data["format"] == 1
    assert result.snapshot.records[note.key].identifiers.refn == ("NOTE-REF",)

    after = copy.deepcopy(result.snapshot)
    after.records[note.key].data["format"] = 0
    after.records[note.key].identifiers.add("refn", "NEW-REF")
    report = compare_gedcomx_fidelity(result.snapshot, after)
    assert not report.exact
    paths = {finding.path for finding in report.losses}
    assert "note:n.format" in paths
    assert "note:n.identifiers.refn" in paths


def test_bare_exid_roundtrips_and_is_compared():
    identifiers = IdentifierSet(
        exid=("BARE-EXID", "TYPED-EXID"),
        exid_types=("", "https://example.invalid/exid-type"),
    )
    person = _person("person:p", "Bare", "EXID", identifiers=identifiers)
    result = roundtrip_gedcomx(TreeSnapshot(records={person.key: person}))
    assert result.report.exact, result.report.losses
    assert result.snapshot.records[person.key].identifiers == identifiers

    after = copy.deepcopy(result.snapshot)
    after.records[person.key].identifiers.exid = ("CHANGED", "TYPED-EXID")
    report = compare_gedcomx_fidelity(result.snapshot, after)
    assert not report.exact
    assert any(
        finding.path.startswith("person:p.identifiers.exid")
        for finding in report.losses
    )


def test_event_ref_roles_and_child_ref_metadata_are_compared():
    person = _person(
        "person:p",
        "Person",
        "Example",
        event_refs=[("event:e", {"_class": "EventRef", "role": "Witness"})],
    )
    event = _event("event:e", "Census")
    family = _family(
        "family:f",
        children=[
            (
                person.key,
                {"_class": "ChildRef", "mrel": "Birth", "frel": "Step"},
            )
        ],
    )
    snapshot = TreeSnapshot(
        records={record.key: record for record in (person, event, family)}
    )
    result = roundtrip_gedcomx(snapshot)
    assert result.report.exact, result.report.losses
    assert result.snapshot.records[person.key].data["event_ref_list"] == [
        {"_class": "EventRef", "role": "Witness"}
    ]
    assert result.snapshot.records[family.key].data["child_ref_list"] == [
        {"_class": "ChildRef", "mrel": "Birth", "frel": "Step"}
    ]

    after = copy.deepcopy(result.snapshot)
    after.records[person.key].data["event_ref_list"] = [
        {"_class": "EventRef", "role": "Primary"}
    ]
    after.records[family.key].data["child_ref_list"] = [
        {"_class": "ChildRef", "mrel": "Birth", "frel": "Birth"}
    ]
    report = compare_gedcomx_fidelity(result.snapshot, after)
    assert not report.exact
    paths = {finding.path for finding in report.losses}
    assert any("event_refs" in path for path in paths)
    assert any("child_refs" in path for path in paths)


def test_note_citations_roundtrip_and_are_compared():
    source = _source("source:s", "Source")
    citation = _citation("citation:c", source.key, page="p. 3")
    note = _note("note:n", "Cited note", citations=[citation.key])
    person = _person("person:p", "Person", "Example", notes=[note.key])
    snapshot = TreeSnapshot(
        records={record.key: record for record in (source, citation, note, person)}
    )
    result = roundtrip_gedcomx(snapshot)
    assert result.report.exact, result.report.losses
    assert result.snapshot.records[note.key].refs["citation_list"] == [citation.key]

    after = copy.deepcopy(result.snapshot)
    after.records[note.key].refs["citation_list"] = []
    report = compare_gedcomx_fidelity(result.snapshot, after)
    assert not report.exact
    assert any(finding.path == "note:n.citations" for finding in report.losses)


# ---------------------------------------------------------------------------
# Total record bounds


def test_max_records_counts_nested_facts():
    document = {
        "persons": [
            {
                "id": "p",
                "facts": [{"type": "http://gedcomx.org/Birth"} for _ in range(20)],
            }
        ]
    }
    with pytest.raises(GedcomXError, match="record limit"):
        import_gedcomx(document, max_records=5)


def test_max_records_counts_synthetic_citations_from_direct_sources():
    document = {
        "sourceDescriptions": [
            {
                "id": "s",
                "resourceType": "http://gedcomx.org/Collection",
                "titles": [{"value": "Source"}],
            }
        ],
        "persons": [{"id": "p", "sources": [{"description": "#s"}]}],
    }
    with pytest.raises(GedcomXError, match="record limit"):
        import_gedcomx(document, max_records=2)
    result = import_gedcomx(document, max_records=3)
    assert result.report.exact
    citations = result.snapshot.by_type("citation")
    assert len(citations) == 1
    assert citations[0].refs["source_handle"] == ["source:s"]


def test_max_records_counts_fallback_places():
    document = {
        "persons": [
            {
                "id": "p",
                "facts": [
                    {
                        "type": "http://gedcomx.org/Birth",
                        "place": {"original": "Nowhere"},
                    }
                ],
            }
        ]
    }
    with pytest.raises(GedcomXError, match="record limit"):
        import_gedcomx(document, max_records=2)
    result = import_gedcomx(document, max_records=3)
    assert result.report.exact
    assert [place.data["title"] for place in result.snapshot.by_type("place")] == [
        "Nowhere"
    ]


def test_max_records_counts_family_insertion():
    document = {
        "persons": [
            {"id": "p1", "facts": [{"type": "http://gedcomx.org/Birth"}]},
            {"id": "p2"},
        ],
        "relationships": [
            {
                "id": "pc",
                "type": "http://gedcomx.org/ParentChild",
                "person1": {"resource": "#p1"},
                "person2": {"resource": "#p2"},
            }
        ],
    }
    with pytest.raises(GedcomXError, match="family"):
        import_gedcomx(document, max_records=3)
    result = import_gedcomx(document, max_records=4)
    assert len(result.snapshot.by_type("family")) == 1


def test_top_level_resource_limit_is_enforced():
    document = {
        "persons": [{"id": "a"}, {"id": "b"}],
        "relationships": [
            {
                "id": "c",
                "type": "http://gedcomx.org/Couple",
                "person1": {"resource": "#a"},
                "person2": {"resource": "#b"},
            }
        ],
    }
    with pytest.raises(GedcomXError, match="top-level resources"):
        import_gedcomx(document, max_records=2)


# ---------------------------------------------------------------------------
# Unsupported input and fullText reconciliation


def _fixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def test_unsupported_members_are_itemized():
    result = import_gedcomx(_fixture("unsupported.json"))
    assert result.report.exact
    paths = {finding.path for finding in result.report.unsupported}
    assert "persons[0].facts[0].date.bogusDate" in paths
    assert "relationships[0].person1.bogusRef" in paths
    assert "sourceDescriptions[0].citations[0].bogusCit" in paths
    assert "sourceDescriptions[0].titles[0].bogusTitle" in paths
    assert "agents[0].names[0].bogusName" in paths
    assert any(finding.code == "name-type" for finding in result.report.unsupported)


def test_unsupported_structures_are_not_imported():
    result = import_gedcomx(_fixture("unsupported.json"))
    codes = {finding.code for finding in result.report.unsupported}
    assert {
        "top-level-collection",
        "extension-namespace",
        "json-member",
        "identifier-type",
        "gender-type",
        "name-part-type",
        "fact-type",
        "relationship-type",
    } <= codes
    # The top-level event and custom relationship are outside the subset.  The
    # person's custom fact is still imported, with a local fact-type finding.
    types = [record.object_type for record in result.snapshot.records.values()]
    assert "person" in types
    assert "family" not in types
    assert "event:event-top-level" not in result.snapshot.records
    assert "family:rel-custom" not in result.snapshot.records
    assert result.report.losses == []


def test_nonstandard_name_type_is_reported_and_preserved():
    document = {
        "persons": [
            {
                "id": "p",
                "names": [
                    {
                        "type": "https://example.invalid/name-type/custom",
                        "nameForms": [
                            {
                                "fullText": "A B",
                                "parts": [
                                    {
                                        "type": "http://gedcomx.org/Given",
                                        "value": "A",
                                    },
                                    {
                                        "type": "http://gedcomx.org/Surname",
                                        "value": "B",
                                    },
                                ],
                            }
                        ],
                    }
                ],
            }
        ]
    }
    result = import_gedcomx(document)
    assert any(finding.code == "name-type" for finding in result.report.unsupported)
    name = result.snapshot.records["person:p"].data["primary_name"]
    assert name["type"] == "https://example.invalid/name-type/custom"
    assert roundtrip_gedcomx(result.snapshot).report.exact


def test_fulltext_merges_title_and_parenthesized_nickname():
    document = {
        "persons": [
            {
                "id": "p",
                "names": [
                    {
                        "nameForms": [
                            {
                                "fullText": "Dr. Ada Example (Countess)",
                                "parts": [
                                    {
                                        "type": "http://gedcomx.org/Given",
                                        "value": "Ada",
                                    },
                                    {
                                        "type": "http://gedcomx.org/Surname",
                                        "value": "Example",
                                    },
                                ],
                            }
                        ]
                    }
                ],
            }
        ]
    }
    result = import_gedcomx(document)
    assert result.report.exact, result.report.losses
    name = result.snapshot.records["person:p"].data["primary_name"]
    assert name["title"] == "Dr."
    assert name["nick"] == "Countess"
    assert roundtrip_gedcomx(result.snapshot).report.exact


def test_fulltext_mismatch_is_a_reported_loss():
    document = {
        "persons": [
            {
                "id": "p",
                "names": [
                    {
                        "nameForms": [
                            {
                                "fullText": "Totally Different",
                                "parts": [
                                    {
                                        "type": "http://gedcomx.org/Given",
                                        "value": "Ada",
                                    }
                                ],
                            }
                        ]
                    }
                ],
            }
        ]
    }
    result = import_gedcomx(document)
    assert not result.report.exact
    assert any(
        finding.code == "name-fulltext-mismatch" for finding in result.report.losses
    )


# ---------------------------------------------------------------------------
# Duplicate event ids


def test_conflicting_duplicate_event_ids_are_preserved_with_finding():
    document = {
        "persons": [
            {
                "id": "p",
                "facts": [
                    {
                        "id": "f1",
                        "type": "http://gedcomx.org/Birth",
                        "place": {"original": "Boston"},
                    },
                    {
                        "id": "f1",
                        "type": "http://gedcomx.org/Birth",
                        "place": {"original": "London"},
                    },
                ],
            }
        ]
    }
    result = import_gedcomx(document)
    events = result.snapshot.by_type("event")
    assert len(events) == 2
    assert len({event.key for event in events}) == 2
    assert {event.facts.get("place") for event in events} == {
        "Boston",
        "London",
    }
    assert result.report.exact
    assert any(
        finding.code == "conflicting-event" for finding in result.report.unsupported
    )


def test_identical_duplicate_events_merge_and_union_citations_and_notes():
    document = {
        "sourceDescriptions": [
            {
                "id": "cit1",
                "resourceType": "http://gedcomx.org/Record",
                "citations": [{"value": "p. 1"}],
                "extension": {LOCAL_EXTENSION_URI: {"recordType": "citation"}},
            },
            {
                "id": "cit2",
                "resourceType": "http://gedcomx.org/Record",
                "citations": [{"value": "p. 2"}],
                "extension": {LOCAL_EXTENSION_URI: {"recordType": "citation"}},
            },
        ],
        "persons": [
            {
                "id": "p",
                "facts": [
                    {
                        "id": "same",
                        "type": "http://gedcomx.org/Birth",
                        "sources": [{"description": "#cit1"}],
                        "notes": [{"id": "n1", "text": "first"}],
                    },
                    {
                        "id": "same",
                        "type": "http://gedcomx.org/Birth",
                        "sources": [{"description": "#cit2"}],
                        "notes": [{"id": "n2", "text": "second"}],
                    },
                ],
            }
        ],
    }
    result = import_gedcomx(document)
    events = result.snapshot.by_type("event")
    assert len(events) == 1
    assert events[0].refs["citation_list"] == [
        "citation:cit1",
        "citation:cit2",
    ]
    assert events[0].refs["note_list"] == ["note:n1", "note:n2"]
    assert not any(
        finding.code == "conflicting-event" for finding in result.report.unsupported
    )


# ---------------------------------------------------------------------------
# FamilySearch fail-closed boundary


def test_familysearch_interface_fails_closed_for_every_operation(monkeypatch):
    def _no_network(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("network access attempted")

    monkeypatch.setattr(socket, "create_connection", _no_network)
    monkeypatch.setattr(socket.socket, "connect", _no_network)
    monkeypatch.setenv("FAMILYSEARCH_USERNAME", "not-a-real-user")
    monkeypatch.setenv("FAMILYSEARCH_PASSWORD", "not-a-real-password")

    client = get_familysearch_sync_client()
    assert isinstance(client, FamilySearchSyncClient)
    assert isinstance(client, UnconfiguredFamilySearchSync)
    with pytest.raises(FamilySearchNotConfiguredError, match="not configured"):
        client.fetch_person("KWCJ-MP1")
    with pytest.raises(FamilySearchNotConfiguredError, match="not configured"):
        client.push_person({"id": "p"})
    with pytest.raises(FamilySearchNotConfiguredError, match="not configured"):
        client.sync_snapshot(TreeSnapshot())
    with pytest.raises(FamilySearchNotConfiguredError, match="not configured"):
        sync_with_familysearch(TreeSnapshot())


# ---------------------------------------------------------------------------
# Corpus fidelity report


@pytest.fixture(scope="module")
def fidelity_report() -> dict[str, Any]:
    script = Path(__file__).resolve().parents[1] / "scripts" / "check_gedcom_corpus.py"
    spec = importlib.util.spec_from_file_location("check_gedcom_corpus_ws09c", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module.build_fidelity_report()


def test_fidelity_report_covers_all_three_formats(fidelity_report):
    assert fidelity_report["ok"] is True
    assert set(fidelity_report["formats"]) == {"gedcom7", "csv", "gedcomx"}


def test_gedcom7_report_has_no_silent_corpus_loss(fidelity_report):
    section = fidelity_report["formats"]["gedcom7"]
    assert section["ok"] is True
    assert section["exact"] is True
    assert section["corpus"]
    for entry in section["corpus"]:
        assert entry["exact"] is True, entry["id"]
        assert entry["differences"] == [], entry["id"]
    for fixture in section["fixtures"]:
        if fixture["status"] == "fidelity-gaps":
            assert fixture["differences"], fixture["file"]
        elif fixture["status"] == "expected-parse-error":
            assert fixture["error"], fixture["file"]
        else:
            assert fixture["status"] == "ok"


def test_csv_report_itemizes_projection_gaps(fidelity_report):
    section = fidelity_report["formats"]["csv"]
    assert section["ok"] is True
    assert section["exact"] is True
    assert section["complete"] is False
    assert section["entries"]
    assert any(
        entry["unsupported"]["record_types_outside_subset"]
        for entry in section["entries"]
    )
    for entry in section["entries"]:
        assert entry["complete"] is False
        assert entry["differences"] == [], entry["id"]
        assert "note" in entry["unsupported"]
        assert "record_types_outside_subset" in entry["unsupported"]
        assert "events_outside_first_birth_death" in entry["unsupported"]


def test_gedcomx_report_accounts_for_every_non_complete_entry(fidelity_report):
    section = fidelity_report["formats"]["gedcomx"]
    assert section["ok"] is True
    assert section["exact"] is True
    assert section["complete"] is False
    assert section["entries"]
    for entry in section["entries"]:
        assert entry["exact"] is True, entry["id"]
        assert entry["losses"] == [], entry["id"]
        if not entry["complete"]:
            assert entry["unsupported"] or entry["local_extension"], entry["id"]
    core = next(
        fixture for fixture in section["fixtures"] if fixture["file"] == "core.json"
    )
    assert core["exact"] is True
    assert core["complete"] is False
    assert core["local_extension"]
    unsupported = next(
        fixture
        for fixture in section["fixtures"]
        if fixture["file"] == "unsupported.json"
    )
    assert unsupported["exact"] is True
    assert unsupported["complete"] is False
    assert unsupported["unsupported"]


def test_fidelity_report_can_be_limited_to_one_format():
    script = Path(__file__).resolve().parents[1] / "scripts" / "check_gedcom_corpus.py"
    spec = importlib.util.spec_from_file_location(
        "check_gedcom_corpus_ws09c_single", script
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    report = module.build_fidelity_report(["gedcomx"])
    assert set(report["formats"]) == {"gedcomx"}
    assert report["ok"] is True


# ---------------------------------------------------------------------------
# Fixture provenance


def test_gedcomx_fixtures_are_synthetic_cc0_only():
    expected = {
        "core.json",
        "unsupported.json",
        "README.md",
        "licenses/SYNTHETIC-CC0.txt",
    }
    actual = {
        str(path.relative_to(FIXTURES))
        for path in FIXTURES.rglob("*")
        if path.is_file()
    }
    assert actual == expected
    license_text = (FIXTURES / "licenses" / "SYNTHETIC-CC0.txt").read_text(
        encoding="utf-8"
    )
    assert "CC0" in license_text
    assert "fictional" in license_text
    readme = (FIXTURES / "README.md").read_text(encoding="utf-8")
    assert "Synthetic" in readme
    for name in ("core.json", "unsupported.json"):
        payload = _fixture(name)
        assert "Synthetic" in payload["description"]


# ---------------------------------------------------------------------------
# Regression tests for formerly-lossy export paths


def test_repository_notes_roundtrip():
    repository = _repository(
        "repository:r",
        "Archive",
        notes=["note:n"],
    )
    snapshot = TreeSnapshot(
        records={
            repository.key: repository,
            "note:n": _note("note:n", "Repository note"),
        }
    )
    result = roundtrip_gedcomx(snapshot)
    assert result.report.exact, result.report.losses
    assert result.snapshot.records[repository.key].refs["note_list"] == ["note:n"]


def test_unreferenced_event_is_reported_or_preserved():
    event = _event("event:orphan", "Census", description="No owner")
    exported = export_gedcomx(TreeSnapshot(records={event.key: event}))
    assert (
        exported.report.unsupported
        or roundtrip_gedcomx(TreeSnapshot(records={event.key: event})).report.exact
    )


def test_empty_family_supported_references_roundtrip():
    family = _family(
        "family:empty",
        family_type="Unknown",
        citations=["citation:c"],
        notes=["note:n"],
        event_refs=[("event:e", {"_class": "EventRef", "role": "Family"})],
    )
    snapshot = TreeSnapshot(
        records={
            record.key: record
            for record in (
                family,
                _event("event:e", "Marriage"),
                _source("source:s", "Source"),
                _citation("citation:c", "source:s"),
                _note("note:n", "Family note"),
            )
        }
    )
    result = roundtrip_gedcomx(snapshot)
    assert result.report.exact, result.report.losses
    imported = result.snapshot.records[family.key]
    assert imported.refs["citation_list"] == ["citation:c"]
    assert imported.refs["note_list"] == ["note:n"]
    assert imported.refs["event_ref_list"] == ["event:e"]

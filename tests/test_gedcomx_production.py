"""Production smoke tests for the bounded GEDCOM X subset (WS9c).

The independent interoperability suite lives in ``tests/test_gedcomx.py``.
These tests pin the public API, fixtures, fidelity report, and the explicit
FamilySearch boundary.
"""

from __future__ import annotations

import copy
import importlib.util
import json
import sys
from pathlib import Path

import pytest

from gramps_mcp.gedcom import parse_gedcom
from gramps_mcp.gedcomx import (
    FamilySearchNotConfiguredError,
    GedcomXError,
    compare_gedcomx_fidelity,
    dumps_gedcomx,
    export_gedcomx,
    from_gedcomx,
    gedcomx_fidelity_report,
    get_familysearch_sync_client,
    import_gedcomx,
    parse_gedcomx,
    roundtrip_gedcomx,
    sync_with_familysearch,
    to_gedcomx,
)
from gramps_mcp.tree_model import (
    CanonicalRecord,
    IdentifierSet,
    TreeSnapshot,
    from_gedcom,
)

FIXTURES = Path("tests/fixtures/gedcomx")
CORPUS = Path("tests/fixtures/gedcom_corpus/files")


def _fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def test_core_fixture_imports_with_expected_counts_and_local_extension():
    result = import_gedcomx(_fixture("core.json"))
    assert result.report.exact
    # familyKey, private, noteType, and canonical-key identifiers are
    # local-extension data, so the documented complete contract is false.
    assert not result.report.complete
    assert result.report.local_extension
    assert result.report.counts["person"] == 3
    assert result.report.counts["family"] == 1
    assert result.report.counts["event"] == 2
    assert result.report.counts["place"] == 1
    assert result.report.counts["source"] == 1
    assert result.report.counts["citation"] == 1
    assert result.report.counts["repository"] == 1
    assert result.report.counts["note"] == 1

    family = result.snapshot.by_type("family")[0]
    assert family.key == "family:F1"
    assert family.data["type"]["string"] == "Married"
    assert family.refs["father_handle"] == ["person:person-william"]
    assert family.refs["mother_handle"] == ["person:person-ada"]
    assert family.refs["child_ref_list"] == ["person:person-child"]

    child = result.snapshot.get("person:person-child")
    assert child is not None and child.private is True
    ada = result.snapshot.get("person:person-ada")
    assert ada is not None
    assert ada.data["birth_ref_index"] == 0
    assert ada.facts["birth"]["place"] == "Boston, Massachusetts"
    assert ada.refs["citation_list"] == ["citation:citation-1"]
    assert ada.refs["note_list"]


def test_core_fixture_roundtrips_exactly_through_public_api():
    imported = import_gedcomx(_fixture("core.json"))
    result = roundtrip_gedcomx(imported.snapshot)
    assert result.report.exact, result.report.losses
    assert not result.report.complete
    assert result.report.local_extension
    assert result.export_report.exact
    assert result.import_report.exact

    # Convenience aliases return the documented shapes.
    document = to_gedcomx(imported.snapshot)
    assert isinstance(document, dict)
    assert json.loads(dumps_gedcomx(imported.snapshot))["persons"]
    assert from_gedcomx(document).records.keys() == imported.snapshot.records.keys()
    assert parse_gedcomx(document).records.keys() == imported.snapshot.records.keys()
    assert gedcomx_fidelity_report(imported.snapshot).exact


def test_unsupported_fixture_reports_every_gap_without_losses():
    result = import_gedcomx(_fixture("unsupported.json"))
    assert result.report.exact
    assert not result.report.complete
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
    assert result.report.losses == []


def test_corpus_snapshot_roundtrips_supported_subset_exactly():
    snapshot = from_gedcom(
        parse_gedcom((CORPUS / "roundtrip_core.ged").read_bytes())
    )
    result = roundtrip_gedcomx(snapshot)
    assert result.report.exact, result.report.losses
    # Media and repository addresses are explicitly outside the subset.
    assert not result.report.complete
    assert any(
        finding.code == "media-record"
        for finding in result.export_report.unsupported
    )
    assert any(
        finding.code == "record-fields"
        for finding in result.export_report.unsupported
    )


def test_compare_fidelity_ignores_unsupported_media_records():
    snapshot = from_gedcom(
        parse_gedcom((CORPUS / "roundtrip_core.ged").read_bytes())
    )
    exported = export_gedcomx(snapshot)
    imported = import_gedcomx(exported.document)
    report = compare_gedcomx_fidelity(snapshot, imported.snapshot)
    assert report.exact
    assert not report.complete
    assert any(
        finding.code == "media-record" for finding in report.unsupported
    )
    assert "media:O1" not in {
        finding.path for finding in report.losses
    }


def test_familysearch_is_an_explicit_unconfigured_boundary():
    client = get_familysearch_sync_client()
    with pytest.raises(FamilySearchNotConfiguredError, match="not configured"):
        client.fetch_person("KWCJ-MP1")
    with pytest.raises(FamilySearchNotConfiguredError, match="not configured"):
        sync_with_familysearch(TreeSnapshot())


def test_bounded_json_rejects_duplicates_and_oversized_input():
    with pytest.raises(GedcomXError, match="duplicate JSON member"):
        import_gedcomx('{"persons": [], "persons": []}')
    with pytest.raises(GedcomXError, match="byte limit"):
        import_gedcomx("{}", max_bytes=1)
    with pytest.raises(GedcomXError, match="nesting depth"):
        import_gedcomx(
            {"persons": [{"names": [{"nameForms": [{}]}]}]},
            max_depth=2,
        )


def test_fidelity_report_script_covers_all_formats():
    script = Path("scripts/check_gedcom_corpus.py")
    spec = importlib.util.spec_from_file_location("check_gedcom_corpus", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)

    report = module.build_fidelity_report()
    assert report["ok"]
    assert set(report["formats"]) == {"gedcom7", "csv", "gedcomx"}
    assert report["formats"]["csv"]["complete"] is False
    assert report["formats"]["gedcomx"]["exact"]
    core = next(
        fixture
        for fixture in report["formats"]["gedcomx"]["fixtures"]
        if fixture["file"] == "core.json"
    )
    assert core["exact"] is True
    assert core["complete"] is False

# ---------------------------------------------------------------------------
# Review-blocker regressions


def _external_person(person_id: str, gender: int) -> dict:
    return {
        "id": person_id,
        "gender": {
            "type": {
                0: "http://gedcomx.org/Female",
                1: "http://gedcomx.org/Male",
                2: "http://gedcomx.org/Unknown",
            }[gender]
        },
        "names": [{"nameForms": [{"fullText": person_id}]}],
    }


def _external_family_document(*, couple: bool) -> dict:
    relationships = []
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


def test_external_couple_and_parent_child_build_one_family():
    result = import_gedcomx(_external_family_document(couple=True))
    assert result.report.exact
    assert result.report.complete
    families = result.snapshot.by_type("family")
    assert len(families) == 1
    family = families[0]
    assert family.refs["father_handle"] == ["person:dad"]
    assert family.refs["mother_handle"] == ["person:mom"]
    assert family.refs["child_ref_list"] == ["person:kid"]
    child = result.snapshot.get("person:kid")
    assert child is not None
    assert child.refs["parent_family_list"] == [family.key]


def test_external_couple_uses_gender_not_person_order():
    document = {
        "persons": [_external_person("female", 0), _external_person("male", 1)],
        "relationships": [
            {
                "id": "couple",
                "type": "http://gedcomx.org/Couple",
                "person1": {"resource": "#female"},
                "person2": {"resource": "#male"},
            }
        ],
    }
    result = import_gedcomx(document)
    family = result.snapshot.by_type("family")[0]
    assert family.refs["father_handle"] == ["person:male"]
    assert family.refs["mother_handle"] == ["person:female"]


def test_external_parent_child_without_couple_groups_one_child_family():
    result = import_gedcomx(_external_family_document(couple=False))
    families = result.snapshot.by_type("family")
    assert len(families) == 1
    family = families[0]
    assert family.refs["father_handle"] == ["person:dad"]
    assert family.refs["mother_handle"] == ["person:mom"]
    assert family.refs["child_ref_list"] == ["person:kid"]


def test_external_family_uncertainty_is_reported():
    missing_parent = {
        "persons": [_external_person("kid", 1)],
        "relationships": [
            {
                "id": "child-only",
                "type": "http://gedcomx.org/ParentChild",
                "person2": {"resource": "#kid"},
            }
        ],
    }
    result = import_gedcomx(missing_parent)
    assert any(
        finding.code == "family-grouping-ambiguous"
        for finding in result.report.unsupported
    )

    unknown_gender = {
        "persons": [
            {"id": "parent", "names": [{"nameForms": [{"fullText": "Parent"}]}]},
            _external_person("kid", 1),
        ],
        "relationships": [
            {
                "id": "parent-child",
                "type": "http://gedcomx.org/ParentChild",
                "person1": {"resource": "#parent"},
                "person2": {"resource": "#kid"},
            }
        ],
    }
    result = import_gedcomx(unknown_gender)
    assert any(
        finding.code == "family-parent-role"
        for finding in result.report.unsupported
    )


def test_local_extension_only_data_marks_report_incomplete():
    person = CanonicalRecord(
        key="person:p",
        object_type="person",
        private=True,
        data={
            "primary_name": {
                "_class": "Name",
                "first_name": "Private",
                "surname_list": [],
            },
            "gender": 0,
            "private": True,
            "event_ref_list": [],
            "birth_ref_index": -1,
            "death_ref_index": -1,
        },
        refs={"event_ref_list": []},
    )
    result = roundtrip_gedcomx(TreeSnapshot(records={"person:p": person}))
    assert result.report.exact
    assert not result.report.complete
    assert result.report.local_extension


def test_note_format_and_identifiers_roundtrip():
    note = CanonicalRecord(
        key="note:n",
        object_type="note",
        identifiers=IdentifierSet(refn=("NOTE-REF",)),
        data={
            "text": {"_class": "StyledText", "string": "Note", "tags": []},
            "type": {"_class": "NoteType", "string": "Research"},
            "format": 1,
            "private": False,
            "attribute_list": [],
        },
        refs={"tag_list": [], "note_list": [], "citation_list": []},
    )
    result = roundtrip_gedcomx(TreeSnapshot(records={"note:n": note}))
    assert result.report.exact, result.report.losses
    imported = result.snapshot.records["note:n"]
    assert imported.data["format"] == 1
    assert imported.identifiers.refn == ("NOTE-REF",)


def test_event_and_family_identifiers_roundtrip():
    snapshot = from_gedcom(
        parse_gedcom(
            Path("tests/fixtures/gedcom7/files/promoted.ged").read_bytes()
        )
    )
    result = roundtrip_gedcomx(snapshot)
    assert result.report.exact, result.report.losses
    event = next(
        record
        for record in result.snapshot.by_type("event")
        if record.identifiers.exid
    )
    assert event.identifiers.exid == ("EVT-1",)
    assert event.identifiers.exid_types == ("https://example.invalid/event",)

    family = CanonicalRecord(
        key="family:f",
        object_type="family",
        identifiers=IdentifierSet(refn=("FAM-REF",), uid=("FAM-UID",)),
        data={
            "type": {"_class": "FamilyType", "string": "Married"},
            "private": False,
            "child_ref_list": [],
            "event_ref_list": [],
        },
        refs={
            "father_handle": [],
            "mother_handle": [],
            "child_ref_list": [],
            "event_ref_list": [],
        },
    )
    result = roundtrip_gedcomx(TreeSnapshot(records={"family:f": family}))
    assert result.report.exact, result.report.losses
    imported = result.snapshot.records["family:f"]
    assert imported.identifiers.refn == ("FAM-REF",)
    assert imported.identifiers.uid == ("FAM-UID",)


def test_event_ref_roles_and_child_ref_metadata_roundtrip():
    person = CanonicalRecord(
        key="person:p",
        object_type="person",
        data={
            "primary_name": {
                "_class": "Name",
                "first_name": "Person",
                "surname_list": [],
            },
            "gender": 1,
            "private": False,
            "event_ref_list": [{"_class": "EventRef", "role": "Witness"}],
            "birth_ref_index": -1,
            "death_ref_index": -1,
        },
        refs={"event_ref_list": ["event:e"]},
    )
    event = CanonicalRecord(
        key="event:e",
        object_type="event",
        data={
            "type": {"_class": "EventType", "string": "Census"},
            "date": None,
            "description": "",
            "private": False,
        },
        refs={},
    )
    family = CanonicalRecord(
        key="family:f",
        object_type="family",
        data={
            "type": {"_class": "FamilyType", "string": "Unknown"},
            "private": False,
            "child_ref_list": [
                {"_class": "ChildRef", "mrel": "Birth", "frel": "Birth"}
            ],
            "event_ref_list": [],
        },
        refs={
            "father_handle": [],
            "mother_handle": [],
            "child_ref_list": ["person:p"],
            "event_ref_list": [],
        },
    )
    result = roundtrip_gedcomx(
        TreeSnapshot(
            records={"person:p": person, "event:e": event, "family:f": family}
        )
    )
    assert result.report.exact, result.report.losses
    imported_person = result.snapshot.records["person:p"]
    assert imported_person.data["event_ref_list"] == [
        {"_class": "EventRef", "role": "Witness"}
    ]
    imported_family = result.snapshot.records["family:f"]
    assert imported_family.data["child_ref_list"] == [
        {"_class": "ChildRef", "mrel": "Birth", "frel": "Birth"}
    ]


def test_compare_detects_identifier_and_note_citation_changes():
    before = import_gedcomx(_fixture("core.json")).snapshot
    after = copy.deepcopy(before)
    after.records["person:person-ada"].gramps_id = "I999"
    after.records["source:source-diary"].identifiers.add("refn", "NEW-REF")
    note_key = next(
        key for key, record in after.records.items() if record.object_type == "note"
    )
    after.records[note_key].refs["citation_list"] = []
    before.records[note_key].refs["citation_list"] = ["citation:citation-1"]

    report = compare_gedcomx_fidelity(before, after)
    assert not report.exact
    paths = {finding.path for finding in report.losses}
    assert "person:person-ada.identifiers.gramps_id" in paths
    assert "source:source-diary.identifiers.refn" in paths
    assert any("citations" in path for path in paths)


def test_nested_records_count_toward_max_records():
    facts = {
        "persons": [
            {
                "id": "p",
                "facts": [
                    {"type": "http://gedcomx.org/Birth"}
                    for _ in range(20)
                ],
            }
        ]
    }
    with pytest.raises(GedcomXError, match="record limit"):
        import_gedcomx(facts, max_records=5)

    direct_source = {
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
        import_gedcomx(direct_source, max_records=2)


def test_unsupported_members_and_nonstandard_name_types_are_reported():
    result = import_gedcomx(_fixture("unsupported.json"))
    paths = {finding.path for finding in result.report.unsupported}
    assert "persons[0].facts[0].date.bogusDate" in paths
    assert "relationships[0].person1.bogusRef" in paths
    assert "sourceDescriptions[0].citations[0].bogusCit" in paths
    assert "agents[0].names[0].bogusName" in paths
    assert any(
        finding.code == "name-type"
        for finding in result.report.unsupported
    )


def test_fulltext_merges_title_and_suffix_with_parts():
    document = {
        "persons": [
            {
                "id": "p",
                "names": [
                    {
                        "nameForms": [
                            {
                                "fullText": "Dr. Ada Example Jr.",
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
    assert result.report.exact
    name = result.snapshot.records["person:p"].data["primary_name"]
    assert name["title"] == "Dr."
    assert name["suffix"] == "Jr."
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
        finding.code == "name-fulltext-mismatch"
        for finding in result.report.losses
    )


def test_dangling_family_members_are_reported_not_raised():
    family = CanonicalRecord(
        key="family:f",
        object_type="family",
        data={
            "type": {"_class": "FamilyType", "string": "Married"},
            "private": False,
            "child_ref_list": [{"_class": "ChildRef"}],
            "event_ref_list": [],
        },
        refs={
            "father_handle": ["person:missing"],
            "mother_handle": [],
            "child_ref_list": ["person:also-missing"],
            "event_ref_list": [],
        },
    )
    result = export_gedcomx(TreeSnapshot(records={"family:f": family}))
    assert not result.report.exact
    assert {
        finding.code for finding in result.report.losses
    } >= {"missing-person"}


def test_shared_event_is_deduplicated_and_default_roles_are_stable():
    def _person(key: str) -> CanonicalRecord:
        return CanonicalRecord(
            key=key,
            object_type="person",
            data={
                "primary_name": {
                    "_class": "Name",
                    "first_name": key,
                    "surname_list": [],
                },
                "gender": 1,
                "private": False,
                # Deliberately omit role/default metadata: the canonical
                # projection must treat it as the default Primary role.
                "event_ref_list": [{}],
                "birth_ref_index": -1,
                "death_ref_index": -1,
            },
            refs={"event_ref_list": ["event:shared"]},
        )

    event = CanonicalRecord(
        key="event:shared",
        object_type="event",
        data={
            "type": {"_class": "EventType", "string": "Census"},
            "date": None,
            "description": "",
            "private": False,
        },
        refs={},
    )
    result = roundtrip_gedcomx(
        TreeSnapshot(
            records={
                "person:a": _person("person:a"),
                "person:b": _person("person:b"),
                "event:shared": event,
            }
        )
    )
    assert result.report.exact, result.report.losses
    assert len(result.snapshot.by_type("event")) == 1
    assert result.snapshot.records["person:a"].refs["event_ref_list"] == [
        "event:shared"
    ]
    assert result.snapshot.records["person:b"].refs["event_ref_list"] == [
        "event:shared"
    ]


def test_duplicate_event_ids_preserve_conflicting_definitions():
    # Place conflict: both definitions must survive under unique keys.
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
        finding.code == "conflicting-event"
        for finding in result.report.unsupported
    )

    # Private-flag conflict.
    private_doc = {
        "persons": [
            {
                "id": "p",
                "facts": [
                    {"id": "f2", "type": "http://gedcomx.org/Birth"},
                    {
                        "id": "f2",
                        "type": "http://gedcomx.org/Birth",
                        "extension": {
                            "https://example.invalid/gramps-mcp/gedcomx": {
                                "private": True
                            }
                        },
                    },
                ],
            }
        ]
    }
    result = import_gedcomx(private_doc)
    events = result.snapshot.by_type("event")
    assert len(events) == 2
    assert {event.private for event in events} == {False, True}

    # Identifier conflict.
    identifier_doc = {
        "persons": [
            {
                "id": "p",
                "facts": [
                    {
                        "id": "f3",
                        "type": "http://gedcomx.org/Birth",
                        "extension": {
                            "https://example.invalid/gramps-mcp/gedcomx": {
                                "identifiers": {
                                    "https://example.invalid/gramps-mcp/identifier/exid": [
                                        "A"
                                    ]
                                }
                            }
                        },
                    },
                    {
                        "id": "f3",
                        "type": "http://gedcomx.org/Birth",
                        "extension": {
                            "https://example.invalid/gramps-mcp/gedcomx": {
                                "identifiers": {
                                    "https://example.invalid/gramps-mcp/identifier/exid": [
                                        "B"
                                    ]
                                }
                            }
                        },
                    },
                ],
            }
        ]
    }
    result = import_gedcomx(identifier_doc)
    events = result.snapshot.by_type("event")
    assert len(events) == 2
    assert {event.identifiers.exid for event in events} == {("A",), ("B",)}

    # Truly identical duplicate definitions still dedupe.
    identical = {
        "persons": [
            {
                "id": "p",
                "facts": [
                    {"id": "same", "type": "http://gedcomx.org/Birth"},
                    {"id": "same", "type": "http://gedcomx.org/Birth"},
                ],
            }
        ]
    }
    result = import_gedcomx(identical)
    assert len(result.snapshot.by_type("event")) == 1
    assert not any(
        finding.code == "conflicting-event"
        for finding in result.report.unsupported
    )


def test_repository_notes_roundtrip():
    repository = CanonicalRecord(
        key="repository:r",
        object_type="repository",
        data={
            "name": "Archive",
            "type": {"_class": "RepositoryType", "string": "Library"},
            "private": False,
            "address_list": [],
            "urls": [],
            "note_list": [],
            "tag_list": [],
        },
        refs={"note_list": ["note:n"]},
    )
    note = CanonicalRecord(
        key="note:n",
        object_type="note",
        data={
            "text": {"_class": "StyledText", "string": "Repository note", "tags": []},
            "type": {"_class": "NoteType", "string": "General"},
            "format": 0,
            "private": False,
            "attribute_list": [],
        },
        refs={"tag_list": [], "note_list": [], "citation_list": []},
    )
    result = roundtrip_gedcomx(
        TreeSnapshot(records={"repository:r": repository, "note:n": note})
    )
    assert result.report.exact, result.report.losses
    assert result.snapshot.records["repository:r"].refs["note_list"] == [
        "note:n"
    ]


def test_unreferenced_event_is_preserved():
    place = CanonicalRecord(
        key="place:p",
        object_type="place",
        data={
            "name": {"_class": "PlaceName", "value": "Boston"},
            "title": "Boston",
            "place_type": {"_class": "PlaceType", "string": "City"},
            "lat": "",
            "long": "",
            "private": False,
            "alt_names": [],
            "alt_loc": [],
            "urls": [],
            "media_list": [],
            "citation_list": [],
            "note_list": [],
            "tag_list": [],
            "attribute_list": [],
        },
        refs={"citation_list": [], "note_list": []},
    )
    event = CanonicalRecord(
        key="event:orphan",
        object_type="event",
        data={
            "type": {"_class": "EventType", "string": "Census"},
            "date": None,
            "description": "No owner",
            "private": False,
        },
        refs={"place": ["place:p"]},
        facts={"place": "Boston"},
    )
    snapshot = TreeSnapshot(
        records={"event:orphan": event, "place:p": place}
    )
    exported = export_gedcomx(snapshot)
    assert exported.report.unsupported or roundtrip_gedcomx(snapshot).report.exact
    result = roundtrip_gedcomx(snapshot)
    assert result.report.exact, result.report.losses
    assert result.snapshot.records["event:orphan"].facts["place"] == "Boston"


def test_empty_family_supported_references_roundtrip():
    family = CanonicalRecord(
        key="family:empty",
        object_type="family",
        data={
            "type": {"_class": "FamilyType", "string": "Unknown"},
            "private": False,
            "child_ref_list": [],
            "event_ref_list": [{"_class": "EventRef", "role": "Family"}],
            "media_list": [],
            "attribute_list": [],
            "lds_ord_list": [],
            "citation_list": [],
            "note_list": [],
            "tag_list": [],
        },
        refs={
            "father_handle": [],
            "mother_handle": [],
            "child_ref_list": [],
            "event_ref_list": ["event:e"],
            "media_list": [],
            "citation_list": ["citation:c"],
            "note_list": ["note:n"],
        },
    )
    event = CanonicalRecord(
        key="event:e",
        object_type="event",
        data={
            "type": {"_class": "EventType", "string": "Marriage"},
            "date": None,
            "description": "",
            "private": False,
        },
        refs={},
    )
    source = CanonicalRecord(
        key="source:s",
        object_type="source",
        data={
            "title": "Source",
            "author": "",
            "pubinfo": "",
            "abbrev": "",
            "private": False,
            "reporef_list": [],
            "note_list": [],
            "media_list": [],
            "attribute_list": [],
            "tag_list": [],
        },
        refs={"reporef_list": [], "note_list": [], "media_list": []},
    )
    citation = CanonicalRecord(
        key="citation:c",
        object_type="citation",
        data={
            "page": "1",
            "confidence": 2,
            "date": None,
            "private": False,
            "note_list": [],
            "media_list": [],
            "attribute_list": [],
            "tag_list": [],
        },
        refs={
            "source_handle": ["source:s"],
            "note_list": [],
            "media_list": [],
        },
    )
    note = CanonicalRecord(
        key="note:n",
        object_type="note",
        data={
            "text": {"_class": "StyledText", "string": "Family note", "tags": []},
            "type": {"_class": "NoteType", "string": "General"},
            "format": 0,
            "private": False,
            "attribute_list": [],
        },
        refs={"tag_list": [], "note_list": [], "citation_list": []},
    )
    result = roundtrip_gedcomx(
        TreeSnapshot(
            records={
                record.key: record
                for record in (family, event, source, citation, note)
            }
        )
    )
    assert result.report.exact, result.report.losses
    imported = result.snapshot.records["family:empty"]
    assert imported.refs["citation_list"] == ["citation:c"]
    assert imported.refs["note_list"] == ["note:n"]
    assert imported.refs["event_ref_list"] == ["event:e"]

from __future__ import annotations

from collections import Counter
from pathlib import Path

from gramps_mcp.gedcom import parse_gedcom
from gramps_mcp.tree_model import (
    CanonicalRecord,
    IdentifierSet,
    TreeSnapshot,
    build_gramps_payload,
    canonical_date,
    canonical_name,
    canonical_place,
    from_gedcom,
    from_gramps_objects,
    reference_entries,
    resolve_references,
    validate_payload,
)


def load_snapshot() -> TreeSnapshot:
    return from_gedcom(
        parse_gedcom(Path("tests/fixtures/integration.ged").read_bytes())
    )


def test_from_gedcom_counts_and_types():
    snapshot = load_snapshot()
    counts = Counter(record.object_type for record in snapshot.records.values())
    assert counts["person"] == 5
    assert counts["family"] == 1
    assert counts["source"] == 2
    assert counts["event"] >= 5
    assert counts["citation"] == 3
    assert counts["place"] == 2  # Boston and Cambridge, deduplicated
    assert counts["note"] == 1


def test_person_mapping_names_gender_privacy_and_identifiers():
    text = "\n".join(
        [
            "0 HEAD",
            "1 GEDC",
            "2 VERS 5.5.1",
            "1 CHAR UTF-8",
            "0 @I1@ INDI",
            "1 NAME John /Smith/ Jr.",
            "2 GIVN John",
            "2 SURN Smith",
            "2 NSFX Jr.",
            "1 SEX M",
            "1 REFN REF-1",
            "1 RIN RIN-1",
            "1 _UID UID-1",
            "1 RESN privacy",
            "1 BIRT",
            "2 DATE 1 JAN 1900",
            "2 PLAC Boston",
            "0 TRLR",
        ]
    )
    snapshot = from_gedcom(parse_gedcom(text.encode()))
    person = snapshot.records["person:I1"]
    assert person.data["primary_name"]["first_name"] == "John"
    assert person.data["primary_name"]["surname_list"][0]["surname"] == "Smith"
    assert person.data["primary_name"]["suffix"] == "Jr."
    assert person.data["gender"] == 1
    assert person.private is True
    assert person.identifiers.refn == ("REF-1",)
    assert person.identifiers.rin == ("RIN-1",)
    assert person.identifiers.uid == ("UID-1",)
    assert person.facts["birth"]["place"] == "Boston"


def test_family_links_are_references():
    snapshot = load_snapshot()
    family = snapshot.records["family:F1"]
    assert family.refs["father_handle"] == ["person:I1"]
    assert family.refs["mother_handle"] == ["person:I2"]
    assert family.refs["child_ref_list"] == ["person:I3", "person:I5"]
    assert family.data["type"]["string"] == "Married"
    person = snapshot.records["person:I1"]
    assert "family:F1" in person.refs["family_list"]
    child = snapshot.records["person:I3"]
    assert "family:F1" in child.refs["parent_family_list"]


def test_event_citations_and_place_deduplication():
    snapshot = load_snapshot()
    person = snapshot.records["person:I4"]
    assert len(person.refs["event_ref_list"]) == 3
    birth_key = person.refs["event_ref_list"][0]
    birth = snapshot.records[birth_key]
    assert birth.data["type"]["string"] == "Birth"
    assert birth.data["date"]["dateval"][:3] == [1, 1, 1900]
    assert birth.refs["place"] == ["place:f628c68e4995"] or birth.refs["place"]
    citation_key = birth.refs["citation_list"][0]
    citation = snapshot.records[citation_key]
    assert citation.refs["source_handle"] == ["source:S1"]
    assert citation.data["page"] == "1"
    assert citation.data["confidence"] == 2
    places = [r for r in snapshot.records.values() if r.object_type == "place"]
    assert len({place.data["title"] for place in places}) == 2


def test_private_nested_event_and_unknown_tag_preservation():
    text = "\n".join(
        [
            "0 HEAD",
            "1 GEDC",
            "2 VERS 5.5.1",
            "1 CHAR UTF-8",
            "0 @I1@ INDI",
            "1 NAME Jane /Doe/",
            "1 _CUSTOM some custom value",
            "1 EVEN",
            "2 TYPE Custom Event",
            "2 _PRIV Y",
            "0 TRLR",
        ]
    )
    snapshot = from_gedcom(parse_gedcom(text.encode()))
    person = snapshot.records["person:I1"]
    attrs = person.data["attribute_list"]
    assert any(
        attr["type"] == "GEDCOM:_CUSTOM" and attr["value"] == "some custom value"
        for attr in attrs
    )
    event_key = person.refs["event_ref_list"][0]
    event = snapshot.records[event_key]
    assert event.private is True
    assert event.data["type"]["string"] == "Custom Event"
    assert any("unknown person tag" in issue.message for issue in snapshot.issues)


def test_media_is_metadata_only():
    text = "\n".join(
        [
            "0 HEAD",
            "1 GEDC",
            "2 VERS 5.5.1",
            "1 CHAR UTF-8",
            "0 @O1@ OBJE",
            "1 FILE photo.jpg",
            "1 FORM jpg",
            "1 TITL A portrait",
            "0 TRLR",
        ]
    )
    snapshot = from_gedcom(parse_gedcom(text.encode()))
    media = snapshot.records["media:O1"]
    assert media.data["path"] == "photo.jpg"
    assert media.data["mime"] == "image/jpeg"
    assert media.data["desc"] == "A portrait"
    assert "not imported" in media.warnings[0]


def test_gramps_round_trip_for_every_type():
    objects = {
        "person": [
            {
                "_class": "Person",
                "handle": "p1",
                "gramps_id": "I1",
                "gender": 1,
                "primary_name": {
                    "_class": "Name",
                    "first_name": "Ada",
                    "surname_list": [{"_class": "Surname", "surname": "Lovelace"}],
                },
                "alternate_names": [],
                "event_ref_list": [
                    {"_class": "EventRef", "ref": "e1", "role": "Primary"}
                ],
                "family_list": ["f1"],
                "parent_family_list": [],
                "note_list": ["n1"],
                "citation_list": ["c1"],
                "media_list": [],
                "tag_list": ["t1"],
                "private": False,
                "unknown_server_field": "do not write me",
            }
        ],
        "family": [
            {
                "_class": "Family",
                "handle": "f1",
                "gramps_id": "F1",
                "type": {"_class": "FamilyType", "string": "Married"},
                "father_handle": "p1",
                "mother_handle": None,
                "child_ref_list": [],
                "event_ref_list": [],
                "note_list": [],
                "citation_list": [],
                "media_list": [],
                "private": False,
            }
        ],
        "event": [
            {
                "_class": "Event",
                "handle": "e1",
                "gramps_id": "E1",
                "type": {"_class": "EventType", "string": "Birth"},
                "date": {
                    "_class": "Date",
                    "dateval": [1, 1, 1900, False],
                    "modifier": 0,
                    "quality": 0,
                    "calendar": 0,
                },
                "place": "pl1",
                "description": "Birth",
                "citation_list": ["c1"],
                "note_list": [],
                "media_list": [],
                "private": False,
            }
        ],
        "place": [
            {
                "_class": "Place",
                "handle": "pl1",
                "gramps_id": "P1",
                "name": {"_class": "PlaceName", "value": "Boston"},
                "place_type": {"_class": "PlaceType", "string": "City"},
                "lat": "42.3",
                "long": "-71.0",
                "citation_list": [],
                "note_list": [],
                "media_list": [],
                "private": False,
            }
        ],
        "source": [
            {
                "_class": "Source",
                "handle": "s1",
                "gramps_id": "S1",
                "title": "Parish Register",
                "author": "A. Author",
                "reporef_list": [
                    {"_class": "RepoRef", "ref": "r1", "call_number": "12"}
                ],
                "note_list": [],
                "media_list": [],
                "private": False,
            }
        ],
        "citation": [
            {
                "_class": "Citation",
                "handle": "c1",
                "gramps_id": "C1",
                "source_handle": "s1",
                "page": "12",
                "confidence": 3,
                "note_list": [],
                "media_list": [],
                "private": False,
            }
        ],
        "note": [
            {
                "_class": "Note",
                "handle": "n1",
                "gramps_id": "N1",
                "text": {"_class": "StyledText", "string": "A note", "tags": []},
                "type": {"_class": "NoteType", "string": "General"},
                "format": 0,
                "private": False,
            }
        ],
        "media": [
            {
                "_class": "Media",
                "handle": "m1",
                "gramps_id": "M1",
                "desc": "Portrait",
                "path": "portrait.jpg",
                "mime": "image/jpeg",
                "checksum": "abc",
                "citation_list": [],
                "note_list": [],
                "private": False,
            }
        ],
        "repository": [
            {
                "_class": "Repository",
                "handle": "r1",
                "gramps_id": "R1",
                "name": "Archive",
                "type": {"_class": "RepositoryType", "string": "Archive"},
                "urls": [],
                "note_list": [],
                "private": False,
            }
        ],
    }
    snapshot = from_gramps_objects(objects)
    assert set(snapshot.records) == {
        "person:p1",
        "family:f1",
        "event:e1",
        "place:pl1",
        "source:s1",
        "citation:c1",
        "note:n1",
        "media:m1",
        "repository:r1",
    }
    handle_map = {
        "person:p1": "p1",
        "family:f1": "f1",
        "event:e1": "e1",
        "place:pl1": "pl1",
        "source:s1": "s1",
        "citation:c1": "c1",
        "note:n1": "n1",
        "media:m1": "m1",
        "repository:r1": "r1",
    }
    for key, record in snapshot.records.items():
        payload = build_gramps_payload(
            record, handle_map=handle_map, preserve_ids=True
        )
        assert "unknown_server_field" not in payload
        assert payload["handle"] == record.handle
        assert payload["gramps_id"] == record.gramps_id
        validate_payload(record.object_type, payload)
    person_payload = build_gramps_payload(
        snapshot.records["person:p1"], handle_map=handle_map
    )
    assert person_payload["event_ref_list"][0]["ref"] == "e1"
    assert person_payload["family_list"] == ["f1"]
    assert person_payload["note_list"] == ["n1"]
    assert person_payload["tag_list"] == ["t1"]
    event_payload = build_gramps_payload(
        snapshot.records["event:e1"], handle_map=handle_map
    )
    assert event_payload["place"] == "pl1"
    assert event_payload["citation_list"] == ["c1"]
    citation_payload = build_gramps_payload(
        snapshot.records["citation:c1"], handle_map=handle_map
    )
    assert citation_payload["source_handle"] == "s1"


def test_resolve_references_through_match_and_handle_maps():
    snapshot = TreeSnapshot(
        records={
            "person:I1": CanonicalRecord(
                key="person:I1",
                object_type="person",
                refs={"event_ref_list": ["event:E1"]},
            ),
            "event:E1": CanonicalRecord(
                key="event:E1",
                object_type="event",
                refs={"place": ["place:P1"]},
            ),
            "place:P1": CanonicalRecord(key="place:P1", object_type="place"),
        }
    )
    resolved = resolve_references(
        snapshot,
        match_map={"event:E1": "event:current"},
        handle_map={"event:current": "ehandle", "place:P1": "phandle"},
    )
    assert resolved.records["person:I1"].refs["event_ref_list"] == ["ehandle"]
    assert resolved.records["event:E1"].refs["place"] == ["phandle"]


def test_canonical_helpers():
    assert canonical_date("1 JAN 1900")["dateval"] == [1, 1, 1900, False]
    name = canonical_name("John /Smith/")
    assert name["first_name"] == "John"
    assert name["surname_list"][0]["surname"] == "Smith"
    place = canonical_place("Boston")
    assert place["name"]["value"] == "Boston"
    assert IdentifierSet(gramps_id="I1").gramps_id == "I1"

def test_build_update_payload_is_flat_and_merges_references():
    from gramps_mcp.tree_model import build_update_payload

    current = CanonicalRecord(
        key="person:h1",
        object_type="person",
        handle="h1",
        data={
            "primary_name": {
                "_class": "Name",
                "first_name": "Old",
                "surname_list": [],
            },
            "gender": 1,
            "private": False,
        },
        refs={"note_list": ["note:n1"]},
    )
    incoming = CanonicalRecord(
        key="person:I1",
        object_type="person",
        data={
            "primary_name": {
                "_class": "Name",
                "first_name": "New",
                "surname_list": [],
            },
            "gender": 1,
            "private": False,
        },
        refs={"note_list": ["note:n2"]},
    )
    payload = build_update_payload(
        current,
        incoming,
        {"primary_name": {"resolution": "incoming"}},
    )
    assert payload["_class"] == "Person"
    assert payload["primary_name"]["first_name"] == "New"
    assert payload["note_list"] == ["note:n1", "note:n2"]


def test_gramps_export_tags_do_not_become_unknown_attributes():
    data = b"""0 HEAD
1 GEDC
2 VERS 5.5.1
1 CHAR UTF-8
0 @I0001@ INDI
1 NAME John /Smith/
2 TYPE birth
2 GIVN John
2 SURN Smith
1 SEX M
1 EVEN
2 TYPE SecretPrivateEvent
1 CHAN
2 DATE 23 DEC 2026
0 @S0001@ SOUR
1 TITL Register
1 CHAN
2 DATE 23 DEC 2026
0 TRLR
"""
    snapshot = from_gedcom(parse_gedcom(data))
    person = snapshot.records["person:I0001"]
    assert person.data["attribute_list"] == []
    assert person.data["primary_name"]["type"] == "Birth Name"
    assert person.data["gender"] == 1
    assert snapshot.records["source:S0001"].data.get("attribute_list", []) == []
    event = next(
        record
        for record in snapshot.records.values()
        if record.object_type == "event"
    )
    assert event.data["type"]["string"] == "SecretPrivateEvent"
    assert event.data["description"] == ""
    assert not any("CHAN" in issue.message for issue in snapshot.issues)
    assert not any("NAME" in issue.message for issue in snapshot.issues)


def test_payload_types_are_plain_strings_for_gramps_web():
    # Gramps Web silently stores the default type (Birth for events) when a
    # type is sent as {"_class": "EventType", "string": ...}.
    snapshot = load_snapshot()
    for record in snapshot.records.values():
        payload = build_gramps_payload(record, handle_map={})
        for field_name in ("type", "place_type"):
            if field_name in payload:
                assert isinstance(payload[field_name], str), (
                    record.key,
                    payload[field_name],
                )
        name = payload.get("primary_name")
        if isinstance(name, dict) and "type" in name:
            assert isinstance(name["type"], str)
    death = next(
        record
        for record in snapshot.records.values()
        if record.object_type == "event"
        and record.data["type"]["string"] == "Death"
    )
    assert build_gramps_payload(death, handle_map={})["type"] == "Death"


def test_pointer_target_type_is_validated():
    text = "\n".join(
        [
            "0 HEAD",
            "1 GEDC",
            "2 VERS 5.5.1",
            "1 CHAR UTF-8",
            "0 @S1@ SOUR",
            "1 TITL A source",
            "0 @I1@ INDI",
            "1 NAME Wrong /Pointers/",
            "1 FAMS @S1@",
            "1 NOTE @S1@",
            "1 ASSO @S1@",
            "0 @F1@ FAM",
            "1 HUSB @S1@",
            "0 TRLR",
        ]
    )
    snapshot = from_gedcom(parse_gedcom(text.encode()))
    person = snapshot.records["person:I1"]
    assert person.refs["family_list"] == []
    assert person.refs["note_list"] == []
    assert person.refs["person_ref_list"] == []
    family = snapshot.records["family:F1"]
    assert family.refs["father_handle"] == []
    messages = " ".join(issue.message for issue in snapshot.issues)
    assert "expected family" in messages
    assert "expected note" in messages
    assert "expected person" in messages


def test_event_address_contact_religion_and_lds_tags_are_mapped():
    text = "\n".join(
        [
            "0 HEAD",
            "1 GEDC",
            "2 VERS 5.5.1",
            "1 CHAR UTF-8",
            "0 @I1@ INDI",
            "1 BIRT",
            "2 ADDR 123 Main St",
            "3 CITY Boston",
            "2 PHON 555-1234",
            "2 EMAIL person@example.com",
            "2 WWW https://example.com",
            "2 RELI Protestant",
            "2 TEMP Temple",
            "2 STAT Status",
            "0 TRLR",
        ]
    )
    snapshot = from_gedcom(parse_gedcom(text.encode()))
    person = snapshot.records["person:I1"]
    event = snapshot.records[person.refs["event_ref_list"][0]]
    attributes = {
        (item.get("type"), item.get("value"))
        for item in event.data["attribute_list"]
    }
    assert ("Address", "123 Main St, Boston") in attributes
    assert ("Phone", "555-1234") in attributes
    assert ("E-mail", "person@example.com") in attributes
    assert ("Web", "https://example.com") in attributes
    assert ("Religion", "Protestant") in attributes
    assert ("Temple", "Temple") in attributes
    assert ("Status", "Status") in attributes


def test_file_form_and_title_are_read_under_file():
    text = "\n".join(
        [
            "0 HEAD",
            "1 GEDC",
            "2 VERS 5.5.1",
            "1 CHAR UTF-8",
            "0 @O1@ OBJE",
            "1 FILE photo.jpg",
            "2 FORM jpg",
            "2 TITL Portrait",
            "0 TRLR",
        ]
    )
    snapshot = from_gedcom(parse_gedcom(text.encode()))
    media = snapshot.records["media:O1"]
    assert media.data["path"] == "photo.jpg"
    assert media.data["mime"] == "image/jpeg"
    assert media.data["desc"] == "Portrait"


def test_lds_place_is_a_reference_and_payload_handle():
    text = "\n".join(
        [
            "0 HEAD",
            "1 GEDC",
            "2 VERS 5.5.1",
            "1 CHAR UTF-8",
            "0 @I1@ INDI",
            "1 BAPL",
            "2 PLAC Salt Lake City",
            "0 TRLR",
        ]
    )
    snapshot = from_gedcom(parse_gedcom(text.encode()))
    person = snapshot.records["person:I1"]
    place_key = person.refs["lds_place_list"][0]
    assert place_key.startswith("place:")
    payload = build_gramps_payload(
        person,
        handle_map={"person:I1": "p1", place_key: "place-handle"},
    )
    assert payload["lds_ord_list"][0]["place"] == "place-handle"


def test_gramps_identifier_attributes_are_extracted():
    snapshot = from_gramps_objects(
        {
            "person": [
                {
                    "_class": "Person",
                    "handle": "p1",
                    "gramps_id": "I1",
                    "primary_name": {"first_name": "Test"},
                    "attribute_list": [
                        {
                            "_class": "Attribute",
                            "type": "REFN",
                            "value": "R1",
                        },
                        {
                            "_class": "Attribute",
                            "type": {"_class": "AttributeType", "string": "_UID"},
                            "value": "U1",
                        },
                    ],
                }
            ]
        }
    )
    identifiers = snapshot.records["person:p1"].identifiers
    assert identifiers.refn == ("R1",)
    assert identifiers.uid == ("U1",)


def test_ref_meta_keeps_metadata_attached_to_reordered_targets():
    record = CanonicalRecord(
        key="source:s1",
        object_type="source",
        refs={"reporef_list": ["repository:r1", "repository:r2"]},
        data={
            "reporef_list": [
                {"_class": "RepoRef", "call_number": "A"},
                {"_class": "RepoRef", "call_number": "B"},
            ]
        },
    )
    assert reference_entries(record, "reporef_list") == [
        ("repository:r1", {"_class": "RepoRef", "call_number": "A"}),
        ("repository:r2", {"_class": "RepoRef", "call_number": "B"}),
    ]
    record.refs["reporef_list"] = ["repository:r2", "repository:r1"]
    payload = build_gramps_payload(
        record,
        handle_map={
            "source:s1": "s1",
            "repository:r1": "repo1",
            "repository:r2": "repo2",
        },
    )
    assert payload["reporef_list"] == [
        {"_class": "RepoRef", "call_number": "B", "ref": "repo2"},
        {"_class": "RepoRef", "call_number": "A", "ref": "repo1"},
    ]


def test_resolve_references_keeps_metadata_aligned():
    from gramps_mcp.tree_model import resolve_references

    snapshot = TreeSnapshot(
        records={
            "person:p1": CanonicalRecord(
                key="person:p1",
                object_type="person",
                refs={"event_ref_list": ["event:missing", "event:E1"]},
                data={
                    "event_ref_list": [
                        {"_class": "EventRef", "role": "Witness"},
                        {"_class": "EventRef", "role": "Primary"},
                    ]
                },
            )
        }
    )
    resolved = resolve_references(
        snapshot, handle_map={"event:E1": "e1"}
    )
    record = resolved.records["person:p1"]
    assert record.refs["event_ref_list"] == ["e1"]
    assert record.data["event_ref_list"] == [
        {"_class": "EventRef", "role": "Primary"}
    ]
    payload = build_gramps_payload(record, handle_map={"person:p1": "p1"})
    assert payload["event_ref_list"] == [
        {"_class": "EventRef", "role": "Primary", "ref": "e1"}
    ]

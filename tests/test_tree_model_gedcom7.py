from __future__ import annotations

import json
from pathlib import Path

from gramps_mcp.gedcom import parse_gedcom
from gramps_mcp.tree_model import build_gramps_payload, from_gedcom, type_string

FIXTURES = Path("tests/fixtures/gedcom7/files")
GOLDEN = Path("tests/fixtures/gedcom7/golden")


def _snapshot():
    return from_gedcom(parse_gedcom((FIXTURES / "core.ged").read_bytes()))


def test_uid_and_typed_exid_are_mapped_to_identifiers():
    snapshot = _snapshot()
    person = snapshot.records["person:I1"]
    assert person.identifiers.uid == (
        "123e4567-e89b-12d3-a456-426614174000",
    )
    assert person.identifiers.exid == ("EXID-1",)
    assert person.identifiers.exid_types == ("https://example.invalid/id",)
    source = snapshot.records["source:S1"]
    assert source.identifiers.exid == ("SRC-1",)
    assert source.identifiers.exid_types == ("local",)


def test_snote_records_and_pointers_map_to_notes():
    snapshot = _snapshot()
    note = snapshot.records["note:N1"]
    assert note.data["text"]["string"] == "Shared synthetic note"
    person = snapshot.records["person:I1"]
    assert person.refs["note_list"] == ["note:N1"]
    attributes = {
        (attribute["type"], attribute["value"])
        for attribute in note.data["attribute_list"]
    }
    assert ("GEDCOM:MIME", "text/plain") in attributes
    assert ("GEDCOM:LANG", "en") in attributes
    assert any(
        attribute_type == "GEDCOM:TRAN"
        and "Note partagee" in value
        and "LANG=fr" in value
        for attribute_type, value in attributes
    )


def test_asso_role_maps_to_person_reference_metadata():
    snapshot = _snapshot()
    person = snapshot.records["person:I1"]
    assert person.refs["person_ref_list"] == ["person:I2"]
    metadata = person.ref_meta["person_ref_list"]["person:I2"]
    assert metadata["rel"] == "GODP"


def test_name_tran_is_preserved_with_language():
    snapshot = _snapshot()
    person = snapshot.records["person:I1"]
    attributes = {
        (attribute["type"], attribute["value"])
        for attribute in person.data["attribute_list"]
    }
    assert any(
        attribute_type == "GEDCOM:TRAN"
        and "Johannes /Schmidt/" in value
        and "LANG=de" in value
        for attribute_type, value in attributes
    )


def test_date_phrase_and_time_are_preserved():
    snapshot = _snapshot()
    event = snapshot.by_type("event")[0]
    assert event.data["date"]["dateval"][:3] == [1, 1, 1900]
    assert event.data["date"]["text"] == "New Year's Day"
    assert any("PHRASE" in issue.message for issue in snapshot.issues) is False
    # TIME is only warned about when present; this fixture's TIME is on a
    # separate event in the date tests.


def test_no_negative_assertion_is_preserved_as_structure():
    snapshot = _snapshot()
    person = snapshot.records["person:I1"]
    attributes = {
        (attribute["type"], attribute["value"])
        for attribute in person.data["attribute_list"]
    }
    assert ("GEDCOM:NO", "MARR; DATE=1 JAN 1920") in attributes
    assert any("NO" in issue.message for issue in snapshot.issues)


def test_media_form_mime_crop_and_translation():
    snapshot = _snapshot()
    media = snapshot.records["media:O1"]
    assert media.data["path"] == "photos/seven.jpg"
    assert media.data["mime"] == "image/jpeg"
    assert media.data["desc"] == "A translated title"
    attributes = {
        (attribute["type"], attribute["value"])
        for attribute in media.data["attribute_list"]
    }
    assert ("GEDCOM:CROP", "X=1; Y=2; W=3; H=4") in attributes
    assert any(
        attribute_type == "GEDCOM:TRAN" and "photo.jpg" in value
        for attribute_type, value in attributes
    )
    assert any("CROP" in issue.message for issue in snapshot.issues)


def test_void_child_does_not_create_family_link():
    snapshot = _snapshot()
    family = snapshot.records["family:F1"]
    assert family.refs["child_ref_list"] == []
    assert not any(
        "VOID" in issue.message and "Undefined" in issue.message
        for issue in snapshot.issues
    )


def test_extension_tags_are_preserved_with_warnings():
    snapshot = from_gedcom(
        parse_gedcom((FIXTURES / "extensions.ged").read_bytes())
    )
    person = snapshot.records["person:I1"]
    attributes = {
        (attribute["type"], attribute["value"])
        for attribute in person.data["attribute_list"]
    }
    assert ("GEDCOM:_FOO", "bar") in attributes
    assert any("_FOO" in issue.message for issue in snapshot.issues)


def _attributes(record):
    return sorted(
        [type_string(attribute.get("type")), str(attribute.get("value") or "")]
        for attribute in record.data.get("attribute_list") or []
    )


def _event_projection(snapshot, key):
    event = snapshot.records[key]
    return {
        "type": type_string(event.data.get("type")),
        "date": event.data.get("date"),
        "sort_date": event.facts.get("sort_date"),
        "place": event.facts.get("place"),
        "identifiers": event.identifiers.to_dict(),
        "attributes": _attributes(event),
    }


def _promoted_projection(snapshot):
    person = snapshot.records["person:I1"]
    family = snapshot.records["family:F1"]
    source = snapshot.records["source:S1"]
    boston = next(
        record
        for record in snapshot.by_type("place")
        if record.data.get("title") == "Boston"
    )
    return {
        "person": {
            "change": person.change,
            "created": person.facts.get("created"),
            "identifiers": person.identifiers.to_dict(),
            "attributes": _attributes(person),
            "events": [
                _event_projection(snapshot, key)
                for key in person.refs["event_ref_list"]
            ],
        },
        "family": {
            "attributes": _attributes(family),
            "events": [
                _event_projection(snapshot, key)
                for key in family.refs["event_ref_list"]
            ],
        },
        "source": {
            "reporef_list": source.data["reporef_list"],
            "attributes": _attributes(source),
        },
        "place": {
            "alt_names": boston.data["alt_names"],
            "identifiers": boston.identifiers.to_dict(),
            "attributes": _attributes(boston),
        },
    }


def test_promoted_gedcom7_structures_match_golden():
    snapshot = from_gedcom(
        parse_gedcom((FIXTURES / "promoted.ged").read_bytes())
    )
    projection = _promoted_projection(snapshot)
    expected = json.loads(
        (GOLDEN / "promoted.json").read_text(encoding="utf-8")
    )
    assert projection == expected
    # Promoted structures must not fall back to the old whole-structure
    # warning-only preservation.  Their children are still preserved (and
    # reported) where Gramps has no first-class field.
    messages = [issue.message for issue in snapshot.issues]
    assert not any("unknown person tag NCHI" in message for message in messages)
    assert not any("unknown family tag NCHI" in message for message in messages)
    assert not any("SDATE" in message for message in messages)
    assert not any("CREA is not an exact" in message for message in messages)
    assert not any(
        "preserved as GEDCOM:CHAN" in message for message in messages
    )
    assert not any("Unknown MEDI" in message for message in messages)
    assert not any("EXID" in message for message in messages)
    assert not any("LANG" in message for message in messages)
    # Children that have no first-class Gramps target remain visible.
    assert any("person NCHI child TYPE" in message for message in messages)
    assert any("family NCHI child DATE" in message for message in messages)
    assert any("CHAN metadata child NOTE" in message for message in messages)
    assert any("CALN MEDI child PHRASE" in message for message in messages)
    assert any("Additional CALN" in message for message in messages)


def test_sdate_phrase_and_time_survive_apply_payload():
    snapshot = from_gedcom(
        parse_gedcom((FIXTURES / "promoted.ged").read_bytes())
    )
    event = snapshot.records["event:person:I1:birt:1"]
    payload = build_gramps_payload(event)
    attributes = {
        (type_string(attribute.get("type")), attribute.get("value"))
        for attribute in payload.get("attribute_list") or []
    }
    assert (
        "Sort Date",
        "2 JAN 1900; PHRASE=alternate sort; TIME=12:30:00",
    ) in attributes


def test_repeated_place_merges_translations_and_identifiers():
    snapshot = from_gedcom(
        parse_gedcom((FIXTURES / "promoted.ged").read_bytes())
    )
    place = next(
        record
        for record in snapshot.by_type("place")
        if record.data.get("title") == "Boston"
    )
    assert place.data["alt_names"] == [
        {"_class": "PlaceName", "value": "Boston-FR", "lang": "fr"},
        {"_class": "PlaceName", "value": "Boston-ES", "lang": "es"},
    ]
    assert place.identifiers.uid == ("PLACE-UID-1", "PLACE-UID-2")


def test_caln_media_type_is_normalized_and_extra_caln_preserved():
    snapshot = from_gedcom(
        parse_gedcom((FIXTURES / "promoted.ged").read_bytes())
    )
    source = snapshot.records["source:S1"]
    assert source.data["reporef_list"][0]["media_type"] == "Book"
    attributes = {
        (type_string(attribute.get("type")), attribute.get("value"))
        for attribute in source.data["attribute_list"]
    }
    assert ("GEDCOM:PHRASE", "Synthetic media phrase") in attributes
    assert any(
        attribute_type == "GEDCOM:CALN" and "SECOND-456" in value
        for attribute_type, value in attributes
    )


def test_exact_chan_preserves_note_children():
    snapshot = from_gedcom(
        parse_gedcom((FIXTURES / "promoted.ged").read_bytes())
    )
    person = snapshot.records["person:I1"]
    attributes = {
        (type_string(attribute.get("type")), attribute.get("value"))
        for attribute in person.data["attribute_list"]
    }
    assert ("GEDCOM:NOTE", "Synthetic change note") in attributes
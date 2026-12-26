from __future__ import annotations

import json
from pathlib import Path

import pytest

from gramps_mcp.gedcom import GedcomError, parse_gedcom
from gramps_mcp.tree_model import build_gramps_payload, from_gedcom, type_string

FIXTURES = Path("tests/fixtures/gedcom7/files")
GOLDEN = Path("tests/fixtures/gedcom7/golden")


def _attributes(record):
    return {
        (type_string(attribute.get("type")), str(attribute.get("value") or ""))
        for attribute in record.data.get("attribute_list") or []
    }


def _promoted_snapshot():
    return from_gedcom(parse_gedcom((FIXTURES / "promoted.ged").read_bytes()))


def test_gedcom7_core_is_accepted_with_version_metadata():
    document = parse_gedcom((FIXTURES / "core.ged").read_bytes())
    assert document.version == "7.0"
    assert (document.version_major, document.version_minor) == (7, 0)
    assert document.encoding == "UTF-8"
    assert document.extension_tags == {
        "_CUSTOM": "https://example.invalid/schema/custom"
    }
    assert any("bounded support" in warning.message for warning in document.warnings)


def test_other_7x_versions_are_parsed_as_70_with_warning():
    text = "\n".join(
        [
            "0 HEAD",
            "1 GEDC",
            "2 VERS 7.1",
            "0 TRLR",
        ]
    )
    document = parse_gedcom(text.encode())
    assert (document.version_major, document.version_minor) == (7, 1)
    assert any("untested" in warning.message for warning in document.warnings)


def test_gedcom7_requires_utf8_without_ansel_or_utf16_fallback():
    with pytest.raises(GedcomError, match="must be UTF-8"):
        parse_gedcom((FIXTURES / "invalid_utf8.ged").read_bytes())
    with pytest.raises(GedcomError, match="must be UTF-8"):
        parse_gedcom((FIXTURES / "utf16.ged").read_bytes())


def test_gedcom7_conc_is_not_merged_and_char_form_warn():
    document = parse_gedcom((FIXTURES / "conc_char.ged").read_bytes())
    note = document.records_by_tag("NOTE")[0]
    assert note.value == "first"
    assert [child.tag for child in note.children] == ["CONC"]
    assert note.children[0].value == "second"
    messages = [warning.message for warning in document.warnings]
    assert any("CONC" in message for message in messages)
    assert any("CHAR" in message for message in messages)
    assert any("GEDC.FORM" in message for message in messages)


def test_gedcom7_void_pointer_is_not_undefined_or_inline():
    document = parse_gedcom((FIXTURES / "core.ged").read_bytes())
    assert not any(
        "VOID" in warning.message and "undefined" in warning.message
        for warning in document.warnings
    )


def test_gedcom7_bce_french_r_and_dual_year_dates():
    text = "\n".join(
        [
            "0 HEAD",
            "1 GEDC",
            "2 VERS 7.0",
            "0 @I1@ INDI",
            "1 BIRT",
            "2 DATE 12 MAY 44 BCE",
            "1 DEAT",
            "2 DATE @#DFRENCH_R@ 1 VENDEMIAIRE 1",
            "1 EVEN",
            "2 DATE 10 FEB 1731/32",
            "0 TRLR",
        ]
    )
    document = parse_gedcom(text.encode())
    from gramps_mcp.gedcom import parse_date

    assert parse_date("12 MAY 44 BCE").bc is True
    assert parse_date("@#DFRENCH_R@ 1 VENDEMIAIRE 1").calendar == "french"
    assert parse_date("10 FEB 1731/32").dual_year == 1732
    assert document.records_by_tag("INDI")[0].child("BIRT") is not None


def test_gedcom7_unknown_structures_are_warned_and_preserved():
    document = parse_gedcom((FIXTURES / "extensions.ged").read_bytes())
    assert document.extension_tags["_FOO"] == "https://example.invalid/foo"
    person = document.records_by_tag("INDI")[0]
    assert person.child("_FOO") is not None
    assert person.child("_FOO").value == "bar"


# ---------------------------------------------------------------------------
# Promoted GEDCOM 7 mappings (WS9a)


def test_promoted_nchi_preserves_value_type_and_children():
    snapshot = _promoted_snapshot()
    person_attributes = _attributes(snapshot.records["person:I1"])
    assert ("Number of Children", "2") in person_attributes
    assert ("GEDCOM:TYPE", "exact") in person_attributes

    family_attributes = _attributes(snapshot.records["family:F1"])
    assert ("Number of Children", "2") in family_attributes
    assert ("GEDCOM:TYPE", "exact") in family_attributes
    assert ("GEDCOM:DATE", "1 JAN 1921") in family_attributes

    messages = [issue.message for issue in snapshot.issues]
    assert not any("unknown person tag NCHI" in message for message in messages)
    assert not any("unknown family tag NCHI" in message for message in messages)
    assert any("person NCHI child TYPE" in message for message in messages)
    assert any("family NCHI child DATE" in message for message in messages)


def test_promoted_sdate_preserves_phrase_and_time_in_facts_and_apply_payload():
    snapshot = _promoted_snapshot()
    event = snapshot.records["event:person:I1:birt:1"]
    sort_date = event.facts["sort_date"]
    assert sort_date["dateval"][:3] == [2, 1, 1900]
    assert sort_date["text"] == "alternate sort 12:30:00"

    payload = build_gramps_payload(event)
    attributes = {
        (type_string(attribute.get("type")), attribute.get("value"))
        for attribute in payload.get("attribute_list") or []
    }
    assert (
        "Sort Date",
        "2 JAN 1900; PHRASE=alternate sort; TIME=12:30:00",
    ) in attributes
    assert not any("SDATE" in issue.message for issue in snapshot.issues)


def test_promoted_caln_normalizes_media_and_preserves_phrase_and_extra_caln():
    snapshot = _promoted_snapshot()
    source = snapshot.records["source:S1"]
    assert source.data["reporef_list"][0]["media_type"] == "Book"

    attributes = _attributes(source)
    assert ("GEDCOM:PHRASE", "Synthetic media phrase") in attributes
    assert any(
        attribute_type == "GEDCOM:CALN"
        and "SECOND-456" in value
        and "MEDI=ELECTRONIC" in value
        and "PHRASE=Online database" in value
        for attribute_type, value in attributes
    )
    messages = [issue.message for issue in snapshot.issues]
    assert not any("Unknown MEDI" in message for message in messages)
    assert any("CALN MEDI child PHRASE" in message for message in messages)
    assert any("Additional CALN" in message for message in messages)


def test_promoted_chan_preserves_note_and_exact_timestamp():
    snapshot = _promoted_snapshot()
    person = snapshot.records["person:I1"]
    assert person.change == 1609646706
    assert person.facts["created"] == 1577934245
    assert ("GEDCOM:NOTE", "Synthetic change note") in _attributes(person)

    messages = [issue.message for issue in snapshot.issues]
    assert not any("preserved as GEDCOM:CHAN" in message for message in messages)
    assert any("CHAN metadata child NOTE" in message for message in messages)


def test_promoted_repeated_place_merges_translations_and_identifiers():
    snapshot = _promoted_snapshot()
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


def test_promoted_golden_matches_direct_record_projection():
    snapshot = _promoted_snapshot()
    golden = json.loads((GOLDEN / "promoted.json").read_text(encoding="utf-8"))
    person = snapshot.records["person:I1"]
    family = snapshot.records["family:F1"]
    source = snapshot.records["source:S1"]
    place = next(
        record
        for record in snapshot.by_type("place")
        if record.data.get("title") == "Boston"
    )

    assert golden["person"]["change"] == person.change
    assert golden["person"]["created"] == person.facts["created"]
    assert golden["person"]["identifiers"] == person.identifiers.to_dict()
    assert golden["person"]["attributes"] == [
        list(item) for item in sorted(_attributes(person))
    ]
    assert golden["family"]["attributes"] == [
        list(item) for item in sorted(_attributes(family))
    ]
    assert golden["source"]["reporef_list"] == source.data["reporef_list"]
    assert golden["place"]["alt_names"] == place.data["alt_names"]
    assert golden["place"]["identifiers"] == place.identifiers.to_dict()

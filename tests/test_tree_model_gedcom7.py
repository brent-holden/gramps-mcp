from __future__ import annotations

from pathlib import Path

from gramps_mcp.gedcom import parse_gedcom
from gramps_mcp.tree_model import from_gedcom

FIXTURES = Path("tests/fixtures/gedcom7/files")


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
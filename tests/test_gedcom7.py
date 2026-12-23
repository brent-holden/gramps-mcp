from __future__ import annotations

from pathlib import Path

import pytest

from gramps_mcp.gedcom import GedcomError, parse_gedcom

FIXTURES = Path("tests/fixtures/gedcom7/files")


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
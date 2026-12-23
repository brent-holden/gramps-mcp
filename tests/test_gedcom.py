from __future__ import annotations

from pathlib import Path

import pytest

from gramps_mcp.gedcom import (
    GedcomError,
    child,
    children,
    decode_gedcom,
    iter_tag,
    parse_date,
    parse_gedcom,
    parse_lines,
    parse_name_value,
    parse_place_node,
    pointer,
)


def make_gedcom(*lines: str) -> bytes:
    return ("\n".join(lines) + "\n").encode("utf-8")


HEAD = ("0 HEAD", "1 GEDC", "2 VERS 5.5.1", "2 FORM LINEAGE-LINKED", "1 CHAR UTF-8")
TRLR = ("0 TRLR",)


def test_parse_lines_xref_hierarchy_and_helpers():
    text = "\n".join(
        [
            "0 HEAD",
            "1 GEDC",
            "2 VERS 5.5.1",
            "0 @I1@ INDI",
            "1 NAME John /Smith/",
            "1 BIRT",
            "2 DATE 1 JAN 1900",
            "0 TRLR",
        ]
    )
    lines = list(parse_lines(text))
    assert lines[3].xref == "I1"
    assert lines[3].tag == "INDI"
    assert lines[4].value == "John /Smith/"

    doc = parse_gedcom(make_gedcom(*HEAD, "0 @I1@ INDI", "1 NAME John /Smith/", "1 BIRT", "2 DATE 1 JAN 1900", *TRLR))
    person = doc.records_by_tag("INDI")[0]
    assert person.xref == "I1"
    assert child(person, "NAME") is not None
    assert child(person, "BIRT") is not None
    assert children(person, "NAME")[0].value == "John /Smith/"
    assert [node.tag for node in iter_tag(person, "DATE")] == ["DATE"]
    assert pointer("@I1@") == "I1"
    assert pointer("@#DGREGORIAN@") is None
    assert pointer("@@") is None


def test_conc_cont_and_at_escape():
    doc = parse_gedcom(
        make_gedcom(
            *HEAD,
            "0 @N1@ NOTE This is a long",
            "1 CONC  note with @@ signs",
            "1 CONT and a second line",
            *TRLR,
        )
    )
    note = doc.records_by_tag("NOTE")[0]
    assert note.value == "This is a long note with @ signs\nand a second line"
    assert note.children == []


def test_duplicate_xref_is_error():
    with pytest.raises(GedcomError, match="duplicate XREF"):
        parse_gedcom(
            make_gedcom(
                *HEAD,
                "0 @I1@ INDI",
                "0 @I1@ INDI",
                *TRLR,
            )
        )


def test_undefined_pointer_warns_but_parses():
    doc = parse_gedcom(
        make_gedcom(
            *HEAD,
            "0 @I1@ INDI",
            "1 FAMS @F9@",
            *TRLR,
        )
    )
    assert any("undefined XREF" in warning.message for warning in doc.warnings)


def test_missing_trailer_warns():
    doc = parse_gedcom(make_gedcom(*HEAD, "0 @I1@ INDI"))
    assert any("TRLR" in warning.message for warning in doc.warnings)


def test_gedcom_7_is_accepted_with_bounded_support():
    doc = parse_gedcom(
        make_gedcom(
            "0 HEAD",
            "1 GEDC",
            "2 VERS 7.0",
            "0 TRLR",
        )
    )
    assert doc.version == "7.0"
    assert (doc.version_major, doc.version_minor) == (7, 0)
    assert any("bounded support" in warning.message for warning in doc.warnings)


def test_gedcom_8_is_rejected():
    with pytest.raises(GedcomError, match="not supported"):
        parse_gedcom(
            make_gedcom(
                "0 HEAD",
                "1 GEDC",
                "2 VERS 8.0",
                "0 TRLR",
            )
        )


def test_55_warns():
    doc = parse_gedcom(
        make_gedcom("0 HEAD", "1 GEDC", "2 VERS 5.5", "0 TRLR")
    )
    assert any("5.5" in warning.message for warning in doc.warnings)


def test_utf16_bom_decoding():
    text = "\n".join([*HEAD, "0 @I1@ INDI", "1 NAME Zoë /Unicode/", *TRLR])
    data = b"\xff\xfe" + text.encode("utf-16-le")
    decoded, encoding = decode_gedcom(data)
    assert encoding == "UTF-16"
    assert "Zoë" in decoded
    doc = parse_gedcom(data)
    assert doc.records_by_tag("INDI")[0].child("NAME").value == "Zoë /Unicode/"


def test_utf8_bom_decoding():
    data = b"\xef\xbb\xbf" + make_gedcom(*HEAD, *TRLR)
    _, encoding = decode_gedcom(data)
    assert encoding == "UTF-8"
    assert parse_gedcom(data).trailer is True


def test_ansel_combining_marks_are_reordered_and_composed():
    # ANSEL acute accent (0xE2) precedes the base letter.
    data = (
        b"0 HEAD\n1 GEDC\n2 VERS 5.5.1\n1 CHAR ANSEL\n"
        b"0 @I1@ INDI\n1 NAME Jos\xe2e /Pe\xf1a/\n0 TRLR\n"
    )
    text, encoding = decode_gedcom(data)
    assert encoding == "ANSEL"
    assert "José" in text
    # 0xF1 is ogonek; with NFC it may remain base + mark, but the mark must
    # follow the base letter rather than precede it.
    assert "Pe" in text
    assert "a\u0328" in text or "ą" in text


def test_ansel_one_byte_characters():
    data = (
        b"0 HEAD\n1 GEDC\n2 VERS 5.5.1\n1 CHAR ANSEL\n"
        b"0 @I1@ INDI\n1 NAME \xa3ukasz \xa2stergaard\n0 TRLR\n"
    )
    text, _ = decode_gedcom(data)
    assert "Đukasz" in text
    assert "Østergaard" in text


def test_char_mismatch_warns():
    # Declared UTF-8 but the high bytes are ANSEL, so the parser falls back.
    data = (
        b"0 HEAD\n1 GEDC\n2 VERS 5.5.1\n1 CHAR UTF-8\n"
        b"0 @I1@ INDI\n1 NAME Jos\xe2e\n0 TRLR\n"
    )
    doc = parse_gedcom(data)
    assert doc.encoding == "ANSEL"
    assert any("CHAR declares UTF-8" in warning.message for warning in doc.warnings)


def test_long_line_and_depth_limits():
    with pytest.raises(GedcomError, match="exceeds"):
        parse_gedcom(
            make_gedcom(*HEAD, "0 @N1@ NOTE " + "x" * 200, *TRLR),
            max_line_length=50,
        )
    with pytest.raises(GedcomError, match="depth"):
        parse_gedcom(
            make_gedcom(*HEAD, "0 @I1@ INDI", "1 BIRT", "3 DATE 1 JAN 1900", *TRLR),
            max_depth=2,
        )


def test_level_jump_is_error():
    with pytest.raises(GedcomError, match="level jumps"):
        parse_gedcom(
            make_gedcom(*HEAD, "0 @I1@ INDI", "2 NAME Too deep", *TRLR)
        )


def test_max_records_limit():
    with pytest.raises(GedcomError, match="records"):
        parse_gedcom(
            make_gedcom(*HEAD, "0 @I1@ INDI", "0 @I2@ INDI", *TRLR),
            max_records=2,
        )


def test_date_exact_partial_and_modifiers():
    exact = parse_date("1 JAN 1900")
    assert (exact.day, exact.month, exact.year) == (1, 1, 1900)
    assert exact.as_gramps()["dateval"] == [1, 1, 1900, False]

    partial = parse_date("FEB 1902")
    assert (partial.day, partial.month, partial.year) == (None, 2, 1902)

    year = parse_date("1900")
    assert (year.day, year.month, year.year) == (None, None, 1900)

    before = parse_date("BEF 2 FEB 1902")
    assert before.modifier == "before"
    assert before.as_gramps()["modifier"] == 1

    after = parse_date("AFT 1900")
    assert after.modifier == "after"

    about = parse_date("ABT 1900")
    assert about.modifier == "about"
    assert about.quality == "normal"

    calculated = parse_date("CAL 1900")
    assert calculated.quality == "calculated"

    estimated = parse_date("EST 1900")
    assert estimated.quality == "estimated"

    interpreted = parse_date("INT 1900")
    assert interpreted.modifier == "about"


def test_date_ranges_spans_and_dual_years():
    between = parse_date("BET 1 JAN 1900 AND 2 FEB 1901")
    assert between.modifier == "range"
    assert between.as_gramps()["dateval"] == [
        1,
        1,
        1900,
        False,
        2,
        2,
        1901,
        False,
    ]

    span = parse_date("FROM 1 JAN 1900 TO 1901")
    assert span.modifier == "span"
    assert span.as_gramps()["modifier"] == 5

    from_only = parse_date("FROM 1900")
    assert from_only.modifier == "from"
    assert from_only.as_gramps()["modifier"] == 7

    to_only = parse_date("TO 1900")
    assert to_only.modifier == "to"
    assert to_only.as_gramps()["modifier"] == 8

    dual = parse_date("10 FEB 1731/32")
    assert dual.year == 1731
    assert dual.dual_year == 1732
    assert dual.as_gramps()["dateval"][3] is True


def test_date_bc_calendars_and_text_fallback():
    bc = parse_date("12 MAY 44 B.C.")
    assert bc.bc is True
    assert bc.as_gramps()["dateval"][2] == -44

    julian = parse_date("@#DJULIAN@ 1 JAN 1700")
    assert julian.calendar == "julian"
    assert julian.as_gramps()["calendar"] == 1

    hebrew = parse_date("@#DHEBREW@ 1 TSH 5700")
    assert hebrew.calendar == "hebrew"
    assert hebrew.month == 1

    french = parse_date("@#DFRENCH R@ 1 VENDEMIAIRE 1")
    assert french.calendar == "french"

    roman = parse_date("@#DROMAN@ 1 JAN 1700")
    assert roman.calendar == "roman"

    invalid = parse_date("31 FEB 1900")
    assert invalid.valid is False
    assert invalid.as_gramps()["modifier"] == 6
    assert invalid.as_gramps()["text"] == "31 FEB 1900"

    phrase = parse_date("(unknown)")
    assert phrase.modifier == "text"
    assert phrase.text == "unknown"


def test_name_parsing():
    parsed = parse_name_value("John /von Smith/ Jr.")
    assert parsed["given"] == "John"
    assert parsed["surname"] == "von Smith"
    assert parsed["suffix"] == "Jr."

    no_surname = parse_name_value("Plato")
    assert no_surname["given"] == "Plato"
    assert no_surname["surname"] == ""


def test_place_parsing():
    text = "\n".join(
        [
            *HEAD,
            "0 @I1@ INDI",
            "1 BIRT",
            "2 PLAC Boston, Suffolk, Massachusetts, USA",
            "3 FORM City, County, State, Country",
            "3 MAP",
            "4 LATI N42.3601",
            "4 LONG W71.0589",
            "0 TRLR",
        ]
    )
    doc = parse_gedcom(make_gedcom(text))
    plac = doc.records_by_tag("INDI")[0].child("BIRT").child("PLAC")
    place = parse_place_node(plac)
    assert place.name == "Boston, Suffolk, Massachusetts, USA"
    assert place.form == "City, County, State, Country"
    assert place.lat == "42.3601"
    assert place.long == "-71.0589"
    assert place.hierarchy() == [
        "Boston",
        "Suffolk",
        "Massachusetts",
        "USA",
    ]


def test_integration_fixture_counts():
    data = Path("tests/fixtures/integration.ged").read_bytes()
    doc = parse_gedcom(data)
    assert len(doc.records_by_tag("INDI")) == 5
    assert len(doc.records_by_tag("SOUR")) == 2
    assert len(doc.records_by_tag("FAM")) == 1
    assert doc.encoding == "UTF-8"
    assert doc.version == "5.5.1"

def test_escaped_at_sign_is_not_a_pointer():
    doc = parse_gedcom(
        make_gedcom(
            *HEAD,
            "0 @N1@ NOTE Real note",
            "0 @I1@ INDI",
            "1 NOTE @@N1@",
            *TRLR,
        )
    )
    note_node = doc.records_by_tag("INDI")[0].child("NOTE")
    assert note_node is not None
    assert note_node.raw_value == "@@N1@"
    assert note_node.value == "@N1@"
    assert note_node.pointer() is None
    assert not any("undefined XREF" in warning.message for warning in doc.warnings)


def test_max_records_is_enforced_before_tree_finalization(monkeypatch):
    called = False

    def fail_if_called(node):
        nonlocal called
        called = True
        raise AssertionError("tree finalization should not run")

    monkeypatch.setattr("gramps_mcp.gedcom._merge_continuations", fail_if_called)
    with pytest.raises(GedcomError, match="records"):
        parse_gedcom(
            make_gedcom(*HEAD, "0 @I1@ INDI", "0 @I2@ INDI", *TRLR),
            max_records=2,
        )
    assert called is False


def test_ansel_combining_mark_reorders_before_ansel_base():
    # 0xE2 is acute; 0xA3 is ANSEL Đ (a non-ASCII base byte).
    data = (
        b"0 HEAD\n1 GEDC\n2 VERS 5.5.1\n1 CHAR ANSEL\n"
        b"0 @I1@ INDI\n1 NAME \xe2\xa3ukasz\n0 TRLR\n"
    )
    text, encoding = decode_gedcom(data)
    assert encoding == "ANSEL"
    assert "Đ" in text
    assert text.index("Đ") < text.index("́")

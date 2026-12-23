from __future__ import annotations

import json

import pytest

from gramps_mcp.gedcom import parse_date
from gramps_mcp.tree_model import from_gedcom
from gramps_mcp.gedcom import parse_gedcom


def test_exact_and_partial_dates():
    exact = parse_date("1 JAN 1900")
    assert (exact.day, exact.month, exact.year) == (1, 1, 1900)
    assert exact.as_gramps()["dateval"] == [1, 1, 1900, False]

    month_year = parse_date("FEB 1902")
    assert (month_year.day, month_year.month, month_year.year) == (None, 2, 1902)

    year = parse_date("1900")
    assert (year.day, year.month, year.year) == (None, None, 1900)

    day_month = parse_date("1 JAN")
    assert (day_month.day, day_month.month, day_month.year) == (1, 1, None)


def test_all_modifiers_and_quality():
    expected = {
        "BEF 1900": ("before", "normal", 1),
        "AFT 1900": ("after", "normal", 2),
        "ABT 1900": ("about", "normal", 3),
        "CAL 1900": ("about", "calculated", 3),
        "EST 1900": ("about", "estimated", 3),
        "INT 1900": ("about", "estimated", 3),
    }
    for expression, (modifier, quality, gramps_modifier) in expected.items():
        parsed = parse_date(expression)
        assert parsed.modifier == modifier
        assert parsed.quality == quality
        assert parsed.as_gramps()["modifier"] == gramps_modifier


def test_ranges_and_spans():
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
    assert len(span.as_gramps()["dateval"]) == 8

    from_only = parse_date("FROM 1900")
    assert from_only.modifier == "from"
    assert from_only.as_gramps()["modifier"] == 7

    to_only = parse_date("TO 1900")
    assert to_only.modifier == "to"
    assert to_only.as_gramps()["modifier"] == 8

    broken = parse_date("BET 1 JAN 1900")
    assert broken.valid is False
    assert broken.as_gramps()["text"] == "BET 1 JAN 1900"


def test_dual_years_and_bc_bce_ranges():
    dual = parse_date("10 FEB 1731/32")
    assert (dual.year, dual.dual_year) == (1731, 1732)
    assert dual.as_gramps()["dateval"][3] is True

    full_dual = parse_date("10 FEB 1731/1732")
    assert (full_dual.year, full_dual.dual_year) == (1731, 1732)

    bc = parse_date("12 MAY 44 B.C.")
    assert bc.bc is True
    assert bc.as_gramps()["dateval"][2] == -44

    bce = parse_date("12 MAY 44 BCE")
    assert bce.bc is True
    assert bce.as_gramps()["dateval"][2] == -44

    bce_dots = parse_date("12 MAY 44 B.C.E.")
    assert bce_dots.bc is True

    bc_range = parse_date("BET 1 JAN 45 B.C. AND 2 FEB 44 B.C.")
    assert bc_range.bc is True
    assert bc_range.as_gramps()["dateval"][2] == -45
    assert bc_range.as_gramps()["dateval"][6] == -44


def test_gregorian_leap_years_and_invalid_days():
    assert parse_date("29 FEB 2000").valid is True
    assert parse_date("29 FEB 2024").valid is True
    assert parse_date("29 FEB 1900").valid is False
    assert parse_date("29 FEB 2023").valid is False
    assert parse_date("31 APR 1900").valid is False
    assert parse_date("32 JAN 1900").valid is False
    assert parse_date("0 JAN 1900").valid is False


def test_julian_calendar_uses_julian_leap_rule():
    julian = parse_date("@#DJULIAN@ 29 FEB 1900")
    assert julian.valid is True
    assert julian.calendar == "julian"
    assert julian.as_gramps()["calendar"] == 1


def test_hebrew_and_french_intercalary_months():
    hebrew = parse_date("@#DHEBREW@ 30 TSH 5700")
    assert hebrew.valid is True
    assert hebrew.month == 1
    assert parse_date("@#DHEBREW@ 31 TSH 5700").valid is False
    assert parse_date("@#DHEBREW@ 1 ELL 5700").month == 13

    french = parse_date("@#DFRENCH R@ 30 VENDEMIAIRE 1")
    assert french.valid is True
    assert french.as_gramps()["calendar"] == 3
    assert parse_date("@#DFRENCH R@ 31 VENDEMIAIRE 1").valid is False
    assert parse_date("@#DFRENCH_R@ 6 COMPLEMENTAIRS 230").valid is True
    assert parse_date("@#DFRENCH_R@ 7 COMPLEMENTAIRS 230").valid is False


def test_calendar_escapes_and_unknown_calendar_preservation():
    assert parse_date("@#DJULIAN@ 1 JAN 1700").calendar == "julian"
    assert parse_date("@#DHEBREW@ 1 TSH 5700").calendar == "hebrew"
    assert parse_date("@#DFRENCH R@ 1 VENDEMIAIRE 1").calendar == "french"
    assert parse_date("@#DROMAN@ 1 JAN 1700").calendar == "roman"

    unknown = parse_date("@#DUNKNOWN@ 1 JAN 1700")
    assert unknown.valid is True
    assert unknown.calendar == "unknown"
    assert unknown.as_gramps()["calendar"] == 0
    assert unknown.as_gramps()["text"] == "@#DUNKNOWN@ 1 JAN 1700"

    malformed = parse_date("@#D 1 JAN 1700")
    assert malformed.valid is False
    assert malformed.as_gramps()["text"] == "@#D 1 JAN 1700"


def test_int_phrase_and_gedcom7_phrase_time_mapping():
    interpreted = parse_date("INT 1900 (turn of the century)")
    assert interpreted.valid is True
    assert interpreted.year == 1900
    assert interpreted.modifier == "about"
    assert interpreted.quality == "estimated"
    assert interpreted.text == "turn of the century"

    text = "\n".join(
        [
            "0 HEAD",
            "1 GEDC",
            "2 VERS 7.0",
            "0 @I1@ INDI",
            "1 NAME Phrase /Date/",
            "1 BIRT",
            "2 DATE 1 JAN 1900",
            "3 PHRASE New Year's Day",
            "3 TIME 12:30:00",
            "0 TRLR",
        ]
    )
    snapshot = from_gedcom(parse_gedcom(text.encode()))
    event = snapshot.by_type("event")[0]
    assert event.data["date"]["dateval"][:3] == [1, 1, 1900]
    assert "New Year's Day" in event.data["date"]["text"]
    assert "12:30:00" in event.data["date"]["text"]
    assert any("DATE.TIME" in issue.message for issue in snapshot.issues)

    text = text.replace("2 DATE 1 JAN 1900", "2 DATE")
    snapshot = from_gedcom(parse_gedcom(text.encode()))
    event = snapshot.by_type("event")[0]
    assert event.data["date"]["modifier"] == 6
    assert event.data["date"]["text"] == "New Year's Day 12:30:00"


@pytest.mark.parametrize(
    "expression",
    [
        "1 JAN 1900",
        "FEB 1902",
        "BEF 1900",
        "AFT 1900",
        "ABT 1900",
        "CAL 1900",
        "EST 1900",
        "BET 1 JAN 1900 AND 2 FEB 1901",
        "FROM 1900",
        "TO 1900",
        "10 FEB 1731/32",
        "12 MAY 44 B.C.",
        "@#DJULIAN@ 1 JAN 1700",
        "@#DHEBREW@ 1 TSH 5700",
        "@#DFRENCH R@ 1 VENDEMIAIRE 1",
        "@#DROMAN@ 1 JAN 1700",
        "@#DUNKNOWN@ 1 JAN 1700",
        "31 FEB 1900",
        "not a date",
        "(unknown)",
        "",
        "9" * 5000,
        "\x00\x01",
    ],
)
def test_as_gramps_is_well_formed_and_json_serializable(expression):
    parsed = parse_date(expression)
    payload = parsed.as_gramps()
    json.dumps(payload)
    assert payload["modifier"] in set(range(9))
    assert payload["quality"] in {0, 1, 2}
    assert payload["calendar"] in {0, 1, 2, 3}
    assert len(payload["dateval"]) in {4, 8}
    if not parsed.valid:
        assert payload["text"] == parsed.original
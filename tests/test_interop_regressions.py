from __future__ import annotations

import builtins
import mimetypes

import pytest

from gramps_mcp.gedcom import (
    GedcomError,
    _declared_charset,
    _declared_version,
    parse_date,
    parse_gedcom,
)
from gramps_mcp.media import classify_media_path, mime_for_media
from gramps_mcp.tree_model import from_gedcom
from support.corpus import document_text, living_person_flags, privacy_flags
from support.gedcom_emitter import emit_gedcom
from support.roundtrip import DEFAULT_ALLOWLIST, compare_projections


def make_gedcom(*lines: str) -> bytes:
    return ("\n".join(lines) + "\n").encode("utf-8")


HEAD = ("0 HEAD", "1 GEDC", "2 VERS 5.5.1", "1 CHAR UTF-8")
TRLR = ("0 TRLR",)


@pytest.mark.parametrize(
    "separator",
    ["\u2028", "\u2029", "\u0085", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e"],
)
def test_unicode_line_separators_do_not_inject_structure(separator):
    data = make_gedcom(
        *HEAD,
        "0 @I1@ INDI",
        f"1 NAME Safe{separator}1 BIRT",
        *TRLR,
    )
    document = parse_gedcom(data)
    person = document.records_by_tag("INDI")[0]
    assert person.child("BIRT") is None
    assert separator in person.child("NAME").value


def test_cr_and_crlf_are_still_line_boundaries():
    for newline in ("\r", "\r\n"):
        text = newline.join(["0 HEAD", "1 GEDC", "2 VERS 5.5.1", "0 TRLR"])
        document = parse_gedcom(text.encode())
        assert document.records_by_tag("HEAD")


def test_bad_http_port_does_not_crash_media_classification():
    info = classify_media_path("http://example.com:bad/path.jpg")
    assert info.kind == "http"
    assert info.comparison_key
    text = make_gedcom(
        *HEAD,
        "0 @O1@ OBJE",
        "1 FILE http://example.com:bad/path.jpg",
        *TRLR,
    )
    snapshot = from_gedcom(parse_gedcom(text))
    assert snapshot.records["media:O1"].data["path"] == (
        "http://example.com:bad/path.jpg"
    )


def test_direct_email_www_phon_are_mapped_to_urls():
    text = make_gedcom(
        *HEAD,
        "0 @I1@ INDI",
        "1 NAME Contact /Person/",
        "1 EMAIL person@example.com",
        "1 WWW https://example.com",
        "1 PHON +1 555 123 4567",
        "0 @R1@ REPO",
        "1 NAME Archive",
        "1 EMAIL archive@example.com",
        "1 WWW https://archive.example.com",
        "1 PHON +1 555 765 4321",
        *TRLR,
    )
    snapshot = from_gedcom(parse_gedcom(text))
    person_urls = {
        (url["type"], url["path"])
        for url in snapshot.records["person:I1"].data["urls"]
    }
    assert ("E-mail", "person@example.com") in person_urls
    assert ("Web", "https://example.com") in person_urls
    assert ("Phone", "+1 555 123 4567") in person_urls
    repository_urls = {
        (url["type"], url["path"])
        for url in snapshot.records["repository:R1"].data["urls"]
    }
    assert ("E-mail", "archive@example.com") in repository_urls
    assert ("Web", "https://archive.example.com") in repository_urls
    assert ("Phone", "+1 555 765 4321") in repository_urls


def test_unhandled_children_are_preserved_with_warnings():
    text = make_gedcom(
        "0 HEAD",
        "1 GEDC",
        "2 VERS 7.0",
        "0 @S1@ SOUR",
        "1 TITL Source",
        "0 @O1@ OBJE",
        "1 FILE top.jpg",
        "0 @I1@ INDI",
        "1 NAME John /Doe/",
        "2 NOTE name note",
        "2 SOUR @S1@",
        "2 OBJE @O1@",
        "2 CONC name continuation",
        "1 NOTE inline note",
        "2 MIME text/plain",
        "2 LANG en",
        "2 _FOO bar",
        "1 OBJE",
        "2 FILE photos/x.jpg",
        "3 _CUSTOM file child",
        "2 _OBJECHILD object child",
        "1 SOUR @S1@",
        "2 PAGE 1",
        "2 DATA",
        "3 TEXT some text",
        "3 EVEN",
        "4 TYPE Something",
        "0 TRLR",
    )
    snapshot = from_gedcom(parse_gedcom(text))
    person = snapshot.records["person:I1"]
    person_attributes = {
        (attribute["type"], attribute["value"])
        for attribute in person.data["attribute_list"]
    }
    assert ("GEDCOM:NOTE", "name note") in person_attributes
    assert ("GEDCOM:SOUR", "@S1@") in person_attributes
    assert ("GEDCOM:OBJE", "@O1@") in person_attributes
    assert ("GEDCOM:CONC", "name continuation") in person_attributes

    inline_note = next(
        record
        for record in snapshot.by_type("note")
        if record.data["text"]["string"] == "inline note"
    )
    note_attributes = {
        (attribute["type"], attribute["value"])
        for attribute in inline_note.data["attribute_list"]
    }
    assert ("GEDCOM:MIME", "text/plain") in note_attributes
    assert ("GEDCOM:LANG", "en") in note_attributes
    assert ("GEDCOM:_FOO", "bar") in note_attributes

    inline_media = next(
        record
        for record in snapshot.by_type("media")
        if record.data["path"] == "photos/x.jpg"
    )
    media_attributes = {
        (attribute["type"], attribute["value"])
        for attribute in inline_media.data["attribute_list"]
    }
    assert ("GEDCOM:_CUSTOM", "file child") in media_attributes
    assert ("GEDCOM:_OBJECHILD", "object child") in media_attributes

    citation = next(
        record
        for record in snapshot.by_type("citation")
        if record.data["page"] == "1"
    )
    citation_attributes = {
        (attribute["type"], attribute["value"])
        for attribute in citation.data["attribute_list"]
    }
    assert ("GEDCOM:TEXT", "some text") in citation_attributes
    assert any(
        attribute_type == "GEDCOM:EVEN" and "Something" in value
        for attribute_type, value in citation_attributes
    )
    assert any("unhandled" in issue.message for issue in snapshot.issues)


def test_mime_detection_does_not_touch_host_mime_database(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("host MIME/filesystem access is not allowed")

    monkeypatch.setattr(builtins, "open", forbidden)
    monkeypatch.setattr(mimetypes, "init", forbidden)
    monkeypatch.setattr(mimetypes, "guess_type", forbidden)
    assert mime_for_media("photo.jpg") == "image/jpeg"
    assert mime_for_media("photo.unknown-extension-xyz") == ""


def test_late_gedcom7_version_rejects_bomless_utf16():
    text = "\n".join(
        [
            "0 HEAD",
            "1 CHAR UTF-16",
            "1 NOTE " + "x" * 9000,
            "1 GEDC",
            "2 VERS 7.0",
            "0 TRLR",
        ]
    )
    data = text.encode("utf-16-le")
    with pytest.raises(GedcomError, match="must be UTF-8"):
        parse_gedcom(data)


def test_early_gedcom7_version_rejects_bomless_utf16():
    text = "\n".join(
        ["0 HEAD", "1 GEDC", "2 VERS 7.0", "0 TRLR"]
    )
    with pytest.raises(GedcomError, match="must be UTF-8"):
        parse_gedcom(text.encode("utf-16-le"))
    with pytest.raises(GedcomError, match="must be UTF-8"):
        parse_gedcom(text.encode("utf-16-be"))


def test_early_probes_are_scoped_to_head():
    data = make_gedcom(
        "0 HEAD",
        "1 GEDC",
        "2 VERS 5.5.1",
        "0 @N1@ NOTE",
        "1 CHAR ANSEL",
        "2 VERS 7.0",
        *TRLR,
    )
    assert _declared_charset(data) is None
    assert _declared_version(data) == "5.5.1"


def test_one_digit_dual_year_uses_same_decade():
    parsed = parse_date("1731/2")
    assert parsed.year == 1731
    assert parsed.dual_year == 1732
    assert parse_date("1731/32").dual_year == 1732


def test_line_length_limit_includes_xref():
    data = make_gedcom("0 HEAD", "0 @I1@ INDI", *TRLR)
    with pytest.raises(GedcomError, match="exceeds"):
        parse_gedcom(data, max_line_length=10)


def test_caller_max_depth_is_capped_to_avoid_recursion_error():
    lines = ["0 HEAD"]
    lines.extend(f"{level} X" for level in range(1, 600))
    lines.append("0 TRLR")
    with pytest.raises(GedcomError, match="depth"):
        parse_gedcom(make_gedcom(*lines), max_depth=100_000)


def test_yearless_dates_validate_day_and_month():
    assert parse_date("31 APR").valid is False
    assert parse_date("32 JAN").valid is False
    assert parse_date("30 FEB").valid is False
    assert parse_date("29 FEB").valid is True
    assert parse_date("31 JAN").valid is True


def test_privacy_scan_includes_top_level_note_and_undated_people():
    document = parse_gedcom(
        make_gedcom(
            "0 HEAD",
            "1 GEDC",
            "2 VERS 5.5.1",
            "0 @N1@ NOTE Contact person@example.com",
            "0 @I1@ INDI",
            "1 NAME No /Dates/",
            *TRLR,
        )
    )
    text = document_text(document)
    assert "person@example.com" in text
    assert "email-like text" in privacy_flags(text)
    assert living_person_flags(document)


def test_emitter_multiline_values_remain_valid_gedcom():
    from gramps_mcp.tree_model import CanonicalRecord, TreeSnapshot

    snapshot = TreeSnapshot(
        records={
            "person:p": CanonicalRecord(
                key="person:p",
                object_type="person",
                data={
                    "primary_name": {
                        "_class": "Name",
                        "first_name": "Line1\nLine2",
                        "surname_list": [
                            {"_class": "Surname", "surname": "Sur\r\nName"}
                        ],
                    },
                    "gender": 2,
                    "private": False,
                    "attribute_list": [],
                },
            ),
            "note:n": CanonicalRecord(
                key="note:n",
                object_type="note",
                data={
                    "text": {
                        "_class": "StyledText",
                        "string": "note line1\nline2",
                        "tags": [],
                    },
                    "type": {"_class": "NoteType", "string": "General"},
                    "format": 0,
                    "private": False,
                },
            ),
            "source:s": CanonicalRecord(
                key="source:s",
                object_type="source",
                data={
                    "title": "title\nnext",
                    "author": "author\rnext",
                    "pubinfo": "",
                    "abbrev": "",
                    "attribute_list": [],
                },
            ),
        }
    )
    emitted = emit_gedcom(snapshot)
    reparsed = from_gedcom(parse_gedcom(emitted))
    person = reparsed.by_type("person")[0]
    note = reparsed.by_type("note")[0]
    source = reparsed.by_type("source")[0]
    assert person.data["primary_name"]["first_name"] == "Line1\nLine2"
    assert note.data["text"]["string"] == "note line1\nline2"
    assert source.data["title"] == "title\nnext"
    assert source.data["author"] == "author\nnext"


def test_phrase_text_is_not_removed_by_roman_allowlist():
    from gramps_mcp.tree_model import CanonicalRecord, TreeSnapshot

    def snapshot(text: str | None) -> TreeSnapshot:
        date = {
            "_class": "Date",
            "calendar": 0,
            "dateval": [1, 1, 1900, False],
            "modifier": 0,
            "quality": 0,
        }
        if text is not None:
            date["text"] = text
        return TreeSnapshot(
            records={
                "event:e": CanonicalRecord(
                    key="event:e",
                    object_type="event",
                    data={
                        "type": {"_class": "EventType", "string": "Event"},
                        "date": date,
                        "description": "",
                        "attribute_list": [],
                    },
                )
            }
        )

    assert compare_projections(
        snapshot("New Year's Day"), snapshot(None), allow=DEFAULT_ALLOWLIST
    )
    assert compare_projections(
        snapshot("@#DROMAN@ 1 JAN 1900"),
        snapshot(None),
        allow=DEFAULT_ALLOWLIST,
    ) == []
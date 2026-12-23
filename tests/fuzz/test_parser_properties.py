from __future__ import annotations

import builtins
import json
import socket
from pathlib import Path

from hypothesis import given, settings

from gramps_mcp.gedcom import (
    GedcomDocument,
    GedcomError,
    decode_gedcom,
    parse_date,
    parse_gedcom,
    parse_lines,
    parse_name_value,
    parse_place_node,
)
from gramps_mcp.tree_model import (
    CanonicalRecord,
    TreeSnapshot,
    build_gramps_payload,
    from_gedcom,
    validate_payload,
)
from support.gedcom_strategies import (
    date_expressions,
    encoded_documents,
    line_documents,
    mutated_bytes,
    record_trees,
    tree_snapshots,
    values,
)


@settings(max_examples=100)
@given(data=mutated_bytes())
def test_parse_gedcom_only_raises_controlled_errors(data):
    try:
        document = parse_gedcom(
            data,
            max_bytes=8_192,
            max_records=50,
            max_line_length=500,
            max_depth=20,
            max_warnings=20,
        )
    except GedcomError:
        return
    assert isinstance(document, GedcomDocument)
    assert len(document.warnings) <= 20


@settings(max_examples=100)
@given(data=mutated_bytes())
def test_decode_gedcom_is_total(data):
    try:
        text, encoding = decode_gedcom(data)
    except GedcomError:
        return
    assert isinstance(text, str)
    assert isinstance(encoding, str)


@settings(max_examples=50)
@given(data=encoded_documents())
def test_bounds_and_warning_limits_are_honored(data):
    try:
        document = parse_gedcom(
            data,
            max_bytes=65_536,
            max_records=10,
            max_line_length=2_000,
            max_depth=8,
            max_warnings=3,
        )
    except GedcomError:
        return
    assert len(document.records) <= 10
    assert len(document.warnings) <= 3
    for record in document.records:
        assert record.level == 0
        for node in record.iter_tag():
            assert node.level <= 8


@settings(max_examples=50)
@given(text=line_documents())
def test_parse_lines_never_emits_invalid_tag_or_level(text):
    try:
        lines = list(parse_lines(text))
    except GedcomError:
        return
    for line in lines:
        assert line.level >= 0
        assert line.tag
        assert line.tag.replace("_", "").isalnum()
        assert line.tag == line.tag.upper()


@settings(max_examples=100)
@given(expression=date_expressions)
def test_parse_date_never_raises_and_as_gramps_is_well_formed(expression):
    parsed = parse_date(expression)
    payload = parsed.as_gramps()
    json.dumps(payload)
    assert payload["modifier"] in set(range(9))
    assert payload["quality"] in {0, 1, 2}
    assert payload["calendar"] in {0, 1, 2, 3}
    assert len(payload["dateval"]) in {4, 8}
    if not parsed.valid:
        assert parsed.as_gramps()["text"] == parsed.original


@settings(max_examples=50)
@given(value=values)
def test_name_and_place_parsers_never_raise_and_preserve_source(value):
    parsed = parse_name_value(value)
    assert parsed["value"] == value.strip()

    from gramps_mcp.gedcom import GedcomLine, GedcomNode

    node = GedcomNode(
        line=GedcomLine(
            level=1,
            xref=None,
            tag="PLAC",
            value=value,
            line_number=1,
        )
    )
    place = parse_place_node(node)
    assert place.name == value.strip()


@settings(max_examples=50)
@given(text=record_trees())
def test_from_gedcom_has_unique_keys_and_no_dangling_references(text):
    try:
        document = parse_gedcom(text.encode())
    except GedcomError:
        return
    snapshot = from_gedcom(document)
    for key, record in snapshot.records.items():
        assert record.key == key
        for targets in record.refs.values():
            for target in targets:
                if target:
                    assert target in snapshot.records


@settings(max_examples=50)
@given(snapshot=tree_snapshots())
def test_canonical_serialization_is_lossless(snapshot):
    for record in snapshot.records.values():
        rebuilt = CanonicalRecord.from_dict(record.to_dict())
        assert rebuilt.to_dict() == record.to_dict()
    rebuilt_snapshot = TreeSnapshot.from_dict(snapshot.to_dict())
    assert rebuilt_snapshot.to_dict() == snapshot.to_dict()


@settings(max_examples=50)
@given(snapshot=tree_snapshots())
def test_payloads_are_json_serializable_and_validate(snapshot):
    handle_map = {
        key: f"handle-{index}" for index, key in enumerate(sorted(snapshot.records))
    }
    for record in snapshot.records.values():
        payload = build_gramps_payload(record, handle_map=handle_map)
        json.dumps(payload)
        validate_payload(record.object_type, payload)


def test_parser_and_mapper_do_not_touch_filesystem_or_network(monkeypatch):
    data = (
        b"0 HEAD\n1 GEDC\n2 VERS 5.5.1\n1 CHAR UTF-8\n"
        b"0 @I1@ INDI\n1 NAME No /IO/\n1 BIRT\n2 DATE 1 JAN 1900\n"
        b"0 @O1@ OBJE\n1 FILE /etc/passwd\n0 TRLR\n"
    )

    def forbidden(*args, **kwargs):
        raise AssertionError("filesystem or network access is not allowed")

    monkeypatch.setattr(builtins, "open", forbidden)
    monkeypatch.setattr(Path, "open", forbidden)
    monkeypatch.setattr(Path, "read_bytes", forbidden)
    monkeypatch.setattr(Path, "read_text", forbidden)
    monkeypatch.setattr(socket, "socket", forbidden)
    document = parse_gedcom(data)
    snapshot = from_gedcom(document)
    assert snapshot.records["media:O1"].data["path"] == "/etc/passwd"
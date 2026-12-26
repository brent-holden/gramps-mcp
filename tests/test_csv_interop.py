"""Independent WS9a interoperability tests.

These tests exercise the documented CSV contract and the promoted GEDCOM 7
fixture from the outside: synthetic data only, no live Gramps instance, and no
writes to a tree.  CSV import must always travel through the diff/review
safety path.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import pytest
from hypothesis import given
from hypothesis import strategies as st

from gramps_mcp.csv_io import (
    CSV_COLUMNS,
    CsvError,
    decode_csv,
    detect_delimiter,
    escape_cell,
    export_people_csv,
    gramps_export_csv,
    parse_date_cell,
    read_csv,
    snapshot_from_csv,
    unescape_cell,
)
from gramps_mcp.diff_store import DiffStore
from gramps_mcp.diff_tools import gramps_compare_csv
from gramps_mcp.gedcom import parse_date
from gramps_mcp.privacy import PrivacyPolicy
from gramps_mcp.privacy_mode import ServerPrivacy, privacy_guard
from gramps_mcp.tree_model import (
    CanonicalRecord,
    IdentifierSet,
    Issue,
    TreeSnapshot,
)

POLICY_ALL = PrivacyPolicy(include_private=True, living="include_all")


# ---------------------------------------------------------------------------
# Synthetic canonical records


def _date(value: str) -> dict[str, Any]:
    return parse_date(value).as_gramps()


def _name(given: str = "Ada", surname: str = "Example") -> dict[str, Any]:
    return {
        "_class": "Name",
        "first_name": given,
        "surname_list": [{"_class": "Surname", "surname": surname}],
        "type": "Birth Name",
    }


def _person(
    *,
    handle: str = "h1",
    gramps_id: str = "I1",
    given: str = "Ada",
    surname: str = "Example",
    private: bool = False,
    event_keys: tuple[str, ...] = ("event:e1",),
    birth_year: int | None = 1900,
) -> CanonicalRecord:
    refs = list(event_keys)
    facts: dict[str, Any] = {}
    if birth_year is not None:
        facts = {
            "birth": {
                "type": "Birth",
                "date": _date(f"1 JAN {birth_year}"),
                "place": "Boston",
                "place_key": "place:p1",
            },
            "birth_year": birth_year,
        }
    return CanonicalRecord(
        key=f"person:{handle}",
        object_type="person",
        handle=handle,
        gramps_id=gramps_id,
        private=private,
        identifiers=IdentifierSet(gramps_id=gramps_id),
        data={
            "primary_name": _name(given, surname),
            "gender": 0,
            "private": private,
            "event_ref_list": [{"_class": "EventRef", "role": "Primary"} for _ in refs],
            "family_list": [],
            "parent_family_list": [],
            "alternate_names": [],
            "address_list": [],
            "attribute_list": [],
            "urls": [],
            "lds_ord_list": [],
            "citation_list": [],
            "note_list": [],
            "media_list": [],
            "person_ref_list": [],
            "birth_ref_index": 0 if refs else -1,
            "death_ref_index": -1,
            "tag_list": [],
        },
        refs={
            "event_ref_list": refs,
            "family_list": [],
            "parent_family_list": [],
            "citation_list": [],
            "note_list": [],
            "media_list": [],
            "person_ref_list": [],
        },
        facts=facts,
    )


def _event(
    *,
    handle: str = "e1",
    event_type: str = "Birth",
    date: dict[str, Any] | None = None,
    description: str = "first child",
    private: bool = False,
    place_key: str | None = "place:p1",
    place_name: str = "Boston",
) -> CanonicalRecord:
    return CanonicalRecord(
        key=f"event:{handle}",
        object_type="event",
        handle=handle,
        private=private,
        data={
            "type": {"_class": "EventType", "string": event_type},
            "date": date if date is not None else _date("1 JAN 1900"),
            "description": description,
            "private": private,
            "attribute_list": [],
            "note_list": [],
            "citation_list": [],
            "media_list": [],
            "tag_list": [],
        },
        refs={
            "place": [place_key] if place_key else [],
            "note_list": [],
            "citation_list": [],
            "media_list": [],
        },
        facts={"place": place_name} if place_key else {},
    )


def _place(
    *,
    handle: str = "p1",
    name: str = "Boston",
    place_type: str = "City",
    lat: str = "42.3",
    long: str = "-71.0",
    private: bool = False,
) -> CanonicalRecord:
    return CanonicalRecord(
        key=f"place:{handle}",
        object_type="place",
        handle=handle,
        private=private,
        data={
            "name": {"_class": "PlaceName", "value": name},
            "title": name,
            "place_type": {"_class": "PlaceType", "string": place_type},
            "lat": lat,
            "long": long,
            "private": private,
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


def _snapshot(
    *,
    person: CanonicalRecord | None = None,
    event: CanonicalRecord | None = None,
    place: CanonicalRecord | None = None,
    issues: list[Issue] | None = None,
) -> TreeSnapshot:
    records = {
        record.key: record
        for record in (
            person or _person(),
            event or _event(),
            place or _place(),
        )
    }
    return TreeSnapshot(
        records=records,
        source_kind="gramps",
        issues=list(issues or []),
    )


def _row(**overrides: str) -> dict[str, str]:
    row = {column: "" for column in CSV_COLUMNS}
    row.update(
        {
            "handle": "h1",
            "gramps_id": "I1",
            "given": "Ada",
            "surname": "Example",
            "gender": "F",
            "birth_event_handle": "e1",
            "birth_date": "1 JAN 1900",
            "birth_place_handle": "p1",
            "birth_place": "Boston",
            "birth_place_type": "City",
        }
    )
    row.update(overrides)
    return row


def _csv_bytes(header: list[str], rows: list[list[str]], delimiter: str) -> bytes:
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=delimiter, lineterminator="\n")
    writer.writerow(header)
    writer.writerows(rows)
    return buffer.getvalue().encode("utf-8")


def _native_csv(rows: list[dict[str, str]]) -> bytes:
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=",", lineterminator="\n")
    writer.writerow(CSV_COLUMNS)
    for row in rows:
        writer.writerow([escape_cell(row.get(column, "")) for column in CSV_COLUMNS])
    return buffer.getvalue().encode("utf-8")


# ---------------------------------------------------------------------------
# Synthetic raw-tree MCP fixtures


class _FakeResponse:
    def __init__(self, payload: Any):
        self._payload = payload
        self.headers: dict[str, str] = {}

    def json(self) -> Any:
        return self._payload


class _FakeClient:
    """Read-only fake: any attempted write raises AttributeError."""

    def __init__(self, objects: dict[str, list[dict[str, Any]]]):
        self.objects = objects
        self.settings = SimpleNamespace(max_concurrency=4)
        self.requests: list[tuple[str, str]] = []
        self.by_path = {
            f"/api/{kind}/{item['handle']}": item
            for kind, items in (
                ("people", objects.get("/api/people/", [])),
                ("events", objects.get("/api/events/", [])),
                ("places", objects.get("/api/places/", [])),
            )
            for item in items
        }

    async def get_json(self, path, *, params=None, use_cache=True):
        self.requests.append(("GET", path))
        if path == "/api/transactions/history/":
            return []
        if path.startswith("/api/living/"):
            return {"living": False}
        return self.by_path.get(path, {})

    async def get_response(self, path, *, params=None, use_cache=True):
        self.requests.append(("GET", path))
        if path not in self.by_path:
            raise RuntimeError("not found")
        return _FakeResponse(self.by_path[path])

    async def get_list(self, path, *, params=None, use_cache=True):
        self.requests.append(("GET", path))
        items = self.objects.get(path, [])
        return {"items": items, "total": len(items)}

    async def get_many_json(self, requests, **kwargs):
        return []


class _FakeCtx:
    def __init__(self, settings: Any, objects: dict[str, list[dict[str, Any]]]):
        self.request_context = SimpleNamespace(
            lifespan_context={
                "client": _FakeClient(objects),
                "settings": settings,
            }
        )


def _settings(tmp_path: Path) -> Any:
    return SimpleNamespace(
        import_root=tmp_path / "imports",
        media_root=None,
        max_upload_bytes=1024 * 1024,
        diff_dir=tmp_path / "diffs",
        review_dir=tmp_path / "reviews",
        review_actor="tester",
        semantic_tree_id="tree1",
        data_dir=tmp_path / "data",
        max_concurrency=4,
        diff_max_bytes=1024 * 1024,
        diff_max_records=1000,
        diff_max_changes=1000,
        diff_max_sessions=100,
        diff_max_apply_changes=100,
        diff_retention_days=30,
        diff_fuzzy_threshold=0.82,
        diff_auto_match_threshold=0.93,
        diff_match_margin=0.05,
        diff_max_candidates=10,
        diff_deletion_min_match_ratio=0.8,
        diff_allowed_profiles=(),
        diff_allow_deletions=False,
    )


def _raw_tree(
    *,
    person_private: bool = False,
    event_private: bool = False,
    place_private: bool = False,
) -> dict[str, list[dict[str, Any]]]:
    person = {
        "_class": "Person",
        "handle": "h1",
        "gramps_id": "I1",
        "gender": 0,
        "private": person_private,
        "primary_name": _name(),
        "event_ref_list": [{"_class": "EventRef", "ref": "e1", "role": "Primary"}],
        "family_list": [],
        "parent_family_list": [],
        "alternate_names": [],
        "address_list": [],
        "attribute_list": [],
        "urls": [],
        "lds_ord_list": [],
        "citation_list": [],
        "note_list": [],
        "media_list": [],
        "person_ref_list": [],
        "tag_list": [],
    }
    event = {
        "_class": "Event",
        "handle": "e1",
        "type": "Birth",
        "date": _date("1 JAN 1900"),
        "description": "first child",
        "private": event_private,
        "place": "p1",
        "attribute_list": [],
        "note_list": [],
        "citation_list": [],
        "media_list": [],
        "tag_list": [],
    }
    place = {
        "_class": "Place",
        "handle": "p1",
        "name": {"_class": "PlaceName", "value": "Boston"},
        "title": "Boston",
        "place_type": "City",
        "lat": "42.3",
        "long": "-71.0",
        "private": place_private,
        "alt_names": [],
        "alt_loc": [],
        "urls": [],
        "media_list": [],
        "citation_list": [],
        "note_list": [],
        "tag_list": [],
        "attribute_list": [],
    }
    return {
        "/api/people/": [person],
        "/api/events/": [event],
        "/api/places/": [place],
    }


def _export_tool(
    tmp_path: Path,
    objects: dict[str, list[dict[str, Any]]],
    privacy: dict[str, Any],
) -> dict[str, Any]:
    settings = _settings(tmp_path)
    (tmp_path / "imports").mkdir(exist_ok=True)
    ctx = _FakeCtx(settings, objects)
    return anyio.run(gramps_export_csv, ctx, privacy)


# ---------------------------------------------------------------------------
# Encoding and delimiter detection


def test_decode_csv_accepts_documented_encoding_matrix():
    text = "given,surname,birth_place\nJos\u00e9,Example,Boston\n"
    cases = [
        ("UTF-8", text.encode("utf-8")),
        ("UTF-8", b"\xef\xbb\xbf" + text.encode("utf-8")),
        ("UTF-16", text.encode("utf-16")),
        ("UTF-16", b"\xff\xfe" + text.encode("utf-16-le")),
        ("UTF-16", b"\xfe\xff" + text.encode("utf-16-be")),
        ("UTF-16", text.encode("utf-16-le")),
        ("UTF-16", text.encode("utf-16-be")),
    ]
    for expected_encoding, data in cases:
        decoded, encoding = decode_csv(data)
        assert encoding == expected_encoding
        assert decoded == text

    cp1252_text = "given,surname\nJos\u00e9,Example\n"
    decoded, encoding = decode_csv(cp1252_text.encode("cp1252"))
    assert encoding == "CP1252"
    assert decoded == cp1252_text

    with pytest.raises(CsvError, match="UTF-32"):
        decode_csv(b"\xff\xfe\x00\x00" + b"\x00" * 20)
    with pytest.raises(CsvError, match="binary"):
        decode_csv(b"given,surname\nA,B\x00\n")


@pytest.mark.parametrize("delimiter", [",", ";", "\t", "|"])
def test_delimiter_detection_and_read_csv_matrix(delimiter):
    rows = [
        ["given", "surname", "birth_place"],
        ["Ada", "Example", "Boston"],
        ["Grace", "Example", "Cambridge"],
    ]
    data = _csv_bytes(rows[0], rows[1:], delimiter)
    assert detect_delimiter(data.decode("utf-8")) == delimiter
    parsed = read_csv(data)
    assert parsed.delimiter == delimiter
    assert parsed.encoding == "UTF-8"
    assert [row["given"] for row in parsed.rows] == ["Ada", "Grace"]
    assert parsed.rows[1]["birth_place"] == "Cambridge"


# ---------------------------------------------------------------------------
# Spreadsheet formula safety


@given(st.text(max_size=60))
def test_formula_escape_is_injective_for_arbitrary_text(value):
    assert unescape_cell(escape_cell(value)) == value


@pytest.mark.parametrize(
    "value",
    [
        "=1+1",
        "+cmd",
        "-2",
        "@sum",
        "  =hidden",
        "\t+tabbed",
        "'=1",
        "'  =1",
        "'@@",
        "'hello",
        "''",
        "safe",
        "",
    ],
)
def test_formula_escape_round_trip_for_all_prefixes(value):
    escaped = escape_cell(value)
    assert unescape_cell(escaped) == value
    if value.startswith("'"):
        assert escaped.startswith("''")


@pytest.mark.parametrize("prefix", ["=", "+", "-", "@", "'"])
def test_native_csv_unescapes_all_prefixes_and_foreign_literals(prefix):
    value = f"{prefix}payload"
    native = _native_csv([_row(given=value)])
    assert read_csv(native).rows[0]["given"] == value

    # A foreign header does not opt into native unescaping.
    foreign = _csv_bytes(
        ["handle", "given", "surname"],
        [["h1", value, "Example"]],
        ",",
    )
    assert read_csv(foreign).rows[0]["given"] == value


@pytest.mark.parametrize("prefix", ["=", "+", "-", "@", "'"])
@pytest.mark.parametrize("limit", [1_000, 1_000_000])
def test_escaped_cells_at_exact_limit_are_accepted(prefix, limit):
    value = prefix + "A" * (limit - len(prefix))
    assert len(value) == limit
    snapshot = _snapshot(person=_person(given=value))
    exported = export_people_csv(snapshot, policy=POLICY_ALL, max_cell_chars=limit)
    assert exported.truncated is False
    parsed = read_csv(exported.text.encode("utf-8"), max_cell_chars=limit)
    assert parsed.rows[0]["given"] == value


@pytest.mark.parametrize("prefix", ["=", "+", "-", "@", "'"])
@pytest.mark.parametrize("limit", [1_000, 1_000_000])
def test_escaped_cells_over_limit_truncate_without_corruption(prefix, limit):
    value = prefix + "A" * (limit + 100)
    snapshot = _snapshot(person=_person(given=value))
    exported = export_people_csv(snapshot, policy=POLICY_ALL, max_cell_chars=limit)
    assert exported.truncated is True
    assert any("cell limit" in warning for warning in exported.warnings)
    parsed = read_csv(exported.text.encode("utf-8"), max_cell_chars=limit)
    assert parsed.rows[0]["given"] == value[:limit]


# ---------------------------------------------------------------------------
# Cell limits and date handling


@pytest.mark.parametrize("limit", [1_000, 1_000_000])
def test_export_import_at_cell_limit_with_json_date_and_long_text(limit):
    date = {
        "_class": "Date",
        "calendar": 0,
        "dateval": [1, 1, 1900, False],
        "modifier": 0,
        "quality": 1,
    }
    given = "G" * limit
    description = "D" * (limit + 50)
    snapshot = _snapshot(
        person=_person(given=given),
        event=_event(date=date, description=description),
    )
    exported = export_people_csv(snapshot, policy=POLICY_ALL, max_cell_chars=limit)
    assert exported.truncated is True
    parsed = read_csv(exported.text.encode("utf-8"), max_cell_chars=limit)
    row = parsed.rows[0]
    assert row["given"] == given
    assert row["birth_description"] == "D" * limit
    assert parse_date_cell(row["birth_date"]) == date

    incoming, stats = snapshot_from_csv(parsed.rows, policy=POLICY_ALL)
    assert stats.rows_imported == 1
    assert stats.events == 1
    person = incoming.records["person:h1"]
    assert person.data["primary_name"]["first_name"] == given
    event = incoming.records["event:e1"]
    assert event.data["date"] == date
    assert event.data["description"] == "D" * limit


@pytest.mark.parametrize("limit", [1_000, 1_000_000])
def test_over_limit_canonical_date_json_is_replaced_not_corrupted(limit):
    date = {
        "_class": "Date",
        "calendar": 0,
        "dateval": [1, 1, 1900, False],
        "modifier": 0,
        "quality": 1,
        "text": "T" * (limit + 100),
    }
    snapshot = _snapshot(
        event=_event(date=date, description="kept", place_name="Boston")
    )
    exported = export_people_csv(snapshot, policy=POLICY_ALL, max_cell_chars=limit)
    assert exported.truncated is True
    assert any("cell limit" in warning for warning in exported.warnings)
    parsed = read_csv(exported.text.encode("utf-8"), max_cell_chars=limit)
    assert parsed.rows[0]["birth_date"] == ""

    incoming, stats = snapshot_from_csv(parsed.rows, policy=POLICY_ALL)
    assert stats.events == 1
    event = incoming.records["event:e1"]
    assert event.data["date"] is None
    assert event.data["description"] == "kept"
    assert event.refs["place"] == ["place:p1"]


def test_export_row_limit_marks_truncation():
    people = [
        _person(handle=f"h{index}", gramps_id=f"I{index}", given=f"P{index}")
        for index in range(1, 4)
    ]
    snapshot = TreeSnapshot(
        records={person.key: person for person in people},
        source_kind="gramps",
    )
    exported = export_people_csv(snapshot, policy=POLICY_ALL, max_rows=2)
    assert exported.row_count == 2
    assert exported.truncated is True
    assert any("row/byte/cell" in warning for warning in exported.warnings)


# ---------------------------------------------------------------------------
# Privacy


def test_export_tool_include_private_controls_private_events_and_places(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("GRAMPS_MCP_CONFIG", str(tmp_path / "missing.env"))
    objects = _raw_tree(event_private=True, place_private=True)
    included = _export_tool(
        tmp_path,
        objects,
        {"include_private": True, "living": "include_all"},
    )
    row = read_csv(included["csv"].encode("utf-8")).rows[0]
    assert row["private"] == "false"
    assert row["birth_private"] == "true"
    assert row["birth_date"] == "1 JAN 1900"
    assert row["birth_place"] == "Boston"
    assert row["birth_place_private"] == "true"

    excluded = _export_tool(
        tmp_path,
        objects,
        {"include_private": False, "living": "include_all"},
    )
    row = read_csv(excluded["csv"].encode("utf-8")).rows[0]
    assert row["birth_private"] == ""
    assert row["birth_date"] == ""
    assert row["birth_place"] == ""
    assert row["birth_place_private"] == ""


@pytest.mark.parametrize(
    ("mode", "expected_given", "expected_surname"),
    [
        ("full_name_only", "Ada", "Example"),
        ("last_name_only", "[Living]", "Example"),
        ("initials", "A.", "E."),
        ("replace_complete_name", "[Living]", "[Living]"),
    ],
)
def test_private_living_people_keep_private_flag_in_restricted_modes(
    mode, expected_given, expected_surname
):
    snapshot = _snapshot(person=_person(private=True))
    exported = export_people_csv(
        snapshot,
        policy=PrivacyPolicy(include_private=True, living=mode),
        living_by_handle={"h1": True},
    )
    row = read_csv(exported.text.encode("utf-8")).rows[0]
    assert row["private"] == "true"
    assert row["given"] == expected_given
    assert row["surname"] == expected_surname
    if mode != "full_name_only":
        assert row["birth_date"] == ""

    _, skipped = snapshot_from_csv(
        read_csv(exported.text.encode("utf-8")).rows,
        policy=PrivacyPolicy(include_private=False, living="include_all"),
    )
    assert skipped.rows_skipped_private == 1

    imported, _ = snapshot_from_csv(
        read_csv(exported.text.encode("utf-8")).rows,
        policy=POLICY_ALL,
    )
    assert imported.records["person:h1"].private is True


def test_import_include_private_false_skips_private_rows_events_and_places():
    private_person = _row(private="true")
    incoming, stats = snapshot_from_csv(
        [private_person],
        policy=PrivacyPolicy(include_private=False, living="include_all"),
    )
    assert stats.rows_skipped_private == 1
    assert incoming.records == {}

    private_event = _row(birth_private="true")
    incoming, stats = snapshot_from_csv(
        [private_event],
        policy=PrivacyPolicy(include_private=False, living="include_all"),
    )
    assert stats.events_skipped_private == 1
    assert stats.events == 0
    assert "person:h1" in incoming.records
    assert incoming.records["person:h1"].facts.get("birth") is None

    private_place = _row(birth_place_private="true")
    incoming, stats = snapshot_from_csv(
        [private_place],
        policy=PrivacyPolicy(include_private=False, living="include_all"),
    )
    assert stats.places_skipped_private == 1
    assert stats.events == 1
    assert stats.places == 0
    event = incoming.records["event:e1"]
    assert event.refs["place"] == []
    assert incoming.records["person:h1"].facts["birth"]["place"] == ""

    included, stats = snapshot_from_csv([private_place], policy=POLICY_ALL)
    assert stats.places == 1
    assert included.records["event:e1"].refs["place"] == ["place:p1"]


def test_strict_mode_forces_exclude_all_for_csv_export(monkeypatch, tmp_path):
    async def fake_prime(ctx, handles, *, limit=200):
        return None

    async def fake_living(ctx, handle, policy):
        return True, {"living": True, "known": True}

    async def fake_read(gramps, *, scope=None, max_objects=0, progress=None):
        return _snapshot()

    monkeypatch.setattr("gramps_mcp.csv_io.prime_living", fake_prime)
    monkeypatch.setattr("gramps_mcp.csv_io.resolve_living_status", fake_living)
    monkeypatch.setattr("gramps_mcp.csv_io.read_gramps_tree", fake_read)
    monkeypatch.setenv("GRAMPS_MCP_CONFIG", str(tmp_path / "missing.env"))
    settings = _settings(tmp_path)
    (tmp_path / "imports").mkdir(exist_ok=True)
    ctx = _FakeCtx(settings, {})
    server = ServerPrivacy(
        mode="strict",
        policy=PrivacyPolicy(include_private=True, living="full_name_only"),
    )
    guarded = privacy_guard(gramps_export_csv, server=server)

    async def call():
        return await guarded(
            ctx, privacy={"include_private": True, "living": "include_all"}
        )

    result = anyio.run(call)
    assert result["row_count"] == 0
    assert result["privacy"]["policy"]["living"] == "exclude_all"
    assert any("ExcludeAll" in warning for warning in result["privacy"]["warnings"])


# ---------------------------------------------------------------------------
# Place/event identity and truncation propagation


def test_place_handles_are_primary_identity_and_handleless_places_dedupe():
    rows = []
    for handle, given_name in (("h1", "Ada"), ("h2", "Grace")):
        rows.append(
            _row(
                handle=handle,
                gramps_id=f"I{handle[1]}",
                given=given_name,
                birth_event_handle=f"e-{handle}",
                birth_place_handle=f"p-{handle}",
                birth_place="Boston",
                birth_place_lat="42.3",
                birth_place_long="-71.0",
            )
        )
    snapshot, stats = snapshot_from_csv(rows, policy=POLICY_ALL)
    assert stats.places == 2
    assert "place:p-h1" in snapshot.records
    assert "place:p-h2" in snapshot.records
    assert snapshot.records["event:e-h1"].refs["place"] == ["place:p-h1"]
    assert snapshot.records["event:e-h2"].refs["place"] == ["place:p-h2"]

    handleless = []
    for handle, given_name, place_name, lat in (
        ("h1", "Ada", "Boston", "42.3"),
        ("h2", "Grace", "  boston  ", "42.3"),
    ):
        handleless.append(
            _row(
                handle=handle,
                gramps_id=f"I{handle[1]}",
                given=given_name,
                birth_event_handle=f"e-{handle}",
                birth_place_handle="",
                birth_place=place_name,
                birth_place_lat=lat,
                birth_place_long="-71.0",
            )
        )
    snapshot, stats = snapshot_from_csv(handleless, policy=POLICY_ALL)
    assert stats.places == 1
    assert len(snapshot.by_type("place")) == 1


def test_shared_event_handles_are_reused_and_conflicts_rejected():
    rows = []
    for handle, given_name in (("h1", "Ada"), ("h2", "Grace")):
        rows.append(
            _row(
                handle=handle,
                gramps_id=f"I{handle[1]}",
                given=given_name,
                birth_event_handle="shared-event",
                birth_place_handle="shared-place",
                birth_place="Boston",
            )
        )
    snapshot, stats = snapshot_from_csv(rows, policy=POLICY_ALL)
    assert stats.events == 1
    assert stats.places == 1
    assert snapshot.records["person:h1"].refs["event_ref_list"] == [
        "event:shared-event"
    ]
    assert snapshot.records["person:h2"].refs["event_ref_list"] == [
        "event:shared-event"
    ]

    for field, value in (
        ("birth_date", "2 JAN 1900"),
        ("birth_description", "different"),
        ("birth_private", "true"),
    ):
        conflicting = [dict(rows[0]), dict(rows[1])]
        conflicting[1][field] = value
        with pytest.raises(CsvError, match="conflicting"):
            snapshot_from_csv(conflicting, policy=POLICY_ALL)


def test_export_surfaces_tree_read_truncation(monkeypatch, tmp_path):
    async def fake_read(gramps, *, scope=None, max_objects=0, progress=None):
        return _snapshot(
            issues=[
                Issue(
                    message="Tree read stopped at diff_max_records (5)",
                    level="warning",
                ),
                Issue(message="Scoped place read failed", level="warning"),
            ]
        )

    monkeypatch.setattr("gramps_mcp.csv_io.read_gramps_tree", fake_read)
    monkeypatch.setenv("GRAMPS_MCP_CONFIG", str(tmp_path / "missing.env"))
    settings = _settings(tmp_path)
    (tmp_path / "imports").mkdir(exist_ok=True)
    ctx = _FakeCtx(settings, {})
    result = anyio.run(
        gramps_export_csv,
        ctx,
        {"include_private": True, "living": "include_all"},
    )
    assert result["truncated"] is True
    assert any("diff_max_records" in warning for warning in result["warnings"])
    assert any("Scoped place" in warning for warning in result["warnings"])


# ---------------------------------------------------------------------------
# Diff/review safety path (no direct writes)


def test_csv_export_compare_round_trip_is_noop_and_read_only(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAMPS_MCP_CONFIG", str(tmp_path / "missing.env"))
    settings = _settings(tmp_path)
    (tmp_path / "imports").mkdir()
    objects = _raw_tree()
    ctx = _FakeCtx(settings, objects)

    exported = anyio.run(
        gramps_export_csv,
        ctx,
        {"include_private": True, "living": "include_all"},
    )
    csv_bytes = exported["csv"].encode("utf-8")
    (tmp_path / "imports" / "people.csv").write_bytes(csv_bytes)

    async def compare():
        return await gramps_compare_csv(
            ctx,
            "people.csv",
            privacy={"include_private": True, "living": "include_all"},
        )

    result = anyio.run(compare)
    assert result["session_id"].startswith("diff_")
    assert result["source"]["kind"] == "csv"
    assert result["source"]["sha256"] == hashlib.sha256(csv_bytes).hexdigest()
    assert result["csv"]["rows_imported"] == 1
    assert result["csv"]["events"] == 1
    assert result["csv"]["places"] == 1
    assert result["stats"]["by_action"] == {"noop": 3}
    assert result["change_count"] == 3

    store = DiffStore(tmp_path / "diffs")
    session = store.get(result["session_id"])
    assert session.source["kind"] == "csv"
    assert session.source["filename"] == "people.csv"
    assert store.read_source(result["session_id"]) == csv_bytes
    assert {change.action for change in store.load_changes(result["session_id"])} == {
        "noop"
    }

    client = ctx.request_context.lifespan_context["client"]
    assert {method for method, _ in client.requests} == {"GET"}


def test_csv_change_becomes_reviewable_conflict_without_tree_mutation(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("GRAMPS_MCP_CONFIG", str(tmp_path / "missing.env"))
    settings = _settings(tmp_path)
    (tmp_path / "imports").mkdir()
    objects = _raw_tree()
    ctx = _FakeCtx(settings, objects)

    exported = anyio.run(
        gramps_export_csv,
        ctx,
        {"include_private": True, "living": "include_all"},
    )
    changed = exported["csv"].replace("Ada,Example", "Ada2,Example")
    assert changed != exported["csv"]
    (tmp_path / "imports" / "people.csv").write_text(changed, encoding="utf-8")

    async def compare():
        return await gramps_compare_csv(
            ctx,
            "people.csv",
            privacy={"include_private": True, "living": "include_all"},
        )

    result = anyio.run(compare)
    assert result["stats"]["by_action"].get("update") == 1

    store = DiffStore(tmp_path / "diffs")
    changes = store.load_changes(result["session_id"])
    update = next(change for change in changes if change.action == "update")
    assert update.object_type == "person"
    assert update.status == "conflict"
    conflicts = store.load_conflicts(result["session_id"])
    assert any(
        conflict.change_id == update.id and conflict.path == "primary_name"
        for conflict in conflicts
    )

    # The source tree was never mutated; the CSV only created local state.
    person = objects["/api/people/"][0]
    assert person["primary_name"]["first_name"] == "Ada"
    client = ctx.request_context.lifespan_context["client"]
    assert {method for method, _ in client.requests} == {"GET"}


# ---------------------------------------------------------------------------
# Fixture provenance


def test_gedcom7_fixtures_and_golden_are_synthetic_cc0():
    fixture_dir = Path("tests/fixtures/gedcom7")
    license_text = (fixture_dir / "licenses/SYNTHETIC-CC0.txt").read_text(
        encoding="utf-8"
    )
    readme_text = (fixture_dir / "README.md").read_text(encoding="utf-8")
    assert "CC0 1.0" in license_text
    assert "public domain" in license_text
    assert "CC0" in readme_text

    for path in sorted((fixture_dir / "files").glob("*.ged")):
        data = path.read_bytes()
        if data.startswith((b"\xff\xfe", b"\xfe\xff")):
            text = data.decode("utf-16", errors="replace")
        else:
            text = data.decode("utf-8", errors="replace")
        assert "SYNTHETIC" in text, path.name

    golden = json.loads(
        (fixture_dir / "golden" / "promoted.json").read_text(encoding="utf-8")
    )
    assert set(golden) == {"person", "family", "source", "place"}

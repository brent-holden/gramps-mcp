from __future__ import annotations

import csv
import io
import json
from types import SimpleNamespace

import anyio
import pytest

from gramps_mcp.csv_io import (
    CSV_COLUMNS,
    CsvError,
    decode_csv,
    detect_delimiter,
    escape_cell,
    export_people_csv,
    format_date,
    gramps_export_csv,
    parse_date_cell,
    read_csv,
    snapshot_from_csv,
    unescape_cell,
)
from gramps_mcp.diff import DiffOptions, compare_snapshots
from gramps_mcp.diff_tools import gramps_compare_csv
from gramps_mcp.gedcom import parse_date
from gramps_mcp.matching import MatchOptions, match_records
from gramps_mcp.privacy import PrivacyPolicy
from gramps_mcp.privacy_mode import ServerPrivacy, privacy_guard
from gramps_mcp.tree_model import (
    CanonicalRecord,
    IdentifierSet,
    Issue,
    TreeSnapshot,
)


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload
        self.headers = {}

    def json(self):
        return self._payload


class _FakeClient:
    def __init__(self, objects):
        self.objects = objects
        self.by_path = {
            f"/api/{kind}/{item['handle']}": item
            for kind, items in (
                ("people", objects.get("/api/people/", [])),
                ("events", objects.get("/api/events/", [])),
                ("places", objects.get("/api/places/", [])),
            )
            for item in items
        }
        self.settings = SimpleNamespace(max_concurrency=4)

    async def get_json(self, path, *, params=None, use_cache=True):
        if path == "/api/transactions/history/":
            return []
        if path.startswith("/api/living/"):
            return {"living": False}
        if path in self.by_path:
            return self.by_path[path]
        return {}

    async def get_response(self, path, *, params=None, use_cache=True):
        if path not in self.by_path:
            raise RuntimeError("not found")
        return _FakeResponse(self.by_path[path])

    async def get_list(self, path, *, params=None, use_cache=True):
        items = self.objects.get(path, [])
        return {"items": items, "total": len(items)}

    async def get_many_json(self, requests, **kwargs):
        return []


class _FakeCtx:
    def __init__(self, settings, objects):
        self.request_context = SimpleNamespace(
            lifespan_context={
                "client": _FakeClient(objects),
                "settings": settings,
            }
        )


def _raw_tree():
    person = {
        "_class": "Person",
        "handle": "h1",
        "gramps_id": "I1",
        "gender": 0,
        "private": False,
        "primary_name": {
            "_class": "Name",
            "first_name": "Ada",
            "surname_list": [{"_class": "Surname", "surname": "Example"}],
            "type": "Birth Name",
        },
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
        "private": False,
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
        "private": False,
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


def test_export_tool_reads_tree_and_returns_csv(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAMPS_MCP_CONFIG", str(tmp_path / "missing.env"))
    settings = SimpleNamespace(
        import_root=tmp_path / "imports",
        media_root=None,
        max_upload_bytes=1024 * 1024,
        diff_max_bytes=1024 * 1024,
        diff_max_records=1000,
        max_concurrency=4,
    )
    (tmp_path / "imports").mkdir()
    ctx = _FakeCtx(settings, _raw_tree())
    result = anyio.run(
        gramps_export_csv,
        ctx,
        {"include_private": True, "living": "include_all"},
    )
    assert result["row_count"] == 1
    assert result["truncated"] is False
    row = read_csv(result["csv"].encode()).rows[0]
    assert row["given"] == "Ada"
    assert row["birth_place"] == "Boston"


def test_compare_csv_tool_creates_reviewable_session(tmp_path, monkeypatch):
    monkeypatch.setenv("GRAMPS_MCP_CONFIG", str(tmp_path / "missing.env"))
    settings = SimpleNamespace(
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
    (tmp_path / "imports").mkdir()
    (tmp_path / "imports" / "people.csv").write_text(
        "handle,gramps_id,given,surname,gender,birth_date,birth_place,private\n"
        "h1,I1,Ada,Example,F,1 JAN 1900,Boston,false\n",
        encoding="utf-8",
    )
    ctx = _FakeCtx(settings, _raw_tree())
    result = anyio.run(gramps_compare_csv, ctx, "people.csv")
    assert result["session_id"].startswith("diff_")
    assert result["source"]["kind"] == "csv"
    assert result["csv"]["rows_imported"] == 1
    assert result["change_count"] >= 0


def _date(value: str):
    return parse_date(value).as_gramps()


def _person(*, private: bool = False) -> CanonicalRecord:
    return CanonicalRecord(
        key="person:h1",
        object_type="person",
        handle="h1",
        gramps_id="I1",
        private=private,
        identifiers=IdentifierSet(gramps_id="I1"),
        data={
            "primary_name": {
                "_class": "Name",
                "first_name": "Ada",
                "surname_list": [{"_class": "Surname", "surname": "Example"}],
                "type": "Birth Name",
            },
            "gender": 0,
            "private": private,
            "event_ref_list": [{"_class": "EventRef", "role": "Primary"}],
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
            "birth_ref_index": 0,
            "death_ref_index": -1,
            "tag_list": [],
        },
        refs={
            "event_ref_list": ["event:e1"],
            "family_list": [],
            "parent_family_list": [],
            "citation_list": [],
            "note_list": [],
            "media_list": [],
            "person_ref_list": [],
        },
        facts={
            "birth": {
                "type": "Birth",
                "date": _date("1 JAN 1900"),
                "place": "Boston",
                "place_key": "place:p1",
            },
            "birth_year": 1900,
        },
    )


def _snapshot(*, private: bool = False) -> TreeSnapshot:
    person = _person(private=private)
    event = CanonicalRecord(
        key="event:e1",
        object_type="event",
        handle="e1",
        private=private,
        data={
            "type": {"_class": "EventType", "string": "Birth"},
            "date": _date("1 JAN 1900"),
            "description": "first child",
            "private": private,
            "attribute_list": [],
            "note_list": [],
            "citation_list": [],
            "media_list": [],
            "tag_list": [],
        },
        refs={
            "place": ["place:p1"],
            "note_list": [],
            "citation_list": [],
            "media_list": [],
        },
        facts={"place": "Boston"},
    )
    place = CanonicalRecord(
        key="place:p1",
        object_type="place",
        handle="p1",
        private=private,
        data={
            "name": {"_class": "PlaceName", "value": "Boston"},
            "title": "Boston",
            "place_type": {"_class": "PlaceType", "string": "City"},
            "lat": "42.3",
            "long": "-71.0",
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
    return TreeSnapshot(
        records={record.key: record for record in (person, event, place)},
        source_kind="gramps",
    )


def test_encoding_and_delimiter_detection():
    text = "given;surname\nAda;Example\n"
    assert decode_csv(text.encode("utf-8")) == (text, "UTF-8")
    assert detect_delimiter(text) == ";"
    assert decode_csv(b"\xff\xfe" + text.encode("utf-16-le"))[1] == "UTF-16"
    assert decode_csv(b"\xef\xbb\xbf" + text.encode("utf-8"))[1] == "UTF-8"
    cp1252 = "given,surname\nJos\xe9,Example\n".encode("cp1252")
    assert decode_csv(cp1252)[1] == "CP1252"
    with pytest.raises(CsvError, match="UTF-32"):
        decode_csv(b"\xff\xfe\x00\x00" + b"\x00" * 20)
    with pytest.raises(CsvError, match="binary"):
        decode_csv(b"given,surname\nA,B\x00\n")


@pytest.mark.parametrize(
    "value",
    [
        "=1+1",
        "+cmd",
        "-2",
        "@sum",
        "  =hidden",
        "safe",
        "'=1",
        "'  =1",
        "'=cmd",
        "'@@",
        "'hello",
        "''",
    ],
)
def test_formula_escaping_round_trip(value):
    escaped = escape_cell(value)
    assert unescape_cell(escaped) == value
    if value.startswith("'"):
        assert escaped.startswith("''")


def test_foreign_csv_apostrophe_literals_are_not_unescaped():
    parsed = read_csv(b"given,surname\n'=1,Example\n")
    assert parsed.rows[0]["given"] == "'=1"
    assert unescape_cell("'hello") == "'hello"
    assert unescape_cell("'") == "'"


def test_native_csv_unescapes_only_its_own_escapes():
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=",", lineterminator="\n")
    writer.writerow(CSV_COLUMNS)
    row = [""] * len(CSV_COLUMNS)
    row[CSV_COLUMNS.index("given")] = escape_cell("=1")
    row[CSV_COLUMNS.index("surname")] = escape_cell("'=1")
    writer.writerow(row)
    parsed = read_csv(buffer.getvalue().encode("utf-8"))
    assert parsed.rows[0]["given"] == "=1"
    assert parsed.rows[0]["surname"] == "'=1"


@pytest.mark.parametrize(
    "value",
    [
        "1 JAN 1900",
        "JAN 1900",
        "1900",
        "ABT 1 JAN 1900",
        "BEF 2 FEB 1731",
        "AFT 2 FEB 1731",
        "BET 1 JAN 1900 AND 2 FEB 1901",
        "FROM 1 JAN 1900 TO 2 FEB 1901",
        "FROM 1 JAN 1900",
        "TO 2 FEB 1901",
        "10 FEB 1731/32",
        "12 MAY 44 BCE",
        "@#DFRENCH_R@ 1 VENDEMIAIRE 1",
        "(unknown date)",
        "EST 1 JAN 1900 (New Year)",
    ],
)
def test_date_cells_round_trip(value):
    parsed = parse_date_cell(value)
    assert parsed is not None
    assert parse_date_cell(format_date(parsed)) == parsed


def test_date_json_fallback_is_lossless():
    # Quality without a modifier has no GEDCOM text form.
    value = {
        "_class": "Date",
        "calendar": 0,
        "dateval": [1, 1, 1900, False],
        "modifier": 0,
        "quality": 1,
    }
    cell = format_date(value)
    assert cell.startswith("{")
    assert parse_date_cell(cell) == value


def test_export_import_round_trip_through_diff():
    current = _snapshot()
    policy = PrivacyPolicy(include_private=True, living="include_all")
    exported = export_people_csv(current, policy=policy)
    assert exported.row_count == 1
    assert not exported.truncated
    parsed = read_csv(exported.text.encode("utf-8"))
    assert parsed.delimiter == ","
    assert list(parsed.rows[0]) == list(CSV_COLUMNS)
    incoming, stats = snapshot_from_csv(parsed.rows, policy=policy)
    assert stats.rows_imported == 1
    assert stats.events == 1
    matches = match_records(incoming, current, options=MatchOptions())
    result = compare_snapshots(
        incoming, current, matches, options=DiffOptions(source_mode="patch")
    )
    assert result.stats["by_action"] == {"noop": 3}


def test_privacy_filters_private_and_living_rows():
    current = _snapshot(private=True)
    policy = PrivacyPolicy(include_private=False, living="include_all")
    assert export_people_csv(current, policy=policy).row_count == 0

    current = _snapshot()
    living_policy = PrivacyPolicy(include_private=True, living="exclude_all")
    assert (
        export_people_csv(
            current, policy=living_policy, living_by_handle={"h1": True}
        ).row_count
        == 0
    )
    name_only = export_people_csv(
        current,
        policy=PrivacyPolicy(include_private=True, living="full_name_only"),
        living_by_handle={"h1": True},
    )
    assert name_only.row_count == 1
    row = read_csv(name_only.text.encode()).rows[0]
    assert row["given"] == "Ada"
    assert row["birth_date"] == ""

    incoming, stats = snapshot_from_csv(
        read_csv(name_only.text.encode()).rows,
        policy=PrivacyPolicy(include_private=True, living="full_name_only"),
    )
    assert stats.rows_imported == 1
    assert stats.events == 0


def test_import_skips_private_and_living_rows():
    current = _snapshot()
    policy = PrivacyPolicy(include_private=True, living="include_all")
    exported = export_people_csv(current, policy=policy)
    rows = read_csv(exported.text.encode()).rows
    rows[0]["private"] = "true"
    rows[0]["birth_date"] = "1 JAN 2020"
    rows[0]["death_date"] = ""
    incoming, stats = snapshot_from_csv(
        rows,
        policy=PrivacyPolicy(include_private=False, living="include_all"),
    )
    assert stats.rows_skipped_private == 1
    assert incoming.records == {}
    incoming, stats = snapshot_from_csv(
        rows,
        policy=PrivacyPolicy(include_private=True, living="exclude_all"),
    )
    assert stats.rows_skipped_living == 1
    assert incoming.records == {}


def test_size_limits_are_enforced():
    current = _snapshot()
    policy = PrivacyPolicy(include_private=True, living="include_all")
    exported = export_people_csv(current, policy=policy, max_bytes=10)
    assert exported.truncated
    assert exported.row_count == 0
    full = export_people_csv(current, policy=policy)
    with pytest.raises(CsvError, match="data rows"):
        read_csv(full.text.encode(), max_rows=0)
    with pytest.raises(CsvError, match="bytes"):
        read_csv(full.text.encode(), max_bytes=4)
    with pytest.raises(CsvError, match="characters"):
        read_csv(full.text.encode(), max_cell_chars=2)


def test_canonical_date_json_is_accepted():
    value = {
        "_class": "Date",
        "calendar": 0,
        "dateval": [1, 1, 1900, False],
        "modifier": 0,
        "quality": 1,
    }
    assert parse_date_cell(json.dumps(value)) == value


def test_private_event_and_place_are_exported_when_policy_allows():
    current = _snapshot()
    current.records["event:e1"].private = True
    current.records["event:e1"].data["private"] = True
    current.records["place:p1"].private = True
    current.records["place:p1"].data["private"] = True
    exported = export_people_csv(
        current,
        policy=PrivacyPolicy(include_private=True, living="include_all"),
    )
    row = read_csv(exported.text.encode()).rows[0]
    assert row["private"] == "false"
    assert row["birth_private"] == "true"
    assert row["birth_date"] == "1 JAN 1900"
    assert row["birth_place"] == "Boston"
    assert row["birth_place_private"] == "true"

    # The same records are omitted for a non-private export.
    restricted = export_people_csv(
        current,
        policy=PrivacyPolicy(include_private=False, living="include_all"),
    )
    row = read_csv(restricted.text.encode()).rows[0]
    assert row["birth_date"] == ""
    assert row["birth_place"] == ""


def test_import_enforces_event_and_place_privacy_flags():
    base = {column: "" for column in CSV_COLUMNS}
    base.update(
        {
            "handle": "h1",
            "given": "Ada",
            "surname": "Example",
            "birth_date": "1 JAN 1900",
            "birth_place": "Boston",
            "birth_place_type": "City",
        }
    )
    private_event = dict(base, birth_private="true")
    snapshot, stats = snapshot_from_csv(
        [private_event],
        policy=PrivacyPolicy(include_private=False, living="include_all"),
    )
    assert stats.events_skipped_private == 1
    assert stats.events == 0
    assert "person:h1" in snapshot.records
    assert snapshot.records["person:h1"].facts.get("birth") is None

    private_place = dict(base, birth_place_private="true")
    snapshot, stats = snapshot_from_csv(
        [private_place],
        policy=PrivacyPolicy(include_private=False, living="include_all"),
    )
    assert stats.places_skipped_private == 1
    assert stats.events == 1
    assert stats.places == 0
    event = snapshot.records["event:person:h1:birt:0"]
    assert event.refs["place"] == []
    assert snapshot.records["person:h1"].facts["birth"]["place"] == ""

    included, stats = snapshot_from_csv(
        [private_place],
        policy=PrivacyPolicy(include_private=True, living="include_all"),
    )
    assert stats.places == 1
    assert included.records["event:person:h1:birt:0"].refs["place"]


def test_distinct_place_handles_with_same_name_do_not_merge():
    rows = []
    for handle, given in (("h1", "Ada"), ("h2", "Grace")):
        row = {column: "" for column in CSV_COLUMNS}
        row.update(
            {
                "handle": handle,
                "given": given,
                "surname": "Example",
                "birth_date": "1 JAN 1900",
                "birth_event_handle": f"e-{handle}",
                "birth_place_handle": f"p-{handle}",
                "birth_place": "Boston",
                "birth_place_lat": "42.3",
                "birth_place_long": "-71.0",
            }
        )
        rows.append(row)
    snapshot, stats = snapshot_from_csv(
        rows,
        policy=PrivacyPolicy(include_private=True, living="include_all"),
    )
    assert stats.places == 2
    assert "place:p-h1" in snapshot.records
    assert "place:p-h2" in snapshot.records
    assert snapshot.records["event:e-h1"].refs["place"] == ["place:p-h1"]
    assert snapshot.records["event:e-h2"].refs["place"] == ["place:p-h2"]


def test_shared_event_handle_is_reused_not_rejected():
    rows = []
    for handle, given in (("h1", "Ada"), ("h2", "Grace")):
        row = {column: "" for column in CSV_COLUMNS}
        row.update(
            {
                "handle": handle,
                "given": given,
                "surname": "Example",
                "birth_date": "1 JAN 1900",
                "birth_event_handle": "shared-event",
                "birth_place_handle": "shared-place",
                "birth_place": "Boston",
            }
        )
        rows.append(row)
    snapshot, stats = snapshot_from_csv(
        rows,
        policy=PrivacyPolicy(include_private=True, living="include_all"),
    )
    assert stats.events == 1
    assert stats.places == 1
    assert snapshot.records["person:h1"].refs["event_ref_list"] == [
        "event:shared-event"
    ]
    assert snapshot.records["person:h2"].refs["event_ref_list"] == [
        "event:shared-event"
    ]

    conflicting = [dict(rows[0]), dict(rows[1])]
    conflicting[1]["birth_date"] = "2 JAN 1900"
    with pytest.raises(CsvError, match="conflicting"):
        snapshot_from_csv(
            conflicting,
            policy=PrivacyPolicy(include_private=True, living="include_all"),
        )


def test_strict_mode_export_forces_exclude_all(monkeypatch, tmp_path):
    async def fake_prime(ctx, handles, *, limit=200):
        return None

    async def fake_living(ctx, handle, policy):
        return True, {"living": True, "known": True}

    monkeypatch.setattr("gramps_mcp.csv_io.prime_living", fake_prime)
    monkeypatch.setattr("gramps_mcp.csv_io.resolve_living_status", fake_living)
    monkeypatch.setenv("GRAMPS_MCP_CONFIG", str(tmp_path / "missing.env"))
    settings = SimpleNamespace(
        import_root=tmp_path / "imports",
        media_root=None,
        max_upload_bytes=1024 * 1024,
        diff_max_bytes=1024 * 1024,
        diff_max_records=1000,
        max_concurrency=4,
    )
    (tmp_path / "imports").mkdir()
    ctx = _FakeCtx(settings, _raw_tree())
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


@pytest.mark.parametrize(
    "mode",
    ["full_name_only", "last_name_only", "initials", "replace_complete_name"],
)
def test_private_living_export_preserves_private_flag(mode):
    current = _snapshot()
    current.records["person:h1"].private = True
    current.records["person:h1"].data["private"] = True
    exported = export_people_csv(
        current,
        policy=PrivacyPolicy(include_private=True, living=mode),
        living_by_handle={"h1": True},
    )
    row = read_csv(exported.text.encode()).rows[0]
    assert row["private"] == "true"

    _, stats = snapshot_from_csv(
        read_csv(exported.text.encode()).rows,
        policy=PrivacyPolicy(include_private=False, living="include_all"),
    )
    assert stats.rows_skipped_private == 1

    imported, _ = snapshot_from_csv(
        read_csv(exported.text.encode()).rows,
        policy=PrivacyPolicy(include_private=True, living="include_all"),
    )
    assert imported.records["person:h1"].private is True


def test_large_cell_within_documented_limit_round_trips():
    current = _snapshot()
    long_name = "A" * 200_000
    current.records["person:h1"].data["primary_name"]["first_name"] = long_name
    exported = export_people_csv(
        current,
        policy=PrivacyPolicy(include_private=True, living="include_all"),
    )
    assert exported.truncated is False
    parsed = read_csv(exported.text.encode())
    assert parsed.rows[0]["given"] == long_name


def test_undefined_cp1252_bytes_raise_csv_error():
    with pytest.raises(CsvError, match="CP1252"):
        decode_csv(b"given,surname\nJos\x81e,Example\n")


def test_large_cell_semicolon_delimiter_is_detected():
    data = b"given;surname\n" + b"A" * 200_000 + b";Example\n"
    parsed = read_csv(data)
    assert parsed.delimiter == ";"
    assert parsed.rows[0]["given"] == "A" * 200_000


def test_export_truncates_cells_over_the_configured_limit():
    current = _snapshot()
    current.records["person:h1"].data["primary_name"]["first_name"] = "A" * 2000
    exported = export_people_csv(
        current,
        policy=PrivacyPolicy(include_private=True, living="include_all"),
        max_cell_chars=1000,
    )
    assert exported.truncated is True
    assert any("cell limit" in warning for warning in exported.warnings)
    parsed = read_csv(exported.text.encode(), max_cell_chars=1000)
    assert parsed.rows[0]["given"] == "A" * 1000


@pytest.mark.parametrize("prefix", ["=", "+", "-", "@", "'"])
@pytest.mark.parametrize("limit", [1000, 1_000_000])
def test_formula_cells_at_the_limit_round_trip(prefix, limit):
    current = _snapshot()
    value = prefix + "A" * (limit - len(prefix))
    current.records["person:h1"].data["primary_name"]["first_name"] = value
    exported = export_people_csv(
        current,
        policy=PrivacyPolicy(include_private=True, living="include_all"),
        max_cell_chars=limit,
    )
    assert exported.truncated is False
    parsed = read_csv(exported.text.encode(), max_cell_chars=limit)
    assert parsed.rows[0]["given"] == value


@pytest.mark.parametrize("limit", [1000, 1_000_000])
def test_over_limit_canonical_date_json_is_replaced_not_corrupted(limit):
    current = _snapshot()
    current.records["event:e1"].data["date"] = {
        "_class": "Date",
        "calendar": 0,
        "dateval": [1, 1, 1900, False],
        "modifier": 0,
        "quality": 1,
        "text": "A" * (limit + 100),
    }
    exported = export_people_csv(
        current,
        policy=PrivacyPolicy(include_private=True, living="include_all"),
        max_cell_chars=limit,
    )
    assert exported.truncated is True
    assert any("cell limit" in warning for warning in exported.warnings)
    parsed = read_csv(exported.text.encode(), max_cell_chars=limit)
    incoming, _ = snapshot_from_csv(
        parsed.rows,
        policy=PrivacyPolicy(include_private=True, living="include_all"),
    )
    event = next(record for record in incoming.by_type("event"))
    assert event.data["date"] is None


def test_csv_module_field_limit_errors_become_csv_errors():
    data = b"given,surname\n" + b"A" * 300_000 + b",Example\n"
    with pytest.raises(CsvError, match="Invalid CSV"):
        read_csv(data, max_cell_chars=200_000)


def test_export_surfaces_tree_read_truncation(monkeypatch, tmp_path):
    async def fake_read(gramps, *, scope=None, max_objects=0, progress=None):
        return TreeSnapshot(
            records={},
            source_kind="gramps",
            issues=[
                Issue(
                    message="Tree read stopped at diff_max_records (5)",
                    level="warning",
                )
            ],
        )

    monkeypatch.setattr("gramps_mcp.csv_io.read_gramps_tree", fake_read)
    monkeypatch.setenv("GRAMPS_MCP_CONFIG", str(tmp_path / "missing.env"))
    settings = SimpleNamespace(
        import_root=tmp_path / "imports",
        media_root=None,
        max_upload_bytes=1024 * 1024,
        diff_max_bytes=1024 * 1024,
        diff_max_records=5,
        max_concurrency=4,
    )
    (tmp_path / "imports").mkdir()
    ctx = _FakeCtx(settings, {})
    result = anyio.run(
        gramps_export_csv,
        ctx,
        {"include_private": True, "living": "include_all"},
    )
    assert result["truncated"] is True
    assert any("diff_max_records" in warning for warning in result["warnings"])
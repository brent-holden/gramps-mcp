"""Independent WS9b tests for DNA/segment import.

All data in this module is synthetic.  These tests intentionally exercise the
public parser/planning/apply surface independently of the production test
module, with extra attention to provenance durability, read bounds, and
journal/undo safety.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from gramps_mcp.client import GrampsClient
from gramps_mcp.config import Settings
from gramps_mcp.dna_import import (
    DnaFormatError,
    DnaImportError,
    DnaParseError,
    apply_dna_import,
    build_dna_import_plan,
    detect_dna_format,
    parse_dna_import,
    read_dna_import,
    supported_formats,
)
from gramps_mcp.write_journal import TreeIdentity, WriteJournalStore
from gramps_mcp.write_safety import gramps_undo_write_batch

# ---------------------------------------------------------------------------
# Synthetic vendor fixtures (fabricated people/kits/coordinates only).

ANCESTRY_SEGMENTS = (
    "Name,Match Name,Chromosome,Start Location,End Location,Centimorgans,SNPs\n"
    "Synthetic Owner,Synthetic Match Alpha,7,1000000,2000000,12.5,520\n"
    "Synthetic Owner,Synthetic Match Alpha,8,3000000,4000000,8.25,310\n"
    "Synthetic Owner,Synthetic Match Beta,1,500000,900000,4.0,140\n"
)
MYHERITAGE_SEGMENTS = (
    "DNA Match Name,Chromosome,Start Location,End Location,Shared cM,SNPs\n"
    "Synthetic Match Gamma,2,1200000,2200000,6.75,260\n"
    "Synthetic Match Gamma,X,4000000,5000000,3.5,120\n"
)
FTDNA_SEGMENTS = (
    "Match Name,Chromosome,Start Location,End Location,Centimorgans,"
    "Matching SNPs\n"
    "Synthetic Match Delta,3,250000,750000,9.1,410\n"
)
GEDMATCH_SEGMENTS = (
    "Kit1,Kit2,Name,Chromosome,Start,End,cM,SNPs\n"
    "SYNTH0001,SYNTH0002,Synthetic Match Epsilon,4,1000,9000,3.2,95\n"
)
ANCESTRY_MATCHES = (
    "Name,Starred,Note,Common Ancestors,Shared DNA,Shared Segments,"
    "Relationship,User ID,Tree URL,Tree Type\n"
    "Synthetic Match Zeta,,, ,123 cM,4,Third cousin,SYNTH-ZETA,,\n"
)
MYHERITAGE_MATCHES = (
    "Name,Total Shared cM,Shared Segments,Relationship\n"
    "Synthetic Match Eta,45.6,3,Second cousin\n"
)
TWENTY_THREE_AND_ME_MATCHES = (
    "Display Name,Predicted Relationship,% DNA Shared,# DNA Segments Shared,"
    "Maternal Side,Paternal Side,# Longest Segment (cM),Note,Link\n"
    "Synthetic Match Theta,Distant,0.78,2,,,12.3,,\n"
)

FORMAT_CASES = [
    ("ancestry_segments", ANCESTRY_SEGMENTS, 2, 3),
    ("myheritage_segments", MYHERITAGE_SEGMENTS, 1, 2),
    ("ftdna_segments", FTDNA_SEGMENTS, 1, 1),
    ("gedmatch_segments", GEDMATCH_SEGMENTS, 1, 1),
    ("ancestry_matches", ANCESTRY_MATCHES, 1, 0),
    ("myheritage_matches", MYHERITAGE_MATCHES, 1, 0),
    ("23andme_matches", TWENTY_THREE_AND_ME_MATCHES, 1, 0),
]


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# Parsing and provenance.


@pytest.mark.parametrize(
    ("format_id", "text", "match_count", "segment_count"),
    FORMAT_CASES,
)
def test_documented_formats_parse_with_full_provenance(
    format_id: str, text: str, match_count: int, segment_count: int
) -> None:
    data = text.encode("utf-8")
    assert detect_dna_format(data) == format_id

    imported = parse_dna_import(data, filename=f"{format_id}.csv")
    provenance = imported.provenance

    assert provenance.format == format_id
    assert provenance.source_sha256 == _sha256(data)
    assert provenance.source_hash == provenance.source_sha256
    assert provenance.source_file_hash == provenance.source_sha256
    assert provenance.hash == provenance.source_sha256
    assert provenance.import_batch.startswith("imp_")
    assert provenance.batch_id == provenance.import_batch
    assert provenance.source_name == f"{format_id}.csv"
    assert provenance.byte_count == len(data)
    assert provenance.encoding == "UTF-8"
    assert provenance.delimiter == ","
    assert provenance.parser_version
    assert len(imported.matches) == match_count
    assert len(imported.segments) == segment_count

    payload = imported.to_dict()
    assert payload["provenance"]["format"] == format_id
    assert payload["provenance"]["source_sha256"] == _sha256(data)
    assert payload["stats"] == {
        "matches": match_count,
        "segments": segment_count,
    }
    assert json.loads(imported.to_json())["provenance"]["import_batch"] == (
        provenance.import_batch
    )


def test_segment_values_and_match_aggregation() -> None:
    imported = parse_dna_import(ANCESTRY_SEGMENTS)
    first = imported.segments[0]
    assert first.chromosome == "7"
    assert (first.start, first.end, first.stop) == (1_000_000, 2_000_000, 2_000_000)
    assert first.centimorgans == first.cM == 12.5
    assert first.snps == first.SNPs == 520
    assert first.match_name == "Synthetic Match Alpha"
    assert first.source_row == 2

    by_name = {match.name: match for match in imported.matches}
    alpha = by_name["Synthetic Match Alpha"]
    assert alpha.total_cm == 20.75
    assert alpha.shared_segments == 2
    assert alpha.segment_count == 2
    assert alpha.longest_cm == 12.5
    assert len(alpha.segments) == 2
    assert by_name["Synthetic Match Beta"].total_cm == 4.0


def test_match_list_values() -> None:
    ancestry = parse_dna_import(ANCESTRY_MATCHES).matches[0]
    assert ancestry.name == "Synthetic Match Zeta"
    assert ancestry.match_id == "SYNTH-ZETA"
    assert ancestry.total_cm == 123.0
    assert ancestry.shared_segments == 4
    assert ancestry.relationship == "Third cousin"

    myheritage = parse_dna_import(MYHERITAGE_MATCHES).matches[0]
    assert myheritage.total_cm == 45.6
    assert myheritage.relationship == "Second cousin"

    twenty_three = parse_dna_import(TWENTY_THREE_AND_ME_MATCHES).matches[0]
    assert twenty_three.name == "Synthetic Match Theta"
    assert twenty_three.shared_percent == 0.78
    assert twenty_three.shared_segments == 2
    assert twenty_three.longest_cm == 12.3
    assert twenty_three.relationship == "Distant"


def test_vendor_aliases_and_explicit_formats_disambiguate() -> None:
    assert (
        parse_dna_import(ANCESTRY_SEGMENTS, format="ancestry").provenance.format
        == "ancestry_segments"
    )
    assert (
        parse_dna_import(ANCESTRY_MATCHES, format="ancestry").provenance.format
        == "ancestry_matches"
    )
    assert (
        parse_dna_import(MYHERITAGE_SEGMENTS, format="myheritage").provenance.format
        == "myheritage_segments"
    )
    assert (
        parse_dna_import(MYHERITAGE_MATCHES, format="myheritage").provenance.format
        == "myheritage_matches"
    )


def test_import_batch_is_deterministic_and_format_scoped() -> None:
    data = FTDNA_SEGMENTS.encode()
    first = parse_dna_import(data)
    second = parse_dna_import(data)
    assert first.import_batch == second.import_batch

    other_format = parse_dna_import(data, format="ancestry_segments")
    assert other_format.import_batch != first.import_batch

    explicit = parse_dna_import(data, import_batch="synthetic_batch-1")
    assert explicit.import_batch == "synthetic_batch-1"
    with pytest.raises(DnaImportError):
        parse_dna_import(data, import_batch="not valid!")


def test_case_insensitive_headers_and_tab_delimiter() -> None:
    text = (
        "MATCH NAME\tCHROMOSOME\tSTART LOCATION\tEND LOCATION\t"
        "CENTIMORGANS\tMATCHING SNPS\n"
        "Synthetic Tab Match\tchr07\t10\t20\t1.5\t42\n"
    )
    imported = parse_dna_import(text)
    assert imported.provenance.format == "ftdna_segments"
    assert imported.provenance.delimiter == "\t"
    assert imported.segments[0].chromosome == "7"
    assert imported.segments[0].snps == 42


def test_unknown_duplicate_and_empty_headers_are_rejected() -> None:
    with pytest.raises(DnaFormatError):
        detect_dna_format("foo,bar,baz\n1,2,3\n")
    with pytest.raises(DnaFormatError, match="duplicate"):
        detect_dna_format("Chromosome,Chromosome,Start,End\n1,1,10,20\n")
    with pytest.raises(DnaImportError):
        parse_dna_import("")


def test_strict_and_lenient_malformed_rows() -> None:
    text = (
        "Match Name,Chromosome,Start Location,End Location,Centimorgans,SNPs\n"
        "Synthetic Bad Bounds,1,900,100,5.0,10\n"
        "Synthetic Good,2,100,200,3.0,20\n"
    )
    with pytest.raises(DnaParseError):
        parse_dna_import(text)
    lenient = parse_dna_import(text, strict=False)
    assert len(lenient.segments) == 1
    assert lenient.segments[0].match_name == "Synthetic Good"
    assert len(lenient.warnings) == 1


def test_row_bound_is_enforced() -> None:
    rows = ["Match Name,Chromosome,Start Location,End Location,Centimorgans,SNPs"]
    rows.extend(
        f"Synthetic {index},1,{index},{index + 10},1.0,10" for index in range(1, 8)
    )
    text = "\n".join(rows) + "\n"
    with pytest.raises(DnaImportError, match="rows"):
        parse_dna_import(text, max_rows=3)
    assert len(parse_dna_import(text, max_rows=7).segments) == 7


# ---------------------------------------------------------------------------
# Segment/match-list disambiguation.


MIXED_SEGMENT_AND_MATCH_HEADER = (
    "Name,Match Name,Chromosome,Start Location,End Location,Centimorgans,SNPs,"
    "Shared DNA,Relationship\n"
    "Synthetic Owner,Synthetic Match Alpha,7,1000000,2000000,12.5,520,"
    "123 cM,Third cousin\n"
)


def test_ambiguous_header_is_rejected_without_explicit_format() -> None:
    with pytest.raises(DnaFormatError, match="Ambiguous"):
        detect_dna_format(MIXED_SEGMENT_AND_MATCH_HEADER)
    with pytest.raises(DnaFormatError, match="Ambiguous"):
        parse_dna_import(MIXED_SEGMENT_AND_MATCH_HEADER)


def test_ancestry_segment_shape_with_match_columns_parses_as_segments() -> None:
    imported = parse_dna_import(
        MIXED_SEGMENT_AND_MATCH_HEADER, format="ancestry_segments"
    )
    assert imported.provenance.format == "ancestry_segments"
    assert len(imported.segments) == 1
    assert imported.segments[0].chromosome == "7"
    # The segment cM column wins; the match-list "Shared DNA" column is raw.
    assert imported.matches[0].total_cm == 12.5


def test_explicit_match_format_parses_same_header_as_match_list() -> None:
    imported = parse_dna_import(
        MIXED_SEGMENT_AND_MATCH_HEADER, format="ancestry_matches"
    )
    assert imported.provenance.format == "ancestry_matches"
    assert imported.segments == ()
    assert len(imported.matches) == 1
    assert imported.matches[0].total_cm == 123.0
    assert imported.matches[0].relationship == "Third cousin"


def test_segment_only_headers_are_not_ambiguous() -> None:
    # MyHeritage segment exports have "DNA Match Name" but no match-list
    # columns, so detection must remain unambiguous.
    assert detect_dna_format(MYHERITAGE_SEGMENTS) == "myheritage_segments"
    assert detect_dna_format(GEDMATCH_SEGMENTS) == "gedmatch_segments"
    assert detect_dna_format(FTDNA_SEGMENTS) == "ftdna_segments"


# ---------------------------------------------------------------------------
# Bounded reads.


def test_oversized_path_is_rejected_before_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "huge.csv"
    path.write_bytes(b"x" * 4096)

    def fail_open(self: Path, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("oversized input must be rejected before open()")

    monkeypatch.setattr(Path, "open", fail_open)
    with pytest.raises(DnaImportError, match="limit"):
        parse_dna_import(path, max_bytes=1024)
    with pytest.raises(DnaImportError, match="limit"):
        read_dna_import(path, max_bytes=1024)
    with pytest.raises(DnaImportError, match="limit"):
        read_dna_import(path, root=tmp_path, max_bytes=1024)


def test_exact_byte_boundary_is_accepted(tmp_path: Path) -> None:
    data = FTDNA_SEGMENTS.encode()
    path = tmp_path / "exact.csv"
    path.write_bytes(data)
    assert parse_dna_import(path, max_bytes=len(data)).provenance.byte_count == len(
        data
    )
    assert read_dna_import(path, max_bytes=len(data)).provenance.byte_count == len(data)
    with pytest.raises(DnaImportError, match="limit"):
        parse_dna_import(path, max_bytes=len(data) - 1)
    with pytest.raises(DnaImportError, match="limit"):
        read_dna_import(path, max_bytes=len(data) - 1)


def test_read_is_confined_to_root(tmp_path: Path) -> None:
    root = tmp_path / "imports"
    root.mkdir()
    (root / "ok.csv").write_text(FTDNA_SEGMENTS, encoding="utf-8")
    outside = tmp_path / "outside.csv"
    outside.write_text(FTDNA_SEGMENTS, encoding="utf-8")

    assert read_dna_import("ok.csv", root=root).provenance.format == "ftdna_segments"
    with pytest.raises(DnaImportError):
        read_dna_import("../outside.csv", root=root)
    with pytest.raises(DnaImportError):
        read_dna_import(outside, root=root)
    with pytest.raises(DnaImportError):
        read_dna_import("missing.csv", root=root)


# ---------------------------------------------------------------------------
# Plans and per-person notes.


def test_plan_is_deterministic_and_embeds_provenance() -> None:
    imported = parse_dna_import(ANCESTRY_SEGMENTS, filename="ancestry.csv")
    first = build_dna_import_plan(imported, target_person_handle="personA")
    second = build_dna_import_plan(imported, target_person_handle="personA")
    assert first.note_handles == second.note_handles
    assert first.provenance.to_dict() == imported.provenance.to_dict()
    assert first.dry_run is True

    text = first.notes[0]["text"]["string"]
    assert imported.provenance.format in text
    assert imported.provenance.source_sha256 in text
    assert imported.provenance.import_batch in text
    body = text.split("---BEGIN DNA IMPORT---\n", 1)[1].rsplit(
        "\n---END DNA IMPORT---", 1
    )[0]
    assert json.loads(body)["provenance"]["source_sha256"] == (
        imported.provenance.source_sha256
    )
    assert first.notes[0]["private"] is True
    assert first.to_dict()["operation"] == "attach_dna_notes"


def test_same_source_for_two_people_has_distinct_notes() -> None:
    imported = parse_dna_import(FTDNA_SEGMENTS)
    plan_a = build_dna_import_plan(imported, target_person_handle="personA")
    plan_b = build_dna_import_plan(imported, target_person_handle="personB")
    assert plan_a.note_handles != plan_b.note_handles
    assert set(plan_a.note_handles).isdisjoint(plan_b.note_handles)
    # Same person + same source remains deterministic.
    assert (
        plan_a.note_handles
        == build_dna_import_plan(imported, target_person_handle="personA").note_handles
    )


def test_plan_rejects_bad_handles_and_note_limits() -> None:
    imported = parse_dna_import(FTDNA_SEGMENTS)
    with pytest.raises(DnaImportError):
        build_dna_import_plan(imported, target_person_handle="bad handle!")
    with pytest.raises(DnaImportError):
        build_dna_import_plan(
            imported, target_person_handle="personA", max_note_chars=3_999
        )


def test_large_import_splits_into_multiple_notes() -> None:
    rows = ["Match Name,Chromosome,Start Location,End Location,Centimorgans,SNPs"]
    rows.extend(
        f"Synthetic Match {index:03d} With A Long Name,1,{index * 10},"
        f"{index * 10 + 5},1.25,100"
        for index in range(1, 120)
    )
    imported = parse_dna_import("\n".join(rows) + "\n")
    plan = build_dna_import_plan(
        imported, target_person_handle="personA", max_note_chars=4_000
    )
    assert len(plan.notes) > 1
    assert len(set(plan.note_handles)) == len(plan.note_handles)
    assert any("split across" in warning for warning in plan.warnings)
    for index, note in enumerate(plan.notes, start=1):
        text = note["text"]["string"]
        header = json.loads(text.split("\n", 1)[1].split("\n", 1)[0])
        assert header["part"] == index
        assert header["parts"] == len(plan.notes)
        assert header["provenance"]["source_sha256"] == imported.source_sha256


# ---------------------------------------------------------------------------
# Journaled apply/undo with a fake Gramps Web API.


class _FakeDnaGramps:
    def __init__(self) -> None:
        self.people: dict[str, dict[str, Any]] = {}
        self.notes: dict[str, dict[str, Any]] = {}
        self.requests: list[tuple[str, str, Any]] = []

    def add_person(self, handle: str) -> None:
        self.people[handle] = {
            "_class": "Person",
            "handle": handle,
            "gramps_id": f"I-{handle}",
            "note_list": [],
            "primary_name": {"first_name": "Synthetic"},
        }

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        method = request.method
        body = None
        if request.content:
            try:
                body = json.loads(request.content)
            except json.JSONDecodeError:
                body = request.content
        self.requests.append((method, path, body))
        if path in {"/api/token/", "/api/token/refresh/"}:
            return httpx.Response(200, json={"access_token": "a", "refresh_token": "r"})
        if path == "/api/transactions/history/":
            return httpx.Response(200, json=[])
        if path.startswith("/api/transactions/history/"):
            return httpx.Response(200, json={})
        if path == "/api/backups/":
            return httpx.Response(200, json=[])
        if path.startswith("/api/people/"):
            handle = path.rsplit("/", 1)[-1]
            if method == "GET":
                person = self.people.get(handle)
                if person is None:
                    return httpx.Response(404, json={"error": "missing"})
                return httpx.Response(
                    200, json=person, headers={"ETag": f'"{handle}-etag"'}
                )
            if method == "PUT":
                assert isinstance(body, dict)
                self.people[handle] = body
                return httpx.Response(200, json=[body])
        if path == "/api/notes/" and method == "POST":
            assert isinstance(body, dict)
            self.notes[body["handle"]] = body
            return httpx.Response(200, json=[body])
        if path.startswith("/api/notes/"):
            handle = path.rsplit("/", 1)[-1]
            if method == "GET":
                note = self.notes.get(handle)
                if note is None:
                    return httpx.Response(404, json={"error": "missing"})
                return httpx.Response(
                    200, json=note, headers={"ETag": f'"{handle}-etag"'}
                )
            if method == "DELETE":
                self.notes.pop(handle, None)
                return httpx.Response(200, json={})
        return httpx.Response(404, json={"error": f"unhandled {method} {path}"})


def _journal_ctx(
    tmp_path: Path,
    mock: _FakeDnaGramps,
    monkeypatch: pytest.MonkeyPatch,
) -> Any:
    monkeypatch.setenv("GRAMPS_MCP_CONFIG", str(tmp_path / "missing.env"))
    monkeypatch.setenv("GRAMPS_MCP_JOURNAL_DIR", str(tmp_path / "journal"))
    monkeypatch.setenv("GRAMPS_MCP_WRITE_JOURNAL", "true")
    monkeypatch.setenv("GRAMPS_MCP_ENABLE_WRITES", "true")
    monkeypatch.setenv("GRAMPS_MCP_WRITE_AUTO_BACKUP", "off")
    settings = Settings(
        api_url="http://gramps.test",
        username="user",
        password="pass",
        cache_ttl=0,
        review_actor="tester",
        review_dir=tmp_path / "reviews",
        diff_dir=tmp_path / "diffs",
        data_dir=tmp_path / "data",
        semantic_tree_id="tree1",
    )
    client = GrampsClient(settings, transport=httpx.MockTransport(mock.handler))
    store = WriteJournalStore(tmp_path / "journal")
    ctx = SimpleNamespace(
        request_context=SimpleNamespace(
            lifespan_context={
                "client": client,
                "settings": settings,
                "journal_store": store,
                "tree_identity": TreeIdentity(
                    api_url="http://gramps.test",
                    account_id="user",
                    tree_id="tree1",
                    tree_identity_verified=True,
                ),
                "server_config": {
                    "writes_enabled": True,
                    "admin_enabled": True,
                },
            }
        )
    )

    async def report_progress(*args: Any) -> None:
        return None

    ctx.report_progress = report_progress
    return ctx


@pytest.mark.anyio
async def test_dry_run_and_missing_confirmation_make_no_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock = _FakeDnaGramps()
    mock.add_person("personA")
    ctx = _journal_ctx(tmp_path, mock, monkeypatch)
    plan = build_dna_import_plan(
        parse_dna_import(FTDNA_SEGMENTS), target_person_handle="personA"
    )

    dry = await apply_dna_import(ctx, plan)
    assert dry["dry_run"] is True
    assert dry["note_handles"] == list(plan.note_handles)
    assert mock.requests == []

    with pytest.raises(DnaImportError, match="confirm=true"):
        await apply_dna_import(ctx, plan, dry_run=False, confirm=False)
    assert mock.requests == []


@pytest.mark.anyio
async def test_apply_requires_active_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock = _FakeDnaGramps()
    mock.add_person("personA")
    ctx = _journal_ctx(tmp_path, mock, monkeypatch)
    plan = build_dna_import_plan(
        parse_dna_import(FTDNA_SEGMENTS), target_person_handle="personA"
    )
    monkeypatch.setenv("GRAMPS_MCP_WRITE_JOURNAL", "false")
    with pytest.raises(DnaImportError, match="write journal"):
        await apply_dna_import(ctx, plan, dry_run=False, confirm=True)
    assert mock.requests == []
    assert mock.notes == {}


@pytest.mark.anyio
async def test_provenance_survives_journal_apply_and_undo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock = _FakeDnaGramps()
    mock.add_person("personA")
    mock.add_person("personB")
    ctx = _journal_ctx(tmp_path, mock, monkeypatch)
    store = ctx.request_context.lifespan_context["journal_store"]

    imported = parse_dna_import(FTDNA_SEGMENTS, filename="ftdna.csv")
    plan_a = build_dna_import_plan(imported, target_person_handle="personA")
    plan_b = build_dna_import_plan(imported, target_person_handle="personB")
    assert plan_a.note_handles != plan_b.note_handles

    result_a = await apply_dna_import(ctx, plan_a, dry_run=False, confirm=True)
    await apply_dna_import(ctx, plan_b, dry_run=False, confirm=True)
    assert len(mock.notes) == 2
    assert set(mock.people["personA"]["note_list"]) == set(plan_a.note_handles)
    assert set(mock.people["personB"]["note_list"]) == set(plan_b.note_handles)

    batch = store.load_batch(result_a["write_batch_id"])
    assert batch.status == "applied"
    assert batch.import_batch == imported.import_batch
    assert batch.provenance is not None
    assert batch.provenance["format"] == "ftdna_segments"
    assert batch.provenance["source_sha256"] == imported.source_sha256
    assert batch.provenance["import_batch"] == imported.import_batch
    assert batch.references["import_batch"] == imported.import_batch
    assert batch.references["provenance"]["source_hash"] == imported.source_sha256
    assert any(
        event.event == "import_provenance" for event in store.read_events(batch.id)
    )

    # Re-importing the same source to the same person is idempotent.
    replay = await apply_dna_import(ctx, plan_a, dry_run=False, confirm=True)
    assert replay["created_notes"] == []
    assert replay["reused_notes"] == list(plan_a.note_handles)
    assert len(mock.notes) == 2

    # Undo only person A; person B's note and note_list must survive.
    await gramps_undo_write_batch(
        ctx, result_a["write_batch_id"], dry_run=False, confirm=True
    )
    assert plan_a.note_handles[0] not in mock.notes
    assert plan_b.note_handles[0] in mock.notes
    assert mock.people["personA"]["note_list"] == []
    assert mock.people["personB"]["note_list"] == list(plan_b.note_handles)

    # The journal entry remains reviewable after undo.
    undone = store.load_batch(result_a["write_batch_id"])
    assert undone.status == "undone"
    assert undone.import_batch == imported.import_batch
    assert undone.provenance is not None
    assert undone.provenance["source_sha256"] == imported.source_sha256


@pytest.mark.anyio
async def test_apply_merges_with_current_note_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock = _FakeDnaGramps()
    mock.add_person("personA")
    ctx = _journal_ctx(tmp_path, mock, monkeypatch)
    plan = build_dna_import_plan(
        parse_dna_import(FTDNA_SEGMENTS), target_person_handle="personA"
    )
    mock.people["personA"]["note_list"] = ["preexisting_note"]

    await apply_dna_import(ctx, plan, dry_run=False, confirm=True)
    assert mock.people["personA"]["note_list"][0] == "preexisting_note"
    assert set(plan.note_handles) <= set(mock.people["personA"]["note_list"])


@pytest.mark.anyio
async def test_conflicting_existing_note_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock = _FakeDnaGramps()
    mock.add_person("personA")
    ctx = _journal_ctx(tmp_path, mock, monkeypatch)
    plan = build_dna_import_plan(
        parse_dna_import(FTDNA_SEGMENTS), target_person_handle="personA"
    )
    await apply_dna_import(ctx, plan, dry_run=False, confirm=True)

    handle = plan.note_handles[0]
    mock.notes[handle] = {
        **mock.notes[handle],
        "text": {"_class": "StyledText", "string": "tampered"},
    }
    with pytest.raises(DnaImportError, match="different content"):
        await apply_dna_import(ctx, plan, dry_run=False, confirm=True)
    assert len(mock.notes) == 1


@pytest.mark.anyio
async def test_multipart_apply_and_undo_removes_all_notes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock = _FakeDnaGramps()
    mock.add_person("personA")
    ctx = _journal_ctx(tmp_path, mock, monkeypatch)

    rows = ["Match Name,Chromosome,Start Location,End Location,Centimorgans,SNPs"]
    rows.extend(
        f"Synthetic Match {index:03d} With A Long Name,1,{index * 10},"
        f"{index * 10 + 5},1.25,100"
        for index in range(1, 120)
    )
    imported = parse_dna_import("\n".join(rows) + "\n")
    plan = build_dna_import_plan(
        imported, target_person_handle="personA", max_note_chars=4_000
    )
    assert len(plan.notes) > 1

    result = await apply_dna_import(ctx, plan, dry_run=False, confirm=True)
    assert set(mock.people["personA"]["note_list"]) == set(plan.note_handles)
    assert set(mock.notes) == set(plan.note_handles)

    await gramps_undo_write_batch(
        ctx, result["write_batch_id"], dry_run=False, confirm=True
    )
    assert mock.notes == {}
    assert mock.people["personA"]["note_list"] == []


def test_supported_format_catalog_is_complete() -> None:
    formats = supported_formats()
    assert set(formats) == {case[0] for case in FORMAT_CASES}
    assert all(item["description"] for item in formats.values())
    assert {item["kind"] for item in formats.values()} == {"segments", "matches"}

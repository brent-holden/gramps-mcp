"""Production tests for WS9b DNA import (synthetic fixtures only)."""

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

FIXTURES = Path(__file__).parent / "fixtures" / "dna"


def _bytes(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


@pytest.mark.parametrize(
    ("filename", "format_id", "matches", "segments"),
    [
        ("ancestry_segments.csv", "ancestry_segments", 2, 3),
        ("myheritage_segments.csv", "myheritage_segments", 1, 2),
        ("ftdna_segments.csv", "ftdna_segments", 1, 1),
        ("gedmatch_segments.csv", "gedmatch_segments", 1, 1),
        ("ancestry_matches.csv", "ancestry_matches", 1, 0),
        ("myheritage_matches.csv", "myheritage_matches", 1, 0),
        ("23andme_matches.csv", "23andme_matches", 1, 0),
    ],
)
def test_documented_formats_parse_with_provenance(
    filename: str, format_id: str, matches: int, segments: int
) -> None:
    data = _bytes(filename)
    assert detect_dna_format(data) == format_id
    imported = parse_dna_import(data, filename=filename)
    assert imported.provenance.format == format_id
    assert imported.provenance.source_sha256 == hashlib.sha256(data).hexdigest()
    assert imported.provenance.source_hash == imported.provenance.source_sha256
    assert imported.provenance.import_batch.startswith("imp_")
    assert imported.provenance.source_name == filename
    assert len(imported.matches) == matches
    assert len(imported.segments) == segments


def test_vendor_aliases_resolve_against_header() -> None:
    assert (
        parse_dna_import(
            _bytes("ancestry_segments.csv"), format="ancestry"
        ).provenance.format
        == "ancestry_segments"
    )
    assert (
        parse_dna_import(
            _bytes("ancestry_matches.csv"), format="ancestry"
        ).provenance.format
        == "ancestry_matches"
    )


def test_explicit_import_batch_and_deterministic_default() -> None:
    data = _bytes("ftdna_segments.csv")
    first = parse_dna_import(data, import_batch="synthetic_batch-1")
    second = parse_dna_import(data)
    assert first.provenance.import_batch == "synthetic_batch-1"
    assert (
        second.provenance.import_batch == parse_dna_import(data).provenance.import_batch
    )
    with pytest.raises(DnaImportError):
        parse_dna_import(data, import_batch="not valid!")


def test_malformed_rows_are_bounded_and_explicit() -> None:
    data = _bytes("malformed_segments.csv")
    with pytest.raises(DnaParseError):
        parse_dna_import(data)
    lenient = parse_dna_import(data, strict=False)
    assert lenient.segments == ()
    assert len(lenient.warnings) == 3
    with pytest.raises(DnaFormatError):
        detect_dna_format(_bytes("unknown_format.csv"))


def test_read_is_confined_to_root(tmp_path: Path) -> None:
    root = tmp_path / "imports"
    root.mkdir()
    (root / "ok.csv").write_bytes(_bytes("ftdna_segments.csv"))
    outside = tmp_path / "outside.csv"
    outside.write_bytes(_bytes("ftdna_segments.csv"))
    assert read_dna_import("ok.csv", root=root).provenance.format == ("ftdna_segments")
    with pytest.raises(Exception):
        read_dna_import("../outside.csv", root=root)
    with pytest.raises(Exception):
        read_dna_import(outside, root=root)


def test_plan_is_deterministic_and_preserves_provenance() -> None:
    imported = parse_dna_import(_bytes("ancestry_segments.csv"))
    first = build_dna_import_plan(imported, target_person_handle="person1")
    second = build_dna_import_plan(imported, target_person_handle="person1")
    assert first.note_handles == second.note_handles
    assert first.provenance.to_dict() == imported.provenance.to_dict()
    text = first.notes[0]["text"]["string"]
    assert imported.provenance.source_sha256 in text
    assert imported.provenance.import_batch in text
    assert first.to_dict()["operation"] == "attach_dna_notes"


def test_supported_formats_are_documented() -> None:
    formats = supported_formats()
    assert set(formats) == {
        "ancestry_segments",
        "myheritage_segments",
        "ftdna_segments",
        "gedmatch_segments",
        "ancestry_matches",
        "myheritage_matches",
        "23andme_matches",
    }
    assert all(item["description"] for item in formats.values())


# ---------------------------------------------------------------------------
# Regression tests for the independent review blockers.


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
    tmp_path: Path, mock: _FakeDnaGramps, monkeypatch: pytest.MonkeyPatch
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
    ctx = SimpleNamespace(
        request_context=SimpleNamespace(
            lifespan_context={
                "client": client,
                "settings": settings,
                "journal_store": WriteJournalStore(tmp_path / "journal"),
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
async def test_same_source_two_people_has_distinct_notes_and_safe_undo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock = _FakeDnaGramps()
    mock.add_person("personA")
    mock.add_person("personB")
    ctx = _journal_ctx(tmp_path, mock, monkeypatch)
    imported = parse_dna_import(_bytes("ftdna_segments.csv"))
    plan_a = build_dna_import_plan(imported, target_person_handle="personA")
    plan_b = build_dna_import_plan(imported, target_person_handle="personB")
    assert plan_a.note_handles != plan_b.note_handles

    result_a = await apply_dna_import(ctx, plan_a, dry_run=False, confirm=True)
    await apply_dna_import(ctx, plan_b, dry_run=False, confirm=True)
    assert set(mock.people["personA"]["note_list"]) == set(plan_a.note_handles)
    assert set(mock.people["personB"]["note_list"]) == set(plan_b.note_handles)
    assert len(mock.notes) == 2

    # Re-importing the same source to the same person is idempotent.
    await apply_dna_import(ctx, plan_a, dry_run=False, confirm=True)
    assert len(mock.notes) == 2

    await gramps_undo_write_batch(
        ctx,
        result_a["write_batch_id"],
        dry_run=False,
        confirm=True,
    )
    assert plan_a.note_handles[0] not in mock.notes
    assert plan_b.note_handles[0] in mock.notes
    assert mock.people["personA"]["note_list"] == []
    assert mock.people["personB"]["note_list"] == list(plan_b.note_handles)


def test_path_inputs_enforce_max_bytes_before_reading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "huge.csv"
    path.write_bytes(b"x" * 2048)

    def fail_read_bytes(self: Path) -> bytes:
        raise AssertionError("Path.read_bytes must not be called")

    monkeypatch.setattr(Path, "read_bytes", fail_read_bytes)
    with pytest.raises(DnaImportError, match="limit"):
        parse_dna_import(path, max_bytes=1024)
    with pytest.raises(DnaImportError, match="limit"):
        read_dna_import(path, max_bytes=1024)


def test_mixed_segment_and_match_header_is_rejected_as_ambiguous() -> None:
    text = (
        "Name,Chromosome,Start Location,End Location,Centimorgans,SNPs,"
        "Shared DNA,Relationship\n"
        "Synthetic Person,1,100,200,5.0,10,120 cM,Third cousin\n"
    )
    with pytest.raises(DnaFormatError, match="Ambiguous"):
        detect_dna_format(text)
    with pytest.raises(DnaFormatError, match="Ambiguous"):
        parse_dna_import(text)
    explicit = parse_dna_import(text, format="ancestry_segments")
    assert len(explicit.segments) == 1
    assert explicit.matches[0].total_cm == 5.0


def test_non_finite_numeric_cells_are_rejected() -> None:
    text = (
        "Match Name,Chromosome,Start Location,End Location,Centimorgans,SNPs\n"
        "Synthetic,1,100,200,NaN,10\n"
    )
    with pytest.raises(DnaParseError, match="finite"):
        parse_dna_import(text)

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from gramps_mcp.gedcom import GedcomError, parse_gedcom
from gramps_mcp.tree_model import from_gedcom
from support.corpus import (
    check_corpus,
    entry_path,
    golden_path,
    iter_entries,
    load_local_entries,
    verify_entry,
)
from support.roundtrip import project_snapshot

MANIFEST_ENTRIES = iter_entries()
LOCAL_ENTRIES = load_local_entries()


def test_corpus_manifest_is_complete_and_licensed():
    assert check_corpus(strict=True) == []


@pytest.mark.parametrize("entry", MANIFEST_ENTRIES, ids=lambda entry: entry["id"])
def test_corpus_entry(entry):
    assert verify_entry(entry) == []
    data = entry_path(entry).read_bytes()
    if entry["expected"] == "error":
        with pytest.raises(GedcomError) as excinfo:
            parse_gedcom(data)
        if entry.get("error_contains"):
            assert entry["error_contains"] in str(excinfo.value)
        return

    document = parse_gedcom(data)
    assert document.encoding == entry["encoding"]
    assert document.version == entry["gedcom_version"]
    assert len(document.warnings) == entry["warning_count"]
    for fragment in entry.get("warning_contains", []):
        assert any(fragment in warning.message for warning in document.warnings)

    snapshot = from_gedcom(document)
    counts: dict[str, int] = {}
    for record in snapshot.records.values():
        counts[record.object_type] = counts.get(record.object_type, 0) + 1
    assert counts == entry["counts"]
    assert len(snapshot.issues) == entry["issue_count"]
    _assert_unique_keys_and_no_dangling(snapshot)

    golden = golden_path(entry)
    projection = project_snapshot(snapshot)
    if os.environ.get("UPDATE_GOLDEN") == "1":
        golden.parent.mkdir(parents=True, exist_ok=True)
        golden.write_text(
            json.dumps(projection, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        return
    assert golden.is_file(), f"missing reviewed golden {golden}"
    expected = json.loads(golden.read_text(encoding="utf-8"))
    assert projection == expected


def _assert_unique_keys_and_no_dangling(snapshot):
    for key, record in snapshot.records.items():
        assert record.key == key
        for targets in record.refs.values():
            for target in targets:
                if not target:
                    continue
                assert target in snapshot.records, (key, target)


@pytest.mark.parametrize("entry", LOCAL_ENTRIES, ids=lambda entry: entry["id"])
def test_local_corpus_invariants(entry):
    """Opt-in local corpus: never print record contents on failure."""

    path = Path(entry.get("_root", "")) / entry["path"]
    if not path.is_file():
        pytest.skip("local corpus file is unavailable")
    data = path.read_bytes()
    try:
        document = parse_gedcom(data)
    except GedcomError:
        return
    snapshot = from_gedcom(document)
    assert len(snapshot.records) >= 0
    for key, record in snapshot.records.items():
        assert record.key == key
        for targets in record.refs.values():
            for target in targets:
                if target:
                    assert target in snapshot.records
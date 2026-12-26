#!/usr/bin/env python3
"""Validate the GEDCOM corpus and emit local interoperability fidelity reports.

By default this checks the committed GEDCOM corpus manifest, hashes, licenses,
and privacy review.  ``--fidelity-report`` additionally exercises the three
local interchange surfaces and writes a JSON report:

* ``gedcom7``: parse -> canonical -> test-emitted GEDCOM -> canonical;
* ``csv``: bounded people/vital-events export -> import -> re-export;
* ``gedcomx``: documented subset export -> import -> semantic comparison.

The report is explicit about unsupported structures.  ``exact`` means no
supported field changed; ``complete`` means no structure was outside the
format's documented subset.  Corpus entries are the regression gate;
standalone format fixtures are reported for visibility.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "tests"))

from support.corpus import (  # noqa: E402
    GEDCOM7_ROOT,
    check_corpus,
    entry_path,
    iter_entries,
)

GEDCOMX_ROOT = REPO_ROOT / "tests" / "fixtures" / "gedcomx"
CSV_POLICY = {"include_private": True, "living": "include_all"}
CSV_COMPARED_COLUMNS = (
    "given",
    "surname",
    "suffix",
    "title",
    "nickname",
    "name_type",
    "gender",
    "birth_private",
    "birth_date",
    "birth_description",
    "birth_place",
    "birth_place_type",
    "birth_place_lat",
    "birth_place_long",
    "birth_place_private",
    "death_private",
    "death_date",
    "death_description",
    "death_place",
    "death_place_type",
    "death_place_lat",
    "death_place_long",
    "death_place_private",
    "private",
)


def _corpus_snapshots() -> list[tuple[dict[str, Any], Any]]:
    from gramps_mcp.gedcom import parse_gedcom
    from gramps_mcp.tree_model import from_gedcom

    snapshots = []
    for entry in iter_entries():
        if entry.get("expected") == "error":
            continue
        document = parse_gedcom(entry_path(entry).read_bytes())
        snapshots.append((entry, from_gedcom(document)))
    return snapshots


def _gedcom7_fidelity() -> dict[str, Any]:
    from gramps_mcp.gedcom import GedcomError, parse_gedcom
    from gramps_mcp.tree_model import from_gedcom
    from support.gedcom_emitter import emit_gedcom
    from support.roundtrip import DEFAULT_ALLOWLIST, compare_projections

    corpus_entries: list[dict[str, Any]] = []
    corpus_ok = True
    for entry, before in _corpus_snapshots():
        after = from_gedcom(parse_gedcom(emit_gedcom(before)))
        differences = compare_projections(
            before, after, allow=DEFAULT_ALLOWLIST
        )
        if differences:
            corpus_ok = False
        corpus_entries.append(
            {
                "id": entry["id"],
                "exact": not differences,
                "differences": differences[:20],
            }
        )

    fixture_entries: list[dict[str, Any]] = []
    for path in sorted((GEDCOM7_ROOT / "files").glob("*.ged")):
        try:
            before = from_gedcom(parse_gedcom(path.read_bytes()))
        except GedcomError as exc:
            fixture_entries.append(
                {
                    "file": path.name,
                    "status": "expected-parse-error",
                    "error": str(exc),
                }
            )
            continue
        after = from_gedcom(parse_gedcom(emit_gedcom(before)))
        differences = compare_projections(
            before, after, allow=DEFAULT_ALLOWLIST
        )
        fixture_entries.append(
            {
                "file": path.name,
                "status": "ok" if not differences else "fidelity-gaps",
                "exact": not differences,
                "differences": differences[:20],
            }
        )
    return {
        "format": "gedcom7",
        "ok": corpus_ok,
        "exact": all(item["exact"] for item in corpus_entries),
        "corpus": corpus_entries,
        "fixtures": fixture_entries,
    }


def _csv_differences(
    before: list[dict[str, str]], after: list[dict[str, str]]
) -> list[str]:
    differences: list[str] = []
    if len(before) != len(after):
        differences.append(f"row count changed from {len(before)} to {len(after)}")
    for index, (left, right) in enumerate(zip(before, after)):
        for column in CSV_COMPARED_COLUMNS:
            if (left.get(column) or "") != (right.get(column) or ""):
                differences.append(
                    f"row {index} {column}: "
                    f"{left.get(column)!r} != {right.get(column)!r}"
                )
                if len(differences) >= 50:
                    return differences
    return differences


def _csv_unsupported(snapshot: Any) -> dict[str, Any]:
    outside = Counter(
        record.object_type
        for record in snapshot.records.values()
        if record.object_type not in {"person", "event", "place"}
    )
    vital_events: set[str] = set()
    for person in snapshot.by_type("person"):
        seen: set[str] = set()
        for target in person.refs.get("event_ref_list") or []:
            event = snapshot.records.get(target)
            if event is None:
                continue
            event_type = str(
                (event.data.get("type") or {}).get("string") or ""
            )
            if event_type in {"Birth", "Death"} and event_type not in seen:
                seen.add(event_type)
                vital_events.add(target)
    extra_events = sum(
        1
        for record in snapshot.by_type("event")
        if record.key not in vital_events
    )
    return {
        "record_types_outside_subset": dict(sorted(outside.items())),
        "events_outside_first_birth_death": extra_events,
        "note": (
            "CSV is a people/first-birth/first-death projection; families, "
            "sources, citations, notes, media, repositories, alternate names, "
            "and additional events are not compared."
        ),
    }


def _csv_fidelity() -> dict[str, Any]:
    from gramps_mcp.csv_io import export_people_csv, read_csv, snapshot_from_csv

    entries: list[dict[str, Any]] = []
    all_exact = True
    for entry, snapshot in _corpus_snapshots():
        exported = export_people_csv(snapshot, policy=CSV_POLICY)
        parsed = read_csv(exported.text.encode("utf-8"))
        imported, stats = snapshot_from_csv(parsed.rows, policy=CSV_POLICY)
        reexported = export_people_csv(imported, policy=CSV_POLICY)
        reparsed = read_csv(reexported.text.encode("utf-8"))
        differences = _csv_differences(parsed.rows, reparsed.rows)
        exact = not differences
        all_exact = all_exact and exact
        entries.append(
            {
                "id": entry["id"],
                "exact": exact,
                "complete": False,
                "rows_exported": exported.row_count,
                "rows_imported": stats.rows_imported,
                "unsupported": _csv_unsupported(snapshot),
                "differences": differences[:20],
            }
        )
    return {
        "format": "csv",
        "ok": all_exact,
        "exact": all_exact,
        "complete": False,
        "entries": entries,
    }


def _gedcomx_fidelity() -> dict[str, Any]:
    from gramps_mcp.gedcomx import import_gedcomx, roundtrip_gedcomx

    entries: list[dict[str, Any]] = []
    all_exact = True
    for entry, snapshot in _corpus_snapshots():
        result = roundtrip_gedcomx(snapshot)
        exact = result.report.exact
        all_exact = all_exact and exact
        entries.append(
            {
                "id": entry["id"],
                "exact": exact,
                "complete": result.report.complete,
                "unsupported": [
                    finding.to_dict()
                    for finding in result.report.unsupported[:25]
                ],
                "local_extension": [
                    finding.to_dict()
                    for finding in result.report.local_extension[:25]
                ],
                "losses": [
                    finding.to_dict() for finding in result.report.losses[:25]
                ],
            }
        )

    fixtures: list[dict[str, Any]] = []
    if GEDCOMX_ROOT.is_dir():
        for path in sorted(GEDCOMX_ROOT.glob("*.json")):
            payload = json.loads(path.read_text(encoding="utf-8"))
            result = import_gedcomx(payload)
            fixtures.append(
                {
                    "file": path.name,
                    "exact": result.report.exact,
                    "complete": result.report.complete,
                    "counts": result.report.counts,
                    "unsupported": [
                        finding.to_dict()
                        for finding in result.report.unsupported[:25]
                    ],
                    "local_extension": [
                        finding.to_dict()
                        for finding in result.report.local_extension[:25]
                    ],
                    "losses": [
                        finding.to_dict()
                        for finding in result.report.losses[:25]
                    ],
                }
            )
    return {
        "format": "gedcomx",
        "ok": all_exact,
        "exact": all_exact,
        "complete": all(item["complete"] for item in entries),
        "entries": entries,
        "fixtures": fixtures,
    }


def build_fidelity_report(formats: list[str] | None = None) -> dict[str, Any]:
    """Build the all-format local fidelity report."""

    selected = set(formats or ("gedcom7", "csv", "gedcomx"))
    report: dict[str, Any] = {"version": 1, "formats": {}}
    if "gedcom7" in selected:
        report["formats"]["gedcom7"] = _gedcom7_fidelity()
    if "csv" in selected:
        report["formats"]["csv"] = _csv_fidelity()
    if "gedcomx" in selected:
        report["formats"]["gedcomx"] = _gedcomx_fidelity()
    report["ok"] = all(
        section.get("ok", True) for section in report["formats"].values()
    )
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--strict",
        action="store_true",
        help="fail on any manifest, hash, license, or privacy problem",
    )
    parser.add_argument(
        "--fidelity-report",
        nargs="?",
        const="-",
        metavar="PATH",
        help=(
            "write the GEDCOM 7/CSV/GEDCOM X fidelity report as JSON; "
            "use '-' (the default) for stdout"
        ),
    )
    parser.add_argument(
        "--format",
        action="append",
        choices=("gedcom7", "csv", "gedcomx"),
        dest="formats",
        help="limit the fidelity report to one format (repeatable)",
    )
    args = parser.parse_args()
    problems = check_corpus(strict=args.strict)
    if problems:
        for problem in problems:
            print(problem, file=sys.stderr)
        return 1
    if args.fidelity_report is None:
        print("GEDCOM corpus checks passed")
        return 0

    report = build_fidelity_report(args.formats)
    text = json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    if args.fidelity_report == "-":
        sys.stdout.write(text)
    else:
        target = Path(args.fidelity_report)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        print(f"Wrote fidelity report to {target}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
"""Bounded, synthetic-safe vendor DNA match/segment import.

The parser in this module is intentionally limited to a documented set of
common CSV exports.  It never contacts a vendor, never reads a real DNA
database, and never writes to Gramps.  Parsing produces a
:class:`DnaImport` whose :class:`DnaProvenance` records the format, the
SHA-256 of the exact source bytes, and a stable import-batch identifier.

Applying an import is a separate, explicit step.  :func:`apply_dna_import`
creates notes containing the parsed payload (including provenance) and links
them to a target person through the existing write-journal path.  A dry run
is the default; a non-dry run requires ``confirm=true`` and an active journal
recorder, so every mutation has before/after snapshots and can be undone with
the existing write-batch tools.

Supported formats (all CSV, header names case-insensitive):

``ancestry_segments``
    ``Name``/``Match Name``, ``Chromosome``, ``Start Location``,
    ``End Location``, ``Centimorgans``, ``SNPs``.
``myheritage_segments``
    ``DNA Match Name``, ``Chromosome``, ``Start Location``,
    ``End Location``, ``Shared cM``, ``SNPs``.
``ftdna_segments``
    ``Match Name``, ``Chromosome``, ``Start Location``, ``End Location``,
    ``Centimorgans``, ``Matching SNPs``.
``gedmatch_segments``
    ``Kit1``, ``Kit2`` (or ``Kit Number``), ``Name``, ``Chromosome``,
    ``Start``, ``End``, ``cM``, ``SNPs``.
``ancestry_matches``
    ``Name``, ``Shared DNA``, ``Shared Segments``, ``Relationship``,
    ``User ID`` (optional ``Note``).
``myheritage_matches``
    ``Name``, ``Total Shared cM``, ``Shared Segments``, ``Relationship``.
``23andme_matches``
    ``Display Name``, ``Predicted Relationship``, ``% DNA Shared``,
    ``# DNA Segments Shared``, optional ``# Longest Segment (cM)``.

Unknown or ambiguous headers are rejected rather than guessed.  There is no
real DNA data in the test fixtures; all names, IDs, and coordinates are
synthetic.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping
from urllib.parse import quote

from .csv_io import CsvError, decode_csv, detect_delimiter
from .write_journal import (
    build_request_hash,
    new_import_batch_id,
    record_import_provenance,
)

DNA_PARSER_VERSION = "1.0"
DEFAULT_MAX_DNA_BYTES = 16 * 1024 * 1024
DEFAULT_MAX_DNA_ROWS = 100_000
DEFAULT_MAX_DNA_CELL_CHARS = 10_000
MAX_DNA_COLUMNS = 128
MAX_NOTE_CHARS = 200_000

_HANDLE_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_IMPORT_BATCH_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_CHROMOSOMES = {str(value) for value in range(1, 23)} | {
    "X",
    "Y",
    "M",
    "MT",
    "23",
    "24",
    "25",
    "26",
}


class DnaImportError(ValueError):
    """Base class for bounded DNA import failures."""


class DnaFormatError(DnaImportError):
    """The input does not match a supported vendor format."""


class DnaParseError(DnaImportError):
    """A supported format contains an invalid row."""


@dataclass(frozen=True, slots=True)
class DnaSegment:
    """One chromosome segment from a vendor export."""

    chromosome: str
    start: int
    end: int
    centimorgans: float | None = None
    snps: int | None = None
    match_name: str = ""
    match_id: str = ""
    side: str = "U"
    build: str = ""
    comment: str = ""
    source_row: int = 0

    @property
    def stop(self) -> int:
        return self.end

    @property
    def cM(self) -> float | None:
        return self.centimorgans

    @property
    def SNPs(self) -> int | None:
        return self.snps

    def to_dict(self) -> dict[str, Any]:
        return {
            "chromosome": self.chromosome,
            "start": self.start,
            "end": self.end,
            "stop": self.end,
            "centimorgans": self.centimorgans,
            "cM": self.centimorgans,
            "snps": self.snps,
            "SNPs": self.snps,
            "match_name": self.match_name,
            "match_id": self.match_id,
            "side": self.side,
            "build": self.build,
            "comment": self.comment,
            "source_row": self.source_row,
        }


@dataclass(frozen=True, slots=True)
class DnaMatch:
    """One vendor match row, optionally with parsed segments."""

    name: str
    match_id: str = ""
    total_cm: float | None = None
    shared_percent: float | None = None
    shared_segments: int | None = None
    longest_cm: float | None = None
    relationship: str = ""
    side: str = ""
    segments: tuple[DnaSegment, ...] = ()
    raw: tuple[tuple[str, str], ...] = ()

    @property
    def segment_count(self) -> int:
        if self.shared_segments is not None:
            return self.shared_segments
        return len(self.segments)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "match_id": self.match_id,
            "total_cm": self.total_cm,
            "shared_percent": self.shared_percent,
            "shared_segments": self.shared_segments,
            "segment_count": self.segment_count,
            "longest_cm": self.longest_cm,
            "relationship": self.relationship,
            "side": self.side,
            "segments": [segment.to_dict() for segment in self.segments],
            "raw": dict(self.raw),
        }


@dataclass(frozen=True, slots=True)
class DnaProvenance:
    """Format, source hash, and import batch for one parsed file."""

    format: str
    source_sha256: str
    source_name: str = ""
    import_batch: str = ""
    parser_version: str = DNA_PARSER_VERSION
    row_count: int = 0
    byte_count: int = 0
    encoding: str = ""
    delimiter: str = ""

    @property
    def source_hash(self) -> str:
        return self.source_sha256

    @property
    def hash(self) -> str:
        return self.source_sha256

    @property
    def batch_id(self) -> str:
        return self.import_batch

    @property
    def batch(self) -> str:
        return self.import_batch

    @property
    def source_file_hash(self) -> str:
        return self.source_sha256

    @property
    def vendor(self) -> str:
        return self.format.split("_", 1)[0]

    def to_dict(self) -> dict[str, Any]:
        return {
            "format": self.format,
            "vendor": self.vendor,
            "source_sha256": self.source_sha256,
            "source_hash": self.source_sha256,
            "source_name": self.source_name,
            "import_batch": self.import_batch,
            "batch_id": self.import_batch,
            "parser_version": self.parser_version,
            "row_count": self.row_count,
            "byte_count": self.byte_count,
            "encoding": self.encoding,
            "delimiter": self.delimiter,
        }


@dataclass(frozen=True, slots=True)
class DnaImport:
    """Parsed matches/segments plus their provenance."""

    provenance: DnaProvenance
    matches: tuple[DnaMatch, ...] = ()
    segments: tuple[DnaSegment, ...] = ()
    warnings: tuple[str, ...] = ()

    @property
    def format(self) -> str:
        return self.provenance.format

    @property
    def source_hash(self) -> str:
        return self.provenance.source_sha256

    @property
    def source_sha256(self) -> str:
        return self.provenance.source_sha256

    @property
    def import_batch(self) -> str:
        return self.provenance.import_batch

    def to_dict(self) -> dict[str, Any]:
        return {
            "provenance": self.provenance.to_dict(),
            "matches": [match.to_dict() for match in self.matches],
            "segments": [segment.to_dict() for segment in self.segments],
            "warnings": list(self.warnings),
            "stats": {
                "matches": len(self.matches),
                "segments": len(self.segments),
            },
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, ensure_ascii=False)


@dataclass(frozen=True, slots=True)
class DnaImportPlan:
    """A reviewable, dry-run-first plan to store an import as notes."""

    target_person_handle: str
    provenance: DnaProvenance
    notes: tuple[dict[str, Any], ...] = ()
    note_handles: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    dry_run: bool = True

    @property
    def import_batch(self) -> str:
        return self.provenance.import_batch

    @property
    def source_hash(self) -> str:
        return self.provenance.source_sha256

    def to_dict(self) -> dict[str, Any]:
        return {
            "dry_run": self.dry_run,
            "target_person_handle": self.target_person_handle,
            "provenance": self.provenance.to_dict(),
            "note_handles": list(self.note_handles),
            "notes": [dict(note) for note in self.notes],
            "warnings": list(self.warnings),
            "operation": "attach_dna_notes",
        }


# ---------------------------------------------------------------------------
# Format definitions


@dataclass(frozen=True, slots=True)
class _FormatSpec:
    format_id: str
    kind: str  # "segments" or "matches"
    required: frozenset[str]
    description: str


_FORMAT_SPECS: tuple[_FormatSpec, ...] = (
    _FormatSpec(
        "ancestry_segments",
        "segments",
        frozenset({"chromosome", "start", "end"}),
        "AncestryDNA chromosome/segment export",
    ),
    _FormatSpec(
        "myheritage_segments",
        "segments",
        frozenset({"chromosome", "start", "end"}),
        "MyHeritage chromosome/segment export",
    ),
    _FormatSpec(
        "ftdna_segments",
        "segments",
        frozenset({"chromosome", "start", "end"}),
        "FamilyTreeDNA chromosome browser export",
    ),
    _FormatSpec(
        "gedmatch_segments",
        "segments",
        frozenset({"chromosome", "start", "end"}),
        "GEDmatch segment export",
    ),
    _FormatSpec(
        "ancestry_matches",
        "matches",
        frozenset({"match_name", "total_cm"}),
        "AncestryDNA match-list export",
    ),
    _FormatSpec(
        "myheritage_matches",
        "matches",
        frozenset({"match_name", "total_cm"}),
        "MyHeritage match-list export",
    ),
    _FormatSpec(
        "23andme_matches",
        "matches",
        frozenset({"match_name", "shared_percent"}),
        "23andMe DNA relatives export",
    ),
)

SUPPORTED_FORMATS: dict[str, dict[str, str]] = {
    spec.format_id: {"kind": spec.kind, "description": spec.description}
    for spec in _FORMAT_SPECS
}

# Convenience aliases.  Ambiguous vendor names are resolved against the
# header's required columns, so ``myheritage`` can mean either export.
_FORMAT_ALIASES: dict[str, tuple[str, ...]] = {
    "ancestry": ("ancestry_segments", "ancestry_matches"),
    "myheritage": ("myheritage_segments", "myheritage_matches"),
    "23andme": ("23andme_matches",),
    "ftdna": ("ftdna_segments",),
    "gedmatch": ("gedmatch_segments",),
}

# Canonical field -> normalized header aliases.
_FIELD_ALIASES: dict[str, tuple[str, ...]] = {
    "match_name": (
        "match name",
        "dna match name",
        "display name",
        "name",
        "match",
        "relative name",
    ),
    "match_id": (
        "user id",
        "match id",
        "kit2",
        "kit number",
        "kit",
        "id",
        "link",
    ),
    "chromosome": ("chromosome", "chr", "chrom"),
    "start": (
        "start location",
        "start point",
        "start position",
        "start",
        "bp start",
    ),
    "end": (
        "end location",
        "end point",
        "end position",
        "stop",
        "end",
        "bp end",
    ),
    "centimorgans": (
        "centimorgans",
        "shared cm",
        "cm",
        "genetic distance",
        "shared centimorgans",
    ),
    "snps": (
        "snps",
        "matching snps",
        "snp count",
        "shared snps",
        "num snps",
    ),
    "total_cm": (
        "total shared cm",
        "total cm",
        "shared dna",
        "total centimorgans",
        "shared centimorgans",
    ),
    "shared_percent": (
        "dna shared",
        "shared dna percent",
        "shared percent",
        "dna shared percent",
    ),
    "shared_segments": (
        "shared segments",
        "dna segments shared",
        "segments",
        "segment count",
        "num segments",
    ),
    "longest_cm": (
        "longest segment cm",
        "longest segment",
        "longest cm",
    ),
    "relationship": (
        "relationship",
        "predicted relationship",
        "estimated relationship",
    ),
    "side": ("side", "maternal side", "paternal side", "maternal paternal"),
    "build": ("build", "genome build", "assembly"),
    "comment": ("comment", "note", "notes"),
}

_ALIAS_TO_FIELD: dict[str, str] = {}
for _field_name, _aliases in _FIELD_ALIASES.items():
    for _alias in _aliases:
        _ALIAS_TO_FIELD.setdefault(_alias, _field_name)


def _normalize_header(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (value or "").strip().lower()).strip()


def _canonical_header(value: str) -> str:
    normalized = _normalize_header(value)
    return _ALIAS_TO_FIELD.get(normalized, normalized)


def supported_formats() -> dict[str, dict[str, str]]:
    """Return the documented format ids and their descriptions."""

    return {key: dict(value) for key, value in SUPPORTED_FORMATS.items()}


def _decode(data: bytes) -> tuple[str, str]:
    try:
        return decode_csv(data)
    except CsvError as exc:
        raise DnaImportError(str(exc)) from exc


def _read_bounded_file(path: Path, max_bytes: int) -> bytes:
    """Read at most ``max_bytes + 1`` bytes, rejecting oversized files first."""

    if max_bytes < 0:
        raise DnaImportError("max_bytes must be non-negative")
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise DnaImportError(f"DNA file cannot be read: {path}: {exc}") from exc
    if size > max_bytes:
        raise DnaImportError(f"DNA input is {size} bytes; the limit is {max_bytes}")
    try:
        with path.open("rb") as handle:
            data = handle.read(max_bytes + 1)
    except OSError as exc:
        raise DnaImportError(f"DNA file cannot be read: {path}: {exc}") from exc
    if len(data) > max_bytes:
        raise DnaImportError(
            f"DNA input grew beyond the {max_bytes}-byte limit while reading"
        )
    return data


# Canonical field -> raw normalized headers in priority order.  The first
# matching column wins, so a file with both ``Name`` and ``Match Name`` uses
# the latter for the match identity.
_FIELD_PRIORITY: dict[str, tuple[str, ...]] = {}
for _field_name, _aliases in _FIELD_ALIASES.items():
    _ordered = list(_aliases)
    _canonical = _normalize_header(_field_name)
    if _canonical not in _ordered:
        _ordered.append(_canonical)
    _FIELD_PRIORITY[_field_name] = tuple(_ordered)


def _header_and_rows(
    data: bytes,
    *,
    max_rows: int,
    max_bytes: int,
    max_cell_chars: int,
    header_only: bool = False,
) -> tuple[
    list[str],
    list[str],
    list[tuple[int, dict[str, str]]],
    str,
    str,
]:
    """Return ``(canonical_fields, raw_header, rows, encoding, delimiter)``."""

    if len(data) > max_bytes:
        raise DnaImportError(
            f"DNA input is {len(data)} bytes; the limit is {max_bytes}"
        )
    text, encoding = _decode(data)
    previous_limit = csv.field_size_limit()
    field_limit = max(
        previous_limit,
        max(1, min(int(max_cell_chars) + 1, sys.maxsize)),
    )
    if field_limit > previous_limit:
        csv.field_size_limit(field_limit)
    try:
        delimiter = detect_delimiter(text)
        reader = csv.reader(io.StringIO(text), delimiter=delimiter)
        try:
            raw_header_cells = next(reader)
        except StopIteration as exc:
            raise DnaImportError("DNA CSV input is empty") from exc
        if len(raw_header_cells) > MAX_DNA_COLUMNS:
            raise DnaImportError(f"DNA CSV has more than {MAX_DNA_COLUMNS} columns")
        raw_header = [_normalize_header(cell) for cell in raw_header_cells]
        if len(set(raw_header)) != len(raw_header):
            raise DnaFormatError("DNA CSV header contains duplicate columns")
        # Select one source column per canonical field.  Unknown columns are
        # retained in each row's raw payload but never drive parsing.
        selected: dict[str, int] = {}
        for field_name, priorities in _FIELD_PRIORITY.items():
            for alias in priorities:
                if alias in raw_header:
                    selected[field_name] = raw_header.index(alias)
                    break
        canonical_fields = sorted(selected, key=lambda name: selected[name])
        if header_only:
            return canonical_fields, raw_header, [], encoding, delimiter
        rows: list[tuple[int, dict[str, str]]] = []
        for line_number, values in enumerate(reader, start=2):
            if not values or all(not value.strip() for value in values):
                continue
            if len(values) > len(raw_header):
                raise DnaParseError(
                    f"DNA CSV line {line_number} has {len(values)} fields; "
                    f"the header has {len(raw_header)}"
                )
            if len(rows) >= max_rows:
                raise DnaImportError(f"DNA CSV contains more than {max_rows} data rows")
            row: dict[str, str] = {}
            for index, name in enumerate(raw_header):
                if not name:
                    continue
                value = values[index] if index < len(values) else ""
                if len(value) > max_cell_chars:
                    raise DnaParseError(
                        f"DNA CSV line {line_number} column {name!r} exceeds "
                        f"{max_cell_chars} characters"
                    )
                row[name] = value.strip()
            for field_name, index in selected.items():
                value = values[index] if index < len(values) else ""
                row[field_name] = value.strip()
            rows.append((line_number, row))
        return canonical_fields, raw_header, rows, encoding, delimiter
    except csv.Error as exc:
        raise DnaParseError(f"Invalid DNA CSV: {exc}") from exc
    finally:
        if field_limit > previous_limit:
            csv.field_size_limit(previous_limit)


def _segment_format_candidate(raw: set[str], canonical: set[str]) -> str | None:
    if not {"chromosome", "start", "end"} <= canonical:
        return None
    if "kit1" in raw or "kit2" in raw:
        return "gedmatch_segments"
    if "dna match name" in raw:
        return "myheritage_segments"
    if "matching snps" in raw:
        return "ftdna_segments"
    if "match name" in raw or "name" in raw or "match id" in raw or "user id" in raw:
        return "ancestry_segments"
    return None


def _match_format_candidate(raw: set[str]) -> str | None:
    if "display name" in raw and "dna shared" in raw:
        return "23andme_matches"
    if "total shared cm" in raw:
        return "myheritage_matches"
    if "shared dna" in raw and ("shared segments" in raw or "relationship" in raw):
        return "ancestry_matches"
    return None


def _detect_format_from_header(
    raw_header: Iterable[str],
    canonical_fields: Iterable[str],
) -> str:
    raw = set(raw_header)
    canonical = set(canonical_fields)
    segment = _segment_format_candidate(raw, canonical)
    match = _match_format_candidate(raw)
    if segment and match:
        raise DnaFormatError(
            "Ambiguous DNA CSV header matches both segment and match-list "
            f"formats ({segment} and {match}); pass format= explicitly"
        )
    if segment:
        return segment
    if match:
        return match
    if "kit1" in raw or "kit2" in raw:
        raise DnaFormatError("GEDmatch-like header is missing segment columns")
    if "dna match name" in raw:
        raise DnaFormatError("MyHeritage-like header is missing segment columns")
    if "matching snps" in raw:
        raise DnaFormatError("FTDNA-like header is missing segment columns")
    raise DnaFormatError(
        "Unrecognized DNA CSV header; supported formats: "
        + ", ".join(sorted(SUPPORTED_FORMATS))
    )


def detect_dna_format(
    data: bytes | str,
    *,
    filename: str | None = None,
) -> str:
    """Detect one of the documented formats from the CSV header.

    ``filename`` is only a hint for error messages; detection is always based
    on the header contents.
    """

    del filename  # detection is content-based
    if isinstance(data, str):
        data = data.encode("utf-8")
    canonical, raw_header, _rows, _encoding, _delimiter = _header_and_rows(
        data,
        max_rows=1,
        max_bytes=DEFAULT_MAX_DNA_BYTES,
        max_cell_chars=DEFAULT_MAX_DNA_CELL_CHARS,
        header_only=True,
    )
    return _detect_format_from_header(raw_header, canonical)


def _parse_int(value: str, *, field_name: str, line_number: int) -> int | None:
    text = (value or "").strip().replace(",", "")
    if not text:
        return None
    try:
        return int(text)
    except ValueError as exc:
        raise DnaParseError(
            f"Line {line_number}: {field_name} must be an integer, got {value!r}"
        ) from exc


def _parse_float(value: str, *, field_name: str, line_number: int) -> float | None:
    text = (value or "").strip().replace(",", "")
    if not text:
        return None
    try:
        result = float(text)
    except ValueError as exc:
        raise DnaParseError(
            f"Line {line_number}: {field_name} must be numeric, got {value!r}"
        ) from exc
    if not math.isfinite(result):
        raise DnaParseError(
            f"Line {line_number}: {field_name} must be finite, got {value!r}"
        )
    return result


def _parse_cm(value: str, *, field_name: str, line_number: int) -> float | None:
    text = (value or "").strip()
    if not text:
        return None
    if text.endswith("%"):
        return None
    text = re.sub(r"\s*cm$", "", text, flags=re.IGNORECASE)
    result = _parse_float(text, field_name=field_name, line_number=line_number)
    if result is not None and result < 0:
        raise DnaParseError(f"Line {line_number}: {field_name} cannot be negative")
    return result


def _parse_percent(value: str, *, field_name: str, line_number: int) -> float | None:
    text = (value or "").strip()
    if not text:
        return None
    text = text.rstrip("%")
    result = _parse_float(text, field_name=field_name, line_number=line_number)
    if result is not None and not 0 <= result <= 100:
        raise DnaParseError(
            f"Line {line_number}: {field_name} must be between 0 and 100"
        )
    return result


def _parse_chromosome(value: str, *, line_number: int) -> str:
    text = (value or "").strip().upper()
    if text.startswith("CHR"):
        text = text[3:]
    if text.isdigit():
        text = str(int(text))
    if text not in _CHROMOSOMES:
        raise DnaParseError(f"Line {line_number}: unsupported chromosome {value!r}")
    return text


def _row_value(row: Mapping[str, str], *names: str) -> str:
    for name in names:
        value = row.get(name)
        if value:
            return value
    return ""


def _parse_segment_row(
    row: Mapping[str, str],
    *,
    line_number: int,
    format_id: str,
) -> DnaSegment:
    chromosome = _parse_chromosome(row.get("chromosome", ""), line_number=line_number)
    start = _parse_int(
        row.get("start", ""), field_name="start", line_number=line_number
    )
    end = _parse_int(row.get("end", ""), field_name="end", line_number=line_number)
    if start is None or end is None:
        raise DnaParseError(f"Line {line_number}: segment start and end are required")
    if start < 0 or end < 0 or end < start:
        raise DnaParseError(f"Line {line_number}: invalid segment bounds {start}-{end}")
    cm = _parse_cm(
        row.get("centimorgans", ""),
        field_name="centimorgans",
        line_number=line_number,
    )
    snps = _parse_int(row.get("snps", ""), field_name="SNPs", line_number=line_number)
    if snps is not None and snps < 0:
        raise DnaParseError(f"Line {line_number}: SNPs cannot be negative")
    if format_id == "gedmatch_segments":
        match_id = _row_value(row, "kit2", "match_id")
        match_name = _row_value(row, "match_name") or match_id
    else:
        match_name = _row_value(row, "match_name")
        match_id = _row_value(row, "match_id")
    return DnaSegment(
        chromosome=chromosome,
        start=start,
        end=end,
        centimorgans=cm,
        snps=snps,
        match_name=match_name,
        match_id=match_id,
        side=(row.get("side") or "U").strip().upper()[:1] or "U",
        build=row.get("build", ""),
        comment=row.get("comment", ""),
        source_row=line_number,
    )


def _parse_match_row(
    row: Mapping[str, str],
    *,
    line_number: int,
    format_id: str,
) -> DnaMatch:
    name = _row_value(row, "match_name")
    if not name:
        raise DnaParseError(f"Line {line_number}: match name is required")
    match_id = _row_value(row, "match_id")
    raw_total = row.get("total_cm", "")
    total_cm = _parse_cm(
        raw_total,
        field_name="total shared cM",
        line_number=line_number,
    )
    shared_percent = _parse_percent(
        row.get("shared_percent", ""),
        field_name="shared DNA percent",
        line_number=line_number,
    )
    if shared_percent is None and raw_total.strip().endswith("%"):
        # Some vendors put a percentage in the generic "Shared DNA" column.
        shared_percent = _parse_percent(
            raw_total,
            field_name="shared DNA percent",
            line_number=line_number,
        )
    if format_id == "23andme_matches" and shared_percent is None:
        raise DnaParseError(f"Line {line_number}: % DNA Shared is required")
    if format_id != "23andme_matches" and total_cm is None and shared_percent is None:
        raise DnaParseError(f"Line {line_number}: total shared cM is required")
    shared_segments = _parse_int(
        row.get("shared_segments", ""),
        field_name="shared segments",
        line_number=line_number,
    )
    if shared_segments is not None and shared_segments < 0:
        raise DnaParseError(f"Line {line_number}: shared segments cannot be negative")
    longest = _parse_cm(
        row.get("longest_cm", ""),
        field_name="longest segment",
        line_number=line_number,
    )
    return DnaMatch(
        name=name,
        match_id=match_id,
        total_cm=total_cm,
        shared_percent=shared_percent,
        shared_segments=shared_segments,
        longest_cm=longest,
        relationship=row.get("relationship", ""),
        side=row.get("side", ""),
        raw=tuple(sorted(row.items())),
    )


def _derive_import_batch(format_id: str, source_sha256: str) -> str:
    digest = hashlib.sha256(f"{format_id}\0{source_sha256}".encode("utf-8")).hexdigest()
    return f"imp_{digest[:16]}"


def parse_dna_import(
    data: bytes | str,
    *,
    format: str | None = None,
    filename: str | None = None,
    import_batch: str | None = None,
    strict: bool = True,
    max_rows: int = DEFAULT_MAX_DNA_ROWS,
    max_bytes: int = DEFAULT_MAX_DNA_BYTES,
    max_cell_chars: int = DEFAULT_MAX_DNA_CELL_CHARS,
) -> DnaImport:
    """Parse a supported vendor CSV into matches, segments, and provenance.

    ``strict=True`` (the default) rejects the whole file on the first malformed
    row.  ``strict=False`` skips malformed rows and records warnings.  Header
    and format errors are always fatal.
    """

    if max_bytes is None:
        max_bytes = DEFAULT_MAX_DNA_BYTES
    if max_bytes < 0:
        raise DnaImportError("max_bytes must be non-negative")
    if isinstance(data, Path):
        if filename is None:
            filename = data.name
        data = _read_bounded_file(data, max_bytes)
    elif isinstance(data, str):
        data = data.encode("utf-8")
    if not isinstance(data, (bytes, bytearray)):
        raise TypeError("data must be bytes, str, or pathlib.Path")
    raw = bytes(data)
    source_sha256 = hashlib.sha256(raw).hexdigest()
    header, raw_header, rows, encoding, delimiter = _header_and_rows(
        raw,
        max_rows=max_rows,
        max_bytes=max_bytes,
        max_cell_chars=max_cell_chars,
    )
    if format in _FORMAT_ALIASES:
        candidates = _FORMAT_ALIASES[format]
        detected = candidates[0]
        for candidate in candidates:
            candidate_spec = next(
                item for item in _FORMAT_SPECS if item.format_id == candidate
            )
            if candidate_spec.required <= set(header):
                detected = candidate
                break
    elif format:
        detected = format
    else:
        detected = _detect_format_from_header(raw_header, header)
    if detected not in SUPPORTED_FORMATS:
        raise DnaFormatError(
            f"Unsupported DNA format {detected!r}; choose one of "
            + ", ".join(sorted(SUPPORTED_FORMATS))
        )
    spec = next(item for item in _FORMAT_SPECS if item.format_id == detected)
    missing = sorted(spec.required - set(header))
    if missing:
        raise DnaFormatError(
            f"{detected} input is missing required column(s): " + ", ".join(missing)
        )
    if import_batch is None:
        batch = _derive_import_batch(detected, source_sha256)
    else:
        if not _IMPORT_BATCH_RE.fullmatch(import_batch):
            raise DnaImportError(
                "import_batch must be 1-64 letters, digits, '_' or '-'"
            )
        batch = import_batch
    provenance = DnaProvenance(
        format=detected,
        source_sha256=source_sha256,
        source_name=Path(filename).name if filename else "",
        import_batch=batch,
        row_count=len(rows),
        byte_count=len(raw),
        encoding=encoding,
        delimiter=delimiter,
    )
    warnings: list[str] = []
    matches: list[DnaMatch] = []
    segments: list[DnaSegment] = []
    if spec.kind == "segments":
        grouped: dict[tuple[str, str], list[DnaSegment]] = {}
        for line_number, row in rows:
            try:
                segment = _parse_segment_row(
                    row, line_number=line_number, format_id=detected
                )
            except DnaParseError as exc:
                if strict:
                    raise
                warnings.append(str(exc))
                continue
            segments.append(segment)
            grouped.setdefault((segment.match_id, segment.match_name), []).append(
                segment
            )
        for (match_id, match_name), items in sorted(grouped.items()):
            cm_values = [
                item.centimorgans for item in items if item.centimorgans is not None
            ]
            matches.append(
                DnaMatch(
                    name=match_name or match_id or "(unknown match)",
                    match_id=match_id,
                    total_cm=round(sum(cm_values), 4) if cm_values else None,
                    shared_segments=len(items),
                    longest_cm=max(cm_values) if cm_values else None,
                    segments=tuple(items),
                )
            )
    else:
        for line_number, row in rows:
            try:
                match = _parse_match_row(
                    row, line_number=line_number, format_id=detected
                )
            except DnaParseError as exc:
                if strict:
                    raise
                warnings.append(str(exc))
                continue
            matches.append(match)
    if not rows:
        raise DnaParseError("DNA CSV contains no data rows")
    if not matches and not segments and strict:
        raise DnaParseError("DNA CSV produced no usable records")
    return DnaImport(
        provenance=provenance,
        matches=tuple(matches),
        segments=tuple(segments),
        warnings=tuple(warnings),
    )


def parse_dna_bytes(data: bytes, **kwargs: Any) -> DnaImport:
    """Alias for :func:`parse_dna_import` with an explicit bytes name."""

    return parse_dna_import(data, **kwargs)


def read_dna_import(
    path: str | Path,
    *,
    root: str | Path | None = None,
    **kwargs: Any,
) -> DnaImport:
    """Read and parse a vendor file, optionally confined to ``root``."""

    candidate = Path(path).expanduser()
    raw_max_bytes = kwargs.get("max_bytes", DEFAULT_MAX_DNA_BYTES)
    max_bytes = DEFAULT_MAX_DNA_BYTES if raw_max_bytes is None else int(raw_max_bytes)
    if max_bytes < 0:
        raise DnaImportError("max_bytes must be non-negative")
    if root is not None:
        from .media import MediaPathError, confine_media_path

        try:
            candidate = confine_media_path(
                root,
                candidate,
                must_exist=True,
                max_bytes=max_bytes,
            )
        except MediaPathError as exc:
            raise DnaImportError(str(exc)) from exc
    elif not candidate.is_file():
        raise DnaImportError(f"DNA file not found: {candidate}")
    data = _read_bounded_file(candidate, max_bytes)
    kwargs.setdefault("filename", candidate.name)
    return parse_dna_import(data, **kwargs)


def _note_text(imported: DnaImport, body: str, part: int, total: int) -> str:
    header = {
        "kind": "gramps-mcp-dna-import",
        "parser_version": DNA_PARSER_VERSION,
        "provenance": imported.provenance.to_dict(),
        "part": part,
        "parts": total,
    }
    return (
        "Gramps MCP DNA import (synthetic-safe parser)\n"
        + json.dumps(header, sort_keys=True, ensure_ascii=False)
        + "\n---BEGIN DNA IMPORT---\n"
        + body
        + "\n---END DNA IMPORT---\n"
    )


def _chunk_text(text: str, limit: int) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    current: list[str] = []
    size = 0
    for line in text.splitlines(keepends=True):
        if size + len(line) > limit and current:
            chunks.append("".join(current))
            current = []
            size = 0
        if len(line) > limit:
            # A single enormous line is split deterministically.
            for index in range(0, len(line), limit):
                chunks.append(line[index : index + limit])
            continue
        current.append(line)
        size += len(line)
    if current:
        chunks.append("".join(current))
    return chunks


def build_dna_import_plan(
    imported: DnaImport,
    *,
    target_person_handle: str,
    note_type: str = "DNA",
    max_note_chars: int = MAX_NOTE_CHARS,
    private: bool = True,
) -> DnaImportPlan:
    """Build a dry-run plan that stores the import as person notes.

    The plan is deterministic for a given parse and target person: note
    handles derive from the import batch, a hash of the target person handle,
    and the part number.  Two people importing the same source therefore get
    distinct notes, and re-importing the same source to the same person is
    idempotent.  No Gramps call is made.
    """

    if not _HANDLE_RE.fullmatch(target_person_handle or ""):
        raise DnaImportError("target_person_handle must be a valid Gramps handle")
    if max_note_chars < 4_000:
        raise DnaImportError("max_note_chars must be at least 4000")
    body_limit = max(1_000, max_note_chars - 2_000)
    chunks = _chunk_text(imported.to_json(), body_limit)
    total = len(chunks)
    person_digest = hashlib.sha256(target_person_handle.encode("utf-8")).hexdigest()[
        :16
    ]
    notes: list[dict[str, Any]] = []
    handles: list[str] = []
    for index, chunk in enumerate(chunks, start=1):
        text = _note_text(imported, chunk, index, total)
        handle = f"{imported.import_batch}_p{person_digest}_note_{index}"
        if not _HANDLE_RE.fullmatch(handle):
            handle = new_import_batch_id("dna") + f"_p{person_digest}_note_{index}"
        handles.append(handle)
        notes.append(
            {
                "handle": handle,
                "text": {"_class": "StyledText", "string": text},
                "type": note_type,
                "private": bool(private),
            }
        )
    warnings = list(imported.warnings)
    if total > 1:
        warnings.append(
            f"Import payload split across {total} notes to stay within "
            f"{max_note_chars} characters per note."
        )
    return DnaImportPlan(
        target_person_handle=target_person_handle,
        provenance=imported.provenance,
        notes=tuple(notes),
        note_handles=tuple(handles),
        warnings=tuple(warnings),
        dry_run=True,
    )


def _plan_request_hasher(tool: str, arguments: Mapping[str, Any]) -> str:
    plan = arguments.get("plan")
    if plan is not None and hasattr(plan, "to_dict"):
        plan = plan.to_dict()
    return build_request_hash(
        tool,
        {
            "plan": plan,
            "target_person_handle": arguments.get("target_person_handle"),
        },
    )


def _attach_provenance(recorder: Any, provenance: DnaProvenance) -> None:
    record_import_provenance(
        recorder,
        import_batch=provenance.import_batch,
        provenance=provenance.to_dict(),
    )


def _note_string(record: Mapping[str, Any]) -> str:
    text = record.get("text")
    if isinstance(text, Mapping):
        return str(text.get("string") or "")
    return str(text or "")


async def _existing_note(ctx: Any, handle: str) -> dict[str, Any] | None:
    from .client import GrampsApiError
    from .shared import client

    try:
        payload = await client(ctx).get_json(
            f"/api/notes/{quote(handle, safe='')}", use_cache=False
        )
    except GrampsApiError as exc:
        if exc.status_code == 404:
            return None
        raise
    return payload if isinstance(payload, dict) else None


async def apply_dna_import(
    ctx: Any,
    plan: DnaImportPlan | DnaImport,
    dry_run: bool = True,
    confirm: bool = False,
    idempotency_key: str | None = None,
    auto_backup: bool | None = None,
    target_person_handle: str | None = None,
) -> dict[str, Any]:
    """Apply a DNA import plan through the journal/undo safety path.

    ``dry_run=True`` returns the plan without any Gramps call.  A real apply
    requires ``confirm=true`` and an active write journal; notes are created
    first, then the target person's ``note_list`` is updated.  Undo restores
    the person and deletes the created notes.
    """

    del idempotency_key, auto_backup  # consumed by the journal wrapper
    if isinstance(plan, DnaImport):
        if not target_person_handle:
            raise DnaImportError(
                "target_person_handle is required when applying a DnaImport"
            )
        plan = build_dna_import_plan(plan, target_person_handle=target_person_handle)
    if not isinstance(plan, DnaImportPlan):
        raise TypeError("plan must be a DnaImportPlan or DnaImport")
    if not _HANDLE_RE.fullmatch(plan.target_person_handle or ""):
        raise DnaImportError("plan.target_person_handle must be a valid Gramps handle")
    if dry_run:
        return {
            "dry_run": True,
            "operation": "attach_dna_notes",
            "target_person_handle": plan.target_person_handle,
            "import_batch": plan.provenance.import_batch,
            "provenance": plan.provenance.to_dict(),
            "note_handles": list(plan.note_handles),
            "notes": len(plan.notes),
            "warnings": list(plan.warnings),
        }
    if not confirm:
        raise DnaImportError(
            "Applying a DNA import requires confirm=true after reviewing "
            "the dry-run plan."
        )
    from .writes import _create, _update

    recorder = None
    try:
        from .write_journal import current_recorder

        recorder = current_recorder()
    except Exception:
        recorder = None
    if recorder is None:
        raise DnaImportError(
            "DNA import requires the write journal; set GRAMPS_MCP_WRITE_JOURNAL=true"
        )
    _attach_provenance(recorder, plan.provenance)
    from .shared import client

    person_path = f"/api/people/{quote(plan.target_person_handle, safe='')}"
    person = await client(ctx).get_json(person_path, use_cache=False)
    if not isinstance(person, dict):
        raise DnaImportError(
            f"Target person {plan.target_person_handle} could not be read"
        )
    existing_notes = [str(item) for item in person.get("note_list") or [] if item]
    created: list[str] = []
    reused: list[str] = []
    for note in plan.notes:
        handle = str(note.get("handle") or "")
        existing = await _existing_note(ctx, handle) if handle else None
        if existing is not None:
            if _note_string(existing) != _note_string(note):
                raise DnaImportError(
                    f"Note {handle} already exists with different content; "
                    "use a new import batch or resolve the conflict"
                )
            # Re-importing the same source to the same person is
            # idempotent: reuse the existing note.
            reused.append(handle)
            continue
        summary = await _create(ctx, "note", dict(note), dry_run=False)
        created_handle = str(summary.get("handle") or note.get("handle") or "")
        if created_handle:
            created.append(created_handle)
    updated_notes = list(existing_notes)
    for handle in [*created, *reused]:
        if handle not in updated_notes:
            updated_notes.append(handle)
    if (created or reused) and updated_notes != existing_notes:
        await _update(
            ctx,
            "person",
            plan.target_person_handle,
            {"note_list": updated_notes},
            merge=True,
            dry_run=False,
        )
    return {
        "dry_run": False,
        "operation": "attach_dna_notes",
        "target_person_handle": plan.target_person_handle,
        "import_batch": plan.provenance.import_batch,
        "provenance": plan.provenance.to_dict(),
        "created_notes": created,
        "reused_notes": reused,
        "note_list": updated_notes,
    }


# The journal wrapper is applied after definition so the dry-run/confirmation
# semantics remain visible in the signature above.
from .write_safety import journal_tool  # noqa: E402

apply_dna_import = journal_tool(
    origin="extras",
    destructive=True,
    requires_confirm=True,
    request_hasher=_plan_request_hasher,
)(apply_dna_import)

# Friendly aliases used by callers.
DnaImportResult = DnaImport
DnaProvenanceRecord = DnaProvenance
DnaSegmentRecord = DnaSegment
DnaMatchRecord = DnaMatch
Provenance = DnaProvenance
detect_format = detect_dna_format
parse_dna_csv = parse_dna_import
parse_vendor_dna = parse_dna_import
parse_vendor_segments = parse_dna_import
parse_vendor_matches = parse_dna_import
parse_dna_file = read_dna_import
build_import_plan = build_dna_import_plan
apply_dna_import_plan = apply_dna_import
import_dna = apply_dna_import


__all__ = [
    "DEFAULT_MAX_DNA_BYTES",
    "DEFAULT_MAX_DNA_CELL_CHARS",
    "DEFAULT_MAX_DNA_ROWS",
    "DNA_PARSER_VERSION",
    "DnaFormatError",
    "DnaImport",
    "DnaImportError",
    "DnaImportPlan",
    "DnaImportResult",
    "DnaMatch",
    "DnaMatchRecord",
    "DnaParseError",
    "DnaProvenance",
    "DnaProvenanceRecord",
    "DnaSegment",
    "DnaSegmentRecord",
    "Provenance",
    "MAX_NOTE_CHARS",
    "SUPPORTED_FORMATS",
    "apply_dna_import",
    "apply_dna_import_plan",
    "build_dna_import_plan",
    "build_import_plan",
    "detect_dna_format",
    "detect_format",
    "import_dna",
    "parse_dna_bytes",
    "parse_dna_csv",
    "parse_dna_file",
    "parse_dna_import",
    "parse_vendor_dna",
    "parse_vendor_matches",
    "parse_vendor_segments",
    "read_dna_import",
    "supported_formats",
]

"""Bounded CSV interoperability for Gramps MCP.

The CSV surface is intentionally a documented people-and-vital-events subset,
not a general Gramps dump.  Export reads a canonical snapshot, applies the
same private/living policy machinery as the other export paths, escapes
spreadsheet formula prefixes, and writes deterministic UTF-8 CSV.  Import
parses bounded CSV (encoding and delimiter detection included) into a
canonical snapshot so the existing diff/review/apply safety path can compare
it with the active tree.  CSV import never writes to Gramps directly.

See ``docs/csv-interoperability.md`` for the column contract, privacy
semantics, and the limits of the round trip.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import sys
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping

from mcp.server.mcpserver import Context

from .gedcom import parse_date
from .privacy import (
    PrivacyPolicy,
    _coerce_policy,
    prime_living,
    redact_record,
    resolve_living_status,
)
from .shared import client, settings
from .tree_model import (
    CanonicalRecord,
    IdentifierSet,
    Issue,
    TreeSnapshot,
    _norm_key,
    reference_entries,
    type_string,
)
from .tree_reader import read_gramps_tree

CSV_COLUMNS: tuple[str, ...] = (
    "handle",
    "gramps_id",
    "given",
    "surname",
    "suffix",
    "title",
    "nickname",
    "name_type",
    "gender",
    "birth_event_handle",
    "birth_private",
    "birth_date",
    "birth_description",
    "birth_place_handle",
    "birth_place",
    "birth_place_type",
    "birth_place_lat",
    "birth_place_long",
    "birth_place_private",
    "death_event_handle",
    "death_private",
    "death_date",
    "death_description",
    "death_place_handle",
    "death_place",
    "death_place_type",
    "death_place_lat",
    "death_place_long",
    "death_place_private",
    "private",
)

DEFAULT_MAX_ROWS = 50_000
DEFAULT_MAX_BYTES = 64 * 1024 * 1024
DEFAULT_MAX_CELL_CHARS = 1_000_000
MAX_COLUMNS = 128

_FORMULA_CHARS = frozenset("=+-@")
_FORMULA_WHITESPACE = " \t\r\n"
_DELIMITERS = (",", ";", "\t", "|")


class CsvError(ValueError):
    """A fatal, bounded CSV parse/format error."""


@dataclass(frozen=True, slots=True)
class CsvReadResult:
    """Parsed CSV rows plus the detected dialect."""

    rows: list[dict[str, str]]
    encoding: str
    delimiter: str
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class CsvImportStats:
    """Bounded import accounting; skipped rows are never silent."""

    rows_read: int = 0
    rows_imported: int = 0
    rows_skipped_private: int = 0
    rows_skipped_living: int = 0
    events: int = 0
    places: int = 0
    events_skipped_private: int = 0
    places_skipped_private: int = 0
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class CsvExportResult:
    """Serialized CSV and explicit truncation state."""

    text: str
    row_count: int
    truncated: bool
    warnings: tuple[str, ...] = ()


# ---------------------------------------------------------------------------
# Encoding, delimiter, and spreadsheet safety


def decode_csv(data: bytes) -> tuple[str, str]:
    """Decode CSV bytes, returning ``(text, encoding)``.

    BOMs win.  BOM-less UTF-16 is detected from NUL density.  Otherwise UTF-8
    is required and CP1252 is the final single-byte fallback.  Binary payloads
    containing NUL after decoding are rejected.
    """

    if data.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
        raise CsvError("UTF-32 CSV input is not supported; use UTF-8")
    if data.startswith(b"\xef\xbb\xbf"):
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise CsvError(f"Invalid UTF-8 CSV input: {exc}") from exc
        encoding = "UTF-8"
    elif data.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            text = data.decode("utf-16")
        except UnicodeDecodeError as exc:
            raise CsvError(f"Invalid UTF-16 CSV input: {exc}") from exc
        encoding = "UTF-16"
    else:
        sample = data[:4096]
        if len(sample) >= 2 and sample.count(0) * 5 >= len(sample):
            even_nuls = sample[0::2].count(0)
            odd_nuls = sample[1::2].count(0)
            guessed = "utf-16-le" if odd_nuls >= even_nuls else "utf-16-be"
            try:
                text = data.decode(guessed)
            except UnicodeDecodeError:
                text = ""
            if text:
                encoding = "UTF-16"
                if "\x00" in text:
                    raise CsvError("CSV input appears to be binary, not text")
                return text, encoding
        try:
            text = data.decode("utf-8")
            encoding = "UTF-8"
        except UnicodeDecodeError:
            try:
                text = data.decode("cp1252")
            except UnicodeDecodeError as exc:
                raise CsvError(f"Invalid CP1252 CSV input: {exc}") from exc
            encoding = "CP1252"
    if "\x00" in text:
        raise CsvError("CSV input appears to be binary, not text")
    return text, encoding


def detect_delimiter(text: str) -> str:
    """Detect a comma/semicolon/tab/pipe delimiter with a bounded probe."""

    sample = text[:65536]
    if not sample.strip():
        return ","
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters="".join(_DELIMITERS))
        if dialect.delimiter in _DELIMITERS:
            return dialect.delimiter
    except csv.Error:
        pass
    lines = [line for line in sample.splitlines() if line.strip()]
    # A huge first data field can hide the delimiter from the sample.  The
    # header is normally short and still contains every column separator.
    header = lines[0] if lines else ""
    if header:
        try:
            dialect = csv.Sniffer().sniff(
                header, delimiters="".join(_DELIMITERS)
            )
            if dialect.delimiter in _DELIMITERS:
                return dialect.delimiter
        except csv.Error:
            pass
        best = ","
        best_score = 0
        for candidate in _DELIMITERS:
            try:
                count = len(next(csv.reader([header], delimiter=candidate)))
            except (csv.Error, StopIteration):
                continue
            if count >= 2 and count > best_score:
                best_score = count
                best = candidate
        if best_score:
            return best
    best = ","
    best_score = 0
    for candidate in _DELIMITERS:
        try:
            rows = list(csv.reader(lines[:20], delimiter=candidate))
        except csv.Error:
            continue
        counts = [len(row) for row in rows]
        if not counts or len(set(counts)) != 1 or counts[0] < 2:
            continue
        score = counts[0] * len(counts)
        if score > best_score:
            best_score = score
            best = candidate
    return best


def _needs_formula_escape(text: str) -> bool:
    stripped = text.lstrip(_FORMULA_WHITESPACE)
    return bool(stripped) and stripped[0] in _FORMULA_CHARS


def escape_cell(value: Any) -> str:
    """Escape a cell that a spreadsheet could interpret as a formula.

    Apostrophe-leading values are escaped too, so the transform is injective:
    ``unescape_cell(escape_cell(value)) == value`` for every string.
    """

    text = "" if value is None else str(value)
    if text.startswith("'") or _needs_formula_escape(text):
        return "'" + text
    return text


def unescape_cell(value: str) -> str:
    """Reverse :func:`escape_cell` for values written by this module.

    Foreign CSVs are imported literally (see :func:`read_csv`), so a literal
    apostrophe-prefixed cell is never turned into a formula by this function
    unless it is the module's own escaped representation.
    """

    if value.startswith("''"):
        return value[1:]
    if value.startswith("'") and _needs_formula_escape(value[1:]):
        return value[1:]
    return value


# ---------------------------------------------------------------------------
# Date conversion


_GREGORIAN_MONTHS = (
    "JAN",
    "FEB",
    "MAR",
    "APR",
    "MAY",
    "JUN",
    "JUL",
    "AUG",
    "SEP",
    "OCT",
    "NOV",
    "DEC",
)
_FRENCH_MONTHS = (
    "VENDEMIAIRE",
    "BRUMAIRE",
    "FRIMAIRE",
    "NIVOSE",
    "PLUVIOSE",
    "VENTOSE",
    "GERMINAL",
    "FLOREAL",
    "PRAIRIAL",
    "MESSIDOR",
    "THERMIDOR",
    "FRUCTIDOR",
    "COMPLEMENTAIRS",
)
_HEBREW_MONTHS = (
    "TSH",
    "CSH",
    "KSL",
    "TVT",
    "SHV",
    "ADR",
    "ADS",
    "NSN",
    "IYR",
    "SVN",
    "TMZ",
    "AAV",
    "ELL",
)
_CALENDAR_PREFIX = {
    1: "@#DJULIAN@",
    2: "@#DHEBREW@",
    3: "@#DFRENCH_R@",
}


def _month_name(month: int, calendar: int) -> str:
    table = (
        _FRENCH_MONTHS
        if calendar == 3
        else _HEBREW_MONTHS
        if calendar == 2
        else _GREGORIAN_MONTHS
    )
    if 1 <= month <= len(table):
        return table[month - 1]
    return str(month)


def _date_signature(value: Mapping[str, Any]) -> tuple[Any, ...]:
    return (
        int(value.get("modifier") or 0),
        int(value.get("quality") or 0),
        int(value.get("calendar") or 0),
        list(value.get("dateval") or []),
        str(value.get("text") or ""),
    )


def _json_date(value: Mapping[str, Any]) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _format_ymd(
    day: int,
    month: int,
    year: int,
    calendar: int,
    *,
    dual: bool = False,
) -> str:
    if not year:
        return ""
    parts: list[str] = []
    if day:
        parts.append(str(day))
    if month:
        parts.append(_month_name(month, calendar))
    year_text = str(abs(year))
    if dual and year > 0:
        year_text = f"{year}/{((year + 1) % 100):02d}"
    parts.append(year_text + (" BCE" if year < 0 else ""))
    return " ".join(parts)


def parse_date_cell(value: str) -> dict[str, Any] | None:
    """Parse a CSV date cell into a Gramps ``Date`` dictionary.

    Common values use GEDCOM date syntax.  A trailing ``(phrase)`` is kept as
    the date text.  Values that cannot be represented exactly in that syntax
    are written by :func:`format_date` as a canonical JSON object, which this
    function accepts verbatim.
    """

    text = (value or "").strip()
    if not text:
        return None
    if text.startswith("{"):
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            raise CsvError(f"Invalid canonical date JSON: {exc}") from exc
        if not isinstance(payload, dict) or payload.get("_class") != "Date":
            raise CsvError("Canonical date JSON must be a Date object")
        dateval = payload.get("dateval", [])
        if not isinstance(dateval, list) or len(dateval) not in {0, 4, 8}:
            raise CsvError("Canonical date JSON has an invalid dateval")
        if not all(isinstance(item, (int, bool)) for item in dateval):
            raise CsvError("Canonical date JSON has non-integer dateval items")
        for field_name in ("modifier", "quality", "calendar"):
            if not isinstance(payload.get(field_name, 0), int):
                raise CsvError(
                    f"Canonical date JSON has invalid {field_name}"
                )
        if not isinstance(payload.get("text", ""), str):
            raise CsvError("Canonical date JSON has invalid text")
        return payload
    if text.endswith(")") and " (" in text:
        prefix, phrase = text.rsplit(" (", 1)
        candidate = parse_date(prefix)
        if candidate.valid and candidate.modifier != "text":
            result = candidate.as_gramps()
            result["text"] = phrase[:-1]
            return result
    return parse_date(text).as_gramps()


def format_date(value: Any) -> str:
    """Format a Gramps ``Date`` dictionary for a CSV cell.

    The formatter verifies its own output by parsing it back.  If the exact
    canonical value cannot be represented, it falls back to a compact JSON
    object so the round trip remains lossless.
    """

    if not isinstance(value, Mapping):
        return ""
    modifier = int(value.get("modifier") or 0)
    quality = int(value.get("quality") or 0)
    calendar = int(value.get("calendar") or 0)
    text = str(value.get("text") or "")
    dateval = list(value.get("dateval") or [])
    if modifier == 6:
        return f"({text})" if text else _json_date(value)
    day = int(dateval[0]) if len(dateval) > 0 and dateval[0] else 0
    month = int(dateval[1]) if len(dateval) > 1 and dateval[1] else 0
    year = int(dateval[2]) if len(dateval) > 2 and dateval[2] else 0
    dual = bool(dateval[3]) if len(dateval) > 3 else False
    first = _format_ymd(day, month, year, calendar, dual=dual)
    if not first:
        return _json_date(value) if dateval or text else ""
    prefix = _CALENDAR_PREFIX.get(calendar, "")
    if modifier in {4, 5}:
        day2 = int(dateval[4]) if len(dateval) > 4 and dateval[4] else 0
        month2 = int(dateval[5]) if len(dateval) > 5 and dateval[5] else 0
        year2 = int(dateval[6]) if len(dateval) > 6 and dateval[6] else 0
        second = _format_ymd(day2, month2, year2, calendar)
        if not second:
            return _json_date(value)
        body = (
            f"BET {first} AND {second}"
            if modifier == 4
            else f"FROM {first} TO {second}"
        )
    elif modifier == 7:
        body = f"FROM {first}"
    elif modifier == 8:
        body = f"TO {first}"
    elif modifier == 1:
        body = f"BEF {first}"
    elif modifier == 2:
        body = f"AFT {first}"
    elif modifier == 3:
        qualifier = "EST" if quality == 1 else "CAL" if quality == 2 else "ABT"
        body = f"{qualifier} {first}"
    elif modifier == 0:
        if quality in {1, 2}:
            return _json_date(value)
        body = first
    else:
        return _json_date(value)
    if prefix:
        body = f"{prefix} {body}"
    if text:
        body = f"{body} ({text})"
    parsed = parse_date_cell(body)
    if parsed is None or _date_signature(parsed) != _date_signature(value):
        return _json_date(value)
    return body


# ---------------------------------------------------------------------------
# CSV reading


def read_csv(
    data: bytes,
    *,
    max_rows: int = DEFAULT_MAX_ROWS,
    max_bytes: int = DEFAULT_MAX_BYTES,
    max_cell_chars: int = DEFAULT_MAX_CELL_CHARS,
) -> CsvReadResult:
    """Parse bounded CSV bytes into row dictionaries."""

    if len(data) > max_bytes:
        raise CsvError(
            f"CSV input is {len(data)} bytes; the limit is {max_bytes}"
        )
    text, encoding = decode_csv(data)
    # Python's csv module defaults to a 128 KiB field limit.  Raise it to
    # the documented per-cell bound for the duration of this parse (including
    # delimiter detection), then restore the process-wide setting.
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
            raw_header = next(reader)
        except StopIteration as exc:
            raise CsvError("CSV input is empty") from exc
        if len(raw_header) > MAX_COLUMNS:
            raise CsvError(f"CSV has more than {MAX_COLUMNS} columns")
        header = [cell.strip().lower() for cell in raw_header]
        if len(set(header)) != len(header):
            raise CsvError("CSV header contains duplicate column names")
        unknown = sorted(
            {name for name in header if name and name not in CSV_COLUMNS}
        )
        warnings: list[str] = []
        if unknown:
            warnings.append(
                "Ignored unrecognized CSV column(s): " + ", ".join(unknown)
            )
        indexes = {
            name: index
            for index, name in enumerate(header)
            if name in CSV_COLUMNS
        }
        # Only our own exact export header opts into formula unescaping.  A
        # foreign CSV may legitimately contain apostrophe-prefixed literals,
        # so those cells are imported exactly as written.
        native_format = tuple(header) == CSV_COLUMNS
        if not any(
            name in indexes
            for name in ("handle", "gramps_id", "given", "surname")
        ):
            raise CsvError(
                "CSV must include at least one of: handle, gramps_id, "
                "given, surname"
            )
        rows: list[dict[str, str]] = []
        for line_number, values in enumerate(reader, start=2):
            if not values or all(not value.strip() for value in values):
                continue
            if len(values) > len(header):
                raise CsvError(
                    f"CSV line {line_number} has {len(values)} fields; "
                    f"the header has {len(header)}"
                )
            if len(rows) >= max_rows:
                raise CsvError(f"CSV contains more than {max_rows} data rows")
            row: dict[str, str] = {}
            for name, index in indexes.items():
                raw_value = values[index] if index < len(values) else ""
                value = (
                    unescape_cell(raw_value) if native_format else raw_value
                )
                if len(value) > max_cell_chars:
                    raise CsvError(
                        f"CSV line {line_number} column {name!r} exceeds "
                        f"{max_cell_chars} characters"
                    )
                row[name] = value
            rows.append(row)
        return CsvReadResult(
            rows=rows,
            encoding=encoding,
            delimiter=delimiter,
            warnings=tuple(warnings),
        )
    except csv.Error as exc:
        raise CsvError(f"Invalid CSV: {exc}") from exc
    finally:
        csv.field_size_limit(previous_limit)


# ---------------------------------------------------------------------------
# CSV export


def _record_handle(record: CanonicalRecord) -> str:
    return record.handle or record.key


def _target_handle(snapshot: TreeSnapshot, target: str) -> str:
    record = snapshot.records.get(target)
    return _record_handle(record) if record is not None else target


def _payload_for_export(
    snapshot: TreeSnapshot, record: CanonicalRecord
) -> dict[str, Any]:
    """Build the small Gramps-shaped payload the privacy machinery expects."""

    handle = _record_handle(record)
    if record.object_type == "person":
        event_refs = [
            {
                "_class": "EventRef",
                "ref": _target_handle(snapshot, target),
                "role": metadata.get("role", "Primary"),
            }
            for target, metadata in reference_entries(record, "event_ref_list")
        ]
        return {
            "_class": "Person",
            "handle": handle,
            "gramps_id": record.gramps_id,
            "private": record.private,
            "primary_name": deepcopy(record.data.get("primary_name") or {}),
            "gender": record.data.get("gender", 2),
            "event_ref_list": event_refs,
            "family_list": [
                _target_handle(snapshot, target)
                for target in record.refs.get("family_list", [])
            ],
            "parent_family_list": [
                _target_handle(snapshot, target)
                for target in record.refs.get("parent_family_list", [])
            ],
            "attribute_list": deepcopy(record.data.get("attribute_list") or []),
        }
    if record.object_type == "event":
        place_targets = record.refs.get("place") or []
        return {
            "_class": "Event",
            "handle": handle,
            "private": record.private,
            "type": deepcopy(record.data.get("type") or {}),
            "date": deepcopy(record.data.get("date")),
            "description": record.data.get("description", ""),
            "place": _target_handle(snapshot, place_targets[0])
            if place_targets
            else None,
            "attribute_list": deepcopy(record.data.get("attribute_list") or []),
        }
    if record.object_type == "place":
        name = record.data.get("name")
        if isinstance(name, dict):
            name_value = str(name.get("value") or "")
        else:
            name_value = str(record.data.get("title") or "")
        return {
            "_class": "Place",
            "handle": handle,
            "private": record.private,
            "name": {"_class": "PlaceName", "value": name_value},
            "title": str(record.data.get("title") or name_value),
            "place_type": deepcopy(record.data.get("place_type") or {}),
            "lat": str(record.data.get("lat") or ""),
            "long": str(record.data.get("long") or ""),
        }
    return {
        "_class": record.object_type.title(),
        "handle": handle,
        "private": record.private,
    }


def _estimate_living_record(record: CanonicalRecord) -> bool:
    """Estimate living status for a record without a living endpoint."""

    if isinstance(record.facts.get("death"), dict):
        return False
    birth_year = record.facts.get("birth_year")
    if not isinstance(birth_year, int):
        birth = record.facts.get("birth")
        date = birth.get("date") if isinstance(birth, dict) else None
        dateval = date.get("dateval") if isinstance(date, dict) else None
        if isinstance(dateval, list) and len(dateval) >= 3:
            birth_year = dateval[2] if isinstance(dateval[2], int) else None
    if isinstance(birth_year, int) and birth_year > 0:
        if datetime.now(timezone.utc).year - birth_year > 110:
            return False
    return True


def _name_parts(name: Mapping[str, Any]) -> dict[str, str]:
    surnames = name.get("surname_list") or []
    surname = ""
    if surnames and isinstance(surnames[0], dict):
        surname = str(surnames[0].get("surname") or "")
    return {
        "given": str(name.get("first_name") or ""),
        "surname": surname,
        "suffix": str(name.get("suffix") or ""),
        "title": str(name.get("title") or ""),
        "nickname": str(name.get("nick") or ""),
        "name_type": type_string(name.get("type")),
    }


def _gender_text(value: Any) -> str:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return "U"
    return {0: "F", 1: "M", 2: "U", 3: "X"}.get(number, "U")


def _serialize_row(values: list[Any]) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=",", lineterminator="\n")
    writer.writerow([escape_cell(value) for value in values])
    return buffer.getvalue()


def export_people_csv(
    snapshot: TreeSnapshot,
    *,
    policy: PrivacyPolicy | dict[str, Any] | None = None,
    living_by_handle: Mapping[str, bool | None] | None = None,
    max_rows: int = DEFAULT_MAX_ROWS,
    max_bytes: int = DEFAULT_MAX_BYTES,
    max_cell_chars: int = DEFAULT_MAX_CELL_CHARS,
    extra_warnings: tuple[str, ...] = (),
    source_truncated: bool = False,
) -> CsvExportResult:
    """Export people and their birth/death events as bounded CSV."""

    resolved_policy = _coerce_policy(policy)
    living_lookup = dict(living_by_handle or {})
    if not extra_warnings and snapshot.issues:
        extra_warnings = tuple(issue.message for issue in snapshot.issues)
    if snapshot.issues:
        source_truncated = True
    records = list(snapshot.records.values())
    # ``include_private=True`` must not strip references to private records.
    private_handles = (
        set()
        if resolved_policy.include_private
        else {_record_handle(record) for record in records if record.private}
    )
    redacted: dict[tuple[str, str], dict[str, Any]] = {}
    for record in records:
        if record.object_type not in {"person", "event", "place"}:
            continue
        payload = _payload_for_export(snapshot, record)
        handle = _record_handle(record)
        if record.object_type == "person":
            if handle in living_lookup:
                living = living_lookup[handle]
            elif record.handle:
                living = None
            else:
                living = _estimate_living_record(record)
            cleaned = redact_record(
                payload,
                "person",
                resolved_policy,
                living=living,
                private_handles=private_handles,
                preserve_family_refs=living is not False,
            )
        else:
            cleaned = redact_record(
                payload,
                record.object_type,
                resolved_policy,
                private_handles=private_handles,
            )
        if cleaned is not None:
            redacted[(record.object_type, handle)] = cleaned

    rows: list[list[Any]] = []
    for record in sorted(snapshot.by_type("person"), key=lambda item: item.key):
        handle = _record_handle(record)
        person = redacted.get(("person", handle))
        if person is None:
            continue
        name = _name_parts(person.get("primary_name") or {})
        row: dict[str, Any] = {
            "handle": handle,
            "gramps_id": str(person.get("gramps_id") or ""),
            **name,
            "gender": _gender_text(person.get("gender")),
            "birth_event_handle": "",
            "birth_private": "",
            "birth_date": "",
            "birth_description": "",
            "birth_place_handle": "",
            "birth_place": "",
            "birth_place_type": "",
            "birth_place_lat": "",
            "birth_place_long": "",
            "birth_place_private": "",
            "death_event_handle": "",
            "death_private": "",
            "death_date": "",
            "death_description": "",
            "death_place_handle": "",
            "death_place": "",
            "death_place_type": "",
            "death_place_lat": "",
            "death_place_long": "",
            "death_place_private": "",
            "private": "true" if record.private else "false",
        }
        seen_birth = False
        seen_death = False
        for ref in person.get("event_ref_list") or []:
            if not isinstance(ref, dict):
                continue
            event_handle = str(ref.get("ref") or "")
            event = redacted.get(("event", event_handle))
            if event is None:
                continue
            event_type = type_string(event.get("type"))
            if event_type == "Birth" and not seen_birth:
                prefix = "birth"
                seen_birth = True
            elif event_type == "Death" and not seen_death:
                prefix = "death"
                seen_death = True
            else:
                continue
            row[f"{prefix}_event_handle"] = event_handle
            row[f"{prefix}_private"] = (
                "true" if event.get("private") else "false"
            )
            row[f"{prefix}_date"] = format_date(event.get("date"))
            row[f"{prefix}_description"] = str(
                event.get("description") or ""
            )
            place_handle = str(event.get("place") or "")
            place = redacted.get(("place", place_handle))
            if place is not None:
                place_name = place.get("name")
                if isinstance(place_name, dict):
                    place_name = place_name.get("value")
                row[f"{prefix}_place_handle"] = place_handle
                row[f"{prefix}_place"] = str(
                    place_name or place.get("title") or ""
                )
                row[f"{prefix}_place_type"] = type_string(
                    place.get("place_type")
                )
                row[f"{prefix}_place_lat"] = str(place.get("lat") or "")
                row[f"{prefix}_place_long"] = str(place.get("long") or "")
                row[f"{prefix}_place_private"] = (
                    "true" if place.get("private") else "false"
                )
        rows.append([row[column] for column in CSV_COLUMNS])

    header_line = _serialize_row(list(CSV_COLUMNS))
    lines = [header_line]
    total_bytes = len(header_line.encode("utf-8"))
    truncated = False
    cell_truncated = False
    cell_limit = max(1, int(max_cell_chars))
    for row_values in rows:
        if len(lines) - 1 >= max_rows:
            truncated = True
            break
        bounded_values: list[Any] = []
        for column, value in zip(CSV_COLUMNS, row_values):
            text = "" if value is None else str(value)
            if len(text) > cell_limit:
                cell_truncated = True
                if column in {"birth_date", "death_date"}:
                    # Truncating a canonical Date JSON object would make
                    # the cell unparseable.  Drop the date instead; the
                    # truncation warning makes the loss explicit.
                    text = ""
                else:
                    text = text[:cell_limit]
            bounded_values.append(text)
        line = _serialize_row(bounded_values)
        encoded = line.encode("utf-8")
        if total_bytes + len(encoded) > max_bytes:
            truncated = True
            break
        lines.append(line)
        total_bytes += len(encoded)
    warnings: list[str] = list(extra_warnings)
    if cell_truncated:
        truncated = True
        warnings.append(
            "CSV export truncated one or more cells to the configured "
            f"{cell_limit}-character cell limit."
        )
    if truncated:
        warnings.append(
            "CSV export stopped at the configured row/byte/cell limit; "
            "the result is truncated."
        )
    return CsvExportResult(
        text="".join(lines),
        row_count=len(lines) - 1,
        truncated=truncated or source_truncated,
        warnings=tuple(warnings),
    )


# ---------------------------------------------------------------------------
# CSV-to-canonical import


def _parse_bool(value: Any) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "y", "t"}


def _gender_number(value: Any) -> int:
    text = str(value or "").strip().upper()
    if text in {"M", "MALE", "1"}:
        return 1
    if text in {"F", "FEMALE", "0"}:
        return 0
    if text in {"X", "OTHER", "3"}:
        return 3
    return 2


def _year_from_date(value: Mapping[str, Any] | None) -> int | None:
    if not isinstance(value, Mapping):
        return None
    dateval = value.get("dateval")
    if isinstance(dateval, list) and len(dateval) >= 3:
        year = dateval[2]
        if isinstance(year, int) and year > 0:
            return year
    return None


def _living_from_dates(
    birth: Mapping[str, Any] | None,
    death: Mapping[str, Any] | None,
    policy: PrivacyPolicy,
) -> bool:
    """Fail-closed living estimate for a CSV row."""

    death_year = _year_from_date(death)
    if death_year is not None:
        if (
            policy.years_after_death
            and datetime.now(timezone.utc).year - death_year
            <= policy.years_after_death
        ):
            return True
        return False
    birth_year = _year_from_date(birth)
    if birth_year is not None:
        return datetime.now(timezone.utc).year - birth_year <= 110
    return True


def _place_key_for(
    place_keys: dict[tuple[str, str, str], str],
    *,
    name: str,
    lat: str,
    long: str,
) -> str:
    """Return a stable key for a handle-less place, deduped by name/coords."""

    dedupe = (_norm_key(name), lat.strip(), long.strip())
    existing = place_keys.get(dedupe)
    if existing is not None:
        return existing
    digest = hashlib.sha256(
        "|".join(dedupe).encode("utf-8")
    ).hexdigest()[:12]
    key = f"place:csv:{digest}"
    suffix = 1
    base = key
    used = set(place_keys.values())
    while key in used:
        suffix += 1
        key = f"{base}-{suffix}"
    place_keys[dedupe] = key
    return key


def snapshot_from_csv(
    rows: list[dict[str, str]],
    *,
    policy: PrivacyPolicy | dict[str, Any] | None = None,
    source_label: str = "",
) -> tuple[TreeSnapshot, CsvImportStats]:
    """Map bounded CSV rows into a canonical snapshot for diff/review."""

    resolved_policy = _coerce_policy(policy)
    records: dict[str, CanonicalRecord] = {}
    place_keys: dict[tuple[str, str, str], str] = {}
    seen_handles: set[str] = set()
    event_by_handle: dict[str, str] = {}
    event_signatures: dict[str, tuple[Any, ...]] = {}
    place_handle_dedupes: dict[str, tuple[str, str, str]] = {}
    warnings: list[str] = []
    rows_imported = 0
    skipped_private = 0
    skipped_living = 0
    skipped_private_events = 0
    skipped_private_places = 0
    event_count = 0
    place_count = 0

    for row_index, row in enumerate(rows, start=1):
        handle = (row.get("handle") or "").strip()
        gramps_id = (row.get("gramps_id") or "").strip()
        given = row.get("given") or ""
        surname = row.get("surname") or ""
        if not any((handle, gramps_id, given.strip(), surname.strip())):
            warnings.append(f"Row {row_index}: no identity or name; skipped")
            continue
        private = _parse_bool(row.get("private"))
        if private and not resolved_policy.include_private:
            skipped_private += 1
            continue
        if handle:
            if handle in seen_handles:
                raise CsvError(f"Duplicate person handle {handle!r} in CSV")
            seen_handles.add(handle)
            person_key = f"person:{handle}"
        else:
            person_key = f"person:csv:{row_index}"
        birth_date = parse_date_cell(row.get("birth_date") or "")
        death_date = parse_date_cell(row.get("death_date") or "")
        living = _living_from_dates(birth_date, death_date, resolved_policy)
        include_events = True
        if living and resolved_policy.living != "include_all":
            if resolved_policy.living == "full_name_only":
                include_events = False
            else:
                skipped_living += 1
                continue
        surname_entry = (
            [{"_class": "Surname", "surname": surname}] if surname else []
        )
        primary_name: dict[str, Any] = {
            "_class": "Name",
            "first_name": given,
            "surname_list": surname_entry,
        }
        for field_name, column in (
            ("suffix", "suffix"),
            ("title", "title"),
            ("nick", "nickname"),
        ):
            value = row.get(column) or ""
            if value:
                primary_name[field_name] = value
        name_type = row.get("name_type") or ""
        if name_type:
            primary_name["type"] = name_type
        person = CanonicalRecord(
            key=person_key,
            object_type="person",
            handle=handle or None,
            gramps_id=gramps_id or None,
            private=private,
            identifiers=IdentifierSet(gramps_id=gramps_id or None),
            data={
                "primary_name": primary_name,
                "alternate_names": [],
                "gender": _gender_number(row.get("gender")),
                "private": private,
                "event_ref_list": [],
                "family_list": [],
                "parent_family_list": [],
                "address_list": [],
                "attribute_list": [],
                "urls": [],
                "lds_ord_list": [],
                "citation_list": [],
                "note_list": [],
                "media_list": [],
                "person_ref_list": [],
                "birth_ref_index": -1,
                "death_ref_index": -1,
                "tag_list": [],
            },
            refs={
                "event_ref_list": [],
                "family_list": [],
                "parent_family_list": [],
                "citation_list": [],
                "note_list": [],
                "media_list": [],
                "person_ref_list": [],
            },
        )
        records[person_key] = person
        rows_imported += 1

        if not include_events:
            continue

        def add_vital(kind: str, tag: str) -> None:
            nonlocal event_count, place_count
            nonlocal skipped_private_events, skipped_private_places
            date_value = birth_date if kind == "birth" else death_date
            event_handle = (row.get(f"{kind}_event_handle") or "").strip()
            place_handle = (row.get(f"{kind}_place_handle") or "").strip()
            place_name = row.get(f"{kind}_place") or ""
            place_type = (row.get(f"{kind}_place_type") or "").strip()
            place_lat = (row.get(f"{kind}_place_lat") or "").strip()
            place_long = (row.get(f"{kind}_place_long") or "").strip()
            place_private = _parse_bool(row.get(f"{kind}_place_private"))
            event_private = _parse_bool(row.get(f"{kind}_private"))
            description = row.get(f"{kind}_description") or ""
            if date_value is None and not place_name.strip() and not place_handle:
                return
            if event_private and not resolved_policy.include_private:
                skipped_private_events += 1
                return

            place_key: str | None = None
            if place_name.strip() or place_handle:
                if place_private and not resolved_policy.include_private:
                    skipped_private_places += 1
                else:
                    dedupe = (_norm_key(place_name), place_lat, place_long)
                    if place_handle:
                        previous = place_handle_dedupes.get(place_handle)
                        if previous is not None and previous != dedupe:
                            raise CsvError(
                                f"Place handle {place_handle!r} is used for "
                                "different places in CSV"
                            )
                        place_handle_dedupes[place_handle] = dedupe
                        place_key = f"place:{place_handle}"
                    else:
                        place_key = _place_key_for(
                            place_keys,
                            name=place_name,
                            lat=place_lat,
                            long=place_long,
                        )
                    if place_key not in records:
                        place_count += 1
                        records[place_key] = CanonicalRecord(
                            key=place_key,
                            object_type="place",
                            handle=place_handle or None,
                            private=place_private,
                            data={
                                "name": {
                                    "_class": "PlaceName",
                                    "value": place_name,
                                },
                                "title": place_name,
                                "place_type": {
                                    "_class": "PlaceType",
                                    "string": place_type or "Unknown",
                                },
                                "lat": place_lat,
                                "long": place_long,
                                "private": place_private,
                                "alt_names": [],
                                "alt_loc": [],
                                "urls": [],
                                "media_list": [],
                                "citation_list": [],
                                "note_list": [],
                                "tag_list": [],
                                "attribute_list": [],
                            },
                            refs={
                                "citation_list": [],
                                "note_list": [],
                            },
                        )

            event_type = "Birth" if kind == "birth" else "Death"
            signature = (
                event_type,
                _json_date(date_value) if date_value is not None else None,
                place_key,
                event_private,
                description,
            )
            if event_handle:
                existing_key = event_by_handle.get(event_handle)
                if existing_key is not None:
                    if event_signatures[event_handle] != signature:
                        raise CsvError(
                            f"Event handle {event_handle!r} has conflicting "
                            "definitions in CSV"
                        )
                    event_key = existing_key
                else:
                    event_key = f"event:{event_handle}"
                    event_by_handle[event_handle] = event_key
                    event_signatures[event_handle] = signature
            else:
                event_key = f"event:{person_key}:{tag}:0"
                suffix = 1
                base_key = event_key
                while event_key in records:
                    suffix += 1
                    event_key = f"{base_key}-{suffix}"
            if event_key not in records:
                event_count += 1
                records[event_key] = CanonicalRecord(
                    key=event_key,
                    object_type="event",
                    handle=event_handle or None,
                    private=event_private,
                    data={
                        "type": {"_class": "EventType", "string": event_type},
                        "date": date_value,
                        "description": description,
                        "private": event_private,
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
            index = len(person.refs["event_ref_list"])
            person.refs["event_ref_list"].append(event_key)
            person.data["event_ref_list"].append(
                {"_class": "EventRef", "role": "Primary"}
            )
            person.facts[kind] = {
                "type": event_type,
                "date": date_value,
                "place": place_name if place_key else "",
                "place_key": place_key,
            }
            year = _year_from_date(date_value)
            if year is not None:
                person.facts[f"{kind}_year"] = year
            person.data[f"{kind}_ref_index"] = index

        add_vital("birth", "birt")
        add_vital("death", "deat")

    if skipped_private:
        warnings.append(
            f"Skipped {skipped_private} private row(s) under the active policy."
        )
    if skipped_living:
        warnings.append(
            f"Skipped {skipped_living} living/unknown row(s) under the active "
            "policy."
        )
    if skipped_private_events:
        warnings.append(
            f"Skipped {skipped_private_events} private event(s) under the "
            "active policy."
        )
    if skipped_private_places:
        warnings.append(
            f"Skipped {skipped_private_places} private place(s) under the "
            "active policy."
        )
    snapshot = TreeSnapshot(
        records=records,
        source_kind="csv",
        source_label=source_label,
        issues=[Issue(message=message, level="warning") for message in warnings],
    )
    return snapshot, CsvImportStats(
        rows_read=len(rows),
        rows_imported=rows_imported,
        rows_skipped_private=skipped_private,
        rows_skipped_living=skipped_living,
        events=event_count,
        places=place_count,
        events_skipped_private=skipped_private_events,
        places_skipped_private=skipped_private_places,
        warnings=tuple(warnings),
    )


# ---------------------------------------------------------------------------
# MCP tool


async def gramps_export_csv(
    ctx: Context,
    privacy: dict[str, Any] | None = None,
    scope: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Export people and vital events as bounded, privacy-filtered CSV.

    Returns UTF-8 CSV text.  The export never writes to Gramps.  Private and
    living people are filtered with the same policy machinery as other
    exports; spreadsheet formula prefixes are escaped.
    """

    runtime = settings(ctx)
    requested = _coerce_policy(privacy)
    # Reuse the diff/export policy-floor logic without importing diff_tools at
    # module load time (diff_tools imports this module for CSV comparison).
    from .diff_tools import _clamp_policy_for_context

    policy = _clamp_policy_for_context(ctx, "gramps_export_csv", requested)
    max_records = int(getattr(runtime, "diff_max_records", DEFAULT_MAX_ROWS))
    max_bytes = int(getattr(runtime, "diff_max_bytes", DEFAULT_MAX_BYTES))
    snapshot = await read_gramps_tree(
        client(ctx), scope=scope, max_objects=max_records
    )
    source_warnings = tuple(issue.message for issue in snapshot.issues)
    source_truncated = bool(snapshot.issues)
    living_by_handle: dict[str, bool | None] = {}
    if policy.living != "include_all":
        handles = [
            record.handle
            for record in snapshot.by_type("person")
            if record.handle
        ]
        await prime_living(ctx, handles)
        for handle in handles:
            living, _info = await resolve_living_status(ctx, handle, policy)
            living_by_handle[handle] = living
    result = export_people_csv(
        snapshot,
        policy=policy,
        living_by_handle=living_by_handle,
        max_rows=max_records,
        max_bytes=max_bytes,
        max_cell_chars=DEFAULT_MAX_CELL_CHARS,
        extra_warnings=source_warnings,
        source_truncated=source_truncated,
    )
    return {
        "filename": "gramps-people.csv",
        "encoding": "UTF-8",
        "delimiter": ",",
        "row_count": result.row_count,
        "truncated": result.truncated,
        "warnings": list(result.warnings),
        "csv": result.text,
    }


CSV_READ_TOOLS = [gramps_export_csv]
CSV_READ_TITLES = {"gramps_export_csv": "Export people to CSV"}


__all__ = [
    "CSV_COLUMNS",
    "CSV_READ_TITLES",
    "CSV_READ_TOOLS",
    "DEFAULT_MAX_BYTES",
    "DEFAULT_MAX_CELL_CHARS",
    "DEFAULT_MAX_ROWS",
    "CsvError",
    "CsvExportResult",
    "CsvImportStats",
    "CsvReadResult",
    "decode_csv",
    "detect_delimiter",
    "escape_cell",
    "export_people_csv",
    "format_date",
    "gramps_export_csv",
    "parse_date_cell",
    "read_csv",
    "snapshot_from_csv",
    "unescape_cell",
]
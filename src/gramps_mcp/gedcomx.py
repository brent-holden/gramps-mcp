"""Bounded GEDCOM X JSON interoperability with local fidelity reports.

This module implements a documented, deliberately small subset of GEDCOM X
JSON.  It is independent of MCP and of any live Gramps server.  The subset is
meant for deterministic interchange and local round-trip verification, not as
a complete GEDCOM X implementation.

Supported GEDCOM X resources:

* ``persons`` with identifiers, names, gender, facts, source references, notes,
  and a local private-data extension;
* ``relationships`` (``Couple`` and ``ParentChild``) with facts, source
  references, notes, and a local family-grouping extension;
* ``places`` (``PlaceDescription``) with names, type, coordinates, notes, and
  citations;
* ``sourceDescriptions`` for sources, citations, and repositories
  (``agents``), including citation page/confidence/date;
* local ``extension`` data needed to make the documented subset round-trip
  without silently dropping fields that GEDCOM X has no standard slot for.

The local extension namespace is
``https://example.invalid/gramps-mcp/gedcomx``.  It is non-resolving and
reserved for this project.  Standard GEDCOM X consumers can ignore it; the
importer reports any other extension data as unsupported.

Explicit non-goals: full GEDCOM X, GEDCOM X XML, FamilySearch API
synchronization, media payloads, and arbitrary extension vocabularies.
FamilySearch synchronization is represented by
:class:`FamilySearchSyncClient`; the default implementation raises
:class:`FamilySearchNotConfiguredError` because credentials and licensing are
external.  This module never contacts FamilySearch.

See ``docs/gedcomx.md`` for the field-level contract and fidelity semantics.
"""

from __future__ import annotations

import json
import os
import re
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Protocol, runtime_checkable
from urllib.parse import quote, unquote

from .gedcom import parse_date, parse_name_value
from .tree_model import (
    CanonicalRecord,
    IdentifierSet,
    Issue,
    TreeSnapshot,
    reference_entries,
    type_string,
)

GEDCOMX_NAMESPACE = "http://gedcomx.org/"
GEDCOMX_MEDIA_TYPE = "application/x-gedcomx-v1+json"
LOCAL_EXTENSION_URI = "https://example.invalid/gramps-mcp/gedcomx"
LOCAL_IDENTIFIER_BASE = "https://example.invalid/gramps-mcp/identifier/"
CANONICAL_KEY_IDENTIFIER = LOCAL_IDENTIFIER_BASE + "canonical-key"
LOCAL_FACT_TYPE_BASE = "https://example.invalid/gramps-mcp/fact-type/"
LOCAL_NAME_TYPE_BASE = "https://example.invalid/gramps-mcp/name-type/"
LOCAL_NAME_PART_BASE = "https://example.invalid/gramps-mcp/name-part/"

DEFAULT_MAX_BYTES = 64 * 1024 * 1024
DEFAULT_MAX_RECORDS = 100_000
DEFAULT_MAX_STRING_CHARS = 1_000_000
DEFAULT_MAX_DEPTH = 100
DEFAULT_MAX_FINDINGS = 2_000


class GedcomXError(ValueError):
    """A fatal, bounded GEDCOM X parse/format error."""


class FamilySearchNotConfiguredError(RuntimeError):
    """FamilySearch synchronization was requested without external setup."""


@dataclass(frozen=True, slots=True)
class FidelityFinding:
    """One explicit fidelity gap or round-trip loss."""

    code: str
    path: str
    message: str
    severity: str = "warning"  # warning or loss

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "path": self.path,
            "message": self.message,
            "severity": self.severity,
        }


@dataclass(slots=True)
class FidelityReport:
    """Explicit accounting for supported, skipped, and lost structures.

    ``exact`` means no supported field changed during the operation.
    ``complete`` means no unsupported structure was skipped, no data was
    preserved only through the local extension, and no locally-scoped
    identifier/type URI was needed.  A projection (CSV, or GEDCOM X with
    media) can therefore be ``exact`` while not ``complete``.
    """

    format: str
    direction: str
    counts: dict[str, int] = field(default_factory=dict)
    unsupported: list[FidelityFinding] = field(default_factory=list)
    local_extension: list[FidelityFinding] = field(default_factory=list)
    losses: list[FidelityFinding] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def exact(self) -> bool:
        return not self.losses

    @property
    def complete(self) -> bool:
        return not self.unsupported and not self.local_extension

    @property
    def ok(self) -> bool:
        return self.exact

    def add_unsupported(
        self, code: str, path: str, message: str, *, severity: str = "warning"
    ) -> None:
        if len(self.unsupported) < DEFAULT_MAX_FINDINGS:
            self.unsupported.append(
                FidelityFinding(code, path, message, severity)
            )

    def add_local_extension(self, path: str, message: str) -> None:
        if len(self.local_extension) < DEFAULT_MAX_FINDINGS:
            self.local_extension.append(
                FidelityFinding("local-extension", path, message, "warning")
            )

    def add_loss(self, code: str, path: str, message: str) -> None:
        if len(self.losses) < DEFAULT_MAX_FINDINGS:
            self.losses.append(FidelityFinding(code, path, message, "loss"))

    def to_dict(self) -> dict[str, Any]:
        return {
            "format": self.format,
            "direction": self.direction,
            "exact": self.exact,
            "complete": self.complete,
            "ok": self.ok,
            "counts": dict(sorted(self.counts.items())),
            "unsupported": [item.to_dict() for item in self.unsupported],
            "local_extension": [
                item.to_dict() for item in self.local_extension
            ],
            "losses": [item.to_dict() for item in self.losses],
            "warnings": list(self.warnings),
        }

    def summary(self) -> str:
        return (
            f"{self.format} {self.direction}: "
            f"exact={self.exact} complete={self.complete} "
            f"unsupported={len(self.unsupported)} "
            f"local_extension={len(self.local_extension)} "
            f"losses={len(self.losses)}"
        )


class GedcomXExportResult(dict):
    """Serialized GEDCOM X document plus its export fidelity report.

    The result is also the document mapping, so callers may use either
    ``result.document["persons"]`` or ``result["persons"]``.
    """

    def __init__(
        self, document: dict[str, Any], report: FidelityReport
    ) -> None:
        super().__init__(document)
        self.document = self
        self.report = report

    def to_json(self, *, indent: int | None = 2) -> str:
        return json.dumps(self.document, ensure_ascii=False, indent=indent) + "\n"

    @property
    def text(self) -> str:
        return self.to_json()

    def to_dict(self) -> dict[str, Any]:
        return dict(self)


@dataclass(slots=True)
class GedcomXImportResult:
    """Canonical snapshot plus its import fidelity report."""

    snapshot: TreeSnapshot
    report: FidelityReport

    @property
    def records(self) -> dict[str, CanonicalRecord]:
        return self.snapshot.records

    @property
    def issues(self) -> list[Issue]:
        return self.snapshot.issues

    def by_type(self, object_type: str) -> list[CanonicalRecord]:
        return self.snapshot.by_type(object_type)

    def get(self, key: str | None) -> CanonicalRecord | None:
        return self.snapshot.get(key)

    def __getitem__(self, key: str) -> Any:
        if key in {"records", "issues", "source_kind", "source_label"}:
            return getattr(self.snapshot, key)
        return self.snapshot.records[key]


@dataclass(slots=True)
class GedcomXRoundtripResult:
    """Result of export -> import -> semantic comparison."""

    document: dict[str, Any]
    snapshot: TreeSnapshot
    report: FidelityReport
    export_report: FidelityReport
    import_report: FidelityReport

    def to_json(self, *, indent: int | None = 2) -> str:
        return json.dumps(self.document, ensure_ascii=False, indent=indent) + "\n"


# ---------------------------------------------------------------------------
# FamilySearch synchronization interface (external by design)


@runtime_checkable
class FamilySearchSyncClient(Protocol):
    """Explicit interface for a future FamilySearch synchronization client.

    Implementations require FamilySearch credentials, an approved
    application, and an appropriate data license.  None of those are part of
    this repository.  The local implementation is
    :class:`UnconfiguredFamilySearchSync`.
    """

    def fetch_person(self, person_id: str) -> Mapping[str, Any]:
        """Return one GEDCOM X person by FamilySearch identifier."""

    def push_person(self, person: Mapping[str, Any]) -> str:
        """Create or update a person and return its FamilySearch identifier."""

    def sync_snapshot(self, snapshot: TreeSnapshot) -> FidelityReport:
        """Synchronize a local snapshot and return a fidelity report."""


class UnconfiguredFamilySearchSync:
    """Fail-closed FamilySearch client used until external setup exists."""

    def _raise(self) -> None:
        raise FamilySearchNotConfiguredError(
            "FamilySearch API synchronization is not configured. "
            "Credentials, application approval, and licensing are external; "
            "this repository does not contact FamilySearch."
        )

    def fetch_person(self, person_id: str) -> Mapping[str, Any]:
        self._raise()
        raise AssertionError("unreachable")

    def push_person(self, person: Mapping[str, Any]) -> str:
        self._raise()
        raise AssertionError("unreachable")

    def sync_snapshot(self, snapshot: TreeSnapshot) -> FidelityReport:
        self._raise()
        raise AssertionError("unreachable")


def get_familysearch_sync_client() -> FamilySearchSyncClient:
    """Return the explicit, currently unconfigured FamilySearch client."""

    return UnconfiguredFamilySearchSync()


def sync_with_familysearch(snapshot: TreeSnapshot) -> FidelityReport:
    """Always raise the documented external-configuration error locally."""

    return get_familysearch_sync_client().sync_snapshot(snapshot)


# Backwards-friendly short names for callers that prefer them.
FamilySearchClient = FamilySearchSyncClient
FamilySearchNotConfigured = FamilySearchNotConfiguredError
NotConfiguredFamilySearchClient = UnconfiguredFamilySearchSync


# ---------------------------------------------------------------------------
# Small helpers


class _IdAllocator:
    def __init__(self) -> None:
        self.used: set[str] = set()

    def make(self, seed: str) -> str:
        base = re.sub(r"[^A-Za-z0-9_-]+", "-", seed).strip("-") or "resource"
        if base[0].isdigit():
            base = f"r-{base}"
        candidate = base
        suffix = 2
        while candidate in self.used:
            candidate = f"{base}-{suffix}"
            suffix += 1
        self.used.add(candidate)
        return candidate


def _local_uri(base: str, value: str) -> str:
    return base + quote(value, safe="")


def _local_value(uri: str, base: str) -> str | None:
    if not uri.startswith(base):
        return None
    return unquote(uri[len(base) :])


def _resource_ref(resource_id: str) -> dict[str, str]:
    return {"resource": f"#{resource_id}"}


def _source_ref(resource_id: str) -> dict[str, str]:
    return {"description": f"#{resource_id}"}


def _ref_target(value: Any) -> str | None:
    if not isinstance(value, Mapping):
        return None
    target = value.get("resource")
    if target is None:
        target = value.get("description")
    if not isinstance(target, str) or not target.strip():
        return None
    target = target.strip()
    return target[1:] if target.startswith("#") else target


def _ext_bucket(payload: Mapping[str, Any]) -> Mapping[str, Any]:
    extension = payload.get("extension")
    if not isinstance(extension, Mapping):
        return {}
    bucket = extension.get(LOCAL_EXTENSION_URI)
    if bucket is None:
        bucket = extension.get("grampsMcp")
    return bucket if isinstance(bucket, Mapping) else {}


def _ext_get(payload: Mapping[str, Any], key: str, default: Any = None) -> Any:
    return _ext_bucket(payload).get(key, default)


def _ext_put(payload: dict[str, Any], **values: Any) -> None:
    # Empty strings carry no information; omitting them keeps exported
    # metadata aligned with canonical records that simply lack the key.
    cleaned = {
        key: value
        for key, value in values.items()
        if value is not None and value != ""
    }
    if not cleaned:
        return
    extension = payload.get("extension")
    if not isinstance(extension, dict):
        extension = {}
        payload["extension"] = extension
    bucket = extension.get(LOCAL_EXTENSION_URI)
    if not isinstance(bucket, dict):
        bucket = {}
        extension[LOCAL_EXTENSION_URI] = bucket
    bucket.update(cleaned)


def _mark_local_extension_usage(
    document: Mapping[str, Any], report: FidelityReport
) -> None:
    """Record every place where meaning depends on the local extension.

    This is what makes ``complete`` honest: canonical keys, private flags,
    exact dates, family grouping, citation metadata, and local identifier or
    type URIs are all local-only semantics even when the standard members are
    also populated.
    """

    local_prefixes = (
        LOCAL_IDENTIFIER_BASE,
        LOCAL_FACT_TYPE_BASE,
        LOCAL_NAME_TYPE_BASE,
        LOCAL_NAME_PART_BASE,
    )

    def walk(value: Any, path: str) -> None:
        if isinstance(value, Mapping):
            extension = value.get("extension")
            if isinstance(extension, Mapping):
                for uri, bucket in extension.items():
                    if uri not in {LOCAL_EXTENSION_URI, "grampsMcp"}:
                        continue
                    if isinstance(bucket, Mapping):
                        for key in sorted(bucket):
                            report.add_local_extension(
                                f"{path}/extension/{uri}/{key}",
                                f"local extension member {key!r} carries "
                                "data with no standard GEDCOM X equivalent",
                            )
            identifiers = value.get("identifiers")
            if isinstance(identifiers, Mapping):
                for uri in sorted(identifiers):
                    if isinstance(uri, str) and uri.startswith(
                        LOCAL_IDENTIFIER_BASE
                    ):
                        report.add_local_extension(
                            f"{path}/identifiers/{uri}",
                            f"identifier type {uri!r} is local to this project",
                        )
            for key, item in value.items():
                if key in {"extension", "identifiers"}:
                    continue
                child_path = f"{path}/{key}"
                if isinstance(item, str):
                    if item.startswith(local_prefixes):
                        report.add_local_extension(
                            child_path,
                            f"local identifier/type URI {item!r} is required "
                            "to preserve this value",
                        )
                else:
                    walk(item, child_path)
        elif isinstance(value, list):
            for index, item in enumerate(value):
                walk(item, f"{path}/{index}")

    walk(document, "$")


def _text_value(value: Any) -> str:
    if isinstance(value, Mapping):
        return str(value.get("value") or "")
    return str(value or "")


def _styled_text(value: Any) -> str:
    if isinstance(value, Mapping):
        return str(value.get("string") or value.get("value") or "")
    return str(value or "")


def _bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in {"1", "true", "yes", "y"}


def _nonempty(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, (list, dict, tuple, set, str)):
        return bool(value)
    return True


# ---------------------------------------------------------------------------
# Type vocabularies

_GENDER_TO_URI = {
    0: GEDCOMX_NAMESPACE + "Female",
    1: GEDCOMX_NAMESPACE + "Male",
    2: GEDCOMX_NAMESPACE + "Unknown",
}
_URI_TO_GENDER = {
    GEDCOMX_NAMESPACE + "Female": 0,
    GEDCOMX_NAMESPACE + "Male": 1,
    GEDCOMX_NAMESPACE + "Unknown": 2,
    GEDCOMX_NAMESPACE + "Intersex": 3,
}

_NAME_TYPE_TO_URI = {
    "Birth Name": GEDCOMX_NAMESPACE + "BirthName",
    "Married Name": GEDCOMX_NAMESPACE + "MarriedName",
    "Also Known As": GEDCOMX_NAMESPACE + "AlsoKnownAs",
    "Nickname": GEDCOMX_NAMESPACE + "Nickname",
    "Formal": GEDCOMX_NAMESPACE + "Formal",
    "Religious": GEDCOMX_NAMESPACE + "Religious",
}
_URI_TO_NAME_TYPE = {value: key for key, value in _NAME_TYPE_TO_URI.items()}

_FACT_TYPE_TO_URI = {
    "Birth": "Birth",
    "Death": "Death",
    "Burial": "Burial",
    "Cremation": "Cremation",
    "Christening": "Christening",
    "Adult Christening": "AdultChristening",
    "Baptism": "Baptism",
    "Bar Mitzvah": "BarMitzvah",
    "Bas Mitzvah": "BasMitzvah",
    "Bat Mitzvah": "BatMitzvah",
    "Blessing": "Blessing",
    "Confirmation": "Confirmation",
    "Emigration": "Emigration",
    "Immigration": "Immigration",
    "Naturalization": "Naturalization",
    "Residence": "Residence",
    "Census": "Census",
    "Occupation": "Occupation",
    "Education": "Education",
    "Graduation": "Graduation",
    "Retirement": "Retirement",
    "Will": "Will",
    "Probate": "Probate",
    "Religion": "Religion",
    "Ordination": "Ordination",
    "Adoption": "Adoption",
    "Divorce": "Divorce",
    "Annulment": "Annulment",
    "Engagement": "Engagement",
    "Marriage": "Marriage",
    "Marriage Banns": "MarriageBanns",
    "Marriage Contract": "MarriageContract",
    "Marriage License": "MarriageLicense",
    "Marriage Settlement": "MarriageSettlement",
    "Divorce Filing": "DivorceFiling",
    "Cause of Death": "CauseOfDeath",
    "Event": "Fact",
}
_URI_TO_FACT_TYPE = {
    GEDCOMX_NAMESPACE + uri: name for name, uri in _FACT_TYPE_TO_URI.items()
}

_MONTHS = (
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


def _fact_type_to_uri(name: str) -> tuple[str, bool]:
    uri = _FACT_TYPE_TO_URI.get(name)
    if uri is not None:
        return GEDCOMX_NAMESPACE + uri, True
    return _local_uri(LOCAL_FACT_TYPE_BASE, name or "Event"), False


def _fact_type_from_uri(uri: str) -> tuple[str, bool]:
    if uri in _URI_TO_FACT_TYPE:
        return _URI_TO_FACT_TYPE[uri], True
    local = _local_value(uri, LOCAL_FACT_TYPE_BASE)
    if local is not None:
        return local or "Event", True
    if uri.startswith(GEDCOMX_NAMESPACE):
        token = uri[len(GEDCOMX_NAMESPACE) :]
        words = re.sub(r"(?<!^)(?=[A-Z])", " ", token).strip()
        return words or "Event", False
    return uri or "Event", False


def _name_type_to_uri(name: str) -> tuple[str, bool]:
    uri = _NAME_TYPE_TO_URI.get(name)
    if uri is not None:
        return uri, True
    return _local_uri(LOCAL_NAME_TYPE_BASE, name or "Also Known As"), False


def _name_type_from_uri(uri: str) -> tuple[str, bool]:
    if uri in _URI_TO_NAME_TYPE:
        return _URI_TO_NAME_TYPE[uri], True
    local = _local_value(uri, LOCAL_NAME_TYPE_BASE)
    if local is not None:
        return local, False
    return uri, False


# ---------------------------------------------------------------------------
# Date conversion


def _month_name(month: int, calendar: int) -> str:
    if calendar == 3 and 1 <= month <= len(_FRENCH_MONTHS):
        return _FRENCH_MONTHS[month - 1]
    if calendar == 2 and 1 <= month <= len(_HEBREW_MONTHS):
        return _HEBREW_MONTHS[month - 1]
    if 1 <= month <= 12:
        return _MONTHS[month - 1]
    return str(month)


def _date_part(day: int, month: int, year: int, calendar: int) -> str:
    pieces: list[str] = []
    if day:
        pieces.append(str(day))
    if month:
        pieces.append(_month_name(month, calendar))
    if year:
        pieces.append(str(abs(year)))
    return " ".join(pieces)


def _date_original(value: Mapping[str, Any]) -> str:
    modifier = int(value.get("modifier") or 0)
    text = str(value.get("text") or "")
    if modifier == 6:
        return text
    dateval = value.get("dateval")
    if not isinstance(dateval, list) or len(dateval) < 3:
        return text
    calendar = int(value.get("calendar") or 0)
    day, month, year = (int(dateval[0] or 0), int(dateval[1] or 0), int(dateval[2] or 0))
    second = (0, 0, 0)
    if len(dateval) >= 7:
        second = (
            int(dateval[4] or 0),
            int(dateval[5] or 0),
            int(dateval[6] or 0),
        )
    first_text = _date_part(day, month, year, calendar)
    second_text = _date_part(*second, calendar)
    if year < 0:
        first_text = f"{first_text} BCE".strip()
    if second[2] < 0:
        second_text = f"{second_text} BCE".strip()
    prefix = {
        0: "",
        1: "BEF ",
        2: "AFT ",
        3: "ABT ",
        7: "FROM ",
        8: "TO ",
    }.get(modifier, "")
    quality = int(value.get("quality") or 0)
    if modifier == 3 and quality == 1:
        prefix = "EST "
    elif modifier == 3 and quality == 2:
        prefix = "CAL "
    if modifier == 4:
        body = f"BET {first_text} AND {second_text}".strip()
    elif modifier == 5:
        body = f"FROM {first_text} TO {second_text}".strip()
    else:
        body = f"{prefix}{first_text}".strip()
    calendar_prefix = {
        1: "@#DJULIAN@ ",
        2: "@#DHEBREW@ ",
        3: "@#DFRENCH R@ ",
    }.get(calendar, "")
    if calendar_prefix and body:
        body = calendar_prefix + body
    return body or text


def _date_formal(value: Mapping[str, Any]) -> str | None:
    if int(value.get("modifier") or 0) != 0:
        return None
    if int(value.get("quality") or 0) != 0:
        return None
    if int(value.get("calendar") or 0) != 0:
        return None
    dateval = value.get("dateval")
    if not isinstance(dateval, list) or len(dateval) < 3:
        return None
    day, month, year = (int(dateval[0] or 0), int(dateval[1] or 0), int(dateval[2] or 0))
    if not year:
        return None
    result = f"{year:+05d}"
    if month:
        result += f"-{month:02d}"
        if day:
            result += f"-{day:02d}"
    return result


def _date_to_gedcomx(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    result: dict[str, Any] = {}
    original = _date_original(value)
    if original:
        result["original"] = original
    formal = _date_formal(value)
    if formal:
        result["formal"] = formal
    text = str(value.get("text") or "")
    if text:
        result["normalized"] = [{"value": text}]
    # The standard fields are for other GEDCOM X consumers.  The local
    # extension makes the documented subset locally lossless, including
    # modifiers, calendars, quality, and display text.
    _ext_put(result, grampsDate=deepcopy(dict(value)))
    return result or None


_FORMAL_RE = re.compile(
    r"^(?P<year>[+-]\d{4,})(?:-(?P<month>\d{2}))?(?:-(?P<day>\d{2}))?$"
)


def _date_from_formal(value: str) -> dict[str, Any] | None:
    text = value.strip()
    modifier = 0
    if text.startswith("?"):
        modifier = 3
        text = text[1:]
    match = _FORMAL_RE.match(text)
    if match is None:
        return None
    year = int(match.group("year"))
    month = int(match.group("month") or 0)
    day = int(match.group("day") or 0)
    return {
        "_class": "Date",
        "calendar": 0,
        "dateval": [day, month, year, False],
        "modifier": modifier,
        "quality": 0,
    }


def _date_from_gedcomx(
    value: Any,
    *,
    path: str = "date",
    report: FidelityReport | None = None,
) -> dict[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    if report is not None:
        _check_keys(value, _ALLOWED_DATE, path, report)
        normalized = value.get("normalized")
        if isinstance(normalized, list):
            for index, item in enumerate(normalized):
                if isinstance(item, Mapping):
                    _check_keys(
                        item,
                        _ALLOWED_TEXT_VALUE,
                        f"{path}.normalized[{index}]",
                        report,
                    )
    local = _ext_get(value, "grampsDate")
    if isinstance(local, Mapping):
        local_date = deepcopy(dict(local))
        local_date["_class"] = "Date"
        return local_date
    original = str(value.get("original") or "")
    result: dict[str, Any] | None = None
    if original.strip():
        parsed = parse_date(original)
        result = parsed.as_gramps()
        if not parsed.valid:
            formal = _date_from_formal(str(value.get("formal") or ""))
            if formal is not None:
                result = formal
    if result is None:
        formal = _date_from_formal(str(value.get("formal") or ""))
        if formal is not None:
            result = formal
    if result is None:
        if not original:
            return None
        result = parse_date("").as_gramps()
        result["text"] = original
    normalized = value.get("normalized")
    if isinstance(normalized, list) and normalized:
        text = _text_value(normalized[0])
        if text:
            result["text"] = text
    return result


# ---------------------------------------------------------------------------
# Export


def _export_identifiers(record: CanonicalRecord) -> dict[str, list[str]]:
    identifiers: dict[str, list[str]] = {}
    gramps_id = record.gramps_id or record.identifiers.gramps_id
    if gramps_id:
        identifiers.setdefault(GEDCOMX_NAMESPACE + "Primary", []).append(
            str(gramps_id)
        )
    for kind in ("refn", "rin", "uid", "afn", "rfn"):
        values = getattr(record.identifiers, kind)
        if values:
            identifiers[LOCAL_IDENTIFIER_BASE + kind] = [str(v) for v in values]
    for index, value in enumerate(record.identifiers.exid):
        type_ = (
            record.identifiers.exid_types[index]
            if index < len(record.identifiers.exid_types)
            else ""
        )
        uri = LOCAL_IDENTIFIER_BASE + "exid"
        if type_:
            uri += "/" + quote(type_, safe="")
        identifiers.setdefault(uri, []).append(str(value))
    identifiers[CANONICAL_KEY_IDENTIFIER] = [record.key]
    return identifiers


def _full_name(name: Mapping[str, Any]) -> str:
    pieces = [
        str(name.get("title") or "").strip(),
        str(name.get("first_name") or "").strip(),
    ]
    for surname in name.get("surname_list") or []:
        if isinstance(surname, Mapping):
            prefix = str(surname.get("prefix") or "").strip()
            value = str(surname.get("surname") or "").strip()
            pieces.append(" ".join(part for part in (prefix, value) if part))
        else:
            pieces.append(str(surname or "").strip())
    suffix = str(name.get("suffix") or "").strip()
    if suffix:
        pieces.append(suffix)
    text = " ".join(piece for piece in pieces if piece)
    nickname = str(name.get("nick") or "").strip()
    if nickname:
        text = f"{text} ({nickname})".strip()
    return text


def _export_name(
    name: Mapping[str, Any],
    *,
    preferred: bool,
    report: FidelityReport | None = None,
) -> dict[str, Any]:
    parts: list[dict[str, Any]] = []
    used_local_part = False

    def add_part(type_uri: str, value: Any) -> None:
        nonlocal used_local_part
        text = str(value or "")
        if text:
            parts.append({"type": type_uri, "value": text})
            if type_uri.startswith(LOCAL_NAME_PART_BASE):
                used_local_part = True

    add_part(GEDCOMX_NAMESPACE + "Prefix", name.get("title"))
    add_part(GEDCOMX_NAMESPACE + "Given", name.get("first_name"))
    for surname in name.get("surname_list") or []:
        if isinstance(surname, Mapping):
            add_part(
                LOCAL_NAME_PART_BASE + "surname-prefix",
                surname.get("prefix"),
            )
            add_part(GEDCOMX_NAMESPACE + "Surname", surname.get("surname"))
        else:
            add_part(GEDCOMX_NAMESPACE + "Surname", surname)
    add_part(GEDCOMX_NAMESPACE + "Suffix", name.get("suffix"))
    add_part(GEDCOMX_NAMESPACE + "Nickname", name.get("nick"))
    form: dict[str, Any] = {"fullText": _full_name(name)}
    if parts:
        form["parts"] = parts
    payload: dict[str, Any] = {"nameForms": [form]}
    name_type = type_string(name.get("type"))
    if name_type:
        type_uri, standard = _name_type_to_uri(name_type)
        payload["type"] = type_uri
        if not standard:
            _ext_put(payload, nameType=name_type)
            if report is not None:
                report.add_unsupported(
                    "custom-name-type",
                    str(name.get("first_name") or name_type),
                    f"name type {name_type!r} uses the local GEDCOM X type URI",
                )
    if used_local_part and report is not None:
        report.add_unsupported(
            "local-name-part",
            str(name.get("first_name") or "name"),
            "surname prefix uses the local GEDCOM X name-part URI",
        )
    if preferred:
        payload["preferred"] = True
    if _bool(name.get("private")):
        _ext_put(payload, private=True)
    return payload


def _export_note(
    note: CanonicalRecord,
    *,
    include_id: bool,
    key_ids: Mapping[str, str],
    report: FidelityReport | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    if include_id:
        payload["id"] = key_ids[note.key]
    text = _styled_text(note.data.get("text"))
    if text:
        payload["text"] = text
    citations: list[dict[str, Any]] = []
    for target in note.refs.get("citation_list") or []:
        if target in key_ids:
            citations.append(_source_ref(key_ids[target]))
        elif report is not None:
            report.add_loss(
                "missing-citation",
                note.key,
                f"citation reference {target!r} has no exported citation",
            )
    if citations:
        payload["citations"] = citations
    note_format = note.data.get("format")
    _ext_put(
        payload,
        canonicalKey=note.key,
        noteType=type_string(note.data.get("type")),
        private=True if note.private else None,
        format=int(note_format) if isinstance(note_format, int) and note_format else None,
        identifiers=_export_identifiers(note),
    )
    return payload


def _export_notes(
    record: CanonicalRecord,
    records: Mapping[str, CanonicalRecord],
    key_ids: Mapping[str, str],
    emitted_note_ids: set[str],
    report: FidelityReport | None = None,
) -> list[dict[str, Any]]:
    notes: list[dict[str, Any]] = []
    for target in record.refs.get("note_list") or []:
        note = records.get(target)
        if note is None or note.object_type != "note":
            if report is not None:
                report.add_loss(
                    "missing-note",
                    record.key,
                    f"note reference {target!r} has no exported note",
                )
            continue
        include_id = note.key not in emitted_note_ids
        emitted_note_ids.add(note.key)
        notes.append(
            _export_note(
                note,
                include_id=include_id,
                key_ids=key_ids,
                report=report,
            )
        )
    return notes


def _export_source_refs(
    record: CanonicalRecord,
    key_ids: Mapping[str, str],
    report: FidelityReport,
) -> list[dict[str, Any]]:
    refs: list[dict[str, Any]] = []
    for target in record.refs.get("citation_list") or []:
        if target in key_ids:
            refs.append(_source_ref(key_ids[target]))
        else:
            report.add_loss(
                "missing-citation",
                record.key,
                f"citation reference {target!r} has no exported citation",
            )
    return refs


_UNSUPPORTED_FIELDS = {
    "person": {
        "address_list",
        "attribute_list",
        "urls",
        "lds_ord_list",
        "media_list",
        "person_ref_list",
        "tag_list",
    },
    "family": {"media_list", "attribute_list", "lds_ord_list", "tag_list"},
    "event": {"attribute_list", "media_list", "tag_list"},
    "source": {"media_list", "attribute_list", "tag_list"},
    "citation": {"media_list", "attribute_list", "tag_list"},
    "place": {
        "alt_names",
        "alt_loc",
        "urls",
        "media_list",
        "attribute_list",
        "tag_list",
    },
    "repository": {"address_list", "urls", "tag_list", "attribute_list"},
    "note": {"attribute_list", "note_list", "tag_list"},
    "media": set(),
}


def _report_record_gaps(
    record: CanonicalRecord, report: FidelityReport
) -> None:
    unsupported = _UNSUPPORTED_FIELDS.get(record.object_type, set())
    present = [
        name
        for name in sorted(unsupported)
        if _nonempty(record.data.get(name))
    ]
    if record.object_type == "media":
        report.add_unsupported(
            "media-record",
            record.key,
            "media records are outside the GEDCOM X subset; metadata omitted",
        )
        return
    if present:
        report.add_unsupported(
            "record-fields",
            record.key,
            f"{record.object_type} fields outside the subset: "
            + ", ".join(present),
        )
    if record.change is not None:
        report.add_unsupported(
            "change-timestamp",
            record.key,
            "Gramps change timestamps are not in the subset",
        )
    extra_facts = set(record.facts) - {
        "birth",
        "birth_year",
        "death",
        "death_year",
        "place",
    }
    if extra_facts:
        report.add_unsupported(
            "derived-facts",
            record.key,
            "derived facts not exported: " + ", ".join(sorted(extra_facts)),
        )


def _export_fact(
    event: CanonicalRecord,
    *,
    records: Mapping[str, CanonicalRecord],
    key_ids: Mapping[str, str],
    emitted_note_ids: set[str],
    report: FidelityReport,
    ref_metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    event_type = type_string(event.data.get("type")) or "Event"
    type_uri, standard = _fact_type_to_uri(event_type)
    payload: dict[str, Any] = {"id": key_ids[event.key], "type": type_uri}
    if not standard:
        report.add_unsupported(
            "custom-fact-type",
            event.key,
            f"event type {event_type!r} uses the local GEDCOM X type URI",
        )
    date = _date_to_gedcomx(event.data.get("date"))
    if date is not None:
        payload["date"] = date
    description = str(event.data.get("description") or "")
    if description:
        payload["value"] = description
    place_targets = event.refs.get("place") or []
    if place_targets:
        target = place_targets[0]
        place = records.get(target)
        if place is not None:
            title = str(
                place.data.get("title")
                or type_string(place.data.get("name"))
                or ""
            )
            payload["place"] = {
                "original": title,
                "description": f"#{key_ids[target]}",
            }
        else:
            payload["place"] = {
                "original": str(event.facts.get("place") or "")
            }
            report.add_loss(
                "missing-place",
                event.key,
                f"place reference {target!r} has no exported place",
            )
    elif event.facts.get("place"):
        payload["place"] = {"original": str(event.facts["place"])}
    sources = _export_source_refs(event, key_ids, report)
    if sources:
        payload["sources"] = sources
    notes = _export_notes(event, records, key_ids, emitted_note_ids, report)
    if notes:
        payload["notes"] = notes
    _ext_put(
        payload,
        canonicalKey=event.key,
        private=True if event.private else None,
        identifiers=_export_identifiers(event),
        eventRef=dict(ref_metadata) if ref_metadata else None,
    )
    return payload


def _export_person(
    record: CanonicalRecord,
    *,
    records: Mapping[str, CanonicalRecord],
    key_ids: Mapping[str, str],
    emitted_note_ids: set[str],
    report: FidelityReport,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": key_ids[record.key],
        "identifiers": _export_identifiers(record),
    }
    raw_gender = record.data.get("gender", 2)
    try:
        gender = int(raw_gender)
    except (TypeError, ValueError):
        gender = 2
    if gender in _GENDER_TO_URI:
        payload["gender"] = {"type": _GENDER_TO_URI[gender]}
    else:
        payload["gender"] = {"type": _GENDER_TO_URI[2]}
        _ext_put(payload, gender=gender)
    names: list[dict[str, Any]] = []
    primary = record.data.get("primary_name")
    if isinstance(primary, Mapping):
        names.append(_export_name(primary, preferred=True, report=report))
    for alternate in record.data.get("alternate_names") or []:
        if isinstance(alternate, Mapping):
            names.append(
                _export_name(alternate, preferred=False, report=report)
            )
    if names:
        payload["names"] = names
    facts: list[dict[str, Any]] = []
    for target, metadata in reference_entries(record, "event_ref_list"):
        event = records.get(target)
        if event is None or event.object_type != "event":
            report.add_loss(
                "missing-event",
                record.key,
                f"event reference {target!r} has no exported event",
            )
            continue
        ref_metadata = dict(metadata)
        ref_metadata.setdefault("_class", "EventRef")
        ref_metadata.setdefault("role", "Primary")
        facts.append(
            _export_fact(
                event,
                records=records,
                key_ids=key_ids,
                emitted_note_ids=emitted_note_ids,
                report=report,
                ref_metadata=ref_metadata,
            )
        )
    if facts:
        payload["facts"] = facts
    sources = _export_source_refs(record, key_ids, report)
    if sources:
        payload["sources"] = sources
    notes = _export_notes(record, records, key_ids, emitted_note_ids, report)
    if notes:
        payload["notes"] = notes
    _ext_put(
        payload,
        private=True if record.private else None,
        birthRefIndex=(
            int(record.data["birth_ref_index"])
            if isinstance(record.data.get("birth_ref_index"), int)
            and record.data.get("birth_ref_index", -1) >= 0
            else None
        ),
        deathRefIndex=(
            int(record.data["death_ref_index"])
            if isinstance(record.data.get("death_ref_index"), int)
            and record.data.get("death_ref_index", -1) >= 0
            else None
        ),
    )
    return payload


def _export_place(
    record: CanonicalRecord,
    *,
    key_ids: Mapping[str, str],
    emitted_note_ids: set[str],
    records: Mapping[str, CanonicalRecord],
    report: FidelityReport,
) -> dict[str, Any]:
    title = str(
        record.data.get("title")
        or type_string(record.data.get("name"))
        or ""
    )
    payload: dict[str, Any] = {
        "id": key_ids[record.key],
        "names": [{"value": title}],
    }
    place_type = type_string(record.data.get("place_type"))
    if place_type:
        payload["type"] = place_type
    lat = str(record.data.get("lat") or "")
    long = str(record.data.get("long") or "")
    if lat:
        try:
            payload["latitude"] = float(lat)
        except ValueError:
            report.add_unsupported(
                "place-coordinate",
                record.key,
                f"non-numeric latitude {lat!r} preserved in local extension",
            )
    if long:
        try:
            payload["longitude"] = float(long)
        except ValueError:
            report.add_unsupported(
                "place-coordinate",
                record.key,
                f"non-numeric longitude {long!r} preserved in local extension",
            )
    identifiers = _export_identifiers(record)
    if identifiers:
        payload["identifiers"] = identifiers
    sources = _export_source_refs(record, key_ids, report)
    if sources:
        payload["sources"] = sources
    notes = _export_notes(record, records, key_ids, emitted_note_ids, report)
    if notes:
        payload["notes"] = notes
    _ext_put(
        payload,
        private=True if record.private else None,
        latText=lat or None,
        longText=long or None,
    )
    return payload


def _export_source(
    record: CanonicalRecord,
    *,
    key_ids: Mapping[str, str],
    emitted_note_ids: set[str],
    records: Mapping[str, CanonicalRecord],
    report: FidelityReport,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": key_ids[record.key],
        "resourceType": GEDCOMX_NAMESPACE + "Collection",
        "identifiers": _export_identifiers(record),
    }
    title = str(record.data.get("title") or "")
    if title:
        payload["titles"] = [{"value": title}]
    pubinfo = str(record.data.get("pubinfo") or "")
    if pubinfo:
        payload["citations"] = [{"value": pubinfo}]
    repo_entries = reference_entries(record, "reporef_list")
    if repo_entries:
        target, metadata = repo_entries[0]
        if target in key_ids:
            payload["repository"] = _resource_ref(key_ids[target])
            if len(repo_entries) > 1:
                report.add_unsupported(
                    "multiple-repositories",
                    record.key,
                    "only the first repository is in the subset",
                )
            _ext_put(
                payload,
                repositoryCallNumber=str(metadata.get("call_number") or ""),
                repositoryMediaType=str(metadata.get("media_type") or ""),
            )
        else:
            report.add_loss(
                "missing-repository",
                record.key,
                f"repository reference {target!r} has no exported agent",
            )
    notes = _export_notes(record, records, key_ids, emitted_note_ids, report)
    if notes:
        payload["notes"] = notes
    _ext_put(
        payload,
        author=str(record.data.get("author") or "") or None,
        abbrev=str(record.data.get("abbrev") or "") or None,
        private=True if record.private else None,
    )
    return payload


def _export_citation(
    record: CanonicalRecord,
    *,
    key_ids: Mapping[str, str],
    emitted_note_ids: set[str],
    records: Mapping[str, CanonicalRecord],
    report: FidelityReport,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": key_ids[record.key],
        "resourceType": GEDCOMX_NAMESPACE + "Record",
        "identifiers": _export_identifiers(record),
    }
    page = str(record.data.get("page") or "")
    if page:
        payload["citations"] = [{"value": page}]
    source_targets = record.refs.get("source_handle") or []
    if source_targets:
        target = source_targets[0]
        if target in key_ids:
            payload["sources"] = [_source_ref(key_ids[target])]
        else:
            report.add_loss(
                "missing-source",
                record.key,
                f"source reference {target!r} has no exported source",
            )
    notes = _export_notes(record, records, key_ids, emitted_note_ids, report)
    if notes:
        payload["notes"] = notes
    date = _date_to_gedcomx(record.data.get("date"))
    _ext_put(
        payload,
        recordType="citation",
        confidence=int(record.data.get("confidence") or 0),
        date=date,
        private=True if record.private else None,
    )
    return payload


def _export_agent(
    record: CanonicalRecord,
    *,
    key_ids: Mapping[str, str],
    records: Mapping[str, CanonicalRecord],
    emitted_note_ids: set[str],
    report: FidelityReport,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": key_ids[record.key],
        "names": [{"value": str(record.data.get("name") or "")}],
        "identifiers": _export_identifiers(record),
    }
    notes = _export_notes(
        record, records, key_ids, emitted_note_ids, report
    )
    if notes:
        payload["notes"] = notes
    _ext_put(
        payload,
        repositoryType=type_string(record.data.get("type")) or None,
        private=True if record.private else None,
    )
    return payload


def _export_family(
    record: CanonicalRecord,
    *,
    records: Mapping[str, CanonicalRecord],
    key_ids: Mapping[str, str],
    ids: _IdAllocator,
    emitted_note_ids: set[str],
    report: FidelityReport,
) -> list[dict[str, Any]]:
    father = next(iter(record.refs.get("father_handle") or []), None)
    mother = next(iter(record.refs.get("mother_handle") or []), None)
    if father is not None and father not in key_ids:
        report.add_loss(
            "missing-person",
            record.key,
            f"father reference {father!r} has no exported person",
        )
        father = None
    if mother is not None and mother not in key_ids:
        report.add_loss(
            "missing-person",
            record.key,
            f"mother reference {mother!r} has no exported person",
        )
        mother = None
    child_entries = reference_entries(record, "child_ref_list")
    child_metadata = {}
    for target, metadata in child_entries:
        entry = dict(metadata)
        entry.setdefault("_class", "ChildRef")
        child_metadata[target] = entry
    children: list[str] = []
    for target, _ in child_entries:
        if target in key_ids:
            children.append(target)
        else:
            report.add_loss(
                "missing-person",
                record.key,
                f"child reference {target!r} has no exported person",
            )
    family_type = type_string(record.data.get("type")) or "Unknown"
    common_ext = {
        "familyKey": record.key,
        "familyType": family_type,
        "private": True if record.private else None,
        "fatherKey": father,
        "motherKey": mother,
    }
    family_identifiers = _export_identifiers(record)
    relationships: list[dict[str, Any]] = []
    first: dict[str, Any] | None = None
    if father or mother:
        couple: dict[str, Any] = {
            "id": ids.make(f"{record.key}:couple"),
            "type": GEDCOMX_NAMESPACE + "Couple",
            "identifiers": family_identifiers,
        }
        if father:
            couple["person1"] = _resource_ref(key_ids[father])
        if mother:
            couple["person2"] = _resource_ref(key_ids[mother])
        _ext_put(couple, **common_ext)
        relationships.append(couple)
        first = couple
    for child in children:
        child_ref = child_metadata.get(child)
        parents = [parent for parent in (father, mother) if parent]
        if not parents:
            relation = {
                "id": ids.make(f"{record.key}:child:{child}"),
                "type": GEDCOMX_NAMESPACE + "ParentChild",
                "person2": _resource_ref(key_ids[child]),
                "identifiers": family_identifiers,
            }
            _ext_put(relation, **common_ext, childRef=child_ref)
            relationships.append(relation)
            first = first or relation
            continue
        for parent in parents:
            relation = {
                "id": ids.make(f"{record.key}:parent:{parent}:child:{child}"),
                "type": GEDCOMX_NAMESPACE + "ParentChild",
                "person1": _resource_ref(key_ids[parent]),
                "person2": _resource_ref(key_ids[child]),
                "identifiers": family_identifiers,
            }
            _ext_put(relation, **common_ext, childRef=child_ref)
            relationships.append(relation)
            first = first or relation
    if first is None:
        # No parent and no child: preserve the family shell in the local
        # extension rather than dropping it silently.
        report.add_unsupported(
            "empty-family",
            record.key,
            "empty family preserved in the local top-level extension",
        )
        return []
    facts: list[dict[str, Any]] = []
    for target, metadata in reference_entries(record, "event_ref_list"):
        event = records.get(target)
        if event is None or event.object_type != "event":
            report.add_loss(
                "missing-event",
                record.key,
                f"event reference {target!r} has no exported event",
            )
            continue
        ref_metadata = dict(metadata)
        ref_metadata.setdefault("_class", "EventRef")
        ref_metadata.setdefault("role", "Family")
        facts.append(
            _export_fact(
                event,
                records=records,
                key_ids=key_ids,
                emitted_note_ids=emitted_note_ids,
                report=report,
                ref_metadata=ref_metadata,
            )
        )
    if facts:
        first["facts"] = facts
    sources = _export_source_refs(record, key_ids, report)
    if sources:
        first["sources"] = sources
    notes = _export_notes(record, records, key_ids, emitted_note_ids, report)
    if notes:
        first["notes"] = notes
    return relationships


def _export_empty_family(
    record: CanonicalRecord,
    *,
    records: Mapping[str, CanonicalRecord],
    key_ids: Mapping[str, str],
    emitted_note_ids: set[str],
    report: FidelityReport,
) -> dict[str, Any]:
    """Preserve an empty family and its supported references."""

    payload: dict[str, Any] = {
        "canonicalKey": record.key,
        "familyType": type_string(record.data.get("type")) or "Unknown",
        "private": bool(record.private),
        "identifiers": _export_identifiers(record),
    }
    notes = _export_notes(
        record, records, key_ids, emitted_note_ids, report
    )
    if notes:
        payload["notes"] = notes
    sources = _export_source_refs(record, key_ids, report)
    if sources:
        payload["sources"] = sources
    facts: list[dict[str, Any]] = []
    for target, metadata in reference_entries(record, "event_ref_list"):
        event = records.get(target)
        if event is None or event.object_type != "event":
            report.add_loss(
                "missing-event",
                record.key,
                f"event reference {target!r} has no exported event",
            )
            continue
        ref_metadata = dict(metadata)
        ref_metadata.setdefault("_class", "EventRef")
        ref_metadata.setdefault("role", "Family")
        facts.append(
            _export_fact(
                event,
                records=records,
                key_ids=key_ids,
                emitted_note_ids=emitted_note_ids,
                report=report,
                ref_metadata=ref_metadata,
            )
        )
    if facts:
        payload["facts"] = facts
    return payload


def export_gedcomx(
    snapshot: TreeSnapshot,
    *,
    max_records: int = DEFAULT_MAX_RECORDS,
) -> GedcomXExportResult:
    """Export a canonical snapshot into the documented GEDCOM X subset."""

    if not isinstance(snapshot, TreeSnapshot):
        raise TypeError("export_gedcomx expects a TreeSnapshot")
    records_list = sorted(snapshot.records.values(), key=lambda item: item.key)
    if len(records_list) > max_records:
        raise GedcomXError(
            f"snapshot has {len(records_list)} records; the limit is {max_records}"
        )
    report = FidelityReport(format="gedcomx", direction="export")
    records = {record.key: record for record in records_list}
    ids = _IdAllocator()
    key_ids = {record.key: ids.make(record.key) for record in records_list}
    emitted_note_ids: set[str] = set()
    document: dict[str, Any] = {}

    persons: list[dict[str, Any]] = []
    relationships: list[dict[str, Any]] = []
    places: list[dict[str, Any]] = []
    source_descriptions: list[dict[str, Any]] = []
    agents: list[dict[str, Any]] = []
    empty_families: list[dict[str, Any]] = []
    orphan_events: list[dict[str, Any]] = []
    referenced_events: set[str] = set()
    for record in records_list:
        if record.object_type in {"person", "family"}:
            referenced_events.update(record.refs.get("event_ref_list") or [])

    for record in records_list:
        _report_record_gaps(record, report)
    for record in records_list:
        if record.object_type == "person":
            persons.append(
                _export_person(
                    record,
                    records=records,
                    key_ids=key_ids,
                    emitted_note_ids=emitted_note_ids,
                    report=report,
                )
            )
        elif record.object_type == "family":
            family_relationships = _export_family(
                record,
                records=records,
                key_ids=key_ids,
                ids=ids,
                emitted_note_ids=emitted_note_ids,
                report=report,
            )
            if family_relationships:
                relationships.extend(family_relationships)
            else:
                empty_families.append(
                    _export_empty_family(
                        record,
                        records=records,
                        key_ids=key_ids,
                        emitted_note_ids=emitted_note_ids,
                        report=report,
                    )
                )
        elif record.object_type == "place":
            places.append(
                _export_place(
                    record,
                    key_ids=key_ids,
                    emitted_note_ids=emitted_note_ids,
                    records=records,
                    report=report,
                )
            )
        elif record.object_type == "source":
            source_descriptions.append(
                _export_source(
                    record,
                    key_ids=key_ids,
                    emitted_note_ids=emitted_note_ids,
                    records=records,
                    report=report,
                )
            )
        elif record.object_type == "citation":
            source_descriptions.append(
                _export_citation(
                    record,
                    key_ids=key_ids,
                    emitted_note_ids=emitted_note_ids,
                    records=records,
                    report=report,
                )
            )
        elif record.object_type == "repository":
            agents.append(
                _export_agent(
                    record,
                    key_ids=key_ids,
                    records=records,
                    emitted_note_ids=emitted_note_ids,
                    report=report,
                )
            )
        elif record.object_type == "event":
            if record.key not in referenced_events:
                orphan_events.append(
                    _export_fact(
                        record,
                        records=records,
                        key_ids=key_ids,
                        emitted_note_ids=emitted_note_ids,
                        report=report,
                        ref_metadata={"_class": "EventRef", "role": "Primary"},
                    )
                )
            continue
        elif record.object_type in {"note", "media"}:
            # Notes are attached to their owners and media is reported as
            # unsupported.
            continue
        else:
            report.add_unsupported(
                "record-type",
                record.key,
                f"{record.object_type} records are outside the subset",
            )

    # Notes that were not attached to a supported owner (including notes
    # referenced only by media) are kept in the local extension.
    orphan_notes: list[dict[str, Any]] = []
    for record in records_list:
        if record.object_type != "note" or record.key in emitted_note_ids:
            continue
        emitted_note_ids.add(record.key)
        orphan_notes.append(
            _export_note(record, include_id=True, key_ids=key_ids, report=report)
        )
        report.add_unsupported(
            "orphan-note",
            record.key,
            "note is not attached to a supported record; preserved in "
            "the local top-level extension",
        )

    if persons:
        document["persons"] = persons
    if relationships:
        document["relationships"] = relationships
    if places:
        document["places"] = places
    if source_descriptions:
        document["sourceDescriptions"] = source_descriptions
    if agents:
        document["agents"] = agents
    if orphan_notes or orphan_events or empty_families:
        bucket: dict[str, Any] = {}
        if orphan_notes:
            bucket["orphanNotes"] = orphan_notes
        if orphan_events:
            bucket["orphanEvents"] = orphan_events
        if empty_families:
            bucket["familyRecords"] = empty_families
        document["extension"] = {LOCAL_EXTENSION_URI: bucket}

    report.counts = {
        "persons": len(persons),
        "relationships": len(relationships),
        "places": len(places),
        "sourceDescriptions": len(source_descriptions),
        "agents": len(agents),
        "facts": sum(
            len(person.get("facts") or []) for person in persons
        )
        + sum(len(rel.get("facts") or []) for rel in relationships)
        + len(orphan_events),
        "notes": len(emitted_note_ids),
        "records_in": len(records_list),
    }
    for issue in snapshot.issues:
        report.warnings.append(issue.message)
    _mark_local_extension_usage(document, report)
    return GedcomXExportResult(document=document, report=report)


def to_gedcomx(snapshot: TreeSnapshot, **kwargs: Any) -> dict[str, Any]:
    """Convenience wrapper returning only the GEDCOM X document."""

    return export_gedcomx(snapshot, **kwargs).document


def snapshot_to_gedcomx(snapshot: TreeSnapshot, **kwargs: Any) -> dict[str, Any]:
    """Alias for :func:`to_gedcomx`."""

    return to_gedcomx(snapshot, **kwargs)


def dumps_gedcomx(
    snapshot: TreeSnapshot,
    *,
    indent: int | None = 2,
    **kwargs: Any,
) -> str:
    """Serialize a snapshot to GEDCOM X JSON text."""

    return export_gedcomx(snapshot, **kwargs).to_json(indent=indent)


# ---------------------------------------------------------------------------
# Import


_ALLOWED_ROOT = {
    "lang",
    "description",
    "links",
    "attribution",
    "identifiers",
    "notes",
    "sources",
    "persons",
    "relationships",
    "places",
    "sourceDescriptions",
    "agents",
    "events",
    "documents",
    "collections",
    "extension",
}
_ALLOWED_PERSON = {
    "id",
    "lang",
    "links",
    "attribution",
    "identifiers",
    "names",
    "gender",
    "facts",
    "sources",
    "notes",
    "extension",
}
_ALLOWED_NAME = {
    "type",
    "nameForms",
    "preferred",
    "lang",
    "links",
    "attribution",
    "extension",
}
_ALLOWED_NAME_FORM = {"fullText", "parts", "lang", "links", "attribution", "extension"}
_ALLOWED_NAME_PART = {"type", "value", "lang", "links", "attribution", "extension"}
_ALLOWED_GENDER = {"type", "lang", "links", "attribution", "extension"}
_ALLOWED_FACT = {
    "id",
    "type",
    "date",
    "place",
    "value",
    "attribution",
    "sources",
    "notes",
    "links",
    "extension",
}
_ALLOWED_DATE = {"original", "formal", "normalized", "extension"}
_ALLOWED_PLACE_REF = {
    "original",
    "description",
    "attribution",
    "links",
    "extension",
}
_ALLOWED_PLACE = {
    "id",
    "names",
    "type",
    "latitude",
    "longitude",
    "links",
    "attribution",
    "identifiers",
    "notes",
    "sources",
    "extension",
}
_ALLOWED_SOURCE_DESCRIPTION = {
    "id",
    "resourceType",
    "citations",
    "sources",
    "titles",
    "notes",
    "attribution",
    "identifiers",
    "repository",
    "extension",
    "links",
}
_ALLOWED_SOURCE_REF = {
    "description",
    "attribution",
    "qualifiers",
    "extension",
    "links",
}
_ALLOWED_SOURCE_CITATION = {"value", "lang", "links", "attribution", "extension"}
_ALLOWED_AGENT = {
    "id",
    "identifiers",
    "names",
    "links",
    "attribution",
    "notes",
    "sources",
    "extension",
}
_ALLOWED_RELATIONSHIP = {
    "id",
    "type",
    "person1",
    "person2",
    "facts",
    "sources",
    "notes",
    "attribution",
    "identifiers",
    "links",
    "extension",
}
_ALLOWED_RESOURCE_REF = {"resource", "attribution", "links", "extension"}
_ALLOWED_NOTE = {"id", "lang", "text", "attribution", "citations", "links", "extension"}
_ALLOWED_TEXT_VALUE = {"value", "lang", "links", "attribution", "extension"}


_KNOWN_EXTENSION_KEYS = {
    "abbrev",
    "author",
    "birthRefIndex",
    "canonicalKey",
    "childRef",
    "confidence",
    "date",
    "deathRefIndex",
    "eventRef",
    "familyKey",
    "familyRecords",
    "familyType",
    "fatherKey",
    "format",
    "gender",
    "grampsDate",
    "identifiers",
    "latText",
    "longText",
    "motherKey",
    "nameType",
    "noteType",
    "orphanEvents",
    "orphanNotes",
    "private",
    "recordType",
    "repositoryCallNumber",
    "repositoryMediaType",
    "repositoryType",
}


def _check_keys(
    value: Mapping[str, Any],
    allowed: set[str],
    path: str,
    report: FidelityReport,
) -> None:
    for key in sorted(set(value) - allowed):
        report.add_unsupported(
            "json-member",
            f"{path}.{key}" if path else key,
            f"GEDCOM X member {key!r} is outside the documented subset",
        )
    for key in ("links", "attribution"):
        if key in allowed and _nonempty(value.get(key)):
            report.add_unsupported(
                "metadata-member",
                f"{path}.{key}" if path else key,
                f"GEDCOM X {key} metadata is not imported",
            )
    extension = value.get("extension")
    if isinstance(extension, Mapping):
        for uri, bucket in extension.items():
            if uri not in {LOCAL_EXTENSION_URI, "grampsMcp"}:
                report.add_unsupported(
                    "extension-namespace",
                    f"{path}.extension.{uri}" if path else f"extension.{uri}",
                    f"extension namespace {uri!r} is outside the subset",
                )
                continue
            if isinstance(bucket, Mapping):
                for key in sorted(set(bucket) - _KNOWN_EXTENSION_KEYS):
                    report.add_unsupported(
                        "extension-member",
                        (
                            f"{path}.extension.{uri}.{key}"
                            if path
                            else f"extension.{uri}.{key}"
                        ),
                        f"local extension member {key!r} is outside the subset",
                    )
                for key in ("orphanNotes", "familyRecords"):
                    if key in bucket and path not in {"", "$"}:
                        report.add_unsupported(
                            "extension-member",
                            f"{path}.extension.{uri}.{key}",
                            f"{key} is only supported at the document root",
                        )



def _walk_bounds(
    value: Any,
    *,
    path: str,
    depth: int,
    max_depth: int,
    max_string_chars: int,
) -> None:
    if depth > max_depth:
        raise GedcomXError(
            f"{path}: nesting depth exceeds {max_depth}"
        )
    if isinstance(value, str):
        if len(value) > max_string_chars:
            raise GedcomXError(
                f"{path}: string exceeds {max_string_chars} characters"
            )
        return
    if isinstance(value, Mapping):
        for key, item in value.items():
            if not isinstance(key, str):
                raise GedcomXError(f"{path}: JSON member name is not a string")
            _walk_bounds(
                item,
                path=f"{path}.{key}" if path else key,
                depth=depth + 1,
                max_depth=max_depth,
                max_string_chars=max_string_chars,
            )
        return
    if isinstance(value, list):
        for index, item in enumerate(value):
            _walk_bounds(
                item,
                path=f"{path}[{index}]",
                depth=depth + 1,
                max_depth=max_depth,
                max_string_chars=max_string_chars,
            )
        return
    if value is not None and not isinstance(value, (bool, int, float)):
        raise GedcomXError(f"{path}: unsupported JSON value {type(value).__name__}")


def _reject_duplicate_members(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise GedcomXError(f"duplicate JSON member {key!r}")
        result[key] = value
    return result


def _load_document(
    payload: Mapping[str, Any] | str | bytes,
    *,
    max_bytes: int,
    max_records: int,
    max_string_chars: int,
    max_depth: int,
) -> dict[str, Any]:
    if isinstance(payload, bytes):
        if len(payload) > max_bytes:
            raise GedcomXError(
                f"GEDCOM X input is {len(payload)} bytes; the limit is {max_bytes}"
            )
        try:
            text = payload.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise GedcomXError(f"GEDCOM X JSON must be UTF-8: {exc}") from exc
        data: Any = json.loads(
            text, object_pairs_hook=_reject_duplicate_members
        )
    elif isinstance(payload, str):
        if len(payload.encode("utf-8")) > max_bytes:
            raise GedcomXError(
                f"GEDCOM X input exceeds the {max_bytes}-byte limit"
            )
        data = json.loads(
            payload, object_pairs_hook=_reject_duplicate_members
        )
    elif isinstance(payload, Mapping):
        data = deepcopy(dict(payload))
    else:
        raise TypeError("import_gedcomx expects a mapping, JSON text, or bytes")
    if not isinstance(data, dict):
        raise GedcomXError("GEDCOM X JSON must be an object at the top level")
    _walk_bounds(
        data,
        path="$",
        depth=0,
        max_depth=max_depth,
        max_string_chars=max_string_chars,
    )
    count = 0
    for collection in (
        "persons",
        "relationships",
        "places",
        "sourceDescriptions",
        "agents",
        "events",
        "documents",
        "collections",
    ):
        value = data.get(collection)
        if value is None:
            continue
        if not isinstance(value, list):
            raise GedcomXError(f"{collection} must be an array")
        count += len(value)
    if count > max_records:
        raise GedcomXError(
            f"GEDCOM X contains more than {max_records} top-level resources"
        )
    return data


def _string_list(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [str(item) for item in value if isinstance(item, (str, int))]
    return []


def _canonical_key_from_identifiers(payload: Mapping[str, Any]) -> str | None:
    """Read only the local canonical-key identifier (no warnings)."""

    raw = payload.get("identifiers")
    if not isinstance(raw, Mapping):
        return None
    values = _string_list(raw.get(CANONICAL_KEY_IDENTIFIER))
    return values[0] if values else None


def _import_identifiers(
    payload: Mapping[str, Any],
    *,
    path: str,
    report: FidelityReport,
) -> tuple[IdentifierSet, str | None]:
    identifiers = IdentifierSet()
    canonical_key: str | None = None
    raw = payload.get("identifiers")
    if raw is None:
        return identifiers, None
    if not isinstance(raw, Mapping):
        report.add_loss("identifiers-shape", path, "identifiers is not an object")
        return identifiers, None
    for uri, values in raw.items():
        items = _string_list(values)
        if uri == CANONICAL_KEY_IDENTIFIER:
            if items:
                canonical_key = items[0]
            continue
        if uri == GEDCOMX_NAMESPACE + "Primary":
            if items:
                identifiers.gramps_id = items[0]
            if len(items) > 1:
                report.add_unsupported(
                    "multiple-primary-identifiers",
                    path,
                    "only the first GEDCOM X Primary identifier is used",
                )
            continue
        if uri.startswith(LOCAL_IDENTIFIER_BASE):
            kind = uri[len(LOCAL_IDENTIFIER_BASE) :]
            if kind.startswith("exid/"):
                type_ = unquote(kind[len("exid/") :])
                for item in items:
                    identifiers.add_exid(item, type_)
                continue
            if kind in {"refn", "rin", "uid", "afn", "rfn", "exid"}:
                for item in items:
                    identifiers.add(kind, item)
                continue
        report.add_unsupported(
            "identifier-type",
            path,
            f"identifier type {uri!r} is outside the subset",
        )
    return identifiers, canonical_key


def _merge_full_text(
    name: dict[str, Any],
    full_text: str,
    *,
    path: str,
    report: FidelityReport,
) -> None:
    """Reconcile a GEDCOM X ``fullText`` with name parts.

    Parts are authoritative for the values they carry.  Extra leading or
    trailing text in ``fullText`` is merged as title/suffix (or a parenthesized
    nickname) when it can be isolated unambiguously.  A fullText that cannot be
    reconciled is a reported loss, never a silent one.
    """

    core = _full_name(name)
    full_clean = re.sub(r"\s+", " ", full_text).strip()
    if not full_clean:
        return
    if not core:
        report.add_loss(
            "name-fulltext-mismatch",
            path,
            f"fullText {full_text!r} has no matching name parts",
        )
        return
    match = re.search(re.escape(core), full_clean, flags=re.IGNORECASE)
    if match is None:
        report.add_loss(
            "name-fulltext-mismatch",
            path,
            f"fullText {full_text!r} does not match name parts {core!r}",
        )
        return
    prefix = full_clean[: match.start()].strip(" ,;")
    suffix = full_clean[match.end() :].strip(" ,;")
    if prefix:
        existing_title = str(name.get("title") or "")
        if existing_title and existing_title != prefix:
            report.add_loss(
                "name-fulltext-mismatch",
                path,
                f"fullText prefix {prefix!r} conflicts with title "
                f"{existing_title!r}",
            )
        else:
            name["title"] = prefix
    if not suffix:
        return
    if suffix.startswith("(") and suffix.endswith(")"):
        nickname = suffix[1:-1].strip()
        existing_nick = str(name.get("nick") or "")
        if existing_nick and existing_nick != nickname:
            report.add_loss(
                "name-fulltext-mismatch",
                path,
                f"fullText nickname {nickname!r} conflicts with "
                f"{existing_nick!r}",
            )
        elif nickname:
            name["nick"] = nickname
        return
    existing_suffix = str(name.get("suffix") or "")
    if existing_suffix and existing_suffix != suffix:
        report.add_loss(
            "name-fulltext-mismatch",
            path,
            f"fullText suffix {suffix!r} conflicts with {existing_suffix!r}",
        )
    elif not name.get("surname_list") and len(suffix.split()) > 1:
        report.add_loss(
            "name-fulltext-mismatch",
            path,
            f"fullText {full_text!r} has content not represented by parts",
        )
    else:
        name["suffix"] = suffix


def _identifier_signature(identifiers: IdentifierSet) -> tuple[Any, ...]:
    return (
        identifiers.gramps_id,
        tuple(identifiers.refn),
        tuple(identifiers.rin),
        tuple(identifiers.uid),
        tuple(identifiers.afn),
        tuple(identifiers.rfn),
        tuple(
            (
                value,
                identifiers.exid_types[index]
                if index < len(identifiers.exid_types)
                else "",
            )
            for index, value in enumerate(identifiers.exid)
        ),
    )


def _event_place_signature(event: CanonicalRecord) -> tuple[str, str] | None:
    targets = event.refs.get("place") or []
    if targets:
        return ("ref", targets[0])
    title = str(event.facts.get("place") or "")
    if title:
        return ("original", title)
    return None


def _import_name(
    payload: Mapping[str, Any],
    *,
    path: str,
    report: FidelityReport,
) -> dict[str, Any] | None:
    _check_keys(payload, _ALLOWED_NAME, path, report)
    forms = payload.get("nameForms")
    if not isinstance(forms, list) or not forms:
        report.add_loss("name-forms", path, "name has no nameForms")
        return None
    form = forms[0]
    if not isinstance(form, Mapping):
        report.add_loss("name-form", path, "nameForms[0] is not an object")
        return None
    _check_keys(form, _ALLOWED_NAME_FORM, f"{path}.nameForms[0]", report)
    if len(forms) > 1:
        report.add_unsupported(
            "multiple-name-forms",
            path,
            "only the first name form is imported",
        )
    parts = form.get("parts")
    name: dict[str, Any] = {"_class": "Name"}
    surnames: list[dict[str, Any]] = []
    pending_surname_prefix = ""
    if isinstance(parts, list):
        for index, part in enumerate(parts):
            if not isinstance(part, Mapping):
                report.add_loss(
                    "name-part",
                    f"{path}.nameForms[0].parts[{index}]",
                    "name part is not an object",
                )
                continue
            part_path = f"{path}.nameForms[0].parts[{index}]"
            _check_keys(part, _ALLOWED_NAME_PART, part_path, report)
            part_type = str(part.get("type") or "")
            value = str(part.get("value") or "")
            if part_type == GEDCOMX_NAMESPACE + "Given":
                name["first_name"] = (
                    f"{name.get('first_name', '')} {value}".strip()
                )
            elif part_type == GEDCOMX_NAMESPACE + "Surname":
                entry: dict[str, Any] = {"_class": "Surname", "surname": value}
                if pending_surname_prefix:
                    entry["prefix"] = pending_surname_prefix
                    pending_surname_prefix = ""
                surnames.append(entry)
            elif part_type == LOCAL_NAME_PART_BASE + "surname-prefix":
                pending_surname_prefix = value
            elif part_type == GEDCOMX_NAMESPACE + "Prefix":
                name["title"] = value
            elif part_type == GEDCOMX_NAMESPACE + "Suffix":
                name["suffix"] = value
            elif part_type == GEDCOMX_NAMESPACE + "Nickname":
                name["nick"] = value
            else:
                report.add_unsupported(
                    "name-part-type",
                    part_path,
                    f"name part type {part_type!r} is outside the subset",
                )
    if pending_surname_prefix:
        surnames.append(
            {"_class": "Surname", "surname": "", "prefix": pending_surname_prefix}
        )
    if not parts:
        full_text = str(form.get("fullText") or "")
        parsed = parse_name_value(full_text)
        name = {
            "_class": "Name",
            "first_name": parsed["given"],
            "surname_list": (
                [{"_class": "Surname", "surname": parsed["surname"]}]
                if parsed["surname"]
                else []
            ),
        }
        if parsed["suffix"]:
            name["suffix"] = parsed["suffix"]
    else:
        if surnames:
            name["surname_list"] = surnames
        full_text_value = form.get("fullText")
        if isinstance(full_text_value, str):
            _merge_full_text(
                name, full_text_value, path=path, report=report
            )
    if surnames:
        name["surname_list"] = surnames
    else:
        name.setdefault("surname_list", [])
    name_type = ""
    local_type = _ext_get(payload, "nameType")
    if isinstance(local_type, str) and local_type:
        name_type = local_type
    elif isinstance(payload.get("type"), str):
        name_type, standard = _name_type_from_uri(str(payload["type"]))
        if not standard:
            report.add_unsupported(
                "name-type",
                path,
                f"name type {payload['type']!r} is outside the standard "
                "subset; the raw type is preserved",
            )
    if name_type:
        name["type"] = name_type
    if _bool(_ext_get(payload, "private")):
        name["private"] = True
    return name


def _import_place_record(
    payload: Mapping[str, Any],
    *,
    key: str,
    path: str,
    report: FidelityReport,
) -> CanonicalRecord:
    _check_keys(payload, _ALLOWED_PLACE, path, report)
    names = payload.get("names")
    title = ""
    if isinstance(names, list) and names:
        for name_index, name_value in enumerate(names):
            if isinstance(name_value, Mapping):
                _check_keys(
                    name_value,
                    _ALLOWED_TEXT_VALUE,
                    f"{path}.names[{name_index}]",
                    report,
                )
        title = _text_value(names[0])
        if len(names) > 1:
            report.add_unsupported(
                "multiple-place-names",
                path,
                "only the first place name is imported",
            )
    lat = str(_ext_get(payload, "latText") or "")
    long = str(_ext_get(payload, "longText") or "")
    if not lat and payload.get("latitude") is not None:
        lat = str(payload.get("latitude"))
    if not long and payload.get("longitude") is not None:
        long = str(payload.get("longitude"))
    place_type = str(payload.get("type") or "Unknown")
    identifiers, _ = _import_identifiers(payload, path=path, report=report)
    private = _bool(_ext_get(payload, "private"))
    return CanonicalRecord(
        key=key,
        object_type="place",
        private=private,
        identifiers=identifiers,
        data={
            "name": {"_class": "PlaceName", "value": title},
            "title": title,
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


def _import_agent(
    payload: Mapping[str, Any],
    *,
    key: str,
    path: str,
    report: FidelityReport,
) -> CanonicalRecord:
    _check_keys(payload, _ALLOWED_AGENT, path, report)
    names = payload.get("names")
    name = ""
    if isinstance(names, list) and names:
        for name_index, name_value in enumerate(names):
            if isinstance(name_value, Mapping):
                _check_keys(
                    name_value,
                    _ALLOWED_TEXT_VALUE,
                    f"{path}.names[{name_index}]",
                    report,
                )
        name = _text_value(names[0])
        if len(names) > 1:
            report.add_unsupported(
                "multiple-agent-names",
                path,
                "only the first agent name is imported",
            )
    private = _bool(_ext_get(payload, "private"))
    identifiers, _ = _import_identifiers(payload, path=path, report=report)
    return CanonicalRecord(
        key=key,
        object_type="repository",
        private=private,
        identifiers=identifiers,
        data={
            "name": name,
            "type": {
                "_class": "RepositoryType",
                "string": str(_ext_get(payload, "repositoryType") or "Unknown"),
            },
            "private": private,
            "address_list": [],
            "urls": [],
            "note_list": [],
            "tag_list": [],
        },
        refs={"note_list": []},
    )


def _import_source_description(
    payload: Mapping[str, Any],
    *,
    key: str,
    path: str,
    report: FidelityReport,
) -> CanonicalRecord:
    _check_keys(payload, _ALLOWED_SOURCE_DESCRIPTION, path, report)
    is_citation = _ext_get(payload, "recordType") == "citation"
    resource_type = str(payload.get("resourceType") or "")
    if resource_type and resource_type not in {
        GEDCOMX_NAMESPACE + "Collection",
        GEDCOMX_NAMESPACE + "Record",
        GEDCOMX_NAMESPACE + "PhysicalArtifact",
        GEDCOMX_NAMESPACE + "DigitalArtifact",
        GEDCOMX_NAMESPACE + "Person",
        GEDCOMX_NAMESPACE + "Analysis",
        GEDCOMX_NAMESPACE + "Transcription",
        GEDCOMX_NAMESPACE + "Translation",
    }:
        report.add_unsupported(
            "resource-type",
            path,
            f"source resourceType {resource_type!r} is outside the subset",
        )
    if not is_citation:
        is_citation = resource_type == GEDCOMX_NAMESPACE + "Record" and bool(
            payload.get("sources")
        )
    private = _bool(_ext_get(payload, "private"))
    identifiers, _ = _import_identifiers(payload, path=path, report=report)
    titles = payload.get("titles")
    title = ""
    if isinstance(titles, list) and titles:
        for title_index, title_value in enumerate(titles):
            if isinstance(title_value, Mapping):
                _check_keys(
                    title_value,
                    _ALLOWED_TEXT_VALUE,
                    f"{path}.titles[{title_index}]",
                    report,
                )
        title = _text_value(titles[0])
        if len(titles) > 1:
            report.add_unsupported(
                "multiple-titles",
                path,
                "only the first source title is imported",
            )
    citations = payload.get("citations")
    citation_text = ""
    if isinstance(citations, list) and citations:
        for citation_index, citation_value in enumerate(citations):
            if isinstance(citation_value, Mapping):
                _check_keys(
                    citation_value,
                    _ALLOWED_SOURCE_CITATION,
                    f"{path}.citations[{citation_index}]",
                    report,
                )
        citation_text = _text_value(citations[0])
    if isinstance(citations, list) and len(citations) > 1:
        report.add_unsupported(
            "multiple-citations",
            path,
            "only the first source citation value is imported",
        )
    if is_citation:
        date = _date_from_gedcomx(
            _ext_get(payload, "date"),
            path=f"{path}.extension.date",
            report=report,
        )
        confidence = _ext_get(payload, "confidence")
        try:
            confidence_value = int(confidence)
        except (TypeError, ValueError):
            confidence_value = 2
        return CanonicalRecord(
            key=key,
            object_type="citation",
            private=private,
            identifiers=identifiers,
            data={
                "page": citation_text,
                "confidence": confidence_value,
                "date": date,
                "private": private,
                "note_list": [],
                "media_list": [],
                "attribute_list": [],
                "tag_list": [],
            },
            refs={"source_handle": [], "note_list": [], "media_list": []},
        )
    return CanonicalRecord(
        key=key,
        object_type="source",
        private=private,
        identifiers=identifiers,
        data={
            "title": title,
            "author": str(_ext_get(payload, "author") or ""),
            "pubinfo": citation_text,
            "abbrev": str(_ext_get(payload, "abbrev") or ""),
            "private": private,
            "reporef_list": [],
            "note_list": [],
            "media_list": [],
            "attribute_list": [],
            "tag_list": [],
        },
        refs={"reporef_list": [], "note_list": [], "media_list": []},
    )


class _Importer:
    def __init__(
        self,
        document: Mapping[str, Any],
        report: FidelityReport,
        *,
        max_records: int,
    ) -> None:
        self.document = document
        self.report = report
        self.max_records = max_records
        self.records: dict[str, CanonicalRecord] = {}
        self.ids: dict[str, str] = {}
        self.id_types: dict[str, str] = {}
        self.source_ids: dict[str, str] = {}
        self.note_keys: dict[str, str] = {}
        self.place_fallback_keys: dict[str, str] = {}
        self.family_keys: dict[str, str] = {}
        self.person_families: dict[str, list[str]] = {}
        self.parent_families: dict[str, str] = {}
        self.parent_family_options: dict[str, set[str]] = {}
        self.child_families: dict[str, str] = {}

    # -- keys and references -------------------------------------------

    def _unique_key(self, key: str) -> str:
        if key not in self.records:
            return key
        suffix = 2
        while f"{key}-{suffix}" in self.records:
            suffix += 1
        return f"{key}-{suffix}"

    def _add_record(self, record: CanonicalRecord) -> CanonicalRecord:
        """Insert one record, enforcing the total record budget."""

        if record.key in self.records:
            return self.records[record.key]
        if len(self.records) >= self.max_records:
            raise GedcomXError(
                f"import exceeds the {self.max_records}-record limit "
                f"while adding {record.object_type} {record.key!r}"
            )
        self.records[record.key] = record
        return record

    def _key_for(
        self,
        resource_id: str,
        object_type: str,
        canonical_key: str | None,
    ) -> str:
        if canonical_key and canonical_key.startswith(object_type + ":"):
            return canonical_key
        return f"{object_type}:{resource_id}"

    def _register(
        self,
        resource_id: str,
        object_type: str,
        canonical_key: str | None,
    ) -> str:
        if resource_id in self.ids:
            self.report.add_loss(
                "duplicate-id",
                resource_id,
                f"duplicate GEDCOM X resource id {resource_id!r}; "
                "the first resource is kept",
            )
            return self.ids[resource_id]
        key = self._unique_key(
            self._key_for(resource_id, object_type, canonical_key)
        )
        self.ids[resource_id] = key
        self.id_types[resource_id] = object_type
        return key

    def _target_key(
        self,
        ref: Any,
        *,
        expected: str | None,
        path: str,
        required: bool = True,
        allowed_keys: set[str] | None = None,
    ) -> str | None:
        if allowed_keys is not None and isinstance(ref, Mapping):
            _check_keys(ref, allowed_keys, path, self.report)
        target = _ref_target(ref)
        if target is None:
            if required:
                self.report.add_loss(
                    "reference-shape", path, "resource reference has no target"
                )
            return None
        key = self.ids.get(target)
        if key is None:
            self.report.add_loss(
                "missing-reference",
                path,
                f"reference to unknown resource {target!r}",
            )
            return None
        if expected is not None and self.id_types.get(target) != expected:
            self.report.add_loss(
                "reference-type",
                path,
                f"reference {target!r} is {self.id_types.get(target)}, "
                f"expected {expected}",
            )
            return None
        return key

    # -- notes and citations -------------------------------------------

    def _import_notes(
        self,
        owner: Mapping[str, Any],
        *,
        owner_key: str,
        path: str,
    ) -> list[str]:
        raw = owner.get("notes")
        if raw is None:
            return []
        if not isinstance(raw, list):
            self.report.add_loss("notes-shape", path, "notes is not an array")
            return []
        refs: list[str] = []
        for index, note in enumerate(raw):
            note_path = f"{path}.notes[{index}]"
            if not isinstance(note, Mapping):
                self.report.add_loss(
                    "note-shape", note_path, "note is not an object"
                )
                continue
            _check_keys(note, _ALLOWED_NOTE, note_path, self.report)
            canonical = _ext_get(note, "canonicalKey")
            note_id = str(note.get("id") or "")
            if isinstance(canonical, str) and canonical.startswith("note:"):
                key = canonical
            elif note_id:
                key = self.note_keys.get(note_id) or f"note:{note_id}"
            else:
                key = f"note:{owner_key}:{index}"
            if note_id:
                self.note_keys[note_id] = key
            if key not in self.records:
                if len(self.records) >= self.max_records:
                    raise GedcomXError(
                        f"import exceeds the {self.max_records}-record limit"
                    )
                private = _bool(_ext_get(note, "private"))
                text = str(note.get("text") or "")
                note_type = str(_ext_get(note, "noteType") or "General")
                raw_format = _ext_get(note, "format")
                note_format = raw_format if isinstance(raw_format, int) else 0
                identifiers = IdentifierSet()
                raw_identifiers = _ext_get(note, "identifiers")
                if isinstance(raw_identifiers, Mapping):
                    identifiers, _ = _import_identifiers(
                        {"identifiers": raw_identifiers},
                        path=f"{note_path}.extension.identifiers",
                        report=self.report,
                    )
                self._add_record(CanonicalRecord(
                    key=key,
                    object_type="note",
                    private=private,
                    identifiers=identifiers,
                    data={
                        "text": {
                            "_class": "StyledText",
                            "string": text,
                            "tags": [],
                        },
                        "type": {"_class": "NoteType", "string": note_type},
                        "format": note_format,
                        "private": private,
                        "attribute_list": [],
                    },
                    refs={"tag_list": [], "note_list": [], "citation_list": []},
                ))
                self.records[key].refs["citation_list"] = (
                    self._import_citations_for(
                        {"sources": note.get("citations") or []},
                        owner_key=key,
                        path=note_path,
                    )
                )
            else:
                existing = self.records.get(key)
                if existing is not None and _styled_text(
                    existing.data.get("text")
                ) != str(note.get("text") or ""):
                    self.report.add_loss(
                        "conflicting-note",
                        note_path,
                        f"note id {note_id or key!r} has conflicting text; "
                        "the first note is kept",
                    )
            refs.append(key)
        return refs

    def _import_citations_for(
        self,
        owner: Mapping[str, Any],
        *,
        owner_key: str,
        path: str,
    ) -> list[str]:
        raw = owner.get("sources")
        if raw is None:
            return []
        if not isinstance(raw, list):
            self.report.add_loss(
                "sources-shape", path, "sources is not an array"
            )
            return []
        refs: list[str] = []
        for index, source_ref in enumerate(raw):
            ref_path = f"{path}.sources[{index}]"
            if not isinstance(source_ref, Mapping):
                self.report.add_loss(
                    "source-reference", ref_path, "source reference is not an object"
                )
                continue
            _check_keys(source_ref, _ALLOWED_SOURCE_REF, ref_path, self.report)
            target_id = _ref_target(source_ref)
            if target_id is None:
                self.report.add_loss(
                    "source-reference", ref_path, "source reference has no target"
                )
                continue
            target_key = self.ids.get(target_id)
            target_type = self.id_types.get(target_id)
            if target_key is None:
                self.report.add_loss(
                    "missing-reference",
                    ref_path,
                    f"source reference to unknown resource {target_id!r}",
                )
                continue
            if target_type == "citation":
                refs.append(target_key)
                continue
            if target_type != "source":
                self.report.add_loss(
                    "reference-type",
                    ref_path,
                    f"source reference points to {target_type}, expected source",
                )
                continue
            # A source referenced directly by a person/fact/place is wrapped
            # in a synthetic citation so the canonical model keeps the link.
            citation_key = self._unique_key(
                f"citation:{owner_key}:{target_id}:{index}"
            )
            if citation_key not in self.records:
                self._add_record(CanonicalRecord(
                    key=citation_key,
                    object_type="citation",
                    data={
                        "page": str(_ext_get(source_ref, "page") or ""),
                        "confidence": int(_ext_get(source_ref, "confidence") or 2),
                        "date": _date_from_gedcomx(
                            _ext_get(source_ref, "date"),
                            path=f"{ref_path}.extension.date",
                            report=self.report,
                        ),
                        "private": False,
                        "note_list": [],
                        "media_list": [],
                        "attribute_list": [],
                        "tag_list": [],
                    },
                    refs={
                        "source_handle": [target_key],
                        "note_list": [],
                        "media_list": [],
                    },
                ))
            refs.append(citation_key)
        return refs

    # -- facts/events ---------------------------------------------------

    def _import_fact(
        self,
        payload: Mapping[str, Any],
        *,
        owner_key: str,
        index: int,
        path: str,
    ) -> str | None:
        _check_keys(payload, _ALLOWED_FACT, path, self.report)
        type_uri = str(payload.get("type") or "")
        event_type, standard = _fact_type_from_uri(type_uri)
        if not standard:
            self.report.add_unsupported(
                "fact-type",
                path,
                f"fact type {type_uri!r} is outside the standard subset",
            )
        canonical = _ext_get(payload, "canonicalKey")
        fact_id = str(payload.get("id") or "")
        if isinstance(canonical, str) and canonical.startswith("event:"):
            key = canonical
        elif fact_id:
            key = f"event:{fact_id}"
        else:
            key = f"event:{owner_key}:{index}"
        date = _date_from_gedcomx(
            payload.get("date"), path=f"{path}.date", report=self.report
        )
        private = _bool(_ext_get(payload, "private"))
        description = str(payload.get("value") or "")
        identifiers = IdentifierSet()
        local_identifiers = _ext_get(payload, "identifiers")
        if isinstance(local_identifiers, Mapping):
            identifiers, _ = _import_identifiers(
                {"identifiers": local_identifiers},
                path=f"{path}.extension.identifiers",
                report=self.report,
            )
        incoming_place: tuple[str, str] | None = None
        raw_place = payload.get("place")
        if isinstance(raw_place, Mapping):
            target_id = _ref_target(raw_place)
            if target_id is not None:
                incoming_place = ("ref", self.ids.get(target_id, target_id))
            else:
                original = str(raw_place.get("original") or "")
                if original:
                    fallback = self.place_fallback_keys.get(original)
                    incoming_place = (
                        ("ref", fallback)
                        if fallback is not None
                        else ("original", original)
                    )
        if key in self.records:
            existing = self.records[key]
            if existing.object_type == "event":
                conflict = (
                    type_string(existing.data.get("type")) != event_type
                    or existing.data.get("date") != date
                    or str(existing.data.get("description") or "")
                    != description
                    or bool(existing.private) != private
                    or _event_place_signature(existing) != incoming_place
                    or _identifier_signature(existing.identifiers)
                    != _identifier_signature(identifiers)
                )
                if conflict:
                    # Preserve the second definition under a unique key
                    # rather than silently discarding data.
                    unique_key = self._unique_key(key)
                    self.report.add_unsupported(
                        "conflicting-event",
                        path,
                        f"event id {fact_id or key!r} has a different "
                        f"definition; preserved as {unique_key!r}",
                    )
                    key = unique_key
                else:
                    extra_citations = self._import_citations_for(
                        payload, owner_key=key, path=path
                    )
                    extra_notes = self._import_notes(
                        payload, owner_key=key, path=path
                    )
                    for citation_key in extra_citations:
                        if citation_key not in existing.refs["citation_list"]:
                            existing.refs["citation_list"].append(citation_key)
                    for note_key in extra_notes:
                        if note_key not in existing.refs["note_list"]:
                            existing.refs["note_list"].append(note_key)
                    return key
            else:
                key = self._unique_key(key)
        event = CanonicalRecord(
            key=key,
            object_type="event",
            private=private,
            data={
                "type": {"_class": "EventType", "string": event_type},
                "date": date,
                "description": description,
                "private": private,
                "attribute_list": [],
                "note_list": [],
                "citation_list": [],
                "media_list": [],
                "tag_list": [],
            },
            refs={
                "place": [],
                "note_list": [],
                "citation_list": [],
                "media_list": [],
            },
        )
        event.identifiers = identifiers
        place_ref = payload.get("place")
        if isinstance(place_ref, Mapping):
            _check_keys(
                place_ref,
                _ALLOWED_PLACE_REF,
                f"{path}.place",
                self.report,
            )
            place_key = self._target_key(
                place_ref,
                expected="place",
                path=f"{path}.place",
                required=False,
            )
            if place_key is not None:
                event.refs["place"] = [place_key]
                place = self.records.get(place_key)
                if place is not None:
                    event.facts["place"] = str(place.data.get("title") or "")
            else:
                original = str(place_ref.get("original") or "")
                if original:
                    place_key = self._fallback_place(original)
                    event.refs["place"] = [place_key]
                    event.facts["place"] = original
        event.refs["citation_list"] = self._import_citations_for(
            payload, owner_key=key, path=path
        )
        event.refs["note_list"] = self._import_notes(
            payload, owner_key=key, path=path
        )
        self._add_record(event)
        return key

    def _fallback_place(self, title: str) -> str:
        if title in self.place_fallback_keys:
            return self.place_fallback_keys[title]
        digest = re.sub(r"[^A-Za-z0-9_-]+", "-", title).strip("-") or "place"
        key = self._unique_key(f"place:inline:{digest}")
        self.place_fallback_keys[title] = key
        self._add_record(CanonicalRecord(
            key=key,
            object_type="place",
            data={
                "name": {"_class": "PlaceName", "value": title},
                "title": title,
                "place_type": {"_class": "PlaceType", "string": "Unknown"},
                "lat": "",
                "long": "",
                "private": False,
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
        ))
        return key

    # -- people ---------------------------------------------------------

    def _import_person(
        self,
        payload: Mapping[str, Any],
        *,
        key: str,
        path: str,
    ) -> CanonicalRecord:
        _check_keys(payload, _ALLOWED_PERSON, path, self.report)
        identifiers, _ = _import_identifiers(payload, path=path, report=self.report)
        gender = 2
        gender_payload = payload.get("gender")
        if isinstance(gender_payload, Mapping):
            _check_keys(
                gender_payload, _ALLOWED_GENDER, f"{path}.gender", self.report
            )
            gender_uri = str(gender_payload.get("type") or "")
            gender = _URI_TO_GENDER.get(gender_uri, 2)
            if gender_uri and gender_uri not in _URI_TO_GENDER:
                self.report.add_unsupported(
                    "gender-type",
                    f"{path}.gender",
                    f"gender type {gender_uri!r} is outside the subset",
                )
        local_gender = _ext_get(payload, "gender")
        if isinstance(local_gender, int):
            gender = local_gender
        names: list[dict[str, Any]] = []
        raw_names = payload.get("names")
        if isinstance(raw_names, list):
            for index, name_payload in enumerate(raw_names):
                if not isinstance(name_payload, Mapping):
                    self.report.add_loss(
                        "name-shape",
                        f"{path}.names[{index}]",
                        "name is not an object",
                    )
                    continue
                name = _import_name(
                    name_payload,
                    path=f"{path}.names[{index}]",
                    report=self.report,
                )
                if name is not None:
                    names.append(name)
        primary_index = 0
        for index, name_payload in enumerate(raw_names or []):
            if isinstance(name_payload, Mapping) and name_payload.get("preferred"):
                primary_index = index
                break
        primary_name = (
            names[primary_index]
            if names and primary_index < len(names)
            else (names[0] if names else {"_class": "Name", "surname_list": []})
        )
        alternate_names = [
            name for index, name in enumerate(names) if name is not primary_name
        ]
        private = _bool(_ext_get(payload, "private"))
        record = CanonicalRecord(
            key=key,
            object_type="person",
            gramps_id=identifiers.gramps_id,
            private=private,
            identifiers=identifiers,
            data={
                "primary_name": primary_name,
                "alternate_names": alternate_names,
                "gender": gender,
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
        raw_facts = payload.get("facts")
        if isinstance(raw_facts, list):
            for index, fact in enumerate(raw_facts):
                if not isinstance(fact, Mapping):
                    self.report.add_loss(
                        "fact-shape",
                        f"{path}.facts[{index}]",
                        "fact is not an object",
                    )
                    continue
                event_key = self._import_fact(
                    fact,
                    owner_key=key,
                    index=index,
                    path=f"{path}.facts[{index}]",
                )
                if event_key is None:
                    continue
                record.refs["event_ref_list"].append(event_key)
                metadata = _ext_get(fact, "eventRef")
                entry = (
                    deepcopy(dict(metadata))
                    if isinstance(metadata, Mapping)
                    else {}
                )
                entry["_class"] = "EventRef"
                entry.setdefault("role", "Primary")
                record.data["event_ref_list"].append(entry)
        record.refs["citation_list"] = self._import_citations_for(
            payload, owner_key=key, path=path
        )
        record.refs["note_list"] = self._import_notes(
            payload, owner_key=key, path=path
        )
        birth_index = _ext_get(payload, "birthRefIndex")
        death_index = _ext_get(payload, "deathRefIndex")
        if isinstance(birth_index, int) and 0 <= birth_index < len(
            record.refs["event_ref_list"]
        ):
            record.data["birth_ref_index"] = birth_index
        if isinstance(death_index, int) and 0 <= death_index < len(
            record.refs["event_ref_list"]
        ):
            record.data["death_ref_index"] = death_index
        # Derive birth/death facts and default indexes for external input.
        for index, event_key in enumerate(record.refs["event_ref_list"]):
            event = self.records.get(event_key)
            if event is None:
                continue
            event_type = type_string(event.data.get("type"))
            if event_type == "Birth" and "birth" not in record.facts:
                place_targets = event.refs.get("place") or []
                record.facts["birth"] = {
                    "type": event_type,
                    "date": event.data.get("date"),
                    "place": event.facts.get("place", ""),
                    "place_key": place_targets[0] if place_targets else None,
                }
                year = None
                date = event.data.get("date")
                if isinstance(date, Mapping):
                    dateval = date.get("dateval")
                    if isinstance(dateval, list) and len(dateval) >= 3:
                        year = dateval[2] if isinstance(dateval[2], int) else None
                record.facts["birth_year"] = year
                if record.data["birth_ref_index"] < 0:
                    record.data["birth_ref_index"] = index
            elif event_type == "Death" and "death" not in record.facts:
                place_targets = event.refs.get("place") or []
                record.facts["death"] = {
                    "type": event_type,
                    "date": event.data.get("date"),
                    "place": event.facts.get("place", ""),
                    "place_key": place_targets[0] if place_targets else None,
                }
                year = None
                date = event.data.get("date")
                if isinstance(date, Mapping):
                    dateval = date.get("dateval")
                    if isinstance(dateval, list) and len(dateval) >= 3:
                        year = dateval[2] if isinstance(dateval[2], int) else None
                record.facts["death_year"] = year
                if record.data["death_ref_index"] < 0:
                    record.data["death_ref_index"] = index
        return record

    # -- relationships/families ----------------------------------------

    def _import_relationship_facts(
        self,
        rel: Mapping[str, Any],
        *,
        family_key: str,
        path: str,
    ) -> list[tuple[str, dict[str, Any]]]:
        events: list[tuple[str, dict[str, Any]]] = []
        raw_facts = rel.get("facts")
        if not isinstance(raw_facts, list):
            return events
        for index, fact in enumerate(raw_facts):
            if not isinstance(fact, Mapping):
                self.report.add_loss(
                    "fact-shape",
                    f"{path}.facts[{index}]",
                    "fact is not an object",
                )
                continue
            event_key = self._import_fact(
                fact,
                owner_key=family_key,
                index=index,
                path=f"{path}.facts[{index}]",
            )
            if event_key is not None:
                metadata = _ext_get(fact, "eventRef")
                entry = (
                    deepcopy(dict(metadata))
                    if isinstance(metadata, Mapping)
                    else {}
                )
                entry["_class"] = "EventRef"
                entry.setdefault("role", "Family")
                events.append((event_key, entry))
        return events

    def _assign_parent(self, family: CanonicalRecord, person_key: str) -> None:
        if (
            person_key in (family.refs.get("father_handle") or [])
            or person_key in (family.refs.get("mother_handle") or [])
        ):
            return
        person = self.records.get(person_key)
        raw_gender = person.data.get("gender", 2) if person is not None else 2
        # 0 (female) is a valid Gramps gender; only a missing value defaults
        # to unknown.  ``int(raw_gender or 2)`` would turn female into unknown.
        gender = raw_gender if isinstance(raw_gender, int) else 2
        if gender == 0 and not family.refs.get("mother_handle"):
            family.refs["mother_handle"] = [person_key]
            return
        if gender == 1 and not family.refs.get("father_handle"):
            family.refs["father_handle"] = [person_key]
            return
        if not family.refs.get("father_handle"):
            family.refs["father_handle"] = [person_key]
            assigned = "father"
        elif not family.refs.get("mother_handle"):
            family.refs["mother_handle"] = [person_key]
            assigned = "mother"
        else:
            self.report.add_unsupported(
                "family-parent-overflow",
                family.key,
                f"family already has two parents; {person_key} was not added",
            )
            return
        if gender not in {0, 1}:
            self.report.add_unsupported(
                "family-parent-role",
                family.key,
                f"parent {person_key} has unknown gender; assigned as "
                f"{assigned} by relationship order",
            )
        elif (gender == 0 and assigned != "mother") or (
            gender == 1 and assigned != "father"
        ):
            self.report.add_unsupported(
                "family-parent-role",
                family.key,
                f"parent {person_key} could not be assigned the expected "
                f"role; assigned as {assigned}",
            )

    def _import_relationships(self) -> None:
        raw = self.document.get("relationships")
        if raw is None:
            return
        if not isinstance(raw, list):
            self.report.add_loss(
                "relationships-shape", "relationships", "must be an array"
            )
            return
        # First pass: couples establish families; second pass attaches
        # parent/child links.  A local familyKey extension makes exported
        # documents exact; external documents use the documented heuristics.
        pending: list[tuple[int, Mapping[str, Any], str, str]] = []
        for index, rel in enumerate(raw):
            path = f"relationships[{index}]"
            if not isinstance(rel, Mapping):
                self.report.add_loss(
                    "relationship-shape", path, "relationship is not an object"
                )
                continue
            _check_keys(rel, _ALLOWED_RELATIONSHIP, path, self.report)
            rel_type = str(rel.get("type") or "")
            local_type = rel_type.rsplit("/", 1)[-1]
            rel_id = str(rel.get("id") or f"r{index}")
            family_key = _ext_get(rel, "familyKey")
            if not isinstance(family_key, str) or not family_key:
                family_key = ""
            if local_type == "Couple":
                key = family_key or f"family:{rel_id}"
                key = self._unique_key(key)
                family = self._new_family(key, rel, path)
                person1 = self._target_key(
                    rel.get("person1"),
                    expected="person",
                    path=f"{path}.person1",
                    required=False,
                    allowed_keys=_ALLOWED_RESOURCE_REF,
                )
                person2 = self._target_key(
                    rel.get("person2"),
                    expected="person",
                    path=f"{path}.person2",
                    required=False,
                    allowed_keys=_ALLOWED_RESOURCE_REF,
                )
                father_key = _ext_get(rel, "fatherKey")
                mother_key = _ext_get(rel, "motherKey")
                if isinstance(father_key, str) and father_key in self.records:
                    family.refs["father_handle"] = [father_key]
                elif person1:
                    self._assign_parent(family, person1)
                if isinstance(mother_key, str) and mother_key in self.records:
                    family.refs["mother_handle"] = [mother_key]
                elif person2:
                    self._assign_parent(family, person2)
                self._merge_relationship_details(family, rel, path)
                self._add_record(family)
                # Register both couple members so later ParentChild
                # relationships attach to this family, not to a new
                # single-parent family.
                for parent_field in ("father_handle", "mother_handle"):
                    for parent_key in family.refs.get(parent_field, []):
                        options = self.parent_family_options.setdefault(
                            parent_key, set()
                        )
                        if options and key not in options:
                            self.report.add_unsupported(
                                "family-grouping-ambiguous",
                                path,
                                f"person {parent_key} appears in multiple "
                                "couple families; child links may be ambiguous",
                            )
                        options.add(key)
                        self.parent_families.setdefault(parent_key, key)
                if family_key:
                    self.family_keys[family_key] = key
                pending.append((index, rel, key, "couple"))
            else:
                if local_type != "ParentChild":
                    self.report.add_unsupported(
                        "relationship-type",
                        path,
                        f"relationship type {rel_type!r} is outside the subset; "
                        "the relationship was not imported",
                    )
                    for field_name in ("person1", "person2"):
                        ref = rel.get(field_name)
                        if isinstance(ref, Mapping):
                            _check_keys(
                                ref,
                                _ALLOWED_RESOURCE_REF,
                                f"{path}.{field_name}",
                                self.report,
                            )
                    continue
                pending.append((index, rel, family_key, "parent-child"))
        for index, rel, family_key, kind in pending:
            if kind != "parent-child":
                continue
            path = f"relationships[{index}]"
            rel_id = str(rel.get("id") or f"r{index}")
            parent = self._target_key(
                rel.get("person1"),
                expected="person",
                path=f"{path}.person1",
                required=False,
                allowed_keys=_ALLOWED_RESOURCE_REF,
            )
            child = self._target_key(
                rel.get("person2"),
                expected="person",
                path=f"{path}.person2",
                required=False,
                allowed_keys=_ALLOWED_RESOURCE_REF,
            )
            if child is None:
                self.report.add_loss(
                    "parent-child-child",
                    path,
                    "ParentChild relationship has no child",
                )
                continue
            key = ""
            if family_key:
                key = self.family_keys.get(family_key, family_key)
            elif child in self.child_families:
                # Both parents of one child must land in one family even
                # when no Couple relationship is present.
                key = self.child_families[child]
                if parent:
                    options = self.parent_family_options.get(parent, set())
                    if options and key not in options:
                        self.report.add_unsupported(
                            "family-grouping-ambiguous",
                            path,
                            f"child {child} is already grouped in {key}, but "
                            f"parent {parent} belongs to "
                            f"{sorted(options)}; using the child's family",
                        )
            elif parent and parent in self.parent_families:
                key = self.parent_families[parent]
                options = self.parent_family_options.get(parent, set())
                if len(options) > 1:
                    self.report.add_unsupported(
                        "family-grouping-ambiguous",
                        path,
                        f"parent {parent} has multiple candidate families "
                        f"{sorted(options)}; using {key}",
                    )
            elif parent:
                key = f"family:parent:{parent}"
                self.parent_families[parent] = key
                self.parent_family_options.setdefault(parent, set()).add(key)
            else:
                key = f"family:child:{child}"
                self.report.add_unsupported(
                    "family-grouping-ambiguous",
                    path,
                    f"ParentChild relationship for {child} has no parent; "
                    "created a child-only family",
                )
            if key in self.records and self.records[key].object_type == "family":
                family = self.records[key]
            else:
                key = self._unique_key(key)
                family = self._new_family(key, rel, path)
                self._add_record(family)
            if parent:
                father_key = _ext_get(rel, "fatherKey")
                mother_key = _ext_get(rel, "motherKey")
                if father_key == parent and parent not in (
                    family.refs.get("father_handle") or []
                ):
                    family.refs["father_handle"] = [parent]
                elif mother_key == parent and parent not in (
                    family.refs.get("mother_handle") or []
                ):
                    family.refs["mother_handle"] = [parent]
                else:
                    self._assign_parent(family, parent)
                self.parent_families.setdefault(parent, key)
                self.parent_family_options.setdefault(parent, set()).add(key)
            self.child_families.setdefault(child, key)
            if child not in family.refs["child_ref_list"]:
                family.refs["child_ref_list"].append(child)
                metadata = _ext_get(rel, "childRef")
                entry = (
                    deepcopy(dict(metadata))
                    if isinstance(metadata, Mapping)
                    else {}
                )
                entry["_class"] = "ChildRef"
                family.data["child_ref_list"].append(entry)
            self._merge_relationship_details(family, rel, path)
            if family_key:
                self.family_keys[family_key] = key
        # Derive person/family back-references after all families exist.
        for family in list(self.records.values()):
            if family.object_type != "family":
                continue
            for parent_field in ("father_handle", "mother_handle"):
                for person_key in family.refs.get(parent_field, []):
                    person = self.records.get(person_key)
                    if person is None:
                        continue
                    if family.key not in person.refs.setdefault("family_list", []):
                        person.refs["family_list"].append(family.key)
            for child_key in family.refs.get("child_ref_list", []):
                child_record = self.records.get(child_key)
                if child_record is None:
                    continue
                if family.key not in child_record.refs.setdefault(
                    "parent_family_list", []
                ):
                    child_record.refs["parent_family_list"].append(family.key)

    def _new_family(
        self, key: str, rel: Mapping[str, Any], path: str
    ) -> CanonicalRecord:
        private = _bool(_ext_get(rel, "private"))
        family_type = str(_ext_get(rel, "familyType") or "Unknown")
        identifiers, _ = _import_identifiers(rel, path=path, report=self.report)
        return CanonicalRecord(
            key=key,
            object_type="family",
            private=private,
            identifiers=identifiers,
            data={
                "type": {"_class": "FamilyType", "string": family_type},
                "private": private,
                "child_ref_list": [],
                "event_ref_list": [],
                "media_list": [],
                "attribute_list": [],
                "lds_ord_list": [],
                "citation_list": [],
                "note_list": [],
                "tag_list": [],
            },
            refs={
                "father_handle": [],
                "mother_handle": [],
                "child_ref_list": [],
                "event_ref_list": [],
                "media_list": [],
                "citation_list": [],
                "note_list": [],
            },
        )

    def _merge_relationship_details(
        self,
        family: CanonicalRecord,
        rel: Mapping[str, Any],
        path: str,
    ) -> None:
        private = _bool(_ext_get(rel, "private"))
        if private:
            family.private = True
            family.data["private"] = True
        family_type = _ext_get(rel, "familyType")
        if isinstance(family_type, str) and family_type:
            family.data["type"] = {
                "_class": "FamilyType",
                "string": family_type,
            }
        events = self._import_relationship_facts(
            rel, family_key=family.key, path=path
        )
        for event_key, event_metadata in events:
            if event_key not in family.refs["event_ref_list"]:
                family.refs["event_ref_list"].append(event_key)
                family.data["event_ref_list"].append(event_metadata)
        citations = self._import_citations_for(
            rel, owner_key=family.key, path=path
        )
        for citation in citations:
            if citation not in family.refs["citation_list"]:
                family.refs["citation_list"].append(citation)
        notes = self._import_notes(rel, owner_key=family.key, path=path)
        for note in notes:
            if note not in family.refs["note_list"]:
                family.refs["note_list"].append(note)
        if family.data["type"]["string"] == "Unknown":
            for event_key in family.refs["event_ref_list"]:
                event = self.records.get(event_key)
                if event is not None and type_string(event.data.get("type")) == "Marriage":
                    family.data["type"] = {
                        "_class": "FamilyType",
                        "string": "Married",
                    }
                    break

    # -- top-level ------------------------------------------------------

    def _register_resources(self) -> None:
        for collection, object_type in (
            ("persons", "person"),
            ("places", "place"),
            ("agents", "repository"),
        ):
            raw = self.document.get(collection)
            if raw is None:
                continue
            if not isinstance(raw, list):
                self.report.add_loss(
                    "collection-shape", collection, "must be an array"
                )
                continue
            for index, item in enumerate(raw):
                if not isinstance(item, Mapping):
                    continue
                resource_id = str(item.get("id") or f"{collection}-{index}")
                canonical = _canonical_key_from_identifiers(item)
                self._register(resource_id, object_type, canonical)
        raw_sources = self.document.get("sourceDescriptions")
        if isinstance(raw_sources, list):
            for index, item in enumerate(raw_sources):
                if not isinstance(item, Mapping):
                    continue
                resource_id = str(item.get("id") or f"source-{index}")
                canonical = _canonical_key_from_identifiers(item)
                is_citation = _ext_get(item, "recordType") == "citation"
                if not is_citation:
                    is_citation = str(
                        item.get("resourceType") or ""
                    ) == GEDCOMX_NAMESPACE + "Record" and bool(item.get("sources"))
                object_type = "citation" if is_citation else "source"
                key = self._register(resource_id, object_type, canonical)
                self.source_ids[resource_id] = key

    def _import_top_level_extension(self) -> None:
        bucket = _ext_bucket(self.document)
        if not bucket:
            return
        orphan_notes = bucket.get("orphanNotes")
        if isinstance(orphan_notes, list):
            for index, note in enumerate(orphan_notes):
                if not isinstance(note, Mapping):
                    continue
                wrapper = {"notes": [note]}
                self._import_notes(
                    wrapper,
                    owner_key="orphan",
                    path=f"extension.orphanNotes[{index}]",
                )
        orphan_events = bucket.get("orphanEvents")
        if isinstance(orphan_events, list):
            for index, fact in enumerate(orphan_events):
                if not isinstance(fact, Mapping):
                    continue
                self._import_fact(
                    fact,
                    owner_key=f"orphan-event:{index}",
                    index=index,
                    path=f"extension.orphanEvents[{index}]",
                )
        family_records = bucket.get("familyRecords")
        if isinstance(family_records, list):
            for index, item in enumerate(family_records):
                if not isinstance(item, Mapping):
                    continue
                canonical = item.get("canonicalKey")
                key = (
                    canonical
                    if isinstance(canonical, str) and canonical.startswith("family:")
                    else f"family:extension:{index}"
                )
                key = self._unique_key(key)
                private = _bool(item.get("private"))
                identifiers = IdentifierSet()
                raw_identifiers = item.get("identifiers")
                if isinstance(raw_identifiers, Mapping):
                    identifiers, _ = _import_identifiers(
                        {"identifiers": raw_identifiers},
                        path=f"extension.familyRecords[{index}].identifiers",
                        report=self.report,
                    )
                family = self._add_record(CanonicalRecord(
                    key=key,
                    object_type="family",
                    private=private,
                    identifiers=identifiers,
                    data={
                        "type": {
                            "_class": "FamilyType",
                            "string": str(item.get("familyType") or "Unknown"),
                        },
                        "private": private,
                        "child_ref_list": [],
                        "event_ref_list": [],
                        "media_list": [],
                        "attribute_list": [],
                        "lds_ord_list": [],
                        "citation_list": [],
                        "note_list": [],
                        "tag_list": [],
                    },
                    refs={
                        "father_handle": [],
                        "mother_handle": [],
                        "child_ref_list": [],
                        "event_ref_list": [],
                        "media_list": [],
                        "citation_list": [],
                        "note_list": [],
                    },
                ))
                family.refs["note_list"] = self._import_notes(
                    item,
                    owner_key=key,
                    path=f"extension.familyRecords[{index}]",
                )
                family.refs["citation_list"] = self._import_citations_for(
                    item,
                    owner_key=key,
                    path=f"extension.familyRecords[{index}]",
                )
                raw_facts = item.get("facts")
                if isinstance(raw_facts, list):
                    for fact_index, fact in enumerate(raw_facts):
                        if not isinstance(fact, Mapping):
                            continue
                        event_key = self._import_fact(
                            fact,
                            owner_key=key,
                            index=fact_index,
                            path=(
                                f"extension.familyRecords[{index}]"
                                f".facts[{fact_index}]"
                            ),
                        )
                        if event_key is None:
                            continue
                        metadata = _ext_get(fact, "eventRef")
                        entry = (
                            deepcopy(dict(metadata))
                            if isinstance(metadata, Mapping)
                            else {}
                        )
                        entry["_class"] = "EventRef"
                        entry.setdefault("role", "Family")
                        family.refs["event_ref_list"].append(event_key)
                        family.data["event_ref_list"].append(entry)

    def run(self) -> TreeSnapshot:
        _check_keys(self.document, _ALLOWED_ROOT, "$", self.report)
        for metadata_key in ("identifiers", "sources"):
            if self.document.get(metadata_key):
                self.report.add_unsupported(
                    "root-metadata",
                    metadata_key,
                    f"top-level {metadata_key} are outside the subset",
                )
        for collection in ("events", "documents", "collections"):
            if self.document.get(collection):
                self.report.add_unsupported(
                    "top-level-collection",
                    collection,
                    f"top-level {collection} are outside the subset and were "
                    "not imported",
                )
        if self.document.get("notes"):
            self.report.add_unsupported(
                "top-level-notes",
                "notes",
                "top-level notes are outside the subset",
            )
        self._register_resources()
        self._import_top_level_extension()

        raw_places = self.document.get("places")
        if isinstance(raw_places, list):
            for index, item in enumerate(raw_places):
                if not isinstance(item, Mapping):
                    continue
                resource_id = str(item.get("id") or f"places-{index}")
                place_key = self.ids.get(resource_id) or self._register(
                    resource_id, "place", None
                )
                record = _import_place_record(
                    item,
                    key=place_key,
                    path=f"places[{index}]",
                    report=self.report,
                )
                record.refs["citation_list"] = self._import_citations_for(
                    item, owner_key=place_key, path=f"places[{index}]"
                )
                record.refs["note_list"] = self._import_notes(
                    item, owner_key=place_key, path=f"places[{index}]"
                )
                self._add_record(record)

        raw_agents = self.document.get("agents")
        if isinstance(raw_agents, list):
            for index, item in enumerate(raw_agents):
                if not isinstance(item, Mapping):
                    continue
                resource_id = str(item.get("id") or f"agents-{index}")
                agent_key = self.ids.get(resource_id) or self._register(
                    resource_id, "repository", None
                )
                record = _import_agent(
                    item,
                    key=agent_key,
                    path=f"agents[{index}]",
                    report=self.report,
                )
                record.refs["note_list"] = self._import_notes(
                    item, owner_key=agent_key, path=f"agents[{index}]"
                )
                self._add_record(record)

        raw_sources = self.document.get("sourceDescriptions")
        if isinstance(raw_sources, list):
            for index, item in enumerate(raw_sources):
                if not isinstance(item, Mapping):
                    continue
                resource_id = str(item.get("id") or f"source-{index}")
                source_key = self.source_ids.get(resource_id) or self.ids.get(
                    resource_id
                )
                if source_key is None:
                    source_key = self._register(resource_id, "source", None)
                record = _import_source_description(
                    item,
                    key=source_key,
                    path=f"sourceDescriptions[{index}]",
                    report=self.report,
                )
                record.refs["note_list"] = self._import_notes(
                    item, owner_key=source_key, path=f"sourceDescriptions[{index}]"
                )
                if record.object_type == "source":
                    record.refs["reporef_list"] = []
                    repo_ref = item.get("repository")
                    if isinstance(repo_ref, Mapping):
                        repo_key = self._target_key(
                            repo_ref,
                            expected="repository",
                            path=f"sourceDescriptions[{index}].repository",
                            required=False,
                            allowed_keys=_ALLOWED_RESOURCE_REF,
                        )
                        if repo_key is not None:
                            record.refs["reporef_list"] = [repo_key]
                            repo_entry: dict[str, Any] = {
                                "_class": "RepoRef",
                                "call_number": str(
                                    _ext_get(item, "repositoryCallNumber") or ""
                                ),
                            }
                            media_type = str(
                                _ext_get(item, "repositoryMediaType") or ""
                            )
                            if media_type:
                                repo_entry["media_type"] = media_type
                            record.data["reporef_list"] = [repo_entry]
                else:
                    record.refs["source_handle"] = []
                    raw_refs = item.get("sources")
                    if isinstance(raw_refs, list):
                        for ref_index, source_ref in enumerate(raw_refs):
                            target = self._target_key(
                                source_ref,
                                expected="source",
                                path=(
                                    f"sourceDescriptions[{index}].sources"
                                    f"[{ref_index}]"
                                ),
                                required=False,
                                allowed_keys=_ALLOWED_SOURCE_REF,
                            )
                            if target is not None:
                                record.refs["source_handle"] = [target]
                                break
                self._add_record(record)

        raw_persons = self.document.get("persons")
        if isinstance(raw_persons, list):
            for index, item in enumerate(raw_persons):
                if not isinstance(item, Mapping):
                    continue
                resource_id = str(item.get("id") or f"persons-{index}")
                person_key = self.ids.get(resource_id)
                if person_key is None:
                    canonical = _canonical_key_from_identifiers(item)
                    person_key = self._register(resource_id, "person", canonical)
                self._add_record(
                    self._import_person(
                        item, key=person_key, path=f"persons[{index}]"
                    )
                )

        self._import_relationships()
        for record in self.records.values():
            if record.object_type == "person":
                record.data["family_list"] = list(
                    record.refs.get("family_list") or []
                )
                record.data["parent_family_list"] = list(
                    record.refs.get("parent_family_list") or []
                )
            elif record.object_type == "event":
                place_targets = record.refs.get("place") or []
                if place_targets:
                    place = self.records.get(place_targets[0])
                    if place is not None:
                        record.facts["place"] = str(
                            place.data.get("title") or ""
                        )
        return TreeSnapshot(
            records=self.records,
            source_kind="gedcomx",
            source_label=str(self.document.get("description") or ""),
            issues=list(self._issues()),
        )

    def _issues(self) -> Iterable[Issue]:
        for finding in [*self.report.losses, *self.report.unsupported]:
            yield Issue(
                message=finding.message,
                level="error" if finding.severity == "loss" else "warning",
                key=finding.path,
                tag=finding.code,
            )
        for warning in self.report.warnings:
            yield Issue(message=warning, level="warning")


def import_gedcomx(
    payload: Mapping[str, Any] | str | bytes | os.PathLike[str],
    *,
    max_bytes: int = DEFAULT_MAX_BYTES,
    max_records: int = DEFAULT_MAX_RECORDS,
    max_string_chars: int = DEFAULT_MAX_STRING_CHARS,
    max_depth: int = DEFAULT_MAX_DEPTH,
) -> GedcomXImportResult:
    """Import the documented GEDCOM X subset into a canonical snapshot."""

    if isinstance(payload, os.PathLike):
        path = Path(payload)
        if path.stat().st_size > max_bytes:
            raise GedcomXError(
                f"GEDCOM X input is {path.stat().st_size} bytes; "
                f"the limit is {max_bytes}"
            )
        payload = path.read_bytes()
    document = _load_document(
        payload,
        max_bytes=max_bytes,
        max_records=max_records,
        max_string_chars=max_string_chars,
        max_depth=max_depth,
    )
    report = FidelityReport(format="gedcomx", direction="import")
    _mark_local_extension_usage(document, report)
    importer = _Importer(document, report, max_records=max_records)
    snapshot = importer.run()
    counts: dict[str, int] = {}
    for record in snapshot.records.values():
        counts[record.object_type] = counts.get(record.object_type, 0) + 1
    counts["records_out"] = len(snapshot.records)
    counts["records_in"] = sum(
        len(document.get(name) or [])
        for name in (
            "persons",
            "relationships",
            "places",
            "sourceDescriptions",
            "agents",
        )
        if isinstance(document.get(name), list)
    )
    report.counts = counts
    return GedcomXImportResult(snapshot=snapshot, report=report)


def parse_gedcomx(
    payload: Mapping[str, Any] | str | bytes,
    **kwargs: Any,
) -> GedcomXImportResult:
    """Alias for :func:`import_gedcomx`."""

    return import_gedcomx(payload, **kwargs)


def from_gedcomx(
    payload: Mapping[str, Any] | str | bytes | GedcomXImportResult,
    **kwargs: Any,
) -> TreeSnapshot:
    """Convenience wrapper returning only the canonical snapshot."""

    if isinstance(payload, GedcomXImportResult):
        return payload.snapshot
    return import_gedcomx(payload, **kwargs).snapshot


def gedcomx_to_snapshot(
    payload: Mapping[str, Any] | str | bytes | GedcomXImportResult,
    **kwargs: Any,
) -> TreeSnapshot:
    """Alias for :func:`from_gedcomx`."""

    return from_gedcomx(payload, **kwargs)


def read_gedcomx(
    path: str | os.PathLike[str],
    **kwargs: Any,
) -> GedcomXImportResult:
    """Read a GEDCOM X JSON file from disk."""

    return import_gedcomx(Path(path), **kwargs)


def write_gedcomx(
    path: str | os.PathLike[str],
    snapshot: TreeSnapshot,
    *,
    indent: int | None = 2,
    max_records: int = DEFAULT_MAX_RECORDS,
) -> FidelityReport:
    """Write a snapshot as GEDCOM X JSON and return the export report."""

    result = export_gedcomx(snapshot, max_records=max_records)
    Path(path).write_text(result.to_json(indent=indent), encoding="utf-8")
    return result.report


# ---------------------------------------------------------------------------
# Fidelity comparison


def _identifier_projection(record: CanonicalRecord) -> dict[str, Any]:
    """Project every identifier kind, including Gramps ID and bare EXIDs."""

    identifiers = record.identifiers
    exid = [
        [
            value,
            identifiers.exid_types[index]
            if index < len(identifiers.exid_types)
            else "",
        ]
        for index, value in enumerate(identifiers.exid)
    ]
    return {
        "gramps_id": record.gramps_id or identifiers.gramps_id,
        "refn": list(identifiers.refn),
        "rin": list(identifiers.rin),
        "uid": list(identifiers.uid),
        "afn": list(identifiers.afn),
        "rfn": list(identifiers.rfn),
        "exid": exid,
    }


def _reference_projection(
    metadata: Mapping[str, Any],
    class_name: str,
    defaults: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    result = deepcopy(dict(metadata))
    result.setdefault("_class", class_name)
    for key, value in (defaults or {}).items():
        result.setdefault(key, value)
    return result


def _projection(record: CanonicalRecord) -> dict[str, Any]:
    """Project the supported subset for semantic comparison."""

    data = record.data
    result: dict[str, Any] = {
        "object_type": record.object_type,
        "private": bool(record.private),
        "identifiers": _identifier_projection(record),
    }
    if record.object_type == "person":
        result["names"] = [
            data.get("primary_name"),
            *list(data.get("alternate_names") or []),
        ]
        result["gender"] = data.get("gender", 2)
        result["event_refs"] = [
            [
                target,
                _reference_projection(
                    metadata, "EventRef", {"role": "Primary"}
                ),
            ]
            for target, metadata in reference_entries(record, "event_ref_list")
        ]
        result["citations"] = list(record.refs.get("citation_list") or [])
        result["notes"] = list(record.refs.get("note_list") or [])
        # family_list/parent_family_list are derived from family records,
        # which are compared directly; do not require callers to maintain
        # the redundant back-references.
        result["birth_ref_index"] = data.get("birth_ref_index", -1)
        result["death_ref_index"] = data.get("death_ref_index", -1)
    elif record.object_type == "family":
        result["type"] = type_string(data.get("type"))
        result["father"] = list(record.refs.get("father_handle") or [])
        result["mother"] = list(record.refs.get("mother_handle") or [])
        result["child_refs"] = [
            [target, _reference_projection(metadata, "ChildRef")]
            for target, metadata in reference_entries(record, "child_ref_list")
        ]
        result["event_refs"] = [
            [
                target,
                _reference_projection(
                    metadata, "EventRef", {"role": "Family"}
                ),
            ]
            for target, metadata in reference_entries(record, "event_ref_list")
        ]
        result["citations"] = list(record.refs.get("citation_list") or [])
        result["notes"] = list(record.refs.get("note_list") or [])
    elif record.object_type == "event":
        result["type"] = type_string(data.get("type"))
        result["date"] = data.get("date")
        result["description"] = data.get("description", "")
        result["place"] = list(record.refs.get("place") or [])
        result["place_title"] = record.facts.get("place", "")
        result["citations"] = list(record.refs.get("citation_list") or [])
        result["notes"] = list(record.refs.get("note_list") or [])
    elif record.object_type == "place":
        result["title"] = data.get("title") or type_string(data.get("name"))
        result["type"] = type_string(data.get("place_type"))
        result["lat"] = data.get("lat", "")
        result["long"] = data.get("long", "")
        result["citations"] = list(record.refs.get("citation_list") or [])
        result["notes"] = list(record.refs.get("note_list") or [])
    elif record.object_type == "source":
        for name in ("title", "author", "pubinfo", "abbrev"):
            result[name] = data.get(name, "")
        result["repositories"] = [
            [
                target,
                _reference_projection(
                    metadata,
                    "RepoRef",
                    {"call_number": "", "media_type": ""},
                ),
            ]
            for target, metadata in reference_entries(record, "reporef_list")
        ]
        result["notes"] = list(record.refs.get("note_list") or [])
    elif record.object_type == "citation":
        result["page"] = data.get("page", "")
        result["confidence"] = data.get("confidence", 0)
        result["date"] = data.get("date")
        result["source"] = list(record.refs.get("source_handle") or [])
        result["notes"] = list(record.refs.get("note_list") or [])
    elif record.object_type == "note":
        result["text"] = _styled_text(data.get("text"))
        result["type"] = type_string(data.get("type"))
        result["format"] = data.get("format", 0)
        result["citations"] = list(record.refs.get("citation_list") or [])
    elif record.object_type == "repository":
        result["name"] = data.get("name", "")
        result["type"] = type_string(data.get("type"))
        result["notes"] = list(record.refs.get("note_list") or [])
    return result


def _signature(record: CanonicalRecord) -> tuple[Any, ...]:
    data = record.data
    if record.object_type == "person":
        name = data.get("primary_name") or {}
        surnames = name.get("surname_list") or []
        surname = ""
        if surnames and isinstance(surnames[0], Mapping):
            surname = str(surnames[0].get("surname") or "")
        return (
            "person",
            str(name.get("first_name") or ""),
            surname,
            data.get("gender", 2),
        )
    if record.object_type == "family":
        return (
            "family",
            type_string(data.get("type")),
            tuple(record.refs.get("father_handle") or []),
            tuple(record.refs.get("mother_handle") or []),
            tuple(record.refs.get("child_ref_list") or []),
        )
    if record.object_type == "event":
        return (
            "event",
            type_string(data.get("type")),
            json.dumps(data.get("date"), sort_keys=True, default=str),
            data.get("description", ""),
        )
    if record.object_type == "place":
        return (
            "place",
            data.get("title") or type_string(data.get("name")),
            data.get("lat", ""),
            data.get("long", ""),
        )
    if record.object_type == "source":
        return ("source", data.get("title", ""), data.get("author", ""))
    if record.object_type == "citation":
        return (
            "citation",
            data.get("page", ""),
            tuple(record.refs.get("source_handle") or []),
        )
    if record.object_type == "note":
        return ("note", _styled_text(data.get("text")))
    if record.object_type == "repository":
        return ("repository", data.get("name", ""))
    return (record.object_type, record.key)


def _match_records(
    before: TreeSnapshot,
    after: TreeSnapshot,
) -> tuple[dict[str, str], list[str], list[str]]:
    mapping: dict[str, str] = {}
    remaining_before = set(before.records) - set(after.records)
    remaining_after = set(after.records) - set(before.records)
    for key in set(before.records) & set(after.records):
        mapping[key] = key

    def identifier_keys(record: CanonicalRecord) -> set[tuple[str, str]]:
        result: set[tuple[str, str]] = set()
        if record.gramps_id:
            result.add(("gramps_id", record.gramps_id))
        for kind, values in record.identifiers.values().items():
            for value in values:
                result.add((kind, value))
        return result

    before_ids: dict[tuple[str, str], list[str]] = {}
    after_ids: dict[tuple[str, str], list[str]] = {}
    for key in remaining_before:
        for identifier in identifier_keys(before.records[key]):
            before_ids.setdefault(identifier, []).append(key)
    for key in remaining_after:
        for identifier in identifier_keys(after.records[key]):
            after_ids.setdefault(identifier, []).append(key)
    for identifier, before_keys in before_ids.items():
        after_keys = after_ids.get(identifier, [])
        if len(before_keys) == 1 and len(after_keys) == 1:
            mapping[before_keys[0]] = after_keys[0]
            remaining_before.discard(before_keys[0])
            remaining_after.discard(after_keys[0])

    before_signatures: dict[tuple[Any, ...], list[str]] = {}
    after_signatures: dict[tuple[Any, ...], list[str]] = {}
    for key in remaining_before:
        before_signatures.setdefault(_signature(before.records[key]), []).append(key)
    for key in remaining_after:
        after_signatures.setdefault(_signature(after.records[key]), []).append(key)
    for signature, before_keys in before_signatures.items():
        after_keys = after_signatures.get(signature, [])
        if len(before_keys) == 1 and len(after_keys) == 1:
            mapping[before_keys[0]] = after_keys[0]
            remaining_before.discard(before_keys[0])
            remaining_after.discard(after_keys[0])
    return (
        mapping,
        sorted(remaining_before),
        sorted(remaining_after),
    )


def _diff_values(
    path: str,
    before: Any,
    after: Any,
    losses: list[FidelityFinding],
) -> None:
    if len(losses) >= DEFAULT_MAX_FINDINGS:
        return
    if isinstance(before, Mapping) and isinstance(after, Mapping):
        for key in sorted(set(before) | set(after)):
            # ``_class`` is Gramps serialization metadata, not genealogy.
            if key == "_class":
                continue
            if key not in before:
                losses.append(
                    FidelityFinding(
                        "added-field",
                        f"{path}.{key}",
                        "field was added during round trip",
                        "loss",
                    )
                )
            elif key not in after:
                losses.append(
                    FidelityFinding(
                        "missing-field",
                        f"{path}.{key}",
                        "field was lost during round trip",
                        "loss",
                    )
                )
            else:
                _diff_values(f"{path}.{key}", before[key], after[key], losses)
        return
    if isinstance(before, list) and isinstance(after, list):
        if len(before) != len(after):
            losses.append(
                FidelityFinding(
                    "list-length",
                    path,
                    f"list length changed from {len(before)} to {len(after)}",
                    "loss",
                )
            )
            return
        for index, (left, right) in enumerate(zip(before, after)):
            _diff_values(f"{path}[{index}]", left, right, losses)
        return
    if before != after:
        losses.append(
            FidelityFinding(
                "value-changed",
                path,
                f"value changed from {before!r} to {after!r}",
                "loss",
            )
        )


def compare_gedcomx_fidelity(
    before: TreeSnapshot,
    after: TreeSnapshot,
    *,
    direction: str = "roundtrip",
) -> FidelityReport:
    """Compare the supported GEDCOM X subset of two canonical snapshots.

    Media records are outside the subset and are excluded from the
    comparison; their omission is reported by the export fidelity report.
    """

    supported = {
        "person",
        "family",
        "event",
        "place",
        "source",
        "citation",
        "note",
        "repository",
    }
    media_keys = [
        key
        for key, record in {
            **before.records,
            **after.records,
        }.items()
        if record.object_type == "media"
    ]
    before = TreeSnapshot(
        records={
            key: record
            for key, record in before.records.items()
            if record.object_type in supported
        }
    )
    after = TreeSnapshot(
        records={
            key: record
            for key, record in after.records.items()
            if record.object_type in supported
        }
    )
    report = FidelityReport(format="gedcomx", direction=direction)
    for key in media_keys:
        report.add_unsupported(
            "media-record",
            key,
            "media records are outside the GEDCOM X subset",
        )
    mapping, missing_before, missing_after = _match_records(before, after)
    for key in missing_before:
        report.add_loss(
            "missing-record",
            key,
            f"{before.records[key].object_type} record is absent after "
            "the round trip",
        )
    for key in missing_after:
        report.add_loss(
            "added-record",
            key,
            f"unexpected {after.records[key].object_type} record appeared "
            "after the round trip",
        )
    for before_key, after_key in sorted(mapping.items()):
        before_record = before.records[before_key]
        after_record = after.records[after_key]
        _diff_values(
            before_key,
            _projection(before_record),
            _projection(after_record),
            report.losses,
        )
    report.counts = {
        "before": len(before.records),
        "after": len(after.records),
        "matched": len(mapping),
        "missing": len(missing_before),
        "added": len(missing_after),
    }
    return report


def roundtrip_gedcomx(
    snapshot: TreeSnapshot,
    *,
    max_records: int = DEFAULT_MAX_RECORDS,
) -> GedcomXRoundtripResult:
    """Export, re-import, and compare the supported subset locally."""

    exported = export_gedcomx(snapshot, max_records=max_records)
    imported = import_gedcomx(exported.document, max_records=max_records)
    comparison = compare_gedcomx_fidelity(
        snapshot, imported.snapshot, direction="roundtrip"
    )
    comparison.unsupported = [
        *exported.report.unsupported,
        *imported.report.unsupported,
    ]
    comparison.local_extension = [
        *exported.report.local_extension,
        *imported.report.local_extension,
    ]
    comparison.warnings = [
        *exported.report.warnings,
        *imported.report.warnings,
    ]
    comparison.counts = {
        **comparison.counts,
        "export_unsupported": len(exported.report.unsupported),
        "import_unsupported": len(imported.report.unsupported),
    }
    return GedcomXRoundtripResult(
        document=exported.document,
        snapshot=imported.snapshot,
        report=comparison,
        export_report=exported.report,
        import_report=imported.report,
    )


def gedcomx_fidelity_report(snapshot: TreeSnapshot) -> FidelityReport:
    """Return the local round-trip fidelity report for ``snapshot``."""

    return roundtrip_gedcomx(snapshot).report


# Short aliases used by the corpus/fidelity tooling.
roundtrip_fidelity = roundtrip_gedcomx


__all__ = [
    "CANONICAL_KEY_IDENTIFIER",
    "DEFAULT_MAX_BYTES",
    "DEFAULT_MAX_DEPTH",
    "DEFAULT_MAX_FINDINGS",
    "DEFAULT_MAX_RECORDS",
    "DEFAULT_MAX_STRING_CHARS",
    "FamilySearchClient",
    "FamilySearchNotConfigured",
    "FamilySearchNotConfiguredError",
    "FamilySearchSyncClient",
    "FidelityFinding",
    "FidelityReport",
    "GEDCOMX_MEDIA_TYPE",
    "GEDCOMX_NAMESPACE",
    "GedcomXError",
    "GedcomXExportResult",
    "GedcomXImportResult",
    "GedcomXRoundtripResult",
    "LOCAL_EXTENSION_URI",
    "LOCAL_IDENTIFIER_BASE",
    "NotConfiguredFamilySearchClient",
    "UnconfiguredFamilySearchSync",
    "compare_gedcomx_fidelity",
    "dumps_gedcomx",
    "export_gedcomx",
    "from_gedcomx",
    "gedcomx_fidelity_report",
    "gedcomx_to_snapshot",
    "get_familysearch_sync_client",
    "import_gedcomx",
    "parse_gedcomx",
    "read_gedcomx",
    "roundtrip_fidelity",
    "roundtrip_gedcomx",
    "snapshot_to_gedcomx",
    "sync_with_familysearch",
    "to_gedcomx",
    "write_gedcomx",
]
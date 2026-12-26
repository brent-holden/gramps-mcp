"""Canonical, handle-independent representation of Gramps trees.

The diff engine compares :class:`TreeSnapshot` objects.  GEDCOM imports and
Gramps API reads both map into the same canonical shape, so matching and
field-level comparison do not depend on where a record came from.

Reference fields are stored separately from scalar data:

``refs[field]``
    A list of canonical record keys (for example ``event:I1:BIRT:0``) or
    raw Gramps handles for records that are not part of the snapshot (tags,
    for example).  Object-reference lists keep aligned metadata in
    ``data[field]``.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections import Counter
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable, Literal, Mapping

from .gedcom import (
    GedcomDocument,
    GedcomNode,
    GedcomPlace,
    child,
    children,
    is_void_pointer,
    parse_date,
    parse_name_value,
    parse_place_node,
    pointer,
)
from .media import classify_media_path, mime_for_media
from .merge import SPECS, _is_empty, _union_values
from .shared import CLASS_NAMES
from .writes import _normalize

DIRECT_REF_FIELDS = ("place", "source_handle", "father_handle", "mother_handle")
HANDLE_LIST_FIELDS = (
    "family_list",
    "parent_family_list",
    "note_list",
    "citation_list",
    "tag_list",
)
OBJECT_LIST_FIELDS = {
    "event_ref_list": "EventRef",
    "media_list": "MediaRef",
    "child_ref_list": "ChildRef",
    "person_ref_list": "PersonRef",
    "reporef_list": "RepoRef",
    "placeref_list": "PlaceRef",
}

_READ_ONLY = {"backlinks", "change", "extended", "profile", "soundex", "_class"}


@dataclass(slots=True)
class Issue:
    """A mapping/parse issue tied to a record when possible."""

    message: str
    level: Literal["warning", "error"] = "warning"
    key: str | None = None
    tag: str | None = None
    line: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "message": self.message,
            "level": self.level,
            "key": self.key,
            "tag": self.tag,
            "line": self.line,
        }


@dataclass(slots=True)
class IdentifierSet:
    """External identifiers that can support deterministic matching."""

    gramps_id: str | None = None
    refn: tuple[str, ...] = ()
    rin: tuple[str, ...] = ()
    uid: tuple[str, ...] = ()
    afn: tuple[str, ...] = ()
    rfn: tuple[str, ...] = ()
    # GEDCOM 7 EXID values and their aligned TYPE qualifiers.  Only
    # type-qualified EXIDs participate in deterministic matching; a bare EXID
    # is preserved but is too ambiguous to identify a record on its own.
    exid: tuple[str, ...] = ()
    exid_types: tuple[str, ...] = ()

    def add(self, kind: str, value: str) -> None:
        value = value.strip()
        if not value:
            return
        if kind == "gramps_id":
            self.gramps_id = value
            return
        if kind == "exid":
            self.add_exid(value)
            return
        if kind not in {"refn", "rin", "uid", "afn", "rfn"}:
            return
        current = getattr(self, kind)
        if value not in current:
            setattr(self, kind, (*current, value))

    def add_exid(self, value: str, type_: str = "") -> None:
        value = value.strip()
        type_ = type_.strip()
        if not value:
            return
        if value in self.exid:
            index = self.exid.index(value)
            if index < len(self.exid_types) and not self.exid_types[index] and type_:
                types = list(self.exid_types)
                types[index] = type_
                self.exid_types = tuple(types)
            return
        self.exid = (*self.exid, value)
        self.exid_types = (*self.exid_types, type_)

    def values(self) -> dict[str, tuple[str, ...]]:
        qualified_exid = tuple(
            value
            for index, value in enumerate(self.exid)
            if index < len(self.exid_types) and self.exid_types[index]
        )
        return {
            "refn": self.refn,
            "rin": self.rin,
            "uid": self.uid,
            "afn": self.afn,
            "rfn": self.rfn,
            "exid": qualified_exid,
        }

    def all_values(self) -> set[str]:
        result: set[str] = set()
        for values in self.values().values():
            result.update(values)
        return result

    def to_dict(self) -> dict[str, Any]:
        return {
            "gramps_id": self.gramps_id,
            "refn": list(self.refn),
            "rin": list(self.rin),
            "uid": list(self.uid),
            "afn": list(self.afn),
            "rfn": list(self.rfn),
            "exid": list(self.exid),
            "exid_types": list(self.exid_types),
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any] | None) -> "IdentifierSet":
        payload = payload or {}
        exid = tuple(payload.get("exid") or ())
        exid_types = tuple(payload.get("exid_types") or ())
        if len(exid_types) < len(exid):
            exid_types = (*exid_types, *("" for _ in range(len(exid) - len(exid_types))))
        return cls(
            gramps_id=payload.get("gramps_id"),
            refn=tuple(payload.get("refn") or ()),
            rin=tuple(payload.get("rin") or ()),
            uid=tuple(payload.get("uid") or ()),
            afn=tuple(payload.get("afn") or ()),
            rfn=tuple(payload.get("rfn") or ()),
            exid=exid,
            exid_types=exid_types[: len(exid)],
        )


@dataclass(slots=True)
class CanonicalRecord:
    """One Gramps object in a source-independent shape."""

    key: str
    object_type: str
    xref: str | None = None
    handle: str | None = None
    gramps_id: str | None = None
    private: bool = False
    identifiers: IdentifierSet = field(default_factory=IdentifierSet)
    data: dict[str, Any] = field(default_factory=dict)
    refs: dict[str, list[str]] = field(default_factory=dict)
    # Metadata for object-reference entries, keyed by field then target key.
    # This keeps roles/call numbers attached to the right target even when a
    # diff reorders or unions reference lists.
    ref_meta: dict[str, dict[str, dict[str, Any]]] = field(
        default_factory=dict, kw_only=True
    )
    facts: dict[str, Any] = field(default_factory=dict)
    change: int | None = None
    warnings: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.ref_meta:
            _refresh_ref_meta(self)

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "object_type": self.object_type,
            "xref": self.xref,
            "handle": self.handle,
            "gramps_id": self.gramps_id,
            "private": self.private,
            "identifiers": self.identifiers.to_dict(),
            "data": self.data,
            "refs": self.refs,
            "ref_meta": self.ref_meta,
            "facts": self.facts,
            "change": self.change,
            "warnings": list(self.warnings),
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "CanonicalRecord":
        return cls(
            key=str(payload["key"]),
            object_type=str(payload["object_type"]),
            xref=payload.get("xref"),
            handle=payload.get("handle"),
            gramps_id=payload.get("gramps_id"),
            private=bool(payload.get("private", False)),
            identifiers=IdentifierSet.from_dict(payload.get("identifiers")),
            data=dict(payload.get("data") or {}),
            refs={
                str(key): [str(item) for item in value]
                for key, value in (payload.get("refs") or {}).items()
            },
            ref_meta={
                str(field_name): {
                    str(target): dict(metadata)
                    for target, metadata in entries.items()
                }
                for field_name, entries in (payload.get("ref_meta") or {}).items()
            },
            facts=dict(payload.get("facts") or {}),
            change=payload.get("change"),
            warnings=list(payload.get("warnings") or ()),
        )


@dataclass(slots=True)
class TreeSnapshot:
    """A collection of canonical records keyed by stable keys."""

    records: dict[str, CanonicalRecord] = field(default_factory=dict)
    source_kind: str = "gedcom"
    source_label: str = ""
    issues: list[Issue] = field(default_factory=list)
    concurrent_changes: bool = False
    latest_transaction_id: int | None = None

    def by_type(self, object_type: str) -> list[CanonicalRecord]:
        return [
            record
            for record in self.records.values()
            if record.object_type == object_type
        ]

    def get(self, key: str | None) -> CanonicalRecord | None:
        return self.records.get(key) if key else None

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_kind": self.source_kind,
            "source_label": self.source_label,
            "issues": [issue.to_dict() for issue in self.issues],
            "concurrent_changes": self.concurrent_changes,
            "latest_transaction_id": self.latest_transaction_id,
            "records": {
                key: record.to_dict() for key, record in self.records.items()
            },
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "TreeSnapshot":
        return cls(
            records={
                str(key): CanonicalRecord.from_dict(value)
                for key, value in (payload.get("records") or {}).items()
            },
            source_kind=str(payload.get("source_kind") or "gedcom"),
            source_label=str(payload.get("source_label") or ""),
            issues=[
                Issue(**issue) for issue in (payload.get("issues") or ())
            ],
            concurrent_changes=bool(payload.get("concurrent_changes", False)),
            latest_transaction_id=payload.get("latest_transaction_id"),
        )


@dataclass(slots=True)
class GedcomMapOptions:
    """Options controlling GEDCOM-to-canonical mapping."""

    media_files: bool = False
    max_attribute_value: int = 500
    default_note_type: str = "General"
    max_issues: int = 1_000


# ---------------------------------------------------------------------------
# Small canonicalization helpers


def type_string(value: Any) -> str:
    if isinstance(value, dict):
        return str(value.get("string") or value.get("value") or "")
    return str(value or "")


def _type_object(class_name: str, value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        result = deepcopy(value)
        result.setdefault("_class", class_name)
        if "string" not in result and "value" in result:
            result["string"] = str(result["value"])
        return result
    return {"_class": class_name, "string": str(value or "")}


def canonical_date(value: Any) -> dict[str, Any] | None:
    """Normalize a GEDCOM/Gramps date into a Gramps Date dictionary."""

    if value is None or value == "":
        return None
    if isinstance(value, dict):
        result = deepcopy(value)
        result["_class"] = "Date"
        return result
    if hasattr(value, "as_gramps"):
        return value.as_gramps()
    return parse_date(str(value)).as_gramps()


def canonical_name(value: Any) -> dict[str, Any]:
    """Normalize a name string or Name dictionary."""

    if isinstance(value, dict):
        result = deepcopy(value)
        result.setdefault("_class", "Name")
        surnames = []
        for item in result.get("surname_list") or []:
            if isinstance(item, str):
                surnames.append({"_class": "Surname", "surname": item})
            elif isinstance(item, dict):
                entry = deepcopy(item)
                entry.setdefault("_class", "Surname")
                surnames.append(entry)
        if surnames or "surname_list" in result:
            result["surname_list"] = surnames
        return result
    parsed = parse_name_value(str(value or ""))
    name = GedcomNameLike(parsed).as_gramps()
    return name


class GedcomNameLike:
    """Adapter so ``canonical_name`` can reuse the GEDCOM name shape."""

    def __init__(self, parsed: dict[str, str]):
        self.parsed = parsed

    def as_gramps(self) -> dict[str, Any]:
        surname: dict[str, Any] = {
            "_class": "Surname",
            "surname": self.parsed.get("surname", ""),
        }
        if self.parsed.get("surname_prefix"):
            surname["prefix"] = self.parsed["surname_prefix"]
        result: dict[str, Any] = {
            "_class": "Name",
            "first_name": self.parsed.get("given", ""),
            "surname_list": [surname]
            if self.parsed.get("surname") or self.parsed.get("surname_prefix")
            else [],
        }
        if self.parsed.get("suffix"):
            result["suffix"] = self.parsed["suffix"]
        if self.parsed.get("prefix"):
            result["title"] = self.parsed["prefix"]
        if self.parsed.get("nickname"):
            result["nick"] = self.parsed["nickname"]
        if self.parsed.get("name_type"):
            result["type"] = self.parsed["name_type"]
        return result


def canonical_place(value: Any) -> dict[str, Any]:
    """Normalize a place name into canonical place data."""

    if isinstance(value, dict):
        if value.get("_class") == "PlaceName" or (
            "value" in value and "name" not in value
        ):
            place_name = deepcopy(value)
            place_name.setdefault("_class", "PlaceName")
            return {"name": place_name, "title": type_string(place_name)}
        result = deepcopy(value)
        name = result.get("name")
        if isinstance(name, str):
            result["name"] = {"_class": "PlaceName", "value": name}
        elif isinstance(name, dict):
            name.setdefault("_class", "PlaceName")
        result.setdefault("title", type_string(result.get("name")))
        return result
    return {
        "name": {"_class": "PlaceName", "value": str(value or "")},
        "title": str(value or ""),
    }


def _bounded(value: str, limit: int) -> str:
    text = value or ""
    return text if len(text) <= limit else text[:limit] + "..."


def _truthy(value: str) -> bool:
    return (value or "").strip().upper() in {"Y", "YES", "TRUE", "1"}


_TIME_RE = re.compile(
    r"^(\d{1,2}):(\d{2})(?::(\d{2})(?:\.\d+)?)?\s*(Z|[+-]\d{2}:?\d{2})?$",
    re.IGNORECASE,
)


def _parse_time_of_day(value: str) -> tuple[int, int, int, timezone] | None:
    """Parse a GEDCOM ``TIME`` value into ``(hour, minute, second, tz)``."""

    match = _TIME_RE.fullmatch((value or "").strip())
    if match is None:
        return None
    hour = int(match.group(1))
    minute = int(match.group(2))
    second = int(match.group(3) or 0)
    if hour > 23 or minute > 59 or second > 59:
        return None
    zone = match.group(4)
    if not zone or zone.upper() == "Z":
        return hour, minute, second, timezone.utc
    sign = 1 if zone[0] == "+" else -1
    digits = zone[1:].replace(":", "")
    offset_hour = int(digits[:2])
    offset_minute = int(digits[2:])
    if offset_hour > 23 or offset_minute > 59:
        return None
    from datetime import timedelta

    tz = timezone(sign * timedelta(hours=offset_hour, minutes=offset_minute))
    return hour, minute, second, tz


def _timestamp_from_structure(node: GedcomNode) -> int | None:
    """Return an epoch timestamp for a ``CHAN``/``CREA`` structure.

    Only exact, complete Gregorian-style dates are converted.  Partial or
    modified dates return ``None`` so the caller can preserve the original
    structure instead of inventing a timestamp.
    """

    date_node = child(node, "DATE")
    if date_node is None:
        return None
    parsed = parse_date(date_node.value)
    if (
        not parsed.valid
        or parsed.year is None
        or parsed.month is None
        or parsed.day is None
        or parsed.modifier not in {"none", ""}
        or parsed.calendar != "gregorian"
        or parsed.bc
    ):
        return None
    time_value: tuple[int, int, int, timezone] = (0, 0, 0, timezone.utc)
    time_node = child(date_node, "TIME")
    if time_node is not None and time_node.value.strip():
        parsed_time = _parse_time_of_day(time_node.value)
        if parsed_time is None:
            return None
        time_value = parsed_time
    hour, minute, second, tz = time_value
    try:
        moment = datetime(
            parsed.year,
            parsed.month,
            parsed.day,
            hour,
            minute,
            second,
            tzinfo=tz,
        )
    except ValueError:
        return None
    return int(moment.timestamp())


def _norm_key(value: str) -> str:
    return " ".join(
        unicodedata.normalize("NFKC", value or "").casefold().split()
    )


def _record_key(object_type: str, xref: str) -> str:
    return f"{object_type}:{xref}"


def _merge_identifiers(target: IdentifierSet, source: IdentifierSet) -> None:
    """Union ``source`` identifiers into ``target`` without duplicates."""

    if target.gramps_id is None and source.gramps_id:
        target.gramps_id = source.gramps_id
    for kind in ("refn", "rin", "uid", "afn", "rfn"):
        current = getattr(target, kind)
        for value in getattr(source, kind):
            if value not in current:
                current = (*current, value)
                setattr(target, kind, current)
    for index, value in enumerate(source.exid):
        type_ = (
            source.exid_types[index]
            if index < len(source.exid_types)
            else ""
        )
        target.add_exid(value, type_)


# ---------------------------------------------------------------------------
# GEDCOM mapping


_PERSON_EVENT_TAGS = {
    "BIRT": "Birth",
    "CHR": "Christening",
    "DEAT": "Death",
    "BURI": "Burial",
    "CREM": "Cremation",
    "ADOP": "Adoption",
    "BAPM": "Baptism",
    "BARM": "Bar Mitzvah",
    "BASM": "Bas Mitzvah",
    "BLES": "Blessing",
    "CHRA": "Adult Christening",
    "CONF": "Confirmation",
    "FCOM": "First Communion",
    "ORDN": "Ordination",
    "NATU": "Naturalization",
    "EMIG": "Emigration",
    "IMMI": "Immigration",
    "CENS": "Census",
    "PROB": "Probate",
    "WILL": "Will",
    "GRAD": "Graduation",
    "RETI": "Retirement",
    "RESI": "Residence",
    "EVEN": "Event",
    "OCCU": "Occupation",
    "RELI": "Religion",
    "EDUC": "Education",
    "NATI": "Nationality",
    "CAST": "Caste",
    "PROP": "Property",
    "TITL": "Title",
    "DSCR": "Physical Description",
    "FACT": "Fact",
}
_PERSON_ATTRIBUTE_TAGS = {
    "SSN": "SSN",
    "IDNO": "ID Number",
    "NCHI": "Number of Children",
    "NMR": "Number of Marriages",
}
_FAMILY_EVENT_TAGS = {
    "MARR": "Marriage",
    "DIV": "Divorce",
    "ANUL": "Annulment",
    "ENGA": "Engagement",
    "MARB": "Marriage Banns",
    "MARC": "Marriage Contract",
    "MARL": "Marriage License",
    "MARS": "Marriage Settlement",
    "DIVF": "Divorce Filed",
    "CENS": "Census",
    "RESI": "Residence",
    "EVEN": "Event",
    "FACT": "Fact",
}
_LDS_TYPES = {"BAPL": 1, "ENDL": 2, "SLGC": 3, "SLGS": 4}
_GEDCOM_NAME_TYPES = {
    "birth": "Birth Name",
    "aka": "Also Known As",
    "married": "Married Name",
    "maiden": "Birth Name",
    "immigrant": "Also Known As",
}
# GEDCOM 7 enumset-MEDI tokens -> Gramps SourceMediaType names.
_SOURCE_MEDIA_TYPES = {
    "AUDIO": "Audio",
    "BOOK": "Book",
    "CARD": "Card",
    "ELECTRONIC": "Electronic",
    "FICHE": "Fiche",
    "FILM": "Film",
    "MAGAZINE": "Magazine",
    "MANUSCRIPT": "Manuscript",
    "MAP": "Map",
    "NEWSPAPER": "Newspaper",
    "PHOTO": "Photo",
    "TOMBSTONE": "Tombstone",
    "VIDEO": "Video",
}
# Record metadata that carries no genealogical content (CHAN is the
# last-change timestamp written by exporters such as Gramps).
_IGNORED_RECORD_TAGS = {"CHAN"}
_HANDLED_PERSON_TAGS = (
    set(_PERSON_EVENT_TAGS)
    | set(_PERSON_ATTRIBUTE_TAGS)
    | set(_LDS_TYPES)
    | {
        "NAME",
        "SEX",
        "FAMC",
        "FAMS",
        "NOTE",
        "SOUR",
        "OBJE",
        "ADDR",
        "PHON",
        "EMAIL",
        "WWW",
        "RESN",
        "_PRIV",
        "REFN",
        "RIN",
        "_UID",
        "AFN",
        "RFN",
        "ASSO",
        "ALIA",
        "ANCI",
        "DESI",
        "SUBM",
    }
)
_HANDLED_FAMILY_TAGS = set(_FAMILY_EVENT_TAGS) | {
    "HUSB",
    "WIFE",
    "CHIL",
    "NOTE",
    "SOUR",
    "OBJE",
    "RESN",
    "_PRIV",
    "REFN",
    "RIN",
    "_UID",
    "SUBM",
    "NCHI",
    "CHAN",
    "CREA",
}
_HANDLED_SOURCE_TAGS = {
    "TITL",
    "AUTH",
    "PUBL",
    "ABBR",
    "REPO",
    "NOTE",
    "OBJE",
    "RESN",
    "_PRIV",
    "REFN",
    "RIN",
    "_UID",
}
_EVENT_ATTRIBUTE_TAGS = {
    "ADDR": "Address",
    "PHON": "Phone",
    "EMAIL": "E-mail",
    "WWW": "Web",
    "RELI": "Religion",
    "TEMP": "Temple",
    "STAT": "Status",
}
_HANDLED_EVENT_TAGS = {
    "DATE",
    "SDATE",
    "PLAC",
    "TYPE",
    "NOTE",
    "SNOTE",
    "SOUR",
    "OBJE",
    "RESN",
    "_PRIV",
    "AGE",
    "AGNC",
    "CAUS",
    "CHAN",
    "CREA",
    "REFN",
    "RIN",
    "_UID",
    "UID",
    "AFN",
    "RFN",
    "EXID",
}


class _GedcomMapper:
    def __init__(
        self,
        document: GedcomDocument,
        options: GedcomMapOptions,
    ) -> None:
        self.document = document
        self.options = options
        self.records: dict[str, CanonicalRecord] = {}
        self.issues: list[Issue] = []
        self.place_keys: dict[tuple[str, str, str], str] = {}
        self.counters: Counter[str] = Counter()
        self.keys_by_xref: dict[str, str] = {}

    # -- helpers ---------------------------------------------------------

    def warn(self, message: str, node: GedcomNode | None = None, key: str | None = None) -> None:
        if len(self.issues) >= self.options.max_issues:
            return
        self.issues.append(
            Issue(
                message=message,
                key=key,
                tag=node.tag if node is not None else None,
                line=node.line_number if node is not None else None,
            )
        )

    def next_key(self, prefix: str) -> str:
        self.counters[prefix] += 1
        return f"{prefix}:{self.counters[prefix]}"

    def add(self, record: CanonicalRecord) -> CanonicalRecord:
        if record.key in self.records:
            record.key = self.next_key(record.object_type)
        self.records[record.key] = record
        return record

    def register_top_level(self) -> None:
        mapping = {
            "INDI": "person",
            "FAM": "family",
            "SOUR": "source",
            "NOTE": "note",
            "SNOTE": "note",
            "OBJE": "media",
            "REPO": "repository",
        }
        for record in self.document.records:
            if record.xref and record.tag in mapping:
                self.keys_by_xref[record.xref] = _record_key(
                    mapping[record.tag], record.xref
                )

    def target_key(
        self, value: str, expected_type: str | None = None
    ) -> str | None:
        target = pointer(value)
        if target is None:
            return None
        key = self.keys_by_xref.get(target)
        if key is None:
            return None
        if expected_type is not None and not key.startswith(expected_type + ":"):
            return None
        return key

    def resolve_pointer(
        self,
        node: GedcomNode,
        expected_type: str,
        parent_key: str,
    ) -> str | None:
        """Resolve a pointer and validate its target record type."""

        target = node.pointer()
        if target is None or is_void_pointer(node.value):
            return None
        key = self.keys_by_xref.get(target)
        if key is None:
            self.warn(f"Undefined {node.tag} pointer {node.value}", node, parent_key)
            return None
        actual_type = key.split(":", 1)[0]
        if actual_type != expected_type:
            self.warn(
                f"{node.tag} pointer {node.value} refers to {actual_type}, "
                f"expected {expected_type}",
                node,
                parent_key,
            )
            return None
        return key

    def _private(self, node: GedcomNode) -> bool:
        priv = child(node, "_PRIV")
        if priv is not None and _truthy(priv.value):
            return True
        resn = child(node, "RESN")
        if resn is not None and resn.value.strip() and resn.value.strip().lower() != "none":
            return True
        return False

    def _apply_record_timestamps(
        self, record: CanonicalRecord, node: GedcomNode, key: str
    ) -> None:
        """Map GEDCOM 7 ``CHAN``/``CREA`` metadata to canonical timestamps.

        ``CHAN`` is the last-change time and maps to ``record.change``.
        ``CREA`` is the creation time and is retained in ``facts['created']``
        because Gramps has no separate creation-time field.  Structures that
        cannot be converted exactly are preserved with a warning.
        """

        for tag, target in (("CHAN", "change"), ("CREA", "created")):
            item = child(node, tag)
            if item is None:
                continue
            timestamp = _timestamp_from_structure(item)
            if timestamp is None:
                record.data.setdefault("attribute_list", []).append(
                    self._attribute(
                        tag,
                        self._structure_text(item),
                        private=self._private(item),
                    )
                )
                self.warn(
                    f"{tag} is not an exact date/time; preserved as "
                    f"GEDCOM:{tag}",
                    item,
                    key,
                )
                continue
            if target == "change":
                record.change = timestamp
            else:
                record.facts["created"] = timestamp
                # Gramps has no creation-time field; keep a visible,
                # applyable attribute as well as the canonical metadata.
                date_node = child(item, "DATE")
                value = date_node.value.strip() if date_node is not None else ""
                time_node = (
                    child(date_node, "TIME") if date_node is not None else None
                )
                if time_node is not None and time_node.value.strip():
                    value = f"{value} {time_node.value.strip()}".strip()
                if value:
                    record.data.setdefault("attribute_list", []).append(
                        {
                            "_class": "Attribute",
                            "type": "Creation Date",
                            "value": _bounded(
                                value, self.options.max_attribute_value
                            ),
                        }
                    )
            # DATE/TIME are consumed above; any other children (for
            # example CHAN.NOTE) must remain visible rather than being
            # silently dropped.
            self._preserve_children(
                record, item, {"DATE"}, key, f"{tag} metadata"
            )

    def _identifiers_from_node(self, node: GedcomNode) -> IdentifierSet:
        identifiers = IdentifierSet()
        for tag, kind in (
            ("REFN", "refn"),
            ("RIN", "rin"),
            ("_UID", "uid"),
            ("UID", "uid"),
            ("AFN", "afn"),
            ("RFN", "rfn"),
        ):
            for item in children(node, tag):
                identifiers.add(kind, item.value)
        for item in children(node, "EXID"):
            type_node = child(item, "TYPE")
            identifiers.add_exid(
                item.value,
                type_node.value if type_node is not None else "",
            )
        return identifiers

    def _attribute(self, tag: str, value: str, *, private: bool = False) -> dict[str, Any]:
        return {
            "_class": "Attribute",
            "type": f"GEDCOM:{tag}",
            "value": _bounded(value, self.options.max_attribute_value),
            "private": private,
        }

    def _structure_text(self, node: GedcomNode) -> str:
        """Serialize an unsupported structure so no child data is lost."""

        parts: list[str] = []
        if node.raw_value.strip():
            parts.append(node.raw_value.strip())
        for child_node in node.children:
            child_text = self._structure_text(child_node)
            parts.append(
                f"{child_node.tag}={child_text}" if child_text else child_node.tag
            )
        return "; ".join(parts)

    def _preserve_child_translations(
        self,
        record: CanonicalRecord,
        node: GedcomNode,
        key: str,
        label: str,
    ) -> None:
        for sub in node.children:
            record.data.setdefault("attribute_list", []).append(
                self._attribute(
                    sub.tag,
                    self._structure_text(sub),
                    private=self._private(sub),
                )
            )
            if sub.tag in {"TRAN", "LANG", "MIME"}:
                self.warn(
                    f"{label} {sub.tag} preserved as GEDCOM:{sub.tag}",
                    sub,
                    key,
                )
            else:
                self.warn(
                    f"Preserved unhandled {label} child {sub.tag}",
                    sub,
                    key,
                )

    def _preserve_unknown(
        self,
        record: CanonicalRecord,
        node: GedcomNode,
        key: str,
        label: str,
    ) -> None:
        record.data.setdefault("attribute_list", []).append(
            self._attribute(
                node.tag,
                self._structure_text(node),
                private=self._private(node),
            )
        )
        self.warn(f"Preserved unknown {label} tag {node.tag}", node, key)

    def _preserve_children(
        self,
        record: CanonicalRecord,
        node: GedcomNode,
        handled: set[str],
        key: str,
        label: str,
    ) -> None:
        """Preserve child structures that the mapper does not consume."""

        for child_node in node.children:
            if child_node.tag in handled:
                continue
            record.data.setdefault("attribute_list", []).append(
                self._attribute(
                    child_node.tag,
                    self._structure_text(child_node),
                    private=self._private(child_node),
                )
            )
            self.warn(
                f"Preserved unhandled {label} child {child_node.tag}",
                child_node,
                key,
            )

    def _date_from_node(
        self, date_node: GedcomNode, parent_key: str
    ) -> dict[str, Any] | None:
        """Map a DATE node including GEDCOM 7 PHRASE and TIME children."""

        phrase_node = child(date_node, "PHRASE")
        time_node = child(date_node, "TIME")
        value = date_node.value
        result: dict[str, Any] | None
        if phrase_node is not None:
            phrase = phrase_node.value
            parsed = parse_date(value) if value.strip() else None
            if parsed is not None and parsed.valid:
                parsed.text = phrase
                result = parsed.as_gramps()
            else:
                result = parse_date("").as_gramps()
                result["text"] = phrase if phrase else value
        elif value.strip():
            result = canonical_date(value)
        else:
            result = None
        if time_node is not None and time_node.value.strip():
            self.warn(
                "DATE.TIME preserved in the date text",
                time_node,
                parent_key,
            )
            if result is None:
                result = parse_date("").as_gramps()
            existing = str(result.get("text") or "").strip()
            result["text"] = (
                f"{existing} {time_node.value.strip()}".strip()
                if existing
                else time_node.value.strip()
            )
        return result

    # -- referenced records ---------------------------------------------

    def note_refs(self, node: GedcomNode, parent_key: str) -> list[str]:
        result: list[str] = []
        note_nodes = [*children(node, "NOTE"), *children(node, "SNOTE")]
        for note_node in note_nodes:
            target = self.resolve_pointer(note_node, "note", parent_key)
            if target is not None:
                result.append(target)
                continue
            if note_node.pointer() is not None:
                # Undefined or @VOID@ pointer; do not create an empty note.
                continue
            key = self.next_key(f"note:{parent_key}")
            note_record = CanonicalRecord(
                key=key,
                object_type="note",
                data={
                    "text": {
                        "_class": "StyledText",
                        "string": note_node.value,
                        "tags": [],
                    },
                    "type": {
                        "_class": "NoteType",
                        "string": self.options.default_note_type,
                    },
                    "format": 0,
                    "private": self._private(note_node),
                    "attribute_list": [],
                },
                private=self._private(note_node),
            )
            self._preserve_children(
                note_record,
                note_node,
                {
                    "RESN",
                    "_PRIV",
                    "REFN",
                    "RIN",
                    "_UID",
                    "UID",
                    "EXID",
                    *_IGNORED_RECORD_TAGS,
                },
                key,
                "note",
            )
            self.add(note_record)
            result.append(key)
        return result

    def media_from_obje(
        self, obje: GedcomNode, parent_key: str
    ) -> str | None:
        target = self.resolve_pointer(obje, "media", parent_key)
        if target is not None:
            return target
        if obje.pointer() is not None:
            # Undefined or @VOID@ pointer: never materialize it as inline
            # media text.
            return None
        file_node = child(obje, "FILE")
        blob_node = child(obje, "BLOB")
        if file_node is None and blob_node is None:
            self.warn("OBJE has no FILE; skipped", obje, parent_key)
            return None
        if file_node is not None:
            # Preserve the path exactly as written; do not strip or resolve.
            path = file_node.value
            form_node = child(file_node, "FORM") or child(obje, "FORM")
            title_node = child(file_node, "TITL") or child(obje, "TITL")
            mime_node = child(file_node, "MIME") or child(obje, "MIME")
            crop_nodes = [*children(file_node, "CROP"), *children(obje, "CROP")]
            tran_nodes = [*children(file_node, "TRAN"), *children(obje, "TRAN")]
        else:
            path = ""
            form_node = child(obje, "FORM")
            title_node = child(obje, "TITL")
            mime_node = child(obje, "MIME")
            crop_nodes = children(obje, "CROP")
            tran_nodes = children(obje, "TRAN")
        form = form_node.value if form_node is not None else ""
        mime = mime_for_media(path, form)
        if not mime and mime_node is not None:
            mime = mime_node.value.strip()
        path_info = classify_media_path(path)
        key = self.next_key(f"media:{parent_key}")
        if path_info.suspicious:
            self.warn(
                "Media path contains control characters or traversal: "
                f"{path_info.raw!r}",
                obje,
                key,
            )
        private = self._private(obje)
        attributes: list[dict[str, Any]] = []
        if blob_node is not None:
            self.warn(
                "BLOB media content is not imported; metadata only.",
                blob_node,
                key,
            )
        for crop_node in crop_nodes:
            attributes.append(
                self._attribute(
                    "CROP",
                    self._structure_text(crop_node),
                    private=self._private(crop_node),
                )
            )
            self.warn(
                "CROP units are not assumed; preserved as GEDCOM:CROP",
                crop_node,
                key,
            )
        for tran_node in tran_nodes:
            attributes.append(
                self._attribute(
                    "TRAN",
                    self._structure_text(tran_node),
                    private=self._private(tran_node),
                )
            )
            self.warn(
                "Media translation preserved as GEDCOM:TRAN",
                tran_node,
                key,
            )
        record_warnings = []
        if not self.options.media_files:
            record_warnings.append(
                "Media file contents are not imported; metadata only."
            )
        if blob_node is not None:
            record_warnings.append(
                "BLOB media content is not imported; metadata only."
            )
        note_refs = self.note_refs(obje, key)
        citation_refs = self.citation_refs(obje, key)
        if file_node is not None:
            note_refs.extend(self.note_refs(file_node, key))
            citation_refs.extend(self.citation_refs(file_node, key))
        record = CanonicalRecord(
            key=key,
            object_type="media",
            private=private,
            data={
                "desc": title_node.value.strip()
                if title_node is not None
                else "",
                "path": path,
                "mime": mime,
                "checksum": "",
                "private": private,
                "attribute_list": attributes,
                "note_list": [],
                "citation_list": [],
                "tag_list": [],
            },
            refs={
                "note_list": note_refs,
                "citation_list": citation_refs,
            },
            warnings=record_warnings,
        )
        self._preserve_children(
            record,
            obje,
            {
                "FILE",
                "FORM",
                "TITL",
                "MIME",
                "CROP",
                "TRAN",
                "BLOB",
                "NOTE",
                "SNOTE",
                "SOUR",
                "RESN",
                "_PRIV",
                "REFN",
                "RIN",
                "_UID",
                "UID",
                "EXID",
                "CREA",
                *_IGNORED_RECORD_TAGS,
            },
            key,
            "media",
        )
        if file_node is not None:
            self._preserve_children(
                record,
                file_node,
                {"FORM", "TITL", "MIME", "CROP", "TRAN", "NOTE", "SNOTE", "SOUR"},
                key,
                "media FILE",
            )
        self._apply_record_timestamps(record, obje, key)
        self.add(record)
        return key

    def media_refs(self, node: GedcomNode, parent_key: str) -> list[str]:
        result: list[str] = []
        seen_pointers: set[str] = set()
        for obje in children(node, "OBJE"):
            pointer_target = obje.pointer()
            if pointer_target is not None:
                if pointer_target in seen_pointers:
                    continue
                seen_pointers.add(pointer_target)
            key = self.media_from_obje(obje, parent_key)
            if key is not None:
                result.append(key)
        return result

    def citation_refs(self, node: GedcomNode, parent_key: str) -> list[str]:
        result: list[str] = []
        for sour in children(node, "SOUR"):
            source_key = self.resolve_pointer(sour, "source", parent_key)
            if source_key is None and sour.pointer() is not None:
                continue
            if source_key is None and sour.pointer() is None:
                # Inline source: materialize a source record.
                source_key = self.next_key(f"source:{parent_key}")
                title = child(sour, "TITL")
                author = child(sour, "AUTH")
                publ = child(sour, "PUBL")
                abbr = child(sour, "ABBR")
                source_record = CanonicalRecord(
                    key=source_key,
                    object_type="source",
                    data={
                        "title": title.value.strip() if title else "",
                        "author": author.value.strip() if author else "",
                        "pubinfo": publ.value.strip() if publ else "",
                        "abbrev": abbr.value.strip() if abbr else "",
                        "private": self._private(sour),
                        "reporef_list": [],
                        "note_list": [],
                        "media_list": [],
                        "attribute_list": [],
                        "tag_list": [],
                    },
                    refs={
                        "note_list": self.note_refs(sour, source_key),
                        "media_list": self.media_refs(sour, source_key),
                    },
                )
                self._preserve_children(
                    source_record,
                    sour,
                    {
                        "TITL",
                        "AUTH",
                        "PUBL",
                        "ABBR",
                        "PAGE",
                        "QUAY",
                        "DATA",
                        "NOTE",
                        "SNOTE",
                        "OBJE",
                        "RESN",
                        "_PRIV",
                        "REFN",
                        "RIN",
                        "_UID",
                        "UID",
                        "EXID",
                        *_IGNORED_RECORD_TAGS,
                    },
                    source_key,
                    "source",
                )
                if title is not None:
                    self._preserve_child_translations(
                        source_record, title, source_key, "Source title"
                    )
                if author is not None:
                    self._preserve_child_translations(
                        source_record, author, source_key, "Source author"
                    )
                if publ is not None:
                    self._preserve_child_translations(
                        source_record, publ, source_key, "Source publication"
                    )
                if abbr is not None:
                    self._preserve_child_translations(
                        source_record, abbr, source_key, "Source abbreviation"
                    )
                self.add(source_record)
            if source_key is None:
                continue
            page = child(sour, "PAGE")
            quay = child(sour, "QUAY")
            confidence = 2
            if quay is not None:
                try:
                    confidence = max(0, min(4, int(quay.value.strip())))
                except ValueError:
                    self.warn(f"Invalid QUAY value {quay.value!r}", quay, parent_key)
            date_node = child(sour, "DATE")
            data_node = child(sour, "DATA")
            if date_node is None and data_node is not None:
                date_node = child(data_node, "DATE")
            citation_key = self.next_key(f"citation:{parent_key}")
            private = self._private(sour)
            citation = CanonicalRecord(
                key=citation_key,
                object_type="citation",
                private=private,
                data={
                    "page": page.value.strip() if page else "",
                    "confidence": confidence,
                    "date": self._date_from_node(date_node, citation_key)
                    if date_node
                    else None,
                    "private": private,
                    "note_list": [],
                    "media_list": [],
                    "attribute_list": [],
                    "tag_list": [],
                },
                refs={
                    "source_handle": [source_key],
                    "note_list": self.note_refs(sour, citation_key),
                    "media_list": self.media_refs(sour, citation_key),
                },
            )
            self._preserve_children(
                citation,
                sour,
                {
                    "PAGE",
                    "QUAY",
                    "DATE",
                    "DATA",
                    "TITL",
                    "AUTH",
                    "PUBL",
                    "ABBR",
                    "REPO",
                    "NOTE",
                    "SNOTE",
                    "OBJE",
                    "RESN",
                    "_PRIV",
                },
                citation_key,
                "citation",
            )
            if date_node is not None:
                self._preserve_children(
                    citation,
                    date_node,
                    {"PHRASE", "TIME"},
                    citation_key,
                    "citation DATE",
                )
            if data_node is not None:
                citation.refs["note_list"].extend(
                    self.note_refs(data_node, citation_key)
                )
                citation.refs["media_list"].extend(
                    self.media_refs(data_node, citation_key)
                )
                self._preserve_children(
                    citation,
                    data_node,
                    {"DATE", "NOTE", "SNOTE", "OBJE"},
                    citation_key,
                    "citation DATA",
                )
            self.add(citation)
            result.append(citation_key)
        return result

    def place_ref(self, plac: GedcomNode, parent_key: str) -> str:
        parsed: GedcomPlace = parse_place_node(plac)
        dedupe = (
            _norm_key(parsed.name),
            parsed.lat or "",
            parsed.long or "",
        )
        existing = self.place_keys.get(dedupe)
        if existing is not None:
            key = existing
        else:
            digest = hashlib.sha256(
                "|".join(dedupe).encode("utf-8")
            ).hexdigest()[:12]
            key = f"place:{digest}"
            suffix = 1
            while key in self.records:
                suffix += 1
                key = f"place:{digest}-{suffix}"
        private = self._private(plac)
        attributes: list[dict[str, Any]] = []
        alt_names: list[dict[str, Any]] = []
        for item in plac.children:
            if item.tag in {
                "FORM",
                "MAP",
                "NOTE",
                "SNOTE",
                "SOUR",
                "_PRIV",
                "RESN",
                "REFN",
                "RIN",
                "_UID",
                "UID",
                "AFN",
                "RFN",
                "EXID",
            }:
                if item.tag in {"FORM", "MAP"}:
                    for sub in item.children:
                        if item.tag == "MAP" and sub.tag in {"LATI", "LONG"}:
                            continue
                        attributes.append(
                            self._attribute(
                                sub.tag,
                                self._structure_text(sub),
                                private=self._private(sub),
                            )
                        )
                        self.warn(
                            f"Preserved unhandled place {item.tag} child {sub.tag}",
                            sub,
                            key,
                        )
                continue
            if item.tag == "TRAN":
                has_value = bool(item.value.strip())
                if has_value:
                    alt_name: dict[str, Any] = {
                        "_class": "PlaceName",
                        "value": item.value.strip(),
                    }
                    lang_node = child(item, "LANG")
                    if lang_node is not None and lang_node.value.strip():
                        alt_name["lang"] = lang_node.value.strip()
                    alt_names.append(alt_name)
                for sub in item.children:
                    if has_value and sub.tag == "LANG":
                        # Language is first-class on PlaceName.
                        continue
                    attributes.append(
                        self._attribute(
                            sub.tag,
                            self._structure_text(sub),
                            private=self._private(sub),
                        )
                    )
                    self.warn(
                        f"Preserved unhandled place TRAN child {sub.tag}",
                        sub,
                        key,
                    )
                continue
            attributes.append(
                self._attribute(
                    item.tag,
                    self._structure_text(item),
                    private=self._private(item),
                )
            )
            self.warn(f"Preserved unknown place tag {item.tag}", item, key)
        identifiers = self._identifiers_from_node(plac)
        if existing is not None:
            place_record = self.records[existing]
            # Merge data that can differ between repeated PLAC references.
            known_alt = {
                (str(item.get("value") or ""), str(item.get("lang") or ""))
                for item in place_record.data.get("alt_names") or []
                if isinstance(item, dict)
            }
            for alt_name in alt_names:
                marker = (
                    str(alt_name.get("value") or ""),
                    str(alt_name.get("lang") or ""),
                )
                if marker not in known_alt:
                    place_record.data.setdefault("alt_names", []).append(
                        alt_name
                    )
                    known_alt.add(marker)
            known_attributes = {
                (
                    type_string(attribute.get("type")),
                    str(attribute.get("value") or ""),
                    bool(attribute.get("private", False)),
                )
                for attribute in place_record.data.get("attribute_list") or []
                if isinstance(attribute, dict)
            }
            for attribute in attributes:
                attribute_marker = (
                    type_string(attribute.get("type")),
                    str(attribute.get("value") or ""),
                    bool(attribute.get("private", False)),
                )
                if attribute_marker not in known_attributes:
                    place_record.data.setdefault("attribute_list", []).append(
                        attribute
                    )
                    known_attributes.add(attribute_marker)
            _merge_identifiers(place_record.identifiers, identifiers)
            if private and not place_record.private:
                place_record.private = True
                place_record.data["private"] = True
            return existing
        place_record = CanonicalRecord(
            key=key,
            object_type="place",
            private=private,
            identifiers=identifiers,
            data={
                "name": {"_class": "PlaceName", "value": parsed.name},
                "title": parsed.name,
                "place_type": {
                    "_class": "PlaceType",
                    "string": parsed.form or "Unknown",
                },
                "lat": parsed.lat or "",
                "long": parsed.long or "",
                "private": private,
                "alt_names": alt_names,
                "alt_loc": [],
                "urls": [],
                "media_list": [],
                "citation_list": [],
                "note_list": [],
                "tag_list": [],
                "attribute_list": attributes,
            },
            refs={
                "citation_list": self.citation_refs(plac, key),
                "note_list": self.note_refs(plac, key),
            },
        )
        self.add(place_record)
        self.place_keys[dedupe] = key
        return key

    def _event_type(self, node: GedcomNode, family: bool) -> str:
        mapping = _FAMILY_EVENT_TAGS if family else _PERSON_EVENT_TAGS
        if node.tag in {"EVEN", "FACT"}:
            type_node = child(node, "TYPE")
            if type_node is not None and type_node.value.strip():
                return type_node.value.strip()
        return mapping.get(node.tag, node.tag.title())

    def event_from_node(
        self, node: GedcomNode, parent_key: str, *, family: bool = False
    ) -> str:
        index = self.counters[f"event:{parent_key}"]
        self.counters[f"event:{parent_key}"] += 1
        key = f"event:{parent_key}:{node.tag.lower()}:{index}"
        event_type = self._event_type(node, family)
        date_node = child(node, "DATE")
        plac_node = child(node, "PLAC")
        type_node = child(node, "TYPE")
        description = node.value.strip()
        # EVEN/FACT use TYPE as the event type (see _event_type); copying it
        # into the description as well would diverge from Gramps' importer.
        if (
            not description
            and type_node is not None
            and node.tag not in {"EVEN", "FACT"}
        ):
            description = type_node.value.strip()
        private = self._private(node)
        event = CanonicalRecord(
            key=key,
            object_type="event",
            private=private,
            identifiers=self._identifiers_from_node(node),
            data={
                "type": {"_class": "EventType", "string": event_type},
                "date": self._date_from_node(date_node, key) if date_node else None,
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
                "note_list": self.note_refs(node, key),
                "citation_list": self.citation_refs(node, key),
                "media_list": self.media_refs(node, key),
            },
        )
        sdate_node = child(node, "SDATE")
        if sdate_node is not None:
            sort_date = self._date_from_node(sdate_node, key)
            if sort_date is not None:
                event.facts["sort_date"] = sort_date
                # ``facts`` is not serialized by build_gramps_payload, so
                # the applyable attribute must carry the full structure
                # (including PHRASE/TIME), not just the formal date.
                sort_value = self._structure_text(sdate_node)
                if sort_value:
                    event.data["attribute_list"].append(
                        {
                            "_class": "Attribute",
                            "type": "Sort Date",
                            "value": _bounded(
                                sort_value, self.options.max_attribute_value
                            ),
                        }
                    )
            self._preserve_children(
                event,
                sdate_node,
                {"PHRASE", "TIME"},
                key,
                "event SDATE",
            )
        self._apply_record_timestamps(event, node, key)
        if plac_node is not None:
            place_key = self.place_ref(plac_node, key)
            event.refs["place"] = [place_key]
            place_record = self.records.get(place_key)
            if place_record is not None:
                event.facts["place"] = place_record.data.get("title", "")
        for tag, label in (("AGE", "Age"), ("AGNC", "Agency"), ("CAUS", "Cause")):
            item = child(node, tag)
            if item is not None and item.value.strip():
                event.data["attribute_list"].append(
                    {
                        "_class": "Attribute",
                        "type": label,
                        "value": _bounded(
                            item.value.strip(), self.options.max_attribute_value
                        ),
                    }
                )
        for item in node.children:
            if item.tag in _HANDLED_EVENT_TAGS or item.tag in _IGNORED_RECORD_TAGS:
                continue
            if item.tag in _EVENT_ATTRIBUTE_TAGS:
                if item.tag == "ADDR":
                    value = self._address_text(item)
                    self._preserve_children(
                        event,
                        item,
                        {"ADR1", "ADR2", "CITY", "STAE", "CTRY", "POST", "PHON"},
                        key,
                        "event ADDR",
                    )
                else:
                    value = item.value.strip()
                if value:
                    event.data["attribute_list"].append(
                        {
                            "_class": "Attribute",
                            "type": _EVENT_ATTRIBUTE_TAGS[item.tag],
                            "value": _bounded(
                                value, self.options.max_attribute_value
                            ),
                        }
                    )
                continue
            event.data["attribute_list"].append(
                self._attribute(
                    item.tag,
                    self._structure_text(item),
                    private=self._private(item),
                )
            )
            self.warn(f"Preserved unknown event tag {item.tag}", item, key)
        if date_node is not None:
            self._preserve_children(
                event,
                date_node,
                {"PHRASE", "TIME"},
                key,
                "event DATE",
            )
        if type_node is not None:
            self._preserve_children(
                event,
                type_node,
                set(),
                key,
                "event TYPE",
            )
        self.add(event)
        return key

    def _name_from_node(self, node: GedcomNode) -> dict[str, Any]:
        parsed = parse_name_value(node.value)
        mapping = {
            "NPFX": "prefix",
            "GIVN": "given",
            "NICK": "nickname",
            "SPFX": "surname_prefix",
            "SURN": "surname",
            "NSFX": "suffix",
            "TYPE": "name_type",
        }
        for tag, field_name in mapping.items():
            item = child(node, tag)
            if item is not None:
                parsed[field_name] = item.value.strip()
        name_type = parsed.get("name_type")
        if isinstance(name_type, str):
            # GEDCOM 5.5.1 NAME TYPE vocabulary -> Gramps NameType strings.
            parsed["name_type"] = _GEDCOM_NAME_TYPES.get(
                name_type.strip().lower(), name_type.strip()
            )
        name = GedcomNameLike(parsed).as_gramps()
        if self._private(node):
            name["private"] = True
        return name

    def _address(self, node: GedcomNode) -> dict[str, Any]:
        mapping = {
            "ADR1": "street",
            "ADR2": "locality",
            "CITY": "city",
            "STAE": "state",
            "CTRY": "country",
            "POST": "postal",
            "PHON": "phone",
        }
        address: dict[str, Any] = {"_class": "Address"}
        for tag, field_name in mapping.items():
            item = child(node, tag)
            if item is not None:
                address[field_name] = item.value.strip()
        if "street" not in address and node.value.strip():
            address["street"] = node.value.strip()
        return address

    def _address_text(self, node: GedcomNode) -> str:
        address = self._address(node)
        parts = [
            str(address.get(field_name) or "")
            for field_name in (
                "street",
                "locality",
                "city",
                "state",
                "postal",
                "country",
                "phone",
            )
        ]
        return ", ".join(part for part in parts if part)

    def _urls(self, node: GedcomNode) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for tag, url_type in (("EMAIL", "E-mail"), ("WWW", "Web"), ("PHON", "Phone")):
            items = [node] if node.tag == tag else children(node, tag)
            for item in items:
                if item.value.strip():
                    result.append(
                        {
                            "_class": "Url",
                            "path": item.value.strip(),
                            "type": url_type,
                        }
                    )
        return result

    def _lds(
        self, node: GedcomNode, record: CanonicalRecord
    ) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        place_targets = record.refs.setdefault("lds_place_list", [])
        for tag, type_value in _LDS_TYPES.items():
            for item in children(node, tag):
                entry: dict[str, Any] = {
                    "_class": "LdsOrd",
                    "type": type_value,
                }
                date_node = child(item, "DATE")
                if date_node is not None:
                    entry["date"] = canonical_date(date_node.value)
                temple = child(item, "TEMP")
                if temple is not None:
                    entry["temple"] = temple.value.strip()
                plac = child(item, "PLAC")
                if plac is not None:
                    place_targets.append(self.place_ref(plac, record.key))
                else:
                    place_targets.append("")
                status = child(item, "STAT")
                if status is not None:
                    entry["status"] = status.value.strip()
                result.append(entry)
        return result

    # -- top-level records ----------------------------------------------

    def map_person(self, node: GedcomNode) -> None:
        xref = node.xref or ""
        key = self.keys_by_xref.get(xref, _record_key("person", xref))
        private = self._private(node)
        identifiers = self._identifiers_from_node(node)
        name_nodes = children(node, "NAME")
        primary_name = (
            self._name_from_node(name_nodes[0])
            if name_nodes
            else canonical_name("")
        )
        alternate_names: list[dict[str, Any]] = []
        for extra in name_nodes[1:]:
            alternate_names.append(self._name_from_node(extra))
        for name_node in name_nodes:
            for tag, label in (("FONE", "Phonetic"), ("ROMN", "Romanized")):
                for item in children(name_node, tag):
                    alt = canonical_name(item.value)
                    alt["type"] = label
                    alternate_names.append(alt)
        sex_node = child(node, "SEX")
        gender = 2
        if sex_node is not None:
            gender = {"M": 1, "F": 0, "U": 2, "X": 3}.get(
                sex_node.value.strip().upper(), 2
            )
            if sex_node.value.strip().upper() == "X":
                self.warn("SEX X mapped to Gramps gender 'other'", sex_node, key)
        record = CanonicalRecord(
            key=key,
            object_type="person",
            xref=xref,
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
        for item in node.children:
            if item.tag in _PERSON_EVENT_TAGS:
                event_key = self.event_from_node(item, key)
                index = len(record.refs["event_ref_list"])
                record.refs["event_ref_list"].append(event_key)
                record.data["event_ref_list"].append(
                    {"_class": "EventRef", "role": "Primary"}
                )
                if item.tag == "BIRT" and record.data["birth_ref_index"] == -1:
                    record.data["birth_ref_index"] = index
                if item.tag == "DEAT" and record.data["death_ref_index"] == -1:
                    record.data["death_ref_index"] = index
            elif item.tag in _PERSON_ATTRIBUTE_TAGS:
                record.data["attribute_list"].append(
                    {
                        "_class": "Attribute",
                        "type": _PERSON_ATTRIBUTE_TAGS[item.tag],
                        "value": _bounded(
                            item.value.strip(), self.options.max_attribute_value
                        ),
                    }
                )
                if item.tag == "NCHI":
                    self._preserve_children(
                        record, item, set(), key, "person NCHI"
                    )
            elif item.tag == "FAMC":
                target = self.resolve_pointer(item, "family", key)
                if target is not None:
                    record.refs["parent_family_list"].append(target)
                elif item.pointer() is None:
                    self.warn(f"Invalid FAMC value {item.value}", item, key)
            elif item.tag == "FAMS":
                target = self.resolve_pointer(item, "family", key)
                if target is not None:
                    record.refs["family_list"].append(target)
                elif item.pointer() is None:
                    self.warn(f"Invalid FAMS value {item.value}", item, key)
            elif item.tag == "ADDR":
                record.data["address_list"].append(self._address(item))
                self._preserve_children(
                    record,
                    item,
                    {"ADR1", "ADR2", "CITY", "STAE", "CTRY", "POST", "PHON"},
                    key,
                    "person ADDR",
                )
            elif item.tag in {"PHON", "EMAIL", "WWW"}:
                record.data["urls"].extend(self._urls(item))
            elif item.tag == "ASSO":
                target = self.resolve_pointer(item, "person", key)
                rela = child(item, "RELA")
                role = child(item, "ROLE")
                if rela is not None:
                    rel = rela.value.strip()
                elif role is not None:
                    role_phrase = child(role, "PHRASE")
                    rel = (
                        role_phrase.value.strip()
                        if role_phrase is not None and role_phrase.value.strip()
                        else role.value.strip()
                    )
                else:
                    rel = "Associate"
                if target is not None:
                    record.refs["person_ref_list"].append(target)
                    record.data["person_ref_list"].append(
                        {"_class": "PersonRef", "rel": rel}
                    )
                elif item.pointer() is None:
                    record.data["attribute_list"].append(
                        self._attribute("ASSO", item.value)
                    )
            elif item.tag == "ALIA":
                target = self.resolve_pointer(item, "person", key)
                if target is not None:
                    record.refs["person_ref_list"].append(target)
                    record.data["person_ref_list"].append(
                        {"_class": "PersonRef", "rel": "Alias"}
                    )
                elif item.pointer() is None and item.value.strip():
                    alt = canonical_name(item.value)
                    alt["type"] = "Also Known As"
                    record.data["alternate_names"].append(alt)
            elif item.tag in {"ANCI", "DESI"}:
                target = self.resolve_pointer(item, "person", key)
                rel = "Ancestor Interest" if item.tag == "ANCI" else "Descendant Interest"
                if target is not None:
                    record.refs["person_ref_list"].append(target)
                    record.data["person_ref_list"].append(
                        {"_class": "PersonRef", "rel": rel}
                    )
                elif item.pointer() is None:
                    record.data["attribute_list"].append(
                        self._attribute(item.tag, item.value)
                    )
            elif item.tag in _LDS_TYPES:
                continue
            elif item.tag in {"NOTE", "SNOTE", "SOUR", "OBJE"}:
                continue
            elif item.tag == "NAME":
                for sub in item.children:
                    if sub.tag in {"TRAN", "LANG"}:
                        record.data["attribute_list"].append(
                            self._attribute(
                                sub.tag,
                                self._structure_text(sub),
                                private=self._private(sub),
                            )
                        )
                        self.warn(
                            f"Name {sub.tag} preserved as GEDCOM:{sub.tag}",
                            sub,
                            key,
                        )
                self._preserve_children(
                    record,
                    item,
                    {
                        "NPFX",
                        "GIVN",
                        "NICK",
                        "SPFX",
                        "SURN",
                        "NSFX",
                        "TYPE",
                        "FONE",
                        "ROMN",
                        "TRAN",
                        "LANG",
                        "_PRIV",
                        "RESN",
                    },
                    key,
                    "name",
                )
                continue
            elif item.tag in {
                "NAME",
                "SEX",
                "RESN",
                "_PRIV",
                "REFN",
                "RIN",
                "_UID",
                "UID",
                "EXID",
                "AFN",
                "RFN",
                "SUBM",
                "SNOTE",
                "CREA",
                *_IGNORED_RECORD_TAGS,
            }:
                # NAME and SEX are mapped above to primary/alternate names
                # and gender; the rest are privacy flags or identifiers.
                continue
            else:
                record.data["attribute_list"].append(
                    self._attribute(
                        item.tag,
                        self._structure_text(item),
                        private=self._private(item),
                    )
                )
                self.warn(f"Preserved unknown person tag {item.tag}", item, key)
        record.refs["citation_list"] = self.citation_refs(node, key)
        record.refs["note_list"] = self.note_refs(node, key)
        record.refs["media_list"] = self.media_refs(node, key)
        record.data["lds_ord_list"] = self._lds(node, record)
        self._apply_record_timestamps(record, node, key)
        self._set_person_facts(record)
        self.add(record)

    def _set_person_facts(self, record: CanonicalRecord) -> None:
        for index, event_key in enumerate(record.refs.get("event_ref_list", [])):
            event = self.records.get(event_key)
            if event is None:
                continue
            event_type = type_string(event.data.get("type"))
            if event_type == "Birth" and "birth" not in record.facts:
                record.facts["birth"] = self._event_fact(event)
                record.facts["birth_year"] = _year_from_date(
                    event.data.get("date")
                )
                record.data["birth_ref_index"] = index
            elif event_type == "Death" and "death" not in record.facts:
                record.facts["death"] = self._event_fact(event)
                record.facts["death_year"] = _year_from_date(
                    event.data.get("date")
                )
                record.data["death_ref_index"] = index

    def _event_fact(self, event: CanonicalRecord) -> dict[str, Any]:
        place_targets = event.refs.get("place") or []
        place_key = place_targets[0] if place_targets else None
        place = self.records.get(place_key) if place_key else None
        return {
            "type": type_string(event.data.get("type")),
            "date": event.data.get("date"),
            "place": place.data.get("title") if place else "",
            "place_key": place_key,
        }

    def map_family(self, node: GedcomNode) -> None:
        xref = node.xref or ""
        key = self.keys_by_xref.get(xref, _record_key("family", xref))
        private = self._private(node)
        identifiers = self._identifiers_from_node(node)
        record = CanonicalRecord(
            key=key,
            object_type="family",
            xref=xref,
            private=private,
            identifiers=identifiers,
            data={
                "type": {"_class": "FamilyType", "string": "Unknown"},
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
        record.data["lds_ord_list"] = self._lds(node, record)
        for item in node.children:
            if item.tag == "HUSB":
                target = self.resolve_pointer(item, "person", key)
                if target is not None:
                    record.refs["father_handle"] = [target]
                elif item.pointer() is None:
                    self.warn(f"Invalid HUSB value {item.value}", item, key)
            elif item.tag == "WIFE":
                target = self.resolve_pointer(item, "person", key)
                if target is not None:
                    record.refs["mother_handle"] = [target]
                elif item.pointer() is None:
                    self.warn(f"Invalid WIFE value {item.value}", item, key)
            elif item.tag == "CHIL":
                target = self.resolve_pointer(item, "person", key)
                if target is not None:
                    record.refs["child_ref_list"].append(target)
                    record.data["child_ref_list"].append(
                        {"_class": "ChildRef"}
                    )
                elif item.pointer() is None:
                    self.warn(f"Invalid CHIL value {item.value}", item, key)
            elif item.tag in _FAMILY_EVENT_TAGS:
                if item.tag == "MARR":
                    record.data["type"] = {
                        "_class": "FamilyType",
                        "string": "Married",
                    }
                event_key = self.event_from_node(item, key, family=True)
                record.refs["event_ref_list"].append(event_key)
                record.data["event_ref_list"].append(
                    {"_class": "EventRef", "role": "Family"}
                )
            elif item.tag == "NCHI":
                if item.value.strip():
                    record.data["attribute_list"].append(
                        {
                            "_class": "Attribute",
                            "type": "Number of Children",
                            "value": _bounded(
                                item.value.strip(),
                                self.options.max_attribute_value,
                            ),
                        }
                    )
                self._preserve_children(
                    record, item, set(), key, "family NCHI"
                )
            elif item.tag in {"NOTE", "SNOTE", "SOUR", "OBJE"}:
                continue
            elif item.tag in {
                "RESN",
                "_PRIV",
                "REFN",
                "RIN",
                "_UID",
                "UID",
                "EXID",
                "SUBM",
                "CREA",
            }:
                continue
            elif item.tag in _IGNORED_RECORD_TAGS:
                continue
            else:
                record.data["attribute_list"].append(
                    self._attribute(
                        item.tag,
                        self._structure_text(item),
                        private=self._private(item),
                    )
                )
                self.warn(f"Preserved unknown family tag {item.tag}", item, key)
        record.refs["citation_list"] = self.citation_refs(node, key)
        record.refs["note_list"] = self.note_refs(node, key)
        record.refs["media_list"] = self.media_refs(node, key)
        self._apply_record_timestamps(record, node, key)
        self.add(record)

    def map_source(self, node: GedcomNode) -> None:
        xref = node.xref or ""
        key = self.keys_by_xref.get(xref, _record_key("source", xref))
        private = self._private(node)
        identifiers = self._identifiers_from_node(node)
        record = CanonicalRecord(
            key=key,
            object_type="source",
            xref=xref,
            private=private,
            identifiers=identifiers,
            data={
                "title": "",
                "author": "",
                "pubinfo": "",
                "abbrev": "",
                "private": private,
                "reporef_list": [],
                "note_list": [],
                "media_list": [],
                "attribute_list": [],
                "tag_list": [],
            },
            refs={
                "reporef_list": [],
                "note_list": [],
                "media_list": [],
            },
        )
        for item in node.children:
            if item.tag == "TITL":
                record.data["title"] = item.value.strip()
                self._preserve_child_translations(record, item, key, "Source title")
            elif item.tag == "AUTH":
                record.data["author"] = item.value.strip()
                self._preserve_child_translations(record, item, key, "Source author")
            elif item.tag == "PUBL":
                record.data["pubinfo"] = item.value.strip()
                self._preserve_child_translations(
                    record, item, key, "Source publication"
                )
            elif item.tag == "ABBR":
                record.data["abbrev"] = item.value.strip()
                self._preserve_child_translations(
                    record, item, key, "Source abbreviation"
                )
            elif item.tag == "REPO":
                target = self.resolve_pointer(item, "repository", key)
                calns = children(item, "CALN")
                caln = calns[0] if calns else None
                entry = {
                    "_class": "RepoRef",
                    "call_number": caln.value.strip() if caln else "",
                }
                if caln is not None:
                    medis = children(caln, "MEDI")
                    mapped_medi = False
                    for medi in medis:
                        token = medi.value.strip()
                        if not mapped_medi and token:
                            media_type = _SOURCE_MEDIA_TYPES.get(token.upper())
                            if media_type is None:
                                record.data["attribute_list"].append(
                                    self._attribute(
                                        "MEDI",
                                        token,
                                        private=self._private(medi),
                                    )
                                )
                                self.warn(
                                    f"Unknown MEDI value {token!r}; preserved "
                                    "as GEDCOM:MEDI",
                                    medi,
                                    key,
                                )
                            else:
                                entry["media_type"] = media_type
                            mapped_medi = True
                        else:
                            record.data["attribute_list"].append(
                                self._attribute(
                                    "MEDI",
                                    token,
                                    private=self._private(medi),
                                )
                            )
                            self.warn(
                                "Additional MEDI preserved as GEDCOM:MEDI",
                                medi,
                                key,
                            )
                        self._preserve_children(
                            record,
                            medi,
                            set(),
                            key,
                            "source REPO CALN MEDI",
                        )
                    self._preserve_children(
                        record, caln, {"MEDI"}, key, "source REPO CALN"
                    )
                for extra_caln in calns[1:]:
                    record.data["attribute_list"].append(
                        self._attribute(
                            "CALN",
                            self._structure_text(extra_caln),
                            private=self._private(extra_caln),
                        )
                    )
                    self.warn(
                        "Additional CALN preserved as GEDCOM:CALN",
                        extra_caln,
                        key,
                    )
                if target is not None:
                    record.refs["reporef_list"].append(target)
                    record.data["reporef_list"].append(entry)
                elif item.pointer() is None:
                    self.warn(f"Undefined REPO pointer {item.value}", item, key)
                self._preserve_children(
                    record, item, {"CALN"}, key, "source REPO"
                )
            elif item.tag in {"NOTE", "SNOTE", "OBJE"}:
                continue
            elif item.tag in {
                "RESN",
                "_PRIV",
                "REFN",
                "RIN",
                "_UID",
                "UID",
                "EXID",
                "CREA",
            }:
                continue
            elif item.tag in _IGNORED_RECORD_TAGS:
                continue
            else:
                record.data["attribute_list"].append(
                    self._attribute(
                        item.tag,
                        self._structure_text(item),
                        private=self._private(item),
                    )
                )
                self.warn(f"Preserved unknown source tag {item.tag}", item, key)
        record.refs["note_list"] = self.note_refs(node, key)
        record.refs["media_list"] = self.media_refs(node, key)
        self._apply_record_timestamps(record, node, key)
        self.add(record)

    def map_note(self, node: GedcomNode) -> None:
        xref = node.xref or ""
        key = self.keys_by_xref.get(xref, _record_key("note", xref))
        private = self._private(node)
        attributes: list[dict[str, Any]] = []
        for item in node.children:
            if item.tag in {"MIME", "LANG", "TRAN"}:
                attributes.append(
                    self._attribute(
                        item.tag,
                        self._structure_text(item),
                        private=self._private(item),
                    )
                )
                self.warn(
                    f"Note {item.tag} preserved as GEDCOM:{item.tag}",
                    item,
                    key,
                )
            elif item.tag in {"NOTE", "SNOTE", "SOUR"}:
                continue
            elif item.tag in {
                "RESN",
                "_PRIV",
                "REFN",
                "RIN",
                "_UID",
                "UID",
                "EXID",
                "CREA",
                *_IGNORED_RECORD_TAGS,
            }:
                continue
            else:
                attributes.append(
                    self._attribute(
                        item.tag,
                        self._structure_text(item),
                        private=self._private(item),
                    )
                )
                self.warn(f"Preserved unknown note tag {item.tag}", item, key)
        note_record = CanonicalRecord(
            key=key,
            object_type="note",
            xref=xref,
            private=private,
            identifiers=self._identifiers_from_node(node),
            data={
                "text": {
                    "_class": "StyledText",
                    "string": node.value,
                    "tags": [],
                },
                "type": {
                    "_class": "NoteType",
                    "string": self.options.default_note_type,
                },
                "format": 0,
                "private": private,
                "attribute_list": attributes,
            },
            refs={
                "tag_list": [],
                "note_list": self.note_refs(node, key),
                "citation_list": self.citation_refs(node, key),
            },
        )
        self._apply_record_timestamps(note_record, node, key)
        self.add(note_record)

    def map_media(self, node: GedcomNode) -> None:
        xref = node.xref or ""
        key = self.keys_by_xref.get(xref, _record_key("media", xref))
        private = self._private(node)
        file_node = child(node, "FILE")
        blob_node = child(node, "BLOB")
        if file_node is None and blob_node is None:
            self.warn("OBJE has no FILE; media path is empty", node, key)
        if file_node is not None:
            path = file_node.value
            form_node = child(file_node, "FORM") or child(node, "FORM")
            title_node = child(file_node, "TITL") or child(node, "TITL")
            mime_node = child(file_node, "MIME") or child(node, "MIME")
            crop_nodes = [*children(file_node, "CROP"), *children(node, "CROP")]
            tran_nodes = [*children(file_node, "TRAN"), *children(node, "TRAN")]
        else:
            path = ""
            form_node = child(node, "FORM")
            title_node = child(node, "TITL")
            mime_node = child(node, "MIME")
            crop_nodes = children(node, "CROP")
            tran_nodes = children(node, "TRAN")
        form = form_node.value if form_node is not None else ""
        mime = mime_for_media(path, form)
        if not mime and mime_node is not None:
            mime = mime_node.value.strip()
        path_info = classify_media_path(path)
        if path_info.suspicious:
            self.warn(
                "Media path contains control characters or traversal: "
                f"{path_info.raw!r}",
                node,
                key,
            )
        attributes: list[dict[str, Any]] = []
        if blob_node is not None:
            self.warn(
                "BLOB media content is not imported; metadata only.",
                blob_node,
                key,
            )
        for crop_node in crop_nodes:
            attributes.append(
                self._attribute(
                    "CROP",
                    self._structure_text(crop_node),
                    private=self._private(crop_node),
                )
            )
            self.warn(
                "CROP units are not assumed; preserved as GEDCOM:CROP",
                crop_node,
                key,
            )
        for tran_node in tran_nodes:
            attributes.append(
                self._attribute(
                    "TRAN",
                    self._structure_text(tran_node),
                    private=self._private(tran_node),
                )
            )
            self.warn(
                "Media translation preserved as GEDCOM:TRAN",
                tran_node,
                key,
            )
        record_warnings = []
        if not self.options.media_files:
            record_warnings.append(
                "Media file contents are not imported; metadata only."
            )
        if blob_node is not None:
            record_warnings.append(
                "BLOB media content is not imported; metadata only."
            )
        note_refs = self.note_refs(node, key)
        citation_refs = self.citation_refs(node, key)
        if file_node is not None:
            note_refs.extend(self.note_refs(file_node, key))
            citation_refs.extend(self.citation_refs(file_node, key))
        record = CanonicalRecord(
            key=key,
            object_type="media",
            xref=xref,
            private=private,
            identifiers=self._identifiers_from_node(node),
            data={
                "desc": title_node.value.strip()
                if title_node is not None
                else "",
                "path": path,
                "mime": mime,
                "checksum": "",
                "private": private,
                "attribute_list": attributes,
                "note_list": [],
                "citation_list": [],
                "tag_list": [],
            },
            refs={
                "note_list": note_refs,
                "citation_list": citation_refs,
            },
            warnings=record_warnings,
        )
        self._preserve_children(
            record,
            node,
            {
                "FILE",
                "FORM",
                "TITL",
                "BLOB",
                "MIME",
                "CROP",
                "TRAN",
                "NOTE",
                "SNOTE",
                "SOUR",
                "RESN",
                "_PRIV",
                "REFN",
                "RIN",
                "_UID",
                "UID",
                "EXID",
                "CREA",
                *_IGNORED_RECORD_TAGS,
            },
            key,
            "media",
        )
        if file_node is not None:
            self._preserve_children(
                record,
                file_node,
                {"FORM", "TITL", "MIME", "CROP", "TRAN", "NOTE", "SNOTE", "SOUR"},
                key,
                "media FILE",
            )
        self._apply_record_timestamps(record, node, key)
        self.add(record)

    def map_repository(self, node: GedcomNode) -> None:
        xref = node.xref or ""
        key = self.keys_by_xref.get(xref, _record_key("repository", xref))
        private = self._private(node)
        name_node = child(node, "NAME")
        type_node = child(node, "TYPE")
        record = CanonicalRecord(
            key=key,
            object_type="repository",
            xref=xref,
            private=private,
            identifiers=self._identifiers_from_node(node),
            data={
                "name": name_node.value.strip() if name_node else "",
                "type": {
                    "_class": "RepositoryType",
                    "string": type_node.value.strip()
                    if type_node is not None
                    else "Unknown",
                },
                "private": private,
                "address_list": [],
                "urls": [],
                "note_list": [],
                "tag_list": [],
            },
            refs={"note_list": []},
        )
        for item in node.children:
            if item.tag == "ADDR":
                record.data["address_list"].append(self._address(item))
                self._preserve_children(
                    record,
                    item,
                    {"ADR1", "ADR2", "CITY", "STAE", "CTRY", "POST", "PHON"},
                    key,
                    "repository ADDR",
                )
            elif item.tag in {"PHON", "EMAIL", "WWW"}:
                record.data["urls"].extend(self._urls(item))
            elif item.tag in {"NAME", "TYPE", "NOTE", "SNOTE"}:
                continue
            elif item.tag in {
                "RESN",
                "_PRIV",
                "REFN",
                "RIN",
                "_UID",
                "UID",
                "EXID",
                "CREA",
            } or item.tag in _IGNORED_RECORD_TAGS:
                continue
            else:
                record.data.setdefault("attribute_list", []).append(
                    self._attribute(
                        item.tag,
                        self._structure_text(item),
                        private=self._private(item),
                    )
                )
                self.warn(f"Preserved unknown repository tag {item.tag}", item, key)
        record.refs["note_list"] = self.note_refs(node, key)
        self._apply_record_timestamps(record, node, key)
        self.add(record)

    def map_all(self) -> TreeSnapshot:
        self.register_top_level()
        for node in self.document.records:
            if node.tag == "INDI":
                self.map_person(node)
            elif node.tag == "FAM":
                self.map_family(node)
            elif node.tag == "SOUR":
                self.map_source(node)
            elif node.tag in {"NOTE", "SNOTE"}:
                self.map_note(node)
            elif node.tag == "OBJE":
                self.map_media(node)
            elif node.tag == "REPO":
                self.map_repository(node)
            elif node.tag in {"HEAD", "TRLR", "SUBM", "SUBN"}:
                continue
            else:
                self.warn(f"Unsupported level-0 record {node.tag}", node)
        # FAM records are the source of truth for parent/child links.  Many
        # GEDCOM writers omit FAMS/FAMC on INDI records, so derive the
        # back-references from the family records.
        for family in list(self.records.values()):
            if family.object_type != "family":
                continue
            for parent_field in ("father_handle", "mother_handle"):
                for person_key in family.refs.get(parent_field, []):
                    person = self.records.get(person_key)
                    if person is not None and family.key not in person.refs.setdefault(
                        "family_list", []
                    ):
                        person.refs["family_list"].append(family.key)
            for child_key in family.refs.get("child_ref_list", []):
                child = self.records.get(child_key)
                if child is not None and family.key not in child.refs.setdefault(
                    "parent_family_list", []
                ):
                    child.refs["parent_family_list"].append(family.key)
        for record in self.records.values():
            _refresh_ref_meta(record)
        return TreeSnapshot(
            records=self.records,
            source_kind="gedcom",
            issues=self.issues,
        )


def from_gedcom(
    document: GedcomDocument,
    *,
    options: GedcomMapOptions | dict[str, Any] | None = None,
) -> TreeSnapshot:
    """Map a parsed GEDCOM document into a canonical snapshot."""

    if options is None:
        resolved = GedcomMapOptions()
    elif isinstance(options, dict):
        resolved = GedcomMapOptions(**options)
    else:
        resolved = options
    mapper = _GedcomMapper(document, resolved)
    mapper.issues.extend(
        Issue(
            message=warning.message,
            level="warning",
            tag=warning.tag,
            line=warning.line,
        )
        for warning in document.warnings
    )
    return mapper.map_all()


# ---------------------------------------------------------------------------
# Gramps object mapping


def _allowed_data_fields(object_type: str) -> set[str]:
    spec = SPECS.get(object_type)
    if spec is None:
        return set()
    return (
        set(spec.scalar_fields)
        | set(spec.all_list_fields)
        | set(spec.managed_fields)
        | set(spec.parent_fields)
        | set(spec.file_group)
        | {"private"}
    )


def _year_from_date(value: Any) -> int | None:
    if not isinstance(value, dict):
        return None
    dateval = value.get("dateval")
    if isinstance(dateval, list) and len(dateval) >= 3:
        year = dateval[2]
        if isinstance(year, int) and year > 0:
            return year
    return None


def _event_fact_from_record(event: CanonicalRecord) -> dict[str, Any]:
    place_targets = event.refs.get("place") or []
    return {
        "type": type_string(event.data.get("type")),
        "date": event.data.get("date"),
        "place": event.facts.get("place")
        or event.data.get("place_title")
        or "",
        "place_key": place_targets[0] if place_targets else None,
    }


def from_gramps_objects(
    objects_by_type: Mapping[str, Iterable[dict[str, Any]]],
    *,
    source_kind: str = "gramps",
) -> TreeSnapshot:
    """Map Gramps API objects into a canonical snapshot."""

    records: dict[str, CanonicalRecord] = {}
    handle_keys: dict[str, str] = {}
    for object_type, objects in objects_by_type.items():
        if object_type not in CLASS_NAMES or object_type == "tag":
            continue
        for obj in objects:
            if not isinstance(obj, dict):
                continue
            handle = obj.get("handle")
            if not isinstance(handle, str) or not handle:
                continue
            key = f"{object_type}:{handle}"
            allowed = _allowed_data_fields(object_type)
            data = {
                name: deepcopy(value)
                for name, value in obj.items()
                if name not in _READ_ONLY
                and name not in {"handle", "gramps_id"}
                and name in allowed
            }
            identifiers = IdentifierSet(gramps_id=obj.get("gramps_id"))
            for attribute in data.get("attribute_list") or []:
                if not isinstance(attribute, dict):
                    continue
                attribute_type = type_string(attribute.get("type")).strip().upper()
                kind = {
                    "REFN": "refn",
                    "RIN": "rin",
                    "_UID": "uid",
                    "UID": "uid",
                    "AFN": "afn",
                    "RFN": "rfn",
                }.get(attribute_type)
                if kind is not None:
                    identifiers.add(kind, str(attribute.get("value") or ""))
                elif attribute_type == "EXID":
                    identifiers.add_exid(str(attribute.get("value") or ""))
                elif attribute_type.startswith("EXID:"):
                    identifiers.add_exid(
                        str(attribute.get("value") or ""),
                        attribute_type.split(":", 1)[1],
                    )
            record = CanonicalRecord(
                key=key,
                object_type=object_type,
                handle=handle,
                gramps_id=obj.get("gramps_id"),
                private=bool(obj.get("private", False)),
                identifiers=identifiers,
                data=data,
                change=obj.get("change") if isinstance(obj.get("change"), int) else None,
            )
            records[key] = record
            handle_keys[handle] = key

    for record in records.values():
        data = record.data
        refs: dict[str, list[str]] = {}

        def resolve_target(handle: Any) -> str | None:
            if not isinstance(handle, str) or not handle:
                return None
            return handle_keys.get(handle, handle)

        for field_name in DIRECT_REF_FIELDS:
            if field_name in data:
                target = resolve_target(data.pop(field_name))
                if target is not None:
                    refs[field_name] = [target]
        for field_name in HANDLE_LIST_FIELDS:
            if field_name not in data:
                continue
            values = data.pop(field_name) or []
            targets: list[str] = []
            for value in values:
                target = resolve_target(value)
                if target is not None:
                    targets.append(target)
            if targets:
                refs[field_name] = targets
        for field_name, class_name in OBJECT_LIST_FIELDS.items():
            if field_name not in data:
                continue
            entries = data.get(field_name) or []
            targets = []
            metadata: list[dict[str, Any]] = []
            for entry in entries:
                if isinstance(entry, str):
                    target = resolve_target(entry)
                    if target is not None:
                        targets.append(target)
                        metadata.append({"_class": class_name})
                    continue
                if not isinstance(entry, dict):
                    continue
                item = deepcopy(entry)
                item.setdefault("_class", class_name)
                target = resolve_target(item.pop("ref", None))
                if target is not None:
                    targets.append(target)
                    metadata.append(item)
            data[field_name] = metadata
            if targets:
                refs[field_name] = targets
        lds_entries = data.get("lds_ord_list")
        if isinstance(lds_entries, list):
            place_targets: list[str] = []
            for entry in lds_entries:
                if isinstance(entry, dict) and isinstance(
                    entry.get("place"), str
                ):
                    target = resolve_target(entry["place"])
                    if target is not None:
                        place_targets.append(target)
                        entry.pop("place", None)
                        continue
                place_targets.append("")
            if any(place_targets):
                refs["lds_place_list"] = place_targets
        record.refs = refs
        record.private = bool(data.get("private", False))
        if record.object_type == "event":
            place_targets = record.refs.get("place") or []
            if place_targets:
                place_record = records.get(place_targets[0])
                if place_record is not None:
                    record.facts["place"] = place_record.data.get("title", "")

    # Derived person facts from the event records in this snapshot.
    for record in records.values():
        if record.object_type != "person":
            continue
        for index, event_key in enumerate(record.refs.get("event_ref_list", [])):
            event = records.get(event_key)
            if event is None:
                continue
            event_type = type_string(event.data.get("type"))
            if event_type == "Birth" and "birth" not in record.facts:
                record.facts["birth"] = _event_fact_from_record(event)
                record.facts["birth_year"] = _year_from_date(
                    event.data.get("date")
                )
                record.data.setdefault("birth_ref_index", index)
            elif event_type == "Death" and "death" not in record.facts:
                record.facts["death"] = _event_fact_from_record(event)
                record.facts["death_year"] = _year_from_date(
                    event.data.get("date")
                )
                record.data.setdefault("death_ref_index", index)
    for record in records.values():
        _refresh_ref_meta(record)
    return TreeSnapshot(records=records, source_kind=source_kind)


# ---------------------------------------------------------------------------
# Payload construction


def _refresh_ref_meta(record: CanonicalRecord) -> None:
    """Rebuild ``ref_meta`` from aligned refs and metadata lists."""

    ref_meta: dict[str, dict[str, dict[str, Any]]] = {}
    for field_name in OBJECT_LIST_FIELDS:
        targets = record.refs.get(field_name) or []
        metadata = record.data.get(field_name) or []
        if not isinstance(metadata, list):
            metadata = []
        for index, target in enumerate(targets):
            entry = (
                metadata[index]
                if index < len(metadata) and isinstance(metadata[index], dict)
                else {}
            )
            ref_meta.setdefault(field_name, {})[target] = deepcopy(entry)
    record.ref_meta = ref_meta


def reference_entries(
    record: CanonicalRecord, field_name: str
) -> list[tuple[str, dict[str, Any]]]:
    """Return ``(target, metadata)`` pairs for an object-reference list."""

    targets = record.refs.get(field_name) or []
    metadata = record.data.get(field_name) or []
    if not isinstance(metadata, list):
        metadata = []
    result: list[tuple[str, dict[str, Any]]] = []
    for index, target in enumerate(targets):
        entry = record.ref_meta.get(field_name, {}).get(target)
        if entry is None:
            entry = (
                metadata[index]
                if index < len(metadata) and isinstance(metadata[index], dict)
                else {}
            )
        result.append((target, deepcopy(entry)))
    return result


def _resolve_target(target: str, handle_map: dict[str, str]) -> str | None:
    if target in handle_map:
        return handle_map[target]
    if ":" in target:
        return None
    return target


def _resolved_list(
    targets: Iterable[str], handle_map: dict[str, str]
) -> list[str]:
    result: list[str] = []
    for target in targets:
        resolved = _resolve_target(target, handle_map)
        if resolved is not None and resolved not in result:
            result.append(resolved)
    return result


def _flatten_type_objects(value: Any) -> Any:
    """Replace ``{"_class": "<X>Type", "string": s}`` with ``s`` recursively.

    Gramps Web ignores the object form on write and silently stores the
    type's default (for example every ``EventType`` becomes ``Birth``),
    while it accepts and returns plain type strings.
    """

    if isinstance(value, dict):
        class_name = value.get("_class")
        if (
            isinstance(class_name, str)
            and class_name.endswith("Type")
            and isinstance(value.get("string"), str)
        ):
            return value["string"]
        return {key: _flatten_type_objects(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_flatten_type_objects(item) for item in value]
    return value


def _normalize_data_for_payload(object_type: str, data: dict[str, Any]) -> dict[str, Any]:
    result = deepcopy(data)
    if object_type == "person":
        if "primary_name" in result:
            result["primary_name"] = canonical_name(result["primary_name"])
        if "alternate_names" in result:
            result["alternate_names"] = [
                canonical_name(item) for item in result["alternate_names"] or []
            ]
    elif object_type == "family" and "type" in result:
        result["type"] = _type_object("FamilyType", result["type"])
    elif object_type == "event":
        if "type" in result:
            result["type"] = _type_object("EventType", result["type"])
        if isinstance(result.get("date"), str):
            result["date"] = canonical_date(result["date"])
    elif object_type == "place":
        if "name" in result:
            result["name"] = canonical_place(result["name"])["name"]
        if "place_type" in result:
            result["place_type"] = _type_object(
                "PlaceType", result["place_type"]
            )
        if isinstance(result.get("lat"), (int, float)):
            result["lat"] = str(result["lat"])
        if isinstance(result.get("long"), (int, float)):
            result["long"] = str(result["long"])
    elif object_type == "note":
        if "type" in result:
            result["type"] = _type_object("NoteType", result["type"])
        if isinstance(result.get("text"), str):
            result["text"] = {"_class": "StyledText", "string": result["text"]}
    elif object_type == "repository" and "type" in result:
        result["type"] = _type_object("RepositoryType", result["type"])
    elif object_type == "citation" and isinstance(result.get("date"), str):
        result["date"] = canonical_date(result["date"])
    elif object_type == "media" and isinstance(result.get("date"), str):
        result["date"] = canonical_date(result["date"])
    return result


def _identifier_attributes(record: CanonicalRecord) -> list[dict[str, Any]]:
    """Represent canonical identifiers as Gramps attributes on write."""

    existing = {
        (
            type_string(attribute.get("type")).strip().upper(),
            str(attribute.get("value") or ""),
        )
        for attribute in record.data.get("attribute_list") or []
        if isinstance(attribute, dict)
    }
    result: list[dict[str, Any]] = []

    def add(attribute_type: str, value: str) -> None:
        value = value.strip()
        if not value:
            return
        keys = {(attribute_type.upper(), value)}
        if attribute_type == "UID":
            keys.add(("_UID", value))
        if existing & keys:
            return
        existing.update(keys)
        result.append(
            {
                "_class": "Attribute",
                "type": attribute_type,
                "value": value,
            }
        )

    for attribute_type, values in (
        ("REFN", record.identifiers.refn),
        ("RIN", record.identifiers.rin),
        ("UID", record.identifiers.uid),
        ("AFN", record.identifiers.afn),
        ("RFN", record.identifiers.rfn),
    ):
        for value in values:
            add(attribute_type, value)
    for index, value in enumerate(record.identifiers.exid):
        type_ = (
            record.identifiers.exid_types[index]
            if index < len(record.identifiers.exid_types)
            else ""
        )
        add(f"EXID:{type_}" if type_ else "EXID", value)
    return result


def build_gramps_payload(
    record: CanonicalRecord,
    *,
    handle_map: dict[str, str] | None = None,
    preserve_ids: bool = False,
) -> dict[str, Any]:
    """Build a Gramps-shaped payload, resolving canonical refs to handles."""

    handle_map = handle_map or {}
    payload = _normalize_data_for_payload(record.object_type, record.data)
    identifier_attributes = _identifier_attributes(record)
    if identifier_attributes:
        attributes = payload.get("attribute_list")
        if not isinstance(attributes, list):
            attributes = []
        payload["attribute_list"] = [*attributes, *identifier_attributes]
    payload["_class"] = CLASS_NAMES[record.object_type]
    handle = handle_map.get(record.key) or record.handle
    if handle:
        payload["handle"] = handle
    if preserve_ids and record.gramps_id:
        payload["gramps_id"] = record.gramps_id
    for field_name in DIRECT_REF_FIELDS:
        targets = record.refs.get(field_name) or []
        resolved = _resolved_list(targets, handle_map)
        if resolved:
            payload[field_name] = resolved[0]
        else:
            payload.pop(field_name, None)
    for field_name in HANDLE_LIST_FIELDS:
        if field_name not in record.data and field_name not in record.refs:
            payload.pop(field_name, None)
            continue
        targets = record.refs.get(field_name) or []
        payload[field_name] = _resolved_list(targets, handle_map)
    for field_name, class_name in OBJECT_LIST_FIELDS.items():
        if field_name not in record.data and field_name not in record.refs:
            payload.pop(field_name, None)
            continue
        targets = record.refs.get(field_name) or []
        entries: list[dict[str, Any]] = []
        for target, metadata in reference_entries(record, field_name):
            resolved_handle = _resolve_target(target, handle_map)
            if resolved_handle is None:
                continue
            entry = deepcopy(metadata)
            entry["_class"] = entry.get("_class") or class_name
            entry["ref"] = resolved_handle
            if field_name == "event_ref_list":
                entry.setdefault("role", "Primary")
            entries.append(entry)
        payload[field_name] = entries
    lds_entries = payload.get("lds_ord_list")
    lds_targets = record.refs.get("lds_place_list") or []
    if isinstance(lds_entries, list) and lds_targets:
        for index, entry in enumerate(lds_entries):
            if not isinstance(entry, dict):
                continue
            target = lds_targets[index] if index < len(lds_targets) else ""
            if target:
                resolved_handle = _resolve_target(target, handle_map)
                if resolved_handle is not None:
                    entry["place"] = resolved_handle
                else:
                    entry.pop("place", None)
    # Drop empty optional reference scalars so validation does not reject
    # explicit nulls.
    for field_name in ("date", "place", "source_handle"):
        if payload.get(field_name) is None:
            payload.pop(field_name, None)
    return _flatten_type_objects(payload)


def build_update_payload(
    current: CanonicalRecord,
    incoming: CanonicalRecord,
    resolutions: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Merge incoming fields into current canonical data.

    ``resolutions`` maps field paths to ``{"resolution": ..., "value": ...}``
    entries.  The returned dictionary is Gramps-shaped but still uses
    canonical keys for references; pass it through
    :func:`build_gramps_payload` after placing it on a record.
    """

    resolutions = resolutions or {}
    data = deepcopy(current.data)
    refs = deepcopy(current.refs)
    for field_name, incoming_value in incoming.data.items():
        if field_name in resolutions:
            resolution = resolutions[field_name]
            kind = (
                resolution.get("resolution")
                if isinstance(resolution, dict)
                else resolution
            )
            if kind in {"current", "skip"}:
                continue
            if kind == "custom" and isinstance(resolution, dict):
                data[field_name] = deepcopy(resolution.get("value"))
                continue
            if kind == "union" and isinstance(incoming_value, list):
                current_list = data.get(field_name)
                data[field_name] = _union_values(
                    field_name,
                    current_list if isinstance(current_list, list) else [],
                    incoming_value,
                )
                continue
            data[field_name] = deepcopy(incoming_value)
            continue
        current_value = data.get(field_name)
        if isinstance(incoming_value, list):
            data[field_name] = _union_values(
                field_name,
                current_value if isinstance(current_value, list) else [],
                incoming_value,
            )
        elif _is_empty(current_value) and not _is_empty(incoming_value):
            data[field_name] = deepcopy(incoming_value)
    for field_name, targets in incoming.refs.items():
        existing = refs.get(field_name, [])
        if field_name in resolutions:
            resolution = resolutions[field_name]
            kind = (
                resolution.get("resolution")
                if isinstance(resolution, dict)
                else resolution
            )
            if kind in {"current", "skip"}:
                continue
            if kind == "custom" and isinstance(resolution, dict):
                value = resolution.get("value")
                if isinstance(value, str):
                    refs[field_name] = [value]
                elif isinstance(value, (list, tuple)):
                    refs[field_name] = [str(item) for item in value]
                else:
                    refs[field_name] = []
                continue
            if kind == "union":
                refs[field_name] = list(dict.fromkeys([*existing, *targets]))
                continue
            refs[field_name] = list(targets)
            continue
        refs[field_name] = list(dict.fromkeys([*existing, *targets]))
    payload = _normalize_data_for_payload(current.object_type, data)
    payload["_class"] = CLASS_NAMES[current.object_type]
    for field_name, targets in refs.items():
        if field_name in DIRECT_REF_FIELDS:
            payload[field_name] = targets[0] if targets else None
        elif field_name in OBJECT_LIST_FIELDS:
            current_meta = dict(reference_entries(current, field_name))
            incoming_meta = dict(reference_entries(incoming, field_name))
            entries = []
            for target in targets:
                metadata = current_meta.get(target)
                if metadata is None:
                    metadata = incoming_meta.get(target, {})
                entry = deepcopy(metadata)
                entry["_class"] = (
                    entry.get("_class") or OBJECT_LIST_FIELDS[field_name]
                )
                entry["ref"] = target
                entries.append(entry)
            payload[field_name] = entries
        else:
            payload[field_name] = list(targets)
    return _flatten_type_objects(payload)


def resolve_references(
    snapshot: TreeSnapshot,
    match_map: dict[str, str] | None = None,
    handle_map: dict[str, str] | None = None,
) -> TreeSnapshot:
    """Resolve canonical refs through match and handle maps."""

    match_map = match_map or {}
    handle_map = handle_map or {}
    records: dict[str, CanonicalRecord] = {}
    for key, record in snapshot.records.items():
        resolved_refs: dict[str, list[str]] = {}
        resolved_data = deepcopy(record.data)
        resolved_meta: dict[str, dict[str, dict[str, Any]]] = {}
        for field_name, targets in record.refs.items():
            if field_name in OBJECT_LIST_FIELDS:
                aligned: list[tuple[str, dict[str, Any]]] = []
                seen_handles: set[str] = set()
                for target, metadata in reference_entries(record, field_name):
                    mapped = match_map.get(target, target)
                    handle = handle_map.get(mapped)
                    if handle is None and ":" not in mapped:
                        handle = mapped
                    if handle is not None and handle not in seen_handles:
                        seen_handles.add(handle)
                        aligned.append((handle, metadata))
                resolved_refs[field_name] = [
                    handle for handle, _ in aligned
                ]
                resolved_data[field_name] = [
                    metadata for _, metadata in aligned
                ]
                resolved_meta[field_name] = {
                    handle: metadata for handle, metadata in aligned
                }
                continue
            resolved: list[str] = []
            for target in targets:
                mapped = match_map.get(target, target)
                handle = handle_map.get(mapped)
                if handle is None and ":" not in mapped:
                    handle = mapped
                if handle is not None and handle not in resolved:
                    resolved.append(handle)
            resolved_refs[field_name] = resolved
        records[key] = CanonicalRecord(
            key=record.key,
            object_type=record.object_type,
            xref=record.xref,
            handle=record.handle,
            gramps_id=record.gramps_id,
            private=record.private,
            identifiers=record.identifiers,
            data=resolved_data,
            refs=resolved_refs,
            ref_meta=resolved_meta,
            facts=deepcopy(record.facts),
            change=record.change,
            warnings=list(record.warnings),
        )
    return TreeSnapshot(
        records=records,
        source_kind=snapshot.source_kind,
        source_label=snapshot.source_label,
        issues=list(snapshot.issues),
        concurrent_changes=snapshot.concurrent_changes,
        latest_transaction_id=snapshot.latest_transaction_id,
    )


def validate_payload(object_type: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Validate a generated payload with the existing write normalizer."""

    handle = payload.get("handle") if isinstance(payload, dict) else None
    return _normalize(payload, object_type, handle)


__all__ = [
    "CanonicalRecord",
    "DIRECT_REF_FIELDS",
    "GedcomMapOptions",
    "HANDLE_LIST_FIELDS",
    "IdentifierSet",
    "Issue",
    "OBJECT_LIST_FIELDS",
    "TreeSnapshot",
    "build_gramps_payload",
    "build_update_payload",
    "canonical_date",
    "canonical_name",
    "canonical_place",
    "from_gedcom",
    "from_gramps_objects",
    "reference_entries",
    "resolve_references",
    "type_string",
    "validate_payload",
]
from __future__ import annotations

import re
from datetime import date as date_class
from typing import Annotated, Any, Iterable, Literal
from urllib.parse import quote

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from .research_log import MARKER, parse_entry
from .shared import OBJECT_PATHS, Handle, client

EvidenceObjectType = Literal["person", "family", "event", "place"]
ResearchLogObjectType = Literal[
    "person",
    "family",
    "event",
    "place",
    "source",
    "citation",
    "media",
    "repository",
]

BATCH_SIZE = 50
MAX_EVENTS = 200
MAX_FAMILIES = 100
MAX_NOTES = 500
MAX_MEDIA = 100
MAX_PLACES = 200
MAX_SOURCES = 200
MAX_GAPS = 200

CONFIDENCE_LABELS = {
    0: "Very Low",
    1: "Low",
    2: "Normal",
    3: "High",
    4: "Very High",
}
GENDER_LABELS = {0: "female", 1: "male", 2: "unknown", 3: "other"}

PERSON_CONFLICT_TYPES = {
    "birth",
    "death",
    "baptism",
    "christening",
    "burial",
    "cremation",
}
FAMILY_CONFLICT_TYPES = {"marriage", "divorce", "annulment"}


def _dedupe(values: Iterable[Any]) -> list[Any]:
    seen: set[Any] = set()
    result: list[Any] = []
    for value in values:
        if value is None or value in seen:
            continue
        seen.add(value)
        result.append(value)
    return result


def _strings(values: Any) -> list[str]:
    if not isinstance(values, list):
        return []
    return [value for value in values if isinstance(value, str) and value]


def _ref_handles(values: Any) -> list[str]:
    if not isinstance(values, list):
        return []
    return [
        item["ref"]
        for item in values
        if isinstance(item, dict)
        and isinstance(item.get("ref"), str)
        and item.get("ref")
    ]


def _chunks(values: list[Any], size: int = BATCH_SIZE) -> Iterable[list[Any]]:
    for index in range(0, len(values), size):
        yield values[index : index + size]


def _norm(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(re.sub(r"[^a-z0-9]+", " ", value.casefold()).split())


def _confidence_label(value: Any) -> str | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return CONFIDENCE_LABELS.get(value)
    return None


def _name_display(name: dict[str, Any] | None) -> str:
    if not isinstance(name, dict):
        return ""
    parts: list[str] = []
    if name.get("first_name"):
        parts.append(str(name["first_name"]))
    for surname in name.get("surname_list") or []:
        if not isinstance(surname, dict):
            continue
        bits = [
            str(surname.get(key))
            for key in ("prefix", "surname", "connector")
            if surname.get(key)
        ]
        if bits:
            parts.append(" ".join(bits))
    if name.get("suffix"):
        parts.append(str(name["suffix"]))
    return " ".join(part for part in parts if part).strip()


def _address_display(address: dict[str, Any]) -> str:
    return ", ".join(
        str(address.get(key))
        for key in (
            "street",
            "locality",
            "city",
            "county",
            "state",
            "postal",
            "country",
        )
        if address.get(key)
    )


def _place_label(place: dict[str, Any] | None) -> str:
    if not isinstance(place, dict):
        return ""
    if place.get("title"):
        return str(place["title"])
    name = place.get("name")
    if isinstance(name, dict) and name.get("value"):
        return str(name["value"])
    if isinstance(name, str):
        return name
    return str(place.get("handle") or "")


def _note_text(note: dict[str, Any]) -> str:
    text = note.get("text")
    if isinstance(text, dict):
        text = text.get("string")
    return text if isinstance(text, str) else ""


def _date_parts(date: dict[str, Any]) -> list[int] | None:
    values = date.get("dateval")
    if not isinstance(values, list) or len(values) < 4:
        return None
    parts: list[int] = []
    for value in values[:8]:
        if isinstance(value, bool):
            parts.append(int(value))
        elif isinstance(value, int):
            parts.append(value)
        else:
            parts.append(0)
    return parts


def _component_interval(day: int, month: int, year: int) -> tuple[int, int] | None:
    if year <= 0:
        return None
    if month <= 0:
        return (year * 372, year * 372 + 12 * 31 + 31)
    if day <= 0:
        return (year * 372 + month * 31, year * 372 + month * 31 + 31)
    value = year * 372 + month * 31 + day
    return (value, value)


def _date_interval(date: dict[str, Any] | None) -> tuple[int, int] | None:
    if not isinstance(date, dict):
        return None
    parts = _date_parts(date)
    if parts is None:
        year = date.get("year")
        if isinstance(year, int) and year > 0:
            return (year * 372, year * 372 + 12 * 31 + 31)
        return None
    first = _component_interval(parts[0], parts[1], parts[2])
    if first is None:
        return None
    if len(parts) >= 8:
        second = _component_interval(parts[4], parts[5], parts[6])
        if second is not None:
            return (min(first[0], second[0]), max(first[1], second[1]))
    return first


def _is_full_date(date: dict[str, Any] | None) -> bool:
    if not isinstance(date, dict):
        return False
    parts = _date_parts(date)
    if parts is None or len(parts) >= 8:
        return False
    return parts[0] > 0 and parts[1] > 0 and parts[2] > 0


def _date_ordinal(date: dict[str, Any] | None) -> int | None:
    if not _is_full_date(date):
        return None
    assert isinstance(date, dict)
    parts = _date_parts(date)
    if parts is None:
        return None
    try:
        return date_class(parts[2], parts[1], parts[0]).toordinal()
    except ValueError:
        return None


def _date_year(date: dict[str, Any] | None) -> int | None:
    if not isinstance(date, dict):
        return None
    parts = _date_parts(date)
    if parts is not None and parts[2] > 0:
        return parts[2]
    year = date.get("year")
    if isinstance(year, int) and year > 0:
        return year
    text = date.get("text")
    if isinstance(text, str):
        match = re.search(r"(?<!\d)(\d{4})(?!\d)", text)
        if match:
            return int(match.group(1))
    return None


def _format_date_parts(day: int, month: int, year: int) -> str:
    if year <= 0:
        return ""
    if month <= 0:
        return f"{year:04d}"
    if day <= 0:
        return f"{year:04d}-{month:02d}"
    return f"{year:04d}-{month:02d}-{day:02d}"


def _date_display(date: dict[str, Any] | None) -> str:
    if not isinstance(date, dict):
        return ""
    text = date.get("text")
    if isinstance(text, str) and text.strip():
        return text.strip()
    parts = _date_parts(date)
    if parts is not None:
        first = _format_date_parts(parts[0], parts[1], parts[2])
        if len(parts) >= 8:
            second = _format_date_parts(parts[4], parts[5], parts[6])
            if first and second:
                return f"{first}/{second}"
        if first:
            return first
    year = date.get("year")
    if isinstance(year, int) and year > 0:
        return f"{year:04d}"
    return ""


def _date_present(date: dict[str, Any] | None) -> bool:
    return bool(_date_display(date))


def _dates_compatible(
    left: dict[str, Any] | None,
    right: dict[str, Any] | None,
    tolerance_days: int,
) -> bool:
    left_interval = _date_interval(left)
    right_interval = _date_interval(right)
    if left_interval is not None and right_interval is not None:
        if _is_full_date(left) and _is_full_date(right):
            left_sort = left.get("sortval") if isinstance(left, dict) else None
            right_sort = right.get("sortval") if isinstance(right, dict) else None
            if (
                isinstance(left_sort, int)
                and isinstance(right_sort, int)
                and left_sort > 0
                and right_sort > 0
            ):
                return abs(left_sort - right_sort) <= tolerance_days
            left_ordinal = _date_ordinal(left)
            right_ordinal = _date_ordinal(right)
            if left_ordinal is not None and right_ordinal is not None:
                return abs(left_ordinal - right_ordinal) <= tolerance_days
        return (
            max(left_interval[0], right_interval[0])
            <= min(left_interval[1], right_interval[1])
        )
    left_year = _date_year(left)
    right_year = _date_year(right)
    if left_year is not None and right_year is not None:
        return left_year == right_year
    left_text = _norm(_date_display(left))
    right_text = _norm(_date_display(right))
    if left_text and right_text:
        return left_text == right_text
    return False


def _places_same(
    left_handle: str | None,
    left_title: str | None,
    right_handle: str | None,
    right_title: str | None,
) -> bool:
    if left_handle and right_handle and left_handle == right_handle:
        return True
    left_norm = _norm(left_title)
    right_norm = _norm(right_title)
    return bool(left_norm and right_norm and left_norm == right_norm)


async def _fetch_one(
    ctx: Context, object_type: str, handle: str
) -> dict[str, Any]:
    path = f"/api/{OBJECT_PATHS[object_type]}/{quote(handle, safe='')}"
    payload = await client(ctx).get_json(path, params={"strip": "true"})
    if not isinstance(payload, dict):
        raise ToolError(f"Could not read {object_type} {handle}")
    return payload


async def _fetch_many(
    ctx: Context,
    object_type: str,
    handles: Iterable[Any],
    cap: int,
) -> tuple[list[dict[str, Any]], bool]:
    ordered = _dedupe(
        handle for handle in handles if isinstance(handle, str) and handle
    )
    truncated = len(ordered) > cap
    ordered = ordered[:cap]
    items: list[dict[str, Any]] = []
    for chunk in _chunks(ordered):
        payload = await client(ctx).get_list(
            f"/api/{OBJECT_PATHS[object_type]}/",
            params={
                "handles": ",".join(chunk),
                "page": 1,
                "pagesize": len(chunk),
                "strip": "true",
            },
        )
        batch = payload.get("items")
        if isinstance(batch, list):
            items.extend(item for item in batch if isinstance(item, dict))
    return items, truncated


def _source_summary(source: dict[str, Any]) -> dict[str, Any]:
    return {
        "handle": source.get("handle"),
        "gramps_id": source.get("gramps_id"),
        "title": source.get("title"),
        "author": source.get("author"),
        "pubinfo": source.get("pubinfo"),
        "repository_handles": [
            ref.get("ref")
            for ref in source.get("reporef_list") or []
            if isinstance(ref, dict) and ref.get("ref")
        ],
    }


def _citation_evidence(
    citation: dict[str, Any],
    source_map: dict[str, dict[str, Any]],
    attached_to: list[str],
) -> dict[str, Any]:
    source_handle = citation.get("source_handle")
    source = source_map.get(source_handle) if source_handle else None
    source_payload = _source_summary(source) if source is not None else None
    return {
        "citation_handle": citation.get("handle"),
        "citation_gramps_id": citation.get("gramps_id"),
        "page": citation.get("page"),
        "confidence": citation.get("confidence"),
        "confidence_label": _confidence_label(citation.get("confidence")),
        "citation_date": citation.get("date"),
        "source_handle": source_handle,
        "source": source_payload,
        "note_count": len(citation.get("note_list") or []),
        "media_count": len(citation.get("media_list") or []),
        "attached_to": sorted(set(attached_to)),
    }


def _add_spec(
    specs: list[dict[str, Any]],
    index: dict[str, int],
    *,
    fact_key: str,
    fact_type: str,
    label: str,
    value: Any,
    related: str | None,
    requires_citation: bool,
    citation_handles: Iterable[Any],
) -> None:
    handles = _dedupe(
        handle
        for handle in citation_handles
        if isinstance(handle, str) and handle
    )
    if fact_key in index:
        existing = specs[index[fact_key]]
        existing["_citation_handles"] = _dedupe(
            [*existing["_citation_handles"], *handles]
        )
        return
    index[fact_key] = len(specs)
    specs.append(
        {
            "fact_key": fact_key,
            "fact_type": fact_type,
            "label": label,
            "value": value,
            "related": related,
            "requires_citation": requires_citation,
            "_citation_handles": handles,
        }
    )


def _finalize_facts(
    specs: list[dict[str, Any]],
    citations: list[dict[str, Any]],
    source_map: dict[str, dict[str, Any]],
    truncated_citation_handles: set[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, dict[str, Any]]]:
    attached: dict[str, list[str]] = {}
    for spec in specs:
        for handle in spec["_citation_handles"]:
            attached.setdefault(handle, []).append(spec["fact_key"])
    citation_map: dict[str, dict[str, Any]] = {}
    for citation in citations:
        handle = citation.get("handle")
        if isinstance(handle, str) and handle:
            citation_map[handle] = _citation_evidence(
                citation, source_map, attached.get(handle, [])
            )
    facts: list[dict[str, Any]] = []
    for spec in specs:
        handles = spec["_citation_handles"]
        fact_citations = [
            citation_map[handle] for handle in handles if handle in citation_map
        ]
        missing = [
            handle
            for handle in handles
            if handle not in citation_map
            and handle not in truncated_citation_handles
        ]
        citations_truncated = any(
            handle in truncated_citation_handles for handle in handles
        )
        source_handles = _dedupe(
            citation.get("source_handle")
            for citation in fact_citations
            if citation.get("source_handle")
        )
        confidences: list[int] = []
        for citation in fact_citations:
            raw_confidence = citation.get("confidence")
            if isinstance(raw_confidence, int) and not isinstance(
                raw_confidence, bool
            ):
                confidences.append(raw_confidence)
        confidence = max(confidences) if confidences else None
        requires_citation = bool(spec["requires_citation"])
        if not requires_citation:
            evidence_status = "not_applicable"
        elif fact_citations or citations_truncated:
            evidence_status = "cited"
        else:
            evidence_status = "uncited"
        facts.append(
            {
                "fact_key": spec["fact_key"],
                "fact_type": spec["fact_type"],
                "label": spec["label"],
                "value": spec["value"],
                "related": spec["related"],
                "requires_citation": requires_citation,
                "evidence_status": evidence_status,
                "citation_count": len(fact_citations),
                "citations_truncated": citations_truncated,
                "missing_citation_handles": missing,
                "citations": fact_citations,
                "source_count": len(source_handles),
                "source_handles": source_handles,
                "confidence": confidence,
                "confidence_label": _confidence_label(confidence),
            }
        )
    return facts, list(citation_map.values()), citation_map


def _event_value(
    event: dict[str, Any], place_map: dict[str, dict[str, Any]]
) -> str:
    bits: list[str] = []
    date_text = _date_display(event.get("date"))
    if date_text:
        bits.append(date_text)
    place_handle = event.get("place")
    if place_handle:
        label = _place_label(place_map.get(place_handle))
        if label:
            bits.append(label)
    if not bits and event.get("description"):
        bits.append(str(event["description"]))
    return ", ".join(bits)


def _event_info(
    event: dict[str, Any],
    place_map: dict[str, dict[str, Any]],
    citation_handles: Iterable[Any],
    *,
    family_handle: str | None = None,
) -> dict[str, Any]:
    date = event.get("date") if isinstance(event.get("date"), dict) else None
    place_handle = event.get("place")
    return {
        "handle": event.get("handle"),
        "gramps_id": event.get("gramps_id"),
        "type": event.get("type"),
        "type_key": _norm(event.get("type")),
        "date": date,
        "date_value": _date_display(date) if _date_present(date) else None,
        "place_handle": place_handle,
        "place_value": (
            _place_label(place_map.get(place_handle)) if place_handle else None
        ),
        "fact_key": f"event:{event.get('handle')}",
        "citation_handles": _dedupe(
            handle
            for handle in citation_handles
            if isinstance(handle, str) and handle
        ),
        "family_handle": family_handle,
    }


async def _person_bundle(
    ctx: Context,
    handle: str,
    *,
    include_family: bool,
    include_notes: bool,
    include_media: bool,
    max_citations: int,
) -> dict[str, Any]:
    person = await _fetch_one(ctx, "person", handle)
    truncated = False

    own_event_handles = _dedupe(
        ref.get("ref")
        for ref in person.get("event_ref_list") or []
        if isinstance(ref, dict) and ref.get("ref")
    )
    family_handles = (
        _dedupe(person.get("family_list") or []) if include_family else []
    )
    parent_family_handles = (
        _dedupe(person.get("parent_family_list") or []) if include_family else []
    )

    families, families_truncated = await _fetch_many(
        ctx, "family", family_handles, MAX_FAMILIES
    )
    parent_families, parent_families_truncated = await _fetch_many(
        ctx, "family", parent_family_handles, MAX_FAMILIES
    )
    truncated = truncated or families_truncated or parent_families_truncated

    family_event_handles: list[str] = []
    for family in families:
        family_event_handles.extend(_ref_handles(family.get("event_ref_list")))
    event_handles = _dedupe([*own_event_handles, *family_event_handles])
    events, events_truncated = await _fetch_many(
        ctx, "event", event_handles, MAX_EVENTS
    )
    truncated = truncated or events_truncated
    event_map: dict[str, dict[str, Any]] = {
        str(event["handle"]): event
        for event in events
        if isinstance(event.get("handle"), str)
    }

    place_handles: list[str] = []
    for event in events:
        if event.get("place"):
            place_handles.append(event["place"])
    for lds in person.get("lds_ord_list") or []:
        if isinstance(lds, dict) and lds.get("place"):
            place_handles.append(lds["place"])
    places, places_truncated = await _fetch_many(
        ctx, "place", place_handles, MAX_PLACES
    )
    truncated = truncated or places_truncated
    place_map: dict[str, dict[str, Any]] = {
        str(place["handle"]): place
        for place in places
        if isinstance(place.get("handle"), str)
    }

    specs: list[dict[str, Any]] = []
    index: dict[str, int] = {}
    person_name = _name_display(person.get("primary_name"))
    _add_spec(
        specs,
        index,
        fact_key="person",
        fact_type="Person",
        label="Person",
        value=person_name or person.get("handle") or handle,
        related=None,
        requires_citation=True,
        citation_handles=person.get("citation_list") or [],
    )
    primary_name = person.get("primary_name")
    if isinstance(primary_name, dict):
        _add_spec(
            specs,
            index,
            fact_key="name:primary",
            fact_type="Name",
            label="Primary name",
            value=_name_display(primary_name),
            related=None,
            requires_citation=True,
            citation_handles=primary_name.get("citation_list") or [],
        )
    for position, name in enumerate(person.get("alternate_names") or []):
        if not isinstance(name, dict):
            continue
        _add_spec(
            specs,
            index,
            fact_key=f"name:alternate:{position}",
            fact_type="Name",
            label="Alternate name",
            value=_name_display(name),
            related=None,
            requires_citation=True,
            citation_handles=name.get("citation_list") or [],
        )
    gender = person.get("gender")
    gender_label = (
        GENDER_LABELS.get(gender, "unknown")
        if isinstance(gender, int) and not isinstance(gender, bool)
        else "unknown"
    )
    _add_spec(
        specs,
        index,
        fact_key="gender",
        fact_type="Gender",
        label="Gender",
        value=gender_label,
        related=None,
        requires_citation=False,
        citation_handles=[],
    )
    for position, attribute in enumerate(person.get("attribute_list") or []):
        if not isinstance(attribute, dict):
            continue
        _add_spec(
            specs,
            index,
            fact_key=f"attribute:{position}",
            fact_type="Attribute",
            label=str(attribute.get("type") or "Attribute"),
            value=attribute.get("value"),
            related=None,
            requires_citation=True,
            citation_handles=attribute.get("citation_list") or [],
        )
    for position, address in enumerate(person.get("address_list") or []):
        if not isinstance(address, dict):
            continue
        _add_spec(
            specs,
            index,
            fact_key=f"address:{position}",
            fact_type="Address",
            label="Address",
            value=_address_display(address),
            related=None,
            requires_citation=True,
            citation_handles=address.get("citation_list") or [],
        )

    event_infos: list[dict[str, Any]] = []
    for event_handle in own_event_handles:
        event_obj = event_map.get(event_handle)
        if event_obj is None:
            continue
        info = _event_info(
            event_obj, place_map, event_obj.get("citation_list") or []
        )
        event_infos.append(info)
        _add_spec(
            specs,
            index,
            fact_key=f"event:{event_handle}",
            fact_type=str(event_obj.get("type") or "Event"),
            label=str(event_obj.get("type") or "Event"),
            value=_event_value(event_obj, place_map),
            related=event_handle,
            requires_citation=True,
            citation_handles=event_obj.get("citation_list") or [],
        )

    family_event_infos: list[dict[str, Any]] = []
    for family in families:
        family_handle = family.get("handle")
        if not isinstance(family_handle, str):
            continue
        family_citations = family.get("citation_list") or []
        _add_spec(
            specs,
            index,
            fact_key=f"family:{family_handle}",
            fact_type="Family",
            label="Family",
            value=family.get("type") or "Family",
            related=family_handle,
            requires_citation=True,
            citation_handles=family_citations,
        )
        for ref in family.get("event_ref_list") or []:
            if not isinstance(ref, dict) or not ref.get("ref"):
                continue
            event_obj = event_map.get(ref["ref"])
            if event_obj is None:
                continue
            combined = _dedupe(
                [*(event_obj.get("citation_list") or []), *family_citations]
            )
            info = _event_info(
                event_obj, place_map, combined, family_handle=family_handle
            )
            family_event_infos.append(info)
            _add_spec(
                specs,
                index,
                fact_key=f"event:{ref['ref']}",
                fact_type=str(event_obj.get("type") or "Event"),
                label=str(event_obj.get("type") or "Event"),
                value=_event_value(event_obj, place_map),
                related=ref["ref"],
                requires_citation=True,
                citation_handles=combined,
            )
        for child_ref in family.get("child_ref_list") or []:
            if not isinstance(child_ref, dict) or not child_ref.get("ref"):
                continue
            combined = _dedupe(
                [*(child_ref.get("citation_list") or []), *family_citations]
            )
            _add_spec(
                specs,
                index,
                fact_key=f"child:{child_ref['ref']}",
                fact_type="Child",
                label="Child",
                value=child_ref["ref"],
                related=child_ref["ref"],
                requires_citation=True,
                citation_handles=combined,
            )

    for family in parent_families:
        family_handle = family.get("handle")
        if not isinstance(family_handle, str):
            continue
        family_citations = family.get("citation_list") or []
        matching_refs = [
            ref
            for ref in family.get("child_ref_list") or []
            if isinstance(ref, dict) and ref.get("ref") == handle
        ]
        child_citations: list[str] = []
        for ref in matching_refs:
            child_citations.extend(ref.get("citation_list") or [])
        combined = _dedupe([*child_citations, *family_citations])
        parents = _dedupe(
            [family.get("father_handle"), family.get("mother_handle")]
        )
        _add_spec(
            specs,
            index,
            fact_key=f"parent_family:{family_handle}",
            fact_type="ParentFamily",
            label="Parents",
            value=" / ".join(str(parent) for parent in parents),
            related=family_handle,
            requires_citation=True,
            citation_handles=combined,
        )

    for position, lds in enumerate(person.get("lds_ord_list") or []):
        if not isinstance(lds, dict):
            continue
        bits = []
        if lds.get("type") is not None:
            bits.append(f"type {lds['type']}")
        if lds.get("status") is not None:
            bits.append(f"status {lds['status']}")
        if lds.get("temple"):
            bits.append(str(lds["temple"]))
        _add_spec(
            specs,
            index,
            fact_key=f"lds:{position}",
            fact_type="LDS",
            label="LDS ordinance",
            value=", ".join(bits),
            related=lds.get("famc"),
            requires_citation=True,
            citation_handles=lds.get("citation_list") or [],
        )
    for position, association in enumerate(person.get("person_ref_list") or []):
        if not isinstance(association, dict):
            continue
        _add_spec(
            specs,
            index,
            fact_key=f"association:{position}",
            fact_type="Association",
            label=str(association.get("rel") or "Association"),
            value=association.get("ref"),
            related=association.get("ref"),
            requires_citation=True,
            citation_handles=association.get("citation_list") or [],
        )
    if include_media:
        for position, media_ref in enumerate(person.get("media_list") or []):
            if not isinstance(media_ref, dict):
                continue
            _add_spec(
                specs,
                index,
                fact_key=f"media:{position}",
                fact_type="Media",
                label="Media",
                value=media_ref.get("ref"),
                related=media_ref.get("ref"),
                requires_citation=True,
                citation_handles=media_ref.get("citation_list") or [],
            )

    citation_handles = _dedupe(
        handle for spec in specs for handle in spec["_citation_handles"]
    )
    citations, citations_truncated = await _fetch_many(
        ctx, "citation", citation_handles, max_citations
    )
    truncated = truncated or citations_truncated
    truncated_citation_handles = set(citation_handles[max_citations:])
    source_handles = _dedupe(
        citation.get("source_handle")
        for citation in citations
        if citation.get("source_handle")
    )
    sources, sources_truncated = await _fetch_many(
        ctx, "source", source_handles, MAX_SOURCES
    )
    truncated = truncated or sources_truncated
    source_map: dict[str, dict[str, Any]] = {
        str(source["handle"]): source
        for source in sources
        if isinstance(source.get("handle"), str)
    }

    note_handles: list[str] = []
    media_handles: list[str] = []
    if include_notes:
        note_handles.extend(person.get("note_list") or [])
        for name in [primary_name, *(person.get("alternate_names") or [])]:
            if isinstance(name, dict):
                note_handles.extend(name.get("note_list") or [])
        for key in ("attribute_list", "address_list", "lds_ord_list"):
            for item in person.get(key) or []:
                if isinstance(item, dict):
                    note_handles.extend(item.get("note_list") or [])
        for item in person.get("person_ref_list") or []:
            if isinstance(item, dict):
                note_handles.extend(item.get("note_list") or [])
        for event in events:
            note_handles.extend(event.get("note_list") or [])
        for family in [*families, *parent_families]:
            note_handles.extend(family.get("note_list") or [])
            for ref in family.get("child_ref_list") or []:
                if isinstance(ref, dict):
                    note_handles.extend(ref.get("note_list") or [])
        for citation in citations:
            note_handles.extend(citation.get("note_list") or [])
        for source in sources:
            note_handles.extend(source.get("note_list") or [])
        for place in places:
            note_handles.extend(place.get("note_list") or [])
    if include_media:
        media_handles.extend(_ref_handles(person.get("media_list")))
        for event in events:
            media_handles.extend(_ref_handles(event.get("media_list")))
        for family in [*families, *parent_families]:
            media_handles.extend(_ref_handles(family.get("media_list")))
        for citation in citations:
            media_handles.extend(_ref_handles(citation.get("media_list")))
        for source in sources:
            media_handles.extend(_ref_handles(source.get("media_list")))
        for place in places:
            media_handles.extend(_ref_handles(place.get("media_list")))
    notes: list[dict[str, Any]] = []
    media: list[dict[str, Any]] = []
    if include_notes:
        notes, notes_truncated = await _fetch_many(
            ctx, "note", note_handles, MAX_NOTES
        )
        truncated = truncated or notes_truncated
    if include_media:
        media, media_truncated = await _fetch_many(
            ctx, "media", media_handles, MAX_MEDIA
        )
        truncated = truncated or media_truncated

    facts, citation_list, citation_map = _finalize_facts(
        specs, citations, source_map, truncated_citation_handles
    )
    person_summary = {
        "handle": person.get("handle") or handle,
        "gramps_id": person.get("gramps_id"),
        "name": person_name,
    }
    return {
        "person": person,
        "person_summary": person_summary,
        "facts": facts,
        "citations": citation_list,
        "citation_map": citation_map,
        "sources": [_source_summary(source) for source in sources],
        "notes": notes,
        "media": media,
        "event_infos": event_infos,
        "family_event_infos": family_event_infos,
        "families": families,
        "parent_families": parent_families,
        "place_map": place_map,
        "truncated": truncated,
    }


def _fact_matches(fact: dict[str, Any], key: str) -> bool:
    fact_key = str(fact.get("fact_key") or "")
    if fact_key == key or fact_key.casefold() == key.casefold():
        return True
    lower = key.casefold()
    if str(fact.get("fact_type") or "").casefold() == lower:
        return True
    if lower in {"name", "primary_name", "primary name"} and fact_key == "name:primary":
        return True
    if lower in {"alternate_name", "alternate name"} and fact_key.startswith(
        "name:alternate:"
    ):
        return True
    prefixes = {
        "event": "event:",
        "family": "family:",
        "parent_family": "parent_family:",
        "child": "child:",
        "attribute": "attribute:",
        "address": "address:",
        "media": "media:",
        "lds": "lds:",
        "association": "association:",
    }
    if lower in prefixes and fact_key.startswith(prefixes[lower]):
        return True
    if lower == "family" and fact_key.startswith("parent_family:"):
        return True
    return False


def _filter_facts(
    facts: list[dict[str, Any]], fact_key: str | None
) -> list[dict[str, Any]]:
    if fact_key is None:
        return facts
    return [fact for fact in facts if _fact_matches(fact, fact_key)]


async def _family_bundle(
    ctx: Context, handle: str, *, max_citations: int
) -> dict[str, Any]:
    family = await _fetch_one(ctx, "family", handle)
    truncated = False
    family_citations = family.get("citation_list") or []
    event_handles = _dedupe(
        ref.get("ref")
        for ref in family.get("event_ref_list") or []
        if isinstance(ref, dict) and ref.get("ref")
    )
    events, events_truncated = await _fetch_many(
        ctx, "event", event_handles, MAX_EVENTS
    )
    truncated = truncated or events_truncated
    place_handles = [event.get("place") for event in events if event.get("place")]
    places, places_truncated = await _fetch_many(
        ctx, "place", place_handles, MAX_PLACES
    )
    truncated = truncated or places_truncated
    place_map: dict[str, dict[str, Any]] = {
        str(place["handle"]): place
        for place in places
        if isinstance(place.get("handle"), str)
    }
    event_map: dict[str, dict[str, Any]] = {
        str(event["handle"]): event
        for event in events
        if isinstance(event.get("handle"), str)
    }

    specs: list[dict[str, Any]] = []
    index: dict[str, int] = {}
    _add_spec(
        specs,
        index,
        fact_key=f"family:{handle}",
        fact_type="Family",
        label="Family",
        value=family.get("type") or "Family",
        related=handle,
        requires_citation=True,
        citation_handles=family_citations,
    )
    for ref in family.get("event_ref_list") or []:
        if not isinstance(ref, dict) or not ref.get("ref"):
            continue
        event = event_map.get(ref["ref"])
        if event is None:
            continue
        combined = _dedupe(
            [*(event.get("citation_list") or []), *family_citations]
        )
        _add_spec(
            specs,
            index,
            fact_key=f"event:{ref['ref']}",
            fact_type=str(event.get("type") or "Event"),
            label=str(event.get("type") or "Event"),
            value=_event_value(event, place_map),
            related=ref["ref"],
            requires_citation=True,
            citation_handles=combined,
        )
    for child_ref in family.get("child_ref_list") or []:
        if not isinstance(child_ref, dict) or not child_ref.get("ref"):
            continue
        combined = _dedupe(
            [*(child_ref.get("citation_list") or []), *family_citations]
        )
        _add_spec(
            specs,
            index,
            fact_key=f"child:{child_ref['ref']}",
            fact_type="Child",
            label="Child",
            value=child_ref["ref"],
            related=child_ref["ref"],
            requires_citation=True,
            citation_handles=combined,
        )
    for position, attribute in enumerate(family.get("attribute_list") or []):
        if not isinstance(attribute, dict):
            continue
        _add_spec(
            specs,
            index,
            fact_key=f"attribute:{position}",
            fact_type="Attribute",
            label=str(attribute.get("type") or "Attribute"),
            value=attribute.get("value"),
            related=None,
            requires_citation=True,
            citation_handles=attribute.get("citation_list") or [],
        )
    for position, lds in enumerate(family.get("lds_ord_list") or []):
        if not isinstance(lds, dict):
            continue
        _add_spec(
            specs,
            index,
            fact_key=f"lds:{position}",
            fact_type="LDS",
            label="LDS ordinance",
            value=f"type {lds.get('type')}, status {lds.get('status')}",
            related=lds.get("famc"),
            requires_citation=True,
            citation_handles=lds.get("citation_list") or [],
        )
    for position, media_ref in enumerate(family.get("media_list") or []):
        if not isinstance(media_ref, dict):
            continue
        _add_spec(
            specs,
            index,
            fact_key=f"media:{position}",
            fact_type="Media",
            label="Media",
            value=media_ref.get("ref"),
            related=media_ref.get("ref"),
            requires_citation=True,
            citation_handles=media_ref.get("citation_list") or [],
        )
    citation_handles = _dedupe(
        handle for spec in specs for handle in spec["_citation_handles"]
    )
    citations, citations_truncated = await _fetch_many(
        ctx, "citation", citation_handles, max_citations
    )
    truncated = truncated or citations_truncated
    truncated_citation_handles = set(citation_handles[max_citations:])
    source_handles = _dedupe(
        citation.get("source_handle")
        for citation in citations
        if citation.get("source_handle")
    )
    sources, sources_truncated = await _fetch_many(
        ctx, "source", source_handles, MAX_SOURCES
    )
    truncated = truncated or sources_truncated
    source_map: dict[str, dict[str, Any]] = {
        str(source["handle"]): source
        for source in sources
        if isinstance(source.get("handle"), str)
    }
    facts, citation_list, citation_map = _finalize_facts(
        specs, citations, source_map, truncated_citation_handles
    )
    return {
        "object": family,
        "object_summary": {
            "handle": family.get("handle") or handle,
            "gramps_id": family.get("gramps_id"),
        },
        "facts": facts,
        "citations": citation_list,
        "citation_map": citation_map,
        "sources": [_source_summary(source) for source in sources],
        "truncated": truncated,
    }


async def _event_bundle(
    ctx: Context, handle: str, *, max_citations: int
) -> dict[str, Any]:
    event = await _fetch_one(ctx, "event", handle)
    truncated = False
    place_map: dict[str, dict[str, Any]] = {}
    if event.get("place"):
        places, places_truncated = await _fetch_many(
            ctx, "place", [event["place"]], MAX_PLACES
        )
        truncated = truncated or places_truncated
        place_map = {
            str(place["handle"]): place
            for place in places
            if isinstance(place.get("handle"), str)
        }
    specs: list[dict[str, Any]] = []
    index: dict[str, int] = {}
    _add_spec(
        specs,
        index,
        fact_key=f"event:{handle}",
        fact_type=str(event.get("type") or "Event"),
        label=str(event.get("type") or "Event"),
        value=_event_value(event, place_map),
        related=handle,
        requires_citation=True,
        citation_handles=event.get("citation_list") or [],
    )
    for position, attribute in enumerate(event.get("attribute_list") or []):
        if not isinstance(attribute, dict):
            continue
        _add_spec(
            specs,
            index,
            fact_key=f"attribute:{position}",
            fact_type="Attribute",
            label=str(attribute.get("type") or "Attribute"),
            value=attribute.get("value"),
            related=None,
            requires_citation=True,
            citation_handles=attribute.get("citation_list") or [],
        )
    for position, media_ref in enumerate(event.get("media_list") or []):
        if not isinstance(media_ref, dict):
            continue
        _add_spec(
            specs,
            index,
            fact_key=f"media:{position}",
            fact_type="Media",
            label="Media",
            value=media_ref.get("ref"),
            related=media_ref.get("ref"),
            requires_citation=True,
            citation_handles=media_ref.get("citation_list") or [],
        )
    citation_handles = _dedupe(
        handle for spec in specs for handle in spec["_citation_handles"]
    )
    citations, citations_truncated = await _fetch_many(
        ctx, "citation", citation_handles, max_citations
    )
    truncated = truncated or citations_truncated
    truncated_citation_handles = set(citation_handles[max_citations:])
    source_handles = _dedupe(
        citation.get("source_handle")
        for citation in citations
        if citation.get("source_handle")
    )
    sources, sources_truncated = await _fetch_many(
        ctx, "source", source_handles, MAX_SOURCES
    )
    truncated = truncated or sources_truncated
    source_map: dict[str, dict[str, Any]] = {
        str(source["handle"]): source
        for source in sources
        if isinstance(source.get("handle"), str)
    }
    facts, citation_list, citation_map = _finalize_facts(
        specs, citations, source_map, truncated_citation_handles
    )
    return {
        "object": event,
        "object_summary": {
            "handle": event.get("handle") or handle,
            "gramps_id": event.get("gramps_id"),
        },
        "facts": facts,
        "citations": citation_list,
        "citation_map": citation_map,
        "sources": [_source_summary(source) for source in sources],
        "truncated": truncated,
    }


async def _place_bundle(
    ctx: Context, handle: str, *, max_citations: int
) -> dict[str, Any]:
    place = await _fetch_one(ctx, "place", handle)
    specs: list[dict[str, Any]] = []
    index: dict[str, int] = {}
    _add_spec(
        specs,
        index,
        fact_key="place",
        fact_type="Place",
        label="Place",
        value=_place_label(place),
        related=handle,
        requires_citation=True,
        citation_handles=place.get("citation_list") or [],
    )
    for position, media_ref in enumerate(place.get("media_list") or []):
        if not isinstance(media_ref, dict):
            continue
        _add_spec(
            specs,
            index,
            fact_key=f"media:{position}",
            fact_type="Media",
            label="Media",
            value=media_ref.get("ref"),
            related=media_ref.get("ref"),
            requires_citation=True,
            citation_handles=media_ref.get("citation_list") or [],
        )
    citation_handles = _dedupe(
        handle for spec in specs for handle in spec["_citation_handles"]
    )
    citations, citations_truncated = await _fetch_many(
        ctx, "citation", citation_handles, max_citations
    )
    truncated_citation_handles = set(citation_handles[max_citations:])
    source_handles = _dedupe(
        citation.get("source_handle")
        for citation in citations
        if citation.get("source_handle")
    )
    sources, sources_truncated = await _fetch_many(
        ctx, "source", source_handles, MAX_SOURCES
    )
    source_map: dict[str, dict[str, Any]] = {
        str(source["handle"]): source
        for source in sources
        if isinstance(source.get("handle"), str)
    }
    facts, citation_list, citation_map = _finalize_facts(
        specs, citations, source_map, truncated_citation_handles
    )
    return {
        "object": place,
        "object_summary": {
            "handle": place.get("handle") or handle,
            "gramps_id": place.get("gramps_id"),
        },
        "facts": facts,
        "citations": citation_list,
        "citation_map": citation_map,
        "sources": [_source_summary(source) for source in sources],
        "truncated": citations_truncated or sources_truncated,
    }


async def gramps_get_person_evidence(
    ctx: Context,
    handle: Handle,
    include_family: bool = True,
    include_notes: bool = True,
    include_media: bool = False,
    max_citations: Annotated[int, Field(ge=1, le=500)] = 100,
) -> dict[str, Any]:
    """Collect a person's facts with their supporting citations and sources.

    Each fact is keyed (for example ``event:<handle>`` or ``name:primary``)
    and reports whether it is cited, which citations support it, and which
    sources those citations reference. Family events inherit family
    citations; parent-family facts use the matching child reference.
    """

    bundle = await _person_bundle(
        ctx,
        handle,
        include_family=include_family,
        include_notes=include_notes,
        include_media=include_media,
        max_citations=max_citations,
    )
    return {
        "person": bundle["person_summary"],
        "facts": bundle["facts"],
        "citations": bundle["citations"],
        "sources": bundle["sources"],
        "notes": bundle["notes"],
        "media": bundle["media"],
        "totals": {
            "facts": len(bundle["facts"]),
            "citations": len(bundle["citations"]),
            "sources": len(bundle["sources"]),
            "notes": len(bundle["notes"]),
            "media": len(bundle["media"]),
        },
        "truncated": bundle["truncated"],
    }


async def gramps_get_fact_evidence(
    ctx: Context,
    object_type: EvidenceObjectType,
    handle: Handle,
    fact_key: Annotated[str | None, Field(min_length=1, max_length=200)] = None,
    max_citations: Annotated[int, Field(ge=1, le=500)] = 100,
) -> dict[str, Any]:
    """Return evidence for one object, optionally filtered to a single fact.

    ``fact_key`` accepts an exact key such as ``event:abc123`` or an alias
    such as ``birth``, ``name``, or ``marriage``.
    """

    if object_type == "person":
        bundle = await _person_bundle(
            ctx,
            handle,
            include_family=True,
            include_notes=False,
            include_media=True,
            max_citations=max_citations,
        )
        summary = bundle["person_summary"]
    elif object_type == "family":
        bundle = await _family_bundle(ctx, handle, max_citations=max_citations)
        summary = bundle["object_summary"]
    elif object_type == "event":
        bundle = await _event_bundle(ctx, handle, max_citations=max_citations)
        summary = bundle["object_summary"]
    else:
        bundle = await _place_bundle(ctx, handle, max_citations=max_citations)
        summary = bundle["object_summary"]
    facts = _filter_facts(bundle["facts"], fact_key)
    return {
        "object_type": object_type,
        "handle": handle,
        "object": summary,
        "fact_key": fact_key,
        "count": len(facts),
        "facts": facts,
        "citations": bundle["citations"],
        "sources": bundle["sources"],
        "truncated": bundle["truncated"],
    }


def _conflict_assertions(
    infos: list[dict[str, Any]],
    citation_map: dict[str, dict[str, Any]],
    value_key: str,
) -> list[dict[str, Any]]:
    assertions = []
    for info in infos:
        citations = [
            citation_map[handle]
            for handle in info["citation_handles"]
            if handle in citation_map
        ]
        source_handles = _dedupe(
            citation.get("source_handle")
            for citation in citations
            if citation.get("source_handle")
        )
        assertions.append(
            {
                "event_handle": info["handle"],
                "event_gramps_id": info["gramps_id"],
                "fact_key": info["fact_key"],
                "value": info[value_key],
                "citation_count": len(citations),
                "citations": citations,
                "source_handles": source_handles,
            }
        )
    return assertions


def _conflicts_for_group(
    infos: list[dict[str, Any]],
    allowed_types: set[str],
    *,
    scope: str,
    family_handle: str | None,
    citation_map: dict[str, dict[str, Any]],
    tolerance_days: int,
) -> list[dict[str, Any]]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for info in infos:
        if info["type_key"] in allowed_types:
            groups.setdefault(info["type_key"], []).append(info)
    conflicts: list[dict[str, Any]] = []
    for type_key, group in groups.items():
        if len(group) < 2:
            continue
        event_type = str(group[0].get("type") or type_key.title())
        with_dates = [info for info in group if info.get("date_value")]
        date_conflict = len(with_dates) >= 2 and any(
            not _dates_compatible(
                left.get("date"), right.get("date"), tolerance_days
            )
            for index, left in enumerate(with_dates)
            for right in with_dates[index + 1 :]
        )
        if date_conflict:
            values = _dedupe(info["date_value"] for info in with_dates)
            conflicts.append(
                {
                    "conflict_key": (
                        f"{scope}:{family_handle}:{type_key}:date"
                        if family_handle
                        else f"{scope}:{type_key}:date"
                    ),
                    "scope": scope,
                    **(
                        {"family_handle": family_handle}
                        if family_handle
                        else {}
                    ),
                    "event_type": event_type,
                    "dimension": "date",
                    "reason": (
                        f"Conflicting {event_type} dates: {', '.join(values)}"
                    ),
                    "severity": "conflict",
                    "fact_keys": [info["fact_key"] for info in with_dates],
                    "distinct_values": values,
                    "assertions": _conflict_assertions(
                        with_dates, citation_map, "date_value"
                    ),
                }
            )
        with_places = [info for info in group if info.get("place_value")]
        place_conflict = len(with_places) >= 2 and any(
            not _places_same(
                left.get("place_handle"),
                left.get("place_value"),
                right.get("place_handle"),
                right.get("place_value"),
            )
            for index, left in enumerate(with_places)
            for right in with_places[index + 1 :]
        )
        if place_conflict:
            values = _dedupe(info["place_value"] for info in with_places)
            conflicts.append(
                {
                    "conflict_key": (
                        f"{scope}:{family_handle}:{type_key}:place"
                        if family_handle
                        else f"{scope}:{type_key}:place"
                    ),
                    "scope": scope,
                    **(
                        {"family_handle": family_handle}
                        if family_handle
                        else {}
                    ),
                    "event_type": event_type,
                    "dimension": "place",
                    "reason": (
                        f"Conflicting {event_type} places: {', '.join(values)}"
                    ),
                    "severity": "conflict",
                    "fact_keys": [info["fact_key"] for info in with_places],
                    "distinct_values": values,
                    "assertions": _conflict_assertions(
                        with_places, citation_map, "place_value"
                    ),
                }
            )
    return conflicts


async def gramps_find_evidence_conflicts(
    ctx: Context,
    handle: Handle,
    include_family: bool = True,
    date_tolerance_days: Annotated[int, Field(ge=0, le=3660)] = 0,
    max_citations: Annotated[int, Field(ge=1, le=500)] = 100,
) -> dict[str, Any]:
    """Find incompatible dates or places for repeated vital event types.

    Only event types that should normally be unique are compared: birth,
    death, baptism, christening, burial, and cremation for a person, plus
    marriage, divorce, and annulment for each family. Missing values are
    research gaps, not conflicts.
    """

    bundle = await _person_bundle(
        ctx,
        handle,
        include_family=include_family,
        include_notes=False,
        include_media=False,
        max_citations=max_citations,
    )
    conflicts = _conflicts_for_group(
        bundle["event_infos"],
        PERSON_CONFLICT_TYPES,
        scope="person",
        family_handle=None,
        citation_map=bundle["citation_map"],
        tolerance_days=date_tolerance_days,
    )
    if include_family:
        for family in bundle["families"]:
            family_handle = family.get("handle")
            if not isinstance(family_handle, str):
                continue
            infos = [
                info
                for info in bundle["family_event_infos"]
                if info.get("family_handle") == family_handle
            ]
            conflicts.extend(
                _conflicts_for_group(
                    infos,
                    FAMILY_CONFLICT_TYPES,
                    scope="family",
                    family_handle=family_handle,
                    citation_map=bundle["citation_map"],
                    tolerance_days=date_tolerance_days,
                )
            )
    return {
        "handle": handle,
        "count": len(conflicts),
        "conflicts": conflicts,
        "truncated": bundle["truncated"],
    }


async def _related_note_handles(
    ctx: Context, object_type: str, obj: dict[str, Any]
) -> list[str]:
    handles: list[str] = []
    if object_type == "person":
        for name in [
            obj.get("primary_name"),
            *(obj.get("alternate_names") or []),
        ]:
            if isinstance(name, dict):
                handles.extend(name.get("note_list") or [])
        for key in (
            "attribute_list",
            "address_list",
            "lds_ord_list",
            "person_ref_list",
            "media_list",
        ):
            for item in obj.get(key) or []:
                if isinstance(item, dict):
                    handles.extend(item.get("note_list") or [])
        event_handles = [
            ref.get("ref")
            for ref in obj.get("event_ref_list") or []
            if isinstance(ref, dict) and ref.get("ref")
        ]
        events, _ = await _fetch_many(ctx, "event", event_handles, MAX_EVENTS)
        for event in events:
            handles.extend(event.get("note_list") or [])
        family_handles = _dedupe(
            [
                *(obj.get("family_list") or []),
                *(obj.get("parent_family_list") or []),
            ]
        )
        families, _ = await _fetch_many(
            ctx, "family", family_handles, MAX_FAMILIES
        )
        family_event_handles: list[str] = []
        for family in families:
            handles.extend(family.get("note_list") or [])
            for ref in family.get("child_ref_list") or []:
                if isinstance(ref, dict):
                    handles.extend(ref.get("note_list") or [])
            family_event_handles.extend(
                _ref_handles(family.get("event_ref_list"))
            )
        family_events, _ = await _fetch_many(
            ctx, "event", family_event_handles, MAX_EVENTS
        )
        for event in family_events:
            handles.extend(event.get("note_list") or [])
    elif object_type == "family":
        for key in ("attribute_list", "lds_ord_list", "media_list"):
            for item in obj.get(key) or []:
                if isinstance(item, dict):
                    handles.extend(item.get("note_list") or [])
        for ref in obj.get("child_ref_list") or []:
            if isinstance(ref, dict):
                handles.extend(ref.get("note_list") or [])
        event_handles = [
            ref.get("ref")
            for ref in obj.get("event_ref_list") or []
            if isinstance(ref, dict) and ref.get("ref")
        ]
        events, _ = await _fetch_many(ctx, "event", event_handles, MAX_EVENTS)
        for event in events:
            handles.extend(event.get("note_list") or [])
    elif object_type in {"event", "place", "source", "citation"}:
        for key in ("attribute_list", "media_list"):
            for item in obj.get(key) or []:
                if isinstance(item, dict):
                    handles.extend(item.get("note_list") or [])
    return handles


async def _collect_research_entries(
    ctx: Context,
    object_type: str,
    handle: str,
    *,
    include_related: bool,
    limit: int,
) -> dict[str, Any]:
    obj = await _fetch_one(ctx, object_type, handle)
    note_handles = list(obj.get("note_list") or [])
    if include_related:
        note_handles.extend(await _related_note_handles(ctx, object_type, obj))
    note_handles = _dedupe(note_handles)
    notes, notes_truncated = await _fetch_many(
        ctx, "note", note_handles, MAX_NOTES
    )
    entries: list[dict[str, Any]] = []
    malformed: list[dict[str, Any]] = []
    for note in notes:
        text = _note_text(note)
        if MARKER not in text:
            continue
        try:
            entry = parse_entry(text)
        except ValueError as exc:
            malformed.append(
                {
                    "note_handle": note.get("handle"),
                    "note_gramps_id": note.get("gramps_id"),
                    "error": str(exc),
                }
            )
            continue
        entry = dict(entry)
        entry["note_handle"] = note.get("handle")
        entry["note_gramps_id"] = note.get("gramps_id")
        entries.append(entry)
    entries.sort(key=lambda entry: str(entry.get("created_at") or ""), reverse=True)
    total = len(entries)
    return {
        "entries": entries[:limit],
        "count": total,
        "malformed": malformed,
        "notes_scanned": len(notes),
        "truncated": notes_truncated or total > limit,
    }


async def gramps_get_research_log(
    ctx: Context,
    object_type: ResearchLogObjectType,
    handle: Handle,
    include_related: bool = False,
    limit: Annotated[int, Field(ge=1, le=200)] = 50,
) -> dict[str, Any]:
    """Read research-log entries stored in notes attached to an object."""

    result = await _collect_research_entries(
        ctx,
        object_type,
        handle,
        include_related=include_related,
        limit=limit,
    )
    return {
        "object_type": object_type,
        "handle": handle,
        "count": result["count"],
        "entries": result["entries"],
        "malformed": result["malformed"],
        "notes_scanned": result["notes_scanned"],
        "truncated": result["truncated"],
    }


async def gramps_list_research_logs(
    ctx: Context,
    page: Annotated[int, Field(ge=1, le=10000)] = 1,
    pagesize: Annotated[int, Field(ge=1, le=100)] = 50,
    max_scan: Annotated[int, Field(ge=1, le=5000)] = 500,
    result: Literal["found", "not_found", "inconclusive", "partial"] | None = None,
) -> dict[str, Any]:
    """Scan notes for research-log entries, newest first.

    At most ``max_scan`` notes are read. ``result`` filters by the outcome
    recorded in the entry.
    """

    entries: list[dict[str, Any]] = []
    malformed: list[dict[str, Any]] = []
    scanned = 0
    total_notes: int | None = None
    current_page = 1
    while scanned < max_scan:
        page_size = min(100, max_scan - scanned)
        payload = await client(ctx).get_list(
            "/api/notes/",
            params={
                "page": current_page,
                "pagesize": page_size,
                "strip": "true",
            },
        )
        batch = payload.get("items")
        if not isinstance(batch, list) or not batch:
            break
        if isinstance(payload.get("total"), int):
            total_notes = payload["total"]
        for note in batch:
            if not isinstance(note, dict):
                continue
            text = _note_text(note)
            if MARKER not in text:
                continue
            try:
                entry = parse_entry(text)
            except ValueError as exc:
                malformed.append(
                    {
                        "note_handle": note.get("handle"),
                        "note_gramps_id": note.get("gramps_id"),
                        "error": str(exc),
                    }
                )
                continue
            if result is not None and entry.get("result") != result:
                continue
            entry = dict(entry)
            entry["note_handle"] = note.get("handle")
            entry["note_gramps_id"] = note.get("gramps_id")
            entries.append(entry)
        scanned += len(batch)
        if total_notes is not None and scanned >= total_notes:
            break
        if len(batch) < page_size:
            break
        current_page += 1
    entries.sort(key=lambda entry: str(entry.get("created_at") or ""), reverse=True)
    start = (page - 1) * pagesize
    page_entries = entries[start : start + pagesize]
    if total_notes is not None:
        has_more_notes = scanned < total_notes
    else:
        has_more_notes = scanned >= max_scan
    return {
        "page": page,
        "pagesize": pagesize,
        "result": result,
        "count": len(page_entries),
        "total": len(entries),
        "scanned": scanned,
        "entries": page_entries,
        "malformed": malformed,
        "truncated": bool(has_more_notes and scanned >= max_scan),
    }


def _gap(
    gap_type: str,
    severity: str,
    *,
    fact_key: str | None = None,
    message: str | None = None,
) -> dict[str, Any]:
    return {
        "type": gap_type,
        "gap": gap_type,
        "severity": severity,
        "fact_key": fact_key,
        "message": message or gap_type.replace("_", " "),
    }


def _research_gaps(
    person: dict[str, Any],
    facts: list[dict[str, Any]],
    citations: list[dict[str, Any]],
    conflicts: list[dict[str, Any]],
    event_infos: list[dict[str, Any]],
    living: bool | None,
    research_entries: list[dict[str, Any]],
    *,
    include_research_log: bool,
) -> tuple[list[dict[str, Any]], bool]:
    gaps: list[dict[str, Any]] = []
    births = [info for info in event_infos if info["type_key"] == "birth"]
    deaths = [info for info in event_infos if info["type_key"] == "death"]
    if not births:
        gaps.append(_gap("missing_birth", "high", message="No birth event"))
    if not deaths and living is not True:
        gaps.append(_gap("missing_death", "low", message="No death event"))
    if not person.get("parent_family_list"):
        gaps.append(
            _gap("missing_parents", "medium", message="No parent family")
        )
    for info in births:
        if not info.get("date_value"):
            gaps.append(
                _gap(
                    "missing_birth_date",
                    "medium",
                    fact_key=info["fact_key"],
                    message="Birth event has no date",
                )
            )
        if not info.get("place_value"):
            gaps.append(
                _gap(
                    "missing_birth_place",
                    "low",
                    fact_key=info["fact_key"],
                    message="Birth event has no place",
                )
            )
    for info in deaths:
        if not info.get("date_value"):
            gaps.append(
                _gap(
                    "missing_death_date",
                    "medium",
                    fact_key=info["fact_key"],
                    message="Death event has no date",
                )
            )
        if not info.get("place_value"):
            gaps.append(
                _gap(
                    "missing_death_place",
                    "low",
                    fact_key=info["fact_key"],
                    message="Death event has no place",
                )
            )
    for fact in facts:
        if fact["requires_citation"] and fact["evidence_status"] == "uncited":
            gaps.append(
                _gap(
                    "uncited_fact",
                    "medium",
                    fact_key=fact["fact_key"],
                    message=f"Uncited fact: {fact['label']}",
                )
            )
        if fact["evidence_status"] == "cited" and fact["source_count"] == 1:
            gaps.append(
                _gap(
                    "single_source_fact",
                    "info",
                    fact_key=fact["fact_key"],
                    message=f"Single source for fact: {fact['label']}",
                )
            )
        if fact["confidence"] is not None and fact["confidence"] <= 1:
            gaps.append(
                _gap(
                    "low_confidence_fact",
                    "info",
                    fact_key=fact["fact_key"],
                    message=f"Low confidence for fact: {fact['label']}",
                )
            )
    for citation in citations:
        if not citation.get("source_handle") or not citation.get("source"):
            gaps.append(
                _gap(
                    "citation_without_source",
                    "medium",
                    message=(
                        "Citation without a source: "
                        f"{citation.get('citation_handle')}"
                    ),
                )
            )
    for conflict in conflicts:
        fact_keys = conflict.get("fact_keys") or []
        gaps.append(
            _gap(
                "conflicting_fact",
                "high",
                fact_key=fact_keys[0] if fact_keys else None,
                message=conflict.get("reason") or "Conflicting evidence",
            )
        )
    if include_research_log and not research_entries:
        gaps.append(
            _gap(
                "no_research_log",
                "info",
                message="No research log entries",
            )
        )
    truncated = len(gaps) > MAX_GAPS
    return gaps[:MAX_GAPS], truncated


async def _living_estimate(ctx: Context, handle: str) -> bool | None:
    try:
        payload = await client(ctx).get_json(
            f"/api/living/{quote(handle, safe='')}"
        )
    except Exception:
        return None
    if isinstance(payload, dict) and isinstance(payload.get("living"), bool):
        return payload["living"]
    return None


async def gramps_get_proof_summary(
    ctx: Context,
    handle: Handle,
    include_family: bool = True,
    include_notes: bool = True,
    include_media: bool = False,
    include_research_log: bool = True,
    max_citations: Annotated[int, Field(ge=1, le=500)] = 100,
) -> dict[str, Any]:
    """Assemble a structured proof summary for a person.

    The response contains facts, citations, sources, conflicts, research
    gaps, and research-log entries. It deliberately contains no generated
    prose or narrative summary.
    """

    bundle = await _person_bundle(
        ctx,
        handle,
        include_family=include_family,
        include_notes=include_notes,
        include_media=include_media,
        max_citations=max_citations,
    )
    conflicts = _conflicts_for_group(
        bundle["event_infos"],
        PERSON_CONFLICT_TYPES,
        scope="person",
        family_handle=None,
        citation_map=bundle["citation_map"],
        tolerance_days=0,
    )
    if include_family:
        for family in bundle["families"]:
            family_handle = family.get("handle")
            if not isinstance(family_handle, str):
                continue
            infos = [
                info
                for info in bundle["family_event_infos"]
                if info.get("family_handle") == family_handle
            ]
            conflicts.extend(
                _conflicts_for_group(
                    infos,
                    FAMILY_CONFLICT_TYPES,
                    scope="family",
                    family_handle=family_handle,
                    citation_map=bundle["citation_map"],
                    tolerance_days=0,
                )
            )
    living = await _living_estimate(ctx, handle)
    if include_research_log:
        research = await _collect_research_entries(
            ctx,
            "person",
            handle,
            include_related=True,
            limit=50,
        )
    else:
        research = {
            "entries": [],
            "count": 0,
            "malformed": [],
            "notes_scanned": 0,
            "truncated": False,
        }
    next_steps = _dedupe(
        step
        for entry in research["entries"]
        for step in entry.get("next_steps") or []
        if isinstance(step, str) and step
    )
    research_log = {
        "count": research["count"],
        "entries": research["entries"],
        "next_steps": next_steps,
        "malformed": research["malformed"],
        "truncated": research["truncated"],
    }
    gaps, gaps_truncated = _research_gaps(
        bundle["person"],
        bundle["facts"],
        bundle["citations"],
        conflicts,
        bundle["event_infos"],
        living,
        research["entries"],
        include_research_log=include_research_log,
    )
    return {
        "person": bundle["person_summary"],
        "living_estimate": living,
        "facts": bundle["facts"],
        "citations": bundle["citations"],
        "sources": bundle["sources"],
        "conflicts": conflicts,
        "research_gaps": gaps,
        "research_log": research_log,
        "totals": {
            "facts": len(bundle["facts"]),
            "citations": len(bundle["citations"]),
            "sources": len(bundle["sources"]),
            "conflicts": len(conflicts),
            "research_gaps": len(gaps),
            "research_log_entries": research_log["count"],
        },
        "truncated": bundle["truncated"],
        "gaps_truncated": gaps_truncated,
    }


EVIDENCE_TOOLS = [
    gramps_get_person_evidence,
    gramps_get_fact_evidence,
    gramps_find_evidence_conflicts,
    gramps_get_research_log,
    gramps_list_research_logs,
    gramps_get_proof_summary,
]

EVIDENCE_TITLES = {
    "gramps_get_person_evidence": "Get a person's evidence",
    "gramps_get_fact_evidence": "Get evidence for a fact",
    "gramps_find_evidence_conflicts": "Find evidence conflicts",
    "gramps_get_research_log": "Get an object's research log",
    "gramps_list_research_logs": "List research logs",
    "gramps_get_proof_summary": "Get a proof summary",
}
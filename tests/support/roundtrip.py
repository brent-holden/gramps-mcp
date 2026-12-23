"""Semantic, handle-independent projections for GEDCOM round-trip tests.

Round-trip equality is semantic, not byte equality.  The projection compares
genealogical content while excluding handles, XREFs, Gramps IDs, change
timestamps, media checksums, and other volatile fields.  Every exclusion is
part of the documented allowlist in ``docs/gedcom-interoperability.md``.
"""

from __future__ import annotations

import json
from typing import Any, Iterable

from gramps_mcp.matching import match_records
from gramps_mcp.media import classify_media_path
from gramps_mcp.tree_model import (
    CanonicalRecord,
    TreeSnapshot,
    type_string,
)

DEFAULT_ALLOWLIST = frozenset(
    {
        "handles-xrefs-gramps-ids",
        "chan-removal",
        "place-dedup",
        "inline-source-shared",
        "default-note-type",
        "media-checksum-and-contents",
        "roman-calendar-text",
        "name-type-normalization",
    }
)

# Additional, explicitly documented losses observed when a real Gramps Web
# importer/exporter is in the loop.  These are intentionally *not* part of the
# offline default: the hermetic emitter tests should stay strict about the
# canonical model.  ``tests/test_interoperability_live.py`` opts into them.
LIVE_NATIVE_ALLOWLIST = DEFAULT_ALLOWLIST | frozenset({"date-text"})
LIVE_GEDCOM_ALLOWLIST = LIVE_NATIVE_ALLOWLIST | frozenset(
    {
        "name-type-default",
        "media-path-rebase",
        "place-type-loss",
        "place-title-dedup",
        "repository-address-street",
        "import-generated-notes",
    }
)

_IMPORT_NOTE_PREFIX = "Records not imported into OBJE"


def _json_key(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)


def _clean(value: Any, *, strip: bool = True) -> str:
    text = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
    return text.strip() if strip else text


def _sorted(values: Iterable[Any]) -> list[Any]:
    return sorted(values, key=_json_key)


def _name(name: Any, *, allow: frozenset[str] = frozenset()) -> dict[str, Any]:
    if not isinstance(name, dict):
        return {}
    surnames = []
    for item in name.get("surname_list") or []:
        if isinstance(item, dict):
            surname = _clean(item.get("surname"))
            prefix = _clean(item.get("prefix"))
            if surname or prefix:
                surnames.append({"surname": surname, "prefix": prefix})
        elif isinstance(item, str) and item.strip():
            surnames.append({"surname": _clean(item), "prefix": ""})
    name_type = _clean(name.get("type"))
    normalized_type = {
        "birth": "Birth Name",
        "aka": "Also Known As",
        "married": "Married Name",
        "maiden": "Birth Name",
        "immigrant": "Also Known As",
    }.get(name_type.strip().lower(), name_type)
    if not normalized_type and "name-type-default" in allow:
        # Gramps assigns its default "Birth Name" type on import even when
        # the GEDCOM NAME has no TYPE structure.
        normalized_type = "Birth Name"
    return {
        "first_name": _clean(name.get("first_name")),
        "surnames": surnames,
        "suffix": _clean(name.get("suffix")),
        "title": _clean(name.get("title")),
        "nick": _clean(name.get("nick")),
        "type": normalized_type,
        "private": bool(name.get("private", False)),
    }


def _date(value: Any, *, allow: frozenset[str]) -> Any:
    if not isinstance(value, dict):
        return None
    modifier = int(value.get("modifier") or 0)
    text = _clean(value.get("text"), strip=False)
    if modifier == 6:
        return {"text": text}
    result = {
        "modifier": modifier,
        "quality": int(value.get("quality") or 0),
        "calendar": int(value.get("calendar") or 0),
        "dateval": list(value.get("dateval") or []),
    }
    if text:
        is_roman_fallback = text.lstrip().upper().startswith("@#DROMAN@")
        if "date-text" in allow:
            # Gramps may drop the free-text display form of a structured
            # date on export/re-import; the date value itself is compared.
            return result
        if not (is_roman_fallback and "roman-calendar-text" in allow):
            result["text"] = text
    return result


def _attributes(record: CanonicalRecord) -> list[Any]:
    values = []
    for attribute in record.data.get("attribute_list") or []:
        if not isinstance(attribute, dict):
            continue
        attribute_type = type_string(attribute.get("type"))
        if attribute_type.strip().upper() in {
            "REFN",
            "RIN",
            "UID",
            "_UID",
            "AFN",
            "RFN",
            "EXID",
        } or attribute_type.strip().upper().startswith("EXID:"):
            # Identifier attributes are compared through ``identifiers``.
            continue
        values.append(
            {
                "type": attribute_type,
                "value": _clean(attribute.get("value")),
                "private": bool(attribute.get("private", False)),
            }
        )
    return _sorted(values)


def _note(record: CanonicalRecord, *, allow: frozenset[str]) -> dict[str, Any]:
    text = record.data.get("text")
    if isinstance(text, dict):
        text_value = _clean(text.get("string"), strip=False)
    else:
        text_value = _clean(text, strip=False)
    note_type = type_string(record.data.get("type"))
    if "default-note-type" in allow:
        note_type = ""
    return {
        "text": text_value,
        "type": note_type,
        "private": bool(record.private),
    }


def _is_import_generated_note(record: CanonicalRecord) -> bool:
    text = record.data.get("text")
    if isinstance(text, dict):
        text = text.get("string")
    return str(text or "").startswith(_IMPORT_NOTE_PREFIX)


def _notes_for(
    record: CanonicalRecord, *, allow: frozenset[str]
) -> list[Any]:
    notes = []
    for note in _related(record, "note_list"):
        if "import-generated-notes" in allow and _is_import_generated_note(note):
            continue
        notes.append(_note(note, allow=allow))
    return _sorted(notes)


def _media(
    record: CanonicalRecord, *, allow: frozenset[str] = frozenset()
) -> dict[str, Any]:
    path = str(record.data.get("path") or "")
    comparison_key = classify_media_path(_clean(path)).comparison_key
    if "media-path-rebase" in allow:
        # Gramps rebases relative media paths into its own media directory on
        # import.  The file identity is the final path component; directory
        # layout is installation-specific.
        comparison_key = comparison_key.replace("\\", "/").rsplit("/", 1)[-1]
    return {
        "path": comparison_key,
        "mime": _clean(record.data.get("mime")),
        "desc": _clean(record.data.get("desc")),
        "private": bool(record.private),
        "attributes": _attributes(record),
    }


def _place(record: CanonicalRecord, *, allow: frozenset[str]) -> dict[str, Any]:
    place_type = type_string(record.data.get("place_type"))
    if "place-type-loss" in allow:
        # The GEDCOM 5.5.1 exporter does not emit the Gramps place type.
        place_type = ""
    return {
        "title": _clean(record.data.get("title")),
        "type": place_type,
        "lat": _clean(record.data.get("lat")),
        "long": _clean(record.data.get("long")),
        "private": bool(record.private),
        "attributes": _attributes(record),
        "notes": _notes_for(record, allow=allow),
        "citations": _sorted(
            _citation(citation, allow=allow)
            for citation in _related(record, "citation_list")
        ),
    }


def _citation(
    record: CanonicalRecord, *, allow: frozenset[str] = frozenset()
) -> dict[str, Any]:
    source_titles = []
    for source in _related(record, "source_handle"):
        source_titles.append(_clean(source.data.get("title")))
    return {
        "sources": _sorted(source_titles),
        "page": _clean(record.data.get("page")),
        "confidence": int(record.data.get("confidence") or 0),
        "date": _date(record.data.get("date"), allow=allow),
        "private": bool(record.private),
        "notes": _notes_for(record, allow=allow),
        "media": _sorted(
            _media(media, allow=allow) for media in _related(record, "media_list")
        ),
    }


def _event(record: CanonicalRecord, *, allow: frozenset[str]) -> dict[str, Any]:
    place_titles = [
        _clean(place.data.get("title"))
        for place in _related(record, "place")
    ]
    return {
        "type": type_string(record.data.get("type")),
        "date": _date(record.data.get("date"), allow=allow),
        "place": _sorted(place_titles),
        "description": _clean(record.data.get("description")),
        "private": bool(record.private),
        "attributes": _attributes(record),
        "notes": _notes_for(record, allow=allow),
        "citations": _sorted(
            _citation(citation, allow=allow)
            for citation in _related(record, "citation_list")
        ),
        "media": _sorted(
            _media(media, allow=allow) for media in _related(record, "media_list")
        ),
    }


def _related(record: CanonicalRecord, field_name: str) -> list[CanonicalRecord]:
    return [
        related
        for related in _CURRENT_SNAPSHOT.records.values()
        if related.key in set(record.refs.get(field_name) or [])
    ]


_CURRENT_SNAPSHOT = TreeSnapshot()


def _event_identity(
    record: CanonicalRecord, event_type: str, *, allow: frozenset[str]
) -> Any:
    for event in _related(record, "event_ref_list"):
        if type_string(event.data.get("type")) != event_type:
            continue
        place_titles = [
            _clean(place.data.get("title"))
            for place in _related(event, "place")
        ]
        return {
            "type": event_type,
            "date": _date(event.data.get("date"), allow=allow),
            "place": place_titles[0] if place_titles else "",
        }
    return None


def _person_identity(record: CanonicalRecord, *, allow: frozenset[str]) -> dict[str, Any]:
    return {
        "name": _name(record.data.get("primary_name"), allow=allow),
        "gender": int(record.data.get("gender") or 0),
        "birth": _event_identity(record, "Birth", allow=allow),
        "death": _event_identity(record, "Death", allow=allow),
    }


def _person(record: CanonicalRecord, *, allow: frozenset[str]) -> dict[str, Any]:
    family_links = []
    # Family records are the source of truth for parent/child links; the
    # mapper derives the person-side back-references from them.
    for family in _CURRENT_SNAPSHOT.by_type("family"):
        roles = []
        if record.key in set(family.refs.get("father_handle") or []) or (
            record.key in set(family.refs.get("mother_handle") or [])
        ):
            roles.append("family_list")
        if record.key in set(family.refs.get("child_ref_list") or []):
            roles.append("parent_family_list")
        for role in roles:
            family_links.append(
                {
                    "role": role,
                    "type": type_string(family.data.get("type")),
                    "spouses": _sorted(
                        _json_key(_person_identity(person, allow=allow))
                        for person in _related(family, "father_handle")
                        + _related(family, "mother_handle")
                    ),
                    "children": _sorted(
                        _json_key(_person_identity(person, allow=allow))
                        for person in _related(family, "child_ref_list")
                    ),
                }
            )
    person_refs = []
    for target, metadata in _reference_entries(record, "person_ref_list"):
        person_refs.append(
            {
                "rel": str(metadata.get("rel") or ""),
                "target": _person_identity(target, allow=allow),
            }
        )
    return {
        "name": _name(record.data.get("primary_name"), allow=allow),
        "alternate_names": _sorted(
            _name(name, allow=allow)
            for name in record.data.get("alternate_names") or []
        ),
        "gender": int(record.data.get("gender") or 0),
        "private": bool(record.private),
        "identifiers": {
            "refn": list(
                dict.fromkeys(_clean(v) for v in record.identifiers.refn if _clean(v))
            ),
            "rin": list(
                dict.fromkeys(_clean(v) for v in record.identifiers.rin if _clean(v))
            ),
            "uid": list(
                dict.fromkeys(_clean(v) for v in record.identifiers.uid if _clean(v))
            ),
            "afn": list(
                dict.fromkeys(_clean(v) for v in record.identifiers.afn if _clean(v))
            ),
            "rfn": list(
                dict.fromkeys(_clean(v) for v in record.identifiers.rfn if _clean(v))
            ),
            "exid": list(
                dict.fromkeys(_clean(v) for v in record.identifiers.exid if _clean(v))
            ),
            "exid_types": list(
                dict.fromkeys(
                    _clean(v) for v in record.identifiers.exid_types if _clean(v)
                )
            ),
        },
        "events": _sorted(
            _event(event, allow=allow) for event in _related(record, "event_ref_list")
        ),
        "families": _sorted(family_links),
        "person_refs": _sorted(person_refs),
        "attributes": _attributes(record),
        "notes": _notes_for(record, allow=allow),
        "citations": _sorted(
            _citation(citation, allow=allow)
            for citation in _related(record, "citation_list")
        ),
        "media": _sorted(
            _media(media, allow=allow) for media in _related(record, "media_list")
        ),
    }


def _reference_entries(
    record: CanonicalRecord, field_name: str
) -> list[tuple[CanonicalRecord, dict[str, Any]]]:
    targets = record.refs.get(field_name) or []
    metadata = record.ref_meta.get(field_name, {})
    result = []
    for target_key in targets:
        target = _CURRENT_SNAPSHOT.records.get(target_key)
        if target is not None:
            result.append((target, metadata.get(target_key, {})))
    return result


def _family(record: CanonicalRecord, *, allow: frozenset[str]) -> dict[str, Any]:
    return {
        "type": type_string(record.data.get("type")),
        "private": bool(record.private),
        "spouses": _sorted(
            _json_key(_person_identity(person, allow=allow))
            for person in _related(record, "father_handle")
            + _related(record, "mother_handle")
        ),
        "children": _sorted(
            _json_key(_person_identity(person, allow=allow))
            for person in _related(record, "child_ref_list")
        ),
        "events": _sorted(
            _event(event, allow=allow) for event in _related(record, "event_ref_list")
        ),
        "attributes": _attributes(record),
        "notes": _notes_for(record, allow=allow),
        "citations": _sorted(
            _citation(citation, allow=allow)
            for citation in _related(record, "citation_list")
        ),
        "media": _sorted(
            _media(media, allow=allow) for media in _related(record, "media_list")
        ),
    }


def _source(record: CanonicalRecord, *, allow: frozenset[str]) -> dict[str, Any]:
    repositories = []
    for repo in _related(record, "reporef_list"):
        repositories.append(
            {
                "name": _clean(repo.data.get("name")),
                "type": type_string(repo.data.get("type")),
            }
        )
    return {
        "title": _clean(record.data.get("title")),
        "author": _clean(record.data.get("author")),
        "pubinfo": _clean(record.data.get("pubinfo")),
        "abbrev": _clean(record.data.get("abbrev")),
        "private": bool(record.private),
        "repositories": _sorted(repositories),
        "attributes": _attributes(record),
        "notes": _notes_for(record, allow=allow),
        "media": _sorted(
            _media(media, allow=allow) for media in _related(record, "media_list")
        ),
    }


def _repository(record: CanonicalRecord, *, allow: frozenset[str]) -> dict[str, Any]:
    addresses = [
        json.loads(_json_key(address))
        for address in record.data.get("address_list") or []
    ]
    if "repository-address-street" in allow:
        # The GEDCOM exporter writes the full address into ADDR and the
        # structured CITY/CTRY lines; the importer then synthesizes a street
        # from the ADDR payload.  Compare the structured fields only.
        addresses = [
            {key: value for key, value in address.items() if key != "street"}
            if isinstance(address, dict)
            else address
            for address in addresses
        ]
    return {
        "name": _clean(record.data.get("name")),
        "type": type_string(record.data.get("type")),
        "private": bool(record.private),
        "addresses": _sorted(addresses),
        "urls": _sorted(
            json.loads(_json_key(url)) for url in record.data.get("urls") or []
        ),
        "notes": _notes_for(record, allow=allow),
    }


def project_snapshot(
    snapshot: TreeSnapshot,
    *,
    allow: frozenset[str] = DEFAULT_ALLOWLIST,
) -> dict[str, Any]:
    """Return a deterministic, handle-independent projection of ``snapshot``."""

    global _CURRENT_SNAPSHOT
    previous = _CURRENT_SNAPSHOT
    _CURRENT_SNAPSHOT = snapshot
    try:
        places = [_place(record, allow=allow) for record in snapshot.by_type("place")]
        if "place-title-dedup" in allow:
            # Gramps merges same-titled places on GEDCOM import even when
            # only one copy carries coordinates.
            unique_by_title: dict[str, dict[str, Any]] = {}
            for place in places:
                key = str(place["title"]).strip().casefold()
                existing = unique_by_title.get(key)
                if existing is None or (
                    not (existing["lat"] or existing["long"])
                    and (place["lat"] or place["long"])
                ):
                    # Prefer the copy that carries coordinates.
                    unique_by_title[key] = place
            places = [unique_by_title[key] for key in sorted(unique_by_title)]
        elif "place-dedup" in allow:
            # The mapper deduplicates places by normalized title and
            # coordinates; mirror that semantic merge in the projection.
            unique: dict[tuple[str, str, str], dict[str, Any]] = {}
            for place in places:
                dedupe_key = (
                    str(place["title"]).strip().casefold(),
                    str(place["lat"]),
                    str(place["long"]),
                )
                unique.setdefault(dedupe_key, place)
            places = [unique[key] for key in sorted(unique)]
        return {
            "people": _sorted(
                _person(record, allow=allow) for record in snapshot.by_type("person")
            ),
            "families": _sorted(
                _family(record, allow=allow) for record in snapshot.by_type("family")
            ),
            "events": _sorted(
                _event(record, allow=allow) for record in snapshot.by_type("event")
            ),
            "places": _sorted(places),
            "sources": _sorted(
                _source(record, allow=allow) for record in snapshot.by_type("source")
            ),
            "citations": _sorted(
                _citation(record, allow=allow)
                for record in snapshot.by_type("citation")
            ),
            "notes": _sorted(
                _note(record, allow=allow)
                for record in snapshot.by_type("note")
                if not (
                    "import-generated-notes" in allow
                    and _is_import_generated_note(record)
                )
            ),
            "media": _sorted(
                _media(record, allow=allow) for record in snapshot.by_type("media")
            ),
            "repositories": _sorted(
                _repository(record, allow=allow)
                for record in snapshot.by_type("repository")
            ),
        }
    finally:
        _CURRENT_SNAPSHOT = previous


def _identifier_values(record: CanonicalRecord) -> set[str]:
    values = set(record.identifiers.all_values())
    if record.gramps_id:
        values.add(record.gramps_id)
    return values


def pair_records(
    before: TreeSnapshot, after: TreeSnapshot
) -> tuple[dict[str, str], list[str]]:
    """Pair records by stable identifiers, then ``matching.match_records``.

    Returns ``(mapping, errors)``.  Unmatched or ambiguous records are errors,
    never silently ignored.
    """

    mapping: dict[str, str] = {}
    used_after: set[str] = set()
    errors: list[str] = []
    after_by_identifier: dict[tuple[str, str], list[str]] = {}
    for key, record in after.records.items():
        for value in _identifier_values(record):
            after_by_identifier.setdefault((record.object_type, value), []).append(key)

    for key in sorted(before.records):
        record = before.records[key]
        candidates: set[str] = set()
        for value in _identifier_values(record):
            candidates.update(
                after_by_identifier.get((record.object_type, value), [])
            )
        candidates -= used_after
        if len(candidates) == 1:
            target = next(iter(candidates))
            mapping[key] = target
            used_after.add(target)
        elif len(candidates) > 1:
            errors.append(f"ambiguous identifier match for {key}: {sorted(candidates)}")

    remaining_before = TreeSnapshot(
        records={
            key: record
            for key, record in before.records.items()
            if key not in mapping
        }
    )
    remaining_after = TreeSnapshot(
        records={
            key: record
            for key, record in after.records.items()
            if key not in used_after
        }
    )
    if remaining_before.records and remaining_after.records:
        plan = match_records(remaining_before, remaining_after)
        for key, info in sorted(plan.matches.items()):
            if info.current_key is None or info.current_key in used_after:
                continue
            if info.method == "none":
                continue
            mapping[key] = info.current_key
            used_after.add(info.current_key)
    for key in sorted(before.records):
        if key not in mapping:
            errors.append(f"unmatched record {key}")
    for key in sorted(after.records):
        if key not in used_after:
            errors.append(f"unmatched record {key}")
    return mapping, errors


def compare_projections(
    before: TreeSnapshot | dict[str, Any],
    after: TreeSnapshot | dict[str, Any],
    *,
    allow: frozenset[str] = DEFAULT_ALLOWLIST,
) -> list[str]:
    """Return human-readable differences between two semantic projections."""

    left = (
        project_snapshot(before, allow=allow)
        if isinstance(before, TreeSnapshot)
        else before
    )
    right = (
        project_snapshot(after, allow=allow)
        if isinstance(after, TreeSnapshot)
        else after
    )
    differences: list[str] = []
    for section in sorted(set(left) | set(right)):
        left_values = left.get(section, [])
        right_values = right.get(section, [])
        if left_values == right_values:
            continue
        differences.append(
            f"{section}: {len(left_values)} != {len(right_values)} entries"
        )
        left_keys = {_json_key(value) for value in left_values}
        right_keys = {_json_key(value) for value in right_values}
        for value in sorted(left_keys - right_keys)[:3]:
            differences.append(f"  only before: {value[:500]}")
        for value in sorted(right_keys - left_keys)[:3]:
            differences.append(f"  only after: {value[:500]}")
    return differences


def assert_roundtrip_equal(
    before: TreeSnapshot,
    after: TreeSnapshot,
    *,
    allow: frozenset[str] = DEFAULT_ALLOWLIST,
) -> None:
    differences = compare_projections(before, after, allow=allow)
    if differences:
        raise AssertionError("\n".join(differences))


__all__ = [
    "DEFAULT_ALLOWLIST",
    "LIVE_GEDCOM_ALLOWLIST",
    "LIVE_NATIVE_ALLOWLIST",
    "assert_roundtrip_equal",
    "compare_projections",
    "pair_records",
    "project_snapshot",
]
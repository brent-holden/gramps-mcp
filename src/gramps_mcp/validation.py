from __future__ import annotations

import re
from typing import Any

_HANDLE_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_GRAMPS_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")

_STRING = (str,)
_BOOL = (bool,)
_INT = (int,)
_DICT = (dict,)
_LIST = (list,)

# Field types are intentionally permissive for fields Gramps accepts in
# multiple forms (for example `type` as a string or GrampsType dictionary).
_FIELD_TYPES: dict[str, dict[str, tuple[type, ...]]] = {
    "person": {
        "primary_name": _DICT,
        "gender": (int, str),
        "gramps_id": _STRING,
        "handle": _STRING,
        "event_ref_list": _LIST,
        "family_list": _LIST,
        "parent_family_list": _LIST,
        "note_list": _LIST,
        "citation_list": _LIST,
        "media_list": _LIST,
        "private": _BOOL,
    },
    "family": {
        "father_handle": _STRING,
        "mother_handle": _STRING,
        "child_ref_list": _LIST,
        "event_ref_list": _LIST,
        "note_list": _LIST,
        "citation_list": _LIST,
        "media_list": _LIST,
        "private": _BOOL,
    },
    "event": {
        "type": (str, dict),
        "date": (str, dict),
        "place": _STRING,
        "description": _STRING,
        "citation_list": _LIST,
        "note_list": _LIST,
        "media_list": _LIST,
        "private": _BOOL,
    },
    "place": {
        "name": (str, dict),
        "place_type": (str, dict),
        "lat": _STRING,
        "long": _STRING,
        "placeref_list": _LIST,
        "note_list": _LIST,
        "citation_list": _LIST,
        "media_list": _LIST,
        "private": _BOOL,
    },
    "source": {
        "title": _STRING,
        "author": _STRING,
        "pubinfo": _STRING,
        "reporef_list": _LIST,
        "note_list": _LIST,
        "media_list": _LIST,
        "private": _BOOL,
    },
    "citation": {
        "source_handle": _STRING,
        "page": _STRING,
        "confidence": _INT,
        "date": (str, dict),
        "note_list": _LIST,
        "media_list": _LIST,
        "private": _BOOL,
    },
    "note": {
        "text": (str, dict),
        "type": (str, dict),
        "format": _INT,
        "private": _BOOL,
    },
    "media": {
        "desc": _STRING,
        "path": _STRING,
        "mime": _STRING,
        "checksum": _STRING,
        "date": (str, dict),
        "citation_list": _LIST,
        "note_list": _LIST,
        "private": _BOOL,
    },
    "repository": {
        "name": _STRING,
        "type": (str, dict),
        "urls": _LIST,
        "note_list": _LIST,
        "private": _BOOL,
    },
    "tag": {
        "name": _STRING,
        "color": _STRING,
        "priority": _INT,
    },
}


def _check_list_items(object_type: str, field: str, value: list[Any]) -> None:
    if field in {"family_list", "parent_family_list", "note_list", "citation_list"}:
        for item in value:
            if not isinstance(item, str) or not _HANDLE_RE.fullmatch(item):
                raise ValueError(
                    f"{object_type}.{field} must contain opaque handles"
                )
    if field in {"event_ref_list", "child_ref_list", "media_list", "reporef_list"}:
        for item in value:
            if isinstance(item, str):
                if not _HANDLE_RE.fullmatch(item):
                    raise ValueError(
                        f"{object_type}.{field} contains an invalid handle"
                    )
            elif isinstance(item, dict):
                ref = item.get("ref")
                if ref is not None and (
                    not isinstance(ref, str) or not _HANDLE_RE.fullmatch(ref)
                ):
                    raise ValueError(
                        f"{object_type}.{field} contains an invalid ref"
                    )
            else:
                raise ValueError(
                    f"{object_type}.{field} must contain handles or references"
                )


def validate_object(object_type: str, data: dict[str, Any]) -> None:
    """Validate common Gramps field types before sending a write."""

    field_types = _FIELD_TYPES.get(object_type, {})
    for field, expected in field_types.items():
        if field not in data:
            continue
        value = data[field]
        if value is None:
            continue
        if not isinstance(value, expected):
            names = " or ".join(t.__name__ for t in expected)
            raise ValueError(f"{object_type}.{field} must be {names}")
        if isinstance(value, list):
            _check_list_items(object_type, field, value)
    if "handle" in data and data["handle"] is not None:
        if not isinstance(data["handle"], str) or not _HANDLE_RE.fullmatch(
            data["handle"]
        ):
            raise ValueError(f"{object_type}.handle is not a valid Gramps handle")
    if data.get("gramps_id") is not None:
        if not isinstance(data["gramps_id"], str) or not _GRAMPS_ID_RE.fullmatch(
            data["gramps_id"]
        ):
            raise ValueError(f"{object_type}.gramps_id is not valid")
    if object_type == "person" and isinstance(data.get("gender"), int):
        if not 0 <= data["gender"] <= 3:
            raise ValueError("person.gender must be between 0 and 3")
    if object_type == "citation" and isinstance(data.get("confidence"), int):
        if not 0 <= data["confidence"] <= 4:
            raise ValueError("citation.confidence must be between 0 and 4")
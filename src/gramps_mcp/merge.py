"""Field-level merge workbench.

The workbench builds a versioned merge plan from two records, previews the
result, and executes it with ETag/fingerprint safety.  The same engine backs
the read-only planning tools, the direct ``gramps_merge_records`` write tool,
and reviewed merge proposals.

Gramps' merge endpoint deletes the ``titanic`` record and applies its own
per-type merge semantics.  The workbench compensates with a pre-merge update
(so non-merged scalar values are already on the surviving record) and a
post-merge verification/correction pass for fields the caller chose.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass
from typing import Annotated, Any, Literal, cast
from urllib.parse import quote

import httpx
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from .audit import audit_tool
from .client import GrampsApiError
from .media import checksum_hex
from .shared import (
    CLASS_NAMES,
    DESTRUCTIVE_WRITE,
    OBJECT_PATHS,
    Handle,
    MergeObjectType,
    client,
    tool_errors,
)
from .tool_catalog import compose_description
from .toolsets import tool_enabled
from .write_journal import AffectedRecord, current_recorder
from .write_safety import journal_tool
from .writes import ETagConflictError, _READ_ONLY_FIELDS, _diff, _normalize

WORKBENCH_PLAN_KEY = "workbench_plan"
PLAN_VERSION = 1

_HANDLE_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_IDENTITY_FIELDS = {"handle", "gramps_id", "_class"} | set(_READ_ONLY_FIELDS)

Choice = Literal["phoenix", "titanic", "union"]


@dataclass(frozen=True)
class MergeSpec:
    """Per-type field rules for the merge workbench."""

    object_type: str
    scalar_fields: tuple[str, ...]
    list_fields: tuple[str, ...]
    managed_fields: tuple[str, ...] = ()
    union_only_lists: tuple[str, ...] = ()
    parent_fields: tuple[str, ...] = ()
    name_field: str | None = None
    alternate_name_field: str | None = None
    always_enforce_lists: tuple[str, ...] = ()
    file_group: tuple[str, ...] = ()

    @property
    def choosable_fields(self) -> tuple[str, ...]:
        return self.scalar_fields + self.list_fields + self.parent_fields

    @property
    def all_list_fields(self) -> tuple[str, ...]:
        return self.list_fields + self.union_only_lists + tuple(
            name for name in self.managed_fields if name.endswith("_list")
        )


SPECS: dict[str, MergeSpec] = {
    "person": MergeSpec(
        object_type="person",
        scalar_fields=("primary_name", "gender", "private"),
        list_fields=(
            "alternate_names",
            "media_list",
            "address_list",
            "attribute_list",
            "urls",
            "lds_ord_list",
            "citation_list",
            "note_list",
            "tag_list",
            "person_ref_list",
        ),
        managed_fields=(
            "event_ref_list",
            "family_list",
            "parent_family_list",
            "birth_ref_index",
            "death_ref_index",
        ),
        name_field="primary_name",
        alternate_name_field="alternate_names",
        always_enforce_lists=("alternate_names",),
    ),
    "family": MergeSpec(
        object_type="family",
        scalar_fields=("type", "private"),
        list_fields=(
            "event_ref_list",
            "media_list",
            "attribute_list",
            "lds_ord_list",
            "citation_list",
            "note_list",
            "tag_list",
        ),
        managed_fields=(),
        union_only_lists=("child_ref_list",),
        parent_fields=("father_handle", "mother_handle"),
    ),
    "event": MergeSpec(
        object_type="event",
        scalar_fields=("type", "date", "place", "description", "private"),
        list_fields=(
            "attribute_list",
            "note_list",
            "citation_list",
            "media_list",
            "tag_list",
        ),
    ),
    "place": MergeSpec(
        object_type="place",
        scalar_fields=(
            "name",
            "title",
            "place_type",
            "lat",
            "long",
            "code",
            "private",
        ),
        list_fields=(
            "alt_names",
            "alt_loc",
            "placeref_list",
            "urls",
            "media_list",
            "citation_list",
            "note_list",
            "tag_list",
        ),
        name_field="name",
        alternate_name_field="alt_names",
        always_enforce_lists=("alt_names",),
    ),
    "source": MergeSpec(
        object_type="source",
        scalar_fields=("title", "author", "pubinfo", "abbrev", "private"),
        list_fields=(
            "reporef_list",
            "note_list",
            "media_list",
            "tag_list",
            "attribute_list",
        ),
    ),
    "citation": MergeSpec(
        object_type="citation",
        scalar_fields=("source_handle", "page", "date", "confidence", "private"),
        list_fields=("note_list", "media_list", "tag_list", "attribute_list"),
    ),
    "media": MergeSpec(
        object_type="media",
        scalar_fields=("desc", "path", "mime", "checksum", "date", "private"),
        list_fields=("attribute_list", "note_list", "citation_list", "tag_list"),
        file_group=("path", "mime", "checksum", "date"),
    ),
    "note": MergeSpec(
        object_type="note",
        scalar_fields=("text", "type", "format", "private"),
        list_fields=("tag_list",),
    ),
    "repository": MergeSpec(
        object_type="repository",
        scalar_fields=("name", "type", "private"),
        list_fields=("address_list", "urls", "note_list", "tag_list"),
    ),
}

DEFAULT_THRESHOLDS = {
    "person": 0.82,
    "place": 0.75,
    "source": 0.70,
    "media": 0.55,
    "family": 0.80,
}

_TYPE_CLASSES = {
    "event": "EventType",
    "family": "FamilyType",
    "note": "NoteType",
    "place": "PlaceType",
    "repository": "RepositoryType",
}
_NAME_CLASSES = {
    "primary_name": "Name",
    "alternate_names": "Name",
    "name": "PlaceName",
    "alt_names": "PlaceName",
}
_REF_CLASSES = {
    "event_ref_list": "EventRef",
    "media_list": "MediaRef",
    "child_ref_list": "ChildRef",
    "person_ref_list": "PersonRef",
    "reporef_list": "RepoRef",
    "placeref_list": "PlaceRef",
}
_HANDLE_LIST_FIELDS = {"note_list", "citation_list", "tag_list"}
_OBJECT_LIST_CLASSES = {
    "address_list": "Address",
    "attribute_list": "Attribute",
    "lds_ord_list": "LdsOrd",
}


@dataclass
class PreparedMerge:
    """A plan plus the values derived from the current records."""

    plan: dict[str, Any]
    phoenix: dict[str, Any]
    titanic: dict[str, Any]
    desired: dict[str, Any]
    fields: list[dict[str, Any]]
    changes: list[dict[str, Any]]
    conflicts: list[str]
    unresolved_conflicts: list[str]
    warnings: list[str]
    pre_update_fields: list[str]
    enforced_fields: list[str]
    result_preview: dict[str, Any]


# ---------------------------------------------------------------------------
# Canonicalization, fingerprints, and value normalization


def _strip_read_only(value: dict[str, Any]) -> dict[str, Any]:
    return {
        key: deepcopy(item)
        for key, item in value.items()
        if key not in _READ_ONLY_FIELDS and key != "_class"
    }


def _canonical(value: Any, *, strip_class: bool = False) -> str:
    def clean(item: Any) -> Any:
        if isinstance(item, dict):
            return {
                key: clean(item[key])
                for key in sorted(item)
                if not (strip_class and key == "_class")
            }
        if isinstance(item, list):
            return [clean(entry) for entry in item]
        return item

    return json.dumps(clean(value), sort_keys=True, separators=(",", ":"), default=str)


def _semantic(value: Any) -> Any:
    """Return a comparison form that ignores representation-only details."""

    if isinstance(value, dict):
        class_name = value.get("_class")
        if (
            isinstance(class_name, str)
            and class_name.endswith("Type")
            and isinstance(value.get("string"), str)
        ):
            return value["string"]
        return {
            key: _semantic(item)
            for key, item in sorted(value.items())
            if key != "_class"
        }
    if isinstance(value, list):
        return [_semantic(item) for item in value]
    return value


def _values_equal(left: Any, right: Any) -> bool:
    return _canonical(_semantic(left)) == _canonical(_semantic(right))


_DEFAULT_TYPE_STRINGS = {"", "Birth Name", "Unknown"}
_DEFAULT_NUMERIC_FIELDS = {
    "year",
    "sortval",
    "calendar",
    "modifier",
    "quality",
    "newyear",
    "display_as",
    "sort_as",
}
_EMPTY = object()


def _strip_state_defaults(value: Any, key: str | None = None) -> Any:
    """Remove Gramps' empty/default fields for stable state comparison.

    Gramps Web returns a richer read representation than it stores or echoes
    from writes (for example ``primary_name.date.year = 0`` and
    ``primary_name.type = "Birth Name"``).  Normalizing those defaults lets
    concurrency checks compare the meaningful state instead of the
    serialization shape.
    """

    if isinstance(value, dict):
        class_name = value.get("_class")
        is_type = "string" in value and (
            (isinstance(class_name, str) and class_name.endswith("Type"))
            or set(value) <= {"_class", "string", "value"}
        )
        if is_type:
            type_string = value.get("string")
            if not isinstance(type_string, str) or not type_string.strip():
                return _EMPTY
            if type_string in _DEFAULT_TYPE_STRINGS:
                return _EMPTY
            return type_string
        if class_name == "Date" or "dateval" in value:
            dateval = value.get("dateval")
            meaningful_date = bool(
                isinstance(dateval, list)
                and any(
                    part is True
                    or (not isinstance(part, bool) and bool(part))
                    for part in dateval
                )
            )
            if (
                not meaningful_date
                and not value.get("text")
                and not value.get("year")
                and not value.get("sortval")
            ):
                return _EMPTY
            cleaned_date: dict[str, Any] = {}
            for child_key, child in value.items():
                if child_key == "_class":
                    continue
                if child_key == "dateval" and not meaningful_date:
                    continue
                child_value = _strip_state_defaults(child, child_key)
                if child_value is _EMPTY:
                    continue
                cleaned_date[child_key] = child_value
            return cleaned_date or _EMPTY
        cleaned: dict[str, Any] = {}
        for child_key, child in value.items():
            if child_key == "_class":
                continue
            child_value = _strip_state_defaults(child, child_key)
            if child_value is _EMPTY:
                continue
            cleaned[child_key] = child_value
        return cleaned or _EMPTY
    if isinstance(value, list):
        items = []
        for child in value:
            child_value = _strip_state_defaults(child, key)
            if child_value is not _EMPTY:
                items.append(child_value)
        return items or _EMPTY
    if value is None or value is False:
        return _EMPTY
    if isinstance(value, str):
        if not value.strip():
            return _EMPTY
        if key in {"type", "place_type"} and value in _DEFAULT_TYPE_STRINGS:
            return _EMPTY
        return value
    if (
        isinstance(value, (int, float))
        and value == 0
        and key in _DEFAULT_NUMERIC_FIELDS
    ):
        return _EMPTY
    return value


def _record_state(record: dict[str, Any]) -> Any:
    """Comparable record state with derived/read-only fields removed."""

    cleaned = _strip_state_defaults(
        {
            key: value
            for key, value in record.items()
            if key not in _READ_ONLY_FIELDS
        }
    )
    return _semantic({} if cleaned is _EMPTY else cleaned)


def _change_token(record: dict[str, Any]) -> Any:
    return record.get("change")


def _phoenix_state_changed(
    *,
    current: dict[str, Any],
    expected: dict[str, Any],
    pre_update_performed: bool,
    pre_update_new: dict[str, Any] | None,
    original_etag: str | None,
    current_etag: str | None,
) -> bool:
    """Return whether phoenix changed since the post-pre-update snapshot."""

    current_change = _change_token(current)
    if not pre_update_performed:
        # Both records came from GETs, so a full state comparison is stable.
        changed = not _values_equal(
            _record_state(current), _record_state(expected)
        )
        expected_change = _change_token(expected)
        if (
            not changed
            and expected_change is not None
            and current_change is not None
        ):
            changed = expected_change != current_change
        if (
            not changed
            and original_etag is not None
            and current_etag is not None
        ):
            changed = current_etag != original_etag
        return changed
    state_changed = not _values_equal(
        _record_state(current), _record_state(expected)
    )
    expected_change = (
        _change_token(pre_update_new) if pre_update_new is not None else None
    )
    change_changed = (
        expected_change is not None
        and current_change is not None
        and expected_change != current_change
    )
    return state_changed or change_changed


def record_fingerprint(record: dict[str, Any]) -> str:
    """SHA-256 of a record with read-only/derived fields removed."""

    cleaned = {
        key: value
        for key, value in record.items()
        if key not in _READ_ONLY_FIELDS
    }
    digest = hashlib.sha256(_canonical(cleaned).encode()).hexdigest()
    return f"sha256:{digest}"


def _is_empty(value: Any, object_type: str | None = None, field: str | None = None) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (list, tuple, dict)):
        if not value:
            return True
        if isinstance(value, dict):
            meaningful = {
                key: item
                for key, item in value.items()
                if key != "_class" and not _is_empty(item)
            }
            return not meaningful
        return False
    if (
        object_type == "person"
        and field == "gender"
        and isinstance(value, int)
        and not isinstance(value, bool)
    ):
        return value == 2
    return False


def _validate_handle(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not _HANDLE_RE.fullmatch(value):
        raise ToolError(f"{field_name} must be an opaque Gramps handle")
    return value


def _normalize_type_value(value: Any, class_name: str) -> Any:
    if isinstance(value, str):
        return {"_class": class_name, "string": value}
    if isinstance(value, dict):
        result = deepcopy(value)
        result.setdefault("_class", class_name)
        if "string" not in result and "value" in result:
            result["string"] = str(result["value"])
        return result
    raise ToolError(f"{class_name} must be a string or Gramps type object")


def _normalize_scalar(object_type: str, field: str, value: Any) -> Any:
    if value is None:
        raise ToolError(
            f"{object_type}.{field} does not accept null; use an explicit "
            "empty value for the field type"
        )
    if field == "private":
        if not isinstance(value, bool):
            raise ToolError(f"{object_type}.private must be a boolean")
        return value
    if object_type == "person" and field == "gender":
        if isinstance(value, str):
            genders = {"female": 0, "male": 1, "unknown": 2, "other": 3}
            key = value.strip().lower()
            if key not in genders:
                raise ToolError("gender must be female, male, unknown, or other")
            return genders[key]
        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 3:
            raise ToolError("person.gender must be between 0 and 3")
        return value
    if object_type == "person" and field == "primary_name":
        if isinstance(value, str):
            return {"_class": "Name", "first_name": value}
        if isinstance(value, dict):
            result = deepcopy(value)
            result.setdefault("_class", "Name")
            return result
        raise ToolError("person.primary_name must be a name string or object")
    if object_type == "place" and field == "name":
        if isinstance(value, str):
            return {"_class": "PlaceName", "value": value}
        if isinstance(value, dict):
            result = deepcopy(value)
            result.setdefault("_class", "PlaceName")
            return result
        raise ToolError("place.name must be a name string or object")
    if field in {"type", "place_type"} and object_type in _TYPE_CLASSES:
        class_name = (
            "PlaceType" if field == "place_type" else _TYPE_CLASSES[object_type]
        )
        return _normalize_type_value(value, class_name)
    if field == "date" and object_type in {"event", "citation", "media"}:
        if isinstance(value, str):
            return {"_class": "Date", "modifier": 6, "text": value}
        if isinstance(value, dict):
            result = deepcopy(value)
            result.setdefault("_class", "Date")
            return result
        raise ToolError(f"{object_type}.date must be a date string or object")
    if object_type == "note" and field == "text":
        if isinstance(value, str):
            return {"_class": "StyledText", "string": value}
        if isinstance(value, dict):
            result = deepcopy(value)
            result.setdefault("_class", "StyledText")
            return result
        raise ToolError("note.text must be a string or StyledText object")
    if field in {"source_handle", "place"}:
        return _validate_handle(value, f"{object_type}.{field}")
    if object_type == "citation" and field == "confidence":
        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 4:
            raise ToolError("citation.confidence must be between 0 and 4")
        return value
    if object_type == "note" and field == "format":
        if isinstance(value, bool) or not isinstance(value, int):
            raise ToolError("note.format must be an integer")
        return value
    if field in {"lat", "long"} and isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, (str, int, float, bool, dict, list)):
        return deepcopy(value)
    raise ToolError(f"Unsupported value for {object_type}.{field}")


def _normalize_list(object_type: str, field: str, value: Any) -> list[Any]:
    if not isinstance(value, list):
        raise ToolError(f"{object_type}.{field} must be a list")
    normalized: list[Any] = []
    for item in value:
        if field in _HANDLE_LIST_FIELDS:
            if isinstance(item, dict):
                item = item.get("handle") or item.get("ref")
            normalized.append(_validate_handle(item, f"{object_type}.{field}"))
            continue
        if field in _REF_CLASSES:
            class_name = _REF_CLASSES[field]
            if isinstance(item, str):
                item = {"ref": _validate_handle(item, f"{object_type}.{field}")}
            if not isinstance(item, dict):
                raise ToolError(
                    f"{object_type}.{field} must contain handles or references"
                )
            ref = item.get("ref")
            if ref is not None:
                _validate_handle(ref, f"{object_type}.{field}.ref")
            result = deepcopy(item)
            result.setdefault("_class", class_name)
            if field == "event_ref_list":
                result.setdefault("role", "Primary")
            elif field == "person_ref_list":
                result.setdefault("rel", "")
            normalized.append(result)
            continue
        if field == "urls" and isinstance(item, str):
            normalized.append({"_class": "Url", "path": item})
            continue
        if not isinstance(item, dict):
            raise ToolError(f"{object_type}.{field} must contain objects")
        result = deepcopy(item)
        object_class = _NAME_CLASSES.get(field) or _OBJECT_LIST_CLASSES.get(field)
        if object_class:
            result.setdefault("_class", object_class)
        normalized.append(result)
    return normalized


def _list_identity(field: str, item: Any) -> tuple[str, ...]:
    if field in _HANDLE_LIST_FIELDS and isinstance(item, str):
        return ("handle", item)
    if field in _REF_CLASSES and isinstance(item, dict):
        ref = str(item.get("ref") or "")
        if field == "event_ref_list":
            return ("event_ref", ref, _canonical(_semantic(item.get("role"))))
        if field == "media_list":
            return ("media_ref", ref, _canonical(_semantic(item.get("rect"))))
        if field == "child_ref_list":
            return ("child_ref", ref)
        if field == "placeref_list":
            return ("place_ref", ref)
        if field == "reporef_list":
            return (
                "repo_ref",
                ref,
                _canonical(_semantic(item.get("call_number"))),
                _canonical(_semantic(item.get("media_type"))),
            )
        if field == "person_ref_list":
            return ("person_ref", ref, _canonical(_semantic(item.get("rel"))))
    return ("json", _canonical(_semantic(item)))


def _union_values(field: str, left: list[Any], right: list[Any]) -> list[Any]:
    result: list[Any] = []
    seen: set[tuple[str, ...]] = set()
    for item in [*left, *right]:
        identity = _list_identity(field, item)
        if identity in seen:
            continue
        seen.add(identity)
        result.append(deepcopy(item))
    return result


def _truncate(value: Any, *, max_string: int = 500, max_items: int = 50) -> Any:
    if isinstance(value, str):
        return value if len(value) <= max_string else value[:max_string] + "..."
    if isinstance(value, list):
        items = [
            _truncate(item, max_string=max_string, max_items=max_items)
            for item in value[:max_items]
        ]
        if len(value) > max_items:
            items.append(f"... {len(value) - max_items} more")
        return items
    if isinstance(value, dict):
        return {
            key: _truncate(item, max_string=max_string, max_items=max_items)
            for key, item in value.items()
        }
    return value


# ---------------------------------------------------------------------------
# Field-level planning


def _spec(object_type: str) -> MergeSpec:
    try:
        return SPECS[object_type]
    except KeyError as exc:
        raise ToolError(f"Unsupported merge object type: {object_type}") from exc


def _label(object_type: str, record: dict[str, Any]) -> str:
    if object_type == "person":
        name = record.get("primary_name") or {}
        if isinstance(name, dict):
            given = str(name.get("first_name") or "")
            surnames = " ".join(
                str(item.get("surname") or "")
                for item in name.get("surname_list") or []
                if isinstance(item, dict)
            )
            return f"{given} {surnames}".strip()
    if object_type == "family":
        return " / ".join(
            str(record.get(key) or "")
            for key in ("father_handle", "mother_handle")
            if record.get(key)
        )
    if object_type == "event":
        return str(record.get("description") or "")
    if object_type == "place":
        name = record.get("name")
        if isinstance(name, dict):
            return str(name.get("value") or record.get("title") or "")
        return str(name or record.get("title") or "")
    if object_type == "source":
        return str(record.get("title") or "")
    if object_type == "citation":
        return str(record.get("page") or "")
    if object_type == "media":
        return str(record.get("desc") or record.get("path") or "")
    if object_type == "note":
        text = record.get("text")
        if isinstance(text, dict):
            return str(text.get("string") or "")[:120]
        return str(text or "")[:120]
    if object_type == "repository":
        return str(record.get("name") or "")
    return ""


def _record_summary(object_type: str, record: dict[str, Any]) -> dict[str, Any]:
    return {
        "handle": record.get("handle"),
        "gramps_id": record.get("gramps_id"),
        "label": _label(object_type, record),
    }


def _display_value(object_type: str, field: str, value: Any) -> Any:
    return _truncate(value)


def _list_overlap(field: str, left: list[Any], right: list[Any]) -> dict[str, int]:
    left_ids = {_list_identity(field, item) for item in left}
    right_ids = {_list_identity(field, item) for item in right}
    return {
        "phoenix": len(left),
        "titanic": len(right),
        "common": len(left_ids & right_ids),
        "phoenix_only": len(left_ids - right_ids),
        "titanic_only": len(right_ids - left_ids),
    }


def _field_values_equal(
    spec: MergeSpec, field: str, left: Any, right: Any
) -> bool:
    if field in spec.all_list_fields:
        return _values_equal(
            left if isinstance(left, list) else [],
            right if isinstance(right, list) else [],
        )
    if _is_empty(left, spec.object_type, field) and _is_empty(
        right, spec.object_type, field
    ):
        return True
    return _values_equal(left, right)


def _field_entry(
    spec: MergeSpec,
    field: str,
    kind: str,
    phoenix_value: Any,
    titanic_value: Any,
    *,
    options: list[str],
    suggested_choice: str,
    conflict: bool = False,
) -> dict[str, Any]:
    if kind in {"managed", "unmanaged"}:
        status = kind
    elif _field_values_equal(spec, field, phoenix_value, titanic_value):
        status = "same"
    elif _is_empty(phoenix_value, spec.object_type, field):
        status = "titanic_only"
    elif _is_empty(titanic_value, spec.object_type, field):
        status = "phoenix_only"
    else:
        status = "different"
    entry: dict[str, Any] = {
        "path": field,
        "kind": kind,
        "status": status,
        "phoenix": _display_value(spec.object_type, field, phoenix_value),
        "titanic": _display_value(spec.object_type, field, titanic_value),
        "options": options,
        "suggested_choice": suggested_choice,
        "conflict": conflict,
    }
    if kind in {"list", "managed"} and isinstance(phoenix_value, list) and isinstance(
        titanic_value, list
    ):
        entry["overlap"] = _list_overlap(field, phoenix_value, titanic_value)
    return entry


def _validate_choice(field: str, choice: Any, *, is_list: bool) -> Choice:
    if choice not in {"phoenix", "titanic", "union"}:
        raise ToolError(f"Choice for {field} must be phoenix, titanic, or union")
    if choice == "union" and not is_list:
        raise ToolError(f"union is only valid for list fields, not {field}")
    return cast(Choice, choice)


def _default_scalar_choice(
    spec: MergeSpec, field: str, phoenix_value: Any, titanic_value: Any
) -> tuple[str, bool]:
    """Return (choice, conflict) for a scalar field."""

    if field == "private":
        return ("titanic" if titanic_value is True else "phoenix"), False
    if _is_empty(phoenix_value, spec.object_type, field) and _is_empty(
        titanic_value, spec.object_type, field
    ):
        return "phoenix", False
    if _values_equal(phoenix_value, titanic_value):
        return "phoenix", False
    if _is_empty(phoenix_value, spec.object_type, field):
        return "titanic", False
    if _is_empty(titanic_value, spec.object_type, field):
        return "phoenix", False
    return "phoenix", True


def _parent_choice(
    spec: MergeSpec,
    field: str,
    phoenix_value: Any,
    titanic_value: Any,
    explicit: str | None,
    explicit_handle: str | None,
) -> tuple[str, str | None, bool, bool]:
    """Return (choice, resolved_handle, conflict, resolved_explicitly)."""

    phoenix_empty = _is_empty(phoenix_value)
    titanic_empty = _is_empty(titanic_value)
    if explicit_handle is not None:
        if not phoenix_empty and explicit_handle == phoenix_value:
            return "phoenix", phoenix_value, False, True
        if not titanic_empty and explicit_handle == titanic_value:
            return "titanic", titanic_value, False, True
        raise ToolError(
            f"{field} must match one of the two records' parent handles"
        )
    choice = explicit
    if choice is None:
        if phoenix_empty and titanic_empty:
            return "phoenix", None, False, False
        if phoenix_empty:
            return "titanic", titanic_value, False, False
        if titanic_empty:
            return "phoenix", phoenix_value, False, False
        if _values_equal(phoenix_value, titanic_value):
            return "phoenix", phoenix_value, False, False
        return "phoenix", phoenix_value, True, False
    if choice == "phoenix":
        if phoenix_empty and not titanic_empty:
            raise ToolError(
                f"The phoenix {field} is empty; choose the non-empty parent"
            )
        return choice, phoenix_value, False, True
    if titanic_empty and not phoenix_empty:
        raise ToolError(
            f"The titanic {field} is empty; choose the non-empty parent"
        )
    return choice, titanic_value, False, True


def _merge_behavior(spec: MergeSpec, plan: dict[str, Any]) -> dict[str, Any]:
    notes = {
        "person": (
            "Gramps merges the records and may merge duplicate families when "
            "family_merger is true."
        ),
        "family": (
            "Parent choices are passed to the merge endpoint. Different "
            "non-empty parents cause the parent person records to be merged."
        ),
        "event": (
            "Gramps does not merge type, date, place, or description; the "
            "pre-update makes the selected values survive."
        ),
        "place": (
            "The non-surviving place name is preserved in alt_names when "
            "preserve_non_surviving_names is true."
        ),
        "source": (
            "Gramps does not merge title, author, or pubinfo; non-surviving "
            "scalar values are not preserved unless copied elsewhere."
        ),
        "citation": (
            "Gramps chooses confidence by priority [0, 4, 1, 3, 2]; the "
            "post-merge pass restores the caller's choice."
        ),
        "media": (
            "Merging does not delete either media file. Differing checksums "
            "may mean the records reference different files."
        ),
        "note": (
            "Gramps does not merge text, type, or format; non-surviving text "
            "is lost unless it is copied elsewhere."
        ),
        "repository": "Gramps does not merge name or type.",
    }
    return {
        "endpoint": (
            f"/api/{OBJECT_PATHS[spec.object_type]}/{{phoenix_handle}}"
            "/merge/{titanic_handle}"
        ),
        "phoenix_survives": True,
        "titanic_deleted": True,
        "family_merger": plan.get("family_merger"),
        "managed_fields": list(spec.managed_fields),
        "union_only_lists": list(spec.union_only_lists),
        "description": notes[spec.object_type],
    }


def _warnings_for(
    spec: MergeSpec,
    plan: dict[str, Any],
    phoenix: dict[str, Any],
    titanic: dict[str, Any],
    *,
    mixed_coordinates: bool = False,
) -> list[str]:
    warnings: list[str] = []
    object_type = spec.object_type
    if object_type == "person" and plan.get("family_merger"):
        warnings.append(
            "family_merger=true may merge or delete duplicate spouse/parent "
            "families in addition to the two person records."
        )
    if object_type == "family":
        for parent in ("father_handle", "mother_handle"):
            left = phoenix.get(parent)
            right = titanic.get(parent)
            if not _is_empty(left) and not _is_empty(right) and left != right:
                warnings.append(
                    f"{parent} differs: merging these families can merge the "
                    "parent person records as well."
                )
    if object_type == "place" and mixed_coordinates:
        warnings.append(
            "Latitude and longitude were chosen from different records; "
            "verify the resulting coordinate pair."
        )
    if object_type == "source":
        warnings.append(
            "Gramps does not preserve non-surviving title, author, or pubinfo "
            "values automatically; copy them elsewhere if they matter."
        )
    if object_type == "media":
        warnings.append(
            "Merging does not delete either media file."
        )
        phoenix_checksum = checksum_hex(phoenix.get("checksum"))
        titanic_checksum = checksum_hex(titanic.get("checksum"))
        phoenix_path = str(phoenix.get("path") or "")
        titanic_path = str(titanic.get("path") or "")
        if (
            phoenix_checksum
            and titanic_checksum
            and phoenix_checksum != titanic_checksum
        ):
            warnings.append(
                "The media checksums differ, so the records may reference "
                "different files."
            )
        if (
            phoenix_checksum
            and titanic_checksum
            and phoenix_checksum == titanic_checksum
            and phoenix_path != titanic_path
        ):
            warnings.append(
                "The media checksums match but the paths differ; the records "
                "may reference the same file stored in different locations."
            )
        if (
            phoenix_checksum
            and titanic_checksum
            and phoenix_checksum != titanic_checksum
            and phoenix_path == titanic_path
        ):
            warnings.append(
                "The media paths match but the checksums differ; verify which "
                "file is current before merging."
            )
    if object_type == "note":
        warnings.append(
            "Gramps does not merge note text, type, or format; non-surviving "
            "text is lost unless it is copied elsewhere."
        )
    return warnings


def _assemble_plan(
    object_type: str,
    phoenix: dict[str, Any],
    titanic: dict[str, Any],
    *,
    phoenix_etag: str | None = None,
    titanic_etag: str | None = None,
    choices: dict[str, Any] | None = None,
    values: dict[str, Any] | None = None,
    family_merger: bool = True,
    phoenix_father_handle: str | None = None,
    phoenix_mother_handle: str | None = None,
    preserve_non_surviving_names: bool = True,
    explicit_choices: set[str] | None = None,
    parent_handles_explicit: bool = True,
    allow_managed_choices: bool = False,
) -> PreparedMerge:
    spec = _spec(object_type)
    caller_choices = dict(choices or {})
    caller_values = dict(values or {})
    if not isinstance(choices or {}, dict):
        raise ToolError("choices must be a JSON object")
    if not isinstance(values or {}, dict):
        raise ToolError("values must be a JSON object")

    allowed = set(spec.choosable_fields)
    managed_choices = set(spec.all_list_fields) - set(spec.list_fields)
    union_only = set(spec.union_only_lists)
    choice_allowed = (
        allowed
        | union_only
        | (managed_choices if allow_managed_choices else set())
    )
    unknown_choices = set(caller_choices) - choice_allowed
    if unknown_choices:
        raise ToolError(
            f"Unknown or non-choosable merge fields: {', '.join(sorted(unknown_choices))}"
        )
    for field in union_only & set(caller_choices):
        if caller_choices[field] != "union":
            raise ToolError(f"{field} is union-only; choose 'union'")
    if allow_managed_choices:
        for field in managed_choices & set(caller_choices):
            if caller_choices[field] != "union":
                raise ToolError(f"{field} is managed by Gramps; choose 'union'")
    value_allowed = set(spec.scalar_fields) | set(spec.list_fields)
    unknown_values = set(caller_values) - value_allowed
    if unknown_values:
        raise ToolError(
            f"Unknown or non-choosable merge fields: {', '.join(sorted(unknown_values))}"
        )
    if set(caller_choices) & set(caller_values):
        # Values win, but allowing both is convenient and documented.
        pass

    explicit_keys = (
        set(explicit_choices)
        if explicit_choices is not None
        else set(caller_choices) | set(caller_values)
    )
    explicit_keys &= allowed
    resolved_choices: dict[str, str] = {}
    for field in spec.scalar_fields + spec.list_fields:
        is_list = field in spec.list_fields
        if field in caller_choices:
            resolved_choices[field] = _validate_choice(
                field, caller_choices[field], is_list=is_list
            )
        elif is_list:
            resolved_choices[field] = "union"
        else:
            resolved_choices[field] = "phoenix"
    for field in spec.union_only_lists:
        if field in caller_choices:
            resolved_choices[field] = _validate_choice(
                field, caller_choices[field], is_list=True
            )
    for field in spec.all_list_fields:
        resolved_choices.setdefault(field, "union")

    desired: dict[str, Any] = {}
    conflicts: list[str] = []
    unresolved: list[str] = []

    # Group defaults: media file fields follow the record supplying a path.
    group_source: str | None = None
    if spec.file_group:
        phoenix_path = phoenix.get("path")
        titanic_path = titanic.get("path")
        if not _is_empty(phoenix_path):
            group_source = "phoenix"
        elif not _is_empty(titanic_path):
            group_source = "titanic"
        if "path" in caller_choices:
            group_source = caller_choices["path"]
        elif "path" in caller_values:
            group_source = None
    coordinate_source: str | None = None
    if object_type == "place":
        phoenix_complete = not (
            _is_empty(phoenix.get("lat")) or _is_empty(phoenix.get("long"))
        )
        titanic_complete = not (
            _is_empty(titanic.get("lat")) or _is_empty(titanic.get("long"))
        )
        if phoenix_complete and not titanic_complete:
            coordinate_source = "phoenix"
        elif titanic_complete and not phoenix_complete:
            coordinate_source = "titanic"

    for field in spec.scalar_fields:
        phoenix_value = phoenix.get(field)
        titanic_value = titanic.get(field)
        if field in caller_values:
            if field in spec.file_group and group_source is not None:
                conflict = False
                if field == "path":
                    _, conflict = _default_scalar_choice(
                        spec, field, phoenix_value, titanic_value
                    )
            elif field in {"lat", "long"} and coordinate_source is not None:
                conflict = False
            else:
                _, conflict = _default_scalar_choice(
                    spec, field, phoenix_value, titanic_value
                )
            if conflict:
                # A custom value resolves the conflict, but the field is
                # still reported as a conflict in the preview.
                conflicts.append(field)
            desired[field] = _normalize_scalar(
                object_type, field, caller_values[field]
            )
            continue
        if field in spec.file_group and group_source is not None:
            default_choice = group_source
            conflict = False
            if field == "path" and group_source == "phoenix":
                _, conflict = _default_scalar_choice(
                    spec, field, phoenix_value, titanic_value
                )
            elif field == "path" and group_source == "titanic":
                _, conflict = _default_scalar_choice(
                    spec, field, phoenix_value, titanic_value
                )
            if field in caller_choices:
                default_choice = _validate_choice(
                    field, caller_choices[field], is_list=False
                )
                if field in explicit_keys:
                    conflict = False
            resolved_choices[field] = default_choice
        elif field in {"lat", "long"} and coordinate_source is not None:
            default_choice = coordinate_source
            if field in caller_choices:
                default_choice = _validate_choice(
                    field, caller_choices[field], is_list=False
                )
            resolved_choices[field] = default_choice
            conflict = False
        else:
            default_choice, conflict = _default_scalar_choice(
                spec, field, phoenix_value, titanic_value
            )
            if field in caller_choices:
                default_choice = _validate_choice(
                    field, caller_choices[field], is_list=False
                )
                if field in explicit_keys:
                    conflict = False
            resolved_choices[field] = default_choice
        if conflict:
            conflicts.append(field)
            if field not in explicit_keys:
                unresolved.append(field)
        desired[field] = (
            deepcopy(phoenix_value)
            if resolved_choices[field] == "phoenix"
            else deepcopy(titanic_value)
        )

    for field in spec.list_fields:
        phoenix_value = phoenix.get(field)
        titanic_value = titanic.get(field)
        left = phoenix_value if isinstance(phoenix_value, list) else []
        right = titanic_value if isinstance(titanic_value, list) else []
        if field in caller_values:
            desired[field] = _normalize_list(object_type, field, caller_values[field])
            continue
        choice = resolved_choices[field]
        if choice == "union":
            desired[field] = _union_values(field, left, right)
        elif choice == "phoenix":
            desired[field] = deepcopy(left)
        else:
            desired[field] = deepcopy(right)

    # Parent choices are resolved to concrete handles for the merge endpoint.
    parent_handles = {
        "father_handle": phoenix_father_handle,
        "mother_handle": phoenix_mother_handle,
    }
    resolved_parent_handles: dict[str, str | None] = {
        "father_handle": None,
        "mother_handle": None,
    }
    for field in spec.parent_fields:
        supplied_handle = parent_handles.get(field)
        if supplied_handle is not None:
            _validate_handle(supplied_handle, field)
        explicit_handle = (
            supplied_handle
            if supplied_handle is not None and parent_handles_explicit
            else None
        )
        if explicit_handle is not None:
            explicit_keys.add(field)
        explicit_choice = (
            caller_choices.get(field) if field in explicit_keys else None
        )
        choice, resolved_handle, conflict, resolved_explicitly = _parent_choice(
            spec,
            field,
            phoenix.get(field),
            titanic.get(field),
            explicit_choice,
            explicit_handle,
        )
        resolved_choices[field] = choice
        resolved_parent_handles[field] = resolved_handle
        desired[field] = resolved_handle
        if conflict:
            conflicts.append(field)
            if not resolved_explicitly and field not in explicit_keys:
                unresolved.append(field)

    # Preserve a non-surviving primary name in the alternate-name list.
    if (
        preserve_non_surviving_names
        and spec.name_field
        and spec.alternate_name_field
    ):
        alternate_field = spec.alternate_name_field
        surviving_name = desired.get(spec.name_field)
        alternates = desired.get(alternate_field)
        if not isinstance(alternates, list):
            alternates = []
        for source in (phoenix, titanic):
            candidate = source.get(spec.name_field)
            if _is_empty(candidate) or _values_equal(candidate, surviving_name):
                continue
            if not any(
                _values_equal(candidate, existing) for existing in alternates
            ):
                alternates.append(deepcopy(candidate))
        desired[alternate_field] = alternates

    # Managed fields are shown for context but are never written by us.
    for field in spec.managed_fields:
        desired[field] = deepcopy(phoenix.get(field))
    for field in spec.union_only_lists:
        desired[field] = deepcopy(phoenix.get(field))

    known = (
        set(spec.scalar_fields)
        | set(spec.list_fields)
        | set(spec.managed_fields)
        | set(spec.union_only_lists)
        | set(spec.parent_fields)
        | _IDENTITY_FIELDS
    )
    # Future/unmanaged fields stay on phoenix and must not appear as removals
    # in the structural diff.
    for field in set(phoenix) - known:
        desired[field] = deepcopy(phoenix[field])

    plan: dict[str, Any] = {
        "version": PLAN_VERSION,
        "object_type": object_type,
        "phoenix_handle": phoenix.get("handle"),
        "titanic_handle": titanic.get("handle"),
        "phoenix_fingerprint": record_fingerprint(phoenix),
        "titanic_fingerprint": record_fingerprint(titanic),
        "phoenix_etag": phoenix_etag,
        "titanic_etag": titanic_etag,
        "choices": {
            field: resolved_choices[field]
            for field in (
                spec.scalar_fields
                + spec.list_fields
                + spec.all_list_fields
                + spec.parent_fields
            )
        },
        "values": {
            field: _normalize_list(object_type, field, caller_values[field])
            if field in spec.list_fields
            else _normalize_scalar(object_type, field, caller_values[field])
            for field in caller_values
        },
        "family_merger": bool(family_merger),
        "phoenix_father_handle": resolved_parent_handles.get("father_handle"),
        "phoenix_mother_handle": resolved_parent_handles.get("mother_handle"),
        "preserve_non_surviving_names": bool(preserve_non_surviving_names),
        "explicit_choices": sorted(explicit_keys),
        "unresolved_conflicts": list(unresolved),
    }

    enforced: list[str] = list(spec.scalar_fields)
    for field in spec.list_fields:
        if resolved_choices[field] != "union" or field in caller_values:
            enforced.append(field)
    for field in spec.always_enforce_lists:
        if field not in enforced:
            enforced.append(field)

    pre_update_fields: list[str] = []
    for field in spec.scalar_fields + spec.list_fields:
        if field in spec.parent_fields:
            continue
        if not _field_values_equal(
            spec, field, desired.get(field), phoenix.get(field)
        ):
            pre_update_fields.append(field)

    mixed_coordinates = False
    if object_type == "place":
        lat_source = resolved_choices.get("lat")
        long_source = resolved_choices.get("long")
        mixed_coordinates = lat_source != long_source

    warnings = _warnings_for(
        spec, plan, phoenix, titanic, mixed_coordinates=mixed_coordinates
    )

    fields: list[dict[str, Any]] = []
    for field in spec.scalar_fields:
        if field in spec.parent_fields:
            continue
        conflict = field in conflicts
        fields.append(
            _field_entry(
                spec,
                field,
                "scalar",
                phoenix.get(field),
                titanic.get(field),
                options=["phoenix", "titanic"],
                suggested_choice=resolved_choices[field],
                conflict=conflict,
            )
        )
    for field in spec.parent_fields:
        fields.append(
            _field_entry(
                spec,
                field,
                "parent",
                phoenix.get(field),
                titanic.get(field),
                options=["phoenix", "titanic"],
                suggested_choice=resolved_choices[field],
                conflict=field in conflicts,
            )
        )
    for field in spec.list_fields:
        fields.append(
            _field_entry(
                spec,
                field,
                "list",
                phoenix.get(field) if isinstance(phoenix.get(field), list) else [],
                titanic.get(field) if isinstance(titanic.get(field), list) else [],
                options=["phoenix", "titanic", "union"],
                suggested_choice=resolved_choices[field],
            )
        )
    for field in spec.union_only_lists:
        fields.append(
            _field_entry(
                spec,
                field,
                "managed",
                phoenix.get(field) if isinstance(phoenix.get(field), list) else [],
                titanic.get(field) if isinstance(titanic.get(field), list) else [],
                options=[],
                suggested_choice="union",
            )
        )
    for field in spec.managed_fields:
        fields.append(
            _field_entry(
                spec,
                field,
                "managed",
                phoenix.get(field),
                titanic.get(field),
                options=[],
                suggested_choice="union"
                if field.endswith("_list")
                else "phoenix",
            )
        )
    for field in sorted((set(phoenix) | set(titanic)) - known):
        fields.append(
            _field_entry(
                spec,
                field,
                "unmanaged",
                phoenix.get(field),
                titanic.get(field),
                options=[],
                suggested_choice="phoenix",
            )
        )

    current = {
        key: value
        for key, value in _strip_read_only(phoenix).items()
        if key not in _IDENTITY_FIELDS
    }
    desired_clean = {
        key: value for key, value in desired.items() if key not in _IDENTITY_FIELDS
    }
    changes = []
    for change in _diff(current, desired_clean):
        field = change["path"].split(".", 1)[0]
        if field in spec.scalar_fields + spec.list_fields + spec.parent_fields:
            if _field_values_equal(
                spec, field, current.get(field), desired_clean.get(field)
            ):
                continue
        elif _values_equal(current.get(field), desired_clean.get(field)):
            continue
        changes.append(change)
    result_preview = {
        "object_type": object_type,
        "handle": phoenix.get("handle"),
        "gramps_id": phoenix.get("gramps_id"),
        "label": _label(object_type, desired),
        "changed_fields": [change["path"] for change in changes],
        "object": _truncate(
            {
                **deepcopy(desired),
                "handle": phoenix.get("handle"),
                "gramps_id": phoenix.get("gramps_id"),
                "_class": CLASS_NAMES[object_type],
            }
        ),
    }

    return PreparedMerge(
        plan=plan,
        phoenix=phoenix,
        titanic=titanic,
        desired=desired,
        fields=fields,
        changes=changes,
        conflicts=conflicts,
        unresolved_conflicts=unresolved,
        warnings=warnings,
        pre_update_fields=pre_update_fields,
        enforced_fields=enforced,
        result_preview=result_preview,
    )


def plan_from_records(
    object_type: str,
    phoenix: dict[str, Any],
    titanic: dict[str, Any],
    *,
    phoenix_etag: str | None = None,
    titanic_etag: str | None = None,
    choices: dict[str, Any] | None = None,
    values: dict[str, Any] | None = None,
    family_merger: bool = True,
    phoenix_father_handle: str | None = None,
    phoenix_mother_handle: str | None = None,
    preserve_non_surviving_names: bool = True,
) -> PreparedMerge:
    """Build a plan from already-fetched records (used by proposals)."""

    return _assemble_plan(
        object_type,
        phoenix,
        titanic,
        phoenix_etag=phoenix_etag,
        titanic_etag=titanic_etag,
        choices=choices,
        values=values,
        family_merger=family_merger,
        phoenix_father_handle=phoenix_father_handle,
        phoenix_mother_handle=phoenix_mother_handle,
        preserve_non_surviving_names=preserve_non_surviving_names,
    )


def validate_plan_envelope(plan: Any) -> dict[str, Any]:
    """Validate the versioned, self-contained merge-plan envelope."""

    if not isinstance(plan, dict):
        raise ToolError("plan must be a JSON object returned by gramps_plan_merge")
    if plan.get("version") != PLAN_VERSION:
        raise ToolError(f"Unsupported merge plan version: {plan.get('version')!r}")
    object_type = plan.get("object_type")
    if object_type not in SPECS:
        raise ToolError(f"Unsupported merge object type: {object_type!r}")
    for key in ("phoenix_handle", "titanic_handle"):
        _validate_handle(plan.get(key), key)
    if plan["phoenix_handle"] == plan["titanic_handle"]:
        raise ToolError("Phoenix and titanic handles must be different")
    if not isinstance(plan.get("choices"), dict):
        raise ToolError("plan.choices must be an object")
    for field, choice in plan["choices"].items():
        if not isinstance(field, str) or choice not in {
            "phoenix",
            "titanic",
            "union",
        }:
            raise ToolError(f"plan.choices has an invalid entry for {field!r}")
    if not isinstance(plan.get("values"), dict):
        raise ToolError("plan.values must be an object")
    if not all(isinstance(field, str) for field in plan["values"]):
        raise ToolError("plan.values must be keyed by field name")
    if not isinstance(plan.get("family_merger"), bool):
        raise ToolError("plan.family_merger must be a boolean")
    if not isinstance(plan.get("preserve_non_surviving_names"), bool):
        raise ToolError("plan.preserve_non_surviving_names must be a boolean")
    for key in ("phoenix_father_handle", "phoenix_mother_handle"):
        if key not in plan:
            raise ToolError(f"plan.{key} is required")
        value = plan.get(key)
        if value is not None:
            _validate_handle(value, key)
    for key in ("explicit_choices", "unresolved_conflicts"):
        value = plan.get(key)
        if not isinstance(value, list) or not all(
            isinstance(item, str) for item in value
        ):
            raise ToolError(f"plan.{key} must be a list of strings")
    for key in ("phoenix_fingerprint", "titanic_fingerprint"):
        value = plan.get(key)
        if not isinstance(value, str) or not value:
            raise ToolError(f"plan.{key} must be a non-empty string")
    for key in ("phoenix_etag", "titanic_etag"):
        value = plan.get(key)
        if value is not None and not isinstance(value, str):
            raise ToolError(f"plan.{key} must be a string or null")
    return plan


def _plan_matches_records(
    plan: dict[str, Any],
    phoenix: dict[str, Any],
    titanic: dict[str, Any],
) -> bool:
    return (
        plan.get("phoenix_fingerprint") == record_fingerprint(phoenix)
        and plan.get("titanic_fingerprint") == record_fingerprint(titanic)
    )


async def _fetch_record(
    ctx: Context, object_type: str, handle: str
) -> tuple[dict[str, Any], str | None]:
    path = f"/api/{OBJECT_PATHS[object_type]}/{quote(handle, safe='')}"
    response = await client(ctx).get_response(path, use_cache=False)
    payload = response.json()
    if not isinstance(payload, dict):
        raise ToolError(f"Could not read {object_type} {handle}")
    return payload, response.headers.get("ETag")


async def build_merge_plan(
    ctx: Context,
    object_type: MergeObjectType,
    phoenix_handle: str,
    titanic_handle: str,
    *,
    choices: dict[str, Any] | None = None,
    values: dict[str, Any] | None = None,
    family_merger: bool = True,
    phoenix_father_handle: str | None = None,
    phoenix_mother_handle: str | None = None,
    preserve_non_surviving_names: bool = True,
) -> PreparedMerge:
    """Fetch both records and build a complete, validated merge plan."""

    if phoenix_handle == titanic_handle:
        raise ToolError("Phoenix and titanic handles must be different")
    _validate_handle(phoenix_handle, "phoenix_handle")
    _validate_handle(titanic_handle, "titanic_handle")
    phoenix, phoenix_etag = await _fetch_record(ctx, object_type, phoenix_handle)
    titanic, titanic_etag = await _fetch_record(ctx, object_type, titanic_handle)
    return _assemble_plan(
        object_type,
        phoenix,
        titanic,
        phoenix_etag=phoenix_etag,
        titanic_etag=titanic_etag,
        choices=choices,
        values=values,
        family_merger=family_merger,
        phoenix_father_handle=phoenix_father_handle,
        phoenix_mother_handle=phoenix_mother_handle,
        preserve_non_surviving_names=preserve_non_surviving_names,
    )


def prepare_from_plan(
    plan: dict[str, Any],
    phoenix: dict[str, Any],
    titanic: dict[str, Any],
    *,
    phoenix_etag: str | None = None,
    titanic_etag: str | None = None,
) -> PreparedMerge:
    """Rebuild desired values from a stored plan and current records."""

    validate_plan_envelope(plan)
    return _assemble_plan(
        cast(str, plan["object_type"]),
        phoenix,
        titanic,
        phoenix_etag=phoenix_etag if phoenix_etag is not None else plan.get("phoenix_etag"),
        titanic_etag=titanic_etag if titanic_etag is not None else plan.get("titanic_etag"),
        choices=cast(dict[str, Any], plan.get("choices") or {}),
        values=cast(dict[str, Any], plan.get("values") or {}),
        family_merger=bool(plan.get("family_merger", True)),
        phoenix_father_handle=plan.get("phoenix_father_handle"),
        phoenix_mother_handle=plan.get("phoenix_mother_handle"),
        preserve_non_surviving_names=bool(
            plan.get("preserve_non_surviving_names", True)
        ),
        explicit_choices=set(cast(list[str], plan.get("explicit_choices") or [])),
        parent_handles_explicit=False,
        allow_managed_choices=True,
    )


# ---------------------------------------------------------------------------
# Transaction history and undo planning


def _transaction_changes(transaction: Any) -> list[dict[str, Any]]:
    if not isinstance(transaction, dict):
        return []
    changes = transaction.get("changes")
    if isinstance(changes, list):
        return [change for change in changes if isinstance(change, dict)]
    if (
        "handle" in transaction
        or "obj_handle" in transaction
        or "old" in transaction
        or "new" in transaction
        or "old_data" in transaction
        or "new_data" in transaction
    ):
        return [transaction]
    return []


def _change_object(change: dict[str, Any], key: str) -> dict[str, Any] | None:
    value = change.get(key)
    return value if isinstance(value, dict) else None


def _change_handle(change: dict[str, Any]) -> str | None:
    for key in ("handle", "obj_handle"):
        direct = change.get(key)
        if isinstance(direct, str):
            return direct
    for key in ("new", "old", "new_data", "old_data"):
        obj = _change_object(change, key)
        if obj and isinstance(obj.get("handle"), str):
            return cast(str, obj["handle"])
    return None


def _change_class(change: dict[str, Any]) -> str | None:
    for key in ("_class", "obj_class"):
        direct = change.get(key)
        if isinstance(direct, str):
            return direct
    for key in ("new", "old", "new_data", "old_data"):
        obj = _change_object(change, key)
        if obj and isinstance(obj.get("_class"), str):
            return cast(str, obj["_class"])
    return None


def _change_is_delete(change: dict[str, Any]) -> bool:
    # Gramps transaction change types: 0 = add, 1 = update, 2 = delete.
    if change.get("trans_type") in {2, "2"}:
        return True
    action = str(change.get("action") or change.get("type") or "").lower()
    if action in {"delete", "deleted", "remove", "removed"}:
        return True
    if "old" in change and "new" not in change:
        return True
    if "old_data" in change and not change.get("new_data"):
        return True
    if change.get("old") and not change.get("new"):
        return True
    new = change.get("new")
    return new is None and "old" in change


def _change_matches(
    change: dict[str, Any], object_type: str, handle: str, *, deleted: bool
) -> bool:
    if _change_handle(change) != handle:
        return False
    class_name = _change_class(change)
    if class_name is not None and class_name != CLASS_NAMES[object_type]:
        return False
    return _change_is_delete(change) if deleted else not _change_is_delete(change)


async def _history(
    ctx: Context,
    *,
    pagesize: int = 100,
    after_id: int | None = None,
    sort: str = "-id",
    include_objects: bool = True,
) -> list[dict[str, Any]]:
    params: dict[str, Any] = {
        "pagesize": pagesize,
        "sort": sort,
        "old": str(include_objects).lower(),
        "new": str(include_objects).lower(),
    }
    if after_id is not None:
        params["after_id"] = after_id
    payload = await client(ctx).get_json(
        "/api/transactions/history/", params=params, use_cache=False
    )
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict) and isinstance(payload.get("items"), list):
        return [item for item in payload["items"] if isinstance(item, dict)]
    return []


async def _transaction_old_object(
    ctx: Context,
    transaction_id: int,
    object_type: str,
    handle: str,
) -> dict[str, Any] | None:
    """Return the pre-transaction state of an object from history."""

    try:
        payload = await client(ctx).get_json(
            f"/api/transactions/history/{transaction_id}",
            params={"old": "true", "new": "true"},
            use_cache=False,
        )
    except Exception:
        return None
    transactions = payload if isinstance(payload, list) else [payload]
    for transaction in transactions:
        for change in _transaction_changes(transaction):
            if not _change_matches(
                change, object_type, handle, deleted=False
            ):
                continue
            old = _change_object(change, "old_data") or _change_object(
                change, "old"
            )
            if old is not None:
                return old
    return None


async def _latest_transaction_id(ctx: Context) -> int | None:
    try:
        transactions = await _history(
            ctx, pagesize=1, sort="-id", include_objects=False
        )
    except Exception:
        return None
    ids = [
        cast(int, item.get("id"))
        for item in transactions
        if isinstance(item.get("id"), int)
    ]
    return max(ids) if ids else None


async def _find_transaction_id(
    ctx: Context,
    object_type: str,
    handle: str,
    *,
    after_id: int | None,
    deleted: bool,
    before_id: int | None = None,
    strict: bool = False,
) -> int | None:
    try:
        if after_id is None:
            transactions = await _history(
                ctx, pagesize=100, sort="-id", include_objects=True
            )
        else:
            transactions = await _history(
                ctx,
                pagesize=100,
                after_id=after_id,
                sort="id",
                include_objects=True,
            )
    except Exception:
        if strict:
            raise
        return None
    for transaction in transactions:
        transaction_id = transaction.get("id")
        if not isinstance(transaction_id, int):
            continue
        if after_id is not None and transaction_id <= after_id:
            continue
        if before_id is not None and transaction_id >= before_id:
            continue
        for change in _transaction_changes(transaction):
            if _change_matches(change, object_type, handle, deleted=deleted):
                return transaction_id
    return None


def _undo_step(order: int, role: str, transaction_id: int) -> dict[str, Any]:
    return {
        "order": order,
        "role": role,
        "transaction_id": transaction_id,
        "tool": "gramps_undo_transaction",
        "arguments": {
            "transaction_id": transaction_id,
            "force": False,
            "message": "Undo merge workbench",
        },
        "confirm_required": True,
        "check": {
            "tool": "gramps_check_undo_transaction",
            "arguments": {"transaction_id": transaction_id},
        },
    }


def build_undo_plan(
    *,
    object_type: str,
    phoenix_handle: str,
    titanic_handle: str,
    history_available: bool,
    merge_transaction_id: int | None,
    pre_merge_transaction_id: int | None = None,
    post_merge_transaction_id: int | None = None,
    pre_merge_performed: bool = False,
    post_merge_performed: bool = False,
    pre_merge_candidate: dict[str, Any] | None = None,
    post_merge_candidate: dict[str, Any] | None = None,
    check_results: dict[int, Any] | None = None,
) -> dict[str, Any]:
    """Build an ordered undo plan: post-update, merge, pre-update."""

    steps: list[dict[str, Any]] = []
    order = 1
    for role, transaction_id in (
        ("post_merge_update", post_merge_transaction_id),
        ("merge", merge_transaction_id),
        ("pre_merge_update", pre_merge_transaction_id),
    ):
        if transaction_id is None:
            continue
        step = _undo_step(order, role, transaction_id)
        if check_results and transaction_id in check_results:
            step["check_result"] = check_results[transaction_id]
        steps.append(step)
        order += 1
    complete = bool(history_available and merge_transaction_id is not None)
    if pre_merge_transaction_id is not None and merge_transaction_id is None:
        complete = False
    if pre_merge_performed and pre_merge_transaction_id is None:
        complete = False
    if post_merge_performed and post_merge_transaction_id is None:
        complete = False
    if check_results and any(
        isinstance(value, dict) and value.get("error")
        for value in check_results.values()
    ):
        complete = False
    plan: dict[str, Any] = {
        "strategy": "undo_transactions_in_order",
        "complete": complete,
        "history_available": history_available,
        "restores_titanic": merge_transaction_id is not None,
        "object_type": object_type,
        "phoenix_handle": phoenix_handle,
        "titanic_handle": titanic_handle,
        "steps": steps,
        "note": (
            "Check conflicts, then undo in the listed order. Each call "
            "requires confirm=true."
        ),
    }
    if pre_merge_candidate is not None:
        plan["pre_merge_candidate"] = pre_merge_candidate
    if post_merge_candidate is not None:
        plan["post_merge_candidate"] = post_merge_candidate
    if not complete:
        plan["fallback"] = (
            "Use gramps_get_recent_changes to locate the merge transaction, "
            "or gramps_get_merge_undo_plan with explicit transaction IDs."
        )
    return plan


async def _check_undo(ctx: Context, transaction_id: int) -> Any:
    try:
        return await client(ctx).get_json(
            f"/api/transactions/history/{transaction_id}/undo",
            use_cache=False,
        )
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}


# ---------------------------------------------------------------------------
# Safe execution


def _merge_path(object_type: str, phoenix_handle: str, titanic_handle: str) -> str:
    return (
        f"/api/{OBJECT_PATHS[object_type]}/{quote(phoenix_handle, safe='')}"
        f"/merge/{quote(titanic_handle, safe='')}"
    )


def _object_path(object_type: str, handle: str) -> str:
    return f"/api/{OBJECT_PATHS[object_type]}/{quote(handle, safe='')}"


def _changed_new_object(payload: Any) -> dict[str, Any] | None:
    changes = payload if isinstance(payload, list) else [payload]
    for change in changes:
        if isinstance(change, dict) and isinstance(change.get("new"), dict):
            return cast(dict[str, Any], change["new"])
    if isinstance(payload, dict) and isinstance(payload.get("handle"), str):
        return payload
    return None


def _full_object(
    object_type: str, record: dict[str, Any], updates: dict[str, Any]
) -> dict[str, Any]:
    obj = _strip_read_only(record)
    for key, value in updates.items():
        if key in _IDENTITY_FIELDS:
            continue
        obj[key] = deepcopy(value)
    obj["handle"] = record.get("handle")
    obj["gramps_id"] = record.get("gramps_id")
    obj["_class"] = CLASS_NAMES[object_type]
    return obj


def _preflight(
    plan: dict[str, Any],
    phoenix: dict[str, Any],
    titanic: dict[str, Any],
    phoenix_etag: str | None,
    titanic_etag: str | None,
    *,
    expected_phoenix_etag: str | None,
    expected_titanic_etag: str | None,
    force: bool,
) -> None:
    if force:
        return
    for label, record, current_etag, expected_etag in (
        ("phoenix", phoenix, phoenix_etag, expected_phoenix_etag),
        ("titanic", titanic, titanic_etag, expected_titanic_etag),
    ):
        if expected_etag is None:
            expected_etag = plan.get(f"{label}_etag")
        if expected_etag is not None and current_etag is not None:
            if current_etag != expected_etag:
                raise ETagConflictError(
                    cast(str, plan["object_type"]),
                    cast(str, plan[f"{label}_handle"]),
                    expected_etag,
                    current_etag,
                )
            continue
        expected_fingerprint = plan.get(f"{label}_fingerprint")
        if expected_fingerprint and record_fingerprint(record) != expected_fingerprint:
            raise ETagConflictError(
                cast(str, plan["object_type"]),
                cast(str, plan[f"{label}_handle"]),
                expected_etag or expected_fingerprint,
                current_etag,
            )


def _is_ambiguous_merge_error(exc: Exception) -> bool:
    """Return whether a merge POST may have reached Gramps."""

    if isinstance(exc, GrampsApiError):
        code = exc.status_code
        if code is None:
            return True
        if code in {408, 425, 429}:
            return True
        return code >= 500
    if isinstance(exc, (httpx.HTTPError, OSError, TimeoutError)):
        return True
    if isinstance(exc, (ValueError, ToolError)):
        return False
    return True


def _aborted_merge_result(
    base_result: dict[str, Any],
    *,
    object_type: str,
    phoenix_handle: str,
    titanic_handle: str,
    history_available: bool,
    pre_update_performed: bool,
    pre_update_fields: list[str],
    pre_update_id: int | None,
    reason: str,
    error: str,
    conflict: bool,
    status_code: int | None = None,
    retryable: bool = False,
) -> dict[str, Any]:
    undo_plan = build_undo_plan(
        object_type=object_type,
        phoenix_handle=phoenix_handle,
        titanic_handle=titanic_handle,
        history_available=history_available,
        merge_transaction_id=None,
        pre_merge_transaction_id=pre_update_id,
        pre_merge_performed=pre_update_performed,
    )
    return {
        "operation": "aborted",
        "dry_run": False,
        **base_result,
        "reason": reason,
        "error": error,
        "status_code": status_code,
        "conflict": conflict,
        "retryable": retryable,
        "ambiguous": False,
        "pre_merge_update": {
            "performed": pre_update_performed,
            "fields": pre_update_fields,
            "transaction_id": pre_update_id,
        },
        "merge": {"performed": False, "transaction_id": None},
        "undo_plan": undo_plan,
    }


def _ambiguous_merge_failure_result(
    base_result: dict[str, Any],
    *,
    object_type: str,
    phoenix_handle: str,
    titanic_handle: str,
    history_available: bool,
    pre_update_performed: bool,
    pre_update_fields: list[str],
    pre_update_id: int | None,
    error: str,
    status_code: int | None,
) -> dict[str, Any]:
    undo_plan = build_undo_plan(
        object_type=object_type,
        phoenix_handle=phoenix_handle,
        titanic_handle=titanic_handle,
        history_available=history_available,
        merge_transaction_id=None,
        pre_merge_transaction_id=pre_update_id,
        pre_merge_performed=pre_update_performed,
    )
    return {
        "operation": "merge_failed",
        "dry_run": False,
        **base_result,
        "reason": "merge_outcome_unknown",
        "error": error,
        "status_code": status_code,
        "conflict": False,
        "ambiguous": True,
        "retry_safe": False,
        "pre_merge_update": {
            "performed": pre_update_performed,
            "fields": pre_update_fields,
            "transaction_id": pre_update_id,
        },
        "merge": {"performed": None, "transaction_id": None},
        "undo_plan": undo_plan,
        "warnings": [
            *base_result.get("warnings", []),
            "The merge may have reached Gramps. Verify the tree or call "
            "gramps_get_merge_undo_plan before retrying; do not assume the "
            "merge failed.",
        ],
    }


def _merge_failed_result(
    base_result: dict[str, Any],
    *,
    object_type: str,
    phoenix_handle: str,
    titanic_handle: str,
    history_available: bool,
    pre_update_performed: bool,
    pre_update_fields: list[str],
    pre_update_id: int | None,
    error: str,
    status_code: int | None,
    conflict: bool,
) -> dict[str, Any]:
    undo_plan = build_undo_plan(
        object_type=object_type,
        phoenix_handle=phoenix_handle,
        titanic_handle=titanic_handle,
        history_available=history_available,
        merge_transaction_id=None,
        pre_merge_transaction_id=pre_update_id,
        pre_merge_performed=pre_update_performed,
    )
    return {
        "operation": "merge_failed",
        "dry_run": False,
        **base_result,
        "reason": "merge_conflict" if conflict else "merge_failed",
        "error": error,
        "status_code": status_code,
        "conflict": conflict,
        "ambiguous": False,
        "pre_merge_update": {
            "performed": pre_update_performed,
            "fields": pre_update_fields,
            "transaction_id": pre_update_id,
        },
        "merge": {"performed": False, "transaction_id": None},
        "undo_plan": undo_plan,
    }


async def _execute_merge_plan_impl(
    ctx: Context,
    plan: dict[str, Any],
    *,
    expected_phoenix_etag: str | None = None,
    expected_titanic_etag: str | None = None,
    force: bool = False,
    dry_run: bool = False,
    acknowledge_conflicts: bool = False,
    on_before_merge: Callable[[], Awaitable[None]] | None = None,
    _on_before_pre_update: Callable[[], Awaitable[None]] | None = None,
) -> dict[str, Any]:
    """Execute a validated merge plan, or preview it when ``dry_run`` is true."""

    validate_plan_envelope(plan)
    object_type = cast(str, plan["object_type"])
    phoenix_handle = cast(str, plan["phoenix_handle"])
    titanic_handle = cast(str, plan["titanic_handle"])
    if phoenix_handle == titanic_handle:
        raise ToolError("Phoenix and titanic handles must be different")

    phoenix, phoenix_etag = await _fetch_record(ctx, object_type, phoenix_handle)
    titanic, titanic_etag = await _fetch_record(ctx, object_type, titanic_handle)
    _preflight(
        plan,
        phoenix,
        titanic,
        phoenix_etag,
        titanic_etag,
        expected_phoenix_etag=expected_phoenix_etag,
        expected_titanic_etag=expected_titanic_etag,
        force=force,
    )

    prepared = prepare_from_plan(
        plan,
        phoenix,
        titanic,
        phoenix_etag=phoenix_etag,
        titanic_etag=titanic_etag,
    )
    acknowledgement_required = bool(prepared.unresolved_conflicts)
    base_result: dict[str, Any] = {
        "object_type": object_type,
        "phoenix_handle": phoenix_handle,
        "titanic_handle": titanic_handle,
        "plan": prepared.plan,
        "changes": prepared.changes,
        "result_preview": prepared.result_preview,
        "pre_update_fields": prepared.pre_update_fields,
        "enforced_fields": prepared.enforced_fields,
        "unresolved_conflicts": prepared.unresolved_conflicts,
        "acknowledgement_required": acknowledgement_required,
        "warnings": prepared.warnings,
    }
    if dry_run:
        return {"operation": "merge_dry_run", "dry_run": True, **base_result}
    if acknowledgement_required and not acknowledge_conflicts:
        raise ToolError(
            "The merge has unresolved field conflicts: "
            f"{', '.join(prepared.unresolved_conflicts)}. Supply explicit "
            "choices/values or set acknowledge_conflicts=true after review."
        )

    history_available = True
    try:
        baseline_transactions = await _history(
            ctx, pagesize=1, sort="-id", include_objects=False
        )
        baseline_ids = [
            cast(int, item.get("id"))
            for item in baseline_transactions
            if isinstance(item.get("id"), int)
        ]
        baseline_id = max(baseline_ids) if baseline_ids else None
    except Exception:
        baseline_id = None
        history_available = False

    pre_update_id: int | None = None
    pre_update_performed = False
    pre_update_new: dict[str, Any] | None = None
    if prepared.pre_update_fields:
        pre_update_performed = True
        updates = {
            field: prepared.desired.get(field)
            for field in prepared.pre_update_fields
        }
        obj = _full_object(object_type, phoenix, updates)
        try:
            normalized = _normalize(obj, object_type, phoenix_handle)  # type: ignore[arg-type]
        except ValueError as exc:
            raise ToolError(str(exc)) from exc
        if _on_before_pre_update is not None:
            await _on_before_pre_update()
        try:
            payload = await client(ctx).put_json(
                _object_path(object_type, phoenix_handle),
                json=normalized,
                extra_headers={"If-Match": phoenix_etag} if phoenix_etag else None,
            )
        except GrampsApiError as exc:
            if exc.status_code == 412:
                raise ETagConflictError(
                    object_type, phoenix_handle, phoenix_etag, phoenix_etag
                ) from exc
            raise
        pre_update_new = _changed_new_object(payload)
        pre_update_id = await _find_transaction_id(
            ctx,
            object_type,
            phoenix_handle,
            after_id=baseline_id,
            deleted=False,
        )

    # Re-read phoenix after the pre-update. A concurrent edit after our
    # pre-update would otherwise be merged and then overwritten by stale
    # post-merge corrections.
    expected_phoenix = normalized if pre_update_performed else phoenix
    try:
        current_phoenix_after_pre, current_phoenix_after_pre_etag = (
            await _fetch_record(ctx, object_type, phoenix_handle)
        )
    except Exception as exc:
        return _aborted_merge_result(
            base_result,
            object_type=object_type,
            phoenix_handle=phoenix_handle,
            titanic_handle=titanic_handle,
            history_available=history_available,
            pre_update_performed=pre_update_performed,
            pre_update_fields=prepared.pre_update_fields,
            pre_update_id=pre_update_id,
            reason="phoenix_reread_failed",
            error=(
                f"Could not re-read {object_type} {phoenix_handle} after the "
                f"pre-update: {type(exc).__name__}: {exc}. No merge request "
                "was sent."
            ),
            conflict=False,
            status_code=getattr(exc, "status_code", None),
            retryable=True,
        )
    phoenix_changed = _phoenix_state_changed(
        current=current_phoenix_after_pre,
        expected=expected_phoenix,
        pre_update_performed=pre_update_performed,
        pre_update_new=pre_update_new,
        original_etag=phoenix_etag,
        current_etag=current_phoenix_after_pre_etag,
    )
    if not force and phoenix_changed:
        return _aborted_merge_result(
            base_result,
            object_type=object_type,
            phoenix_handle=phoenix_handle,
            titanic_handle=titanic_handle,
            history_available=history_available,
            pre_update_performed=pre_update_performed,
            pre_update_fields=prepared.pre_update_fields,
            pre_update_id=pre_update_id,
            reason="phoenix_changed_after_pre_update",
            error=(
                f"{object_type} {phoenix_handle} changed after the "
                "pre-update. No merge request was sent; review the current "
                "record and create a fresh plan."
            ),
            conflict=True,
        )

    # Re-read titanic before the destructive call. A change after the
    # pre-update means our plan was built on stale data; abort instead of
    # merging an unexpected record.
    try:
        current_titanic, current_titanic_etag = await _fetch_record(
            ctx, object_type, titanic_handle
        )
    except Exception as exc:
        return _aborted_merge_result(
            base_result,
            object_type=object_type,
            phoenix_handle=phoenix_handle,
            titanic_handle=titanic_handle,
            history_available=history_available,
            pre_update_performed=pre_update_performed,
            pre_update_fields=prepared.pre_update_fields,
            pre_update_id=pre_update_id,
            reason="titanic_reread_failed",
            error=(
                f"Could not re-read {object_type} {titanic_handle} after the "
                f"pre-update: {type(exc).__name__}: {exc}. No merge request "
                "was sent."
            ),
            conflict=False,
            status_code=getattr(exc, "status_code", None),
            retryable=True,
        )
    titanic_changed = not _values_equal(
        _semantic(current_titanic), _semantic(titanic)
    )
    if (
        not titanic_changed
        and titanic_etag is not None
        and current_titanic_etag is not None
    ):
        titanic_changed = current_titanic_etag != titanic_etag
    if not force and titanic_changed:
        return _aborted_merge_result(
            base_result,
            object_type=object_type,
            phoenix_handle=phoenix_handle,
            titanic_handle=titanic_handle,
            history_available=history_available,
            pre_update_performed=pre_update_performed,
            pre_update_fields=prepared.pre_update_fields,
            pre_update_id=pre_update_id,
            reason="titanic_changed_after_pre_update",
            error=(
                f"{object_type} {titanic_handle} changed after the plan was "
                "prepared. No merge request was sent."
            ),
            conflict=True,
        )

    # Re-check phoenix immediately before the merge POST. This narrows the
    # window in which a concurrent edit can be consumed by the merge; the
    # transaction's old state is also verified after the merge below.
    try:
        current_phoenix_before_post, current_phoenix_before_post_etag = (
            await _fetch_record(ctx, object_type, phoenix_handle)
        )
    except Exception as exc:
        return _aborted_merge_result(
            base_result,
            object_type=object_type,
            phoenix_handle=phoenix_handle,
            titanic_handle=titanic_handle,
            history_available=history_available,
            pre_update_performed=pre_update_performed,
            pre_update_fields=prepared.pre_update_fields,
            pre_update_id=pre_update_id,
            reason="phoenix_reread_failed",
            error=(
                f"Could not re-read {object_type} {phoenix_handle} before "
                f"the merge: {type(exc).__name__}: {exc}. No merge request "
                "was sent."
            ),
            conflict=False,
            status_code=getattr(exc, "status_code", None),
            retryable=True,
        )
    phoenix_changed_before_post = not _values_equal(
        _record_state(current_phoenix_before_post),
        _record_state(current_phoenix_after_pre),
    )
    if not phoenix_changed_before_post:
        first_change = _change_token(current_phoenix_after_pre)
        second_change = _change_token(current_phoenix_before_post)
        if (
            first_change is not None
            and second_change is not None
            and first_change != second_change
        ):
            phoenix_changed_before_post = True
    if (
        not phoenix_changed_before_post
        and current_phoenix_after_pre_etag is not None
        and current_phoenix_before_post_etag is not None
    ):
        phoenix_changed_before_post = (
            current_phoenix_before_post_etag
            != current_phoenix_after_pre_etag
        )
    if not force and phoenix_changed_before_post:
        return _aborted_merge_result(
            base_result,
            object_type=object_type,
            phoenix_handle=phoenix_handle,
            titanic_handle=titanic_handle,
            history_available=history_available,
            pre_update_performed=pre_update_performed,
            pre_update_fields=prepared.pre_update_fields,
            pre_update_id=pre_update_id,
            reason="phoenix_changed_before_merge",
            error=(
                f"{object_type} {phoenix_handle} changed immediately before "
                "the merge. No merge request was sent; review the current "
                "record and create a fresh plan."
            ),
            conflict=True,
        )
    expected_merge_phoenix = current_phoenix_before_post

    body: dict[str, Any] | None = None
    if object_type == "person":
        body = {"family_merger": bool(plan.get("family_merger", True))}
    elif object_type == "family":
        body = {
            key: value
            for key, value in {
                "phoenix_father_handle": plan.get("phoenix_father_handle"),
                "phoenix_mother_handle": plan.get("phoenix_mother_handle"),
            }.items()
            if value is not None
        }
    merge_payload: Any = None
    merge_transaction_id: int | None = None
    recovered_from_history = False
    if on_before_merge is not None:
        try:
            await on_before_merge()
        except Exception as exc:
            return _aborted_merge_result(
                base_result,
                object_type=object_type,
                phoenix_handle=phoenix_handle,
                titanic_handle=titanic_handle,
                history_available=history_available,
                pre_update_performed=pre_update_performed,
                pre_update_fields=prepared.pre_update_fields,
                pre_update_id=pre_update_id,
                reason="pre_merge_marker_failed",
                error=(
                    "Could not persist the pre-merge marker; no merge "
                    f"request was sent: {type(exc).__name__}: {exc}"
                ),
                conflict=False,
                retryable=True,
            )
    try:
        merge_payload = await client(ctx).post_json(
            _merge_path(object_type, phoenix_handle, titanic_handle), json=body
        )
    except GrampsApiError as exc:
        status_code = exc.status_code
        if status_code in {409, 412}:
            return _merge_failed_result(
                base_result,
                object_type=object_type,
                phoenix_handle=phoenix_handle,
                titanic_handle=titanic_handle,
                history_available=history_available,
                pre_update_performed=pre_update_performed,
                pre_update_fields=prepared.pre_update_fields,
                pre_update_id=pre_update_id,
                error=str(exc),
                status_code=status_code,
                conflict=True,
            )
        if _is_ambiguous_merge_error(exc):
            merge_transaction_id = await _find_transaction_id(
                ctx,
                object_type,
                titanic_handle,
                after_id=baseline_id,
                deleted=True,
            )
            if merge_transaction_id is not None:
                recovered_from_history = True
                merge_payload = {"recovered_from_history": True}
            else:
                return _ambiguous_merge_failure_result(
                    base_result,
                    object_type=object_type,
                    phoenix_handle=phoenix_handle,
                    titanic_handle=titanic_handle,
                    history_available=history_available,
                    pre_update_performed=pre_update_performed,
                    pre_update_fields=prepared.pre_update_fields,
                    pre_update_id=pre_update_id,
                    error=str(exc),
                    status_code=status_code,
                )
        else:
            return _merge_failed_result(
                base_result,
                object_type=object_type,
                phoenix_handle=phoenix_handle,
                titanic_handle=titanic_handle,
                history_available=history_available,
                pre_update_performed=pre_update_performed,
                pre_update_fields=prepared.pre_update_fields,
                pre_update_id=pre_update_id,
                error=str(exc),
                status_code=status_code,
                conflict=False,
            )
    except Exception as exc:
        if _is_ambiguous_merge_error(exc):
            merge_transaction_id = await _find_transaction_id(
                ctx,
                object_type,
                titanic_handle,
                after_id=baseline_id,
                deleted=True,
            )
            if merge_transaction_id is not None:
                recovered_from_history = True
                merge_payload = {"recovered_from_history": True}
            else:
                return _ambiguous_merge_failure_result(
                    base_result,
                    object_type=object_type,
                    phoenix_handle=phoenix_handle,
                    titanic_handle=titanic_handle,
                    history_available=history_available,
                    pre_update_performed=pre_update_performed,
                    pre_update_fields=prepared.pre_update_fields,
                    pre_update_id=pre_update_id,
                    error=f"{type(exc).__name__}: {exc}",
                    status_code=None,
                )
        else:
            return _merge_failed_result(
                base_result,
                object_type=object_type,
                phoenix_handle=phoenix_handle,
                titanic_handle=titanic_handle,
                history_available=history_available,
                pre_update_performed=pre_update_performed,
                pre_update_fields=prepared.pre_update_fields,
                pre_update_id=pre_update_id,
                error=f"{type(exc).__name__}: {exc}",
                status_code=None,
                conflict=False,
            )

    if merge_transaction_id is None:
        merge_transaction_id = await _find_transaction_id(
            ctx,
            object_type,
            titanic_handle,
            after_id=baseline_id,
            deleted=True,
        )

    # Verify that the state Gramps actually merged is the state we checked.
    # An edit can land after our last GET but before the POST; it is then
    # part of the merge transaction's old phoenix state. Applying stale
    # post-merge corrections in that case would overwrite the edit.
    merge_old_phoenix: dict[str, Any] | None = None
    if merge_transaction_id is not None:
        merge_old_phoenix = await _transaction_old_object(
            ctx, merge_transaction_id, object_type, phoenix_handle
        )
    merge_state_mismatch = False
    if merge_old_phoenix is not None:
        old_change = _change_token(merge_old_phoenix)
        expected_change = _change_token(expected_merge_phoenix)
        merge_state_mismatch = not _values_equal(
            _record_state(merge_old_phoenix),
            _record_state(expected_merge_phoenix),
        )
        if (
            not merge_state_mismatch
            and old_change is not None
            and expected_change is not None
        ):
            merge_state_mismatch = old_change != expected_change

    # Post-merge verification: Gramps applies its own semantics (privacy OR,
    # confidence priority, list union), so restore explicit caller choices.
    current_phoenix, current_phoenix_etag = await _fetch_record(
        ctx, object_type, phoenix_handle
    )
    # A phoenix update after the merge transaction is a concurrent edit, not
    # something this merge should overwrite with its stale desired values.
    concurrent_phoenix_update_id: int | None = None
    if merge_transaction_id is not None:
        concurrent_phoenix_update_id = await _find_transaction_id(
            ctx,
            object_type,
            phoenix_handle,
            after_id=merge_transaction_id,
            deleted=False,
        )
    corrections: dict[str, Any] = {}
    for field in prepared.enforced_fields:
        if not _field_values_equal(
            _spec(object_type),
            field,
            current_phoenix.get(field),
            prepared.desired.get(field),
        ):
            corrections[field] = deepcopy(prepared.desired.get(field))
    post_update_id: int | None = None
    post_update_performed = False
    post_update_changes: list[dict[str, Any]] = []
    post_update_error: str | None = None
    post_update_skipped_reason: str | None = None
    if corrections and (
        concurrent_phoenix_update_id is not None or merge_state_mismatch
    ):
        post_update_skipped_reason = "concurrent_phoenix_change"
    elif corrections:
        post_update_performed = True
        post_update_changes = _diff(
            {field: current_phoenix.get(field) for field in corrections},
            corrections,
        )
        corrected = _full_object(object_type, current_phoenix, corrections)
        try:
            normalized = _normalize(corrected, object_type, phoenix_handle)  # type: ignore[arg-type]
            post_payload = await client(ctx).put_json(
                _object_path(object_type, phoenix_handle),
                json=normalized,
                extra_headers=(
                    {"If-Match": current_phoenix_etag}
                    if current_phoenix_etag
                    else None
                ),
            )
            post_update_id = await _find_transaction_id(
                ctx,
                object_type,
                phoenix_handle,
                after_id=merge_transaction_id or baseline_id,
                deleted=False,
            )
            current_phoenix = _changed_new_object(post_payload) or normalized
        except Exception as exc:
            post_update_error = f"{type(exc).__name__}: {exc}"

    parent_warnings: list[str] = []
    if object_type == "family":
        for field in ("father_handle", "mother_handle"):
            expected = prepared.plan.get(f"phoenix_{field}")
            actual = current_phoenix.get(field)
            if expected is not None and actual != expected:
                parent_warnings.append(
                    f"Gramps set {field} to {actual!r} instead of the planned "
                    f"{expected!r}; family parent links were not rewritten."
                )

    undo_plan = build_undo_plan(
        object_type=object_type,
        phoenix_handle=phoenix_handle,
        titanic_handle=titanic_handle,
        history_available=history_available,
        merge_transaction_id=merge_transaction_id,
        pre_merge_transaction_id=pre_update_id,
        post_merge_transaction_id=post_update_id,
        pre_merge_performed=pre_update_performed,
        post_merge_performed=post_update_performed,
    )
    result: dict[str, Any] = {
        "operation": "merged",
        "dry_run": False,
        **base_result,
        "titanic_deleted": True,
        "pre_merge_update": {
            "performed": pre_update_performed,
            "fields": prepared.pre_update_fields,
            "transaction_id": pre_update_id,
        },
        "merge": {
            "performed": True,
            "transaction_id": merge_transaction_id,
            "result": merge_payload,
        },
        "post_merge_update": {
            "performed": post_update_performed,
            "fields": list(corrections),
            "transaction_id": post_update_id,
            "changes": post_update_changes,
            "skipped_reason": post_update_skipped_reason,
        },
        "phoenix": current_phoenix,
        "undo_plan": undo_plan,
        "warnings": [*prepared.warnings, *parent_warnings],
    }
    if pre_update_new is not None:
        result["pre_merge_update"]["object"] = _record_summary(
            object_type, pre_update_new
        )
    if post_update_error is not None:
        result["post_merge_update"]["error"] = post_update_error
        result["warnings"].append(
            "The post-merge correction could not be written; inspect the "
            "surviving record and undo plan."
        )
    if post_update_skipped_reason is not None:
        result["warnings"].append(
            "A concurrent phoenix edit was detected; post-merge corrections "
            "were skipped to avoid overwriting it."
        )
    if merge_state_mismatch:
        result["concurrent_edit_consumed_by_merge"] = True
        result["warnings"].append(
            "The merge transaction's pre-merge phoenix state differs from "
            "the verified state, so an edit landed before the merge POST. "
            "The merge consumed that edit; no corrective overwrite was "
            "attempted."
        )
    if recovered_from_history:
        result["recovered_from_history"] = True
        result["warnings"].append(
            "The merge response was lost, but the merge transaction was "
            "found in history; post-merge verification continued."
        )
    return result


async def execute_merge_plan(
    ctx: Context,
    plan: dict[str, Any],
    *,
    expected_phoenix_etag: str | None = None,
    expected_titanic_etag: str | None = None,
    force: bool = False,
    dry_run: bool = False,
    acknowledge_conflicts: bool = False,
    on_before_merge: Callable[[], Awaitable[None]] | None = None,
) -> dict[str, Any]:
    """Execute a merge plan with unified write-journal integration."""

    validate_plan_envelope(plan)
    recorder = current_recorder()
    if recorder is None or not recorder.record_operations or dry_run:
        envelope_recorder = (
            recorder
            if recorder is not None
            and not recorder.record_operations
            and not dry_run
            else None
        )
        if envelope_recorder is None:
            return await _execute_merge_plan_impl(
                ctx,
                plan,
                expected_phoenix_etag=expected_phoenix_etag,
                expected_titanic_etag=expected_titanic_etag,
                force=force,
                dry_run=dry_run,
                acknowledge_conflicts=acknowledge_conflicts,
                on_before_merge=on_before_merge,
            )

        async def mark_envelope_pre_update() -> None:
            await envelope_recorder.mark_post_started(0)

        async def mark_envelope_merge_post() -> None:
            await envelope_recorder.mark_post_started(0)
            if on_before_merge is not None:
                await on_before_merge()

        return await _execute_merge_plan_impl(
            ctx,
            plan,
            expected_phoenix_etag=expected_phoenix_etag,
            expected_titanic_etag=expected_titanic_etag,
            force=force,
            dry_run=dry_run,
            acknowledge_conflicts=acknowledge_conflicts,
            on_before_merge=mark_envelope_merge_post,
            _on_before_pre_update=mark_envelope_pre_update,
        )

    object_type = cast(str, plan["object_type"])
    phoenix_handle = cast(str, plan["phoenix_handle"])
    titanic_handle = cast(str, plan["titanic_handle"])
    phoenix, phoenix_etag = await _fetch_record(
        ctx, object_type, phoenix_handle
    )
    titanic, titanic_etag = await _fetch_record(
        ctx, object_type, titanic_handle
    )
    operation = recorder.begin_operation(
        op="merge",
        object_type=object_type,
        handle=phoenix_handle,
        request={
            "plan": plan,
            "phoenix_handle": phoenix_handle,
            "titanic_handle": titanic_handle,
        },
        before=phoenix,
        before_etag=phoenix_etag,
        before_fingerprint=record_fingerprint(phoenix),
        undo_kind="merge_plan",
    )
    snapshot = recorder.store.write_snapshot(
        recorder.batch_id,
        5000 + operation.order,
        "before",
        titanic,
        etag=titanic_etag,
        fingerprint=record_fingerprint(titanic),
        object_type=object_type,
        handle=titanic_handle,
    )
    recorder.add_affected(
        AffectedRecord(
            object_type=object_type,
            handle=titanic_handle,
            role="merge_titanic",
            existed_before=True,
            before_ref=snapshot["ref"],
            before_etag=titanic_etag,
            before_fingerprint=snapshot.get("fingerprint"),
        )
    )

    mutation_started = False

    async def mark_pre_update() -> None:
        nonlocal mutation_started
        await recorder.mark_post_started(
            operation.order, phase="pre_update"
        )
        mutation_started = True

    async def mark_merge_post() -> None:
        nonlocal mutation_started
        await recorder.mark_post_started(
            operation.order, phase="merge_post"
        )
        mutation_started = True
        if on_before_merge is not None:
            await on_before_merge()

    try:
        result = await _execute_merge_plan_impl(
            ctx,
            plan,
            expected_phoenix_etag=expected_phoenix_etag,
            expected_titanic_etag=expected_titanic_etag,
            force=force,
            dry_run=dry_run,
            acknowledge_conflicts=acknowledge_conflicts,
            on_before_merge=mark_merge_post,
            _on_before_pre_update=mark_pre_update,
        )
    except Exception as exc:
        recorder.fail_operation(
            operation.order, exc, ambiguous=mutation_started
        )
        raise

    pre_update = result.get("pre_merge_update")
    merge_info = result.get("merge")
    post_update = result.get("post_merge_update")
    pre_update = pre_update if isinstance(pre_update, dict) else {}
    merge_info = merge_info if isinstance(merge_info, dict) else {}
    post_update = post_update if isinstance(post_update, dict) else {}
    if pre_update.get("performed"):
        recorder.mark_phase(
            operation.order,
            "pre_update_committed",
            transaction_id=pre_update.get("transaction_id"),
            fields=pre_update.get("fields"),
        )
    undo_plan = result.get("undo_plan")
    if isinstance(undo_plan, dict):
        recorder.set_reference("merge_undo_plan", undo_plan)
        recorder.set_reference(
            "merge_undo_plan_complete", bool(undo_plan.get("complete"))
        )
    recorder.set_reference("merge_plan", plan)
    transaction_ids = [
        value
        for value in (
            pre_update.get("transaction_id"),
            merge_info.get("transaction_id"),
            post_update.get("transaction_id"),
        )
        if isinstance(value, int)
    ]
    mutated = bool(
        pre_update.get("performed")
        or merge_info.get("performed")
        or post_update.get("performed")
    )
    operation_name = str(result.get("operation") or "")
    if operation_name == "merged":
        after = result.get("phoenix")
        recorder.finish_operation(
            operation.order,
            after=after if isinstance(after, dict) else None,
            after_fingerprint=(
                record_fingerprint(after)
                if isinstance(after, dict)
                else None
            ),
            transaction_ids=transaction_ids,
            result=result,
        )
    elif mutated:
        after = result.get("phoenix")
        recorder.finish_operation(
            operation.order,
            after=after if isinstance(after, dict) else None,
            after_fingerprint=(
                record_fingerprint(after)
                if isinstance(after, dict)
                else None
            ),
            transaction_ids=transaction_ids,
            result=result,
        )
    else:
        ambiguous = bool(
            result.get("ambiguous")
            or result.get("needs_reconciliation")
            or operation_name == "merge_failed"
            and result.get("status_code") is None
        )
        recorder.fail_operation(
            operation.order,
            result.get("error") or operation_name or "merge failed",
            ambiguous=ambiguous,
        )
    return result


# ---------------------------------------------------------------------------
# Read tools


async def gramps_preview_merge(
    ctx: Context,
    object_type: MergeObjectType,
    phoenix_handle: Handle,
    titanic_handle: Handle,
) -> dict[str, Any]:
    """Preview a field-level merge without writing to the tree."""

    prepared = await build_merge_plan(
        ctx, object_type, phoenix_handle, titanic_handle
    )
    return {
        "object_type": object_type,
        "phoenix": _record_summary(object_type, prepared.phoenix),
        "titanic": _record_summary(object_type, prepared.titanic),
        "fields": prepared.fields,
        "conflicts": prepared.conflicts,
        "unresolved_conflicts": prepared.unresolved_conflicts,
        "suggested_plan": prepared.plan,
        "warnings": prepared.warnings,
        "merge_behavior": _merge_behavior(
            _spec(object_type), prepared.plan
        ),
    }


async def gramps_plan_merge(
    ctx: Context,
    object_type: MergeObjectType,
    phoenix_handle: Handle,
    titanic_handle: Handle,
    choices: Annotated[
        dict[str, Literal["phoenix", "titanic", "union"]] | None,
        Field(description="Field-level choices; union is valid only for lists."),
    ] = None,
    values: Annotated[
        dict[str, Any] | None,
        Field(description="Explicit field values; overrides choices."),
    ] = None,
    family_merger: bool = True,
    phoenix_father_handle: Handle | None = None,
    phoenix_mother_handle: Handle | None = None,
    preserve_non_surviving_names: bool = True,
) -> dict[str, Any]:
    """Build a complete merge plan with explicit choices and custom values."""

    prepared = await build_merge_plan(
        ctx,
        object_type,
        phoenix_handle,
        titanic_handle,
        choices=choices,
        values=values,
        family_merger=family_merger,
        phoenix_father_handle=phoenix_father_handle,
        phoenix_mother_handle=phoenix_mother_handle,
        preserve_non_surviving_names=preserve_non_surviving_names,
    )
    return {
        "object_type": object_type,
        "phoenix": _record_summary(object_type, prepared.phoenix),
        "titanic": _record_summary(object_type, prepared.titanic),
        "plan": prepared.plan,
        "fields": prepared.fields,
        "changes": prepared.changes,
        "result_preview": prepared.result_preview,
        "warnings": prepared.warnings,
        "conflicts": prepared.conflicts,
        "unresolved_conflicts": prepared.unresolved_conflicts,
        "acknowledgement_required": bool(prepared.unresolved_conflicts),
        "pre_update_fields": prepared.pre_update_fields,
        "enforced_fields": prepared.enforced_fields,
    }


async def gramps_get_merge_undo_plan(
    ctx: Context,
    object_type: MergeObjectType,
    phoenix_handle: Handle,
    titanic_handle: Handle,
    merge_transaction_id: Annotated[int | None, Field(ge=1)] = None,
    pre_merge_transaction_id: Annotated[int | None, Field(ge=1)] = None,
    post_merge_transaction_id: Annotated[int | None, Field(ge=1)] = None,
) -> dict[str, Any]:
    """Reconstruct an ordered undo plan from transaction history."""

    if phoenix_handle == titanic_handle:
        raise ToolError("Phoenix and titanic handles must be different")
    _validate_handle(phoenix_handle, "phoenix_handle")
    _validate_handle(titanic_handle, "titanic_handle")
    history_available = True
    merge_id = merge_transaction_id
    pre_candidate: dict[str, Any] | None = None
    if merge_id is None:
        try:
            merge_id = await _find_transaction_id(
                ctx,
                object_type,
                titanic_handle,
                after_id=None,
                deleted=True,
                strict=True,
            )
        except Exception:
            history_available = False
    if merge_id is None and history_available:
        raise ToolError(
            f"No transaction deleting {object_type} {titanic_handle} was "
            "found in the readable history."
        )
    if merge_id is not None and pre_merge_transaction_id is None:
        candidate_id = await _find_transaction_id(
            ctx,
            object_type,
            phoenix_handle,
            after_id=None,
            deleted=False,
            before_id=merge_id,
        )
        if candidate_id is not None and candidate_id != merge_id:
            pre_candidate = {
                "transaction_id": candidate_id,
                "role": "pre_merge_update",
                "reason": (
                    "A phoenix update was found near the merge. It is not "
                    "included automatically because it may be an unrelated "
                    "edit; pass pre_merge_transaction_id to include it."
                ),
            }
    post_candidate: dict[str, Any] | None = None
    if merge_id is not None and post_merge_transaction_id is None:
        post_candidate_id = await _find_transaction_id(
            ctx,
            object_type,
            phoenix_handle,
            after_id=merge_id,
            deleted=False,
        )
        if post_candidate_id is not None:
            post_candidate = {
                "transaction_id": post_candidate_id,
                "role": "post_merge_update",
                "reason": (
                    "A phoenix update was found after the merge. It is not "
                    "included automatically because it may be an unrelated "
                    "edit; pass post_merge_transaction_id to include it."
                ),
            }
    if merge_id is None:
        history_available = False

    check_ids = [
        value
        for value in (
            post_merge_transaction_id,
            merge_id,
            pre_merge_transaction_id,
        )
        if value is not None
    ]
    check_results: dict[int, Any] = {}
    for transaction_id in check_ids:
        check_results[transaction_id] = await _check_undo(ctx, transaction_id)

    return build_undo_plan(
        object_type=object_type,
        phoenix_handle=phoenix_handle,
        titanic_handle=titanic_handle,
        history_available=history_available,
        merge_transaction_id=merge_id,
        pre_merge_transaction_id=pre_merge_transaction_id,
        post_merge_transaction_id=post_merge_transaction_id,
        pre_merge_performed=pre_candidate is not None,
        post_merge_performed=post_candidate is not None,
        pre_merge_candidate=pre_candidate,
        post_merge_candidate=post_candidate,
        check_results=check_results,
    )


# ---------------------------------------------------------------------------
# Direct write tool


async def gramps_merge_records(
    ctx: Context,
    object_type: MergeObjectType,
    phoenix_handle: Handle,
    titanic_handle: Handle,
    plan: Annotated[
        dict[str, Any] | None,
        Field(description="Plan object returned by gramps_plan_merge."),
    ] = None,
    choices: Annotated[
        dict[str, Literal["phoenix", "titanic", "union"]] | None,
        Field(description="Used only when plan is omitted."),
    ] = None,
    values: Annotated[
        dict[str, Any] | None,
        Field(description="Explicit field values; overrides choices."),
    ] = None,
    family_merger: bool = True,
    phoenix_father_handle: Handle | None = None,
    phoenix_mother_handle: Handle | None = None,
    preserve_non_surviving_names: bool = True,
    acknowledge_conflicts: bool = False,
    dry_run: bool = True,
    confirm: bool = False,
    interactive_confirm: bool = False,
    idempotency_key: Annotated[
        str | None,
        Field(
            max_length=128,
            description="Replay-safe key scoped to this tool.",
        ),
    ] = None,
    auto_backup: Annotated[
        bool | None,
        Field(
            description="Override GRAMPS_MCP_WRITE_AUTO_BACKUP for this call."
        ),
    ] = None,
) -> dict[str, Any]:
    """Merge two records with a field-level plan, dry-run, and safety gates.

    ``dry_run=true`` is the default and never writes.  Executing requires
    ``dry_run=false`` and ``confirm=true``.  Unresolved field conflicts
    require explicit choices or ``acknowledge_conflicts=true``.
    """

    if phoenix_handle == titanic_handle:
        raise ToolError("Phoenix and titanic handles must be different")
    if plan is not None and (choices or values):
        raise ToolError("plan is mutually exclusive with choices and values")
    if plan is not None:
        if (
            family_merger is not True
            or phoenix_father_handle is not None
            or phoenix_mother_handle is not None
            or preserve_non_surviving_names is not True
        ):
            raise ToolError(
                "Plan-level options must be stored in the plan, not supplied "
                "alongside it"
            )
        validate_plan_envelope(plan)
        if plan.get("object_type") != object_type:
            raise ToolError("plan.object_type does not match object_type")
        if plan.get("phoenix_handle") != phoenix_handle:
            raise ToolError("plan.phoenix_handle does not match phoenix_handle")
        if plan.get("titanic_handle") != titanic_handle:
            raise ToolError("plan.titanic_handle does not match titanic_handle")
        active_plan = plan
    else:
        if not dry_run and not confirm:
            raise ToolError(
                "Executing a merge requires dry_run=false and confirm=true."
            )
        prepared = await build_merge_plan(
            ctx,
            object_type,
            phoenix_handle,
            titanic_handle,
            choices=choices,
            values=values,
            family_merger=family_merger,
            phoenix_father_handle=phoenix_father_handle,
            phoenix_mother_handle=phoenix_mother_handle,
            preserve_non_surviving_names=preserve_non_surviving_names,
        )
        active_plan = prepared.plan
    if not dry_run and not confirm:
        raise ToolError(
            "Executing a merge requires dry_run=false and confirm=true."
        )
    return await execute_merge_plan(
        ctx,
        active_plan,
        dry_run=dry_run,
        acknowledge_conflicts=acknowledge_conflicts,
    )


MERGE_READ_TOOLS = [
    gramps_preview_merge,
    gramps_plan_merge,
    gramps_get_merge_undo_plan,
]
MERGE_WRITE_TOOLS = [gramps_merge_records]
MERGE_WRITE_TOOL_NAMES = {func.__name__ for func in MERGE_WRITE_TOOLS}

MERGE_READ_TITLES = {
    "gramps_preview_merge": "Preview a merge",
    "gramps_plan_merge": "Plan a field-level merge",
    "gramps_get_merge_undo_plan": "Build a merge undo plan",
}
MERGE_WRITE_TITLES = {
    "gramps_merge_records": "Merge records with a plan",
}


def register_merge_write_tools(
    mcp: MCPServer,
    *,
    toolsets: frozenset[str] = frozenset({"all"}),
    admin_enabled: bool = False,
    extra_write_names: frozenset[str] = frozenset(),
) -> None:
    for func in MERGE_WRITE_TOOLS:
        name = func.__name__
        if not tool_enabled(
            name,
            toolsets=toolsets,
            writes_enabled=True,
            admin_enabled=admin_enabled,
            extra_write_names=set(extra_write_names),
        ):
            continue
        journaled = journal_tool(
            origin="merge", destructive=True, requires_confirm=True
        )(func)
        mcp.tool(
            name=name,
            title=MERGE_WRITE_TITLES[name],
            description=compose_description(name, func.__doc__),
            annotations=DESTRUCTIVE_WRITE,
        )(audit_tool(tool_errors(journaled)))


__all__ = [
    "DEFAULT_THRESHOLDS",
    "MERGE_READ_TOOLS",
    "MERGE_READ_TITLES",
    "MERGE_WRITE_TOOLS",
    "MERGE_WRITE_TOOL_NAMES",
    "MERGE_WRITE_TITLES",
    "SPECS",
    "WORKBENCH_PLAN_KEY",
    "MergeSpec",
    "PreparedMerge",
    "build_merge_plan",
    "build_undo_plan",
    "execute_merge_plan",
    "gramps_get_merge_undo_plan",
    "gramps_merge_records",
    "gramps_plan_merge",
    "gramps_preview_merge",
    "plan_from_records",
    "prepare_from_plan",
    "record_fingerprint",
    "register_merge_write_tools",
    "validate_plan_envelope",
]
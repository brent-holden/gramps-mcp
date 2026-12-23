"""Comparison, conflict, and apply-plan logic for tree synchronization.

The engine compares canonical snapshots, produces reviewable changes and
conflicts, and turns a selected set of changes into an ordered apply plan.
It reuses the merge workbench's field inventory and semantic equality rules
so diff behavior matches the existing merge UI.
"""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal, cast

from pydantic import BaseModel, ConfigDict, Field

from . import privacy
from .evidence import _dates_compatible
from .privacy import _clean_nested
from .merge import (
    _EMPTY as _STATE_EMPTY,
    SPECS,
    MergeSpec,
    _canonical,
    _is_empty,
    _list_identity,
    _strip_state_defaults,
    _union_values,
    _values_equal,
    plan_from_records,
)
from .review_store import new_client_handle
from .tree_model import (
    DIRECT_REF_FIELDS,
    HANDLE_LIST_FIELDS,
    OBJECT_LIST_FIELDS,
    CanonicalRecord,
    TreeSnapshot,
    build_gramps_payload,
    reference_entries,
    type_string,
)

CREATE_ORDER = (
    "repository",
    "source",
    "note",
    "media",
    "place",
    "citation",
    "event",
    "person",
    "family",
)
DELETE_ORDER = tuple(reversed(CREATE_ORDER))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def new_diff_id() -> str:
    return f"diff_{secrets.token_hex(8)}"


def new_change_id() -> str:
    return f"chg_{secrets.token_hex(8)}"


def new_conflict_id() -> str:
    return f"cfl_{secrets.token_hex(8)}"


class FieldChange(BaseModel):
    model_config = ConfigDict(extra="ignore")

    path: str
    kind: Literal["add", "remove", "change", "same", "conflict"]
    current: Any = None
    incoming: Any = None
    base: Any = None
    # Object-reference metadata keyed by target key.  Keeping this separate
    # from the target list lets role/call-number changes survive reordering
    # and union without attaching metadata to the wrong target.
    current_meta: dict[str, Any] = Field(default_factory=dict)
    incoming_meta: dict[str, Any] = Field(default_factory=dict)
    resolved_meta: dict[str, Any] = Field(default_factory=dict)
    resolution: Literal[
        "current", "incoming", "custom", "union", "skip", None
    ] = None
    resolved_value: Any = None
    conflict_id: str | None = None


class Change(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str = Field(default_factory=new_change_id)
    action: Literal["add", "update", "delete", "merge", "noop"]
    object_type: str
    status: str = "pending"
    incoming_key: str | None = None
    current_key: str | None = None
    source_handle: str | None = None
    handle: str | None = None
    gramps_id: str | None = None
    planned_handle: str | None = None
    match: dict[str, Any] = Field(default_factory=dict)
    fields: list[FieldChange] = Field(default_factory=list)
    payload: dict[str, Any] = Field(default_factory=dict)
    expected_etag: str | None = None
    base_fingerprint: str | None = None
    proposal_id: str | None = None
    merge_plan: dict[str, Any] | None = None
    reason: str = ""
    impact: dict[str, Any] = Field(default_factory=dict)
    selected: bool = False
    dependencies: list[str] = Field(default_factory=list)
    resolution: dict[str, Any] = Field(default_factory=dict)


class Conflict(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str = Field(default_factory=new_conflict_id)
    change_id: str
    kind: Literal[
        "field",
        "identity",
        "duplicate_identity",
        "delete_modify",
        "privacy",
        "reference",
        "unsupported",
    ]
    path: str | None = None
    message: str
    candidates: list[Any] = Field(default_factory=list)
    status: Literal["open", "resolved", "skipped"] = "open"
    resolution: dict[str, Any] | None = None


@dataclass(slots=True)
class DiffOptions:
    source_mode: Literal["patch", "full"] = "patch"
    detect_deletions: bool | None = None
    deletion_types: tuple[str, ...] | None = None
    protect_private: bool = True
    protect_living: bool = True
    allow_privacy_downgrade: bool = False
    apply_removals: bool = False
    replace_lists: bool = False
    preserve_ids: bool = False
    deletion_min_match_ratio: float = 0.8
    match_options: Any = field(default_factory=dict)
    privacy: dict[str, Any] = field(
        default_factory=lambda: {
            "include_private": False,
            "living": "full_name_only",
        }
    )
    auto_select: str = "safe"

    def to_dict(self) -> dict[str, Any]:
        match_options = self.match_options
        if hasattr(match_options, "__dataclass_fields__"):
            match_options = {
                name: getattr(match_options, name)
                for name in match_options.__dataclass_fields__
            }
        return {
            "source_mode": self.source_mode,
            "detect_deletions": self.detect_deletions,
            "deletion_types": list(self.deletion_types)
            if self.deletion_types is not None
            else None,
            "protect_private": self.protect_private,
            "protect_living": self.protect_living,
            "allow_privacy_downgrade": self.allow_privacy_downgrade,
            "apply_removals": self.apply_removals,
            "replace_lists": self.replace_lists,
            "preserve_ids": self.preserve_ids,
            "deletion_min_match_ratio": self.deletion_min_match_ratio,
            "match_options": match_options,
            "privacy": (
                self.privacy.model_dump()
                if isinstance(self.privacy, privacy.PrivacyPolicy)
                else dict(self.privacy)
            ),
            "auto_select": self.auto_select,
        }

    @classmethod
    def from_value(cls, value: "DiffOptions | dict[str, Any] | None") -> "DiffOptions":
        if value is None:
            return cls()
        if isinstance(value, cls):
            return value
        allowed = cls.__dataclass_fields__
        data = dict(cast(dict[str, Any], value))
        return cls(**{key: data[key] for key in data if key in allowed})


class DiffResult(BaseModel):
    model_config = ConfigDict(extra="ignore", arbitrary_types_allowed=True)

    changes: list[Change] = Field(default_factory=list)
    conflicts: list[Conflict] = Field(default_factory=list)
    stats: dict[str, Any] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)
    match: dict[str, Any] = Field(default_factory=dict)


class PlannedOperation(BaseModel):
    model_config = ConfigDict(extra="ignore")

    order: int
    op: Literal["create", "update", "delete", "merge"]
    object_type: str
    handle: str | None = None
    planned_handle: str | None = None
    change_ids: list[str] = Field(default_factory=list)
    expected_etag: str | None = None
    base_fingerprint: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
    before: dict[str, Any] | None = None
    after: dict[str, Any] | None = None
    transaction_id: int | None = None
    status: str = "pending"
    error: str | None = None
    post_started: bool = False


class ApplyPlan(BaseModel):
    model_config = ConfigDict(extra="ignore")

    session_id: str
    revision: int
    plan_hash: str
    operations: list[PlannedOperation] = Field(default_factory=list)
    missing_dependencies: list[dict[str, Any]] = Field(default_factory=list)
    conflicts: list[str] = Field(default_factory=list)
    incompatible: list[dict[str, Any]] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    stats: dict[str, Any] = Field(default_factory=dict)


class ApplyState(BaseModel):
    model_config = ConfigDict(extra="ignore")

    attempt_id: str = ""
    started_at: str = ""
    started_by: str = ""
    lease_expires_at: str | None = None
    plan_hash: str = ""
    base_transaction_id: int | None = None
    status: str = "applying"
    error: str | None = None
    post_started: bool = False
    operations: list[PlannedOperation] = Field(default_factory=list)
    transaction_ids: list[int] = Field(default_factory=list)
    undo_plan: dict[str, Any] | None = None
    # One undo plan per merge operation, in execution order.  A single
    # ``undo_plan`` slot loses earlier merges when several are applied.
    undo_plans: list[dict[str, Any]] = Field(default_factory=list)
    result: dict[str, Any] | None = None


class UndoState(BaseModel):
    model_config = ConfigDict(extra="ignore")

    attempt_id: str = ""
    started_at: str = ""
    started_by: str = ""
    status: str = "undoing"
    mode: str = "transaction"
    steps: list[dict[str, Any]] = Field(default_factory=list)
    transaction_ids: list[int] = Field(default_factory=list)
    error: str | None = None
    result: dict[str, Any] | None = None


class DiffSession(BaseModel):
    model_config = ConfigDict(extra="ignore", arbitrary_types_allowed=True)

    schema_version: int = 1
    id: str = Field(default_factory=new_diff_id)
    status: str = "open"
    created_at: str = Field(default_factory=_now)
    updated_at: str = Field(default_factory=_now)
    created_by: str = "local"
    source: dict[str, Any] = Field(default_factory=dict)
    base: dict[str, Any] = Field(default_factory=dict)
    options: dict[str, Any] = Field(default_factory=dict)
    stats: dict[str, Any] = Field(default_factory=dict)
    revision: int = 1
    plan_hash: str | None = None
    warnings: list[str] = Field(default_factory=list)
    apply: ApplyState | None = None
    undo: UndoState | None = None
    manifest: dict[str, str] = Field(default_factory=dict)
    match: dict[str, Any] = Field(default_factory=dict)
    # Raw-read baselines captured in the same GET as the ETag.  These are
    # intentionally separate from canonical-record fingerprints: comparing a
    # canonical fingerprint to a raw Gramps object always reports a change.
    etags: dict[str, str] = Field(default_factory=dict)
    base_fingerprints: dict[str, str] = Field(default_factory=dict)
    content_hash: str = ""

    # Transient working set; persisted separately by DiffStore.
    changes: list[Change] = Field(default_factory=list, exclude=True)
    conflicts: list[Conflict] = Field(default_factory=list, exclude=True)
    incoming_snapshot: TreeSnapshot | None = Field(default=None, exclude=True)
    current_snapshot: TreeSnapshot | None = Field(default=None, exclude=True)
    source_snapshot: TreeSnapshot | None = Field(default=None, exclude=True)

    def hash_payload(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "id": self.id,
            "status": self.status,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "created_by": self.created_by,
            "source": self.source,
            "base": self.base,
            "options": self.options,
            "stats": self.stats,
            "revision": self.revision,
            "plan_hash": self.plan_hash,
            "warnings": self.warnings,
            "apply": self.apply.model_dump(mode="json") if self.apply else None,
            "undo": self.undo.model_dump(mode="json") if self.undo else None,
            "manifest": self.manifest,
            "match": self.match,
            "etags": self.etags,
            "base_fingerprints": self.base_fingerprints,
        }

    def compute_hash(self) -> str:
        canonical = _canonical(self.hash_payload())
        return f"sha256v2:{hashlib.sha256(canonical.encode()).hexdigest()}"

    def integrity_ok(self) -> bool:
        return bool(self.content_hash) and self.content_hash == self.compute_hash()


# ---------------------------------------------------------------------------
# Field comparison


def _normalize_for_state(value: Any) -> Any:
    """Drop representation defaults that ``_strip_state_defaults`` keeps.

    Gramps marks the first surname ``primary: true`` and reads may include
    an empty ``origintype``; GEDCOM-derived names omit both. Empty lists
    (for example ``StyledText.tags``) are dropped so both sides reduce the
    same way.
    """

    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for key, item in value.items():
            if key == "primary" and item is True:
                continue
            if isinstance(item, list) and not item:
                continue
            cleaned[key] = _normalize_for_state(item)
        return cleaned
    if isinstance(value, list):
        return [_normalize_for_state(item) for item in value]
    return value


def _state_form(value: Any) -> Any:
    stripped = _strip_state_defaults(_normalize_for_state(value))
    return None if stripped is _STATE_EMPTY else stripped


def _diff_equal(left: Any, right: Any) -> bool:
    """Semantic equality that ignores Gramps read-side defaults.

    ``_values_equal`` treats ``{"date": <empty Date>, "value": "X"}`` and
    ``{"value": "X"}`` as different. Comparisons between a GEDCOM-derived
    record and a Gramps read must not churn on those representation-only
    differences.
    """

    if _values_equal(left, right):
        return True
    return _canonical(_state_form(left)) == _canonical(_state_form(right))


def _date_precision(value: Any) -> int:
    if not isinstance(value, dict):
        return 0
    dateval = value.get("dateval")
    if not isinstance(dateval, list):
        return 0
    return sum(1 for item in dateval[:3] if isinstance(item, int) and item)


def _field_is_empty(object_type: str, field_name: str, value: Any) -> bool:
    if field_name in {"primary_name", "name"} and isinstance(value, dict):
        if str(value.get("first_name") or "").strip():
            return False
        if str(value.get("value") or "").strip():
            return False
        for item in value.get("surname_list") or []:
            if isinstance(item, dict) and str(item.get("surname") or "").strip():
                return False
        return True
    return _is_empty(value, object_type, field_name)


def _empty_for(field_name: str, current: Any) -> Any:
    if isinstance(current, list):
        return []
    if isinstance(current, dict):
        return {}
    if isinstance(current, bool):
        return False
    if isinstance(current, (int, float)):
        return 0
    return ""


def _attribute_union(
    current: list[Any], incoming: list[Any]
) -> list[Any]:
    result: list[Any] = []
    seen: set[tuple[str, str]] = set()
    for item in [*current, *incoming]:
        if isinstance(item, dict):
            identity = (str(item.get("type") or ""), str(item.get("value") or ""))
        else:
            identity = ("", _canonical(item))
        if identity in seen:
            continue
        seen.add(identity)
        result.append(deepcopy_value(item))
    return result


def deepcopy_value(value: Any) -> Any:
    from copy import deepcopy

    return deepcopy(value)


def _union_field(field_name: str, current: list[Any], incoming: list[Any]) -> list[Any]:
    if field_name == "attribute_list":
        return _attribute_union(current, incoming)
    return _union_values(field_name, current, incoming)


def _date_key(value: Any) -> Any:
    """Comparable date identity, ignoring derived sortval/year/text fields."""

    if not isinstance(value, dict):
        return None
    dateval = value.get("dateval")
    return (
        int(value.get("calendar") or 0),
        int(value.get("modifier") or 0),
        int(value.get("quality") or 0),
        tuple(dateval) if isinstance(dateval, list) else None,
        value.get("text") if not isinstance(dateval, list) else None,
    )


def _compare_dates(
    current: Any, incoming: Any, *, apply_removals: bool
) -> tuple[str, Any, str | None]:
    if _diff_equal(current, incoming):
        return "same", current, None
    if (
        isinstance(current, dict)
        and isinstance(incoming, dict)
        and _date_key(current) == _date_key(incoming)
    ):
        return "same", current, None
    if _is_empty(current) and not _is_empty(incoming):
        return "add", incoming, None
    if _is_empty(incoming):
        if apply_removals:
            return "remove", _empty_for("date", current), None
        return "same", current, None
    compatible = _dates_compatible(
        current if isinstance(current, dict) else None,
        incoming if isinstance(incoming, dict) else None,
        0,
    )
    if compatible is True:
        if _date_precision(incoming) > _date_precision(current):
            return "change", incoming, None
        return "same", current, None
    if compatible is None:
        if _date_precision(incoming) > _date_precision(current):
            return "change", incoming, None
        return "same", current, None
    return "conflict", current, "Dates are incompatible"


def _compare_scalar(
    object_type: str,
    field_name: str,
    current: Any,
    incoming: Any,
    options: DiffOptions,
) -> tuple[str, Any, str | None]:
    if field_name == "private":
        if current is True and incoming is False:
            if options.allow_privacy_downgrade:
                return "change", False, None
            return "same", True, None
        if current is False and incoming is True:
            return "change", True, None
        return "same", current, None
    if field_name in {"date"} or (
        isinstance(current, dict) and current.get("_class") == "Date"
    ):
        return _compare_dates(
            current, incoming, apply_removals=options.apply_removals
        )
    if (
        object_type == "note"
        and field_name == "type"
        and type_string(incoming) == "General"
    ):
        # General is Gramps' default note type and GEDCOM has no note
        # types; it must not overwrite a more specific current type.
        incoming = None
    if _diff_equal(current, incoming):
        return "same", current, None
    if _field_is_empty(object_type, field_name, current) and not _field_is_empty(
        object_type, field_name, incoming
    ):
        return "add", incoming, None
    if _field_is_empty(object_type, field_name, incoming):
        if options.apply_removals:
            return "remove", _empty_for(field_name, current), None
        return "same", current, None
    if field_name in {"lat", "long"}:
        try:
            if float(str(current)) == float(str(incoming)):
                return "same", current, None
        except (TypeError, ValueError):
            pass
    return "conflict", current, f"{field_name} differs"


def _compare_list(
    field_name: str,
    current: Any,
    incoming: Any,
    spec: MergeSpec,
    options: DiffOptions,
) -> tuple[str, Any, str | None]:
    current_list = current if isinstance(current, list) else []
    incoming_list = incoming if isinstance(incoming, list) else []
    if _diff_equal(current_list, incoming_list):
        return "same", current_list, None
    current_ids = {_list_identity(field_name, item) for item in current_list}
    incoming_ids = {_list_identity(field_name, item) for item in incoming_list}
    additions = [
        item
        for item in incoming_list
        if _list_identity(field_name, item) not in current_ids
    ]
    removals = [
        item
        for item in current_list
        if _list_identity(field_name, item) not in incoming_ids
    ]
    union = _union_field(field_name, current_list, incoming_list)
    managed = field_name in spec.managed_fields or field_name in spec.union_only_lists
    if not additions and not removals:
        return "same", current_list, None
    if additions and not removals:
        return "add", union, None
    if managed:
        return ("add" if additions else "same"), union, None
    if not options.apply_removals:
        return ("add" if additions else "same"), union, None
    if options.replace_lists:
        resolved = incoming_list
    else:
        kept = [
            item
            for item in current_list
            if _list_identity(field_name, item) in incoming_ids
        ]
        resolved = _union_field(field_name, kept, additions)
    if not additions and removals:
        return "remove", resolved, None
    return "change", resolved, None


def _compare_parent(
    field_name: str,
    current: Any,
    incoming: Any,
    options: DiffOptions,
) -> tuple[str, Any, str | None]:
    return _compare_scalar("family", field_name, current, incoming, options)


def _ref_entries_map(
    record: CanonicalRecord, field_name: str
) -> dict[str, dict[str, Any]]:
    """Return object-reference metadata keyed by target key."""

    return {
        target: deepcopy_value(metadata)
        for target, metadata in reference_entries(record, field_name)
    }


def _metadata_meaningful(metadata: Any) -> bool:
    if not isinstance(metadata, dict):
        return False
    return any(
        key != "_class" and not _is_empty(value)
        for key, value in metadata.items()
    )


def _merge_ref_metadata(
    current: dict[str, Any],
    incoming: dict[str, Any],
    targets: list[str],
    *,
    prefer_incoming: bool = True,
) -> dict[str, Any]:
    """Merge reference metadata by target without index misattachment."""

    merged: dict[str, Any] = {}
    for target in targets:
        current_meta = current.get(target)
        incoming_meta = incoming.get(target)
        if current_meta is None and incoming_meta is None:
            merged[target] = {}
        elif current_meta is None:
            merged[target] = deepcopy_value(incoming_meta)
        elif incoming_meta is None:
            merged[target] = deepcopy_value(current_meta)
        elif prefer_incoming:
            chosen = (
                incoming_meta
                if _metadata_meaningful(incoming_meta)
                or not _metadata_meaningful(current_meta)
                else current_meta
            )
            merged[target] = deepcopy_value(chosen)
        else:
            chosen = (
                current_meta
                if _metadata_meaningful(current_meta)
                or not _metadata_meaningful(incoming_meta)
                else incoming_meta
            )
            merged[target] = deepcopy_value(chosen)
    return merged


def _lds_pairs(record: CanonicalRecord) -> list[dict[str, Any]]:
    """Return LDS ordinance entries paired with their place target.

    ``lds_ord_list`` and ``lds_place_list`` are parallel arrays.  Treating
    them as one unit keeps place references aligned when entries are added,
    removed, or reordered.
    """

    entries = record.data.get("lds_ord_list")
    if not isinstance(entries, list):
        entries = []
    places = record.refs.get("lds_place_list") or []
    pairs: list[dict[str, Any]] = []
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            continue
        pair = deepcopy_value(entry)
        entry_place = pair.get("place")
        if index < len(places):
            ref_place = places[index]
            pair["place"] = ref_place if isinstance(ref_place, str) else ""
        elif not isinstance(entry_place, str):
            pair["place"] = ""
        pairs.append(pair)
    for index in range(len(entries), len(places)):
        pairs.append({"_class": "LdsOrd", "place": places[index]})
    return pairs


def _lds_entry_identity(pair: dict[str, Any]) -> str:
    return _canonical(
        {key: value for key, value in pair.items() if key != "place"}
    )


def _compare_lds(
    current: list[dict[str, Any]],
    incoming: list[dict[str, Any]],
    options: DiffOptions,
) -> tuple[str, Any, str | None]:
    """Compare LDS ordinance/place pairs without breaking their alignment."""

    if _canonical(current) == _canonical(incoming):
        return "same", current, None
    if options.replace_lists and options.apply_removals:
        if not current:
            kind = "add"
        elif not incoming:
            kind = "remove"
        else:
            kind = "change"
        return kind, incoming, None
    if not incoming:
        if options.apply_removals:
            return "remove", [], None
        return "same", current, None
    if not current:
        return "add", incoming, None
    if len(current) == len(incoming):
        # A same-length difference is an update (for example a changed
        # place), not a remove-plus-add union that would duplicate entries.
        # Empty incoming entries must not erase populated current entries
        # unless removals were requested.
        resolved_pairs: list[dict[str, Any]] = []
        for current_pair, incoming_pair in zip(current, incoming):
            incoming_entry = {
                key: value
                for key, value in incoming_pair.items()
                if key != "place"
            }
            current_entry = {
                key: value
                for key, value in current_pair.items()
                if key != "place"
            }
            if (
                not options.apply_removals
                and not _metadata_meaningful(incoming_entry)
                and _metadata_meaningful(current_entry)
            ):
                merged_pair = deepcopy_value(current_pair)
                merged_pair["place"] = incoming_pair.get("place", "")
                resolved_pairs.append(merged_pair)
            else:
                resolved_pairs.append(deepcopy_value(incoming_pair))
        return "change", resolved_pairs, None

    # Different lengths: match entries by their non-place identity so a
    # changed place updates the existing ordinance instead of duplicating
    # it.  Unmatched current entries are retained unless removals are on.
    current_by_identity: dict[str, list[int]] = {}
    for index, pair in enumerate(current):
        current_by_identity.setdefault(_lds_entry_identity(pair), []).append(
            index
        )
    used: set[int] = set()
    updates: dict[int, dict[str, Any]] = {}
    additions: list[dict[str, Any]] = []
    for incoming_pair in incoming:
        identity = _lds_entry_identity(incoming_pair)
        match = next(
            (
                index
                for index in current_by_identity.get(identity, [])
                if index not in used
            ),
            None,
        )
        if match is None:
            additions.append(deepcopy_value(incoming_pair))
        else:
            used.add(match)
            updates[match] = deepcopy_value(incoming_pair)
    resolved = []
    changed = False
    for index, current_pair in enumerate(current):
        if index in updates:
            if current_pair != updates[index]:
                changed = True
            resolved.append(updates[index])
        elif options.apply_removals:
            changed = True
        else:
            resolved.append(deepcopy_value(current_pair))
    if additions:
        resolved.extend(additions)
        changed = True
    if not changed:
        return "same", current, None
    if additions and len(resolved) > len(current):
        kind = "add"
    elif options.apply_removals and len(resolved) < len(current):
        kind = "remove"
    else:
        kind = "change"
    return kind, resolved, None


def _change_payload_record(
    incoming: CanonicalRecord,
    current: CanonicalRecord | None,
    fields: list[FieldChange],
    options: DiffOptions,
) -> CanonicalRecord:
    base = current or incoming
    data = deepcopy_value(base.data)
    refs = deepcopy_value(base.refs)
    # Start with metadata keyed by target for every object-reference field,
    # then replace it for fields changed by this diff.  This prevents an
    # index-based fallback from attaching a role/call number to a different
    # target after a union or reorder.
    ref_meta: dict[str, dict[str, dict[str, Any]]] = {
        field_name: _ref_entries_map(base, field_name)
        for field_name in OBJECT_LIST_FIELDS
    }
    for item in fields:
        if item.kind == "same":
            continue
        if item.resolution in {"current", "skip"}:
            continue
        value = item.resolved_value
        if item.path == "file_group":
            if isinstance(value, dict):
                for group_field, group_value in value.items():
                    data[group_field] = deepcopy_value(group_value)
            continue
        if item.path == "lds_ord_list":
            entries: list[Any] = []
            places: list[str] = []
            for pair in value or []:
                if not isinstance(pair, dict):
                    continue
                entry = deepcopy_value(pair)
                place = entry.pop("place", "")
                entries.append(entry)
                places.append(place if isinstance(place, str) else "")
            data["lds_ord_list"] = entries
            refs["lds_place_list"] = places
            continue
        if item.path in DIRECT_REF_FIELDS:
            refs[item.path] = [value] if isinstance(value, str) and value else []
        elif item.path in OBJECT_LIST_FIELDS:
            targets = [target for target in (value or []) if isinstance(target, str)]
            refs[item.path] = targets
            metadata = item.resolved_meta or {}
            ref_meta[item.path] = {
                target: deepcopy_value(metadata.get(target) or {})
                for target in targets
            }
        elif item.path in refs:
            refs[item.path] = list(value or [])
        else:
            data[item.path] = deepcopy_value(value)
    if current is None:
        data = deepcopy_value(incoming.data)
        refs = deepcopy_value(incoming.refs)
        ref_meta = {
            field_name: _ref_entries_map(incoming, field_name)
            for field_name in OBJECT_LIST_FIELDS
        }
    return CanonicalRecord(
        key=incoming.key,
        object_type=incoming.object_type,
        xref=incoming.xref,
        handle=current.handle if current else None,
        gramps_id=current.gramps_id if current else incoming.gramps_id,
        private=bool(data.get("private", False)),
        identifiers=incoming.identifiers,
        data=data,
        refs=refs,
        ref_meta=ref_meta,
        facts=incoming.facts,
        change=current.change if current else incoming.change,
    )


def diff_record(
    incoming: CanonicalRecord,
    current: CanonicalRecord,
    *,
    match: Any = None,
    options: DiffOptions | dict[str, Any] | None = None,
    handle_map: dict[str, str] | None = None,
    planned_handle: str | None = None,
) -> tuple[Change, list[Conflict]]:
    """Compare one matched incoming/current record pair."""

    options = DiffOptions.from_value(options)
    spec = SPECS.get(incoming.object_type)
    change_id = new_change_id()
    conflicts: list[Conflict] = []
    fields: list[FieldChange] = []
    if spec is None:
        conflict = Conflict(
            id=new_conflict_id(),
            change_id=change_id,
            kind="unsupported",
            message=f"Unsupported object type {incoming.object_type}",
        )
        return (
            Change(
                id=change_id,
                action="noop",
                object_type=incoming.object_type,
                status="conflict",
                incoming_key=incoming.key,
                current_key=current.key,
                handle=current.handle,
                gramps_id=current.gramps_id,
                reason="unsupported object type",
            ),
            [conflict],
        )

    current_value: Any
    incoming_value: Any
    kind: str
    resolved: Any
    message: str | None
    scalar_fields = list(spec.scalar_fields)
    if spec.file_group:
        scalar_fields = [
            name for name in scalar_fields if name not in spec.file_group
        ]
    for field_name in scalar_fields:
        if field_name in DIRECT_REF_FIELDS:
            current_targets = current.refs.get(field_name) or []
            incoming_targets = incoming.refs.get(field_name) or []
            current_value = current_targets[0] if current_targets else None
            incoming_value = incoming_targets[0] if incoming_targets else None
        else:
            current_value = current.data.get(field_name)
            incoming_value = incoming.data.get(field_name)
        kind, resolved, message = _compare_scalar(
            incoming.object_type, field_name, current_value, incoming_value, options
        )
        entry = FieldChange(
            path=field_name,
            kind=kind,  # type: ignore[arg-type]
            current=current_value,
            incoming=incoming_value,
            base=current_value,
            resolved_value=resolved,
        )
        if kind == "conflict":
            conflict = Conflict(
                id=new_conflict_id(),
                change_id=change_id,
                kind="field",
                path=field_name,
                message=message or f"{field_name} differs",
                candidates=[current_value, incoming_value],
            )
            conflicts.append(conflict)
            entry.conflict_id = conflict.id
        fields.append(entry)

    if spec.file_group:
        current_group = {name: current.data.get(name) for name in spec.file_group}
        incoming_group = {
            name: incoming.data.get(name) for name in spec.file_group
        }
        if _values_equal(current_group, incoming_group):
            kind = "same"
            resolved = current_group
            message = None
        elif all(_is_empty(value) for value in current_group.values()) and any(
            not _is_empty(value) for value in incoming_group.values()
        ):
            kind = "add"
            resolved = incoming_group
            message = None
        elif all(_is_empty(value) for value in incoming_group.values()):
            kind = "same"
            resolved = current_group
            message = None
        else:
            kind = "conflict"
            resolved = current_group
            message = "Media file fields differ"
        entry = FieldChange(
            path="file_group",
            kind=kind,  # type: ignore[arg-type]
            current=current_group,
            incoming=incoming_group,
            base=current_group,
            resolved_value=resolved,
        )
        if kind == "conflict":
            conflict = Conflict(
                id=new_conflict_id(),
                change_id=change_id,
                kind="field",
                path="file_group",
                message=message or "Media file fields differ",
                candidates=[current_group, incoming_group],
            )
            conflicts.append(conflict)
            entry.conflict_id = conflict.id
        fields.append(entry)

    list_fields = list(spec.list_fields) + [
        name for name in spec.managed_fields if name.endswith("_list")
    ]
    has_lds = "lds_ord_list" in list_fields
    if has_lds:
        list_fields = [
            name for name in list_fields if name != "lds_ord_list"
        ]
    object_list_fields = set(OBJECT_LIST_FIELDS)
    for field_name in list_fields:
        is_object_list = field_name in object_list_fields
        if field_name in set(HANDLE_LIST_FIELDS) | object_list_fields:
            current_value = current.refs.get(field_name) or []
            incoming_value = incoming.refs.get(field_name) or []
        else:
            current_value = current.data.get(field_name)
            incoming_value = incoming.data.get(field_name)
        kind, resolved, message = _compare_list(
            field_name, current_value, incoming_value, spec, options
        )
        current_meta: dict[str, Any] = {}
        incoming_meta: dict[str, Any] = {}
        resolved_meta: dict[str, Any] = {}
        if is_object_list:
            current_meta = _ref_entries_map(current, field_name)
            incoming_meta = _ref_entries_map(incoming, field_name)
            resolved_targets = resolved if isinstance(resolved, list) else []
            resolved_meta = _merge_ref_metadata(
                current_meta, incoming_meta, resolved_targets
            )
            if kind == "same" and any(
                current_meta.get(target) != resolved_meta.get(target)
                for target in resolved_targets
            ):
                kind = "change"
        entry = FieldChange(
            path=field_name,
            kind=kind,  # type: ignore[arg-type]
            current=current_value if isinstance(current_value, list) else [],
            incoming=incoming_value if isinstance(incoming_value, list) else [],
            base=current_value if isinstance(current_value, list) else [],
            current_meta=current_meta,
            incoming_meta=incoming_meta,
            resolved_meta=resolved_meta,
            resolved_value=resolved,
        )
        if kind == "conflict":
            conflict = Conflict(
                id=new_conflict_id(),
                change_id=change_id,
                kind="field",
                path=field_name,
                message=message or f"{field_name} differs",
                candidates=[current_value, incoming_value],
            )
            conflicts.append(conflict)
            entry.conflict_id = conflict.id
        fields.append(entry)

    if has_lds:
        current_pairs = _lds_pairs(current)
        incoming_pairs = _lds_pairs(incoming)
        kind, resolved, message = _compare_lds(
            current_pairs,
            incoming_pairs,
            options,
        )
        entry = FieldChange(
            path="lds_ord_list",
            kind=kind,  # type: ignore[arg-type]
            current=current_pairs,
            incoming=incoming_pairs,
            base=current_pairs,
            resolved_value=resolved,
        )
        if kind == "conflict":
            conflict = Conflict(
                id=new_conflict_id(),
                change_id=change_id,
                kind="field",
                path="lds_ord_list",
                message=message or "LDS ordinances differ",
                candidates=[current_pairs, incoming_pairs],
            )
            conflicts.append(conflict)
            entry.conflict_id = conflict.id
        fields.append(entry)

    for field_name in spec.parent_fields:
        current_targets = current.refs.get(field_name) or []
        incoming_targets = incoming.refs.get(field_name) or []
        current_value = current_targets[0] if current_targets else None
        incoming_value = incoming_targets[0] if incoming_targets else None
        kind, resolved, message = _compare_parent(
            field_name, current_value, incoming_value, options
        )
        entry = FieldChange(
            path=field_name,
            kind=kind,  # type: ignore[arg-type]
            current=current_value,
            incoming=incoming_value,
            base=current_value,
            resolved_value=resolved,
        )
        if kind == "conflict":
            conflict = Conflict(
                id=new_conflict_id(),
                change_id=change_id,
                kind="field",
                path=field_name,
                message=message or f"{field_name} differs",
                candidates=[current_value, incoming_value],
            )
            conflicts.append(conflict)
            entry.conflict_id = conflict.id
        fields.append(entry)

    changed = any(item.kind != "same" for item in fields)
    action = "noop" if not changed else "update"
    status = "conflict" if conflicts else ("noop" if action == "noop" else "pending")
    payload_record = _change_payload_record(incoming, current, fields, options)
    combined_handles = dict(handle_map or {})
    if current.handle:
        combined_handles[current.key] = current.handle
    if planned_handle:
        combined_handles[incoming.key] = planned_handle
    payload = build_gramps_payload(
        payload_record,
        handle_map=combined_handles,
        preserve_ids=options.preserve_ids,
    )
    dependencies = sorted(
        {
            target
            for targets in incoming.refs.values()
            for target in targets
            if ":" in target
        }
    )
    change = Change(
        id=change_id,
        action=action,  # type: ignore[arg-type]
        object_type=incoming.object_type,
        status=status,
        incoming_key=incoming.key,
        current_key=current.key,
        source_handle=incoming.handle,
        handle=current.handle,
        gramps_id=current.gramps_id or incoming.gramps_id,
        planned_handle=planned_handle,
        match=match.to_dict() if hasattr(match, "to_dict") else dict(match or {}),
        fields=fields,
        payload=payload,
        expected_etag=None,
        # A canonical-record fingerprint cannot be compared with the raw
        # Gramps object read during preflight.  ``_compare_and_store`` fills
        # this from the same raw read that captures the ETag.
        base_fingerprint=None,
        dependencies=dependencies,
    )
    return change, conflicts


# ---------------------------------------------------------------------------
# Snapshot comparison and deletion classification


def _remap_snapshot_keys(
    snapshot: TreeSnapshot, key_map: dict[str, str]
) -> TreeSnapshot:
    """Return a copy whose reference targets use matched current keys."""

    records: dict[str, CanonicalRecord] = {}
    for key, record in snapshot.records.items():
        refs = {
            field_name: [key_map.get(target, target) for target in targets]
            for field_name, targets in record.refs.items()
        }
        records[key] = CanonicalRecord(
            key=record.key,
            object_type=record.object_type,
            xref=record.xref,
            handle=record.handle,
            gramps_id=record.gramps_id,
            private=record.private,
            identifiers=record.identifiers,
            data=deepcopy_value(record.data),
            refs=refs,
            facts=deepcopy_value(record.facts),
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


def _matched_current_keys(matches: Any) -> set[str]:
    result: set[str] = set()
    for info in matches.matches.values():
        if info.current_key is not None:
            result.add(info.current_key)
        elif info.conflict:
            # Review-required candidates must not become deletion candidates
            # while their identity is unresolved.
            result.update(
                candidate.current_key for candidate in info.candidates
            )
    return result


def _is_living(record: CanonicalRecord) -> bool:
    if record.object_type != "person":
        return False
    death = record.facts.get("death")
    if isinstance(death, dict):
        return False
    return True


def compute_impact(
    snapshot: TreeSnapshot, key: str
) -> dict[str, Any]:
    """Count records that reference ``key``."""

    referenced_by: dict[str, list[str]] = {}
    for record in snapshot.records.values():
        for targets in record.refs.values():
            if key in targets:
                referenced_by.setdefault(record.object_type, []).append(record.key)
                break
    counts = {kind: len(values) for kind, values in referenced_by.items()}
    return {
        "referenced_by": referenced_by,
        "counts": counts,
        "total": sum(counts.values()),
    }


def classify_deletions(
    incoming: TreeSnapshot,
    current: TreeSnapshot,
    matches: Any,
    *,
    options: DiffOptions | dict[str, Any] | None = None,
) -> tuple[list[Change], list[str]]:
    """Return deletion candidates for current-only records."""

    options = DiffOptions.from_value(options)
    enabled = (
        options.detect_deletions
        if options.detect_deletions is not None
        else options.source_mode == "full"
    )
    if not enabled:
        return [], []
    if options.deletion_types is not None:
        deletion_types = set(options.deletion_types)
    else:
        deletion_types = {
            record.object_type for record in incoming.records.values()
        }
    deletion_types.discard("tag")
    if not deletion_types:
        return [], []
    matched_current = _matched_current_keys(matches)
    current_of_types = {
        key: record
        for key, record in current.records.items()
        if record.object_type in deletion_types
    }
    matched_of_types = matched_current & set(current_of_types)
    coverage = (
        len(matched_of_types) / len(current_of_types) if current_of_types else 1.0
    )
    warnings: list[str] = []
    if coverage < options.deletion_min_match_ratio:
        warnings.append(
            "Deletion suppressed: match coverage "
            f"{coverage:.0%} is below the required "
            f"{options.deletion_min_match_ratio:.0%}."
        )
        return [], warnings

    changes: list[Change] = []
    for key in sorted(current_of_types):
        if key in matched_current:
            continue
        record = current_of_types[key]
        if options.protect_private and record.private:
            warnings.append(
                f"Deletion of private {record.object_type} {record.handle} suppressed."
            )
            continue
        if options.protect_living and _is_living(record):
            warnings.append(
                f"Deletion of living/unknown-status person {record.handle} suppressed."
            )
            continue
        change = Change(
            id=new_change_id(),
            action="delete",
            object_type=record.object_type,
            status="pending",
            current_key=key,
            handle=record.handle,
            gramps_id=record.gramps_id,
            # Filled from the raw ETag-capture read in ``_compare_and_store``.
            base_fingerprint=None,
            impact=compute_impact(current, key),
            reason="current-only record in full source mode",
        )
        changes.append(change)
    return changes, warnings


def compare_snapshots(
    incoming: TreeSnapshot,
    current: TreeSnapshot,
    matches: Any,
    *,
    options: DiffOptions | dict[str, Any] | None = None,
) -> DiffResult:
    """Compare two snapshots into additions, updates, deletes, and noops."""

    options = DiffOptions.from_value(options)
    changes: list[Change] = []
    conflicts: list[Conflict] = []
    warnings: list[str] = []

    match_map = {
        key: info.current_key
        for key, info in matches.matches.items()
        if info.current_key is not None
    }
    incoming = _remap_snapshot_keys(incoming, match_map)

    # Assign stable client handles to every incoming record that may be
    # created, and map matched records to their existing handles.
    planned_handles: dict[str, str] = {}
    handle_map: dict[str, str] = {}
    for key, record in current.records.items():
        if record.handle:
            handle_map[key] = record.handle
    for key, record in incoming.records.items():
        info = matches.matches.get(key)
        if info is not None and info.current_key in current.records:
            current_record = current.records[info.current_key]
            if current_record.handle:
                handle_map[key] = current_record.handle
        else:
            planned = new_client_handle()
            planned_handles[key] = planned
            handle_map[key] = planned

    for key in sorted(incoming.records):
        incoming_record = incoming.records[key]
        info = matches.matches.get(key)
        matched_key = info.current_key if info is not None else None
        matched_record = (
            current.records.get(matched_key) if matched_key is not None else None
        )
        if matched_record is not None:
            change, record_conflicts = diff_record(
                incoming_record,
                matched_record,
                match=info,
                options=options,
                handle_map=handle_map,
                planned_handle=planned_handles.get(key),
            )
            if info is not None and info.conflict:
                conflict = Conflict(
                    id=new_conflict_id(),
                    change_id=change.id,
                    kind="identity"
                    if info.conflict == "identity"
                    else "duplicate_identity",
                    message=(
                        "Identity requires review before this update can be applied."
                    ),
                    candidates=[
                        candidate.to_dict() for candidate in info.candidates
                    ],
                )
                change.status = "conflict"
                change.selected = False
                conflicts.append(conflict)
            conflicts.extend(record_conflicts)
            changes.append(change)
            continue

        payload = build_gramps_payload(
            incoming_record,
            handle_map=handle_map,
            preserve_ids=options.preserve_ids,
        )
        dependencies = sorted(
            {
                target
                for targets in incoming_record.refs.values()
                for target in targets
                if ":" in target
            }
        )
        change = Change(
            id=new_change_id(),
            action="add",
            object_type=incoming_record.object_type,
            status="pending",
            incoming_key=key,
            source_handle=incoming_record.handle,
            gramps_id=incoming_record.gramps_id,
            planned_handle=planned_handles.get(key),
            match=info.to_dict() if info is not None else {},
            payload=payload,
            dependencies=dependencies,
        )
        if info is not None and info.conflict:
            change.status = "conflict"
            conflicts.append(
                Conflict(
                    id=new_conflict_id(),
                    change_id=change.id,
                    kind="identity"
                    if info.conflict == "identity"
                    else "duplicate_identity",
                    message="Identity requires review before this addition is applied.",
                    candidates=[
                        candidate.to_dict() for candidate in info.candidates
                    ],
                )
            )
        changes.append(change)

    deletion_changes, deletion_warnings = classify_deletions(
        incoming, current, matches, options=options
    )
    changes.extend(deletion_changes)
    warnings.extend(deletion_warnings)

    for change in changes:
        if change.action in {"add", "update"} and change.status == "pending":
            if options.auto_select in {"safe", "all"}:
                change.selected = True
                change.status = "selected"
        elif change.action == "noop":
            change.status = "noop"

    by_action: dict[str, int] = {}
    by_type: dict[str, int] = {}
    by_status: dict[str, int] = {}
    for change in changes:
        by_action[change.action] = by_action.get(change.action, 0) + 1
        by_type[change.object_type] = by_type.get(change.object_type, 0) + 1
        by_status[change.status] = by_status.get(change.status, 0) + 1
    stats = {
        "by_action": by_action,
        "by_type": by_type,
        "by_status": by_status,
        "match_methods": matches.stats.get("match_methods", {}),
        "omitted": 0,
    }
    return DiffResult(
        changes=changes,
        conflicts=conflicts,
        stats=stats,
        warnings=warnings,
        match=matches.stats,
    )


# ---------------------------------------------------------------------------
# Resolution and re-computation


def _find_change(session: DiffSession, change_id: str) -> Change:
    for change in session.changes:
        if change.id == change_id:
            return change
    raise ValueError(f"Change {change_id} not found")


def _session_handle_map(session: DiffSession) -> dict[str, str]:
    handle_map: dict[str, str] = {}
    if session.current_snapshot is not None:
        for key, record in session.current_snapshot.records.items():
            if record.handle:
                handle_map[key] = record.handle
    if session.incoming_snapshot is not None:
        for key, record in session.incoming_snapshot.records.items():
            if record.handle:
                handle_map[key] = record.handle
    for change in session.changes:
        if change.incoming_key and change.planned_handle:
            handle_map[change.incoming_key] = change.planned_handle
        if change.current_key and change.handle:
            handle_map[change.current_key] = change.handle
        if change.incoming_key and change.handle:
            handle_map[change.incoming_key] = change.handle
    return handle_map


def _rebuild_payload(
    session: DiffSession,
    change: Change,
) -> None:
    incoming = (
        session.incoming_snapshot.records.get(change.incoming_key)
        if session.incoming_snapshot is not None and change.incoming_key
        else None
    )
    current = (
        session.current_snapshot.records.get(change.current_key)
        if session.current_snapshot is not None and change.current_key
        else None
    )
    if incoming is None:
        return
    payload_record = _change_payload_record(
        incoming,
        current,
        change.fields,
        DiffOptions.from_value(session.options),
    )
    if change.handle:
        payload_record.handle = change.handle
    change.payload = build_gramps_payload(
        payload_record,
        handle_map=_session_handle_map(session),
        preserve_ids=bool(session.options.get("preserve_ids", False)),
    )
    change.dependencies = sorted(
        {
            target
            for targets in incoming.refs.values()
            for target in targets
            if ":" in target
        }
    )


def _rebuild_dependents(session: DiffSession, incoming_key: str | None) -> None:
    if not incoming_key:
        return
    for other in session.changes:
        if other.incoming_key == incoming_key:
            continue
        if incoming_key in other.dependencies:
            _rebuild_payload(session, other)


def _resolve_identity_conflicts(
    session: DiffSession, change_id: str, action: str
) -> None:
    for conflict in session.conflicts:
        if (
            conflict.change_id == change_id
            and conflict.kind in {"identity", "duplicate_identity"}
            and conflict.status == "open"
        ):
            conflict.status = "resolved"
            conflict.resolution = {"action": action}


def _resolve_all_open_conflicts(
    session: DiffSession, change_id: str, action: str
) -> None:
    for conflict in session.conflicts:
        if conflict.change_id == change_id and conflict.status == "open":
            conflict.status = "resolved"
            conflict.resolution = {"action": action}


def _convert_change_to_add(
    session: DiffSession, change: Change, *, action: str
) -> Change:
    """Reset a change to a clean create, retaining its stable client handle.

    Identity decisions must not leave the previous update's handle, payload,
    ETag, or merge plan attached to an add operation.
    """

    incoming = (
        session.incoming_snapshot.records.get(change.incoming_key)
        if session.incoming_snapshot is not None and change.incoming_key
        else None
    )
    if not change.planned_handle:
        change.planned_handle = new_client_handle()
    change.action = "add"
    change.current_key = None
    change.handle = None
    change.expected_etag = None
    change.base_fingerprint = None
    change.match = {}
    change.fields = []
    change.merge_plan = None
    change.impact = {}
    change.status = "pending"
    change.selected = False
    change.resolution = {"action": action}
    _resolve_all_open_conflicts(session, change.id, action)
    if incoming is not None:
        change.gramps_id = incoming.gramps_id
        _rebuild_payload(session, change)
    else:
        change.gramps_id = None
        if change.payload:
            change.payload = {
                **change.payload,
                "handle": change.planned_handle,
            }
    _rebuild_dependents(session, change.incoming_key)
    return change


def resolve_conflict(
    session: DiffSession,
    resolution: dict[str, Any],
) -> Change:
    """Apply one resolution object to a session's working change set."""

    change_id = str(resolution.get("change_id") or "")
    change = _find_change(session, change_id)
    action = str(resolution.get("action") or "")
    path = resolution.get("path")

    if action == "select":
        change.selected = True
        if change.status in {"pending", "skipped"}:
            change.status = "selected"
        return change
    if action == "skip" and path is None:
        dependents = [
            other
            for other in session.changes
            if other.id != change.id
            and other.selected
            and change.incoming_key
            and change.incoming_key in other.dependencies
        ]
        if dependents and not resolution.get("cascade"):
            raise ValueError(
                "Skipping this record affects selected dependent changes; "
                "pass cascade=true to skip them as well"
            )
        for other in dependents:
            other.selected = False
            other.status = "skipped"
        change.selected = False
        change.status = "skipped"
        return change
    if action in {"use_current", "use_incoming", "custom", "union", "skip"}:
        target_fields = [
            item
            for item in change.fields
            if item.kind == "conflict"
            and (path is None or item.path == path)
        ]
        if not target_fields and path is not None:
            target_fields = [item for item in change.fields if item.path == path]
        for item in target_fields:
            if action == "use_current":
                item.resolution = "current"
                item.resolved_value = item.current
                item.resolved_meta = deepcopy_value(item.current_meta)
            elif action == "use_incoming":
                item.resolution = "incoming"
                item.resolved_value = item.incoming
                item.resolved_meta = deepcopy_value(item.incoming_meta)
            elif action == "custom":
                item.resolution = "custom"
                value = resolution.get("value")
                if (
                    item.path != "lds_ord_list"
                    and isinstance(value, list)
                    and value
                    and isinstance(value[0], dict)
                ):
                    targets: list[str] = []
                    metadata: dict[str, Any] = {}
                    for entry in value:
                        if not isinstance(entry, dict):
                            continue
                        target = entry.get("ref") or entry.get("target")
                        if not isinstance(target, str) or not target:
                            continue
                        targets.append(target)
                        metadata[target] = {
                            key: deepcopy_value(item)
                            for key, item in entry.items()
                            if key not in {"ref", "target"}
                        }
                    item.resolved_value = targets
                    item.resolved_meta = metadata
                else:
                    item.resolved_value = value
                    targets = value if isinstance(value, list) else []
                    item.resolved_meta = _merge_ref_metadata(
                        item.current_meta,
                        item.incoming_meta,
                        [target for target in targets if isinstance(target, str)],
                    )
            elif action == "union":
                if not isinstance(item.current, list) or not isinstance(
                    item.incoming, list
                ):
                    raise ValueError(
                        "union resolution requires a list-valued field; "
                        f"{item.path} is scalar"
                    )
                item.resolution = "union"
                item.resolved_value = _union_field(
                    item.path, item.current, item.incoming
                )
                item.resolved_meta = _merge_ref_metadata(
                    item.current_meta,
                    item.incoming_meta,
                    [
                        target
                        for target in item.resolved_value
                        if isinstance(target, str)
                    ],
                )
            else:
                item.resolution = "skip"
                item.resolved_value = item.current
                item.resolved_meta = deepcopy_value(item.current_meta)
            if item.conflict_id:
                for conflict in session.conflicts:
                    if conflict.id == item.conflict_id:
                        conflict.status = "resolved"
                        conflict.resolution = {"action": action}
        _rebuild_payload(session, change)
    elif action == "match":
        target_handle = resolution.get("target_handle")
        current = None
        if session.current_snapshot is not None:
            for record in session.current_snapshot.records.values():
                if record.handle == target_handle:
                    current = record
                    break
        if current is None:
            raise ValueError("target_handle does not identify a current record")
        incoming = (
            session.incoming_snapshot.records.get(change.incoming_key)
            if session.incoming_snapshot is not None and change.incoming_key
            else None
        )
        if incoming is None:
            raise ValueError("Change has no incoming record")
        match_info = {
            "incoming_key": incoming.key,
            "current_key": current.key,
            "method": "manual",
            "score": 1.0,
            "confidence": "exact",
        }
        handle_map = _session_handle_map(session)
        # The rebuilt update must target the current record, not the
        # client handle this change may have used while it was an add.
        if current.handle:
            handle_map[incoming.key] = current.handle
            handle_map[current.key] = current.handle
        rebuilt, new_conflicts = diff_record(
            incoming,
            current,
            match=match_info,
            options=DiffOptions.from_value(session.options),
            handle_map=handle_map,
            planned_handle=None,
        )
        for old_conflict in session.conflicts:
            if old_conflict.change_id == change.id and old_conflict.status == "open":
                old_conflict.status = "resolved"
                old_conflict.resolution = {"action": "match"}
        for new_conflict in new_conflicts:
            new_conflict.change_id = change.id
            session.conflicts.append(new_conflict)
        same_target = change.handle == current.handle
        baseline_etag = (
            change.expected_etag
            if same_target
            else session.etags.get(current.handle or "")
        )
        baseline_fingerprint = (
            change.base_fingerprint
            if same_target
            else session.base_fingerprints.get(current.handle or "")
        )
        rebuilt.id = change.id
        rebuilt.selected = False
        rebuilt.status = (
            "conflict" if new_conflicts else rebuilt.status
        )
        change.action = rebuilt.action
        change.status = rebuilt.status
        change.current_key = current.key
        change.handle = current.handle
        change.gramps_id = current.gramps_id
        change.match = match_info
        change.fields = rebuilt.fields
        change.payload = rebuilt.payload
        change.expected_etag = baseline_etag
        change.base_fingerprint = baseline_fingerprint
        change.dependencies = rebuilt.dependencies
        change.merge_plan = None
        change.impact = {}
        change.resolution = {"action": "match"}
        # Keep ``planned_handle`` so a later unmatch reuses the same stable
        # client handle instead of churning the plan hash.
        _resolve_identity_conflicts(session, change.id, "match")
        _rebuild_dependents(session, change.incoming_key)
    elif action == "unmatch":
        _convert_change_to_add(session, change, action="unmatch")
    elif action == "create":
        _convert_change_to_add(session, change, action="create")
    elif action == "merge":
        change.action = "merge"
        change.selected = False
        choices = resolution.get("choices") or {}
        values = resolution.get("values") or {}
        acknowledge = bool(resolution.get("acknowledge_conflicts", False))
        change.resolution = {
            "action": "merge",
            "choices": choices,
            "values": values,
            "acknowledge_conflicts": acknowledge,
        }
        _resolve_identity_conflicts(session, change.id, "merge")
        incoming = (
            session.incoming_snapshot.records.get(change.incoming_key)
            if session.incoming_snapshot is not None and change.incoming_key
            else None
        )
        current = (
            session.current_snapshot.records.get(change.current_key)
            if session.current_snapshot is not None and change.current_key
            else None
        )
        phoenix_handle = resolution.get("phoenix_handle") or (
            current.handle if current is not None else None
        )
        titanic_handle = resolution.get("titanic_handle") or (
            incoming.handle if incoming is not None else None
        )
        if titanic_handle is None:
            titanic_handle = change.planned_handle
        if incoming is None or current is None or not phoenix_handle or not titanic_handle:
            change.status = "conflict"
        else:
            handle_map = _session_handle_map(session)
            phoenix = build_gramps_payload(current, handle_map=handle_map)
            titanic = build_gramps_payload(incoming, handle_map=handle_map)
            phoenix["handle"] = phoenix_handle
            titanic["handle"] = titanic_handle
            phoenix_etag = session.etags.get(phoenix_handle)
            if phoenix_etag is None and change.handle == phoenix_handle:
                phoenix_etag = change.expected_etag
            titanic_etag = session.etags.get(titanic_handle)
            if titanic_etag is None and change.handle == titanic_handle:
                titanic_etag = change.expected_etag
            prepared = plan_from_records(
                change.object_type,
                phoenix,
                titanic,
                phoenix_etag=phoenix_etag,
                titanic_etag=titanic_etag,
                choices=choices,
                values=values,
            )
            # ``plan_from_records`` fingerprints the canonical payloads
            # above.  Replace those with raw-read baselines captured in the
            # same GET as the ETags so merge preflight does not report a
            # spurious change when ETags are unavailable.
            if phoenix_handle in session.etags:
                prepared.plan["phoenix_etag"] = session.etags[phoenix_handle]
            if titanic_handle in session.etags:
                prepared.plan["titanic_etag"] = session.etags[titanic_handle]
            if phoenix_handle in session.base_fingerprints:
                prepared.plan["phoenix_fingerprint"] = (
                    session.base_fingerprints[phoenix_handle]
                )
            elif change.handle == phoenix_handle and change.base_fingerprint:
                prepared.plan["phoenix_fingerprint"] = change.base_fingerprint
            if titanic_handle in session.base_fingerprints:
                prepared.plan["titanic_fingerprint"] = (
                    session.base_fingerprints[titanic_handle]
                )
            elif change.handle == titanic_handle and change.base_fingerprint:
                prepared.plan["titanic_fingerprint"] = change.base_fingerprint
            change.merge_plan = prepared.plan
            change.handle = current.handle
            change.gramps_id = current.gramps_id
            if prepared.unresolved_conflicts and not acknowledge:
                change.status = "conflict"
                session.conflicts.append(
                    Conflict(
                        id=new_conflict_id(),
                        change_id=change.id,
                        kind="field",
                        message=(
                            "Merge has unresolved field conflicts: "
                            + ", ".join(prepared.unresolved_conflicts)
                        ),
                        candidates=prepared.unresolved_conflicts,
                    )
                )
            else:
                change.status = "pending"
    elif action == "delete":
        change.action = "delete"
        change.status = "pending"
        change.selected = False
    elif action == "keep":
        change.action = "noop"
        change.status = "skipped"
        change.selected = False
    else:
        raise ValueError(f"Unsupported resolution action: {action}")

    open_conflicts = [
        conflict
        for conflict in session.conflicts
        if conflict.change_id == change.id and conflict.status == "open"
    ]
    if not open_conflicts and change.status == "conflict":
        change.status = "pending"
    return change


def recompute_change(
    session: DiffSession,
    incoming_key: str,
    current_handle: str,
) -> Change:
    """Recompute a change after an identity decision."""

    if session.incoming_snapshot is None or session.current_snapshot is None:
        raise ValueError("Session snapshots are not loaded")
    incoming = session.incoming_snapshot.records.get(incoming_key)
    if incoming is None:
        raise ValueError(f"Incoming record {incoming_key} not found")
    current = None
    for record in session.current_snapshot.records.values():
        if record.handle == current_handle:
            current = record
            break
    if current is None:
        raise ValueError(f"Current record {current_handle} not found")
    match_info = {
        "incoming_key": incoming.key,
        "current_key": current.key,
        "method": "manual",
        "score": 1.0,
        "confidence": "exact",
    }
    handle_map = _session_handle_map(session)
    if current.handle:
        handle_map[incoming.key] = current.handle
        handle_map[current.key] = current.handle
    rebuilt, _ = diff_record(
        incoming,
        current,
        match=match_info,
        options=DiffOptions.from_value(session.options),
        handle_map=handle_map,
        planned_handle=None,
    )
    for index, existing in enumerate(session.changes):
        if existing.incoming_key == incoming_key:
            rebuilt.id = existing.id
            rebuilt.selected = existing.selected
            rebuilt.planned_handle = existing.planned_handle
            rebuilt.proposal_id = existing.proposal_id
            if existing.handle == current.handle:
                rebuilt.expected_etag = existing.expected_etag
                rebuilt.base_fingerprint = existing.base_fingerprint
            else:
                rebuilt.expected_etag = session.etags.get(current.handle or "")
                rebuilt.base_fingerprint = session.base_fingerprints.get(
                    current.handle or ""
                )
            rebuilt.resolution = {"action": "match"}
            session.changes[index] = rebuilt
            _rebuild_dependents(session, incoming_key)
            return rebuilt
    session.changes.append(rebuilt)
    return rebuilt


# ---------------------------------------------------------------------------
# Apply planning and hashing


def compute_plan_hash(session: DiffSession) -> str:
    """Hash the selected operations and apply-relevant session state."""

    options = session.options or {}
    selected = [
        change for change in session.changes if change.selected
    ]
    payload = {
        "session_id": session.id,
        "revision": session.revision,
        "options": {
            key: options.get(key)
            for key in (
                "source_mode",
                "detect_deletions",
                "deletion_types",
                "protect_private",
                "protect_living",
                "allow_privacy_downgrade",
                "apply_removals",
                "replace_lists",
                "preserve_ids",
                "deletion_min_match_ratio",
            )
        },
        "changes": [
            {
                "id": change.id,
                "action": change.action,
                "object_type": change.object_type,
                "handle": change.handle,
                "planned_handle": change.planned_handle,
                "payload": change.payload,
                "expected_etag": change.expected_etag,
                "base_fingerprint": change.base_fingerprint,
                "merge_plan": change.merge_plan,
                "dependencies": change.dependencies,
            }
            for change in sorted(selected, key=lambda item: item.id)
        ],
    }
    return f"sha256:{hashlib.sha256(_canonical(payload).encode()).hexdigest()}"


def build_apply_plan(
    session: DiffSession,
    *,
    current_objects: dict[str, dict[str, Any]] | None = None,
) -> ApplyPlan:
    """Build an ordered apply plan from selected changes."""

    current_objects = current_objects or {}
    selected = [
        change
        for change in session.changes
        if change.selected and change.action != "noop"
    ]
    if not selected:
        raise ValueError("No changes are selected for apply")
    change_by_key = {
        change.incoming_key: change
        for change in session.changes
        if change.incoming_key
    }
    selected_ids = {change.id for change in selected}
    missing: list[dict[str, Any]] = []
    for change in selected:
        for dependency in change.dependencies:
            dependency_change = change_by_key.get(dependency)
            if dependency_change is not None:
                if (
                    dependency_change.action != "noop"
                    and dependency_change.id not in selected_ids
                ):
                    if dependency_change.status == "applied":
                        if dependency_change.action == "delete":
                            missing.append(
                                {
                                    "change_id": change.id,
                                    "dependency": dependency,
                                    "reason": "dependency_deleted",
                                }
                            )
                    else:
                        missing.append(
                            {
                                "change_id": change.id,
                                "dependency": dependency,
                                "reason": "dependency_not_selected",
                            }
                        )
            elif ":" in dependency:
                in_incoming = (
                    session.incoming_snapshot is not None
                    and dependency in session.incoming_snapshot.records
                )
                in_current = (
                    session.current_snapshot is not None
                    and dependency in session.current_snapshot.records
                )
                if in_incoming and not in_current:
                    missing.append(
                        {
                            "change_id": change.id,
                            "dependency": dependency,
                            "reason": "dependency_missing",
                        }
                    )

    creates = sorted(
        (change for change in selected if change.action == "add"),
        key=lambda change: (
            CREATE_ORDER.index(change.object_type)
            if change.object_type in CREATE_ORDER
            else len(CREATE_ORDER),
            change.incoming_key or change.id,
        ),
    )
    updates = sorted(
        (change for change in selected if change.action == "update"),
        key=lambda change: (
            CREATE_ORDER.index(change.object_type)
            if change.object_type in CREATE_ORDER
            else len(CREATE_ORDER),
            change.current_key or change.id,
        ),
    )
    merges = [change for change in selected if change.action == "merge"]
    deletes = sorted(
        (change for change in selected if change.action == "delete"),
        key=lambda change: (
            DELETE_ORDER.index(change.object_type)
            if change.object_type in DELETE_ORDER
            else len(DELETE_ORDER),
            change.current_key or change.id,
        ),
    )

    # A merge rewrites its surviving record, so an independent update or
    # delete of that same record would be applied twice (and the undo plan
    # would describe only one of the writes).  Reject those combinations
    # before any write instead of silently overwriting one operation.
    incompatible: list[dict[str, Any]] = []
    merge_targets: dict[str, list[tuple[str, str]]] = {}
    for merge in merges:
        plan_data = merge.merge_plan or {}
        phoenix = plan_data.get("phoenix_handle") or merge.handle
        titanic = plan_data.get("titanic_handle")
        if phoenix and titanic and phoenix == titanic:
            incompatible.append(
                {
                    "change_id": merge.id,
                    "reason": "merge_handles_equal",
                    "handle": phoenix,
                }
            )
        for role, handle in (("phoenix", phoenix), ("titanic", titanic)):
            if isinstance(handle, str) and handle:
                merge_targets.setdefault(handle, []).append((merge.id, role))
    for update in updates:
        if update.handle and update.handle in merge_targets:
            incompatible.append(
                {
                    "change_id": update.id,
                    "reason": "update_targets_merge_survivor",
                    "handle": update.handle,
                    "merge_change_ids": sorted(
                        {item[0] for item in merge_targets[update.handle]}
                    ),
                }
            )
    for delete in deletes:
        if delete.handle and delete.handle in merge_targets:
            incompatible.append(
                {
                    "change_id": delete.id,
                    "reason": "delete_targets_merge_record",
                    "handle": delete.handle,
                    "merge_change_ids": sorted(
                        {item[0] for item in merge_targets[delete.handle]}
                    ),
                }
            )
    seen_merge_handles: dict[str, str] = {}
    for merge in merges:
        plan_data = merge.merge_plan or {}
        for role in ("phoenix_handle", "titanic_handle"):
            handle = plan_data.get(role)
            if not isinstance(handle, str) or not handle:
                continue
            other = seen_merge_handles.get(handle)
            if other is not None and other != merge.id:
                incompatible.append(
                    {
                        "change_id": merge.id,
                        "reason": "multiple_merges_share_record",
                        "handle": handle,
                        "merge_change_ids": sorted({other, merge.id}),
                    }
                )
            else:
                seen_merge_handles[handle] = merge.id

    operations: list[PlannedOperation] = []
    order = 1

    def add_operation(change: Change, op: str) -> None:
        nonlocal order
        handle = change.handle
        planned_handle = change.planned_handle
        if op == "create":
            if not planned_handle:
                planned_handle = new_client_handle()
                change.planned_handle = planned_handle
            handle = planned_handle
        before = current_objects.get(handle) if handle else None
        operations.append(
            PlannedOperation(
                order=order,
                op=op,  # type: ignore[arg-type]
                object_type=change.object_type,
                handle=handle,
                planned_handle=planned_handle,
                change_ids=[change.id],
                expected_etag=change.expected_etag,
                base_fingerprint=change.base_fingerprint,
                payload=change.payload,
                before=before,
            )
        )
        order += 1

    for change in creates:
        add_operation(change, "create")
    for change in updates:
        add_operation(change, "update")
    for change in merges:
        add_operation(change, "merge")
    for change in deletes:
        add_operation(change, "delete")

    conflicts = [
        conflict.id
        for conflict in session.conflicts
        if conflict.status == "open"
        and conflict.change_id in selected_ids
    ]
    plan = ApplyPlan(
        session_id=session.id,
        revision=session.revision,
        plan_hash="",
        operations=operations,
        missing_dependencies=missing,
        conflicts=conflicts,
        incompatible=incompatible,
        stats={
            "creates": len(creates),
            "updates": len(updates),
            "merges": len(merges),
            "deletes": len(deletes),
            "total": len(operations),
            "incompatible": len(incompatible),
        },
    )
    plan.plan_hash = compute_plan_hash(session)
    return plan


def _redact_value(
    value: Any,
    policy: privacy.PrivacyPolicy,
    living: bool | None,
    *,
    object_type: str,
    path: str | None,
    force: bool = False,
) -> Any:
    """Apply private/living policy to one field, candidate, or plan value."""

    if (
        not policy.include_private
        and isinstance(value, dict)
        and value.get("private") is True
    ):
        return None
    cleaned = value if policy.include_private else _clean_nested(value, False)
    if force:
        return None
    living_restricted = policy.living != "include_all" and (
        (object_type == "person" and living is not False)
        or (object_type != "person" and living is True)
    )
    if not living_restricted:
        return cleaned
    if object_type == "person" and path in {
        "primary_name",
        "alternate_names",
        "name",
    }:
        if policy.living == "full_name_only":
            return cleaned
        return privacy.LIVING_NAME if value is not None else None
    return None


def _redact_resolution_values(
    resolution: Any,
    policy: privacy.PrivacyPolicy,
    living: bool | None,
    *,
    object_type: str,
    force: bool = False,
) -> Any:
    if not isinstance(resolution, dict):
        return resolution
    result = deepcopy_value(resolution)
    if "value" in result:
        result["value"] = _redact_value(
            result.get("value"),
            policy,
            living,
            object_type=object_type,
            path=None,
            force=force,
        )
    values = result.get("values")
    if isinstance(values, dict):
        result["values"] = {
            path: _redact_value(
                value,
                policy,
                living,
                object_type=object_type,
                path=str(path),
                force=force,
            )
            for path, value in values.items()
        }
    return result


def _redact_merge_plan(
    plan: Any,
    policy: privacy.PrivacyPolicy,
    living: bool | None,
    *,
    object_type: str,
    force: bool = False,
) -> Any:
    if not isinstance(plan, dict):
        return plan
    result = deepcopy_value(plan)
    values = result.get("values")
    if isinstance(values, dict):
        result["values"] = {
            path: _redact_value(
                value,
                policy,
                living,
                object_type=object_type,
                path=str(path),
                force=force,
            )
            for path, value in values.items()
        }
    for key in ("result_preview", "pre_merge_candidate", "post_merge_candidate"):
        if key in result:
            result[key] = _redact_value(
                result[key],
                policy,
                living,
                object_type=object_type,
                path=key,
                force=force,
            )
    return result


def redact_conflict_for_output(
    conflict: Conflict,
    policy: privacy.PrivacyPolicy,
    living: bool | None = None,
    *,
    object_type: str = "",
    force: bool = False,
) -> dict[str, Any]:
    """Return a privacy-redacted conflict, including candidates/resolution."""

    result = conflict.model_dump(mode="json")
    path = conflict.path
    result["candidates"] = [
        _redact_value(
            candidate,
            policy,
            living,
            object_type=object_type,
            path=path,
            force=force,
        )
        for candidate in conflict.candidates
    ]
    if conflict.resolution is not None:
        result["resolution"] = _redact_resolution_values(
            conflict.resolution,
            policy,
            living,
            object_type=object_type,
            force=force,
        )
    return result


def redact_change_for_output(
    change: Change,
    policy: privacy.PrivacyPolicy,
    living: bool | None = None,
) -> dict[str, Any]:
    """Return a privacy-redacted dictionary for a change.

    ``FieldChange.base`` mirrors ``current`` and must receive the same
    treatment.  Conflict candidates, resolution values, and merge-plan
    values are redacted here as well so callers cannot recover protected
    data through a side channel.
    """

    result = change.model_dump(mode="json")
    living_restricted = policy.living != "include_all" and (
        (change.object_type == "person" and living is not False)
        or (change.object_type != "person" and living is True)
    )
    payload = result.get("payload") or {}
    redacted = privacy.redact_record(
        payload,
        change.object_type,
        policy,
        living=living,
        preserve_family_refs=True,
    )
    if redacted is None:
        result["payload"] = None
        result["redacted"] = True
        for item in result.get("fields") or []:
            item["current"] = None
            item["incoming"] = None
            item["base"] = None
            item["resolved_value"] = None
            item["current_meta"] = None
            item["incoming_meta"] = None
            item["resolved_meta"] = None
        if result.get("merge_plan") is not None:
            result["merge_plan"] = _redact_merge_plan(
                result["merge_plan"],
                policy,
                True,
                object_type=change.object_type,
                force=True,
            )
        if result.get("resolution"):
            result["resolution"] = _redact_resolution_values(
                result["resolution"],
                policy,
                True,
                object_type=change.object_type,
                force=True,
            )
        return result
    result["payload"] = redacted
    if living_restricted and change.object_type != "person":
        if policy.living == "exclude_all":
            result["payload"] = None
        else:
            # Keep only structural identifiers for a living person's
            # related event/note/citation/media record.
            result["payload"] = {
                key: deepcopy_value(redacted[key])
                for key in ("_class", "handle", "gramps_id")
                if key in redacted
            }
        result["redacted"] = True
    for item in result.get("fields") or []:
        path = item.get("path")
        for key in (
            "current",
            "incoming",
            "base",
            "resolved_value",
            "current_meta",
            "incoming_meta",
            "resolved_meta",
        ):
            item[key] = _redact_value(
                item.get(key),
                policy,
                living,
                object_type=change.object_type,
                path=path,
            )
    if result.get("merge_plan") is not None:
        result["merge_plan"] = _redact_merge_plan(
            result["merge_plan"],
            policy,
            living,
            object_type=change.object_type,
        )
    if result.get("resolution"):
        result["resolution"] = _redact_resolution_values(
            result["resolution"],
            policy,
            living,
            object_type=change.object_type,
        )
    return result


__all__ = [
    "ApplyPlan",
    "ApplyState",
    "Change",
    "Conflict",
    "CREATE_ORDER",
    "DELETE_ORDER",
    "DiffOptions",
    "DiffResult",
    "DiffSession",
    "FieldChange",
    "PlannedOperation",
    "UndoState",
    "build_apply_plan",
    "classify_deletions",
    "compare_snapshots",
    "compute_impact",
    "compute_plan_hash",
    "diff_record",
    "new_change_id",
    "new_conflict_id",
    "new_diff_id",
    "recompute_change",
    "redact_change_for_output",
    "redact_conflict_for_output",
    "resolve_conflict",
]
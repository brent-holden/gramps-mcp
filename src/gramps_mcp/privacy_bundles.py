"""Bundle-level privacy filtering extracted from ``research_assistant.py``.

This is a phase-1 copy of the existing bundle filter.  It is intentionally
independent of ``research_assistant`` so the server-wide privacy guard can
reuse it for evidence and research outputs without creating an import cycle.

Free text is not semantically scrubbed, matching the existing privacy-tool
limitation.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from mcp.server.mcpserver import Context

from .client import GrampsApiError
from .privacy import (
    PRIVATE_NAME,
    PrivacyPolicy,
    _count_private_entries,
    _count_private_references,
    _primary_name_is_private,
    classify_redaction,
    redact_record,
    resolve_living_status,
    resolve_private_references,
)
from .shared import OBJECT_PATHS, client

MAX_RELATED_PEOPLE = 50


# Lazy wrappers avoid a module import cycle with evidence.py, which will use
# this module for policy-aware filtering in the integration phase.
def _dedupe(values):
    from .evidence import _dedupe as impl

    return impl(values)


async def _fetch_many(ctx, object_type, handles, cap):
    from .evidence import _fetch_many as impl

    return await impl(ctx, object_type, handles, cap)


def _is_thin_record(record):
    from .evidence import _is_thin_record as impl

    return impl(record)


def _source_summary(source):
    from .evidence import _source_summary as impl

    return impl(source)


def _confidence_label(value):
    from .evidence import _confidence_label as impl

    return impl(value)


def _name_display(name):
    from .evidence import _name_display as impl

    return impl(name)


async def _resolve_private_refs(ctx, records, policy, budget):
    if budget is None:
        return await resolve_private_references(ctx, records, policy), True
    from .privacy_mode import resolve_private_references_budgeted

    return await resolve_private_references_budgeted(ctx, records, policy, budget)


async def _resolve_living(ctx, handle, policy, budget):
    if budget is None:
        return await resolve_living_status(ctx, handle, policy)
    from .privacy_mode import resolve_living_status_budgeted

    living, info, _complete = await resolve_living_status_budgeted(
        ctx, handle, policy, budget
    )
    return living, info


async def _budgeted_call(budget, awaitable):
    if budget is None:
        return await awaitable
    from .privacy_mode import _await_with_budget

    return await _await_with_budget(budget, awaitable)


def _budget_spend(budget) -> bool:
    return budget is None or budget.spend()


async def _fetch_many_budgeted(
    ctx: Context,
    object_type: str,
    handles: Any,
    cap: int,
    budget: Any | None,
) -> tuple[list[dict[str, Any]], bool, list[str]]:
    """Budget-aware copy of evidence._fetch_many."""

    if budget is None:
        return await _fetch_many(ctx, object_type, handles, cap)
    ordered = _dedupe(
        handle for handle in handles if isinstance(handle, str) and handle
    )
    truncated = len(ordered) > cap
    requested = ordered[:cap]
    items: list[dict[str, Any]] = []
    thin_handles: list[str] = []
    for start in range(0, len(requested), 100):
        chunk = requested[start : start + 100]
        if not _budget_spend(budget):
            truncated = True
            break
        try:
            payload = await _budgeted_call(
                budget,
                client(ctx).get_list(
                    f"/api/{OBJECT_PATHS[object_type]}/",
                    params={
                        "handles": ",".join(chunk),
                        "page": 1,
                        "pagesize": len(chunk),
                        "strip": "true",
                    },
                ),
            )
        except Exception:
            payload = None
        batch = payload.get("items") if isinstance(payload, dict) else None
        if isinstance(batch, list):
            for item in batch:
                if not isinstance(item, dict):
                    continue
                handle = item.get("handle")
                if not isinstance(handle, str) or not handle:
                    continue
                if _is_thin_record(item):
                    # The list endpoint returned only an identity/privacy
                    # projection. Fetch the full record before using it.
                    thin_handles.append(handle)
                    continue
                items.append(item)
    for handle in dict.fromkeys(thin_handles):
        if not _budget_spend(budget):
            truncated = True
            break
        try:
            item = await _budgeted_call(
                budget,
                client(ctx).get_json(
                    f"/api/{OBJECT_PATHS[object_type]}/{quote(handle, safe='')}",
                    params={"strip": "true"},
                ),
            )
        except Exception:
            continue
        if isinstance(item, dict):
            items.append(item)
    returned = {
        str(item["handle"]) for item in items if isinstance(item.get("handle"), str)
    }
    missing = [handle for handle in requested if handle not in returned]
    return items, truncated or bool(missing), missing


def _policy_payload(policy: PrivacyPolicy) -> dict[str, Any]:
    return {
        "include_private": policy.include_private,
        "living": policy.living,
        "years_after_death": policy.years_after_death,
    }


def _new_privacy_summary(policy: PrivacyPolicy) -> dict[str, Any]:
    return {
        "policy": _policy_payload(policy),
        "anchor_excluded": False,
        "anchor_exclusion_reason": None,
        "omitted": [],
        "redacted": [],
        "unknown_living": 0,
        "warnings": [],
    }


def _add_omission(
    privacy: dict[str, Any],
    object_type: str,
    record: dict[str, Any] | None,
    *,
    handle: Any = None,
    gramps_id: Any = None,
    reason: str,
) -> None:
    entry = {
        "object_type": object_type,
        "handle": (record or {}).get("handle") or handle,
        "gramps_id": (record or {}).get("gramps_id") or gramps_id,
        "reason": reason,
    }
    if entry["handle"] and entry not in privacy["omitted"]:
        privacy["omitted"].append(entry)


def _add_redaction(
    privacy: dict[str, Any],
    object_type: str,
    record: dict[str, Any] | None,
    action: str,
    *,
    handle: Any = None,
    gramps_id: Any = None,
) -> None:
    entry = {
        "object_type": object_type,
        "handle": (record or {}).get("handle") or handle,
        "gramps_id": (record or {}).get("gramps_id") or gramps_id,
        "action": action,
    }
    if entry["handle"] and entry not in privacy["redacted"]:
        privacy["redacted"].append(entry)


def _is_private(record: dict[str, Any] | None, policy: PrivacyPolicy) -> bool:
    return (
        not policy.include_private
        and isinstance(record, dict)
        and record.get("private") is True
    )


def _excluded_bundle(
    result: dict[str, Any],
    privacy: dict[str, Any],
    reason: str,
) -> dict[str, Any]:
    privacy["anchor_excluded"] = True
    privacy["anchor_exclusion_reason"] = reason
    result["privacy"] = privacy
    result["anchor_excluded"] = True
    result["gaps_suppressed"] = True
    result["facts"] = []
    result["citations"] = []
    result["citation_map"] = {}
    result["sources"] = []
    result["notes"] = []
    result["media"] = []
    result["event_infos"] = []
    result["family_event_infos"] = []
    result["families"] = []
    result["parent_families"] = []
    result["place_map"] = {}
    result["events_complete"] = False
    result["place_complete"] = False
    if "person" in result:
        person = result["person"]
        result["person"] = {
            "handle": person.get("handle"),
            "gramps_id": person.get("gramps_id"),
        }
        result["person_summary"] = {
            "handle": person.get("handle"),
            "gramps_id": person.get("gramps_id"),
            "name": None,
        }
    else:
        obj = result.get("object") or {}
        result["object"] = {
            "handle": obj.get("handle"),
            "gramps_id": obj.get("gramps_id"),
        }
    return result


def _filter_missing_handles(
    missing: dict[str, list[str]], private_handles: set[str]
) -> dict[str, list[str]]:
    filtered: dict[str, list[str]] = {}
    for key, handles in (missing or {}).items():
        kept = [
            handle
            for handle in handles
            if isinstance(handle, str) and handle not in private_handles
        ]
        if kept:
            filtered[key] = _dedupe(kept)
    return filtered


async def _confirmed_public_or_missing(
    ctx: Context,
    missing_by_type: dict[str, list[str]],
    policy: PrivacyPolicy,
    budget: Any | None = None,
) -> set[str]:
    """Return handles proven public or absent, not merely unresolved.

    ``resolve_private_references`` intentionally fails closed, so a handle
    can be both absent from a bulk fetch and marked private. Only handles
    that are positively public or positively absent (404) may be removed
    from the private set; lookup failures stay private.
    """

    confirmed: set[str] = set()
    if policy.include_private:
        return confirmed
    for object_type, handles in missing_by_type.items():
        path = OBJECT_PATHS.get(object_type)
        if not path:
            continue
        ordered = _dedupe(
            handle for handle in handles if isinstance(handle, str) and handle
        )
        for start in range(0, len(ordered), 100):
            chunk = ordered[start : start + 100]
            if not _budget_spend(budget):
                continue
            try:
                payload = await _budgeted_call(
                    budget,
                    client(ctx).get_list(
                        f"/api/{path}/",
                        params={
                            "handles": ",".join(chunk),
                            "keys": "handle,private",
                            "page": 1,
                            "pagesize": len(chunk),
                            "strip": "true",
                        },
                    ),
                )
            except Exception:
                continue
            items = payload.get("items")
            if not isinstance(items, list):
                continue
            found: set[str] = set()
            for item in items:
                if not isinstance(item, dict):
                    continue
                handle = item.get("handle")
                if not isinstance(handle, str) or not handle:
                    continue
                found.add(handle)
                if item.get("private") is not True:
                    confirmed.add(handle)
            for handle in chunk:
                if handle in found:
                    continue
                if not _budget_spend(budget):
                    continue
                try:
                    item = await _budgeted_call(
                        budget,
                        client(ctx).get_json(
                            f"/api/{path}/{quote(handle, safe='')}",
                            params={
                                "keys": "handle,private",
                                "strip": "true",
                            },
                        ),
                    )
                except GrampsApiError as exc:
                    if exc.status_code == 404:
                        confirmed.add(handle)
                    continue
                except Exception:
                    continue
                if not isinstance(item, dict):
                    continue
                if item.get("private") is not True:
                    confirmed.add(handle)
    return confirmed


async def _filter_bundle_for_privacy(
    ctx: Context,
    bundle: dict[str, Any],
    policy: PrivacyPolicy,
    *,
    include_family: bool = True,
    strict: bool = False,
    budget: Any | None = None,
) -> dict[str, Any]:
    """Return a copy of an evidence bundle with private data removed.

    The filter mirrors the evidence module's fact-key indexing so private
    nested entries and private references cannot reappear as claims,
    conflicts, research gaps, or questions. Unresolvable references fail
    closed, matching :func:`redact_record`.

    ``strict`` additionally omits people whose living status cannot be
    verified, even when the configured living mode would otherwise show a
    name.
    """

    privacy = _new_privacy_summary(policy)
    privacy["warnings"].append(
        "Free-text notes and research logs are not semantically redacted."
    )
    result = dict(bundle)
    result["privacy"] = privacy
    result["anchor_excluded"] = False
    result["living"] = None
    result["living_known"] = False
    result["living_restricted"] = False
    result["gaps_suppressed"] = False
    result["related_people"] = {}

    is_person = "person" in bundle
    anchor = bundle["person"] if is_person else bundle["object"]
    anchor_handle = str(anchor.get("handle") or "")
    anchor_type = "person" if is_person else "family"

    if _is_private(anchor, policy):
        _add_omission(privacy, anchor_type, anchor, reason="private")
        return _excluded_bundle(result, privacy, "private")

    living: bool | None = None
    living_restricted = False
    if is_person:
        living, living_info = await _resolve_living(ctx, anchor_handle, policy, budget)
        result["living"] = living
        result["living_known"] = bool(living_info.get("known"))
        if strict and policy.living != "include_all" and living is None:
            _add_omission(
                privacy,
                "person",
                anchor,
                reason="living_unknown",
            )
            return _excluded_bundle(result, privacy, "living")
        if policy.living != "include_all" and living is not False:
            # Unknown living status fails closed, matching redact_record.
            if policy.living == "exclude_all":
                _add_omission(
                    privacy,
                    "person",
                    anchor,
                    reason="living" if living else "living_unknown",
                )
                return _excluded_bundle(result, privacy, "living")
            living_restricted = True
        result["living_restricted"] = living_restricted

    families = list(bundle.get("families") or [])
    parent_families = list(bundle.get("parent_families") or [])
    event_infos = list(bundle.get("event_infos") or [])
    family_event_infos = list(bundle.get("family_event_infos") or [])

    event_handles = _dedupe(
        str(info.get("handle"))
        for info in [*event_infos, *family_event_infos]
        if isinstance(info.get("handle"), str)
    )
    try:
        raw_events, events_truncated, events_missing = await _fetch_many_budgeted(
            ctx,
            "event",
            event_handles,
            max(len(event_handles), 1),
            budget,
        )
    except Exception:
        raw_events, events_truncated, events_missing = [], True, []
    raw_event_map = {
        str(event.get("handle")): event
        for event in raw_events
        if isinstance(event.get("handle"), str)
    }

    citation_handles = [
        handle for handle in bundle.get("citation_map", {}) if isinstance(handle, str)
    ]
    try:
        (
            raw_citations,
            citations_truncated,
            citations_missing,
        ) = await _fetch_many_budgeted(
            ctx,
            "citation",
            citation_handles,
            max(len(citation_handles), 1),
            budget,
        )
    except Exception:
        raw_citations, citations_truncated, citations_missing = [], True, []
    raw_citation_map = {
        str(citation.get("handle")): citation
        for citation in raw_citations
        if isinstance(citation.get("handle"), str)
    }

    source_handles = _dedupe(
        citation.get("source_handle")
        for citation in bundle.get("citations") or []
        if isinstance(citation.get("source_handle"), str)
        and citation.get("source_handle")
    )
    try:
        raw_sources, sources_truncated, sources_missing = await _fetch_many_budgeted(
            ctx,
            "source",
            source_handles,
            max(len(source_handles), 1),
            budget,
        )
    except Exception:
        raw_sources, sources_truncated, sources_missing = [], True, []
    raw_source_map = {
        str(source.get("handle")): source
        for source in raw_sources
        if isinstance(source.get("handle"), str)
    }

    places = dict(bundle.get("place_map") or {})
    notes = list(bundle.get("notes") or [])
    media = list(bundle.get("media") or [])

    records_for_references: list[dict[str, Any]] = [
        anchor,
        *families,
        *parent_families,
        *raw_events,
        *places.values(),
        *raw_citations,
        *raw_sources,
        *notes,
        *media,
    ]
    private_handles, references_complete = await _resolve_private_refs(
        ctx, records_for_references, policy, budget
    )
    if not references_complete:
        privacy["warnings"].append(
            "Privacy reference lookups were incomplete; unresolved "
            "references were removed."
        )
    # ``resolve_private_references`` fails closed for unresolvable handles.
    # A handle can be both absent from a bulk fetch and genuinely private, so
    # only remove it from the private set when a direct check proves it is
    # public or absent (404). Lookup failures remain private.
    missing_by_type: dict[str, list[str]] = {
        key: list(value) for key, value in (bundle.get("missing") or {}).items()
    }
    for object_type, values in (
        ("event", events_missing),
        ("citation", citations_missing),
        ("source", sources_missing),
    ):
        if values:
            missing_by_type.setdefault(object_type, []).extend(values)
    confirmed_public_or_missing = await _confirmed_public_or_missing(
        ctx, missing_by_type, policy, budget
    )
    private_handles.difference_update(confirmed_public_or_missing)

    private_fact_keys: set[str] = set()
    private_citation_handles: set[str] = set()
    dropped_family_handles: set[str] = set()
    events_removed = False
    places_removed = False
    parent_data_complete = True

    # Private person-level nested entries.
    name_private = False
    if is_person:
        primary_name = anchor.get("primary_name")
        name_private = _is_private(primary_name, policy)
        for position, name in enumerate(anchor.get("alternate_names") or []):
            if _is_private(name, policy):
                private_fact_keys.add(f"name:alternate:{position}")
        for key, prefix in (
            ("attribute_list", "attribute"),
            ("address_list", "address"),
            ("lds_ord_list", "lds"),
            ("person_ref_list", "association"),
            ("media_list", "media"),
        ):
            for position, item in enumerate(anchor.get(key) or []):
                if _is_private(item, policy):
                    private_fact_keys.add(f"{prefix}:{position}")
        for ref in anchor.get("event_ref_list") or []:
            if not isinstance(ref, dict):
                continue
            ref_handle = ref.get("ref")
            if _is_private(ref, policy) or (
                isinstance(ref_handle, str) and ref_handle in private_handles
            ):
                if isinstance(ref_handle, str):
                    private_fact_keys.add(f"event:{ref_handle}")
                    events_removed = True

    def filter_family(family: dict[str, Any]) -> dict[str, Any] | None:
        family_handle = family.get("handle")
        if not isinstance(family_handle, str) or not family_handle:
            return None
        if family_handle in private_handles or _is_private(family, policy):
            _add_omission(privacy, "family", family, reason="private")
            dropped_family_handles.add(family_handle)
            # Facts for a private family must not survive through the
            # person's own family/child/event fact keys.
            private_fact_keys.add(f"family:{family_handle}")
            for key, prefix in (
                ("attribute_list", "attribute"),
                ("lds_ord_list", "lds"),
                ("media_list", "media"),
            ):
                for position, _item in enumerate(family.get(key) or []):
                    private_fact_keys.add(f"{prefix}:{position}")
            for ref in family.get("event_ref_list") or []:
                if isinstance(ref, dict) and isinstance(ref.get("ref"), str):
                    private_fact_keys.add(f"event:{ref['ref']}")
            for ref in family.get("child_ref_list") or []:
                if isinstance(ref, dict) and isinstance(ref.get("ref"), str):
                    private_fact_keys.add(f"child:{family_handle}:{ref['ref']}")
            return None
        copied = dict(family)
        removed_entries = False
        for key, prefix in (
            ("attribute_list", "attribute"),
            ("lds_ord_list", "lds"),
            ("media_list", "media"),
        ):
            kept_items = []
            for position, item in enumerate(family.get(key) or []):
                if _is_private(item, policy):
                    private_fact_keys.add(f"{prefix}:{position}")
                    removed_entries = True
                    continue
                kept_items.append(item)
            copied[key] = kept_items
        kept_event_refs = []
        for ref in family.get("event_ref_list") or []:
            if not isinstance(ref, dict):
                kept_event_refs.append(ref)
                continue
            ref_handle = ref.get("ref")
            if _is_private(ref, policy) or (
                isinstance(ref_handle, str) and ref_handle in private_handles
            ):
                if isinstance(ref_handle, str):
                    private_fact_keys.add(f"event:{ref_handle}")
                removed_entries = True
                continue
            kept_event_refs.append(ref)
        copied["event_ref_list"] = kept_event_refs
        kept_child_refs = []
        for ref in family.get("child_ref_list") or []:
            if not isinstance(ref, dict):
                kept_child_refs.append(ref)
                continue
            ref_handle = ref.get("ref")
            if _is_private(ref, policy) or (
                isinstance(ref_handle, str) and ref_handle in private_handles
            ):
                if isinstance(ref_handle, str):
                    private_fact_keys.add(f"child:{family_handle}:{ref_handle}")
                removed_entries = True
                continue
            kept_child_refs.append(ref)
        copied["child_ref_list"] = kept_child_refs
        copied["citation_list"] = [
            handle
            for handle in family.get("citation_list") or []
            if handle not in private_handles
        ]
        if removed_entries:
            _add_redaction(
                privacy,
                "family",
                family,
                "remove_private_entries",
            )
        return copied

    filtered_anchor_family: dict[str, Any] | None = None
    if not is_person:
        filtered_anchor_family = filter_family(anchor)
        if filtered_anchor_family is None:
            return _excluded_bundle(result, privacy, "private")
    filtered_families = [
        filtered
        for family in families
        if (filtered := filter_family(family)) is not None
    ]
    filtered_parent_families = [
        filtered
        for family in parent_families
        if (filtered := filter_family(family)) is not None
    ]
    for family in parent_families:
        family_handle = family.get("handle")
        if not isinstance(family_handle, str):
            continue
        if family_handle in dropped_family_handles:
            private_fact_keys.add(f"parent_family:{family_handle}")
            parent_data_complete = False
            continue
        for ref in family.get("child_ref_list") or []:
            if not isinstance(ref, dict) or ref.get("ref") != anchor_handle:
                continue
            if _is_private(ref, policy) or (
                isinstance(ref.get("ref"), str) and ref.get("ref") in private_handles
            ):
                private_fact_keys.add(f"parent_family:{family_handle}")
                parent_data_complete = False
    if is_person and include_family:
        surviving_parent_handles = {
            family.get("handle")
            for family in filtered_parent_families
            if isinstance(family.get("handle"), str)
        }
        if set(anchor.get("parent_family_list") or []) - surviving_parent_handles:
            parent_data_complete = False

    filtered_place_map: dict[str, dict[str, Any]] = {}
    for place_handle, place in places.items():
        if place_handle in private_handles or _is_private(place, policy):
            _add_omission(privacy, "place", place, reason="private")
            places_removed = True
            continue
        filtered_place_map[place_handle] = place

    def filter_event_info(info: dict[str, Any]) -> dict[str, Any] | None:
        nonlocal events_removed, places_removed
        event_handle = info.get("handle")
        if not isinstance(event_handle, str) or not event_handle:
            return None
        raw_event = raw_event_map.get(event_handle)
        if (
            f"event:{event_handle}" in private_fact_keys
            or event_handle in private_handles
            or _is_private(raw_event, policy)
        ):
            _add_omission(
                privacy,
                "event",
                raw_event,
                handle=event_handle,
                gramps_id=info.get("gramps_id"),
                reason="private",
            )
            events_removed = True
            return None
        if raw_event is None:
            _add_omission(
                privacy,
                "event",
                None,
                handle=event_handle,
                gramps_id=info.get("gramps_id"),
                reason="missing",
            )
            events_removed = True
            return None
        filtered = dict(info)
        place_handle = filtered.get("place_handle")
        if isinstance(place_handle, str) and place_handle:
            if (
                place_handle in private_handles
                or place_handle not in filtered_place_map
            ):
                if place_handle in private_handles or _is_private(
                    places.get(place_handle), policy
                ):
                    filtered["place_status"] = "private"
                    filtered["place_value"] = None
                    filtered["place_details"] = None
                    filtered["place_complete"] = False
                    places_removed = True
                else:
                    filtered["place_status"] = filtered.get("place_status") or "missing"
                    filtered["place_complete"] = False
        return filtered

    filtered_event_infos = [
        filtered
        for info in event_infos
        if (filtered := filter_event_info(info)) is not None
    ]
    filtered_family_event_infos = []
    for info in family_event_infos:
        family_handle = info.get("family_handle")
        if family_handle in dropped_family_handles:
            continue
        filtered = filter_event_info(info)
        if filtered is not None:
            filtered_family_event_infos.append(filtered)

    # Private citations and sources.
    filtered_citations: list[dict[str, Any]] = []
    filtered_citation_map: dict[str, dict[str, Any]] = {}
    for citation in bundle.get("citations") or []:
        citation_handle = citation.get("citation_handle")
        if not isinstance(citation_handle, str) or not citation_handle:
            continue
        raw_citation = raw_citation_map.get(citation_handle)
        if citation_handle in private_handles or _is_private(raw_citation, policy):
            _add_omission(
                privacy,
                "citation",
                raw_citation,
                handle=citation_handle,
                gramps_id=citation.get("citation_gramps_id"),
                reason="private",
            )
            private_citation_handles.add(citation_handle)
            continue
        if raw_citation is None:
            _add_omission(
                privacy,
                "citation",
                None,
                handle=citation_handle,
                gramps_id=citation.get("citation_gramps_id"),
                reason="missing",
            )
            continue
        copied = dict(citation)
        source_handle = copied.get("source_handle")
        if isinstance(source_handle, str) and source_handle:
            raw_source = raw_source_map.get(source_handle)
            if source_handle in private_handles or (
                raw_source is not None and _is_private(raw_source, policy)
            ):
                copied["source_handle"] = None
                copied["source"] = None
                copied["source_status"] = "missing"
                copied["_source_removed_private"] = True
        filtered_citations.append(copied)
        filtered_citation_map[citation_handle] = copied

    filtered_sources: list[dict[str, Any]] = []
    for summary in bundle.get("sources") or []:
        source_handle = summary.get("handle")
        if not isinstance(source_handle, str) or not source_handle:
            continue
        raw_source = raw_source_map.get(source_handle)
        if source_handle in private_handles or _is_private(raw_source, policy):
            _add_omission(
                privacy,
                "source",
                raw_source,
                handle=source_handle,
                gramps_id=summary.get("gramps_id"),
                reason="private",
            )
            continue
        # The bundle already fetched this source. A failed privacy re-fetch
        # must not turn a known record into a private one.
        source_summary = (
            _source_summary(raw_source) if raw_source is not None else dict(summary)
        )
        source_summary["repository_handles"] = [
            handle
            for handle in source_summary.get("repository_handles") or []
            if handle not in private_handles
        ]
        filtered_sources.append(source_summary)

    filtered_notes = []
    for note in notes:
        if note.get("handle") in private_handles or _is_private(note, policy):
            _add_omission(privacy, "note", note, reason="private")
            continue
        filtered_notes.append(note)
    filtered_media = []
    for item in media:
        if item.get("handle") in private_handles or _is_private(item, policy):
            _add_omission(privacy, "media", item, reason="private")
            continue
        filtered_media.append(item)

    # Facts: mirror the evidence fact-key indexing and drop private
    # contributors conservatively.
    filtered_facts: list[dict[str, Any]] = []
    for fact in bundle.get("facts") or []:
        fact_key = str(fact.get("fact_key") or "")
        if fact_key in private_fact_keys:
            continue
        copied = dict(fact)
        if name_private and fact_key in {"person", "name:primary"}:
            copied["value"] = PRIVATE_NAME
        direct_original = list(copied.get("direct_citations") or [])
        inherited_original = list(copied.get("inherited_citations") or [])
        used_inherited = bool(inherited_original) and copied.get(
            "citation_count"
        ) == len(copied.get("citations") or [])

        def filtered_citation(
            citation: dict[str, Any],
        ) -> dict[str, Any] | None:
            handle = citation.get("citation_handle")
            if isinstance(handle, str) and handle in filtered_citation_map:
                return filtered_citation_map[handle]
            return None

        direct = [
            filtered_copy
            for citation in direct_original
            if (filtered_copy := filtered_citation(citation)) is not None
        ]
        inherited = [
            filtered_copy
            for citation in inherited_original
            if (filtered_copy := filtered_citation(citation)) is not None
        ]
        relevant_original = [
            *direct_original,
            *(inherited_original if used_inherited else []),
        ]
        removed_private_citation = any(
            c.get("citation_handle") in private_citation_handles
            or c.get("citation_handle") in private_handles
            for c in relevant_original
        )
        if not removed_private_citation:
            removed_private_citation = any(
                handle in private_citation_handles or handle in private_handles
                for handle in [
                    *(copied.get("direct_citation_handles") or []),
                    *(
                        (copied.get("inherited_citation_handles") or [])
                        if used_inherited
                        else []
                    ),
                ]
            )
        copied["direct_citations"] = direct
        copied["inherited_citations"] = inherited
        copied["citations"] = [*direct, *inherited]
        copied["direct_citation_handles"] = [
            c.get("citation_handle")
            for c in direct
            if isinstance(c.get("citation_handle"), str)
        ]
        copied["inherited_citation_handles"] = [
            c.get("citation_handle")
            for c in inherited
            if isinstance(c.get("citation_handle"), str)
        ]
        copied["citation_handles"] = _dedupe(
            [
                *copied["direct_citation_handles"],
                *copied["inherited_citation_handles"],
            ]
        )
        status_citations = [*direct, *inherited] if used_inherited else direct
        supporting = [
            citation
            for citation in status_citations
            if not citation.get("_source_removed_private")
        ]
        source_removed = any(
            citation.get("_source_removed_private") for citation in status_citations
        )
        if not copied.get("requires_citation"):
            evidence_status = "not_applicable"
        elif supporting:
            evidence_status = "cited"
        elif removed_private_citation or source_removed:
            evidence_status = "unknown"
        elif (
            copied.get("citations_truncated")
            or copied.get("evidence_status") == "unknown"
        ):
            evidence_status = "unknown"
        else:
            evidence_status = "uncited"
        copied["evidence_status"] = evidence_status
        copied["citation_count"] = len(status_citations)
        copied["direct_citation_count"] = len(direct)
        copied["inherited_citation_count"] = len(inherited)
        copied["missing_citation_handles"] = [
            handle
            for handle in copied.get("missing_citation_handles") or []
            if handle not in private_handles
        ]
        copied["direct_missing_citation_handles"] = [
            handle
            for handle in copied.get("direct_missing_citation_handles") or []
            if handle not in private_handles
        ]
        copied["inherited_missing_citation_handles"] = [
            handle
            for handle in copied.get("inherited_missing_citation_handles") or []
            if handle not in private_handles
        ]
        source_handles_for_fact = _dedupe(
            citation.get("source_handle")
            for citation in status_citations
            if isinstance(citation.get("source_handle"), str)
            and citation.get("source_handle")
        )
        copied["source_handles"] = source_handles_for_fact
        copied["source_count"] = len(source_handles_for_fact)
        copied["direct_source_handles"] = [
            citation.get("source_handle")
            for citation in direct
            if isinstance(citation.get("source_handle"), str)
            and citation.get("source_handle")
        ]
        copied["inherited_source_handles"] = [
            citation.get("source_handle")
            for citation in inherited
            if isinstance(citation.get("source_handle"), str)
            and citation.get("source_handle")
        ]
        confidences: list[int] = []
        for citation in supporting:
            raw_confidence = citation.get("confidence")
            if isinstance(raw_confidence, int) and not isinstance(raw_confidence, bool):
                confidences.append(raw_confidence)
        confidence = max(confidences) if confidences else None
        copied["confidence"] = confidence
        copied["confidence_label"] = _confidence_label(confidence)
        if fact_key.startswith("event:"):
            event_handle = fact_key[len("event:") :]
            if event_handle in private_handles:
                continue
            info = next(
                (
                    item
                    for item in [*filtered_event_infos, *filtered_family_event_infos]
                    if item.get("fact_key") == fact_key
                ),
                None,
            )
            if info is None:
                # The event was removed or could not be privacy-checked.
                continue
            copied["value"] = _event_info_value(info)
            copied["place_status"] = info.get("place_status")
            copied["place_complete"] = info.get("place_complete", True)
        filtered_facts.append(copied)

    if living_restricted:
        allowed = {"person", "name:primary", "gender"}
        filtered_facts = [
            fact for fact in filtered_facts if fact.get("fact_key") in allowed
        ]
        redacted_for_name = redact_record(
            anchor,
            "person",
            policy,
            living=living,
            private_handles=private_handles,
            preserve_family_refs=True,
        )
        redacted_name = _name_display((redacted_for_name or {}).get("primary_name"))
        for fact in filtered_facts:
            if fact.get("fact_key") in {"person", "name:primary"}:
                fact["value"] = redacted_name
        filtered_event_infos = []
        filtered_family_event_infos = []
        result["gaps_suppressed"] = True
        privacy["warnings"].append(
            "Living-person records are restricted by policy; claims are "
            "limited to fields that survive redaction."
        )

    # Related people (parents, spouses, children, associations).
    related_handles: list[str] = []
    if is_person:
        for family in [*filtered_families, *filtered_parent_families]:
            for key in ("father_handle", "mother_handle"):
                value = family.get(key)
                if isinstance(value, str) and value:
                    related_handles.append(value)
            for ref in family.get("child_ref_list") or []:
                if isinstance(ref, dict) and isinstance(ref.get("ref"), str):
                    related_handles.append(ref["ref"])
        for ref in anchor.get("person_ref_list") or []:
            if isinstance(ref, dict) and isinstance(ref.get("ref"), str):
                related_handles.append(ref["ref"])
    else:
        for key in ("father_handle", "mother_handle"):
            value = anchor.get(key)
            if isinstance(value, str) and value:
                related_handles.append(value)
        for ref in anchor.get("child_ref_list") or []:
            if isinstance(ref, dict) and isinstance(ref.get("ref"), str):
                related_handles.append(ref["ref"])
    related_handles = [
        handle for handle in _dedupe(related_handles) if handle != anchor_handle
    ]
    related_people: dict[str, dict[str, Any]] = {}
    if related_handles:
        try:
            people, related_truncated, related_missing = await _fetch_many_budgeted(
                ctx,
                "person",
                related_handles,
                MAX_RELATED_PEOPLE,
                budget,
            )
        except Exception:
            people, related_truncated, related_missing = [], True, []
        if related_truncated or related_missing:
            result["truncated"] = True
            privacy["warnings"].append(
                "Related-person lookups were capped or incomplete."
            )
        for person in people:
            person_handle = person.get("handle")
            if not isinstance(person_handle, str) or not person_handle:
                continue
            if person_handle in private_handles or _is_private(person, policy):
                _add_omission(privacy, "person", person, reason="private")
                continue
            person_living: bool | None = None
            person_living_known = False
            if policy.living != "include_all":
                person_living, person_info = await _resolve_living(
                    ctx, person_handle, policy, budget
                )
                person_living_known = bool(person_info.get("known"))
                if person_living is None:
                    privacy["unknown_living"] += 1
                    if strict:
                        _add_omission(
                            privacy,
                            "person",
                            person,
                            reason="living_unknown",
                        )
                        continue
            redacted_person = redact_record(
                person,
                "person",
                policy,
                living=person_living,
                private_handles=private_handles,
                preserve_family_refs=True,
            )
            if redacted_person is None:
                _add_omission(
                    privacy,
                    "person",
                    person,
                    reason="living" if person_living else "living_unknown",
                )
                continue
            related_people[person_handle] = {
                "handle": person_handle,
                "gramps_id": redacted_person.get("gramps_id"),
                "name": _name_display(redacted_person.get("primary_name")),
                "living": person_living,
                "living_known": person_living_known,
                "record": redacted_person,
            }
        for person_handle in related_missing:
            _add_omission(
                privacy,
                "person",
                None,
                handle=person_handle,
                reason="private",
            )

    redacted_anchor = anchor
    if is_person:
        redacted_anchor = redact_record(
            anchor,
            "person",
            policy,
            living=living,
            private_handles=private_handles,
            preserve_family_refs=True,
        )
        if redacted_anchor is None:
            _add_omission(
                privacy,
                "person",
                anchor,
                reason="living" if living else "living_unknown",
            )
            return _excluded_bundle(result, privacy, "living")
    else:
        redacted_anchor = redact_record(
            filtered_anchor_family or anchor,
            "family",
            policy,
            private_handles=private_handles,
        )
        if redacted_anchor is None:
            _add_omission(privacy, "family", anchor, reason="private")
            return _excluded_bundle(result, privacy, "private")

    private_entries = 0 if policy.include_private else _count_private_entries(anchor)
    private_references = _count_private_references(anchor, private_handles)
    action = classify_redaction(
        private_record=False,
        redacted_record=redacted_anchor,
        living_restricted=living_restricted,
        private_name=(
            is_person
            and _primary_name_is_private(anchor)
            and not policy.include_private
        ),
        private_entries=private_entries,
        private_references=private_references,
    )
    if action != "include":
        _add_redaction(privacy, anchor_type, anchor, action)

    result["person" if is_person else "object"] = redacted_anchor
    if is_person:
        result["person_summary"] = {
            "handle": redacted_anchor.get("handle") or anchor_handle,
            "gramps_id": redacted_anchor.get("gramps_id"),
            "name": _name_display(redacted_anchor.get("primary_name")),
        }
    result["families"] = filtered_families
    result["parent_families"] = filtered_parent_families
    result["event_infos"] = filtered_event_infos
    result["family_event_infos"] = filtered_family_event_infos
    result["citations"] = filtered_citations
    result["citation_map"] = filtered_citation_map
    result["sources"] = filtered_sources
    result["notes"] = filtered_notes
    result["media"] = filtered_media
    result["place_map"] = filtered_place_map
    omitted_related = set(related_handles) - set(related_people)
    if omitted_related:
        kept_facts: list[dict[str, Any]] = []
        for fact in filtered_facts:
            fact_key = str(fact.get("fact_key") or "")
            value = str(fact.get("value") or "")
            if fact_key.startswith("child:") and value in omitted_related:
                continue
            if fact_key.startswith("association:") and value in omitted_related:
                continue
            if fact_key.startswith("parent_family:"):
                parent_handles = [
                    part.strip() for part in value.split("/") if part.strip()
                ]
                if any(handle in omitted_related for handle in parent_handles):
                    continue
            kept_facts.append(fact)
        filtered_facts = kept_facts
    result["facts"] = filtered_facts
    result["related_people"] = related_people
    result["omitted_related_handles"] = omitted_related
    result["private_handles"] = private_handles
    result["events_complete"] = bool(bundle.get("events_complete")) and not (
        events_removed
    )
    result["place_complete"] = not places_removed
    result["parent_data_complete"] = parent_data_complete
    result["missing"] = _filter_missing_handles(
        bundle.get("missing") or {}, private_handles
    )
    result["truncated"] = bool(
        bundle.get("truncated")
        or events_truncated
        or citations_truncated
        or sources_truncated
    )
    return result


def _event_info_value(info: dict[str, Any]) -> str:
    """Rebuild an event fact value after privacy filtering."""

    bits: list[str] = []
    if info.get("date_value"):
        bits.append(str(info["date_value"]))
    if info.get("place_status") == "fetched" and info.get("place_value"):
        bits.append(str(info["place_value"]))
    return ", ".join(bits)


filter_bundle_for_privacy = _filter_bundle_for_privacy

# Public aliases for the small private helpers, so the integration phase can
# reuse the exact same bundle semantics without importing research_assistant.
policy_payload = _policy_payload
new_privacy_summary = _new_privacy_summary
add_omission = _add_omission
add_redaction = _add_redaction
is_private = _is_private
excluded_bundle = _excluded_bundle
filter_missing_handles = _filter_missing_handles
confirmed_public_or_missing = _confirmed_public_or_missing
event_info_value = _event_info_value

__all__ = [
    "MAX_RELATED_PEOPLE",
    "add_omission",
    "add_redaction",
    "confirmed_public_or_missing",
    "event_info_value",
    "excluded_bundle",
    "filter_bundle_for_privacy",
    "filter_missing_handles",
    "is_private",
    "new_privacy_summary",
    "policy_payload",
]

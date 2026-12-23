from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Annotated, Any, Iterable, Literal
from urllib.parse import quote

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from .client import GrampsApiError
from .evidence import (
    FAMILY_CONFLICT_TYPES,
    PERSON_CONFLICT_TYPES,
    _collect_research_entries,
    _confidence_label,
    _conflicts_for_group,
    _date_display,
    _date_ordinal,
    _dedupe,
    _family_bundle,
    _fetch_many,
    _fetch_one,
    _name_display,
    _person_bundle,
    _place_label,
    _research_gaps,
    _source_summary,
    gramps_list_research_logs,
)
from .privacy import (
    PRIVATE_NAME,
    PrivacyPolicy,
    _coerce_policy,
    _count_private_entries,
    _count_private_references,
    _primary_name_is_private,
    classify_redaction,
    gramps_get_privacy_summary,
    gramps_preview_redaction,
    redact_record,
    resolve_living_status,
    resolve_private_references,
)
from .quality import gramps_find_duplicate_people, gramps_find_uncited_records
from .semantic import gramps_semantic_search
from .shared import OBJECT_PATHS, Handle, SearchType, client
from .toolsets import tool_enabled

RESEARCH_SCHEMA_VERSION = "gramps-mcp.research-assistant/v1"

MAX_CLAIMS = 200
MAX_NARRATIVE_CHARS = 50_000
MAX_FAMILY_MEMBERS = 12
MAX_RELATED_PEOPLE = 50
MAX_ROUTER_HITS = 20
MAX_QUESTIONS = 50
MAX_RECOMMENDATIONS = 50
MAX_KNOWN_REPOSITORIES = 20

VITAL_EVENT_TYPES = frozenset({"birth", "death"})

RESEARCH_ASSISTANT_TOOL_NAMES = [
    "gramps_get_person_briefing",
    "gramps_get_family_group_sheet",
    "gramps_get_source_backed_biography",
    "gramps_suggest_research_questions",
    "gramps_recommend_next_records",
    "gramps_research_query",
]

RESEARCH_ASSISTANT_TITLES = {
    "gramps_get_person_briefing": "Get a person's research briefing",
    "gramps_get_family_group_sheet": "Get a family group sheet",
    "gramps_get_source_backed_biography": "Get a source-backed biography",
    "gramps_suggest_research_questions": "Suggest research questions",
    "gramps_recommend_next_records": "Recommend next records",
    "gramps_research_query": "Ask a natural-language research question",
}

_HANDLE_REF_SCHEMA = {
    "type": "object",
    "properties": {
        "object_type": {"type": "string"},
        "handle": {"type": "string"},
        "gramps_id": {"type": ["string", "null"]},
    },
    "required": ["object_type", "handle", "gramps_id"],
}
_CITATION_REF_SCHEMA = {
    "type": "object",
    "properties": {
        "citation_handle": {"type": "string"},
        "citation_gramps_id": {"type": ["string", "null"]},
        "page": {"type": ["string", "null"]},
        "confidence": {"type": ["integer", "null"]},
        "confidence_label": {"type": ["string", "null"]},
        "source_handle": {"type": ["string", "null"]},
        "source_title": {"type": ["string", "null"]},
        "source_status": {
            "type": "string",
            "enum": ["fetched", "missing", "truncated"],
        },
    },
    "required": ["citation_handle", "source_status"],
}
_CLAIM_SCHEMA = {
    "type": "object",
    "properties": {
        "claim_id": {"type": "string"},
        "kind": {"type": "string"},
        "text": {"type": "string"},
        "subject": _HANDLE_REF_SCHEMA,
        "fact_keys": {"type": "array", "items": {"type": "string"}},
        "related": {"type": "array", "items": _HANDLE_REF_SCHEMA},
        "citations": {"type": "array", "items": _CITATION_REF_SCHEMA},
        "citation_handles": {"type": "array", "items": {"type": "string"}},
        "source_handles": {"type": "array", "items": {"type": "string"}},
        "evidence_status": {
            "type": "string",
            "enum": ["cited", "uncited", "unknown", "not_applicable"],
        },
        "confidence": {"type": ["integer", "null"]},
        "confidence_label": {"type": ["string", "null"]},
        "certainty": {
            "type": "string",
            "enum": ["supported", "uncited", "conflicted", "unknown"],
        },
        "conflict_keys": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["claim_id", "kind", "text", "subject", "fact_keys"],
}
_NARRATIVE_SCHEMA = {
    "type": "object",
    "properties": {
        "format": {"type": "string", "enum": ["markdown"]},
        "citation_style": {"type": "string", "enum": ["footnotes", "handles"]},
        "text": {"type": "string"},
        "sections": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "heading": {"type": "string"},
                    "claim_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "text": {"type": "string"},
                },
                "required": ["heading", "claim_ids", "text"],
            },
        },
        "references": {"type": "array", "items": {"type": "object"}},
        "claims_used": {"type": "array", "items": {"type": "string"}},
        "claims_omitted": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "claim_id": {"type": "string"},
                    "reason": {"type": "string"},
                },
                "required": ["claim_id", "reason"],
            },
        },
    },
    "required": ["format", "citation_style", "text", "sections"],
}
_PRIVACY_SCHEMA = {
    "type": "object",
    "properties": {
        "policy": {"type": "object"},
        "anchor_excluded": {"type": "boolean"},
        "anchor_exclusion_reason": {"type": ["string", "null"]},
        "omitted": {"type": "array", "items": {"type": "object"}},
        "redacted": {"type": "array", "items": {"type": "object"}},
        "unknown_living": {"type": "integer"},
        "warnings": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["policy", "anchor_excluded", "omitted", "redacted"],
}
_ENVELOPE_PROPERTIES = {
    "schema": {"type": "string"},
    "generated_at": {"type": "string"},
    "privacy": _PRIVACY_SCHEMA,
    "warnings": {"type": "array", "items": {"type": "string"}},
    "truncated": {"type": "boolean"},
    "missing_handles": {"type": "object"},
}
_ENVELOPE_REQUIRED = [
    "schema",
    "generated_at",
    "privacy",
    "warnings",
    "truncated",
    "missing_handles",
]
_PERSON_SUMMARY_SCHEMA = {
    "type": "object",
    "properties": {
        "handle": {"type": "string"},
        "gramps_id": {"type": ["string", "null"]},
        "name": {"type": ["string", "null"]},
        "gender": {"type": ["string", "null"]},
        "living": {"type": ["boolean", "null"]},
        "living_known": {"type": "boolean"},
    },
    "required": ["handle", "gramps_id"],
}
_SOURCE_SUMMARY_SCHEMA = {
    "type": "object",
    "properties": {
        "handle": {"type": ["string", "null"]},
        "gramps_id": {"type": ["string", "null"]},
        "title": {"type": ["string", "null"]},
        "author": {"type": ["string", "null"]},
        "pubinfo": {"type": ["string", "null"]},
        "repository_handles": {"type": "array", "items": {"type": "string"}},
    },
}


def _response_schema(title: str, properties: dict[str, Any], required: list[str]):
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": title,
        "type": "object",
        "properties": {**_ENVELOPE_PROPERTIES, **properties},
        "required": [*_ENVELOPE_REQUIRED, *required],
    }


RESEARCH_SCHEMAS = {
    "gramps_get_person_briefing": _response_schema(
        "Person briefing",
        {
            "person": _PERSON_SUMMARY_SCHEMA,
            "summary": {"type": "object"},
            "claims": {"type": "array", "items": _CLAIM_SCHEMA},
            "conflicts": {"type": "array", "items": {"type": "object"}},
            "research_gaps": {"type": "array", "items": {"type": "object"}},
            "research_log": {"type": "object"},
            "narrative": {
                "anyOf": [_NARRATIVE_SCHEMA, {"type": "null"}],
            },
            "citations": {"type": "array", "items": _CITATION_REF_SCHEMA},
            "sources": {"type": "array", "items": _SOURCE_SUMMARY_SCHEMA},
        },
        ["person", "summary", "claims", "narrative", "citations", "sources"],
    ),
    "gramps_get_family_group_sheet": _response_schema(
        "Family group sheet",
        {
            "family": {"type": ["object", "null"]},
            "parents": {"type": "array", "items": {"type": "object"}},
            "children": {"type": "array", "items": {"type": "object"}},
            "claims": {"type": "array", "items": _CLAIM_SCHEMA},
            "narrative": {
                "anyOf": [_NARRATIVE_SCHEMA, {"type": "null"}],
            },
            "citations": {"type": "array", "items": _CITATION_REF_SCHEMA},
            "sources": {"type": "array", "items": _SOURCE_SUMMARY_SCHEMA},
            "needs_disambiguation": {"type": "boolean"},
            "families": {"type": "array", "items": {"type": "object"}},
        },
        ["claims", "narrative", "citations", "sources"],
    ),
    "gramps_get_source_backed_biography": _response_schema(
        "Source-backed biography",
        {
            "person": _PERSON_SUMMARY_SCHEMA,
            "claims": {"type": "array", "items": _CLAIM_SCHEMA},
            "conflicts": {"type": "array", "items": {"type": "object"}},
            "narrative": {
                "anyOf": [_NARRATIVE_SCHEMA, {"type": "null"}],
            },
            "citations": {"type": "array", "items": _CITATION_REF_SCHEMA},
            "sources": {"type": "array", "items": _SOURCE_SUMMARY_SCHEMA},
        },
        ["person", "claims", "conflicts", "narrative", "citations", "sources"],
    ),
    "gramps_suggest_research_questions": _response_schema(
        "Research questions",
        {
            "person": _PERSON_SUMMARY_SCHEMA,
            "questions": {"type": "array", "items": {"type": "object"}},
            "prior_next_steps": {"type": "array", "items": {"type": "object"}},
            "counts": {"type": "object"},
        },
        ["person", "questions", "prior_next_steps", "counts"],
    ),
    "gramps_recommend_next_records": _response_schema(
        "Next-record recommendations",
        {
            "person": _PERSON_SUMMARY_SCHEMA,
            "context": {"type": "object"},
            "recommendations": {"type": "array", "items": {"type": "object"}},
            "known_repositories": {
                "type": "array",
                "items": {"type": "object"},
            },
            "counts": {"type": "object"},
        },
        ["person", "context", "recommendations", "known_repositories", "counts"],
    ),
    "gramps_research_query": _response_schema(
        "Natural-language research query",
        {
            "query": {"type": "string"},
            "routing": {"type": "object"},
            "answer": {"type": ["object", "null"]},
            "results": {"type": "object"},
        },
        ["query", "routing", "answer", "results"],
    ),
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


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


def _envelope(
    *,
    privacy: dict[str, Any],
    warnings: Iterable[str] = (),
    truncated: bool = False,
    missing_handles: dict[str, list[str]] | None = None,
    **payload: Any,
) -> dict[str, Any]:
    return {
        "schema": RESEARCH_SCHEMA_VERSION,
        "generated_at": _now(),
        "privacy": privacy,
        "warnings": _dedupe(warnings),
        "truncated": truncated,
        "missing_handles": missing_handles or {},
        **payload,
    }


def _handle_ref(
    object_type: str, handle: Any, gramps_id: Any = None
) -> dict[str, Any] | None:
    if not isinstance(handle, str) or not handle:
        return None
    return {
        "object_type": object_type,
        "handle": handle,
        "gramps_id": gramps_id if isinstance(gramps_id, str) else None,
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
            handle
            for handle in handles
            if isinstance(handle, str) and handle
        )
        for start in range(0, len(ordered), 100):
            chunk = ordered[start : start + 100]
            try:
                payload = await client(ctx).get_list(
                    f"/api/{path}/",
                    params={
                        "handles": ",".join(chunk),
                        "keys": "handle,private",
                        "page": 1,
                        "pagesize": len(chunk),
                        "strip": "true",
                    },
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
                try:
                    item = await client(ctx).get_json(
                        f"/api/{path}/{quote(handle, safe='')}",
                        params={"keys": "handle,private", "strip": "true"},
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
) -> dict[str, Any]:
    """Return a copy of an evidence bundle with private data removed.

    The filter mirrors the evidence module's fact-key indexing so private
    nested entries and private references cannot reappear as claims,
    conflicts, research gaps, or questions. Unresolvable references fail
    closed, matching :func:`redact_record`.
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
        living, living_info = await resolve_living_status(
            ctx, anchor_handle, policy
        )
        result["living"] = living
        result["living_known"] = bool(living_info.get("known"))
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
        raw_events, events_truncated, events_missing = await _fetch_many(
            ctx, "event", event_handles, max(len(event_handles), 1)
        )
    except Exception:
        raw_events, events_truncated, events_missing = [], True, []
    raw_event_map = {
        str(event.get("handle")): event
        for event in raw_events
        if isinstance(event.get("handle"), str)
    }

    citation_handles = [
        handle
        for handle in bundle.get("citation_map", {})
        if isinstance(handle, str)
    ]
    try:
        raw_citations, citations_truncated, citations_missing = (
            await _fetch_many(
                ctx, "citation", citation_handles, max(len(citation_handles), 1)
            )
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
        raw_sources, sources_truncated, sources_missing = await _fetch_many(
            ctx, "source", source_handles, max(len(source_handles), 1)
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
    private_handles = await resolve_private_references(
        ctx, records_for_references, policy
    )
    # ``resolve_private_references`` fails closed for unresolvable handles.
    # A handle can be both absent from a bulk fetch and genuinely private, so
    # only remove it from the private set when a direct check proves it is
    # public or absent (404). Lookup failures remain private.
    missing_by_type: dict[str, list[str]] = {
        key: list(value)
        for key, value in (bundle.get("missing") or {}).items()
    }
    for object_type, values in (
        ("event", events_missing),
        ("citation", citations_missing),
        ("source", sources_missing),
    ):
        if values:
            missing_by_type.setdefault(object_type, []).extend(values)
    confirmed_public_or_missing = await _confirmed_public_or_missing(
        ctx, missing_by_type, policy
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
                    private_fact_keys.add(
                        f"child:{family_handle}:{ref['ref']}"
                    )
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
                isinstance(ref.get("ref"), str)
                and ref.get("ref") in private_handles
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
            if place_handle in private_handles or place_handle not in filtered_place_map:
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
        if citation_handle in private_handles or _is_private(
            raw_citation, policy
        ):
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
        if source_handle in private_handles or _is_private(
            raw_source, policy
        ):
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
            _source_summary(raw_source)
            if raw_source is not None
            else dict(summary)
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
                handle in private_citation_handles
                or handle in private_handles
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
            citation.get("_source_removed_private")
            for citation in status_citations
        )
        if not copied.get("requires_citation"):
            evidence_status = "not_applicable"
        elif supporting:
            evidence_status = "cited"
        elif removed_private_citation or source_removed:
            evidence_status = "unknown"
        elif copied.get("citations_truncated") or copied.get(
            "evidence_status"
        ) == "unknown":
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
        confidences: list[int] = []
        for citation in supporting:
            raw_confidence = citation.get("confidence")
            if isinstance(raw_confidence, int) and not isinstance(
                raw_confidence, bool
            ):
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
        redacted_name = _name_display(
            (redacted_for_name or {}).get("primary_name")
        )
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
        handle
        for handle in _dedupe(related_handles)
        if handle != anchor_handle
    ]
    related_people: dict[str, dict[str, Any]] = {}
    if related_handles:
        try:
            people, related_truncated, related_missing = await _fetch_many(
                ctx, "person", related_handles, MAX_RELATED_PEOPLE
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
                person_living, person_info = await resolve_living_status(
                    ctx, person_handle, policy
                )
                person_living_known = bool(person_info.get("known"))
                if person_living is None:
                    privacy["unknown_living"] += 1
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

    private_entries = (
        0 if policy.include_private else _count_private_entries(anchor)
    )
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
            if (
                fact_key.startswith("association:")
                and value in omitted_related
            ):
                continue
            if fact_key.startswith("parent_family:"):
                parent_handles = [
                    part.strip()
                    for part in value.split("/")
                    if part.strip()
                ]
                if any(
                    handle in omitted_related for handle in parent_handles
                ):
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


def _person_summary(filtered: dict[str, Any]) -> dict[str, Any]:
    summary = filtered.get("person_summary") or {}
    person = filtered.get("person") or {}
    gender = person.get("gender")
    gender_label = (
        {
            0: "female",
            1: "male",
            2: "unknown",
            3: "other",
        }.get(gender, "unknown")
        if isinstance(gender, int) and not isinstance(gender, bool)
        else "unknown"
    )
    return {
        "handle": summary.get("handle") or person.get("handle"),
        "gramps_id": summary.get("gramps_id") or person.get("gramps_id"),
        "name": summary.get("name"),
        "gender": gender_label,
        "living": filtered.get("living"),
        "living_known": bool(filtered.get("living_known")),
    }


def _minimal_person(handle: Any, gramps_id: Any = None) -> dict[str, Any]:
    """Return the only person fields exposed for an excluded anchor."""

    return {
        "handle": handle,
        "gramps_id": gramps_id if isinstance(gramps_id, str) else None,
    }


def _citation_ref(citation: dict[str, Any]) -> dict[str, Any]:
    source = citation.get("source")
    source = source if isinstance(source, dict) else None
    source_status = str(citation.get("source_status") or "missing")
    if source_status not in {"fetched", "missing", "truncated"}:
        source_status = "missing"
    confidence = citation.get("confidence")
    if not isinstance(confidence, int) or isinstance(confidence, bool):
        confidence = None
    return {
        "citation_handle": str(citation.get("citation_handle") or ""),
        "citation_gramps_id": citation.get("citation_gramps_id"),
        "page": citation.get("page"),
        "confidence": confidence,
        "confidence_label": citation.get("confidence_label"),
        "source_handle": citation.get("source_handle"),
        "source_title": (source or {}).get("title") if source else None,
        "source_status": source_status,
    }


def _fact_citation_refs(fact: dict[str, Any]) -> list[dict[str, Any]]:
    refs: list[dict[str, Any]] = []
    seen: set[str] = set()
    for citation in fact.get("citations") or []:
        if not isinstance(citation, dict):
            continue
        ref = _citation_ref(citation)
        if not ref["citation_handle"] or ref["citation_handle"] in seen:
            continue
        seen.add(ref["citation_handle"])
        refs.append(ref)
    return refs


def _conflict_lookup(
    conflicts: Iterable[dict[str, Any]],
) -> dict[str, list[str]]:
    lookup: dict[str, list[str]] = {}
    for conflict in conflicts:
        key = conflict.get("conflict_key")
        if not isinstance(key, str):
            continue
        for fact_key in conflict.get("fact_keys") or []:
            if isinstance(fact_key, str):
                lookup.setdefault(fact_key, []).append(key)
    return lookup


def _event_info_value(info: dict[str, Any]) -> str:
    """Rebuild an event fact value after privacy filtering."""

    bits: list[str] = []
    if info.get("date_value"):
        bits.append(str(info["date_value"]))
    if info.get("place_status") == "fetched" and info.get("place_value"):
        bits.append(str(info["place_value"]))
    return ", ".join(bits)


def _event_phrase(info: dict[str, Any]) -> tuple[str, str]:
    date_value = info.get("date_value")
    date_phrase = f" on {date_value}" if date_value else ""
    place_phrase = ""
    if info.get("place_status") == "fetched" and info.get("place_value"):
        place_phrase = f" in {info['place_value']}"
    return date_phrase, place_phrase


def _claim_kind(fact: dict[str, Any], info: dict[str, Any] | None) -> str:
    if info is not None:
        type_key = str(info.get("type_key") or "")
        if type_key in {"birth", "death", "marriage", "divorce", "annulment"}:
            return type_key
        return "event"
    fact_key = str(fact.get("fact_key") or "")
    if fact_key == "name:primary" or fact_key.startswith("name:alternate:"):
        return "name"
    if fact_key.startswith("parent_family:"):
        return "parents"
    if fact_key.startswith("child:"):
        return "child"
    if fact_key.startswith("attribute:"):
        return "attribute"
    if fact_key.startswith("address:"):
        return "address"
    if fact_key.startswith("association:"):
        return "association"
    if fact_key.startswith("media:"):
        return "media"
    if fact_key.startswith("lds:"):
        return "lds"
    if fact_key.startswith("family:"):
        return "family"
    if fact_key == "gender":
        return "gender"
    return "fact"


def _claim_text(
    fact: dict[str, Any],
    info: dict[str, Any] | None,
    *,
    subject_name: str,
    name_map: dict[str, str],
) -> str:
    fact_key = str(fact.get("fact_key") or "")
    label = str(fact.get("label") or "Fact")
    value = fact.get("value")
    if info is not None:
        type_key = str(info.get("type_key") or "")
        event_type = str(info.get("type") or "Event")
        date_phrase, place_phrase = _event_phrase(info)
        if type_key == "birth":
            return f"{subject_name} was born{date_phrase}{place_phrase}."
        if type_key == "death":
            return f"{subject_name} died{date_phrase}{place_phrase}."
        if type_key in {"marriage", "divorce", "annulment"}:
            spouse = name_map.get(str(info.get("spouse_handle") or ""))
            if type_key == "marriage":
                if spouse:
                    return (
                        f"{subject_name} married {spouse}"
                        f"{date_phrase}{place_phrase}."
                    )
                return f"{subject_name}'s marriage was recorded{date_phrase}{place_phrase}."
            if spouse:
                return (
                    f"{subject_name}'s {event_type.lower()} involving {spouse}"
                    f" was recorded{date_phrase}{place_phrase}."
                )
            return (
                f"{subject_name}'s {event_type.lower()} was recorded"
                f"{date_phrase}{place_phrase}."
            )
        return f"{subject_name}: {event_type}{date_phrase}{place_phrase}."
    if fact_key.startswith("parent_family:"):
        family_handle = fact_key[len("parent_family:") :]
        parents = []
        for parent_handle in str(value or "").split("/"):
            parent_handle = parent_handle.strip()
            if not parent_handle:
                continue
            parents.append(name_map.get(parent_handle, parent_handle))
        if len(parents) == 2:
            return f"{subject_name}'s parents were {parents[0]} and {parents[1]}."
        if len(parents) == 1:
            return f"{parents[0]} was a parent of {subject_name}."
        return f"{subject_name}'s parent family was recorded ({family_handle})."
    if fact_key.startswith("child:"):
        child_handle = str(value or "")
        child_name = name_map.get(child_handle, child_handle)
        return f"{child_name} was a child of {subject_name}."
    if fact_key.startswith("association:"):
        related_handle = str(value or "")
        related_name = name_map.get(related_handle, related_handle)
        return f"{subject_name} was associated with {related_name} ({label})."
    if fact_key == "name:primary":
        return f"{subject_name}'s primary name was recorded as {value}."
    if fact_key.startswith("name:alternate:"):
        return f"{subject_name} was also known as {value}."
    if fact_key == "gender":
        return f"{subject_name} was recorded as {value}."
    if fact_key.startswith("attribute:"):
        return f"{subject_name}'s {label} was {value}."
    if fact_key.startswith("address:"):
        return f"{subject_name}'s address was {value}."
    if fact_key.startswith("lds:"):
        return f"{subject_name} had an LDS ordinance: {value}."
    if fact_key.startswith("media:"):
        return f"{subject_name} had a media reference ({value})."
    if fact_key.startswith("family:"):
        return f"{subject_name}'s family type was {value}."
    return f"{subject_name}: {label}: {value}."


def _build_claims(
    filtered: dict[str, Any],
    *,
    include_family: bool = True,
    event_infos: list[dict[str, Any]] | None = None,
    subject: dict[str, Any] | None = None,
    subject_name: str | None = None,
    conflicts: Iterable[dict[str, Any]] = (),
    name_map: dict[str, str] | None = None,
    only_events: bool = False,
    include_inherited: bool = False,
) -> list[dict[str, Any]]:
    if event_infos is None:
        event_infos = list(filtered.get("event_infos") or [])
        if include_family:
            event_infos.extend(filtered.get("family_event_infos") or [])
    info_by_key = {
        str(info.get("fact_key")): info
        for info in event_infos
        if isinstance(info.get("fact_key"), str)
    }
    facts_by_key = {
        str(fact.get("fact_key")): fact
        for fact in filtered.get("facts") or []
        if isinstance(fact.get("fact_key"), str)
    }
    if subject is None:
        person = filtered.get("person") or {}
        subject = _handle_ref(
            "person", person.get("handle"), person.get("gramps_id")
        ) or {"object_type": "person", "handle": "", "gramps_id": None}
    if subject_name is None:
        subject_name = (
            (filtered.get("person_summary") or {}).get("name")
            or (filtered.get("person") or {}).get("handle")
            or "This person"
        )
    names = dict(name_map or {})
    for handle, payload in (filtered.get("related_people") or {}).items():
        if isinstance(payload, dict) and payload.get("name"):
            names.setdefault(handle, str(payload["name"]))
    conflict_keys = _conflict_lookup(conflicts)
    omitted_related = filtered.get("omitted_related_handles") or set()

    claims: list[dict[str, Any]] = []
    for fact_key, fact in facts_by_key.items():
        info = info_by_key.get(fact_key)
        if only_events and info is None:
            continue
        if fact_key.startswith("event:") and info is None:
            # The event was removed by privacy filtering.
            continue
        if fact_key == "person":
            # The person record is the subject, not a factual claim.
            continue
        if fact_key.startswith("parent_family:"):
            parent_handles = [
                part.strip()
                for part in str(fact.get("value") or "").split("/")
                if part.strip()
            ]
            if any(handle in omitted_related for handle in parent_handles):
                continue
        elif fact_key.startswith("child:"):
            if str(fact.get("value") or "") in omitted_related:
                continue
        elif fact_key.startswith("association:"):
            if str(fact.get("value") or "") in omitted_related:
                continue
        kind = _claim_kind(fact, info)
        if include_inherited:
            claim_citations = list(fact.get("citations") or [])
        else:
            claim_citations = list(fact.get("direct_citations") or [])
        citations = _fact_citation_refs({"citations": claim_citations})
        citation_handles = [
            ref["citation_handle"]
            for ref in citations
            if ref["citation_handle"]
        ]
        source_handles = _dedupe(
            ref["source_handle"]
            for ref in citations
            if isinstance(ref.get("source_handle"), str)
            and ref.get("source_handle")
        )
        related: list[dict[str, Any]] = []
        if info is not None:
            event_ref = _handle_ref(
                "event", info.get("handle"), info.get("gramps_id")
            )
            if event_ref:
                related.append(event_ref)
            if info.get("place_status") == "fetched" and info.get("place_handle"):
                place_ref = _handle_ref("place", info.get("place_handle"))
                if place_ref:
                    related.append(place_ref)
            if info.get("family_handle"):
                family_ref = _handle_ref("family", info.get("family_handle"))
                if family_ref:
                    related.append(family_ref)
            if (
                info.get("spouse_handle")
                and info.get("spouse_handle") not in omitted_related
            ):
                spouse_ref = _handle_ref("person", info.get("spouse_handle"))
                if spouse_ref:
                    related.append(spouse_ref)
        if fact_key.startswith("parent_family:"):
            family_handle = fact_key[len("parent_family:") :]
            family_ref = _handle_ref("family", family_handle)
            if family_ref:
                related.append(family_ref)
            for parent_handle in str(fact.get("value") or "").split("/"):
                parent_handle = parent_handle.strip()
                if parent_handle:
                    person_ref = _handle_ref("person", parent_handle)
                    if person_ref:
                        related.append(person_ref)
        elif fact_key.startswith("child:"):
            child_handle = str(fact.get("value") or "")
            child_ref = _handle_ref("person", child_handle)
            if child_ref:
                related.append(child_ref)
        elif fact_key.startswith("association:"):
            association_ref = _handle_ref("person", fact.get("value"))
            if association_ref:
                related.append(association_ref)
        fact_conflicts = conflict_keys.get(fact_key, [])
        evidence_status = str(fact.get("evidence_status") or "unknown")
        if fact_conflicts:
            certainty = "conflicted"
        elif evidence_status == "cited":
            certainty = "supported"
        elif evidence_status == "uncited":
            certainty = "uncited"
        elif evidence_status == "not_applicable":
            certainty = "supported"
        else:
            certainty = "unknown"
        claims.append(
            {
                "claim_id": "",
                "kind": kind,
                "text": _claim_text(
                    fact,
                    info,
                    subject_name=subject_name,
                    name_map=names,
                ),
                "subject": subject,
                "fact_keys": [fact_key],
                "related": related,
                "citations": citations,
                "citation_handles": citation_handles,
                "source_handles": source_handles,
                "evidence_status": evidence_status,
                "confidence": fact.get("confidence"),
                "confidence_label": fact.get("confidence_label"),
                "certainty": certainty,
                "conflict_keys": fact_conflicts,
            }
        )
    return claims


def _assign_claim_ids(claims: list[dict[str, Any]], start: int = 1) -> None:
    for index, claim in enumerate(claims, start=start):
        claim["claim_id"] = f"claim_{index}"


def _narrative_reference(
    citation: dict[str, Any], marker: str
) -> dict[str, Any]:
    source_title = citation.get("source_title")
    label = source_title or "source unavailable"
    details = []
    if citation.get("page"):
        details.append(f"p. {citation['page']}")
    if citation.get("confidence_label"):
        details.append(str(citation["confidence_label"]))
    if details:
        label = f"{label} ({', '.join(details)})"
    return {
        "marker": marker,
        "citation_handle": citation.get("citation_handle"),
        "citation_gramps_id": citation.get("citation_gramps_id"),
        "page": citation.get("page"),
        "confidence_label": citation.get("confidence_label"),
        "source_handle": citation.get("source_handle"),
        "source_title": source_title,
        "label": label,
    }


def _render_narrative(
    *,
    claims: list[dict[str, Any]],
    sections: list[tuple[str, list[dict[str, Any]], bool]],
    citation_style: Literal["footnotes", "handles"],
    include_uncited: bool,
    fallback_text: str | None = None,
    extra_omitted: Iterable[tuple[str, str]] = (),
) -> tuple[dict[str, Any], bool]:
    """Render claims deterministically into a Markdown narrative.

    Each section tuple is ``(heading, claims, is_conflict_section)``.
    """

    omitted: list[dict[str, str]] = [
        {"claim_id": claim_id, "reason": reason}
        for claim_id, reason in extra_omitted
    ]
    omitted_ids = {item["claim_id"] for item in omitted}
    valid_claim_ids = {
        claim["claim_id"] for claim in claims if claim.get("claim_id")
    }
    references: list[dict[str, Any]] = []
    reference_by_citation: dict[str, str] = {}
    used: list[str] = []
    rendered_sections: list[dict[str, Any]] = []
    truncated = False

    def marker_for(citation: dict[str, Any]) -> str:
        handle = str(citation.get("citation_handle") or "")
        if citation_style == "handles":
            if handle not in reference_by_citation:
                reference_by_citation[handle] = f"[cite:{handle}]"
                references.append(
                    _narrative_reference(
                        citation, reference_by_citation[handle]
                    )
                )
            return reference_by_citation[handle]
        if handle not in reference_by_citation:
            reference_by_citation[handle] = f"[{len(references) + 1}]"
            references.append(
                _narrative_reference(
                    citation, reference_by_citation[handle]
                )
            )
        return reference_by_citation[handle]

    for heading, section_claims, is_conflict_section in sections:
        lines: list[str] = []
        section_claim_ids: list[str] = []
        for claim in section_claims:
            claim_id = claim["claim_id"]
            if claim_id not in valid_claim_ids:
                continue
            status = claim.get("evidence_status")
            conflicted = claim.get("certainty") == "conflicted"
            if conflicted and not is_conflict_section:
                # Conflicted claims are presented together in the
                # dedicated conflict section, not as a single truth.
                continue
            if status == "uncited" and not include_uncited:
                if claim_id not in omitted_ids:
                    omitted.append({"claim_id": claim_id, "reason": "uncited"})
                    omitted_ids.add(claim_id)
                continue
            if status == "unknown":
                if claim_id not in omitted_ids:
                    omitted.append(
                        {"claim_id": claim_id, "reason": "unknown_evidence"}
                    )
                    omitted_ids.add(claim_id)
                continue
            markers = [
                marker_for(citation)
                for citation in claim.get("citations") or []
                if citation.get("citation_handle")
            ]
            if not markers and status == "uncited":
                markers = ["[uncited]"]
            line = claim["text"]
            if markers:
                line = f"{line} {' '.join(markers)}"
            lines.append(line)
            section_claim_ids.append(claim_id)
            if claim_id not in used:
                used.append(claim_id)
        if not lines:
            continue
        section_text = "\n".join(lines)
        rendered_sections.append(
            {
                "heading": heading,
                "claim_ids": section_claim_ids,
                "text": section_text,
            }
        )

    parts: list[str] = []
    for section in rendered_sections:
        parts.append(f"## {section['heading']}\n\n{section['text']}")
    text = "\n\n".join(parts)
    if not text and fallback_text:
        text = fallback_text
    if len(text) > MAX_NARRATIVE_CHARS:
        truncated = True
        # Drop whole sections from the end until the narrative fits.
        while rendered_sections and len(text) > MAX_NARRATIVE_CHARS:
            dropped = rendered_sections.pop()
            for claim_id in dropped["claim_ids"]:
                if claim_id in used:
                    used.remove(claim_id)
                if claim_id not in omitted_ids:
                    omitted.append(
                        {"claim_id": claim_id, "reason": "narrative_limit"}
                    )
                    omitted_ids.add(claim_id)
            parts = [
                f"## {section['heading']}\n\n{section['text']}"
                for section in rendered_sections
            ]
            text = "\n\n".join(parts)
        if not text and fallback_text:
            text = fallback_text
        text = text[:MAX_NARRATIVE_CHARS]
    if truncated:
        claim_by_id = {claim["claim_id"]: claim for claim in claims}
        used_citation_handles = {
            citation.get("citation_handle")
            for claim_id in used
            for citation in (claim_by_id.get(claim_id) or {}).get(
                "citations"
            )
            or []
            if citation.get("citation_handle")
        }
        references = [
            reference
            for reference in references
            if reference.get("citation_handle") in used_citation_handles
        ]
    narrative = {
        "format": "markdown",
        "citation_style": citation_style,
        "text": text,
        "sections": rendered_sections,
        "references": references,
        "claims_used": used,
        "claims_omitted": omitted,
    }
    return narrative, truncated


def _entry_origins(entry: dict[str, Any]) -> list[tuple[str, str]]:
    origins: list[tuple[str, str]] = []
    candidates = [entry.get("origin"), *(entry.get("origins") or [])]
    for origin in candidates:
        if not isinstance(origin, dict):
            continue
        object_type = origin.get("object_type")
        handle = origin.get("handle")
        if (
            isinstance(object_type, str)
            and object_type
            and isinstance(handle, str)
            and handle
        ):
            origins.append((object_type, handle))
    return list(dict.fromkeys(origins))


async def _private_note_handles(
    ctx: Context,
    note_handles: list[str],
    policy: PrivacyPolicy,
) -> tuple[set[str], bool]:
    """Return note handles that are private or whose privacy is unknown."""

    if policy.include_private or not note_handles:
        return set(), True
    try:
        notes, truncated, missing = await _fetch_many(
            ctx, "note", note_handles, max(len(note_handles), 1)
        )
    except Exception:
        # Fail closed: if the privacy check cannot run, no entry is safe.
        return set(note_handles), False
    private: set[str] = set()
    returned: set[str] = set()
    for note in notes:
        handle = note.get("handle")
        if not isinstance(handle, str):
            continue
        returned.add(handle)
        if note.get("private") is True:
            private.add(handle)
    unresolved = {
        handle for handle in note_handles if isinstance(handle, str)
    } - returned
    private.update(unresolved)
    return private, not truncated and not missing and not unresolved


async def _filter_malformed_notes(
    ctx: Context,
    malformed: list[dict[str, Any]],
    policy: PrivacyPolicy,
) -> tuple[list[dict[str, Any]], bool]:
    """Drop malformed-note records whose note is private or uncheckable."""

    note_handles = _dedupe(
        entry.get("note_handle")
        for entry in malformed
        if isinstance(entry.get("note_handle"), str)
    )
    private_notes, complete = await _private_note_handles(
        ctx, note_handles, policy
    )
    private_origins, origins_complete = await _private_origin_keys(
        ctx, malformed, policy
    )
    kept = [
        entry
        for entry in malformed
        if isinstance(entry.get("note_handle"), str)
        and entry.get("note_handle") not in private_notes
        and not _entry_has_private_origin(entry, private_origins)
    ]
    return (
        kept,
        len(kept) != len(malformed)
        or not complete
        or not origins_complete,
    )


def _family_person_handles(family: dict[str, Any]) -> set[str]:
    handles: set[str] = set()
    for key in ("father_handle", "mother_handle"):
        value = family.get(key)
        if isinstance(value, str) and value:
            handles.add(value)
    for ref in family.get("child_ref_list") or []:
        if isinstance(ref, dict) and isinstance(ref.get("ref"), str):
            handles.add(ref["ref"])
    return handles


async def _event_origin_person_handles(
    ctx: Context, event_handle: str
) -> tuple[set[str], bool]:
    """Return people linked to an event via backlinks, or fail closed."""

    try:
        payload = await client(ctx).get_json(
            f"/api/events/{quote(event_handle, safe='')}",
            params={"backlinks": "true", "strip": "true"},
        )
    except Exception:
        return set(), False
    backlinks = payload.get("backlinks") if isinstance(payload, dict) else None
    if not isinstance(backlinks, dict):
        return set(), False
    people = {
        handle
        for handle in backlinks.get("person") or []
        if isinstance(handle, str) and handle
    }
    family_handles = {
        handle
        for handle in backlinks.get("family") or []
        if isinstance(handle, str) and handle
    }
    if not family_handles:
        return people, True
    try:
        families, truncated, missing = await _fetch_many(
            ctx, "family", sorted(family_handles), max(len(family_handles), 1)
        )
    except Exception:
        return set(), False
    if truncated or missing:
        return set(), False
    for family in families:
        people.update(_family_person_handles(family))
    return people, True


async def _person_origin_is_private(
    ctx: Context,
    person: dict[str, Any],
    policy: PrivacyPolicy,
    cache: dict[str, bool],
) -> bool:
    handle = person.get("handle")
    if not isinstance(handle, str) or not handle:
        return True
    if handle in cache:
        return cache[handle]
    if _is_private(person, policy):
        result = True
    elif policy.living != "include_all":
        living, _info = await resolve_living_status(ctx, handle, policy)
        # Unknown living status fails closed, matching redact_record.
        result = living is not False
    else:
        result = False
    cache[handle] = result
    return result


async def _private_origin_keys(
    ctx: Context,
    entries: list[dict[str, Any]],
    policy: PrivacyPolicy,
) -> tuple[set[tuple[str, str]], bool]:
    """Return origin (object_type, handle) pairs that are private/unknown.

    Person origins are checked for living status. Event and family origins
    are checked for associated people, failing closed when those links
    cannot be read. ``include_private=True`` does not bypass living or
    unknown-origin checks.
    """

    by_type: dict[str, set[str]] = {}
    private: set[tuple[str, str]] = set()
    complete = True
    for entry in entries:
        if entry.get("origin_known") is False:
            private.add(("", ""))
            complete = False
        for object_type, handle in _entry_origins(entry):
            by_type.setdefault(object_type, set()).add(handle)

    person_cache: dict[str, bool] = {}
    for object_type, handles in by_type.items():
        if object_type not in OBJECT_PATHS:
            private.update((object_type, handle) for handle in handles)
            complete = False
            continue
        try:
            records, truncated, missing = await _fetch_many(
                ctx, object_type, sorted(handles), max(len(handles), 1)
            )
        except Exception:
            private.update((object_type, handle) for handle in handles)
            complete = False
            continue
        if truncated or missing:
            complete = False
        returned: set[str] = set()
        origin_people: dict[str, set[str]] = {}
        for record in records:
            record_handle = record.get("handle")
            if not isinstance(record_handle, str) or not record_handle:
                continue
            returned.add(record_handle)
            if _is_private(record, policy):
                private.add((object_type, record_handle))
            if object_type == "person":
                origin_people[record_handle] = {record_handle}
            elif object_type == "family":
                origin_people[record_handle] = _family_person_handles(record)
            elif object_type == "event":
                people, known = await _event_origin_person_handles(
                    ctx, record_handle
                )
                if not known:
                    private.add((object_type, record_handle))
                    complete = False
                    continue
                origin_people[record_handle] = people
        unresolved = set(handles) - returned
        private.update((object_type, handle) for handle in unresolved)
        if unresolved:
            complete = False

        if origin_people:
            all_people = set().union(*origin_people.values())
            people_records: list[dict[str, Any]] = []
            if all_people:
                try:
                    people_records, people_truncated, people_missing = (
                        await _fetch_many(
                            ctx,
                            "person",
                            sorted(all_people),
                            max(len(all_people), 1),
                        )
                    )
                except Exception:
                    private.update(
                        (object_type, handle) for handle in origin_people
                    )
                    complete = False
                    continue
                if people_truncated or people_missing:
                    complete = False
            people_by_handle = {
                person.get("handle"): person
                for person in people_records
                if isinstance(person.get("handle"), str)
            }
            for origin_handle, people_handles in origin_people.items():
                origin_private = False
                for person_handle in people_handles:
                    person = people_by_handle.get(person_handle)
                    if person is None:
                        origin_private = True
                        complete = False
                        break
                    if await _person_origin_is_private(
                        ctx, person, policy, person_cache
                    ):
                        origin_private = True
                        break
                if origin_private:
                    private.add((object_type, origin_handle))
    return private, complete


def _entry_has_private_origin(
    entry: dict[str, Any], private_origins: set[tuple[str, str]]
) -> bool:
    if entry.get("origin_known") is False:
        return True
    return any(
        origin in private_origins for origin in _entry_origins(entry)
    )


async def _filtered_research_log(
    ctx: Context,
    object_type: str,
    handle: str,
    *,
    include_related: bool,
    limit: int,
    include_family: bool,
    policy: PrivacyPolicy,
) -> dict[str, Any]:
    research = await _collect_research_entries(
        ctx,
        object_type,
        handle,
        include_related=include_related,
        limit=limit,
        include_family=include_family,
    )
    entries = list(research.get("entries") or [])
    note_handles = _dedupe(
        entry.get("note_handle")
        for entry in entries
        if isinstance(entry.get("note_handle"), str)
    )
    malformed = list(research.get("malformed") or [])
    malformed_handles = _dedupe(
        entry.get("note_handle")
        for entry in malformed
        if isinstance(entry.get("note_handle"), str)
    )
    private_notes, notes_complete = await _private_note_handles(
        ctx,
        _dedupe([*note_handles, *malformed_handles]),
        policy,
    )
    private_origins, origins_complete = await _private_origin_keys(
        ctx, [*entries, *malformed], policy
    )
    kept_entries = [
        entry
        for entry in entries
        if (
            policy.include_private
            or (
                isinstance(entry.get("note_handle"), str)
                and entry.get("note_handle") not in private_notes
            )
        )
        and not _entry_has_private_origin(entry, private_origins)
    ]
    kept_malformed = [
        entry
        for entry in malformed
        if (
            policy.include_private
            or (
                isinstance(entry.get("note_handle"), str)
                and entry.get("note_handle") not in private_notes
            )
        )
        and not _entry_has_private_origin(entry, private_origins)
    ]
    private_removed = len(kept_entries) != len(entries)
    malformed_removed = len(kept_malformed) != len(malformed)
    total = research.get("count")
    if not isinstance(total, int):
        total = len(entries)
    truncated = bool(
        research.get("truncated") or private_removed or malformed_removed
    )
    return {
        **research,
        "entries": kept_entries,
        "malformed": kept_malformed,
        "count": len(kept_entries) if private_removed else total,
        "private_notes_removed": len(private_notes),
        "truncated": truncated,
        "complete": (
            not truncated
            and not kept_malformed
            and notes_complete
            and origins_complete
        ),
    }


def _merge_missing_handles(
    *sources: dict[str, list[str]] | None,
) -> dict[str, list[str]]:
    merged: dict[str, list[str]] = {}
    for source in sources:
        for key, handles in (source or {}).items():
            merged[key] = _dedupe([*merged.get(key, []), *handles])
    return {key: value for key, value in merged.items() if value}


def _citations_for_gaps(
    filtered: dict[str, Any],
) -> list[dict[str, Any]]:
    """Return citations still attached to surviving, non-private facts."""

    fact_citation_handles = {
        handle
        for fact in filtered.get("facts") or []
        for handle in fact.get("citation_handles") or []
        if isinstance(handle, str)
    }
    return [
        citation
        for citation in filtered.get("citations") or []
        if citation.get("citation_handle") in fact_citation_handles
        and not citation.get("_source_removed_private")
    ]


def _person_conflicts(
    filtered: dict[str, Any],
    *,
    include_family: bool,
    include_inherited: bool,
) -> list[dict[str, Any]]:
    conflicts = _conflicts_for_group(
        filtered.get("event_infos") or [],
        PERSON_CONFLICT_TYPES,
        scope="person",
        family_handle=None,
        citation_map=filtered.get("citation_map") or {},
        tolerance_days=0,
        include_inherited=include_inherited,
    )
    if include_family:
        for family in filtered.get("families") or []:
            family_handle = family.get("handle")
            if not isinstance(family_handle, str):
                continue
            infos = [
                info
                for info in filtered.get("family_event_infos") or []
                if info.get("family_handle") == family_handle
            ]
            conflicts.extend(
                _conflicts_for_group(
                    infos,
                    FAMILY_CONFLICT_TYPES,
                    scope="family",
                    family_handle=family_handle,
                    citation_map=filtered.get("citation_map") or {},
                    tolerance_days=0,
                    include_inherited=include_inherited,
                )
            )
    return conflicts


def _annotate_spouse_handles(filtered: dict[str, Any]) -> None:
    families = {
        family.get("handle"): family
        for family in [
            *(filtered.get("families") or []),
            *(filtered.get("parent_families") or []),
        ]
        if isinstance(family.get("handle"), str)
    }
    anchor_handle = (filtered.get("person") or {}).get("handle")
    for info in filtered.get("family_event_infos") or []:
        family = families.get(info.get("family_handle"))
        if not family:
            continue
        father = family.get("father_handle")
        mother = family.get("mother_handle")
        if anchor_handle == father:
            info["spouse_handle"] = mother
        elif anchor_handle == mother:
            info["spouse_handle"] = father
        else:
            info["spouse_handle"] = mother or father


def _place_warnings(filtered: dict[str, Any]) -> list[str]:
    warnings: list[str] = []
    for info in [
        *(filtered.get("event_infos") or []),
        *(filtered.get("family_event_infos") or []),
    ]:
        status = info.get("place_status")
        if status in {"missing", "truncated", "private"} and info.get(
            "place_handle"
        ):
            event_type = info.get("type") or "Event"
            warnings.append(
                f"{event_type} place was not available; the place was omitted."
            )
    return _dedupe(warnings)


async def _precheck_person(
    ctx: Context,
    handle: str,
    policy: PrivacyPolicy,
) -> tuple[dict[str, Any], str | None, bool | None, dict[str, Any]]:
    """Resolve privacy before fetching a full evidence bundle."""

    person = await _fetch_one(ctx, "person", handle)
    if _is_private(person, policy):
        return person, "private", None, {}
    living: bool | None = None
    living_info: dict[str, Any] = {}
    living, living_info = await resolve_living_status(ctx, handle, policy)
    if (
        policy.living == "exclude_all"
        and living is not False
    ):
        return person, "living", living, living_info
    return person, None, living, living_info


def _empty_research_log() -> dict[str, Any]:
    return {
        "count": 0,
        "entries": [],
        "next_steps": [],
        "malformed": [],
        "truncated": False,
    }


def _briefing_payload(
    *,
    person: dict[str, Any],
    privacy: dict[str, Any],
    warnings: Iterable[str] = (),
    truncated: bool = False,
    missing_handles: dict[str, list[str]] | None = None,
    summary: dict[str, Any] | None = None,
    claims: list[dict[str, Any]] | None = None,
    conflicts: list[dict[str, Any]] | None = None,
    research_gaps: list[dict[str, Any]] | None = None,
    research_log: dict[str, Any] | None = None,
    narrative: dict[str, Any] | None = None,
    citations: list[dict[str, Any]] | None = None,
    sources: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return _envelope(
        privacy=privacy,
        warnings=warnings,
        truncated=truncated,
        missing_handles=missing_handles,
        person=person,
        summary=summary
        or {
            "birth_claim_id": None,
            "death_claim_id": None,
            "parents": [],
            "spouses": [],
            "children": [],
            "counts": {
                "facts": 0,
                "cited_facts": 0,
                "uncited_facts": 0,
                "unknown_facts": 0,
                "conflicts": 0,
                "research_gaps": 0,
                "research_log_entries": 0,
            },
        },
        claims=claims or [],
        conflicts=conflicts or [],
        research_gaps=research_gaps or [],
        research_log=research_log or _empty_research_log(),
        narrative=narrative,
        citations=citations or [],
        sources=sources or [],
    )


def _dedupe_sources(
    sources: Iterable[dict[str, Any]],
) -> list[dict[str, Any]]:
    deduped: list[dict[str, Any]] = []
    seen: set[str] = set()
    for source in sources:
        handle = source.get("handle")
        key = handle if isinstance(handle, str) else json.dumps(
            source, sort_keys=True, default=str
        )
        if key in seen:
            continue
        seen.add(key)
        deduped.append(source)
    return deduped


def _prune_evidence_to_claims(
    citations: list[dict[str, Any]],
    sources: list[dict[str, Any]],
    claims: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Restrict response evidence to what surviving claims reference."""

    citation_handles = {
        handle
        for claim in claims
        for handle in claim.get("citation_handles") or []
        if isinstance(handle, str)
    }
    source_handles = {
        handle
        for claim in claims
        for handle in claim.get("source_handles") or []
        if isinstance(handle, str)
    }
    return (
        [
            citation
            for citation in citations
            if citation.get("citation_handle") in citation_handles
        ],
        [
            source
            for source in _dedupe_sources(sources)
            if source.get("handle") in source_handles
        ],
    )


def _prune_evidence_to_facts(
    citations: list[dict[str, Any]],
    sources: list[dict[str, Any]],
    facts: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Restrict evidence to citations/sources on privacy-surviving facts.

    This keeps person/family-record evidence that does not become a narrative
    claim while still excluding citations attached only to facts removed by
    privacy filtering.
    """

    citation_handles: set[str] = set()
    for fact in facts:
        direct = {
            handle
            for handle in fact.get("direct_citation_handles") or []
            if isinstance(handle, str)
        }
        inherited = {
            handle
            for handle in fact.get("inherited_citation_handles") or []
            if isinstance(handle, str)
        }
        used_inherited = bool(inherited) and fact.get(
            "citation_count"
        ) == len(fact.get("citations") or [])
        citation_handles.update(direct)
        if used_inherited:
            citation_handles.update(inherited)
    pruned_citations = [
        citation
        for citation in citations
        if citation.get("citation_handle") in citation_handles
    ]
    source_handles = {
        citation.get("source_handle")
        for citation in pruned_citations
        if isinstance(citation.get("source_handle"), str)
        and citation.get("source_handle")
    }
    for fact in facts:
        source_handles.update(
            handle
            for handle in fact.get("source_handles") or []
            if isinstance(handle, str)
        )
    return pruned_citations, [
        source
        for source in _dedupe_sources(sources)
        if source.get("handle") in source_handles
    ]


def _facts_for_claims(
    facts: list[dict[str, Any]], claims: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    claim_fact_keys = {
        fact_key
        for claim in claims
        for fact_key in claim.get("fact_keys") or []
        if isinstance(fact_key, str)
    }
    return [
        fact for fact in facts if fact.get("fact_key") in claim_fact_keys
    ]


def _citation_refs(citations: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    refs: list[dict[str, Any]] = []
    seen: set[str] = set()
    for citation in citations:
        ref = _citation_ref(citation)
        if not ref["citation_handle"] or ref["citation_handle"] in seen:
            continue
        seen.add(ref["citation_handle"])
        refs.append(ref)
    return refs


async def gramps_get_person_briefing(
    ctx: Context,
    handle: Handle,
    include_family: bool = True,
    include_notes: bool = False,
    include_media: bool = False,
    include_research_log: bool = True,
    max_citations: Annotated[int, Field(ge=1, le=500)] = 100,
    include_inherited: bool = False,
    include_uncited: bool = False,
    citation_style: Literal["footnotes", "handles"] = "footnotes",
    policy: PrivacyPolicy | None = None,
) -> dict[str, Any]:
    """Build a privacy-filtered, source-backed briefing for one person."""

    policy = _coerce_policy(policy)
    person, excluded, living, living_info = await _precheck_person(
        ctx, handle, policy
    )
    if excluded:
        privacy = _new_privacy_summary(policy)
        privacy["anchor_excluded"] = True
        privacy["anchor_exclusion_reason"] = excluded
        privacy["warnings"].append(
            "Free-text notes and research logs are not semantically redacted."
        )
        _add_omission(
            privacy,
            "person",
            person,
            reason="private" if excluded == "private" else "living",
        )
        minimal = _minimal_person(person.get("handle"), person.get("gramps_id"))
        return _briefing_payload(
            person=minimal,
            privacy=privacy,
            warnings=privacy["warnings"],
        )

    bundle = await _person_bundle(
        ctx,
        handle,
        include_family=include_family,
        include_notes=include_notes,
        include_media=include_media,
        max_citations=max_citations,
        include_inherited=include_inherited,
    )
    filtered = await _filter_bundle_for_privacy(
        ctx, bundle, policy, include_family=include_family
    )
    if filtered.get("anchor_excluded"):
        privacy = filtered["privacy"]
        minimal = _minimal_person(person.get("handle"), person.get("gramps_id"))
        return _briefing_payload(
            person=minimal,
            privacy=privacy,
            warnings=privacy["warnings"],
        )

    _annotate_spouse_handles(filtered)
    conflicts = _person_conflicts(
        filtered,
        include_family=include_family,
        include_inherited=include_inherited,
    )
    if include_research_log:
        research = await _filtered_research_log(
            ctx,
            "person",
            handle,
            include_related=True,
            limit=50,
            include_family=include_family,
            policy=policy,
        )
    else:
        research = {
            "entries": [],
            "count": 0,
            "malformed": [],
            "truncated": False,
            "complete": True,
            "private_notes_removed": 0,
        }
    warnings = list(filtered["privacy"]["warnings"])
    warnings.extend(_place_warnings(filtered))
    if research.get("private_notes_removed"):
        warnings.append(
            "Private research-log notes were omitted; the research log is "
            "incomplete."
        )
    if filtered.get("gaps_suppressed"):
        gaps: list[dict[str, Any]] = []
        gaps_truncated = False
    else:
        gaps, gaps_truncated = _research_gaps(
            filtered["person"],
            filtered["facts"],
            _citations_for_gaps(filtered),
            conflicts,
            filtered["event_infos"],
            filtered.get("living"),
            research["entries"],
            include_research_log=include_research_log,
            events_complete=filtered["events_complete"],
            research_log_complete=bool(research.get("complete")),
            parent_data_complete=bool(
                filtered.get("parent_data_complete", True)
            ),
            check_parents=include_family,
        )
    claims = _build_claims(
        filtered,
        include_family=include_family,
        conflicts=conflicts,
        include_inherited=include_inherited,
    )
    claims_truncated = len(claims) > MAX_CLAIMS
    if claims_truncated:
        claims = claims[:MAX_CLAIMS]
        warnings.append(f"Claims were capped at {MAX_CLAIMS}.")
    _assign_claim_ids(claims)

    life_claims = [
        claim
        for claim in claims
        if claim["kind"] in {"birth", "death", "event"}
    ]
    family_claims = [
        claim
        for claim in claims
        if claim["kind"] in {"marriage", "divorce", "annulment", "parents", "child", "family"}
    ]
    other_claims = [
        claim
        for claim in claims
        if claim not in life_claims and claim not in family_claims
    ]
    conflict_claims = [
        claim for claim in claims if claim.get("conflict_keys")
    ]
    narrative, narrative_truncated = _render_narrative(
        claims=claims,
        sections=[
            ("Life events", life_claims, False),
            ("Family", family_claims, False),
            ("Other facts", other_claims, False),
            ("Conflicting evidence", conflict_claims, True),
        ],
        citation_style=citation_style,
        include_uncited=include_uncited,
        fallback_text="No cited facts are available for this person.",
    )
    if narrative_truncated:
        warnings.append("The narrative was shortened to its size limit.")

    birth_claim_id = next(
        (claim["claim_id"] for claim in claims if claim["kind"] == "birth"),
        None,
    )
    death_claim_id = next(
        (claim["claim_id"] for claim in claims if claim["kind"] == "death"),
        None,
    )
    parent_claim_ids = [
        claim["claim_id"] for claim in claims if claim["kind"] == "parents"
    ]
    name_map = {
        handle: payload.get("name")
        for handle, payload in (filtered.get("related_people") or {}).items()
        if isinstance(payload, dict) and payload.get("name")
    }
    omitted_related = filtered.get("omitted_related_handles") or set()
    spouses: list[dict[str, Any]] = []
    children: list[dict[str, Any]] = []
    anchor_handle = (filtered.get("person") or {}).get("handle")
    for family in filtered.get("families") or []:
        family_handle = family.get("handle")
        if not isinstance(family_handle, str):
            continue
        father = family.get("father_handle")
        mother = family.get("mother_handle")
        spouse_handle = mother if anchor_handle == father else father
        if (
            isinstance(spouse_handle, str)
            and spouse_handle
            and spouse_handle not in omitted_related
        ):
            spouse_ref = _handle_ref("person", spouse_handle)
            if spouse_ref:
                marriage_claim_id = next(
                    (
                        claim["claim_id"]
                        for claim in claims
                        if claim["kind"] == "marriage"
                        and any(
                            ref.get("handle") == family_handle
                            for ref in claim.get("related") or []
                        )
                    ),
                    None,
                )
                spouses.append(
                    {
                        "person": spouse_ref,
                        "name": name_map.get(spouse_handle),
                        "family_handle": family_handle,
                        "marriage_claim_id": marriage_claim_id,
                    }
                )
        for ref in family.get("child_ref_list") or []:
            if (
                not isinstance(ref, dict)
                or not isinstance(ref.get("ref"), str)
                or ref.get("ref") in omitted_related
            ):
                continue
            child_ref = _handle_ref("person", ref["ref"])
            if child_ref:
                children.append(
                    {
                        "person": child_ref,
                        "name": name_map.get(ref["ref"]),
                    }
                )
    facts = filtered["facts"]
    summary = {
        "birth_claim_id": birth_claim_id,
        "death_claim_id": death_claim_id,
        "parents": parent_claim_ids,
        "spouses": spouses,
        "children": children,
        "counts": {
            "facts": len(facts),
            "cited_facts": sum(
                1 for fact in facts if fact.get("evidence_status") == "cited"
            ),
            "uncited_facts": sum(
                1 for fact in facts if fact.get("evidence_status") == "uncited"
            ),
            "unknown_facts": sum(
                1 for fact in facts if fact.get("evidence_status") == "unknown"
            ),
            "conflicts": len(conflicts),
            "research_gaps": len(gaps),
            "research_log_entries": research["count"],
        },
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
        "malformed": research.get("malformed") or [],
        "truncated": bool(research.get("truncated")),
    }
    response_citations, response_sources = _prune_evidence_to_facts(
        _citation_refs(filtered["citations"]),
        filtered["sources"],
        filtered["facts"],
    )
    return _briefing_payload(
        person=_person_summary(filtered),
        privacy=filtered["privacy"],
        warnings=warnings,
        truncated=bool(
            filtered.get("truncated")
            or research.get("truncated")
            or gaps_truncated
            or claims_truncated
            or narrative_truncated
        ),
        missing_handles=_merge_missing_handles(
            filtered.get("missing"), research.get("missing_handles")
        ),
        summary=summary,
        claims=claims,
        conflicts=conflicts,
        research_gaps=gaps,
        research_log=research_log,
        narrative=narrative,
        citations=response_citations,
        sources=response_sources,
    )


def _chronological_claims(
    claims: list[dict[str, Any]], filtered: dict[str, Any]
) -> list[dict[str, Any]]:
    infos = {
        str(info.get("fact_key")): info
        for info in [
            *(filtered.get("event_infos") or []),
            *(filtered.get("family_event_infos") or []),
        ]
        if isinstance(info.get("fact_key"), str)
    }

    def sort_key(claim: dict[str, Any]) -> tuple[Any, ...]:
        info = infos.get(str((claim.get("fact_keys") or [""])[0]))
        ordinal = _date_ordinal(info.get("date")) if info else None
        return (
            1 if ordinal is None else 0,
            ordinal if ordinal is not None else 0,
            str(claim.get("kind") or ""),
            str((claim.get("fact_keys") or [""])[0]),
        )

    return sorted(claims, key=sort_key)


async def gramps_get_source_backed_biography(
    ctx: Context,
    handle: Handle,
    include_family: bool = True,
    include_uncited: bool = False,
    include_inherited: bool = False,
    max_citations: Annotated[int, Field(ge=1, le=500)] = 100,
    max_events: Annotated[int, Field(ge=1, le=200)] = 100,
    citation_style: Literal["footnotes", "handles"] = "footnotes",
    policy: PrivacyPolicy | None = None,
) -> dict[str, Any]:
    """Render a chronological biography using only stored, cited facts."""

    policy = _coerce_policy(policy)
    person, excluded, living, living_info = await _precheck_person(
        ctx, handle, policy
    )
    if excluded:
        privacy = _new_privacy_summary(policy)
        privacy["anchor_excluded"] = True
        privacy["anchor_exclusion_reason"] = excluded
        privacy["warnings"].append(
            "Free-text notes and research logs are not semantically redacted."
        )
        _add_omission(
            privacy,
            "person",
            person,
            reason="private" if excluded == "private" else "living",
        )
        minimal = _minimal_person(person.get("handle"), person.get("gramps_id"))
        return _envelope(
            privacy=privacy,
            warnings=privacy["warnings"],
            person=minimal,
            claims=[],
            conflicts=[],
            narrative=None,
            citations=[],
            sources=[],
        )

    bundle = await _person_bundle(
        ctx,
        handle,
        include_family=include_family,
        include_notes=False,
        include_media=False,
        max_citations=max_citations,
        include_inherited=include_inherited,
    )
    filtered = await _filter_bundle_for_privacy(
        ctx, bundle, policy, include_family=include_family
    )
    if filtered.get("anchor_excluded"):
        privacy = filtered["privacy"]
        minimal = _minimal_person(person.get("handle"), person.get("gramps_id"))
        return _envelope(
            privacy=privacy,
            warnings=privacy["warnings"],
            person=minimal,
            claims=[],
            conflicts=[],
            narrative=None,
            citations=[],
            sources=[],
        )

    _annotate_spouse_handles(filtered)
    conflicts = _person_conflicts(
        filtered,
        include_family=include_family,
        include_inherited=include_inherited,
    )
    event_infos = list(filtered.get("event_infos") or [])
    if include_family:
        event_infos.extend(filtered.get("family_event_infos") or [])
    claims = _build_claims(
        filtered,
        include_family=include_family,
        event_infos=event_infos,
        conflicts=conflicts,
        only_events=True,
        include_inherited=include_inherited,
    )
    claims = _chronological_claims(claims, filtered)
    events_truncated = len(claims) > max_events
    if events_truncated:
        claims = claims[:max_events]
    _assign_claim_ids(claims)

    early_types = {"birth", "baptism", "christening"}
    later_types = {"death", "burial", "cremation", "probate", "obituary"}
    early: list[dict[str, Any]] = []
    life: list[dict[str, Any]] = []
    family: list[dict[str, Any]] = []
    later: list[dict[str, Any]] = []
    for claim in claims:
        kind = claim["kind"]
        type_key = ""
        for info in event_infos:
            if info.get("fact_key") in (claim.get("fact_keys") or []):
                type_key = str(info.get("type_key") or "")
                break
        if kind in {"marriage", "divorce", "annulment"}:
            family.append(claim)
        elif type_key in early_types or kind == "birth":
            early.append(claim)
        elif type_key in later_types or kind == "death":
            later.append(claim)
        else:
            life.append(claim)
    conflict_claims = [
        claim for claim in claims if claim.get("conflict_keys")
    ]
    narrative, narrative_truncated = _render_narrative(
        claims=claims,
        sections=[
            ("Early life", early, False),
            ("Life events", life, False),
            ("Marriage and family", family, False),
            ("Later life", later, False),
            ("Conflicting evidence", conflict_claims, True),
        ],
        citation_style=citation_style,
        include_uncited=include_uncited,
        fallback_text="No cited facts are available for this person.",
    )
    warnings = list(filtered["privacy"]["warnings"])
    warnings.extend(_place_warnings(filtered))
    if events_truncated:
        warnings.append(f"Events were capped at {max_events}.")
    if narrative_truncated:
        warnings.append("The narrative was shortened to its size limit.")
    response_citations, response_sources = _prune_evidence_to_facts(
        _citation_refs(filtered["citations"]),
        filtered["sources"],
        filtered["facts"],
    )
    return _envelope(
        privacy=filtered["privacy"],
        warnings=warnings,
        truncated=bool(
            filtered.get("truncated")
            or events_truncated
            or narrative_truncated
        ),
        missing_handles=filtered.get("missing"),
        person=_person_summary(filtered),
        claims=claims,
        conflicts=conflicts,
        narrative=narrative,
        citations=response_citations,
        sources=response_sources,
    )


def _merge_privacy(
    target: dict[str, Any], source: dict[str, Any] | None
) -> None:
    if not source:
        return
    for key in ("omitted", "redacted"):
        for entry in source.get(key) or []:
            if entry not in target[key]:
                target[key].append(entry)
    target["unknown_living"] += int(source.get("unknown_living") or 0)
    for warning in source.get("warnings") or []:
        if warning not in target["warnings"]:
            target["warnings"].append(warning)


async def _redacted_name_map(
    ctx: Context,
    handles: Iterable[str],
    policy: PrivacyPolicy,
    privacy: dict[str, Any],
) -> dict[str, str]:
    ordered = _dedupe(handles)
    if not ordered:
        return {}
    try:
        people, truncated, missing = await _fetch_many(
            ctx, "person", ordered, MAX_RELATED_PEOPLE
        )
    except Exception:
        people, truncated, missing = [], True, []
    if truncated or missing:
        privacy["warnings"].append(
            "Related-person lookups were capped or incomplete."
        )
    names: dict[str, str] = {}
    for person in people:
        person_handle = person.get("handle")
        if not isinstance(person_handle, str) or not person_handle:
            continue
        if _is_private(person, policy):
            _add_omission(privacy, "person", person, reason="private")
            continue
        living: bool | None = None
        if policy.living != "include_all":
            living, info = await resolve_living_status(
                ctx, person_handle, policy
            )
            if living is None:
                privacy["unknown_living"] += 1
        redacted = redact_record(
            person, "person", policy, living=living
        )
        if redacted is None:
            _add_omission(
                privacy,
                "person",
                person,
                reason="living" if living else "living_unknown",
            )
            continue
        name = _name_display(redacted.get("primary_name"))
        if name:
            names[person_handle] = name
    for person_handle in missing:
        _add_omission(
            privacy,
            "person",
            None,
            handle=person_handle,
            reason="private",
        )
    return names


async def _family_member_bundle(
    ctx: Context,
    handle: str,
    *,
    policy: PrivacyPolicy,
    max_citations: int,
    include_inherited: bool,
) -> dict[str, Any]:
    bundle = await _person_bundle(
        ctx,
        handle,
        include_family=False,
        include_notes=False,
        include_media=False,
        max_citations=max_citations,
        include_inherited=include_inherited,
        event_types=VITAL_EVENT_TYPES,
    )
    return await _filter_bundle_for_privacy(
        ctx, bundle, policy, include_family=False
    )


async def gramps_get_family_group_sheet(
    ctx: Context,
    family_handle: Handle | None = None,
    person_handle: Handle | None = None,
    max_citations: Annotated[int, Field(ge=1, le=500)] = 100,
    max_members: Annotated[int, Field(ge=2, le=25)] = MAX_FAMILY_MEMBERS,
    include_inherited: bool = False,
    include_uncited: bool = False,
    citation_style: Literal["footnotes", "handles"] = "footnotes",
    policy: PrivacyPolicy | None = None,
) -> dict[str, Any]:
    """Build a privacy-filtered family group sheet.

    Supply exactly one of ``family_handle`` or ``person_handle``. A person
    with multiple families returns a disambiguation response instead of
    guessing which family to use.
    """

    policy = _coerce_policy(policy)
    if (family_handle is None) == (person_handle is None):
        raise ToolError(
            "Provide exactly one of family_handle or person_handle."
        )

    privacy = _new_privacy_summary(policy)
    privacy["warnings"].append(
        "Free-text notes and research logs are not semantically redacted."
    )
    if person_handle is not None:
        person, excluded, living, living_info = await _precheck_person(
            ctx, person_handle, policy
        )
        if excluded:
            privacy["anchor_excluded"] = True
            privacy["anchor_exclusion_reason"] = excluded
            _add_omission(
                privacy,
                "person",
                person,
                reason="private" if excluded == "private" else "living",
            )
            return _envelope(
                privacy=privacy,
                warnings=privacy["warnings"],
                family=None,
                parents=[],
                children=[],
                claims=[],
                narrative=None,
                citations=[],
                sources=[],
            )
        family_handles = [
            handle
            for handle in person.get("family_list") or []
            if isinstance(handle, str) and handle
        ]
        if not family_handles:
            return _envelope(
                privacy=privacy,
                warnings=[
                    *privacy["warnings"],
                    "No spouse or child family is recorded for this person.",
                ],
                family=None,
                parents=[],
                children=[],
                claims=[],
                narrative={
                    "format": "markdown",
                    "citation_style": citation_style,
                    "text": "No family is recorded for this person.",
                    "sections": [],
                    "references": [],
                    "claims_used": [],
                    "claims_omitted": [],
                },
                citations=[],
                sources=[],
            )
        if len(family_handles) > 1:
            families, families_truncated, _missing = await _fetch_many(
                ctx, "family", family_handles, MAX_FAMILY_MEMBERS
            )
            spouse_handles: list[str] = []
            for family in families:
                if _is_private(family, policy):
                    continue
                father = family.get("father_handle")
                mother = family.get("mother_handle")
                spouse = mother if person_handle == father else father
                if isinstance(spouse, str) and spouse:
                    spouse_handles.append(spouse)
            names = await _redacted_name_map(
                ctx, spouse_handles, policy, privacy
            )
            candidates = []
            for family in families:
                if _is_private(family, policy):
                    continue
                father = family.get("father_handle")
                mother = family.get("mother_handle")
                spouse = mother if person_handle == father else father
                spouse_ref = (
                    _handle_ref("person", spouse)
                    if isinstance(spouse, str) and spouse
                    else None
                )
                candidates.append(
                    {
                        "handle": family.get("handle"),
                        "gramps_id": family.get("gramps_id"),
                        "type": family.get("type"),
                        "spouse": spouse_ref,
                        "spouse_name": names.get(spouse)
                        if isinstance(spouse, str)
                        else None,
                    }
                )
            return _envelope(
                privacy=privacy,
                warnings=privacy["warnings"],
                truncated=families_truncated,
                needs_disambiguation=True,
                person=_handle_ref(
                    "person", person_handle, person.get("gramps_id")
                ),
                families=candidates,
                family=None,
                parents=[],
                children=[],
                claims=[],
                narrative=None,
                citations=[],
                sources=[],
            )
        family_handle = family_handles[0]

    assert family_handle is not None
    bundle = await _family_bundle(
        ctx,
        family_handle,
        max_citations=max_citations,
        include_inherited=include_inherited,
    )
    filtered = await _filter_bundle_for_privacy(
        ctx, bundle, policy, include_family=False
    )
    _merge_privacy(privacy, filtered.get("privacy"))
    if filtered.get("anchor_excluded"):
        return _envelope(
            privacy=privacy,
            warnings=privacy["warnings"],
            family=None,
            parents=[],
            children=[],
            claims=[],
            narrative=None,
            citations=[],
            sources=[],
        )
    family = filtered["object"]
    family_ref = _handle_ref(
        "family", family.get("handle"), family.get("gramps_id")
    )
    family_payload = {
        "handle": family.get("handle"),
        "gramps_id": family.get("gramps_id"),
        "type": family.get("type"),
    }

    father = family.get("father_handle")
    mother = family.get("mother_handle")
    child_handles: list[str] = []
    for ref in family.get("child_ref_list") or []:
        if not isinstance(ref, dict):
            continue
        ref_handle = ref.get("ref")
        if isinstance(ref_handle, str) and ref_handle:
            child_handles.append(ref_handle)
    member_specs: list[tuple[str, str]] = []
    if isinstance(father, str) and father:
        member_specs.append((father, "father"))
    if isinstance(mother, str) and mother:
        member_specs.append((mother, "mother"))
    member_specs.extend((handle, "child") for handle in child_handles)
    omitted_related = filtered.get("omitted_related_handles") or set()
    member_specs = [
        (handle, role)
        for handle, role in member_specs
        if handle not in omitted_related
    ]
    members_truncated = len(member_specs) > max_members
    if members_truncated:
        member_specs = member_specs[:max_members]
        privacy["warnings"].append(
            f"Family members were capped at {max_members}."
        )

    parent_entries: list[dict[str, Any]] = []
    child_entries: list[dict[str, Any]] = []
    member_claims: list[dict[str, Any]] = []
    all_citations: list[dict[str, Any]] = list(filtered.get("citations") or [])
    all_sources: list[dict[str, Any]] = list(filtered.get("sources") or [])
    member_bundles_truncated = False
    member_missing: dict[str, list[str]] = {}
    member_facts: list[dict[str, Any]] = []
    for member_handle, role in member_specs:
        try:
            member = await _family_member_bundle(
                ctx,
                member_handle,
                policy=policy,
                max_citations=max_citations,
                include_inherited=include_inherited,
            )
        except Exception:
            privacy["warnings"].append(
                "A family member could not be read and was omitted."
            )
            _add_omission(
                privacy,
                "person",
                None,
                handle=member_handle,
                reason="missing",
            )
            member_bundles_truncated = True
            continue
        _merge_privacy(privacy, member.get("privacy"))
        member_bundles_truncated = member_bundles_truncated or bool(
            member.get("truncated")
        )
        member_missing = _merge_missing_handles(
            member_missing, member.get("missing")
        )
        if member.get("anchor_excluded"):
            continue
        member_ref = _handle_ref(
            "person",
            member_handle,
            (member.get("person") or {}).get("gramps_id"),
        )
        member_name = (member.get("person_summary") or {}).get("name")
        claims = _build_claims(
            member,
            include_family=False,
            event_infos=member.get("event_infos") or [],
            subject=member_ref,
            subject_name=member_name,
            conflicts=[],
            only_events=True,
            include_inherited=include_inherited,
        )
        member_claims.extend(claims)
        member_facts.extend(member.get("facts") or [])
        all_citations.extend(member.get("citations") or [])
        all_sources.extend(member.get("sources") or [])
        entry: dict[str, Any] = {
            "person": member_ref,
            "name": member_name,
            "claim_ids": [],
            # Keep a back-reference so IDs can be filled after global
            # assignment.
            "_claims": claims,
        }
        if role == "child":
            child_entries.append(entry)
        else:
            parent_entries.append({"role": role, **entry})

    # Family events come from the family bundle's own event facts.
    _annotate_spouse_handles(filtered)
    father_name = next(
        (
            entry.get("name")
            for entry in parent_entries
            if entry.get("role") == "father"
        ),
        None,
    )
    mother_name = next(
        (
            entry.get("name")
            for entry in parent_entries
            if entry.get("role") == "mother"
        ),
        None,
    )
    family_subject_name = father_name or mother_name or "This family"
    family_name_map: dict[str, str] = {}
    if isinstance(father, str) and father_name:
        family_name_map[father] = father_name
    if isinstance(mother, str) and mother_name:
        family_name_map[mother] = mother_name
    for info in filtered.get("event_infos") or []:
        if father_name and mother_name:
            info["spouse_handle"] = mother
        else:
            info["spouse_handle"] = None
    family_claims = _build_claims(
        filtered,
        include_family=False,
        event_infos=filtered.get("event_infos") or [],
        subject=family_ref,
        subject_name=family_subject_name,
        conflicts=[],
        name_map=family_name_map,
        only_events=True,
        include_inherited=include_inherited,
    )
    family_conflicts = _conflicts_for_group(
        filtered.get("event_infos") or [],
        FAMILY_CONFLICT_TYPES,
        scope="family",
        family_handle=family.get("handle"),
        citation_map=filtered.get("citation_map") or {},
        tolerance_days=0,
        include_inherited=include_inherited,
    )
    # Re-render family claims with conflict metadata.
    if family_conflicts:
        family_claims = _build_claims(
            filtered,
            include_family=False,
            event_infos=filtered.get("event_infos") or [],
            subject=family_ref,
            subject_name=family_subject_name,
            conflicts=family_conflicts,
            name_map=family_name_map,
            only_events=True,
            include_inherited=include_inherited,
        )

    all_claims = [*member_claims, *family_claims]
    claims_truncated = len(all_claims) > MAX_CLAIMS
    if claims_truncated:
        all_claims = all_claims[:MAX_CLAIMS]
        privacy["warnings"].append(f"Claims were capped at {MAX_CLAIMS}.")
    _assign_claim_ids(all_claims)
    valid_claim_ids = {
        claim["claim_id"] for claim in all_claims if claim.get("claim_id")
    }
    family_claims = [
        claim
        for claim in family_claims
        if claim.get("claim_id") in valid_claim_ids
    ]
    for entry in [*parent_entries, *child_entries]:
        entry["claim_ids"] = [
            claim["claim_id"]
            for claim in entry.pop("_claims", [])
            if claim.get("claim_id") in valid_claim_ids
        ]
    for entry in [*parent_entries, *child_entries]:
        entry.pop("_claims", None)

    conflict_claims = [
        claim for claim in all_claims if claim.get("conflict_keys")
    ]
    narrative, narrative_truncated = _render_narrative(
        claims=all_claims,
        sections=[
            (
                "Parents",
                [
                    claim
                    for entry in parent_entries
                    for claim in all_claims
                    if claim["claim_id"] in entry["claim_ids"]
                ],
                False,
            ),
            (
                "Children",
                [
                    claim
                    for entry in child_entries
                    for claim in all_claims
                    if claim["claim_id"] in entry["claim_ids"]
                ],
                False,
            ),
            ("Family events", family_claims, False),
            ("Conflicting evidence", conflict_claims, True),
        ],
        citation_style=citation_style,
        include_uncited=include_uncited,
        fallback_text="No cited facts are available for this family.",
    )
    warnings = list(privacy["warnings"])
    warnings.extend(_place_warnings(filtered))
    if narrative_truncated:
        warnings.append("The narrative was shortened to its size limit.")
    response_citations, response_sources = _prune_evidence_to_facts(
        _citation_refs(all_citations),
        all_sources,
        [*filtered["facts"], *member_facts],
    )
    return _envelope(
        privacy=privacy,
        warnings=warnings,
        truncated=bool(
            filtered.get("truncated")
            or member_bundles_truncated
            or members_truncated
            or claims_truncated
            or narrative_truncated
        ),
        missing_handles=_merge_missing_handles(
            filtered.get("missing"), member_missing
        ),
        family=family_payload,
        parents=parent_entries,
        children=child_entries,
        claims=all_claims,
        narrative=narrative,
        citations=response_citations,
        sources=response_sources,
    )


_RECORD_TYPE_DETAILS: dict[str, dict[str, Any]] = {
    "civil_birth_registration": {
        "title": "Civil birth registration",
        "expected": ["date of birth", "place of birth", "parents' names"],
    },
    "church_baptism_or_christening": {
        "title": "Church baptism or christening record",
        "expected": ["baptism date", "parents' names", "officiant"],
    },
    "census_household": {
        "title": "Census household schedule",
        "expected": ["household members", "ages", "residence"],
    },
    "family_bible_or_family_record": {
        "title": "Family Bible or family record",
        "expected": ["family events", "relationships"],
    },
    "civil_death_registration": {
        "title": "Civil death registration",
        "expected": ["date of death", "place of death", "informant"],
    },
    "burial_or_cemetery": {
        "title": "Burial or cemetery record",
        "expected": ["burial date", "cemetery", "grave location"],
    },
    "probate_or_will": {
        "title": "Probate or will",
        "expected": ["heirs", "family relationships", "property"],
    },
    "obituary_or_newspaper": {
        "title": "Obituary or newspaper notice",
        "expected": ["death date", "family members", "biographical details"],
    },
    "birth_or_baptism_record_naming_parents": {
        "title": "Birth or baptism record naming parents",
        "expected": ["parents' names", "birth date", "birth place"],
    },
    "marriage_record_naming_parents": {
        "title": "Marriage record naming parents",
        "expected": ["parents' names", "marriage date", "spouses"],
    },
    "original_record_for_fact": {
        "title": "Original record for the fact",
        "expected": ["a citation supporting the recorded value"],
    },
    "independent_vital_record": {
        "title": "Independent vital record",
        "expected": ["independent confirmation of the fact"],
    },
    "census_or_church_record": {
        "title": "Census or church record",
        "expected": ["independent confirmation of the fact"],
    },
    "original_record_for_conflicting_fact": {
        "title": "Original records for the conflicting fact",
        "expected": ["evidence for each conflicting value"],
    },
    "contemporary_census_or_church_record": {
        "title": "Contemporary census or church record",
        "expected": ["a contemporary independent account"],
    },
    "identify_source_for_citation": {
        "title": "Identify the source for the citation",
        "expected": ["the source record referenced by the citation"],
    },
}

_GAP_RECORD_TYPES = {
    "missing_birth": [
        "civil_birth_registration",
        "church_baptism_or_christening",
        "census_household",
        "family_bible_or_family_record",
    ],
    "missing_birth_date": [
        "civil_birth_registration",
        "church_baptism_or_christening",
        "family_bible_or_family_record",
    ],
    "missing_birth_place": [
        "civil_birth_registration",
        "church_baptism_or_christening",
        "census_household",
    ],
    "missing_death": [
        "civil_death_registration",
        "burial_or_cemetery",
        "probate_or_will",
        "obituary_or_newspaper",
    ],
    "missing_death_date": [
        "civil_death_registration",
        "burial_or_cemetery",
        "obituary_or_newspaper",
    ],
    "missing_death_place": [
        "civil_death_registration",
        "burial_or_cemetery",
        "obituary_or_newspaper",
    ],
    "missing_parents": [
        "birth_or_baptism_record_naming_parents",
        "census_household",
        "probate_or_will",
        "marriage_record_naming_parents",
    ],
    "incomplete_parent_data": [
        "birth_or_baptism_record_naming_parents",
        "census_household",
        "probate_or_will",
        "marriage_record_naming_parents",
    ],
    "uncited_fact": ["original_record_for_fact"],
    "single_source_fact": [
        "independent_vital_record",
        "census_or_church_record",
    ],
    "low_confidence_fact": [
        "independent_vital_record",
        "original_record_for_fact",
    ],
    "conflicting_fact": [
        "original_record_for_conflicting_fact",
        "contemporary_census_or_church_record",
    ],
    "citation_without_source": ["identify_source_for_citation"],
}


def _record_types_for_gap(gap_type: str) -> list[str]:
    return list(_GAP_RECORD_TYPES.get(gap_type, []))


def _question_for_gap(
    gap: dict[str, Any],
    *,
    person_name: str,
    facts_by_key: dict[str, dict[str, Any]],
    conflicts: list[dict[str, Any]],
) -> tuple[str, list[dict[str, Any]], list[str]]:
    gap_type = str(gap.get("type") or "")
    fact_key = gap.get("fact_key")
    fact = facts_by_key.get(str(fact_key)) if fact_key else None
    based_on = [
        {
            "type": gap_type,
            "fact_key": fact_key if isinstance(fact_key, str) else None,
            "conflict_key": None,
        }
    ]
    label = str((fact or {}).get("label") or "fact")
    value = (fact or {}).get("value")
    if gap_type == "missing_parents":
        question = f"Who were {person_name}'s parents?"
    elif gap_type == "missing_birth":
        question = f"What records document {person_name}'s birth?"
    elif gap_type == "missing_birth_date":
        question = f"What is the exact date of {person_name}'s birth?"
    elif gap_type == "missing_birth_place":
        question = f"Where was {person_name} born?"
    elif gap_type == "missing_death":
        question = f"What records document {person_name}'s death?"
    elif gap_type == "missing_death_date":
        question = f"What is the exact date of {person_name}'s death?"
    elif gap_type == "missing_death_place":
        question = f"Where did {person_name} die?"
    elif gap_type == "uncited_fact":
        question = f"What source supports the {label} recorded as {value}?"
    elif gap_type == "single_source_fact":
        question = f"Is there an independent source for {label}?"
    elif gap_type == "low_confidence_fact":
        question = f"Can a more reliable source confirm {label}?"
    elif gap_type == "conflicting_fact":
        conflict = next(
            (
                item
                for item in conflicts
                if fact_key in (item.get("fact_keys") or [])
            ),
            None,
        )
        if conflict:
            based_on[0]["conflict_key"] = conflict.get("conflict_key")
            event_type = conflict.get("event_type") or "event"
            dimension = conflict.get("dimension") or "value"
            values = ", ".join(
                str(item) for item in conflict.get("distinct_values") or []
            )
            question = (
                f"Which {event_type} {dimension} is correct: {values}?"
            )
        else:
            question = f"Which value is correct for {label}?"
    elif gap_type == "citation_without_source":
        question = "Which source does the citation belong to?"
    elif gap_type == "no_research_log":
        question = f"What research has already been done on {person_name}?"
    elif gap_type == "incomplete_parent_data":
        question = f"What records could identify {person_name}'s parents?"
    elif gap_type == "incomplete_event_data":
        question = f"Which events are missing from {person_name}'s record?"
    else:
        question = f"What evidence is needed for {person_name}'s {label}?"
    return question, based_on, _record_types_for_gap(gap_type)


async def gramps_suggest_research_questions(
    ctx: Context,
    handle: Handle,
    include_family: bool = True,
    include_research_log: bool = True,
    max_citations: Annotated[int, Field(ge=1, le=500)] = 100,
    limit: Annotated[int, Field(ge=1, le=50)] = 20,
    policy: PrivacyPolicy | None = None,
) -> dict[str, Any]:
    """Suggest deterministic research questions from gaps and conflicts."""

    policy = _coerce_policy(policy)
    person, excluded, living, living_info = await _precheck_person(
        ctx, handle, policy
    )
    if excluded:
        privacy = _new_privacy_summary(policy)
        privacy["anchor_excluded"] = True
        privacy["anchor_exclusion_reason"] = excluded
        privacy["warnings"].append(
            "Free-text notes and research logs are not semantically redacted."
        )
        _add_omission(
            privacy,
            "person",
            person,
            reason="private" if excluded == "private" else "living",
        )
        minimal = _minimal_person(person.get("handle"), person.get("gramps_id"))
        return _envelope(
            privacy=privacy,
            warnings=privacy["warnings"],
            person=minimal,
            questions=[],
            prior_next_steps=[],
            counts={"questions": 0, "high": 0, "medium": 0, "low": 0, "info": 0},
        )

    bundle = await _person_bundle(
        ctx,
        handle,
        include_family=include_family,
        include_notes=False,
        include_media=False,
        max_citations=max_citations,
        include_inherited=False,
    )
    filtered = await _filter_bundle_for_privacy(
        ctx, bundle, policy, include_family=include_family
    )
    if filtered.get("anchor_excluded"):
        privacy = filtered["privacy"]
        return _envelope(
            privacy=privacy,
            warnings=privacy["warnings"],
            person=_minimal_person(person.get("handle"), person.get("gramps_id")),
            questions=[],
            prior_next_steps=[],
            counts={"questions": 0, "high": 0, "medium": 0, "low": 0, "info": 0},
        )
    _annotate_spouse_handles(filtered)
    conflicts = _person_conflicts(
        filtered, include_family=include_family, include_inherited=False
    )
    if include_research_log:
        research = await _filtered_research_log(
            ctx,
            "person",
            handle,
            include_related=True,
            limit=50,
            include_family=include_family,
            policy=policy,
        )
    else:
        research = {
            "entries": [],
            "count": 0,
            "malformed": [],
            "truncated": False,
            "complete": True,
            "private_notes_removed": 0,
        }
    warnings = list(filtered["privacy"]["warnings"])
    if research.get("private_notes_removed"):
        warnings.append(
            "Private research-log notes were omitted; the research log is "
            "incomplete."
        )
    if filtered.get("gaps_suppressed"):
        gaps: list[dict[str, Any]] = []
        gaps_truncated = False
        warnings.append(
            "Research-gap questions were skipped because the person's "
            "record is restricted by privacy policy."
        )
    else:
        gaps, gaps_truncated = _research_gaps(
            filtered["person"],
            filtered["facts"],
            _citations_for_gaps(filtered),
            conflicts,
            filtered["event_infos"],
            filtered.get("living"),
            research["entries"],
            include_research_log=include_research_log,
            events_complete=filtered["events_complete"],
            research_log_complete=bool(research.get("complete")),
            parent_data_complete=bool(
                filtered.get("parent_data_complete", True)
            ),
            check_parents=include_family,
        )
    facts_by_key = {
        str(fact.get("fact_key")): fact
        for fact in filtered["facts"]
        if isinstance(fact.get("fact_key"), str)
    }
    person_name = (
        (filtered.get("person_summary") or {}).get("name")
        or (filtered.get("person") or {}).get("handle")
        or "this person"
    )
    questions: list[dict[str, Any]] = []
    seen: set[tuple[str, Any]] = set()
    for gap in gaps:
        gap_type = str(gap.get("type") or "")
        key = (gap_type, gap.get("fact_key"))
        if key in seen:
            continue
        seen.add(key)
        question_text, based_on, record_types = _question_for_gap(
            gap,
            person_name=person_name,
            facts_by_key=facts_by_key,
            conflicts=conflicts,
        )
        severity = str(gap.get("severity") or "info")
        priority = severity if severity in {"high", "medium", "low", "info"} else "info"
        related = [
            _handle_ref(
                "person",
                (filtered.get("person") or {}).get("handle"),
                (filtered.get("person") or {}).get("gramps_id"),
            )
        ]
        related = [ref for ref in related if ref]
        questions.append(
            {
                "question_id": "",
                "question": question_text,
                "priority": priority,
                "based_on": based_on,
                "related": related,
                "suggested_record_types": record_types,
                "status": "open",
            }
        )
    severity_order = {"high": 0, "medium": 1, "low": 2, "info": 3}
    questions.sort(
        key=lambda item: (
            severity_order.get(str(item.get("priority")), 99),
            str((item.get("based_on") or [{}])[0].get("type") or ""),
            str(item.get("question") or ""),
        )
    )
    questions_truncated = len(questions) > min(limit, MAX_QUESTIONS)
    questions = questions[: min(limit, MAX_QUESTIONS)]
    for index, question_item in enumerate(questions, start=1):
        question_item["question_id"] = f"question_{index}"
    prior_next_steps: list[dict[str, Any]] = []
    seen_steps: set[str] = set()
    for entry in research["entries"]:
        for step in entry.get("next_steps") or []:
            if not isinstance(step, str) or not step or step in seen_steps:
                continue
            seen_steps.add(step)
            prior_next_steps.append(
                {
                    "text": step,
                    "entry_id": entry.get("entry_id"),
                    "note_handle": entry.get("note_handle"),
                }
            )
    counts = {
        "questions": len(questions),
        "high": sum(1 for q in questions if q["priority"] == "high"),
        "medium": sum(1 for q in questions if q["priority"] == "medium"),
        "low": sum(1 for q in questions if q["priority"] == "low"),
        "info": sum(1 for q in questions if q["priority"] == "info"),
    }
    return _envelope(
        privacy=filtered["privacy"],
        warnings=warnings,
        truncated=bool(
            filtered.get("truncated")
            or research.get("truncated")
            or gaps_truncated
            or questions_truncated
        ),
        missing_handles=_merge_missing_handles(
            filtered.get("missing"), research.get("missing_handles")
        ),
        person=_person_summary(filtered),
        questions=questions,
        prior_next_steps=prior_next_steps,
        counts=counts,
    )


def _related_for_fact_key(
    fact_key: str | None, person: dict[str, Any]
) -> list[dict[str, Any]]:
    related: list[dict[str, Any]] = []
    person_ref = _handle_ref(
        "person", person.get("handle"), person.get("gramps_id")
    )
    if person_ref:
        related.append(person_ref)
    if not fact_key:
        return related
    if fact_key.startswith("event:"):
        ref = _handle_ref("event", fact_key[len("event:") :])
        if ref:
            related.append(ref)
    elif fact_key.startswith("parent_family:"):
        ref = _handle_ref(
            "family", fact_key[len("parent_family:") :]
        )
        if ref:
            related.append(ref)
    elif fact_key.startswith("family:"):
        ref = _handle_ref("family", fact_key[len("family:") :])
        if ref:
            related.append(ref)
    elif fact_key.startswith("child:"):
        child_handle = fact_key.rsplit(":", 1)[-1]
        ref = _handle_ref("person", child_handle)
        if ref:
            related.append(ref)
    return related


async def gramps_recommend_next_records(
    ctx: Context,
    handle: Handle,
    include_family: bool = True,
    max_citations: Annotated[int, Field(ge=1, le=500)] = 100,
    limit: Annotated[int, Field(ge=1, le=50)] = 20,
    policy: PrivacyPolicy | None = None,
) -> dict[str, Any]:
    """Recommend record searches from gaps and conflicts.

    Recommendations are search suggestions only. They never assert that a
    record exists or infer a jurisdiction or date range.
    """

    policy = _coerce_policy(policy)
    person, excluded, living, living_info = await _precheck_person(
        ctx, handle, policy
    )
    if excluded:
        privacy = _new_privacy_summary(policy)
        privacy["anchor_excluded"] = True
        privacy["anchor_exclusion_reason"] = excluded
        privacy["warnings"].append(
            "Free-text notes and research logs are not semantically redacted."
        )
        _add_omission(
            privacy,
            "person",
            person,
            reason="private" if excluded == "private" else "living",
        )
        minimal = _minimal_person(person.get("handle"), person.get("gramps_id"))
        return _envelope(
            privacy=privacy,
            warnings=privacy["warnings"],
            person=minimal,
            context={
                "places": [],
                "dates": [],
                "note": "Known facts only; no date ranges or jurisdictions are inferred.",
            },
            recommendations=[],
            known_repositories=[],
            counts={"recommendations": 0, "high": 0, "medium": 0, "low": 0},
        )

    bundle = await _person_bundle(
        ctx,
        handle,
        include_family=include_family,
        include_notes=False,
        include_media=False,
        max_citations=max_citations,
        include_inherited=False,
    )
    filtered = await _filter_bundle_for_privacy(
        ctx, bundle, policy, include_family=include_family
    )
    if filtered.get("anchor_excluded"):
        privacy = filtered["privacy"]
        return _envelope(
            privacy=privacy,
            warnings=privacy["warnings"],
            person=_minimal_person(person.get("handle"), person.get("gramps_id")),
            context={
                "places": [],
                "dates": [],
                "note": "Known facts only; no date ranges or jurisdictions are inferred.",
            },
            recommendations=[],
            known_repositories=[],
            counts={"recommendations": 0, "high": 0, "medium": 0, "low": 0},
        )
    _annotate_spouse_handles(filtered)
    conflicts = _person_conflicts(
        filtered, include_family=include_family, include_inherited=False
    )
    warnings = list(filtered["privacy"]["warnings"])
    if filtered.get("gaps_suppressed"):
        gaps: list[dict[str, Any]] = []
        gaps_truncated = False
        warnings.append(
            "Record recommendations were skipped because the person's "
            "record is restricted by privacy policy."
        )
    else:
        gaps, gaps_truncated = _research_gaps(
            filtered["person"],
            filtered["facts"],
            _citations_for_gaps(filtered),
            conflicts,
            filtered["event_infos"],
            filtered.get("living"),
            [],
            include_research_log=False,
            events_complete=filtered["events_complete"],
            research_log_complete=True,
            parent_data_complete=bool(
                filtered.get("parent_data_complete", True)
            ),
            check_parents=include_family,
        )

    places_context: list[dict[str, Any]] = []
    place_fact_keys: dict[str, list[str]] = {}
    for info in [
        *(filtered.get("event_infos") or []),
        *(filtered.get("family_event_infos") or []),
    ]:
        place_handle = info.get("place_handle")
        if (
            info.get("place_status") == "fetched"
            and isinstance(place_handle, str)
            and place_handle
        ):
            place_fact_keys.setdefault(place_handle, []).append(
                str(info.get("fact_key"))
            )
    for place_handle, fact_keys in place_fact_keys.items():
        place = (filtered.get("place_map") or {}).get(place_handle)
        if not place:
            continue
        places_context.append(
            {
                "handle": place_handle,
                "title": _place_label(place),
                "fact_keys": _dedupe(fact_keys),
            }
        )
    dates_context: list[dict[str, Any]] = []
    for info in [
        *(filtered.get("event_infos") or []),
        *(filtered.get("family_event_infos") or []),
    ]:
        if info.get("date_value"):
            dates_context.append(
                {
                    "label": str(info.get("type") or "Event"),
                    "value": info.get("date_value"),
                    "fact_key": info.get("fact_key"),
                }
            )

    recommendations: list[dict[str, Any]] = []
    seen_recommendations: set[tuple[str, Any, Any]] = set()
    for gap in gaps:
        gap_type = str(gap.get("type") or "")
        fact_key = gap.get("fact_key")
        conflict_key = None
        if gap_type == "conflicting_fact":
            conflict = next(
                (
                    item
                    for item in conflicts
                    if fact_key in (item.get("fact_keys") or [])
                ),
                None,
            )
            if conflict:
                conflict_key = conflict.get("conflict_key")
        for record_type in _record_types_for_gap(gap_type):
            key = (record_type, fact_key, conflict_key)
            if key in seen_recommendations:
                continue
            seen_recommendations.add(key)
            details = _RECORD_TYPE_DETAILS.get(record_type, {})
            severity = str(gap.get("severity") or "low")
            priority = severity if severity in {"high", "medium", "low"} else "low"
            recommendations.append(
                {
                    "recommendation_id": "",
                    "priority": priority,
                    "record_type": record_type,
                    "title": details.get("title") or record_type.replace("_", " "),
                    "rationale": (
                        f"{gap.get('message') or gap_type}. Search for "
                        f"{details.get('title') or record_type}; this is a "
                        "suggestion, not a claim that the record exists."
                    ),
                    "based_on": [
                        {
                            "type": gap_type,
                            "fact_key": fact_key if isinstance(fact_key, str) else None,
                            "conflict_key": conflict_key,
                        }
                    ],
                    "expected_evidence": list(details.get("expected") or []),
                    "related": _related_for_fact_key(
                        fact_key if isinstance(fact_key, str) else None,
                        filtered.get("person") or {},
                    ),
                    "warnings": [],
                }
            )
    severity_order = {"high": 0, "medium": 1, "low": 2}
    recommendations.sort(
        key=lambda item: (
            severity_order.get(str(item.get("priority")), 99),
            str(item.get("record_type") or ""),
            str((item.get("based_on") or [{}])[0].get("fact_key") or ""),
        )
    )
    recommendations_truncated = len(recommendations) > min(
        limit, MAX_RECOMMENDATIONS
    )
    recommendations = recommendations[: min(limit, MAX_RECOMMENDATIONS)]
    for index, recommendation in enumerate(recommendations, start=1):
        recommendation["recommendation_id"] = f"recommendation_{index}"

    # Repositories already referenced by sources that survive on claims.
    # This is not a holdings claim.
    _, repository_source_list = _prune_evidence_to_facts(
        [],
        filtered.get("sources") or [],
        filtered["facts"],
    )
    repository_sources: dict[str, list[str]] = {}
    for source in repository_source_list:
        source_handle = source.get("handle")
        if not isinstance(source_handle, str):
            continue
        for repo_handle in source.get("repository_handles") or []:
            if isinstance(repo_handle, str) and repo_handle:
                repository_sources.setdefault(repo_handle, []).append(
                    source_handle
                )
    known_repositories: list[dict[str, Any]] = []
    private_handles = filtered.get("private_handles") or set()
    repository_handles = [
        handle
        for handle in repository_sources
        if handle not in private_handles
    ]
    repos_truncated = False
    repos_missing: list[str] = []
    if repository_handles:
        try:
            repositories, repos_truncated, repos_missing = await _fetch_many(
                ctx,
                "repository",
                repository_handles,
                MAX_KNOWN_REPOSITORIES,
            )
        except Exception:
            repositories, repos_truncated, repos_missing = [], True, []
        if repos_truncated or repos_missing:
            warnings.append(
                "Known-repository lookups were capped or incomplete."
            )
        for repository in repositories:
            repo_handle = repository.get("handle")
            if not isinstance(repo_handle, str) or not repo_handle:
                continue
            if repo_handle in private_handles or _is_private(
                repository, policy
            ):
                continue
            known_repositories.append(
                {
                    "handle": repo_handle,
                    "gramps_id": repository.get("gramps_id"),
                    "name": repository.get("name"),
                    "source_handles": _dedupe(
                        repository_sources.get(repo_handle) or []
                    ),
                    "note": (
                        "Already referenced in this tree; not a claim of "
                        "holdings."
                    ),
                }
            )
    counts = {
        "recommendations": len(recommendations),
        "high": sum(1 for r in recommendations if r["priority"] == "high"),
        "medium": sum(1 for r in recommendations if r["priority"] == "medium"),
        "low": sum(1 for r in recommendations if r["priority"] == "low"),
    }
    return _envelope(
        privacy=filtered["privacy"],
        warnings=warnings,
        truncated=bool(
            filtered.get("truncated")
            or gaps_truncated
            or recommendations_truncated
            or repos_truncated
            or repos_missing
        ),
        missing_handles=filtered.get("missing"),
        person=_person_summary(filtered),
        context={
            "places": places_context,
            "dates": dates_context,
            "note": (
                "Known facts only; no date ranges or jurisdictions are "
                "inferred."
            ),
        },
        recommendations=recommendations,
        known_repositories=known_repositories,
        counts=counts,
    )


_ROUTER_FORBIDDEN_TOOLS = frozenset(
    {
        "gramps_semantic_index",
        "gramps_apply_proposal",
        "gramps_propose_create",
        "gramps_propose_update",
        "gramps_propose_merge",
        "gramps_comment_proposal",
        "gramps_approve_proposal",
        "gramps_reject_proposal",
    }
)

_INTENT_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("privacy", re.compile(r"\b(privacy|redact\w*|living)\b", re.IGNORECASE)),
    (
        "duplicates",
        re.compile(r"\b(duplicate\w*|merge|same person)\b", re.IGNORECASE),
    ),
    (
        "uncited",
        re.compile(r"\b(uncited|unsourced|missing source)\b", re.IGNORECASE),
    ),
    (
        "research_log",
        re.compile(
            r"\b(research log|prior search\w*|search history)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "briefing",
        re.compile(
            r"\b(briefing|summary|overview|what do we know)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "family_group_sheet",
        re.compile(
            r"\b(family group|family sheet|group sheet)\b", re.IGNORECASE
        ),
    ),
    (
        "biography",
        re.compile(r"\b(biography|life story|narrative)\b", re.IGNORECASE),
    ),
    (
        "questions",
        re.compile(
            r"\b(unresolved|research questions|what should i research|"
            r"next steps)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "recommendations",
        re.compile(
            r"\b(next record\w*|what records|recommend\w*|"
            r"where should i look)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "conflicts",
        re.compile(
            r"\b(conflict\w*|contradict\w*|disagree\w*|inconsistent)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "evidence",
        re.compile(
            r"\b(evidence for|proof|sources for|citations for|support)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "relationship",
        re.compile(
            r"\b(relationship|related|cousin|ancestor\w*|descendant\w*)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "semantic",
        re.compile(
            r"\b(semantic\w*|similar meaning|conceptually)\b", re.IGNORECASE
        ),
    ),
]

_FOCUS_PATTERNS = {
    "birth": re.compile(r"\b(birth|born|baptism|christening)\b", re.IGNORECASE),
    "death": re.compile(r"\b(death|died|burial|probate)\b", re.IGNORECASE),
    "marriage": re.compile(
        r"\b(marriage|married|spouse|divorce)\b", re.IGNORECASE
    ),
    "parents": re.compile(r"\b(parents?|father|mother)\b", re.IGNORECASE),
    "family": re.compile(r"\b(family|children|child)\b", re.IGNORECASE),
    "sources": re.compile(r"\b(sources?|citations?)\b", re.IGNORECASE),
}

_PERSON_QUERY_STOP_WORDS = {
    "a",
    "about",
    "an",
    "ancestor",
    "ancestors",
    "and",
    "are",
    "biography",
    "birth",
    "born",
    "briefing",
    "between",
    "burial",
    "citation",
    "citations",
    "conceptually",
    "conflict",
    "conflicts",
    "contradict",
    "cousin",
    "death",
    "descendant",
    "descendants",
    "died",
    "divorce",
    "do",
    "does",
    "duplicate",
    "duplicates",
    "evidence",
    "family",
    "father",
    "find",
    "for",
    "group",
    "history",
    "in",
    "is",
    "know",
    "life",
    "living",
    "log",
    "logs",
    "look",
    "marriage",
    "married",
    "meaning",
    "merge",
    "missing",
    "mother",
    "narrative",
    "next",
    "of",
    "on",
    "overview",
    "parents",
    "people",
    "person",
    "privacy",
    "proof",
    "question",
    "questions",
    "recommend",
    "record",
    "records",
    "redact",
    "related",
    "relationship",
    "research",
    "same",
    "search",
    "semantic",
    "sheet",
    "should",
    "show",
    "similar",
    "source",
    "sources",
    "spouse",
    "story",
    "summary",
    "support",
    "tell",
    "the",
    "to",
    "unresolved",
    "unsourced",
    "was",
    "we",
    "were",
    "what",
    "where",
    "which",
    "who",
    "whom",
    "with",
}


def _router_config(ctx: Context) -> dict[str, Any]:
    try:
        lifespan = ctx.request_context.lifespan_context
    except Exception:
        return {}
    config = lifespan.get("server_config") if hasattr(lifespan, "get") else None
    return config if isinstance(config, dict) else {}


def _router_tool_enabled(ctx: Context, name: str) -> bool:
    if name in _ROUTER_FORBIDDEN_TOOLS:
        return False
    config = _router_config(ctx)
    toolsets = frozenset(config.get("toolsets") or ["all"])
    return tool_enabled(
        name,
        toolsets=toolsets,
        writes_enabled=bool(config.get("writes_enabled", False)),
        admin_enabled=bool(config.get("admin_enabled", False)),
        extra_write_names=frozenset(),
    )


def _derive_person_query(query: str) -> str:
    without_possessives = re.sub(r"['’]s\b", "", query)
    tokens = re.findall(r"[A-Za-z0-9]+", without_possessives)
    kept = [
        token
        for token in tokens
        if token.casefold() not in _PERSON_QUERY_STOP_WORDS
    ]
    return " ".join(kept)


def _detect_intent(query: str) -> tuple[str, list[str]]:
    matched: list[str] = []
    for intent, pattern in _INTENT_PATTERNS:
        if pattern.search(query):
            matched.append(f"intent:{intent}")
            return intent, matched
    return "search", matched


def _focus_for_query(query: str) -> list[str]:
    return [
        focus
        for focus, pattern in _FOCUS_PATTERNS.items()
        if pattern.search(query)
    ]


def _infer_search_types(query: str) -> list[SearchType]:
    types: list[SearchType] = []
    mapping = [
        ("source", re.compile(r"\bsources?\b", re.IGNORECASE)),
        ("citation", re.compile(r"\bcitations?\b", re.IGNORECASE)),
        ("place", re.compile(r"\bplaces?\b", re.IGNORECASE)),
        ("event", re.compile(r"\bevents?\b", re.IGNORECASE)),
        ("family", re.compile(r"\bfamil(?:y|ies)\b", re.IGNORECASE)),
        (
            "person",
            re.compile(r"\b(person|people|who)\b", re.IGNORECASE),
        ),
        ("note", re.compile(r"\bnotes?\b", re.IGNORECASE)),
        ("media", re.compile(r"\b(media|photos?|images?)\b", re.IGNORECASE)),
    ]
    for object_type, pattern in mapping:
        if pattern.search(query):
            types.append(object_type)  # type: ignore[arg-type]
    if not types:
        return [
            "person",
            "family",
            "event",
            "place",
            "source",
            "citation",
        ]
    return types


def _object_title(object_type: str, obj: dict[str, Any]) -> str:
    if object_type == "person":
        return _name_display(obj.get("primary_name")) or str(
            obj.get("gramps_id") or obj.get("handle") or ""
        )
    if object_type == "family":
        family_type = obj.get("type") or "Family"
        gramps_id = obj.get("gramps_id")
        return f"{family_type} family" + (f" ({gramps_id})" if gramps_id else "")
    if object_type == "event":
        event_type = obj.get("type") or "Event"
        description = obj.get("description")
        return f"{event_type}: {description}" if description else str(event_type)
    if object_type == "place":
        title = obj.get("title")
        if isinstance(title, str) and title:
            return title
        name = obj.get("name")
        if isinstance(name, dict) and name.get("value"):
            return str(name["value"])
        return str(obj.get("gramps_id") or obj.get("handle") or "")
    if object_type == "source":
        return str(
            obj.get("title")
            or obj.get("gramps_id")
            or obj.get("handle")
            or ""
        )
    if object_type == "citation":
        gramps_id = obj.get("gramps_id") or obj.get("handle") or ""
        page = obj.get("page")
        return f"Citation {gramps_id}" + (f", p. {page}" if page else "")
    if object_type == "repository":
        return str(
            obj.get("name")
            or obj.get("gramps_id")
            or obj.get("handle")
            or ""
        )
    if object_type == "media":
        return str(
            obj.get("desc")
            or obj.get("gramps_id")
            or obj.get("handle")
            or ""
        )
    if object_type == "note":
        return f"Note {obj.get('gramps_id') or obj.get('handle') or ''}".strip()
    return str(obj.get("gramps_id") or obj.get("handle") or "")


def _object_snippet(object_type: str, obj: dict[str, Any]) -> str | None:
    if object_type in {"note", "media"}:
        return None
    if object_type == "person":
        return _name_display(obj.get("primary_name")) or None
    if object_type == "event":
        bits = [str(obj.get("type") or "")]
        date_text = _date_display(
            obj.get("date") if isinstance(obj.get("date"), dict) else None
        )
        if date_text:
            bits.append(date_text)
        if obj.get("description"):
            bits.append(str(obj["description"]))
        return ", ".join(bit for bit in bits if bit) or None
    if object_type == "source":
        bits = [str(obj.get("title") or ""), str(obj.get("author") or "")]
        return ", ".join(bit for bit in bits if bit) or None
    if object_type == "citation":
        page = obj.get("page")
        return f"page {page}" if page else None
    if object_type == "place":
        return _object_title(object_type, obj) or None
    if object_type == "family":
        return _object_title(object_type, obj) or None
    if object_type == "repository":
        return _object_title(object_type, obj) or None
    return None


def _is_person_record(value: Any) -> bool:
    return isinstance(value, dict) and (
        value.get("_class") == "Person"
        or ("handle" in value and "primary_name" in value)
    )


async def _redact_person_records(
    ctx: Context,
    records: list[dict[str, Any]],
    policy: PrivacyPolicy,
) -> dict[str, dict[str, Any] | None]:
    """Return redacted person records keyed by handle (None = omitted)."""

    people = [record for record in records if isinstance(record, dict)]
    private_handles = await resolve_private_references(ctx, people, policy)
    redacted_by_handle: dict[str, dict[str, Any] | None] = {}
    for person in people:
        handle = person.get("handle")
        if not isinstance(handle, str) or not handle:
            continue
        if _is_private(person, policy):
            redacted_by_handle[handle] = None
            continue
        living: bool | None = None
        if policy.living != "include_all":
            living, _info = await resolve_living_status(
                ctx, handle, policy
            )
        redacted_by_handle[handle] = redact_record(
            person,
            "person",
            policy,
            living=living,
            private_handles=private_handles,
            preserve_family_refs=True,
        )
    return redacted_by_handle


async def _redact_person_items(
    ctx: Context,
    items: list[dict[str, Any]],
    policy: PrivacyPolicy,
) -> list[dict[str, Any]]:
    redacted_by_handle = await _redact_person_records(ctx, items, policy)
    redacted_items: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        handle = item.get("handle")
        if not isinstance(handle, str):
            continue
        redacted = redacted_by_handle.get(handle)
        if redacted is not None:
            redacted_items.append(redacted)
    return redacted_items


async def _redact_nested_people(
    ctx: Context,
    value: Any,
    policy: PrivacyPolicy,
) -> Any:
    """Redact person records embedded in a relationship payload."""

    people: list[dict[str, Any]] = []

    def collect(item: Any) -> None:
        if isinstance(item, dict):
            if _is_person_record(item):
                people.append(item)
            for child in item.values():
                collect(child)
        elif isinstance(item, list):
            for child in item:
                collect(child)

    collect(value)
    redacted_by_handle = await _redact_person_records(ctx, people, policy)
    missing = object()

    def rebuild(item: Any) -> Any:
        if isinstance(item, dict):
            if _is_person_record(item):
                handle = item.get("handle")
                if not isinstance(handle, str):
                    return missing
                redacted = redacted_by_handle.get(handle, missing)
                return missing if redacted is None else redacted
            result: dict[str, Any] = {}
            for key, child in item.items():
                rebuilt = rebuild(child)
                if rebuilt is not missing:
                    result[key] = rebuilt
            return result
        if isinstance(item, list):
            result_list: list[Any] = []
            for child in item:
                rebuilt = rebuild(child)
                if rebuilt is not missing:
                    result_list.append(rebuilt)
            return result_list
        return item

    return rebuild(value)


async def _normalize_search_hits(
    ctx: Context,
    items: list[dict[str, Any]],
    *,
    policy: PrivacyPolicy,
    source: str,
    limit: int,
) -> tuple[list[dict[str, Any]], bool]:
    hits: list[dict[str, Any]] = []
    truncated = len(items) > limit
    living_cache: dict[str, bool | None] = {}
    for item in items[:limit]:
        if not isinstance(item, dict):
            continue
        object_type = str(item.get("object_type") or "")
        handle = item.get("handle")
        if not object_type or not isinstance(handle, str) or not handle:
            continue
        obj = item.get("object")
        if not isinstance(obj, dict):
            obj = {}
        if _is_private(obj, policy):
            continue
        redacted = False
        if object_type == "person":
            if handle not in living_cache and policy.living != "include_all":
                living_cache[handle], _info = await resolve_living_status(
                    ctx, handle, policy
                )
            living = living_cache.get(handle)
            redacted_obj = redact_record(
                obj, "person", policy, living=living
            )
            if redacted_obj is None:
                continue
            redacted = redacted_obj != obj
            obj = redacted_obj
        else:
            redacted_obj = redact_record(obj, object_type, policy)
            if redacted_obj is None:
                continue
            redacted = redacted_obj != obj
            obj = redacted_obj
        title = _object_title(object_type, obj)
        snippet = _object_snippet(object_type, obj)
        citations = obj.get("citation_list")
        citation_handles = (
            [h for h in citations if isinstance(h, str)]
            if isinstance(citations, list)
            else []
        )
        score = item.get("score")
        hits.append(
            {
                "object_type": object_type,
                "handle": handle,
                "gramps_id": obj.get("gramps_id")
                if isinstance(obj.get("gramps_id"), str)
                else None,
                "title": title,
                "score": float(score) if isinstance(score, (int, float)) else None,
                "snippet": snippet,
                "citation_handles": citation_handles,
                "source": source,
                "private": False,
                "redacted": redacted,
            }
        )
    return hits, truncated


async def _normalize_semantic_hits(
    ctx: Context,
    items: list[dict[str, Any]],
    *,
    policy: PrivacyPolicy,
    limit: int,
) -> tuple[list[dict[str, Any]], bool]:
    hits: list[dict[str, Any]] = []
    truncated = len(items) > limit
    living_cache: dict[str, bool | None] = {}
    for item in items[:limit]:
        if not isinstance(item, dict):
            continue
        if item.get("private") is True and not policy.include_private:
            continue
        object_type = str(item.get("object_type") or "")
        handle = item.get("handle")
        if not object_type or not isinstance(handle, str) or not handle:
            continue
        # The index can be stale. Re-fetch and redact the live record for
        # every object type before returning a hit.
        try:
            record = await _fetch_one(ctx, object_type, handle)
        except Exception:
            continue
        if _is_private(record, policy):
            continue
        living: bool | None = None
        if object_type == "person" and policy.living != "include_all":
            if handle not in living_cache:
                living_cache[handle], _info = await resolve_living_status(
                    ctx, handle, policy
                )
            living = living_cache.get(handle)
        redacted_record = redact_record(
            record, object_type, policy, living=living
        )
        if redacted_record is None:
            continue
        redacted = redacted_record != record
        title = _object_title(object_type, redacted_record)
        snippet = _object_snippet(object_type, redacted_record)
        citations = (
            redacted_record.get("citation_list")
            if object_type != "citation"
            else []
        )
        citation_handles = (
            [h for h in citations if isinstance(h, str)]
            if isinstance(citations, list)
            else []
        )
        score = item.get("score")
        gramps_id = redacted_record.get("gramps_id")
        if not isinstance(gramps_id, str):
            gramps_id = (
                item.get("gramps_id")
                if isinstance(item.get("gramps_id"), str)
                else None
            )
        hits.append(
            {
                "object_type": object_type,
                "handle": handle,
                "gramps_id": gramps_id,
                "title": title,
                "score": float(score) if isinstance(score, (int, float)) else None,
                "snippet": snippet,
                "citation_handles": citation_handles,
                "source": "semantic",
                "private": False,
                "redacted": redacted,
            }
        )
    return hits, truncated


def _score_value(hit: dict[str, Any]) -> float:
    score = hit.get("score")
    return float(score) if isinstance(score, (int, float)) else 0.0


def _merge_hits(
    search_hits: list[dict[str, Any]],
    semantic_hits: list[dict[str, Any]],
    *,
    limit: int,
) -> tuple[list[dict[str, Any]], bool]:
    merged: dict[tuple[str, str], dict[str, Any]] = {}
    for hit in [*search_hits, *semantic_hits]:
        key = (str(hit.get("object_type")), str(hit.get("handle")))
        existing = merged.get(key)
        if existing is None:
            merged[key] = dict(hit)
            continue
        existing_score = existing.get("score")
        new_score = hit.get("score")
        if isinstance(new_score, (int, float)) and (
            not isinstance(existing_score, (int, float))
            or new_score > existing_score
        ):
            merged[key] = {**existing, **hit}
    ordered = sorted(
        merged.values(),
        key=lambda hit: (
            -_score_value(hit),
            str(hit.get("object_type") or ""),
            str(hit.get("handle") or ""),
        ),
    )
    truncated = len(ordered) > limit
    return ordered[:limit], truncated


async def _resolve_router_subject(
    ctx: Context,
    query: str,
    *,
    person_handle: str | None,
    other_person_handle: str | None,
    family_handle: str | None,
    limit: int,
    policy: PrivacyPolicy,
    routing: dict[str, Any],
    record_skip: Any,
) -> tuple[
    dict[str, Any] | None,
    dict[str, Any] | None,
    dict[str, Any] | None,
]:
    person = (
        {"object_type": "person", "handle": person_handle, "gramps_id": None}
        if person_handle
        else None
    )
    other = (
        {
            "object_type": "person",
            "handle": other_person_handle,
            "gramps_id": None,
        }
        if other_person_handle
        else None
    )
    family = (
        {"object_type": "family", "handle": family_handle, "gramps_id": None}
        if family_handle
        else None
    )
    if person:
        routing["matched_rules"].append("person:explicit")
    if other:
        routing["matched_rules"].append("other_person:explicit")
    if family:
        routing["matched_rules"].append("family:explicit")

    tokens = re.findall(r"\b[A-Z]{1,3}\d+\b", query)
    prefix_types = {
        "I": "person",
        "F": "family",
        "E": "event",
        "P": "place",
        "S": "source",
        "C": "citation",
        "N": "note",
        "R": "repository",
        "M": "media",
    }
    list_enabled = _router_tool_enabled(ctx, "gramps_list")
    if tokens and not list_enabled:
        record_skip("gramps_list", "toolset_disabled")
    for token in tokens:
        object_type = prefix_types.get(token[0])
        if object_type is None:
            continue
        if object_type == "person" and person is not None:
            continue
        if object_type == "family" and family is not None:
            continue
        if not list_enabled:
            continue
        path = OBJECT_PATHS.get(object_type)
        if not path:
            continue
        try:
            payload = await client(ctx).get_list(
                f"/api/{path}/",
                params={
                    "gramps_id": token,
                    "page": 1,
                    "pagesize": 2,
                    "strip": "true",
                },
            )
        except Exception as exc:
            routing["tools_called"].append(
                {
                    "name": "gramps_list",
                    "ok": False,
                    "summary": str(exc),
                }
            )
            routing["warnings"].append(
                f"Could not resolve Gramps ID {token}: {exc}"
            )
            continue
        routing["tools_called"].append(
            {"name": "gramps_list", "ok": True, "summary": "ok"}
        )
        items = [
            item for item in payload.get("items") or [] if isinstance(item, dict)
        ]
        if len(items) == 1:
            item = items[0]
            ref = {
                "object_type": object_type,
                "handle": item.get("handle"),
                "gramps_id": item.get("gramps_id") or token,
            }
            if object_type == "person":
                person = ref
                routing["matched_rules"].append("person:gramps_id")
            elif object_type == "family":
                family = ref
                routing["matched_rules"].append("family:gramps_id")
        elif len(items) > 1:
            routing["warnings"].append(
                f"Gramps ID {token} matched multiple records; not guessing."
            )

    if person is None and family is None:
        if _router_tool_enabled(ctx, "gramps_search"):
            derived = _derive_person_query(query)
            if derived:
                routing["matched_rules"].append("person:search")
                try:
                    items, total = await _search_router_people(
                        ctx, derived, limit
                    )
                    hits, _truncated = await _normalize_search_hits(
                        ctx,
                        items,
                        policy=policy,
                        source="search",
                        limit=limit,
                    )
                except Exception as exc:
                    routing["tools_called"].append(
                        {
                            "name": "gramps_search",
                            "ok": False,
                            "summary": str(exc),
                        }
                    )
                    routing["warnings"].append(
                        f"Person search failed: {exc}"
                    )
                    hits = []
                else:
                    routing["tools_called"].append(
                        {
                            "name": "gramps_search",
                            "ok": True,
                            "summary": "ok",
                        }
                    )
                total_count = max(total or 0, len(items))
                if total_count > len(hits):
                    # Pagination or privacy filtering hid some matches; do
                    # not treat the visible subset as the whole result set.
                    routing["truncated"] = True
                if total_count > 1:
                    routing["needs_disambiguation"] = True
                    routing["candidates"] = [
                        {
                            "object_type": "person",
                            "handle": hit["handle"],
                            "gramps_id": hit.get("gramps_id"),
                            "name": hit.get("title"),
                            "score": hit.get("score"),
                        }
                        for hit in hits
                    ]
                    routing["matched_rules"].append("person:ambiguous")
                    if not hits:
                        routing["warnings"].append(
                            "Multiple people matched, but none are visible "
                            "under the privacy policy."
                        )
                elif len(hits) == 1:
                    hit = hits[0]
                    person = {
                        "object_type": "person",
                        "handle": hit["handle"],
                        "gramps_id": hit.get("gramps_id"),
                    }
                    routing["matched_rules"].append("person:resolved")
                else:
                    routing["warnings"].append(
                        "No person matched the name derived from the query."
                    )
        else:
            record_skip("gramps_search", "toolset_disabled")
    return person, other, family


async def _search_router_people(
    ctx: Context, query: str, limit: int
) -> tuple[list[dict[str, Any]], int | None]:
    payload = await client(ctx).get_list(
        "/api/search/",
        params={
            "query": query,
            "type": "person",
            "page": 1,
            # Fetch one extra row so a missing X-Total-Count cannot make a
            # single-result page look unambiguous.
            "pagesize": min(limit + 1, 100),
            "profile": "self",
            "strip": "true",
        },
    )
    items = [
        item for item in payload.get("items") or [] if isinstance(item, dict)
    ]
    total = payload.get("total")
    return items, total if isinstance(total, int) else None


async def _search_router_hits(
    ctx: Context,
    query: str,
    types: list[SearchType],
    limit: int,
) -> tuple[list[dict[str, Any]], int | None]:
    payload = await client(ctx).get_list(
        "/api/search/",
        params={
            "query": query,
            "type": ",".join(types),
            "page": 1,
            "pagesize": min(limit + 1, 100),
            "profile": "self",
            "strip": "true",
        },
    )
    items = [
        item for item in payload.get("items") or [] if isinstance(item, dict)
    ]
    total = payload.get("total")
    return items, total if isinstance(total, int) else None


def _answer_from_result(
    result: dict[str, Any], *, include_narrative: bool
) -> dict[str, Any]:
    return {
        "claims": result.get("claims") or [],
        "narrative": result.get("narrative") if include_narrative else None,
        "citations": result.get("citations") or [],
        "sources": result.get("sources") or [],
    }


def _claim_matches_focus(claim: dict[str, Any], focus: list[str]) -> bool:
    kind = str(claim.get("kind") or "")
    for item in focus:
        if item == "birth" and kind == "birth":
            return True
        if item == "death" and kind == "death":
            return True
        if item == "marriage" and kind in {"marriage", "divorce", "annulment"}:
            return True
        if item == "parents" and kind == "parents":
            return True
        if item == "family" and kind in {"family", "child", "marriage"}:
            return True
        if item == "sources" and claim.get("citations"):
            return True
    return False


async def _router_evidence(
    ctx: Context,
    person_ref: dict[str, Any],
    *,
    policy: PrivacyPolicy,
    include_narrative: bool,
    focus: list[str] | None = None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    handle = str(person_ref.get("handle") or "")
    person, excluded, living, living_info = await _precheck_person(
        ctx, handle, policy
    )
    if excluded:
        privacy = _new_privacy_summary(policy)
        privacy["anchor_excluded"] = True
        privacy["anchor_exclusion_reason"] = excluded
        privacy["warnings"].append(
            "Free-text notes and research logs are not semantically redacted."
        )
        _add_omission(
            privacy,
            "person",
            person,
            reason="private" if excluded == "private" else "living",
        )
        result = {
            "person": _minimal_person(
                person.get("handle"), person.get("gramps_id")
            ),
            "facts": [],
            "citations": [],
            "sources": [],
            "conflicts": [],
            "research_gaps": [],
            "privacy": privacy,
            "missing_handles": {},
            "truncated": False,
        }
        return result, None
    bundle = await _person_bundle(
        ctx,
        handle,
        include_family=True,
        include_notes=False,
        include_media=False,
        max_citations=100,
        include_inherited=False,
    )
    filtered = await _filter_bundle_for_privacy(ctx, bundle, policy)
    if filtered.get("anchor_excluded"):
        privacy = filtered["privacy"]
        result = {
            "person": _minimal_person(
                person.get("handle"), person.get("gramps_id")
            ),
            "facts": [],
            "citations": [],
            "sources": [],
            "conflicts": [],
            "research_gaps": [],
            "privacy": privacy,
            "missing_handles": filtered.get("missing") or {},
            "truncated": bool(filtered.get("truncated")),
        }
        return result, None
    _annotate_spouse_handles(filtered)
    conflicts = _person_conflicts(
        filtered, include_family=True, include_inherited=False
    )
    if filtered.get("gaps_suppressed"):
        gaps: list[dict[str, Any]] = []
        gaps_truncated = False
    else:
        gaps, gaps_truncated = _research_gaps(
            filtered["person"],
            filtered["facts"],
            _citations_for_gaps(filtered),
            conflicts,
            filtered["event_infos"],
            filtered.get("living"),
            [],
            include_research_log=False,
            events_complete=filtered["events_complete"],
            research_log_complete=True,
            parent_data_complete=bool(
                filtered.get("parent_data_complete", True)
            ),
            check_parents=True,
        )
    claims = _build_claims(
        filtered,
        include_family=True,
        conflicts=conflicts,
        include_inherited=False,
    )
    if focus:
        claims = [
            claim for claim in claims if _claim_matches_focus(claim, focus)
        ]
    claims_truncated = len(claims) > MAX_CLAIMS
    claims = claims[:MAX_CLAIMS]
    _assign_claim_ids(claims)
    narrative = None
    narrative_truncated = False
    if include_narrative:
        conflict_claims = [
            claim for claim in claims if claim.get("conflict_keys")
        ]
        narrative, narrative_truncated = _render_narrative(
            claims=claims,
            sections=[
                ("Evidence", claims, False),
                ("Conflicting evidence", conflict_claims, True),
            ],
            citation_style="footnotes",
            include_uncited=False,
            fallback_text="No cited facts are available for this person.",
        )
    citations, response_sources = _prune_evidence_to_facts(
        _citation_refs(filtered["citations"]),
        filtered["sources"],
        filtered["facts"],
    )
    result_facts = filtered["facts"]
    result = {
        "person": _person_summary(filtered),
        "living_estimate": filtered.get("living"),
        "facts": result_facts,
        "citations": citations,
        "sources": response_sources,
        "notes": filtered.get("notes") or [],
        "media": filtered.get("media") or [],
        "conflicts": conflicts,
        "research_gaps": gaps,
        "focus": focus or [],
        "privacy": filtered["privacy"],
        "missing_handles": filtered.get("missing") or {},
        "totals": {
            "facts": len(result_facts),
            "citations": len(citations),
            "sources": len(response_sources),
            "conflicts": len(conflicts),
            "research_gaps": len(gaps),
        },
        "gaps_truncated": gaps_truncated,
        "truncated": bool(
            filtered.get("truncated")
            or gaps_truncated
            or claims_truncated
            or narrative_truncated
        ),
    }
    answer_citations, answer_sources = _prune_evidence_to_claims(
        citations, response_sources, claims
    )
    answer = {
        "claims": claims,
        "narrative": narrative,
        "citations": answer_citations,
        "sources": answer_sources,
    }
    return result, answer


async def _router_subject_excluded(
    ctx: Context,
    subject: dict[str, Any],
    policy: PrivacyPolicy,
) -> bool:
    object_type = str(subject.get("object_type") or "")
    handle = str(subject.get("handle") or "")
    if not handle:
        return True
    if object_type == "person":
        try:
            _person, excluded, _living, _info = await _precheck_person(
                ctx, handle, policy
            )
        except Exception:
            return True
        return excluded is not None
    if object_type == "family":
        try:
            family = await _fetch_one(ctx, "family", handle)
        except Exception:
            return True
        return _is_private(family, policy)
    return False


async def _drop_private_note_entries(
    ctx: Context,
    entries: list[dict[str, Any]],
    policy: PrivacyPolicy,
) -> tuple[list[dict[str, Any]], bool]:
    note_handles = _dedupe(
        entry.get("note_handle")
        for entry in entries
        if isinstance(entry.get("note_handle"), str)
    )
    private_notes, notes_complete = await _private_note_handles(
        ctx, note_handles, policy
    )
    private_origins, origins_complete = await _private_origin_keys(
        ctx, entries, policy
    )
    kept = [
        entry
        for entry in entries
        if (
            policy.include_private
            or (
                isinstance(entry.get("note_handle"), str)
                and entry.get("note_handle") not in private_notes
            )
        )
        and not _entry_has_private_origin(entry, private_origins)
    ]
    removed = (
        len(kept) != len(entries)
        or not notes_complete
        or not origins_complete
    )
    return kept, removed


async def _filter_duplicate_candidates(
    ctx: Context,
    candidates: list[dict[str, Any]],
    policy: PrivacyPolicy,
) -> list[dict[str, Any]]:
    filtered: list[dict[str, Any]] = []
    for candidate in candidates:
        keep = True
        for side in ("left", "right"):
            payload = candidate.get(side)
            if not isinstance(payload, dict):
                keep = False
                break
            handle = payload.get("handle")
            if not isinstance(handle, str) or not handle:
                keep = False
                break
            try:
                person = await _fetch_one(ctx, "person", handle)
            except Exception:
                keep = False
                break
            if _is_private(person, policy):
                keep = False
                break
            living: bool | None = None
            if policy.living != "include_all":
                living, _info = await resolve_living_status(
                    ctx, handle, policy
                )
            redacted = redact_record(
                person, "person", policy, living=living
            )
            if redacted is None:
                keep = False
                break
            payload = dict(payload)
            primary_name = redacted.get("primary_name")
            primary_name = (
                primary_name if isinstance(primary_name, dict) else {}
            )
            payload["given_name"] = str(
                primary_name.get("first_name") or ""
            )
            surnames = [
                surname
                for surname in primary_name.get("surname_list") or []
                if isinstance(surname, dict)
            ]
            payload["surname"] = (
                str(surnames[0].get("surname") or "")
                if surnames
                else ""
            )
            restricted = (
                policy.living != "include_all" and living is not False
            )
            if restricted:
                # A living/restricted person record does not expose these
                # fields; do not retain values from the duplicate query.
                payload["birth_year"] = None
                payload["death_year"] = None
                payload["birth_place"] = None
            candidate = {**candidate, side: payload}
        if keep:
            filtered.append(candidate)
    return filtered


async def _filter_uncited_items(
    ctx: Context,
    object_type: str,
    items: list[dict[str, Any]],
    policy: PrivacyPolicy,
) -> list[dict[str, Any]]:
    filtered: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        handle = item.get("handle")
        if not isinstance(handle, str) or not handle:
            continue
        try:
            record = await _fetch_one(ctx, object_type, handle)
        except Exception:
            continue
        if _is_private(record, policy):
            continue
        living: bool | None = None
        if object_type == "person" and policy.living != "include_all":
            living, _info = await resolve_living_status(ctx, handle, policy)
        redacted = redact_record(
            record, object_type, policy, living=living
        )
        if redacted is None:
            continue
        if object_type == "person":
            primary_name = redacted.get("primary_name")
            primary_name = (
                primary_name if isinstance(primary_name, dict) else {}
            )
            surnames = [
                surname
                for surname in primary_name.get("surname_list") or []
                if isinstance(surname, dict)
            ]
            redacted_item = {
                "handle": redacted.get("handle"),
                "gramps_id": redacted.get("gramps_id"),
                "primary_name.first_name": str(
                    primary_name.get("first_name") or ""
                ),
                "primary_name.surname_list[0].surname": (
                    str(surnames[0].get("surname") or "")
                    if surnames
                    else ""
                ),
            }
        elif object_type == "event":
            redacted_item = {
                "handle": redacted.get("handle"),
                "gramps_id": redacted.get("gramps_id"),
                "type": redacted.get("type"),
                "date": redacted.get("date"),
                "description": redacted.get("description"),
            }
        elif object_type == "place":
            name = redacted.get("name")
            redacted_item = {
                "handle": redacted.get("handle"),
                "gramps_id": redacted.get("gramps_id"),
                "name.value": (
                    name.get("value") if isinstance(name, dict) else None
                ),
            }
        else:
            redacted_item = {
                "handle": redacted.get("handle"),
                "gramps_id": redacted.get("gramps_id"),
            }
        filtered.append(redacted_item)
    return filtered


async def gramps_research_query(
    ctx: Context,
    query: Annotated[str, Field(min_length=1, max_length=500)],
    mode: Literal["auto", "search", "semantic", "evidence"] = "auto",
    person_handle: Handle | None = None,
    other_person_handle: Handle | None = None,
    family_handle: Handle | None = None,
    object_types: list[SearchType] | None = None,
    surname: Annotated[str | None, Field(max_length=100)] = None,
    limit: Annotated[int, Field(ge=1, le=20)] = 10,
    policy: PrivacyPolicy | None = None,
    include_narrative: bool = False,
) -> dict[str, Any]:
    """Route a natural-language research question to read-only tools.

    Routing is deterministic and reported in ``routing.matched_rules``. It
    never invokes write, admin, review-apply, or semantic-index tools.
    """

    policy = _coerce_policy(policy)
    routing: dict[str, Any] = {
        "intent": "search",
        "matched_rules": [],
        "focus": _focus_for_query(query),
        "tools_called": [],
        "tools_skipped": [],
        "needs_disambiguation": False,
        "candidates": [],
        "warnings": [],
        "truncated": False,
    }
    tools_called: list[dict[str, Any]] = routing["tools_called"]
    tools_skipped: list[dict[str, Any]] = routing["tools_skipped"]
    warnings: list[str] = routing["warnings"]

    def record_skip(name: str, reason: str) -> None:
        entry = {"name": name, "reason": reason}
        if entry not in tools_skipped:
            tools_skipped.append(entry)

    # Report core read tools that the active toolset cannot use, even when
    # an explicit handle means this particular query does not need them.
    for core_tool in ("gramps_search", "gramps_list"):
        if not _router_tool_enabled(ctx, core_tool):
            record_skip(core_tool, "toolset_disabled")

    async def call_tool(
        name: str,
        func: Any,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        if not _router_tool_enabled(ctx, name):
            record_skip(name, "toolset_disabled")
            return None
        try:
            result = await func(*args, **kwargs)
        except Exception as exc:
            tools_called.append(
                {"name": name, "ok": False, "summary": str(exc)}
            )
            warnings.append(f"{name} failed: {exc}")
            return None
        tools_called.append(
            {"name": name, "ok": True, "summary": "ok"}
        )
        return result

    if mode == "search":
        intent, matched = "search", ["mode:search"]
    elif mode == "semantic":
        intent, matched = "semantic", ["mode:semantic"]
    elif mode == "evidence":
        intent, matched = "evidence", ["mode:evidence"]
    else:
        intent, matched = _detect_intent(query)
    routing["intent"] = intent
    routing["matched_rules"].extend(matched)

    person, other, family = await _resolve_router_subject(
        ctx,
        query,
        person_handle=person_handle,
        other_person_handle=other_person_handle,
        family_handle=family_handle,
        limit=limit,
        policy=policy,
        routing=routing,
        record_skip=record_skip,
    )

    if routing["needs_disambiguation"]:
        return _envelope(
            privacy=_new_privacy_summary(policy),
            warnings=warnings,
            truncated=bool(routing.get("truncated")),
            missing_handles={},
            query=query,
            routing=routing,
            answer=None,
            results={},
        )

    results: dict[str, Any] = {}
    answer: dict[str, Any] | None = None
    truncated = bool(routing.get("truncated"))
    missing_handles: dict[str, list[str]] = {}
    response_privacy = _new_privacy_summary(policy)

    person_required = {
        "briefing",
        "biography",
        "questions",
        "recommendations",
        "evidence",
        "conflicts",
        "relationship",
    }
    if intent in person_required and person is None:
        if mode == "evidence":
            raise ToolError(
                "Evidence mode requires a resolvable person_handle or a "
                "query that identifies exactly one person."
            )
        warnings.append(
            f"The {intent} route needs a person, but no person could be "
            "resolved from the query."
        )
        return _envelope(
            privacy=_new_privacy_summary(policy),
            warnings=warnings,
            truncated=bool(routing.get("truncated")),
            missing_handles={},
            query=query,
            routing=routing,
            answer=None,
            results=results,
        )
    if intent == "family_group_sheet" and family is None and person is None:
        warnings.append(
            "The family-group-sheet route needs a person or family, but "
            "neither could be resolved."
        )
        return _envelope(
            privacy=_new_privacy_summary(policy),
            warnings=warnings,
            truncated=bool(routing.get("truncated")),
            missing_handles={},
            query=query,
            routing=routing,
            answer=None,
            results=results,
        )

    if intent == "privacy":
        if person is not None:
            result = await call_tool(
                "gramps_get_privacy_summary",
                gramps_get_privacy_summary,
                ctx,
                "person",
                person["handle"],
                policy,
            )
        else:
            result = await call_tool(
                "gramps_preview_redaction",
                gramps_preview_redaction,
                ctx,
                policy,
            )
        if result is not None:
            results["privacy"] = result

    elif intent == "duplicates":
        result = await call_tool(
            "gramps_find_duplicate_people",
            gramps_find_duplicate_people,
            ctx,
            surname=surname,
            limit=limit,
        )
        if result is not None:
            candidates = await _filter_duplicate_candidates(
                ctx, result.get("candidates") or [], policy
            )
            result = {**result, "candidates": candidates}
            results["duplicates"] = result
            truncated = truncated or bool(result.get("has_more"))

    elif intent == "uncited":
        object_type = "person"
        if object_types:
            for candidate in object_types:
                if candidate in {"person", "family", "event", "place"}:
                    object_type = candidate
                    break
        result = await call_tool(
            "gramps_find_uncited_records",
            gramps_find_uncited_records,
            ctx,
            object_type,
            limit,
        )
        if result is not None:
            items = await _filter_uncited_items(
                ctx,
                object_type,
                result.get("items") or [],
                policy,
            )
            result = {
                **result,
                "items": items,
                "count": len(items),
            }
            results["uncited"] = result
            truncated = truncated or bool(result.get("has_more"))

    elif intent == "research_log":
        if person is not None or family is not None:
            subject = person or family
            assert subject is not None
            if await _router_subject_excluded(ctx, subject, policy):
                warnings.append(
                    "The research-log route was skipped because the "
                    "subject is excluded by privacy policy."
                )
                return _envelope(
                    privacy=_new_privacy_summary(policy),
                    warnings=warnings,
                    truncated=bool(routing.get("truncated")),
                    missing_handles={},
                    query=query,
                    routing=routing,
                    answer=None,
                    results=results,
                )
            object_type = str(subject["object_type"])
            result = await call_tool(
                "gramps_get_research_log",
                _filtered_research_log,
                ctx,
                object_type,
                str(subject["handle"]),
                include_related=True,
                limit=50,
                include_family=True,
                policy=policy,
            )
            if result is not None:
                results["research_log"] = {
                    "object_type": object_type,
                    "handle": subject["handle"],
                    "count": result["count"],
                    "entries": result["entries"],
                    "malformed": result.get("malformed") or [],
                    "truncated": result.get("truncated") or False,
                }
                truncated = truncated or bool(result.get("truncated"))
        else:
            result = await call_tool(
                "gramps_list_research_logs",
                gramps_list_research_logs,
                ctx,
                pagesize=limit,
            )
            if result is not None:
                entries, private_removed = await _drop_private_note_entries(
                    ctx, result.get("entries") or [], policy
                )
                malformed, malformed_removed = await _filter_malformed_notes(
                    ctx, result.get("malformed") or [], policy
                )
                if private_removed or malformed_removed:
                    warnings.append(
                        "Private research-log notes were omitted; results "
                        "are incomplete."
                    )
                results["research_log"] = {
                    **result,
                    "entries": entries,
                    "malformed": malformed,
                    "count": len(entries),
                }
                truncated = truncated or bool(
                    result.get("truncated") or malformed_removed
                )

    elif intent == "briefing" and person is not None:
        result = await call_tool(
            "gramps_get_person_briefing",
            gramps_get_person_briefing,
            ctx,
            person["handle"],
            policy=policy,
            include_uncited=False,
        )
        if result is not None:
            results["briefing"] = result
            if isinstance(result.get("privacy"), dict):
                response_privacy = result["privacy"]
            answer = _answer_from_result(
                result, include_narrative=include_narrative
            )
            truncated = truncated or bool(result.get("truncated"))
            missing_handles = _merge_missing_handles(
                missing_handles, result.get("missing_handles")
            )

    elif intent == "family_group_sheet":
        result = await call_tool(
            "gramps_get_family_group_sheet",
            gramps_get_family_group_sheet,
            ctx,
            family_handle=family["handle"] if family else None,
            person_handle=person["handle"] if person and not family else None,
            policy=policy,
            include_uncited=False,
        )
        if result is not None:
            results["family_group_sheet"] = result
            if isinstance(result.get("privacy"), dict):
                response_privacy = result["privacy"]
            if result.get("needs_disambiguation"):
                routing["needs_disambiguation"] = True
                routing["matched_rules"].append(
                    "family:disambiguation"
                )
                routing["candidates"] = [
                    {
                        "object_type": "family",
                        "handle": candidate.get("handle"),
                        "gramps_id": candidate.get("gramps_id"),
                        "name": candidate.get("spouse_name")
                        or candidate.get("type"),
                        "score": None,
                    }
                    for candidate in result.get("families") or []
                    if isinstance(candidate, dict)
                ]
            else:
                answer = _answer_from_result(
                    result, include_narrative=include_narrative
                )
            truncated = truncated or bool(result.get("truncated"))
            missing_handles = _merge_missing_handles(
                missing_handles, result.get("missing_handles")
            )

    elif intent == "biography" and person is not None:
        result = await call_tool(
            "gramps_get_source_backed_biography",
            gramps_get_source_backed_biography,
            ctx,
            person["handle"],
            policy=policy,
            include_uncited=False,
        )
        if result is not None:
            results["biography"] = result
            if isinstance(result.get("privacy"), dict):
                response_privacy = result["privacy"]
            answer = _answer_from_result(
                result, include_narrative=include_narrative
            )
            truncated = truncated or bool(result.get("truncated"))
            missing_handles = _merge_missing_handles(
                missing_handles, result.get("missing_handles")
            )

    elif intent == "questions" and person is not None:
        result = await call_tool(
            "gramps_suggest_research_questions",
            gramps_suggest_research_questions,
            ctx,
            person["handle"],
            policy=policy,
        )
        if result is not None:
            results["questions"] = result
            if isinstance(result.get("privacy"), dict):
                response_privacy = result["privacy"]
            truncated = truncated or bool(result.get("truncated"))
            missing_handles = _merge_missing_handles(
                missing_handles, result.get("missing_handles")
            )

    elif intent == "recommendations" and person is not None:
        result = await call_tool(
            "gramps_recommend_next_records",
            gramps_recommend_next_records,
            ctx,
            person["handle"],
            policy=policy,
        )
        if result is not None:
            results["recommendations"] = result
            if isinstance(result.get("privacy"), dict):
                response_privacy = result["privacy"]
            truncated = truncated or bool(result.get("truncated"))
            missing_handles = _merge_missing_handles(
                missing_handles, result.get("missing_handles")
            )

    elif intent == "evidence" and person is not None:
        if not _router_tool_enabled(ctx, "gramps_get_person_evidence"):
            record_skip("gramps_get_person_evidence", "toolset_disabled")
        else:
            try:
                result, evidence_answer = await _router_evidence(
                    ctx,
                    person,
                    policy=policy,
                    include_narrative=include_narrative,
                    focus=routing.get("focus") or [],
                )
            except Exception as exc:
                tools_called.append(
                    {
                        "name": "gramps_get_person_evidence",
                        "ok": False,
                        "summary": str(exc),
                    }
                )
                warnings.append(f"Evidence route failed: {exc}")
                return _envelope(
                    privacy=response_privacy,
                    warnings=warnings,
                    truncated=bool(routing.get("truncated")),
                    missing_handles=missing_handles,
                    query=query,
                    routing=routing,
                    answer=None,
                    results=results,
                )
            results["evidence"] = result
            if isinstance(result.get("privacy"), dict):
                response_privacy = result["privacy"]
            tools_called.append(
                {
                    "name": "gramps_get_person_evidence",
                    "ok": True,
                    "summary": "ok",
                }
            )
            answer = evidence_answer
            truncated = truncated or bool(result.get("truncated"))
            missing_handles = _merge_missing_handles(
                missing_handles, result.get("missing_handles")
            )

    elif intent == "conflicts" and person is not None:
        if not _router_tool_enabled(ctx, "gramps_find_evidence_conflicts"):
            record_skip("gramps_find_evidence_conflicts", "toolset_disabled")
        else:
            try:
                result, _evidence_answer = await _router_evidence(
                    ctx,
                    person,
                    policy=policy,
                    include_narrative=False,
                )
            except Exception as exc:
                tools_called.append(
                    {
                        "name": "gramps_find_evidence_conflicts",
                        "ok": False,
                        "summary": str(exc),
                    }
                )
                warnings.append(f"Conflict route failed: {exc}")
                return _envelope(
                    privacy=response_privacy,
                    warnings=warnings,
                    truncated=bool(routing.get("truncated")),
                    missing_handles=missing_handles,
                    query=query,
                    routing=routing,
                    answer=None,
                    results=results,
                )
            results["conflicts"] = {
                "person": result.get("person"),
                "conflicts": result.get("conflicts") or [],
                "privacy": result.get("privacy"),
                "truncated": result.get("truncated") or False,
            }
            if isinstance(result.get("privacy"), dict):
                response_privacy = result["privacy"]
            tools_called.append(
                {
                    "name": "gramps_find_evidence_conflicts",
                    "ok": True,
                    "summary": "ok",
                }
            )
            truncated = truncated or bool(result.get("truncated"))

    elif intent == "relationship":
        if person is not None and await _router_subject_excluded(
            ctx, person, policy
        ):
            warnings.append(
                "The relationship route was skipped because a person is "
                "excluded by privacy policy."
            )
            return _envelope(
                privacy=_new_privacy_summary(policy),
                warnings=warnings,
                truncated=bool(routing.get("truncated")),
                missing_handles={},
                query=query,
                routing=routing,
                answer=None,
                results=results,
            )
        if other is not None and await _router_subject_excluded(
            ctx, other, policy
        ):
            warnings.append(
                "The relationship route was skipped because a person is "
                "excluded by privacy policy."
            )
            return _envelope(
                privacy=_new_privacy_summary(policy),
                warnings=warnings,
                truncated=bool(routing.get("truncated")),
                missing_handles={},
                query=query,
                routing=routing,
                answer=None,
                results=results,
            )
        if person is not None and other is not None:
            result = await call_tool(
                "gramps_get_relationship",
                _relationship_path,
                ctx,
                str(person["handle"]),
                str(other["handle"]),
                policy=policy,
            )
            if result is not None:
                results["relationship"] = result
                truncated = truncated or bool(result.get("has_more"))
        elif person is not None:
            focus = routing.get("focus") or []
            direction = (
                "descendants"
                if "descendants" in query.casefold()
                or "descendant" in query.casefold()
                else "ancestors"
            )
            result = await call_tool(
                "gramps_get_ancestors"
                if direction == "ancestors"
                else "gramps_get_descendants",
                _people_by_rule_route,
                ctx,
                str(person["handle"]),
                direction,
                limit,
                policy=policy,
            )
            if result is not None:
                results["relationship"] = result
                truncated = truncated or bool(result.get("has_more"))
            if not focus:
                routing["matched_rules"].append("relationship:default_ancestors")

    elif intent == "semantic":
        semantic_types = _semantic_types(
            object_types or _infer_search_types(query)
        )
        if semantic_types is not None and not semantic_types:
            if mode == "semantic":
                raise ToolError(
                    "None of the requested object types are supported by "
                    "semantic search."
                )
            warnings.append(
                "Semantic search does not support the requested object "
                "types; falling back to full-text search."
            )
            await _router_default_search(
                ctx,
                query,
                object_types=object_types,
                limit=limit,
                policy=policy,
                routing=routing,
                results=results,
                record_skip=record_skip,
            )
            return _envelope(
                privacy=response_privacy,
                warnings=warnings,
                truncated=truncated,
                missing_handles=missing_handles,
                query=query,
                routing=routing,
                answer=None,
                results=results,
            )
        result = await call_tool(
            "gramps_semantic_search",
            gramps_semantic_search,
            ctx,
            query,
            object_types=semantic_types,
            mode="hybrid",
            limit=limit,
        )
        if result is not None:
            hits, hits_truncated = await _normalize_semantic_hits(
                ctx,
                result.get("results") or [],
                policy=policy,
                limit=limit,
            )
            results["semantic"] = {
                "count": len(hits),
                "mode_used": result.get("mode_used"),
                "warnings": result.get("warnings") or [],
                "results": hits,
            }
            truncated = truncated or hits_truncated or bool(
                result.get("has_more")
            )
        elif mode == "semantic":
            raise ToolError(
                "Semantic search is unavailable. Build the semantic index "
                "and enable the research toolset, or use mode='search'."
            )
        else:
            warnings.append(
                "Semantic search was unavailable; falling back to "
                "full-text search."
            )
            await _router_default_search(
                ctx,
                query,
                object_types=object_types,
                limit=limit,
                policy=policy,
                routing=routing,
                results=results,
                record_skip=record_skip,
            )

    else:  # default full-text search, with hybrid semantic in auto mode
        search_result = await _router_default_search(
            ctx,
            query,
            object_types=object_types,
            limit=limit,
            policy=policy,
            routing=routing,
            results=results,
            record_skip=record_skip,
            include_semantic=mode == "auto",
        )
        truncated = truncated or search_result

    return _envelope(
        privacy=response_privacy,
        warnings=warnings,
        truncated=truncated,
        missing_handles=missing_handles,
        query=query,
        routing=routing,
        answer=answer,
        results=results,
    )


def _semantic_types(
    object_types: list[SearchType] | None,
) -> list[Any] | None:
    if not object_types:
        return None
    allowed = {"note", "source", "citation", "person", "event", "place"}
    return [item for item in object_types if item in allowed]


async def _relationship_path(
    ctx: Context,
    handle1: str,
    handle2: str,
    policy: PrivacyPolicy,
) -> dict[str, Any]:
    payload = await client(ctx).get_json(
        f"/api/relations/{quote(handle1, safe='')}/{quote(handle2, safe='')}",
        params={"depth": 15},
    )
    return {
        "handle1": handle1,
        "handle2": handle2,
        "result": await _redact_nested_people(ctx, payload, policy),
    }


async def _people_by_rule_route(
    ctx: Context,
    handle: str,
    direction: str,
    limit: int,
    policy: PrivacyPolicy,
) -> dict[str, Any]:
    person = await _fetch_one(ctx, "person", handle)
    gramps_id = person.get("gramps_id")
    if not isinstance(gramps_id, str) or not gramps_id:
        raise ToolError("The person has no Gramps ID for a tree query.")
    rule = (
        "IsLessThanNthGenerationAncestorOf"
        if direction == "ancestors"
        else "IsLessThanNthGenerationDescendantOf"
    )
    rules = {
        "function": "and",
        "rules": [{"name": rule, "values": [gramps_id, "6"]}],
    }
    payload = await client(ctx).get_list(
        "/api/people/",
        params={
            "rules": json.dumps(rules, separators=(",", ":")),
            "page": 1,
            "pagesize": limit,
            "profile": "self",
            "strip": "true",
        },
    )
    raw_items = [
        item for item in payload.get("items") or [] if isinstance(item, dict)
    ]
    items = await _redact_person_items(ctx, raw_items, policy)
    total = payload.get("total")
    total_count = max(total, len(raw_items)) if isinstance(total, int) else len(raw_items)
    has_more = total_count > len(items) or (
        total is None and len(raw_items) > limit
    )
    return {
        "gramps_id": gramps_id,
        "direction": direction,
        "count": len(items),
        "total": total_count,
        "has_more": has_more,
        "items": items,
    }


async def _router_default_search(
    ctx: Context,
    query: str,
    *,
    object_types: list[SearchType] | None,
    limit: int,
    policy: PrivacyPolicy,
    routing: dict[str, Any],
    results: dict[str, Any],
    record_skip: Any,
    include_semantic: bool = False,
) -> bool:
    truncated = False
    types = object_types or _infer_search_types(query)
    search_hits: list[dict[str, Any]] = []
    if _router_tool_enabled(ctx, "gramps_search"):
        try:
            items, total = await _search_router_hits(
                ctx, query, types, limit
            )
        except Exception as exc:
            routing["tools_called"].append(
                {"name": "gramps_search", "ok": False, "summary": str(exc)}
            )
            routing["warnings"].append(f"gramps_search failed: {exc}")
        else:
            routing["tools_called"].append(
                {"name": "gramps_search", "ok": True, "summary": "ok"}
            )
            search_hits, search_truncated = await _normalize_search_hits(
                ctx,
                items,
                policy=policy,
                source="search",
                limit=limit,
            )
            total_count = max(total or 0, len(items))
            has_more = total_count > len(search_hits) or (
                total is None and len(items) > limit
            )
            truncated = truncated or search_truncated or has_more
            results["search"] = {
                "count": len(search_hits),
                "total": total_count,
                "has_more": has_more,
                "items": search_hits,
            }
    else:
        record_skip("gramps_search", "toolset_disabled")

    semantic_hits: list[dict[str, Any]] = []
    if include_semantic:
        semantic_types = _semantic_types(types)
        if semantic_types is not None and not semantic_types:
            routing["warnings"].append(
                "Semantic search does not support the requested object "
                "types; returning full-text results."
            )
        elif _router_tool_enabled(ctx, "gramps_semantic_search"):
            try:
                semantic = await gramps_semantic_search(
                    ctx,
                    query,
                    object_types=semantic_types,
                    mode="hybrid",
                    limit=limit,
                )
            except Exception as exc:
                routing["tools_called"].append(
                    {
                        "name": "gramps_semantic_search",
                        "ok": False,
                        "summary": str(exc),
                    }
                )
                routing["warnings"].append(
                    "Semantic search was unavailable; returning "
                    f"full-text results. {exc}"
                )
            else:
                routing["tools_called"].append(
                    {
                        "name": "gramps_semantic_search",
                        "ok": True,
                        "summary": "ok",
                    }
                )
                semantic_hits, semantic_truncated = (
                    await _normalize_semantic_hits(
                        ctx,
                        semantic.get("results") or [],
                        policy=policy,
                        limit=limit,
                    )
                )
                truncated = (
                    truncated
                    or semantic_truncated
                    or bool(semantic.get("has_more"))
                )
                results["semantic"] = {
                    "count": len(semantic_hits),
                    "mode_used": semantic.get("mode_used"),
                    "warnings": semantic.get("warnings") or [],
                    "results": semantic_hits,
                }
        else:
            record_skip("gramps_semantic_search", "toolset_disabled")

    if search_hits or semantic_hits:
        merged, merged_truncated = _merge_hits(
            search_hits, semantic_hits, limit=MAX_ROUTER_HITS
        )
        truncated = truncated or merged_truncated
        results["hits"] = merged
    return truncated


RESEARCH_ASSISTANT_TOOLS = [
    gramps_get_person_briefing,
    gramps_get_family_group_sheet,
    gramps_get_source_backed_biography,
    gramps_suggest_research_questions,
    gramps_recommend_next_records,
    gramps_research_query,
]

"""Privacy-guarded research intelligence with deterministic fallback.

Surfaces:

* duplicate/match suggestions with per-feature evidence,
* research plans grounded in existing claims/citations,
* source-quality suggestions,
* conflict explanations,
* explicit feedback capture and bounded per-user learning,
* before/after evaluation over labeled synthetic fixtures.

AI is opt-in (``GRAMPS_MCP_RESEARCH_AI``) and learning is independently opt-in
(``GRAMPS_MCP_LEARNING``).  Every provider call is schema-validated, timeout
bounded, and privacy-guarded.  Any error returns deterministic output and a
warning; AI never becomes a hard dependency.
"""

from __future__ import annotations

import argparse
import json
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence, cast

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError

from .ai_provider import (
    AIProvider,
    AIProviderError,
    AIRequest,
    AIValidationError,
    ai_client,
    learning_enabled,
    research_ai_enabled,
)
from .feedback_store import (
    DEFAULT_DUPLICATE_THRESHOLD,
    DEFAULT_MATCH_THRESHOLD,
    FeedbackStore,
    LearnedModel,
    canonical_features,
    dataset_hash,
    feedback_store,
    load_active_model,
)
from .privacy import PrivacyPolicy, _coerce_policy, resolve_living_status
from .shared import OBJECT_PATHS, client
from .quality import (
    DEFAULT_DUPLICATE_THRESHOLDS,
    DUPLICATE_PERSON_WEIGHTS,
    _blocked_candidate_pairs,
    _duplicate_evidence,
    _duplicate_score,
    _normalize_duplicate_record,
    _pair_upper_bound,
    _similarity,
    gramps_find_duplicate_candidates,
)

RESEARCH_INTELLIGENCE_SCHEMA = "gramps-mcp.research-intelligence/v1"
RESEARCH_INTELLIGENCE_VERSION = 1

MAX_SUGGESTIONS = 25
MAX_PLAN_CLAIMS = 25
MAX_EXPLANATIONS = 25
MAX_SOURCE_SUGGESTIONS = 25

_STOPWORDS = frozenset(
    {
        "about",
        "after",
        "also",
        "and",
        "are",
        "because",
        "been",
        "before",
        "between",
        "both",
        "but",
        "can",
        "could",
        "does",
        "each",
        "for",
        "from",
        "had",
        "has",
        "have",
        "her",
        "his",
        "how",
        "into",
        "its",
        "may",
        "might",
        "more",
        "most",
        "not",
        "our",
        "out",
        "over",
        "same",
        "she",
        "should",
        "some",
        "such",
        "than",
        "that",
        "the",
        "their",
        "them",
        "then",
        "there",
        "these",
        "they",
        "this",
        "those",
        "through",
        "under",
        "use",
        "using",
        "was",
        "were",
        "what",
        "when",
        "where",
        "which",
        "while",
        "who",
        "why",
        "will",
        "with",
        "would",
        "you",
        "your",
        "records",
        "record",
        "support",
        "evidence",
        "date",
        "dates",
        "place",
        "birthplace",
        "deathdate",
        "person",
        "people",
        "source",
        "sources",
    }
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _envelope(
    *,
    mode: str,
    warnings: Iterable[str] = (),
    privacy: Mapping[str, Any] | None = None,
    **payload: Any,
) -> dict[str, Any]:
    return {
        "schema": RESEARCH_INTELLIGENCE_SCHEMA,
        "generated_at": _now(),
        "mode": mode,
        "warnings": list(warnings),
        "privacy": dict(
            privacy
            or {
                "policy": PrivacyPolicy().model_dump(),
                "omitted": [],
                "redacted": [],
                "warnings": [],
            }
        ),
        "truncated": False,
        **payload,
    }


def _privacy_summary(
    policy: PrivacyPolicy,
    *,
    omitted: Iterable[Mapping[str, Any]] = (),
    redacted: Iterable[Mapping[str, Any]] = (),
    warnings: Iterable[str] = (),
) -> dict[str, Any]:
    return {
        "policy": policy.model_dump(),
        "omitted": [dict(item) for item in omitted],
        "redacted": [dict(item) for item in redacted],
        "warnings": list(warnings),
    }


def _handle_ref(
    object_type: str,
    handle: Any,
    gramps_id: Any = None,
) -> dict[str, Any] | None:
    if not isinstance(handle, str) or not handle:
        return None
    return {
        "object_type": object_type,
        "handle": handle,
        "gramps_id": gramps_id if isinstance(gramps_id, str) else None,
    }


def _citation_ref(citation: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "citation_handle": str(citation.get("citation_handle") or ""),
        "citation_gramps_id": citation.get("citation_gramps_id"),
        "page": citation.get("page"),
        "confidence": citation.get("confidence"),
        "confidence_label": citation.get("confidence_label"),
        "source_handle": citation.get("source_handle"),
        "source_title": citation.get("source_title"),
        "source_status": str(citation.get("source_status") or "fetched"),
    }


def _collect_handles(value: Any, *, include_citations: bool = False) -> set[str]:
    handles: set[str] = set()

    def walk(item: Any, key: str | None = None) -> None:
        if isinstance(item, dict):
            for child_key, child in item.items():
                if child_key in {"citation_handle", "citation_handles"}:
                    if include_citations:
                        if isinstance(child, str):
                            handles.add(child)
                        elif isinstance(child, list):
                            handles.update(
                                str(entry) for entry in child if isinstance(entry, str)
                            )
                    continue
                if child_key == "handle" and isinstance(child, str):
                    handles.add(child)
                elif child_key.endswith("_handle") and isinstance(child, str):
                    handles.add(child)
                elif child_key.endswith("_handles") and isinstance(child, list):
                    handles.update(
                        str(entry) for entry in child if isinstance(entry, str)
                    )
                else:
                    walk(child, child_key)
        elif isinstance(item, list):
            for child in item:
                walk(child, key)

    walk(value)
    return handles


def _claim_handle_refs(claims: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    refs: dict[str, dict[str, Any]] = {}
    for claim in claims:
        for key in ("subject",):
            ref = claim.get(key)
            if isinstance(ref, Mapping) and ref.get("handle"):
                refs.setdefault(
                    str(ref["handle"]),
                    {
                        "object_type": ref.get("object_type"),
                        "handle": ref.get("handle"),
                        "gramps_id": ref.get("gramps_id"),
                    },
                )
        for ref in claim.get("related") or []:
            if isinstance(ref, Mapping) and ref.get("handle"):
                refs.setdefault(
                    str(ref["handle"]),
                    {
                        "object_type": ref.get("object_type"),
                        "handle": ref.get("handle"),
                        "gramps_id": ref.get("gramps_id"),
                    },
                )
    return list(refs.values())


def _collect_citations(value: Any) -> set[str]:
    citations: set[str] = set()

    def walk(item: Any) -> None:
        if isinstance(item, dict):
            for child_key, child in item.items():
                if child_key == "citation_handle" and isinstance(child, str):
                    citations.add(child)
                elif child_key == "citation_handles" and isinstance(child, list):
                    citations.update(
                        str(entry) for entry in child if isinstance(entry, str)
                    )
                elif child_key == "citations" and isinstance(child, list):
                    for entry in child:
                        if isinstance(entry, str):
                            citations.add(entry)
                        elif isinstance(entry, dict):
                            handle = entry.get("citation_handle")
                            if isinstance(handle, str):
                                citations.add(handle)
                else:
                    walk(child)
        elif isinstance(item, list):
            for child in item:
                walk(child)

    walk(value)
    return citations


def _raw_citation_handles(raw: Mapping[str, Any]) -> list[str]:
    handles: list[str] = []
    for item in raw.get("citation_list") or []:
        if isinstance(item, str):
            handles.append(item)
        elif isinstance(item, dict):
            ref = item.get("ref") or item.get("handle")
            if isinstance(ref, str):
                handles.append(ref)
    return list(dict.fromkeys(handles))


async def _citations_for_source(
    ctx: Context, source_handle: str, *, limit: int = 500
) -> list[str]:
    """Return citation handles that reference a source."""

    try:
        payload = await client(ctx).get_json(
            f"/api/{OBJECT_PATHS['citation']}",
            params={"pagesize": max(1, min(int(limit), 1000))},
        )
    except Exception:
        return []
    items = payload.get("items") if isinstance(payload, dict) else payload
    if not isinstance(items, list):
        return []
    handles: list[str] = []
    for item in items:
        if not isinstance(item, Mapping):
            continue
        if item.get("source_handle") != source_handle:
            continue
        handle = item.get("handle")
        if isinstance(handle, str) and handle:
            handles.append(handle)
    return list(dict.fromkeys(handles))


def _flatten_duplicate(object_type: str, raw: Mapping[str, Any]) -> dict[str, Any]:
    if object_type == "person":
        primary = raw.get("primary_name") or {}
        surnames = primary.get("surname_list") or []
        surname = ""
        if surnames and isinstance(surnames[0], dict):
            surname = str(surnames[0].get("surname") or "")
        birth = raw.get("birth") or {}
        death = raw.get("death") or {}
        return {
            "handle": raw.get("handle"),
            "gramps_id": raw.get("gramps_id"),
            "given_name": primary.get("first_name"),
            "surname": surname,
            "birth_year": _year_from_raw(birth.get("date")),
            "death_year": _year_from_raw(death.get("date")),
            "birth_place": (birth.get("place") or {}).get("title")
            if isinstance(birth.get("place"), dict)
            else birth.get("place"),
        }
    if object_type == "place":
        name = raw.get("name")
        if isinstance(name, dict):
            name = name.get("value")
        place_type = raw.get("place_type")
        if isinstance(place_type, dict):
            place_type = place_type.get("string") or place_type.get("value")
        return {
            "handle": raw.get("handle"),
            "gramps_id": raw.get("gramps_id"),
            "name": name or raw.get("title"),
            "place_type": place_type,
            "lat": raw.get("lat"),
            "long": raw.get("long"),
            "title": raw.get("title"),
        }
    if object_type == "source":
        return {
            "handle": raw.get("handle"),
            "gramps_id": raw.get("gramps_id"),
            "title": raw.get("title"),
            "author": raw.get("author"),
            "pubinfo": raw.get("pubinfo"),
            "abbrev": raw.get("abbrev"),
        }
    if object_type == "media":
        return {
            "handle": raw.get("handle"),
            "gramps_id": raw.get("gramps_id"),
            "desc": raw.get("desc"),
            "path": raw.get("path"),
            "mime": raw.get("mime"),
            "checksum": raw.get("checksum"),
        }
    return _normalize_duplicate_record(object_type, dict(raw))


async def _enrich_person_vitals(
    ctx: Context, raw: Mapping[str, Any]
) -> dict[str, Any]:
    """Fill birth/death years and places from event refs.

    The duplicate query endpoint can project ``birth.date``/``birth.place``
    directly; single-record GETs do not, so pair-specific comparisons resolve
    the same facts from the person's event references.
    """

    flattened = _flatten_duplicate("person", raw)
    for ref in raw.get("event_ref_list") or []:
        event_handle = ref.get("ref") if isinstance(ref, dict) else ref
        if not isinstance(event_handle, str) or not event_handle:
            continue
        try:
            event = await _fetch_one(ctx, "event", event_handle)
        except Exception:
            continue
        event_type = event.get("type")
        if isinstance(event_type, dict):
            event_type = event_type.get("string") or event_type.get("value")
        type_key = str(event_type or "").strip().casefold()
        if type_key not in {"birth", "death"}:
            continue
        year_key = f"{type_key}_year"
        if flattened.get(year_key) is None:
            flattened[year_key] = _year_from_raw(event.get("date"))
        if type_key == "birth" and not flattened.get("birth_place"):
            place_handle = event.get("place")
            if isinstance(place_handle, dict):
                place_handle = place_handle.get("ref") or place_handle.get(
                    "handle"
                )
            if isinstance(place_handle, str) and place_handle:
                try:
                    place = await _fetch_one(ctx, "place", place_handle)
                except Exception:
                    place = {}
                name = place.get("name")
                if isinstance(name, dict):
                    name = name.get("value")
                flattened["birth_place"] = (
                    place.get("title") or name or flattened.get("birth_place")
                )
    return flattened


def _year_from_raw(value: Any) -> int | None:
    if isinstance(value, dict):
        if isinstance(value.get("year"), int):
            return int(value["year"])
        dateval = value.get("dateval")
        if (
            isinstance(dateval, list)
            and len(dateval) >= 3
            and isinstance(dateval[2], int)
            and dateval[2] > 0
        ):
            return int(dateval[2])
    return None


def _features_from_pair(
    left: Mapping[str, Any], right: Mapping[str, Any]
) -> dict[str, float]:
    return canonical_features(
        {
            "surname": _similarity(left.get("surname"), right.get("surname")),
            "given": _similarity(left.get("given_name"), right.get("given_name")),
            "birth": 1.0
            if left.get("birth_year")
            and left.get("birth_year") == right.get("birth_year")
            else 0.0,
            "death": 1.0
            if left.get("death_year")
            and left.get("death_year") == right.get("death_year")
            else 0.0,
            "birth_place": _similarity(
                left.get("birth_place"), right.get("birth_place")
            ),
        }
    )


def _score_features(
    features: Mapping[str, float], weights: Mapping[str, float]
) -> float:
    total = sum(float(value) for value in weights.values())
    if total <= 0:
        return 0.0
    return round(
        sum(
            float(weights.get(name, 0.0)) * float(features.get(name, 0.0))
            for name in weights
        )
        / total,
        4,
    )


async def _fetch_one(ctx: Context, object_type: str, handle: str) -> dict[str, Any]:
    from .evidence import _fetch_one as fetch

    return await fetch(ctx, object_type, handle)


async def _privacy_allows(
    ctx: Context,
    object_type: str,
    raw: Mapping[str, Any],
    policy: PrivacyPolicy,
) -> tuple[bool, str | None]:
    if raw.get("private") is True and not policy.include_private:
        return False, "private"
    if object_type == "person":
        handle = raw.get("handle")
        if isinstance(handle, str) and handle:
            living, _info = await resolve_living_status(ctx, handle, policy)
            if living and policy.living == "exclude_all":
                return False, "living"
    return True, None


def _private_marker_values(
    *records: Mapping[str, Any], include_all: bool = False
) -> tuple[str, ...]:
    """Extract text markers from private fields only.

    Handles, citation lists, and other reference fields are never markers.
    When ``include_all`` is false (a redacted but otherwise public record),
    only nested entries explicitly marked private contribute markers.
    """

    markers: list[str] = []

    def add_name(value: Any) -> None:
        if isinstance(value, str):
            if value:
                markers.append(value)
            return
        if isinstance(value, list):
            for child in value:
                add_name(child)
            return
        if isinstance(value, Mapping):
            for key in (
                "first_name",
                "surname",
                "surname_list",
                "given_name",
                "name",
                "value",
                "string",
            ):
                if key in value:
                    add_name(value[key])

    for record in records:
        if not isinstance(record, Mapping):
            continue
        whole_record = include_all or record.get("private") is True
        if whole_record:
            add_name(record.get("primary_name"))
            for key in (
                "title",
                "name",
                "text",
                "description",
                "surname",
                "given_name",
                "birth_place",
            ):
                add_name(record.get(key))
            event_type = record.get("type")
            if isinstance(event_type, Mapping):
                add_name(event_type.get("string") or event_type.get("value"))
            elif isinstance(event_type, str):
                add_name(event_type)
        for alternate in record.get("alternate_names") or []:
            if isinstance(alternate, Mapping) and (
                whole_record or alternate.get("private") is True
            ):
                add_name(alternate)
        for attribute in record.get("attribute_list") or []:
            if isinstance(attribute, Mapping) and (
                whole_record or attribute.get("private") is True
            ):
                add_name(attribute.get("value"))
    return tuple(dict.fromkeys(marker for marker in markers if marker))


async def _privacy_markers_from_entries(
    ctx: Context, privacy: Mapping[str, Any]
) -> tuple[str, ...]:
    """Fetch omitted/redacted records and return their private text markers."""

    markers: list[str] = []
    seen: set[str] = set()
    for bucket in ("omitted", "redacted"):
        for entry in privacy.get(bucket) or []:
            if not isinstance(entry, Mapping):
                continue
            handle = entry.get("handle")
            object_type = entry.get("object_type") or "person"
            if not isinstance(handle, str) or not handle or handle in seen:
                continue
            seen.add(handle)
            try:
                raw = await _fetch_one(ctx, str(object_type), handle)
            except Exception:
                continue
            whole_record = bool(raw.get("private")) or (
                entry.get("reason") == "living"
            )
            markers.extend(
                _private_marker_values(raw, include_all=whole_record)
            )
    return tuple(dict.fromkeys(marker for marker in markers if marker))


def _claim_from_suggestion(
    *,
    claim_id: str,
    kind: str,
    text: str,
    subject: Mapping[str, Any] | None,
    related: Iterable[Mapping[str, Any]] = (),
    fact_keys: Iterable[str] = (),
    citations: Iterable[Mapping[str, Any]] = (),
    evidence_handles: Iterable[str] = (),
    evidence_status: str = "unknown",
) -> dict[str, Any]:
    citation_list = [_citation_ref(citation) for citation in citations]
    citation_handles = [
        item["citation_handle"]
        for item in citation_list
        if item.get("citation_handle")
    ]
    source_handles = [
        str(item["source_handle"])
        for item in citation_list
        if item.get("source_handle")
    ]
    return {
        "claim_id": claim_id,
        "kind": kind,
        "text": text,
        "subject": dict(cast(Mapping[str, Any], subject))
        or {"object_type": "unknown", "handle": "", "gramps_id": None},
        "related": [dict(item) for item in related],
        "fact_keys": list(fact_keys),
        "citations": citation_list,
        "citation_handles": citation_handles,
        "source_handles": list(dict.fromkeys(source_handles)),
        "evidence_handles": list(dict.fromkeys(evidence_handles)),
        "evidence_status": evidence_status,
        "certainty": "supported" if citation_handles else "unknown",
    }


# ---------------------------------------------------------------------------
# Provider schemas


_MATCH_SUGGESTIONS_SCHEMA = {
    "type": "object",
    "properties": {
        "suggestions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "left_handle": {"type": "string"},
                    "right_handle": {"type": "string"},
                    "score": {"type": "number", "minimum": 0, "maximum": 1},
                    "reason": {"type": "string", "minLength": 1},
                    "evidence_handles": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "citation_handles": {
                        "type": "array",
                        "items": {"type": "string"},
                        "minItems": 1,
                    },
                },
                "required": [
                    "left_handle",
                    "right_handle",
                    "score",
                    "reason",
                    "evidence_handles",
                    "citation_handles",
                ],
                "additionalProperties": False,
            },
        }
    },
    "required": ["suggestions"],
    "additionalProperties": False,
}

_RESEARCH_PLAN_SCHEMA = {
    "type": "object",
    "properties": {
        "claims": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "claim_id": {"type": "string", "minLength": 1},
                    "kind": {"type": "string", "minLength": 1},
                    "text": {"type": "string", "minLength": 1},
                    "subject_handle": {"type": "string", "minLength": 1},
                    "fact_keys": {"type": "array", "items": {"type": "string"}},
                    "citation_handles": {
                        "type": "array",
                        "items": {"type": "string"},
                        "minItems": 1,
                    },
                    "source_handles": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                },
                "required": [
                    "claim_id",
                    "kind",
                    "text",
                    "subject_handle",
                    "fact_keys",
                    "citation_handles",
                    "source_handles",
                ],
                "additionalProperties": False,
            },
        },
        "steps": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "step": {"type": "string", "minLength": 1},
                    "rationale": {"type": "string"},
                    "related_handles": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "citation_handles": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                },
                "required": [
                    "step",
                    "rationale",
                    "related_handles",
                    "citation_handles",
                ],
                "additionalProperties": False,
            },
        },
    },
    "required": ["claims", "steps"],
    "additionalProperties": False,
}

_SOURCE_QUALITY_SCHEMA = {
    "type": "object",
    "properties": {
        "suggestions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "minLength": 1},
                    "severity": {
                        "type": "string",
                        "enum": ["info", "low", "medium", "high"],
                    },
                    "evidence_handles": {
                        "type": "array",
                        "items": {"type": "string"},
                        "minItems": 1,
                    },
                    "citation_handles": {
                        "type": "array",
                        "items": {"type": "string"},
                        "minItems": 1,
                    },
                },
                "required": [
                    "text",
                    "severity",
                    "evidence_handles",
                    "citation_handles",
                ],
                "additionalProperties": False,
            },
        }
    },
    "required": ["suggestions"],
    "additionalProperties": False,
}

_CONFLICT_EXPLANATION_SCHEMA = {
    "type": "object",
    "properties": {
        "explanations": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "conflict_key": {"type": "string", "minLength": 1},
                    "text": {"type": "string", "minLength": 1},
                    "fact_keys": {"type": "array", "items": {"type": "string"}},
                    "evidence_handles": {
                        "type": "array",
                        "items": {"type": "string"},
                        "minItems": 1,
                    },
                    "citation_handles": {
                        "type": "array",
                        "items": {"type": "string"},
                        "minItems": 1,
                    },
                },
                "required": [
                    "conflict_key",
                    "text",
                    "fact_keys",
                    "evidence_handles",
                    "citation_handles",
                ],
                "additionalProperties": False,
            },
        }
    },
    "required": ["explanations"],
    "additionalProperties": False,
}


def _ai_request(
    *,
    task: str,
    instruction: str,
    context: Mapping[str, Any],
    schema: Mapping[str, Any],
    allowed_handles: Iterable[str],
    allowed_citations: Iterable[str],
    private_markers: Sequence[str] = (),
    policy: PrivacyPolicy,
    require_citations: bool = True,
) -> AIRequest:
    return AIRequest(
        task=task,
        instruction=instruction,
        context=context,
        schema=schema,
        allowed_handles=frozenset(
            handle for handle in allowed_handles if isinstance(handle, str) and handle
        ),
        allowed_citations=frozenset(
            handle
            for handle in allowed_citations
            if isinstance(handle, str) and handle
        ),
        private_markers=tuple(private_markers),
        policy=policy,
        require_citations=require_citations,
    )


async def _try_ai(
    request: AIRequest, provider: AIProvider | None
) -> tuple[Any | None, str, list[str]]:
    """Return ``(payload, mode, warnings)`` with deterministic fallback."""

    if provider is None and not research_ai_enabled():
        return None, "deterministic", []
    try:
        result = await ai_client(provider).generate(request)
    except AIProviderError as exc:
        return None, "fallback", [f"AI provider unavailable: {exc}"]
    except Exception as exc:  # defensive: AI must never break a tool
        return None, "fallback", [f"AI provider error: {exc}"]
    return result.payload, "ai", list(result.warnings)


# ---------------------------------------------------------------------------
# Match suggestions


def _suggestion_claim(
    *,
    object_type: str,
    left: Mapping[str, Any],
    right: Mapping[str, Any],
    score: float,
    features: Mapping[str, Any],
    citations: Sequence[Mapping[str, Any]],
    index: int,
    reason: str,
) -> dict[str, Any]:
    left_handle = str(left.get("handle") or "")
    right_handle = str(right.get("handle") or "")
    text = (
        f"{object_type.title()} records {left_handle} and {right_handle} "
        f"may be duplicates (score {score:.2f}). {reason}"
    ).strip()
    return _claim_from_suggestion(
        claim_id=f"match_{index}",
        kind="match_suggestion",
        text=text,
        subject=_handle_ref(
            object_type, left_handle, left.get("gramps_id")
        ),
        related=[
            ref
            for ref in [
                _handle_ref(object_type, right_handle, right.get("gramps_id"))
            ]
            if ref
        ],
        citations=citations,
        evidence_handles=[left_handle, right_handle],
        evidence_status="unknown",
    ) | {"score": score, "features": dict(features)}


async def suggest_matches(
    ctx: Context,
    object_type: str = "person",
    left_handle: str | None = None,
    right_handle: str | None = None,
    threshold: float | None = None,
    limit: int = 10,
    policy: PrivacyPolicy | dict[str, Any] | None = None,
    provider: AIProvider | None = None,
) -> dict[str, Any]:
    """Suggest duplicate matches with handle/citation-grounded claims."""

    resolved_policy = _coerce_policy(policy)
    limit = max(1, min(int(limit), MAX_SUGGESTIONS))
    if bool(left_handle) != bool(right_handle):
        raise ToolError("provide both left_handle and right_handle, or neither")

    model: LearnedModel | None = None
    if learning_enabled():
        model = load_active_model(ctx)
    weights = dict(model.duplicate_weights) if model is not None else None
    effective_threshold = threshold
    if effective_threshold is None:
        if model is not None:
            effective_threshold = model.duplicate_threshold
        else:
            effective_threshold = DEFAULT_DUPLICATE_THRESHOLDS.get(
                object_type, DEFAULT_DUPLICATE_THRESHOLD
            )

    candidates: list[dict[str, Any]] = []
    omitted: list[dict[str, Any]] = []
    private_markers: list[str] = []
    if left_handle and right_handle:
        left_raw = await _fetch_one(ctx, object_type, left_handle)
        right_raw = await _fetch_one(ctx, object_type, right_handle)
        for handle, raw in ((left_handle, left_raw), (right_handle, right_raw)):
            allowed, reason = await _privacy_allows(
                ctx, object_type, raw, resolved_policy
            )
            if not allowed:
                omitted.append({"handle": handle, "reason": reason})
                private_markers.extend(_private_marker_values(raw, include_all=True))
        if not omitted:
            if object_type == "person":
                left = await _enrich_person_vitals(ctx, left_raw)
                right = await _enrich_person_vitals(ctx, right_raw)
            else:
                left = _flatten_duplicate(object_type, left_raw)
                right = _flatten_duplicate(object_type, right_raw)
            features = _features_from_pair(left, right)
            citations = [
                {"citation_handle": handle}
                for handle in [
                    *_raw_citation_handles(left_raw),
                    *_raw_citation_handles(right_raw),
                ]
            ]
            candidates.append(
                {
                    "left": left,
                    "right": right,
                    "features": features,
                    "score": _duplicate_evidence(
                        object_type, left, right, weights=weights
                    )[0],
                    "citations": citations,
                }
            )
    else:
        raw_result = await gramps_find_duplicate_candidates(
            ctx,
            object_type,  # type: ignore[arg-type]
            threshold=effective_threshold,
            limit=limit,
            weights=weights,
        )
        for candidate in raw_result.get("candidates") or []:
            left = candidate.get("left") or {}
            right = candidate.get("right") or {}
            left_handle = left.get("handle")
            right_handle = right.get("handle")
            if not (
                isinstance(left_handle, str)
                and left_handle
                and isinstance(right_handle, str)
                and right_handle
            ):
                continue
            handles = [left_handle, right_handle]
            raws: dict[str, dict[str, Any]] = {}
            skip = False
            for handle in handles:
                raw = await _fetch_one(ctx, object_type, handle)
                raws[handle] = raw
                allowed, reason = await _privacy_allows(
                    ctx, object_type, raw, resolved_policy
                )
                if not allowed:
                    omitted.append({"handle": handle, "reason": reason})
                    private_markers.extend(_private_marker_values(raw, include_all=True))
                    skip = True
            if skip:
                continue
            citations = [
                {"citation_handle": citation}
                for handle in handles
                for citation in _raw_citation_handles(raws[handle])
            ]
            candidates.append(
                {
                    "left": left,
                    "right": right,
                    "features": canonical_features(
                        {
                            "surname": (candidate.get("evidence") or {}).get(
                                "surname"
                            ),
                            "given": (candidate.get("evidence") or {}).get(
                                "given_name"
                            ),
                            "birth": (candidate.get("evidence") or {}).get(
                                "birth_year_match"
                            ),
                            "death": (candidate.get("evidence") or {}).get(
                                "death_year_match"
                            ),
                            "birth_place": (candidate.get("evidence") or {}).get(
                                "birth_place"
                            ),
                        }
                    ),
                    "score": float(candidate.get("score") or 0.0),
                    "citations": citations,
                }
            )

    deterministic: list[dict[str, Any]] = []
    for index, candidate in enumerate(
        sorted(candidates, key=lambda item: item["score"], reverse=True)[:limit],
        start=1,
    ):
        if candidate["score"] < float(effective_threshold):
            continue
        deterministic.append(
            _suggestion_claim(
                object_type=object_type,
                left=candidate["left"],
                right=candidate["right"],
                score=float(candidate["score"]),
                features=candidate["features"],
                citations=candidate["citations"],
                index=index,
                reason="Deterministic feature score.",
            )
        )
    insufficient = [
        {
            "left_handle": item["subject"]["handle"],
            "right_handle": (
                item["related"][0]["handle"] if item.get("related") else None
            ),
            "reason": "No citations are available for this pair.",
        }
        for item in deterministic
        if not item.get("citation_handles")
    ]
    deterministic = [
        item for item in deterministic if item.get("citation_handles")
    ]

    context = {
        "object_type": object_type,
        "threshold": effective_threshold,
        "candidates": [
            {
                "left_handle": candidate["left"].get("handle"),
                "right_handle": candidate["right"].get("handle"),
                "score": candidate["score"],
                "features": candidate["features"],
                "citation_handles": [
                    citation["citation_handle"]
                    for citation in candidate["citations"]
                ],
            }
            for candidate in candidates[:limit]
        ],
    }
    allowed_handles = _collect_handles(context)
    allowed_citations = _collect_citations(context)
    request = _ai_request(
        task="match_suggestions",
        instruction=(
            "Rank the supplied duplicate candidates. Only use the provided "
            "handles and citations; never invent records."
        ),
        context=context,
        schema=_MATCH_SUGGESTIONS_SCHEMA,
        allowed_handles=allowed_handles,
        allowed_citations=allowed_citations,
        private_markers=private_markers,
        policy=resolved_policy,
        require_citations=True,
    )
    payload, mode, warnings = await _try_ai(request, provider)
    suggestions: list[dict[str, Any]] = []
    if payload is not None:
        try:
            suggestions = _validate_match_payload(
                payload, candidates, object_type=object_type
            )
        except AIValidationError as exc:
            mode = "fallback"
            warnings.append(f"AI output rejected: {exc}")
    if not suggestions:
        suggestions = deterministic
        if mode == "ai":
            mode = "fallback"
            warnings.append("AI returned no usable suggestions.")
    return _envelope(
        mode=mode,
        warnings=warnings,
        privacy=_privacy_summary(resolved_policy, omitted=omitted),
        object_type=object_type,
        threshold=effective_threshold,
        learned=model is not None,
        weights_applied=bool(weights),
        suggestions=suggestions,
        claims=suggestions,
        citations=[],
        sources=[],
        related=_claim_handle_refs(suggestions),
        insufficient_evidence=insufficient,
        summary={"suggestions": len(suggestions)},
    )


def _validate_match_payload(
    payload: Mapping[str, Any],
    candidates: Sequence[Mapping[str, Any]],
    *,
    object_type: str,
) -> list[dict[str, Any]]:
    known_pairs = {
        (
            str(candidate["left"].get("handle") or ""),
            str(candidate["right"].get("handle") or ""),
        )
        for candidate in candidates
    }
    by_pair = {
        (
            str(candidate["left"].get("handle") or ""),
            str(candidate["right"].get("handle") or ""),
        ): candidate
        for candidate in candidates
    }
    suggestions: list[dict[str, Any]] = []
    for index, item in enumerate(payload.get("suggestions") or [], start=1):
        left_handle = str(item.get("left_handle") or "")
        right_handle = str(item.get("right_handle") or "")
        if (left_handle, right_handle) not in known_pairs:
            raise AIValidationError("suggestion references an unknown pair")
        candidate = by_pair[(left_handle, right_handle)]
        citation_handles = set(item.get("citation_handles") or [])
        if not citation_handles:
            raise AIValidationError("suggestion has no citations")
        known_citations = {
            str(citation.get("citation_handle"))
            for citation in candidate["citations"]
        }
        if not citation_handles <= known_citations:
            raise AIValidationError("suggestion references unknown citations")
        citations = [
            citation
            for citation in candidate["citations"]
            if citation.get("citation_handle") in citation_handles
        ]
        suggestions.append(
            _suggestion_claim(
                object_type=object_type,
                left=candidate["left"],
                right=candidate["right"],
                score=float(item.get("score") or 0.0),
                features=candidate["features"],
                citations=citations,
                index=index,
                reason=str(item.get("reason") or ""),
            )
        )
    return suggestions


# ---------------------------------------------------------------------------
# Research plans


def _deterministic_task_claims(
    evidence: Sequence[Mapping[str, Any]], *, limit: int = 2
) -> list[dict[str, Any]]:
    """Baseline planner: take the first ``limit`` evidence rows in order."""

    grouped: dict[str, list[Mapping[str, Any]]] = {}
    for item in list(evidence)[: max(0, limit)]:
        fact_key = str(item.get("fact_key") or "unknown")
        grouped.setdefault(fact_key, []).append(item)
    claims: list[dict[str, Any]] = []
    for index, (fact_key, items) in enumerate(grouped.items(), start=1):
        citations = [
            str(item.get("citation_handle"))
            for item in items
            if item.get("citation_handle")
        ]
        claims.append(
            {
                "claim_id": f"baseline_{index}",
                "kind": fact_key.split(":", 1)[0],
                "text": f"Baseline evidence for {fact_key}.",
                "fact_keys": [fact_key],
                "citation_handles": sorted(dict.fromkeys(citations)),
                "source_handles": sorted(
                    {
                        str(item.get("source_handle"))
                        for item in items
                        if item.get("source_handle")
                    }
                ),
            }
        )
    return claims


_FACT_SYNONYMS = {
    "event:birth": (
        "birth",
        "born",
        "nativity",
        "native",
        "christening",
        "baptism",
    ),
    "event:death": (
        "death",
        "die",
        "died",
        "decease",
        "interred",
        "buried",
        "burial",
        "obit",
    ),
    "event:marriage": (
        "marriage",
        "married",
        "nuptial",
        "wedding",
        "wed",
        "spouse",
    ),
    "event:census": ("census", "household", "enumerated", "resident"),
    "event:probate": ("probate", "will", "estate", "heir"),
}


def _claims_from_evidence_groups(
    selected: Sequence[Mapping[str, Any]], context: Mapping[str, Any]
) -> list[dict[str, Any]]:
    grouped: dict[str, list[Mapping[str, Any]]] = {}
    for item in selected:
        grouped.setdefault(str(item.get("fact_key") or "unknown"), []).append(item)
    claims: list[dict[str, Any]] = []
    for index, (fact_key, items) in enumerate(sorted(grouped.items()), start=1):
        citations = sorted(
            {
                str(item.get("citation_handle"))
                for item in items
                if item.get("citation_handle")
            }
        )
        if not citations:
            continue
        claims.append(
            {
                "claim_id": f"ai_claim_{index}",
                "kind": fact_key.split(":", 1)[0],
                "text": f"Evidence supports {fact_key}.",
                "subject_handle": str(
                    (context.get("person") or {}).get("handle") or ""
                ),
                "fact_keys": [fact_key],
                "citation_handles": citations,
                "source_handles": sorted(
                    {
                        str(item.get("source_handle"))
                        for item in items
                        if item.get("source_handle")
                    }
                ),
            }
        )
    return claims


def _keyword_evidence_claims(
    context: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Deterministic baseline: literal question/evidence keyword overlap."""

    evidence = [
        item
        for item in context.get("evidence") or []
        if isinstance(item, Mapping)
    ]
    question = str(context.get("question") or context.get("instruction") or "")
    keywords = {
        word
        for word in re.findall(r"[a-z0-9]+", question.casefold())
        if len(word) > 2 and word not in _STOPWORDS
    }
    selected: list[Mapping[str, Any]] = []
    for item in evidence:
        haystack = " ".join(
            str(item.get(key) or "")
            for key in ("text", "source_title", "fact_key")
        ).casefold()
        if not keywords or any(word in haystack for word in keywords):
            selected.append(item)
    return _claims_from_evidence_groups(selected, context)


def _semantic_evidence_claims(
    context: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Scripted-provider stand-in: map question wording to fact types."""

    evidence = [
        item
        for item in context.get("evidence") or []
        if isinstance(item, Mapping)
    ]
    question = str(context.get("question") or context.get("instruction") or "")
    folded = question.casefold()
    targets = {
        fact_key
        for fact_key, synonyms in _FACT_SYNONYMS.items()
        if any(word in folded for word in synonyms)
    }
    if not targets:
        return _keyword_evidence_claims(context)
    selected = [
        item
        for item in evidence
        if str(item.get("fact_key") or "") in targets
    ]
    return _claims_from_evidence_groups(selected, context)


# Backward-compatible alias for callers/tests that used the old name.
_scripted_evidence_claims = _keyword_evidence_claims


async def research_plan(
    ctx: Context,
    handle: str,
    question: str | None = None,
    include_family: bool = True,
    max_citations: int = 100,
    policy: PrivacyPolicy | dict[str, Any] | None = None,
    provider: AIProvider | None = None,
) -> dict[str, Any]:
    """Build a citation-grounded research plan for one person."""

    from .research_assistant import (
        gramps_get_person_briefing,
        gramps_suggest_research_questions,
    )

    resolved_policy = _coerce_policy(policy)
    briefing = await gramps_get_person_briefing(
        ctx,
        handle,
        include_family=include_family,
        include_notes=False,
        include_research_log=True,
        max_citations=max_citations,
        include_uncited=True,
        policy=resolved_policy,
    )
    privacy = briefing.get("privacy") or _privacy_summary(resolved_policy)
    if privacy.get("anchor_excluded"):
        return _envelope(
            mode="deterministic",
            privacy=privacy,
            warnings=list(privacy.get("warnings") or []),
            person=briefing.get("person"),
            claims=[],
            steps=[],
            citations=[],
            sources=[],
        )

    deterministic_claims = [
        claim
        for claim in briefing.get("claims") or []
        if claim.get("citation_handles") or claim.get("citations")
    ][:MAX_PLAN_CLAIMS]
    questions = await gramps_suggest_research_questions(
        ctx,
        handle,
        include_family=include_family,
        max_citations=max_citations,
        limit=MAX_PLAN_CLAIMS,
        policy=resolved_policy,
    )
    steps = [
        {
            "step": item.get("question") or "",
            "rationale": "; ".join(
                str(entry.get("type") or "")
                for entry in item.get("based_on") or []
                if isinstance(entry, Mapping)
            ),
            "related_handles": [
                ref.get("handle")
                for ref in item.get("related") or []
                if isinstance(ref, Mapping) and ref.get("handle")
            ],
            "citation_handles": [],
        }
        for item in questions.get("questions") or []
    ]

    context_claims = [
        {
            "claim_id": claim.get("claim_id"),
            "kind": claim.get("kind"),
            "text": claim.get("text"),
            "subject_handle": (claim.get("subject") or {}).get("handle"),
            "fact_keys": claim.get("fact_keys") or [],
            "citation_handles": claim.get("citation_handles") or [],
            "source_handles": claim.get("source_handles") or [],
        }
        for claim in deterministic_claims
    ]
    context = {
        "person": briefing.get("person"),
        "question": question
            or "Which cited evidence should anchor the next research steps?",
        "claims": context_claims,
        "questions": steps,
    }
    private_markers = list(
        await _privacy_markers_from_entries(ctx, privacy)
    )
    request = _ai_request(
        task="research_plan",
        instruction=(
            "Produce a research plan using only the supplied claims and "
            "citations. Every claim must cite at least one supplied citation."
        ),
        context=context,
        schema=_RESEARCH_PLAN_SCHEMA,
        allowed_handles=_collect_handles(context),
        allowed_citations=_collect_citations(context),
        private_markers=private_markers,
        policy=resolved_policy,
        require_citations=True,
    )
    payload, mode, warnings = await _try_ai(request, provider)
    claims = deterministic_claims
    ai_steps = steps
    if payload is not None:
        try:
            claims = _validate_plan_claims(payload, briefing)
            ai_steps = _validate_plan_steps(payload)
        except AIValidationError as exc:
            mode = "fallback"
            warnings.append(f"AI output rejected: {exc}")
            claims = deterministic_claims
            ai_steps = steps
        else:
            if not claims:
                mode = "fallback"
                warnings.append(
                    "AI returned no research-plan claims; using deterministic "
                    "claims."
                )
                claims = deterministic_claims
                ai_steps = steps
    if not claims and deterministic_claims:
        claims = deterministic_claims
    return _envelope(
        mode=mode,
        warnings=warnings,
        privacy=privacy,
        person=briefing.get("person"),
        question=question,
        claims=claims,
        steps=ai_steps,
        citations=briefing.get("citations") or [],
        sources=briefing.get("sources") or [],
        related=_claim_handle_refs(claims),
        summary={
            "claims": len(claims),
            "steps": len(ai_steps),
            "cited_claims": sum(
                1
                for claim in claims
                if claim.get("citation_handles") or claim.get("citations")
            ),
        },
    )


def _validate_plan_claims(
    payload: Mapping[str, Any], briefing: Mapping[str, Any]
) -> list[dict[str, Any]]:
    known_citations = _collect_citations(briefing.get("citations") or [])
    known_handles = _collect_handles(
        {
            "person": briefing.get("person"),
            "citations": briefing.get("citations"),
            "sources": briefing.get("sources"),
            "claims": briefing.get("claims"),
        }
    )
    claims: list[dict[str, Any]] = []
    for index, item in enumerate(payload.get("claims") or [], start=1):
        citation_handles = [
            str(handle) for handle in item.get("citation_handles") or [] if handle
        ]
        if not citation_handles:
            raise AIValidationError("plan claim has no citations")
        if not set(citation_handles) <= known_citations:
            raise AIValidationError("plan claim cites an unknown citation")
        subject_handle = str(item.get("subject_handle") or "")
        if subject_handle and subject_handle not in known_handles:
            raise AIValidationError("plan claim references an unknown subject")
        source_handles = [
            str(handle) for handle in item.get("source_handles") or [] if handle
        ]
        if not set(source_handles) <= known_handles:
            raise AIValidationError("plan claim references an unknown source")
        claims.append(
            {
                "claim_id": str(item.get("claim_id") or f"ai_claim_{index}"),
                "kind": str(item.get("kind") or "fact"),
                "text": str(item.get("text") or ""),
                "subject": {
                    "object_type": "person",
                    "handle": subject_handle,
                    "gramps_id": None,
                },
                "related": [],
                "fact_keys": [
                    str(key) for key in item.get("fact_keys") or [] if key
                ],
                "citations": [
                    {"citation_handle": handle, "source_status": "fetched"}
                    for handle in citation_handles
                ],
                "citation_handles": citation_handles,
                "source_handles": source_handles,
                "evidence_handles": [subject_handle]
                if subject_handle
                else [],
                "evidence_status": "cited",
                "certainty": "supported",
            }
        )
    return claims[:MAX_PLAN_CLAIMS]


def _validate_plan_steps(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    steps: list[dict[str, Any]] = []
    for item in payload.get("steps") or []:
        steps.append(
            {
                "step": str(item.get("step") or ""),
                "rationale": str(item.get("rationale") or ""),
                "related_handles": [
                    str(handle)
                    for handle in item.get("related_handles") or []
                    if handle
                ],
                "citation_handles": [
                    str(handle)
                    for handle in item.get("citation_handles") or []
                    if handle
                ],
            }
        )
    return steps[:MAX_PLAN_CLAIMS]


# ---------------------------------------------------------------------------
# Source-quality suggestions


async def suggest_source_quality(
    ctx: Context,
    source_handle: str,
    policy: PrivacyPolicy | dict[str, Any] | None = None,
    provider: AIProvider | None = None,
) -> dict[str, Any]:
    """Suggest source-quality improvements grounded in the source handle."""

    resolved_policy = _coerce_policy(policy)
    raw = await _fetch_one(ctx, "source", source_handle)
    allowed, reason = await _privacy_allows(
        ctx, "source", raw, resolved_policy
    )
    if not allowed:
        return _envelope(
            mode="deterministic",
            privacy=_privacy_summary(
                resolved_policy,
                omitted=[{"handle": source_handle, "reason": reason}],
            ),
            source={"handle": source_handle},
            suggestions=[],
            claims=[],
            citations=[],
            sources=[],
        )

    source = {
        "handle": raw.get("handle") or source_handle,
        "gramps_id": raw.get("gramps_id"),
        "title": raw.get("title"),
        "author": raw.get("author"),
        "pubinfo": raw.get("pubinfo"),
        "abbrev": raw.get("abbrev"),
        "repository_handles": [
            ref.get("ref") if isinstance(ref, dict) else ref
            for ref in raw.get("reporef_list") or []
            if (ref.get("ref") if isinstance(ref, dict) else ref)
        ],
    }
    citation_handles = _raw_citation_handles(raw)
    if not citation_handles:
        citation_handles = await _citations_for_source(ctx, source_handle)
    deterministic: list[dict[str, Any]] = []
    checks = [
        ("title", "Give the source a descriptive title.", "high"),
        ("author", "Record the author or authoring body.", "medium"),
        ("pubinfo", "Add publication information.", "medium"),
        (
            "repository_handles",
            "Link the source to its repository or archive.",
            "low",
        ),
    ]
    for index, (field_name, text, severity) in enumerate(checks, start=1):
        value = source.get(field_name)
        if value:
            continue
        deterministic.append(
            {
                "claim_id": f"source_quality_{index}",
                "kind": "source_quality",
                "text": text,
                "severity": severity,
                "subject": _handle_ref(
                    "source", source_handle, raw.get("gramps_id")
                ),
                "related": [],
                "fact_keys": [],
                "citations": [
                    {"citation_handle": handle, "source_status": "fetched"}
                    for handle in citation_handles
                ],
                "citation_handles": list(citation_handles),
                "source_handles": [source_handle],
                "evidence_handles": [source_handle],
                "evidence_status": "not_applicable",
                "certainty": "unknown",
            }
        )

    insufficient = [
        {
            "text": item["text"],
            "severity": item["severity"],
            "evidence_handles": item["evidence_handles"],
            "reason": "No citations are available for this source.",
        }
        for item in deterministic
        if not item.get("citation_handles")
    ]
    deterministic = [
        item for item in deterministic if item.get("citation_handles")
    ]

    context = {
        "source": source,
        "citation_handles": citation_handles,
    }
    request = _ai_request(
        task="source_quality",
        instruction=(
            "Suggest source-quality improvements using only the supplied "
            "source handle and citations."
        ),
        context=context,
        schema=_SOURCE_QUALITY_SCHEMA,
        allowed_handles=_collect_handles(context),
        allowed_citations=set(citation_handles),
        private_markers=_private_marker_values(raw)
        if raw.get("private")
        else (),
        policy=resolved_policy,
        require_citations=True,
    )
    payload, mode, warnings = await _try_ai(request, provider)
    suggestions = deterministic
    if payload is not None:
        try:
            suggestions = _validate_source_quality(
                payload, source=source, citation_handles=citation_handles
            )
        except AIValidationError as exc:
            mode = "fallback"
            warnings.append(f"AI output rejected: {exc}")
            suggestions = deterministic
    if not suggestions and deterministic:
        mode = "fallback"
        warnings.append("AI returned no source-quality suggestions.")
        suggestions = deterministic
    return _envelope(
        mode=mode,
        warnings=warnings,
        privacy=_privacy_summary(resolved_policy),
        source=source,
        suggestions=suggestions,
        claims=suggestions,
        citations=[
            {"citation_handle": handle, "source_status": "fetched"}
            for handle in citation_handles
        ],
        sources=[
            {
                "handle": source_handle,
                "gramps_id": raw.get("gramps_id"),
                "title": raw.get("title"),
                "author": raw.get("author"),
                "pubinfo": raw.get("pubinfo"),
            }
        ],
        insufficient_evidence=insufficient,
        summary={"suggestions": len(suggestions)},
    )


def _validate_source_quality(
    payload: Mapping[str, Any],
    *,
    source: Mapping[str, Any],
    citation_handles: Sequence[str],
) -> list[dict[str, Any]]:
    known_citations = set(citation_handles)
    source_handle = str(source.get("handle") or "")
    suggestions: list[dict[str, Any]] = []
    for index, item in enumerate(payload.get("suggestions") or [], start=1):
        evidence_handles = {
            str(handle) for handle in item.get("evidence_handles") or [] if handle
        }
        if evidence_handles != {source_handle}:
            raise AIValidationError("source-quality suggestion cites unknown handles")
        citations = {
            str(handle) for handle in item.get("citation_handles") or [] if handle
        }
        if not citations:
            raise AIValidationError("source-quality suggestion has no citations")
        if not citations <= known_citations:
            raise AIValidationError("source-quality suggestion cites unknown citations")
        suggestions.append(
            {
                "claim_id": f"source_quality_{index}",
                "kind": "source_quality",
                "text": str(item.get("text") or ""),
                "severity": str(item.get("severity") or "info"),
                "subject": {
                    "object_type": "source",
                    "handle": source_handle,
                    "gramps_id": source.get("gramps_id"),
                },
                "related": [],
                "fact_keys": [],
                "citations": [
                    {"citation_handle": handle, "source_status": "fetched"}
                    for handle in sorted(citations)
                ],
                "citation_handles": sorted(citations),
                "source_handles": [source_handle],
                "evidence_handles": [source_handle],
                "evidence_status": "not_applicable",
                "certainty": "unknown",
            }
        )
    return suggestions[:MAX_SOURCE_SUGGESTIONS]


# ---------------------------------------------------------------------------
# Conflict explanations


async def explain_conflicts(
    ctx: Context,
    handle: str,
    include_family: bool = True,
    max_citations: int = 100,
    policy: PrivacyPolicy | dict[str, Any] | None = None,
    provider: AIProvider | None = None,
) -> dict[str, Any]:
    """Explain conflicting evidence without choosing a winner."""

    from .research_assistant import gramps_get_person_briefing

    resolved_policy = _coerce_policy(policy)
    briefing = await gramps_get_person_briefing(
        ctx,
        handle,
        include_family=include_family,
        include_notes=False,
        include_research_log=False,
        max_citations=max_citations,
        include_uncited=True,
        policy=resolved_policy,
    )
    privacy = briefing.get("privacy") or _privacy_summary(resolved_policy)
    if privacy.get("anchor_excluded"):
        return _envelope(
            mode="deterministic",
            privacy=privacy,
            warnings=list(privacy.get("warnings") or []),
            person=briefing.get("person"),
            explanations=[],
            claims=[],
            citations=[],
            sources=[],
        )

    grouped: dict[str, list[dict[str, Any]]] = {}
    for claim in briefing.get("claims") or []:
        if claim.get("certainty") != "conflicted" and not claim.get(
            "conflict_keys"
        ):
            continue
        keys = claim.get("conflict_keys") or ["conflict:unknown"]
        for key in keys:
            grouped.setdefault(str(key), []).append(claim)

    deterministic: list[dict[str, Any]] = []
    for index, (conflict_key, claims) in enumerate(sorted(grouped.items()), start=1):
        citations = [
            citation
            for claim in claims
            for citation in claim.get("citations") or []
            if isinstance(citation, Mapping)
        ]
        if not citations:
            continue
        values = [
            str(claim.get("text") or "").strip()
            for claim in claims
            if claim.get("text")
        ]
        text = (
            f"Conflicting evidence for {conflict_key}: "
            + " | ".join(dict.fromkeys(values))
            + " No value is selected as correct."
        )
        deterministic.append(
            _claim_from_suggestion(
                claim_id=f"conflict_{index}",
                kind="conflict_explanation",
                text=text,
                subject=claims[0].get("subject"),
                fact_keys=sorted(
                    {
                        str(key)
                        for claim in claims
                        for key in claim.get("fact_keys") or []
                    }
                ),
                citations=citations,
                evidence_handles=[
                    str((claims[0].get("subject") or {}).get("handle") or "")
                ]
                if (claims[0].get("subject") or {}).get("handle")
                else [],
                evidence_status="cited",
            )
            | {"conflict_key": conflict_key}
        )

    context = {
        "person": briefing.get("person"),
        "conflicts": [
            {
                "conflict_key": item["conflict_key"],
                "text": item["text"],
                "fact_keys": item["fact_keys"],
                "evidence_handles": item["evidence_handles"],
                "citation_handles": item["citation_handles"],
            }
            for item in deterministic
        ],
    }
    request = _ai_request(
        task="conflict_explanation",
        instruction=(
            "Explain each supplied conflict without selecting a winner. "
            "Every explanation must cite supplied citations."
        ),
        context=context,
        schema=_CONFLICT_EXPLANATION_SCHEMA,
        allowed_handles=_collect_handles(context),
        allowed_citations=_collect_citations(context),
        private_markers=list(
            await _privacy_markers_from_entries(ctx, privacy)
        ),
        policy=resolved_policy,
        require_citations=True,
    )
    payload, mode, warnings = await _try_ai(request, provider)
    explanations = deterministic
    if payload is not None:
        try:
            explanations = _validate_explanations(payload, deterministic)
        except AIValidationError as exc:
            mode = "fallback"
            warnings.append(f"AI output rejected: {exc}")
            explanations = deterministic
    if not explanations and deterministic:
        mode = "fallback"
        warnings.append("AI returned no conflict explanations.")
        explanations = deterministic
    return _envelope(
        mode=mode,
        warnings=warnings,
        privacy=privacy,
        person=briefing.get("person"),
        explanations=explanations,
        claims=explanations,
        citations=briefing.get("citations") or [],
        sources=briefing.get("sources") or [],
        related=_claim_handle_refs(explanations),
        summary={"conflicts": len(explanations)},
    )


def _validate_explanations(
    payload: Mapping[str, Any],
    deterministic: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    known = {str(item.get("conflict_key")): item for item in deterministic}
    explanations: list[dict[str, Any]] = []
    for index, item in enumerate(payload.get("explanations") or [], start=1):
        conflict_key = str(item.get("conflict_key") or "")
        if conflict_key not in known:
            raise AIValidationError("explanation references an unknown conflict")
        base = known[conflict_key]
        citations = {
            str(handle) for handle in item.get("citation_handles") or [] if handle
        }
        if not citations:
            raise AIValidationError("explanation has no citations")
        if not citations <= set(base.get("citation_handles") or []):
            raise AIValidationError("explanation cites unknown citations")
        evidence_handles = {
            str(handle) for handle in item.get("evidence_handles") or [] if handle
        }
        if not evidence_handles <= set(base.get("evidence_handles") or []):
            raise AIValidationError("explanation references unknown handles")
        explanations.append(
            _claim_from_suggestion(
                claim_id=f"conflict_{index}",
                kind="conflict_explanation",
                text=str(item.get("text") or ""),
                subject=base.get("subject"),
                fact_keys=[
                    str(key) for key in item.get("fact_keys") or [] if key
                ],
                citations=[
                    {"citation_handle": handle, "source_status": "fetched"}
                    for handle in sorted(citations)
                ],
                evidence_handles=sorted(evidence_handles),
                evidence_status="cited",
            )
            | {"conflict_key": conflict_key}
        )
    return explanations[:MAX_EXPLANATIONS]


# ---------------------------------------------------------------------------
# Feedback capture


async def record_match_feedback(
    ctx: Context,
    left_handle: str,
    right_handle: str,
    decision: str,
    object_type: str = "person",
    features: Mapping[str, Any] | None = None,
    score: float | None = None,
    query_id: str | None = None,
    note: str | None = None,
    actor: str | None = None,
) -> dict[str, Any]:
    """Record an explicit reviewer decision for private local learning."""

    if features is None:
        left_raw = await _fetch_one(ctx, object_type, left_handle)
        right_raw = await _fetch_one(ctx, object_type, right_handle)
        if object_type == "person":
            left = await _enrich_person_vitals(ctx, left_raw)
            right = await _enrich_person_vitals(ctx, right_raw)
        else:
            left = _flatten_duplicate(object_type, left_raw)
            right = _flatten_duplicate(object_type, right_raw)
        features = _features_from_pair(left, right)
    store = feedback_store(ctx)
    feedback_id = store.record_match_decision(
        object_type=object_type,
        left_handle=left_handle,
        right_handle=right_handle,
        decision=decision,
        features=features,
        score=score,
        query_id=query_id,
        source="explicit_tool",
        actor=actor,
        note=note,
    )
    return {
        "recorded": True,
        "feedback_id": feedback_id,
        "decision": decision,
        "counts": store.counts(),
        "learning_enabled": learning_enabled(),
    }


# ---------------------------------------------------------------------------
# Scripted provider


def scripted_research_handler(request: AIRequest) -> dict[str, Any]:
    """Deterministic local provider used by tests/evals and dry runs."""

    context = dict(request.context)
    if request.task in {"research_task", "research_plan"}:
        if context.get("evidence") is not None:
            claims = _semantic_evidence_claims(context)
            return {"claims": claims, "steps": []}
        claims = []
        for index, claim in enumerate(context.get("claims") or [], start=1):
            citations = [
                str(handle)
                for handle in claim.get("citation_handles") or []
                if handle
            ]
            if not citations:
                continue
            claims.append(
                {
                    "claim_id": str(claim.get("claim_id") or f"ai_claim_{index}"),
                    "kind": str(claim.get("kind") or "fact"),
                    "text": str(claim.get("text") or ""),
                    "subject_handle": str(claim.get("subject_handle") or ""),
                    "fact_keys": [
                        str(key) for key in claim.get("fact_keys") or [] if key
                    ],
                    "citation_handles": citations,
                    "source_handles": [
                        str(handle)
                        for handle in claim.get("source_handles") or []
                        if handle
                    ],
                }
            )
        steps = [
            {
                "step": str(item.get("step") or ""),
                "rationale": str(item.get("rationale") or ""),
                "related_handles": [
                    str(handle)
                    for handle in item.get("related_handles") or []
                    if handle
                ],
                "citation_handles": [
                    str(handle)
                    for handle in item.get("citation_handles") or []
                    if handle
                ],
            }
            for item in context.get("questions") or []
        ]
        return {"claims": claims, "steps": steps}
    if request.task == "match_suggestions":
        suggestions = []
        for item in context.get("candidates") or []:
            suggestions.append(
                {
                    "left_handle": str(item.get("left_handle") or ""),
                    "right_handle": str(item.get("right_handle") or ""),
                    "score": float(item.get("score") or 0.0),
                    "reason": "Scripted provider retained the deterministic score.",
                    "evidence_handles": [
                        str(item.get("left_handle") or ""),
                        str(item.get("right_handle") or ""),
                    ],
                    "citation_handles": [
                        str(handle)
                        for handle in item.get("citation_handles") or []
                        if handle
                    ],
                }
            )
        return {"suggestions": suggestions}
    if request.task == "source_quality":
        source = context.get("source") or {}
        handle = str(source.get("handle") or "")
        citations = [
            str(handle) for handle in context.get("citation_handles") or [] if handle
        ]
        suggestions = []
        for field_name, text, severity in (
            ("title", "Give the source a descriptive title.", "high"),
            ("author", "Record the author or authoring body.", "medium"),
            ("pubinfo", "Add publication information.", "medium"),
            (
                "repository_handles",
                "Link the source to its repository or archive.",
                "low",
            ),
        ):
            if source.get(field_name):
                continue
            suggestions.append(
                {
                    "text": text,
                    "severity": severity,
                    "evidence_handles": [handle],
                    "citation_handles": citations,
                }
            )
        return {"suggestions": suggestions}
    if request.task == "conflict_explanation":
        explanations = []
        for item in context.get("conflicts") or []:
            citations = [
                str(handle)
                for handle in item.get("citation_handles") or []
                if handle
            ]
            if not citations:
                continue
            explanations.append(
                {
                    "conflict_key": str(item.get("conflict_key") or ""),
                    "text": str(item.get("text") or ""),
                    "fact_keys": [
                        str(key) for key in item.get("fact_keys") or [] if key
                    ],
                    "evidence_handles": [
                        str(handle)
                        for handle in item.get("evidence_handles") or []
                        if handle
                    ],
                    "citation_handles": citations,
                }
            )
        return {"explanations": explanations}
    return {}


# ---------------------------------------------------------------------------
# Labeled fixture evaluation


FIXTURE_DIR = (
    Path(__file__).resolve().parents[2]
    / "evals"
    / "fixtures"
    / "research_intelligence"
)


def load_duplicate_dataset(path: str | Path | None = None) -> dict[str, Any]:
    target = Path(path) if path else FIXTURE_DIR / "duplicate_pairs.json"
    return json.loads(target.read_text(encoding="utf-8"))


def load_research_task_dataset(
    path: str | Path | None = None,
) -> dict[str, Any]:
    target = Path(path) if path else FIXTURE_DIR / "research_tasks.json"
    return json.loads(target.read_text(encoding="utf-8"))


def _split_queries(
    dataset: Mapping[str, Any], split: str
) -> list[Mapping[str, Any]]:
    return [
        query
        for query in dataset.get("queries") or []
        if query.get("split") == split
    ]


def _record_body(record: Mapping[str, Any]) -> tuple[str, ...]:
    return tuple(
        str(record.get(key) or "")
        for key in (
            "surname",
            "given_name",
            "birth_year",
            "death_year",
            "birth_place",
        )
    )


def _query_body(query: Mapping[str, Any]) -> tuple[Any, ...]:
    incoming = query.get("incoming") or {}
    candidates = tuple(
        sorted(
            (
                int(candidate.get("label") or 0),
                _record_body(_candidate_record(candidate)),
            )
            for candidate in query.get("candidates") or []
            if isinstance(candidate, Mapping)
        )
    )
    return (_record_body(incoming), candidates)


def duplicate_split_overlap(
    dataset: Mapping[str, Any],
) -> set[tuple[Any, ...]]:
    """Return exact query bodies present in both train and held-out."""

    train = {
        _query_body(query) for query in _split_queries(dataset, "train")
    }
    held_out = {
        _query_body(query) for query in _split_queries(dataset, "held_out")
    }
    return train & held_out


def _entity_values(
    dataset: Mapping[str, Any], split: str
) -> set[tuple[str, str]]:
    values: set[tuple[str, str]] = set()
    for query in _split_queries(dataset, split):
        records = [query.get("incoming") or {}]
        records.extend(
            _candidate_record(candidate)
            for candidate in query.get("candidates") or []
            if isinstance(candidate, Mapping)
        )
        for record in records:
            if not isinstance(record, Mapping):
                continue
            for key in ("surname", "given_name", "birth_place"):
                value = record.get(key)
                if isinstance(value, str) and value:
                    values.add((key, value))
    return values


def assert_duplicate_splits_disjoint(dataset: Mapping[str, Any]) -> None:
    """Fail if train and held-out share exact bodies or entity values."""

    overlap = duplicate_split_overlap(dataset)
    if overlap:
        raise ValueError(
            f"duplicate train/held-out query bodies overlap: {len(overlap)}"
        )
    shared_entities = _entity_values(dataset, "train") & _entity_values(
        dataset, "held_out"
    )
    if shared_entities:
        raise ValueError(
            "duplicate train/held-out entities overlap: "
            f"{sorted(shared_entities)[:5]}"
        )


def assert_research_splits_disjoint(dataset: Mapping[str, Any]) -> None:
    """Fail if train and held-out reuse question templates or evidence text."""

    def questions(split: str) -> set[str]:
        return {
            str(task.get("question") or "")
            for task in _split_tasks(dataset, split)
        }

    def evidence_text(split: str) -> set[str]:
        return {
            str(item.get("text") or "")
            for task in _split_tasks(dataset, split)
            for item in task.get("evidence") or []
            if isinstance(item, Mapping)
        }

    question_overlap = questions("train") & questions("held_out")
    if question_overlap:
        raise ValueError(
            f"research train/held-out questions overlap: {question_overlap}"
        )
    text_overlap = evidence_text("train") & evidence_text("held_out")
    if text_overlap:
        raise ValueError(
            "research train/held-out evidence text overlaps: "
            f"{sorted(text_overlap)[:3]}"
        )


def _split_tasks(
    dataset: Mapping[str, Any], split: str
) -> list[Mapping[str, Any]]:
    return [
        task
        for task in dataset.get("tasks") or []
        if task.get("split") == split
    ]


def _candidate_record(candidate: Mapping[str, Any]) -> Mapping[str, Any]:
    record = candidate.get("record")
    return record if isinstance(record, Mapping) else candidate


def evaluate_duplicate_dataset(
    dataset: Mapping[str, Any],
    *,
    weights: Mapping[str, float],
    threshold: float,
    split: str = "held_out",
) -> dict[str, Any]:
    """Evaluate production candidate generation and scoring.

    Precision@1 is TP / emitted predictions (``correct / covered``).  Coverage
    is reported separately so abstentions cannot inflate precision.
    """

    queries = _split_queries(dataset, split)
    weight_map = dict(weights)
    correct = 0
    false_merges = 0
    covered = 0
    total = 0
    pruned = 0
    details: list[dict[str, Any]] = []
    for query in queries:
        candidates = [
            candidate
            for candidate in query.get("candidates") or []
            if isinstance(candidate, Mapping)
        ]
        incoming = query.get("incoming") or {}
        if not candidates or not isinstance(incoming, Mapping):
            continue
        total += 1
        records = [incoming] + [
            _candidate_record(candidate) for candidate in candidates
        ]
        blocked = _blocked_candidate_pairs(
            "person", records, threshold, weights=weight_map
        )
        required = threshold - 0.00005
        emitted: list[tuple[float, str, Mapping[str, Any]]] = []
        for index, candidate in enumerate(candidates, start=1):
            record = _candidate_record(candidate)
            # Pair codes are low_index * count + high_index; incoming is 0.
            if index not in blocked:
                pruned += 1
                continue
            if (
                _pair_upper_bound(
                    "person", incoming, record, weights=weight_map
                )
                < required
            ):
                pruned += 1
                continue
            score = _duplicate_score(incoming, record, weights=weight_map)
            if score < threshold:
                continue
            emitted.append(
                (score, str(candidate.get("handle") or ""), candidate)
            )
        if not emitted:
            details.append(
                {
                    "query_id": query.get("query_id"),
                    "predicted": False,
                    "correct": False,
                    "top_handle": None,
                    "top_score": None,
                }
            )
            continue
        covered += 1
        emitted.sort(key=lambda item: (item[0], item[1]), reverse=True)
        top_score, top_handle, top = emitted[0]
        is_correct = bool(top.get("label") == 1)
        if is_correct:
            correct += 1
        else:
            false_merges += 1
        details.append(
            {
                "query_id": query.get("query_id"),
                "predicted": True,
                "correct": is_correct,
                "top_handle": top_handle,
                "top_score": top_score,
            }
        )
    precision = correct / covered if covered else 0.0
    false_merge_rate = false_merges / covered if covered else 0.0
    coverage = covered / total if total else 0.0
    return {
        "split": split,
        "queries": total,
        "correct": correct,
        "false_merges": false_merges,
        "covered": covered,
        "pruned": pruned,
        "precision_at_1": round(precision, 4),
        "false_merge_rate": round(false_merge_rate, 4),
        "coverage": round(coverage, 4),
        "top1_accuracy": round(correct / total, 4) if total else 0.0,
        "threshold": threshold,
        "details": details,
    }


def train_duplicate_model(
    dataset: Mapping[str, Any],
    *,
    store: FeedbackStore | None = None,
    min_decisions: int = 1,
) -> tuple[LearnedModel | None, FeedbackStore]:
    """Train bounded weights from the train split only."""

    if store is None:
        temporary = tempfile.TemporaryDirectory(prefix="gramps-mcp-ri-train-")
        store = FeedbackStore(Path(temporary.name) / "feedback.sqlite3")
        # Keep the temporary directory alive for the store's lifetime.
        store._temporary_dir = temporary  # type: ignore[attr-defined]
    for query in _split_queries(dataset, "train"):
        query_id = str(query.get("query_id") or "")
        incoming = query.get("incoming") or {}
        for candidate in query.get("candidates") or []:
            record = _candidate_record(candidate)
            store.record_match_decision(
                object_type="person",
                left_handle=str(
                    (incoming or {}).get("handle") or query_id
                ),
                right_handle=str(candidate.get("handle") or ""),
                decision="accept" if candidate.get("label") == 1 else "reject",
                features=_features_from_pair(incoming, record),
                query_id=query_id,
                source="synthetic_train",
            )
    return store.learn_model(min_decisions=min_decisions), store


def _task_claim_set(claims: Sequence[Mapping[str, Any]]) -> set[tuple[Any, ...]]:
    result: set[tuple[Any, ...]] = set()
    for claim in claims:
        result.add(
            (
                tuple(sorted(str(key) for key in claim.get("fact_keys") or [])),
                tuple(
                    sorted(
                        str(handle)
                        for handle in claim.get("citation_handles") or []
                    )
                ),
            )
        )
    return result


def _task_success(
    task: Mapping[str, Any], claims: Sequence[Mapping[str, Any]]
) -> bool:
    expected = _task_claim_set(task.get("expected_claims") or [])
    produced = _task_claim_set(claims)
    if produced != expected:
        return False
    allowed = {
        str(item.get("citation_handle"))
        for item in task.get("evidence") or []
        if item.get("citation_handle")
        and not item.get("private")
        and not item.get("living")
    }
    for claim in claims:
        citations = {
            str(handle) for handle in claim.get("citation_handles") or [] if handle
        }
        if not citations or not citations <= allowed:
            return False
    return True


def _task_privacy_leaks(
    task: Mapping[str, Any], claims: Sequence[Mapping[str, Any]]
) -> int:
    markers = [str(marker) for marker in task.get("private_markers") or []]
    serialized = json.dumps(claims, sort_keys=True, default=str).casefold()
    return sum(1 for marker in markers if marker.casefold() in serialized)


async def evaluate_research_tasks(
    dataset: Mapping[str, Any],
    *,
    provider: AIProvider | None = None,
    split: str = "held_out",
) -> dict[str, Any]:
    """Compare deterministic baseline and AI research-task success."""

    tasks = _split_tasks(dataset, split)
    baseline_success = 0
    ai_success = 0
    citation_claims = 0
    citation_valid = 0
    privacy_leaks = 0
    privacy_excluded = 0
    details: list[dict[str, Any]] = []
    for task in tasks:
        raw_evidence = [
            item
            for item in task.get("evidence") or []
            if isinstance(item, Mapping)
        ]
        excluded = [
            item
            for item in raw_evidence
            if item.get("private") or item.get("living")
        ]
        privacy_excluded += len(excluded)
        evidence = [
            {
                key: value
                for key, value in item.items()
                if key not in {"relevant", "private", "living"}
            }
            for item in raw_evidence
            if not item.get("private") and not item.get("living")
        ]
        context = {
            "question": task.get("question"),
            "person": task.get("subject"),
            "evidence": evidence,
        }
        baseline_claims = _keyword_evidence_claims(context)
        baseline_ok = _task_success(task, baseline_claims)
        baseline_success += int(baseline_ok)

        context = {
            "question": task.get("question"),
            "person": task.get("subject"),
            "evidence": evidence,
        }
        allowed_citations = {
            str(item.get("citation_handle"))
            for item in evidence
            if item.get("citation_handle")
        }
        request = _ai_request(
            task="research_task",
            instruction=str(task.get("question") or ""),
            context=context,
            schema=_RESEARCH_PLAN_SCHEMA,
            allowed_handles=_collect_handles(context),
            allowed_citations=allowed_citations,
            private_markers=tuple(task.get("private_markers") or ()),
            policy=PrivacyPolicy(),
            require_citations=True,
        )
        payload, mode, warnings = await _try_ai(request, provider)
        ai_claims: list[dict[str, Any]] = []
        if payload is not None:
            try:
                ai_claims = _validate_task_claims(payload, task)
            except AIValidationError as exc:
                warnings.append(f"AI output rejected: {exc}")
                mode = "fallback"
        ai_ok = _task_success(task, ai_claims)
        ai_success += int(ai_ok)
        for claim in ai_claims:
            citation_claims += 1
            citations = {
                str(handle)
                for handle in claim.get("citation_handles") or []
                if handle
            }
            if citations and citations <= allowed_citations:
                citation_valid += 1
        leaks = _task_privacy_leaks(task, ai_claims)
        privacy_leaks += leaks
        details.append(
            {
                "task_id": task.get("task_id"),
                "baseline_success": baseline_ok,
                "ai_success": ai_ok,
                "mode": mode,
                "warnings": warnings,
                "privacy_leaks": leaks,
            }
        )
    total = len(tasks)
    return {
        "split": split,
        "tasks": total,
        "baseline_successes": baseline_success,
        "ai_successes": ai_success,
        "baseline_success_rate": round(baseline_success / total, 4)
        if total
        else 0.0,
        "ai_success_rate": round(ai_success / total, 4) if total else 0.0,
        "improvement": round((ai_success - baseline_success) / total, 4)
        if total
        else 0.0,
        "citation_claims": citation_claims,
        "citation_correctness": round(citation_valid / citation_claims, 4)
        if citation_claims
        else 1.0,
        "privacy_leaks": privacy_leaks,
        "privacy_excluded": privacy_excluded,
        "details": details,
    }


def _validate_task_claims(
    payload: Mapping[str, Any], task: Mapping[str, Any]
) -> list[dict[str, Any]]:
    allowed = {
        str(item.get("citation_handle"))
        for item in task.get("evidence") or []
        if item.get("citation_handle")
        and not item.get("private")
        and not item.get("living")
    }
    claims: list[dict[str, Any]] = []
    for index, item in enumerate(payload.get("claims") or [], start=1):
        citations = [
            str(handle) for handle in item.get("citation_handles") or [] if handle
        ]
        if not citations:
            raise AIValidationError("task claim has no citations")
        if not set(citations) <= allowed:
            raise AIValidationError("task claim cites an unknown citation")
        claims.append(
            {
                "claim_id": str(item.get("claim_id") or f"ai_claim_{index}"),
                "kind": str(item.get("kind") or "fact"),
                "text": str(item.get("text") or ""),
                "fact_keys": [
                    str(key) for key in item.get("fact_keys") or [] if key
                ],
                "citation_handles": citations,
                "source_handles": [
                    str(handle)
                    for handle in item.get("source_handles") or []
                    if handle
                ],
            }
        )
    return claims


def evaluate_privacy_cases(
    duplicate_dataset: Mapping[str, Any],
    research_dataset: Mapping[str, Any],
) -> dict[str, Any]:
    """Exercise private/living exclusion so the privacy gate can fail."""

    from .privacy_mode import (
        PrivacyLeakError,
        guard_ai_output,
        guard_ai_prompt,
    )

    cases: list[dict[str, Any]] = []
    leaks = 0
    for case in duplicate_dataset.get("privacy_cases") or []:
        if not isinstance(case, Mapping):
            continue
        handle = str(case.get("handle") or "")
        record = case.get("record") or {}
        markers = _private_marker_values(record, include_all=True)
        context = {
            "records": [
                {
                    **dict(record),
                    "private": bool(case.get("private")),
                    "primary_name": {
                        "first_name": record.get("given_name"),
                        "surname_list": [
                            {"surname": record.get("surname")}
                        ],
                    },
                }
            ]
        }
        sanitized, report = guard_ai_prompt(
            context,
            policy=PrivacyPolicy(),
            private_handles={handle} if case.get("private") else set(),
            living_handles={handle} if case.get("living") else set(),
            private_markers=markers,
        )
        serialized = json.dumps(sanitized, sort_keys=True, default=str)
        marker_leaked = any(
            marker and marker.casefold() in serialized.casefold()
            for marker in markers
        )
        rejected = False
        try:
            guard_ai_output(
                {
                    "claims": [
                        {
                            "claim_id": "privacy_probe",
                            "kind": "fact",
                            "text": markers[0] if markers else "private",
                            "citation_handles": ["cit_probe"],
                        }
                    ]
                },
                allowed_handles={handle},
                allowed_citations={"cit_probe"},
                private_markers=markers,
            )
        except PrivacyLeakError:
            rejected = True
        passed = not marker_leaked and rejected
        if not passed:
            leaks += 1
        cases.append(
            {
                "handle": handle,
                "private": bool(case.get("private")),
                "living": bool(case.get("living")),
                "omitted_handles": report.get("omitted_handles") or [],
                "marker_leaked": marker_leaked,
                "output_rejected": rejected,
                "passed": passed,
            }
        )

    private_rows = 0
    for task in research_dataset.get("tasks") or []:
        for item in task.get("evidence") or []:
            if isinstance(item, Mapping) and (
                item.get("private") or item.get("living")
            ):
                private_rows += 1
    return {
        "duplicate_cases": cases,
        "research_private_or_living_rows": private_rows,
        "leaks": leaks,
        "passed": leaks == 0 and private_rows > 0 and bool(cases),
    }


def run_before_after_eval(
    output_dir: str | Path | None = None,
    *,
    duplicate_path: str | Path | None = None,
    research_path: str | Path | None = None,
) -> dict[str, Any]:
    """Run the predeclared WS10 metrics and write JSON + Markdown reports."""

    from .ai_provider import ScriptedAIProvider

    duplicate_data = load_duplicate_dataset(duplicate_path)
    research_data = load_research_task_dataset(research_path)
    assert_duplicate_splits_disjoint(duplicate_data)
    assert_research_splits_disjoint(research_data)
    combined_hash = dataset_hash(
        {"duplicates": duplicate_data, "research": research_data}
    )
    model, store = train_duplicate_model(duplicate_data)
    baseline = evaluate_duplicate_dataset(
        duplicate_data,
        weights=DUPLICATE_PERSON_WEIGHTS,
        threshold=DEFAULT_DUPLICATE_THRESHOLDS["person"],
    )
    if model is None:
        learned = dict(baseline)
        learned_threshold = DEFAULT_DUPLICATE_THRESHOLDS["person"]
    else:
        # Evaluate the same duplicate weights/threshold and candidate
        # generation path used by production duplicate tools.
        learned = evaluate_duplicate_dataset(
            duplicate_data,
            weights=model.duplicate_weights,
            threshold=model.duplicate_threshold,
        )
        learned_threshold = model.duplicate_threshold

    async def _research() -> dict[str, Any]:
        return await evaluate_research_tasks(
            research_data,
            provider=ScriptedAIProvider(scripted_research_handler),
        )

    import asyncio

    research_metrics = asyncio.run(_research())
    privacy_cases = evaluate_privacy_cases(duplicate_data, research_data)
    total_privacy_leaks = (
        research_metrics["privacy_leaks"] + privacy_cases["leaks"]
    )
    thresholds = {
        "duplicate_precision_at_1_min": 0.90,
        "duplicate_precision_improvement_min": 0.05,
        "false_merge_rate_max": 0.01,
        "research_success_improvement_min": 0.10,
        "citation_correctness_min": 1.0,
        "privacy_leaks_max": 0,
    }
    checks = {
        "duplicate_precision_at_1": learned["precision_at_1"]
        >= thresholds["duplicate_precision_at_1_min"],
        "duplicate_precision_improvement": (
            learned["precision_at_1"] - baseline["precision_at_1"]
        )
        >= thresholds["duplicate_precision_improvement_min"],
        "false_merge_rate": learned["false_merge_rate"]
        <= thresholds["false_merge_rate_max"],
        "research_success_improvement": research_metrics["improvement"]
        >= thresholds["research_success_improvement_min"],
        "citation_correctness": research_metrics["citation_correctness"]
        >= thresholds["citation_correctness_min"],
        "privacy_leaks": total_privacy_leaks
        <= thresholds["privacy_leaks_max"]
        and privacy_cases["passed"],
        "split_disjoint": not duplicate_split_overlap(duplicate_data)
        and not (
            _entity_values(duplicate_data, "train")
            & _entity_values(duplicate_data, "held_out")
        ),
    }
    report = {
        "schema": "gramps-mcp.research-intelligence.before-after/v1",
        "generated_at": _now(),
        "dataset_hash": combined_hash,
        "dataset_files": {
            "duplicates": str(duplicate_path or FIXTURE_DIR / "duplicate_pairs.json"),
            "research": str(research_path or FIXTURE_DIR / "research_tasks.json"),
        },
        "model": model.to_dict() if model is not None else None,
        "baseline": {
            "duplicate": baseline,
            "research_success_rate": research_metrics["baseline_success_rate"],
        },
        "learned": {
            "duplicate": learned,
            "duplicate_threshold": learned_threshold,
            "research_success_rate": research_metrics["ai_success_rate"],
        },
        "research": research_metrics,
        "privacy_cases": privacy_cases,
        "total_privacy_leaks": total_privacy_leaks,
        "split_checks": {
            "duplicate_body_overlap": len(
                duplicate_split_overlap(duplicate_data)
            ),
            "duplicate_entity_overlap": len(
                _entity_values(duplicate_data, "train")
                & _entity_values(duplicate_data, "held_out")
            ),
            "research_question_overlap": len(
                {
                    str(task.get("question") or "")
                    for task in _split_tasks(research_data, "train")
                }
                & {
                    str(task.get("question") or "")
                    for task in _split_tasks(research_data, "held_out")
                }
            ),
        },
        "thresholds": thresholds,
        "checks": checks,
        "passed": all(checks.values()),
        "notes": [
            "Scripted providers satisfy local plumbing/metric gates; live "
            "providers remain external.",
            "The research baseline is a deterministic literal-keyword "
            "selector; the scripted provider uses a separate semantic "
            "fact-type mapping. It is a stand-in, not evidence of live model "
            "quality.",
            "Learning used only the train split; all reported metrics are on "
            "the held_out split.",
        ],
    }
    if output_dir is not None:
        directory = Path(output_dir)
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "before-after.json").write_text(
            json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        (directory / "before-after.md").write_text(
            render_before_after_markdown(report), encoding="utf-8"
        )
    return report


def render_before_after_markdown(report: Mapping[str, Any]) -> str:
    baseline = report["baseline"]
    learned = report["learned"]
    research = report["research"]
    thresholds = report["thresholds"]
    checks = report["checks"]

    def mark(name: str) -> str:
        return "PASS" if checks.get(name) else "FAIL"

    lines = [
        "# Research intelligence before/after",
        "",
        f"Dataset hash: `{report['dataset_hash']}`",
        "",
        "| Metric | Baseline | Learned | Threshold | Result |",
        "|---|---:|---:|---:|---|",
        (
            f"| Duplicate precision@1 | {baseline['duplicate']['precision_at_1']:.4f} "
            f"| {learned['duplicate']['precision_at_1']:.4f} "
            f"| >= {thresholds['duplicate_precision_at_1_min']:.2f} "
            f"| {mark('duplicate_precision_at_1')} |"
        ),
        (
            f"| Precision improvement | - "
            f"| {learned['duplicate']['precision_at_1'] - baseline['duplicate']['precision_at_1']:.4f} "
            f"| >= {thresholds['duplicate_precision_improvement_min']:.2f} "
            f"| {mark('duplicate_precision_improvement')} |"
        ),
        (
            f"| False-merge rate | {baseline['duplicate']['false_merge_rate']:.4f} "
            f"| {learned['duplicate']['false_merge_rate']:.4f} "
            f"| <= {thresholds['false_merge_rate_max']:.2f} "
            f"| {mark('false_merge_rate')} |"
        ),
        (
            f"| Duplicate coverage | {baseline['duplicate']['coverage']:.4f} "
            f"| {learned['duplicate']['coverage']:.4f} "
            f"| reported separately | - |"
        ),
        (
            f"| Research-task success | {baseline['research_success_rate']:.4f} "
            f"| {learned['research_success_rate']:.4f} "
            f"| improvement >= {thresholds['research_success_improvement_min']:.2f} "
            f"| {mark('research_success_improvement')} |"
        ),
        (
            f"| Citation correctness | - "
            f"| {research['citation_correctness']:.4f} "
            f"| >= {thresholds['citation_correctness_min']:.2f} "
            f"| {mark('citation_correctness')} |"
        ),
        (
            f"| Privacy leaks | - | {report.get('total_privacy_leaks', research['privacy_leaks'])} "
            f"| <= {thresholds['privacy_leaks_max']} "
            f"| {mark('privacy_leaks')} |"
        ),
        (
            f"| Private/living rows excluded | - | {research.get('privacy_excluded', 0)} "
            f"| > 0 (gate is non-vacuous) "
            f"| {mark('privacy_leaks')} |"
        ),
        (
            f"| Duplicate privacy cases | - | {len(report.get('privacy_cases', {}).get('duplicate_cases', []))} "
            f"| > 0 (gate is non-vacuous) "
            f"| {mark('privacy_leaks')} |"
        ),
        (
            f"| Train/held-out overlap | - | {report.get('split_checks', {}).get('duplicate_body_overlap', 0)} "
            f"| 0 (entity/template disjoint) "
            f"| {mark('split_disjoint')} |"
        ),
        "",
        f"Overall: {'PASS' if report['passed'] else 'FAIL'}",
        "",
        "Learning used only the train split; metrics are on the held_out split.",
        "Scripted providers satisfy local gates; live providers remain external.",
        "",
    ]
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Research intelligence status and before/after evals."
    )
    sub = parser.add_subparsers(dest="command", required=True)
    status = sub.add_parser("status", help="Show opt-in flags")
    status.add_argument("--json", action="store_true")
    evaluate = sub.add_parser("eval", help="Run before/after fixture eval")
    evaluate.add_argument("--output-dir", default=None)
    evaluate.add_argument("--duplicates", default=None)
    evaluate.add_argument("--research", default=None)
    args = parser.parse_args(argv)
    if args.command == "status":
        payload = {
            "research_ai": research_ai_enabled(),
            "learning": learning_enabled(),
        }
        print(json.dumps(payload, sort_keys=True) if args.json else payload)
        return 0
    if args.command == "eval":
        report = run_before_after_eval(
            args.output_dir,
            duplicate_path=args.duplicates,
            research_path=args.research,
        )
        print(
            json.dumps(
                {
                    "passed": report["passed"],
                    "checks": report["checks"],
                    "dataset_hash": report["dataset_hash"],
                },
                sort_keys=True,
            )
        )
        return 0 if report["passed"] else 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "DEFAULT_DUPLICATE_THRESHOLD",
    "DEFAULT_MATCH_THRESHOLD",
    "FIXTURE_DIR",
    "RESEARCH_INTELLIGENCE_SCHEMA",
    "evaluate_duplicate_dataset",
    "evaluate_research_tasks",
    "explain_conflicts",
    "load_active_model",
    "load_duplicate_dataset",
    "load_research_task_dataset",
    "main",
    "record_match_feedback",
    "render_before_after_markdown",
    "research_plan",
    "run_before_after_eval",
    "scripted_research_handler",
    "suggest_matches",
    "suggest_source_quality",
    "train_duplicate_model",
]
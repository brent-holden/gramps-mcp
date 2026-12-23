from __future__ import annotations

import json
from datetime import datetime, timezone

from mcp.server.mcpserver import Context, MCPServer

from .shared import client

QUERY_GUIDE = """# Gramps query and filter guide

## Structured queries

Use `gramps_query` with an `object_type`, an optional `where_expr`, and an
optional `select` list. Examples:

- `surname == 'Smith'`
- `gender == Person.MALE and surname == 'Smith'`
- `birth.date.sortval >= 1850`
- `len(citations) == 0`
- `any(events, type.value == EventType.BURIAL)`

Use `select` to keep responses small, for example
`["gramps_id", "primary_name.first_name", "birth.date"]`.

## Native filter rules

Use `gramps_filter` with a JSON object:

```json
{
  "function": "and",
  "rules": [
    {"name": "HasTag", "values": ["<tag handle>"]},
    {"name": "IsLessThanNthGenerationDescendantOf", "values": ["I0001", "4"]}
  ]
}
```

Call `gramps_get_custom_filters` to discover rule names and their labels.

## Handles and IDs

Handles are opaque and must come from `gramps_search` or `gramps_list`.
Gramps IDs are user-managed identifiers such as `I0001`.
"""

EVIDENCE_MODEL = {
    "fact": {
        "fields": [
            "fact_key",
            "fact_type",
            "label",
            "value",
            "related",
            "requires_citation",
            "evidence_status",
            "citation_count",
            "citations_truncated",
            "missing_citation_handles",
            "citations",
            "source_count",
            "source_handles",
            "confidence",
            "confidence_label",
        ],
        "evidence_status": ["cited", "uncited", "not_applicable"],
        "fact_keys": [
            "person",
            "name:primary",
            "name:alternate:i",
            "gender",
            "attribute:i",
            "address:i",
            "event:<handle>",
            "family:<handle>",
            "parent_family:<handle>",
            "child:<handle>",
            "lds:i",
            "association:i",
            "media:i",
            "place",
        ],
    },
    "citation": {
        "fields": [
            "citation_handle",
            "citation_gramps_id",
            "page",
            "confidence",
            "confidence_label",
            "citation_date",
            "source_handle",
            "source",
            "note_count",
            "media_count",
            "attached_to",
        ],
        "confidence_labels": {
            "0": "Very Low",
            "1": "Low",
            "2": "Normal",
            "3": "High",
            "4": "Very High",
        },
    },
    "conflict": {
        "scopes": ["person", "family"],
        "dimensions": ["date", "place"],
        "person_event_types": [
            "Birth",
            "Death",
            "Baptism",
            "Christening",
            "Burial",
            "Cremation",
        ],
        "family_event_types": ["Marriage", "Divorce", "Annulment"],
        "fields": [
            "conflict_key",
            "scope",
            "family_handle",
            "event_type",
            "dimension",
            "reason",
            "severity",
            "fact_keys",
            "distinct_values",
            "assertions",
        ],
    },
    "research_gaps": {
        "missing_birth": "high",
        "missing_death": "low",
        "missing_parents": "medium",
        "missing_birth_date": "medium",
        "missing_death_date": "medium",
        "missing_birth_place": "low",
        "missing_death_place": "low",
        "uncited_fact": "medium",
        "single_source_fact": "info",
        "low_confidence_fact": "info",
        "citation_without_source": "medium",
        "conflicting_fact": "high",
        "no_research_log": "info",
    },
    "proof_summary": {
        "fields": [
            "person",
            "living_estimate",
            "facts",
            "citations",
            "sources",
            "conflicts",
            "research_gaps",
            "research_log",
            "totals",
            "truncated",
            "gaps_truncated",
        ],
        "note": "Structured data only; no generated prose.",
    },
}

RESEARCH_LOG_SCHEMA = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "Gramps MCP research log entry",
    "type": "object",
    "required": ["schema", "entry_id", "created_at", "objective", "result"],
    "properties": {
        "schema": {"const": "gramps-mcp.research-log/v1"},
        "entry_id": {"type": "string"},
        "created_at": {"type": "string", "format": "date-time"},
        "objective": {"type": "string"},
        "result": {
            "type": "string",
            "enum": ["found", "not_found", "inconclusive", "partial"],
        },
        "findings": {"type": ["string", "null"]},
        "conclusion": {"type": ["string", "null"]},
        "next_steps": {"type": "array", "items": {"type": "string"}},
        "researcher": {"type": ["string", "null"]},
        "search": {
            "type": "object",
            "properties": {
                "date": {"type": ["string", "null"]},
                "location": {"type": ["string", "null"]},
                "query": {"type": ["string", "null"]},
            },
        },
        "repository": {
            "type": "object",
            "properties": {
                "handle": {"type": ["string", "null"]},
                "name": {"type": ["string", "null"]},
            },
        },
        "source": {
            "type": "object",
            "properties": {
                "handle": {"type": ["string", "null"]},
                "title": {"type": ["string", "null"]},
            },
        },
        "citation": {
            "type": "object",
            "properties": {
                "handle": {"type": ["string", "null"]},
                "page": {"type": ["string", "null"]},
                "confidence": {"type": ["integer", "null"]},
            },
        },
        "tags": {"type": "array", "items": {"type": "string"}},
    },
}


OBJECT_GUIDE = {
    "person": {
        "friendly_fields": ["given_name", "surname", "gender"],
        "native_fields": [
            "primary_name",
            "gender",
            "event_ref_list",
            "family_list",
            "parent_family_list",
            "note_list",
            "citation_list",
            "media_list",
        ],
    },
    "family": {
        "friendly_fields": ["father_handle", "mother_handle", "child_handles"],
        "native_fields": [
            "father_handle",
            "mother_handle",
            "child_ref_list",
            "event_ref_list",
            "note_list",
            "media_list",
        ],
    },
    "event": {
        "friendly_fields": ["type", "date", "place_handle", "description"],
        "native_fields": [
            "type",
            "date",
            "place",
            "description",
            "citation_list",
            "note_list",
        ],
    },
    "place": {
        "friendly_fields": ["name", "place_type", "latitude", "longitude"],
        "native_fields": ["name", "place_type", "lat", "long", "placeref_list"],
    },
    "source": {
        "friendly_fields": ["title", "author", "pubinfo"],
        "native_fields": ["title", "author", "pubinfo", "reporef_list"],
    },
    "citation": {
        "friendly_fields": ["source_handle", "page", "confidence"],
        "native_fields": ["source_handle", "page", "confidence", "date"],
    },
    "note": {
        "friendly_fields": ["text", "type"],
        "native_fields": ["text", "type", "format"],
    },
    "media": {
        "friendly_fields": ["description", "path", "mime"],
        "native_fields": ["desc", "path", "mime", "checksum"],
    },
    "repository": {
        "friendly_fields": ["name", "type"],
        "native_fields": ["name", "type", "urls"],
    },
    "tag": {
        "friendly_fields": ["name", "color"],
        "native_fields": ["name", "color", "priority"],
    },
}


def register_resources(mcp: MCPServer) -> None:
    @mcp.resource(
        "gramps://query-language",
        name="Gramps query language guide",
        description="Structured query and native filter examples.",
        mime_type="text/markdown",
    )
    def query_language() -> str:
        return QUERY_GUIDE

    @mcp.resource(
        "gramps://object-schemas",
        name="Gramps object field guide",
        description="Friendly and native fields accepted by write tools.",
        mime_type="application/json",
    )
    def object_schemas() -> str:
        return json.dumps(OBJECT_GUIDE, indent=2)

    @mcp.resource(
        "gramps://evidence-model",
        name="Gramps evidence model",
        description=(
            "Fact, citation, conflict, and proof-summary structures returned "
            "by the evidence tools."
        ),
        mime_type="application/json",
    )
    def evidence_model() -> str:
        return json.dumps(EVIDENCE_MODEL, indent=2)

    @mcp.resource(
        "gramps://research-log-schema",
        name="Gramps research log schema",
        description="JSON schema for research-log note payloads.",
        mime_type="application/json",
    )
    def research_log_schema() -> str:
        return json.dumps(RESEARCH_LOG_SCHEMA, indent=2)

    @mcp.resource(
        "gramps://tree-summary/{tree_id}",
        name="Tree summary",
        description="Current details for a tree, or '-' for the active tree.",
        mime_type="application/json",
    )
    async def tree_summary(tree_id: str, ctx: Context) -> str:
        payload = await client(ctx).get_json(f"/api/trees/{tree_id}")
        return json.dumps(payload, indent=2)

    @mcp.resource(
        "gramps://custom-filters/{namespace}",
        name="Custom filters",
        description="Custom filters and rules for a namespace.",
        mime_type="application/json",
    )
    async def custom_filters(namespace: str, ctx: Context) -> str:
        payload = await client(ctx).get_json(f"/api/filters/{namespace}")
        return json.dumps(payload, indent=2)

    @mcp.resource(
        "gramps://review-queue/{status}",
        name="Review queue",
        description=(
            "Change proposals by status: active, all, pending, approved, "
            "applying, applied, rejected, failed, or conflict."
        ),
        mime_type="application/json",
    )
    async def review_queue(status: str, ctx: Context) -> str:
        from .review import _store, _summary

        proposals, skipped = _store(ctx).list_all()
        counts: dict[str, int] = {}
        for proposal in proposals:
            counts[proposal.status] = counts.get(proposal.status, 0) + 1
        if status == "active":
            selected = [
                proposal
                for proposal in proposals
                if proposal.status
                in {"pending", "approved", "applying", "conflict", "failed"}
            ]
        elif status == "all":
            selected = proposals
        else:
            selected = [
                proposal for proposal in proposals if proposal.status == status
            ]
        selected.sort(key=lambda item: item.updated_at, reverse=True)
        return json.dumps(
            {
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "status": status,
                "counts": counts,
                "total": len(selected),
                "items": [_summary(proposal) for proposal in selected],
                "skipped_files": skipped,
            },
            indent=2,
        )

    @mcp.resource(
        "gramps://recent-changes/{after_id}",
        name="Recent changes",
        description=(
            "Recent Gramps transactions. Use after_id=0 for the latest page, "
            "then poll with the returned next_after_id."
        ),
        mime_type="application/json",
    )
    async def recent_changes(after_id: str, ctx: Context) -> str:
        from .review import gramps_get_change_feed

        cursor = int(after_id) if after_id.isdigit() and int(after_id) > 0 else None
        payload = await gramps_get_change_feed(ctx, after_id=cursor)
        return json.dumps(payload, indent=2)

    @mcp.prompt(
        name="gramps_research_person",
        title="Research a person",
        description="Gather a person's facts, family, sources, and research gaps.",
    )
    def research_person(handle: str) -> str:
        return (
            "Research this Gramps person thoroughly. "
            f"Start with gramps_get_person_evidence for handle {handle}, then "
            "use gramps_find_evidence_conflicts and gramps_get_proof_summary "
            "to inspect citations, sources, conflicts, and research gaps. "
            "Use gramps_get_research_log to see prior searches. Summarize "
            "what is well supported, what is missing, and suggest next "
            "research steps. Do not modify the tree."
        )

    @mcp.prompt(
        name="gramps_proof_summary",
        title="Summarize proof for a person",
        description="Collect evidence, conflicts, and research gaps for a person.",
    )
    def proof_summary(handle: str) -> str:
        return (
            f"Call gramps_get_proof_summary for handle {handle}. Review the "
            "facts, citations, sources, conflicts, and research_gaps. Explain "
            "which conclusions are well supported and which need more "
            "research. Do not modify the tree."
        )

    @mcp.prompt(
        name="gramps_document_source",
        title="Document a source",
        description="Create a source and citation, then attach them to records.",
    )
    def document_source(title: str, person_handle: str = "") -> str:
        target = f" Attach it to person {person_handle}." if person_handle else ""
        return (
            f"Create a source titled {title!r} with gramps_create_source, then "
            "create a citation with gramps_create_citation and link it to the "
            f"relevant records.{target} Ask before creating anything if the "
            "source details are incomplete."
        )

    @mcp.prompt(
        name="gramps_resolve_duplicates",
        title="Review duplicate candidates",
        description="Find and review possible duplicate people without merging.",
    )
    def resolve_duplicates(surname: str = "") -> str:
        scope = f" with surname {surname!r}" if surname else ""
        return (
            f"Find possible duplicate people{scope} using "
            "gramps_find_duplicate_people. Compare names, dates, places, and "
            "families. Present evidence for each candidate pair. Do not merge "
            "anything until I explicitly approve a specific pair."
        )

    @mcp.prompt(
        name="gramps_audit_tree_quality",
        title="Audit tree data quality",
        description="Run verification and summarize errors and warnings.",
    )
    def audit_tree_quality() -> str:
        return (
            "Run gramps_get_data_quality_report, group findings by severity "
            "and rule, and highlight the most important problems. Then use "
            "gramps_find_uncited_records and gramps_find_broken_media to "
            "identify missing evidence and media problems. Do not modify the tree."
        )
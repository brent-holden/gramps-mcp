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
            f"Start with gramps_get for handle {handle}, then inspect their "
            "timeline, relationships, notes, media, and citations. Summarize "
            "what is well supported, what is missing, and suggest next research "
            "steps. Do not modify the tree."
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
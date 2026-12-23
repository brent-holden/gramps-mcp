from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from mcp.server.mcpserver import Context, MCPServer

from .research_assistant import (
    RESEARCH_ASSISTANT_TOOL_NAMES,
    RESEARCH_SCHEMAS,
)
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
            "citation_handles",
            "direct_citation_handles",
            "inherited_citation_handles",
            "citation_count",
            "direct_citation_count",
            "inherited_citation_count",
            "citations_truncated",
            "inherited_citations_truncated",
            "missing_citation_handles",
            "direct_missing_citation_handles",
            "inherited_missing_citation_handles",
            "citations",
            "direct_citations",
            "inherited_citations",
            "source_count",
            "source_handles",
            "inherited_source_handles",
            "confidence",
            "confidence_label",
            "inherited_confidence",
            "place_status",
            "place_complete",
        ],
        "evidence_status": [
            "cited",
            "uncited",
            "unknown",
            "not_applicable",
        ],
        "place_status": ["none", "fetched", "truncated", "missing"],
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
            "child:<family>:<child>",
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
            "source_status",
            "note_count",
            "media_count",
            "attached_to",
            "attached_to_direct",
            "attached_to_inherited",
            "inherited",
        ],
        "source_status": ["fetched", "missing", "truncated"],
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
        "severity": ["conflict", "possible"],
        "certainty": ["different", "unknown"],
        "fields": [
            "conflict_key",
            "scope",
            "family_handle",
            "event_type",
            "dimension",
            "reason",
            "severity",
            "certainty",
            "fact_keys",
            "distinct_values",
            "conflicting_pairs",
            "ambiguous_pairs",
            "assertions",
        ],
        "pair_fields": ["fact_keys", "values"],
    },
    "research_gaps": {
        "missing_birth": "high",
        "missing_death": "low",
        "missing_parents": "medium",
        "missing_birth_date": "medium",
        "missing_death_date": "medium",
        "missing_birth_place": "low",
        "missing_death_place": "low",
        "incomplete_event_data": "info",
        "uncited_fact": "medium",
        "single_source_fact": "info",
        "low_confidence_fact": "info",
        "citation_without_source": "medium",
        "conflicting_fact": {
            "different": "high",
            "unknown": "medium",
        },
        "no_research_log": "info",
    },
    "gap_certainty": ["unknown"],
    "research_log": {
        "fields": [
            "count",
            "entries",
            "next_steps",
            "malformed",
            "truncated",
        ],
    },
    "proof_summary": {
        "fields": [
            "person",
            "living_estimate",
            "facts",
            "citations",
            "sources",
            "notes",
            "media",
            "missing_handles",
            "conflicts",
            "research_gaps",
            "research_log",
            "totals",
            "truncated",
            "gaps_truncated",
        ],
        "note": "Structured data only; no generated prose.",
    },
    "notes": [
        "evidence_status is unknown when citation retrieval was truncated.",
        (
            "Per-fact citation copies include an inherited boolean; "
            "top-level citations use attached_to_direct and "
            "attached_to_inherited."
        ),
        (
            "Missing-event gaps are suppressed when event retrieval is "
            "incomplete."
        ),
        (
            "Missing-place gaps/conflicts are suppressed when a place "
            "handle exists but its details were not fetched."
        ),
        (
            "conflicting_fact is high for confirmed conflicts and medium "
            "for possible place conflicts."
        ),
        (
            "no_research_log has certainty=unknown when the research log "
            "was truncated or contained malformed entries."
        ),
    ],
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


def _tool_resource_enabled(tool_name: str, toolsets: frozenset[str]) -> bool:
    from .toolsets import tool_enabled

    return tool_enabled(
        tool_name,
        toolsets=toolsets,
        writes_enabled=False,
        admin_enabled=False,
        extra_write_names=frozenset(),
    )


def _review_resource_enabled(tool_name: str, toolsets: frozenset[str]) -> bool:
    return _tool_resource_enabled(tool_name, toolsets)


RESEARCH_ASSISTANT_GUIDE = """# Natural-language research assistant

The research-assistant tools compose existing evidence, privacy, semantic,
quality, and research-log data. They are read-only and deterministic: the
server has no LLM, so narratives are template renderings of structured claims,
not generated prose. Every factual sentence must trace to a `fact_key` and
citation/source handles; missing, private, conflicting, ambiguous, or
truncated data is reported rather than filled in.

## Tools

- `gramps_get_person_briefing` — one person's cited facts, family, conflicts,
  research gaps, research log, and a narrative briefing.
- `gramps_get_family_group_sheet` — parents, children, vital claims, and
  family events for one family. Pass `family_handle`, or pass `person_handle`
  when the person has exactly one family.
- `gramps_get_source_backed_biography` — chronological, source-backed life
  events with sections for early life, life events, marriage/family, later
  life, and conflicting evidence.
- `gramps_suggest_research_questions` — deterministic questions derived from
  privacy-filtered gaps, conflicts, and existing research-log next steps.
- `gramps_recommend_next_records` — suggested record types to search, with
  rationale and known-fact context. Recommendations are search suggestions,
  never claims that a record exists.
- `gramps_research_query` — a deterministic natural-language router across
  enabled read-only tools. It is not an NLU model.

## Claims, citations, and narratives

Responses share an envelope with `schema`, `generated_at`, `privacy`,
`warnings`, `truncated`, and `missing_handles`. A `Claim` carries `claim_id`,
`kind`, `text`, `subject`, `fact_keys`, related handles, citation/source
handles, `evidence_status`, confidence, and `certainty`. A `Narrative` renders
only claims allowed by the citation and privacy filters.

- `citation_style="footnotes"` numbers references like `[1]`.
- `citation_style="handles"` uses markers like `[cite:c1]`.
- `claims_used` lists the claim IDs in the narrative; `claims_omitted` explains
  why other claims were left out (for example `uncited`).
- Uncited claims remain in `claims` but are omitted from narratives by default.
  Set `include_uncited=true` to render them with an `[uncited]` marker.
- Conflicting facts are presented together in a `Conflicting evidence`
  section; the server never picks a winning value.

## Privacy defaults and overrides

The default `PrivacyPolicy()` is `include_private=false` and
`living="exclude_all"`. Private or living-excluded anchors return
`privacy.anchor_excluded=true` with empty claims and no narrative. Related
living people are omitted or shown with a policy-appropriate name such as
`[Living]`. Unknown living status fails closed. Private citations/sources make
the affected fact `evidence_status="unknown"`, not `uncited`, and private
events do not create false research gaps.

Override per call with a policy object, for example:

```json
{"include_private": true, "living": "include_all", "years_after_death": 0}
```

Free-text notes and research-log findings are never interpolated into
narratives, and they are not semantically redacted.

## Toolsets and routing limits

The six tools are in the `research` toolset (also included in `all`), not
`core`. `gramps_research_query` checks `tool_enabled` before every route,
reports unavailable tools in `routing.tools_skipped`, and never invokes write,
admin, review-apply, or semantic-index tools. Explicit handles win; otherwise
the router resolves Gramps-ID-like tokens, then a conservative person query.
Multiple matches return `needs_disambiguation=true` with candidates instead of
a guess. Search/semantic routes return normalized hits with `answer=null`;
they do not turn snippets into factual narratives. If semantic search is
unavailable in `auto` mode, the router falls back to full-text search with a
warning; forced `mode="semantic"` returns a clear error.

## Honest limitations

- Prose is template-based and deliberately plain.
- Person resolution is conservative and may ask for disambiguation.
- The server has no external record access.
- Recommendations are suggestions, not evidence or holdings claims.
- `known_repositories` only lists repositories already referenced by the
  person's sources.

Use `gramps://research-schemas` for the JSON response schemas.
"""

RESEARCH_PROMPT_RULES = (
    "Use only claims and facts returned by the tools. Do not add dates, "
    "places, relationships, sources, or record existence. Cite citation or "
    "source handles, or narrative markers, for every factual statement. "
    "Stop and report privacy exclusions. If a response has "
    "needs_disambiguation=true, ask the user to choose a candidate instead "
    "of guessing. Treat record recommendations as suggestions, not evidence. "
    "Do not modify the tree."
)

NATURAL_LANGUAGE_PROMPT_RULES = (
    " If the router returns only search or semantic hits, present their "
    "handles and titles and ask which one to investigate; do not compose "
    "facts from snippets."
)


def register_resources(
    mcp: MCPServer,
    *,
    toolsets: frozenset[str] = frozenset({"all"}),
    state: dict[str, Any] | None = None,
) -> None:
    """Register static guides, prompts, and toolset-gated review resources.

    The review-queue and recent-changes resources expose the same data as
    ``gramps_list_proposals`` and ``gramps_get_change_feed``, so they are
    registered only when those tools are enabled by the selected toolsets.
    """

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

    if any(
        _tool_resource_enabled(name, toolsets)
        for name in RESEARCH_ASSISTANT_TOOL_NAMES
    ):

        @mcp.resource(
            "gramps://research-assistant-guide",
            name="Gramps research assistant guide",
            description=(
                "Usage, claim/citation model, privacy defaults, and routing "
                "limits for the natural-language research assistant."
            ),
            mime_type="text/markdown",
        )
        def research_assistant_guide() -> str:
            return RESEARCH_ASSISTANT_GUIDE

        @mcp.resource(
            "gramps://research-schemas",
            name="Gramps research assistant schemas",
            description=(
                "JSON response schemas for the six research-assistant tools."
            ),
            mime_type="application/json",
        )
        def research_schemas() -> str:
            return json.dumps(RESEARCH_SCHEMAS, indent=2)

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

    if _review_resource_enabled("gramps_list_proposals", toolsets):
        _register_review_queue(mcp)
    if _review_resource_enabled("gramps_list_diff_sessions", toolsets):
        _register_diff_sessions(mcp)
    if _review_resource_enabled("gramps_get_change_feed", toolsets):
        _register_recent_changes(mcp)
    if _tool_resource_enabled("gramps_list_change_subscriptions", toolsets):
        _register_change_resources(mcp, state=state)
    _register_prompts(mcp, toolsets)


def _register_review_queue(mcp: MCPServer) -> None:
    @mcp.resource(
        "gramps://review-queue/{status}",
        name="Review queue",
        description=(
            "Change proposals by status: active, all, pending, approved, "
            "applying, applied, rejected, failed, conflict, or "
            "needs_reconciliation."
        ),
        mime_type="application/json",
    )
    async def review_queue(status: str, ctx: Context) -> str:
        from .review import _store, _summary
        from .review_store import sort_timestamp

        proposals, skipped = _store(ctx).list_all()
        counts: dict[str, int] = {}
        for proposal in proposals:
            counts[proposal.status] = counts.get(proposal.status, 0) + 1
        if status == "active":
            selected = [
                proposal
                for proposal in proposals
                if proposal.status
                in {
                    "pending",
                    "approved",
                    "applying",
                    "conflict",
                    "failed",
                    "needs_reconciliation",
                }
            ]
        elif status == "all":
            selected = proposals
        else:
            selected = [
                proposal for proposal in proposals if proposal.status == status
            ]
        selected.sort(key=lambda item: sort_timestamp(item.updated_at), reverse=True)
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


def _register_diff_sessions(mcp: MCPServer) -> None:
    @mcp.resource(
        "gramps://diff-sessions/{status}",
        name="Diff sessions",
        description=(
            "GEDCOM/tree comparison sessions by status: active, all, open, "
            "applying, applied, partial, failed, conflict, "
            "needs_reconciliation, undo_partial, or undone."
        ),
        mime_type="application/json",
    )
    async def diff_sessions(status: str, ctx: Context) -> str:
        from .diff_tools import _session_summary, _store

        sessions, skipped = _store(ctx).list_all()
        counts: dict[str, int] = {}
        for session in sessions:
            counts[session.status] = counts.get(session.status, 0) + 1
        active = {
            "open",
            "applying",
            "conflict",
            "needs_reconciliation",
            "partial",
            "failed",
            "undoing",
        }
        if status == "active":
            selected = [
                session for session in sessions if session.status in active
            ]
        elif status == "all":
            selected = sessions
        else:
            selected = [
                session for session in sessions if session.status == status
            ]
        selected.sort(key=lambda item: item.updated_at, reverse=True)
        return json.dumps(
            {
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "status": status,
                "counts": counts,
                "total": len(selected),
                "items": [_session_summary(session) for session in selected],
                "skipped_files": skipped,
            },
            indent=2,
        )


def _register_recent_changes(mcp: MCPServer) -> None:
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


def _register_change_resources(
    mcp: MCPServer, *, state: dict[str, Any] | None = None
) -> None:
    @mcp.resource(
        "gramps://changes",
        name="Change subscriptions",
        description=(
            "Local tree-change subscriptions, cursors, pending counts, and "
            "webhook status."
        ),
        mime_type="application/json",
    )
    def changes() -> str:
        from .monitoring import public_subscription

        store = state.get("monitor_store") if state is not None else None
        items = (
            [
                public_subscription(record, store=store)
                for record in store.list_subscriptions()
            ]
            if store is not None
            else []
        )
        return json.dumps(
            {
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "subscriptions": items,
                "count": len(items),
            },
            indent=2,
        )

    @mcp.resource(
        "gramps://changes/{subscription_id}",
        name="Change subscription events",
        description=(
            "Subscription state and up to 50 stored events after its read "
            "cursor. Reading does not advance the cursor."
        ),
        mime_type="application/json",
    )
    async def change_events(subscription_id: str, ctx: Context) -> str:
        from .monitoring import ensure_monitor_store, public_subscription

        store = await ensure_monitor_store(ctx)
        record = store.get_subscription(subscription_id)
        if record is None:
            return json.dumps(
                {
                    "error": "not_found",
                    "subscription_id": subscription_id,
                },
                indent=2,
            )
        events = store.read_events(subscription_id, limit=50)
        return json.dumps(
            {
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "subscription": public_subscription(
                    record, store=store, detail=True
                ),
                **events,
            },
            indent=2,
        )


def _register_prompts(
    mcp: MCPServer, toolsets: frozenset[str] = frozenset({"all"})
) -> None:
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
            "gramps_find_duplicate_people, or use "
            "gramps_find_duplicate_candidates for people, places, sources, "
            "media, and families. Compare names, dates, places, and families. "
            "For a specific pair, call gramps_preview_merge and "
            "gramps_plan_merge to review field-level choices, then use "
            "gramps_propose_merge(workbench=true) for the reviewed workflow. "
            "Present evidence for each candidate pair. Do not merge anything "
            "until I explicitly approve a specific pair."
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

    if _tool_resource_enabled("gramps_get_person_briefing", toolsets):

        @mcp.prompt(
            name="gramps_person_briefing",
            title="Brief a person from cited evidence",
            description=(
                "Summarize one person's facts, family, conflicts, and research "
                "gaps with citation-backed claims."
            ),
        )
        def person_briefing(handle: str) -> str:
            return (
                f"Call gramps_get_person_briefing for handle {handle}. "
                "Review the claims, citations, sources, conflicts, research "
                "gaps, and narrative. Explain what is supported, what is "
                "uncited, and what remains unknown. "
                + RESEARCH_PROMPT_RULES
            )

    if _tool_resource_enabled("gramps_get_family_group_sheet", toolsets):

        @mcp.prompt(
            name="gramps_family_group_sheet",
            title="Build a family group sheet",
            description=(
                "Summarize parents, children, vital facts, and family events "
                "for one family."
            ),
        )
        def family_group_sheet(
            family_handle: str = "", person_handle: str = ""
        ) -> str:
            if family_handle:
                target = f"family_handle={family_handle!r}"
            elif person_handle:
                target = f"person_handle={person_handle!r}"
            else:
                target = (
                    "a family_handle, or a person_handle for a person with "
                    "exactly one family"
                )
            return (
                "Call gramps_get_family_group_sheet with "
                f"{target}. If multiple families are returned, ask the user "
                "which family to use. Present the parents, children, family "
                "events, claims, and citations without inferring missing "
                "relationships. "
                + RESEARCH_PROMPT_RULES
            )

    if _tool_resource_enabled("gramps_get_source_backed_biography", toolsets):

        @mcp.prompt(
            name="gramps_source_backed_biography",
            title="Write a source-backed biography",
            description=(
                "Render a chronological biography from cited events and "
                "conflicting evidence."
            ),
        )
        def source_backed_biography(handle: str) -> str:
            return (
                "Call gramps_get_source_backed_biography for handle "
                f"{handle}. Present the narrative sections in order and keep "
                "conflicting values together rather than choosing one. "
                + RESEARCH_PROMPT_RULES
            )

    if _tool_resource_enabled("gramps_suggest_research_questions", toolsets):

        @mcp.prompt(
            name="gramps_unresolved_questions",
            title="List unresolved research questions",
            description=(
                "Turn privacy-filtered evidence gaps and conflicts into "
                "research questions."
            ),
        )
        def unresolved_questions(handle: str) -> str:
            return (
                "Call gramps_suggest_research_questions for handle "
                f"{handle}. Group the questions by priority and explain the "
                "gaps or conflicts behind them. Keep prior research-log next "
                "steps separate from new questions. "
                + RESEARCH_PROMPT_RULES
            )

    if _tool_resource_enabled("gramps_recommend_next_records", toolsets):

        @mcp.prompt(
            name="gramps_next_records",
            title="Recommend next records to search",
            description=(
                "Suggest record types from known evidence gaps without "
                "claiming records exist."
            ),
        )
        def next_records(handle: str) -> str:
            return (
                "Call gramps_recommend_next_records for handle "
                f"{handle}. Present each recommendation as a search "
                "suggestion with its rationale and known-fact context. "
                "Distinguish known repositories from holdings claims. "
                + RESEARCH_PROMPT_RULES
            )

    if _tool_resource_enabled("gramps_research_query", toolsets):

        @mcp.prompt(
            name="gramps_natural_language_research",
            title="Ask a natural-language research question",
            description=(
                "Route a question to enabled read-only tools and report "
                "claims, citations, and routing decisions."
            ),
        )
        def natural_language_research(question: str) -> str:
            return (
                "Call gramps_research_query with "
                f"query={question!r}. Review routing.matched_rules, "
                "tools_called, tools_skipped, and any disambiguation "
                "candidates before answering. "
                + RESEARCH_PROMPT_RULES
                + NATURAL_LANGUAGE_PROMPT_RULES
            )
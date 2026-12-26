"""Deterministic tool catalog, guidance, and discovery search.

The catalog is backed by a generated ``tool_manifest.json`` so discovery can
describe tools that are not registered in the active profile. No function in
this module calls the Gramps API.
"""

from __future__ import annotations

from inspect import cleandoc

import difflib
import hashlib
import json
import re
from dataclasses import dataclass, field
from importlib import resources
from typing import Any, Iterable, Mapping

from .toolsets import (
    ADMIN_TOOL_NAMES,
    AUDIT_TOOL_NAMES,
    KNOWN_TOOLSETS,
    LOCAL_WRITE_TOOL_NAMES,
    categories_for,
    category_for,
    is_write_tool,
    tool_enabled,
)

SCHEMA_VERSION = 1
MANIFEST_NAME = "tool_manifest.json"
HASH_PREFIX = "sha256:"


def canonical_json(payload: Any) -> str:
    """Return the stable JSON encoding used for content hashes."""

    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )


def content_hash(payload: Any) -> str:
    """Return a prefixed SHA-256 digest of a JSON-serializable payload."""

    digest = hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()
    return f"{HASH_PREFIX}{digest}"


def schema_content_hash(schema: dict[str, Any]) -> str:
    """Hash one tool input schema."""

    return content_hash(schema)


def description_content_hash(description: str) -> str:
    """Hash one tool description."""

    return content_hash(description or "")


def tool_content_hashes(
    input_schema: dict[str, Any], description: str
) -> dict[str, str]:
    """Return the schema/description hashes stored in the manifest."""

    return {
        "schema_hash": schema_content_hash(input_schema),
        "description_hash": description_content_hash(description),
    }


TOOLSET_DEFINITIONS: dict[str, str] = {
    "all": "Every tool category (legacy full surface).",
    "essential": (
        "The 22-tool read-only starter surface. Additive with any other "
        "selected category."
    ),
    "core": "Search, retrieval, query, metadata, and core read tools.",
    "research": (
        "Evidence, privacy, quality, semantic, and natural-language research "
        "tools."
    ),
    "media": "Media files, thumbnails, OCR, and media-archive tools.",
    "writes": "Tools that create, update, delete, import, or restore data.",
    "review": "Local change proposals and GEDCOM/tree diff sessions.",
    "monitor": "Tree-change polling, subscriptions, and webhook deliveries.",
    "admin": "Backups, imports, restores, and tree administration.",
}

CATEGORY_ORDER = (
    "essential",
    "discovery",
    "core",
    "research",
    "media",
    "review",
    "monitor",
    "writes",
    "admin",
)


@dataclass(frozen=True, slots=True)
class ToolExample:
    """A titled, JSON-serializable example argument object."""

    title: str
    arguments: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {"title": self.title, "arguments": self.arguments}


@dataclass(frozen=True, slots=True)
class ToolGuidance:
    """Curated usage guidance for one tool."""

    use_when: str = ""
    tags: tuple[str, ...] = ()
    examples: tuple[ToolExample, ...] = ()
    related: tuple[str, ...] = ()
    avoid_when: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "use_when": self.use_when,
            "tags": list(self.tags),
            "examples": [example.to_dict() for example in self.examples],
            "related": list(self.related),
            "avoid_when": self.avoid_when,
        }


@dataclass(frozen=True, slots=True)
class CatalogTool:
    """One tool in the runtime catalog."""

    name: str
    title: str
    description: str
    categories: tuple[str, ...]
    primary_category: str
    safety: str
    input_schema: dict[str, Any]
    guidance: ToolGuidance
    example: ToolExample
    enabled: bool
    profiles: tuple[str, ...] = ()
    schema_hash: str = ""
    description_hash: str = ""

    def to_dict(self, *, include_schema: bool = True) -> dict[str, Any]:
        payload = {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "primary_category": self.primary_category,
            "categories": list(self.categories),
            "safety": self.safety,
            "guidance": self.guidance.to_dict(),
            "example": self.example.to_dict(),
            "enabled": self.enabled,
            "profiles": list(self.profiles),
            "schema_hash": self.schema_hash,
            "description_hash": self.description_hash,
        }
        if include_schema:
            payload["input_schema"] = self.input_schema
        return payload


@dataclass(slots=True)
class ToolCatalog:
    """The full catalog plus the active enablement state."""

    tools: dict[str, CatalogTool] = field(default_factory=dict)
    available: bool = False
    error: str | None = None
    schema_version: int | None = None
    server_version: str | None = None
    toolsets: dict[str, str] = field(default_factory=dict)
    profiles: dict[str, Any] = field(default_factory=dict)
    stale: bool | None = None
    stale_detail: dict[str, Any] | None = None

    def get(self, name: str) -> CatalogTool | None:
        return self.tools.get(name)

    @property
    def names(self) -> set[str]:
        return set(self.tools)

    def enabled_tools(self) -> list[CatalogTool]:
        return [tool for tool in self.tools.values() if tool.enabled]


@dataclass(frozen=True, slots=True)
class Recipe:
    """A deterministic multi-tool workflow suggestion."""

    name: str
    title: str
    keywords: tuple[str, ...]
    steps: tuple[str, ...]
    description: str

    def to_dict(self, enabled_names: set[str]) -> dict[str, Any]:
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "steps": [
                {"name": step, "enabled": step in enabled_names}
                for step in self.steps
            ],
        }


def _ex(title: str, **arguments: Any) -> ToolExample:
    return ToolExample(title=title, arguments=arguments)


TOOL_GUIDANCE: dict[str, ToolGuidance] = {
    # -- essential ---------------------------------------------------------
    "gramps_search": ToolGuidance(
        use_when="you need to find people, places, sources, or other records by name or text",
        tags=("search", "find", "lookup", "full-text"),
        examples=(_ex("Search for a person", query="Ada Lovelace", types=["person"], pagesize=5),),
        related=("gramps_list", "gramps_get", "gramps_semantic_search"),
    ),
    "gramps_list": ToolGuidance(
        use_when="you want a paginated list of one object type or a Gramps ID lookup",
        tags=("list", "browse", "paginate", "objects"),
        examples=(_ex("List people", object_type="person", pagesize=10),),
        related=("gramps_search", "gramps_get", "gramps_get_many"),
    ),
    "gramps_get": ToolGuidance(
        use_when="you already have an opaque handle from search or list and need the full record",
        tags=("get", "fetch", "record", "handle"),
        examples=(_ex("Fetch a person", object_type="person", handle="HANDLE"),),
        related=("gramps_search", "gramps_get_many", "gramps_get_person_evidence"),
    ),
    "gramps_get_many": ToolGuidance(
        use_when="you need several records of one type and want one bounded batch call",
        tags=("batch", "bulk", "fetch", "handles"),
        examples=(
            _ex(
                "Fetch two people",
                object_type="person",
                handles=["HANDLE1", "HANDLE2"],
            ),
        ),
        related=("gramps_get", "gramps_list"),
    ),
    "gramps_query": ToolGuidance(
        use_when="you need structured filters, selected fields, or cursor pagination",
        tags=("query", "filter", "where", "structured"),
        examples=(
            _ex(
                "Query people by surname",
                object_type="person",
                where_expr="surname == 'Lovelace'",
                limit=10,
            ),
        ),
        related=("gramps_filter", "gramps_query_people", "gramps_list"),
    ),
    "gramps_get_types": ToolGuidance(
        use_when="you need valid event, place, attribute, or other type vocabulary values",
        tags=("types", "vocabulary", "event types", "place types"),
        examples=(
            _ex(
                "List event types",
                scope="default",
                datatype="event_types",
            ),
        ),
        related=("gramps_get_metadata", "gramps_query"),
    ),
    "gramps_get_tree_stats": ToolGuidance(
        use_when="you need object counts and Gramps/API version information",
        tags=("statistics", "counts", "version", "tree"),
        examples=(_ex("Get tree statistics"),),
        related=("gramps_get_capabilities", "gramps_get_metadata"),
    ),
    "gramps_get_capabilities": ToolGuidance(
        use_when="you need the active profile, toolsets, gates, and enabled tool counts",
        tags=("capabilities", "profile", "toolsets", "gates", "discovery"),
        examples=(_ex("Inspect server capabilities"),),
        related=("gramps_find_tools", "gramps_describe_tool"),
    ),
    "gramps_get_relationship": ToolGuidance(
        use_when="you need the relationship label between two people",
        tags=("relationship", "kinship", "cousin", "ancestor"),
        examples=(
            _ex(
                "Relate two people",
                handle1="HANDLE1",
                handle2="HANDLE2",
                depth=10,
            ),
        ),
        related=("gramps_get_relationship_paths", "gramps_get_common_ancestors"),
    ),
    "gramps_get_person_timeline": ToolGuidance(
        use_when="you need a person's life events, optionally with relatives' events",
        tags=("timeline", "events", "chronology", "life"),
        examples=(
            _ex(
                "Person timeline with parents",
                handle="HANDLE",
                ancestors=2,
                offspring=1,
            ),
        ),
        related=("gramps_get_family_timeline", "gramps_get_person_evidence"),
    ),
    "gramps_get_ancestors": ToolGuidance(
        use_when="you need a structured ancestor list for a Gramps ID",
        tags=("ancestors", "pedigree", "generations", "family tree"),
        examples=(
            _ex("Four generations of ancestors", gramps_id="I0001", generations=4),
        ),
        related=("gramps_get_descendants", "gramps_get_common_ancestors"),
    ),
    "gramps_get_descendants": ToolGuidance(
        use_when="you need a structured descendant list for a Gramps ID",
        tags=("descendants", "children", "generations", "family tree"),
        examples=(
            _ex("Three generations of descendants", gramps_id="I0001", generations=3),
        ),
        related=("gramps_get_ancestors", "gramps_get_common_ancestors"),
    ),
    "gramps_get_common_ancestors": ToolGuidance(
        use_when="you need people who share at least one ancestor with a person",
        tags=("common ancestors", "shared", "collateral", "relatives"),
        examples=(_ex("Find shared ancestors", gramps_id="I0001"),),
        related=("gramps_get_ancestors", "gramps_get_relationship"),
    ),
    "gramps_get_recent_changes": ToolGuidance(
        use_when="you need recent transaction history or a change cursor",
        tags=("changes", "history", "transactions", "recent", "monitor"),
        examples=(_ex("Latest changes", pagesize=10),),
        related=("gramps_get_object_history", "gramps_poll_changes"),
    ),
    "gramps_get_person_evidence": ToolGuidance(
        use_when="you need a person's facts with citation/source handles and evidence status",
        tags=("evidence", "citations", "sources", "facts", "proof"),
        examples=(_ex("Inspect a person's evidence", handle="HANDLE"),),
        related=("gramps_get_proof_summary", "gramps_get_person_briefing"),
    ),
    "gramps_get_proof_summary": ToolGuidance(
        use_when="you need a structured proof summary with conflicts and research gaps",
        tags=("proof", "evidence", "conflicts", "gaps", "citations"),
        examples=(_ex("Summarize proof", handle="HANDLE"),),
        related=("gramps_get_person_evidence", "gramps_find_evidence_conflicts"),
    ),
    "gramps_get_person_briefing": ToolGuidance(
        use_when="you want one deterministic, citation-backed briefing for a person",
        tags=("briefing", "narrative", "evidence", "citations", "research"),
        examples=(
            _ex(
                "Brief a person",
                handle="HANDLE",
                citation_style="footnotes",
            ),
        ),
        related=("gramps_get_person_evidence", "gramps_get_proof_summary"),
    ),
    "gramps_get_family_group_sheet": ToolGuidance(
        use_when="you need parents, children, vital claims, and family events together",
        tags=("family", "group sheet", "children", "parents", "vital"),
        examples=(_ex("Family group sheet", person_handle="HANDLE"),),
        related=("gramps_get_person_briefing", "gramps_get_family_timeline"),
    ),
    "gramps_get_source_backed_biography": ToolGuidance(
        use_when="you want a chronological biography built only from cited events",
        tags=("biography", "narrative", "chronology", "citations", "sources"),
        examples=(_ex("Source-backed biography", handle="HANDLE"),),
        related=("gramps_get_person_briefing", "gramps_get_person_evidence"),
    ),
    "gramps_suggest_research_questions": ToolGuidance(
        use_when="you need deterministic next questions from gaps and conflicts",
        tags=("research questions", "gaps", "next steps", "suggestions"),
        examples=(_ex("Suggest research questions", handle="HANDLE"),),
        related=("gramps_recommend_next_records", "gramps_get_proof_summary"),
    ),
    "gramps_recommend_next_records": ToolGuidance(
        use_when="you want record-type suggestions to search next, not claims that records exist",
        tags=("records", "recommendations", "research", "next steps"),
        examples=(_ex("Recommend next records", handle="HANDLE"),),
        related=("gramps_suggest_research_questions", "gramps_get_person_evidence"),
    ),
    "gramps_research_query": ToolGuidance(
        use_when="you have a natural-language research question and want deterministic routing",
        tags=("natural language", "router", "research", "question", "discovery"),
        examples=(
            _ex(
                "Ask a research question",
                query="Who were Ada Lovelace's parents?",
            ),
        ),
        related=("gramps_find_tools", "gramps_get_person_briefing"),
    ),
    "gramps_suggest_matches": ToolGuidance(
        use_when="you want duplicate match suggestions with feature evidence; AI is optional and never merges",
        tags=("duplicates", "matching", "suggestions", "evidence", "learning"),
        examples=(
            _ex("Suggest duplicate matches", object_type="person", limit=10),
            _ex(
                "Compare two people",
                object_type="person",
                left_handle="HANDLE1",
                right_handle="HANDLE2",
            ),
        ),
        related=("gramps_find_duplicate_people", "gramps_preview_merge"),
    ),
    "gramps_research_plan": ToolGuidance(
        use_when="you want a citation-grounded research plan for one person",
        tags=("research", "plan", "citations", "evidence", "ai"),
        examples=(
            _ex(
                "Plan research for a person",
                handle="HANDLE",
                question="Which records support the birth date?",
            ),
        ),
        related=("gramps_get_person_briefing", "gramps_suggest_research_questions"),
    ),
    "gramps_suggest_source_quality": ToolGuidance(
        use_when="you want source-quality improvements grounded in an existing source",
        tags=("source", "quality", "citations", "repository", "ai"),
        examples=(_ex("Review source quality", source_handle="HANDLE"),),
        related=("gramps_get_source_backed_biography", "gramps_find_uncited_records"),
    ),
    "gramps_explain_conflicts": ToolGuidance(
        use_when="you want conflicting evidence explained without choosing a winner",
        tags=("conflicts", "evidence", "citations", "proof", "ai"),
        examples=(_ex("Explain conflicts", handle="HANDLE"),),
        related=("gramps_find_evidence_conflicts", "gramps_get_proof_summary"),
    ),
    "gramps_record_match_feedback": ToolGuidance(
        use_when="you want to record an explicit accept/reject decision for private local learning",
        tags=("feedback", "learning", "duplicates", "review", "local"),
        examples=(
            _ex(
                "Reject a false duplicate",
                left_handle="HANDLE1",
                right_handle="HANDLE2",
                decision="reject",
            ),
        ),
        related=("gramps_suggest_matches", "gramps_find_duplicate_people"),
    ),
    # -- discovery ---------------------------------------------------------
    "gramps_find_tools": ToolGuidance(
        use_when="you do not know which tool fits a goal, including tools disabled in this profile",
        tags=("discovery", "find tool", "help", "enable", "catalog"),
        examples=(
            _ex("Find duplicate tools", query="duplicate people", limit=5),
            _ex("Find export tools", query="export GEDCOM"),
        ),
        related=("gramps_describe_tool", "gramps_get_capabilities"),
    ),
    "gramps_describe_tool": ToolGuidance(
        use_when="you need one tool's parameters, example, safety, and enablement instructions",
        tags=("discovery", "describe", "parameters", "schema", "help"),
        examples=(_ex("Describe a tool", name="gramps_export_tree"),),
        related=("gramps_find_tools", "gramps_get_capabilities"),
    ),
    # -- high-value and high-risk write/admin tools ------------------------
    "gramps_create_person": ToolGuidance(
        use_when="you need to add a person after checking for duplicates",
        tags=("create", "person", "add", "new", "write"),
        examples=(
            _ex(
                "Create a person",
                data={"given_name": "Ada", "surname": "Lovelace", "gender": "female"},
            ),
        ),
        related=("gramps_update_person", "gramps_find_duplicate_people"),
        avoid_when="you have not searched for an existing record first",
    ),
    "gramps_update_person": ToolGuidance(
        use_when="you need to change fields on an existing person by handle",
        tags=("update", "person", "edit", "write"),
        examples=(
            _ex(
                "Update a surname",
                handle="HANDLE",
                data={"surname": "Byron"},
                merge=True,
            ),
        ),
        related=("gramps_get", "gramps_create_person"),
    ),
    "gramps_create_source": ToolGuidance(
        use_when="you need to add a source before creating citations to it",
        tags=("create", "source", "citation", "evidence", "write"),
        examples=(
            _ex(
                "Create a source",
                data={
                    "title": "Parish register",
                    "author": "Parish clerk",
                    "pubinfo": "Cork, 1820",
                },
            ),
        ),
        related=("gramps_create_citation", "gramps_create_source_and_citation"),
    ),
    "gramps_update_source": ToolGuidance(
        use_when="you need to correct source metadata",
        tags=("update", "source", "edit", "write"),
        examples=(
            _ex("Update a source", handle="HANDLE", data={"title": "Parish register"}),
        ),
        related=("gramps_get", "gramps_create_source"),
    ),
    "gramps_create_citation": ToolGuidance(
        use_when="you need to attach a source to a record with page and confidence",
        tags=("create", "citation", "source", "evidence", "write"),
        examples=(
            _ex(
                "Create a citation",
                data={"source_handle": "HANDLE", "page": "12", "confidence": 2},
            ),
        ),
        related=("gramps_create_source", "gramps_get_person_evidence"),
    ),
    "gramps_update_citation": ToolGuidance(
        use_when="you need to correct a citation's page, confidence, or source",
        tags=("update", "citation", "source", "edit", "write"),
        examples=(
            _ex("Update a citation", handle="HANDLE", data={"page": "13"}),
        ),
        related=("gramps_get", "gramps_create_citation"),
    ),
    "gramps_export_tree": ToolGuidance(
        use_when="you need to export the tree to GEDCOM or another format",
        tags=("export", "gedcom", "backup", "download", "ged"),
        examples=(_ex("Export GEDCOM", extension="ged"),),
        related=("gramps_download_export", "gramps_list_exporters", "gramps_create_backup"),
    ),
    "gramps_download_export": ToolGuidance(
        use_when="you need to download a previously generated export file",
        tags=("export", "download", "gedcom", "file"),
        examples=(_ex("Download an export", extension="ged", filename="tree.ged"),),
        related=("gramps_export_tree",),
    ),
    "gramps_compare_gedcom": ToolGuidance(
        use_when="you need to compare a GEDCOM file against the active tree",
        tags=("compare", "gedcom", "diff", "import", "review"),
        examples=(_ex("Compare a GEDCOM file", file_path="tree.ged"),),
        related=("gramps_compare_trees", "gramps_get_diff_session"),
        avoid_when="you only need to read the tree; this creates a local diff session",
    ),
    "gramps_compare_csv": ToolGuidance(
        use_when="you need to compare a people CSV against the active tree",
        tags=("compare", "csv", "diff", "import", "review", "spreadsheet"),
        examples=(_ex("Compare a people CSV", file_path="people.csv"),),
        related=("gramps_compare_gedcom", "gramps_get_diff_session"),
        avoid_when="you only need to read the tree; this creates a local diff session",
    ),
    "gramps_export_csv": ToolGuidance(
        use_when="you need a bounded, privacy-filtered people CSV",
        tags=("export", "csv", "spreadsheet", "privacy", "people"),
        examples=(_ex("Export people CSV", privacy={"living": "include_all"}),),
        related=("gramps_export_tree", "gramps_compare_csv"),
        avoid_when="you need a complete GEDCOM export; CSV is a people/vital-events subset",
    ),
    "gramps_compare_trees": ToolGuidance(
        use_when="you need to compare another configured Gramps tree with the active one",
        tags=("compare", "trees", "diff", "profile", "review"),
        examples=(_ex("Compare another tree", source_profile="archive"),),
        related=("gramps_compare_gedcom", "gramps_get_diff_session"),
    ),
    "gramps_apply_diff": ToolGuidance(
        use_when="you have reviewed a diff session and want to apply selected changes",
        tags=("apply", "diff", "merge", "write", "destructive"),
        examples=(_ex("Dry-run a diff apply", session_id="diff_0123456789abcdef", dry_run=True),),
        related=("gramps_get_diff_session", "gramps_select_diff_changes"),
        avoid_when="you have not reviewed the session and its conflicts",
    ),
    "gramps_undo_diff": ToolGuidance(
        use_when="you need to reverse an applied diff session",
        tags=("undo", "diff", "rollback", "write", "destructive"),
        examples=(_ex("Dry-run a diff undo", session_id="diff_0123456789abcdef", dry_run=True),),
        related=("gramps_apply_diff", "gramps_get_diff_session"),
        avoid_when="the session was not applied or you have not reviewed the undo plan",
    ),
    "gramps_find_duplicate_people": ToolGuidance(
        use_when="you want likely duplicate people before creating or merging records",
        tags=("duplicate", "duplicates", "people", "merge", "quality"),
        examples=(_ex("Find duplicate people", threshold=0.85, limit=20),),
        related=("gramps_find_duplicate_candidates", "gramps_preview_merge"),
    ),
    "gramps_find_duplicate_candidates": ToolGuidance(
        use_when="you need duplicate candidates across people, places, sources, media, or families",
        tags=("duplicate", "duplicates", "candidates", "merge", "quality"),
        examples=(
            _ex(
                "Find duplicate places",
                object_type="place",
                threshold=0.85,
            ),
        ),
        related=("gramps_find_duplicate_people", "gramps_preview_merge"),
    ),
    "gramps_preview_merge": ToolGuidance(
        use_when="you need a read-only preview of a duplicate merge before any write",
        tags=("merge", "preview", "duplicate", "read-only", "safety"),
        examples=(
            _ex(
                "Preview a person merge",
                object_type="person",
                phoenix_handle="HANDLE1",
                titanic_handle="HANDLE2",
            ),
        ),
        related=("gramps_plan_merge", "gramps_merge_records"),
    ),
    "gramps_plan_merge": ToolGuidance(
        use_when="you need a field-level merge plan to review before executing",
        tags=("merge", "plan", "duplicate", "field-level", "safety"),
        examples=(
            _ex(
                "Plan a person merge",
                object_type="person",
                phoenix_handle="HANDLE1",
                titanic_handle="HANDLE2",
            ),
        ),
        related=("gramps_preview_merge", "gramps_merge_records"),
    ),
    "gramps_merge_records": ToolGuidance(
        use_when="you have reviewed a merge plan and want to execute it with safety checks",
        tags=("merge", "duplicate", "write", "destructive", "workbench"),
        examples=(
            _ex(
                "Dry-run a merge",
                object_type="person",
                phoenix_handle="HANDLE1",
                titanic_handle="HANDLE2",
                dry_run=True,
            ),
        ),
        related=("gramps_plan_merge", "gramps_preview_merge"),
        avoid_when="you have not previewed the merge and verified both handles",
    ),
    "gramps_merge_objects": ToolGuidance(
        use_when="you need a direct merge without the workbench plan",
        tags=("merge", "duplicate", "write", "destructive"),
        examples=(
            _ex(
                "Merge two records",
                object_type="person",
                phoenix_handle="HANDLE1",
                titanic_handle="HANDLE2",
                confirm=True,
            ),
        ),
        related=("gramps_preview_merge", "gramps_merge_records"),
        avoid_when="you have not verified which record survives and which is deleted",
    ),
    "gramps_get_privacy_summary": ToolGuidance(
        use_when="you need to know whether a record is private or living-restricted",
        tags=("privacy", "private", "living", "redaction", "sharing"),
        examples=(
            _ex("Check person privacy", object_type="person", handle="HANDLE"),
        ),
        related=("gramps_preview_redaction", "gramps_export_tree_redacted"),
    ),
    "gramps_preview_redaction": ToolGuidance(
        use_when="you want to preview privacy-filtered output before sharing",
        tags=("privacy", "redaction", "preview", "sharing", "living"),
        examples=(_ex("Preview redaction", object_types=["person"], limit=10),),
        related=("gramps_get_privacy_summary", "gramps_export_tree_redacted"),
    ),
    "gramps_export_tree_redacted": ToolGuidance(
        use_when="you need to share a tree export with private/living data removed",
        tags=("privacy", "redaction", "export", "sharing", "gedcom"),
        examples=(_ex("Export a redacted tree", extension="ged"),),
        related=("gramps_preview_redaction", "gramps_get_privacy_summary"),
    ),
    "gramps_semantic_search": ToolGuidance(
        use_when="you want local lexical, semantic, or hybrid search over indexed records",
        tags=("semantic", "search", "local", "hybrid", "embeddings"),
        examples=(
            _ex("Hybrid semantic search", query="parish register Cork", mode="hybrid"),
        ),
        related=("gramps_search", "gramps_semantic_index", "gramps_semantic_index_status"),
    ),
    "gramps_semantic_index": ToolGuidance(
        use_when="you need to build or refresh the local semantic index",
        tags=("semantic", "index", "local", "embeddings", "local-write"),
        examples=(_ex("Refresh the semantic index", full=False),),
        related=("gramps_semantic_search", "gramps_semantic_index_status"),
        avoid_when="you only need to search; use gramps_semantic_search instead",
    ),
    "gramps_import_file": ToolGuidance(
        use_when="you need to import a GEDCOM or other supported file into the tree",
        tags=("import", "gedcom", "upload", "admin", "write"),
        examples=(
            _ex(
                "Dry-run a GEDCOM import",
                extension="ged",
                file_path="tree.ged",
                dry_run=True,
            ),
        ),
        related=("gramps_export_tree", "gramps_create_backup"),
        avoid_when="you only need to compare a file; use gramps_compare_gedcom",
    ),
    "gramps_restore_file": ToolGuidance(
        use_when="you need to replace tree data from a file and have a backup",
        tags=("restore", "import", "gedcom", "admin", "destructive"),
        examples=(
            _ex(
                "Dry-run a restore",
                extension="ged",
                file_path="tree.ged",
                dry_run=True,
            ),
        ),
        related=("gramps_import_file", "gramps_create_backup"),
        avoid_when="you do not have a verified backup or only need to inspect a file",
    ),
    "gramps_create_backup": ToolGuidance(
        use_when="you need a server-side backup before a risky operation",
        tags=("backup", "admin", "safety", "export"),
        examples=(_ex("Create a backup"),),
        related=("gramps_list_backups", "gramps_restore_backup"),
    ),
    "gramps_restore_backup": ToolGuidance(
        use_when="you need to restore a server-side backup after verifying its ID",
        tags=("restore", "backup", "admin", "destructive"),
        examples=(
            _ex("Dry-run a backup restore", backup_id="BACKUP_ID", dry_run=True),
        ),
        related=("gramps_list_backups", "gramps_create_backup"),
        avoid_when="you have not verified the backup ID and current tree state",
    ),
    "gramps_list_backups": ToolGuidance(
        use_when="you need to see available server-side backups",
        tags=("backup", "list", "admin", "read-only"),
        examples=(_ex("List backups"),),
        related=("gramps_create_backup", "gramps_download_backup"),
    ),
    "gramps_download_backup": ToolGuidance(
        use_when="you need to download a server-side backup archive",
        tags=("backup", "download", "admin", "read-only"),
        examples=(_ex("Download a backup", backup_id="BACKUP_ID"),),
        related=("gramps_list_backups",),
    ),
    "gramps_delete_object": ToolGuidance(
        use_when="you have verified an object handle and need to delete it",
        tags=("delete", "remove", "write", "destructive"),
        examples=(
            _ex(
                "Delete a note",
                object_type="note",
                handle="HANDLE",
                confirm=True,
            ),
        ),
        related=("gramps_get", "gramps_undo_transaction"),
        avoid_when="you have not fetched and verified the object handle",
    ),
    "gramps_undo_transaction": ToolGuidance(
        use_when="you need to reverse a reviewed transaction by ID",
        tags=("undo", "transaction", "rollback", "write", "destructive"),
        examples=(
            _ex("Undo a transaction", transaction_id=7, confirm=True),
        ),
        related=("gramps_get_recent_changes", "gramps_get_transaction"),
        avoid_when="you have not reviewed the transaction and its conflicts",
    ),
    "gramps_poll_changes": ToolGuidance(
        use_when="you need stateless polling for tree changes without a subscription",
        tags=("monitor", "changes", "poll", "subscription", "notifications"),
        examples=(_ex("Poll recent changes", after_id=0, limit=20),),
        related=("gramps_create_change_subscription", "gramps_get_recent_changes"),
    ),
    "gramps_create_change_subscription": ToolGuidance(
        use_when="you want a local subscription that stores change events for later reading",
        tags=("monitor", "subscription", "changes", "webhook", "local-write"),
        examples=(
            _ex(
                "Create a subscription",
                name="Research changes",
                object_types=["person"],
                include_payload=False,
            ),
        ),
        related=("gramps_poll_changes", "gramps_read_change_events"),
        avoid_when="you only need a one-off read; use gramps_poll_changes",
    ),
    "gramps_propose_create": ToolGuidance(
        use_when="you want a reviewable local proposal instead of a direct write",
        tags=("review", "proposal", "create", "local-write", "safety"),
        examples=(
            _ex(
                "Propose a note",
                object_type="note",
                data={"text": "Research note"},
                reason="Document a finding",
            ),
        ),
        related=("gramps_list_proposals", "gramps_apply_proposal"),
    ),
    "gramps_apply_proposal": ToolGuidance(
        use_when="you have reviewed and approved a proposal and want to apply it",
        tags=("review", "proposal", "apply", "write", "safety"),
        examples=(
            _ex(
                "Apply a proposal",
                proposal_id="prop_0123456789abcdef",
                confirm=True,
            ),
        ),
        related=("gramps_get_proposal", "gramps_propose_create"),
        avoid_when="the proposal is unreviewed or has unresolved conflicts",
    ),
    "gramps_get_data_quality_report": ToolGuidance(
        use_when="you need Gramps verification findings grouped by severity and rule",
        tags=("quality", "verify", "errors", "warnings", "audit"),
        examples=(_ex("Run a data-quality report", poll_interval=0.2),),
        related=("gramps_find_uncited_records", "gramps_find_broken_media"),
    ),
    "gramps_find_uncited_records": ToolGuidance(
        use_when="you need records missing citations for a given object type",
        tags=("quality", "citations", "uncited", "evidence", "audit"),
        examples=(_ex("Find uncited families", object_type="family", limit=20),),
        related=("gramps_get_data_quality_report", "gramps_get_person_evidence"),
    ),
}


RECIPES: tuple[Recipe, ...] = (
    Recipe(
        name="research-person",
        title="Research a person",
        keywords=("research", "person", "ancestor", "evidence", "biography", "proof"),
        steps=(
            "gramps_search",
            "gramps_get_person_briefing",
            "gramps_get_person_evidence",
            "gramps_get_proof_summary",
            "gramps_suggest_research_questions",
            "gramps_recommend_next_records",
        ),
        description=(
            "Find the person, read a cited briefing, inspect evidence and "
            "proof, then choose the next research questions."
        ),
    ),
    Recipe(
        name="document-source",
        title="Document a source",
        keywords=("source", "citation", "document", "evidence", "parish"),
        steps=(
            "gramps_search",
            "gramps_create_source",
            "gramps_create_citation",
            "gramps_get_person_evidence",
        ),
        description=(
            "Create the source, create a citation to it, then verify the "
            "citation appears on the target record."
        ),
    ),
    Recipe(
        name="review-duplicates",
        title="Review duplicate records",
        keywords=("duplicate", "duplicates", "merge", "dedupe", "same person"),
        steps=(
            "gramps_find_duplicate_people",
            "gramps_find_duplicate_candidates",
            "gramps_preview_merge",
            "gramps_plan_merge",
            "gramps_propose_merge",
        ),
        description=(
            "Find candidates, preview and plan the merge, then propose it for "
            "review rather than merging immediately."
        ),
    ),
    Recipe(
        name="export-backup",
        title="Export or back up the tree",
        keywords=("export", "backup", "gedcom", "download", "save"),
        steps=(
            "gramps_list_exporters",
            "gramps_export_tree",
            "gramps_download_export",
            "gramps_create_backup",
            "gramps_list_backups",
        ),
        description=(
            "Choose an export format, generate and download it, or create a "
            "server-side backup before risky work."
        ),
    ),
    Recipe(
        name="compare-trees",
        title="Compare GEDCOM or trees",
        keywords=("compare", "gedcom", "diff", "trees", "merge"),
        steps=(
            "gramps_compare_gedcom",
            "gramps_compare_trees",
            "gramps_list_diff_sessions",
            "gramps_get_diff_session",
        ),
        description=(
            "Create a local diff session, inspect changes and conflicts, then "
            "selectively apply or convert them to proposals."
        ),
    ),
    Recipe(
        name="monitor-changes",
        title="Monitor tree changes",
        keywords=("monitor", "changes", "subscription", "poll", "notification", "webhook"),
        steps=(
            "gramps_poll_changes",
            "gramps_create_change_subscription",
            "gramps_read_change_events",
            "gramps_list_change_deliveries",
        ),
        description=(
            "Poll statelessly or create a local subscription, then read stored "
            "events and webhook deliveries."
        ),
    ),
    Recipe(
        name="privacy-review",
        title="Review privacy before sharing",
        keywords=("privacy", "private", "living", "redact", "redaction", "share"),
        steps=(
            "gramps_get_privacy_summary",
            "gramps_preview_redaction",
            "gramps_export_tree_redacted",
            "gramps_get_redacted_records",
        ),
        description=(
            "Check privacy status, preview redaction, then export a filtered "
            "tree or records for sharing."
        ),
    ),
)

_SYNONYMS: dict[str, tuple[str, ...]] = {
    "photo": ("media", "image", "thumbnail"),
    "photos": ("media", "image", "thumbnail"),
    "picture": ("media", "image"),
    "image": ("media",),
    "gedcom": ("export", "import", "diff", "ged"),
    "ged": ("gedcom", "export"),
    "duplicate": ("merge", "duplicates"),
    "duplicates": ("duplicate", "merge"),
    "dupe": ("duplicate", "merge"),
    "add": ("create",),
    "new": ("create",),
    "ancestor": ("ancestors", "pedigree"),
    "ancestry": ("ancestors", "pedigree"),
    "descendant": ("descendants",),
    "monitor": ("changes", "subscription", "poll"),
    "monitoring": ("monitor", "changes", "subscription"),
    "notification": ("monitor", "subscription", "webhook"),
    "notifications": ("monitor", "subscription", "webhook"),
    "backup": ("backups", "export"),
    "restore": ("backup", "import"),
    "privacy": ("redaction", "private", "living"),
    "redact": ("redaction", "privacy"),
    "source": ("citation",),
    "cite": ("citation", "source"),
}

_STOP_WORDS = {
    "a",
    "an",
    "and",
    "are",
    "do",
    "for",
    "how",
    "i",
    "in",
    "me",
    "my",
    "of",
    "on",
    "or",
    "the",
    "to",
    "with",
}

_TOKEN_RE = re.compile(r"[a-z0-9]+")


def _tokens(text: str) -> list[str]:
    return [
        token
        for token in _TOKEN_RE.findall(text.lower())
        if token not in _STOP_WORDS
    ]


def compose_description(name: str, base_docstring: str | None) -> str:
    """Append concise usage guidance and one example to a tool description."""

    # Python 3.13 dedents docstring literals at compile time while earlier
    # versions leave the source indentation in ``__doc__``. Normalize each
    # component so tool descriptions (and generated docs) are identical on
    # every supported Python version.
    base = cleandoc(base_docstring or "")
    guidance = TOOL_GUIDANCE.get(name)
    if guidance is None:
        return base
    parts = [base] if base else []
    if guidance.use_when and "use when" not in base.lower():
        parts.append(f"Use when {cleandoc(guidance.use_when).rstrip('.')}.")
    has_example = "example" in base.lower()
    if guidance.examples and not has_example:
        example = guidance.examples[0]
        parts.append(
            f"Example: {cleandoc(example.title)}: "
            f"{json.dumps(example.arguments, sort_keys=True)}"
        )
    return "\n\n".join(part for part in parts if part)


def _placeholder_for_schema(name: str, schema: dict[str, Any]) -> Any:
    if "enum" in schema and schema["enum"]:
        return schema["enum"][0]
    if "const" in schema:
        return schema["const"]
    schema_type = schema.get("type")
    if isinstance(schema_type, list):
        schema_type = next(
            (item for item in schema_type if item != "null"), "string"
        )
    if schema_type is None and "anyOf" in schema:
        variants = [
            item
            for item in schema["anyOf"]
            if isinstance(item, dict) and item.get("type") != "null"
        ]
        if variants:
            return _placeholder_for_schema(name, variants[0])
    lowered = name.lower()
    if schema_type == "boolean":
        return False
    if schema_type == "integer":
        return int(schema.get("minimum", 1))
    if schema_type == "number":
        return float(schema.get("minimum", 1))
    if schema_type == "array":
        if schema.get("minItems", 0) or schema.get("minLength", 0):
            return [_placeholder_for_schema(name, schema.get("items", {}))]
        return []
    if schema_type == "object":
        if lowered == "data":
            return {"title": "Example"}
        if lowered == "rules":
            return {"function": "and", "rules": []}
        return {}
    if "handle" in lowered:
        return "HANDLE"
    if "gramps_id" in lowered:
        return "I0001"
    if "query" in lowered or lowered in {"title", "name"}:
        return "Ada Lovelace"
    if "extension" in lowered:
        return "ged"
    if "file" in lowered or "path" in lowered:
        return "tree.ged"
    if "profile" in lowered:
        return "archive"
    if "object_type" in lowered:
        return "person"
    return "example"


def example_for(name: str, schema: dict[str, Any]) -> ToolExample:
    """Return a curated example or a safe schema-derived placeholder."""

    guidance = TOOL_GUIDANCE.get(name)
    if guidance and guidance.examples:
        return guidance.examples[0]
    properties = schema.get("properties", {})
    required = schema.get("required", [])
    arguments = {
        key: _placeholder_for_schema(key, properties.get(key, {}))
        for key in required
    }
    return ToolExample(title=f"Example {name}", arguments=arguments)


def guidance_from_dict(payload: dict[str, Any] | None) -> ToolGuidance:
    if not payload:
        return ToolGuidance()
    examples = tuple(
        ToolExample(
            title=str(item.get("title", "Example")),
            arguments=dict(item.get("arguments") or {}),
        )
        for item in payload.get("examples", [])
        if isinstance(item, dict)
    )
    return ToolGuidance(
        use_when=str(payload.get("use_when", "")),
        tags=tuple(str(item) for item in payload.get("tags", [])),
        examples=examples,
        related=tuple(str(item) for item in payload.get("related", [])),
        avoid_when=str(payload.get("avoid_when", "")),
    )


def safety_from_annotations(name: str, annotations: Any) -> str:
    """Map MCP annotations plus local-write metadata to a safety label."""

    if name in LOCAL_WRITE_TOOL_NAMES:
        return "local_write"
    read_only = bool(getattr(annotations, "read_only_hint", False))
    if read_only:
        return "read_only"
    if name in ADMIN_TOOL_NAMES:
        return "admin"
    return "write"


def load_manifest() -> dict[str, Any] | None:
    """Load the generated manifest via package resources.

    Missing or malformed manifests return ``None`` so the server and its
    non-discovery tools continue to work.
    """

    try:
        resource = resources.files("gramps_mcp").joinpath(MANIFEST_NAME)
        payload = json.loads(resource.read_text(encoding="utf-8"))
    except (OSError, ValueError, ModuleNotFoundError):
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("schema_version") != SCHEMA_VERSION:
        return None
    if not isinstance(payload.get("tools"), dict):
        return None
    return payload


def _tool_value(tool: Any, *names: str) -> Any:
    if isinstance(tool, Mapping):
        for name in names:
            if name in tool:
                return tool[name]
        return None
    for name in names:
        if hasattr(tool, name):
            return getattr(tool, name)
    return None


def live_tool_content_hashes(tools: Iterable[Any]) -> dict[str, dict[str, str]]:
    """Return manifest-style content hashes for live MCP tool objects."""

    hashes: dict[str, dict[str, str]] = {}
    for tool in tools:
        name = _tool_value(tool, "name")
        if not name:
            continue
        schema = _tool_value(tool, "input_schema", "inputSchema") or {
            "type": "object",
            "properties": {},
        }
        description = _tool_value(tool, "description") or ""
        hashes[str(name)] = tool_content_hashes(
            input_schema=schema,
            description=str(description),
        )
    return hashes


def _hash_entries(
    source: Mapping[str, Any] | ToolCatalog | None,
) -> Mapping[str, Any]:
    if isinstance(source, ToolCatalog):
        return {
            name: {
                "schema_hash": tool.schema_hash,
                "description_hash": tool.description_hash,
            }
            for name, tool in source.tools.items()
        }
    if isinstance(source, Mapping):
        entries = source.get("tools") or {}
        return entries if isinstance(entries, Mapping) else {}
    return {}


def manifest_staleness(
    manifest: Mapping[str, Any] | ToolCatalog | None,
    tools: Iterable[Any],
) -> dict[str, Any]:
    """Compare live tool schemas/descriptions with manifest content hashes.

    ``manifest`` may be the parsed manifest mapping or a built
    :class:`ToolCatalog`. ``tools`` may contain MCP tool objects or mappings
    with ``name``, ``description``, and ``input_schema``/``inputSchema``
    fields. The result is JSON-serializable so the server can expose it
    directly.
    """

    live = live_tool_content_hashes(tools)
    entries = _hash_entries(manifest)
    added = sorted(set(live) - set(entries))
    removed = sorted(set(entries) - set(live))
    changed: list[str] = []
    missing_hashes: list[str] = []
    for name in sorted(set(live) & set(entries)):
        entry = entries[name]
        if not isinstance(entry, dict):
            missing_hashes.append(name)
            continue
        expected_schema = entry.get("schema_hash")
        expected_description = entry.get("description_hash")
        if not expected_schema or not expected_description:
            missing_hashes.append(name)
            continue
        if (
            live[name]["schema_hash"] != expected_schema
            or live[name]["description_hash"] != expected_description
        ):
            changed.append(name)
    return {
        "stale": bool(added or removed or changed or missing_hashes),
        "checked": len(live),
        "added": added,
        "removed": removed,
        "changed": changed,
        "missing_hashes": missing_hashes,
    }


def catalog_staleness(
    catalog: ToolCatalog,
    tools: Iterable[Any],
) -> dict[str, Any]:
    """Compare live tools against a built catalog's content hashes."""

    return manifest_staleness(catalog, tools)


def profile_membership(
    name: str,
    extra_write_names: frozenset[str],
) -> tuple[str, ...]:
    from .client_profiles import CLIENT_PROFILES, PROFILE_ORDER, profile_selection

    members: list[str] = []
    for profile_name in PROFILE_ORDER:
        profile = CLIENT_PROFILES[profile_name]
        selection = profile_selection(
            profile,
            writes_enabled=True,
            admin_enabled=True,
            source="manifest",
        )
        if tool_enabled(
            name,
            toolsets=selection.toolsets,
            writes_enabled=True,
            admin_enabled=True,
            extra_write_names=extra_write_names,
        ):
            members.append(profile_name)
    return tuple(members)


def build_catalog(
    *,
    toolsets: frozenset[str],
    writes_enabled: bool,
    admin_enabled: bool,
    extra_write_names: frozenset[str] = frozenset(),
) -> ToolCatalog:
    """Merge manifest metadata with the active selection and gates."""

    try:
        manifest = load_manifest()
    except Exception:
        manifest = None
    if manifest is None:
        return ToolCatalog(
            available=False,
            error=(
                "The tool catalog manifest is unavailable or invalid. "
                "Regenerate it with `gramps-mcp-tool-docs` (or "
                "`python -m gramps_mcp.tool_docs`)."
            ),
        )

    tools: dict[str, CatalogTool] = {}
    for name, entry in manifest["tools"].items():
        if not isinstance(entry, dict):
            continue
        schema = entry.get("input_schema") or {"type": "object", "properties": {}}
        guidance = guidance_from_dict(entry.get("guidance"))
        example_payload = entry.get("example")
        if isinstance(example_payload, dict):
            example = ToolExample(
                title=str(example_payload.get("title", "Example")),
                arguments=dict(example_payload.get("arguments") or {}),
            )
        else:
            example = example_for(name, schema)
        categories = tuple(entry.get("categories") or ())
        primary = str(
            entry.get("primary_category")
            or category_for(name, extra_write_names)
        )
        safety = str(entry.get("safety") or "read_only")
        description = str(entry.get("description") or "")
        enabled = tool_enabled(
            name,
            toolsets=toolsets,
            writes_enabled=writes_enabled,
            admin_enabled=admin_enabled,
            extra_write_names=extra_write_names,
        )
        tools[name] = CatalogTool(
            name=name,
            title=str(entry.get("title") or name),
            description=description,
            categories=categories,
            primary_category=primary,
            safety=safety,
            input_schema=schema,
            guidance=guidance,
            example=example,
            enabled=enabled,
            profiles=tuple(entry.get("profiles") or ()),
            schema_hash=str(
                entry.get("schema_hash") or schema_content_hash(schema)
            ),
            description_hash=str(
                entry.get("description_hash")
                or description_content_hash(description)
            ),
        )
    return ToolCatalog(
        tools=tools,
        available=True,
        schema_version=manifest.get("schema_version"),
        server_version=manifest.get("server_version"),
        toolsets=dict(manifest.get("toolsets") or {}),
        profiles=dict(manifest.get("profiles") or {}),
    )


def count_enabled(
    names: Iterable[str],
    *,
    toolsets: frozenset[str],
    writes_enabled: bool,
    admin_enabled: bool,
    extra_write_names: frozenset[str],
) -> int:
    return sum(
        1
        for name in names
        if tool_enabled(
            name,
            toolsets=toolsets,
            writes_enabled=writes_enabled,
            admin_enabled=admin_enabled,
            extra_write_names=extra_write_names,
        )
    )


def profile_matrix_from_entries(
    entries: dict[str, Any],
    *,
    extra_write_names: frozenset[str],
) -> list[dict[str, Any]]:
    from .client_profiles import (
        CLIENT_PROFILES,
        PROFILE_ORDER,
        profile_selection,
    )

    names = set(entries)
    matrix: list[dict[str, Any]] = []
    for profile_name in PROFILE_ORDER:
        profile = CLIENT_PROFILES[profile_name]
        counts: dict[str, int] = {}
        for label, writes, admin in (
            ("read_only", False, False),
            ("writes", True, False),
            ("admin", True, True),
        ):
            selection = profile_selection(
                profile,
                writes_enabled=writes,
                admin_enabled=admin,
                source="matrix",
            )
            counts[label] = count_enabled(
                names,
                toolsets=selection.toolsets,
                writes_enabled=writes,
                admin_enabled=admin,
                extra_write_names=extra_write_names,
            )
        matrix.append(
            {
                "name": profile.name,
                "title": profile.title,
                "description": profile.description,
                "base_toolsets": sorted(profile.base_toolsets),
                "counts": counts,
                "config_hint": profile.config_hint,
            }
        )
    return matrix


def build_profile_matrix() -> list[dict[str, Any]]:
    """Return live profile counts, falling back to documented values."""

    from .client_profiles import (
        CLIENT_PROFILES,
        DOCUMENTED_COUNTS,
        PROFILE_ORDER,
    )

    manifest = load_manifest()
    extra = _default_extra_write_names()
    if manifest is not None:
        return profile_matrix_from_entries(
            manifest["tools"], extra_write_names=extra
        )
    matrix = []
    for profile_name in PROFILE_ORDER:
        profile = CLIENT_PROFILES[profile_name]
        matrix.append(
            {
                "name": profile.name,
                "title": profile.title,
                "description": profile.description,
                "base_toolsets": sorted(profile.base_toolsets),
                "counts": dict(DOCUMENTED_COUNTS[profile_name]),
                "config_hint": profile.config_hint,
            }
        )
    return matrix


def _default_extra_write_names() -> frozenset[str]:
    """Lazily collect write-tool names without importing write modules early."""

    from .diff_tools import DIFF_WRITE_TOOL_NAMES
    from .extras_write import EXTRA_WRITE_TOOL_NAMES
    from .merge import MERGE_WRITE_TOOL_NAMES
    from .workflows import WORKFLOW_TOOL_NAMES

    return frozenset(
        EXTRA_WRITE_TOOL_NAMES
        | WORKFLOW_TOOL_NAMES
        | MERGE_WRITE_TOOL_NAMES
        | DIFF_WRITE_TOOL_NAMES
    )


def enable_hint_for(
    *,
    name: str,
    categories: Iterable[str],
    primary_category: str,
    safety: str,
    enabled: bool,
) -> str:
    if enabled:
        return "Enabled in the current server."
    if name in AUDIT_TOOL_NAMES:
        return (
            "Set GRAMPS_MCP_ENABLE_ADMIN=true and add the 'admin' toolset "
            "to GRAMPS_MCP_TOOLSETS (or use a profile with admin), then "
            "restart the server. Runtime access additionally requires the "
            "collaboration audit:read permission."
        )
    category_list = tuple(categories)
    if safety == "local_write":
        category = primary_category
        if name == "gramps_semantic_index":
            return (
                "Add the 'core' or 'research' toolset to GRAMPS_MCP_TOOLSETS, "
                "or select a profile that includes it. This changes only the "
                "local semantic index, not Gramps data. Restart the server."
            )
        return (
            f"Add the '{category}' toolset to GRAMPS_MCP_TOOLSETS, or select "
            "a profile that includes it. This changes only local state, not "
            "Gramps data. Restart the server."
        )
    if safety == "write":
        return (
            "Set GRAMPS_MCP_ENABLE_WRITES=true and add the 'writes' toolset "
            "to GRAMPS_MCP_TOOLSETS (or use a profile with writes), then "
            "restart the server."
        )
    if safety == "admin":
        return (
            "Set GRAMPS_MCP_ENABLE_WRITES=true and "
            "GRAMPS_MCP_ENABLE_ADMIN=true and add the 'admin' toolset to "
            "GRAMPS_MCP_TOOLSETS, then restart the server."
        )
    if "admin" in category_list or primary_category == "admin":
        return (
            "Add the 'admin' toolset to GRAMPS_MCP_TOOLSETS, or select a "
            "profile that includes it. This read-only admin tool does not "
            "require GRAMPS_MCP_ENABLE_ADMIN. Restart the server."
        )
    return (
        f"Add the '{primary_category}' toolset to GRAMPS_MCP_TOOLSETS, or "
        "select a client profile that includes it. Restart the server."
    )


def _summary(description: str, limit: int = 180) -> str:
    first = description.strip().split("\n\n", 1)[0].strip()
    if len(first) <= limit:
        return first
    return first[: limit - 1].rstrip() + "…"


def _search_weights(tool: CatalogTool) -> dict[str, int]:
    weights: dict[str, int] = {}

    def add(tokens: Iterable[str], weight: int) -> None:
        for token in tokens:
            if token == "gramps":
                continue
            weights[token] = max(weights.get(token, 0), weight)

    add(_tokens(tool.name.replace("_", " ")), 7)
    add(_tokens(tool.title), 5)
    add(_tokens(" ".join(tool.guidance.tags)), 6)
    add(_tokens(tool.guidance.use_when), 3)
    add(_tokens(tool.description), 1)
    add(_tokens(tool.primary_category), 4)
    add(_tokens(" ".join(tool.categories)), 3)
    return weights


def _match_recipe(query_tokens: set[str]) -> Recipe | None:
    best: tuple[int, Recipe] | None = None
    for recipe in RECIPES:
        score = len(query_tokens & set(recipe.keywords))
        if score and (best is None or score > best[0]):
            best = (score, recipe)
    return best[1] if best else None


def search_catalog(
    catalog: ToolCatalog,
    query: str,
    *,
    category: str | None = None,
    include_disabled: bool = True,
    limit: int = 8,
) -> dict[str, Any]:
    """Deterministic lexical search over the full catalog."""

    if not catalog.available:
        return {
            "error": "catalog_unavailable",
            "message": catalog.error or "The tool catalog is unavailable.",
            "results": [],
        }
    query_tokens = _tokens(query)
    if not query_tokens:
        return {
            "query": query,
            "count": 0,
            "results": [],
            "message": "Provide a goal or keywords, for example 'duplicate people'.",
        }
    category_filter = category
    if category is not None:
        normalized = category.strip().lower()
        if normalized in {"", "all"}:
            category_filter = None
        elif normalized in KNOWN_TOOLSETS or normalized == "discovery":
            category_filter = normalized
        else:
            valid = sorted((KNOWN_TOOLSETS - {"all"}) | {"discovery"})
            return {
                "error": "unknown_category",
                "message": (
                    f"Unknown category {category!r}. Choose from: "
                    + ", ".join(valid)
                    + ". Use 'all' to disable category filtering."
                ),
                "results": [],
            }

    expanded: dict[str, float] = {token: 1.0 for token in query_tokens}
    for token in query_tokens:
        for synonym in _SYNONYMS.get(token, ()):
            expanded.setdefault(synonym, 0.55)

    scored: list[tuple[float, str, list[str]]] = []
    for name, tool in catalog.tools.items():
        if category_filter is not None and category_filter not in tool.categories:
            continue
        if not include_disabled and not tool.enabled:
            continue
        weights = _search_weights(tool)
        score = 0.0
        matched: list[str] = []
        for token, factor in expanded.items():
            weight = weights.get(token)
            if weight:
                score += weight * factor
                matched.append(token)
        if not score:
            continue
        lowered_query = " ".join(query_tokens)
        if lowered_query and lowered_query in tool.name.lower():
            score += 12
        if lowered_query and lowered_query in tool.title.lower():
            score += 8
        if all(token in weights for token in query_tokens):
            score += 4
        scored.append((score, name, matched))

    scored.sort(key=lambda item: (-item[0], item[1]))
    selected = scored[:limit]
    enabled_names = {tool.name for tool in catalog.tools.values() if tool.enabled}
    results = []
    for score, name, matched in selected:
        tool = catalog.tools[name]
        results.append(
            {
                "name": name,
                "title": tool.title,
                "category": tool.primary_category,
                "categories": list(tool.categories),
                "safety": tool.safety,
                "enabled": tool.enabled,
                "score": round(score, 2),
                "why": "matched " + ", ".join(sorted(set(matched))),
                "summary": _summary(tool.description),
                "example": tool.example.arguments,
                "enable_hint": enable_hint_for(
                    name=name,
                    categories=tool.categories,
                    primary_category=tool.primary_category,
                    safety=tool.safety,
                    enabled=tool.enabled,
                ),
            }
        )

    recipe = _match_recipe(set(query_tokens))
    payload: dict[str, Any] = {
        "query": query,
        "category": category,
        "count": len(results),
        "results": results,
        "note": (
            "Disabled tools cannot be called until they are enabled and the "
            "server is restarted. Use gramps_describe_tool for parameters."
        ),
    }
    if recipe is not None:
        payload["recipe"] = recipe.to_dict(enabled_names)
    if not results:
        payload["message"] = (
            "No tools matched. Try broader keywords or call "
            "gramps_describe_tool with a known tool name."
        )
    return payload


def parameter_table(schema: dict[str, Any]) -> list[dict[str, Any]]:
    properties = schema.get("properties", {})
    required = set(schema.get("required", []))
    rows: list[dict[str, Any]] = []
    for name in sorted(properties):
        prop = properties[name]
        if not isinstance(prop, dict):
            prop = {}
        prop_type = prop.get("type")
        if isinstance(prop_type, list):
            type_text = " | ".join(str(item) for item in prop_type)
        elif prop_type:
            type_text = str(prop_type)
        elif "anyOf" in prop:
            variants: list[str] = []
            for variant in prop["anyOf"]:
                if not isinstance(variant, dict):
                    continue
                variant_type = variant.get("type")
                if isinstance(variant_type, list):
                    variants.extend(str(item) for item in variant_type)
                elif variant_type:
                    variants.append(str(variant_type)
                )
            type_text = " | ".join(dict.fromkeys(variants)) or "any"
        else:
            type_text = "any"
        constraints = []
        for key in ("minimum", "maximum", "minLength", "maxLength", "pattern"):
            if key in prop:
                constraints.append(f"{key}={prop[key]}")
        if prop.get("enum"):
            constraints.append("enum=" + ", ".join(map(str, prop["enum"])))
        description = str(prop.get("description") or "")
        if constraints:
            description = "; ".join([description, *constraints]).strip("; ")
        rows.append(
            {
                "name": name,
                "type": type_text,
                "required": name in required,
                "default": prop.get("default"),
                "description": description,
            }
        )
    return rows


def describe_catalog_tool(catalog: ToolCatalog, name: str) -> dict[str, Any]:
    """Return full metadata for one tool, or suggestions for unknown names."""

    if not catalog.available:
        return {
            "found": False,
            "error": "catalog_unavailable",
            "message": catalog.error or "The tool catalog is unavailable.",
        }
    tool = catalog.tools.get(name)
    if tool is None:
        suggestions = difflib.get_close_matches(
            name, sorted(catalog.tools), n=5, cutoff=0.35
        )
        return {
            "found": False,
            "name": name,
            "suggestions": suggestions,
            "message": (
                "Unknown tool name. Use gramps_find_tools to search by goal "
                "or choose one of the suggestions."
            ),
        }
    return {
        "found": True,
        "name": tool.name,
        "title": tool.title,
        "description": tool.description,
        "category": tool.primary_category,
        "categories": list(tool.categories),
        "safety": tool.safety,
        "enabled": tool.enabled,
        "profiles": list(tool.profiles),
        "parameters": parameter_table(tool.input_schema),
        "example": tool.example.to_dict(),
        "related": list(tool.guidance.related),
        "use_when": tool.guidance.use_when,
        "avoid_when": tool.guidance.avoid_when,
        "enable_hint": enable_hint_for(
            name=tool.name,
            categories=tool.categories,
            primary_category=tool.primary_category,
            safety=tool.safety,
            enabled=tool.enabled,
        ),
    }


# -- Markdown/JSON rendering shared by tool_docs and resources -------------


def category_tool_entries(
    entries: dict[str, Any], category: str
) -> list[dict[str, Any]]:
    return [
        entry
        for _, entry in sorted(entries.items())
        if category in (entry.get("categories") or ())
    ]


def _cell(text: Any) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def render_parameter_markdown(schema: dict[str, Any]) -> str:
    rows = parameter_table(schema)
    if not rows:
        return "No parameters."
    lines = [
        "| Parameter | Type | Required | Default | Description |",
        "|---|---|---|---|---|",
    ]
    for row in rows:
        default = "" if row["default"] is None else json.dumps(row["default"])
        lines.append(
            "| {name} | {type} | {required} | {default} | {description} |".format(
                name=_cell(row["name"]),
                type=_cell(row["type"]),
                required="yes" if row["required"] else "no",
                default=_cell(default),
                description=_cell(row["description"]),
            )
        )
    return "\n".join(lines)


def render_tool_markdown(entry: dict[str, Any], *, heading: int = 3) -> str:
    marks = "#" * heading
    example = entry.get("example") or {}
    arguments = example.get("arguments") if isinstance(example, dict) else {}
    title = example.get("title", "Example") if isinstance(example, dict) else "Example"
    lines = [
        f"{marks} {entry.get('title') or entry['name']}",
        "",
        f"`{entry['name']}` · safety: **{entry.get('safety', 'read_only')}** · "
        f"category: **{entry.get('primary_category', 'research')}**",
        "",
        str(entry.get("description") or ""),
        "",
        "Profiles: " + (", ".join(entry.get("profiles") or ()) or "none"),
        "",
        "Parameters:",
        "",
        render_parameter_markdown(entry.get("input_schema") or {}),
        "",
        f"Example — {title}:",
        "",
        "```json",
        json.dumps(arguments, indent=2, sort_keys=True),
        "```",
    ]
    related = entry.get("guidance", {}).get("related") or []
    if related:
        lines.extend(["", "Related: " + ", ".join(f"`{item}`" for item in related)])
    avoid = entry.get("guidance", {}).get("avoid_when") or ""
    if avoid:
        lines.extend(["", f"Avoid when: {avoid}"])
    return "\n".join(lines)


def render_category_markdown(
    entries: dict[str, Any],
    category: str,
    *,
    heading: int = 2,
) -> str:
    selected = category_tool_entries(entries, category)
    marks = "#" * heading
    lines = [
        f"{marks} {category} ({len(selected)} tools)",
        "",
        TOOLSET_DEFINITIONS.get(
            category,
            "Always-on discovery tools." if category == "discovery" else "",
        ),
        "",
    ]
    for entry in selected:
        lines.append(render_tool_markdown(entry, heading=heading + 1))
        lines.append("")
    return "\n".join(lines)


def render_reference_index(manifest: dict[str, Any]) -> str:
    entries = manifest.get("tools", {})
    lines = [
        "# Gramps MCP tool reference",
        "",
        "Generated by `gramps-mcp-tool-docs`. Do not edit by hand.",
        "",
        f"Server version: `{manifest.get('server_version', 'unknown')}`.",
        "",
        "Safety levels: `read_only`, `local_write` (local state only), "
        "`write` (Gramps data), and `admin` (write + admin gates).",
        "",
        "## Categories",
        "",
        "| Category | Tools | Description |",
        "|---|---|---|",
    ]
    for category in CATEGORY_ORDER:
        count = len(category_tool_entries(entries, category))
        description = TOOLSET_DEFINITIONS.get(
            category,
            "Always-on discovery tools." if category == "discovery" else "",
        )
        lines.append(
            f"| [{category}](#{category}-{count}-tools) | {count} | "
            f"{_cell(description)} |"
        )
    lines.append("")
    for category in CATEGORY_ORDER:
        lines.append(render_category_markdown(entries, category))
    return "\n".join(lines).rstrip() + "\n"


def render_client_profiles_markdown(matrix: list[dict[str, Any]]) -> str:
    from .client_profiles import profile_config_snippets

    snippets = profile_config_snippets()
    lines = [
        "# Client profiles",
        "",
        "Client profiles control the **tool surface**. They are not connection "
        "profiles: `profiles.json` still controls Gramps credentials and API "
        "URLs.",
        "",
        "Selection precedence: explicit `build_server(toolsets=...)` / "
        "`GRAMPS_MCP_TOOLSETS`, then `build_server(client_profile=...)` / "
        "`--client-profile`, then `GRAMPS_MCP_CLIENT_PROFILE`, then "
        "`CLAUDECODE=1`, then `generic`.",
        "",
        "| Profile | Base toolsets | Read-only | With writes | With writes + admin |",
        "|---|---|---:|---:|---:|",
    ]
    for item in matrix:
        counts = item["counts"]
        lines.append(
            "| `{name}` | {toolsets} | {read_only} | {writes} | {admin} |".format(
                name=item["name"],
                toolsets=", ".join(item["base_toolsets"]),
                read_only=counts["read_only"],
                writes=counts["writes"],
                admin=counts["admin"],
            )
        )
    lines.extend(
        [
            "",
            "Read-only counts include the two always-on discovery tools. "
            "Profile-derived selections automatically add `writes` when "
            "`GRAMPS_MCP_ENABLE_WRITES=true`, and `admin` when both gates are "
            "true. Explicit `GRAMPS_MCP_TOOLSETS` never auto-expands.",
            "",
            "## Configuration snippets",
            "",
        ]
    )
    for item in matrix:
        name = item["name"]
        lines.extend(
            [
                f"### {item['title']}",
                "",
                item["description"],
                "",
                "```text",
                snippets[name],
                "```",
                "",
            ]
        )
    return "\n".join(lines).rstrip() + "\n"


def compact_catalog(catalog: ToolCatalog) -> dict[str, Any]:
    """Return a schema-free catalog payload for the resource surface."""

    if not catalog.available:
        return {
            "available": False,
            "error": catalog.error or "The tool catalog is unavailable.",
            "tools": [],
        }
    tools = []
    for name in sorted(catalog.tools):
        tool = catalog.tools[name]
        tools.append(
            {
                "name": name,
                "title": tool.title,
                "category": tool.primary_category,
                "categories": list(tool.categories),
                "safety": tool.safety,
                "enabled": tool.enabled,
                "profiles": list(tool.profiles),
                "summary": _summary(tool.description),
                "example": tool.example.arguments,
                "enable_hint": enable_hint_for(
                    name=name,
                    categories=tool.categories,
                    primary_category=tool.primary_category,
                    safety=tool.safety,
                    enabled=tool.enabled,
                ),
            }
        )
    return {
        "available": True,
        "schema_version": catalog.schema_version,
        "server_version": catalog.server_version,
        "toolsets": catalog.toolsets,
        "profiles": catalog.profiles,
        "count": len(tools),
        "tools": tools,
    }


__all__ = [
    "CATEGORY_ORDER",
    "HASH_PREFIX",
    "KNOWN_TOOLSETS",
    "MANIFEST_NAME",
    "RECIPES",
    "SCHEMA_VERSION",
    "TOOL_GUIDANCE",
    "TOOLSET_DEFINITIONS",
    "CatalogTool",
    "Recipe",
    "ToolCatalog",
    "ToolExample",
    "ToolGuidance",
    "build_catalog",
    "build_profile_matrix",
    "canonical_json",
    "catalog_staleness",
    "categories_for",
    "category_for",
    "category_tool_entries",
    "compact_catalog",
    "compose_description",
    "content_hash",
    "count_enabled",
    "describe_catalog_tool",
    "description_content_hash",
    "enable_hint_for",
    "example_for",
    "guidance_from_dict",
    "is_write_tool",
    "live_tool_content_hashes",
    "load_manifest",
    "manifest_staleness",
    "parameter_table",
    "profile_matrix_from_entries",
    "profile_membership",
    "render_category_markdown",
    "render_client_profiles_markdown",
    "render_parameter_markdown",
    "render_reference_index",
    "render_tool_markdown",
    "safety_from_annotations",
    "schema_content_hash",
    "search_catalog",
    "tool_content_hashes",
]
from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Any, Literal

MARKER = "[gramps-mcp:research-log:v1]"
SCHEMA = "gramps-mcp.research-log/v1"
MAX_TEXT = 30000

ResearchResult = Literal["found", "not_found", "inconclusive", "partial"]
RESULT_VALUES = ("found", "not_found", "inconclusive", "partial")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def build_entry(
    *,
    objective: str,
    result: ResearchResult,
    findings: str | None = None,
    conclusion: str | None = None,
    next_steps: list[str] | None = None,
    researcher: str | None = None,
    search_date: str | None = None,
    search_location: str | None = None,
    query: str | None = None,
    repository_handle: str | None = None,
    repository_name: str | None = None,
    source_handle: str | None = None,
    source_title: str | None = None,
    citation_handle: str | None = None,
    citation_page: str | None = None,
    citation_confidence: int | None = None,
    tags: list[str] | None = None,
    entry_id: str | None = None,
    created_at: str | None = None,
) -> dict[str, Any]:
    """Build the JSON payload stored in a research-log note."""

    return {
        "schema": SCHEMA,
        "entry_id": entry_id or uuid.uuid4().hex,
        "created_at": created_at or _now(),
        "objective": objective,
        "result": result,
        "findings": findings,
        "conclusion": conclusion,
        "next_steps": list(next_steps or []),
        "researcher": researcher,
        "search": {
            "date": search_date,
            "location": search_location,
            "query": query,
        },
        "repository": {
            "handle": repository_handle,
            "name": repository_name,
        },
        "source": {
            "handle": source_handle,
            "title": source_title,
        },
        "citation": {
            "handle": citation_handle,
            "page": citation_page,
            "confidence": citation_confidence,
        },
        "tags": list(tags or []),
    }


def _header(entry: dict[str, Any]) -> str:
    lines = [f"Research log: {entry.get('objective') or ''}".rstrip()]
    lines.append(f"Result: {entry.get('result') or ''}".rstrip())
    if entry.get("researcher"):
        lines.append(f"Researcher: {entry['researcher']}")
    if entry.get("created_at"):
        lines.append(f"Created: {entry['created_at']}")
    search = entry.get("search") or {}
    search_bits = [
        str(search.get(key))
        for key in ("date", "location", "query")
        if search.get(key)
    ]
    if search_bits:
        lines.append("Search: " + " | ".join(search_bits))
    repository = entry.get("repository") or {}
    if repository.get("handle") or repository.get("name"):
        label = repository.get("name") or ""
        if repository.get("handle"):
            label = f"{label} ({repository['handle']})".strip()
        lines.append(f"Repository: {label}")
    source = entry.get("source") or {}
    if source.get("handle") or source.get("title"):
        label = source.get("title") or ""
        if source.get("handle"):
            label = f"{label} ({source['handle']})".strip()
        lines.append(f"Source: {label}")
    citation = entry.get("citation") or {}
    if citation.get("handle"):
        details = []
        if citation.get("page"):
            details.append(f"page {citation['page']}")
        if citation.get("confidence") is not None:
            details.append(f"confidence {citation['confidence']}")
        suffix = f" ({', '.join(details)})" if details else ""
        lines.append(f"Citation: {citation['handle']}{suffix}")
    if entry.get("findings"):
        lines.append(f"Findings: {entry['findings']}")
    if entry.get("conclusion"):
        lines.append(f"Conclusion: {entry['conclusion']}")
    next_steps = entry.get("next_steps") or []
    if next_steps:
        lines.append("Next steps:")
        lines.extend(f"- {step}" for step in next_steps)
    tags = entry.get("tags") or []
    if tags:
        lines.append("Tags: " + ", ".join(str(tag) for tag in tags))
    return "\n".join(lines)


def render_entry(entry: dict[str, Any]) -> str:
    """Render a human-readable header followed by the marked JSON payload."""

    payload = json.dumps(entry, ensure_ascii=False, separators=(",", ":"))
    suffix = f"{MARKER}\n{payload}"
    if len(suffix) > MAX_TEXT:
        raise ValueError(
            f"Research log JSON is {len(suffix)} characters; the limit is "
            f"{MAX_TEXT}."
        )
    header = _header(entry)
    budget = MAX_TEXT - len(suffix) - 2
    if budget <= 0:
        return suffix
    if len(header) > budget:
        header = header[:budget]
    return f"{header}\n\n{suffix}"


def parse_entry(text: str) -> dict[str, Any]:
    """Parse the last marked research-log payload in a note.

    The marker is located with ``rfind`` so a note that quotes an older
    research log still resolves to the entry appended most recently.
    """

    index = text.rfind(MARKER)
    if index < 0:
        raise ValueError("No research-log marker found")
    last_error = "No research-log payload found"
    while index >= 0:
        payload = text[index + len(MARKER) :].lstrip()
        try:
            entry, _end = json.JSONDecoder().raw_decode(payload)
        except json.JSONDecodeError as exc:
            last_error = f"Invalid research-log JSON: {exc}"
        else:
            if not isinstance(entry, dict):
                last_error = "Research-log payload must be a JSON object"
            elif entry.get("schema") != SCHEMA:
                last_error = (
                    "Unsupported research-log schema: "
                    f"{entry.get('schema')!r}"
                )
            else:
                return entry
        index = text.rfind(MARKER, 0, index)
    raise ValueError(last_error)


def is_research_log(text: str) -> bool:
    return MARKER in text


# Descriptive aliases for callers that prefer explicit names.
RESEARCH_LOG_MARKER = MARKER
RESEARCH_LOG_SCHEMA = SCHEMA
MAX_RESEARCH_LOG_TEXT = MAX_TEXT
build_research_log_entry = build_entry
render_research_log_entry = render_entry
parse_research_log_entry = parse_entry
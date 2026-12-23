from __future__ import annotations

import json
import re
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
    """Render a human-readable header followed by the marked JSON payload.

    The entry is validated first so every rendered payload is guaranteed
    to be parseable by :func:`parse_entry`.
    """

    entry = validate_entry(entry)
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


_LINE_MARKER = re.compile(
    rf"(?m)^{re.escape(MARKER)}[ \t]*\r?$"
)
_DATETIME_PREFIX = re.compile(
    r"^\d{4}-\d{2}-\d{2}[Tt ]\d{2}:\d{2}:\d{2}"
)


def _expect_string(entry: dict[str, Any], field: str, path: str) -> None:
    if field not in entry:
        return
    value = entry[field]
    if value is not None and not isinstance(value, str):
        raise ValueError(f"Research-log {path}.{field} must be a string or null")


def _expect_string_list(entry: dict[str, Any], field: str) -> None:
    if field not in entry:
        return
    value = entry[field]
    if not isinstance(value, list) or any(
        not isinstance(item, str) for item in value
    ):
        raise ValueError(
            f"Research-log {field} must be an array of strings"
        )


def _expect_object(entry: dict[str, Any], field: str) -> dict[str, Any] | None:
    if field not in entry:
        return None
    value = entry[field]
    if not isinstance(value, dict):
        raise ValueError(f"Research-log {field} must be an object")
    return value


def _validate_created_at(value: Any) -> None:
    if not isinstance(value, str) or not _DATETIME_PREFIX.match(value):
        raise ValueError(
            "Research-log created_at must be an ISO 8601 date-time string"
        )
    try:
        datetime.fromisoformat(
            value.replace("Z", "+00:00").replace("z", "+00:00")
        )
    except ValueError as exc:
        raise ValueError(
            f"Research-log created_at is not a valid date-time: {value!r}"
        ) from exc


def validate_entry(entry: Any) -> dict[str, Any]:
    """Validate a research-log payload against the published schema."""

    if not isinstance(entry, dict):
        raise ValueError("Research-log payload must be a JSON object")
    required = ("schema", "entry_id", "created_at", "objective", "result")
    missing = [field for field in required if field not in entry]
    if missing:
        raise ValueError(
            "Research-log payload is missing required field(s): "
            + ", ".join(missing)
        )
    if entry.get("schema") != SCHEMA:
        raise ValueError(
            f"Unsupported research-log schema: {entry.get('schema')!r}"
        )
    for field in ("entry_id", "objective"):
        if not isinstance(entry.get(field), str):
            raise ValueError(f"Research-log {field} must be a string")
    _validate_created_at(entry.get("created_at"))
    if entry.get("result") not in RESULT_VALUES:
        raise ValueError(
            "Research-log result must be one of: " + ", ".join(RESULT_VALUES)
        )
    for field in ("findings", "conclusion", "researcher"):
        _expect_string(entry, field, "entry")
    _expect_string_list(entry, "next_steps")
    _expect_string_list(entry, "tags")

    search = _expect_object(entry, "search")
    if search is not None:
        for field in ("date", "location", "query"):
            _expect_string(search, field, "search")
    repository = _expect_object(entry, "repository")
    if repository is not None:
        for field in ("handle", "name"):
            _expect_string(repository, field, "repository")
    source = _expect_object(entry, "source")
    if source is not None:
        for field in ("handle", "title"):
            _expect_string(source, field, "source")
    citation = _expect_object(entry, "citation")
    if citation is not None:
        for field in ("handle", "page"):
            _expect_string(citation, field, "citation")
        if "confidence" in citation:
            confidence = citation["confidence"]
            if confidence is not None and (
                not isinstance(confidence, int)
                or isinstance(confidence, bool)
            ):
                raise ValueError(
                    "Research-log citation.confidence must be an integer or null"
                )
    return entry


def parse_entry(text: str) -> dict[str, Any]:
    """Parse the newest marked research-log payload in a note.

    Markers are line-anchored so a marker quoted inside a JSON payload or a
    human-readable header is ignored. If the newest marker has malformed
    JSON or an invalid payload, parsing fails instead of silently falling
    back to an older entry.
    """

    matches = list(_LINE_MARKER.finditer(text))
    if matches:
        index = matches[-1].start()
    else:
        index = text.rfind(MARKER)
        if index < 0:
            raise ValueError("No research-log marker found")
    payload = text[index + len(MARKER) :].lstrip()
    try:
        entry, _end = json.JSONDecoder().raw_decode(payload)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid research-log JSON: {exc}") from exc
    if not isinstance(entry, dict):
        raise ValueError("Research-log payload must be a JSON object")
    if entry.get("schema") != SCHEMA:
        raise ValueError(
            f"Unsupported research-log schema: {entry.get('schema')!r}"
        )
    return validate_entry(entry)


def is_research_log(text: str) -> bool:
    return MARKER in text


# Descriptive aliases for callers that prefer explicit names.
RESEARCH_LOG_MARKER = MARKER
RESEARCH_LOG_SCHEMA = SCHEMA
MAX_RESEARCH_LOG_TEXT = MAX_TEXT
build_research_log_entry = build_entry
render_research_log_entry = render_entry
parse_research_log_entry = parse_entry
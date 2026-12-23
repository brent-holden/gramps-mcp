from __future__ import annotations

from typing import Annotated, Any, Literal
from urllib.parse import quote

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from .audit import audit_tool
from .client import GrampsApiError
from .research_log import ResearchResult, build_entry, render_entry
from .tool_catalog import compose_description
from .toolsets import tool_enabled
from .shared import (
    OBJECT_PATHS,
    UPDATE,
    WRITE,
    Handle,
    WritableObjectType,
    client,
    tool_errors,
)
from .write_journal import suspend_journaling
from .write_safety import journal_tool
from .writes import ETagConflictError, _create, _delete, _update

ResearchLogObjectType = Literal[
    "person",
    "family",
    "event",
    "place",
    "source",
    "citation",
    "media",
    "repository",
]


APPEND_ATTEMPTS = 3

IdempotencyKey = Annotated[
    str | None,
    Field(
        max_length=128,
        description="Replay-safe key scoped to this tool.",
    ),
]
AutoBackup = Annotated[
    bool | None,
    Field(
        description="Override GRAMPS_MCP_WRITE_AUTO_BACKUP for this call."
    ),
]


async def _append_reference(
    ctx: Context,
    object_type: WritableObjectType,
    handle: str,
    field: str,
    reference: Any,
) -> None:
    """Append a reference without overwriting concurrent list changes.

    The ETag from our read is passed to ``_update`` as ``expected_etag``;
    if the object changed between our read and the update's read, the
    update is retried from a fresh read instead of replacing a concurrent
    append with a stale list.
    """

    path = f"/api/{OBJECT_PATHS[object_type]}/{quote(handle, safe='')}"
    last_error: Exception | None = None
    for _attempt in range(APPEND_ATTEMPTS):
        response = await client(ctx).get_response(path, use_cache=False)
        existing = response.json()
        if not isinstance(existing, dict):
            raise ToolError(f"Could not read {object_type} {handle}")
        etag = response.headers.get("ETag")
        values = list(existing.get(field) or [])
        if reference in values:
            return
        if not etag:
            raise ToolError(
                f"{object_type} {handle} did not return an ETag; cannot "
                "safely append without risking a lost update."
            )
        values.append(reference)
        try:
            await _update(
                ctx,
                object_type,
                handle,
                {field: values},
                merge=True,
                expected_etag=etag,
            )
            return
        except ETagConflictError as exc:
            # Includes a 412 from the final PUT, translated by _update.
            last_error = exc
            continue
        except GrampsApiError as exc:
            # A 412 can also surface from the pre-update read.
            if exc.status_code != 412:
                raise
            last_error = exc
            continue
    if last_error is not None:
        raise last_error
    raise ToolError(f"Could not update {object_type} {handle}")


async def _discard_note(ctx: Context, note_handle: str) -> Exception | None:
    """Best-effort cleanup for a note whose attachment failed.

    Returns the cleanup exception, if any, so callers can surface it
    instead of silently leaving an orphaned note.
    """

    try:
        with suspend_journaling():
            await _delete(ctx, "note", note_handle, confirm=True)
    except Exception as exc:
        return exc
    return None


async def gramps_create_person_with_birth_death(
    ctx: Context,
    given_name: Annotated[str, Field(min_length=1, max_length=200)],
    surname: Annotated[str, Field(min_length=1, max_length=200)],
    gender: Literal["female", "male", "unknown", "other"] = "unknown",
    gramps_id: Annotated[str | None, Field(max_length=64)] = None,
    birth_date: Annotated[
        str | None,
        Field(max_length=100, description="Date text, e.g. '12 Mar 1880'."),
    ] = None,
    birth_place_handle: Handle | None = None,
    death_date: Annotated[
        str | None,
        Field(max_length=100, description="Date text, e.g. '4 Jul 1940'."),
    ] = None,
    death_place_handle: Handle | None = None,
    idempotency_key: IdempotencyKey = None,
    auto_backup: AutoBackup = None,
) -> dict[str, Any]:
    """Create a person and optional birth/death events in one workflow."""

    person_data: dict[str, Any] = {
        "given_name": given_name,
        "surname": surname,
        "gender": gender,
    }
    if gramps_id:
        person_data["gramps_id"] = gramps_id
    person = await _create(ctx, "person", person_data)
    person_handle = person.get("handle")
    if not person_handle:
        raise ToolError("Person creation did not return a handle")

    result: dict[str, Any] = {"person": person}
    event_refs = []
    for kind, date, place_handle in (
        ("Birth", birth_date, birth_place_handle),
        ("Death", death_date, death_place_handle),
    ):
        if not date and not place_handle:
            continue
        event_data: dict[str, Any] = {"type": kind}
        if date:
            event_data["date"] = date
        if place_handle:
            event_data["place"] = place_handle
        event = await _create(ctx, "event", event_data)
        result[f"{kind.lower()}_event"] = event
        if event.get("handle"):
            event_refs.append(
                {
                    "_class": "EventRef",
                    "ref": event["handle"],
                    "role": "Primary",
                }
            )
    if event_refs:
        await _update(
            ctx,
            "person",
            person_handle,
            {"event_ref_list": event_refs},
            merge=True,
        )
    return result


async def gramps_add_event_to_person(
    ctx: Context,
    person_handle: Handle,
    event_type: Annotated[str, Field(min_length=1, max_length=100)],
    date: Annotated[str | None, Field(max_length=100)] = None,
    place_handle: Handle | None = None,
    description: Annotated[str | None, Field(max_length=500)] = None,
    role: Annotated[str, Field(min_length=1, max_length=100)] = "Primary",
    idempotency_key: IdempotencyKey = None,
    auto_backup: AutoBackup = None,
) -> dict[str, Any]:
    """Create an event and attach it to a person."""

    event_data: dict[str, Any] = {"type": event_type}
    if date:
        event_data["date"] = date
    if place_handle:
        event_data["place"] = place_handle
    if description:
        event_data["description"] = description
    event = await _create(ctx, "event", event_data)
    if not event.get("handle"):
        raise ToolError("Event creation did not return a handle")
    await _append_reference(
        ctx,
        "person",
        person_handle,
        "event_ref_list",
        {"_class": "EventRef", "ref": event["handle"], "role": role},
    )
    return {"event": event, "person_handle": person_handle}


async def gramps_link_family(
    ctx: Context,
    father_handle: Handle | None = None,
    mother_handle: Handle | None = None,
    child_handles: list[Handle] | None = None,
    idempotency_key: IdempotencyKey = None,
    auto_backup: AutoBackup = None,
) -> dict[str, Any]:
    """Create a family from parent and child handles."""

    data: dict[str, Any] = {}
    if father_handle:
        data["father_handle"] = father_handle
    if mother_handle:
        data["mother_handle"] = mother_handle
    if child_handles:
        data["child_handles"] = child_handles
    if not data:
        raise ToolError("Provide at least one parent or child handle")
    return {"family": await _create(ctx, "family", data)}


async def gramps_create_source_and_citation(
    ctx: Context,
    title: Annotated[str, Field(min_length=1, max_length=500)],
    author: Annotated[str | None, Field(max_length=300)] = None,
    pubinfo: Annotated[str | None, Field(max_length=500)] = None,
    page: Annotated[str | None, Field(max_length=300)] = None,
    confidence: Annotated[int | None, Field(ge=0, le=4)] = None,
    attach_to_type: WritableObjectType | None = None,
    attach_to_handle: Handle | None = None,
    idempotency_key: IdempotencyKey = None,
    auto_backup: AutoBackup = None,
) -> dict[str, Any]:
    """Create a source and citation, optionally attaching the citation."""

    source_data: dict[str, Any] = {"title": title}
    if author:
        source_data["author"] = author
    if pubinfo:
        source_data["pubinfo"] = pubinfo
    source = await _create(ctx, "source", source_data)
    if not source.get("handle"):
        raise ToolError("Source creation did not return a handle")
    citation_data: dict[str, Any] = {"source_handle": source["handle"]}
    if page:
        citation_data["page"] = page
    if confidence is not None:
        citation_data["confidence"] = confidence
    citation = await _create(ctx, "citation", citation_data)
    if attach_to_type and attach_to_handle:
        if not citation.get("handle"):
            raise ToolError("Citation creation did not return a handle")
        await _append_reference(
            ctx,
            attach_to_type,
            attach_to_handle,
            "citation_list",
            citation["handle"],
        )
    return {"source": source, "citation": citation}


async def gramps_attach_note(
    ctx: Context,
    object_type: WritableObjectType,
    handle: Handle,
    text: Annotated[str, Field(min_length=1, max_length=10000)],
    note_type: Annotated[str, Field(min_length=1, max_length=100)] = "Research",
    idempotency_key: IdempotencyKey = None,
    auto_backup: AutoBackup = None,
) -> dict[str, Any]:
    """Create a note and attach it to any object."""

    note = await _create(ctx, "note", {"text": text, "type": note_type})
    if not note.get("handle"):
        raise ToolError("Note creation did not return a handle")
    try:
        await _append_reference(
            ctx, object_type, handle, "note_list", note["handle"]
        )
    except Exception as exc:
        cleanup_error = await _discard_note(ctx, note["handle"])
        if cleanup_error is not None:
            raise ToolError(
                f"{exc}; additionally failed to delete orphaned note "
                f"{note['handle']}: {cleanup_error}"
            ) from exc
        raise
    return {"note": note, "object_type": object_type, "handle": handle}


async def gramps_attach_media(
    ctx: Context,
    object_type: WritableObjectType,
    handle: Handle,
    media_handle: Handle,
    idempotency_key: IdempotencyKey = None,
    auto_backup: AutoBackup = None,
) -> dict[str, Any]:
    """Attach an existing media object to any object."""

    await _append_reference(
        ctx,
        object_type,
        handle,
        "media_list",
        {"_class": "MediaRef", "ref": media_handle},
    )
    return {
        "object_type": object_type,
        "handle": handle,
        "media_handle": media_handle,
    }


async def gramps_add_research_log_entry(
    ctx: Context,
    object_type: ResearchLogObjectType,
    handle: Handle,
    objective: Annotated[str, Field(min_length=1, max_length=1000)],
    result: ResearchResult,
    findings: Annotated[str | None, Field(max_length=10000)] = None,
    conclusion: Annotated[str | None, Field(max_length=10000)] = None,
    next_steps: (
        list[Annotated[str, Field(min_length=1, max_length=500)]] | None
    ) = None,
    repository_handle: Handle | None = None,
    source_handle: Handle | None = None,
    citation_handle: Handle | None = None,
    search_date: Annotated[str | None, Field(max_length=100)] = None,
    search_location: Annotated[str | None, Field(max_length=200)] = None,
    query: Annotated[str | None, Field(max_length=500)] = None,
    researcher: Annotated[str | None, Field(max_length=200)] = None,
    tags: (
        list[Annotated[str, Field(min_length=1, max_length=100)]] | None
    ) = None,
    note_type: Annotated[str, Field(min_length=1, max_length=100)] = "Research",
    dry_run: bool = False,
    idempotency_key: IdempotencyKey = None,
    auto_backup: AutoBackup = None,
) -> dict[str, Any]:
    """Create a structured research-log note and attach it to an object.

    The note contains a human-readable header and a marked JSON payload
    that ``gramps_get_research_log`` can read back. Source, citation, and
    repository handles are validated before anything is written.
    """

    target_path = (
        f"/api/{OBJECT_PATHS[object_type]}/{quote(handle, safe='')}"
    )
    target = await client(ctx).get_json(target_path, params={"strip": "true"})
    if not isinstance(target, dict):
        raise ToolError(f"Could not read {object_type} {handle}")

    repository_name = None
    if repository_handle:
        repository = await client(ctx).get_json(
            f"/api/repositories/{quote(repository_handle, safe='')}",
            params={"strip": "true"},
        )
        if not isinstance(repository, dict):
            raise ToolError(f"Could not read repository {repository_handle}")
        repository_name = repository.get("name")

    source_title = None
    if source_handle:
        source = await client(ctx).get_json(
            f"/api/sources/{quote(source_handle, safe='')}",
            params={"strip": "true"},
        )
        if not isinstance(source, dict):
            raise ToolError(f"Could not read source {source_handle}")
        source_title = source.get("title")

    citation_page = None
    citation_confidence = None
    if citation_handle:
        citation = await client(ctx).get_json(
            f"/api/citations/{quote(citation_handle, safe='')}",
            params={"strip": "true"},
        )
        if not isinstance(citation, dict):
            raise ToolError(f"Could not read citation {citation_handle}")
        citation_source = citation.get("source_handle")
        if source_handle and citation_source != source_handle:
            raise ToolError(
                f"Citation {citation_handle} does not reference source "
                f"{source_handle}"
            )
        if not source_handle and citation_source:
            source = await client(ctx).get_json(
                f"/api/sources/{quote(citation_source, safe='')}",
                params={"strip": "true"},
            )
            if not isinstance(source, dict):
                raise ToolError(f"Could not read source {citation_source}")
            source_handle = citation_source
            source_title = source.get("title")
        citation_page = citation.get("page")
        citation_confidence = citation.get("confidence")

    entry = build_entry(
        objective=objective,
        result=result,
        findings=findings,
        conclusion=conclusion,
        next_steps=next_steps,
        researcher=researcher,
        search_date=search_date,
        search_location=search_location,
        query=query,
        repository_handle=repository_handle,
        repository_name=repository_name,
        source_handle=source_handle,
        source_title=source_title,
        citation_handle=citation_handle,
        citation_page=citation_page,
        citation_confidence=citation_confidence,
        tags=tags,
    )
    text = render_entry(entry)
    if dry_run:
        return {
            "dry_run": True,
            "object_type": object_type,
            "handle": handle,
            "entry": entry,
            "text": text,
        }
    note = await _create(ctx, "note", {"text": text, "type": note_type})
    note_handle = note.get("handle")
    if not note_handle:
        raise ToolError("Note creation did not return a handle")
    try:
        await _append_reference(
            ctx, object_type, handle, "note_list", note_handle
        )
    except Exception as exc:
        cleanup_error = await _discard_note(ctx, note_handle)
        if cleanup_error is not None:
            raise ToolError(
                f"{exc}; additionally failed to delete orphaned note "
                f"{note_handle}: {cleanup_error}"
            ) from exc
        raise
    return {
        "dry_run": False,
        "object_type": object_type,
        "handle": handle,
        "note": note,
        "entry": entry,
        "text": text,
    }


WORKFLOW_TOOLS = [
    gramps_create_person_with_birth_death,
    gramps_add_event_to_person,
    gramps_link_family,
    gramps_create_source_and_citation,
    gramps_attach_note,
    gramps_attach_media,
    gramps_add_research_log_entry,
]
WORKFLOW_TOOL_NAMES = {func.__name__ for func in WORKFLOW_TOOLS}

WORKFLOW_TITLES = {
    "gramps_create_person_with_birth_death": "Create a person with vital events",
    "gramps_add_event_to_person": "Create and attach an event",
    "gramps_link_family": "Create a family",
    "gramps_create_source_and_citation": "Create a source and citation",
    "gramps_attach_note": "Create and attach a note",
    "gramps_attach_media": "Attach media to an object",
    "gramps_add_research_log_entry": "Add a research log entry",
}


def register_workflow_tools(
    mcp: MCPServer,
    *,
    toolsets: frozenset[str] = frozenset({"all"}),
    admin_enabled: bool = False,
    extra_write_names: frozenset[str] = frozenset(),
) -> None:
    for func in WORKFLOW_TOOLS:
        if not tool_enabled(
            func.__name__,
            toolsets=toolsets,
            writes_enabled=True,
            admin_enabled=admin_enabled,
            extra_write_names=set(extra_write_names),
        ):
            continue
        annotations = UPDATE if func.__name__ == "gramps_attach_media" else WRITE
        journaled = journal_tool(origin="workflow")(func)
        mcp.tool(
            name=func.__name__,
            title=WORKFLOW_TITLES[func.__name__],
            description=compose_description(
                func.__name__, func.__doc__
            ),
            annotations=annotations,
        )(audit_tool(tool_errors(journaled)))

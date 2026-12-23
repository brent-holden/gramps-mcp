from __future__ import annotations

from typing import Annotated, Any, Literal
from urllib.parse import quote

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from .audit import audit_tool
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
from .writes import _create, _update


async def _append_reference(
    ctx: Context,
    object_type: WritableObjectType,
    handle: str,
    field: str,
    reference: Any,
) -> None:
    path = f"/api/{OBJECT_PATHS[object_type]}/{quote(handle, safe='')}"
    existing = await client(ctx).get_json(path)
    if not isinstance(existing, dict):
        raise ToolError(f"Could not read {object_type} {handle}")
    values = list(existing.get(field) or [])
    if reference not in values:
        values.append(reference)
    await _update(ctx, object_type, handle, {field: values}, merge=True)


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
) -> dict[str, Any]:
    """Create a note and attach it to any object."""

    note = await _create(ctx, "note", {"text": text, "type": note_type})
    if not note.get("handle"):
        raise ToolError("Note creation did not return a handle")
    await _append_reference(ctx, object_type, handle, "note_list", note["handle"])
    return {"note": note, "object_type": object_type, "handle": handle}


async def gramps_attach_media(
    ctx: Context,
    object_type: WritableObjectType,
    handle: Handle,
    media_handle: Handle,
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


WORKFLOW_TOOLS = [
    gramps_create_person_with_birth_death,
    gramps_add_event_to_person,
    gramps_link_family,
    gramps_create_source_and_citation,
    gramps_attach_note,
    gramps_attach_media,
]
WORKFLOW_TOOL_NAMES = {func.__name__ for func in WORKFLOW_TOOLS}

WORKFLOW_TITLES = {
    "gramps_create_person_with_birth_death": "Create a person with vital events",
    "gramps_add_event_to_person": "Create and attach an event",
    "gramps_link_family": "Create a family",
    "gramps_create_source_and_citation": "Create a source and citation",
    "gramps_attach_note": "Create and attach a note",
    "gramps_attach_media": "Attach media to an object",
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
        mcp.tool(
            name=func.__name__,
            title=WORKFLOW_TITLES[func.__name__],
            description=func.__doc__,
            annotations=annotations,
        )(audit_tool(tool_errors(func)))

from __future__ import annotations

import argparse
import base64
import json
import logging
import os
import sys
from contextlib import asynccontextmanager
from copy import deepcopy
from typing import Annotated, Any, Literal
from urllib.parse import quote

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field
from starlette.responses import JSONResponse

from . import __version__
from .client import GrampsClient
from .evidence import EVIDENCE_TITLES, EVIDENCE_TOOLS
from .extras_read import EXTRA_READ_TITLES, EXTRA_READ_TOOLS
from .extras_write import EXTRA_WRITE_TOOL_NAMES
from .quality import QUALITY_TITLES, QUALITY_TOOLS
from .resources import register_resources
from .review import register_review_tools
from .semantic import SEMANTIC_TITLES, SEMANTIC_TOOLS
from .shared import LOCAL_INDEX
from .formatting import summarize_items, summarize_object
from .extras_write import register_extra_write_tools
from .config import load_settings, writes_enabled
from .shared import (
    CLASS_NAMES,
    GRAMPS_ID_TYPES,
    OBJECT_PATHS,
    PROFILE_TYPES,
    READ_ONLY,
    SORT_TYPES,
    Extend,
    GrampsId,
    Handle,
    ObjectType,
    Page,
    PageSize,
    Profile,
    QueryText,
    SearchType,
    Sort,
    client,
    pagination,
    settings,
    tool_errors,
)
from .toolsets import tool_enabled
from .workflows import WORKFLOW_TOOL_NAMES, register_workflow_tools
from .writes import register_write_tools

MAX_REPORT_BYTES = 5 * 1024 * 1024


def _make_lifespan(writes: bool, admin: bool, toolsets: frozenset[str]):
    @asynccontextmanager
    async def lifespan(_server: MCPServer):
        settings = load_settings()
        gramps = GrampsClient(settings)
        try:
            yield {
                "client": gramps,
                "settings": settings,
                "server_config": {
                    "writes_enabled": writes,
                    "admin_enabled": admin,
                    "toolsets": sorted(toolsets),
                },
            }
        finally:
            await gramps.aclose()

    return lifespan


@asynccontextmanager
async def lifespan(_server: MCPServer):
    settings = load_settings()
    gramps = GrampsClient(settings)
    try:
        yield {"client": gramps, "settings": settings}
    finally:
        await gramps.aclose()


async def gramps_search(
    ctx: Context,
    query: QueryText,
    types: list[SearchType] | None = None,
    page: Page = 1,
    pagesize: PageSize = 20,
    profile: Profile = "self",
    sort: Sort | None = None,
    concise: bool = False,
) -> dict[str, Any]:
    """Full-text search across people, families, events, places, sources, and more."""

    params: dict[str, Any] = {
        "query": query,
        "page": page,
        "pagesize": pagesize,
        "profile": profile,
        "strip": "true",
    }
    if types:
        params["type"] = ",".join(types)
    if sort:
        params["sort"] = sort
    payload = await client(ctx).get_list("/api/search/", params=params)
    result = {"query": query, **pagination(page, pagesize, payload)}
    if concise:
        result["items"] = summarize_items(
            types[0] if types and len(types) == 1 else "object",
            result["items"],
        )
    return result


async def gramps_list(
    ctx: Context,
    object_type: ObjectType,
    page: Page = 1,
    pagesize: PageSize = 50,
    sort: Sort | None = None,
    profile: Profile | None = "self",
    gramps_id: GrampsId | None = None,
    concise: bool = False,
) -> dict[str, Any]:
    """List one type of Gramps object with pagination and optional filtering."""

    params: dict[str, Any] = {
        "page": page,
        "pagesize": pagesize,
        "strip": "true",
    }
    if sort and object_type in SORT_TYPES:
        params["sort"] = sort
    if profile and object_type in PROFILE_TYPES:
        params["profile"] = profile
    if gramps_id and object_type in GRAMPS_ID_TYPES:
        params["gramps_id"] = gramps_id
    payload = await client(ctx).get_list(
        f"/api/{OBJECT_PATHS[object_type]}/", params=params
    )
    result = {
        "object_type": object_type,
        **pagination(page, pagesize, payload),
    }
    if concise:
        result["items"] = summarize_items(object_type, result["items"])
    return result


async def gramps_get(
    ctx: Context,
    object_type: ObjectType,
    handle: Handle,
    profile: Profile | None = "self",
    extend: Extend | None = None,
    backlinks: bool = False,
    concise: bool = False,
) -> dict[str, Any]:
    """Fetch one Gramps object by the handle returned from search or list."""

    params: dict[str, Any] = {"strip": "true"}
    if object_type in PROFILE_TYPES:
        if profile:
            params["profile"] = profile
        if extend:
            params["extend"] = extend
    if backlinks:
        params["backlinks"] = "true"
    path = f"/api/{OBJECT_PATHS[object_type]}/{quote(handle, safe='')}"
    payload = await client(ctx).get_json(path, params=params)
    if concise and isinstance(payload, dict):
        return summarize_object(object_type, payload)
    return payload


async def gramps_get_relationship(
    ctx: Context,
    handle1: Handle,
    handle2: Handle,
    depth: Annotated[int, Field(ge=2, le=20)] = 15,
    all_paths: bool = False,
) -> dict[str, Any]:
    """Find the direct relationship, or all relationships, between two people."""

    suffix = "/all" if all_paths else ""
    path = (
        f"/api/relations/{quote(handle1, safe='')}/"
        f"{quote(handle2, safe='')}{suffix}"
    )
    payload = await client(ctx).get_json(path, params={"depth": depth})
    return {"handle1": handle1, "handle2": handle2, "result": payload}


async def gramps_get_relationship_paths(
    ctx: Context,
    handle1: Handle,
    handle2: Handle,
    depth: Annotated[int, Field(ge=1, le=15)] = 10,
    max_paths: Annotated[int, Field(ge=1, le=50)] = 5,
    blood_only: bool = False,
) -> dict[str, Any]:
    """Find chains of family links between two people, shortest first.

    Each step names the person, the link to the previous person, and the
    relationship to the first person. Use this when a single relationship
    label is not enough.
    """

    path = (
        f"/api/relations/{quote(handle1, safe='')}/"
        f"{quote(handle2, safe='')}/paths"
    )
    payload = await client(ctx).get_json(
        path,
        params={
            "depth": depth,
            "max": max_paths,
            "blood_only": str(blood_only).lower(),
        },
    )
    return {"handle1": handle1, "handle2": handle2, "paths": payload}


async def gramps_get_person_timeline(
    ctx: Context,
    handle: Handle,
    ancestors: Annotated[
        int,
        Field(
            ge=1,
            le=5,
            description="Generations of ancestors whose events to include (1-5).",
        ),
    ] = 1,
    offspring: Annotated[
        int,
        Field(
            ge=1,
            le=5,
            description="Generations of descendants whose events to include (1-5).",
        ),
    ] = 1,
    dates: Annotated[
        str | None,
        Field(
            max_length=64,
            description="Date range: -y/m/d, y/m/d-, or y/m/d-y/m/d.",
        ),
    ] = None,
    events: Annotated[
        str | None,
        Field(max_length=300, description="Comma-delimited event type names."),
    ] = None,
    event_classes: Annotated[
        str | None,
        Field(max_length=200, description="Comma-delimited event categories."),
    ] = None,
    discard_empty: bool = True,
    ratings: bool = False,
    page: Page = 1,
    pagesize: PageSize = 50,
) -> dict[str, Any]:
    """Get a person's timeline plus events of 1-5 generations of relatives.

    Gramps Web always includes at least one generation of ancestors and
    descendants; 0 is not accepted for either.
    """

    params: dict[str, Any] = {
        "ancestors": ancestors,
        "offspring": offspring,
        "discard_empty": str(discard_empty).lower(),
        "ratings": str(ratings).lower(),
        "page": page,
        "pagesize": pagesize,
        "strip": "true",
    }
    if dates:
        params["dates"] = dates
    if events:
        params["events"] = events
    if event_classes:
        params["event_classes"] = event_classes
    payload = await client(ctx).get_list(
        f"/api/people/{quote(handle, safe='')}/timeline", params=params
    )
    return {"handle": handle, **pagination(page, pagesize, payload)}


async def gramps_get_family_timeline(
    ctx: Context,
    handle: Handle,
    dates: Annotated[
        str | None,
        Field(
            max_length=64,
            description="Date range: -y/m/d, y/m/d-, or y/m/d-y/m/d.",
        ),
    ] = None,
    events: Annotated[
        str | None,
        Field(max_length=300, description="Comma-delimited event type names."),
    ] = None,
    event_classes: Annotated[
        str | None,
        Field(max_length=200, description="Comma-delimited event categories."),
    ] = None,
    discard_empty: bool = True,
    ratings: bool = False,
    page: Page = 1,
    pagesize: PageSize = 50,
) -> dict[str, Any]:
    """Get a combined timeline for the members of a family."""

    params: dict[str, Any] = {
        "discard_empty": str(discard_empty).lower(),
        "ratings": str(ratings).lower(),
        "page": page,
        "pagesize": pagesize,
        "strip": "true",
    }
    if dates:
        params["dates"] = dates
    if events:
        params["events"] = events
    if event_classes:
        params["event_classes"] = event_classes
    payload = await client(ctx).get_list(
        f"/api/families/{quote(handle, safe='')}/timeline", params=params
    )
    return {"handle": handle, **pagination(page, pagesize, payload)}


async def gramps_get_event_span(
    ctx: Context,
    handle1: Handle,
    handle2: Handle,
    as_age: bool = False,
    precision: Annotated[int, Field(ge=1, le=3)] = 2,
) -> dict[str, Any]:
    """Get the elapsed time between two events, optionally as an age."""

    path = f"/api/events/{quote(handle1, safe='')}/span/{quote(handle2, safe='')}"
    return await client(ctx).get_json(
        path,
        params={"as_age": str(as_age).lower(), "precision": precision},
    )


async def _people_by_rule(
    ctx: Context,
    rule_name: str,
    gramps_id: str,
    generations: int,
    page: int,
    pagesize: int,
    profile: str,
    concise: bool = False,
) -> dict[str, Any]:
    rules = {
        "function": "and",
        "rules": [
            {"name": rule_name, "values": [gramps_id, str(generations + 1)]}
        ],
    }
    payload = await client(ctx).get_list(
        "/api/people/",
        params={
            "rules": json.dumps(rules, separators=(",", ":")),
            "page": page,
            "pagesize": pagesize,
            "profile": profile,
            "strip": "true",
        },
    )
    result = {
        "gramps_id": gramps_id,
        "generations": generations,
        **pagination(page, pagesize, payload),
    }
    if concise:
        result["items"] = summarize_items("person", result["items"])
    return result


async def gramps_get_ancestors(
    ctx: Context,
    gramps_id: GrampsId,
    generations: Annotated[int, Field(ge=1, le=20)] = 5,
    page: Page = 1,
    pagesize: PageSize = 50,
    profile: Profile = "self",
    concise: bool = False,
) -> dict[str, Any]:
    """List a person's ancestors, including the anchor person.

    Uses Gramps' ancestor filter directly, so the result is structured JSON
    rather than a generated report. Use `gramps_generate_report` with
    `ancestor_report` when a formatted Ahnentafel report is wanted.
    """

    return await _people_by_rule(
        ctx,
        "IsLessThanNthGenerationAncestorOf",
        gramps_id,
        generations,
        page,
        pagesize,
        profile,
        concise,
    )


async def gramps_get_descendants(
    ctx: Context,
    gramps_id: GrampsId,
    generations: Annotated[int, Field(ge=1, le=20)] = 5,
    page: Page = 1,
    pagesize: PageSize = 50,
    profile: Profile = "self",
    concise: bool = False,
) -> dict[str, Any]:
    """List a person's descendants, including the anchor person.

    Uses Gramps' descendant filter directly, so the result is structured JSON
    rather than a generated report.
    """

    return await _people_by_rule(
        ctx,
        "IsLessThanNthGenerationDescendantOf",
        gramps_id,
        generations,
        page,
        pagesize,
        profile,
        concise,
    )


async def gramps_get_common_ancestors(
    ctx: Context,
    gramps_id: GrampsId,
    page: Page = 1,
    pagesize: PageSize = 50,
    profile: Profile = "self",
    concise: bool = False,
) -> dict[str, Any]:
    """List people who share at least one ancestor with the given person."""

    rules = {
        "function": "and",
        "rules": [{"name": "HasCommonAncestorWith", "values": [gramps_id]}],
    }
    payload = await client(ctx).get_list(
        "/api/people/",
        params={
            "rules": json.dumps(rules, separators=(",", ":")),
            "page": page,
            "pagesize": pagesize,
            "profile": profile,
            "strip": "true",
        },
    )
    result = {
        "gramps_id": gramps_id,
        **pagination(page, pagesize, payload),
    }
    if concise:
        result["items"] = summarize_items("person", result["items"])
    return result


def _query_body(
    where_expr: str | None,
    select: list[str] | None,
    order_by: list[str] | None,
    env: dict[str, Any] | None,
    limit: int,
    after: str | None,
    count: bool,
    locale: str | None,
) -> dict[str, Any]:
    body: dict[str, Any] = {"limit": limit}
    if where_expr:
        body["where_expr"] = where_expr
    if select:
        body["select"] = select
    if order_by:
        body["order_by"] = order_by
    if env:
        body["env"] = env
    if after:
        body["after"] = after
    if count:
        body["count"] = True
    if locale:
        body["locale"] = locale
    return body


async def gramps_query(
    ctx: Context,
    object_type: ObjectType,
    where_expr: Annotated[str, Field(min_length=1, max_length=4000)] | None = None,
    select: list[Annotated[str, Field(min_length=1, max_length=200)]] | None = None,
    order_by: list[Annotated[str, Field(min_length=1, max_length=200)]] | None = None,
    env: dict[str, Any] | None = None,
    limit: Annotated[int, Field(ge=1, le=1000)] = 50,
    after: Annotated[str, Field(min_length=1, max_length=200)] | None = None,
    count: bool = False,
    locale: Annotated[str | None, Field(min_length=1, max_length=5)] = None,
) -> dict[str, Any]:
    """Run Gramps' structured query language against any object type.

    Use `where_expr` for filters, `select` for returned columns, and `after`
    with the previous response's `next_after` cursor to paginate. Example:
    `where_expr="gender == Person.MALE and surname == 'Smith'"`.
    """

    body = _query_body(
        where_expr, select, order_by, env, limit, after, count, locale
    )
    return await client(ctx).post_json(
        f"/api/{OBJECT_PATHS[object_type]}/query/", json=body
    )


async def gramps_query_people(
    ctx: Context,
    where_expr: Annotated[str, Field(min_length=1, max_length=4000)] | None = None,
    select: list[Annotated[str, Field(min_length=1, max_length=200)]] | None = None,
    order_by: list[Annotated[str, Field(min_length=1, max_length=200)]] | None = None,
    limit: Annotated[int, Field(ge=1, le=200)] = 50,
    after: Annotated[str, Field(min_length=1, max_length=200)] | None = None,
    count: bool = False,
) -> dict[str, Any]:
    """Run Gramps' structured query language against people.

    This is the person-specific form of `gramps_query`, kept for convenience.
    """

    body = _query_body(
        where_expr, select, order_by, None, limit, after, count, None
    )
    return await client(ctx).post_json("/api/people/query/", json=body)


async def gramps_filter(
    ctx: Context,
    object_type: ObjectType,
    rules: Annotated[
        dict[str, Any],
        Field(
            description=(
                'Gramps filter JSON: {"function": "and"|"or"|"one", '
                '"invert": bool, "rules": [{"name": str, "values": [...]}]}.'
            )
        ),
    ],
    page: Page = 1,
    pagesize: PageSize = 50,
    profile: Profile | None = "self",
    sort: Sort | None = None,
) -> dict[str, Any]:
    """Filter any object type with Gramps' native filter-rule JSON."""

    if rules.get("function") not in {"and", "or", "one"}:
        raise ToolError('rules.function must be "and", "or", or "one"')
    if not isinstance(rules.get("rules"), list):
        raise ToolError("rules.rules must be a list of filter rules")
    params: dict[str, Any] = {
        "rules": json.dumps(rules, separators=(",", ":")),
        "page": page,
        "pagesize": pagesize,
        "strip": "true",
    }
    if profile and object_type in PROFILE_TYPES:
        params["profile"] = profile
    if sort and object_type in SORT_TYPES:
        params["sort"] = sort
    payload = await client(ctx).get_list(
        f"/api/{OBJECT_PATHS[object_type]}/", params=params
    )
    return {
        "object_type": object_type,
        **pagination(page, pagesize, payload),
    }


async def gramps_get_recent_changes(
    ctx: Context,
    page: Page = 1,
    pagesize: PageSize = 20,
    sort: Literal["id", "-id"] = "-id",
    old: bool = False,
    new: bool = False,
    before: Annotated[float | None, Field(gt=0)] = None,
    after: Annotated[float | None, Field(gt=0)] = None,
    user: list[Annotated[str, Field(min_length=1, max_length=100)]] | None = None,
) -> dict[str, Any]:
    """List recent transactions, newest first by default."""

    params: dict[str, Any] = {
        "page": page,
        "pagesize": pagesize,
        "sort": sort,
        "old": str(old).lower(),
        "new": str(new).lower(),
    }
    if before is not None:
        params["before"] = before
    if after is not None:
        params["after"] = after
    if user:
        params["user"] = ",".join(user)
    payload = await client(ctx).get_list(
        "/api/transactions/history/", params=params
    )
    return pagination(page, pagesize, payload)


async def gramps_get_object_history(
    ctx: Context,
    object_type: ObjectType,
    handle: Handle,
    page: Page = 1,
    pagesize: PageSize = 20,
    sort: Literal["id", "-id"] = "-id",
    old: bool = False,
    new: bool = False,
    change_type: list[Literal["add", "update", "delete"]] | None = None,
    user: list[Annotated[str, Field(min_length=1, max_length=100)]] | None = None,
) -> dict[str, Any]:
    """List the transaction history for one object."""

    params: dict[str, Any] = {
        "page": page,
        "pagesize": pagesize,
        "sort": sort,
        "old": str(old).lower(),
        "new": str(new).lower(),
    }
    if change_type:
        params["change_type"] = ",".join(change_type)
    if user:
        params["user"] = ",".join(user)
    class_name = CLASS_NAMES[object_type]
    payload = await client(ctx).get_list(
        f"/api/transactions/history/objects/{class_name}/{quote(handle, safe='')}",
        params=params,
    )
    return {
        "object_type": object_type,
        "handle": handle,
        **pagination(page, pagesize, payload),
    }


async def gramps_get_tree_stats(ctx: Context) -> dict[str, Any]:
    """Get object counts and version information for the active tree."""

    metadata = await client(ctx).get_json(
        "/api/metadata/", params={"surnames": "false"}
    )
    return {
        "database": metadata.get("database"),
        "object_counts": metadata.get("object_counts"),
        "gramps_version": (metadata.get("gramps") or {}).get("version"),
        "api_version": (metadata.get("gramps_webapi") or {}).get("version"),
        "default_person": metadata.get("default_person"),
    }


async def gramps_get_types(
    ctx: Context,
    scope: Literal["all", "default", "custom"] = "all",
    datatype: Annotated[
        str | None,
        Field(
            min_length=1,
            max_length=64,
            pattern=r"^[a-z_]+$",
            description="A type collection such as event_types or place_types.",
        ),
    ] = None,
    include_map: bool = False,
) -> dict[str, Any]:
    """List Gramps' default and custom type vocabularies."""

    if datatype and include_map and scope in {"all", "default"}:
        payload = await client(ctx).get_json(
            f"/api/types/default/{datatype}/map"
        )
        return {"scope": "default", "datatype": datatype, "map": payload}
    if datatype:
        if scope == "all":
            payload = await client(ctx).get_json("/api/types/")
            if not isinstance(payload, dict):
                return {"scope": scope, "datatype": datatype, "types": payload}
            return {
                "datatype": datatype,
                "default": (payload.get("default") or {}).get(datatype),
                "custom": (payload.get("custom") or {}).get(datatype),
            }
        payload = await client(ctx).get_json(f"/api/types/{scope}/{datatype}")
        return {"scope": scope, "datatype": datatype, "types": payload}
    if scope == "default":
        return {"scope": scope, "types": await client(ctx).get_json("/api/types/default/")}
    if scope == "custom":
        return {"scope": scope, "types": await client(ctx).get_json("/api/types/custom/")}
    return await client(ctx).get_json("/api/types/")


async def gramps_list_reports(
    ctx: Context,
    include_help: bool = False,
) -> dict[str, Any]:
    """List available Gramps reports and their option schemas."""

    payload = await client(ctx).get_json(
        "/api/reports/",
        params={"include_help": str(include_help).lower()},
    )
    return {"reports": payload}


async def gramps_generate_report(
    ctx: Context,
    report_id: Annotated[
        str,
        Field(
            min_length=1,
            max_length=80,
            pattern=r"^[a-z0-9_]+$",
            description="Report ID from gramps_list_reports, e.g. ancestor_report.",
        ),
    ],
    output_format: Literal["txt", "html", "tex", "pdf", "odt", "rtf", "ps"] = "txt",
    person_gramps_id: GrampsId | None = None,
    generations: Annotated[int | None, Field(ge=1, le=20)] = None,
    options: Annotated[
        dict[str, Any] | None,
        Field(
            description=(
                "Additional report options from options_help. Do not set 'of'; "
                "the server chooses the output file."
            )
        ),
    ] = None,
    background: Annotated[
        bool,
        Field(description="Start a background report task instead of waiting."),
    ] = False,
) -> dict[str, Any]:
    """Generate a Gramps report and return its content.

    Text formats are returned as UTF-8. Binary formats are base64-encoded.
    Reports are capped at 5 MiB. Use gramps_list_reports to discover IDs and
    options.
    """

    report_options = deepcopy(options or {})
    report_options.pop("of", None)
    report_options["off"] = output_format
    if person_gramps_id:
        report_options["pid"] = person_gramps_id
    if generations is not None:
        if report_id == "ancestor_report":
            report_options["maxgen"] = generations
        elif report_id in {
            "det_ancestor_report",
            "descend_report",
            "det_descendant_report",
        }:
            report_options["gen"] = generations
    # The report API validates every option as a string. Booleans use
    # Python's spelling; list-like options are space-delimited.
    for key, value in list(report_options.items()):
        if isinstance(value, bool):
            report_options[key] = "True" if value else "False"
        elif isinstance(value, (list, tuple)):
            report_options[key] = " ".join(str(item) for item in value)
        elif isinstance(value, dict):
            report_options[key] = json.dumps(value, separators=(",", ":"))
        elif not isinstance(value, str):
            report_options[key] = str(value)
    if background:
        payload = await client(ctx).post_json(
            f"/api/reports/{quote(report_id, safe='')}/file",
            params={"options": json.dumps(report_options, separators=(",", ":"))},
        )
        return {"report_id": report_id, "task": payload}
    response = await client(ctx).get_response(
        f"/api/reports/{quote(report_id, safe='')}/file",
        params={"options": json.dumps(report_options, separators=(",", ":"))},
    )
    content = response.content
    if len(content) > MAX_REPORT_BYTES:
        raise ToolError(
            f"Report is {len(content)} bytes; the limit is {MAX_REPORT_BYTES}."
        )
    mime_type = response.headers.get("Content-Type", "application/octet-stream")
    mime_type = mime_type.split(";", 1)[0].strip()
    is_text = output_format in {"txt", "html", "tex"} or mime_type.startswith(
        "text/"
    )
    return {
        "report_id": report_id,
        "format": output_format,
        "mime_type": mime_type,
        "size": len(content),
        "encoding": "utf-8" if is_text else "base64",
        "content": content.decode("utf-8", errors="replace")
        if is_text
        else base64.b64encode(content).decode("ascii"),
    }


async def gramps_get_dna_matches(
    ctx: Context,
    handle: Handle,
    raw: bool = False,
) -> dict[str, Any]:
    """Get DNA matches and segments for a person."""

    payload = await client(ctx).get_json(
        f"/api/people/{quote(handle, safe='')}/dna/matches",
        params={"raw": str(raw).lower()},
    )
    return {"handle": handle, "matches": payload}


async def gramps_get_living(
    ctx: Context,
    handle: Handle,
    include_dates: bool = False,
) -> dict[str, Any]:
    """Estimate whether a person is living, optionally with date ranges."""

    suffix = "/dates" if include_dates else ""
    payload = await client(ctx).get_json(
        f"/api/living/{quote(handle, safe='')}{suffix}"
    )
    return {"handle": handle, "result": payload}


async def gramps_get_capabilities(ctx: Context) -> dict[str, Any]:
    """Report server version, enabled toolsets, and write/admin gates."""

    config = ctx.request_context.lifespan_context.get("server_config", {})
    runtime = settings(ctx)
    return {
        "server_version": __version__,
        "writes_enabled": bool(config.get("writes_enabled")),
        "admin_enabled": bool(config.get("admin_enabled")),
        "toolsets": config.get("toolsets", []),
        "review": {
            "directory": str(runtime.review_dir),
            "actor": runtime.review_actor,
        },
    }


READ_TOOL_TITLES = {
    "gramps_search": "Search the family tree",
    "gramps_list": "List Gramps objects",
    "gramps_get": "Get a Gramps object",
    "gramps_get_relationship": "Find a relationship",
    "gramps_get_relationship_paths": "Find relationship paths",
    "gramps_get_person_timeline": "Get a person's timeline",
    "gramps_get_family_timeline": "Get a family timeline",
    "gramps_get_event_span": "Get time between events",
    "gramps_get_ancestors": "List ancestors",
    "gramps_get_descendants": "List descendants",
    "gramps_get_common_ancestors": "Find shared ancestors",
    "gramps_query": "Run a structured query",
    "gramps_query_people": "Run a structured people query",
    "gramps_filter": "Filter Gramps objects",
    "gramps_get_recent_changes": "Get recent changes",
    "gramps_get_object_history": "Get an object's history",
    "gramps_get_tree_stats": "Get tree statistics",
    "gramps_get_types": "List Gramps types",
    "gramps_list_reports": "List Gramps reports",
    "gramps_generate_report": "Generate a Gramps report",
    "gramps_get_dna_matches": "Get DNA matches",
    "gramps_get_living": "Estimate living status",
}
READ_TOOL_TITLES.update(EXTRA_READ_TITLES)
READ_TOOL_TITLES.update(QUALITY_TITLES)
READ_TOOL_TITLES.update(EVIDENCE_TITLES)
READ_TOOL_TITLES["gramps_get_capabilities"] = "Get server capabilities"

READ_TOOLS = [
    gramps_search,
    gramps_list,
    gramps_get,
    gramps_get_relationship,
    gramps_get_relationship_paths,
    gramps_get_person_timeline,
    gramps_get_family_timeline,
    gramps_get_event_span,
    gramps_get_ancestors,
    gramps_get_descendants,
    gramps_get_common_ancestors,
    gramps_query,
    gramps_query_people,
    gramps_filter,
    gramps_get_recent_changes,
    gramps_get_object_history,
    gramps_get_tree_stats,
    gramps_get_types,
    gramps_list_reports,
    gramps_generate_report,
    gramps_get_dna_matches,
    gramps_get_living,
    gramps_get_capabilities,
]
READ_TOOLS.extend(EXTRA_READ_TOOLS)
READ_TOOLS.extend(QUALITY_TOOLS)
READ_TOOLS.extend(EVIDENCE_TOOLS)
READ_TOOLS.extend(SEMANTIC_TOOLS)
READ_TOOL_TITLES.update(SEMANTIC_TITLES)


def _read_tool_annotations(name: str):
    return LOCAL_INDEX if name == "gramps_semantic_index" else READ_ONLY


def register_read_tools(mcp: MCPServer) -> None:
    for func in READ_TOOLS:
        mcp.tool(
            name=func.__name__,
            title=READ_TOOL_TITLES[func.__name__],
            description=func.__doc__,
            annotations=_read_tool_annotations(func.__name__),
        )(tool_errors(func))


def build_server(
    enable_writes: bool | None = None,
    *,
    enable_admin: bool | None = None,
    toolsets: frozenset[str] | None = None,
    http_token: str | None = None,
    http_issuer_url: str | None = None,
    http_resource_url: str | None = None,
) -> MCPServer:
    """Build a server with configurable toolsets and write/admin gates."""

    from .config import admin_enabled as configured_admin
    from .config import enabled_toolsets, http_auth_config

    writes = enable_writes if enable_writes is not None else writes_enabled()
    admin = enable_admin if enable_admin is not None else configured_admin()
    selected_toolsets = toolsets if toolsets is not None else enabled_toolsets()
    token, issuer, resource = http_auth_config()
    token = http_token if http_token is not None else token
    issuer = http_issuer_url or issuer
    resource = http_resource_url or resource
    extra_write_names = frozenset(
        EXTRA_WRITE_TOOL_NAMES | WORKFLOW_TOOL_NAMES
    )

    auth_settings = None
    token_verifier = None
    if token:
        from .http_auth import build_http_auth

        auth_settings, token_verifier = build_http_auth(token, issuer, resource)

    server = MCPServer(
        name="gramps",
        title="Gramps Web",
        description="Read, query, analyze, and optionally edit a Gramps Web tree.",
        instructions=(
            "Use these tools to answer questions about the user's Gramps family "
            "tree. Start with gramps_search or gramps_list to find opaque object "
            "handles, then pass those handles to gramps_get, relationship, or "
            "timeline tools. Never invent handles. Results are paginated; use "
            "page and pagesize to continue. Read tools are always available. "
            "Write tools, when enabled, require GRAMPS_MCP_ENABLE_WRITES=true "
            "and a Gramps user with write permissions. Administrative tools "
            "also require GRAMPS_MCP_ENABLE_ADMIN=true."
        ),
        version=__version__,
        lifespan=_make_lifespan(writes, admin, selected_toolsets),
        auth=auth_settings,
        token_verifier=token_verifier,
    )

    def enabled(name: str) -> bool:
        return tool_enabled(
            name,
            toolsets=selected_toolsets,
            writes_enabled=writes,
            admin_enabled=admin,
            extra_write_names=extra_write_names,
        )

    for func in READ_TOOLS:
        if enabled(func.__name__):
            server.tool(
                name=func.__name__,
                title=READ_TOOL_TITLES[func.__name__],
                description=func.__doc__,
                annotations=_read_tool_annotations(func.__name__),
            )(tool_errors(func))
    register_resources(server)
    register_review_tools(
        server,
        toolsets=selected_toolsets,
        writes_enabled=writes,
        admin_enabled=admin,
    )
    if writes:
        register_write_tools(
            server,
            toolsets=selected_toolsets,
            admin_enabled=admin,
            extra_write_names=extra_write_names,
        )
        register_extra_write_tools(
            server,
            include_admin=admin,
            toolsets=selected_toolsets,
            extra_write_names=extra_write_names,
        )
        register_workflow_tools(
            server,
            toolsets=selected_toolsets,
            admin_enabled=admin,
            extra_write_names=extra_write_names,
        )

    @server.custom_route("/", ["GET"], include_in_schema=False)
    async def root(_request: Any) -> JSONResponse:
        tools = await server.list_tools()
        return JSONResponse(
            {
                "service": "Gramps MCP Server",
                "version": __version__,
                "mcp_endpoint": "/mcp",
                "tools": len(tools),
                "writes_enabled": writes,
                "admin_enabled": admin,
                "toolsets": sorted(selected_toolsets),
            }
        )

    @server.custom_route("/health", ["GET"], include_in_schema=False)
    async def health(_request: Any) -> JSONResponse:
        return JSONResponse({"status": "healthy", "version": __version__})

    @server.custom_route("/ready", ["GET"], include_in_schema=False)
    async def ready(_request: Any) -> JSONResponse:
        try:
            runtime = load_settings()
            probe = GrampsClient(runtime)
            try:
                metadata = await probe.get_json(
                    "/api/metadata/", params={"surnames": "false"}
                )
            finally:
                await probe.aclose()
        except Exception as exc:
            return JSONResponse(
                {
                    "status": "not_ready",
                    "error": f"{type(exc).__name__}: {exc}",
                },
                status_code=503,
            )
        return JSONResponse(
            {
                "status": "ready",
                "api_version": (metadata.get("gramps_webapi") or {}).get(
                    "version"
                ),
            }
        )

    return server


mcp = build_server()


def main() -> None:
    parser = argparse.ArgumentParser(description="Gramps Web MCP server")
    parser.add_argument(
        "transport_arg",
        nargs="?",
        choices=["stdio", "streamable-http", "sse"],
        help="Transport to use (default: stdio).",
    )
    parser.add_argument(
        "--transport",
        choices=["stdio", "streamable-http", "sse"],
        help="Transport to use; overrides the positional argument.",
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("GRAMPS_MCP_HOST", "127.0.0.1"),
        help="HTTP bind address (default: 127.0.0.1).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("GRAMPS_MCP_PORT", "8000")),
        help="HTTP port (default: 8000).",
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=os.environ.get("GRAMPS_MCP_LOG_LEVEL", "WARNING").upper(),
        stream=sys.stderr,
        format="%(levelname)s %(name)s: %(message)s",
    )
    transport = (
        args.transport
        or args.transport_arg
        or os.environ.get("GRAMPS_MCP_TRANSPORT", "stdio")
    )
    if transport == "stdio":
        mcp.run(transport="stdio")
    elif transport == "streamable-http":
        mcp.run(
            transport="streamable-http",
            host=args.host,
            port=args.port,
            stateless_http=True,
            json_response=True,
        )
    else:
        mcp.run(transport="sse", host=args.host, port=args.port)


if __name__ == "__main__":
    main()
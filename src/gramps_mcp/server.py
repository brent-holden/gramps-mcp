from __future__ import annotations

import logging
import os
import sys
from contextlib import asynccontextmanager
from functools import wraps
from typing import Annotated, Any, Literal
from urllib.parse import quote

import httpx
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from . import __version__
from .client import GrampsApiError, GrampsClient
from .config import load_settings

ObjectType = Literal[
    "person",
    "family",
    "event",
    "place",
    "source",
    "citation",
    "note",
    "media",
    "repository",
    "tag",
]
SearchType = Literal[
    "person",
    "family",
    "event",
    "place",
    "source",
    "citation",
    "repository",
    "media",
    "note",
    "tag",
]

OBJECT_PATHS: dict[str, str] = {
    "person": "people",
    "family": "families",
    "event": "events",
    "place": "places",
    "source": "sources",
    "citation": "citations",
    "note": "notes",
    "media": "media",
    "repository": "repositories",
    "tag": "tags",
}
PROFILE_TYPES = {
    "person",
    "family",
    "event",
    "place",
    "source",
    "citation",
    "media",
    "repository",
}
SORT_TYPES = PROFILE_TYPES
GRAMPS_ID_TYPES = PROFILE_TYPES | {"note"}

Handle = Annotated[
    str,
    Field(
        min_length=1,
        max_length=128,
        pattern=r"^[A-Za-z0-9_-]+$",
        description="Opaque Gramps object handle returned by search/list tools.",
    ),
]
Page = Annotated[int, Field(ge=1, le=10000)]
PageSize = Annotated[int, Field(ge=1, le=100)]
QueryText = Annotated[str, Field(min_length=1, max_length=500)]
Profile = Annotated[
    str,
    Field(
        pattern=r"^[a-z_,]+$",
        max_length=200,
        description="Comma-delimited profile sections, e.g. self, families, events, all.",
    ),
]
Extend = Annotated[
    str,
    Field(
        pattern=r"^[a-z_,]+$",
        max_length=200,
        description="Comma-delimited referenced records to embed, or all.",
    ),
]
Sort = Annotated[
    str,
    Field(
        pattern=r"^-?[a-z_]+(,-?[a-z_]+)*$",
        max_length=200,
        description="Comma-delimited sort keys; prefix with '-' for descending.",
    ),
]
GrampsId = Annotated[
    str,
    Field(
        min_length=1,
        max_length=64,
        pattern=r"^[A-Za-z0-9_-]+$",
        description="User-managed Gramps ID, e.g. I0000000000.",
    ),
]

READ_ONLY = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)


@asynccontextmanager
async def lifespan(_server: MCPServer):
    settings = load_settings()
    client = GrampsClient(settings)
    try:
        yield {"client": client}
    finally:
        await client.aclose()


mcp = MCPServer(
    name="gramps",
    title="Gramps Web",
    description="Read and query a Gramps Web family tree.",
    instructions=(
        "Use these tools to answer questions about the user's Gramps family tree. "
        "Start with gramps_search or gramps_list to find opaque object handles, "
        "then pass those handles to gramps_get, gramps_get_relationship, or "
        "gramps_get_person_timeline. Never invent handles. Results are paginated; "
        "use page and pagesize to continue. This server is read-only."
    ),
    version=__version__,
    lifespan=lifespan,
)


def _client(ctx: Context) -> GrampsClient:
    return ctx.request_context.lifespan_context["client"]


def tool_errors(func):
    """Convert expected failures into actionable MCP tool errors."""

    @wraps(func)
    async def wrapper(*args, **kwargs):
        try:
            return await func(*args, **kwargs)
        except ToolError:
            raise
        except GrampsApiError as exc:
            raise ToolError(str(exc)) from exc
        except (httpx.HTTPError, OSError) as exc:
            raise ToolError(f"Could not reach Gramps Web: {exc}") from exc
        except Exception as exc:  # keep unexpected failures model-visible
            raise ToolError(f"{type(exc).__name__}: {exc}") from exc

    return wrapper


def _pagination(page: int, pagesize: int, payload: dict[str, Any]) -> dict[str, Any]:
    items = payload["items"]
    return {
        "page": page,
        "pagesize": pagesize,
        "count": len(items) if isinstance(items, list) else None,
        "total": payload.get("total"),
        "items": items,
    }


@mcp.tool(
    name="gramps_search",
    title="Search the family tree",
    annotations=READ_ONLY,
)
@tool_errors
async def gramps_search(
    ctx: Context,
    query: QueryText,
    types: list[SearchType] | None = None,
    page: Page = 1,
    pagesize: PageSize = 20,
    profile: Profile = "self",
    sort: Sort | None = None,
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
    payload = await _client(ctx).get_list("/api/search/", params=params)
    return {"query": query, **_pagination(page, pagesize, payload)}


@mcp.tool(
    name="gramps_list",
    title="List Gramps objects",
    annotations=READ_ONLY,
)
@tool_errors
async def gramps_list(
    ctx: Context,
    object_type: ObjectType,
    page: Page = 1,
    pagesize: PageSize = 50,
    sort: Sort | None = None,
    profile: Profile | None = "self",
    gramps_id: GrampsId | None = None,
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
    payload = await _client(ctx).get_list(
        f"/api/{OBJECT_PATHS[object_type]}/", params=params
    )
    return {
        "object_type": object_type,
        **_pagination(page, pagesize, payload),
    }


@mcp.tool(
    name="gramps_get",
    title="Get a Gramps object",
    annotations=READ_ONLY,
)
@tool_errors
async def gramps_get(
    ctx: Context,
    object_type: ObjectType,
    handle: Handle,
    profile: Profile | None = "self",
    extend: Extend | None = None,
) -> dict[str, Any]:
    """Fetch one Gramps object by the handle returned from search or list."""

    params: dict[str, Any] = {"strip": "true"}
    if object_type in PROFILE_TYPES:
        if profile:
            params["profile"] = profile
        if extend:
            params["extend"] = extend
    path = f"/api/{OBJECT_PATHS[object_type]}/{quote(handle, safe='')}"
    return await _client(ctx).get_json(path, params=params)


@mcp.tool(
    name="gramps_get_relationship",
    title="Find a relationship",
    annotations=READ_ONLY,
)
@tool_errors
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
    payload = await _client(ctx).get_json(path, params={"depth": depth})
    return {"handle1": handle1, "handle2": handle2, "result": payload}


@mcp.tool(
    name="gramps_get_person_timeline",
    title="Get a person's timeline",
    annotations=READ_ONLY,
)
@tool_errors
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
    page: Page = 1,
    pagesize: PageSize = 50,
) -> dict[str, Any]:
    """Get events in a person's timeline, plus their relatives' events.

    Gramps Web always includes at least one generation of ancestors and
    descendants; 0 is not accepted for either.
    """

    params = {
        "ancestors": ancestors,
        "offspring": offspring,
        "page": page,
        "pagesize": pagesize,
        "strip": "true",
    }
    payload = await _client(ctx).get_list(
        f"/api/people/{quote(handle, safe='')}/timeline", params=params
    )
    return {"handle": handle, **_pagination(page, pagesize, payload)}


@mcp.tool(
    name="gramps_query_people",
    title="Run a structured people query",
    annotations=READ_ONLY,
)
@tool_errors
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

    Use `where_expr` for filters, `select` for returned columns, and `after`
    with the previous response's `next_after` cursor to paginate.
    """

    body: dict[str, Any] = {"limit": limit}
    if where_expr:
        body["where_expr"] = where_expr
    if select:
        body["select"] = select
    if order_by:
        body["order_by"] = order_by
    if after:
        body["after"] = after
    if count:
        body["count"] = True
    return await _client(ctx).post_json("/api/people/query/", json=body)


@mcp.tool(
    name="gramps_get_tree_stats",
    title="Get tree statistics",
    annotations=READ_ONLY,
)
@tool_errors
async def gramps_get_tree_stats(ctx: Context) -> dict[str, Any]:
    """Get object counts and version information for the active tree."""

    metadata = await _client(ctx).get_json(
        "/api/metadata/", params={"surnames": "false"}
    )
    return {
        "database": metadata.get("database"),
        "object_counts": metadata.get("object_counts"),
        "gramps_version": (metadata.get("gramps") or {}).get("version"),
        "api_version": (metadata.get("gramps_webapi") or {}).get("version"),
        "default_person": metadata.get("default_person"),
    }


def main() -> None:
    logging.basicConfig(
        level=os.environ.get("GRAMPS_MCP_LOG_LEVEL", "WARNING").upper(),
        stream=sys.stderr,
        format="%(levelname)s %(name)s: %(message)s",
    )
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
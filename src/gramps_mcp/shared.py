from __future__ import annotations

from functools import wraps
from typing import Annotated, Any, Literal

import httpx
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from .client import GrampsApiError, GrampsClient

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
WritableObjectType = ObjectType
SearchType = ObjectType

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
CLASS_NAMES: dict[str, str] = {
    "person": "Person",
    "family": "Family",
    "event": "Event",
    "place": "Place",
    "source": "Source",
    "citation": "Citation",
    "note": "Note",
    "media": "Media",
    "repository": "Repository",
    "tag": "Tag",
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
ProposalId = Annotated[
    str,
    Field(
        min_length=21,
        max_length=21,
        pattern=r"^prop_[0-9a-f]{16}$",
        description="Proposal ID returned by a proposal tool.",
    ),
]

READ_ONLY = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)
WRITE = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=False,
    open_world_hint=False,
)
UPDATE = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)
DELETE = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=True,
    idempotent_hint=True,
    open_world_hint=False,
)
LOCAL_WRITE = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=False,
    open_world_hint=False,
)
LOCAL_INDEX = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)


def client(ctx: Context) -> GrampsClient:
    return ctx.request_context.lifespan_context["client"]


def settings(ctx: Context) -> Any:
    return ctx.request_context.lifespan_context["settings"]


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


def pagination(page: int, pagesize: int, payload: dict[str, Any]) -> dict[str, Any]:
    items = payload["items"]
    return {
        "page": page,
        "pagesize": pagesize,
        "count": len(items) if isinstance(items, list) else None,
        "total": payload.get("total"),
        "items": items,
    }
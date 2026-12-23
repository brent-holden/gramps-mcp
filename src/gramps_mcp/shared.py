from __future__ import annotations

import time
from functools import wraps
from typing import Annotated, Any, Literal

import httpx
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from .client import GrampsApiError, GrampsClient
from .telemetry import NullTelemetry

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
MergeObjectType = Literal[
    "person",
    "family",
    "event",
    "place",
    "source",
    "citation",
    "media",
    "note",
    "repository",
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
DiffSessionId = Annotated[
    str,
    Field(
        min_length=21,
        max_length=21,
        pattern=r"^diff_[0-9a-f]{16}$",
        description="Diff session ID returned by a compare tool.",
    ),
]
ChangeId = Annotated[
    str,
    Field(
        min_length=20,
        max_length=20,
        pattern=r"^chg_[0-9a-f]{16}$",
        description="Change ID returned by a diff session.",
    ),
]
WriteBatchId = Annotated[
    str,
    Field(
        min_length=19,
        max_length=19,
        pattern=r"^wb_[0-9a-f]{16}$",
        description="Write batch ID returned by a journaled write.",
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
DESTRUCTIVE_WRITE = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=True,
    idempotent_hint=False,
    open_world_hint=False,
)


def client(ctx: Context) -> GrampsClient:
    return ctx.request_context.lifespan_context["client"]


def settings(ctx: Context) -> Any:
    return ctx.request_context.lifespan_context["settings"]


def _tool_telemetry(args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    ctx = args[0] if args else kwargs.get("ctx")
    if ctx is None:
        return NullTelemetry()
    try:
        return (
            ctx.request_context.lifespan_context.get("telemetry")
            or NullTelemetry()
        )
    except Exception:
        return NullTelemetry()


def tool_errors(func):
    """Convert expected failures into actionable MCP tool errors."""

    @wraps(func)
    async def wrapper(*args, **kwargs):
        telemetry = _tool_telemetry(args, kwargs)
        started = time.monotonic()
        outcome = "success"
        error_type: str | None = None
        try:
            with telemetry.tool_span(func.__name__):
                try:
                    return await func(*args, **kwargs)
                except ToolError:
                    outcome, error_type = "error", "ToolError"
                    raise
                except GrampsApiError as exc:
                    outcome, error_type = "error", type(exc).__name__
                    raise ToolError(str(exc)) from exc
                except (httpx.HTTPError, OSError) as exc:
                    outcome, error_type = "error", type(exc).__name__
                    raise ToolError(f"Could not reach Gramps Web: {exc}") from exc
                except Exception as exc:  # keep failures model-visible
                    outcome, error_type = "error", type(exc).__name__
                    raise ToolError(f"{type(exc).__name__}: {exc}") from exc
        finally:
            try:
                telemetry.record_tool_call(
                    func.__name__,
                    outcome,
                    time.monotonic() - started,
                    error_type,
                )
            except Exception:
                pass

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
"""Always-on, read-only tool discovery meta-tools.

These tools never call the Gramps API. They search the generated catalog so a
model can discover functionality that is disabled in the active profile and
learn exactly how to enable it.
"""

from __future__ import annotations

from typing import Annotated, Any

from mcp.server.mcpserver import MCPServer
from pydantic import Field

from .privacy_mode import privacy_guard
from .shared import READ_ONLY, tool_errors
from .tool_catalog import (
    ToolCatalog,
    build_catalog,
    compose_description,
    describe_catalog_tool,
    search_catalog,
)

_ACTIVE_CATALOG: ToolCatalog | None = None


def _current_catalog() -> ToolCatalog:
    """Return the most recently built catalog for direct callers.

    Registered MCP tools close over their own server's catalog; this fallback
    keeps the public functions useful in tests and scripts.
    """

    global _ACTIVE_CATALOG
    if _ACTIVE_CATALOG is None:
        _ACTIVE_CATALOG = build_catalog(
            toolsets=frozenset({"essential"}),
            writes_enabled=False,
            admin_enabled=False,
        )
    return _ACTIVE_CATALOG


async def gramps_find_tools(
    query: Annotated[
        str,
        Field(
            min_length=1,
            max_length=200,
            description="A goal or keywords, for example 'duplicate people'.",
        ),
    ],
    category: Annotated[
        str | None,
        Field(
            description=(
                "Optional category filter: essential, core, research, media, "
                "review, monitor, writes, admin, or discovery."
            )
        ),
    ] = None,
    include_disabled: Annotated[
        bool,
        Field(
            description=(
                "Include tools that are not registered in this profile. "
                "Disabled tools need enablement and a server restart."
            )
        ),
    ] = True,
    limit: Annotated[int, Field(ge=1, le=25)] = 8,
) -> dict[str, Any]:
    """Find tools by goal or keywords, including disabled tools and enable hints."""

    return search_catalog(
        _current_catalog(),
        query,
        category=category,
        include_disabled=include_disabled,
        limit=limit,
    )


async def gramps_describe_tool(
    name: Annotated[
        str,
        Field(
            min_length=1,
            max_length=128,
            description="Exact tool name, for example gramps_export_tree.",
        ),
    ],
) -> dict[str, Any]:
    """Describe one tool's parameters, safety, example, and enablement state."""

    return describe_catalog_tool(_current_catalog(), name)


def register_discovery_tools(
    mcp: MCPServer,
    *,
    catalog: ToolCatalog,
) -> None:
    """Register the two discovery tools with a closed-over catalog."""

    global _ACTIVE_CATALOG
    _ACTIVE_CATALOG = catalog

    async def find_tools(
        query: Annotated[
            str,
            Field(
                min_length=1,
                max_length=200,
                description=(
                    "A goal or keywords, for example 'duplicate people'."
                ),
            ),
        ],
        category: Annotated[
            str | None,
            Field(
                description=(
                    "Optional category filter: essential, core, research, "
                    "media, review, monitor, writes, admin, or discovery."
                )
            ),
        ] = None,
        include_disabled: Annotated[
            bool,
            Field(
                description=(
                    "Include tools that are not registered in this profile. "
                    "Disabled tools need enablement and a server restart."
                )
            ),
        ] = True,
        limit: Annotated[int, Field(ge=1, le=25)] = 8,
    ) -> dict[str, Any]:
        return search_catalog(
            catalog,
            query,
            category=category,
            include_disabled=include_disabled,
            limit=limit,
        )

    async def describe_tool(
        name: Annotated[
            str,
            Field(
                min_length=1,
                max_length=128,
                description="Exact tool name, for example gramps_export_tree.",
            ),
        ],
    ) -> dict[str, Any]:
        return describe_catalog_tool(catalog, name)

    find_tools.__name__ = "gramps_find_tools"
    find_tools.__doc__ = gramps_find_tools.__doc__
    describe_tool.__name__ = "gramps_describe_tool"
    describe_tool.__doc__ = gramps_describe_tool.__doc__

    mcp.tool(
        name="gramps_find_tools",
        title="Find Gramps tools",
        description=compose_description(
            "gramps_find_tools", gramps_find_tools.__doc__
        ),
        annotations=READ_ONLY,
    )(tool_errors(privacy_guard(find_tools)))
    mcp.tool(
        name="gramps_describe_tool",
        title="Describe a Gramps tool",
        description=compose_description(
            "gramps_describe_tool", gramps_describe_tool.__doc__
        ),
        annotations=READ_ONLY,
    )(tool_errors(privacy_guard(describe_tool)))


__all__ = [
    "gramps_describe_tool",
    "gramps_find_tools",
    "register_discovery_tools",
]
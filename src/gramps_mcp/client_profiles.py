"""Client-specific tool-surface profiles.

Client profiles control *which tools are exposed*. They are deliberately
separate from connection profiles (``profiles.json``), which control Gramps
credentials and API URLs.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Mapping

from .toolsets import KNOWN_TOOLSETS


@dataclass(frozen=True, slots=True)
class ClientProfile:
    """A named tool-surface preset for an MCP client."""

    name: str
    title: str
    description: str
    base_toolsets: frozenset[str]
    config_hint: str = ""


@dataclass(frozen=True, slots=True)
class ToolSelection:
    """The resolved tool surface for one server process."""

    toolsets: frozenset[str]
    base_toolsets: frozenset[str]
    source: str
    client_profile: ClientProfile | None = None
    writes_expanded: bool = False
    admin_expanded: bool = False

    @property
    def profile_name(self) -> str | None:
        return self.client_profile.name if self.client_profile else None

    @property
    def explicit(self) -> bool:
        return self.source in {"argument", "environment"}


CLIENT_PROFILES: dict[str, ClientProfile] = {
    "generic": ClientProfile(
        name="generic",
        title="Generic MCP client",
        description=(
            "The small read-only essential surface. Write and admin tools are "
            "added automatically when their gates are enabled."
        ),
        base_toolsets=frozenset({"essential"}),
        config_hint=(
            "Set GRAMPS_MCP_CLIENT_PROFILE=generic, or leave both "
            "GRAMPS_MCP_TOOLSETS and GRAMPS_MCP_CLIENT_PROFILE unset."
        ),
    ),
    "claude-desktop": ClientProfile(
        name="claude-desktop",
        title="Claude Desktop",
        description=(
            "The essential read-only surface for Claude Desktop and MCPB. "
            "Set GRAMPS_MCP_TOOLSETS=all to restore the previous full surface."
        ),
        base_toolsets=frozenset({"essential"}),
        config_hint=(
            "Set GRAMPS_MCP_CLIENT_PROFILE=claude-desktop in the extension "
            "or claude_desktop_config.json env block."
        ),
    ),
    "claude-code": ClientProfile(
        name="claude-code",
        title="Claude Code",
        description=(
            "Essential plus research tools for Claude Code. Auto-selected "
            "when CLAUDECODE=1 unless an explicit toolset or profile wins."
        ),
        base_toolsets=frozenset({"essential", "research"}),
        config_hint=(
            "Claude Code is auto-detected via CLAUDECODE=1. Pin it with "
            "GRAMPS_MCP_CLIENT_PROFILE=claude-code."
        ),
    ),
    "hermes": ClientProfile(
        name="hermes",
        title="Hermes Agent",
        description=(
            "Essential, research, and monitoring tools for Hermes, including "
            "local change subscriptions."
        ),
        base_toolsets=frozenset({"essential", "research", "monitor"}),
        config_hint=(
            "Set GRAMPS_MCP_CLIENT_PROFILE=hermes in the Hermes mcp_servers "
            "env block."
        ),
    ),
    "legacy": ClientProfile(
        name="legacy",
        title="Legacy full surface",
        description=(
            "Every tool category, matching the pre-essential default. Use "
            "this to restore the old read-only surface without listing "
            "individual toolsets."
        ),
        base_toolsets=frozenset({"all"}),
        config_hint=(
            "Set GRAMPS_MCP_CLIENT_PROFILE=legacy or GRAMPS_MCP_TOOLSETS=all."
        ),
    ),
}

PROFILE_ORDER = (
    "generic",
    "claude-desktop",
    "claude-code",
    "hermes",
    "legacy",
)

# Documented counts are verified against the live catalog by tests and the
# generated docs. They are a fallback for --list-client-profiles when the
# manifest is unavailable.
DOCUMENTED_COUNTS: dict[str, dict[str, int]] = {
    "generic": {"read_only": 24, "writes": 75, "admin": 95},
    "claude-desktop": {"read_only": 24, "writes": 75, "admin": 95},
    "claude-code": {"read_only": 78, "writes": 129, "admin": 149},
    "hermes": {"read_only": 89, "writes": 140, "admin": 160},
    "legacy": {"read_only": 148, "writes": 196, "admin": 213},
}


def available_client_profiles() -> tuple[str, ...]:
    return PROFILE_ORDER


def get_client_profile(name: str) -> ClientProfile:
    """Resolve a profile name or raise a clear ``ValueError``."""

    key = (name or "").strip().lower()
    try:
        return CLIENT_PROFILES[key]
    except KeyError as exc:
        available = ", ".join(PROFILE_ORDER)
        raise ValueError(
            f"Unknown client profile {name!r}. Available profiles: {available}."
        ) from exc


def _normalize_toolsets(values: frozenset[str] | set[str] | tuple[str, ...]) -> frozenset[str]:
    return frozenset(
        item.strip().lower() for item in values if item and item.strip()
    )


def profile_selection(
    profile: ClientProfile,
    *,
    writes_enabled: bool,
    admin_enabled: bool,
    source: str,
) -> ToolSelection:
    """Expand a profile's base toolsets for the active write/admin gates."""

    toolsets = set(profile.base_toolsets)
    writes_expanded = False
    admin_expanded = False
    if writes_enabled:
        writes_expanded = "writes" not in toolsets
        toolsets.add("writes")
        if admin_enabled:
            admin_expanded = "admin" not in toolsets
            toolsets.add("admin")
    return ToolSelection(
        toolsets=frozenset(toolsets),
        base_toolsets=profile.base_toolsets,
        source=source,
        client_profile=profile,
        writes_expanded=writes_expanded,
        admin_expanded=admin_expanded,
    )


def resolve_tool_selection(
    *,
    toolsets: frozenset[str] | set[str] | tuple[str, ...] | None = None,
    client_profile: str | None = None,
    writes_enabled: bool = False,
    admin_enabled: bool = False,
    env: Mapping[str, str] | None = None,
) -> ToolSelection:
    """Resolve the tool surface using the documented precedence.

    1. Explicit ``toolsets`` argument.
    2. Non-empty ``GRAMPS_MCP_TOOLSETS``.
    3. Explicit ``client_profile`` argument.
    4. ``GRAMPS_MCP_CLIENT_PROFILE``.
    5. ``CLAUDECODE=1`` auto-detection.
    6. ``generic``.

    Explicit toolsets never receive profile-based write/admin expansion.
    """

    environ = os.environ if env is None else env

    if toolsets is not None:
        selected = _normalize_toolsets(toolsets)
        return ToolSelection(
            toolsets=selected,
            base_toolsets=selected,
            source="argument",
        )

    raw_toolsets = environ.get("GRAMPS_MCP_TOOLSETS")
    if raw_toolsets is not None:
        selected = _normalize_toolsets(tuple(raw_toolsets.split(",")))
        if selected:
            return ToolSelection(
                toolsets=selected,
                base_toolsets=selected,
                source="environment",
            )

    requested_profile = (client_profile or "").strip()
    if requested_profile:
        profile = get_client_profile(requested_profile)
        return profile_selection(
            profile,
            writes_enabled=writes_enabled,
            admin_enabled=admin_enabled,
            source="client_profile_argument",
        )

    env_profile = (environ.get("GRAMPS_MCP_CLIENT_PROFILE") or "").strip()
    if env_profile:
        profile = get_client_profile(env_profile)
        return profile_selection(
            profile,
            writes_enabled=writes_enabled,
            admin_enabled=admin_enabled,
            source="client_profile_environment",
        )

    if (environ.get("CLAUDECODE") or "").strip() == "1":
        return profile_selection(
            CLIENT_PROFILES["claude-code"],
            writes_enabled=writes_enabled,
            admin_enabled=admin_enabled,
            source="auto_claude_code",
        )

    return profile_selection(
        CLIENT_PROFILES["generic"],
        writes_enabled=writes_enabled,
        admin_enabled=admin_enabled,
        source="default",
    )


def profile_matrix() -> list[dict[str, Any]]:
    """Return profile metadata and live surface counts when available."""

    from .tool_catalog import build_profile_matrix

    return build_profile_matrix()


def profile_config_snippets() -> dict[str, str]:
    """Return copy-pasteable client configuration snippets."""

    return {
        "claude-code": (
            "claude mcp add --scope user gramps -- /path/to/gramps-mcp"
            "/.venv/bin/gramps-mcp\n"
            "# Optional pin (CLAUDECODE=1 auto-selects claude-code):\n"
            "claude mcp add --scope user gramps "
            "--env GRAMPS_MCP_CLIENT_PROFILE=claude-code "
            "-- /path/to/gramps-mcp/.venv/bin/gramps-mcp"
        ),
        "claude-desktop": (
            '{\n  "mcpServers": {\n    "gramps": {\n'
            '      "command": "/absolute/path/to/gramps-mcp/.venv/bin/'
            'gramps-mcp",\n'
            '      "env": {\n'
            '        "GRAMPS_MCP_CONFIG": "/absolute/path/to/gramps.env",\n'
            '        "GRAMPS_MCP_CLIENT_PROFILE": "claude-desktop"\n'
            "      }\n    }\n  }\n}"
        ),
        "hermes": (
            "mcp_servers:\n  gramps:\n"
            '    command: "/path/to/gramps-mcp/.venv/bin/gramps-mcp"\n'
            "    env:\n"
            '      GRAMPS_MCP_CONFIG: "/path/to/gramps.env"\n'
            "      GRAMPS_MCP_CLIENT_PROFILE: hermes\n"
            "    enabled: true\n    timeout: 30"
        ),
        "generic": (
            "# Environment for any MCP client\n"
            "GRAMPS_MCP_CLIENT_PROFILE=generic"
        ),
        "legacy": (
            "# Restore the pre-essential full surface\n"
            "GRAMPS_MCP_CLIENT_PROFILE=legacy\n"
            "# or: GRAMPS_MCP_TOOLSETS=all"
        ),
    }


__all__ = [
    "CLIENT_PROFILES",
    "DOCUMENTED_COUNTS",
    "KNOWN_TOOLSETS",
    "PROFILE_ORDER",
    "ClientProfile",
    "ToolSelection",
    "available_client_profiles",
    "get_client_profile",
    "profile_config_snippets",
    "profile_matrix",
    "profile_selection",
    "resolve_tool_selection",
]
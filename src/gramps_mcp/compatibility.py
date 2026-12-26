from __future__ import annotations

import re
from typing import Any

MINIMUM_API_VERSION = (3, 27)
TESTED_API_VERSIONS = ("3.27.0", "3.27.2")
LATEST_TESTED_API_VERSION = "3.27.2"

# MCP SDK compatibility.  The package requirement is the source of truth;
# these constants make upgrade tests and diagnostics explicit.
MINIMUM_MCP_SDK_VERSION = "2.4.0"
MCP_SDK_REQUIREMENT = ">=2.4,<3"
TESTED_MCP_SDK_VERSIONS = ("2.4.0",)

_VERSION_PART = re.compile(r"\d+")


def version_tuple(value: str | None) -> tuple[int, ...]:
    """Parse a dotted API version into a comparable integer tuple.

    Non-numeric suffixes are ignored so values such as ``3.27.2-rc1`` still
    compare sensibly. Missing or unparseable values return an empty tuple.
    """

    if not value:
        return ()
    parts: list[int] = []
    for piece in str(value).strip().split("."):
        match = _VERSION_PART.search(piece)
        if match is None:
            break
        parts.append(int(match.group()))
    return tuple(parts)


def _tested_tuples() -> dict[tuple[int, ...], str]:
    return {version_tuple(item): item for item in TESTED_API_VERSIONS}


def is_compatible(value: str | None) -> bool:
    """Return whether *value* meets the minimum supported API version."""

    parsed = version_tuple(value)
    if not parsed:
        return False
    return parsed >= MINIMUM_API_VERSION


def version_status(value: str | None) -> str:
    """Classify an API version as tested, untested, newer, or unsupported."""

    parsed = version_tuple(value)
    if not parsed:
        return "unknown"
    if parsed < MINIMUM_API_VERSION:
        return "unsupported"
    tested = _tested_tuples()
    if parsed in tested:
        return "tested"
    latest = version_tuple(LATEST_TESTED_API_VERSION)
    if latest and parsed > latest:
        return "newer"
    return "untested"


def version_summary() -> dict[str, Any]:
    """Return the compatibility policy for capabilities and diagnostics."""

    return {
        "minimum": ".".join(str(part) for part in MINIMUM_API_VERSION),
        "tested": list(TESTED_API_VERSIONS),
        "latest_tested": LATEST_TESTED_API_VERSION,
    }


def installed_mcp_sdk_version() -> str | None:
    """Return the installed MCP SDK version, or ``None`` when unavailable."""

    try:
        from importlib.metadata import version

        return version("mcp")
    except Exception:
        return None


def mcp_sdk_summary() -> dict[str, Any]:
    """Return the MCP SDK requirement and installed-version status."""

    installed = installed_mcp_sdk_version()
    parsed = version_tuple(installed)
    minimum = version_tuple(MINIMUM_MCP_SDK_VERSION)
    if not parsed:
        status = "unknown"
    elif parsed < minimum:
        status = "unsupported"
    elif parsed >= (3,):
        status = "unsupported"
    elif installed in TESTED_MCP_SDK_VERSIONS:
        status = "tested"
    else:
        status = "newer"
    return {
        "minimum": MINIMUM_MCP_SDK_VERSION,
        "requirement": MCP_SDK_REQUIREMENT,
        "tested": list(TESTED_MCP_SDK_VERSIONS),
        "installed": installed,
        "status": status,
    }


def schema_versions() -> dict[str, int]:
    """Return local store schema versions for upgrade checks."""

    from .collaboration_store import COLLABORATION_SCHEMA_VERSION
    from .credentials import CREDENTIAL_SCHEMA_VERSION
    from .monitor_store import MONITOR_SCHEMA_VERSION
    from .review_store import REVIEW_SCHEMA_VERSION
    from .semantic_store import SCHEMA_VERSION as SEMANTIC_SCHEMA_VERSION
    from .write_journal import SCHEMA_VERSION as JOURNAL_SCHEMA_VERSION

    return {
        "journal": JOURNAL_SCHEMA_VERSION,
        "review": REVIEW_SCHEMA_VERSION,
        "collaboration": COLLABORATION_SCHEMA_VERSION,
        "monitor": MONITOR_SCHEMA_VERSION,
        "semantic": SEMANTIC_SCHEMA_VERSION,
        "credentials": CREDENTIAL_SCHEMA_VERSION,
    }
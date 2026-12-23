from __future__ import annotations

import re
from typing import Any

MINIMUM_API_VERSION = (3, 27)
TESTED_API_VERSIONS = ("3.27.0", "3.27.2")
LATEST_TESTED_API_VERSION = "3.27.2"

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
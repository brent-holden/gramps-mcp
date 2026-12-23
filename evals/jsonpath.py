"""Small, dependency-free path/interpolation helpers used by the harness."""

from __future__ import annotations

import re
from typing import Any, Iterable

_MISSING = object()
_TOKEN_RE = re.compile(r"([^.\[\]]+)|\[(\d+)\]")
_INTERPOLATION_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_.-]*)\}")


def parse_path(path: str) -> list[str | int]:
    """Parse ``items[0].handle`` into ``["items", 0, "handle"]``."""

    tokens: list[str | int] = []
    for match in _TOKEN_RE.finditer(path):
        name, index = match.groups()
        if name is not None:
            tokens.append(name)
        elif index is not None:
            tokens.append(int(index))
    return tokens


def get_path(data: Any, path: str, default: Any = _MISSING) -> Any:
    """Resolve a dotted/indexed path, returning ``default`` when absent."""

    current = data
    for token in parse_path(path):
        if isinstance(token, int):
            if not isinstance(current, (list, tuple)) or token >= len(current):
                if default is _MISSING:
                    raise KeyError(path)
                return default
            current = current[token]
            continue
        if isinstance(current, dict) and token in current:
            current = current[token]
            continue
        if default is _MISSING:
            raise KeyError(path)
        return default
    return current


def _matches(value: Any, expected: Any) -> bool:
    if isinstance(expected, dict):
        if "equals" in expected:
            return value == expected["equals"]
        if "contains" in expected:
            needle = expected["contains"]
            if isinstance(value, str) and isinstance(needle, str):
                return needle.casefold() in value.casefold()
            if isinstance(value, (list, tuple, set)):
                return needle in value
            return False
        if "startswith" in expected:
            prefix = expected["startswith"]
            return (
                isinstance(value, str)
                and isinstance(prefix, str)
                and value.casefold().startswith(prefix.casefold())
            )
        if "in" in expected:
            options = expected["in"]
            return isinstance(options, (list, tuple, set)) and value in options
        return False
    if isinstance(value, str) and isinstance(expected, str):
        return value.casefold() == expected.casefold()
    return value == expected


def matches_where(item: Any, where: dict[str, Any]) -> bool:
    """Return whether every ``where`` path matches the item."""

    for path, expected in where.items():
        value = get_path(item, path, default=_MISSING)
        if value is _MISSING or not _matches(value, expected):
            return False
    return True


def find_item(
    items: Iterable[Any], where: dict[str, Any] | None = None
) -> Any:
    """Return the first item matching ``where`` (or the first item)."""

    for item in items:
        if not where or matches_where(item, where):
            return item
    return _MISSING


def interpolate(value: Any, context: dict[str, Any]) -> Any:
    """Recursively interpolate ``${name}`` placeholders.

    A string that is exactly one placeholder is replaced with the raw
    context value so integers and booleans survive.  Embedded placeholders
    are stringified.
    """

    if isinstance(value, str):
        whole = _INTERPOLATION_RE.fullmatch(value)
        if whole:
            key = whole.group(1)
            if key not in context:
                raise KeyError(key)
            return context[key]

        def replace(match: re.Match[str]) -> str:
            key = match.group(1)
            if key not in context:
                raise KeyError(key)
            return str(context[key])

        return _INTERPOLATION_RE.sub(replace, value)
    if isinstance(value, list):
        return [interpolate(item, context) for item in value]
    if isinstance(value, tuple):
        return tuple(interpolate(item, context) for item in value)
    if isinstance(value, dict):
        return {
            key: interpolate(item, context) for key, item in value.items()
        }
    return value


def normalize_text(value: Any) -> str:
    """Normalize free text for case-insensitive containment checks."""

    if not isinstance(value, str):
        return ""
    return " ".join(value.casefold().split())


MISSING = _MISSING
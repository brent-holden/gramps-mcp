"""Deterministic evaluation harness for the Gramps MCP server.

The harness is additive: it never imports private runtime internals and it
never modifies the ``gramps_mcp`` package.  The default lane runs a scripted
model against an in-memory fake Gramps Web backend, so it needs no Docker,
network access, or API keys.
"""

from __future__ import annotations

__version__ = "1"

__all__ = ["__version__"]
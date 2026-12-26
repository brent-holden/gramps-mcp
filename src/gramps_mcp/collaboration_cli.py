"""Console entry point for ``gramps-mcp-collab``.

The implementation lives in :mod:`gramps_mcp.collaboration`; this module keeps
the CLI import path consistent with the other ``*_cli`` helpers.
"""

from __future__ import annotations

from .collaboration import main

if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())

__all__ = ["main"]
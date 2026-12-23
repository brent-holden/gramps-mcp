from __future__ import annotations

import json
from typing import Any

import anyio

from . import __version__
from .client import GrampsClient
from .config import load_settings
from .server import build_server

TESTED_API_VERSION = "3.27.2"
MINIMUM_API_VERSION = (3, 27)


def _version_tuple(value: str | None) -> tuple[int, ...]:
    parts = []
    for piece in (value or "").split("."):
        digits = "".join(ch for ch in piece if ch.isdigit())
        parts.append(int(digits or 0))
    return tuple(parts)


async def _check() -> dict[str, Any]:
    settings = load_settings()
    client = GrampsClient(settings)
    try:
        metadata = await client.get_json(
            "/api/metadata/", params={"surnames": "false"}
        )
    finally:
        await client.aclose()
    server = build_server()
    tools = await server.list_tools()
    api_version = (metadata.get("gramps_webapi") or {}).get("version")
    return {
        "ok": True,
        "server_version": __version__,
        "api_url": settings.api_url,
        "api_version": api_version,
        "tested_api_version": TESTED_API_VERSION,
        "version_match": api_version == TESTED_API_VERSION,
        "compatible": _version_tuple(api_version) >= MINIMUM_API_VERSION,
        "gramps_version": (metadata.get("gramps") or {}).get("version"),
        "writes_enabled": settings.enable_writes,
        "admin_enabled": settings.enable_admin,
        "toolsets": sorted(settings.toolsets),
        "tools": len(tools),
        "media_root": str(settings.media_root) if settings.media_root else None,
        "import_root": str(settings.import_root) if settings.import_root else None,
        "download_dir": str(settings.download_dir) if settings.download_dir else None,
        "audit_log": str(settings.audit_log) if settings.audit_log else None,
        "review_dir": str(settings.review_dir),
        "review_actor": settings.review_actor,
        "semantic_index_path": str(settings.semantic_index_path),
        "semantic_index_exists": settings.semantic_index_path.is_file(),
        "embeddings_configured": settings.embeddings_configured,
        "embedding_model": settings.embedding_model,
        "embedding_config_warning": settings.embedding_config_warning,
    }


def run_doctor() -> int:
    """Print configuration and connectivity diagnostics."""

    try:
        result = anyio.run(_check)
    except Exception as exc:
        print(
            json.dumps(
                {
                    "ok": False,
                    "server_version": __version__,
                    "error": f"{type(exc).__name__}: {exc}",
                },
                indent=2,
            )
        )
        return 1
    print(json.dumps(result, indent=2))
    return 0 if result.get("compatible", True) else 2


if __name__ == "__main__":
    raise SystemExit(run_doctor())
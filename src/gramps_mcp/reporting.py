from __future__ import annotations

import base64
import json
from copy import deepcopy
from typing import Any
from urllib.parse import quote

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError

from .shared import client

MAX_REPORT_BYTES = 5 * 1024 * 1024


def build_report_options(
    report_id: str,
    output_format: str,
    person_gramps_id: str | None = None,
    generations: int | None = None,
    options: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the string-valued option dictionary expected by the report API."""

    report_options = deepcopy(options or {})
    report_options.pop("of", None)
    report_options["off"] = output_format
    if person_gramps_id:
        report_options["pid"] = person_gramps_id
    if generations is not None:
        if report_id == "ancestor_report":
            report_options["maxgen"] = generations
        elif report_id in {
            "det_ancestor_report",
            "descend_report",
            "det_descendant_report",
        }:
            report_options["gen"] = generations
    # The report API validates every option as a string. Booleans use
    # Python's spelling; list-like options are space-delimited.
    for key, value in list(report_options.items()):
        if isinstance(value, bool):
            report_options[key] = "True" if value else "False"
        elif isinstance(value, (list, tuple)):
            report_options[key] = " ".join(str(item) for item in value)
        elif isinstance(value, dict):
            report_options[key] = json.dumps(value, separators=(",", ":"))
        elif not isinstance(value, str):
            report_options[key] = str(value)
    return report_options


async def generate_report(
    ctx: Context,
    report_id: str,
    output_format: str,
    report_options: dict[str, Any],
    background: bool = False,
) -> dict[str, Any]:
    """Generate a report from an already-built option dictionary."""

    encoded_options = json.dumps(report_options, separators=(",", ":"))
    if background:
        payload = await client(ctx).post_json(
            f"/api/reports/{quote(report_id, safe='')}/file",
            params={"options": encoded_options},
        )
        return {"report_id": report_id, "task": payload}
    response = await client(ctx).get_response(
        f"/api/reports/{quote(report_id, safe='')}/file",
        params={"options": encoded_options},
    )
    content = response.content
    if len(content) > MAX_REPORT_BYTES:
        raise ToolError(
            f"Report is {len(content)} bytes; the limit is {MAX_REPORT_BYTES}."
        )
    mime_type = response.headers.get("Content-Type", "application/octet-stream")
    mime_type = mime_type.split(";", 1)[0].strip()
    is_text = output_format in {"txt", "html", "tex"} or mime_type.startswith(
        "text/"
    )
    return {
        "report_id": report_id,
        "format": output_format,
        "mime_type": mime_type,
        "size": len(content),
        "encoding": "utf-8" if is_text else "base64",
        "content": content.decode("utf-8", errors="replace")
        if is_text
        else base64.b64encode(content).decode("ascii"),
    }
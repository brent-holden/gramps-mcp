from __future__ import annotations

import json
from difflib import SequenceMatcher
from typing import Annotated, Any, Literal, cast

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from .shared import client, pagination, tool_errors


def _similarity(left: str | None, right: str | None) -> float:
    if not left or not right:
        return 0.0
    return SequenceMatcher(None, left.lower(), right.lower()).ratio()


def _year(value: Any) -> int | None:
    if isinstance(value, int) and value > 0:
        return value
    return None


def _duplicate_score(left: dict[str, Any], right: dict[str, Any]) -> float:
    surname = _similarity(left.get("surname"), right.get("surname"))
    given = _similarity(left.get("given_name"), right.get("given_name"))
    birth = 1.0 if left.get("birth_year") and left.get("birth_year") == right.get("birth_year") else 0.0
    death = 1.0 if left.get("death_year") and left.get("death_year") == right.get("death_year") else 0.0
    place = _similarity(left.get("birth_place"), right.get("birth_place"))
    return round(
        0.35 * surname + 0.35 * given + 0.15 * birth + 0.10 * death + 0.05 * place,
        4,
    )


async def gramps_find_duplicate_people(
    ctx: Context,
    surname: Annotated[str | None, Field(min_length=1, max_length=100)] = None,
    threshold: Annotated[float, Field(ge=0.5, le=1.0)] = 0.82,
    limit: Annotated[int, Field(ge=1, le=100)] = 20,
) -> dict[str, Any]:
    """Find possible duplicate people using names, dates, and birth places.

    This is a review aid, not proof of duplication. Inspect both records and
    their sources before merging.
    """

    body: dict[str, Any] = {
        "select": [
            "handle",
            "gramps_id",
            "primary_name.first_name",
            "primary_name.surname_list[0].surname",
            "birth.date",
            "death.date",
            "birth.place.title",
        ],
        "limit": 1000,
        "count": True,
    }
    if surname:
        body["where_expr"] = "surname == Env.SURNAME"
        body["env"] = {"SURNAME": surname}
    payload = await client(ctx).post_json("/api/people/query/", json=body)
    people = []
    for item in payload.get("items", []):
        people.append(
            {
                "handle": item.get("handle"),
                "gramps_id": item.get("gramps_id"),
                "given_name": item.get("primary_name.first_name"),
                "surname": item.get("primary_name.surname_list[0].surname"),
                "birth_year": _year(
                    (item.get("birth.date") or {}).get("year")
                ),
                "death_year": _year(
                    (item.get("death.date") or {}).get("year")
                ),
                "birth_place": item.get("birth.place.title"),
            }
        )
    candidates = []
    for index, left in enumerate(people):
        for right in people[index + 1 :]:
            score = _duplicate_score(left, right)
            if score >= threshold:
                candidates.append(
                    {
                        "score": score,
                        "left": left,
                        "right": right,
                    }
                )
    candidates.sort(key=lambda item: cast(float, item["score"]), reverse=True)
    return {
        "threshold": threshold,
        "examined": len(people),
        "has_more": bool(payload.get("next_after")),
        "candidates": candidates[:limit],
    }


async def gramps_find_uncited_records(
    ctx: Context,
    object_type: Literal["person", "family", "event", "place"],
    limit: Annotated[int, Field(ge=1, le=200)] = 100,
) -> dict[str, Any]:
    """List records that have no citations."""

    path = {
        "person": "people",
        "family": "families",
        "event": "events",
        "place": "places",
    }[object_type]
    selects = {
        "person": [
            "handle",
            "gramps_id",
            "primary_name.first_name",
            "primary_name.surname_list[0].surname",
        ],
        "family": ["handle", "gramps_id"],
        "event": ["handle", "gramps_id", "type", "date", "description"],
        "place": ["handle", "gramps_id", "name.value"],
    }
    body = {
        "where_expr": "len(citations) == 0",
        "select": selects[object_type],
        "limit": limit,
        "count": True,
    }
    payload = await client(ctx).post_json(f"/api/{path}/query/", json=body)
    items = payload.get("items", [])
    return {
        "object_type": object_type,
        "count": len(items),
        "has_more": bool(payload.get("next_after")),
        "items": items,
    }


async def gramps_find_broken_media(
    ctx: Context,
    page: Annotated[int, Field(ge=1, le=10000)] = 1,
    pagesize: Annotated[int, Field(ge=1, le=100)] = 50,
) -> dict[str, Any]:
    """List media records whose files are missing from storage."""

    payload = await client(ctx).get_list(
        "/api/media/",
        params={
            "filemissing": "true",
            "page": page,
            "pagesize": pagesize,
            "strip": "true",
        },
    )
    return {"object_type": "media", **pagination(page, pagesize, payload)}


async def wait_for_task(
    ctx: Context,
    task_id: str,
    *,
    timeout: float = 120.0,
    poll_interval: float = 2.0,
) -> dict[str, Any]:
    """Poll a background task until it reaches a terminal state."""

    import asyncio
    import time

    started = time.monotonic()
    while True:
        payload = await client(ctx).get_json(f"/api/tasks/{task_id}")
        state = str(payload.get("state") or payload.get("status") or "").upper()
        if state in {"SUCCESS", "SUCCEEDED"}:
            return payload
        if state in {"FAILURE", "FAILED", "LOST"}:
            info = payload.get("info") or payload.get("result") or state
            raise ToolError(f"Task {task_id} failed: {info}")
        elapsed = time.monotonic() - started
        if elapsed >= timeout:
            raise ToolError(
                f"Task {task_id} did not finish within {timeout:.0f} seconds "
                f"(state: {state or 'unknown'})."
            )
        await ctx.report_progress(
            min(elapsed, timeout),
            timeout,
            f"Waiting for task {task_id} ({state or 'pending'})",
        )
        await asyncio.sleep(min(poll_interval, max(timeout - elapsed, 0.1)))


async def gramps_wait_for_task(
    ctx: Context,
    task_id: Annotated[
        str,
        Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9-]+$"),
    ],
    timeout: Annotated[float, Field(ge=1, le=600)] = 120,
    poll_interval: Annotated[float, Field(ge=0.2, le=30)] = 2,
) -> dict[str, Any]:
    """Wait for a background task and return its final result."""

    return {"task": await wait_for_task(
        ctx, task_id, timeout=timeout, poll_interval=poll_interval
    )}


async def gramps_get_data_quality_report(
    ctx: Context,
    options: dict[str, Any] | None = None,
    timeout: Annotated[float, Field(ge=1, le=600)] = 120,
    poll_interval: Annotated[float, Field(ge=0.2, le=30)] = 2,
) -> dict[str, Any]:
    """Run Gramps' verification checks and return parsed findings."""

    allowed = {
        "oldage",
        "hwdif",
        "cspace",
        "cbspan",
        "yngmar",
        "oldmar",
        "oldmom",
        "yngmom",
        "yngdad",
        "olddad",
        "wedder",
        "mxchildmom",
        "mxchilddad",
        "lngwdw",
        "oldunm",
        "estimate_age",
        "invdate",
        "locale",
    }
    unknown = set(options or {}) - allowed
    if unknown:
        raise ToolError(f"Unknown verification options: {', '.join(sorted(unknown))}")
    params: dict[str, Any] = {}
    for key, value in (options or {}).items():
        if isinstance(value, bool):
            params[key] = "true" if value else "false"
        else:
            params[key] = value
    payload = await client(ctx).post_json(
        "/api/trees/-/verify", params=params
    )
    task = payload.get("task") if isinstance(payload, dict) else None
    if not task or not task.get("id"):
        return {"result": payload}
    finished = await wait_for_task(
        ctx, task["id"], timeout=timeout, poll_interval=poll_interval
    )
    raw = finished.get("info") or finished.get("result") or "[]"
    try:
        findings = json.loads(raw) if isinstance(raw, str) else raw
    except json.JSONDecodeError:
        findings = []
    if not isinstance(findings, list):
        findings = []
    counts: dict[str, int] = {}
    for finding in findings:
        severity = str(finding.get("severity", "unknown"))
        counts[severity] = counts.get(severity, 0) + 1
    return {
        "task_id": task["id"],
        "counts": counts,
        "findings": findings,
    }


QUALITY_TOOLS = [
    gramps_find_duplicate_people,
    gramps_find_uncited_records,
    gramps_find_broken_media,
    gramps_wait_for_task,
    gramps_get_data_quality_report,
]

QUALITY_TITLES = {
    "gramps_find_duplicate_people": "Find duplicate people",
    "gramps_find_uncited_records": "Find uncited records",
    "gramps_find_broken_media": "Find broken media",
    "gramps_wait_for_task": "Wait for a background task",
    "gramps_get_data_quality_report": "Get a data quality report",
}


def register_quality_tools(mcp: Any) -> None:
    from .shared import READ_ONLY

    for func in QUALITY_TOOLS:
        mcp.tool(
            name=func.__name__,
            title=QUALITY_TITLES[func.__name__],
            description=func.__doc__,
            annotations=READ_ONLY,
        )(tool_errors(func))
from __future__ import annotations

import json
from difflib import SequenceMatcher
from typing import Annotated, Any, Literal, cast

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from .shared import OBJECT_PATHS, client, pagination, tool_errors


DEFAULT_DUPLICATE_THRESHOLDS = {
    "person": 0.82,
    "place": 0.75,
    "source": 0.70,
    "media": 0.55,
    "family": 0.80,
}

_DUPLICATE_SELECTS = {
    "person": [
        "handle",
        "gramps_id",
        "primary_name.first_name",
        "primary_name.surname_list[0].surname",
        "birth.date",
        "death.date",
        "birth.place.title",
    ],
    "place": [
        "handle",
        "gramps_id",
        "name.value",
        "place_type",
        "lat",
        "long",
        "title",
    ],
    "source": [
        "handle",
        "gramps_id",
        "title",
        "author",
        "pubinfo",
        "abbrev",
    ],
    "media": [
        "handle",
        "gramps_id",
        "desc",
        "path",
        "mime",
        "checksum",
    ],
    "family": [
        "handle",
        "gramps_id",
        "father_handle",
        "mother_handle",
        "child_ref_list",
        "type",
        "father.surname as father_surname",
        "mother.surname as mother_surname",
    ],
}


def _type_string(value: Any) -> str:
    if isinstance(value, dict):
        return str(value.get("string") or value.get("value") or "")
    return str(value or "")


def _basename(path: Any) -> str:
    text = str(path or "").replace("\\", "/")
    return text.rsplit("/", 1)[-1]


def _jaccard(left: set[str], right: set[str]) -> float:
    if not left and not right:
        return 0.0
    union = left | right
    return len(left & right) / len(union) if union else 0.0


def _child_handles(value: Any) -> set[str]:
    handles: set[str] = set()
    if not isinstance(value, list):
        return handles
    for item in value:
        if isinstance(item, str):
            handles.add(item)
        elif isinstance(item, dict):
            ref = item.get("ref") or item.get("handle")
            if isinstance(ref, str):
                handles.add(ref)
    return handles


def _normalize_duplicate_record(
    object_type: str, item: dict[str, Any]
) -> dict[str, Any]:
    if object_type == "person":
        return {
            "handle": item.get("handle"),
            "gramps_id": item.get("gramps_id"),
            "given_name": item.get("primary_name.first_name"),
            "surname": item.get("primary_name.surname_list[0].surname"),
            "birth_year": _year((item.get("birth.date") or {}).get("year")),
            "death_year": _year((item.get("death.date") or {}).get("year")),
            "birth_place": item.get("birth.place.title"),
        }
    if object_type == "place":
        return {
            "handle": item.get("handle"),
            "gramps_id": item.get("gramps_id"),
            "name": item.get("name.value"),
            "place_type": _type_string(item.get("place_type")),
            "lat": item.get("lat"),
            "long": item.get("long"),
            "title": item.get("title"),
        }
    if object_type == "source":
        return {
            "handle": item.get("handle"),
            "gramps_id": item.get("gramps_id"),
            "title": item.get("title"),
            "author": item.get("author"),
            "pubinfo": item.get("pubinfo"),
            "abbrev": item.get("abbrev"),
        }
    if object_type == "media":
        return {
            "handle": item.get("handle"),
            "gramps_id": item.get("gramps_id"),
            "desc": item.get("desc"),
            "path": item.get("path"),
            "mime": item.get("mime"),
            "checksum": item.get("checksum"),
        }
    return {
        "handle": item.get("handle"),
        "gramps_id": item.get("gramps_id"),
        "father_handle": item.get("father_handle"),
        "mother_handle": item.get("mother_handle"),
        "child_ref_list": item.get("child_ref_list"),
        "type": _type_string(item.get("type")),
        "father_surname": item.get("father_surname")
        or item.get("father.surname"),
        "mother_surname": item.get("mother_surname")
        or item.get("mother.surname"),
    }


def _duplicate_evidence(
    object_type: str, left: dict[str, Any], right: dict[str, Any]
) -> tuple[float, dict[str, Any]]:
    if object_type == "person":
        evidence = {
            "surname": round(
                _similarity(left.get("surname"), right.get("surname")), 4
            ),
            "given_name": round(
                _similarity(left.get("given_name"), right.get("given_name")), 4
            ),
            "birth_year_match": bool(
                left.get("birth_year")
                and left.get("birth_year") == right.get("birth_year")
            ),
            "death_year_match": bool(
                left.get("death_year")
                and left.get("death_year") == right.get("death_year")
            ),
            "birth_place": round(
                _similarity(left.get("birth_place"), right.get("birth_place")), 4
            ),
        }
        score = _duplicate_score(left, right)
        return score, evidence
    if object_type == "place":
        name = _similarity(left.get("name"), right.get("name"))
        coordinates = (
            1.0
            if left.get("lat")
            and left.get("long")
            and left.get("lat") == right.get("lat")
            and left.get("long") == right.get("long")
            else 0.0
        )
        place_type = _similarity(
            left.get("place_type"), right.get("place_type")
        )
        score = round(0.60 * name + 0.25 * coordinates + 0.15 * place_type, 4)
        return score, {
            "name": round(name, 4),
            "coordinates": coordinates,
            "place_type": round(place_type, 4),
        }
    if object_type == "source":
        title = _similarity(left.get("title"), right.get("title"))
        author = _similarity(left.get("author"), right.get("author"))
        pubinfo = _similarity(left.get("pubinfo"), right.get("pubinfo"))
        abbrev = _similarity(left.get("abbrev"), right.get("abbrev"))
        score = round(
            0.60 * title + 0.20 * author + 0.10 * pubinfo + 0.10 * abbrev,
            4,
        )
        return score, {
            "title": round(title, 4),
            "author": round(author, 4),
            "pubinfo": round(pubinfo, 4),
            "abbrev": round(abbrev, 4),
        }
    if object_type == "media":
        checksum_match = bool(
            left.get("checksum")
            and right.get("checksum")
            and left.get("checksum") == right.get("checksum")
        )
        desc = _similarity(left.get("desc"), right.get("desc"))
        basename = _similarity(_basename(left.get("path")), _basename(right.get("path")))
        mime = _similarity(left.get("mime"), right.get("mime"))
        if left.get("checksum") and right.get("checksum"):
            score = round(
                0.55 * (1.0 if checksum_match else 0.0)
                + 0.20 * desc
                + 0.15 * basename
                + 0.10 * mime,
                4,
            )
        else:
            score = round(0.45 * desc + 0.35 * basename + 0.20 * mime, 4)
        return score, {
            "checksum_match": checksum_match,
            "description": round(desc, 4),
            "basename": round(basename, 4),
            "mime": round(mime, 4),
        }
    father = _similarity(
        left.get("father_surname"), right.get("father_surname")
    )
    mother = _similarity(
        left.get("mother_surname"), right.get("mother_surname")
    )
    child_jaccard = _jaccard(
        _child_handles(left.get("child_ref_list")),
        _child_handles(right.get("child_ref_list")),
    )
    family_type = _similarity(left.get("type"), right.get("type"))
    score = round(
        0.40 * father
        + 0.40 * mother
        + 0.10 * child_jaccard
        + 0.10 * family_type,
        4,
    )
    return score, {
        "father_surname": round(father, 4),
        "mother_surname": round(mother, 4),
        "child_jaccard": round(child_jaccard, 4),
        "type": round(family_type, 4),
    }


def _completeness(record: dict[str, Any]) -> int:
    ignored = {"handle", "gramps_id"}
    return sum(
        1
        for key, value in record.items()
        if key not in ignored
        and value is not None
        and value != ""
        and value != []
        and value != {}
    )


def _suggested_phoenix(
    left: dict[str, Any], right: dict[str, Any]
) -> str | None:
    left_handle = left.get("handle")
    right_handle = right.get("handle")
    if not isinstance(left_handle, str) or not isinstance(right_handle, str):
        return left_handle if isinstance(left_handle, str) else right_handle
    left_key = (-_completeness(left), left_handle)
    right_key = (-_completeness(right), right_handle)
    return left_handle if left_key <= right_key else right_handle


async def _query_duplicate_records(
    ctx: Context, object_type: str, scan_limit: int
) -> tuple[list[dict[str, Any]], bool]:
    items: list[dict[str, Any]] = []
    after: str | None = None
    has_more = False
    while len(items) < scan_limit:
        remaining = scan_limit - len(items)
        body: dict[str, Any] = {
            "select": _DUPLICATE_SELECTS[object_type],
            "limit": min(1000, remaining),
            "count": True,
        }
        if after:
            body["after"] = after
        payload = await client(ctx).post_json(
            f"/api/{OBJECT_PATHS[object_type]}/query/", json=body
        )
        page = payload.get("items", []) if isinstance(payload, dict) else []
        if not isinstance(page, list):
            page = []
        items.extend(item for item in page if isinstance(item, dict))
        next_after = payload.get("next_after") if isinstance(payload, dict) else None
        if not next_after or not page:
            has_more = False
            break
        if len(items) >= scan_limit:
            has_more = True
            break
        if next_after == after:
            has_more = True
            break
        after = str(next_after)
    return items[:scan_limit], has_more


async def gramps_find_duplicate_candidates(
    ctx: Context,
    object_type: Literal["person", "place", "source", "media", "family"],
    threshold: Annotated[float | None, Field(ge=0.5, le=1.0)] = None,
    limit: Annotated[int, Field(ge=1, le=100)] = 20,
    scan_limit: Annotated[int, Field(ge=2, le=2000)] = 500,
) -> dict[str, Any]:
    """Find possible duplicate records for review; scores are not proof.

    Candidates never trigger a merge. Inspect both records and their evidence,
    then use gramps_preview_merge or gramps_plan_merge before deciding.
    """

    resolved_threshold = (
        DEFAULT_DUPLICATE_THRESHOLDS[object_type]
        if threshold is None
        else threshold
    )
    raw_items, has_more = await _query_duplicate_records(
        ctx, object_type, scan_limit
    )
    records = [
        _normalize_duplicate_record(object_type, item) for item in raw_items
    ]
    candidates: list[dict[str, Any]] = []
    for index, left in enumerate(records):
        for right in records[index + 1 :]:
            score, evidence = _duplicate_evidence(object_type, left, right)
            if score >= resolved_threshold:
                candidates.append(
                    {
                        "score": score,
                        "left": left,
                        "right": right,
                        "evidence": evidence,
                        "suggested_phoenix_handle": _suggested_phoenix(
                            left, right
                        ),
                    }
                )
    candidates.sort(key=lambda item: cast(float, item["score"]), reverse=True)
    return {
        "object_type": object_type,
        "threshold": resolved_threshold,
        "examined": len(records),
        "scan_limit": scan_limit,
        "has_more": has_more,
        "candidate_count": len(candidates),
        "candidates_truncated": len(candidates) > limit,
        "candidates": candidates[:limit],
    }


def _similarity(left: str | None, right: str | None) -> float:
    if not left or not right:
        return 0.0
    return SequenceMatcher(
        None, str(left).lower(), str(right).lower()
    ).ratio()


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
    gramps = client(ctx)
    while True:
        payload = await gramps.get_json(f"/api/tasks/{task_id}", use_cache=False)
        state = str(payload.get("state") or payload.get("status") or "").upper()
        if state in {"SUCCESS", "SUCCEEDED"}:
            await gramps.cache_clear()
            return payload
        if state in {"FAILURE", "FAILED", "LOST"}:
            await gramps.cache_clear()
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
    gramps_find_duplicate_candidates,
    gramps_find_uncited_records,
    gramps_find_broken_media,
    gramps_wait_for_task,
    gramps_get_data_quality_report,
]

QUALITY_TITLES = {
    "gramps_find_duplicate_people": "Find duplicate people",
    "gramps_find_duplicate_candidates": "Find duplicate candidates",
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
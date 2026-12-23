"""Read-only Gramps tree snapshots.

The reader pages through the regular object endpoints, optionally restricts
the read to an ancestor/descendant scope, expands referenced records, and
captures transaction bounds so a comparison can report concurrent writes.
It never issues a mutating request.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Literal
from urllib.parse import quote

from .client import iter_list_pages
from .evidence import _is_thin_record
from .shared import OBJECT_PATHS, client as context_client
from .tree_model import Issue, TreeSnapshot, from_gramps_objects

READ_TYPES = (
    "person",
    "family",
    "event",
    "place",
    "source",
    "citation",
    "note",
    "media",
    "repository",
)

DEFAULT_MAX_OBJECTS = 100_000


@dataclass(frozen=True, slots=True)
class TreeScope:
    """A root person plus ancestor/descendant expansion."""

    root: str
    direction: Literal["ancestors", "descendants", "both"] = "both"
    generations: int = 5


def _resolve_client(gramps: Any) -> Any:
    if hasattr(gramps, "get_json"):
        return gramps
    return context_client(gramps)


def _coerce_scope(scope: TreeScope | dict[str, Any] | str | None) -> TreeScope | None:
    if scope is None:
        return None
    if isinstance(scope, TreeScope):
        return scope
    if isinstance(scope, str):
        return TreeScope(root=scope)
    root = scope.get("root") or scope.get("gramps_id") or scope.get("handle")
    if not root:
        return None
    direction = str(scope.get("direction") or "both")
    if direction not in {"ancestors", "descendants", "both"}:
        raise ValueError("scope.direction must be ancestors, descendants, or both")
    generations = int(scope.get("generations") or 5)
    return TreeScope(
        root=str(root),
        direction=direction,  # type: ignore[arg-type]
        generations=max(1, min(generations, 20)),
    )


async def read_transaction_bounds(
    gramps: Any,
) -> tuple[int | None, int | None]:
    """Return ``(oldest_id, newest_id)`` from the first history page."""

    client = _resolve_client(gramps)
    try:
        payload = await client.get_json(
            "/api/transactions/history/",
            params={
                "pagesize": 100,
                "sort": "-id",
                "old": "false",
                "new": "false",
            },
            use_cache=False,
        )
    except Exception:
        return None, None
    items = payload if isinstance(payload, list) else payload.get("items", [])
    ids: list[int] = [
        int(item["id"])
        for item in items
        if isinstance(item, dict) and isinstance(item.get("id"), int)
    ]
    if not ids:
        return None, None
    return min(ids), max(ids)


async def _list_page(client: Any, path: str, params: dict[str, Any]) -> dict[str, Any]:
    if hasattr(client, "get_list"):
        return await client.get_list(path, params=params, use_cache=False)
    payload = await client.get_json(path, params=params, use_cache=False)
    if isinstance(payload, list):
        return {"items": payload, "total": None}
    if isinstance(payload, dict) and isinstance(payload.get("items"), list):
        return payload
    return {"items": [], "total": None}


async def _read_all_type(
    gramps: Any,
    object_type: str,
    *,
    max_objects: int,
) -> tuple[list[dict[str, Any]], bool]:
    client = _resolve_client(gramps)
    path = f"/api/{OBJECT_PATHS[object_type]}/"
    items: list[dict[str, Any]] = []
    if not hasattr(client, "get_list"):
        page = 1
        while True:
            payload = await _list_page(
                client,
                path,
                {
                    "page": page,
                    "pagesize": 100,
                    "strip": "true",
                },
            )
            page_items = payload.get("items", [])
            if not isinstance(page_items, list):
                page_items = []
            items.extend(item for item in page_items if isinstance(item, dict))
            if len(items) >= max_objects:
                return items[:max_objects], True
            if len(page_items) < 100:
                break
            page += 1
        return items, False

    async for payload in iter_list_pages(
        client,
        path,
        params={"strip": "true"},
        page_size=100,
        use_cache=False,
    ):
        page_items = payload.get("items", [])
        if not isinstance(page_items, list):
            page_items = []
        items.extend(item for item in page_items if isinstance(item, dict))
        if len(items) >= max_objects:
            return items[:max_objects], True
    return items, False


async def _people_for_rule(
    gramps: Any,
    rule_name: str,
    gramps_id: str,
    generations: int,
) -> set[str]:
    client = _resolve_client(gramps)
    rules = {
        "function": "and",
        "rules": [
            {
                "name": rule_name,
                "values": [gramps_id, str(generations + 1)],
            }
        ],
    }
    handles: set[str] = set()
    page = 1
    while True:
        payload = await _list_page(
            client,
            "/api/people/",
            {
                "rules": json.dumps(rules, separators=(",", ":")),
                "page": page,
                "pagesize": 100,
                "strip": "true",
            },
        )
        items = payload.get("items", [])
        if not isinstance(items, list) or not items:
            break
        for item in items:
            if isinstance(item, dict) and isinstance(item.get("handle"), str):
                handles.add(item["handle"])
        if len(items) < 100:
            break
        page += 1
    return handles


async def expand_scope(
    gramps: Any,
    scope: TreeScope | dict[str, Any] | str | None,
) -> set[str]:
    """Return the person handles selected by ``scope``."""

    resolved = _coerce_scope(scope)
    if resolved is None:
        return set()
    client = _resolve_client(gramps)
    root = resolved.root
    handles: set[str] = set()
    # Resolve the root explicitly.  A Gramps ID is not a handle, and a handle
    # may contain '-' or start with 'I', so syntax heuristics are unsafe.
    root_handle: str | None = None
    gramps_id = root
    try:
        person = await client.get_json(
            f"/api/people/{quote(root, safe='')}", use_cache=False
        )
    except Exception:
        person = None
    if isinstance(person, dict) and isinstance(person.get("handle"), str):
        root_handle = str(person["handle"])
        handles.add(root_handle)
        if person.get("gramps_id"):
            gramps_id = str(person["gramps_id"])
        else:
            # Without a Gramps ID the generation rules cannot be evaluated.
            return handles
    if resolved.direction in {"ancestors", "both"}:
        handles.update(
            await _people_for_rule(
                client,
                "IsLessThanNthGenerationAncestorOf",
                gramps_id,
                resolved.generations,
            )
        )
    if resolved.direction in {"descendants", "both"}:
        handles.update(
            await _people_for_rule(
                client,
                "IsLessThanNthGenerationDescendantOf",
                gramps_id,
                resolved.generations,
            )
        )
    return handles


def _reference_handles(object_type: str, obj: dict[str, Any]) -> dict[str, set[str]]:
    """Extract referenced handles from a raw Gramps object."""

    found: dict[str, set[str]] = {}

    def add(target_type: str, value: Any) -> None:
        if isinstance(value, str) and value:
            found.setdefault(target_type, set()).add(value)
        elif isinstance(value, dict):
            ref = value.get("ref") or value.get("handle")
            if isinstance(ref, str) and ref:
                found.setdefault(target_type, set()).add(ref)

    def add_list(target_type: str, values: Any) -> None:
        if isinstance(values, list):
            for value in values:
                add(target_type, value)

    if object_type == "person":
        add_list("event", obj.get("event_ref_list"))
        add_list("family", obj.get("family_list"))
        add_list("family", obj.get("parent_family_list"))
        add_list("person", obj.get("person_ref_list"))
    elif object_type == "family":
        add("person", obj.get("father_handle"))
        add("person", obj.get("mother_handle"))
        add_list("person", obj.get("child_ref_list"))
        add_list("event", obj.get("event_ref_list"))
    elif object_type == "event":
        add("place", obj.get("place"))
    elif object_type == "place":
        add_list("place", obj.get("placeref_list"))
    elif object_type == "source":
        add_list("repository", obj.get("reporef_list"))
    elif object_type == "citation":
        add("source", obj.get("source_handle"))
    for field_name, target_type in (
        ("note_list", "note"),
        ("citation_list", "citation"),
        ("media_list", "media"),
    ):
        add_list(target_type, obj.get(field_name))
    return found


async def _fetch_handles(
    gramps: Any,
    object_type: str,
    handles: Iterable[str],
) -> list[dict[str, Any]]:
    client = _resolve_client(gramps)
    ordered = list(
        dict.fromkeys(
            handle for handle in handles if isinstance(handle, str) and handle
        )
    )
    if not ordered:
        return []
    path = f"/api/{OBJECT_PATHS[object_type]}/"
    fetched: dict[str, dict[str, Any]] = {}

    async def fetch_individual(missing: list[str]) -> None:
        if not missing:
            return
        requests = [(f"{path}{quote(handle, safe='')}", None) for handle in missing]
        if hasattr(client, "get_many_json"):
            results = await client.get_many_json(requests, use_cache=False)
            for handle, result in zip(missing, results):
                if getattr(result, "ok", False) and isinstance(result.data, dict):
                    fetched[handle] = result.data
            return
        for handle, (request_path, _) in zip(missing, requests):
            try:
                payload = await client.get_json(request_path, use_cache=False)
            except Exception:
                continue
            if isinstance(payload, dict):
                fetched[handle] = payload

    for start in range(0, len(ordered), 100):
        chunk = ordered[start : start + 100]
        items: list[Any] | None = None
        try:
            payload = await _list_page(
                client,
                path,
                {
                    "handles": ",".join(chunk),
                    "page": 1,
                    "pagesize": len(chunk),
                    "strip": "true",
                },
            )
            raw_items = payload.get("items")
            items = raw_items if isinstance(raw_items, list) else []
        except Exception:
            items = None
        if items is None:
            await fetch_individual(chunk)
            continue
        returned: set[str] = set()
        for item in items:
            if not isinstance(item, dict):
                continue
            handle = item.get("handle")
            if isinstance(handle, str) and handle:
                if _is_thin_record(item):
                    # A list projection is not a full tree record; fetch
                    # the complete object before using it in a snapshot.
                    continue
                fetched[handle] = item
                returned.add(handle)
        await fetch_individual([handle for handle in chunk if handle not in returned])
    return [fetched[handle] for handle in ordered if handle in fetched]


async def _read_scoped(
    gramps: Any,
    scope: TreeScope,
    *,
    max_objects: int,
    progress: Callable[[int, str], None] | None,
) -> tuple[dict[str, list[dict[str, Any]]], list[Issue]]:
    client = _resolve_client(gramps)
    person_handles = await expand_scope(client, scope)
    objects: dict[str, list[dict[str, Any]]] = {kind: [] for kind in READ_TYPES}
    seen: dict[str, set[str]] = {kind: set() for kind in READ_TYPES}
    issues: list[Issue] = []
    pending: dict[str, set[str]] = {"person": set(person_handles)}
    total = 0

    while any(pending.values()):
        progress_made = False
        for object_type in READ_TYPES:
            handles = pending.get(object_type, set()) - seen[object_type]
            if not handles:
                continue
            pending[object_type] = set()
            seen[object_type].update(handles)
            fetched = await _fetch_handles(client, object_type, sorted(handles))
            if len(fetched) < len(handles):
                issues.append(
                    Issue(
                        message=(
                            f"Could not read {len(handles) - len(fetched)} "
                            f"{object_type} record(s) referenced by the scope"
                        ),
                        level="warning",
                    )
                )
            for obj in fetched:
                objects[object_type].append(obj)
                total += 1
                if total > max_objects:
                    raise ValueError(
                        f"Scoped read exceeds diff_max_records ({max_objects}); "
                        "narrow the scope or raise the limit"
                    )
                for target_type, target_handles in _reference_handles(
                    object_type, obj
                ).items():
                    if target_type not in seen:
                        continue
                    new = target_handles - seen[target_type]
                    if new:
                        pending.setdefault(target_type, set()).update(new)
                        progress_made = True
            if progress is not None:
                progress(total, f"Read {object_type} records")
        if not progress_made and not any(pending.values()):
            break
    return objects, issues


async def read_gramps_tree(
    gramps: Any,
    *,
    scope: TreeScope | dict[str, Any] | str | None = None,
    max_objects: int = DEFAULT_MAX_OBJECTS,
    progress: Callable[[int, str], None] | None = None,
) -> TreeSnapshot:
    """Read a Gramps tree into a canonical snapshot without writing."""

    client = _resolve_client(gramps)
    before = await read_transaction_bounds(client)
    issues: list[Issue] = []
    resolved_scope = _coerce_scope(scope)
    if resolved_scope is not None:
        objects, issues = await _read_scoped(
            client,
            resolved_scope,
            max_objects=max_objects,
            progress=progress,
        )
    else:
        objects = {}
        total = 0
        for object_type in READ_TYPES:
            items, truncated = await _read_all_type(
                client, object_type, max_objects=max_objects - total
            )
            objects[object_type] = items
            total += len(items)
            if progress is not None:
                progress(total, f"Read {object_type} records")
            if truncated or total >= max_objects:
                if total >= max_objects:
                    issues.append(
                        Issue(
                            message=(
                                f"Tree read stopped at diff_max_records "
                                f"({max_objects}); use a scope or raise the limit"
                            ),
                            level="warning",
                        )
                    )
                break
    snapshot = from_gramps_objects(objects, source_kind="gramps")
    snapshot.issues.extend(issues)
    after = await read_transaction_bounds(client)
    snapshot.latest_transaction_id = after[1]
    snapshot.concurrent_changes = (
        before[1] is not None and after[1] is not None and before[1] != after[1]
    )
    return snapshot


async def read_etags(
    gramps: Any,
    handles_by_type: dict[str, Iterable[str]],
    *,
    max_concurrency: int = 4,
) -> dict[str, str]:
    """Fetch current ETags for the given handles, keyed by handle."""

    client = _resolve_client(gramps)
    semaphore = asyncio.Semaphore(max(1, min(int(max_concurrency), 32)))
    etags: dict[str, str] = {}

    async def fetch(object_type: str, handle: str) -> None:
        path = f"/api/{OBJECT_PATHS[object_type]}/{quote(handle, safe='')}"
        async with semaphore:
            try:
                if hasattr(client, "get_response"):
                    response = await client.get_response(path, use_cache=False)
                    etag = response.headers.get("ETag")
                else:
                    await client.get_json(path, use_cache=False)
                    etag = None
            except Exception:
                return
            if etag:
                etags[handle] = etag

    seen: set[tuple[str, str]] = set()
    tasks = []
    for object_type, handles in handles_by_type.items():
        if object_type not in OBJECT_PATHS:
            continue
        for handle in handles:
            key = (object_type, handle)
            if key in seen:
                continue
            seen.add(key)
            tasks.append(fetch(object_type, handle))
    if tasks:
        await asyncio.gather(*tasks)
    return etags


__all__ = [
    "DEFAULT_MAX_OBJECTS",
    "READ_TYPES",
    "TreeScope",
    "expand_scope",
    "read_etags",
    "read_gramps_tree",
    "read_transaction_bounds",
]

from __future__ import annotations

import mimetypes
import re
from copy import deepcopy
from functools import wraps
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import quote

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from .audit import audit_tool
from .client import GrampsApiError
from .tool_catalog import compose_description
from .toolsets import tool_enabled
from .validation import validate_object
from .write_journal import (
    build_request_hash,
    current_recorder,
    new_client_handle,
    record_fingerprint,
    sha256_bytes,
)
from .write_safety import journal_tool
from .shared import (
    CLASS_NAMES,
    OBJECT_PATHS,
    DELETE,
    UPDATE,
    WRITE,
    WritableObjectType,
    client,
    settings,
    tool_errors,
)

_HANDLE_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_READ_ONLY_FIELDS = {
    "backlinks",
    "change",
    "extended",
    "profile",
    "soundex",
}

class ETagConflictError(ToolError):
    """The object changed after a proposal or caller captured its ETag."""

    def __init__(
        self,
        object_type: str,
        handle: str,
        expected: str | None,
        actual: str | None,
    ):
        self.object_type = object_type
        self.handle = handle
        self.expected = expected
        self.actual = actual
        super().__init__(
            f"{object_type} {handle} changed since it was read "
            f"(expected ETag {expected or 'none'}, current {actual or 'none'})."
        )


_EXAMPLES: dict[str, str] = {
    "person": (
        '{"given_name": "Ada", "surname": "Lovelace", "gender": "female"} '
        "or a full Gramps Person object with primary_name, event_ref_list, etc."
    ),
    "family": (
        '{"father_handle": "...", "mother_handle": "...", '
        '"child_handles": ["..."]}. Handles must come from search/list tools.'
    ),
    "event": (
        '{"type": "Birth", "date": {"dateval": [1, 2, 1820, false]}, '
        '"place": "<place handle>", "description": "..."}.'
    ),
    "place": '{"name": "Cork", "place_type": "City", "lat": "51.9", "long": "-8.48"}.',
    "source": '{"title": "Parish register", "author": "...", "pubinfo": "..."}.',
    "citation": '{"source_handle": "...", "page": "12", "confidence": 2}.',
    "note": '{"text": "Research note", "type": "Research"}.',
    "media": '{"desc": "Portrait", "path": "portrait.jpg", "mime": "image/jpeg"}.',
    "repository": '{"name": "National Archives", "type": "Archive"}.',
    "tag": '{"name": "Needs research", "color": "#ffcc00"}.',
}


def _validate_handle(handle: str, field_name: str = "handle") -> str:
    if not _HANDLE_RE.fullmatch(handle):
        raise ValueError(f"{field_name} must be an opaque Gramps handle")
    return handle


def _normalize(data: dict[str, Any], object_type: str, handle: str | None) -> dict[str, Any]:
    """Turn friendly input into a Gramps object dictionary.

    Gramps Web accepts its native object shape. A few harmless aliases make
    the write tools easier for a model to use without hiding the full object.
    """

    if not isinstance(data, dict):
        raise ValueError("data must be a JSON object")
    result = deepcopy(data)
    for field_name in _READ_ONLY_FIELDS | {"_class"}:
        result.pop(field_name, None)

    if object_type == "person":
        given = result.pop("given_name", None) or result.pop("first_name", None)
        surname = result.pop("surname", None)
        if "primary_name" not in result and (given or surname):
            primary_name: dict[str, Any] = {}
            if given:
                primary_name["first_name"] = given
            if surname:
                primary_name["surname_list"] = [{"surname": surname}]
            result["primary_name"] = primary_name
        if isinstance(result.get("primary_name"), str):
            result["primary_name"] = {"first_name": result["primary_name"]}
        if isinstance(result.get("gender"), str):
            genders = {"female": 0, "male": 1, "unknown": 2, "other": 3}
            key = result["gender"].strip().lower()
            if key not in genders:
                raise ValueError("gender must be female, male, unknown, or other")
            result["gender"] = genders[key]
        event_handles = result.pop("event_handles", None)
        if event_handles:
            result["event_ref_list"] = [
                {"_class": "EventRef", "ref": _validate_handle(item), "role": "Primary"}
                for item in event_handles
            ]

    elif object_type == "family":
        child_handles = result.pop("child_handles", None)
        if child_handles:
            result["child_ref_list"] = [
                {"_class": "ChildRef", "ref": _validate_handle(item)}
                for item in child_handles
            ]
        for key in ("father_handle", "mother_handle"):
            if result.get(key):
                result[key] = _validate_handle(result[key], key)

    elif object_type == "event":
        if "event_type" in result:
            result["type"] = result.pop("event_type")
        if "place_handle" in result:
            result["place"] = _validate_handle(
                result.pop("place_handle"), "place_handle"
            )
        if isinstance(result.get("date"), str):
            result["date"] = {
                "_class": "Date",
                "modifier": 6,
                "text": result["date"],
            }
        if result.get("date") is None:
            result.pop("date", None)

    elif object_type == "place":
        if isinstance(result.get("name"), str):
            result["name"] = {"_class": "PlaceName", "value": result["name"]}
        if "latitude" in result:
            result["lat"] = result.pop("latitude")
        if "longitude" in result:
            result["long"] = result.pop("longitude")

    elif object_type == "citation":
        if "source_handle" in result:
            result["source_handle"] = _validate_handle(
                result["source_handle"], "source_handle"
            )

    elif object_type == "note":
        if isinstance(result.get("text"), str):
            result["text"] = {
                "_class": "StyledText",
                "string": result["text"],
            }

    elif object_type == "media" and "description" in result:
        result.setdefault("desc", result.pop("description"))

    if handle is not None:
        if result.get("handle") not in (None, handle):
            raise ValueError("data.handle does not match the handle argument")
        result["handle"] = handle
    elif result.get("handle") is not None:
        result["handle"] = _validate_handle(result["handle"])

    if not result:
        raise ValueError("data must contain at least one Gramps field")
    result["_class"] = CLASS_NAMES[object_type]
    validate_object(object_type, result)
    return result


def _merge(existing: dict[str, Any], updates: dict[str, Any]) -> dict[str, Any]:
    """Recursively merge updates into an existing object.

    Omitted fields survive. A supplied list replaces the old list, which is
    the least surprising behavior for reference lists.
    """

    merged = deepcopy(existing)
    for key, value in updates.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge(merged[key], value)
        else:
            merged[key] = deepcopy(value)
    return merged


def _changed_object(
    payload: Any, class_name: str, *, prefer_old: bool = False
) -> dict[str, Any] | None:
    if isinstance(payload, dict):
        changes = [payload]
    elif isinstance(payload, list):
        changes = payload
    else:
        return None
    order = ("old", "new") if prefer_old else ("new", "old")
    for key in order:
        for change in changes:
            if not isinstance(change, dict):
                continue
            obj = change.get(key)
            if isinstance(obj, dict) and obj.get("_class") == class_name:
                return obj
    return None


def _summary(
    payload: Any,
    object_type: str,
    operation: str,
    *,
    handle: str | None = None,
) -> dict[str, Any]:
    obj = _changed_object(
        payload, CLASS_NAMES[object_type], prefer_old=operation == "deleted"
    )
    if obj:
        handle = obj.get("handle") or handle
    return {
        "operation": operation,
        "object_type": object_type,
        "handle": handle,
        "gramps_id": obj.get("gramps_id") if obj else None,
        "change_count": len(payload) if isinstance(payload, list) else 1,
    }


def _transaction_ids(payload: Any) -> list[int]:
    """Best-effort extraction of transaction IDs from a write response."""

    found: list[int] = []

    def visit(value: Any) -> None:
        if isinstance(value, dict):
            for key in ("transaction_id", "transaction"):
                item = value.get(key)
                if isinstance(item, int) and not isinstance(item, bool):
                    found.append(item)
            ids = value.get("transaction_ids")
            if isinstance(ids, list):
                found.extend(
                    item
                    for item in ids
                    if isinstance(item, int) and not isinstance(item, bool)
                )
            for child in value.values():
                visit(child)
        elif isinstance(value, (list, tuple)):
            for child in value:
                visit(child)

    visit(payload)
    return list(dict.fromkeys(found))


def _write_result_outcome(result: Any) -> str:
    """Classify a direct write result for the write-outcome metric."""

    if isinstance(result, dict):
        if result.get("dry_run"):
            return "dry_run"
        if result.get("needs_reconciliation"):
            return "needs_reconciliation"
        if result.get("conflict") is True:
            return "conflict"
        operation = result.get("operation")
        if operation in {"merge_failed", "aborted"}:
            return str(operation)
        status = result.get("status")
        if isinstance(status, str) and status in {
            "failed",
            "conflict",
            "partial",
            "needs_reconciliation",
        }:
            return status
    return "ok"


def _emit_direct_write_outcome(
    ctx: Any,
    tool: str,
    outcome: str,
    *,
    error_type: str | None = None,
) -> None:
    """Emit direct-write metrics only when no journal batch will do so.

    Journaled writes are counted from ``write_journal`` when their batch
    reaches a terminal state, so this avoids double counting while still
    covering dry-runs, confirmation failures, and journaling-disabled mode.
    """

    if current_recorder() is not None:
        return
    try:
        from .telemetry import emit_write_outcome

        emit_write_outcome(
            ctx,
            tool,
            outcome,
            source="direct",
            error_type=error_type,
        )
    except Exception:
        return


def _direct_write_metrics(tool_name: str) -> Any:
    """Wrap a direct write tool with best-effort outcome metrics."""

    def decorate(inner: Any) -> Any:
        @wraps(inner)
        async def wrapper(ctx: Any, *args: Any, **kwargs: Any) -> Any:
            try:
                result = await inner(ctx, *args, **kwargs)
            except Exception as exc:
                _emit_direct_write_outcome(
                    ctx,
                    tool_name,
                    "error",
                    error_type=type(exc).__name__,
                )
                raise
            _emit_direct_write_outcome(
                ctx, tool_name, _write_result_outcome(result)
            )
            return result

        return wrapper

    return decorate


def _after_object(
    payload: Any, object_type: WritableObjectType
) -> dict[str, Any] | None:
    obj = _changed_object(payload, CLASS_NAMES[object_type])
    if obj is not None:
        return obj
    class_name = CLASS_NAMES[object_type]
    candidates = payload if isinstance(payload, list) else [payload]
    for candidate in candidates:
        if (
            isinstance(candidate, dict)
            and candidate.get("_class") == class_name
        ):
            return candidate
    return None


def _ambiguous_write_error(exc: Exception) -> bool:
    """Classify whether a failed mutation may have reached Gramps."""

    if isinstance(exc, (GrampsApiError, ToolError, ValueError)):
        return False
    # Network errors, timeouts, and unexpected failures after the POST marker
    # leave the outcome unknown.
    return True


async def _fetch_after_write(
    ctx: Context,
    object_type: WritableObjectType,
    handle: str | None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Fetch the canonical post-write representation for snapshots.

    Gramps Web's write responses are not always byte-identical to a later
    GET (custom types and styled text are normalized differently), so
    fingerprints used for drift checks must come from a fresh GET.
    """

    if not handle:
        return None, None
    path = f"/api/{OBJECT_PATHS[object_type]}/{quote(handle, safe='')}"
    try:
        response = await client(ctx).get_response(path, use_cache=False)
        payload = response.json()
    except Exception:
        return None, None
    if not isinstance(payload, dict):
        return None, None
    return payload, response.headers.get("ETag")


def _resolve_operation_handle(
    recorder: Any, order: int, handle: str | None
) -> None:
    """Attach a server-assigned handle to an operation created before POST."""

    if not handle or not getattr(recorder, "record_operations", False):
        return
    operation = recorder._operation(order)
    if operation.handle == handle:
        return
    operation.handle = handle
    recorder._append(
        "operation_handle_resolved",
        {"operation": operation.model_dump(mode="json")},
        operation_order=order,
    )


def _diff_value(value: Any, limit: int = 300) -> Any:
    text = repr(value)
    if len(text) > limit:
        return text[:limit] + "..."
    return value


def _diff(old: Any, new: Any, path: str = "") -> list[dict[str, Any]]:
    """Return a compact structural diff for dry-run write previews."""

    if isinstance(old, dict) and isinstance(new, dict):
        changes: list[dict[str, Any]] = []
        for key in sorted(set(old) | set(new)):
            child = f"{path}.{key}" if path else key
            if key not in old:
                changes.append({"path": child, "added": _diff_value(new[key])})
            elif key not in new:
                changes.append({"path": child, "removed": _diff_value(old[key])})
            else:
                changes.extend(_diff(old[key], new[key], child))
        return changes
    if old != new:
        return [
            {
                "path": path,
                "from": _diff_value(old),
                "to": _diff_value(new),
            }
        ]
    return []


async def _create(
    ctx: Context,
    object_type: WritableObjectType,
    data: dict[str, Any],
    dry_run: bool = False,
) -> dict[str, Any]:
    obj = _normalize(data, object_type, None)
    if dry_run:
        return {"dry_run": True, "object_type": object_type, "object": obj}
    recorder = current_recorder()
    if recorder is None:
        payload = await client(ctx).post_json(
            f"/api/{OBJECT_PATHS[object_type]}/", json=obj
        )
        return _summary(
            payload, object_type, "created", handle=obj.get("handle")
        )
    if not recorder.record_operations:
        # Envelope-only batches (for example diff apply) still trigger the
        # lazy pre-write backup, but keep their existing request sequence.
        await recorder.mark_post_started(0)
        payload = await client(ctx).post_json(
            f"/api/{OBJECT_PATHS[object_type]}/", json=obj
        )
        return _summary(
            payload, object_type, "created", handle=obj.get("handle")
        )
    planned_handle = obj.get("handle") or new_client_handle()
    obj["handle"] = planned_handle
    operation = recorder.begin_operation(
        op="create",
        object_type=object_type,
        planned_handle=planned_handle,
        request={"object": obj},
    )
    await recorder.mark_post_started(operation.order)
    try:
        payload = await client(ctx).post_json(
            f"/api/{OBJECT_PATHS[object_type]}/", json=obj
        )
    except Exception as exc:
        recorder.fail_operation(
            operation.order, exc, ambiguous=_ambiguous_write_error(exc)
        )
        raise
    after = _after_object(payload, object_type)
    if after is not None:
        _resolve_operation_handle(
            recorder, operation.order, after.get("handle")
        )
    canonical, after_etag = await _fetch_after_write(
        ctx, object_type, (after or {}).get("handle") or planned_handle
    )
    if canonical is not None:
        after = canonical
        _resolve_operation_handle(
            recorder, operation.order, canonical.get("handle")
        )
    summary = _summary(
        payload, object_type, "created", handle=planned_handle
    )
    recorder.finish_operation(
        operation.order,
        after=after,
        after_etag=after_etag,
        after_fingerprint=record_fingerprint(after) if after else None,
        transaction_ids=_transaction_ids(payload),
        result=summary,
    )
    return summary


async def _update(
    ctx: Context,
    object_type: WritableObjectType,
    handle: str,
    data: dict[str, Any],
    merge: bool,
    dry_run: bool = False,
    *,
    expected_etag: str | None = None,
    force: bool = False,
) -> dict[str, Any]:
    updates = _normalize(data, object_type, handle)
    path = f"/api/{OBJECT_PATHS[object_type]}/{quote(handle, safe='')}"
    # Fetch without query parameters: Gramps Web only emits an ETag for a
    # plain object request. Sending it back as If-Match prevents lost updates.
    response = await client(ctx).get_response(path, use_cache=False)
    existing = response.json()
    if not isinstance(existing, dict):
        raise ToolError(f"Could not read {object_type} {handle} before updating")
    etag = response.headers.get("ETag")
    if expected_etag is not None and not force and etag != expected_etag:
        raise ETagConflictError(object_type, handle, expected_etag, etag)
    current = dict(existing)
    for field_name in _READ_ONLY_FIELDS | {"_class"}:
        current.pop(field_name, None)
    if merge:
        obj = _merge(current, updates)
        obj["_class"] = CLASS_NAMES[object_type]
        obj["handle"] = handle
    else:
        obj = updates
    if dry_run:
        return {
            "dry_run": True,
            "object_type": object_type,
            "handle": handle,
            "changes": _diff(
                current, {key: value for key, value in obj.items() if key != "_class"}
            ),
        }
    recorder = current_recorder()
    if recorder is not None and not recorder.record_operations:
        await recorder.mark_post_started(0)
        recorder = None
    operation = None
    if recorder is not None:
        operation = recorder.begin_operation(
            op="update",
            object_type=object_type,
            handle=handle,
            request={"object": obj},
            before=existing,
            before_etag=etag,
            before_fingerprint=record_fingerprint(existing),
        )
        await recorder.mark_post_started(operation.order)
    try:
        payload = await client(ctx).put_json(
            path,
            json=obj,
            extra_headers={"If-Match": etag} if etag else None,
        )
    except GrampsApiError as exc:
        if recorder is not None and operation is not None:
            recorder.fail_operation(operation.order, exc, ambiguous=False)
        if exc.status_code == 412:
            # Surface a lost update as the same conflict type used by the
            # expected-ETag preflight so callers can retry from a fresh read.
            raise ETagConflictError(
                object_type, handle, expected_etag, etag
            ) from exc
        raise
    except Exception as exc:
        if recorder is not None and operation is not None:
            recorder.fail_operation(
                operation.order, exc, ambiguous=_ambiguous_write_error(exc)
            )
        raise
    summary = _summary(payload, object_type, "updated", handle=handle)
    if recorder is not None and operation is not None:
        after = _after_object(payload, object_type) or obj
        canonical, after_etag = await _fetch_after_write(
            ctx, object_type, handle
        )
        if canonical is not None:
            after = canonical
        recorder.finish_operation(
            operation.order,
            after=after,
            after_etag=after_etag,
            after_fingerprint=record_fingerprint(after),
            transaction_ids=_transaction_ids(payload),
            result=summary,
        )
    return summary


async def _delete(
    ctx: Context,
    object_type: WritableObjectType,
    handle: str,
    confirm: bool,
) -> dict[str, Any]:
    if not confirm:
        raise ToolError(
            "Deletion requires confirm=true. Fetch the object first and only "
            "set confirm after verifying the handle."
        )
    path = f"/api/{OBJECT_PATHS[object_type]}/{quote(handle, safe='')}"
    recorder = current_recorder()
    if recorder is None:
        payload = await client(ctx).delete_json(path)
        return _summary(payload, object_type, "deleted", handle=handle)
    if not recorder.record_operations:
        await recorder.mark_post_started(0)
        payload = await client(ctx).delete_json(path)
        return _summary(payload, object_type, "deleted", handle=handle)
    before: dict[str, Any] | None = None
    etag: str | None = None
    try:
        response = await client(ctx).get_response(path, use_cache=False)
        existing = response.json()
        if isinstance(existing, dict):
            before = existing
            etag = response.headers.get("ETag")
    except GrampsApiError as exc:
        if exc.status_code != 404:
            raise
    operation = recorder.begin_operation(
        op="delete",
        object_type=object_type,
        handle=handle,
        request={"handle": handle},
        before=before,
        before_etag=etag,
        before_fingerprint=record_fingerprint(before) if before else None,
    )
    await recorder.mark_post_started(operation.order)
    try:
        payload = await client(ctx).delete_json(path)
    except Exception as exc:
        recorder.fail_operation(
            operation.order, exc, ambiguous=_ambiguous_write_error(exc)
        )
        raise
    summary = _summary(payload, object_type, "deleted", handle=handle)
    recorder.finish_operation(
        operation.order,
        after=None,
        transaction_ids=_transaction_ids(payload),
        result=summary,
    )
    return summary


def _confined_media_file(ctx: Context, file_path: str) -> tuple[Path, int]:
    runtime = settings(ctx)
    if runtime.media_root is None:
        raise ToolError(
            "Media upload is disabled until GRAMPS_MCP_MEDIA_ROOT is set to "
            "a directory containing files that may be uploaded."
        )
    root = runtime.media_root.resolve()
    candidate = Path(file_path).expanduser()
    if not candidate.is_absolute():
        candidate = root / candidate
    candidate = candidate.resolve()
    if not candidate.is_relative_to(root):
        raise ToolError(f"file_path must stay inside {root}")
    if not candidate.is_file():
        raise ToolError(f"File not found: {candidate}")
    size = candidate.stat().st_size
    if size > runtime.max_upload_bytes:
        raise ToolError(
            f"File is {size} bytes; the limit is {runtime.max_upload_bytes} "
            "(GRAMPS_MCP_MAX_UPLOAD_BYTES)."
        )
    return candidate, size


def _upload_request_hasher(
    tool: str, arguments: dict[str, Any]
) -> str:
    """Include the confined file bytes in the idempotency fingerprint."""

    extra: dict[str, Any] = {}
    ctx = arguments.get("ctx")
    file_path = arguments.get("file_path")
    if ctx is not None and isinstance(file_path, str):
        try:
            candidate, size = _confined_media_file(ctx, file_path)
            extra = {
                "file_sha256": sha256_bytes(candidate.read_bytes()),
                "file_size": size,
            }
        except Exception:
            # The tool itself reports confinement/validation errors.
            extra = {}
    return build_request_hash(tool, arguments, extra=extra)


async def _upload_media(
    ctx: Context,
    file_path: str,
    description: str | None,
    mime_type: str | None,
    metadata: dict[str, Any] | None,
) -> dict[str, Any]:
    candidate, _size = _confined_media_file(ctx, file_path)
    content_type = (
        mime_type
        or mimetypes.guess_type(candidate.name)[0]
        or "application/octet-stream"
    )
    content = candidate.read_bytes()
    recorder = current_recorder()
    if recorder is not None and not recorder.record_operations:
        await recorder.mark_post_started(0)
        recorder = None
    operation = None
    if recorder is not None:
        operation = recorder.begin_operation(
            op="create",
            object_type="media",
            planned_handle=new_client_handle(),
            request={
                "file_path": str(candidate),
                "mime_type": content_type,
                "description": description,
                "metadata": metadata,
            },
        )
        await recorder.mark_post_started(operation.order)
    try:
        payload = await client(ctx).post_content(
            "/api/media/", content=content, content_type=content_type
        )
    except Exception as exc:
        if recorder is not None and operation is not None:
            recorder.fail_operation(
                operation.order, exc, ambiguous=_ambiguous_write_error(exc)
            )
        raise
    created = _changed_object(payload, "Media")
    if created is None:
        summary = _summary(payload, "media", "uploaded")
        if recorder is not None and operation is not None:
            recorder.finish_operation(
                operation.order,
                after=None,
                transaction_ids=_transaction_ids(payload),
                result=summary,
            )
        return summary

    if recorder is not None and operation is not None:
        _resolve_operation_handle(
            recorder, operation.order, created.get("handle")
        )
        canonical, after_etag = await _fetch_after_write(
            ctx, "media", created.get("handle")
        )
        after = canonical if canonical is not None else created
        recorder.finish_operation(
            operation.order,
            after=after,
            after_etag=after_etag,
            after_fingerprint=record_fingerprint(after),
            transaction_ids=_transaction_ids(payload),
            result=_summary(
                payload, "media", "uploaded", handle=created["handle"]
            ),
        )

    updates = dict(metadata or {})
    if description:
        updates["desc"] = description
    if updates:
        obj = _normalize(updates, "media", created["handle"])
        merged = _merge(created, obj)
        merged["_class"] = "Media"
        merged["handle"] = created["handle"]
        update_operation = None
        if recorder is not None:
            update_operation = recorder.begin_operation(
                op="update",
                object_type="media",
                handle=created["handle"],
                request={"object": merged},
                before=created,
                before_fingerprint=record_fingerprint(created),
            )
            await recorder.mark_post_started(update_operation.order)
        try:
            payload = await client(ctx).put_json(
                f"/api/media/{quote(created['handle'], safe='')}", json=merged
            )
        except Exception as exc:
            if recorder is not None and update_operation is not None:
                recorder.fail_operation(
                    update_operation.order,
                    exc,
                    ambiguous=_ambiguous_write_error(exc),
                )
            raise
        summary = _summary(
            payload, "media", "uploaded", handle=created["handle"]
        )
        if recorder is not None and update_operation is not None:
            after = _after_object(payload, "media") or merged
            canonical, after_etag = await _fetch_after_write(
                ctx, "media", created["handle"]
            )
            if canonical is not None:
                after = canonical
            recorder.finish_operation(
                update_operation.order,
                after=after,
                after_etag=after_etag,
                after_fingerprint=record_fingerprint(after),
                transaction_ids=_transaction_ids(payload),
                result=summary,
            )
        return summary
    return _summary(payload, "media", "uploaded", handle=created["handle"])


def _make_create_tool(object_type: WritableObjectType):
    async def create_tool(
        ctx: Context,
        data: Annotated[
            dict[str, Any],
            Field(description="Gramps object fields; see the tool description."),
        ],
        dry_run: Annotated[
            bool, Field(description="Validate and preview without writing.")
        ] = False,
        idempotency_key: Annotated[
            str | None,
            Field(
                max_length=128,
                description="Replay-safe key scoped to this tool.",
            ),
        ] = None,
        auto_backup: Annotated[
            bool | None,
            Field(
                description=(
                    "Override GRAMPS_MCP_WRITE_AUTO_BACKUP for this call."
                )
            ),
        ] = None,
    ) -> dict[str, Any]:
        return await _create(ctx, object_type, data, dry_run)

    return create_tool


def _make_update_tool(object_type: WritableObjectType):
    async def update_tool(
        ctx: Context,
        handle: Annotated[str, Field(description="Handle of the object to update.")],
        data: Annotated[
            dict[str, Any],
            Field(description="Fields to change; see the tool description."),
        ],
        merge: Annotated[
            bool,
            Field(
                description=(
                    "Preserve omitted fields (true) or replace the whole "
                    "object (false)."
                )
            ),
        ] = True,
        dry_run: Annotated[
            bool,
            Field(description="Return a structural diff without writing."),
        ] = False,
        idempotency_key: Annotated[
            str | None,
            Field(
                max_length=128,
                description="Replay-safe key scoped to this tool.",
            ),
        ] = None,
        auto_backup: Annotated[
            bool | None,
            Field(
                description=(
                    "Override GRAMPS_MCP_WRITE_AUTO_BACKUP for this call."
                )
            ),
        ] = None,
    ) -> dict[str, Any]:
        return await _update(ctx, object_type, handle, data, merge, dry_run)

    return update_tool


def register_write_tools(
    mcp: MCPServer,
    *,
    toolsets: frozenset[str] = frozenset({"all"}),
    admin_enabled: bool = False,
    extra_write_names: frozenset[str] = frozenset(),
) -> None:
    """Register write tools allowed by the current toolsets."""

    def enabled(name: str) -> bool:
        return tool_enabled(
            name,
            toolsets=toolsets,
            writes_enabled=True,
            admin_enabled=admin_enabled,
            extra_write_names=set(extra_write_names),
        )

    for object_type in CLASS_NAMES:
        example = _EXAMPLES[object_type]
        create_tool = _make_create_tool(object_type)  # type: ignore[arg-type]
        update_tool = _make_update_tool(object_type)  # type: ignore[arg-type]
        create_tool.__name__ = f"gramps_create_{object_type}"
        create_tool.__doc__ = (
            f"Create a {object_type}. Requires GRAMPS_MCP_ENABLE_WRITES=true. "
            f"Example data: {example} Use gramps_get on an existing "
            f"{object_type} to learn the full Gramps object shape. Returns "
            "the new handle and Gramps ID."
        )
        update_tool.__name__ = f"gramps_update_{object_type}"
        update_tool.__doc__ = (
            f"Update a {object_type} by handle. Omitted fields are preserved "
            f"unless merge=false. Example data: {example} Returns the handle "
            "and Gramps ID."
        )
        journaled_create = journal_tool(origin="direct")(
            _direct_write_metrics(f"gramps_create_{object_type}")(create_tool)
        )
        journaled_update = journal_tool(origin="direct")(
            _direct_write_metrics(f"gramps_update_{object_type}")(update_tool)
        )
        if enabled(create_tool.__name__):
            mcp.tool(
                name=f"gramps_create_{object_type}",
                title=f"Create {object_type}",
                description=compose_description(
                    create_tool.__name__, create_tool.__doc__
                ),
                annotations=WRITE,
            )(audit_tool(tool_errors(journaled_create)))
        if enabled(update_tool.__name__):
            mcp.tool(
                name=f"gramps_update_{object_type}",
                title=f"Update {object_type}",
                description=compose_description(
                    update_tool.__name__, update_tool.__doc__
                ),
                annotations=UPDATE,
            )(audit_tool(tool_errors(journaled_update)))

    async def gramps_delete_object(
        ctx: Context,
        object_type: WritableObjectType,
        handle: Annotated[str, Field(description="Opaque handle to delete.")],
        confirm: Annotated[
            bool,
            Field(description="Must be true after verifying the object handle."),
        ] = False,
        interactive_confirm: Annotated[
            bool,
            Field(description="Ask the client to confirm interactively."),
        ] = False,
        idempotency_key: Annotated[
            str | None,
            Field(
                max_length=128,
                description="Replay-safe key scoped to this tool.",
            ),
        ] = None,
        auto_backup: Annotated[
            bool | None,
            Field(
                description=(
                    "Override GRAMPS_MCP_WRITE_AUTO_BACKUP for this call."
                )
            ),
        ] = None,
    ) -> dict[str, Any]:
        """Delete one Gramps object. Requires confirm=true."""

        return await _delete(ctx, object_type, handle, confirm)

    async def gramps_upload_media(
        ctx: Context,
        file_path: Annotated[
            str,
            Field(
                description=(
                    "File name relative to GRAMPS_MCP_MEDIA_ROOT, or an "
                    "absolute path inside it."
                )
            ),
        ],
        description: str | None = None,
        mime_type: Annotated[
            str | None,
            Field(description="MIME type; inferred from the extension if omitted."),
        ] = None,
        metadata: Annotated[
            dict[str, Any] | None,
            Field(description="Optional Gramps Media fields to apply after upload."),
        ] = None,
        idempotency_key: Annotated[
            str | None,
            Field(
                max_length=128,
                description="Replay-safe key scoped to this tool.",
            ),
        ] = None,
        auto_backup: Annotated[
            bool | None,
            Field(
                description=(
                    "Override GRAMPS_MCP_WRITE_AUTO_BACKUP for this call."
                )
            ),
        ] = None,
    ) -> dict[str, Any]:
        """Upload a media file from GRAMPS_MCP_MEDIA_ROOT and create its record."""

        return await _upload_media(ctx, file_path, description, mime_type, metadata)

    async def gramps_undo_transaction(
        ctx: Context,
        transaction_id: Annotated[int, Field(ge=1)],
        confirm: Annotated[
            bool,
            Field(description="Must be true after reviewing the transaction."),
        ] = False,
        interactive_confirm: Annotated[
            bool,
            Field(description="Ask the client to confirm interactively."),
        ] = False,
        force: Annotated[
            bool, Field(description="Undo even if later changes conflict.")
        ] = False,
        message: Annotated[str | None, Field(max_length=200)] = None,
        idempotency_key: Annotated[
            str | None,
            Field(
                max_length=128,
                description="Replay-safe key scoped to this tool.",
            ),
        ] = None,
        auto_backup: Annotated[
            bool | None,
            Field(
                description=(
                    "Override GRAMPS_MCP_WRITE_AUTO_BACKUP for this call."
                )
            ),
        ] = None,
    ) -> dict[str, Any]:
        """Undo a transaction by ID. Requires confirm=true."""

        if not confirm:
            raise ToolError(
                "Undo requires confirm=true. Call gramps_get_recent_changes "
                "or the transaction history first and verify the ID."
            )
        params: dict[str, Any] = {"force": str(force).lower()}
        if message:
            params["message"] = message
        recorder = current_recorder()
        if recorder is not None:
            recorder.set_reference("undone_transaction_id", transaction_id)
            # Envelope-only batch: trigger the lazy pre-write backup before
            # the undo mutation.
            await recorder.mark_post_started(0)
        payload = await client(ctx).post_json(
            f"/api/transactions/history/{transaction_id}/undo", params=params
        )
        return {"transaction_id": transaction_id, "result": payload}

    journaled_delete = journal_tool(
        origin="direct", destructive=True, requires_confirm=True
    )(_direct_write_metrics("gramps_delete_object")(gramps_delete_object))
    journaled_upload = journal_tool(
        origin="direct", request_hasher=_upload_request_hasher
    )(_direct_write_metrics("gramps_upload_media")(gramps_upload_media))
    journaled_undo = journal_tool(
        origin="direct",
        destructive=True,
        requires_confirm=True,
        record_operations=False,
    )(_direct_write_metrics("gramps_undo_transaction")(gramps_undo_transaction))
    if enabled("gramps_delete_object"):
        mcp.tool(
            name="gramps_delete_object",
            title="Delete a Gramps object",
            description=compose_description(
                "gramps_delete_object", gramps_delete_object.__doc__
            ),
            annotations=DELETE,
        )(audit_tool(tool_errors(journaled_delete)))
    if enabled("gramps_upload_media"):
        mcp.tool(
            name="gramps_upload_media",
            title="Upload a media file",
            description=compose_description(
                "gramps_upload_media", gramps_upload_media.__doc__
            ),
            annotations=WRITE,
        )(audit_tool(tool_errors(journaled_upload)))
    if enabled("gramps_undo_transaction"):
        mcp.tool(
            name="gramps_undo_transaction",
            title="Undo a transaction",
            description=compose_description(
                "gramps_undo_transaction", gramps_undo_transaction.__doc__
            ),
            annotations=DELETE,
        )(audit_tool(tool_errors(journaled_undo)))

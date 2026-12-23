from __future__ import annotations

import mimetypes
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import quote

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from .audit import audit_tool
from .client import GrampsApiError
from .extras_read import BookmarkNamespace, FilterNamespace, _params
from .shared import (
    CLASS_NAMES,
    DELETE,
    DESTRUCTIVE_WRITE,
    OBJECT_PATHS,
    UPDATE,
    WRITE,
    Handle,
    MergeObjectType,
    WritableObjectType,
    client,
    settings,
    tool_errors,
)
from .tool_catalog import compose_description
from .toolsets import ADMIN_TOOL_NAMES, tool_enabled
from .write_journal import (
    AffectedRecord,
    current_recorder,
    new_client_handle,
    record_fingerprint,
)
from .write_safety import journal_tool
from .writes import ETagConflictError, _normalize

MergeType = MergeObjectType

_CLASS_TO_TYPE = {class_name: key for key, class_name in CLASS_NAMES.items()}

# Merging deletes the titanic record and cannot be repeated with the same
# result, so it is destructive and non-idempotent.
MERGE = DESTRUCTIVE_WRITE
_EDIT_OPS = {"add_tag", "remove_tag", "set_private"}

IdempotencyKey = Annotated[
    str | None,
    Field(
        max_length=128,
        description="Replay-safe key scoped to this tool.",
    ),
]
AutoBackup = Annotated[
    bool | None,
    Field(
        description="Override GRAMPS_MCP_WRITE_AUTO_BACKUP for this call."
    ),
]


def _recorder() -> Any | None:
    return current_recorder()


def _begin_manual_operation(
    recorder: Any,
    *,
    op: str,
    object_type: str | None,
    handle: str | None,
    request: dict[str, Any],
    note: str,
    before: dict[str, Any] | None = None,
    before_etag: str | None = None,
) -> Any | None:
    """Record intent for a non-reversible operation."""

    if recorder is None or not recorder.record_operations:
        return None
    return recorder.begin_operation(
        op=op,
        object_type=object_type or "unknown",
        handle=handle,
        request=request,
        before=before,
        before_etag=before_etag,
        before_fingerprint=record_fingerprint(before) if before else None,
        undoable=False,
        undo_kind=op,
        undo_note=note,
    )


def _finish_manual_operation(
    recorder: Any, operation: Any | None, *, note: str, result: Any = None
) -> None:
    if recorder is None or operation is None:
        return
    recorder.finish_operation(
        operation.order,
        after=None,
        result=result if result is not None else {"manual": True, "note": note},
    )


async def _mark_envelope_backup(recorder: Any | None) -> None:
    if recorder is not None and not recorder.record_operations:
        await recorder.mark_post_started(0)


async def _bookmark_state(
    ctx: Context, namespace: str, handle: str
) -> dict[str, Any]:
    """Read whether ``handle`` is currently bookmarked in ``namespace``."""

    payload, _etag = await _get_optional(
        ctx, f"/api/bookmarks/{namespace}"
    )
    items: Any = payload
    if isinstance(payload, dict):
        items = payload.get("bookmarks", payload.get("items", []))
    bookmarked = False
    if isinstance(items, list):
        for item in items:
            if item == handle:
                bookmarked = True
                break
            if isinstance(item, dict) and item.get("handle") == handle:
                bookmarked = True
                break
    return {"bookmarked": bookmarked}


async def _name_group_state(
    ctx: Context, surname: str
) -> dict[str, Any]:
    """Read the current name-group mapping for ``surname``."""

    payload, _etag = await _get_optional(
        ctx, f"/api/name-groups/{quote(surname, safe='')}"
    )
    group: str | None = None
    if isinstance(payload, str):
        group = payload
    elif isinstance(payload, dict):
        for key in ("group", "name_group", surname):
            value = payload.get(key)
            if isinstance(value, str) and value:
                group = value
                break
        if group is None:
            nested = payload.get("name_groups")
            if isinstance(nested, str):
                group = nested
            elif isinstance(nested, dict):
                for key in (surname, "group"):
                    value = nested.get(key)
                    if isinstance(value, str) and value:
                        group = value
                        break
    # Gramps returns the surname itself when no custom mapping exists.
    return {"surname": surname, "group": group or surname}


def _task_id(payload: Any) -> str | None:
    if isinstance(payload, str) and payload:
        return payload
    if not isinstance(payload, dict):
        return None
    for key in ("task_id", "task"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            return value
        if isinstance(value, dict):
            nested = value.get("id") or value.get("task_id")
            if isinstance(nested, str) and nested:
                return nested
    if any(key in payload for key in ("state", "status")):
        value = payload.get("id")
        if isinstance(value, str) and value:
            return value
    result = payload.get("result")
    if isinstance(result, (dict, str)):
        return _task_id(result)
    return None


async def _get_optional(ctx: Context, path: str) -> tuple[Any, str | None]:
    try:
        response = await client(ctx).get_response(path, use_cache=False)
    except GrampsApiError as exc:
        if exc.status_code == 404:
            return None, None
        raise
    payload = response.json()
    return payload, response.headers.get("ETag")


class MergePreflightError(ToolError):
    """A merge preflight GET failed, so no merge POST was attempted."""

    def __init__(self, handle: str, error: Exception):
        self.handle = handle
        self.status_code = getattr(error, "status_code", None)
        super().__init__(
            f"Could not verify {handle} before merging: {error}. "
            "No merge request was sent."
        )


def _require_confirm(confirm: bool, action: str) -> None:
    if not confirm:
        raise ToolError(f"{action} requires confirm=true after reviewing the request.")


def _read_upload(
    ctx: Context, file_path: str, *, root_kind: Literal["media", "import"]
) -> tuple[bytes, str]:
    runtime = settings(ctx)
    if root_kind == "media":
        root = runtime.media_root
        env_name = "GRAMPS_MCP_MEDIA_ROOT"
    else:
        root = runtime.import_root or runtime.media_root
        env_name = "GRAMPS_MCP_IMPORT_ROOT"
    if root is None:
        raise ToolError(
            f"File uploads are disabled until {env_name} is set to a directory "
            "containing files that may be uploaded."
        )
    root = root.resolve()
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
    return candidate.read_bytes(), candidate.name


def _change_summary(payload: Any) -> dict[str, Any]:
    if isinstance(payload, list):
        return {"change_count": len(payload)}
    if isinstance(payload, dict) and "task" in payload:
        return {"task": payload["task"]}
    return {"result": payload}


async def _merge_objects(
    ctx: Context,
    object_type: MergeType,
    phoenix_handle: str,
    titanic_handle: str,
    *,
    family_merger: bool = True,
    phoenix_father_handle: str | None = None,
    phoenix_mother_handle: str | None = None,
    expected_phoenix_etag: str | None = None,
    expected_titanic_etag: str | None = None,
    force: bool = False,
    before_post: Callable[[], Awaitable[None]] | None = None,
) -> dict[str, Any]:
    """Merge two records, optionally preflighting their captured ETags.

    Gramps Web's merge endpoint does not accept ``If-Match``, so ETags are
    checked in two passes: a preflight of both records, then a final
    re-check of both immediately before the merge POST. This narrows, but
    cannot eliminate, the window in which a concurrent edit can slip in
    between the last GET and the POST. Prefer creating a fresh proposal over
    ``force=true`` when a conflict is reported.
    """

    if phoenix_handle == titanic_handle:
        raise ToolError("Phoenix and titanic handles must be different")
    checks = [
        (handle, expected)
        for handle, expected in (
            (phoenix_handle, expected_phoenix_etag),
            (titanic_handle, expected_titanic_etag),
        )
        if expected is not None
    ]

    async def verify() -> None:
        for handle, expected in checks:
            try:
                response = await client(ctx).get_response(
                    f"/api/{OBJECT_PATHS[object_type]}/{quote(handle, safe='')}",
                    use_cache=False,
                )
            except Exception as exc:
                # The POST has not happened, so any preflight failure is a
                # definite failure, never an ambiguous outcome.
                raise MergePreflightError(handle, exc) from exc
            actual = response.headers.get("ETag")
            if actual != expected:
                raise ETagConflictError(object_type, handle, expected, actual)

    if not force and checks:
        # Preflight both records, then re-check immediately before the POST
        # so a change made while the first pass ran is still caught.
        await verify()
        await verify()
    path = (
        f"/api/{OBJECT_PATHS[object_type]}/{quote(phoenix_handle, safe='')}"
        f"/merge/{quote(titanic_handle, safe='')}"
    )
    body: dict[str, Any] | None = None
    if object_type == "person":
        body = {"family_merger": family_merger}
    elif object_type == "family":
        body = _params(
            phoenix_father_handle=phoenix_father_handle,
            phoenix_mother_handle=phoenix_mother_handle,
        )
    recorder = current_recorder()
    journal = recorder is not None and recorder.record_operations
    operation = None
    if journal:
        assert recorder is not None
        phoenix_response = await client(ctx).get_response(
            f"/api/{OBJECT_PATHS[object_type]}/{quote(phoenix_handle, safe='')}",
            use_cache=False,
        )
        phoenix_record = phoenix_response.json()
        titanic_response = await client(ctx).get_response(
            f"/api/{OBJECT_PATHS[object_type]}/{quote(titanic_handle, safe='')}",
            use_cache=False,
        )
        titanic_record = titanic_response.json()
        operation = recorder.begin_operation(
            op="merge",
            object_type=object_type,
            handle=phoenix_handle,
            request={
                "phoenix_handle": phoenix_handle,
                "titanic_handle": titanic_handle,
                "family_merger": family_merger,
                "phoenix_father_handle": phoenix_father_handle,
                "phoenix_mother_handle": phoenix_mother_handle,
            },
            before=(
                phoenix_record if isinstance(phoenix_record, dict) else None
            ),
            before_etag=phoenix_response.headers.get("ETag"),
            before_fingerprint=(
                record_fingerprint(phoenix_record)
                if isinstance(phoenix_record, dict)
                else None
            ),
            undoable=False,
            undo_kind="legacy_merge",
            undo_note=(
                "Legacy merges have no stored undo plan; reconstruct one "
                "with gramps_get_merge_undo_plan."
            ),
        )
        if isinstance(titanic_record, dict):
            snapshot = recorder.store.write_snapshot(
                recorder.batch_id,
                5000 + operation.order,
                "before",
                titanic_record,
                etag=titanic_response.headers.get("ETag"),
                fingerprint=record_fingerprint(titanic_record),
                object_type=object_type,
                handle=titanic_handle,
            )
            recorder.add_affected(
                AffectedRecord(
                    object_type=object_type,
                    handle=titanic_handle,
                    role="merge_titanic",
                    existed_before=True,
                    before_ref=snapshot["ref"],
                    before_etag=titanic_response.headers.get("ETag"),
                    before_fingerprint=snapshot.get("fingerprint"),
                )
            )
        await recorder.mark_post_started(
            operation.order, phase="merge_post"
        )
    if before_post is not None:
        # Record that the merge POST is about to be sent. Reconciliation
        # must never infer success from a missing titanic record unless
        # this marker was persisted.
        await before_post()
    try:
        payload = await client(ctx).post_json(path, json=body)
    except Exception as exc:
        if recorder is not None and operation is not None:
            recorder.fail_operation(
                operation.order,
                exc,
                ambiguous=not isinstance(exc, (GrampsApiError, ToolError)),
            )
        raise
    result = {
        "operation": "merged",
        "object_type": object_type,
        "phoenix_handle": phoenix_handle,
        "titanic_handle": titanic_handle,
        **_change_summary(payload),
    }
    if recorder is not None and operation is not None:
        after = None
        try:
            after_response = await client(ctx).get_response(
                f"/api/{OBJECT_PATHS[object_type]}/{quote(phoenix_handle, safe='')}",
                use_cache=False,
            )
            candidate = after_response.json()
            if isinstance(candidate, dict):
                after = candidate
        except Exception:
            after = None
        recorder.finish_operation(
            operation.order,
            after=after,
            after_fingerprint=record_fingerprint(after) if after else None,
            result=result,
        )
    return result


async def gramps_merge_objects(
    ctx: Context,
    object_type: MergeType,
    phoenix_handle: Annotated[
        str, Field(description="Handle of the record that survives.")
    ],
    titanic_handle: Annotated[
        str, Field(description="Handle of the duplicate record to merge and delete.")
    ],
    confirm: bool = False,
    interactive_confirm: bool = False,
    family_merger: Annotated[
        bool,
        Field(description="For people, merge duplicate spouse/parent families."),
    ] = True,
    phoenix_father_handle: Annotated[
        str | None, Field(description="For families, father handle to keep.")
    ] = None,
    phoenix_mother_handle: Annotated[
        str | None, Field(description="For families, mother handle to keep.")
    ] = None,
    idempotency_key: IdempotencyKey = None,
    auto_backup: AutoBackup = None,
) -> dict[str, Any]:
    """Merge two records directly; phoenix survives and titanic is deleted.

    This is the raw merge endpoint. For field-level preview, conflict
    handling, post-merge verification, and undo planning, use
    gramps_plan_merge with gramps_merge_records, or
    gramps_propose_merge(workbench=true) for the reviewed workflow.
    """

    _require_confirm(confirm, "Merge")
    return await _merge_objects(
        ctx,
        object_type,
        phoenix_handle,
        titanic_handle,
        family_merger=family_merger,
        phoenix_father_handle=phoenix_father_handle,
        phoenix_mother_handle=phoenix_mother_handle,
    )


async def gramps_set_bookmark(
    ctx: Context,
    namespace: BookmarkNamespace,
    handle: Handle,
    bookmarked: bool = True,
    idempotency_key: IdempotencyKey = None,
    auto_backup: AutoBackup = None,
) -> dict[str, Any]:
    """Add or remove a bookmark."""

    recorder = _recorder()
    prior_state = None
    if recorder is not None and recorder.record_operations:
        prior_state = await _bookmark_state(ctx, namespace, handle)
    note = (
        f"Restore bookmark {namespace}/{handle} to its previous state "
        "to reverse this change."
    )
    operation = _begin_manual_operation(
        recorder,
        op="bookmark",
        object_type=None,
        handle=handle,
        request={
            "namespace": namespace,
            "handle": handle,
            "bookmarked": bookmarked,
        },
        note=note,
        before=prior_state,
    )
    if recorder is not None and operation is None:
        await _mark_envelope_backup(recorder)
    if recorder is not None and operation is not None:
        await recorder.mark_post_started(operation.order, phase="bookmark")
    path = f"/api/bookmarks/{namespace}/{quote(handle, safe='')}"
    if bookmarked:
        await client(ctx).put_json(path, json=None)
    else:
        await client(ctx).delete_json(path)
    result = {
        "namespace": namespace,
        "handle": handle,
        "bookmarked": bookmarked,
    }
    _finish_manual_operation(recorder, operation, note=note, result=result)
    return result


async def gramps_set_name_group(
    ctx: Context,
    surname: Annotated[str, Field(min_length=1, max_length=200)],
    group: Annotated[str, Field(min_length=1, max_length=200)],
    idempotency_key: IdempotencyKey = None,
    auto_backup: AutoBackup = None,
) -> dict[str, Any]:
    """Map a surname to a canonical name group."""

    recorder = _recorder()
    prior_state = None
    if recorder is not None and recorder.record_operations:
        prior_state = await _name_group_state(ctx, surname)
    note = f"Restore the previous name group for {surname!r} to reverse this change."
    operation = _begin_manual_operation(
        recorder,
        op="name_group",
        object_type=None,
        handle=None,
        request={"surname": surname, "group": group},
        note=note,
        before=prior_state,
    )
    if recorder is not None and operation is None:
        await _mark_envelope_backup(recorder)
    if recorder is not None and operation is not None:
        await recorder.mark_post_started(operation.order, phase="name_group")
    payload = await client(ctx).post_json(
        f"/api/name-groups/{quote(surname, safe='')}/{quote(group, safe='')}"
    )
    result = {"surname": surname, "group": group, "result": payload}
    _finish_manual_operation(recorder, operation, note=note, result=result)
    return result


async def gramps_save_custom_filter(
    ctx: Context,
    namespace: FilterNamespace,
    name: Annotated[str, Field(min_length=1, max_length=200)],
    rules: Annotated[list[dict[str, Any]], Field(min_length=1, max_length=100)],
    comment: Annotated[str, Field(max_length=1000)] = "",
    function: Literal["and", "or", "one"] = "and",
    invert: bool = False,
    update: bool = False,
    idempotency_key: IdempotencyKey = None,
    auto_backup: AutoBackup = None,
) -> dict[str, Any]:
    """Create or update a custom filter."""

    body = {
        "name": name,
        "comment": comment,
        "rules": rules,
        "function": function,
        "invert": invert,
    }
    recorder = _recorder()
    before = None
    if recorder is not None and recorder.record_operations:
        existing, _etag = await _get_optional(
            ctx, f"/api/filters/{namespace}"
        )
        items = (
            existing
            if isinstance(existing, list)
            else existing.get("filters", []) if isinstance(existing, dict) else []
        )
        for item in items:
            if isinstance(item, dict) and item.get("name") == name:
                before = item
                break
    note = (
        f"Restore the previous {namespace} filter {name!r} from the "
        "before-snapshot to reverse this change."
    )
    operation = _begin_manual_operation(
        recorder,
        op="filter_save",
        object_type=None,
        handle=None,
        request={"namespace": namespace, "name": name, "update": update},
        note=note,
        before=before,
    )
    if recorder is not None and operation is None:
        await _mark_envelope_backup(recorder)
    if recorder is not None and operation is not None:
        await recorder.mark_post_started(operation.order, phase="filter_save")
    path = f"/api/filters/{namespace}"
    if update:
        payload = await client(ctx).put_json(path, json=body)
    else:
        payload = await client(ctx).post_json(path, json=body)
    result = {"namespace": namespace, "name": name, "result": payload}
    _finish_manual_operation(recorder, operation, note=note, result=result)
    return result


async def gramps_delete_custom_filter(
    ctx: Context,
    namespace: FilterNamespace,
    name: Annotated[str, Field(min_length=1, max_length=200)],
    force: bool = False,
    confirm: bool = False,
    interactive_confirm: bool = False,
    idempotency_key: IdempotencyKey = None,
    auto_backup: AutoBackup = None,
) -> dict[str, Any]:
    """Delete a custom filter."""

    _require_confirm(confirm, "Deleting a custom filter")
    recorder = _recorder()
    before = None
    if recorder is not None and recorder.record_operations:
        existing, _etag = await _get_optional(
            ctx, f"/api/filters/{namespace}"
        )
        items = (
            existing
            if isinstance(existing, list)
            else existing.get("filters", []) if isinstance(existing, dict) else []
        )
        for item in items:
            if isinstance(item, dict) and item.get("name") == name:
                before = item
                break
    note = (
        f"Recreate the deleted {namespace} filter {name!r} from the "
        "before-snapshot to reverse this change."
    )
    operation = _begin_manual_operation(
        recorder,
        op="filter_delete",
        object_type=None,
        handle=None,
        request={"namespace": namespace, "name": name, "force": force},
        note=note,
        before=before,
    )
    if recorder is not None and operation is None:
        await _mark_envelope_backup(recorder)
    if recorder is not None and operation is not None:
        await recorder.mark_post_started(
            operation.order, phase="filter_delete"
        )
    params = {"force": ""} if force else None
    payload = await client(ctx).delete_json(
        f"/api/filters/{namespace}/{quote(name, safe='')}", params=params
    )
    result = {"namespace": namespace, "name": name, "result": payload}
    _finish_manual_operation(recorder, operation, note=note, result=result)
    return result


async def gramps_update_researcher(
    ctx: Context,
    data: Annotated[
        dict[str, Any],
        Field(
            description=(
                "Researcher fields: name, addr, locality, city, county, state, "
                "country, postal, phone, email, street."
            )
        ),
    ],
    idempotency_key: IdempotencyKey = None,
    auto_backup: AutoBackup = None,
) -> dict[str, Any]:
    """Update the tree's researcher information."""

    recorder = _recorder()
    before = None
    if recorder is not None and recorder.record_operations:
        existing, _etag = await _get_optional(
            ctx, "/api/metadata/researcher/"
        )
        if isinstance(existing, dict):
            before = existing
    note = "Restore the researcher fields from the before-snapshot to reverse this change."
    operation = _begin_manual_operation(
        recorder,
        op="researcher_update",
        object_type=None,
        handle=None,
        request={"fields": sorted(data)},
        note=note,
        before=before,
    )
    if recorder is not None and operation is None:
        await _mark_envelope_backup(recorder)
    if recorder is not None and operation is not None:
        await recorder.mark_post_started(
            operation.order, phase="researcher_update"
        )
    payload = await client(ctx).put_json("/api/metadata/researcher/", json=data)
    result = {"researcher": payload}
    _finish_manual_operation(
        recorder, operation, note=note, result=result
    )
    return result


async def gramps_reindex_search(
    ctx: Context,
    full: bool = False,
    confirm: bool = False,
    idempotency_key: IdempotencyKey = None,
    auto_backup: AutoBackup = None,
) -> dict[str, Any]:
    """Trigger a full or incremental search-index rebuild."""

    _require_confirm(confirm, "Search reindexing")
    payload = await client(ctx).post_json(
        "/api/search/index/", params=_params(full=full)
    )
    return {"full": full, "result": payload}


async def gramps_upload_media_file(
    ctx: Context,
    handle: Handle,
    file_path: Annotated[
        str, Field(description="Path relative to GRAMPS_MCP_MEDIA_ROOT.")
    ],
    mime_type: Annotated[
        str | None, Field(description="MIME type; inferred from the extension if omitted.")
    ] = None,
    upload_missing: Annotated[
        bool,
        Field(
            description="Upload a missing file without changing the media record."
        ),
    ] = False,
    idempotency_key: IdempotencyKey = None,
    auto_backup: AutoBackup = None,
) -> dict[str, Any]:
    """Replace or restore the file for an existing media record."""

    content, filename = _read_upload(ctx, file_path, root_kind="media")
    content_type = (
        mime_type
        or mimetypes.guess_type(filename)[0]
        or "application/octet-stream"
    )
    recorder = _recorder()
    before = None
    if recorder is not None and recorder.record_operations:
        existing, _etag = await _get_optional(
            ctx, f"/api/media/{quote(handle, safe='')}"
        )
        if isinstance(existing, dict):
            before = existing
    note = (
        "The previous media file bytes are not stored in the journal; "
        "restore them from a backup or the original file to reverse this change."
    )
    operation = _begin_manual_operation(
        recorder,
        op="media_replace",
        object_type="media",
        handle=handle,
        request={
            "handle": handle,
            "file_path": file_path,
            "mime_type": content_type,
            "upload_missing": upload_missing,
        },
        note=note,
        before=before,
    )
    if recorder is not None and operation is None:
        await _mark_envelope_backup(recorder)
    if recorder is not None and operation is not None:
        await recorder.mark_post_started(
            operation.order, phase="media_replace"
        )
    payload = await client(ctx).put_content(
        f"/api/media/{quote(handle, safe='')}/file",
        content=content,
        content_type=content_type,
        params=_params(uploadmissing=upload_missing),
    )
    result = {"handle": handle, "result": payload}
    _finish_manual_operation(recorder, operation, note=note, result=result)
    return result


async def gramps_ocr_media(
    ctx: Context,
    handle: Handle,
    lang: Annotated[
        str,
        Field(min_length=1, max_length=20, description="Tesseract language, e.g. eng."),
    ],
    format: Literal["string", "data", "boxes", "hocr"] = "string",
    idempotency_key: IdempotencyKey = None,
    auto_backup: AutoBackup = None,
) -> dict[str, Any]:
    """Run OCR on a media file."""

    await ctx.report_progress(0, 1, "Starting OCR")
    payload = await client(ctx).post_json(
        f"/api/media/{quote(handle, safe='')}/ocr",
        params=_params(lang=lang, format=format),
    )
    await ctx.report_progress(1, 1, "OCR task started")
    return {"handle": handle, "result": payload}


async def gramps_create_media_archive(
    ctx: Context,
    idempotency_key: IdempotencyKey = None,
    auto_backup: AutoBackup = None,
) -> dict[str, Any]:
    """Create a ZIP archive of the tree's media files."""

    payload = await client(ctx).post_json("/api/media/archive/")
    return {"result": payload}


async def gramps_upload_media_archive_zip(
    ctx: Context,
    file_path: Annotated[
        str, Field(description="ZIP path relative to GRAMPS_MCP_MEDIA_ROOT.")
    ],
    confirm: bool = False,
    interactive_confirm: bool = False,
    idempotency_key: IdempotencyKey = None,
    auto_backup: AutoBackup = None,
) -> dict[str, Any]:
    """Upload a ZIP of media files for import."""

    _require_confirm(confirm, "Media archive import")
    content, _filename = _read_upload(ctx, file_path, root_kind="media")
    recorder = _recorder()
    note = (
        "Media archive imports are not automatically reversible; restore "
        "the previous media files from a backup if needed."
    )
    operation = _begin_manual_operation(
        recorder,
        op="media_import",
        object_type=None,
        handle=None,
        request={"file_path": file_path},
        note=note,
    )
    if recorder is not None and operation is None:
        await _mark_envelope_backup(recorder)
    if recorder is not None and operation is not None:
        await recorder.mark_post_started(
            operation.order, phase="media_import"
        )
    payload = await client(ctx).post_content(
        "/api/media/archive/upload/zip",
        content=content,
        content_type="application/zip",
    )
    result = {"result": payload}
    _finish_manual_operation(recorder, operation, note=note, result=result)
    return result


async def gramps_import_file(
    ctx: Context,
    extension: Annotated[
        str, Field(min_length=1, max_length=20, pattern=r"^[a-z0-9]+$")
    ],
    file_path: Annotated[
        str, Field(description="Path relative to GRAMPS_MCP_IMPORT_ROOT.")
    ],
    dry_run: bool = True,
    confirm: bool = False,
    interactive_confirm: bool = False,
    idempotency_key: IdempotencyKey = None,
    auto_backup: AutoBackup = None,
) -> dict[str, Any]:
    """Import a file into the tree, or preview it with dry_run."""

    if not dry_run:
        _require_confirm(confirm, "Importing a file")
    content, _filename = _read_upload(ctx, file_path, root_kind="import")
    recorder = _recorder()
    note = (
        "Imports are not automatically reversible; restore the tree from "
        "a pre-import backup to undo one."
    )
    operation = _begin_manual_operation(
        recorder,
        op="import",
        object_type=None,
        handle=None,
        request={"extension": extension, "file_path": file_path},
        note=note,
    )
    if recorder is not None and operation is None:
        await _mark_envelope_backup(recorder)
    if recorder is not None and operation is not None:
        await recorder.mark_post_started(operation.order, phase="import")
    await ctx.report_progress(0, 1, "Uploading import file")
    payload = await client(ctx).post_content(
        f"/api/importers/{quote(extension, safe='')}/file",
        content=content,
        content_type="application/octet-stream",
        params=_params(dry_run=dry_run),
    )
    await ctx.report_progress(1, 1, "Import task started")
    result = {"extension": extension, "dry_run": dry_run, "result": payload}
    task_id = _task_id(payload)
    if task_id:
        result["task_id"] = task_id
        result["needs_reconciliation"] = True
    if recorder is not None and operation is not None:
        recorder.finish_operation(
            operation.order,
            after=None,
            task_id=task_id,
            result=result,
        )
    return result


async def gramps_restore_file(
    ctx: Context,
    extension: Annotated[
        str, Field(min_length=1, max_length=20, pattern=r"^[a-z0-9]+$")
    ],
    file_path: Annotated[
        str, Field(description="Path relative to GRAMPS_MCP_IMPORT_ROOT.")
    ],
    dry_run: bool = True,
    confirm: bool = False,
    interactive_confirm: bool = False,
    idempotency_key: IdempotencyKey = None,
    auto_backup: AutoBackup = None,
) -> dict[str, Any]:
    """Replace the tree contents with an uploaded backup file."""

    if not dry_run:
        _require_confirm(confirm, "Restoring a tree")
    content, _filename = _read_upload(ctx, file_path, root_kind="import")
    recorder = _recorder()
    note = (
        "Restores replace the whole tree; use a pre-restore backup to "
        "recover the previous contents."
    )
    operation = _begin_manual_operation(
        recorder,
        op="restore",
        object_type=None,
        handle=None,
        request={"extension": extension, "file_path": file_path},
        note=note,
    )
    if recorder is not None and operation is None:
        await _mark_envelope_backup(recorder)
    if recorder is not None and operation is not None:
        await recorder.mark_post_started(operation.order, phase="restore")
    payload = await client(ctx).post_content(
        f"/api/importers/{quote(extension, safe='')}/file/restore",
        content=content,
        content_type="application/octet-stream",
        params=_params(dry_run=dry_run),
    )
    result = {"extension": extension, "dry_run": dry_run, "result": payload}
    task_id = _task_id(payload)
    if task_id:
        result["task_id"] = task_id
        result["needs_reconciliation"] = True
    if recorder is not None and operation is not None:
        recorder.finish_operation(
            operation.order,
            after=None,
            task_id=task_id,
            result=result,
        )
    return result


async def gramps_create_backup(
    ctx: Context,
    idempotency_key: IdempotencyKey = None,
    auto_backup: AutoBackup = None,
) -> dict[str, Any]:
    """Create a stored backup of the current tree."""

    await ctx.report_progress(0, 1, "Starting backup")
    payload = await client(ctx).post_json("/api/backups/")
    await ctx.report_progress(1, 1, "Backup task started")
    return {"result": payload}


async def gramps_delete_backup(
    ctx: Context,
    backup_id: Annotated[
        str, Field(min_length=1, max_length=120, pattern=r"^[A-Za-z0-9._-]+$")
    ],
    confirm: bool = False,
    interactive_confirm: bool = False,
    idempotency_key: IdempotencyKey = None,
    auto_backup: AutoBackup = None,
) -> dict[str, Any]:
    """Delete a stored backup."""

    _require_confirm(confirm, "Deleting a backup")
    recorder = _recorder()
    note = "Deleted backups cannot be restored from the journal."
    operation = _begin_manual_operation(
        recorder,
        op="backup_delete",
        object_type=None,
        handle=None,
        request={"backup_id": backup_id},
        note=note,
    )
    if recorder is not None and operation is None:
        await _mark_envelope_backup(recorder)
    if recorder is not None and operation is not None:
        await recorder.mark_post_started(
            operation.order, phase="backup_delete"
        )
    await client(ctx).delete_json(f"/api/backups/{quote(backup_id, safe='')}")
    result = {"backup_id": backup_id, "deleted": True}
    _finish_manual_operation(recorder, operation, note=note, result=result)
    return result


async def gramps_restore_backup(
    ctx: Context,
    backup_id: Annotated[
        str, Field(min_length=1, max_length=120, pattern=r"^[A-Za-z0-9._-]+$")
    ],
    dry_run: bool = True,
    data: bool = True,
    tree_settings: bool = True,
    users: bool = True,
    confirm: bool = False,
    interactive_confirm: bool = False,
    idempotency_key: IdempotencyKey = None,
    auto_backup: AutoBackup = None,
) -> dict[str, Any]:
    """Restore a stored backup, or preview the changes with dry_run."""

    if not dry_run:
        _require_confirm(confirm, "Restoring a backup")
    recorder = _recorder()
    note = (
        "Restoring a backup replaces the tree; create a fresh backup first "
        "if the current contents must be recoverable."
    )
    operation = _begin_manual_operation(
        recorder,
        op="backup_restore",
        object_type=None,
        handle=None,
        request={
            "backup_id": backup_id,
            "data": data,
            "tree_settings": tree_settings,
            "users": users,
        },
        note=note,
    )
    if recorder is not None and operation is None:
        await _mark_envelope_backup(recorder)
    if recorder is not None and operation is not None:
        await recorder.mark_post_started(
            operation.order, phase="backup_restore"
        )
    payload = await client(ctx).post_json(
        f"/api/backups/{quote(backup_id, safe='')}/restore",
        params=_params(
            dry_run=dry_run, data=data, tree_settings=tree_settings, users=users
        ),
    )
    result = {"backup_id": backup_id, "dry_run": dry_run, "result": payload}
    task_id = _task_id(payload)
    if task_id:
        result["task_id"] = task_id
        result["needs_reconciliation"] = True
    if recorder is not None and operation is not None:
        recorder.finish_operation(
            operation.order, after=None, task_id=task_id, result=result
        )
    return result


async def gramps_restore_uploaded_backup(
    ctx: Context,
    file_path: Annotated[
        str, Field(description="Backup archive relative to GRAMPS_MCP_IMPORT_ROOT.")
    ],
    dry_run: bool = True,
    data: bool = True,
    tree_settings: bool = True,
    users: bool = True,
    confirm: bool = False,
    interactive_confirm: bool = False,
    idempotency_key: IdempotencyKey = None,
    auto_backup: AutoBackup = None,
) -> dict[str, Any]:
    """Restore an uploaded backup archive, or preview the changes."""

    if not dry_run:
        _require_confirm(confirm, "Restoring an uploaded backup")
    content, _filename = _read_upload(ctx, file_path, root_kind="import")
    recorder = _recorder()
    note = (
        "Restoring a backup replaces the tree; create a fresh backup first "
        "if the current contents must be recoverable."
    )
    operation = _begin_manual_operation(
        recorder,
        op="backup_restore_upload",
        object_type=None,
        handle=None,
        request={
            "file_path": file_path,
            "data": data,
            "tree_settings": tree_settings,
            "users": users,
        },
        note=note,
    )
    if recorder is not None and operation is None:
        await _mark_envelope_backup(recorder)
    if recorder is not None and operation is not None:
        await recorder.mark_post_started(
            operation.order, phase="backup_restore_upload"
        )
    payload = await client(ctx).post_content(
        "/api/backups/restore",
        content=content,
        content_type="application/x-tar",
        params=_params(
            dry_run=dry_run, data=data, tree_settings=tree_settings, users=users
        ),
    )
    result = {"dry_run": dry_run, "result": payload}
    task_id = _task_id(payload)
    if task_id:
        result["task_id"] = task_id
        result["needs_reconciliation"] = True
    if recorder is not None and operation is not None:
        recorder.finish_operation(
            operation.order, after=None, task_id=task_id, result=result
        )
    return result


async def gramps_create_objects(
    ctx: Context,
    objects: Annotated[
        list[dict[str, Any]],
        Field(
            min_length=1,
            max_length=100,
            description="Gramps objects, each with a _class such as Person or Note.",
        ),
    ],
    confirm: bool = False,
    interactive_confirm: bool = False,
    idempotency_key: IdempotencyKey = None,
    auto_backup: AutoBackup = None,
) -> dict[str, Any]:
    """Create multiple Gramps objects in one transaction."""

    _require_confirm(confirm, "Bulk creation")
    normalized: list[dict[str, Any]] = []
    object_types: list[str] = []
    for item in objects:
        class_name = item.get("_class")
        if not isinstance(class_name, str):
            raise ToolError(f"Unsupported or missing _class: {class_name!r}")
        object_type = _CLASS_TO_TYPE.get(class_name)
        if not object_type:
            raise ToolError(f"Unsupported or missing _class: {class_name!r}")
        normalized.append(_normalize(item, object_type, None))
        object_types.append(object_type)

    recorder = _recorder()
    journal = recorder is not None and recorder.record_operations
    operations: list[Any] = []
    if recorder is not None and not journal:
        await _mark_envelope_backup(recorder)
    if journal:
        assert recorder is not None
        for item, object_type in zip(normalized, object_types, strict=True):
            planned_handle = item.get("handle") or new_client_handle()
            item["handle"] = planned_handle
            operation = recorder.begin_operation(
                op="create",
                object_type=object_type,
                planned_handle=planned_handle,
                request={"object": item},
            )
            operations.append(operation)
        for operation in operations:
            await recorder.mark_post_started(
                operation.order, phase="bulk_create"
            )
    try:
        payload = await client(ctx).post_json(
            "/api/objects/", json=normalized
        )
    except Exception as exc:
        if journal:
            assert recorder is not None
            for operation in operations:
                recorder.fail_operation(
                    operation.order,
                    exc,
                    ambiguous=not isinstance(exc, (GrampsApiError, ToolError)),
                )
        raise
    result = {"requested": len(objects), **_change_summary(payload)}
    if journal:
        assert recorder is not None
        created_by_handle: dict[str, dict[str, Any]] = {}
        changes = payload if isinstance(payload, list) else [payload]
        for change in changes:
            if not isinstance(change, dict):
                continue
            candidate = change.get("new")
            if isinstance(candidate, dict) and isinstance(
                candidate.get("handle"), str
            ):
                created_by_handle[candidate["handle"]] = candidate
        for operation, item, object_type in zip(
            operations, normalized, object_types, strict=True
        ):
            created = created_by_handle.get(item.get("handle", ""))
            if created is None:
                for change in changes:
                    if not isinstance(change, dict):
                        continue
                    candidate = change.get("new")
                    if (
                        isinstance(candidate, dict)
                        and candidate.get("_class") == item.get("_class")
                        and candidate.get("gramps_id") == item.get("gramps_id")
                    ):
                        created = candidate
                        break
            created_handle = (
                created.get("handle") if isinstance(created, dict) else None
            ) or item.get("handle")
            canonical, after_etag = await _get_optional(
                ctx,
                f"/api/{OBJECT_PATHS[object_type]}/"
                f"{quote(created_handle or '', safe='')}",
            )
            if isinstance(canonical, dict):
                created = canonical
            if created is not None:
                operation.handle = created.get("handle") or operation.handle
                recorder._append(
                    "operation_handle_resolved",
                    {"operation": operation.model_dump(mode="json")},
                    operation_order=operation.order,
                )
            recorder.finish_operation(
                operation.order,
                after=created,
                after_etag=after_etag,
                after_fingerprint=(
                    record_fingerprint(created) if created else None
                ),
                result={"handle": item.get("handle")},
            )
    return result


async def gramps_delete_objects_by_handle(
    ctx: Context,
    object_type: WritableObjectType,
    handles: Annotated[list[Handle], Field(min_length=1, max_length=100)],
    background: bool = False,
    confirm: bool = False,
    interactive_confirm: bool = False,
    idempotency_key: IdempotencyKey = None,
    auto_backup: AutoBackup = None,
) -> dict[str, Any]:
    """Delete specific objects of one type by handle."""

    _require_confirm(confirm, "Bulk deletion")
    recorder = _recorder()
    journal = recorder is not None and recorder.record_operations
    operations: list[Any] = []
    if recorder is not None and not journal:
        await _mark_envelope_backup(recorder)
    if journal:
        assert recorder is not None
        for handle in handles:
            before, etag = await _get_optional(
                ctx,
                f"/api/{OBJECT_PATHS[object_type]}/{quote(handle, safe='')}",
            )
            operation = recorder.begin_operation(
                op="delete",
                object_type=object_type,
                handle=handle,
                request={"handle": handle},
                before=before if isinstance(before, dict) else None,
                before_etag=etag,
                before_fingerprint=(
                    record_fingerprint(before)
                    if isinstance(before, dict)
                    else None
                ),
            )
            operations.append(operation)
        for operation in operations:
            await recorder.mark_post_started(
                operation.order, phase="bulk_delete"
            )
    try:
        payload = await client(ctx).post_json(
            "/api/objects/delete-by-handle/",
            json={"namespace": OBJECT_PATHS[object_type], "handles": handles},
            params=_params(background=background),
        )
    except Exception as exc:
        if journal:
            assert recorder is not None
            for operation in operations:
                recorder.fail_operation(
                    operation.order,
                    exc,
                    ambiguous=not isinstance(exc, (GrampsApiError, ToolError)),
                )
        raise
    result = {
        "object_type": object_type,
        "requested": len(handles),
        **_change_summary(payload),
    }
    task_id = _task_id(payload)
    if task_id:
        result["task_id"] = task_id
        result["needs_reconciliation"] = True
    if journal:
        assert recorder is not None
        for operation in operations:
            recorder.finish_operation(
                operation.order,
                after=None,
                task_id=task_id,
                result={"handle": operation.handle},
            )
    return result


async def gramps_edit_objects_by_handle(
    ctx: Context,
    object_type: MergeType,
    handles: Annotated[list[Handle], Field(min_length=1, max_length=100)],
    operations: Annotated[
        list[dict[str, Any]],
        Field(
            min_length=1,
            max_length=20,
            description=(
                "Operations: {\"op\": \"add_tag\", \"handle\": \"...\"}, "
                "{\"op\": \"remove_tag\", \"handle\": \"...\"}, or "
                "{\"op\": \"set_private\", \"value\": true}."
            ),
        ),
    ],
    background: bool = False,
    confirm: bool = False,
    interactive_confirm: bool = False,
    idempotency_key: IdempotencyKey = None,
    auto_backup: AutoBackup = None,
) -> dict[str, Any]:
    """Apply add_tag, remove_tag, or set_private to many objects."""

    _require_confirm(confirm, "Bulk edit")
    for operation in operations:
        kind = operation.get("op")
        if kind not in _EDIT_OPS:
            raise ToolError(f"Unsupported bulk operation: {kind!r}")
        if kind in {"add_tag", "remove_tag"} and not operation.get("handle"):
            raise ToolError(f"{kind} requires a tag handle")
        if kind == "set_private" and not isinstance(operation.get("value"), bool):
            raise ToolError("set_private requires a boolean value")
    recorder = _recorder()
    journal = recorder is not None and recorder.record_operations
    journal_operations: list[Any] = []
    before_records: dict[str, dict[str, Any]] = {}
    if recorder is not None and not journal:
        await _mark_envelope_backup(recorder)
    if journal:
        assert recorder is not None
        for handle in handles:
            before, etag = await _get_optional(
                ctx,
                f"/api/{OBJECT_PATHS[object_type]}/{quote(handle, safe='')}",
            )
            if isinstance(before, dict):
                before_records[handle] = before
            journal_operation = recorder.begin_operation(
                op="update",
                object_type=object_type,
                handle=handle,
                request={"operations": operations},
                before=before if isinstance(before, dict) else None,
                before_etag=etag,
                before_fingerprint=(
                    record_fingerprint(before)
                    if isinstance(before, dict)
                    else None
                ),
            )
            journal_operations.append(journal_operation)
        for journal_operation in journal_operations:
            await recorder.mark_post_started(
                journal_operation.order, phase="bulk_edit"
            )
    try:
        payload = await client(ctx).post_json(
            "/api/objects/edit-by-handle/",
            json={
                "namespace": OBJECT_PATHS[object_type],
                "handles": handles,
                "operations": operations,
            },
            params=_params(background=background),
        )
    except Exception as exc:
        if journal:
            assert recorder is not None
            for journal_operation in journal_operations:
                recorder.fail_operation(
                    journal_operation.order,
                    exc,
                    ambiguous=not isinstance(exc, (GrampsApiError, ToolError)),
                )
        raise
    result = {
        "object_type": object_type,
        "requested": len(handles),
        **_change_summary(payload),
    }
    task_id = _task_id(payload)
    if task_id:
        result["task_id"] = task_id
        result["needs_reconciliation"] = True
    if journal:
        assert recorder is not None
        for journal_operation in journal_operations:
            after = None
            if not task_id:
                current, _etag = await _get_optional(
                    ctx,
                    f"/api/{OBJECT_PATHS[object_type]}/"
                    f"{quote(journal_operation.handle or '', safe='')}",
                )
                if isinstance(current, dict):
                    after = current
            recorder.finish_operation(
                journal_operation.order,
                after=after,
                after_fingerprint=(
                    record_fingerprint(after) if after else None
                ),
                task_id=task_id,
                result={"handle": journal_operation.handle},
            )
    return result


async def gramps_create_tree(
    ctx: Context,
    name: Annotated[str, Field(min_length=1, max_length=200)],
    quota_media: Annotated[int | None, Field(ge=0)] = None,
    quota_people: Annotated[int | None, Field(ge=0)] = None,
    min_role_ai: Annotated[int | None, Field(ge=0, le=5)] = None,
    idempotency_key: IdempotencyKey = None,
    auto_backup: AutoBackup = None,
) -> dict[str, Any]:
    """Create a new tree (multi-tree setups only)."""

    body = _params(
        name=name,
        quota_media=quota_media,
        quota_people=quota_people,
        min_role_ai=min_role_ai,
    )
    recorder = _recorder()
    note = "Delete the newly created tree to reverse this operation."
    operation = _begin_manual_operation(
        recorder,
        op="tree_create",
        object_type=None,
        handle=None,
        request={"name": name},
        note=note,
    )
    if recorder is not None and operation is None:
        await _mark_envelope_backup(recorder)
    if recorder is not None and operation is not None:
        await recorder.mark_post_started(operation.order, phase="tree_create")
    payload = await client(ctx).post_json("/api/trees/", json=body)
    result = {"tree": payload}
    _finish_manual_operation(recorder, operation, note=note, result=result)
    return result


async def gramps_update_tree(
    ctx: Context,
    tree_id: Annotated[
        str, Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    ],
    name: Annotated[str | None, Field(min_length=1, max_length=200)] = None,
    quota_media: Annotated[int | None, Field(ge=0)] = None,
    quota_people: Annotated[int | None, Field(ge=0)] = None,
    min_role_ai: Annotated[int | None, Field(ge=0, le=5)] = None,
    idempotency_key: IdempotencyKey = None,
    auto_backup: AutoBackup = None,
) -> dict[str, Any]:
    """Update a tree's name or quotas."""

    body = _params(
        name=name,
        quota_media=quota_media,
        quota_people=quota_people,
        min_role_ai=min_role_ai,
    )
    recorder = _recorder()
    before = None
    if recorder is not None and recorder.record_operations:
        existing, _etag = await _get_optional(ctx, f"/api/trees/{tree_id}")
        if isinstance(existing, dict):
            before = existing
    note = "Restore the tree name/quotas from the before-snapshot to reverse this change."
    operation = _begin_manual_operation(
        recorder,
        op="tree_update",
        object_type=None,
        handle=None,
        request={"tree_id": tree_id, "fields": sorted(body)},
        note=note,
        before=before,
    )
    if recorder is not None and operation is None:
        await _mark_envelope_backup(recorder)
    if recorder is not None and operation is not None:
        await recorder.mark_post_started(operation.order, phase="tree_update")
    payload = await client(ctx).put_json(f"/api/trees/{tree_id}", json=body)
    result = {"tree_id": tree_id, "result": payload}
    _finish_manual_operation(recorder, operation, note=note, result=result)
    return result


async def gramps_set_tree_enabled(
    ctx: Context,
    tree_id: Annotated[
        str, Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    ],
    enabled: bool,
    confirm: bool = False,
    interactive_confirm: bool = False,
    idempotency_key: IdempotencyKey = None,
    auto_backup: AutoBackup = None,
) -> dict[str, Any]:
    """Enable or disable a tree."""

    _require_confirm(confirm, "Changing tree availability")
    recorder = _recorder()
    note = (
        f"Set the tree back to enabled={not enabled} to reverse this change."
    )
    operation = _begin_manual_operation(
        recorder,
        op="tree_enable",
        object_type=None,
        handle=None,
        request={"tree_id": tree_id, "enabled": enabled},
        note=note,
    )
    if recorder is not None and operation is None:
        await _mark_envelope_backup(recorder)
    if recorder is not None and operation is not None:
        await recorder.mark_post_started(operation.order, phase="tree_enable")
    action = "enable" if enabled else "disable"
    payload = await client(ctx).post_json(f"/api/trees/{tree_id}/{action}")
    result = {"tree_id": tree_id, "enabled": enabled, "result": payload}
    _finish_manual_operation(recorder, operation, note=note, result=result)
    return result


async def gramps_repair_tree(
    ctx: Context,
    tree_id: Annotated[
        str, Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    ],
    confirm: bool = False,
    interactive_confirm: bool = False,
    idempotency_key: IdempotencyKey = None,
    auto_backup: AutoBackup = None,
) -> dict[str, Any]:
    """Run Gramps' database check and repair on a tree."""

    _require_confirm(confirm, "Tree repair")
    recorder = _recorder()
    note = (
        "Tree repair is not automatically reversible; restore a pre-repair "
        "backup if the repair changed data unexpectedly."
    )
    operation = _begin_manual_operation(
        recorder,
        op="tree_repair",
        object_type=None,
        handle=None,
        request={"tree_id": tree_id},
        note=note,
    )
    if recorder is not None and operation is None:
        await _mark_envelope_backup(recorder)
    if recorder is not None and operation is not None:
        await recorder.mark_post_started(operation.order, phase="tree_repair")
    payload = await client(ctx).post_json(f"/api/trees/{tree_id}/repair")
    result = {"tree_id": tree_id, "result": payload}
    _finish_manual_operation(recorder, operation, note=note, result=result)
    return result


async def gramps_migrate_tree(
    ctx: Context,
    tree_id: Annotated[
        str, Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    ],
    confirm: bool = False,
    interactive_confirm: bool = False,
    idempotency_key: IdempotencyKey = None,
    auto_backup: AutoBackup = None,
) -> dict[str, Any]:
    """Upgrade a tree's database schema."""

    _require_confirm(confirm, "Tree schema migration")
    recorder = _recorder()
    note = (
        "Tree schema migration is not automatically reversible; restore a "
        "pre-migration backup to recover the previous schema."
    )
    operation = _begin_manual_operation(
        recorder,
        op="tree_migrate",
        object_type=None,
        handle=None,
        request={"tree_id": tree_id},
        note=note,
    )
    if recorder is not None and operation is None:
        await _mark_envelope_backup(recorder)
    if recorder is not None and operation is not None:
        await recorder.mark_post_started(
            operation.order, phase="tree_migrate"
        )
    payload = await client(ctx).post_json(f"/api/trees/{tree_id}/migrate")
    result = {"tree_id": tree_id, "result": payload}
    _finish_manual_operation(recorder, operation, note=note, result=result)
    return result


async def gramps_set_tree_config(
    ctx: Context,
    tree_id: Annotated[
        str, Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    ],
    config: dict[str, Any],
    confirm: bool = False,
    interactive_confirm: bool = False,
    idempotency_key: IdempotencyKey = None,
    auto_backup: AutoBackup = None,
) -> dict[str, Any]:
    """Replace a tree's configuration blob."""

    _require_confirm(confirm, "Replacing tree configuration")
    recorder = _recorder()
    before = None
    if recorder is not None and recorder.record_operations:
        existing, _etag = await _get_optional(
            ctx, f"/api/trees/{tree_id}/config"
        )
        if isinstance(existing, dict):
            before = existing
    note = "Restore the previous tree configuration from the before-snapshot to reverse this change."
    operation = _begin_manual_operation(
        recorder,
        op="tree_config",
        object_type=None,
        handle=None,
        request={"tree_id": tree_id},
        note=note,
        before=before,
    )
    if recorder is not None and operation is None:
        await _mark_envelope_backup(recorder)
    if recorder is not None and operation is not None:
        await recorder.mark_post_started(operation.order, phase="tree_config")
    payload = await client(ctx).put_json(
        f"/api/trees/{tree_id}/config", json=config
    )
    result = {"tree_id": tree_id, "config": payload}
    _finish_manual_operation(recorder, operation, note=note, result=result)
    return result


EXTRA_WRITE_TOOLS = [
    gramps_merge_objects,
    gramps_set_bookmark,
    gramps_set_name_group,
    gramps_save_custom_filter,
    gramps_delete_custom_filter,
    gramps_update_researcher,
    gramps_reindex_search,
    gramps_upload_media_file,
    gramps_ocr_media,
    gramps_create_media_archive,
    gramps_upload_media_archive_zip,
    gramps_import_file,
    gramps_restore_file,
    gramps_create_backup,
    gramps_delete_backup,
    gramps_restore_backup,
    gramps_restore_uploaded_backup,
    gramps_create_objects,
    gramps_delete_objects_by_handle,
    gramps_edit_objects_by_handle,
    gramps_create_tree,
    gramps_update_tree,
    gramps_set_tree_enabled,
    gramps_repair_tree,
    gramps_migrate_tree,
    gramps_set_tree_config,
]

EXTRA_WRITE_TOOL_NAMES = {func.__name__ for func in EXTRA_WRITE_TOOLS}

EXTRA_WRITE_TITLES = {
    "gramps_merge_objects": "Merge duplicate records",
    "gramps_set_bookmark": "Set a bookmark",
    "gramps_set_name_group": "Set a surname group",
    "gramps_save_custom_filter": "Create or update a custom filter",
    "gramps_delete_custom_filter": "Delete a custom filter",
    "gramps_update_researcher": "Update researcher information",
    "gramps_reindex_search": "Rebuild the search index",
    "gramps_upload_media_file": "Replace a media file",
    "gramps_ocr_media": "Run OCR on media",
    "gramps_create_media_archive": "Create a media archive",
    "gramps_upload_media_archive_zip": "Import a media ZIP",
    "gramps_import_file": "Import a file",
    "gramps_restore_file": "Restore a tree from a file",
    "gramps_create_backup": "Create a backup",
    "gramps_delete_backup": "Delete a backup",
    "gramps_restore_backup": "Restore a backup",
    "gramps_restore_uploaded_backup": "Restore an uploaded backup",
    "gramps_create_objects": "Create objects in bulk",
    "gramps_delete_objects_by_handle": "Delete objects in bulk",
    "gramps_edit_objects_by_handle": "Edit objects in bulk",
    "gramps_create_tree": "Create a tree",
    "gramps_update_tree": "Update a tree",
    "gramps_set_tree_enabled": "Enable or disable a tree",
    "gramps_repair_tree": "Repair a tree",
    "gramps_migrate_tree": "Migrate a tree schema",
    "gramps_set_tree_config": "Set tree configuration",
}


def register_extra_write_tools(
    mcp: MCPServer,
    *,
    include_admin: bool = True,
    toolsets: frozenset[str] = frozenset({"all"}),
    extra_write_names: frozenset[str] = frozenset(),
) -> None:
    for func in EXTRA_WRITE_TOOLS:
        name = func.__name__
        if not include_admin and name in ADMIN_TOOL_NAMES:
            continue
        if not tool_enabled(
            name,
            toolsets=toolsets,
            writes_enabled=True,
            admin_enabled=include_admin,
            extra_write_names=set(extra_write_names),
        ):
            continue
        if name == "gramps_merge_objects":
            annotations = MERGE
        elif name in {
            "gramps_delete_custom_filter",
            "gramps_delete_backup",
            "gramps_delete_objects_by_handle",
            "gramps_restore_file",
            "gramps_restore_backup",
            "gramps_restore_uploaded_backup",
            "gramps_repair_tree",
            "gramps_migrate_tree",
            "gramps_set_tree_enabled",
        }:
            annotations = DELETE
        elif name in {
            "gramps_save_custom_filter",
            "gramps_update_researcher",
            "gramps_upload_media_file",
            "gramps_edit_objects_by_handle",
            "gramps_update_tree",
            "gramps_set_tree_config",
        }:
            annotations = UPDATE
        else:
            annotations = WRITE
        destructive = name in {
            "gramps_merge_objects",
            "gramps_delete_custom_filter",
            "gramps_delete_backup",
            "gramps_upload_media_archive_zip",
            "gramps_import_file",
            "gramps_restore_file",
            "gramps_restore_backup",
            "gramps_restore_uploaded_backup",
            "gramps_delete_objects_by_handle",
            "gramps_edit_objects_by_handle",
            "gramps_upload_media_file",
            "gramps_repair_tree",
            "gramps_migrate_tree",
            "gramps_set_tree_enabled",
            "gramps_set_tree_config",
        }
        requires_confirm = name in {
            "gramps_merge_objects",
            "gramps_delete_custom_filter",
            "gramps_delete_backup",
            "gramps_upload_media_archive_zip",
            "gramps_import_file",
            "gramps_restore_file",
            "gramps_restore_backup",
            "gramps_restore_uploaded_backup",
            "gramps_create_objects",
            "gramps_delete_objects_by_handle",
            "gramps_edit_objects_by_handle",
            "gramps_set_tree_enabled",
            "gramps_repair_tree",
            "gramps_migrate_tree",
            "gramps_set_tree_config",
        }
        backup_excluded = name in {
            "gramps_create_backup",
            "gramps_delete_backup",
            "gramps_restore_backup",
            "gramps_restore_uploaded_backup",
        }
        record_operations = name not in {
            "gramps_reindex_search",
            "gramps_ocr_media",
            "gramps_create_media_archive",
            "gramps_create_backup",
        }
        journaled = journal_tool(
            origin="extras",
            destructive=destructive,
            requires_confirm=requires_confirm,
            record_operations=record_operations,
            backup_excluded=backup_excluded,
            requires_admin=name in ADMIN_TOOL_NAMES,
        )(func)
        mcp.tool(
            name=name,
            title=EXTRA_WRITE_TITLES[name],
            description=compose_description(name, func.__doc__),
            annotations=annotations,
        )(audit_tool(tool_errors(journaled)))
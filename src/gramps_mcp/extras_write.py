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
from .toolsets import ADMIN_TOOL_NAMES, tool_enabled
from .writes import ETagConflictError, _normalize

MergeType = MergeObjectType

_CLASS_TO_TYPE = {class_name: key for key, class_name in CLASS_NAMES.items()}

# Merging deletes the titanic record and cannot be repeated with the same
# result, so it is destructive and non-idempotent.
MERGE = DESTRUCTIVE_WRITE
_EDIT_OPS = {"add_tag", "remove_tag", "set_private"}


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
    if before_post is not None:
        # Record that the merge POST is about to be sent. Reconciliation
        # must never infer success from a missing titanic record unless
        # this marker was persisted.
        await before_post()
    payload = await client(ctx).post_json(path, json=body)
    return {
        "operation": "merged",
        "object_type": object_type,
        "phoenix_handle": phoenix_handle,
        "titanic_handle": titanic_handle,
        **_change_summary(payload),
    }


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
) -> dict[str, Any]:
    """Add or remove a bookmark."""

    path = f"/api/bookmarks/{namespace}/{quote(handle, safe='')}"
    if bookmarked:
        await client(ctx).put_json(path, json=None)
    else:
        await client(ctx).delete_json(path)
    return {
        "namespace": namespace,
        "handle": handle,
        "bookmarked": bookmarked,
    }


async def gramps_set_name_group(
    ctx: Context,
    surname: Annotated[str, Field(min_length=1, max_length=200)],
    group: Annotated[str, Field(min_length=1, max_length=200)],
) -> dict[str, Any]:
    """Map a surname to a canonical name group."""

    payload = await client(ctx).post_json(
        f"/api/name-groups/{quote(surname, safe='')}/{quote(group, safe='')}"
    )
    return {"surname": surname, "group": group, "result": payload}


async def gramps_save_custom_filter(
    ctx: Context,
    namespace: FilterNamespace,
    name: Annotated[str, Field(min_length=1, max_length=200)],
    rules: Annotated[list[dict[str, Any]], Field(min_length=1, max_length=100)],
    comment: Annotated[str, Field(max_length=1000)] = "",
    function: Literal["and", "or", "one"] = "and",
    invert: bool = False,
    update: bool = False,
) -> dict[str, Any]:
    """Create or update a custom filter."""

    body = {
        "name": name,
        "comment": comment,
        "rules": rules,
        "function": function,
        "invert": invert,
    }
    path = f"/api/filters/{namespace}"
    if update:
        payload = await client(ctx).put_json(path, json=body)
    else:
        payload = await client(ctx).post_json(path, json=body)
    return {"namespace": namespace, "name": name, "result": payload}


async def gramps_delete_custom_filter(
    ctx: Context,
    namespace: FilterNamespace,
    name: Annotated[str, Field(min_length=1, max_length=200)],
    force: bool = False,
    confirm: bool = False,
    interactive_confirm: bool = False,
) -> dict[str, Any]:
    """Delete a custom filter."""

    _require_confirm(confirm, "Deleting a custom filter")
    params = {"force": ""} if force else None
    payload = await client(ctx).delete_json(
        f"/api/filters/{namespace}/{quote(name, safe='')}", params=params
    )
    return {"namespace": namespace, "name": name, "result": payload}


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
) -> dict[str, Any]:
    """Update the tree's researcher information."""

    payload = await client(ctx).put_json("/api/metadata/researcher/", json=data)
    return {"researcher": payload}


async def gramps_reindex_search(
    ctx: Context, full: bool = False, confirm: bool = False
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
) -> dict[str, Any]:
    """Replace or restore the file for an existing media record."""

    content, filename = _read_upload(ctx, file_path, root_kind="media")
    content_type = (
        mime_type
        or mimetypes.guess_type(filename)[0]
        or "application/octet-stream"
    )
    payload = await client(ctx).put_content(
        f"/api/media/{quote(handle, safe='')}/file",
        content=content,
        content_type=content_type,
        params=_params(uploadmissing=upload_missing),
    )
    return {"handle": handle, "result": payload}


async def gramps_ocr_media(
    ctx: Context,
    handle: Handle,
    lang: Annotated[
        str,
        Field(min_length=1, max_length=20, description="Tesseract language, e.g. eng."),
    ],
    format: Literal["string", "data", "boxes", "hocr"] = "string",
) -> dict[str, Any]:
    """Run OCR on a media file."""

    await ctx.report_progress(0, 1, "Starting OCR")
    payload = await client(ctx).post_json(
        f"/api/media/{quote(handle, safe='')}/ocr",
        params=_params(lang=lang, format=format),
    )
    await ctx.report_progress(1, 1, "OCR task started")
    return {"handle": handle, "result": payload}


async def gramps_create_media_archive(ctx: Context) -> dict[str, Any]:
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
) -> dict[str, Any]:
    """Upload a ZIP of media files for import."""

    _require_confirm(confirm, "Media archive import")
    content, _filename = _read_upload(ctx, file_path, root_kind="media")
    payload = await client(ctx).post_content(
        "/api/media/archive/upload/zip",
        content=content,
        content_type="application/zip",
    )
    return {"result": payload}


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
) -> dict[str, Any]:
    """Import a file into the tree, or preview it with dry_run."""

    if not dry_run:
        _require_confirm(confirm, "Importing a file")
    content, _filename = _read_upload(ctx, file_path, root_kind="import")
    await ctx.report_progress(0, 1, "Uploading import file")
    payload = await client(ctx).post_content(
        f"/api/importers/{quote(extension, safe='')}/file",
        content=content,
        content_type="application/octet-stream",
        params=_params(dry_run=dry_run),
    )
    await ctx.report_progress(1, 1, "Import task started")
    return {"extension": extension, "dry_run": dry_run, "result": payload}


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
) -> dict[str, Any]:
    """Replace the tree contents with an uploaded backup file."""

    if not dry_run:
        _require_confirm(confirm, "Restoring a tree")
    content, _filename = _read_upload(ctx, file_path, root_kind="import")
    payload = await client(ctx).post_content(
        f"/api/importers/{quote(extension, safe='')}/file/restore",
        content=content,
        content_type="application/octet-stream",
        params=_params(dry_run=dry_run),
    )
    return {"extension": extension, "dry_run": dry_run, "result": payload}


async def gramps_create_backup(ctx: Context) -> dict[str, Any]:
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
) -> dict[str, Any]:
    """Delete a stored backup."""

    _require_confirm(confirm, "Deleting a backup")
    await client(ctx).delete_json(f"/api/backups/{quote(backup_id, safe='')}")
    return {"backup_id": backup_id, "deleted": True}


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
) -> dict[str, Any]:
    """Restore a stored backup, or preview the changes with dry_run."""

    if not dry_run:
        _require_confirm(confirm, "Restoring a backup")
    payload = await client(ctx).post_json(
        f"/api/backups/{quote(backup_id, safe='')}/restore",
        params=_params(
            dry_run=dry_run, data=data, tree_settings=tree_settings, users=users
        ),
    )
    return {"backup_id": backup_id, "dry_run": dry_run, "result": payload}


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
) -> dict[str, Any]:
    """Restore an uploaded backup archive, or preview the changes."""

    if not dry_run:
        _require_confirm(confirm, "Restoring an uploaded backup")
    content, _filename = _read_upload(ctx, file_path, root_kind="import")
    payload = await client(ctx).post_content(
        "/api/backups/restore",
        content=content,
        content_type="application/x-tar",
        params=_params(
            dry_run=dry_run, data=data, tree_settings=tree_settings, users=users
        ),
    )
    return {"dry_run": dry_run, "result": payload}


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
) -> dict[str, Any]:
    """Create multiple Gramps objects in one transaction."""

    _require_confirm(confirm, "Bulk creation")
    normalized = []
    for item in objects:
        class_name = item.get("_class")
        if not isinstance(class_name, str):
            raise ToolError(f"Unsupported or missing _class: {class_name!r}")
        object_type = _CLASS_TO_TYPE.get(class_name)
        if not object_type:
            raise ToolError(f"Unsupported or missing _class: {class_name!r}")
        normalized.append(_normalize(item, object_type, None))
    payload = await client(ctx).post_json("/api/objects/", json=normalized)
    return {"requested": len(objects), **_change_summary(payload)}


async def gramps_delete_objects_by_handle(
    ctx: Context,
    object_type: WritableObjectType,
    handles: Annotated[list[Handle], Field(min_length=1, max_length=100)],
    background: bool = False,
    confirm: bool = False,
    interactive_confirm: bool = False,
) -> dict[str, Any]:
    """Delete specific objects of one type by handle."""

    _require_confirm(confirm, "Bulk deletion")
    payload = await client(ctx).post_json(
        "/api/objects/delete-by-handle/",
        json={"namespace": OBJECT_PATHS[object_type], "handles": handles},
        params=_params(background=background),
    )
    return {
        "object_type": object_type,
        "requested": len(handles),
        **_change_summary(payload),
    }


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
    payload = await client(ctx).post_json(
        "/api/objects/edit-by-handle/",
        json={
            "namespace": OBJECT_PATHS[object_type],
            "handles": handles,
            "operations": operations,
        },
        params=_params(background=background),
    )
    return {
        "object_type": object_type,
        "requested": len(handles),
        **_change_summary(payload),
    }


async def gramps_create_tree(
    ctx: Context,
    name: Annotated[str, Field(min_length=1, max_length=200)],
    quota_media: Annotated[int | None, Field(ge=0)] = None,
    quota_people: Annotated[int | None, Field(ge=0)] = None,
    min_role_ai: Annotated[int | None, Field(ge=0, le=5)] = None,
) -> dict[str, Any]:
    """Create a new tree (multi-tree setups only)."""

    body = _params(
        name=name,
        quota_media=quota_media,
        quota_people=quota_people,
        min_role_ai=min_role_ai,
    )
    payload = await client(ctx).post_json("/api/trees/", json=body)
    return {"tree": payload}


async def gramps_update_tree(
    ctx: Context,
    tree_id: Annotated[
        str, Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    ],
    name: Annotated[str | None, Field(min_length=1, max_length=200)] = None,
    quota_media: Annotated[int | None, Field(ge=0)] = None,
    quota_people: Annotated[int | None, Field(ge=0)] = None,
    min_role_ai: Annotated[int | None, Field(ge=0, le=5)] = None,
) -> dict[str, Any]:
    """Update a tree's name or quotas."""

    body = _params(
        name=name,
        quota_media=quota_media,
        quota_people=quota_people,
        min_role_ai=min_role_ai,
    )
    payload = await client(ctx).put_json(f"/api/trees/{tree_id}", json=body)
    return {"tree_id": tree_id, "result": payload}


async def gramps_set_tree_enabled(
    ctx: Context,
    tree_id: Annotated[
        str, Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    ],
    enabled: bool,
    confirm: bool = False,
    interactive_confirm: bool = False,
) -> dict[str, Any]:
    """Enable or disable a tree."""

    _require_confirm(confirm, "Changing tree availability")
    action = "enable" if enabled else "disable"
    payload = await client(ctx).post_json(f"/api/trees/{tree_id}/{action}")
    return {"tree_id": tree_id, "enabled": enabled, "result": payload}


async def gramps_repair_tree(
    ctx: Context,
    tree_id: Annotated[
        str, Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    ],
    confirm: bool = False,
    interactive_confirm: bool = False,
) -> dict[str, Any]:
    """Run Gramps' database check and repair on a tree."""

    _require_confirm(confirm, "Tree repair")
    payload = await client(ctx).post_json(f"/api/trees/{tree_id}/repair")
    return {"tree_id": tree_id, "result": payload}


async def gramps_migrate_tree(
    ctx: Context,
    tree_id: Annotated[
        str, Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    ],
    confirm: bool = False,
    interactive_confirm: bool = False,
) -> dict[str, Any]:
    """Upgrade a tree's database schema."""

    _require_confirm(confirm, "Tree schema migration")
    payload = await client(ctx).post_json(f"/api/trees/{tree_id}/migrate")
    return {"tree_id": tree_id, "result": payload}


async def gramps_set_tree_config(
    ctx: Context,
    tree_id: Annotated[
        str, Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    ],
    config: dict[str, Any],
    confirm: bool = False,
    interactive_confirm: bool = False,
) -> dict[str, Any]:
    """Replace a tree's configuration blob."""

    _require_confirm(confirm, "Replacing tree configuration")
    payload = await client(ctx).put_json(
        f"/api/trees/{tree_id}/config", json=config
    )
    return {"tree_id": tree_id, "config": payload}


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
        mcp.tool(
            name=name,
            title=EXTRA_WRITE_TITLES[name],
            description=func.__doc__,
            annotations=annotations,
        )(audit_tool(tool_errors(func)))
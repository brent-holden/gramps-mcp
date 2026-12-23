from __future__ import annotations

import mimetypes
import re
from copy import deepcopy
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import quote

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from .audit import audit_tool
from .client import GrampsApiError
from .toolsets import tool_enabled
from .validation import validate_object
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
    payload = await client(ctx).post_json(
        f"/api/{OBJECT_PATHS[object_type]}/", json=obj
    )
    return _summary(payload, object_type, "created", handle=obj.get("handle"))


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
    try:
        payload = await client(ctx).put_json(
            path,
            json=obj,
            extra_headers={"If-Match": etag} if etag else None,
        )
    except GrampsApiError as exc:
        if exc.status_code == 412:
            # Surface a lost update as the same conflict type used by the
            # expected-ETag preflight so callers can retry from a fresh read.
            raise ETagConflictError(
                object_type, handle, expected_etag, etag
            ) from exc
        raise
    return _summary(payload, object_type, "updated", handle=handle)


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
    payload = await client(ctx).delete_json(
        f"/api/{OBJECT_PATHS[object_type]}/{quote(handle, safe='')}"
    )
    return _summary(payload, object_type, "deleted", handle=handle)


async def _upload_media(
    ctx: Context,
    file_path: str,
    description: str | None,
    mime_type: str | None,
    metadata: dict[str, Any] | None,
) -> dict[str, Any]:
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

    content_type = (
        mime_type
        or mimetypes.guess_type(candidate.name)[0]
        or "application/octet-stream"
    )
    payload = await client(ctx).post_content(
        "/api/media/", content=candidate.read_bytes(), content_type=content_type
    )
    created = _changed_object(payload, "Media")
    if created is None:
        return _summary(payload, "media", "uploaded")

    updates = dict(metadata or {})
    if description:
        updates["desc"] = description
    if updates:
        obj = _normalize(updates, "media", created["handle"])
        merged = _merge(created, obj)
        merged["_class"] = "Media"
        merged["handle"] = created["handle"]
        payload = await client(ctx).put_json(
            f"/api/media/{quote(created['handle'], safe='')}", json=merged
        )
        return _summary(payload, "media", "uploaded", handle=created["handle"])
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
        if enabled(create_tool.__name__):
            mcp.tool(
                name=f"gramps_create_{object_type}",
                title=f"Create {object_type}",
                description=create_tool.__doc__,
                annotations=WRITE,
            )(audit_tool(tool_errors(create_tool)))
        if enabled(update_tool.__name__):
            mcp.tool(
                name=f"gramps_update_{object_type}",
                title=f"Update {object_type}",
                description=update_tool.__doc__,
                annotations=UPDATE,
            )(audit_tool(tool_errors(update_tool)))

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
        payload = await client(ctx).post_json(
            f"/api/transactions/history/{transaction_id}/undo", params=params
        )
        return {"transaction_id": transaction_id, "result": payload}

    mcp.tool(
        name="gramps_delete_object",
        title="Delete a Gramps object",
        description=gramps_delete_object.__doc__,
        annotations=DELETE,
    )(audit_tool(tool_errors(gramps_delete_object)))
    mcp.tool(
        name="gramps_upload_media",
        title="Upload a media file",
        description=gramps_upload_media.__doc__,
        annotations=WRITE,
    )(audit_tool(tool_errors(gramps_upload_media)))
    mcp.tool(
        name="gramps_undo_transaction",
        title="Undo a transaction",
        description=gramps_undo_transaction.__doc__,
        annotations=DELETE,
    )(audit_tool(tool_errors(gramps_undo_transaction)))
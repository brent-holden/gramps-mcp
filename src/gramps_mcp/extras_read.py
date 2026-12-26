from __future__ import annotations

import base64
import json
import mimetypes
import os
import uuid
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import quote

import httpx
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from .shared import (
    READ_ONLY,
    GrampsId,
    Handle,
    Page,
    PageSize,
    client,
    identity_mode,
    pagination,
    settings,
    tool_errors,
)

BookmarkNamespace = Literal[
    "citations",
    "events",
    "families",
    "media",
    "notes",
    "people",
    "places",
    "repositories",
    "sources",
]
FilterNamespace = Literal[
    "people",
    "families",
    "events",
    "places",
    "citations",
    "sources",
    "repositories",
    "media",
    "notes",
]
LivingMode = Literal[
    "IncludeAll",
    "FullNameOnly",
    "LastNameOnly",
    "ReplaceCompleteName",
    "ExcludeAll",
]

_TEXT_MIME_TYPES = {
    "application/json",
    "application/xml",
    "application/javascript",
    "application/x-gedcom",
    "application/x-gramps",
    "application/csv",
    "image/svg+xml",
}


def _params(**kwargs: Any) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in kwargs.items():
        if value is None:
            continue
        if isinstance(value, bool):
            result[key] = "true" if value else "false"
        elif isinstance(value, (list, tuple)):
            result[key] = ",".join(str(item) for item in value)
        else:
            result[key] = value
    return result


_TERMINAL_TASK_STATES = frozenset(
    {"SUCCESS", "SUCCEEDED", "FAILURE", "FAILED", "LOST"}
)


def _task_state(payload: Any) -> str:
    if not isinstance(payload, dict):
        return ""
    return str(payload.get("state") or payload.get("status") or "").upper()


def _has_terminal_task(payload: Any) -> bool:
    if isinstance(payload, list):
        return any(_task_state(item) in _TERMINAL_TASK_STATES for item in payload)
    if not isinstance(payload, dict):
        return False
    if _task_state(payload) in _TERMINAL_TASK_STATES:
        return True
    for key in ("items", "tasks"):
        nested = payload.get(key)
        if isinstance(nested, list) and any(
            _task_state(item) in _TERMINAL_TASK_STATES for item in nested
        ):
            return True
    return False


async def _clear_cache_for_terminal_tasks(ctx: Context, payload: Any) -> None:
    if _has_terminal_task(payload):
        await client(ctx).cache_clear()


def _binary_payload(
    response: httpx.Response, max_bytes: int, *, force_text: bool = False
) -> dict[str, Any]:
    content = response.content
    if len(content) > max_bytes:
        raise ToolError(
            f"Response is {len(content)} bytes; the limit is {max_bytes} "
            "(GRAMPS_MCP_MAX_DOWNLOAD_BYTES)."
        )
    mime_type = response.headers.get("Content-Type", "application/octet-stream")
    mime_type = mime_type.split(";", 1)[0].strip()
    is_text = force_text or mime_type.startswith("text/") or mime_type in _TEXT_MIME_TYPES
    return {
        "mime_type": mime_type,
        "size": len(content),
        "encoding": "utf-8" if is_text else "base64",
        "content": content.decode("utf-8", errors="replace")
        if is_text
        else base64.b64encode(content).decode("ascii"),
    }


async def _download(
    ctx: Context,
    path: str,
    *,
    params: dict[str, Any] | None = None,
    force_text: bool = False,
    filename: str | None = None,
) -> dict[str, Any]:
    runtime = settings(ctx)
    response = await client(ctx).get_response(path, params=params)
    payload = _binary_payload(
        response, runtime.max_download_bytes, force_text=force_text
    )
    if runtime.download_dir is None:
        # Saving downloads is opt-in.  Without a configured download
        # directory, return the inline payload as before.
        return payload
    if identity_mode(ctx) == "local":
        directory = runtime.download_dir
    else:
        # Multi-user downloads must stay in the caller's private tenant root.
        # Never fall back to the process-wide directory when tenant path
        # resolution/confinement fails (for example a symlinked ancestor).
        from .tenancy import download_directory

        directory = download_directory(ctx)
        if directory is None:
            raise ValueError("tenant download directory is unavailable")
    from .identity import confine_tenant_path

    directory = confine_tenant_path(directory)
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    name = Path(filename).name if filename else f"gramps-{uuid.uuid4().hex}"
    if not Path(name).suffix:
        name += mimetypes.guess_extension(payload["mime_type"]) or ".bin"
    destination = directory / name
    if destination.exists():
        destination = directory / f"{destination.stem}-{uuid.uuid4().hex[:8]}{destination.suffix}"
    fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(response.content)
    return {
        "saved_to": str(destination),
        "mime_type": payload["mime_type"],
        "size": payload["size"],
    }


async def gramps_get_person_ydna(
    ctx: Context,
    handle: Handle,
    raw: bool = False,
    locale: Annotated[str | None, Field(min_length=2, max_length=5)] = None,
) -> dict[str, Any]:
    """Get Y-DNA clade information for a person."""

    payload = await client(ctx).get_json(
        f"/api/people/{quote(handle, safe='')}/ydna",
        params=_params(raw=raw, locale=locale),
    )
    return {"handle": handle, "ydna": payload}


async def gramps_get_people_timeline(
    ctx: Context,
    handles: list[Handle] | None = None,
    anchor: Handle | None = None,
    dates: Annotated[str | None, Field(max_length=64)] = None,
    events: Annotated[str | None, Field(max_length=300)] = None,
    event_classes: Annotated[str | None, Field(max_length=200)] = None,
    filter_name: Annotated[str | None, Field(max_length=200)] = None,
    rules: dict[str, Any] | None = None,
    discard_empty: bool = True,
    ratings: bool = False,
    first: bool = True,
    last: bool = True,
    omit_anchor: bool = True,
    precision: Annotated[int, Field(ge=1, le=3)] = 1,
    page: Page = 1,
    pagesize: PageSize = 50,
) -> dict[str, Any]:
    """Get a consolidated timeline for many people or a filtered set."""

    params = _params(
        handles=handles,
        anchor=anchor,
        dates=dates,
        events=events,
        event_classes=event_classes,
        filter=filter_name,
        rules=json.dumps(rules, separators=(",", ":")) if rules else None,
        discard_empty=discard_empty,
        ratings=ratings,
        first=first,
        last=last,
        omit_anchor=omit_anchor,
        precision=precision,
        page=page,
        pagesize=pagesize,
        strip="true",
    )
    payload = await client(ctx).get_list("/api/timelines/people/", params=params)
    return pagination(page, pagesize, payload)


async def gramps_get_families_timeline(
    ctx: Context,
    handles: list[Handle] | None = None,
    dates: Annotated[str | None, Field(max_length=64)] = None,
    events: Annotated[str | None, Field(max_length=300)] = None,
    event_classes: Annotated[str | None, Field(max_length=200)] = None,
    filter_name: Annotated[str | None, Field(max_length=200)] = None,
    rules: dict[str, Any] | None = None,
    discard_empty: bool = True,
    ratings: bool = False,
    page: Page = 1,
    pagesize: PageSize = 50,
) -> dict[str, Any]:
    """Get a consolidated timeline for many families or a filtered set."""

    params = _params(
        handles=handles,
        dates=dates,
        events=events,
        event_classes=event_classes,
        filter=filter_name,
        rules=json.dumps(rules, separators=(",", ":")) if rules else None,
        discard_empty=discard_empty,
        ratings=ratings,
        page=page,
        pagesize=pagesize,
        strip="true",
    )
    payload = await client(ctx).get_list("/api/timelines/families/", params=params)
    return pagination(page, pagesize, payload)


async def gramps_get_place_coordinates(ctx: Context) -> dict[str, Any]:
    """Get names and coordinates for all places."""

    payload = await client(ctx).get_json("/api/places/coordinates/")
    return {"places": payload}


async def gramps_get_facts(
    ctx: Context,
    gramps_id: GrampsId | None = None,
    handle: Handle | None = None,
    living: LivingMode = "IncludeAll",
    locale: Annotated[str | None, Field(min_length=2, max_length=5)] = None,
    person: Annotated[
        str | None,
        Field(
            max_length=200,
            description="Built-in (Descendants, Ancestors, CommonAncestor, "
            "DescendantFamilies) or custom person filter.",
        ),
    ] = None,
    private: bool = False,
    rank: Annotated[int, Field(ge=1, le=100)] = 1,
) -> dict[str, Any]:
    """Get record facts and statistics, optionally scoped to a person filter."""

    if person and not (gramps_id or handle):
        raise ToolError("person requires gramps_id or handle as its anchor")
    if (gramps_id or handle) and not person:
        raise ToolError("gramps_id/handle require person to name the filter")
    payload = await client(ctx).get_json(
        "/api/facts/",
        params=_params(
            gramps_id=gramps_id,
            handle=handle,
            living=living,
            locale=locale,
            person=person,
            private=private,
            rank=rank,
        ),
    )
    return {"facts": payload}


async def gramps_get_name_formats(ctx: Context) -> dict[str, Any]:
    """List configured Gramps name formats."""

    return {"formats": await client(ctx).get_json("/api/name-formats/")}


async def gramps_get_name_groups(
    ctx: Context,
    surname: Annotated[str | None, Field(min_length=1, max_length=200)] = None,
    group: Annotated[str | None, Field(min_length=1, max_length=200)] = None,
) -> dict[str, Any]:
    """List surname-to-group mappings, or look up one surname."""

    if surname and group:
        payload = await client(ctx).get_json(
            f"/api/name-groups/{quote(surname, safe='')}/{quote(group, safe='')}"
        )
    elif surname:
        payload = await client(ctx).get_json(
            f"/api/name-groups/{quote(surname, safe='')}"
        )
    else:
        payload = await client(ctx).get_json("/api/name-groups/")
    return {"name_groups": payload}


async def gramps_get_bookmarks(
    ctx: Context, namespace: BookmarkNamespace | None = None
) -> dict[str, Any]:
    """List bookmarks for all namespaces or one namespace."""

    path = f"/api/bookmarks/{namespace}" if namespace else "/api/bookmarks/"
    return {"bookmarks": await client(ctx).get_json(path)}


async def gramps_get_custom_filters(
    ctx: Context,
    namespace: FilterNamespace | None = None,
    name: Annotated[str | None, Field(min_length=1, max_length=200)] = None,
    filters: list[Annotated[str, Field(min_length=1, max_length=200)]] | None = None,
    rules: list[Annotated[str, Field(min_length=1, max_length=200)]] | None = None,
    locale: Annotated[str | None, Field(min_length=1, max_length=5)] = None,
) -> dict[str, Any]:
    """List custom filters and their rules, or fetch one named filter."""

    if name:
        if not namespace:
            raise ToolError("namespace is required when name is provided")
        payload = await client(ctx).get_json(
            f"/api/filters/{namespace}/{quote(name, safe='')}"
        )
    elif namespace:
        payload = await client(ctx).get_json(
            f"/api/filters/{namespace}",
            params=_params(filters=filters, rules=rules, locale=locale),
        )
    else:
        payload = await client(ctx).get_json(
            "/api/filters/", params=_params(locale=locale)
        )
    return {"filters": payload}


async def gramps_get_translations(
    ctx: Context,
    locale: Annotated[str | None, Field(min_length=1, max_length=5)] = None,
    sort: list[Annotated[str, Field(min_length=1, max_length=20)]] | None = None,
) -> dict[str, Any]:
    """List available Gramps translations."""

    payload = await client(ctx).get_json(
        "/api/translations/", params=_params(locale=locale, sort=sort)
    )
    return {"translations": payload}


async def gramps_translate(
    ctx: Context,
    language: Annotated[str, Field(min_length=2, max_length=20)],
    strings: Annotated[list[str], Field(min_length=1, max_length=100)],
) -> dict[str, Any]:
    """Translate strings into a Gramps locale."""

    payload = await client(ctx).post_json(
        f"/api/translations/{quote(language, safe='')}",
        json={"strings": strings},
    )
    return {"language": language, "translations": payload}


async def gramps_get_holidays(ctx: Context) -> dict[str, Any]:
    """List countries with holiday calendars."""

    return {"countries": await client(ctx).get_json("/api/holidays/")}


async def gramps_get_holiday(
    ctx: Context,
    country: Annotated[str, Field(min_length=1, max_length=100)],
    year: Annotated[int, Field(ge=1, le=9999)],
    month: Annotated[int, Field(ge=1, le=12)],
    day: Annotated[int, Field(ge=1, le=31)],
) -> dict[str, Any]:
    """Get holiday names for a country and date."""

    payload = await client(ctx).get_json(
        f"/api/holidays/{quote(country, safe='')}/{year}/{month}/{day}"
    )
    return {"country": country, "date": f"{year:04d}-{month:02d}-{day:02d}", "holidays": payload}


async def gramps_get_date_formats(
    ctx: Context,
    locale: Annotated[str | None, Field(min_length=1, max_length=5)] = None,
) -> dict[str, Any]:
    """List date display formats for a locale."""

    payload = await client(ctx).get_json(
        "/api/date-formats/", params=_params(locale=locale)
    )
    return {"date_formats": payload}


async def gramps_get_metadata(
    ctx: Context, include_surnames: bool = False
) -> dict[str, Any]:
    """Get full database, search, researcher, and server metadata."""

    return await client(ctx).get_json(
        "/api/metadata/", params=_params(surnames=include_surnames)
    )


async def gramps_get_researcher(ctx: Context) -> dict[str, Any]:
    """Get the tree's researcher information."""

    return {"researcher": await client(ctx).get_json("/api/metadata/researcher/")}


async def gramps_get_server_metadata(ctx: Context) -> dict[str, Any]:
    """Get tree-independent Gramps Web server metadata."""

    return await client(ctx).get_json("/api/metadata/server/")


async def gramps_list_tasks(
    ctx: Context,
    include_state: bool = False,
    limit: Annotated[int, Field(ge=1, le=500)] = 100,
) -> dict[str, Any]:
    """List background tasks for the current tree."""

    payload = await client(ctx).get_json(
        "/api/tasks/",
        params=_params(include_state=include_state, limit=limit),
        use_cache=False,
    )
    await _clear_cache_for_terminal_tasks(ctx, payload)
    return {"tasks": payload}


async def gramps_get_task(
    ctx: Context,
    task_id: Annotated[
        str,
        Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9-]+$"),
    ],
) -> dict[str, Any]:
    """Get the status and result of a background task."""

    payload = await client(ctx).get_json(
        f"/api/tasks/{task_id}", use_cache=False
    )
    await _clear_cache_for_terminal_tasks(ctx, payload)
    return {"task": payload}


async def gramps_list_trees(ctx: Context) -> dict[str, Any]:
    """List trees visible to the authenticated user."""

    return {"trees": await client(ctx).get_json("/api/trees/")}


async def gramps_get_tree(
    ctx: Context,
    tree_id: Annotated[
        str,
        Field(
            min_length=1,
            max_length=64,
            pattern=r"^[A-Za-z0-9_-]+$",
            description="Tree ID, or '-' for the current tree.",
        ),
    ] = "-",
) -> dict[str, Any]:
    """Get details for one tree."""

    return {"tree": await client(ctx).get_json(f"/api/trees/{tree_id}")}


async def gramps_get_tree_config(
    ctx: Context,
    tree_id: Annotated[
        str,
        Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$"),
    ] = "-",
) -> dict[str, Any]:
    """Get the per-tree configuration blob."""

    payload = await client(ctx).get_json(f"/api/trees/{tree_id}/config")
    return {"tree_id": tree_id, "config": payload}


async def gramps_get_transaction(
    ctx: Context,
    transaction_id: Annotated[int, Field(ge=1)],
    old: bool = False,
    new: bool = False,
) -> dict[str, Any]:
    """Get one transaction with its changes."""

    payload = await client(ctx).get_json(
        f"/api/transactions/history/{transaction_id}",
        params=_params(old=old, new=new),
    )
    return {"transaction": payload}


async def gramps_get_transaction_users(ctx: Context) -> dict[str, Any]:
    """List users that appear in the transaction history."""

    return {"users": await client(ctx).get_json("/api/transactions/history/users/")}


async def gramps_check_undo_transaction(
    ctx: Context,
    transaction_id: Annotated[int, Field(ge=1)],
) -> dict[str, Any]:
    """Check whether a transaction can be undone without conflicts."""

    payload = await client(ctx).get_json(
        f"/api/transactions/history/{transaction_id}/undo"
    )
    return {"transaction_id": transaction_id, "result": payload}


async def gramps_get_report(
    ctx: Context,
    report_id: Annotated[
        str, Field(min_length=1, max_length=80, pattern=r"^[a-z0-9_]+$")
    ],
    include_help: bool = True,
) -> dict[str, Any]:
    """Get one report's metadata and option schema."""

    payload = await client(ctx).get_json(
        f"/api/reports/{quote(report_id, safe='')}",
        params=_params(include_help=include_help),
    )
    return {"report": payload}


async def gramps_list_exporters(ctx: Context) -> dict[str, Any]:
    """List available export formats."""

    return {"exporters": await client(ctx).get_json("/api/exporters/")}


async def gramps_get_exporter(
    ctx: Context,
    extension: Annotated[
        str, Field(min_length=1, max_length=20, pattern=r"^[a-z0-9]+$")
    ],
) -> dict[str, Any]:
    """Get one export format's options."""

    return {
        "exporter": await client(ctx).get_json(
            f"/api/exporters/{quote(extension, safe='')}"
        )
    }


async def gramps_export_tree(
    ctx: Context,
    extension: Annotated[
        str, Field(min_length=1, max_length=20, pattern=r"^[a-z0-9]+$")
    ],
    options: dict[str, Any] | None = None,
    background: bool = False,
) -> dict[str, Any]:
    """Export the tree.

    Returns the file content directly, or starts a background export when
    `background=true`. Use `gramps_download_export` with the resulting
    filename for background exports.
    """

    params = _params(**(options or {}))
    path = f"/api/exporters/{quote(extension, safe='')}/file"
    if background:
        await ctx.report_progress(0, 1, "Starting export")
        payload = await client(ctx).post_json(path, params=params)
        await ctx.report_progress(1, 1, "Export task started")
        return {"extension": extension, "task": payload}
    await ctx.report_progress(0, 1, "Exporting tree")
    result = await _download(
        ctx,
        path,
        params=params,
        force_text=extension in {"ged", "csv", "json", "xml", "txt"},
        filename=f"gramps-export.{extension}",
    )
    await ctx.report_progress(1, 1, "Export complete")
    return {"extension": extension, **result}


async def gramps_download_export(
    ctx: Context,
    extension: Annotated[
        str, Field(min_length=1, max_length=20, pattern=r"^[a-z0-9]+$")
    ],
    filename: Annotated[
        str,
        Field(
            min_length=1,
            max_length=120,
            pattern=r"^[A-Za-z0-9._-]+$",
            description="Filename returned by a background export.",
        ),
    ],
) -> dict[str, Any]:
    """Download a previously generated export file."""

    result = await _download(
        ctx,
        f"/api/exporters/{quote(extension, safe='')}/file/processed/{quote(filename, safe='')}",
        filename=filename,
    )
    return {"extension": extension, "filename": filename, **result}


async def gramps_list_importers(ctx: Context) -> dict[str, Any]:
    """List available import formats."""

    return {"importers": await client(ctx).get_json("/api/importers/")}


async def gramps_get_importer(
    ctx: Context,
    extension: Annotated[
        str, Field(min_length=1, max_length=20, pattern=r"^[a-z0-9]+$")
    ],
) -> dict[str, Any]:
    """Get one import format's options."""

    return {
        "importer": await client(ctx).get_json(
            f"/api/importers/{quote(extension, safe='')}"
        )
    }


async def gramps_list_backups(ctx: Context) -> dict[str, Any]:
    """List stored backups for the current tree."""

    return {"backups": await client(ctx).get_json("/api/backups/")}


async def gramps_download_backup(
    ctx: Context,
    backup_id: Annotated[
        str,
        Field(min_length=1, max_length=120, pattern=r"^[A-Za-z0-9._-]+$"),
    ],
) -> dict[str, Any]:
    """Download a stored backup archive."""

    result = await _download(
        ctx,
        f"/api/backups/{quote(backup_id, safe='')}",
        filename=f"backup-{backup_id}.tar",
    )
    return {"backup_id": backup_id, **result}


async def gramps_get_media_file(
    ctx: Context, handle: Handle, download: bool = False
) -> dict[str, Any]:
    """Download a media file, returned as text or base64."""

    result = await _download(
        ctx,
        f"/api/media/{quote(handle, safe='')}/file",
        params=_params(download=download),
        filename=f"media-{handle}",
    )
    return {"handle": handle, **result}


async def gramps_get_media_faces(ctx: Context, handle: Handle) -> dict[str, Any]:
    """Get detected face regions for a media file."""

    payload = await client(ctx).get_json(
        f"/api/media/{quote(handle, safe='')}/face_detection"
    )
    return {"handle": handle, "faces": payload}


async def gramps_get_media_thumbnail(
    ctx: Context,
    handle: Handle,
    size: Annotated[int, Field(ge=1, le=2000)] = 200,
    square: bool = False,
) -> dict[str, Any]:
    """Get a media file's thumbnail as base64."""

    result = await _download(
        ctx,
        f"/api/media/{quote(handle, safe='')}/thumbnail/{size}",
        params=_params(square=square),
        filename=f"media-{handle}-thumbnail-{size}",
    )
    return {"handle": handle, "size": size, **result}


async def gramps_get_media_cropped(
    ctx: Context,
    handle: Handle,
    x1: Annotated[int, Field(ge=0, le=99)],
    y1: Annotated[int, Field(ge=0, le=99)],
    x2: Annotated[int, Field(ge=1, le=100)],
    y2: Annotated[int, Field(ge=1, le=100)],
    size: Annotated[int | None, Field(ge=1, le=2000)] = None,
    square: bool = False,
) -> dict[str, Any]:
    """Get a cropped media image, optionally resized, as base64."""

    if not (x1 < x2 and y1 < y2):
        raise ToolError("Crop requires x1 < x2 and y1 < y2")
    suffix = f"/thumbnail/{size}" if size else ""
    result = await _download(
        ctx,
        f"/api/media/{quote(handle, safe='')}/cropped/{x1}/{y1}/{x2}/{y2}{suffix}",
        params=_params(square=square),
        filename=f"media-{handle}-crop",
    )
    return {"handle": handle, "crop": [x1, y1, x2, y2], **result}


async def gramps_get_media_tile(
    ctx: Context,
    handle: Handle,
    z: Annotated[int, Field(ge=0, le=28)],
    x: Annotated[int, Field(ge=0)],
    y: Annotated[int, Field(ge=0)],
    max_zoom: Annotated[int | None, Field(ge=0, le=28)] = None,
) -> dict[str, Any]:
    """Get a map tile for a georeferenced media image."""

    if x >= 2**z or y >= 2**z:
        raise ToolError("Tile coordinates out of range for zoom level")
    result = await _download(
        ctx,
        f"/api/media/{quote(handle, safe='')}/tile/{z}/{x}/{y}",
        params=_params(max_zoom=max_zoom),
        filename=f"media-{handle}-tile-{z}-{x}-{y}",
    )
    return {"handle": handle, "tile": [z, x, y], **result}


async def gramps_download_media_archive(
    ctx: Context,
    filename: Annotated[
        str,
        Field(
            min_length=1,
            max_length=100,
            pattern=r"^[a-f0-9-]+\.zip$",
            description="Filename returned by gramps_create_media_archive.",
        ),
    ],
) -> dict[str, Any]:
    """Download a generated media archive."""

    result = await _download(
        ctx,
        f"/api/media/archive/{quote(filename, safe='')}",
        filename=filename,
    )
    return {"filename": filename, **result}


async def gramps_parse_dna_match(
    ctx: Context,
    raw_data: Annotated[str, Field(min_length=1, max_length=100000)],
) -> dict[str, Any]:
    """Parse a raw DNA match string into segments."""

    payload = await client(ctx).post_json(
        "/api/parsers/dna-match", json={"string": raw_data}
    )
    return {"segments": payload}


async def gramps_verify_tree(
    ctx: Context,
    tree_id: Annotated[
        str,
        Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$"),
    ] = "-",
    options: Annotated[
        dict[str, Any] | None,
        Field(
            description=(
                "Verification thresholds and flags: oldage, hwdif, cspace, "
                "cbspan, yngmar, oldmar, oldmom, yngmom, yngdad, olddad, "
                "wedder, mxchildmom, mxchilddad, lngwdw, oldunm, estimate_age, "
                "invdate, locale."
            )
        ),
    ] = None,
) -> dict[str, Any]:
    """Run Gramps' data verification checks on a tree."""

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
    payload = await client(ctx).post_json(
        f"/api/trees/{quote(tree_id, safe='')}/verify",
        params=_params(**(options or {})),
    )
    return {"tree_id": tree_id, "result": payload}


EXTRA_READ_TOOLS = [
    gramps_get_person_ydna,
    gramps_get_people_timeline,
    gramps_get_families_timeline,
    gramps_get_place_coordinates,
    gramps_get_facts,
    gramps_get_name_formats,
    gramps_get_name_groups,
    gramps_get_bookmarks,
    gramps_get_custom_filters,
    gramps_get_translations,
    gramps_translate,
    gramps_get_holidays,
    gramps_get_holiday,
    gramps_get_date_formats,
    gramps_get_metadata,
    gramps_get_researcher,
    gramps_get_server_metadata,
    gramps_list_tasks,
    gramps_get_task,
    gramps_list_trees,
    gramps_get_tree,
    gramps_get_tree_config,
    gramps_get_transaction,
    gramps_get_transaction_users,
    gramps_check_undo_transaction,
    gramps_get_report,
    gramps_list_exporters,
    gramps_get_exporter,
    gramps_export_tree,
    gramps_download_export,
    gramps_list_importers,
    gramps_get_importer,
    gramps_list_backups,
    gramps_download_backup,
    gramps_get_media_file,
    gramps_get_media_faces,
    gramps_get_media_thumbnail,
    gramps_get_media_cropped,
    gramps_get_media_tile,
    gramps_download_media_archive,
    gramps_parse_dna_match,
    gramps_verify_tree,
]

EXTRA_READ_TITLES = {
    "gramps_get_person_ydna": "Get Y-DNA information",
    "gramps_get_people_timeline": "Get a multi-person timeline",
    "gramps_get_families_timeline": "Get a multi-family timeline",
    "gramps_get_place_coordinates": "List place coordinates",
    "gramps_get_facts": "Get record facts",
    "gramps_get_name_formats": "List name formats",
    "gramps_get_name_groups": "List surname groups",
    "gramps_get_bookmarks": "List bookmarks",
    "gramps_get_custom_filters": "List custom filters",
    "gramps_get_translations": "List translations",
    "gramps_translate": "Translate strings",
    "gramps_get_holidays": "List holiday calendars",
    "gramps_get_holiday": "Get holidays for a date",
    "gramps_get_date_formats": "List date formats",
    "gramps_get_metadata": "Get full metadata",
    "gramps_get_researcher": "Get researcher information",
    "gramps_get_server_metadata": "Get server metadata",
    "gramps_list_tasks": "List background tasks",
    "gramps_get_task": "Get task status",
    "gramps_list_trees": "List trees",
    "gramps_get_tree": "Get tree details",
    "gramps_get_tree_config": "Get tree configuration",
    "gramps_get_transaction": "Get a transaction",
    "gramps_get_transaction_users": "List transaction users",
    "gramps_check_undo_transaction": "Check if a transaction can be undone",
    "gramps_get_report": "Get report details",
    "gramps_list_exporters": "List export formats",
    "gramps_get_exporter": "Get export format details",
    "gramps_export_tree": "Export the tree",
    "gramps_download_export": "Download an export",
    "gramps_list_importers": "List import formats",
    "gramps_get_importer": "Get import format details",
    "gramps_list_backups": "List backups",
    "gramps_download_backup": "Download a backup",
    "gramps_get_media_file": "Download a media file",
    "gramps_get_media_faces": "Detect faces in media",
    "gramps_get_media_thumbnail": "Get a media thumbnail",
    "gramps_get_media_cropped": "Get a cropped media image",
    "gramps_get_media_tile": "Get a media map tile",
    "gramps_download_media_archive": "Download a media archive",
    "gramps_parse_dna_match": "Parse a DNA match",
    "gramps_verify_tree": "Verify tree data",
}


def register_extra_read_tools(mcp: Any) -> None:
    from .privacy_mode import privacy_guard

    for func in EXTRA_READ_TOOLS:
        mcp.tool(
            name=func.__name__,
            title=EXTRA_READ_TITLES[func.__name__],
            description=func.__doc__,
            annotations=READ_ONLY,
        )(tool_errors(privacy_guard(func)))


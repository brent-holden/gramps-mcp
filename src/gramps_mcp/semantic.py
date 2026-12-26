from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
import sqlite3
import sys
import tempfile
import time
from array import array
from collections.abc import AsyncIterator, Sequence
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any, Literal

import httpx
from httpx import HTTPError as HTTPXError
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from .client import iter_list_pages
from .config import Settings, account_identity
from .semantic_store import (
    InvalidIndexError,
    SemanticIndexError,
    SemanticStore,
    normalize_vector,
)
from .identity import user_scope_segment
from .shared import client, identity_mode, settings, tenant, tenant_paths

# Set by the server-wide privacy guard for the duration of a semantic tool
# call.  A ContextVar keeps concurrent requests isolated without mutating the
# frozen Settings object.
_PRIVACY_MODE_OVERRIDE: ContextVar[str | None] = ContextVar(
    "gramps_semantic_privacy_mode", default=None
)

SEMANTIC_TOOL_NAMES = {
    "gramps_semantic_index",
    "gramps_semantic_search",
    "gramps_semantic_index_status",
}

SEMANTIC_TITLES = {
    "gramps_semantic_index": "Build or refresh the semantic index",
    "gramps_semantic_search": "Search the local semantic index",
    "gramps_semantic_index_status": "Get semantic index status",
}

INDEX_TYPES = ("note", "source", "citation", "person", "event", "place")
INDEX_PATHS = {
    "note": "notes",
    "source": "sources",
    "citation": "citations",
    "person": "people",
    "event": "events",
    "place": "places",
}
PROFILE_INDEX_TYPES = {"source", "citation", "person", "event", "place"}

ObjectType = Literal["note", "source", "citation", "person", "event", "place"]
SearchMode = Literal["lexical", "semantic", "hybrid"]

_WORD_RE = re.compile(r"[^\W_]+", re.UNICODE)
_STOP_WORDS = {
    "a",
    "an",
    "and",
    "are",
    "as",
    "at",
    "be",
    "by",
    "for",
    "from",
    "in",
    "is",
    "it",
    "of",
    "on",
    "or",
    "that",
    "the",
    "to",
    "was",
    "were",
    "with",
}


class EmbeddingError(ToolError):
    """An error from the configured embedding endpoint, not Gramps Web."""


class IndexRebindRequired(ToolError):
    """A legacy index must be explicitly rebuilt before it can be used."""


def _string(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return ""


def _type_string(value: Any) -> str:
    if isinstance(value, dict):
        return _string(value.get("string") or value.get("value"))
    return _string(value)


def _name_from_person(obj: dict[str, Any]) -> str:
    profile = obj.get("profile")
    if isinstance(profile, dict) and _string(profile.get("name")):
        return _string(profile["name"])
    primary = obj.get("primary_name")
    if isinstance(primary, dict):
        first = _string(primary.get("first_name"))
        surnames = primary.get("surname_list")
        surname = ""
        if isinstance(surnames, list) and surnames:
            first_surname = surnames[0]
            if isinstance(first_surname, dict):
                surname = _string(first_surname.get("surname"))
        full = f"{first} {surname}".strip()
        if full:
            return full
    return ""


def _date_text(value: Any) -> str:
    if isinstance(value, dict):
        return _string(value.get("text")) or _string(value.get("year"))
    return _string(value)


def _citation_info(obj: dict[str, Any], object_type: str) -> dict[str, Any]:
    handles: list[str] = []
    if object_type != "citation":
        raw = obj.get("citation_list")
        if isinstance(raw, list):
            handles = [item for item in raw if isinstance(item, str)]
    return {"count": len(handles), "items": handles[:50]}


def _place_name(value: Any) -> str:
    """Extract a display name from an expanded place/profile value."""

    if isinstance(value, dict):
        for key in ("place_name", "name", "title", "value"):
            if key not in value:
                continue
            nested = _place_name(value[key])
            if nested:
                return nested
        return ""
    return _string(value)


def _event_place_name(obj: dict[str, Any]) -> str:
    profile = obj.get("profile")
    if isinstance(profile, dict):
        for key in ("place_name", "place"):
            if key in profile:
                name = _place_name(profile[key])
                if name:
                    return name
    if "place_name" in obj:
        name = _place_name(obj.get("place_name"))
        if name:
            return name
    # A bare ``place`` string is normally an opaque handle. Only expanded
    # dictionaries are safe to index as human-readable place names.
    raw_place = obj.get("place")
    if isinstance(raw_place, dict):
        return _place_name(raw_place)
    return ""


def _document_parts(
    object_type: str, obj: dict[str, Any]
) -> tuple[str, str, dict[str, Any], dict[str, Any]]:
    """Return (title, body, citations, extra) for a Gramps object."""

    gramps_id = _string(obj.get("gramps_id"))
    citations = _citation_info(obj, object_type)
    extra: dict[str, Any] = {}
    title = ""
    lines: list[str] = []

    if object_type == "note":
        text = obj.get("text")
        if isinstance(text, dict):
            body = _string(text.get("string"))
        else:
            body = _string(text)
        note_type = _type_string(obj.get("type"))
        first_line = next(
            (line.strip() for line in body.splitlines() if line.strip()), ""
        )
        title = (
            first_line[:100] or note_type or f"Note {gramps_id or obj.get('handle')}"
        )
        if note_type:
            lines.append(f"Type: {note_type}")
        lines.append(body)
    elif object_type == "source":
        title = _string(obj.get("title")) or f"Source {gramps_id or obj.get('handle')}"
        for label, key in (
            ("Title", "title"),
            ("Author", "author"),
            ("Abbreviation", "abbrev"),
            ("Publication", "pubinfo"),
        ):
            value = _string(obj.get(key))
            if value:
                lines.append(f"{label}: {value}")
        extra["source_handle"] = obj.get("handle")
    elif object_type == "citation":
        page = _string(obj.get("page"))
        title = f"Citation {gramps_id or obj.get('handle')}"
        if page:
            title = f"{title}: {page[:80]}"
        source_handle = _string(obj.get("source_handle"))
        if source_handle:
            extra["source_handle"] = source_handle
        confidence = obj.get("confidence")
        if confidence is not None:
            extra["confidence"] = confidence
        if page:
            lines.append(f"Page: {page}")
        if confidence is not None:
            lines.append(f"Confidence: {confidence}")
        if source_handle:
            lines.append(f"Source handle: {source_handle}")
    elif object_type == "person":
        name = _name_from_person(obj)
        title = name or f"Person {gramps_id or obj.get('handle')}"
        if name:
            lines.append(f"Name: {name}")
        gender = obj.get("gender")
        if gender is not None:
            lines.append(f"Gender: {gender}")
        profile = obj.get("profile")
        if isinstance(profile, dict):
            for label, key in (("Birth", "birth"), ("Death", "death")):
                profile_value: Any = profile.get(key)
                if isinstance(profile_value, dict):
                    date = _date_text(profile_value.get("date"))
                    place = _string(profile_value.get("place"))
                    details = ", ".join(part for part in (date, place) if part)
                    if details:
                        lines.append(f"{label}: {details}")
                elif _string(profile_value):
                    lines.append(f"{label}: {_string(profile_value)}")
        primary = obj.get("primary_name")
        if isinstance(primary, dict):
            for key in ("nick", "call", "familiarnick"):
                value = _string(primary.get(key))
                if value:
                    lines.append(f"{key.title()}: {value}")
    elif object_type == "event":
        event_type = _type_string(obj.get("type"))
        date = _date_text(obj.get("date"))
        description = _string(obj.get("description"))
        title = event_type or f"Event {gramps_id or obj.get('handle')}"
        if date:
            title = f"{title} ({date})"
        for label, label_value in (
            ("Type", event_type),
            ("Date", date),
            ("Description", description),
        ):
            if label_value:
                lines.append(f"{label}: {label_value}")
        place_name = _event_place_name(obj)
        if place_name:
            lines.append(f"Place: {place_name}")
    elif object_type == "place":
        raw_name = obj.get("name")
        place_name = ""
        if isinstance(raw_name, dict):
            place_name = _string(raw_name.get("value"))
        else:
            place_name = _string(raw_name)
        place_type = _type_string(obj.get("place_type") or obj.get("type"))
        title = place_name or f"Place {gramps_id or obj.get('handle')}"
        if place_name:
            lines.append(f"Name: {place_name}")
        if place_type:
            lines.append(f"Type: {place_type}")
        for label, key in (("Latitude", "lat"), ("Longitude", "long")):
            value = _string(obj.get(key))
            if value:
                lines.append(f"{label}: {value}")

    body = "\n".join(line for line in lines if line).strip()
    return title, body, citations, extra


def _content_hash(title: str, body: str) -> str:
    return hashlib.sha256(f"{title}\n{body}".encode("utf-8")).hexdigest()


def _truncate(value: str, limit: int) -> str:
    return value if len(value) <= limit else value[:limit]


def _embedding_input(title: str, body: str, limit: int) -> str:
    return _truncate(f"{title}\n{body}", limit)


def _pack_embedding(vector: Sequence[float]) -> bytes:
    """Pack floats as little-endian float32 without per-value struct calls."""

    packed = array("f", (float(value) for value in vector))
    if sys.byteorder != "little":  # pragma: no cover - big-endian hosts
        packed.byteswap()
    return packed.tobytes()


def _embedding_input_hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _iso_timestamp(value: float) -> str:
    return datetime.fromtimestamp(value, tz=timezone.utc).isoformat()


def _iso_or_none(value: Any) -> str | None:
    if not value:
        return None
    try:
        return _iso_timestamp(float(value))
    except (TypeError, ValueError, OverflowError):
        return None


def _tokenize(query: str) -> list[str]:
    terms: list[str] = []
    seen: set[str] = set()
    for match in _WORD_RE.finditer(query.lower()):
        term = match.group(0)
        if len(term) < 2 or term in _STOP_WORDS or term in seen:
            continue
        seen.add(term)
        terms.append(term)
        if len(terms) >= 12:
            break
    return terms


def _embedding_fingerprint(settings: Settings) -> str:
    # The character budget changes the actual embedding input, so it must
    # invalidate old vectors just like a model or endpoint change.
    chars = getattr(settings, "semantic_embedding_chars", 6000)
    raw = f"{settings.embedding_api_url}\n{settings.embedding_model}\nchars={chars}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _embedding_url(settings: Settings) -> str:
    assert settings.embedding_api_url is not None
    base = settings.embedding_api_url.rstrip("/")
    return base if base.endswith("/embeddings") else f"{base}/embeddings"


async def _post_embeddings(
    settings: Settings,
    texts: Sequence[str],
    http: httpx.AsyncClient | None = None,
) -> list[list[float]]:
    if not settings.embeddings_configured:
        raise EmbeddingError("Embeddings are not configured.")
    if http is None:
        async with httpx.AsyncClient(timeout=settings.embedding_timeout) as owned:
            return await _post_embeddings(settings, texts, owned)

    headers = {"Content-Type": "application/json"}
    if settings.embedding_api_key:
        headers["Authorization"] = f"Bearer {settings.embedding_api_key}"
    payload = {"model": settings.embedding_model, "input": list(texts)}
    response: httpx.Response | None = None
    for attempt in range(3):
        try:
            response = await http.post(
                _embedding_url(settings), json=payload, headers=headers
            )
        except HTTPXError as exc:
            if attempt < 2:
                await asyncio.sleep(min(2**attempt, 4))
                continue
            raise EmbeddingError(f"Embedding endpoint request failed: {exc}") from exc
        if response.status_code < 500 and response.status_code != 429:
            break
        if attempt < 2:
            await asyncio.sleep(min(2**attempt, 4))
    assert response is not None
    if response.status_code != 200:
        raise EmbeddingError(
            f"Embedding endpoint returned HTTP {response.status_code}: "
            f"{response.text[:200]}"
        )
    try:
        body = response.json()
    except ValueError as exc:
        raise EmbeddingError("Embedding endpoint returned invalid JSON.") from exc
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, list) or len(data) != len(texts):
        raise EmbeddingError(
            "Embedding endpoint returned an unexpected number of vectors."
        )

    indexed: dict[int, Any] = {}
    for position, item in enumerate(data):
        if not isinstance(item, dict):
            raise EmbeddingError("Embedding endpoint returned a malformed item.")
        index = item.get("index", position)
        if not isinstance(index, int) or isinstance(index, bool):
            raise EmbeddingError("Embedding endpoint returned an invalid index.")
        indexed[index] = item.get("embedding")
    vectors: list[list[float]] = []
    dimension: int | None = None
    for position in range(len(texts)):
        raw = indexed.get(position)
        if not isinstance(raw, list) or not raw or len(raw) > 65_536:
            raise EmbeddingError("Embedding endpoint returned a malformed vector.")
        vector: list[float] = []
        for value in raw:
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                raise EmbeddingError("Embedding vector contains a non-numeric value.")
            try:
                finite = math.isfinite(value)
            except (OverflowError, TypeError):
                finite = False
            if not finite:
                raise EmbeddingError("Embedding vector contains a non-finite value.")
            vector.append(float(value))
        if dimension is None:
            dimension = len(vector)
        elif len(vector) != dimension:
            raise EmbeddingError("Embedding vectors have inconsistent dimensions.")
        normalized = normalize_vector(vector)
        if normalized is None:
            raise EmbeddingError("Embedding endpoint returned a zero-length vector.")
        vectors.append(normalized)
    return vectors


async def _report_progress(
    ctx: Context, current: float, total: float, message: str
) -> None:
    try:
        await ctx.report_progress(current, total, message)
    except Exception:
        pass


def _tenant_scope(ctx: Context | None) -> tuple[Any, Any] | None:
    """Return ``(TenantContext, TenantPaths)`` outside local mode."""

    if ctx is None:
        return None
    if identity_mode(ctx) == "local":
        return None
    return tenant(ctx), tenant_paths(ctx)


def _account_id(config: Settings, ctx: Context | None = None) -> str:
    scope = _tenant_scope(ctx)
    if scope is not None:
        return user_scope_segment(scope[0].user_id)
    return account_identity(config.username, config.access_token, config.refresh_token)


def _effective_include_private(ctx: Context, config: Settings, tool_name: str) -> bool:
    """Return semantic private-row inclusion after server privacy clamping."""

    override = _PRIVACY_MODE_OVERRIDE.get()
    if override is not None:
        return (
            False
            if override in {"redact", "strict"}
            else bool(config.semantic_include_private)
        )
    try:
        lifespan = ctx.request_context.lifespan_context
    except Exception:
        lifespan = {}
    server = lifespan.get("privacy")
    if server is not None:
        try:
            mode = server.mode_for(tool_name)
        except Exception:
            mode = getattr(server, "mode", "off")
    else:
        settings_obj = lifespan.get("settings")
        mode = (
            getattr(settings_obj, "privacy_mode", "off")
            if settings_obj is not None
            else "off"
        )
    if mode in {"redact", "strict"}:
        return False
    return bool(config.semantic_include_private)


def _local_index_error(path: Path, exc: OSError, action: str = "access") -> ToolError:
    return ToolError(f"Could not {action} the local semantic index at {path}: {exc}")


def _path_is_file(path: Path) -> bool:
    # Path.is_file()/exists() swallow OSError and return False on some Python
    # versions, which would hide permission/I/O failures as a missing index.
    try:
        path.stat()
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise _local_index_error(path, exc) from exc
    try:
        if not path.exists():
            return False
    except OSError as exc:
        raise _local_index_error(path, exc) from exc
    try:
        return path.is_file()
    except OSError as exc:
        raise _local_index_error(path, exc) from exc


def _path_exists(path: Path) -> bool:
    try:
        path.stat()
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise _local_index_error(path, exc) from exc
    try:
        return path.exists()
    except OSError as exc:
        raise _local_index_error(path, exc) from exc


def _path_stat(path: Path) -> os.stat_result:
    try:
        return path.stat()
    except OSError as exc:
        raise _local_index_error(path, exc) from exc


def _ensure_index_directory(path: Path) -> None:
    from .identity import confine_tenant_path

    path = confine_tenant_path(path)
    try:
        path.mkdir(parents=True, mode=0o700, exist_ok=True)
    except OSError as exc:
        raise _local_index_error(path, exc, "create the directory for") from exc


def _temporary_spool(ctx: Context) -> Any:
    """Create a temp file in the caller's private temp directory."""

    from .tenancy import temp_directory

    directory = temp_directory(ctx)
    if directory is not None:
        from .identity import confine_tenant_path

        directory = confine_tenant_path(directory)
        try:
            directory.mkdir(parents=True, mode=0o700, exist_ok=True)
        except OSError as exc:
            raise _local_index_error(directory, exc, "create the directory for") from exc
    return tempfile.TemporaryFile(dir=directory)


def _path_for_tree(
    config: Settings, tree_id: str, ctx: Context | None = None
) -> Path:
    scope = _tenant_scope(ctx)
    if scope is not None:
        # Tenant identity comes from TenantContext; a configured local
        # semantic tree/path must not redirect another user's index.
        from .identity import confine_tenant_path

        return confine_tenant_path(scope[1].semantic_index_path)
    if config.semantic_index_path_explicit:
        return config.semantic_index_path
    if config.semantic_tree_id and tree_id == config.semantic_tree_id:
        # load_settings() already included an explicitly configured tree.
        return config.semantic_index_path
    base = config.semantic_index_path
    digest = hashlib.sha256(
        f"{config.api_url}\n{_account_id(config)}\n{tree_id}".encode("utf-8")
    ).hexdigest()[:16]
    return base.with_name(f"{base.stem}-{digest}{base.suffix}")


def _pointer_path(config: Settings, ctx: Context | None = None) -> Path:
    scope = _tenant_scope(ctx)
    if scope is not None:
        from .identity import confine_tenant_path

        return confine_tenant_path(
            scope[1].data_dir / ".semantic-tree.json"
        )
    digest = hashlib.sha256(
        f"{config.api_url}\n{_account_id(config)}".encode("utf-8")
    ).hexdigest()[:16]
    return config.data_dir / f".semantic-tree-{digest}.json"


def _pointer_verified(payload: dict[str, Any]) -> bool:
    value = payload.get("tree_identity_verified")
    if value is None:
        return _string(payload.get("tree_id")) not in {"", "default"}
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _stored_identity_verified(
    tree_id: str | None, source: str | None, verified_raw: str | None
) -> bool:
    if verified_raw is not None:
        return verified_raw == "1"
    if source in {"api", "config"}:
        return True
    if source == "fallback":
        return False
    if source in {"existing", "pointer"}:
        return bool(tree_id and tree_id != "default")
    # Metadata written before tree verification was recorded.
    return bool(tree_id and tree_id != "default")


def _read_pointer(
    config: Settings, ctx: Context | None = None
) -> dict[str, Any] | None:
    scope = _tenant_scope(ctx)
    expected_api = scope[0].tenant_id.api_instance if scope else config.api_url
    path = _pointer_path(config, ctx)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("source_api_url") != expected_api:
        return None
    if (payload.get("account_id") or "") != _account_id(config, ctx):
        return None
    if not _string(payload.get("tree_id")):
        return None
    payload["tree_identity_verified"] = _pointer_verified(payload)
    return payload


def _write_pointer(
    config: Settings,
    tree_id: str,
    index_path: Path,
    *,
    verified: bool = True,
    ctx: Context | None = None,
) -> bool:
    scope = _tenant_scope(ctx)
    path = _pointer_path(config, ctx)
    payload = {
        "source_api_url": (
            scope[0].tenant_id.api_instance if scope else config.api_url
        ),
        "account_id": _account_id(config, ctx),
        "tree_id": tree_id,
        "tree_identity_verified": bool(verified),
        "index_path": str(index_path),
    }
    temporary = path.with_name(f"{path.name}.tmp-{os.getpid()}-{time.time_ns()}")
    try:
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        temporary.write_text(json.dumps(payload), encoding="utf-8")
        try:
            os.chmod(temporary, 0o600)
        except OSError:
            pass
        os.replace(temporary, path)
        return True
    except OSError:
        try:
            temporary.unlink()
        except OSError:
            pass
        return False


def _extract_tree_id(payload: Any) -> str | None:
    if isinstance(payload, list):
        for item in payload:
            if isinstance(item, dict) and (
                item.get("is_current") or item.get("current") or item.get("selected")
            ):
                found = _extract_tree_id(item)
                if found:
                    return found
        if len(payload) == 1:
            return _extract_tree_id(payload[0])
        return None
    if not isinstance(payload, dict):
        return None
    for key in ("uuid", "tree_uuid", "tree_id", "id"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip() and value.strip() != "-":
            return value.strip()
        if isinstance(value, int) and not isinstance(value, bool):
            return str(value)
    for key in ("tree", "current_tree", "data"):
        if key in payload:
            found = _extract_tree_id(payload[key])
            if found:
                return found
    for key in ("items", "trees"):
        if key in payload:
            found = _extract_tree_id(payload[key])
            if found:
                return found
    # Some compatible servers expose only a name. It is less stable than a
    # UUID but still prevents two differently named trees from colliding.
    name = _string(payload.get("name"))
    return name or None


def _peek_tree_identity(path: Path) -> tuple[str | None, bool]:
    if not _path_is_file(path) or _path_stat(path).st_size == 0:
        return None, False
    try:
        store = SemanticStore(path)
        with store.connect() as connection:
            tree_id = SemanticStore.get_meta(connection, "tree_id")
            source = SemanticStore.get_meta(connection, "tree_identity_source")
            verified_raw = SemanticStore.get_meta(connection, "tree_identity_verified")
    except (sqlite3.Error, SemanticIndexError):
        return None, False
    except OSError as exc:
        raise _local_index_error(path, exc) from exc
    if not tree_id:
        return None, False
    return tree_id, _stored_identity_verified(tree_id, source, verified_raw)


async def _resolve_tree_for_index(
    gramps: Any, config: Settings, ctx: Context | None = None
) -> tuple[str, str, Path, bool]:
    scope = _tenant_scope(ctx)
    if scope is not None:
        from .identity import confine_tenant_path

        tenant_ctx, paths = scope
        return (
            tenant_ctx.tenant_id.tree_id,
            "tenant",
            confine_tenant_path(paths.semantic_index_path),
            True,
        )
    configured_tree = config.semantic_tree_id
    api_tree_id: str | None = None
    try:
        payload = await gramps.get_json("/api/trees/-")
        api_tree_id = _extract_tree_id(payload)
    except Exception:
        # Older/limited servers may not expose the current-tree endpoint.
        pass
    if not api_tree_id:
        try:
            payload = await gramps.get_json("/api/trees/")
            api_tree_id = _extract_tree_id(payload)
        except Exception:
            pass

    if api_tree_id:
        if configured_tree and api_tree_id != configured_tree:
            raise ToolError(
                f"Configured GRAMPS_MCP_TREE_ID={configured_tree!r} does not "
                f"match the current Gramps tree {api_tree_id!r}. Refusing to "
                "index one tree's records into another tree's index."
            )
        return (
            api_tree_id,
            "api",
            _path_for_tree(config, api_tree_id),
            True,
        )

    # The API could not identify the tree. Only now is an explicitly
    # configured tree ID used as an assertion.
    if configured_tree:
        return (
            configured_tree,
            "config",
            _path_for_tree(config, configured_tree),
            True,
        )

    if config.semantic_index_path_explicit:
        existing_tree, existing_verified = _peek_tree_identity(
            config.semantic_index_path
        )
        if existing_tree:
            return (
                existing_tree,
                "existing",
                _path_for_tree(config, existing_tree),
                existing_verified,
            )

    pointer = _read_pointer(config)
    if pointer:
        tree_id = _string(pointer.get("tree_id"))
        if tree_id:
            return (
                tree_id,
                "pointer",
                _path_for_tree(config, tree_id),
                bool(pointer.get("tree_identity_verified")),
            )

    return "default", "fallback", _path_for_tree(config, "default"), False


def _resolve_tree_for_read(
    config: Settings,
    ctx: Context | None = None,
) -> tuple[Path, str | None, str | None, bool]:
    scope = _tenant_scope(ctx)
    if scope is not None:
        from .identity import confine_tenant_path

        tenant_ctx, paths = scope
        return (
            confine_tenant_path(paths.semantic_index_path),
            tenant_ctx.tenant_id.tree_id,
            "tenant",
            True,
        )
    if config.semantic_tree_id:
        return (
            _path_for_tree(config, config.semantic_tree_id),
            config.semantic_tree_id,
            "config",
            True,
        )
    pointer = _read_pointer(config)
    if pointer:
        tree_id = _string(pointer.get("tree_id")) or None
        if config.semantic_index_path_explicit:
            path = config.semantic_index_path
        else:
            raw_path = _string(pointer.get("index_path"))
            path = Path(raw_path) if raw_path else config.semantic_index_path
        return (
            path,
            tree_id,
            "pointer",
            bool(pointer.get("tree_identity_verified")),
        )
    return config.semantic_index_path, None, None, False


def _verify_identity(
    connection: sqlite3.Connection,
    config: Settings,
    expected_tree_id: str | None,
    index_path: Path,
    *,
    expected_verified: bool = True,
    ctx: Context | None = None,
) -> dict[str, Any]:
    scope = _tenant_scope(ctx)
    expected_api = scope[0].tenant_id.api_instance if scope else config.api_url
    source_api_url = SemanticStore.get_meta(connection, "source_api_url")
    tree_id = SemanticStore.get_meta(connection, "tree_id")
    account_id = SemanticStore.get_meta(connection, "account_id")
    identity_source = SemanticStore.get_meta(connection, "tree_identity_source")
    verified_raw = SemanticStore.get_meta(connection, "tree_identity_verified")
    stored_verified = _stored_identity_verified(tree_id, identity_source, verified_raw)

    if source_api_url and source_api_url != expected_api:
        raise ToolError(
            f"The semantic index at {index_path} belongs to a different "
            "Gramps Web server."
        )
    current_account = _account_id(config, ctx)
    if not (account_id or "").strip() and current_account:
        raise IndexRebindRequired(
            f"The semantic index at {index_path} has no verified account "
            "identity (legacy index). Run gramps_semantic_index with "
            "full=true to rebind it to the current account."
        )
    if expected_tree_id and not tree_id:
        raise ToolError(
            f"The semantic index at {index_path} has no tree identity. "
            "Run gramps_semantic_index with full=true to rebuild it."
        )
    if expected_tree_id and tree_id != expected_tree_id and not stored_verified:
        raise ToolError(
            f"The semantic index at {index_path} has an unverified tree "
            f"identity {tree_id!r}. Run gramps_semantic_index with "
            "full=true to rebind it to the current tree."
        )
    if expected_tree_id and tree_id != expected_tree_id:
        raise ToolError(
            f"The semantic index at {index_path} belongs to tree "
            f"{tree_id!r}, not the selected tree {expected_tree_id!r}. "
            "Set GRAMPS_MCP_TREE_ID or GRAMPS_MCP_SEMANTIC_INDEX_PATH to "
            "select the intended index."
        )
    if expected_tree_id and expected_verified and not stored_verified:
        raise ToolError(
            f"The semantic index at {index_path} has an unverified tree "
            "identity. Run gramps_semantic_index with full=true to rebind it."
        )
    if account_id and current_account and account_id != current_account:
        raise ToolError(
            f"The semantic index at {index_path} belongs to a different Gramps account."
        )
    return {
        "source_api_url": source_api_url,
        "tree_id": tree_id,
        "account_id": account_id,
        "tree_identity_source": identity_source,
        "tree_identity_verified": stored_verified,
        "account_identity_verified": bool((account_id or "").strip()),
    }


def _verify_rebuild_target(
    path: Path,
    config: Settings,
    tree_id: str,
    tree_verified: bool,
    ctx: Context | None = None,
) -> None:
    """Refuse to overwrite a verified index belonging to another tree."""

    if not _path_is_file(path) or _path_stat(path).st_size == 0:
        return
    scope = _tenant_scope(ctx)
    expected_api = scope[0].tenant_id.api_instance if scope else config.api_url
    try:
        store = SemanticStore(path)
        with store.connect() as connection:
            source = SemanticStore.get_meta(connection, "source_api_url")
            existing_tree = SemanticStore.get_meta(connection, "tree_id")
            account = SemanticStore.get_meta(connection, "account_id")
            existing_source = SemanticStore.get_meta(connection, "tree_identity_source")
            verified_raw = SemanticStore.get_meta(connection, "tree_identity_verified")
    except (sqlite3.Error, SemanticIndexError):
        return
    except OSError as exc:
        raise _local_index_error(path, exc) from exc

    existing_verified = _stored_identity_verified(
        existing_tree, existing_source, verified_raw
    )

    if source and source != expected_api:
        raise ToolError(
            "The existing semantic index belongs to a different Gramps Web "
            "server; choose another GRAMPS_MCP_SEMANTIC_INDEX_PATH."
        )
    current_account = _account_id(config, ctx)
    if (account or "").strip() and current_account and account != current_account:
        raise ToolError(
            "The existing semantic index belongs to a different Gramps "
            "account; choose another GRAMPS_MCP_SEMANTIC_INDEX_PATH."
        )
    # An empty stored account is a legacy/unverified identity. Reaching this
    # point means the caller explicitly requested a full rebuild, which is
    # allowed to adopt and rebind it.
    if existing_tree and existing_tree != tree_id:
        if not existing_verified:
            # The previous identity was only a fallback guess. A full rebuild
            # may rebind the file to the tree the API now reports.
            return
        raise ToolError(
            f"The existing semantic index belongs to tree {existing_tree!r}, "
            f"not {tree_id!r}; choose another GRAMPS_MCP_SEMANTIC_INDEX_PATH."
        )
    if existing_tree == tree_id and not existing_verified and tree_verified:
        return


def _validate_existing_index(path: Path) -> None:
    if not _path_is_file(path) or _path_stat(path).st_size == 0:
        raise InvalidIndexError("The semantic index is empty or missing.")
    try:
        store = SemanticStore(path)
        with store.connect() as connection:
            SemanticStore.validate(connection)
    except SemanticIndexError:
        raise
    except sqlite3.Error as exc:
        raise InvalidIndexError("The semantic index is corrupt or unreadable.") from exc
    except OSError as exc:
        raise _local_index_error(path, exc) from exc


def _record_index_failure(
    store: SemanticStore, config: Settings, exc: Exception
) -> None:
    """Persist a failure marker after the document transaction rolls back."""

    message = f"{type(exc).__name__}: {exc}"[:1000]
    try:
        with store.connect(write=True) as connection:
            SemanticStore.initialize(connection)
            SemanticStore.set_meta(connection, "index_run_state", "error")
            SemanticStore.set_meta(connection, "index_complete", "0")
            SemanticStore.set_meta(connection, "last_error", message)
            SemanticStore.set_meta(
                connection,
                "last_result",
                json.dumps(
                    {
                        "complete": False,
                        "error": message,
                        "tree_id": SemanticStore.get_meta(connection, "tree_id"),
                    }
                ),
            )
    except Exception:
        # The original indexing error is more useful than a secondary failure
        # while trying to record it.
        pass


def _json_object(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except ValueError:
            return {}
        return decoded if isinstance(decoded, dict) else {}
    return {}


def _metadata_changed(existing: Any, doc: dict[str, Any]) -> bool:
    if (existing["gramps_id"] or None) != (doc.get("gramps_id") or None):
        return True
    if bool(existing["private"]) != bool(doc.get("private")):
        return True
    if _json_object(existing["citations_json"]) != (
        doc.get("citations") or {"count": 0, "items": []}
    ):
        return True
    if _json_object(existing["extra_json"]) != (doc.get("extra") or {}):
        return True
    return False


async def _iter_type_items(
    gramps: Any,
    config: Settings,
    object_type: str,
    ctx: Context,
    phase: str,
) -> AsyncIterator[dict[str, Any]]:
    params: dict[str, Any] = {"strip": "true"}
    if object_type in PROFILE_INDEX_TYPES:
        params["profile"] = "self"
    page = 0
    async for payload in iter_list_pages(
        gramps,
        f"/api/{INDEX_PATHS[object_type]}/",
        params=params,
        page_size=config.semantic_page_size,
    ):
        page += 1
        items = payload.get("items")
        if not isinstance(items, list):
            raise ToolError(f"Unexpected response while listing {object_type} records.")
        total = payload.get("total")
        for item in items:
            if isinstance(item, dict):
                yield item
        await _report_progress(
            ctx,
            page,
            max(
                (total or 0) // max(config.semantic_page_size, 1),
                page,
            ),
            f"{phase} {object_type} records",
        )


async def _index_documents(
    ctx: Context,
    store: SemanticStore,
    *,
    object_types: Sequence[str],
    full: bool,
    tree_id: str,
    account_id: str,
    identity_source: str,
    tree_identity_verified: bool,
) -> dict[str, Any]:
    config = settings(ctx)
    include_private = _effective_include_private(ctx, config, "gramps_semantic_index")
    gramps = client(ctx)
    started = time.monotonic()
    warnings: list[str] = []
    if config.embedding_config_warning:
        warnings.append(config.embedding_config_warning)
    embeddings_enabled = config.embeddings_configured
    fingerprint = _embedding_fingerprint(config) if embeddings_enabled else ""

    counts = {"inserted": 0, "updated": 0, "unchanged": 0, "deleted": 0}
    complete = True
    excluded_private = 0
    embeddings_added = 0
    embeddings_skipped = 0

    def metadata_entry(doc: dict[str, Any], rowid: int | None) -> dict[str, Any]:
        return {
            "rowid": rowid,
            "handle": doc["handle"],
            "content_hash": doc["content_hash"],
            "gramps_id": doc.get("gramps_id"),
            "private": 1 if doc.get("private") else 0,
            "citations_json": json.dumps(
                doc.get("citations") or {"count": 0, "items": []}
            ),
            "extra_json": json.dumps(doc.get("extra") or {}, ensure_ascii=False),
            "embedding_input_hash": None,
            "has_embedding": 0,
            "title_len": len(doc["title"]),
            "body_len": len(doc["body"]),
        }

    with store.connect(write=True) as connection:
        SemanticStore.initialize(connection)
        if full:
            # Bulk rebuilds maintain FTS with one rebuild after the load
            # instead of paying trigger cost for every inserted row.
            SemanticStore.drop_fts_triggers(connection)
        # Persist the in-progress state before any network work. A crash or
        # mid-run failure can therefore never leave a stale success marker.
        SemanticStore.set_meta(connection, "index_run_state", "running")
        SemanticStore.set_meta(connection, "index_complete", "0")
        SemanticStore.set_meta(connection, "last_error", "")
        SemanticStore.set_meta(connection, "last_run_started_at", time.time())
        connection.commit()

        if embeddings_enabled:
            SemanticStore.clear_embeddings_not_matching(connection, fingerprint)
        else:
            SemanticStore.clear_all_embeddings(connection)
        if not include_private:
            # A previous opt-in run may have indexed private rows. Purge them
            # even when this refresh selects only a subset of object types.
            counts["deleted"] += SemanticStore.delete_private(connection)

        current_chars = 0
        existing_count = 0
        type_existing: dict[str, int] = {}
        inserted_by_type: dict[str, int] = {}
        processed = 0

        async def index_items(
            object_type: str,
            items: AsyncIterator[dict[str, Any]],
            *,
            private_filtered: bool,
        ) -> None:
            nonlocal processed, current_chars, complete, excluded_private
            metadata = {
                str(row["handle"]): dict(row)
                for row in SemanticStore.document_metadata(connection, object_type)
            }
            pending_inserts: list[dict[str, Any]] = []
            pending_updates: list[dict[str, Any]] = []
            pending_metadata: list[dict[str, Any]] = []

            def flush() -> None:
                if pending_inserts:
                    SemanticStore.insert_documents(connection, pending_inserts)
                    pending_inserts.clear()
                if pending_updates:
                    SemanticStore.update_documents(connection, pending_updates)
                    pending_updates.clear()
                if pending_metadata:
                    SemanticStore.update_document_metadata_many(
                        connection, pending_metadata
                    )
                    pending_metadata.clear()

            async for item in items:
                processed += 1
                handle = _string(item.get("handle"))
                if not handle:
                    continue
                is_private = bool(item.get("private"))
                if is_private and not include_private:
                    if not private_filtered:
                        excluded_private += 1
                    continue
                title, body, citations, extra = _document_parts(object_type, item)
                title = _truncate(title, 500)
                body = _truncate(body, config.semantic_max_chars_per_object)
                content_hash = _content_hash(title, body)
                doc = {
                    "object_type": object_type,
                    "handle": handle,
                    "gramps_id": _string(item.get("gramps_id")) or None,
                    "title": title,
                    "body": body,
                    "content_hash": content_hash,
                    "private": is_private,
                    "citations": citations,
                    "extra": extra,
                    "updated_at": time.time(),
                }
                existing = metadata.get(handle)
                if existing is not None and existing.get("rowid") is None:
                    # Duplicate row in the same listing: already inserted.
                    continue
                if existing is None:
                    type_count = type_existing.get(
                        object_type, 0
                    ) + inserted_by_type.get(object_type, 0)
                    if type_count >= config.semantic_max_objects_per_type:
                        complete = False
                        continue
                    if (
                        existing_count + counts["inserted"]
                        >= config.semantic_max_objects
                    ):
                        complete = False
                        continue
                    projected = current_chars + len(title) + len(body)
                    if projected > config.semantic_max_index_chars:
                        complete = False
                        continue
                    pending_inserts.append(doc)
                    metadata[handle] = metadata_entry(doc, None)
                    counts["inserted"] += 1
                    inserted_by_type[object_type] = (
                        inserted_by_type.get(object_type, 0) + 1
                    )
                    current_chars = projected
                else:
                    rowid = int(existing["rowid"])
                    content_changed = existing["content_hash"] != content_hash
                    metadata_changed = _metadata_changed(existing, doc)
                    if content_changed:
                        projected = (
                            current_chars
                            - int(existing["title_len"])
                            - int(existing["body_len"])
                            + len(title)
                            + len(body)
                        )
                        if projected > config.semantic_max_index_chars:
                            complete = False
                            continue
                        embedding_input = _embedding_input(
                            title, body, config.semantic_embedding_chars
                        )
                        input_hash = _embedding_input_hash(embedding_input)
                        has_embedding = bool(existing["has_embedding"])
                        old_input_hash = existing["embedding_input_hash"]
                        clear_embedding = has_embedding and old_input_hash != input_hash
                        pending_updates.append(
                            {
                                "rowid": rowid,
                                "doc": doc,
                                "clear_embedding": clear_embedding,
                                "embedding_input_hash": (
                                    None if clear_embedding else old_input_hash
                                ),
                            }
                        )
                        counts["updated"] += 1
                        current_chars = projected
                        existing.update(metadata_entry(doc, rowid))
                        existing["embedding_input_hash"] = (
                            None if clear_embedding else old_input_hash
                        )
                        existing["has_embedding"] = (
                            0 if clear_embedding else has_embedding
                        )
                    elif metadata_changed:
                        # This UPDATE does not name title/body, so the FTS
                        # triggers do not rewrite unchanged search rows.
                        pending_metadata.append({"rowid": rowid, "doc": doc})
                        counts["updated"] += 1
                        old_input_hash = existing.get("embedding_input_hash")
                        old_has_embedding = existing.get("has_embedding")
                        existing.update(metadata_entry(doc, rowid))
                        existing["embedding_input_hash"] = old_input_hash
                        existing["has_embedding"] = old_has_embedding
                    else:
                        counts["unchanged"] += 1
                if len(pending_inserts) >= 500 or len(pending_updates) >= 500:
                    flush()
                if processed % 250 == 0:
                    await _report_progress(
                        ctx,
                        processed,
                        max(processed, existing_count),
                        f"Indexed {processed} records",
                    )
            flush()

        def refresh_budget_inputs() -> None:
            nonlocal current_chars, existing_count, type_existing, complete
            current_chars = SemanticStore.total_chars(connection)
            existing_count = SemanticStore.document_count(connection)
            type_existing = SemanticStore.counts_by_type(connection)
            if existing_count > config.semantic_max_objects:
                complete = False
            if any(
                count > config.semantic_max_objects_per_type
                for count in type_existing.values()
            ):
                complete = False
            if current_chars > config.semantic_max_index_chars:
                complete = False

        if full:
            refresh_budget_inputs()
            for object_type in object_types:
                await index_items(
                    object_type,
                    _iter_type_items(gramps, config, object_type, ctx, "Indexed"),
                    private_filtered=False,
                )
        else:
            # One listing scan feeds both discovery and indexing. Items are
            # spooled to a temporary file so stale rows can be deleted before
            # insertion budgets are evaluated, exactly as the old two-scan
            # implementation did, without a second network scan.
            spools: dict[str, Any] = {}
            seen_by_type: dict[str, set[str]] = {}
            for object_type in object_types:
                spool = _temporary_spool(ctx)
                spools[object_type] = spool
                seen = seen_by_type.setdefault(object_type, set())
                async for item in _iter_type_items(
                    gramps, config, object_type, ctx, "Scanned"
                ):
                    handle = _string(item.get("handle"))
                    if not handle:
                        continue
                    if item.get("private") and not include_private:
                        excluded_private += 1
                        continue
                    seen.add(handle)
                    spool.write(
                        json.dumps(
                            item,
                            ensure_ascii=False,
                            separators=(",", ":"),
                        ).encode("utf-8")
                        + b"\n"
                    )
            for object_type in object_types:
                stale = SemanticStore.handles_for_type(
                    connection, object_type
                ) - seen_by_type.get(object_type, set())
                counts["deleted"] += SemanticStore.delete_handles(
                    connection, object_type, sorted(stale)
                )
            refresh_budget_inputs()

            async def spool_items(spool: Any) -> AsyncIterator[dict[str, Any]]:
                spool.seek(0)
                for line in spool:
                    if line.strip():
                        yield json.loads(line)

            for object_type in object_types:
                spool = spools[object_type]
                await index_items(
                    object_type,
                    spool_items(spool),
                    private_filtered=True,
                )
                spool.close()

        if full:
            SemanticStore.rebuild_fts(connection)

        # Document changes are one atomic unit. Embedding batches may commit
        # independently, but the run-state marker remains "running" until the
        # final success/coverage metadata is written.
        connection.commit()

        if embeddings_enabled:
            existing_embeddings = SemanticStore.embedding_count(
                connection,
                include_private=include_private,
            )
            pending = SemanticStore.embedding_pending_count(
                connection,
                include_private=include_private,
            )
            remaining = max(config.semantic_max_embeddings - existing_embeddings, 0)
            target = min(pending, remaining)
            embeddings_skipped = max(pending - target, 0)
            if embeddings_skipped:
                warnings.append(
                    "Embedding limit reached; some records have lexical indexing only."
                )
            done = 0
            if target:
                try:
                    async with httpx.AsyncClient(
                        timeout=config.embedding_timeout
                    ) as http:
                        last_rowid = 0
                        while done < target:
                            batch = SemanticStore.embedding_batch(
                                connection,
                                after_rowid=last_rowid,
                                limit=min(
                                    config.embedding_batch_size,
                                    target - done,
                                ),
                                include_private=include_private,
                            )
                            if not batch:
                                break
                            texts = [
                                _embedding_input(
                                    str(row["title"]),
                                    str(row["body"]),
                                    config.semantic_embedding_chars,
                                )
                                for row in batch
                            ]
                            try:
                                vectors = await _post_embeddings(config, texts, http)
                            except Exception as exc:
                                warnings.append(f"Embedding generation stopped: {exc}")
                                embeddings_skipped += target - done
                                break
                            embedding_rows = [
                                {
                                    "rowid": int(row["rowid"]),
                                    "vector": _pack_embedding(vector),
                                    "model": config.embedding_model or "",
                                    "fingerprint": fingerprint,
                                    "dim": len(vector),
                                    "input_hash": _embedding_input_hash(text),
                                }
                                for row, text, vector in zip(batch, texts, vectors)
                            ]
                            SemanticStore.update_embeddings(connection, embedding_rows)
                            embeddings_added += len(embedding_rows)
                            done += len(batch)
                            last_rowid = int(batch[-1]["rowid"])
                            connection.commit()
                            await _report_progress(
                                ctx,
                                done,
                                target,
                                "Generated embeddings",
                            )
                except Exception as exc:
                    warnings.append(f"Embedding generation stopped: {exc}")
                    embeddings_skipped += max(target - done, 0)

        run_state = "success" if complete else "incomplete"
        SemanticStore.set_meta(connection, "last_indexed_at", time.time())
        SemanticStore.set_meta(
            connection, "last_full_at" if full else "last_incremental_at", time.time()
        )
        SemanticStore.set_meta(connection, "index_complete", "1" if complete else "0")
        SemanticStore.set_meta(connection, "index_run_state", run_state)
        SemanticStore.set_meta(connection, "last_error", "")
        SemanticStore.set_meta(connection, "source_api_url", config.api_url)
        SemanticStore.set_meta(connection, "tree_id", tree_id)
        SemanticStore.set_meta(connection, "account_id", account_id)
        SemanticStore.set_meta(connection, "tree_identity_source", identity_source)
        SemanticStore.set_meta(
            connection,
            "tree_identity_verified",
            "1" if tree_identity_verified else "0",
        )
        SemanticStore.set_meta(
            connection,
            "semantic_include_private",
            "1" if include_private else "0",
        )
        if embeddings_enabled:
            SemanticStore.set_meta(
                connection, "embedding_model", config.embedding_model
            )
            SemanticStore.set_meta(connection, "embedding_fingerprint", fingerprint)
        SemanticStore.set_meta(
            connection,
            "last_result",
            json.dumps(
                {
                    "counts": counts,
                    "embeddings_added": embeddings_added,
                    "embeddings_skipped": embeddings_skipped,
                    "complete": complete,
                    "excluded_private": excluded_private,
                    "warnings": warnings,
                }
            ),
        )
        counts_by_type = SemanticStore.counts_by_type(
            connection, include_private=include_private
        )
        total_documents = SemanticStore.document_count(
            connection, include_private=include_private
        )
        total_embeddings = SemanticStore.embedding_count(
            connection, include_private=include_private
        )
        fts_enabled = SemanticStore.fts_enabled(connection)

    return {
        "status": "ok",
        "index_path": str(store.path),
        "full_rebuild": full,
        "complete": complete,
        "object_types": list(object_types),
        "counts": counts,
        "counts_by_type": counts_by_type,
        "total_documents": total_documents,
        "total_embeddings": total_embeddings,
        "embeddings_added": embeddings_added,
        "embeddings_skipped": embeddings_skipped,
        "embeddings_configured": embeddings_enabled,
        "include_private": include_private,
        "excluded_private": excluded_private,
        "tree_id": tree_id,
        "account_id": account_id,
        "account_identity_verified": bool(account_id.strip()),
        "tree_identity_source": identity_source,
        "tree_identity_verified": tree_identity_verified,
        "fts_enabled": fts_enabled,
        "duration_seconds": round(time.monotonic() - started, 3),
        "warnings": warnings,
    }


async def gramps_semantic_index(
    ctx: Context,
    full: bool = False,
    object_types: list[ObjectType] | None = None,
) -> dict[str, Any]:
    """Build or refresh the local semantic search index from Gramps Web.

    The index is stored on this MCP server's disk and is never written back to
    Gramps. It contains notes, sources, citations, people, events, and places.
    Incremental refresh is the default; use full=true for an atomic rebuild.
    Full rebuilds require all object types so unselected types are not erased.

    Private records are excluded from indexing, embedding, and search unless
    GRAMPS_MCP_SEMANTIC_INCLUDE_PRIVATE=true. With the default, private text
    is never sent to the embedding endpoint. Set GRAMPS_MCP_TREE_ID to select
    a tree explicitly when one server hosts multiple trees.
    """

    config = settings(ctx)
    selected = list(dict.fromkeys(object_types or INDEX_TYPES))
    unknown = [item for item in selected if item not in INDEX_TYPES]
    if unknown:
        raise ToolError(f"Unsupported object types: {', '.join(unknown)}")
    if (
        full
        and object_types is not None
        and set(dict.fromkeys(object_types)) != set(INDEX_TYPES)
    ):
        raise ToolError(
            "A full rebuild requires all object types; omit object_types or "
            "use an incremental refresh for a subset."
        )

    gramps = client(ctx)
    (
        tree_id,
        identity_source,
        target,
        tree_identity_verified,
    ) = await _resolve_tree_for_index(gramps, config, ctx)
    account_id = _account_id(config, ctx)
    _ensure_index_directory(target.parent)
    needs_full = full or not _path_exists(target)
    if needs_full:
        _verify_rebuild_target(
            target, config, tree_id, tree_identity_verified, ctx
        )
        temporary = target.with_name(
            f"{target.name}.tmp-{os.getpid()}-{int(time.time() * 1000)}"
        )
        store = SemanticStore(temporary)
        try:
            result = await _index_documents(
                ctx,
                store,
                object_types=selected,
                full=True,
                tree_id=tree_id,
                account_id=account_id,
                identity_source=identity_source,
                tree_identity_verified=tree_identity_verified,
            )
            try:
                os.replace(temporary, target)
            except OSError as exc:
                raise _local_index_error(target, exc, "replace") from exc
            try:
                os.chmod(target, 0o600)
            except OSError:
                pass
            result["index_path"] = str(target)
            if not _write_pointer(
                config,
                tree_id,
                target,
                verified=tree_identity_verified,
                ctx=ctx,
            ):
                result["warnings"].append(
                    "Could not write the local tree identity pointer."
                )
            return result
        except OSError as exc:
            raise _local_index_error(target, exc) from exc
        finally:
            for suffix in ("", "-journal", "-wal", "-shm"):
                try:
                    Path(f"{temporary}{suffix}").unlink()
                except FileNotFoundError:
                    pass
                except OSError:
                    pass

    store = SemanticStore(target)
    try:
        _validate_existing_index(target)
        with store.connect() as connection:
            _verify_identity(
                connection,
                config,
                tree_id,
                target,
                expected_verified=tree_identity_verified,
                ctx=ctx,
            )
    except ToolError:
        raise
    except SemanticIndexError as exc:
        raise ToolError(
            f"{exc} Run gramps_semantic_index with full=true to rebuild it."
        ) from exc
    except sqlite3.Error as exc:
        raise ToolError(
            "The semantic index is corrupt or unreadable. Run "
            "gramps_semantic_index with full=true to rebuild it."
        ) from exc
    except OSError as exc:
        raise _local_index_error(target, exc) from exc

    if not _write_pointer(
        config, tree_id, target, verified=tree_identity_verified, ctx=ctx
    ):
        # The index remains usable; only offline tree selection is degraded.
        pass
    try:
        result = await _index_documents(
            ctx,
            store,
            object_types=selected,
            full=False,
            tree_id=tree_id,
            account_id=account_id,
            identity_source=identity_source,
            tree_identity_verified=tree_identity_verified,
        )
    except Exception as exc:
        _record_index_failure(store, config, exc)
        if isinstance(exc, OSError):
            raise _local_index_error(target, exc) from exc
        raise
    if not _write_pointer(
        config, tree_id, target, verified=tree_identity_verified, ctx=ctx
    ):
        result["warnings"].append("Could not write the local tree identity pointer.")
    return result


def _snippet(body: str, terms: Sequence[str], size: int = 260) -> str:
    lowered = body.lower()
    position = -1
    for term in terms:
        position = lowered.find(term.lower())
        if position >= 0:
            break
    if position < 0:
        position = 0
    start = max(0, position - size // 3)
    end = min(len(body), start + size)
    snippet = body[start:end].strip()
    if start > 0:
        snippet = f"…{snippet}"
    if end < len(body):
        snippet = f"{snippet}…"
    return snippet


def _coverage(
    connection: sqlite3.Connection,
    config: Settings,
    include_private: bool,
) -> dict[str, Any]:
    total = SemanticStore.document_count(connection, include_private=include_private)
    embedded = SemanticStore.embedding_count(
        connection, include_private=include_private
    )
    return {
        "total": total,
        "embedded": embedded,
        "total_documents": total,
        "embedded_documents": embedded,
        "complete": total == embedded,
        "ratio": round(embedded / total, 6) if total else 1.0,
    }


async def gramps_semantic_search(
    ctx: Context,
    query: Annotated[str, Field(min_length=1, max_length=500)],
    object_types: list[ObjectType] | None = None,
    mode: SearchMode = "hybrid",
    limit: Annotated[int, Field(ge=1, le=50)] = 10,
) -> dict[str, Any]:
    """Search the local index with lexical, semantic, or hybrid ranking.

    Results include the Gramps handle and citation handles so they can be
    passed directly to gramps_get or citation/evidence tools. The index must
    be built first with gramps_semantic_index. Private records are omitted
    unless GRAMPS_MCP_SEMANTIC_INCLUDE_PRIVATE=true.
    """

    config = settings(ctx)
    include_private = _effective_include_private(ctx, config, "gramps_semantic_search")
    (
        path,
        expected_tree_id,
        _identity_source,
        expected_verified,
    ) = _resolve_tree_for_read(config, ctx)
    if not _path_is_file(path) or _path_stat(path).st_size == 0:
        raise ToolError(
            "No usable semantic index exists yet. Run gramps_semantic_index "
            "with full=true first."
        )
    selected = list(dict.fromkeys(object_types or INDEX_TYPES))
    unknown = [item for item in selected if item not in INDEX_TYPES]
    if unknown:
        raise ToolError(f"Unsupported object types: {', '.join(unknown)}")
    terms = _tokenize(query)
    if not terms and mode == "lexical":
        raise ToolError(
            "Query must contain at least one searchable word for lexical mode."
        )
    warnings: list[str] = []
    store = SemanticStore(path)
    try:
        with store.connect() as connection:
            SemanticStore.validate(connection)
            identity = _verify_identity(
                connection,
                config,
                expected_tree_id,
                path,
                expected_verified=expected_verified,
                ctx=ctx,
            )
            if not identity.get("tree_identity_verified"):
                warnings.append(
                    "The semantic index tree identity is unverified; run "
                    "gramps_semantic_index with full=true to confirm it."
                )
            fts_enabled = SemanticStore.fts_enabled(connection)
            document_count = SemanticStore.document_count(
                connection,
                include_private=include_private,
            )
            embedding_count = SemanticStore.embedding_count(
                connection,
                include_private=include_private,
            )
            stored_fingerprint = SemanticStore.get_meta(
                connection, "embedding_fingerprint"
            )
            last_indexed_at = SemanticStore.get_meta(connection, "last_indexed_at")
            index_complete = SemanticStore.get_meta(connection, "index_complete") == "1"
            run_state = SemanticStore.get_meta(connection, "index_run_state")
            last_error = SemanticStore.get_meta(connection, "last_error")
            if run_state in {"running", "error"}:
                detail = f": {last_error}" if last_error else ""
                warnings.append(
                    "The last indexing run did not finish successfully"
                    f"{detail}. Results may be incomplete."
                )
            elif not index_complete:
                warnings.append(
                    "The semantic index is incomplete; results may be missing."
                )

            candidate_limit = max(limit * 5, 50)
            lexical: list[dict[str, Any]] = []
            used_fallback = False
            if mode in {"lexical", "hybrid"} and terms:
                lexical, used_fallback = SemanticStore.lexical_search(
                    connection,
                    terms,
                    selected,
                    candidate_limit,
                    use_fts=fts_enabled,
                    include_private=include_private,
                )
            semantic: list[dict[str, Any]] = []
            semantic_used = False
            if mode in {"semantic", "hybrid"}:
                if not config.embeddings_configured:
                    if mode == "semantic":
                        raise ToolError(
                            "Semantic mode requires GRAMPS_MCP_EMBEDDING_API_URL "
                            "and GRAMPS_MCP_EMBEDDING_MODEL."
                        )
                    warnings.append(
                        "Embeddings are not configured; returning lexical results."
                    )
                elif embedding_count == 0:
                    if mode == "semantic":
                        raise ToolError(
                            "The index has no embeddings. Run "
                            "gramps_semantic_index to generate them."
                        )
                    warnings.append(
                        "The index has no embeddings; returning lexical results."
                    )
                elif stored_fingerprint != _embedding_fingerprint(config):
                    if mode == "semantic":
                        raise ToolError(
                            "The configured embedding model differs from the "
                            "index. Run gramps_semantic_index to refresh it."
                        )
                    warnings.append(
                        "The embedding model changed; returning lexical results. "
                        "Run gramps_semantic_index to refresh embeddings."
                    )
                else:
                    try:
                        query_vector = (await _post_embeddings(config, [query]))[0]
                    except EmbeddingError as exc:
                        if mode == "semantic":
                            raise
                        warnings.append(f"{exc}; returning lexical results.")
                    else:
                        semantic = SemanticStore.vector_candidates(
                            connection,
                            query_vector,
                            stored_fingerprint or "",
                            selected,
                            candidate_limit,
                            include_private=include_private,
                        )
                        semantic_used = True

            if used_fallback:
                warnings.append(
                    "FTS5 is unavailable; lexical search used the LIKE fallback."
                )
            if config.embeddings_configured and embedding_count < document_count:
                warnings.append(
                    "Embedding coverage is partial "
                    f"({embedding_count}/{document_count}); semantic results "
                    "may be incomplete."
                )

            lexical_max = max(
                (float(item["raw_score"]) for item in lexical),
                default=0.0,
            )
            combined: dict[int, dict[str, Any]] = {}
            for item in lexical:
                rowid = int(item["rowid"])
                lexical_score = (
                    float(item["raw_score"]) / lexical_max if lexical_max > 0 else 0.0
                )
                combined[rowid] = {
                    "rowid": rowid,
                    "lexical_score": round(max(0.0, min(1.0, lexical_score)), 6),
                    "semantic_score": None,
                }
            for item in semantic:
                rowid = int(item["rowid"])
                entry = combined.setdefault(
                    rowid,
                    {
                        "rowid": rowid,
                        "lexical_score": None,
                        "semantic_score": None,
                    },
                )
                entry["semantic_score"] = round(float(item["semantic_score"]), 6)
            for entry in combined.values():
                lexical_score = entry["lexical_score"]
                semantic_score = entry["semantic_score"]
                if semantic_score is None:
                    score = lexical_score or 0.0
                elif lexical_score is None:
                    score = semantic_score
                else:
                    score = 0.45 * lexical_score + 0.55 * semantic_score
                entry["score"] = round(score, 6)
            ranked = sorted(
                combined.values(),
                key=lambda item: (-float(item["score"]), int(item["rowid"])),
            )
            has_more = len(ranked) > limit
            ranked = ranked[:limit]
            rowids = [int(item["rowid"]) for item in ranked]
            # Fetch from the same connection/snapshot that produced the
            # rowids. A concurrent full rebuild may os.replace the path, but it
            # must not make this result set mix two database snapshots.
            rows = SemanticStore.fetch_rows(connection, rowids)
            coverage = _coverage(connection, config, include_private)

        results = []
        for entry in ranked:
            row = rows.get(int(entry["rowid"]))
            if row is None:
                continue
            body = str(row["body"])
            citations = _json_object(row["citations_json"])
            extra = _json_object(row["extra_json"])
            results.append(
                {
                    "object_type": row["object_type"],
                    "handle": row["handle"],
                    "gramps_id": row["gramps_id"],
                    "title": row["title"],
                    "score": entry["score"],
                    "lexical_score": entry["lexical_score"],
                    "semantic_score": entry["semantic_score"],
                    "private": bool(row["private"]),
                    "citations": citations,
                    "extra": extra,
                    "snippet": _snippet(body, terms),
                }
            )
        return {
            "query": query,
            "mode": mode,
            "mode_used": (
                "hybrid"
                if semantic_used and lexical
                else "semantic"
                if semantic_used
                else "lexical"
            ),
            "object_types": selected,
            "count": len(results),
            "has_more": has_more,
            "last_indexed_at": _iso_or_none(last_indexed_at),
            "index_complete": index_complete,
            "embedding_coverage": coverage,
            "embedding_coverage_ratio": coverage["ratio"],
            "tree_id": identity.get("tree_id"),
            "tree_identity_verified": identity.get("tree_identity_verified"),
            "source_api_url": identity.get("source_api_url"),
            "account_id": identity.get("account_id"),
            "account_identity_verified": identity.get("account_identity_verified"),
            "warnings": warnings,
            "results": results,
        }
    except ToolError:
        raise
    except SemanticIndexError as exc:
        raise ToolError(
            f"{exc} Run gramps_semantic_index with full=true to rebuild it."
        ) from exc
    except sqlite3.Error as exc:
        raise ToolError(
            "The semantic index is corrupt or unreadable. Run "
            "gramps_semantic_index with full=true to rebuild it."
        ) from exc
    except OSError as exc:
        raise _local_index_error(path, exc) from exc


async def gramps_semantic_index_status(ctx: Context) -> dict[str, Any]:
    """Report semantic index location, size, counts, freshness, and embeddings."""

    config = settings(ctx)
    include_private = _effective_include_private(
        ctx, config, "gramps_semantic_index_status"
    )
    (
        path,
        expected_tree_id,
        identity_source,
        expected_verified,
    ) = _resolve_tree_for_read(config, ctx)
    exists = _path_is_file(path)
    result: dict[str, Any] = {
        "index_path": str(path),
        "exists": exists,
        "embeddings_configured": config.embeddings_configured,
        "embedding_model": config.embedding_model,
        "embedding_api_url": config.embedding_api_url,
        "embedding_config_warning": config.embedding_config_warning,
        "include_private": include_private,
        "tree_id": expected_tree_id,
        "tree_identity_source": identity_source,
        "max_objects": config.semantic_max_objects,
        "max_index_chars": config.semantic_max_index_chars,
        "max_embeddings": config.semantic_max_embeddings,
    }
    if not exists:
        return result
    stat = _path_stat(path)
    result["size_bytes"] = stat.st_size
    result["modified_at"] = _iso_timestamp(stat.st_mtime)
    if stat.st_size == 0:
        result.update(
            {
                "valid": False,
                "requires_full_rebuild": True,
                "error": "The semantic index is empty. Run a full rebuild.",
            }
        )
        return result

    store = SemanticStore(path)
    try:
        with store.connect() as connection:
            # Read the version before validation so status can explain a
            # mismatch instead of leaking a raw SQLite error.
            try:
                result["schema_version"] = SemanticStore.schema_version(connection)
            except SemanticIndexError:
                result["schema_version"] = None
            SemanticStore.validate(connection)
            identity = _verify_identity(
                connection,
                config,
                expected_tree_id,
                path,
                expected_verified=expected_verified,
                ctx=ctx,
            )
            result["valid"] = True
            result["identity_matches"] = True
            result["tree_id"] = identity.get("tree_id")
            result["tree_identity_verified"] = identity.get("tree_identity_verified")
            result["tree_identity_source"] = SemanticStore.get_meta(
                connection, "tree_identity_source"
            )
            result["tree_selection_source"] = identity_source
            result["source_api_url"] = identity.get("source_api_url")
            result["account_id"] = identity.get("account_id")
            result["account_identity_verified"] = identity.get(
                "account_identity_verified"
            )
            result["fts_enabled"] = SemanticStore.fts_enabled(connection)
            result["counts_by_type"] = SemanticStore.counts_by_type(
                connection,
                include_private=include_private,
            )
            result["total_documents"] = SemanticStore.document_count(
                connection,
                include_private=include_private,
            )
            result["total_chars"] = SemanticStore.total_chars(
                connection,
                include_private=include_private,
            )
            result["total_embeddings"] = SemanticStore.embedding_count(
                connection,
                include_private=include_private,
            )
            result["embedding_coverage"] = _coverage(
                connection, config, include_private
            )
            result["embedding_coverage_ratio"] = result["embedding_coverage"]["ratio"]
            result["embedding_model"] = SemanticStore.get_meta(
                connection, "embedding_model"
            )
            result["index_complete"] = (
                SemanticStore.get_meta(connection, "index_complete") == "1"
            )
            result["run_state"] = SemanticStore.get_meta(connection, "index_run_state")
            result["last_error"] = SemanticStore.get_meta(connection, "last_error")
            for key in (
                "last_indexed_at",
                "last_full_at",
                "last_incremental_at",
                "last_run_started_at",
            ):
                result[key] = _iso_or_none(SemanticStore.get_meta(connection, key))
            last_result = SemanticStore.get_meta(connection, "last_result")
            if last_result:
                try:
                    result["last_result"] = json.loads(last_result)
                except ValueError:
                    pass
            result["embeddings_match_config"] = bool(
                config.embeddings_configured
                and SemanticStore.get_meta(connection, "embedding_fingerprint")
                == _embedding_fingerprint(config)
            )
            warnings: list[str] = []
            if not result["tree_identity_verified"]:
                warnings.append(
                    "The semantic index tree identity is unverified; run "
                    "gramps_semantic_index with full=true to confirm it."
                )
            if result["run_state"] in {"running", "error"}:
                detail = f": {result['last_error']}" if result["last_error"] else ""
                warnings.append(
                    f"The last indexing run did not finish successfully{detail}."
                )
            elif not result["index_complete"]:
                warnings.append(
                    "The semantic index is incomplete; results may be missing."
                )
            if (
                config.embeddings_configured
                and result["total_embeddings"] < result["total_documents"]
            ):
                warnings.append(
                    "Embedding coverage is partial "
                    f"({result['total_embeddings']}/{result['total_documents']})."
                )
            if warnings:
                result["warnings"] = warnings
            return result
    except IndexRebindRequired as exc:
        result.update(
            {
                "valid": False,
                "identity_matches": False,
                "account_identity_verified": False,
                "requires_full_rebuild": True,
                "error": str(exc),
            }
        )
        return result
    except ToolError as exc:
        result.update(
            {
                "valid": False,
                "identity_matches": False,
                "requires_full_rebuild": "full=true" in str(exc),
                "error": str(exc),
            }
        )
        return result
    except SemanticIndexError as exc:
        result.update(
            {
                "valid": False,
                "requires_full_rebuild": True,
                "error": (
                    f"{exc} Run gramps_semantic_index with full=true to rebuild it."
                ),
            }
        )
        return result
    except sqlite3.Error:
        result.update(
            {
                "valid": False,
                "requires_full_rebuild": True,
                "error": (
                    "The semantic index is corrupt or unreadable. Run "
                    "gramps_semantic_index with full=true to rebuild it."
                ),
            }
        )
        return result
    except OSError as exc:
        raise _local_index_error(path, exc) from exc


SEMANTIC_TOOLS = [
    gramps_semantic_index,
    gramps_semantic_search,
    gramps_semantic_index_status,
]

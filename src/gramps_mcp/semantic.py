from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
import struct
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any, Literal, Sequence

import httpx
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from .config import Settings
from .semantic_store import SemanticStore, normalize_vector
from .shared import client, settings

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
        title = first_line[:100] or note_type or f"Note {gramps_id or obj.get('handle')}"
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
        raw_place = obj.get("place")
        if isinstance(raw_place, dict):
            place_name = _string(raw_place.get("title") or raw_place.get("name"))
            if place_name:
                lines.append(f"Place: {place_name}")
        elif _string(raw_place):
            lines.append(f"Place: {_string(raw_place)}")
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


def _iso_timestamp(value: float) -> str:
    return datetime.fromtimestamp(value, tz=timezone.utc).isoformat()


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
    raw = f"{settings.embedding_api_url}\n{settings.embedding_model}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _embedding_url(settings: Settings) -> str:
    assert settings.embedding_api_url is not None
    base = settings.embedding_api_url.rstrip("/")
    return base if base.endswith("/embeddings") else f"{base}/embeddings"


async def _post_embeddings(
    settings: Settings, texts: Sequence[str]
) -> list[list[float]]:
    if not settings.embeddings_configured:
        raise ToolError("Embeddings are not configured.")
    headers = {"Content-Type": "application/json"}
    if settings.embedding_api_key:
        headers["Authorization"] = f"Bearer {settings.embedding_api_key}"
    payload = {"model": settings.embedding_model, "input": list(texts)}
    response = None
    async with httpx.AsyncClient(timeout=settings.embedding_timeout) as http:
        for attempt in range(3):
            response = await http.post(
                _embedding_url(settings), json=payload, headers=headers
            )
            if response.status_code < 500 and response.status_code != 429:
                break
            if attempt < 2:
                await asyncio.sleep(min(2**attempt, 4))
    assert response is not None
    if response.status_code != 200:
        raise ToolError(
            f"Embedding endpoint returned HTTP {response.status_code}: "
            f"{response.text[:200]}"
        )
    try:
        body = response.json()
    except ValueError as exc:
        raise ToolError("Embedding endpoint returned invalid JSON.") from exc
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, list) or len(data) != len(texts):
        raise ToolError(
            "Embedding endpoint returned an unexpected number of vectors."
        )

    indexed: dict[int, Any] = {}
    for position, item in enumerate(data):
        if not isinstance(item, dict):
            raise ToolError("Embedding endpoint returned a malformed item.")
        index = item.get("index", position)
        if not isinstance(index, int) or isinstance(index, bool):
            raise ToolError("Embedding endpoint returned an invalid index.")
        indexed[index] = item.get("embedding")
    vectors: list[list[float]] = []
    dimension: int | None = None
    for position in range(len(texts)):
        raw = indexed.get(position)
        if not isinstance(raw, list) or not raw or len(raw) > 65_536:
            raise ToolError("Embedding endpoint returned a malformed vector.")
        vector: list[float] = []
        for value in raw:
            if (
                not isinstance(value, (int, float))
                or isinstance(value, bool)
                or not math.isfinite(value)
            ):
                raise ToolError("Embedding vector contains a non-numeric value.")
            vector.append(float(value))
        if dimension is None:
            dimension = len(vector)
        elif len(vector) != dimension:
            raise ToolError("Embedding vectors have inconsistent dimensions.")
        normalized = normalize_vector(vector)
        if normalized is None:
            raise ToolError("Embedding endpoint returned a zero-length vector.")
        vectors.append(normalized)
    return vectors


async def _report_progress(
    ctx: Context, current: float, total: float, message: str
) -> None:
    try:
        await ctx.report_progress(current, total, message)
    except Exception:
        pass


async def _index_documents(
    ctx: Context,
    store: SemanticStore,
    *,
    object_types: Sequence[str],
    full: bool,
) -> dict[str, Any]:
    config = settings(ctx)
    gramps = client(ctx)
    started = time.monotonic()
    warnings: list[str] = []
    if config.embedding_config_warning:
        warnings.append(config.embedding_config_warning)
    embeddings_enabled = config.embeddings_configured
    fingerprint = _embedding_fingerprint(config) if embeddings_enabled else ""

    counts = {"inserted": 0, "updated": 0, "unchanged": 0, "deleted": 0}
    embedding_queue: list[tuple[int, str]] = []
    complete = True
    processed = 0
    stop = False

    with store.connect(write=True) as connection:
        SemanticStore.initialize(connection)
        SemanticStore.create_seen_table(connection)
        if embeddings_enabled:
            SemanticStore.clear_embeddings_not_matching(connection, fingerprint)
        current_chars = SemanticStore.total_chars(connection)
        existing_count = SemanticStore.document_count(connection)

        for object_type in object_types:
            if stop:
                complete = False
                break
            type_processed = 0
            type_complete = True
            page = 1
            while True:
                params: dict[str, Any] = {
                    "page": page,
                    "pagesize": config.semantic_page_size,
                    "strip": "true",
                }
                if object_type in PROFILE_INDEX_TYPES:
                    params["profile"] = "self"
                payload = await gramps.get_list(
                    f"/api/{INDEX_PATHS[object_type]}/", params=params
                )
                items = payload.get("items")
                if not isinstance(items, list):
                    raise ToolError(
                        f"Unexpected response while listing {object_type} records."
                    )
                total = payload.get("total")
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    handle = _string(item.get("handle"))
                    if not handle:
                        continue
                    if type_processed >= config.semantic_max_objects_per_type:
                        type_complete = False
                        complete = False
                        break
                    if processed >= config.semantic_max_objects:
                        complete = False
                        type_complete = False
                        stop = True
                        break
                    type_processed += 1
                    processed += 1
                    title, body, citations, extra = _document_parts(
                        object_type, item
                    )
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
                        "private": bool(item.get("private")),
                        "citations": citations,
                        "extra": extra,
                        "updated_at": time.time(),
                    }
                    existing = SemanticStore.get_document(
                        connection, object_type, handle
                    )
                    if existing is None:
                        projected = current_chars + len(title) + len(body)
                        if (
                            existing_count + counts["inserted"]
                            >= config.semantic_max_objects
                            or projected > config.semantic_max_index_chars
                        ):
                            complete = False
                            type_complete = False
                            stop = True
                            break
                        rowid = SemanticStore.insert_document(connection, doc)
                        counts["inserted"] += 1
                        current_chars = projected
                        embedding_queue.append(
                            (
                                rowid,
                                _embedding_input(
                                    title, body, config.semantic_embedding_chars
                                ),
                            )
                        )
                    else:
                        rowid = int(existing["rowid"])
                        if existing["content_hash"] != content_hash:
                            projected = (
                                current_chars
                                - len(existing["title"])
                                - len(existing["body"])
                                + len(title)
                                + len(body)
                            )
                            if projected > config.semantic_max_index_chars:
                                complete = False
                                type_complete = False
                                stop = True
                                break
                            SemanticStore.update_document(
                                connection, rowid, doc, clear_embedding=True
                            )
                            counts["updated"] += 1
                            current_chars = projected
                            embedding_queue.append(
                                (
                                    rowid,
                                    _embedding_input(
                                        title,
                                        body,
                                        config.semantic_embedding_chars,
                                    ),
                                )
                            )
                        else:
                            SemanticStore.update_document(
                                connection, rowid, doc, clear_embedding=False
                            )
                            counts["unchanged"] += 1
                    SemanticStore.mark_seen(connection, object_type, handle)
                if stop or not type_complete:
                    break
                if len(items) < config.semantic_page_size:
                    break
                if isinstance(total, int) and page * config.semantic_page_size >= total:
                    break
                page += 1
                await _report_progress(
                    ctx,
                    processed,
                    max(total or processed, processed),
                    f"Indexed {processed} {object_type} records",
                )
            if not full and type_complete:
                counts["deleted"] += SemanticStore.delete_missing(
                    connection, object_type
                )
            elif not type_complete:
                complete = False
            connection.commit()

        embeddings_added = 0
        embeddings_skipped = 0
        if embeddings_enabled:
            queued_rowids = {rowid for rowid, _text in embedding_queue}
            missing = connection.execute(
                "SELECT rowid, title, body FROM documents "
                "WHERE embedding IS NULL ORDER BY rowid"
            ).fetchall()
            for row in missing:
                rowid = int(row["rowid"])
                if rowid not in queued_rowids:
                    embedding_queue.append(
                        (
                            rowid,
                            _embedding_input(
                                str(row["title"]),
                                str(row["body"]),
                                config.semantic_embedding_chars,
                            ),
                        )
                    )
                    queued_rowids.add(rowid)
        if embeddings_enabled and embedding_queue:
            existing_embeddings = SemanticStore.embedding_count(connection)
            remaining = max(config.semantic_max_embeddings - existing_embeddings, 0)
            if len(embedding_queue) > remaining:
                embeddings_skipped = len(embedding_queue) - remaining
                embedding_queue = embedding_queue[:remaining]
                warnings.append(
                    "Embedding limit reached; some records have lexical indexing only."
                )
            for start in range(0, len(embedding_queue), config.embedding_batch_size):
                batch = embedding_queue[start : start + config.embedding_batch_size]
                try:
                    vectors = await _post_embeddings(
                        config, [text for _rowid, text in batch]
                    )
                except Exception as exc:
                    warnings.append(f"Embedding generation stopped: {exc}")
                    embeddings_skipped += len(embedding_queue) - start
                    break
                for (rowid, _text), vector in zip(batch, vectors):
                    SemanticStore.update_embedding(
                        connection,
                        rowid,
                        struct.pack(f"<{len(vector)}f", *vector),
                        model=config.embedding_model or "",
                        fingerprint=fingerprint,
                        dim=len(vector),
                    )
                    embeddings_added += 1
                connection.commit()
                await _report_progress(
                    ctx,
                    min(start + len(batch), len(embedding_queue)),
                    len(embedding_queue),
                    "Generated embeddings",
                )

        SemanticStore.set_meta(connection, "last_indexed_at", time.time())
        SemanticStore.set_meta(
            connection, "last_full_at" if full else "last_incremental_at", time.time()
        )
        SemanticStore.set_meta(connection, "index_complete", "1" if complete else "0")
        SemanticStore.set_meta(connection, "source_api_url", config.api_url)
        if embeddings_enabled:
            SemanticStore.set_meta(connection, "embedding_model", config.embedding_model)
            SemanticStore.set_meta(
                connection, "embedding_fingerprint", fingerprint
            )
        SemanticStore.set_meta(
            connection,
            "last_result",
            json.dumps(
                {
                    "counts": counts,
                    "embeddings_added": embeddings_added,
                    "embeddings_skipped": embeddings_skipped,
                    "complete": complete,
                    "warnings": warnings,
                }
            ),
        )
        counts_by_type = SemanticStore.counts_by_type(connection)
        total_documents = SemanticStore.document_count(connection)
        total_embeddings = SemanticStore.embedding_count(connection)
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
    """

    config = settings(ctx)
    selected = list(dict.fromkeys(object_types or INDEX_TYPES))
    unknown = [item for item in selected if item not in INDEX_TYPES]
    if unknown:
        raise ToolError(f"Unsupported object types: {', '.join(unknown)}")
    target = config.semantic_index_path
    target.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    needs_full = full or not target.exists()
    if needs_full:
        temporary = target.with_name(
            f"{target.name}.tmp-{os.getpid()}-{int(time.time() * 1000)}"
        )
        store = SemanticStore(temporary)
        try:
            result = await _index_documents(
                ctx, store, object_types=selected, full=True
            )
            os.replace(temporary, target)
            try:
                os.chmod(target, 0o600)
            except OSError:
                pass
            result["index_path"] = str(target)
            return result
        finally:
            for suffix in ("", "-journal", "-wal", "-shm"):
                try:
                    Path(f"{temporary}{suffix}").unlink()
                except FileNotFoundError:
                    pass
                except OSError:
                    pass
    store = SemanticStore(target)
    with store.connect() as connection:
        if SemanticStore.get_meta(connection, "schema_version") is None:
            raise ToolError(
                "The semantic index is not initialized. Run with full=true."
            )
    return await _index_documents(
        ctx, store, object_types=selected, full=False
    )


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


def _json_object(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except ValueError:
            return {}
        return decoded if isinstance(decoded, dict) else {}
    return {}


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
    be built first with gramps_semantic_index.
    """

    config = settings(ctx)
    path = config.semantic_index_path
    if not path.is_file():
        raise ToolError(
            "No semantic index exists yet. Run gramps_semantic_index first."
        )
    selected = list(dict.fromkeys(object_types or INDEX_TYPES))
    unknown = [item for item in selected if item not in INDEX_TYPES]
    if unknown:
        raise ToolError(f"Unsupported object types: {', '.join(unknown)}")
    terms = _tokenize(query)
    if not terms:
        raise ToolError("Query must contain at least one searchable word.")
    warnings: list[str] = []
    store = SemanticStore(path)
    with store.connect() as connection:
        if SemanticStore.get_meta(connection, "schema_version") is None:
            raise ToolError(
                "The semantic index is not initialized. Run "
                "gramps_semantic_index with full=true."
            )
        fts_enabled = SemanticStore.fts_enabled(connection)
        embedding_count = SemanticStore.embedding_count(connection)
        stored_fingerprint = SemanticStore.get_meta(
            connection, "embedding_fingerprint"
        )
        last_indexed_at = SemanticStore.get_meta(connection, "last_indexed_at")
        candidate_limit = max(limit * 5, 50)
        lexical: list[dict[str, Any]] = []
        used_fallback = False
        if mode in {"lexical", "hybrid"}:
            lexical, used_fallback = SemanticStore.lexical_search(
                connection,
                terms,
                selected,
                candidate_limit,
                use_fts=fts_enabled,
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
                query_vector = (await _post_embeddings(config, [query]))[0]
                semantic = SemanticStore.vector_candidates(
                    connection,
                    query_vector,
                    stored_fingerprint or "",
                    selected,
                    candidate_limit,
                )
                semantic_used = True

    if used_fallback:
        warnings.append(
            "FTS5 is unavailable; lexical search used the LIKE fallback."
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
            rowid, {"rowid": rowid, "lexical_score": None, "semantic_score": None}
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
    with store.connect() as connection:
        rows = SemanticStore.fetch_rows(connection, rowids)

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
        "last_indexed_at": (
            _iso_timestamp(float(last_indexed_at)) if last_indexed_at else None
        ),
        "warnings": warnings,
        "results": results,
    }


async def gramps_semantic_index_status(ctx: Context) -> dict[str, Any]:
    """Report semantic index location, size, counts, freshness, and embeddings."""

    config = settings(ctx)
    path = config.semantic_index_path
    result: dict[str, Any] = {
        "index_path": str(path),
        "exists": path.is_file(),
        "embeddings_configured": config.embeddings_configured,
        "embedding_model": config.embedding_model,
        "embedding_api_url": config.embedding_api_url,
        "embedding_config_warning": config.embedding_config_warning,
        "max_objects": config.semantic_max_objects,
        "max_index_chars": config.semantic_max_index_chars,
        "max_embeddings": config.semantic_max_embeddings,
    }
    if not path.is_file():
        return result
    stat = path.stat()
    result["size_bytes"] = stat.st_size
    result["modified_at"] = _iso_timestamp(stat.st_mtime)
    store = SemanticStore(path)
    with store.connect() as connection:
        result["schema_version"] = SemanticStore.get_meta(
            connection, "schema_version"
        )
        result["fts_enabled"] = SemanticStore.fts_enabled(connection)
        result["counts_by_type"] = SemanticStore.counts_by_type(connection)
        result["total_documents"] = SemanticStore.document_count(connection)
        result["total_chars"] = SemanticStore.total_chars(connection)
        result["total_embeddings"] = SemanticStore.embedding_count(connection)
        result["embedding_model"] = SemanticStore.get_meta(
            connection, "embedding_model"
        )
        result["source_api_url"] = SemanticStore.get_meta(
            connection, "source_api_url"
        )
        result["index_complete"] = (
            SemanticStore.get_meta(connection, "index_complete") == "1"
        )
        for key in ("last_indexed_at", "last_full_at", "last_incremental_at"):
            raw = SemanticStore.get_meta(connection, key)
            result[key] = _iso_timestamp(float(raw)) if raw else None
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
    return result


SEMANTIC_TOOLS = [
    gramps_semantic_index,
    gramps_semantic_search,
    gramps_semantic_index_status,
]
from __future__ import annotations

import json
import math
import os
import sqlite3
import struct
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Sequence

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS metadata (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS documents (
    rowid                 INTEGER PRIMARY KEY,
    object_type           TEXT NOT NULL,
    handle                TEXT NOT NULL,
    gramps_id             TEXT,
    title                 TEXT NOT NULL,
    body                  TEXT NOT NULL,
    content_hash          TEXT NOT NULL,
    private               INTEGER NOT NULL DEFAULT 0,
    citations_json        TEXT NOT NULL DEFAULT '{"count":0,"items":[]}',
    extra_json            TEXT NOT NULL DEFAULT '{}',
    embedding             BLOB,
    embedding_model       TEXT,
    embedding_fingerprint TEXT,
    embedding_dim         INTEGER,
    updated_at            REAL NOT NULL,
    UNIQUE (object_type, handle)
);

CREATE INDEX IF NOT EXISTS documents_type_idx
    ON documents(object_type);

CREATE INDEX IF NOT EXISTS documents_embedding_idx
    ON documents(embedding_fingerprint, object_type)
    WHERE embedding IS NOT NULL;
"""

FTS_SCHEMA = """
CREATE VIRTUAL TABLE documents_fts USING fts5(
    title,
    body,
    content='documents',
    content_rowid='rowid',
    tokenize='unicode61 remove_diacritics 2'
);

CREATE TRIGGER IF NOT EXISTS documents_ai AFTER INSERT ON documents BEGIN
    INSERT INTO documents_fts(rowid, title, body)
    VALUES (new.rowid, new.title, new.body);
END;

CREATE TRIGGER IF NOT EXISTS documents_ad AFTER DELETE ON documents BEGIN
    INSERT INTO documents_fts(documents_fts, rowid, title, body)
    VALUES ('delete', old.rowid, old.title, old.body);
END;

CREATE TRIGGER IF NOT EXISTS documents_au AFTER UPDATE OF title, body ON documents BEGIN
    INSERT INTO documents_fts(documents_fts, rowid, title, body)
    VALUES ('delete', old.rowid, old.title, old.body);
    INSERT INTO documents_fts(rowid, title, body)
    VALUES (new.rowid, new.title, new.body);
END;
"""


def _secure_file(path: Path) -> None:
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


class SemanticStore:
    """SQLite storage for the local semantic index."""

    def __init__(self, path: Path):
        self.path = Path(path)

    def exists(self) -> bool:
        return self.path.is_file()

    @contextmanager
    def connect(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        if write:
            self.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            connection = sqlite3.connect(self.path, timeout=30)
            _secure_file(self.path)
        else:
            uri = f"file:{self.path}?mode=ro"
            connection = sqlite3.connect(uri, uri=True, timeout=30)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA busy_timeout = 30000")
            if write:
                connection.execute("PRAGMA journal_mode = DELETE")
                connection.execute("PRAGMA synchronous = NORMAL")
            else:
                connection.execute("PRAGMA query_only = ON")
            yield connection
            if write:
                connection.commit()
        except Exception:
            if write:
                connection.rollback()
            raise
        finally:
            connection.close()
            if write and self.path.exists():
                _secure_file(self.path)

    @staticmethod
    def initialize(connection: sqlite3.Connection) -> bool:
        connection.executescript(SCHEMA)
        fts_enabled = True
        try:
            connection.executescript(FTS_SCHEMA)
        except sqlite3.Error:
            fts_enabled = False
        connection.execute(
            "INSERT OR REPLACE INTO metadata(key, value) VALUES('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )
        connection.execute(
            "INSERT OR REPLACE INTO metadata(key, value) VALUES('fts_enabled', ?)",
            ("1" if fts_enabled else "0",),
        )
        return fts_enabled

    @staticmethod
    def get_meta(connection: sqlite3.Connection, key: str) -> str | None:
        row = connection.execute(
            "SELECT value FROM metadata WHERE key = ?", (key,)
        ).fetchone()
        return row["value"] if row else None

    @staticmethod
    def set_meta(connection: sqlite3.Connection, key: str, value: Any) -> None:
        connection.execute(
            "INSERT OR REPLACE INTO metadata(key, value) VALUES(?, ?)",
            (key, str(value)),
        )

    @staticmethod
    def get_document(connection: sqlite3.Connection, object_type: str, handle: str):
        return connection.execute(
            "SELECT * FROM documents WHERE object_type = ? AND handle = ?",
            (object_type, handle),
        ).fetchone()

    @staticmethod
    def insert_document(connection: sqlite3.Connection, doc: dict[str, Any]) -> int:
        cursor = connection.execute(
            """
            INSERT INTO documents(
                object_type, handle, gramps_id, title, body, content_hash,
                private, citations_json, extra_json, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                doc["object_type"],
                doc["handle"],
                doc.get("gramps_id"),
                doc["title"],
                doc["body"],
                doc["content_hash"],
                1 if doc.get("private") else 0,
                json.dumps(doc.get("citations") or {"count": 0, "items": []}),
                json.dumps(doc.get("extra") or {}, ensure_ascii=False),
                doc["updated_at"],
            ),
        )
        return int(cursor.lastrowid or 0)

    @staticmethod
    def update_document(
        connection: sqlite3.Connection,
        rowid: int,
        doc: dict[str, Any],
        *,
        clear_embedding: bool,
    ) -> None:
        if clear_embedding:
            connection.execute(
                """
                UPDATE documents SET
                    gramps_id = ?, title = ?, body = ?, content_hash = ?,
                    private = ?, citations_json = ?, extra_json = ?,
                    embedding = NULL, embedding_model = NULL,
                    embedding_fingerprint = NULL, embedding_dim = NULL,
                    updated_at = ?
                WHERE rowid = ?
                """,
                (
                    doc.get("gramps_id"),
                    doc["title"],
                    doc["body"],
                    doc["content_hash"],
                    1 if doc.get("private") else 0,
                    json.dumps(doc.get("citations") or {"count": 0, "items": []}),
                    json.dumps(doc.get("extra") or {}, ensure_ascii=False),
                    doc["updated_at"],
                    rowid,
                ),
            )
        else:
            connection.execute(
                """
                UPDATE documents SET
                    gramps_id = ?, title = ?, body = ?, content_hash = ?,
                    private = ?, citations_json = ?, extra_json = ?,
                    updated_at = ?
                WHERE rowid = ?
                """,
                (
                    doc.get("gramps_id"),
                    doc["title"],
                    doc["body"],
                    doc["content_hash"],
                    1 if doc.get("private") else 0,
                    json.dumps(doc.get("citations") or {"count": 0, "items": []}),
                    json.dumps(doc.get("extra") or {}, ensure_ascii=False),
                    doc["updated_at"],
                    rowid,
                ),
            )

    @staticmethod
    def update_citations(
        connection: sqlite3.Connection,
        rowid: int,
        citations: dict[str, Any],
    ) -> None:
        connection.execute(
            "UPDATE documents SET citations_json = ? WHERE rowid = ?",
            (json.dumps(citations, ensure_ascii=False), rowid),
        )

    @staticmethod
    def update_embedding(
        connection: sqlite3.Connection,
        rowid: int,
        vector: bytes,
        *,
        model: str,
        fingerprint: str,
        dim: int,
    ) -> None:
        connection.execute(
            """
            UPDATE documents SET
                embedding = ?, embedding_model = ?,
                embedding_fingerprint = ?, embedding_dim = ?
            WHERE rowid = ?
            """,
            (vector, model, fingerprint, dim, rowid),
        )

    @staticmethod
    def clear_embeddings_not_matching(
        connection: sqlite3.Connection, fingerprint: str
    ) -> int:
        cursor = connection.execute(
            """
            UPDATE documents SET
                embedding = NULL, embedding_model = NULL,
                embedding_fingerprint = NULL, embedding_dim = NULL
            WHERE embedding IS NOT NULL AND embedding_fingerprint != ?
            """,
            (fingerprint,),
        )
        return cursor.rowcount

    @staticmethod
    def create_seen_table(connection: sqlite3.Connection) -> None:
        connection.execute(
            "CREATE TEMP TABLE IF NOT EXISTS seen_handles ("
            "object_type TEXT NOT NULL, handle TEXT NOT NULL, "
            "PRIMARY KEY (object_type, handle))"
        )

    @staticmethod
    def mark_seen(
        connection: sqlite3.Connection, object_type: str, handle: str
    ) -> None:
        connection.execute(
            "INSERT OR IGNORE INTO seen_handles(object_type, handle) VALUES(?, ?)",
            (object_type, handle),
        )

    @staticmethod
    def delete_missing(
        connection: sqlite3.Connection, object_type: str
    ) -> int:
        cursor = connection.execute(
            """
            DELETE FROM documents
            WHERE object_type = ?
              AND NOT EXISTS (
                  SELECT 1 FROM seen_handles
                  WHERE seen_handles.object_type = documents.object_type
                    AND seen_handles.handle = documents.handle
              )
            """,
            (object_type,),
        )
        return cursor.rowcount

    @staticmethod
    def counts_by_type(connection: sqlite3.Connection) -> dict[str, int]:
        rows = connection.execute(
            "SELECT object_type, COUNT(*) AS count FROM documents GROUP BY object_type"
        ).fetchall()
        return {row["object_type"]: int(row["count"]) for row in rows}

    @staticmethod
    def document_count(connection: sqlite3.Connection) -> int:
        row = connection.execute("SELECT COUNT(*) AS count FROM documents").fetchone()
        return int(row["count"])

    @staticmethod
    def embedding_count(connection: sqlite3.Connection) -> int:
        row = connection.execute(
            "SELECT COUNT(*) AS count FROM documents WHERE embedding IS NOT NULL"
        ).fetchone()
        return int(row["count"])

    @staticmethod
    def total_chars(connection: sqlite3.Connection) -> int:
        row = connection.execute(
            "SELECT COALESCE(SUM(LENGTH(title) + LENGTH(body)), 0) AS total "
            "FROM documents"
        ).fetchone()
        return int(row["total"])

    @staticmethod
    def fts_enabled(connection: sqlite3.Connection) -> bool:
        return SemanticStore.get_meta(connection, "fts_enabled") == "1"

    @staticmethod
    def lexical_search(
        connection: sqlite3.Connection,
        terms: Sequence[str],
        object_types: Sequence[str],
        limit: int,
        *,
        use_fts: bool,
    ) -> tuple[list[dict[str, Any]], bool]:
        """Return lexical candidates and whether the LIKE fallback was used."""

        if not terms:
            return [], False
        placeholders = ",".join("?" for _ in object_types)
        type_params = list(object_types)
        if use_fts:
            match = " OR ".join(f'"{term}"' for term in terms)
            try:
                rows = connection.execute(
                    f"""
                    SELECT d.rowid, d.object_type, d.handle,
                           bm25(documents_fts, 5.0, 1.0) AS rank
                    FROM documents_fts
                    JOIN documents d ON d.rowid = documents_fts.rowid
                    WHERE documents_fts MATCH ?
                      AND d.object_type IN ({placeholders})
                    ORDER BY rank
                    LIMIT ?
                    """,
                    [match, *type_params, limit],
                ).fetchall()
                return [
                    {
                        "rowid": int(row["rowid"]),
                        "object_type": row["object_type"],
                        "handle": row["handle"],
                        "raw_score": -float(row["rank"]),
                    }
                    for row in rows
                ], False
            except sqlite3.Error:
                pass

        # LIKE fallback. Escape LIKE wildcards, then score occurrences in Python.
        escaped = []
        for term in terms:
            escaped.append(
                term.replace("!", "!!").replace("%", "!%").replace("_", "!_")
            )
        clauses = " OR ".join(
            "(title LIKE ? ESCAPE '!' OR body LIKE ? ESCAPE '!')"
            for _ in escaped
        )
        params: list[Any] = []
        for term in escaped:
            params.extend([f"%{term}%", f"%{term}%"])
        rows = connection.execute(
            f"""
            SELECT rowid, object_type, handle, title, body
            FROM documents
            WHERE ({clauses}) AND object_type IN ({placeholders})
            LIMIT ?
            """,
            [*params, *type_params, max(limit * 5, limit)],
        ).fetchall()
        scored = []
        for row in rows:
            title = row["title"].lower()
            body = row["body"].lower()
            score = 0.0
            for term in terms:
                lowered = term.lower()
                score += 5.0 * title.count(lowered) + body.count(lowered)
            if score > 0:
                scored.append(
                    {
                        "rowid": int(row["rowid"]),
                        "object_type": row["object_type"],
                        "handle": row["handle"],
                        "raw_score": score,
                    }
                )
        scored.sort(key=lambda item: item["raw_score"], reverse=True)
        return scored[:limit], True

    @staticmethod
    def vector_candidates(
        connection: sqlite3.Connection,
        query_vector: Sequence[float],
        fingerprint: str,
        object_types: Sequence[str],
        limit: int,
    ) -> list[dict[str, Any]]:
        import heapq

        placeholders = ",".join("?" for _ in object_types)
        cursor = connection.execute(
            f"""
            SELECT rowid, object_type, handle, embedding, embedding_dim
            FROM documents
            WHERE embedding IS NOT NULL
              AND embedding_fingerprint = ?
              AND object_type IN ({placeholders})
            """,
            [fingerprint, *object_types],
        )
        heap: list[tuple[float, int, dict[str, Any]]] = []
        dimension = len(query_vector)
        while True:
            rows = cursor.fetchmany(500)
            if not rows:
                break
            for row in rows:
                if int(row["embedding_dim"] or 0) != dimension:
                    continue
                blob = row["embedding"]
                if not blob:
                    continue
                values = struct.unpack(f"<{dimension}f", blob)
                score = sum(a * b for a, b in zip(query_vector, values))
                score = max(-1.0, min(1.0, score))
                item = {
                    "rowid": int(row["rowid"]),
                    "object_type": row["object_type"],
                    "handle": row["handle"],
                    "semantic_score": (score + 1.0) / 2.0,
                }
                entry = (score, int(row["rowid"]), item)
                if len(heap) < limit:
                    heapq.heappush(heap, entry)
                elif entry[0] > heap[0][0]:
                    heapq.heapreplace(heap, entry)
        return [
            item
            for _score, _rowid, item in sorted(
                heap, key=lambda entry: entry[0], reverse=True
            )
        ]

    @staticmethod
    def fetch_rows(
        connection: sqlite3.Connection, rowids: Sequence[int]
    ) -> dict[int, dict[str, Any]]:
        if not rowids:
            return {}
        placeholders = ",".join("?" for _ in rowids)
        rows = connection.execute(
            f"SELECT * FROM documents WHERE rowid IN ({placeholders})",
            list(rowids),
        ).fetchall()
        return {int(row["rowid"]): dict(row) for row in rows}

    @staticmethod
    def clear_all_embeddings(connection: sqlite3.Connection) -> None:
        connection.execute(
            """
            UPDATE documents SET
                embedding = NULL, embedding_model = NULL,
                embedding_fingerprint = NULL, embedding_dim = NULL
            """
        )


def normalize_vector(values: Sequence[float]) -> list[float] | None:
    norm = math.sqrt(sum(value * value for value in values))
    if norm == 0:
        return None
    return [value / norm for value in values]
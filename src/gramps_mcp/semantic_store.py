from __future__ import annotations

import json
import math
import os
import sqlite3
import sys
from array import array
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Sequence

SCHEMA_VERSION = 2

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
    embedding_input_hash  TEXT,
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

FTS_TABLE_SCHEMA = """
CREATE VIRTUAL TABLE IF NOT EXISTS documents_fts USING fts5(
    title,
    body,
    content='documents',
    content_rowid='rowid',
    tokenize='unicode61 remove_diacritics 2'
);
"""

FTS_TRIGGER_SCHEMA = """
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

FTS_TRIGGER_NAMES = ("documents_ai", "documents_ad", "documents_au")


class SemanticIndexError(RuntimeError):
    """Base class for an index that cannot be used safely."""


class InvalidIndexError(SemanticIndexError):
    """The file is empty, corrupt, or is not a semantic index."""


class SchemaVersionError(SemanticIndexError):
    """The index schema is older or newer than this server supports."""

    def __init__(self, found: str | None):
        self.found = found
        super().__init__(
            f"Semantic index schema version {found or 'unknown'} is not "
            f"supported (expected {SCHEMA_VERSION})."
        )


def _secure_file(path: Path) -> None:
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _placeholders(values: Sequence[Any]) -> str:
    return ",".join("?" for _ in values)


class SemanticStore:
    """SQLite storage for the local semantic index."""

    def __init__(self, path: Path):
        self.path = Path(path)

    def exists(self) -> bool:
        from .identity import confine_tenant_path

        return confine_tenant_path(self.path).is_file()

    @contextmanager
    def connect(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        from .identity import confine_tenant_path

        confined = confine_tenant_path(self.path)
        if write:
            confined.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            connection = sqlite3.connect(confined, timeout=30)
            _secure_file(confined)
        else:
            # Path.as_uri() percent-escapes ?, #, %, spaces, and non-ASCII
            # characters, all of which have meaning in a SQLite URI filename.
            uri = f"{confined.expanduser().resolve().as_uri()}?mode=ro"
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
            if write and confined.exists():
                _secure_file(confined)

    @staticmethod
    def _table_exists(connection: sqlite3.Connection, name: str) -> bool:
        row = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (name,),
        ).fetchone()
        return row is not None

    @staticmethod
    def _trigger_names(connection: sqlite3.Connection) -> set[str]:
        rows = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'trigger' "
            "AND name IN (?, ?, ?)",
            FTS_TRIGGER_NAMES,
        ).fetchall()
        return {str(row[0]) for row in rows}

    @staticmethod
    def _drop_fts_triggers(connection: sqlite3.Connection) -> None:
        for trigger in FTS_TRIGGER_NAMES:
            try:
                connection.execute(f"DROP TRIGGER IF EXISTS {trigger}")
            except sqlite3.Error:
                pass

    @staticmethod
    def drop_fts_triggers(connection: sqlite3.Connection) -> None:
        """Drop FTS maintenance triggers for a bulk index load."""

        SemanticStore._drop_fts_triggers(connection)

    @staticmethod
    def rebuild_fts(connection: sqlite3.Connection) -> bool:
        """Rebuild FTS once after a bulk load and restore its triggers."""

        try:
            connection.execute(
                "INSERT INTO documents_fts(documents_fts) VALUES('rebuild')"
            )
        except sqlite3.Error:
            SemanticStore._drop_fts_triggers(connection)
            connection.execute(
                "INSERT OR REPLACE INTO metadata(key, value) VALUES('fts_enabled', '0')"
            )
            return False
        try:
            connection.executescript(FTS_TRIGGER_SCHEMA)
        except sqlite3.Error:
            SemanticStore._drop_fts_triggers(connection)
            connection.execute(
                "INSERT OR REPLACE INTO metadata(key, value) VALUES('fts_enabled', '0')"
            )
            return False
        enabled = SemanticStore.fts_usable(connection)
        if not enabled:
            SemanticStore._drop_fts_triggers(connection)
        connection.execute(
            "INSERT OR REPLACE INTO metadata(key, value) VALUES('fts_enabled', ?)",
            ("1" if enabled else "0",),
        )
        return enabled

    @staticmethod
    def fts_usable(connection: sqlite3.Connection) -> bool:
        """Return whether FTS and all maintenance triggers really exist."""

        try:
            connection.execute(
                "SELECT rowid, title, body FROM documents_fts LIMIT 0"
            ).fetchall()
        except sqlite3.Error:
            return False
        return SemanticStore._trigger_names(connection) == set(FTS_TRIGGER_NAMES)

    @staticmethod
    def initialize(connection: sqlite3.Connection) -> bool:
        """Create or validate the schema and return actual FTS usability.

        An existing index with a different schema version is never migrated
        implicitly; callers must build a fresh index with ``full=true``.
        """

        connection.row_factory = sqlite3.Row
        try:
            row = connection.execute(
                "SELECT value FROM metadata WHERE key = 'schema_version'"
            ).fetchone()
            existing_version = str(row[0]) if row else None
        except sqlite3.Error:
            existing_version = None
            try:
                connection.execute("SELECT count(*) FROM sqlite_master").fetchone()
            except sqlite3.Error as exc:
                raise InvalidIndexError(
                    "The semantic index is corrupt or is not a SQLite database."
                ) from exc
        if existing_version is not None and existing_version != str(SCHEMA_VERSION):
            raise SchemaVersionError(existing_version)
        if existing_version == str(SCHEMA_VERSION):
            # Do not let a damaged same-version index fail later with a raw
            # KeyError/IndexError from a missing column.
            SemanticStore.validate(connection)

        connection.executescript(SCHEMA)
        fts_table_existed = SemanticStore._table_exists(connection, "documents_fts")
        triggers_existed = SemanticStore._trigger_names(connection) == set(
            FTS_TRIGGER_NAMES
        )
        fts_error = False
        try:
            connection.executescript(FTS_TABLE_SCHEMA)
            connection.executescript(FTS_TRIGGER_SCHEMA)
        except sqlite3.Error:
            fts_error = True
            # A partially installed FTS schema must not make ordinary document
            # writes fail. Search will use the LIKE fallback instead.
            SemanticStore._drop_fts_triggers(connection)

        fts_enabled = not fts_error and SemanticStore.fts_usable(connection)
        if fts_enabled and (not fts_table_existed or not triggers_existed):
            try:
                connection.execute(
                    "INSERT INTO documents_fts(documents_fts) VALUES('rebuild')"
                )
            except sqlite3.Error:
                fts_enabled = False
        if not fts_enabled:
            # Triggers that reference a missing/unusable FTS table would make
            # every document insert/update fail, so remove them.
            SemanticStore._drop_fts_triggers(connection)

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
    def schema_version(connection: sqlite3.Connection) -> str | None:
        try:
            row = connection.execute(
                "SELECT value FROM metadata WHERE key = 'schema_version'"
            ).fetchone()
        except sqlite3.Error as exc:
            raise InvalidIndexError(
                "The semantic index is empty, corrupt, or not initialized."
            ) from exc
        return str(row[0]) if row else None

    @staticmethod
    def validate(connection: sqlite3.Connection) -> None:
        version = SemanticStore.schema_version(connection)
        if version is None:
            raise InvalidIndexError(
                "The semantic index has no schema version. Run a full rebuild."
            )
        if version != str(SCHEMA_VERSION):
            raise SchemaVersionError(version)
        try:
            columns = {
                str(row[1])
                for row in connection.execute("PRAGMA table_info(documents)")
            }
        except sqlite3.Error as exc:
            raise InvalidIndexError(
                "The semantic index schema could not be read."
            ) from exc
        required = {
            "object_type",
            "handle",
            "gramps_id",
            "title",
            "body",
            "content_hash",
            "private",
            "citations_json",
            "extra_json",
            "embedding",
            "embedding_model",
            "embedding_fingerprint",
            "embedding_input_hash",
            "embedding_dim",
            "updated_at",
        }
        if not required.issubset(columns):
            raise InvalidIndexError(
                "The semantic index schema is incomplete. Run a full rebuild."
            )
        try:
            connection.execute("SELECT rowid FROM documents LIMIT 0").fetchall()
        except sqlite3.Error as exc:
            raise InvalidIndexError(
                "The semantic index documents table is invalid. Run a full rebuild."
            ) from exc

    @staticmethod
    def get_meta(connection: sqlite3.Connection, key: str) -> str | None:
        row = connection.execute(
            "SELECT value FROM metadata WHERE key = ?", (key,)
        ).fetchone()
        return row[0] if row else None

    @staticmethod
    def set_meta(connection: sqlite3.Connection, key: str, value: Any) -> None:
        connection.execute(
            "INSERT OR REPLACE INTO metadata(key, value) VALUES(?, ?)",
            (key, str(value)),
        )

    @staticmethod
    def get_document(
        connection: sqlite3.Connection, object_type: str, handle: str
    ) -> sqlite3.Row | None:
        return connection.execute(
            "SELECT * FROM documents WHERE object_type = ? AND handle = ?",
            (object_type, handle),
        ).fetchone()

    @staticmethod
    def document_metadata(
        connection: sqlite3.Connection, object_type: str
    ) -> list[sqlite3.Row]:
        """Return indexing metadata without loading title/body text."""

        return connection.execute(
            """
            SELECT rowid, handle, content_hash, gramps_id, private,
                   citations_json, extra_json, embedding_input_hash,
                   embedding IS NOT NULL AS has_embedding,
                   LENGTH(title) AS title_len,
                   LENGTH(body) AS body_len
            FROM documents
            WHERE object_type = ?
            """,
            (object_type,),
        ).fetchall()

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
    def insert_documents(
        connection: sqlite3.Connection, docs: Sequence[dict[str, Any]]
    ) -> None:
        if not docs:
            return
        connection.executemany(
            """
            INSERT INTO documents(
                object_type, handle, gramps_id, title, body, content_hash,
                private, citations_json, extra_json, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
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
                )
                for doc in docs
            ],
        )

    @staticmethod
    def update_document(
        connection: sqlite3.Connection,
        rowid: int,
        doc: dict[str, Any],
        *,
        clear_embedding: bool,
        embedding_input_hash: str | None = None,
    ) -> None:
        if clear_embedding:
            connection.execute(
                """
                UPDATE documents SET
                    gramps_id = ?, title = ?, body = ?, content_hash = ?,
                    private = ?, citations_json = ?, extra_json = ?,
                    embedding = NULL, embedding_model = NULL,
                    embedding_fingerprint = NULL, embedding_input_hash = NULL,
                    embedding_dim = NULL, updated_at = ?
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
                    embedding_input_hash = ?, updated_at = ?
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
                    embedding_input_hash,
                    doc["updated_at"],
                    rowid,
                ),
            )

    @staticmethod
    def update_document_metadata(
        connection: sqlite3.Connection,
        rowid: int,
        doc: dict[str, Any],
    ) -> None:
        """Update non-searchable fields without touching FTS title/body."""

        connection.execute(
            """
            UPDATE documents SET
                gramps_id = ?, private = ?, citations_json = ?, extra_json = ?,
                updated_at = ?
            WHERE rowid = ?
            """,
            (
                doc.get("gramps_id"),
                1 if doc.get("private") else 0,
                json.dumps(doc.get("citations") or {"count": 0, "items": []}),
                json.dumps(doc.get("extra") or {}, ensure_ascii=False),
                doc["updated_at"],
                rowid,
            ),
        )

    @staticmethod
    def update_documents(
        connection: sqlite3.Connection, rows: Sequence[dict[str, Any]]
    ) -> None:
        """Batch content updates, splitting embedding-clearing rows."""

        clear_rows = [row for row in rows if row["clear_embedding"]]
        keep_rows = [row for row in rows if not row["clear_embedding"]]
        if clear_rows:
            connection.executemany(
                """
                UPDATE documents SET
                    gramps_id = ?, title = ?, body = ?, content_hash = ?,
                    private = ?, citations_json = ?, extra_json = ?,
                    embedding = NULL, embedding_model = NULL,
                    embedding_fingerprint = NULL, embedding_input_hash = NULL,
                    embedding_dim = NULL, updated_at = ?
                WHERE rowid = ?
                """,
                [
                    (
                        row["doc"].get("gramps_id"),
                        row["doc"]["title"],
                        row["doc"]["body"],
                        row["doc"]["content_hash"],
                        1 if row["doc"].get("private") else 0,
                        json.dumps(
                            row["doc"].get("citations") or {"count": 0, "items": []}
                        ),
                        json.dumps(row["doc"].get("extra") or {}, ensure_ascii=False),
                        row["doc"]["updated_at"],
                        row["rowid"],
                    )
                    for row in clear_rows
                ],
            )
        if keep_rows:
            connection.executemany(
                """
                UPDATE documents SET
                    gramps_id = ?, title = ?, body = ?, content_hash = ?,
                    private = ?, citations_json = ?, extra_json = ?,
                    embedding_input_hash = ?, updated_at = ?
                WHERE rowid = ?
                """,
                [
                    (
                        row["doc"].get("gramps_id"),
                        row["doc"]["title"],
                        row["doc"]["body"],
                        row["doc"]["content_hash"],
                        1 if row["doc"].get("private") else 0,
                        json.dumps(
                            row["doc"].get("citations") or {"count": 0, "items": []}
                        ),
                        json.dumps(row["doc"].get("extra") or {}, ensure_ascii=False),
                        row.get("embedding_input_hash"),
                        row["doc"]["updated_at"],
                        row["rowid"],
                    )
                    for row in keep_rows
                ],
            )

    @staticmethod
    def update_document_metadata_many(
        connection: sqlite3.Connection, rows: Sequence[dict[str, Any]]
    ) -> None:
        if not rows:
            return
        connection.executemany(
            """
            UPDATE documents SET
                gramps_id = ?, private = ?, citations_json = ?, extra_json = ?,
                updated_at = ?
            WHERE rowid = ?
            """,
            [
                (
                    row["doc"].get("gramps_id"),
                    1 if row["doc"].get("private") else 0,
                    json.dumps(
                        row["doc"].get("citations") or {"count": 0, "items": []}
                    ),
                    json.dumps(row["doc"].get("extra") or {}, ensure_ascii=False),
                    row["doc"]["updated_at"],
                    row["rowid"],
                )
                for row in rows
            ],
        )

    @staticmethod
    def update_embeddings(
        connection: sqlite3.Connection, rows: Sequence[dict[str, Any]]
    ) -> None:
        if not rows:
            return
        connection.executemany(
            """
            UPDATE documents SET
                embedding = ?, embedding_model = ?, embedding_fingerprint = ?,
                embedding_input_hash = ?, embedding_dim = ?
            WHERE rowid = ?
            """,
            [
                (
                    row["vector"],
                    row["model"],
                    row["fingerprint"],
                    row.get("input_hash"),
                    row["dim"],
                    row["rowid"],
                )
                for row in rows
            ],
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
        input_hash: str | None = None,
    ) -> None:
        connection.execute(
            """
            UPDATE documents SET
                embedding = ?, embedding_model = ?, embedding_fingerprint = ?,
                embedding_input_hash = ?, embedding_dim = ?
            WHERE rowid = ?
            """,
            (vector, model, fingerprint, input_hash, dim, rowid),
        )

    @staticmethod
    def clear_embeddings_not_matching(
        connection: sqlite3.Connection, fingerprint: str
    ) -> int:
        cursor = connection.execute(
            """
            UPDATE documents SET
                embedding = NULL, embedding_model = NULL,
                embedding_fingerprint = NULL, embedding_input_hash = NULL,
                embedding_dim = NULL
            WHERE embedding IS NOT NULL
              AND (embedding_fingerprint IS NULL
                   OR embedding_fingerprint != ?)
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
        connection.execute("DELETE FROM seen_handles")

    @staticmethod
    def mark_seen(
        connection: sqlite3.Connection, object_type: str, handle: str
    ) -> None:
        connection.execute(
            "INSERT OR IGNORE INTO seen_handles(object_type, handle) VALUES(?, ?)",
            (object_type, handle),
        )

    @staticmethod
    def mark_seen_many(
        connection: sqlite3.Connection, rows: Sequence[tuple[str, str]]
    ) -> None:
        connection.executemany(
            "INSERT OR IGNORE INTO seen_handles(object_type, handle) VALUES(?, ?)",
            rows,
        )

    @staticmethod
    def handles_for_type(
        connection: sqlite3.Connection, object_type: str
    ) -> set[str]:
        rows = connection.execute(
            "SELECT handle FROM documents WHERE object_type = ?",
            (object_type,),
        ).fetchall()
        return {str(row["handle"]) for row in rows}

    @staticmethod
    def delete_handles(
        connection: sqlite3.Connection,
        object_type: str,
        handles: Sequence[str],
    ) -> int:
        """Delete explicit stale handles with one statement per chunk."""

        deleted = 0
        ordered = list(dict.fromkeys(handles))
        for start in range(0, len(ordered), 500):
            chunk = ordered[start : start + 500]
            if not chunk:
                continue
            placeholders = _placeholders(chunk)
            cursor = connection.execute(
                "DELETE FROM documents WHERE object_type = ? "
                f"AND handle IN ({placeholders})",
                [object_type, *chunk],
            )
            deleted += cursor.rowcount
        return deleted

    @staticmethod
    def delete_missing(connection: sqlite3.Connection, object_type: str) -> int:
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
    def delete_private(connection: sqlite3.Connection) -> int:
        cursor = connection.execute("DELETE FROM documents WHERE private = 1")
        return cursor.rowcount

    @staticmethod
    def counts_by_type(
        connection: sqlite3.Connection, *, include_private: bool = True
    ) -> dict[str, int]:
        clause = "" if include_private else "WHERE private = 0"
        rows = connection.execute(
            "SELECT object_type, COUNT(*) AS count FROM documents "
            f"{clause} GROUP BY object_type"
        ).fetchall()
        return {row["object_type"]: int(row["count"]) for row in rows}

    @staticmethod
    def document_count(
        connection: sqlite3.Connection, *, include_private: bool = True
    ) -> int:
        clause = "" if include_private else "WHERE private = 0"
        row = connection.execute(
            f"SELECT COUNT(*) AS count FROM documents {clause}"
        ).fetchone()
        return int(row["count"])

    @staticmethod
    def embedding_count(
        connection: sqlite3.Connection, *, include_private: bool = True
    ) -> int:
        clause = "" if include_private else "AND private = 0"
        row = connection.execute(
            "SELECT COUNT(*) AS count FROM documents "
            f"WHERE embedding IS NOT NULL {clause}"
        ).fetchone()
        return int(row["count"])

    @staticmethod
    def embedding_pending_count(
        connection: sqlite3.Connection, *, include_private: bool = True
    ) -> int:
        clause = "" if include_private else "AND private = 0"
        row = connection.execute(
            f"SELECT COUNT(*) AS count FROM documents WHERE embedding IS NULL {clause}"
        ).fetchone()
        return int(row["count"])

    @staticmethod
    def embedding_batch(
        connection: sqlite3.Connection,
        *,
        after_rowid: int,
        limit: int,
        include_private: bool = True,
    ) -> list[sqlite3.Row]:
        """Fetch a bounded batch of rows needing embeddings.

        Only this batch's text is loaded into Python; rowids are the queue.
        """

        if limit <= 0:
            return []
        clause = "" if include_private else "AND private = 0"
        return connection.execute(
            "SELECT rowid, title, body FROM documents "
            f"WHERE embedding IS NULL AND rowid > ? {clause} "
            "ORDER BY rowid LIMIT ?",
            (after_rowid, limit),
        ).fetchall()

    @staticmethod
    def total_chars(
        connection: sqlite3.Connection, *, include_private: bool = True
    ) -> int:
        clause = "" if include_private else "WHERE private = 0"
        row = connection.execute(
            "SELECT COALESCE(SUM(LENGTH(title) + LENGTH(body)), 0) AS total "
            f"FROM documents {clause}"
        ).fetchone()
        return int(row["total"])

    @staticmethod
    def fts_enabled(connection: sqlite3.Connection) -> bool:
        return SemanticStore.fts_usable(connection)

    @staticmethod
    def lexical_search(
        connection: sqlite3.Connection,
        terms: Sequence[str],
        object_types: Sequence[str],
        limit: int,
        *,
        use_fts: bool,
        include_private: bool = True,
    ) -> tuple[list[dict[str, Any]], bool]:
        """Return lexical candidates and whether the LIKE fallback was used."""

        if not terms:
            return [], False
        placeholders = _placeholders(object_types)
        type_params = list(object_types)
        private_fts = "" if include_private else "AND d.private = 0"
        private_like = "" if include_private else "AND private = 0"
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
                      {private_fts}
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
            "(title LIKE ? ESCAPE '!' OR body LIKE ? ESCAPE '!')" for _ in escaped
        )
        params: list[Any] = []
        for term in escaped:
            params.extend([f"%{term}%", f"%{term}%"])
        rows = connection.execute(
            f"""
            SELECT rowid, object_type, handle, title, body
            FROM documents
            WHERE ({clauses}) AND object_type IN ({placeholders})
              {private_like}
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
        *,
        include_private: bool = True,
    ) -> list[dict[str, Any]]:
        import heapq

        placeholders = _placeholders(object_types)
        private_clause = "" if include_private else "AND private = 0"
        dimension = len(query_vector)
        cursor = connection.execute(
            f"""
            SELECT rowid, object_type, handle, embedding, embedding_dim
            FROM documents
            WHERE embedding IS NOT NULL
              AND embedding_fingerprint = ?
              AND embedding_dim = ?
              AND object_type IN ({placeholders})
              {private_clause}
            """,
            [fingerprint, dimension, *object_types],
        )
        heap: list[tuple[float, int, dict[str, Any]]] = []
        while True:
            rows = cursor.fetchmany(1000)
            if not rows:
                break
            for row in rows:
                blob = row["embedding"]
                if not blob or len(blob) != dimension * 4:
                    continue
                if sys.byteorder == "little":
                    values = memoryview(blob).cast("f")
                else:  # pragma: no cover - big-endian hosts
                    converted = array("f")
                    converted.frombytes(blob)
                    converted.byteswap()
                    values = memoryview(converted)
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
        placeholders = _placeholders(rowids)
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
                embedding_fingerprint = NULL, embedding_input_hash = NULL,
                embedding_dim = NULL
            WHERE embedding IS NOT NULL
            """
        )


def normalize_vector(values: Sequence[float]) -> list[float] | None:
    norm = math.sqrt(sum(value * value for value in values))
    if norm == 0 or not math.isfinite(norm):
        return None
    return [value / norm for value in values]

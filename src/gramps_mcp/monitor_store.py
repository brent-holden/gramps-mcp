from __future__ import annotations

import json
import os
import secrets
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Sequence

MONITOR_SCHEMA_VERSION = 1
DELIVERY_LEASE_SECONDS = 15 * 60

SCHEMA = """
CREATE TABLE IF NOT EXISTS metadata (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS subscriptions (
    id                 TEXT PRIMARY KEY,
    name               TEXT NOT NULL,
    enabled            INTEGER NOT NULL DEFAULT 1,
    filter_json        TEXT NOT NULL,
    transaction_cursor INTEGER NOT NULL DEFAULT 0,
    read_cursor        INTEGER NOT NULL DEFAULT 0,
    webhook_url        TEXT,
    webhook_secret     TEXT,
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL,
    last_polled_at     TEXT,
    last_event_at      TEXT,
    last_error         TEXT
);

CREATE TABLE IF NOT EXISTS events (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id        TEXT NOT NULL UNIQUE,
    subscription_id TEXT NOT NULL,
    dedupe_key      TEXT NOT NULL,
    kind            TEXT NOT NULL,
    transaction_id  INTEGER,
    object_type     TEXT,
    object_handle   TEXT,
    change_type     TEXT,
    payload_json    TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    UNIQUE (subscription_id, dedupe_key)
);

CREATE INDEX IF NOT EXISTS events_subscription_idx
    ON events(subscription_id, id);
CREATE INDEX IF NOT EXISTS events_transaction_idx
    ON events(subscription_id, transaction_id);

CREATE TABLE IF NOT EXISTS task_state (
    task_id    TEXT PRIMARY KEY,
    status     TEXT,
    state_json TEXT,
    user_name  TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS deliveries (
    id              TEXT PRIMARY KEY,
    subscription_id TEXT NOT NULL,
    event_id        TEXT NOT NULL,
    status          TEXT NOT NULL,
    attempts        INTEGER NOT NULL DEFAULT 0,
    next_attempt_at REAL,
    last_error      TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    delivered_at    TEXT
);

CREATE INDEX IF NOT EXISTS deliveries_due_idx
    ON deliveries(status, next_attempt_at);
CREATE INDEX IF NOT EXISTS deliveries_subscription_idx
    ON deliveries(subscription_id, created_at);
"""

_UNSET = object()


class MonitorStoreError(RuntimeError):
    """Base class for monitor storage failures."""


class TreeIdentityUnresolvedError(MonitorStoreError):
    """The current Gramps tree could not be identified safely."""


class TreeIdentityError(MonitorStoreError):
    """The monitor database belongs to a different Gramps tree."""

    def __init__(self, stored: str, current: str):
        self.stored = stored
        self.current = current
        super().__init__(
            f"Monitor database belongs to tree {stored!r}, not the current "
            f"tree {current!r}. Refusing to mix monitoring state between trees."
        )


class SchemaVersionError(MonitorStoreError):
    """The monitor database schema is not supported by this server."""

    def __init__(self, found: str | None):
        self.found = found
        super().__init__(
            f"Monitor database schema version {found or 'unknown'} is not "
            f"supported (expected {MONITOR_SCHEMA_VERSION})."
        )


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _secure_file(path: Path) -> None:
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def new_subscription_id() -> str:
    return f"chg_{secrets.token_hex(8)}"


def new_event_id() -> str:
    return f"evt_{secrets.token_hex(8)}"


def new_delivery_id() -> str:
    return f"dlv_{secrets.token_hex(8)}"


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _decode(value: str | None, default: Any = None) -> Any:
    if not value:
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def _epoch(value: Any) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


class MonitorStore:
    """Tree-scoped SQLite storage for change monitoring state."""

    def __init__(self, path: Path):
        self.path = Path(path).expanduser()
        self._closed = False

    def exists(self) -> bool:
        from .identity import confine_tenant_path

        return confine_tenant_path(self.path).is_file()

    def close(self) -> None:
        # Connections are short-lived; closing marks the store unusable.
        self._closed = True

    @contextmanager
    def connect(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        if self._closed:
            raise MonitorStoreError("The monitor store is closed")
        from .identity import confine_tenant_path

        confined = confine_tenant_path(self.path)
        if write:
            confined.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            connection = sqlite3.connect(confined, timeout=30)
            _secure_file(confined)
        else:
            if not confined.is_file():
                raise FileNotFoundError(confined)
            uri = f"{confined.resolve().as_uri()}?mode=ro"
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

    # -- metadata ---------------------------------------------------------

    @staticmethod
    def get_meta(connection: sqlite3.Connection, key: str) -> str | None:
        try:
            row = connection.execute(
                "SELECT value FROM metadata WHERE key = ?", (key,)
            ).fetchone()
        except sqlite3.Error:
            return None
        return str(row[0]) if row else None

    @staticmethod
    def set_meta(connection: sqlite3.Connection, key: str, value: str) -> None:
        connection.execute(
            "INSERT OR REPLACE INTO metadata(key, value) VALUES(?, ?)",
            (key, value),
        )

    def initialize(self, tree_id: str) -> None:
        """Create or validate the schema and bind it to ``tree_id``."""

        if not tree_id:
            raise ValueError("A tree ID is required for the monitor store")
        with self.connect(write=True) as connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS metadata ("
                "key TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )
            existing_version = self.get_meta(connection, "schema_version")
            if existing_version is not None and existing_version != str(
                MONITOR_SCHEMA_VERSION
            ):
                raise SchemaVersionError(existing_version)
            existing_tree = self.get_meta(connection, "tree_id")
            if existing_tree is not None and existing_tree != tree_id:
                raise TreeIdentityError(existing_tree, tree_id)
            connection.executescript(SCHEMA)
            if existing_tree is None:
                self.set_meta(connection, "tree_id", tree_id)
            self.set_meta(
                connection, "schema_version", str(MONITOR_SCHEMA_VERSION)
            )
            if self.get_meta(connection, "created_at") is None:
                self.set_meta(connection, "created_at", _now())

    def tree_id(self) -> str | None:
        with self.connect() as connection:
            return self.get_meta(connection, "tree_id")

    # -- subscriptions ----------------------------------------------------

    @staticmethod
    def _subscription(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": str(row["id"]),
            "name": str(row["name"]),
            "enabled": bool(row["enabled"]),
            "filter_json": str(row["filter_json"]),
            "transaction_cursor": int(row["transaction_cursor"]),
            "read_cursor": int(row["read_cursor"]),
            "webhook_url": row["webhook_url"],
            "webhook_secret": row["webhook_secret"],
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
            "last_polled_at": row["last_polled_at"],
            "last_event_at": row["last_event_at"],
            "last_error": row["last_error"],
        }

    def count_subscriptions(self) -> int:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT count(*) FROM subscriptions"
            ).fetchone()
            return int(row[0]) if row else 0

    def create_subscription(
        self,
        *,
        name: str,
        filter_json: str,
        transaction_cursor: int = 0,
        read_cursor: int = 0,
        webhook_url: str | None = None,
        webhook_secret: str | None = None,
        enabled: bool = True,
        subscription_id: str | None = None,
        now: str | None = None,
    ) -> dict[str, Any]:
        timestamp = now if now is not None else _now()
        subscription_id = subscription_id or new_subscription_id()
        with self.connect(write=True) as connection:
            connection.execute(
                "INSERT INTO subscriptions("
                "id, name, enabled, filter_json, transaction_cursor, "
                "read_cursor, webhook_url, webhook_secret, created_at, "
                "updated_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    subscription_id,
                    name,
                    1 if enabled else 0,
                    filter_json,
                    int(transaction_cursor),
                    int(read_cursor),
                    webhook_url,
                    webhook_secret,
                    timestamp,
                    timestamp,
                ),
            )
        created = self.get_subscription(subscription_id)
        assert created is not None
        return created

    def get_subscription(self, subscription_id: str) -> dict[str, Any] | None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT * FROM subscriptions WHERE id = ?", (subscription_id,)
            ).fetchone()
            return self._subscription(row) if row else None

    def list_subscriptions(self) -> list[dict[str, Any]]:
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM subscriptions ORDER BY created_at, id"
            ).fetchall()
            return [self._subscription(row) for row in rows]

    def update_subscription(
        self,
        subscription_id: str,
        *,
        name: Any = _UNSET,
        enabled: Any = _UNSET,
        filter_json: Any = _UNSET,
        transaction_cursor: Any = _UNSET,
        read_cursor: Any = _UNSET,
        webhook_url: Any = _UNSET,
        webhook_secret: Any = _UNSET,
        last_polled_at: Any = _UNSET,
        last_event_at: Any = _UNSET,
        last_error: Any = _UNSET,
        now: str | None = None,
    ) -> dict[str, Any] | None:
        assignments: list[str] = []
        values: list[Any] = []
        for column, value in (
            ("name", name),
            ("enabled", enabled),
            ("filter_json", filter_json),
            ("transaction_cursor", transaction_cursor),
            ("read_cursor", read_cursor),
            ("webhook_url", webhook_url),
            ("webhook_secret", webhook_secret),
            ("last_polled_at", last_polled_at),
            ("last_event_at", last_event_at),
            ("last_error", last_error),
        ):
            if value is _UNSET:
                continue
            if column == "enabled":
                value = 1 if value else 0
            assignments.append(f"{column} = ?")
            values.append(value)
        if not assignments:
            return self.get_subscription(subscription_id)
        timestamp = now if now is not None else _now()
        assignments.append("updated_at = ?")
        values.append(timestamp)
        values.append(subscription_id)
        with self.connect(write=True) as connection:
            cursor = connection.execute(
                f"UPDATE subscriptions SET {', '.join(assignments)} "
                "WHERE id = ?",
                values,
            )
            if cursor.rowcount == 0:
                return None
            if enabled is not _UNSET and not enabled:
                # Disabling is terminal for queued deliveries; re-enabling
                # starts fresh rather than flushing a stale backlog.
                connection.execute(
                    "UPDATE deliveries SET status = 'dead', "
                    "last_error = ?, updated_at = ? "
                    "WHERE subscription_id = ? AND status = 'pending'",
                    ("Subscription disabled", timestamp, subscription_id),
                )
            if webhook_url is not _UNSET and not webhook_url:
                connection.execute(
                    "UPDATE deliveries SET status = 'dead', "
                    "last_error = ?, updated_at = ? "
                    "WHERE subscription_id = ? AND status = 'pending'",
                    ("Webhook removed", timestamp, subscription_id),
                )
        return self.get_subscription(subscription_id)

    def delete_subscription(self, subscription_id: str) -> bool:
        with self.connect(write=True) as connection:
            connection.execute(
                "DELETE FROM deliveries WHERE subscription_id = ?",
                (subscription_id,),
            )
            connection.execute(
                "DELETE FROM events WHERE subscription_id = ?",
                (subscription_id,),
            )
            cursor = connection.execute(
                "DELETE FROM subscriptions WHERE id = ?", (subscription_id,)
            )
            return cursor.rowcount > 0

    # -- events -----------------------------------------------------------

    def commit_poll(
        self,
        updates: Sequence[dict[str, Any]],
        *,
        task_states: dict[str, dict[str, Any]] | None = None,
        retention: int = 1000,
        now: str | None = None,
    ) -> dict[str, list[dict[str, Any]]]:
        """Persist events, cursors, task snapshots, and deliveries atomically.

        Each update is ``{subscription_id, events: [{event, dedupe_key}],
        transaction_cursor, expected_transaction_cursor, last_polled_at,
        last_error, enqueue_webhook}``. ``last_error`` and cursor keys are
        optional; when present they replace the stored values. When
        ``expected_transaction_cursor`` is supplied, the whole update is
        skipped if a concurrent reset/poll changed the cursor first.
        Returns inserted events keyed by subscription ID.
        """

        timestamp = now if now is not None else _now()
        inserted_by_subscription: dict[str, list[dict[str, Any]]] = {}
        all_updates_committed = True
        epoch = time.time()
        with self.connect(write=True) as connection:
            for update in updates:
                subscription_id = str(update["subscription_id"])
                row = connection.execute(
                    "SELECT * FROM subscriptions WHERE id = ?",
                    (subscription_id,),
                ).fetchone()
                if row is None:
                    all_updates_committed = False
                    continue
                subscription = self._subscription(row)
                expected_cursor = update.get("expected_transaction_cursor")
                if expected_cursor is not None and int(
                    subscription["transaction_cursor"]
                ) != int(expected_cursor):
                    # A cursor reset (or another poll) won the race. Discard
                    # this poll's work rather than undoing the newer state.
                    all_updates_committed = False
                    inserted_by_subscription[subscription_id] = []
                    continue
                inserted: list[dict[str, Any]] = []
                enqueue = bool(update.get("enqueue_webhook"))
                for item in update.get("events") or []:
                    event = dict(item["event"])
                    event_id = str(event.get("event_id") or new_event_id())
                    event["event_id"] = event_id
                    dedupe_key = str(item["dedupe_key"])
                    # Event IDs are globally unique. If a caller reuses one
                    # event object for several subscriptions, give each
                    # stored row its own identity while preserving dedupe
                    # within a subscription.
                    if connection.execute(
                        "SELECT 1 FROM events WHERE event_id = ?",
                        (event_id,),
                    ).fetchone():
                        event_id = new_event_id()
                        event["event_id"] = event_id
                    cursor = connection.execute(
                        "INSERT OR IGNORE INTO events("
                        "event_id, subscription_id, dedupe_key, kind, "
                        "transaction_id, object_type, object_handle, "
                        "change_type, payload_json, created_at) "
                        "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            event_id,
                            subscription_id,
                            dedupe_key,
                            str(event.get("kind") or ""),
                            event.get("transaction_id"),
                            (event.get("object") or {}).get("type"),
                            (event.get("object") or {}).get("handle"),
                            event.get("change_type"),
                            "{}",
                            timestamp,
                        ),
                    )
                    if cursor.rowcount == 0:
                        continue
                    local_id = int(cursor.lastrowid or 0)
                    event["id"] = local_id
                    connection.execute(
                        "UPDATE events SET payload_json = ? WHERE id = ?",
                        (_json(event), local_id),
                    )
                    inserted.append(event)
                    if enqueue and subscription["webhook_url"]:
                        connection.execute(
                            "INSERT INTO deliveries("
                            "id, subscription_id, event_id, status, attempts, "
                            "next_attempt_at, created_at, updated_at) "
                            "VALUES(?, ?, ?, 'pending', 0, ?, ?, ?)",
                            (
                                new_delivery_id(),
                                subscription_id,
                                event_id,
                                epoch,
                                timestamp,
                                timestamp,
                            ),
                        )
                assignments = ["updated_at = ?"]
                values: list[Any] = [timestamp]
                if "last_polled_at" in update:
                    assignments.append("last_polled_at = ?")
                    values.append(update.get("last_polled_at") or timestamp)
                if "last_error" in update:
                    assignments.append("last_error = ?")
                    values.append(update.get("last_error"))
                if update.get("transaction_cursor") is not None:
                    assignments.append(
                        "transaction_cursor = MAX(transaction_cursor, ?)"
                    )
                    values.append(int(update["transaction_cursor"]))
                if inserted:
                    assignments.append("last_event_at = ?")
                    values.append(timestamp)
                values.append(subscription_id)
                connection.execute(
                    f"UPDATE subscriptions SET {', '.join(assignments)} "
                    "WHERE id = ?",
                    values,
                )
                if retention > 0:
                    connection.execute(
                        "DELETE FROM events WHERE subscription_id = ? "
                        "AND id NOT IN ("
                        "SELECT id FROM events WHERE subscription_id = ? "
                        "ORDER BY id DESC LIMIT ?)",
                        (subscription_id, subscription_id, int(retention)),
                    )
                inserted_by_subscription[subscription_id] = inserted
            if task_states is not None and all_updates_committed:
                existing_tasks = {
                    str(row["task_id"]): row
                    for row in connection.execute(
                        "SELECT * FROM task_state"
                    ).fetchall()
                }
                connection.execute("DELETE FROM task_state")
                for task_id, state in task_states.items():
                    previous = existing_tasks.get(str(task_id))
                    unchanged = (
                        previous is not None
                        and previous["status"] == state.get("status")
                        and _decode(previous["state_json"]) == state.get("state")
                        and previous["user_name"] == state.get("user_name")
                    )
                    updated_at = (
                        (previous["updated_at"] or timestamp)
                        if unchanged and previous is not None
                        else timestamp
                    )
                    connection.execute(
                        "INSERT INTO task_state("
                        "task_id, status, state_json, user_name, updated_at) "
                        "VALUES(?, ?, ?, ?, ?)",
                        (
                            str(task_id),
                            state.get("status"),
                            _json(state.get("state")),
                            state.get("user_name"),
                            updated_at,
                        ),
                    )
            connection.execute(
                "DELETE FROM deliveries WHERE event_id NOT IN "
                "(SELECT event_id FROM events)"
            )
        return inserted_by_subscription

    def get_event(self, event_id: str) -> dict[str, Any] | None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT payload_json FROM events WHERE event_id = ?",
                (event_id,),
            ).fetchone()
            return _decode(row["payload_json"], {}) if row else None

    def read_events(
        self,
        subscription_id: str,
        *,
        after_event_id: int | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        """Read stored events without advancing the saved read cursor."""

        limit = max(1, min(int(limit), 1000))
        with self.connect() as connection:
            subscription = connection.execute(
                "SELECT read_cursor FROM subscriptions WHERE id = ?",
                (subscription_id,),
            ).fetchone()
            if subscription is None:
                raise KeyError(subscription_id)
            read_cursor = int(subscription["read_cursor"])
            requested = read_cursor if after_event_id is None else int(after_event_id)
            bounds = connection.execute(
                "SELECT MIN(id) AS oldest, MAX(id) AS newest "
                "FROM events WHERE subscription_id = ?",
                (subscription_id,),
            ).fetchone()
            oldest = bounds["oldest"] if bounds else None
            newest = bounds["newest"] if bounds else None
            truncated = oldest is not None and requested < int(oldest) - 1
            effective_after = (
                int(oldest) - 1
                if truncated and oldest is not None
                else requested
            )
            rows = connection.execute(
                "SELECT payload_json FROM events "
                "WHERE subscription_id = ? AND id > ? ORDER BY id LIMIT ?",
                (subscription_id, effective_after, limit + 1),
            ).fetchall()
            has_more = len(rows) > limit
            events = [
                _decode(row["payload_json"], {}) for row in rows[:limit]
            ]
            next_after = (
                int(events[-1]["id"]) if events else effective_after
            )
            return {
                "subscription_id": subscription_id,
                "after_event_id": effective_after,
                "requested_after_event_id": requested,
                "read_cursor": read_cursor,
                "events": events,
                "count": len(events),
                "next_after_event_id": next_after,
                "has_more": has_more,
                "truncated": truncated,
                "oldest_event_id": (
                    int(oldest) if truncated and oldest is not None else None
                ),
                "newest_event_id": int(newest) if newest is not None else None,
            }

    def ack_events(
        self, subscription_id: str, through_event_id: int
    ) -> dict[str, Any]:
        with self.connect(write=True) as connection:
            row = connection.execute(
                "SELECT read_cursor FROM subscriptions WHERE id = ?",
                (subscription_id,),
            ).fetchone()
            if row is None:
                raise KeyError(subscription_id)
            previous = int(row["read_cursor"])
            current = max(previous, int(through_event_id))
            connection.execute(
                "UPDATE subscriptions SET read_cursor = ?, updated_at = ? "
                "WHERE id = ?",
                (current, _now(), subscription_id),
            )
        return {
            "subscription_id": subscription_id,
            "previous_read_cursor": previous,
            "read_cursor": current,
            "advanced": current > previous,
        }

    def pending_count(self, subscription_id: str) -> int:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT count(*) FROM events WHERE subscription_id = ? "
                "AND id > (SELECT read_cursor FROM subscriptions WHERE id = ?)",
                (subscription_id, subscription_id),
            ).fetchone()
            return int(row[0]) if row else 0

    # -- task snapshots ---------------------------------------------------

    def get_task_states(
        self, *, include_updated_at: bool = False
    ) -> dict[str, dict[str, Any]]:
        with self.connect() as connection:
            rows = connection.execute("SELECT * FROM task_state").fetchall()
            states: dict[str, dict[str, Any]] = {}
            for row in rows:
                state = {
                    "status": row["status"],
                    "state": _decode(row["state_json"]),
                    "user_name": row["user_name"],
                }
                if include_updated_at:
                    state["updated_at"] = row["updated_at"]
                states[str(row["task_id"])] = state
            return states

    # -- deliveries -------------------------------------------------------

    @staticmethod
    def _delivery(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": str(row["id"]),
            "subscription_id": str(row["subscription_id"]),
            "event_id": str(row["event_id"]),
            "status": str(row["status"]),
            "attempts": int(row["attempts"]),
            "next_attempt_at": row["next_attempt_at"],
            "last_error": row["last_error"],
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
            "delivered_at": row["delivered_at"],
        }

    def get_delivery(self, delivery_id: str) -> dict[str, Any] | None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT * FROM deliveries WHERE id = ?", (delivery_id,)
            ).fetchone()
            return self._delivery(row) if row else None

    def list_deliveries(
        self,
        *,
        subscription_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 1000))
        clauses: list[str] = []
        values: list[Any] = []
        if subscription_id:
            clauses.append("subscription_id = ?")
            values.append(subscription_id)
        if status:
            clauses.append("status = ?")
            values.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        values.append(limit)
        with self.connect() as connection:
            rows = connection.execute(
                f"SELECT * FROM deliveries {where} "
                "ORDER BY created_at DESC, id DESC LIMIT ?",
                values,
            ).fetchall()
            return [self._delivery(row) for row in rows]

    def delivery_counts(self, subscription_id: str) -> dict[str, int]:
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT status, count(*) AS count FROM deliveries "
                "WHERE subscription_id = ? GROUP BY status",
                (subscription_id,),
            ).fetchall()
            counts = {str(row["status"]): int(row["count"]) for row in rows}
            counts["total"] = sum(counts.values())
            return counts

    def due_deliveries(
        self,
        now: float | None = None,
        *,
        limit: int = 100,
        lease_seconds: float = DELIVERY_LEASE_SECONDS,
    ) -> list[dict[str, Any]]:
        moment = time.time() if now is None else float(now)
        # A worker may have died after claiming a row. Recover expired
        # leases before deciding what is deliverable.
        self.recover_stale_deliveries(
            now=moment, lease_seconds=lease_seconds
        )
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM deliveries WHERE status = 'pending' "
                "AND next_attempt_at IS NOT NULL AND next_attempt_at <= ? "
                "ORDER BY next_attempt_at, created_at LIMIT ?",
                (moment, max(1, min(int(limit), 1000))),
            ).fetchall()
            return [self._delivery(row) for row in rows]

    def claim_delivery(self, delivery_id: str) -> bool:
        with self.connect(write=True) as connection:
            cursor = connection.execute(
                "UPDATE deliveries SET status = 'delivering', updated_at = ? "
                "WHERE id = ? AND status = 'pending'",
                (_now(), delivery_id),
            )
            return cursor.rowcount > 0

    def recover_stale_deliveries(
        self,
        now: float | None = None,
        *,
        lease_seconds: float = DELIVERY_LEASE_SECONDS,
    ) -> int:
        """Return abandoned ``delivering`` rows to the pending queue.

        A worker can die after claiming a delivery but before recording the
        outcome. Once its lease expires the row becomes deliverable again.
        """

        moment = time.time() if now is None else float(now)
        cutoff = moment - max(0.0, float(lease_seconds))
        timestamp = _now()
        recovered = 0
        with self.connect(write=True) as connection:
            rows = connection.execute(
                "SELECT id, updated_at FROM deliveries "
                "WHERE status = 'delivering'"
            ).fetchall()
            for row in rows:
                updated = _epoch(row["updated_at"])
                if updated is not None and updated > cutoff:
                    continue
                cursor = connection.execute(
                    "UPDATE deliveries SET status = 'pending', "
                    "next_attempt_at = ?, last_error = ?, updated_at = ? "
                    "WHERE id = ? AND status = 'delivering'",
                    (
                        moment,
                        "Recovered an abandoned delivery lease",
                        timestamp,
                        row["id"],
                    ),
                )
                recovered += cursor.rowcount
        return recovered

    def mark_delivery(
        self,
        delivery_id: str,
        *,
        status: str,
        attempts: int,
        next_attempt_at: float | None = None,
        last_error: str | None = None,
        delivered_at: str | None = None,
    ) -> dict[str, Any] | None:
        with self.connect(write=True) as connection:
            connection.execute(
                "UPDATE deliveries SET status = ?, attempts = ?, "
                "next_attempt_at = ?, last_error = ?, delivered_at = ?, "
                "updated_at = ? WHERE id = ?",
                (
                    status,
                    int(attempts),
                    next_attempt_at,
                    last_error,
                    delivered_at,
                    _now(),
                    delivery_id,
                ),
            )
        return self.get_delivery(delivery_id)

    def retry_delivery(self, delivery_id: str) -> dict[str, Any] | None:
        delivery = self.get_delivery(delivery_id)
        if delivery is None:
            return None
        if delivery["status"] not in {"failed", "dead"}:
            return delivery
        return self.mark_delivery(
            delivery_id,
            status="pending",
            attempts=0,
            next_attempt_at=time.time(),
            last_error=None,
        )

    def disable_webhook(self, subscription_id: str, reason: str) -> None:
        timestamp = _now()
        with self.connect(write=True) as connection:
            connection.execute(
                "UPDATE subscriptions SET webhook_url = NULL, webhook_secret = NULL, "
                "last_error = ?, updated_at = ? WHERE id = ?",
                (reason[:500], timestamp, subscription_id),
            )
            connection.execute(
                "UPDATE deliveries SET status = 'dead', last_error = ?, "
                "updated_at = ? "
                "WHERE subscription_id = ? AND status = 'pending'",
                (reason[:500], timestamp, subscription_id),
            )
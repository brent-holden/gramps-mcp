"""SQLite-backed shared collaboration storage (WS7).

One database is shared by every member of a ``(Gramps API instance, tree)``.
The database is deliberately *not* under any user's private directory: it
lives in a deterministic tree-scope directory whose final segment is a
16-hex domain-separated hash, so :func:`gramps_mcp.identity.confine_tenant_path`
treats it as a tenant-scoped root and rejects symlink escapes.

The store is the authorization boundary.  Every query carries the tenant
columns and checks membership/role in SQL; tool wrappers are not the only
line of defence.  The local JSON review store remains the local-mode and
explicit ``file``-backend implementation.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
import stat
import warnings
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Sequence

from .identity import (
    TenantId,
    UserId,
    _safe_segment,
    api_instance_segment,
    confine_tenant_path,
)
from .review_store import (
    STALE_APPLYING_AFTER,
    ApplyAttemptError,
    CollaborationError,
    Proposal,
    RevisionConflictError,
    _parse_timestamp,
)

COLLABORATION_SCHEMA_VERSION = 1
ROLES = ("viewer", "commenter", "reviewer", "owner")
ROLE_RANK = {role: index for index, role in enumerate(ROLES)}
DEFAULT_BUSY_TIMEOUT_MS = 30_000

# Audit visibility is a collaboration-store permission, not an OAuth scope.
# OAuth may gate whether the audit tools are registered, but it can never
# grant cross-user or cross-tenant audit visibility.
AUDIT_READ_PERMISSION = "audit:read"
AUDIT_READ_ALL_PERMISSION = "audit:read:all"
ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
    "viewer": frozenset(),
    "commenter": frozenset(),
    "reviewer": frozenset({AUDIT_READ_PERMISSION}),
    "owner": frozenset(
        {AUDIT_READ_PERMISSION, AUDIT_READ_ALL_PERMISSION}
    ),
}


def permissions_for_role(role: str | None) -> frozenset[str]:
    """Return the store-derived permissions for a collaboration role."""

    return ROLE_PERMISSIONS.get(str(role or ""), frozenset())


class WorkspaceNotInitializedError(CollaborationError):
    """The collaboration database has no owner/bootstrap yet."""


class AlreadyInitializedError(CollaborationError):
    """The collaboration database already has an owner/bootstrap."""


class MembershipRequiredError(CollaborationError):
    """The caller is not a member of this tree's collaboration workspace."""


class PermissionDeniedError(CollaborationError):
    """The caller's collaboration role is insufficient."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _tree_scope_segment(tenant_id: TenantId) -> str:
    """Return a domain-separated 16-hex tree-scope directory name.

    The shape matches the ``<user-hash>`` component recognized by
    :func:`confine_tenant_path`, but is derived from the tenant rather than a
    user.  Real user scopes hash ``issuer\\nsubject``; this hashes a distinct
    ``collaboration\\n...`` domain, so the two cannot collide in practice.
    """

    payload = (
        f"collaboration\n{tenant_id.api_instance}\n{tenant_id.tree_id}"
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]


def collaboration_base_dir(settings: Any) -> Path:
    """Return the configured collaboration base directory."""

    configured = getattr(settings, "collaboration_dir", None)
    if configured is not None:
        return Path(configured).expanduser()
    return Path(getattr(settings, "data_dir", Path("."))).expanduser()


def collaboration_db_path(settings: Any, tenant_id: TenantId) -> Path:
    """Return the one collaboration DB path for ``tenant_id``."""

    base = collaboration_base_dir(settings)
    return (
        base
        / "tenants"
        / api_instance_segment(tenant_id.api_instance)
        / _safe_segment(tenant_id.tree_id, label="tree_id")
        / _tree_scope_segment(tenant_id)
        / "collaboration.sqlite3"
    )


def parse_bootstrap_owner(value: str) -> UserId:
    """Parse ``"<issuer> <subject>"`` or a JSON object into a user ID."""

    cleaned = (value or "").strip()
    if not cleaned:
        raise ValueError("bootstrap owner must not be empty")
    if cleaned.startswith("{"):
        payload = json.loads(cleaned)
        if not isinstance(payload, dict):
            raise ValueError("bootstrap owner JSON must be an object")
        issuer = payload.get("issuer")
        subject = payload.get("subject")
        if not isinstance(issuer, str) or not isinstance(subject, str):
            raise ValueError(
                "bootstrap owner JSON requires string issuer and subject"
            )
        return UserId(issuer, subject)
    parts = cleaned.split()
    if len(parts) != 2:
        raise ValueError(
            "bootstrap owner must be '<issuer> <subject>' or JSON with "
            "issuer and subject"
        )
    return UserId(parts[0], parts[1])


def _mutation_requires_reviewer(before: Proposal, after: Proposal) -> bool:
    """Return whether a proposal mutation is above commenter privileges.

    Commenters may append comments and their matching history entries.
    Workflow decisions, apply state, and changes to the proposed payload
    require reviewer or owner.
    """

    if after.status != before.status:
        return True
    if after.decision != before.decision:
        return True
    if after.apply != before.apply:
        return True
    if after.apply_history != before.apply_history:
        return True
    for field_name in (
        "id",
        "schema_version",
        "created_by",
        "created_at",
        "operation",
        "object_type",
        "client_handle",
        "handle",
        "related_handle",
        "data",
        "merge",
        "merge_options",
        "base",
        "preview",
        "title",
        "reason",
    ):
        if getattr(after, field_name) != getattr(before, field_name):
            return True
    if after.comments[: len(before.comments)] != before.comments:
        return True
    if after.history[: len(before.history)] != before.history:
        return True
    return any(
        entry.action != "commented"
        for entry in after.history[len(before.history) :]
    )


def _ensure_private_dir(path: Path) -> Path:
    confined = confine_tenant_path(path)
    confined.mkdir(parents=True, mode=0o700, exist_ok=True)
    if os.name == "nt":  # pragma: no cover - Windows ACLs are authoritative
        return confined
    info = os.lstat(confined)
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"Collaboration path {confined} is not a directory")
    mode = stat.S_IMODE(info.st_mode)
    if mode & 0o077:
        try:
            os.chmod(confined, 0o700)
        except OSError as exc:
            warnings.warn(
                f"Collaboration directory {confined} is accessible by "
                f"group/other (mode {mode:o}) and could not be tightened: "
                f"{exc}",
                RuntimeWarning,
                stacklevel=2,
            )
    return confined


def _ensure_private_file(path: Path) -> None:
    if not path.exists():
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(fd)
    if os.name == "nt":  # pragma: no cover - Windows ACLs are authoritative
        return
    info = os.lstat(path)
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"Collaboration database {path} is not a file")
    mode = stat.S_IMODE(info.st_mode)
    if mode & 0o077:
        try:
            os.chmod(path, 0o600)
        except OSError as exc:
            warnings.warn(
                f"Collaboration database {path} is accessible by group/other "
                f"(mode {mode:o}) and could not be tightened: {exc}",
                RuntimeWarning,
                stacklevel=2,
            )


_SCHEMA_V1 = """
CREATE TABLE IF NOT EXISTS metadata (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS identities (
    api_instance TEXT NOT NULL,
    tree_id TEXT NOT NULL,
    issuer TEXT NOT NULL,
    subject TEXT NOT NULL,
    display_name TEXT NOT NULL DEFAULT '',
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    PRIMARY KEY (api_instance, tree_id, issuer, subject)
);

CREATE TABLE IF NOT EXISTS roles (
    api_instance TEXT NOT NULL,
    tree_id TEXT NOT NULL,
    issuer TEXT NOT NULL,
    subject TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('viewer', 'commenter', 'reviewer', 'owner')),
    granted_by_issuer TEXT NOT NULL,
    granted_by_subject TEXT NOT NULL,
    granted_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (api_instance, tree_id, issuer, subject),
    FOREIGN KEY (api_instance, tree_id, issuer, subject)
        REFERENCES identities(api_instance, tree_id, issuer, subject)
        ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS proposals (
    api_instance TEXT NOT NULL,
    tree_id TEXT NOT NULL,
    id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    operation TEXT NOT NULL,
    status TEXT NOT NULL,
    object_type TEXT NOT NULL,
    title TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    created_by TEXT NOT NULL,
    created_by_issuer TEXT NOT NULL,
    created_by_subject TEXT NOT NULL,
    visibility TEXT NOT NULL DEFAULT 'tree'
        CHECK (visibility IN ('tree', 'private')),
    private_owner_issuer TEXT,
    private_owner_subject TEXT,
    payload TEXT NOT NULL,
    PRIMARY KEY (api_instance, tree_id, id)
);

CREATE INDEX IF NOT EXISTS proposals_status
    ON proposals(api_instance, tree_id, status, updated_at);

CREATE TABLE IF NOT EXISTS comments (
    api_instance TEXT NOT NULL,
    tree_id TEXT NOT NULL,
    id TEXT NOT NULL,
    proposal_id TEXT NOT NULL,
    author TEXT NOT NULL,
    author_issuer TEXT NOT NULL,
    author_subject TEXT NOT NULL,
    text TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (api_instance, tree_id, id),
    FOREIGN KEY (api_instance, tree_id, proposal_id)
        REFERENCES proposals(api_instance, tree_id, id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS comments_proposal
    ON comments(api_instance, tree_id, proposal_id, created_at);

CREATE TABLE IF NOT EXISTS decisions (
    api_instance TEXT NOT NULL,
    tree_id TEXT NOT NULL,
    proposal_id TEXT NOT NULL,
    status TEXT NOT NULL,
    by TEXT NOT NULL,
    by_issuer TEXT NOT NULL,
    by_subject TEXT NOT NULL,
    at TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (api_instance, tree_id, proposal_id),
    FOREIGN KEY (api_instance, tree_id, proposal_id)
        REFERENCES proposals(api_instance, tree_id, id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS assignments (
    api_instance TEXT NOT NULL,
    tree_id TEXT NOT NULL,
    id TEXT NOT NULL,
    proposal_id TEXT NOT NULL,
    assignee_issuer TEXT NOT NULL,
    assignee_subject TEXT NOT NULL,
    assigned_by_issuer TEXT NOT NULL,
    assigned_by_subject TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open'
        CHECK (status IN ('open', 'done', 'cancelled')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (api_instance, tree_id, id),
    FOREIGN KEY (api_instance, tree_id, proposal_id)
        REFERENCES proposals(api_instance, tree_id, id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS assignments_assignee
    ON assignments(api_instance, tree_id, assignee_issuer,
                   assignee_subject, status);

CREATE TABLE IF NOT EXISTS mentions (
    api_instance TEXT NOT NULL,
    tree_id TEXT NOT NULL,
    id TEXT NOT NULL,
    proposal_id TEXT NOT NULL,
    comment_id TEXT,
    mentioned_issuer TEXT NOT NULL,
    mentioned_subject TEXT NOT NULL,
    mentioned_by_issuer TEXT NOT NULL,
    mentioned_by_subject TEXT NOT NULL,
    created_at TEXT NOT NULL,
    acknowledged_at TEXT,
    PRIMARY KEY (api_instance, tree_id, id)
);

CREATE INDEX IF NOT EXISTS mentions_recipient
    ON mentions(api_instance, tree_id, mentioned_issuer,
                mentioned_subject, acknowledged_at);

CREATE TABLE IF NOT EXISTS notifications (
    api_instance TEXT NOT NULL,
    tree_id TEXT NOT NULL,
    id TEXT NOT NULL,
    recipient_issuer TEXT NOT NULL,
    recipient_subject TEXT NOT NULL,
    kind TEXT NOT NULL,
    proposal_id TEXT,
    actor_issuer TEXT NOT NULL,
    actor_subject TEXT NOT NULL,
    payload TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    read_at TEXT,
    PRIMARY KEY (api_instance, tree_id, id)
);

CREATE INDEX IF NOT EXISTS notifications_recipient
    ON notifications(api_instance, tree_id, recipient_issuer,
                     recipient_subject, read_at, created_at);

CREATE TABLE IF NOT EXISTS audit_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    api_instance TEXT NOT NULL,
    tree_id TEXT NOT NULL,
    actor_issuer TEXT NOT NULL,
    actor_subject TEXT NOT NULL,
    actor_display TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL,
    object_type TEXT NOT NULL DEFAULT '',
    object_id TEXT NOT NULL DEFAULT '',
    details TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS audit_actor
    ON audit_events(api_instance, tree_id, actor_issuer, actor_subject, id);
"""


class CollaborationStore:
    """One tree's collaboration database.

    The object is cheap and holds no open connection; every operation opens a
    short-lived SQLite connection.  This keeps it safe across the server's
    async/threaded request paths and makes cross-process access rely on
    SQLite's own locking.
    """

    def __init__(
        self,
        settings: Any,
        tenant_id: TenantId,
        *,
        path: Path | None = None,
        bootstrap_owner: UserId | None = None,
    ) -> None:
        if path is not None and settings is None:
            from types import SimpleNamespace

            settings = SimpleNamespace(
                data_dir=Path(path).parent,
                collaboration_dir=None,
                collaboration_bootstrap_owner=None,
            )
        self.settings = settings
        self.tenant_id = tenant_id
        self.api_instance = tenant_id.api_instance
        self.tree_id = tenant_id.tree_id
        self.path = Path(path) if path is not None else collaboration_db_path(
            settings, tenant_id
        )
        self._bootstrap_owner = bootstrap_owner
        # The env value is read lazily and only by the process that creates
        # the metadata row.  A malformed value must not affect an existing
        # workspace, and a later process never consumes it.
        self._bootstrap_raw = getattr(
            settings, "collaboration_bootstrap_owner", None
        )

    def close(self) -> None:
        """No-op: connections are short-lived and closed per operation."""

    def __enter__(self) -> CollaborationStore:
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()

    @classmethod
    def from_path(
        cls,
        path: Path,
        tenant_id: TenantId,
        *,
        bootstrap_owner: UserId | None = None,
    ) -> CollaborationStore:
        """Open a store at an explicit database path."""

        return cls(
            None,
            tenant_id,
            path=Path(path),
            bootstrap_owner=bootstrap_owner,
        )

    # ------------------------------------------------------------------
    # Storage and migrations

    def _connect(self) -> sqlite3.Connection:
        _ensure_private_dir(self.path.parent)
        _ensure_private_file(self.path)
        connection = sqlite3.connect(
            self.path,
            timeout=DEFAULT_BUSY_TIMEOUT_MS / 1000,
            isolation_level=None,
        )
        connection.row_factory = sqlite3.Row
        connection.execute(
            f"PRAGMA busy_timeout={DEFAULT_BUSY_TIMEOUT_MS}"
        )
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA synchronous=NORMAL")
        return connection

    @contextmanager
    def _read(self) -> Iterator[sqlite3.Connection]:
        connection = self._connect()
        try:
            self._ensure_schema(connection)
            yield connection
        finally:
            connection.close()

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        connection = self._connect()
        try:
            self._ensure_schema(connection)
            connection.execute("BEGIN IMMEDIATE")
            try:
                yield connection
            except BaseException:
                connection.rollback()
                raise
            else:
                connection.commit()
        finally:
            connection.close()

    def _ensure_schema(self, connection: sqlite3.Connection) -> None:
        version = int(
            connection.execute("PRAGMA user_version").fetchone()[0]
        )
        if version > COLLABORATION_SCHEMA_VERSION:
            raise CollaborationError(
                f"Collaboration database schema {version} is newer than "
                f"supported version {COLLABORATION_SCHEMA_VERSION}"
            )
        if version < 1:
            # ``executescript`` commits implicitly, so schema creation and the
            # metadata/bootstrap writes are serialized separately below.
            connection.executescript(_SCHEMA_V1)
            connection.execute(
                f"PRAGMA user_version = {COLLABORATION_SCHEMA_VERSION}"
            )
            # WAL is persistent in the database and allows readers to
            # proceed while a reviewer holds the write transaction.
            connection.execute("PRAGMA journal_mode=WAL")
        row = connection.execute(
            "SELECT value FROM metadata WHERE key = 'api_instance'"
        ).fetchone()
        if row is None:
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = connection.execute(
                    "SELECT value FROM metadata WHERE key = 'api_instance'"
                ).fetchone()
                if row is None:
                    now = _now()
                    connection.execute(
                        "INSERT INTO metadata(key, value) VALUES (?, ?)",
                        ("api_instance", self.api_instance),
                    )
                    connection.execute(
                        "INSERT INTO metadata(key, value) VALUES (?, ?)",
                        ("tree_id", self.tree_id),
                    )
                    connection.execute(
                        "INSERT INTO metadata(key, value) VALUES (?, ?)",
                        ("created_at", now),
                    )
                    connection.execute(
                        "INSERT INTO metadata(key, value) VALUES (?, ?)",
                        ("initialized", "0"),
                    )
                    # Bootstrap is read once, by the process that creates the
                    # metadata row.  A later process never consumes it.
                    bootstrap_owner = self._bootstrap_owner
                    if (
                        bootstrap_owner is None
                        and isinstance(self._bootstrap_raw, str)
                        and self._bootstrap_raw.strip()
                    ):
                        bootstrap_owner = parse_bootstrap_owner(
                            self._bootstrap_raw
                        )
                    if bootstrap_owner is not None:
                        self._initialize_in_transaction(
                            connection,
                            bootstrap_owner,
                            display_name="",
                            audit_action="workspace_bootstrapped",
                        )
                connection.commit()
            except BaseException:
                connection.rollback()
                raise
            return
        if row["value"] != self.api_instance:
            raise CollaborationError(
                "Collaboration database belongs to a different API instance"
            )
        tree_row = connection.execute(
            "SELECT value FROM metadata WHERE key = 'tree_id'"
        ).fetchone()
        if tree_row is None or tree_row["value"] != self.tree_id:
            raise CollaborationError(
                "Collaboration database belongs to a different tree"
            )

    @staticmethod
    def _metadata(connection: sqlite3.Connection, key: str) -> str | None:
        row = connection.execute(
            "SELECT value FROM metadata WHERE key = ?", (key,)
        ).fetchone()
        return None if row is None else str(row["value"])

    def exists(self) -> bool:
        """Return whether the database file already exists."""

        return self.path.is_file()

    def is_initialized(self) -> bool:
        with self._read() as connection:
            return self._metadata(connection, "initialized") == "1"

    def _require_initialized(self, connection: sqlite3.Connection) -> None:
        if self._metadata(connection, "initialized") != "1":
            raise WorkspaceNotInitializedError(
                "Collaboration workspace not initialized for tree "
                f"{self.tree_id!r}. Run `gramps-mcp-collab init --tree "
                f"{self.tree_id} --owner <issuer> <subject>` before using "
                "shared review tools."
            )

    # ------------------------------------------------------------------
    # Identity and roles

    @staticmethod
    def _upsert_identity(
        connection: sqlite3.Connection,
        api_instance: str,
        tree_id: str,
        user: UserId,
        display_name: str = "",
    ) -> None:
        now = _now()
        connection.execute(
            """
            INSERT INTO identities(
                api_instance, tree_id, issuer, subject, display_name,
                first_seen_at, last_seen_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(api_instance, tree_id, issuer, subject) DO UPDATE SET
                last_seen_at = excluded.last_seen_at,
                display_name = CASE
                    WHEN excluded.display_name != '' THEN excluded.display_name
                    ELSE identities.display_name
                END
            """,
            (
                api_instance,
                tree_id,
                user.issuer,
                user.subject,
                display_name,
                now,
                now,
            ),
        )

    def _role(
        self, connection: sqlite3.Connection, user: UserId
    ) -> str | None:
        row = connection.execute(
            """
            SELECT role FROM roles
            WHERE api_instance = ? AND tree_id = ? AND issuer = ? AND subject = ?
            """,
            (self.api_instance, self.tree_id, user.issuer, user.subject),
        ).fetchone()
        return None if row is None else str(row["role"])

    def _require_role(
        self,
        connection: sqlite3.Connection,
        user: UserId,
        minimum: str = "viewer",
    ) -> str:
        self._require_initialized(connection)
        role = self._role(connection, user)
        if role is None:
            raise MembershipRequiredError(
                "The authenticated user is not a member of this tree's "
                "collaboration workspace"
            )
        if ROLE_RANK[role] < ROLE_RANK[minimum]:
            raise PermissionDeniedError(
                f"Collaboration role {role!r} cannot perform this action; "
                f"{minimum!r} or higher is required"
            )
        return role

    def _owner_count(self, connection: sqlite3.Connection) -> int:
        row = connection.execute(
            """
            SELECT COUNT(*) AS count FROM roles
            WHERE api_instance = ? AND tree_id = ? AND role = 'owner'
            """,
            (self.api_instance, self.tree_id),
        ).fetchone()
        return int(row["count"])

    def _initialize_in_transaction(
        self,
        connection: sqlite3.Connection,
        owner: UserId,
        *,
        display_name: str = "",
        audit_action: str = "workspace_initialized",
    ) -> None:
        if self._metadata(connection, "initialized") == "1":
            raise AlreadyInitializedError(
                "Collaboration workspace is already initialized"
            )
        now = _now()
        self._upsert_identity(
            connection,
            self.api_instance,
            self.tree_id,
            owner,
            display_name,
        )
        connection.execute(
            """
            INSERT INTO roles(
                api_instance, tree_id, issuer, subject, role,
                granted_by_issuer, granted_by_subject, granted_at, updated_at
            ) VALUES (?, ?, ?, ?, 'owner', ?, ?, ?, ?)
            """,
            (
                self.api_instance,
                self.tree_id,
                owner.issuer,
                owner.subject,
                owner.issuer,
                owner.subject,
                now,
                now,
            ),
        )
        for key, value in (
            ("initialized", "1"),
            ("initialized_at", now),
            ("bootstrap_owner_issuer", owner.issuer),
            ("bootstrap_owner_subject", owner.subject),
        ):
            connection.execute(
                "INSERT OR REPLACE INTO metadata(key, value) VALUES (?, ?)",
                (key, value),
            )
        self._insert_audit(
            connection,
            actor=owner,
            actor_display=display_name or owner.subject,
            action=audit_action,
            object_type="workspace",
            object_id=self.tree_id,
            details={"role": "owner"},
        )

    def initialize(
        self, owner: UserId, *, display_name: str = ""
    ) -> None:
        """Initialize an uninitialized workspace with ``owner`` as owner."""

        with self._write() as connection:
            self._initialize_in_transaction(
                connection, owner, display_name=display_name
            )

    def role_for(self, actor: UserId) -> str | None:
        """Return the actor's role, or ``None`` when not a member."""

        with self._read() as connection:
            self._require_initialized(connection)
            return self._role(connection, actor)

    def require_role(self, actor: UserId, minimum: str = "viewer") -> str:
        """Public authorization check used by tool-level role gates."""

        with self._read() as connection:
            return self._require_role(connection, actor, minimum)

    def permissions_for(self, actor: UserId) -> frozenset[str]:
        """Return the actor's store-derived permissions.

        Non-members have no permissions; uninitialized workspaces raise.
        """

        with self._read() as connection:
            self._require_initialized(connection)
            return permissions_for_role(self._role(connection, actor))

    def has_permission(self, actor: UserId, permission: str) -> bool:
        """Return whether ``actor`` has ``permission`` in this workspace."""

        return permission in self.permissions_for(actor)

    def members(self, actor: UserId) -> list[dict[str, Any]]:
        with self._read() as connection:
            self._require_role(connection, actor, "viewer")
            rows = connection.execute(
                """
                SELECT roles.issuer, roles.subject, roles.role,
                       roles.granted_at, roles.updated_at,
                       identities.display_name
                FROM roles
                JOIN identities
                  ON identities.api_instance = roles.api_instance
                 AND identities.tree_id = roles.tree_id
                 AND identities.issuer = roles.issuer
                 AND identities.subject = roles.subject
                WHERE roles.api_instance = ? AND roles.tree_id = ?
                ORDER BY roles.role DESC, roles.issuer, roles.subject
                """,
                (self.api_instance, self.tree_id),
            ).fetchall()
            return [dict(row) for row in rows]

    def _member_user_ids_query(
        self, connection: sqlite3.Connection, minimum: str
    ) -> list[UserId]:
        rows = connection.execute(
            """
            SELECT issuer, subject, role FROM roles
            WHERE api_instance = ? AND tree_id = ?
            """,
            (self.api_instance, self.tree_id),
        ).fetchall()
        return [
            UserId(str(row["issuer"]), str(row["subject"]))
            for row in rows
            if ROLE_RANK[str(row["role"])] >= ROLE_RANK[minimum]
        ]

    def member_user_ids(
        self, actor: UserId, minimum: str = "viewer"
    ) -> list[UserId]:
        """Return member IDs at or above ``minimum`` for an authorized member."""

        with self._read() as connection:
            self._require_role(connection, actor, "viewer")
            return self._member_user_ids_query(connection, minimum)

    def member_user_ids_unchecked(
        self, minimum: str = "viewer"
    ) -> list[UserId]:
        """Return member IDs for local operator tooling (CLI), not callers."""

        with self._read() as connection:
            self._require_initialized(connection)
            return self._member_user_ids_query(connection, minimum)

    def grant_role(
        self,
        actor: UserId,
        target: UserId,
        role: str,
        *,
        actor_display: str = "",
        target_display: str = "",
    ) -> dict[str, Any]:
        if role not in ROLE_RANK:
            raise ValueError(f"Unknown collaboration role: {role!r}")
        with self._write() as connection:
            self._require_role(connection, actor, "owner")
            current = self._role(connection, target)
            if current == "owner" and role != "owner":
                if self._owner_count(connection) <= 1:
                    raise PermissionDeniedError(
                        "The last owner cannot be demoted"
                    )
            now = _now()
            self._upsert_identity(
                connection,
                self.api_instance,
                self.tree_id,
                target,
                target_display,
            )
            connection.execute(
                """
                INSERT INTO roles(
                    api_instance, tree_id, issuer, subject, role,
                    granted_by_issuer, granted_by_subject,
                    granted_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(api_instance, tree_id, issuer, subject)
                DO UPDATE SET
                    role = excluded.role,
                    granted_by_issuer = excluded.granted_by_issuer,
                    granted_by_subject = excluded.granted_by_subject,
                    updated_at = excluded.updated_at
                """,
                (
                    self.api_instance,
                    self.tree_id,
                    target.issuer,
                    target.subject,
                    role,
                    actor.issuer,
                    actor.subject,
                    now,
                    now,
                ),
            )
            self._insert_audit(
                connection,
                actor=actor,
                actor_display=actor_display or actor.subject,
                action="role_granted",
                object_type="member",
                object_id=f"{target.issuer}\n{target.subject}",
                details={"role": role, "previous_role": current},
            )
            return {
                "issuer": target.issuer,
                "subject": target.subject,
                "role": role,
                "previous_role": current,
            }

    def revoke_role(
        self,
        actor: UserId,
        target: UserId,
        *,
        actor_display: str = "",
    ) -> dict[str, Any]:
        with self._write() as connection:
            self._require_role(connection, actor, "owner")
            current = self._role(connection, target)
            if current is None:
                raise MembershipRequiredError(
                    "The target user is not a collaboration member"
                )
            if current == "owner" and self._owner_count(connection) <= 1:
                raise PermissionDeniedError(
                    "The last owner cannot be removed"
                )
            connection.execute(
                """
                DELETE FROM roles
                WHERE api_instance = ? AND tree_id = ?
                  AND issuer = ? AND subject = ?
                """,
                (
                    self.api_instance,
                    self.tree_id,
                    target.issuer,
                    target.subject,
                ),
            )
            self._insert_audit(
                connection,
                actor=actor,
                actor_display=actor_display or actor.subject,
                action="role_revoked",
                object_type="member",
                object_id=f"{target.issuer}\n{target.subject}",
                details={"previous_role": current},
            )
            return {
                "issuer": target.issuer,
                "subject": target.subject,
                "previous_role": current,
            }

    # ------------------------------------------------------------------
    # Audit

    def _insert_audit(
        self,
        connection: sqlite3.Connection,
        *,
        actor: UserId,
        actor_display: str,
        action: str,
        object_type: str = "",
        object_id: str = "",
        details: dict[str, Any] | None = None,
    ) -> None:
        connection.execute(
            """
            INSERT INTO audit_events(
                api_instance, tree_id, actor_issuer, actor_subject,
                actor_display, action, object_type, object_id,
                details, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                self.api_instance,
                self.tree_id,
                actor.issuer,
                actor.subject,
                actor_display,
                action,
                object_type,
                object_id,
                _json(details or {}),
                _now(),
            ),
        )

    def record_audit(
        self,
        actor: UserId,
        action: str,
        *,
        actor_display: str = "",
        object_type: str = "",
        object_id: str = "",
        details: dict[str, Any] | None = None,
    ) -> None:
        with self._write() as connection:
            self._require_role(connection, actor, "viewer")
            self._insert_audit(
                connection,
                actor=actor,
                actor_display=actor_display or actor.subject,
                action=action,
                object_type=object_type,
                object_id=object_id,
                details=details,
            )

    def audit_events(
        self,
        actor: UserId,
        *,
        target: UserId | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        if limit < 1 or limit > 1000:
            raise ValueError("limit must be between 1 and 1000")
        with self._read() as connection:
            role = self._require_role(connection, actor, "viewer")
            if target is not None and target != actor and role != "owner":
                raise PermissionDeniedError(
                    "Only owners can read another member's audit history"
                )
            effective = target
            if effective is None and role != "owner":
                effective = actor
            if effective is None:
                rows = connection.execute(
                    """
                    SELECT * FROM audit_events
                    WHERE api_instance = ? AND tree_id = ?
                    ORDER BY id DESC LIMIT ?
                    """,
                    (self.api_instance, self.tree_id, limit),
                ).fetchall()
            else:
                rows = connection.execute(
                    """
                    SELECT * FROM audit_events
                    WHERE api_instance = ? AND tree_id = ?
                      AND actor_issuer = ? AND actor_subject = ?
                    ORDER BY id DESC LIMIT ?
                    """,
                    (
                        self.api_instance,
                        self.tree_id,
                        effective.issuer,
                        effective.subject,
                        limit,
                    ),
                ).fetchall()
            return [self._audit_row(row) for row in rows]

    @staticmethod
    def _audit_row(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "actor": {
                "issuer": row["actor_issuer"],
                "subject": row["actor_subject"],
                "display": row["actor_display"],
            },
            "action": row["action"],
            "object_type": row["object_type"],
            "object_id": row["object_id"],
            "details": json.loads(row["details"] or "{}"),
            "created_at": row["created_at"],
        }

    # ------------------------------------------------------------------
    # Proposal helpers

    @staticmethod
    def _proposal_from_row(row: sqlite3.Row) -> Proposal:
        proposal = Proposal.model_validate(json.loads(row["payload"]))
        proposal.revision = int(row["revision"])
        return proposal

    @staticmethod
    def _visibility_sql(
        actor: UserId, *, prefix: str = ""
    ) -> tuple[str, tuple[str, str]]:
        column = f"{prefix}." if prefix else ""
        return (
            f"({column}visibility = 'tree' OR "
            f"({column}private_owner_issuer = ? AND "
            f"{column}private_owner_subject = ?))",
            (actor.issuer, actor.subject),
        )

    def _select_proposal(
        self,
        connection: sqlite3.Connection,
        proposal_id: str,
        actor: UserId,
    ) -> sqlite3.Row | None:
        visibility, params = self._visibility_sql(actor)
        return connection.execute(
            f"""
            SELECT * FROM proposals
            WHERE api_instance = ? AND tree_id = ? AND id = ?
              AND {visibility}
            """,
            (self.api_instance, self.tree_id, proposal_id, *params),
        ).fetchone()

    def _write_proposal(
        self,
        connection: sqlite3.Connection,
        proposal: Proposal,
        *,
        actor: UserId,
        revision: int,
        visibility: str = "tree",
        private_owner: UserId | None = None,
        created_by_issuer: str | None = None,
        created_by_subject: str | None = None,
        proposal_id: str | None = None,
        expect_existing: bool = False,
    ) -> None:
        record_id = proposal_id or proposal.id
        if proposal.id != record_id:
            raise PermissionDeniedError("Proposal ID is immutable")
        proposal.content_hash = proposal.compute_hash()
        payload = proposal.model_dump(mode="json")
        payload["id"] = record_id
        payload["revision"] = revision
        if expect_existing:
            cursor = connection.execute(
                """
                UPDATE proposals SET
                    revision = ?,
                    operation = ?,
                    status = ?,
                    object_type = ?,
                    title = ?,
                    updated_at = ?,
                    payload = ?
                WHERE api_instance = ? AND tree_id = ? AND id = ?
                """,
                (
                    revision,
                    proposal.operation,
                    proposal.status,
                    proposal.object_type,
                    proposal.title,
                    proposal.updated_at,
                    _json(payload),
                    self.api_instance,
                    self.tree_id,
                    record_id,
                ),
            )
            if cursor.rowcount != 1:
                raise ValueError(f"Proposal {record_id} not found")
        else:
            connection.execute(
                """
                INSERT INTO proposals(
                    api_instance, tree_id, id, revision, operation, status,
                    object_type, title, created_at, updated_at, created_by,
                    created_by_issuer, created_by_subject, visibility,
                    private_owner_issuer, private_owner_subject, payload
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    self.api_instance,
                    self.tree_id,
                    record_id,
                    revision,
                    proposal.operation,
                    proposal.status,
                    proposal.object_type,
                    proposal.title,
                    proposal.created_at,
                    proposal.updated_at,
                    proposal.created_by,
                    created_by_issuer or actor.issuer,
                    created_by_subject or actor.subject,
                    visibility,
                    private_owner.issuer if private_owner else None,
                    private_owner.subject if private_owner else None,
                    _json(payload),
                ),
            )
        # Comments are append-only in the review workflow.  Insert new rows only
        # so a later mutation by another member cannot reassign authorship.
        for comment in proposal.comments:
            connection.execute(
                """
                INSERT OR IGNORE INTO comments(
                    api_instance, tree_id, id, proposal_id, author,
                    author_issuer, author_subject, text, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    self.api_instance,
                    self.tree_id,
                    comment.id,
                    record_id,
                    comment.author,
                    actor.issuer,
                    actor.subject,
                    comment.text,
                    comment.created_at,
                ),
            )
        if proposal.decision is not None:
            existing_decision = connection.execute(
                """
                SELECT status, by, at, note FROM decisions
                WHERE api_instance = ? AND tree_id = ? AND proposal_id = ?
                """,
                (self.api_instance, self.tree_id, record_id),
            ).fetchone()
            unchanged = (
                existing_decision is not None
                and existing_decision["status"] == proposal.decision.status
                and existing_decision["by"] == proposal.decision.by
                and existing_decision["at"] == proposal.decision.at
                and existing_decision["note"] == proposal.decision.note
            )
            if not unchanged:
                connection.execute(
                    """
                    INSERT INTO decisions(
                        api_instance, tree_id, proposal_id, status, by,
                        by_issuer, by_subject, at, note
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(api_instance, tree_id, proposal_id)
                    DO UPDATE SET
                        status = excluded.status,
                        by = excluded.by,
                        by_issuer = excluded.by_issuer,
                        by_subject = excluded.by_subject,
                        at = excluded.at,
                        note = excluded.note
                    """,
                    (
                        self.api_instance,
                        self.tree_id,
                        record_id,
                        proposal.decision.status,
                        proposal.decision.by,
                        actor.issuer,
                        actor.subject,
                        proposal.decision.at,
                        proposal.decision.note,
                    ),
                )

    def proposal_exists(self, proposal_id: str) -> bool:
        """Return whether a proposal ID exists, regardless of visibility."""

        with self._read() as connection:
            self._require_initialized(connection)
            row = connection.execute(
                """
                SELECT 1 FROM proposals
                WHERE api_instance = ? AND tree_id = ? AND id = ?
                """,
                (self.api_instance, self.tree_id, proposal_id),
            ).fetchone()
            return row is not None

    def proposal_visible_to(
        self, proposal_id: str, user: UserId
    ) -> bool:
        """Return whether ``user`` may see the proposal (visibility only)."""

        with self._read() as connection:
            self._require_initialized(connection)
            return (
                self._select_proposal(connection, proposal_id, user)
                is not None
            )

    def create_proposal(
        self,
        proposal: Proposal,
        actor: UserId,
        *,
        visibility: str = "tree",
        private_owner: UserId | None = None,
        actor_display: str = "",
        preserve_timestamps: bool = False,
        trusted_import: bool = False,
    ) -> Proposal:
        if visibility not in {"tree", "private"}:
            raise ValueError("visibility must be 'tree' or 'private'")
        if visibility == "private" and private_owner is None:
            private_owner = actor
        with self._write() as connection:
            self._require_role(connection, actor, "commenter")
            if (
                proposal.status != "pending"
                or proposal.decision is not None
                or proposal.apply is not None
                or proposal.apply_history
                or proposal.comments
                or any(
                    entry.action not in {"created", "commented"}
                    for entry in proposal.history
                )
            ):
                self._require_role(connection, actor, "reviewer")
            if not trusted_import:
                labels = {actor.subject}
                if actor_display.strip():
                    labels.add(actor_display.strip())
                if proposal.created_by not in labels:
                    raise PermissionDeniedError(
                        "Proposal authorship must match the authenticated "
                        "caller"
                    )
                if any(
                    comment.author not in labels
                    for comment in proposal.comments
                ):
                    raise PermissionDeniedError(
                        "Comment authorship must match the authenticated "
                        "caller"
                    )
                for entry in proposal.history:
                    allowed = (
                        labels
                        if entry.action in {"created", "commented"}
                        else labels | {"system"}
                    )
                    if entry.actor not in allowed:
                        raise PermissionDeniedError(
                            "History attribution must match the "
                            "authenticated caller"
                        )
                if (
                    proposal.decision is not None
                    and proposal.decision.by not in labels
                ):
                    raise PermissionDeniedError(
                        "Decision attribution must match the authenticated "
                        "caller"
                    )
                if (
                    proposal.apply is not None
                    and proposal.apply.attempted_by not in labels
                ):
                    raise PermissionDeniedError(
                        "Apply attribution must match the authenticated "
                        "caller"
                    )
            existing = connection.execute(
                """
                SELECT 1 FROM proposals
                WHERE api_instance = ? AND tree_id = ? AND id = ?
                """,
                (self.api_instance, self.tree_id, proposal.id),
            ).fetchone()
            if existing is not None:
                raise ValueError("Proposal ID already exists")
            now = _now()
            proposal.created_at = proposal.created_at or now
            if not preserve_timestamps:
                proposal.updated_at = now
            proposal.revision = 1
            self._write_proposal(
                connection,
                proposal,
                actor=actor,
                revision=1,
                visibility=visibility,
                private_owner=private_owner,
            )
            self._insert_audit(
                connection,
                actor=actor,
                actor_display=actor_display or actor.subject,
                action="proposal_created",
                object_type="proposal",
                object_id=proposal.id,
                details={
                    "operation": proposal.operation,
                    "visibility": visibility,
                },
            )
            return proposal

    def get_proposal(
        self, proposal_id: str, actor: UserId
    ) -> Proposal | None:
        with self._read() as connection:
            self._require_role(connection, actor, "viewer")
            row = self._select_proposal(connection, proposal_id, actor)
            if row is None:
                return None
            proposal = self._proposal_from_row(row)
        return self._recover_stale(proposal, actor)

    def list_proposals(
        self, actor: UserId
    ) -> tuple[list[Proposal], list[str]]:
        with self._read() as connection:
            self._require_role(connection, actor, "viewer")
            visibility, params = self._visibility_sql(actor)
            rows = connection.execute(
                f"""
                SELECT * FROM proposals
                WHERE api_instance = ? AND tree_id = ?
                  AND {visibility}
                ORDER BY updated_at DESC, id
                """,
                (self.api_instance, self.tree_id, *params),
            ).fetchall()
            proposals: list[Proposal] = []
            skipped: list[str] = []
            for row in rows:
                try:
                    proposals.append(self._proposal_from_row(row))
                except Exception:
                    skipped.append(str(row["id"]))
        recovered = [self._recover_stale(item, actor) for item in proposals]
        return recovered, skipped

    def update_proposal(
        self,
        proposal_id: str,
        mutator: Callable[[Proposal], None],
        actor: UserId,
        *,
        expected_attempt_id: str | None = None,
        expected_revision: int | None = None,
        actor_display: str = "",
    ) -> Proposal:
        with self._write() as connection:
            self._require_role(connection, actor, "commenter")
            row = self._select_proposal(connection, proposal_id, actor)
            if row is None:
                raise ValueError(f"Proposal {proposal_id} not found")
            current_revision = int(row["revision"])
            if (
                expected_revision is not None
                and current_revision != expected_revision
            ):
                raise RevisionConflictError(
                    proposal_id, expected_revision, current_revision
                )
            proposal = self._proposal_from_row(row)
            if not proposal.integrity_ok():
                raise ValueError(
                    f"Proposal {proposal_id} failed its integrity check"
                )
            if expected_attempt_id is not None and (
                proposal.status != "applying"
                or proposal.apply is None
                or proposal.apply.attempt_id != expected_attempt_id
            ):
                raise ApplyAttemptError(
                    "This apply attempt is no longer active; verify the tree "
                    "before retrying."
                )
            before = proposal.model_copy(deep=True)
            mutator(proposal)
            if proposal.id != proposal_id:
                raise PermissionDeniedError(
                    "Proposal ID is immutable"
                )
            for field_name in (
                "created_by",
                "created_at",
                "schema_version",
            ):
                if getattr(proposal, field_name) != getattr(
                    before, field_name
                ):
                    raise PermissionDeniedError(
                        f"Proposal {field_name} is immutable"
                    )
            if _mutation_requires_reviewer(before, proposal):
                self._require_role(connection, actor, "reviewer")
            labels = {actor.subject}
            if actor_display.strip():
                labels.add(actor_display.strip())
            new_comments = proposal.comments[len(before.comments) :]
            if any(comment.author not in labels for comment in new_comments):
                raise PermissionDeniedError(
                    "Comment authorship must match the authenticated caller"
                )
            new_history = proposal.history[len(before.history) :]
            for entry in new_history:
                allowed = labels if entry.action == "commented" else (
                    labels | {"system"}
                )
                if entry.actor not in allowed:
                    raise PermissionDeniedError(
                        "History attribution must match the authenticated "
                        "caller"
                    )
            if (
                proposal.decision != before.decision
                and proposal.decision is not None
                and proposal.decision.by not in labels
            ):
                raise PermissionDeniedError(
                    "Decision attribution must match the authenticated caller"
                )
            if (
                proposal.apply != before.apply
                and proposal.apply is not None
                and proposal.apply.attempted_by not in labels
            ):
                raise PermissionDeniedError(
                    "Apply attribution must match the authenticated caller"
                )
            proposal.updated_at = _now()
            revision = current_revision + 1
            proposal.revision = revision
            self._write_proposal(
                connection,
                proposal,
                actor=actor,
                revision=revision,
                proposal_id=proposal_id,
                expect_existing=True,
            )
            return proposal

    def heartbeat(
        self,
        proposal_id: str,
        attempt_id: str,
        actor: UserId,
        lease: timedelta = STALE_APPLYING_AFTER,
    ) -> bool:
        with self._write() as connection:
            self._require_role(connection, actor, "reviewer")
            row = self._select_proposal(connection, proposal_id, actor)
            if row is None:
                return False
            proposal = self._proposal_from_row(row)
            if not proposal.integrity_ok():
                return False
            if (
                proposal.status != "applying"
                or proposal.apply is None
                or proposal.apply.attempt_id != attempt_id
            ):
                return False
            proposal.apply.lease_expires_at = (
                datetime.now(timezone.utc) + lease
            ).isoformat()
            self._write_proposal(
                connection,
                proposal,
                actor=actor,
                revision=int(row["revision"]),
                proposal_id=proposal_id,
                expect_existing=True,
            )
            return True

    def _recover_stale(
        self, proposal: Proposal, actor: UserId
    ) -> Proposal:
        if proposal.status != "applying":
            return proposal
        expiry = None
        if proposal.apply is not None:
            if proposal.apply.lease_expires_at:
                expiry = _parse_timestamp(proposal.apply.lease_expires_at)
            if expiry is None:
                attempted = _parse_timestamp(proposal.apply.attempted_at)
                if attempted is not None:
                    expiry = attempted + STALE_APPLYING_AFTER
        if expiry is None:
            updated = _parse_timestamp(proposal.updated_at)
            if updated is not None:
                expiry = updated + STALE_APPLYING_AFTER
        if expiry is None or datetime.now(timezone.utc) < expiry:
            return proposal
        expected_attempt = proposal.apply.attempt_id if proposal.apply else None
        expected_updated_at = proposal.updated_at
        with self._write() as connection:
            self._require_role(connection, actor, "viewer")
            row = self._select_proposal(connection, proposal.id, actor)
            if row is None:
                return proposal
            current = self._proposal_from_row(row)
            if current.status != "applying":
                return current
            if not current.integrity_ok():
                return current
            current_attempt = (
                current.apply.attempt_id if current.apply else None
            )
            if current_attempt != expected_attempt:
                return current
            if current.updated_at != expected_updated_at:
                return current
            now = _now()
            if current.operation in {"create", "merge"}:
                current.status = "needs_reconciliation"
                message = (
                    "Apply was interrupted and its outcome is unknown. "
                    "Verify the tree, then use reconcile=true before retrying."
                )
            else:
                current.status = "failed"
                message = (
                    "Apply was interrupted. Verify the tree before retrying; "
                    "the update may already have reached Gramps."
                )
            if current.apply is not None:
                current.apply.error = message
                current.apply.lease_expires_at = None
            from .review_store import HistoryEntry

            current.history.append(
                HistoryEntry(
                    at=now,
                    action="recovered_stale_apply",
                    actor="system",
                    details={"status": current.status},
                )
            )
            current.updated_at = now
            revision = int(row["revision"]) + 1
            current.revision = revision
            self._write_proposal(
                connection,
                current,
                actor=actor,
                revision=revision,
                proposal_id=current.id,
                expect_existing=True,
            )
            self._insert_audit(
                connection,
                actor=actor,
                actor_display=actor.subject,
                action="recovered_stale_apply",
                object_type="proposal",
                object_id=current.id,
                details={"status": current.status},
            )
            return current

    # ------------------------------------------------------------------
    # Assignments

    def create_assignment(
        self,
        actor: UserId,
        proposal_id: str,
        assignee: UserId,
        *,
        note: str = "",
        actor_display: str = "",
    ) -> dict[str, Any]:
        with self._write() as connection:
            self._require_role(connection, actor, "reviewer")
            if self._select_proposal(connection, proposal_id, actor) is None:
                raise ValueError(f"Proposal {proposal_id} not found")
            if self._role(connection, assignee) is None:
                raise MembershipRequiredError(
                    "The assignee is not a collaboration member"
                )
            now = _now()
            assignment_id = f"asgn_{secrets.token_hex(8)}"
            connection.execute(
                """
                INSERT INTO assignments(
                    api_instance, tree_id, id, proposal_id,
                    assignee_issuer, assignee_subject,
                    assigned_by_issuer, assigned_by_subject,
                    note, status, created_at, updated_at, revision
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?, 1)
                """,
                (
                    self.api_instance,
                    self.tree_id,
                    assignment_id,
                    proposal_id,
                    assignee.issuer,
                    assignee.subject,
                    actor.issuer,
                    actor.subject,
                    note,
                    now,
                    now,
                ),
            )
            self._insert_audit(
                connection,
                actor=actor,
                actor_display=actor_display or actor.subject,
                action="assignment_created",
                object_type="assignment",
                object_id=assignment_id,
                details={
                    "proposal_id": proposal_id,
                    "assignee": f"{assignee.issuer}\n{assignee.subject}",
                },
            )
            return {
                "id": assignment_id,
                "proposal_id": proposal_id,
                "assignee": {
                    "issuer": assignee.issuer,
                    "subject": assignee.subject,
                },
                "assigned_by": {
                    "issuer": actor.issuer,
                    "subject": actor.subject,
                },
                "note": note,
                "status": "open",
                "created_at": now,
                "updated_at": now,
                "revision": 1,
            }

    def list_assignments(
        self,
        actor: UserId,
        *,
        proposal_id: str | None = None,
        assignee: UserId | None = None,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        with self._read() as connection:
            self._require_role(connection, actor, "viewer")
            visibility, params = self._visibility_sql(actor, prefix="p")
            clauses = ["p.api_instance = ?", "p.tree_id = ?", visibility]
            values: list[Any] = [
                self.api_instance,
                self.tree_id,
                *params,
            ]
            if proposal_id is not None:
                clauses.append("a.proposal_id = ?")
                values.append(proposal_id)
            if assignee is not None:
                clauses.append(
                    "a.assignee_issuer = ? AND a.assignee_subject = ?"
                )
                values.extend([assignee.issuer, assignee.subject])
            if status is not None:
                clauses.append("a.status = ?")
                values.append(status)
            rows = connection.execute(
                f"""
                SELECT a.* FROM assignments a
                JOIN proposals p
                  ON p.api_instance = a.api_instance
                 AND p.tree_id = a.tree_id
                 AND p.id = a.proposal_id
                WHERE {' AND '.join(clauses)}
                ORDER BY a.created_at DESC, a.id
                """,
                values,
            ).fetchall()
            return [self._assignment_row(row) for row in rows]

    @staticmethod
    def _assignment_row(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "proposal_id": row["proposal_id"],
            "assignee": {
                "issuer": row["assignee_issuer"],
                "subject": row["assignee_subject"],
            },
            "assigned_by": {
                "issuer": row["assigned_by_issuer"],
                "subject": row["assigned_by_subject"],
            },
            "note": row["note"],
            "status": row["status"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "revision": int(row["revision"]),
        }

    def update_assignment(
        self,
        actor: UserId,
        assignment_id: str,
        status: str,
        *,
        expected_revision: int | None = None,
        actor_display: str = "",
    ) -> dict[str, Any]:
        if status not in {"open", "done", "cancelled"}:
            raise ValueError("status must be open, done, or cancelled")
        with self._write() as connection:
            role = self._require_role(connection, actor, "viewer")
            visibility, params = self._visibility_sql(actor, prefix="p")
            row = connection.execute(
                f"""
                SELECT a.* FROM assignments a
                JOIN proposals p
                  ON p.api_instance = a.api_instance
                 AND p.tree_id = a.tree_id
                 AND p.id = a.proposal_id
                WHERE a.api_instance = ? AND a.tree_id = ? AND a.id = ?
                  AND {visibility}
                """,
                (
                    self.api_instance,
                    self.tree_id,
                    assignment_id,
                    *params,
                ),
            ).fetchone()
            if row is None:
                raise ValueError(f"Assignment {assignment_id} not found")
            is_assignee = (
                row["assignee_issuer"] == actor.issuer
                and row["assignee_subject"] == actor.subject
            )
            if ROLE_RANK[role] < ROLE_RANK["reviewer"] and not is_assignee:
                raise PermissionDeniedError(
                    "Only a reviewer or the assignee can update an assignment"
                )
            if is_assignee and ROLE_RANK[role] < ROLE_RANK["reviewer"]:
                if status not in {"done", "open"}:
                    raise PermissionDeniedError(
                        "Assignees may only mark an assignment done or reopen it"
                    )
            revision = int(row["revision"])
            if (
                expected_revision is not None
                and revision != expected_revision
            ):
                raise RevisionConflictError(
                    assignment_id, expected_revision, revision
                )
            now = _now()
            connection.execute(
                """
                UPDATE assignments
                SET status = ?, updated_at = ?, revision = ?
                WHERE api_instance = ? AND tree_id = ? AND id = ?
                """,
                (
                    status,
                    now,
                    revision + 1,
                    self.api_instance,
                    self.tree_id,
                    assignment_id,
                ),
            )
            self._insert_audit(
                connection,
                actor=actor,
                actor_display=actor_display or actor.subject,
                action="assignment_updated",
                object_type="assignment",
                object_id=assignment_id,
                details={"status": status},
            )
            updated = dict(self._assignment_row(row))
            updated.update(
                {"status": status, "updated_at": now, "revision": revision + 1}
            )
            return updated

    # ------------------------------------------------------------------
    # Mentions and notifications

    def add_mentions(
        self,
        actor: UserId,
        proposal_id: str,
        comment_id: str | None,
        mentioned: Sequence[UserId],
        *,
        actor_display: str = "",
    ) -> list[dict[str, Any]]:
        if not mentioned:
            return []
        now = _now()
        created: list[dict[str, Any]] = []
        with self._write() as connection:
            self._require_role(connection, actor, "commenter")
            if self._select_proposal(connection, proposal_id, actor) is None:
                raise ValueError(f"Proposal {proposal_id} not found")
            for user in mentioned:
                if self._role(connection, user) is None:
                    continue
                # A mention must not disclose a private proposal to a member
                # who cannot see it.  This mirrors create_notifications().
                if (
                    self._select_proposal(connection, proposal_id, user)
                    is None
                ):
                    continue
                mention_id = f"mnt_{secrets.token_hex(8)}"
                connection.execute(
                    """
                    INSERT INTO mentions(
                        api_instance, tree_id, id, proposal_id, comment_id,
                        mentioned_issuer, mentioned_subject,
                        mentioned_by_issuer, mentioned_by_subject,
                        created_at, acknowledged_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                    """,
                    (
                        self.api_instance,
                        self.tree_id,
                        mention_id,
                        proposal_id,
                        comment_id,
                        user.issuer,
                        user.subject,
                        actor.issuer,
                        actor.subject,
                        now,
                    ),
                )
                created.append(
                    {
                        "id": mention_id,
                        "proposal_id": proposal_id,
                        "comment_id": comment_id,
                        "mentioned": {
                            "issuer": user.issuer,
                            "subject": user.subject,
                        },
                        "created_at": now,
                    }
                )
            if created:
                self._insert_audit(
                    connection,
                    actor=actor,
                    actor_display=actor_display or actor.subject,
                    action="mentions_added",
                    object_type="proposal",
                    object_id=proposal_id,
                    details={"count": len(created)},
                )
        return created

    def list_mentions(
        self,
        actor: UserId,
        *,
        unread_only: bool = False,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        if limit < 1 or limit > 1000:
            raise ValueError("limit must be between 1 and 1000")
        with self._read() as connection:
            self._require_role(connection, actor, "viewer")
            clause = ""
            if unread_only:
                clause = "AND m.acknowledged_at IS NULL"
            rows = connection.execute(
                f"""
                SELECT m.* FROM mentions m
                JOIN proposals p
                  ON p.api_instance = m.api_instance
                 AND p.tree_id = m.tree_id
                 AND p.id = m.proposal_id
                WHERE m.api_instance = ? AND m.tree_id = ?
                  AND m.mentioned_issuer = ? AND m.mentioned_subject = ?
                  AND (p.visibility = 'tree'
                       OR (p.private_owner_issuer = ?
                           AND p.private_owner_subject = ?))
                  {clause}
                ORDER BY m.created_at DESC, m.id
                LIMIT ?
                """,
                (
                    self.api_instance,
                    self.tree_id,
                    actor.issuer,
                    actor.subject,
                    actor.issuer,
                    actor.subject,
                    limit,
                ),
            ).fetchall()
            return [
                {
                    "id": row["id"],
                    "proposal_id": row["proposal_id"],
                    "comment_id": row["comment_id"],
                    "mentioned_by": {
                        "issuer": row["mentioned_by_issuer"],
                        "subject": row["mentioned_by_subject"],
                    },
                    "created_at": row["created_at"],
                    "acknowledged_at": row["acknowledged_at"],
                }
                for row in rows
            ]

    def acknowledge_mentions(
        self, actor: UserId, mention_ids: Sequence[str] | None = None
    ) -> int:
        with self._write() as connection:
            self._require_role(connection, actor, "viewer")
            now = _now()
            if mention_ids:
                placeholders = ",".join("?" for _ in mention_ids)
                cursor = connection.execute(
                    f"""
                    UPDATE mentions SET acknowledged_at = ?
                    WHERE api_instance = ? AND tree_id = ?
                      AND mentioned_issuer = ? AND mentioned_subject = ?
                      AND acknowledged_at IS NULL
                      AND id IN ({placeholders})
                    """,
                    (
                        now,
                        self.api_instance,
                        self.tree_id,
                        actor.issuer,
                        actor.subject,
                        *mention_ids,
                    ),
                )
            else:
                cursor = connection.execute(
                    """
                    UPDATE mentions SET acknowledged_at = ?
                    WHERE api_instance = ? AND tree_id = ?
                      AND mentioned_issuer = ? AND mentioned_subject = ?
                      AND acknowledged_at IS NULL
                    """,
                    (
                        now,
                        self.api_instance,
                        self.tree_id,
                        actor.issuer,
                        actor.subject,
                    ),
                )
            return int(cursor.rowcount or 0)

    def create_notifications(
        self,
        recipients: Iterable[UserId],
        *,
        kind: str,
        proposal_id: str | None,
        actor: UserId,
        payload: dict[str, Any] | None = None,
    ) -> int:
        now = _now()
        count = 0
        with self._write() as connection:
            self._require_role(connection, actor, "commenter")
            if (
                proposal_id is not None
                and self._select_proposal(connection, proposal_id, actor)
                is None
            ):
                raise ValueError(f"Proposal {proposal_id} not found")
            for recipient in recipients:
                if self._role(connection, recipient) is None:
                    continue
                if (
                    proposal_id is not None
                    and self._select_proposal(
                        connection, proposal_id, recipient
                    )
                    is None
                ):
                    continue
                connection.execute(
                    """
                    INSERT INTO notifications(
                        api_instance, tree_id, id, recipient_issuer,
                        recipient_subject, kind, proposal_id,
                        actor_issuer, actor_subject, payload,
                        created_at, read_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                    """,
                    (
                        self.api_instance,
                        self.tree_id,
                        f"ntf_{secrets.token_hex(8)}",
                        recipient.issuer,
                        recipient.subject,
                        kind,
                        proposal_id,
                        actor.issuer,
                        actor.subject,
                        _json(payload or {}),
                        now,
                    ),
                )
                count += 1
        return count

    def list_notifications(
        self,
        actor: UserId,
        *,
        unread_only: bool = False,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        if limit < 1 or limit > 1000:
            raise ValueError("limit must be between 1 and 1000")
        with self._read() as connection:
            self._require_role(connection, actor, "viewer")
            clause = "AND read_at IS NULL" if unread_only else ""
            rows = connection.execute(
                f"""
                SELECT * FROM notifications
                WHERE api_instance = ? AND tree_id = ?
                  AND recipient_issuer = ? AND recipient_subject = ?
                  {clause}
                ORDER BY created_at DESC, id
                LIMIT ?
                """,
                (
                    self.api_instance,
                    self.tree_id,
                    actor.issuer,
                    actor.subject,
                    limit,
                ),
            ).fetchall()
            return [
                {
                    "id": row["id"],
                    "kind": row["kind"],
                    "proposal_id": row["proposal_id"],
                    "actor": {
                        "issuer": row["actor_issuer"],
                        "subject": row["actor_subject"],
                    },
                    "payload": json.loads(row["payload"] or "{}"),
                    "created_at": row["created_at"],
                    "read_at": row["read_at"],
                }
                for row in rows
            ]

    def acknowledge_notifications(
        self,
        actor: UserId,
        notification_ids: Sequence[str] | None = None,
    ) -> int:
        with self._write() as connection:
            self._require_role(connection, actor, "viewer")
            now = _now()
            if notification_ids:
                placeholders = ",".join("?" for _ in notification_ids)
                cursor = connection.execute(
                    f"""
                    UPDATE notifications SET read_at = ?
                    WHERE api_instance = ? AND tree_id = ?
                      AND recipient_issuer = ? AND recipient_subject = ?
                      AND read_at IS NULL
                      AND id IN ({placeholders})
                    """,
                    (
                        now,
                        self.api_instance,
                        self.tree_id,
                        actor.issuer,
                        actor.subject,
                        *notification_ids,
                    ),
                )
            else:
                cursor = connection.execute(
                    """
                    UPDATE notifications SET read_at = ?
                    WHERE api_instance = ? AND tree_id = ?
                      AND recipient_issuer = ? AND recipient_subject = ?
                      AND read_at IS NULL
                    """,
                    (
                        now,
                        self.api_instance,
                        self.tree_id,
                        actor.issuer,
                        actor.subject,
                    ),
                )
            return int(cursor.rowcount or 0)

    def for_actor(
        self, actor: UserId, *, actor_display: str = ""
    ) -> CollaborationReviewStore:
        """Return a review-protocol adapter bound to ``actor``."""

        return CollaborationReviewStore(
            self, actor, actor_display=actor_display
        )


class CollaborationReviewStore:
    """Adapt :class:`CollaborationStore` to the review-store protocol.

    The adapter is bound to one authenticated actor and one tree.  It exposes
    the same methods as :class:`gramps_mcp.review_store.ReviewStore` so the
    existing review workflow can run unchanged, while every operation is
    authorized inside the SQLite store.
    """

    def __init__(
        self,
        store: CollaborationStore,
        actor: UserId,
        *,
        actor_display: str = "",
    ) -> None:
        self.store = store
        self.actor = actor
        self.actor_display = actor_display or actor.subject
        self.root = store.path.parent

    @property
    def tenant_id(self) -> TenantId:
        return self.store.tenant_id

    def close(self) -> None:
        self.store.close()

    def create(self, proposal: Proposal) -> Proposal:
        return self.store.create_proposal(
            proposal, self.actor, actor_display=self.actor_display
        )

    def get(self, proposal_id: str) -> Proposal | None:
        return self.store.get_proposal(proposal_id, self.actor)

    def list_all(self) -> tuple[list[Proposal], list[str]]:
        return self.store.list_proposals(self.actor)

    def update(
        self,
        proposal_id: str,
        mutator: Callable[[Proposal], None],
        *,
        expected_attempt_id: str | None = None,
        expected_revision: int | None = None,
    ) -> Proposal:
        return self.store.update_proposal(
            proposal_id,
            mutator,
            self.actor,
            expected_attempt_id=expected_attempt_id,
            expected_revision=expected_revision,
            actor_display=self.actor_display,
        )

    def heartbeat(
        self,
        proposal_id: str,
        attempt_id: str,
        lease: timedelta = STALE_APPLYING_AFTER,
    ) -> bool:
        return self.store.heartbeat(
            proposal_id, attempt_id, self.actor, lease
        )


__all__ = [
    "AUDIT_READ_ALL_PERMISSION",
    "AUDIT_READ_PERMISSION",
    "COLLABORATION_SCHEMA_VERSION",
    "ROLES",
    "ROLE_PERMISSIONS",
    "ROLE_RANK",
    "AlreadyInitializedError",
    "CollaborationError",
    "CollaborationReviewStore",
    "CollaborationStore",
    "MembershipRequiredError",
    "PermissionDeniedError",
    "RevisionConflictError",
    "WorkspaceNotInitializedError",
    "collaboration_base_dir",
    "collaboration_db_path",
    "parse_bootstrap_owner",
    "permissions_for_role",
]
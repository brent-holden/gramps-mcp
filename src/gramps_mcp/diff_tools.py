"""MCP-facing tools for GEDCOM/tree diff-and-merge.

``server.py`` registers the three read tools through ``READ_TOOLS`` and the
six local-write tools plus the write-gated apply/undo tools through
:func:`register_diff_tools`. Tool-name sets live in ``toolsets`` so gating
and the ``review`` category stay in one place.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import secrets
from collections.abc import Iterable, Mapping
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any, Literal, cast
from urllib.parse import quote

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from .audit import audit_tool, confirm_or_elicit
from .client import GrampsApiError, GrampsClient
from .csv_io import CsvError, read_csv, snapshot_from_csv
from .diff import (
    ApplyPlan,
    ApplyState,
    Change,
    Conflict,
    DiffOptions,
    DiffSession,
    PlannedOperation,
    UndoState,
    build_apply_plan,
    compare_snapshots,
    compute_plan_hash,
    new_diff_id,
    redact_change_for_output,
    redact_conflict_for_output,
    resolve_conflict,
)
from .diff_store import DiffStore, RevisionConflictError
from .extras_write import _read_upload
from .gedcom import parse_gedcom
from .matching import MatchOptions, match_records
from .merge import (
    _EMPTY as _STATE_EMPTY,
    WORKBENCH_PLAN_KEY,
    _check_undo,
    _find_transaction_id,
    _history,
    _latest_transaction_id,
    _strip_state_defaults,
    _transaction_changes,
    execute_merge_plan,
    record_fingerprint,
)
from .privacy import PrivacyPolicy, _coerce_policy, resolve_living_status
from .profiles import load_profile_registry
from .review_store import (
    STALE_APPLYING_AFTER,
    ApplyAttemptError,
    BaseState,
    Proposal,
    new_attempt_id,
    new_proposal_id,
)
from .shared import (
    DESTRUCTIVE_WRITE,
    LOCAL_WRITE,
    OBJECT_PATHS,
    READ_ONLY,
    ChangeId,
    DiffSessionId,
    WritableObjectType,
    client,
    settings,
    tool_errors,
)
from .tool_catalog import compose_description
from .toolsets import (
    DIFF_LOCAL_WRITE_TOOL_NAMES,
    DIFF_READ_TOOL_NAMES,
    DIFF_TOOL_NAMES,
    DIFF_WRITE_TOOL_NAMES,
    tool_enabled,
)
from .tree_model import (
    CanonicalRecord,
    TreeSnapshot,
    from_gedcom,
    from_gramps_objects,
    validate_payload,
)
from .tree_reader import read_gramps_tree, read_transaction_bounds
from .write_journal import current_recorder
from .write_safety import journal_tool
from .writes import _create, _delete, _update

DIFF_TITLES = {
    "gramps_compare_gedcom": "Compare a GEDCOM file",
    "gramps_compare_csv": "Compare a CSV file",
    "gramps_compare_trees": "Compare another tree",
    "gramps_list_diff_sessions": "List diff sessions",
    "gramps_get_diff_session": "Get a diff session",
    "gramps_get_diff_change": "Get a diff change",
    "gramps_resolve_diff": "Resolve diff conflicts",
    "gramps_select_diff_changes": "Select diff changes",
    "gramps_discard_diff_session": "Discard a diff session",
    "gramps_diff_to_proposals": "Convert diff changes to proposals",
    "gramps_apply_diff": "Apply a diff plan",
    "gramps_undo_diff": "Undo an applied diff",
}

OPEN_WORLD_LOCAL_WRITE = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=False,
    open_world_hint=True,
)


@dataclass(frozen=True, slots=True)
class DiffRuntimeConfig:
    """Diff settings.

    Tools build this from ``config.Settings`` via :meth:`from_settings`;
    :meth:`from_env` remains as a fallback for partial settings objects.
    """

    root: Path
    max_bytes: int = 64 * 1024 * 1024
    max_records: int = 50_000
    max_changes: int = 100_000
    max_sessions: int = 1_000
    max_apply_changes: int = 5_000
    retention_days: int = 30
    fuzzy_threshold: float = 0.82
    auto_match_threshold: float = 0.93
    match_margin: float = 0.05
    max_candidates: int = 10
    deletion_min_match_ratio: float = 0.8
    allowed_profiles: tuple[str, ...] = ()
    allow_deletions: bool = False

    @classmethod
    def from_env(cls) -> "DiffRuntimeConfig":
        def env_int(name: str, default: int, low: int, high: int) -> int:
            try:
                value = int(os.environ.get(name, str(default)))
            except ValueError:
                value = default
            return max(low, min(value, high))

        def env_float(name: str, default: float, low: float, high: float) -> float:
            try:
                value = float(os.environ.get(name, str(default)))
            except ValueError:
                value = default
            return max(low, min(value, high))

        def env_bool(name: str, default: bool) -> bool:
            value = os.environ.get(name)
            if value is None:
                return default
            return value.strip().lower() in {"1", "true", "yes", "on"}

        root_value = os.environ.get("GRAMPS_MCP_DIFF_DIR")
        if root_value:
            root = Path(root_value).expanduser()
        else:
            state_home = Path(
                os.environ.get("XDG_STATE_HOME", "~/.local/state")
            ).expanduser()
            root = state_home / "gramps-mcp" / "diffs"
        allowed = tuple(
            item.strip()
            for item in os.environ.get("GRAMPS_MCP_DIFF_ALLOWED_PROFILES", "").split(
                ","
            )
            if item.strip()
        )
        return cls(
            root=root,
            max_bytes=env_int(
                "GRAMPS_MCP_DIFF_MAX_BYTES", 64 * 1024 * 1024, 1, 1024**3
            ),
            max_records=env_int("GRAMPS_MCP_DIFF_MAX_RECORDS", 50_000, 1, 1_000_000),
            max_changes=env_int("GRAMPS_MCP_DIFF_MAX_CHANGES", 100_000, 1, 1_000_000),
            max_sessions=env_int("GRAMPS_MCP_DIFF_MAX_SESSIONS", 1_000, 1, 100_000),
            max_apply_changes=env_int(
                "GRAMPS_MCP_DIFF_MAX_APPLY_CHANGES", 5_000, 1, 100_000
            ),
            retention_days=env_int("GRAMPS_MCP_DIFF_RETENTION_DAYS", 30, 0, 3650),
            fuzzy_threshold=env_float(
                "GRAMPS_MCP_DIFF_FUZZY_THRESHOLD", 0.82, 0.0, 1.0
            ),
            auto_match_threshold=env_float(
                "GRAMPS_MCP_DIFF_AUTO_MATCH_THRESHOLD", 0.93, 0.0, 1.0
            ),
            match_margin=env_float("GRAMPS_MCP_DIFF_MATCH_MARGIN", 0.05, 0.0, 1.0),
            max_candidates=env_int("GRAMPS_MCP_DIFF_MAX_CANDIDATES", 10, 1, 100),
            deletion_min_match_ratio=env_float(
                "GRAMPS_MCP_DIFF_DELETION_MIN_MATCH_RATIO", 0.8, 0.0, 1.0
            ),
            allowed_profiles=allowed,
            allow_deletions=env_bool("GRAMPS_MCP_DIFF_ALLOW_DELETIONS", False),
        )

    @classmethod
    def from_settings(cls, runtime: Any) -> "DiffRuntimeConfig":
        """Build diff settings from the integrated ``config.Settings``.

        Falls back to environment-derived values for callers that provide a
        partial settings object (for example tests with a SimpleNamespace).
        """

        base = cls.from_env()

        def setting(name: str, default: Any) -> Any:
            value = getattr(runtime, name, None)
            return default if value is None else value

        return cls(
            root=Path(setting("diff_dir", base.root)),
            max_bytes=int(setting("diff_max_bytes", base.max_bytes)),
            max_records=int(setting("diff_max_records", base.max_records)),
            max_changes=int(setting("diff_max_changes", base.max_changes)),
            max_sessions=int(setting("diff_max_sessions", base.max_sessions)),
            max_apply_changes=int(
                setting("diff_max_apply_changes", base.max_apply_changes)
            ),
            retention_days=int(setting("diff_retention_days", base.retention_days)),
            fuzzy_threshold=float(
                setting("diff_fuzzy_threshold", base.fuzzy_threshold)
            ),
            auto_match_threshold=float(
                setting("diff_auto_match_threshold", base.auto_match_threshold)
            ),
            match_margin=float(setting("diff_match_margin", base.match_margin)),
            max_candidates=int(setting("diff_max_candidates", base.max_candidates)),
            deletion_min_match_ratio=float(
                setting(
                    "diff_deletion_min_match_ratio",
                    base.deletion_min_match_ratio,
                )
            ),
            allowed_profiles=tuple(
                setting("diff_allowed_profiles", base.allowed_profiles)
            ),
            allow_deletions=bool(setting("diff_allow_deletions", base.allow_deletions)),
        )


def _runtime(ctx: Context | None = None) -> DiffRuntimeConfig:
    if ctx is not None:
        try:
            config = DiffRuntimeConfig.from_settings(settings(ctx))
        except Exception:
            config = None
        if config is not None:
            from .shared import identity_mode, tenant_paths

            if identity_mode(ctx) != "local":
                return replace(config, root=tenant_paths(ctx).diff_dir)
            return config
    return DiffRuntimeConfig.from_env()


def _store(ctx: Context | None = None) -> DiffStore:
    if ctx is None:
        return DiffStore(_runtime(None).root)
    from .tenancy import diff_store

    return diff_store(ctx)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _actor(ctx: Context, actor: str | None) -> str:
    try:
        from .shared import identity_mode, principal

        if identity_mode(ctx) != "local":
            return principal(ctx).audit_actor[:100]
    except Exception:
        pass
    if actor:
        return actor.strip()[:100] or "local"
    configured = os.environ.get("GRAMPS_MCP_DIFF_ACTOR")
    if configured:
        return configured.strip()[:100] or "local"
    try:
        return str(settings(ctx).review_actor or "local")[:100]
    except Exception:
        return "local"


def _load_session_or_error(store: DiffStore, session_id: str) -> DiffSession:
    try:
        session = store.get(session_id)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc
    if session is None:
        raise ToolError(f"Diff session {session_id} not found")
    return session


def _attach_working(store: DiffStore, session: DiffSession) -> DiffSession:
    session.changes = store.load_changes(session.id)
    session.conflicts = store.load_conflicts(session.id)
    session.incoming_snapshot = store.load_snapshot(session.id, "incoming")
    session.current_snapshot = store.load_snapshot(session.id, "current")
    session.source_snapshot = store.load_snapshot(session.id, "source")
    return session


def _load_working(store: DiffStore, session_id: str) -> DiffSession:
    return _attach_working(store, _load_session_or_error(store, session_id))


def _persist_working(
    store: DiffStore,
    session: DiffSession,
    *,
    expected_revision: int | None,
    changes: list[Change],
    conflicts: list[Conflict],
) -> DiffSession:
    def mutator(current: DiffSession) -> None:
        current.changes = changes
        current.conflicts = conflicts
        current.plan_hash = compute_plan_hash(current)

    updated = store.save_working(
        session.id,
        changes,
        conflicts,
        mutator=mutator,
        expected_revision=expected_revision,
        bump_revision=True,
    )
    session.revision = updated.revision
    session.plan_hash = updated.plan_hash
    session.updated_at = updated.updated_at
    session.content_hash = updated.content_hash
    return session


def _policy_for(session: DiffSession, override: dict[str, Any] | None) -> PrivacyPolicy:
    base = {
        "include_private": False,
        "living": "full_name_only",
        "years_after_death": 0,
    }
    configured = session.options.get("privacy")
    if isinstance(configured, dict):
        base.update(configured)
    if isinstance(override, PrivacyPolicy):
        return override
    if override:
        base.update(override)
    return _coerce_policy(base)


def _clamp_policy_for_context(
    ctx: Context, tool_name: str, policy: PrivacyPolicy
) -> PrivacyPolicy:
    """Clamp a stored/per-call policy to the server floor at read time."""

    from .privacy_mode import ENFORCED_MODES, ServerPrivacy, clamp_policy

    try:
        lifespan = ctx.request_context.lifespan_context
    except Exception:
        lifespan = {}
    server = lifespan.get("privacy")
    if not isinstance(server, ServerPrivacy):
        settings_obj = lifespan.get("settings")
        server = (
            ServerPrivacy.from_settings(settings_obj)
            if settings_obj is not None
            else ServerPrivacy.from_env()
        )
    if server.mode_for(tool_name) not in ENFORCED_MODES:
        return policy
    clamped, _warnings = clamp_policy(server.policy, policy)
    return clamped


_LIVING_RELATED_TYPES = frozenset(
    {"event", "note", "citation", "media", "place", "family"}
)


def _estimate_living_record(record: CanonicalRecord) -> bool:
    """Estimate living status for an incoming-only person; fail closed."""

    if isinstance(record.facts.get("death"), dict):
        return False
    birth_year = record.facts.get("birth_year")
    if not isinstance(birth_year, int):
        birth = record.facts.get("birth")
        date = birth.get("date") if isinstance(birth, dict) else None
        dateval = date.get("dateval") if isinstance(date, dict) else None
        if isinstance(dateval, list) and len(dateval) >= 3:
            birth_year = dateval[2] if isinstance(dateval[2], int) else None
    if isinstance(birth_year, int) and birth_year > 0:
        if datetime.now(timezone.utc).year - birth_year > 110:
            return False
    return True


def _owning_people(
    session: DiffSession | None, change: Change
) -> list[CanonicalRecord]:
    """Find people that reference a related record through any ref path."""

    if session is None:
        return []
    targets: set[str] = set()
    if change.current_key:
        targets.add(change.current_key)
    if change.incoming_key:
        targets.add(change.incoming_key)
    if change.handle:
        targets.add(f"{change.object_type}:{change.handle}")
    if not targets:
        return []
    owners: dict[str, CanonicalRecord] = {}
    for snapshot in (session.current_snapshot, session.incoming_snapshot):
        if snapshot is None:
            continue
        reverse: dict[str, set[str]] = {}
        for key, snapshot_record in snapshot.records.items():
            for ref_targets in snapshot_record.refs.values():
                for target in ref_targets:
                    reverse.setdefault(target, set()).add(key)
        queue = list(targets)
        seen: set[str] = set()
        while queue:
            key = queue.pop()
            if key in seen:
                continue
            seen.add(key)
            current_record = snapshot.records.get(key)
            if current_record is not None and current_record.object_type == "person":
                owners.setdefault(current_record.key, current_record)
                # Do not walk through a person to their relatives; the
                # person is the privacy owner of the related record.
                continue
            for parent in reverse.get(key, ()):
                if parent not in seen:
                    queue.append(parent)
    return list(owners.values())


async def _living_for_change(
    ctx: Context,
    change: Change,
    policy: PrivacyPolicy,
    cache: dict[str, bool | None],
    session: DiffSession | None = None,
) -> bool | None:
    if policy.living == "include_all":
        return None
    if change.object_type == "person":
        if change.handle:
            if change.handle in cache:
                return cache[change.handle]
            living, _ = await resolve_living_status(ctx, change.handle, policy)
            cache[change.handle] = living
            return living
        # Incoming-only people have no living endpoint.  Estimate from
        # birth/death facts and fail closed when the answer is unknown.
        person_record = None
        if session is not None and session.incoming_snapshot is not None:
            person_record = session.incoming_snapshot.records.get(
                change.incoming_key or ""
            )
        if person_record is not None:
            return _estimate_living_record(person_record)
        return True
    if change.object_type not in _LIVING_RELATED_TYPES:
        return None
    owners = _owning_people(session, change)
    if not owners:
        return None
    current_handles: set[str] = set()
    if session is not None and session.current_snapshot is not None:
        current_handles = {
            record.handle
            for record in session.current_snapshot.records.values()
            if record.handle
        }
    saw_dead = False
    truncated = len(owners) > 50
    for owner in owners[:50]:
        if owner.handle and owner.handle in current_handles:
            if owner.handle in cache:
                living = cache[owner.handle]
            else:
                living, _ = await resolve_living_status(ctx, owner.handle, policy)
                cache[owner.handle] = living
        else:
            living = _estimate_living_record(owner)
        if living is not False:
            # Unknown status fails closed.
            return True
        saw_dead = True
    if truncated:
        # Unexamined owners may be living; fail closed.
        return True
    return False if saw_dead else None


def _session_summary(session: DiffSession) -> dict[str, Any]:
    return {
        "id": session.id,
        "status": session.status,
        "created_at": session.created_at,
        "updated_at": session.updated_at,
        "created_by": session.created_by,
        "source": session.source,
        "base": session.base,
        "stats": session.stats,
        "revision": session.revision,
        "plan_hash": session.plan_hash,
        "warnings": session.warnings,
        "apply_status": session.apply.status if session.apply else None,
        "undo_status": session.undo.status if session.undo else None,
    }


class _ReadOnlyClient:
    """A GET-only facade used for tree-to-tree comparison."""

    def __init__(self, inner: GrampsClient):
        self._inner = inner
        self.settings = inner.settings

    async def get_json(self, path: str, **kwargs: Any) -> Any:
        return await self._inner.get_json(path, **kwargs)

    async def get_response(self, path: str, **kwargs: Any) -> Any:
        return await self._inner.get_response(path, **kwargs)

    async def get_list(self, path: str, **kwargs: Any) -> Any:
        return await self._inner.get_list(path, **kwargs)

    async def get_many_json(self, requests: Any, **kwargs: Any) -> Any:
        return await self._inner.get_many_json(requests, **kwargs)

    async def aclose(self) -> None:
        await self._inner.aclose()

    def __getattr__(self, name: str) -> Any:
        if name in {
            "post_json",
            "put_json",
            "delete_json",
            "post_content",
            "put_content",
        }:
            raise ToolError("The source tree profile is read-only")
        return getattr(self._inner, name)


def _source_client_for_profile(ctx: Context, profile_name: str) -> _ReadOnlyClient:
    runtime = _runtime(ctx)
    if runtime.allowed_profiles and profile_name not in runtime.allowed_profiles:
        raise ToolError(
            f"Profile {profile_name!r} is not in GRAMPS_MCP_DIFF_ALLOWED_PROFILES"
        )
    registry = load_profile_registry()
    profile = registry.get(profile_name)
    if profile is None:
        raise ToolError(f"Unknown connection profile {profile_name!r}")
    base = settings(ctx)
    source_settings = replace(
        base,
        api_url=profile.api_url,
        username=profile.username,
        password=profile.password,
        access_token=profile.access_token,
        refresh_token=profile.refresh_token,
        timeout=profile.timeout,
        enable_writes=False,
        profile_name=profile.name,
    )
    return _ReadOnlyClient(GrampsClient(source_settings))


def _match_options(runtime: DiffRuntimeConfig, value: Any) -> MatchOptions:
    base = MatchOptions(
        fuzzy_threshold=runtime.fuzzy_threshold,
        auto_match_threshold=runtime.auto_match_threshold,
        match_margin=runtime.match_margin,
        max_candidates=runtime.max_candidates,
        deletion_min_match_ratio=runtime.deletion_min_match_ratio,
    )
    if value is None:
        return base
    if isinstance(value, MatchOptions):
        return value
    if isinstance(value, dict):
        merged: dict[str, Any] = {
            "fuzzy_threshold": base.fuzzy_threshold,
            "auto_match_threshold": base.auto_match_threshold,
            "match_margin": base.match_margin,
            "max_candidates": base.max_candidates,
            "deletion_min_match_ratio": base.deletion_min_match_ratio,
            "allow_fuzzy": base.allow_fuzzy,
        }
        merged.update({key: value[key] for key in value if key in merged})
        return MatchOptions(**merged)
    return base


def _record_counts(snapshot: TreeSnapshot) -> dict[str, int]:
    counts: dict[str, int] = {}
    for record in snapshot.records.values():
        counts[record.object_type] = counts.get(record.object_type, 0) + 1
    return counts


async def _capture_target_state(
    ctx: Context,
    targets: Mapping[str, Iterable[str]],
) -> tuple[dict[str, str], dict[str, str], dict[str, dict[str, Any]]]:
    """Capture ETag, raw fingerprint, and raw object from one GET per target."""

    try:
        concurrency = int(getattr(settings(ctx), "max_concurrency", 4) or 4)
    except Exception:
        concurrency = 4
    semaphore = asyncio.Semaphore(max(1, min(concurrency, 32)))
    etags: dict[str, str] = {}
    fingerprints: dict[str, str] = {}
    raw_objects: dict[str, dict[str, Any]] = {}

    async def fetch(object_type: str, handle: str) -> None:
        path = f"/api/{OBJECT_PATHS[object_type]}/{quote(handle, safe='')}"
        async with semaphore:
            try:
                response = await client(ctx).get_response(path, use_cache=False)
                payload = response.json()
            except Exception:
                return
            if not isinstance(payload, dict):
                return
            etag = response.headers.get("ETag")
            if etag:
                etags[handle] = etag
            fingerprints[handle] = record_fingerprint(payload)
            raw_objects[handle] = payload

    seen: set[tuple[str, str]] = set()
    tasks = []
    for object_type, handles in targets.items():
        if object_type not in OBJECT_PATHS:
            continue
        for handle in set(handles):
            key = (object_type, handle)
            if key in seen:
                continue
            seen.add(key)
            tasks.append(fetch(object_type, handle))
    if tasks:
        await asyncio.gather(*tasks)
    return etags, fingerprints, raw_objects


def _refs_as_handles(refs: dict[str, list[str]]) -> dict[str, list[str]]:
    return {
        field_name: [
            target.split(":", 1)[1] if ":" in target else target for target in targets
        ]
        for field_name, targets in refs.items()
    }


def _comparable_data(record: CanonicalRecord) -> dict[str, Any]:
    # ``from_gramps_objects`` derives these indexes only when the related
    # event records are present in the same read.  The post-diff capture
    # reads one target at a time, so compare the source fields instead.
    return {
        key: value
        for key, value in record.data.items()
        if key not in {"birth_ref_index", "death_ref_index"}
    }


def _capture_state(value: Any) -> Any:
    """Normalize a Gramps record for snapshot/post-read comparisons.

    The tree snapshot uses the list endpoint's ``strip=true`` shape, while
    the post-diff capture uses individual GETs that include empty nested
    fields (for example ``primary_name.call`` and ``EventRef.note_list``).
    ``_strip_state_defaults`` removes exactly those representation-only
    differences, leaving meaningful edits visible to the consistency check.
    """

    stripped = _strip_state_defaults(value)
    return None if stripped is _STATE_EMPTY else stripped


def _capture_matches_snapshot(
    current: TreeSnapshot,
    targets: Mapping[str, Iterable[str]],
    raw_objects: dict[str, dict[str, Any]],
) -> bool:
    """Check that post-diff raw reads describe the snapshot being diffed."""

    raw_by_type: dict[str, list[dict[str, Any]]] = {}
    for object_type, handles in targets.items():
        for handle in handles:
            raw = raw_objects.get(handle)
            if raw is None:
                return False
            raw_by_type.setdefault(object_type, []).append(raw)
    for object_type, raw_records in raw_by_type.items():
        canonical = from_gramps_objects(
            {object_type: raw_records}, source_kind="gramps"
        )
        for raw in raw_records:
            raw_handle = raw.get("handle")
            key = f"{object_type}:{raw_handle}"
            snapshot_record = current.records.get(key)
            captured_record = canonical.records.get(key)
            if snapshot_record is None or captured_record is None:
                return False
            if (
                _capture_state(_comparable_data(captured_record))
                != _capture_state(_comparable_data(snapshot_record))
                or _capture_state(_refs_as_handles(captured_record.refs))
                != _capture_state(_refs_as_handles(snapshot_record.refs))
                or captured_record.private != snapshot_record.private
                or captured_record.gramps_id != snapshot_record.gramps_id
            ):
                return False
    return True


async def _compare_and_store(
    ctx: Context,
    *,
    incoming: TreeSnapshot,
    current: TreeSnapshot,
    source_info: dict[str, Any],
    options: DiffOptions,
    actor: str,
    source_bytes: bytes | None = None,
    source_snapshot: TreeSnapshot | None = None,
    scope: dict[str, Any] | None = None,
) -> tuple[DiffSession, dict[str, Any]]:
    runtime = _runtime(ctx)
    store = _store(ctx)
    matches: Any = None
    result: Any = None
    target_sets: dict[str, set[str]] = {}
    etags: dict[str, str] = {}
    fingerprints: dict[str, str] = {}
    from .matching import learned_person_weights

    learned_weights = learned_person_weights(ctx)
    for attempt in range(3):
        matches = match_records(
            incoming,
            current,
            options=options.match_options,
            weights=learned_weights,
        )
        result = compare_snapshots(incoming, current, matches, options=options)
        if len(result.changes) > runtime.max_changes:
            raise ToolError(
                f"Comparison produced {len(result.changes)} changes; the limit is "
                f"{runtime.max_changes} (GRAMPS_MCP_DIFF_MAX_CHANGES)"
            )
        # Capture ETags and raw fingerprints only for records that an apply
        # would modify, after the diff, so apply preflight can detect edits
        # made since the comparison.  Both values come from the same GET.
        target_sets = {}
        for change in result.changes:
            if change.action in {"update", "delete", "merge"} and change.handle:
                target_sets.setdefault(change.object_type, set()).add(change.handle)
        # Identity-conflict candidates are potential merge targets; capture
        # their raw baselines too so a later merge does not compare a
        # canonical fingerprint against a raw Gramps object.
        change_by_id = {change.id: change for change in result.changes}
        for conflict in result.conflicts:
            if conflict.kind not in {"identity", "duplicate_identity"}:
                continue
            conflict_change = change_by_id.get(conflict.change_id)
            if conflict_change is None:
                continue
            for candidate in conflict.candidates:
                if not isinstance(candidate, dict):
                    continue
                handle = candidate.get("handle")
                if not isinstance(handle, str) or not handle:
                    current_key = candidate.get("current_key")
                    if isinstance(current_key, str) and ":" in current_key:
                        handle = current_key.split(":", 1)[1]
                if isinstance(handle, str) and handle:
                    target_sets.setdefault(conflict_change.object_type, set()).add(
                        handle
                    )
        etags = {}
        fingerprints = {}
        raw_objects: dict[str, dict[str, Any]] = {}
        if target_sets:
            etags, fingerprints, raw_objects = await _capture_target_state(
                ctx, target_sets
            )
        # The post-diff GETs must describe the same tree state as the
        # snapshot.  Otherwise a concurrent edit would become the baseline
        # and the apply would overwrite it.  Re-read and recompute when the
        # raw capture or the transaction bounds show the tree moved.
        consistent = _capture_matches_snapshot(current, target_sets, raw_objects)
        if consistent and current.concurrent_changes and attempt < 2:
            # The snapshot read itself observed a concurrent write.  Retry
            # once more even if the target records happen to match.
            consistent = False
        if consistent:
            _, latest_transaction_id = await read_transaction_bounds(client(ctx))
            if latest_transaction_id is not None and (
                current.latest_transaction_id is None
                or latest_transaction_id != current.latest_transaction_id
            ):
                consistent = False
        if consistent:
            break
        if attempt == 2:
            raise ToolError(
                "The tree changed repeatedly while the comparison was being "
                "captured; retry the comparison"
            )
        current = await read_gramps_tree(
            client(ctx), scope=scope, max_objects=runtime.max_records
        )
    for change in result.changes:
        if change.handle and change.handle in etags:
            change.expected_etag = etags[change.handle]
        if change.handle and change.handle in fingerprints:
            change.base_fingerprint = fingerprints[change.handle]
    now = _now()
    session = DiffSession(
        id=new_diff_id(),
        status="open",
        created_at=now,
        updated_at=now,
        created_by=actor,
        source=source_info,
        base={
            "tree_id": getattr(settings(ctx), "semantic_tree_id", None),
            "latest_transaction_id": current.latest_transaction_id,
            "captured_at": now,
            "record_counts": _record_counts(current),
            "concurrent_changes": current.concurrent_changes,
        },
        options=options.to_dict(),
        stats=result.stats,
        warnings=[
            *result.warnings,
            *(issue.message for issue in incoming.issues),
            *(issue.message for issue in current.issues),
        ],
        match=matches.to_dict(),
        etags=etags,
        base_fingerprints=fingerprints,
        revision=1,
    )
    session.changes = result.changes
    session.conflicts = result.conflicts
    session.plan_hash = compute_plan_hash(session)
    store.create(
        session,
        changes=result.changes,
        conflicts=result.conflicts,
        incoming=incoming,
        current=current,
        source_bytes=source_bytes,
        source_snapshot=source_snapshot,
    )
    return session, {
        "session_id": session.id,
        "status": session.status,
        "source": source_info,
        "base": session.base,
        "stats": result.stats,
        "match": matches.stats,
        "warnings": session.warnings,
        "revision": session.revision,
        "plan_hash": session.plan_hash,
        "change_count": len(result.changes),
        "conflict_count": len(result.conflicts),
    }


async def gramps_compare_gedcom(
    ctx: Context,
    file_path: Annotated[
        str,
        Field(description="GEDCOM file inside GRAMPS_MCP_IMPORT_ROOT."),
    ],
    source_mode: Literal["patch", "full"] = "patch",
    detect_deletions: bool | None = None,
    scope: dict[str, Any] | None = None,
    match_options: dict[str, Any] | None = None,
    privacy: dict[str, Any] | None = None,
    auto_select: Literal["safe", "none", "all"] = "safe",
    actor: str | None = None,
) -> dict[str, Any]:
    """Parse a GEDCOM file and compare it to the active tree.

    Creates a local diff session; no Gramps records are changed.
    """

    runtime = _runtime(ctx)
    data, filename = _read_upload(ctx, file_path, root_kind="import")
    if len(data) > runtime.max_bytes:
        raise ToolError(
            f"GEDCOM file is {len(data)} bytes; the diff limit is "
            f"{runtime.max_bytes} (GRAMPS_MCP_DIFF_MAX_BYTES)"
        )
    document = parse_gedcom(
        data,
        max_records=runtime.max_records,
        max_bytes=runtime.max_bytes,
    )
    incoming = from_gedcom(document)
    incoming.source_label = filename
    current = await read_gramps_tree(
        client(ctx), scope=scope, max_objects=runtime.max_records
    )
    resolved_match_options = _match_options(runtime, match_options)
    options = DiffOptions(
        source_mode=source_mode,
        detect_deletions=detect_deletions,
        deletion_min_match_ratio=resolved_match_options.deletion_min_match_ratio,
        match_options=resolved_match_options,
        privacy=privacy or {"include_private": False, "living": "full_name_only"},
        auto_select=auto_select,
    )
    counts: dict[str, int] = {}
    for record in document.records:
        counts[record.tag] = counts.get(record.tag, 0) + 1
    char_node = document.header.child("CHAR") if document.header is not None else None
    source_info = {
        "kind": "gedcom",
        "label": filename,
        "filename": filename,
        "sha256": hashlib.sha256(data).hexdigest(),
        "size": len(data),
        "encoding": document.encoding,
        "gedcom_version": document.version,
        "record_counts": counts,
        "header": {
            "gedc": document.version,
            "char": char_node.value if char_node is not None else None,
        },
    }
    _, summary = await _compare_and_store(
        ctx,
        incoming=incoming,
        current=current,
        source_info=source_info,
        options=options,
        actor=_actor(ctx, actor),
        source_bytes=data,
        scope=scope,
    )
    return summary


async def gramps_compare_csv(
    ctx: Context,
    file_path: Annotated[
        str,
        Field(description="CSV file inside GRAMPS_MCP_IMPORT_ROOT."),
    ],
    source_mode: Literal["patch", "full"] = "patch",
    detect_deletions: bool | None = None,
    scope: dict[str, Any] | None = None,
    match_options: dict[str, Any] | None = None,
    privacy: dict[str, Any] | None = None,
    auto_select: Literal["safe", "none", "all"] = "safe",
    actor: str | None = None,
) -> dict[str, Any]:
    """Parse a bounded people CSV and compare it to the active tree.

    Creates a local diff session; no Gramps records are changed.  Rows are
    privacy-filtered before they enter the session, and all changes remain
    reviewable through the normal diff/apply path.
    """

    runtime = _runtime(ctx)
    data, filename = _read_upload(ctx, file_path, root_kind="import")
    if len(data) > runtime.max_bytes:
        raise ToolError(
            f"CSV file is {len(data)} bytes; the diff limit is "
            f"{runtime.max_bytes} (GRAMPS_MCP_DIFF_MAX_BYTES)"
        )
    try:
        parsed = read_csv(
            data,
            max_rows=runtime.max_records,
            max_bytes=runtime.max_bytes,
        )
    except CsvError as exc:
        raise ToolError(f"Invalid CSV: {exc}") from exc
    requested_policy = _coerce_policy(
        privacy or {"include_private": False, "living": "full_name_only"}
    )
    incoming, import_stats = snapshot_from_csv(
        parsed.rows,
        policy=requested_policy,
        source_label=filename,
    )
    incoming.source_label = filename
    current = await read_gramps_tree(
        client(ctx), scope=scope, max_objects=runtime.max_records
    )
    resolved_match_options = _match_options(runtime, match_options)
    options = DiffOptions(
        source_mode=source_mode,
        detect_deletions=detect_deletions,
        deletion_min_match_ratio=resolved_match_options.deletion_min_match_ratio,
        match_options=resolved_match_options,
        privacy=privacy or {"include_private": False, "living": "full_name_only"},
        auto_select=auto_select,
    )
    source_info = {
        "kind": "csv",
        "label": filename,
        "filename": filename,
        "sha256": hashlib.sha256(data).hexdigest(),
        "size": len(data),
        "encoding": parsed.encoding,
        "delimiter": parsed.delimiter,
        "row_count": len(parsed.rows),
        "record_counts": _record_counts(incoming),
    }
    _, summary = await _compare_and_store(
        ctx,
        incoming=incoming,
        current=current,
        source_info=source_info,
        options=options,
        actor=_actor(ctx, actor),
        source_bytes=data,
        scope=scope,
    )
    summary["csv"] = {
        "encoding": parsed.encoding,
        "delimiter": parsed.delimiter,
        "rows_read": import_stats.rows_read,
        "rows_imported": import_stats.rows_imported,
        "rows_skipped_private": import_stats.rows_skipped_private,
        "rows_skipped_living": import_stats.rows_skipped_living,
        "events": import_stats.events,
        "places": import_stats.places,
        "events_skipped_private": import_stats.events_skipped_private,
        "places_skipped_private": import_stats.places_skipped_private,
        "warnings": [
            *parsed.warnings,
            *import_stats.warnings,
        ],
    }
    return summary


async def gramps_compare_trees(
    ctx: Context,
    source_profile: Annotated[
        str, Field(description="Named profile from the profiles file.")
    ],
    source_mode: Literal["patch", "full"] = "full",
    detect_deletions: bool | None = None,
    scope: dict[str, Any] | None = None,
    match_options: dict[str, Any] | None = None,
    privacy: dict[str, Any] | None = None,
    auto_select: Literal["safe", "none", "all"] = "safe",
    actor: str | None = None,
) -> dict[str, Any]:
    """Compare a source tree (read through a named profile) to the active tree."""

    runtime = _runtime(ctx)
    source_client = _source_client_for_profile(ctx, source_profile)
    try:
        incoming = await read_gramps_tree(
            source_client, scope=scope, max_objects=runtime.max_records
        )
    finally:
        await source_client.aclose()
    incoming.source_kind = "tree"
    incoming.source_label = source_profile
    current = await read_gramps_tree(
        client(ctx), scope=scope, max_objects=runtime.max_records
    )
    resolved_match_options = _match_options(runtime, match_options)
    options = DiffOptions(
        source_mode=source_mode,
        detect_deletions=detect_deletions,
        deletion_min_match_ratio=resolved_match_options.deletion_min_match_ratio,
        match_options=resolved_match_options,
        privacy=privacy or {"include_private": False, "living": "full_name_only"},
        auto_select=auto_select,
    )
    canonical = json.dumps(
        incoming.to_dict(), sort_keys=True, separators=(",", ":"), default=str
    ).encode()
    source_info = {
        "kind": "tree",
        "label": source_profile,
        "profile": source_profile,
        "sha256": hashlib.sha256(canonical).hexdigest(),
        "size": len(canonical),
        "record_counts": _record_counts(incoming),
    }
    _, summary = await _compare_and_store(
        ctx,
        incoming=incoming,
        current=current,
        source_info=source_info,
        options=options,
        actor=_actor(ctx, actor),
        source_snapshot=incoming,
        scope=scope,
    )
    return summary


async def gramps_list_diff_sessions(
    ctx: Context,
    status: str | None = None,
    limit: Annotated[int, Field(ge=1, le=200)] = 50,
    offset: Annotated[int, Field(ge=0)] = 0,
) -> dict[str, Any]:
    """List diff sessions with counts, status, and source."""

    store = _store(ctx)
    sessions, skipped = store.list_all()
    if status and status != "all":
        sessions = [session for session in sessions if session.status == status]
    sessions.sort(key=lambda item: item.updated_at, reverse=True)
    page = sessions[offset : offset + limit]
    return {
        "total": len(sessions),
        "offset": offset,
        "limit": limit,
        "sessions": [_session_summary(session) for session in page],
        "skipped": skipped,
    }


async def gramps_get_diff_session(
    ctx: Context,
    session_id: DiffSessionId,
    page: Annotated[int, Field(ge=1)] = 1,
    pagesize: Annotated[int, Field(ge=1, le=200)] = 50,
    action: str | None = None,
    object_type: str | None = None,
    status: str | None = None,
    privacy: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return a paginated, privacy-redacted view of a diff session."""

    store = _store(ctx)
    session = _load_working(store, session_id)
    await _sync_proposal_status(ctx, session)
    policy = _clamp_policy_for_context(
        ctx,
        "gramps_get_diff_session",
        _policy_for(session, privacy),
    )
    changes = session.changes
    if action and action != "all":
        changes = [change for change in changes if change.action == action]
    if object_type and object_type != "all":
        changes = [change for change in changes if change.object_type == object_type]
    if status and status != "all":
        changes = [change for change in changes if change.status == status]
    total = len(changes)
    start = (page - 1) * pagesize
    page_changes = changes[start : start + pagesize]
    living_cache: dict[str, bool | None] = {}
    redacted = []
    living_by_change: dict[str, bool | None] = {}
    redacted_by_change: dict[str, bool] = {}
    change_by_id = {change.id: change for change in page_changes}
    for change in page_changes:
        living = await _living_for_change(ctx, change, policy, living_cache, session)
        living_by_change[change.id] = living
        redacted_change = redact_change_for_output(change, policy, living)
        redacted_by_change[change.id] = bool(redacted_change.get("redacted"))
        redacted.append(redacted_change)
    change_ids = {change.id for change in page_changes}
    conflicts = [
        redact_conflict_for_output(
            conflict,
            policy,
            living_by_change.get(conflict.change_id),
            object_type=(
                change_by_id[conflict.change_id].object_type
                if conflict.change_id in change_by_id
                else ""
            ),
            force=redacted_by_change.get(conflict.change_id, False),
        )
        for conflict in session.conflicts
        if conflict.change_id in change_ids
    ]
    return {
        "session": _session_summary(session),
        "page": page,
        "pagesize": pagesize,
        "total": total,
        "changes": redacted,
        "conflicts": conflicts,
        "match": session.match.get("stats", session.match),
    }


async def gramps_get_diff_change(
    ctx: Context,
    session_id: DiffSessionId,
    change_id: ChangeId,
    privacy: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return full field-level detail for one change."""

    store = _store(ctx)
    session = _load_working(store, session_id)
    await _sync_proposal_status(ctx, session)
    change = next((item for item in session.changes if item.id == change_id), None)
    if change is None:
        raise ToolError(f"Change {change_id} not found in {session_id}")
    policy = _clamp_policy_for_context(
        ctx,
        "gramps_get_diff_change",
        _policy_for(session, privacy),
    )
    living = await _living_for_change(ctx, change, policy, {}, session)
    result = redact_change_for_output(change, policy, living)
    force_redaction = bool(result.get("redacted"))
    result["conflicts"] = [
        redact_conflict_for_output(
            conflict,
            policy,
            living,
            object_type=change.object_type,
            force=force_redaction,
        )
        for conflict in session.conflicts
        if conflict.change_id == change_id
    ]
    result["impact"] = change.impact
    candidate_conflict = Conflict(
        change_id=change.id,
        kind="identity",
        message="",
        candidates=list(change.match.get("candidates") or []),
    )
    result["match_candidates"] = redact_conflict_for_output(
        candidate_conflict,
        policy,
        living,
        object_type=change.object_type,
        force=force_redaction,
    )["candidates"]
    result["resolution"] = result.get("resolution") or {}
    return result


async def gramps_resolve_diff(
    ctx: Context,
    session_id: DiffSessionId,
    resolutions: list[dict[str, Any]],
    expected_revision: int | None = None,
    actor: str | None = None,
) -> dict[str, Any]:
    """Resolve field/identity conflicts and update the session revision."""

    if not isinstance(resolutions, list) or not resolutions:
        raise ToolError("resolutions must be a non-empty list")
    store = _store(ctx)
    session = _load_working(store, session_id)
    if expected_revision is not None and session.revision != expected_revision:
        raise ToolError(
            f"Diff session revision is {session.revision}, expected {expected_revision}"
        )
    resolved: list[str] = []
    for resolution in resolutions:
        if not isinstance(resolution, dict):
            raise ToolError("Each resolution must be an object")
        change = resolve_conflict(session, resolution)
        resolved.append(change.id)
    # Manual match/merge decisions can point at records that were not part
    # of the original change set.  Capture their ETag/fingerprint now so
    # preflight has a raw baseline instead of requiring a forced apply.
    baseline_targets: dict[str, set[str]] = {}
    for change in session.changes:
        if change.action in {"update", "delete", "merge"} and change.handle:
            if change.expected_etag is None and change.base_fingerprint is None:
                baseline_targets.setdefault(change.object_type, set()).add(
                    change.handle
                )
        if change.action == "merge" and change.merge_plan:
            for handle_key in ("phoenix_handle", "titanic_handle"):
                merge_handle = change.merge_plan.get(handle_key)
                if (
                    isinstance(merge_handle, str)
                    and merge_handle
                    and merge_handle not in session.base_fingerprints
                ):
                    baseline_targets.setdefault(change.object_type, set()).add(
                        merge_handle
                    )
    if baseline_targets:
        new_etags, new_fingerprints, _ = await _capture_target_state(
            ctx, baseline_targets
        )
        session.etags.update(new_etags)
        session.base_fingerprints.update(new_fingerprints)
        for change in session.changes:
            if change.handle and change.handle in new_etags:
                if change.expected_etag is None:
                    change.expected_etag = new_etags[change.handle]
            if change.handle and change.handle in new_fingerprints:
                if change.base_fingerprint is None:
                    change.base_fingerprint = new_fingerprints[change.handle]
            if change.action == "merge" and change.merge_plan:
                for role, handle_key in (
                    ("phoenix", "phoenix_handle"),
                    ("titanic", "titanic_handle"),
                ):
                    merge_handle = change.merge_plan.get(handle_key)
                    if merge_handle in new_etags:
                        change.merge_plan[f"{role}_etag"] = new_etags[merge_handle]
                    if merge_handle in new_fingerprints:
                        change.merge_plan[f"{role}_fingerprint"] = new_fingerprints[
                            merge_handle
                        ]
    session = _persist_working(
        store,
        session,
        expected_revision=session.revision,
        changes=session.changes,
        conflicts=session.conflicts,
    )
    return {
        "session_id": session.id,
        "revision": session.revision,
        "plan_hash": session.plan_hash,
        "resolved": resolved,
        "open_conflicts": sum(
            1 for conflict in session.conflicts if conflict.status == "open"
        ),
    }


async def gramps_select_diff_changes(
    ctx: Context,
    session_id: DiffSessionId,
    change_ids: list[ChangeId] | None = None,
    action: str | None = None,
    object_type: str | None = None,
    selected: bool = True,
    include_dependencies: bool = True,
    expected_revision: int | None = None,
    actor: str | None = None,
) -> dict[str, Any]:
    """Select or deselect changes, optionally including dependency closure."""

    if not change_ids and not action and not object_type:
        raise ToolError("Provide change_ids or at least one filter")
    store = _store(ctx)
    session = _load_working(store, session_id)
    if expected_revision is not None and session.revision != expected_revision:
        raise ToolError(
            f"Diff session revision is {session.revision}, expected {expected_revision}"
        )
    targets = [
        change
        for change in session.changes
        if (not change_ids or change.id in set(change_ids))
        and (not action or change.action == action)
        and (not object_type or change.object_type == object_type)
    ]
    if change_ids:
        found = {change.id for change in targets}
        missing_ids = [item for item in change_ids if item not in found]
        if missing_ids:
            raise ToolError(f"Unknown change IDs: {', '.join(missing_ids)}")
    by_key = {
        change.incoming_key: change for change in session.changes if change.incoming_key
    }
    selected_ids = {change.id for change in targets}
    missing_dependencies: list[dict[str, Any]] = []
    if selected and include_dependencies:
        queue = list(targets)
        while queue:
            change = queue.pop(0)
            for dependency in change.dependencies:
                dependency_change = by_key.get(dependency)
                if dependency_change is None:
                    if (
                        session.incoming_snapshot is not None
                        and dependency in session.incoming_snapshot.records
                    ):
                        missing_dependencies.append(
                            {
                                "change_id": change.id,
                                "dependency": dependency,
                            }
                        )
                    continue
                if dependency_change.id not in selected_ids:
                    selected_ids.add(dependency_change.id)
                    queue.append(dependency_change)
    for change in session.changes:
        if change.id in selected_ids:
            change.selected = selected
            if selected and change.status in {"pending", "skipped"}:
                change.status = "selected"
            if not selected and change.status == "selected":
                change.status = "pending"
    session = _persist_working(
        store,
        session,
        expected_revision=session.revision,
        changes=session.changes,
        conflicts=session.conflicts,
    )
    return {
        "session_id": session.id,
        "revision": session.revision,
        "plan_hash": session.plan_hash,
        "selected": sorted(selected_ids) if selected else [],
        "deselected": [] if selected else sorted(selected_ids),
        "missing_dependencies": missing_dependencies,
    }


async def gramps_discard_diff_session(
    ctx: Context,
    session_id: DiffSessionId,
    actor: str | None = None,
) -> dict[str, Any]:
    """Delete a diff session and its stored source/snapshots/journal."""

    store = _store(ctx)
    _load_session_or_error(store, session_id)
    try:
        store.delete(session_id)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc
    return {"session_id": session_id, "discarded": True}


async def gramps_diff_to_proposals(
    ctx: Context,
    session_id: DiffSessionId,
    actor: str | None = None,
) -> dict[str, Any]:
    """Convert selected diff changes into existing review proposals."""

    store = _store(ctx)
    session = _load_working(store, session_id)
    selected = [change for change in session.changes if change.selected]
    if not selected:
        raise ToolError("No changes are selected")
    from .tenancy import active_review_store

    review_store = active_review_store(ctx)
    author = _actor(ctx, actor)
    now = _now()
    created: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    new_record_keys = {
        change.incoming_key
        for change in session.changes
        if change.action == "add" and change.incoming_key
    }
    for change in selected:
        if change.status == "applied":
            skipped.append({"change_id": change.id, "reason": "already_applied"})
            continue
        if change.action == "delete":
            skipped.append(
                {"change_id": change.id, "reason": "delete_requires_diff_apply"}
            )
            continue
        if change.action == "noop":
            skipped.append({"change_id": change.id, "reason": "unchanged"})
            continue
        if change.action == "merge":
            if not change.merge_plan:
                skipped.append({"change_id": change.id, "reason": "merge_plan_missing"})
                continue
            phoenix = change.merge_plan.get("phoenix_handle")
            titanic = change.merge_plan.get("titanic_handle")
            proposal = Proposal(
                id=new_proposal_id(),
                operation="merge",
                status="pending",
                object_type=change.object_type,
                handle=phoenix,
                related_handle=titanic,
                data={},
                merge_options={WORKBENCH_PLAN_KEY: change.merge_plan},
                title=f"Merge {change.object_type} from diff",
                reason=f"Diff session {session.id}",
                created_at=now,
                updated_at=now,
                created_by=author,
                base=BaseState(
                    captured_at=now,
                    phoenix_etag=change.merge_plan.get("phoenix_etag"),
                    titanic_etag=change.merge_plan.get("titanic_etag"),
                ),
            )
        elif change.action == "add":
            dependent = any(
                dependency in new_record_keys for dependency in change.dependencies
            )
            if dependent:
                skipped.append(
                    {
                        "change_id": change.id,
                        "reason": "dependent_create_use_diff_apply",
                    }
                )
                continue
            proposal = Proposal(
                id=new_proposal_id(),
                operation="create",
                status="pending",
                object_type=change.object_type,
                client_handle=change.planned_handle,
                data=change.payload,
                title=f"Create {change.object_type} from diff",
                reason=f"Diff session {session.id}",
                created_at=now,
                updated_at=now,
                created_by=author,
            )
        else:
            proposal = Proposal(
                id=new_proposal_id(),
                operation="update",
                status="pending",
                object_type=change.object_type,
                handle=change.handle,
                data=change.payload,
                merge=True,
                title=f"Update {change.object_type} from diff",
                reason=f"Diff session {session.id}",
                created_at=now,
                updated_at=now,
                created_by=author,
                base=BaseState(
                    captured_at=now,
                    etag=change.expected_etag,
                    change=None,
                ),
            )
        review_store.create(proposal)
        change.proposal_id = proposal.id
        created.append(
            {
                "change_id": change.id,
                "proposal_id": proposal.id,
                "operation": proposal.operation,
            }
        )

    def _proposal_mutator(current: DiffSession) -> None:
        current.changes = session.changes
        current.conflicts = session.conflicts
        current.plan_hash = compute_plan_hash(current)

    store.save_working(
        session.id,
        session.changes,
        session.conflicts,
        mutator=_proposal_mutator,
        expected_revision=session.revision,
        bump_revision=True,
    )
    return {
        "session_id": session.id,
        "created": created,
        "skipped": skipped,
        "proposal_count": len(created),
    }


# ---------------------------------------------------------------------------
# Apply


async def _fetch_object(
    ctx: Context, object_type: str, handle: str
) -> tuple[dict[str, Any], str | None]:
    path = f"/api/{OBJECT_PATHS[object_type]}/{quote(handle, safe='')}"
    response = await client(ctx).get_response(path, use_cache=False)
    payload = response.json()
    if not isinstance(payload, dict):
        raise ToolError(f"Could not read {object_type} {handle}")
    return payload, response.headers.get("ETag")


def _force_token(
    plan_hash: str,
    etags: dict[str, str],
    fingerprints: dict[str, str],
) -> str:
    payload = json.dumps(
        {"plan_hash": plan_hash, "etags": etags, "fingerprints": fingerprints},
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode()).hexdigest()


async def _preflight(
    ctx: Context,
    session: DiffSession,
    plan: ApplyPlan,
    *,
    check_create_handles: bool = True,
) -> tuple[
    list[dict[str, Any]],
    dict[str, dict[str, Any]],
    dict[str, str],
    dict[str, str],
]:
    issues: list[dict[str, Any]] = []
    current_objects: dict[str, dict[str, Any]] = {}
    etags: dict[str, str] = {}
    fingerprints: dict[str, str] = {}
    changes = {change.id: change for change in session.changes}
    review_store = None
    try:
        from .tenancy import active_review_store

        review_store = active_review_store(ctx)
    except Exception:
        review_store = None

    def check_baseline(
        operation: PlannedOperation,
        change: Change | None,
        obj: dict[str, Any],
        etag: str | None,
    ) -> None:
        """Compare ETag when possible, otherwise the raw fingerprint."""

        current_fingerprint = record_fingerprint(obj)
        fingerprints[operation.handle or ""] = current_fingerprint
        if operation.expected_etag and etag:
            if operation.expected_etag != etag:
                issues.append(
                    {
                        "change_id": change.id if change else None,
                        "kind": "etag",
                        "message": (
                            f"{operation.object_type} {operation.handle} changed "
                            "since the diff was created"
                        ),
                        "forceable": True,
                    }
                )
            return
        if operation.base_fingerprint:
            if current_fingerprint != operation.base_fingerprint:
                issues.append(
                    {
                        "change_id": change.id if change else None,
                        "kind": "fingerprint",
                        "message": (
                            f"{operation.object_type} {operation.handle} changed "
                            "since the diff was created"
                        ),
                        "forceable": True,
                    }
                )
        else:
            issues.append(
                {
                    "change_id": change.id if change else None,
                    "kind": "baseline",
                    "message": (
                        f"No ETag or fingerprint baseline was captured for "
                        f"{operation.object_type} {operation.handle}; "
                        "re-run the comparison or force after review"
                    ),
                    "forceable": True,
                }
            )

    for operation in plan.operations:
        if operation.status == "applied":
            continue
        change = changes.get(operation.change_ids[0]) if operation.change_ids else None

        # Proposal conflicts apply to every operation type.  Creates and
        # merges used to ``continue`` before this check, allowing the same
        # change to be applied through both review and diff.
        if change is not None and change.proposal_id and review_store is not None:
            proposal = review_store.get(change.proposal_id)
            if proposal is not None and proposal.status in {
                "pending",
                "approved",
                "applying",
            }:
                issues.append(
                    {
                        "change_id": change.id,
                        "kind": "proposal",
                        "message": (
                            f"Change has active proposal {proposal.id} "
                            f"({proposal.status})"
                        ),
                        "forceable": False,
                    }
                )
            elif proposal is not None and proposal.status == "applied":
                issues.append(
                    {
                        "change_id": change.id,
                        "kind": "proposal_applied",
                        "message": (
                            f"Change was already applied by proposal {proposal.id}"
                        ),
                        "forceable": False,
                        "already_applied": True,
                    }
                )

        if operation.op in {"create", "update"}:
            try:
                validate_payload(operation.object_type, operation.payload)
            except Exception as exc:
                issues.append(
                    {
                        "change_id": change.id if change else None,
                        "kind": "validation",
                        "message": str(exc),
                        "forceable": False,
                    }
                )

        if operation.op == "create":
            if check_create_handles and operation.planned_handle:
                try:
                    existing, _ = await _fetch_object(
                        ctx, operation.object_type, operation.planned_handle
                    )
                except GrampsApiError as exc:
                    if exc.status_code != 404:
                        issues.append(
                            {
                                "change_id": change.id if change else None,
                                "kind": "preflight",
                                "message": str(exc),
                                "forceable": False,
                            }
                        )
                except Exception:
                    pass
                else:
                    if existing:
                        issues.append(
                            {
                                "change_id": change.id if change else None,
                                "kind": "planned_handle_exists",
                                "message": (
                                    f"Planned handle {operation.planned_handle} "
                                    "already exists"
                                ),
                                "forceable": False,
                            }
                        )
            continue
        if operation.op == "merge":
            if change is None or not change.merge_plan:
                issues.append(
                    {
                        "change_id": change.id if change else None,
                        "kind": "merge_plan",
                        "message": "Merge change has no workbench plan",
                        "forceable": False,
                    }
                )
                continue
            for role, handle_key in (
                ("phoenix", "phoenix_handle"),
                ("titanic", "titanic_handle"),
            ):
                handle = change.merge_plan.get(handle_key)
                if not handle:
                    continue
                try:
                    obj, etag = await _fetch_object(ctx, change.object_type, handle)
                except Exception as exc:
                    issues.append(
                        {
                            "change_id": change.id,
                            "kind": "preflight",
                            "message": f"Could not read {role}: {exc}",
                            "forceable": False,
                        }
                    )
                    continue
                current_objects[handle] = obj
                if etag:
                    etags[handle] = etag
                fingerprints[handle] = record_fingerprint(obj)
                expected_etag = change.merge_plan.get(f"{role}_etag")
                baseline_fingerprint = session.base_fingerprints.get(handle)
                if role == "phoenix" and change.handle == handle:
                    baseline_fingerprint = (
                        change.base_fingerprint or baseline_fingerprint
                    )
                if expected_etag and etag:
                    if expected_etag != etag:
                        issues.append(
                            {
                                "change_id": change.id,
                                "kind": "etag",
                                "message": f"{role} ETag changed",
                                "forceable": True,
                            }
                        )
                elif baseline_fingerprint:
                    if record_fingerprint(obj) != baseline_fingerprint:
                        issues.append(
                            {
                                "change_id": change.id,
                                "kind": "fingerprint",
                                "message": f"{role} changed since the diff was created",
                                "forceable": True,
                            }
                        )
                else:
                    issues.append(
                        {
                            "change_id": change.id,
                            "kind": "baseline",
                            "message": (
                                f"No ETag or fingerprint baseline was captured "
                                f"for merge {role} {handle}; re-run the "
                                "comparison or force after review"
                            ),
                            "forceable": True,
                        }
                    )
            continue
        if not operation.handle:
            issues.append(
                {
                    "change_id": change.id if change else None,
                    "kind": "handle",
                    "message": "Operation has no target handle",
                    "forceable": False,
                }
            )
            continue
        try:
            obj, etag = await _fetch_object(
                ctx, operation.object_type, operation.handle
            )
        except Exception as exc:
            issues.append(
                {
                    "change_id": change.id if change else None,
                    "kind": "preflight",
                    "message": f"Could not read {operation.object_type} "
                    f"{operation.handle}: {exc}",
                    "forceable": False,
                }
            )
            continue
        current_objects[operation.handle] = obj
        if etag:
            etags[operation.handle] = etag
        check_baseline(operation, change, obj, etag)
    return issues, current_objects, etags, fingerprints


def _operation_summary(operation: PlannedOperation) -> dict[str, Any]:
    return {
        "order": operation.order,
        "op": operation.op,
        "object_type": operation.object_type,
        "handle": operation.handle,
        "planned_handle": operation.planned_handle,
        "change_ids": operation.change_ids,
        "status": operation.status,
        "transaction_id": operation.transaction_id,
        "error": operation.error,
    }


def _apply_lease_live(session: DiffSession) -> bool:
    """Return True while another apply attempt's lease is still active."""

    if session.status != "applying" or session.apply is None:
        return False

    def parse(value: str | None) -> datetime | None:
        if not value:
            return None
        try:
            parsed = datetime.fromisoformat(value)
        except (TypeError, ValueError):
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed

    expiry = parse(session.apply.lease_expires_at)
    if expiry is None:
        updated = parse(session.updated_at)
        expiry = updated + STALE_APPLYING_AFTER if updated is not None else None
    if expiry is None:
        return True
    return datetime.now(timezone.utc) < expiry


def _claim_apply(store: DiffStore, session: DiffSession) -> None:
    """Atomically claim the session for this apply attempt.

    The revision CAS ensures two callers cannot both start applying from the
    same loaded state.  Every later persist uses the resulting attempt ID.
    """

    if session.apply is None:
        raise ToolError("Session has no apply attempt to persist")

    def mutator(current: DiffSession) -> None:
        if current.status == "applied":
            raise ToolError("Diff session was already applied")
        if current.status == "applying":
            raise ToolError(
                "Another apply attempt is active; wait for its lease to expire"
            )
        if current.status in {"discarded", "undoing", "undone", "undo_partial"}:
            raise ToolError(
                f"Session is {current.status}; create a new comparison before applying"
            )
        current.status = "applying"
        current.apply = session.apply

    try:
        updated = store.update(
            session.id,
            mutator,
            expected_revision=session.revision,
            bump_revision=True,
        )
    except RevisionConflictError as exc:
        raise ToolError(
            "Diff session changed while starting apply; re-fetch and retry"
        ) from exc
    session.revision = updated.revision
    session.content_hash = updated.content_hash
    session.updated_at = updated.updated_at


async def _persist_apply(store: DiffStore, session: DiffSession) -> None:
    if session.apply is None:
        raise ToolError("Session has no apply attempt to persist")
    apply_state = session.apply
    attempt_id = apply_state.attempt_id

    def mutator(current: DiffSession) -> None:
        if (
            current.apply is not None
            and current.apply.attempt_id == attempt_id
            and current.apply.lease_expires_at is not None
        ):
            # Heartbeat updates the stored lease independently; do not
            # overwrite it with the stale in-memory value.
            apply_state.lease_expires_at = current.apply.lease_expires_at
        current.status = session.status
        current.apply = apply_state

    try:
        updated = store.update(
            session.id,
            mutator,
            expected_attempt_id=attempt_id,
            bump_revision=False,
        )
    except ApplyAttemptError as exc:
        raise ToolError(str(exc)) from exc
    session.content_hash = updated.content_hash
    session.updated_at = updated.updated_at


async def _execute_operations(
    ctx: Context,
    store: DiffStore,
    session: DiffSession,
    *,
    runtime: DiffRuntimeConfig,
    force: bool,
    fingerprints: dict[str, str],
) -> dict[str, Any]:
    assert session.apply is not None
    baseline = session.apply.base_transaction_id
    applied = 0
    failed = 0
    for operation in session.apply.operations:
        if operation.status == "applied":
            applied += 1
            continue
        operation.post_started = True
        session.apply.post_started = True
        pre_delete_etag: str | None = None
        pre_delete_before: dict[str, Any] | None = None
        if operation.op in {"update", "delete"} and operation.handle:
            try:
                pre_delete_before, pre_delete_etag = await _fetch_object(
                    ctx, operation.object_type, operation.handle
                )
                if operation.before is None:
                    operation.before = pre_delete_before
            except Exception:
                pre_delete_etag = None
                pre_delete_before = None
        await _persist_apply(store, session)
        store.append_journal(
            session.id,
            {
                "at": _now(),
                "event": "post_started",
                "order": operation.order,
                "op": operation.op,
                "object_type": operation.object_type,
                "handle": operation.handle,
                "planned_handle": operation.planned_handle,
            },
            expected_attempt_id=session.apply.attempt_id,
        )
        try:
            if operation.op == "create":
                result = await _create(
                    ctx,
                    cast(WritableObjectType, operation.object_type),
                    operation.payload,
                )
                operation.after = result
                if operation.planned_handle:
                    try:
                        full, _ = await _fetch_object(
                            ctx, operation.object_type, operation.planned_handle
                        )
                        operation.after = full
                    except Exception:
                        pass
            elif operation.op == "update":
                # When no ETag was captured, ``_update`` cannot use
                # If-Match.  Re-verify the raw fingerprint immediately
                # before writing so a concurrent edit between preflight and
                # this write is not silently overwritten.
                if (
                    not force
                    and not operation.expected_etag
                    and operation.base_fingerprint
                    and operation.handle
                ):
                    current, _ = await _fetch_object(
                        ctx, operation.object_type, operation.handle
                    )
                    if record_fingerprint(current) != operation.base_fingerprint:
                        raise ToolError(
                            f"{operation.object_type} {operation.handle} changed "
                            "after preflight; refusing to update"
                        )
                result = await _update(
                    ctx,
                    cast(WritableObjectType, operation.object_type),
                    operation.handle or "",
                    operation.payload,
                    merge=True,
                    expected_etag=operation.expected_etag,
                    force=force,
                )
                operation.after = result
                if operation.handle:
                    try:
                        full, _ = await _fetch_object(
                            ctx, operation.object_type, operation.handle
                        )
                        operation.after = full
                    except Exception:
                        pass
            elif operation.op == "delete":
                # Gramps Web ignores If-Match on DELETE, so re-check the
                # captured ETag (or raw fingerprint when ETags are
                # unavailable) immediately before deleting.  A residual race
                # between this GET and the DELETE remains.
                if not force:
                    verified = False
                    if operation.expected_etag and pre_delete_etag:
                        verified = pre_delete_etag == operation.expected_etag
                    elif operation.base_fingerprint and pre_delete_before:
                        verified = (
                            record_fingerprint(pre_delete_before)
                            == operation.base_fingerprint
                        )
                    if not verified:
                        raise ToolError(
                            f"{operation.object_type} {operation.handle} changed "
                            "or could not be verified since preflight; refusing "
                            "to delete"
                        )
                result = await _delete(
                    ctx,
                    cast(WritableObjectType, operation.object_type),
                    operation.handle or "",
                    confirm=True,
                )
                operation.after = result
            else:
                change = next(
                    (
                        item
                        for item in session.changes
                        if item.id in operation.change_ids
                    ),
                    None,
                )
                if change is None or not change.merge_plan:
                    raise ToolError("Merge operation has no plan")
                # The stored plan may carry canonical-payload fingerprints
                # from resolution time.  ``execute_merge_plan`` re-reads raw
                # records, so give it the raw fingerprints captured during
                # preflight to avoid a false ETag/fingerprint conflict.
                merge_plan = deepcopy(change.merge_plan)
                for role, handle_key in (
                    ("phoenix", "phoenix_handle"),
                    ("titanic", "titanic_handle"),
                ):
                    merge_handle = merge_plan.get(handle_key)
                    if merge_handle in fingerprints:
                        merge_plan[f"{role}_fingerprint"] = fingerprints[merge_handle]
                result = await execute_merge_plan(
                    ctx,
                    merge_plan,
                    expected_phoenix_etag=merge_plan.get("phoenix_etag"),
                    expected_titanic_etag=merge_plan.get("titanic_etag"),
                    force=force,
                    acknowledge_conflicts=bool(
                        change.resolution.get("acknowledge_conflicts", False)
                    ),
                )
                operation.after = result
                if isinstance(result, dict) and result.get("undo_plan"):
                    undo_plan = result["undo_plan"]
                    identity = (
                        undo_plan.get("phoenix_handle"),
                        undo_plan.get("titanic_handle"),
                    )
                    session.apply.undo_plans = [
                        existing
                        for existing in session.apply.undo_plans
                        if (
                            existing.get("phoenix_handle"),
                            existing.get("titanic_handle"),
                        )
                        != identity
                    ]
                    session.apply.undo_plans.append(undo_plan)
                    # Keep the legacy single-plan field for compatibility.
                    session.apply.undo_plan = undo_plan
                merge_outcome = (
                    str(result.get("operation") or "")
                    if isinstance(result, dict)
                    else ""
                )
                if merge_outcome in {"merge_failed", "aborted"}:
                    operation.status = "failed"
                    operation.error = str(result.get("error") or merge_outcome)
                    failed += 1
                    session.status = "partial" if applied else "failed"
                    session.apply.status = session.status
                    session.apply.error = operation.error
                    store.append_journal(
                        session.id,
                        {
                            "at": _now(),
                            "event": "operation_failed",
                            "order": operation.order,
                            "op": operation.op,
                            "error": operation.error,
                        },
                        expected_attempt_id=session.apply.attempt_id,
                    )
                    break
            operation.status = "applied"
            applied += 1
            transaction_id = None
            try:
                if operation.op == "merge":
                    transaction_id = (
                        result.get("merge_transaction_id")
                        if isinstance(result, dict)
                        else None
                    )
                else:
                    transaction_id = await _find_transaction_id(
                        ctx,
                        operation.object_type,
                        operation.handle or operation.planned_handle or "",
                        after_id=baseline,
                        deleted=operation.op == "delete",
                    )
            except Exception:
                transaction_id = None
            if isinstance(transaction_id, int):
                operation.transaction_id = transaction_id
                if transaction_id not in session.apply.transaction_ids:
                    session.apply.transaction_ids.append(transaction_id)
        except Exception as exc:
            operation.status = "failed"
            operation.error = str(exc)
            failed += 1
            # Journal while the attempt is still "applying": append_journal
            # compare-and-swaps on the active attempt and rejects terminal
            # sessions.
            store.append_journal(
                session.id,
                {
                    "at": _now(),
                    "event": "operation_failed",
                    "order": operation.order,
                    "error": str(exc),
                },
                expected_attempt_id=session.apply.attempt_id,
            )
            session.status = "partial" if applied else "failed"
            session.apply.status = session.status
            session.apply.error = str(exc)
            # Persist the terminal state once below, while the stored
            # session is still "applying" for the attempt CAS.
            break
        await _persist_apply(store, session)
        store.append_journal(
            session.id,
            {
                "at": _now(),
                "event": "operation_applied",
                "order": operation.order,
                "op": operation.op,
                "transaction_id": operation.transaction_id,
            },
            expected_attempt_id=session.apply.attempt_id,
        )
        store.heartbeat(session.id, session.apply.attempt_id)
    if failed == 0:
        session.status = "applied"
        session.apply.status = "applied"
        session.apply.error = None
    session.apply.result = {
        "applied": applied,
        "failed": failed,
        "total": len(session.apply.operations),
        "transaction_ids": list(session.apply.transaction_ids),
    }
    await _persist_apply(store, session)
    return session.apply.result


async def _reconcile_apply(
    ctx: Context,
    store: DiffStore,
    session: DiffSession,
) -> dict[str, Any]:
    if session.apply is None:
        raise ToolError("Session has no apply attempt to reconcile")
    outcomes: list[dict[str, Any]] = []
    for operation in session.apply.operations:
        if operation.status == "applied":
            continue
        state = "pending"
        try:
            if operation.op == "create" and operation.planned_handle:
                obj, _ = await _fetch_object(
                    ctx, operation.object_type, operation.planned_handle
                )
                if obj.get("handle") == operation.planned_handle:
                    state = "applied"
                    operation.after = obj
            elif operation.op == "update" and operation.handle:
                obj, _ = await _fetch_object(
                    ctx, operation.object_type, operation.handle
                )
                if operation.after and record_fingerprint(obj) == record_fingerprint(
                    operation.after
                ):
                    state = "applied"
                else:
                    state = "pending"
            elif operation.op == "delete" and operation.handle:
                try:
                    await _fetch_object(ctx, operation.object_type, operation.handle)
                except GrampsApiError as exc:
                    if exc.status_code == 404 and operation.post_started:
                        state = "applied"
                except Exception:
                    state = "pending"
            elif operation.op == "merge":
                change = next(
                    (
                        item
                        for item in session.changes
                        if item.id in operation.change_ids
                    ),
                    None,
                )
                if change and change.merge_plan:
                    phoenix = change.merge_plan.get("phoenix_handle")
                    titanic = change.merge_plan.get("titanic_handle")
                    phoenix_exists = False
                    titanic_exists = False
                    try:
                        if isinstance(phoenix, str):
                            await _fetch_object(ctx, change.object_type, phoenix)
                            phoenix_exists = True
                    except Exception:
                        pass
                    try:
                        if isinstance(titanic, str):
                            await _fetch_object(ctx, change.object_type, titanic)
                            titanic_exists = True
                    except Exception:
                        pass
                    if phoenix_exists and not titanic_exists and operation.post_started:
                        state = "applied"
        except Exception:
            state = "pending"
        operation.status = state
        outcomes.append(
            {
                "order": operation.order,
                "op": operation.op,
                "status": state,
            }
        )
    # The caller persists these outcomes as part of a claimed attempt; the
    # session may not be in the "applying" state yet.
    return {"operations": outcomes}


async def gramps_apply_diff(
    ctx: Context,
    session_id: DiffSessionId,
    dry_run: bool = False,
    confirm: bool = False,
    interactive_confirm: bool = False,
    plan_hash: str | None = None,
    on_conflict: Literal["abort", "skip"] = "abort",
    allow_deletions: bool = False,
    allow_cascade: bool = False,
    force: bool = False,
    force_token: str | None = None,
    reconcile: bool = False,
    actor: str | None = None,
    idempotency_key: Annotated[
        str | None,
        Field(
            max_length=128,
            description="Replay-safe key scoped to this tool.",
        ),
    ] = None,
    auto_backup: Annotated[
        bool | None,
        Field(description="Override GRAMPS_MCP_WRITE_AUTO_BACKUP for this call."),
    ] = None,
) -> dict[str, Any]:
    """Dry-run or apply the selected diff plan with ETag/fingerprint safety."""

    runtime = _runtime(ctx)
    store = _store(ctx)
    session = _load_working(store, session_id)
    await _sync_proposal_status(ctx, session)
    if session.status == "applied":
        return {
            "session_id": session.id,
            "status": "applied",
            "result": session.apply.result if session.apply else None,
            "already_applied": True,
        }
    if session.status in {"discarded", "undoing", "undone", "undo_partial"}:
        raise ToolError(
            f"Session is {session.status}; create a new comparison before applying"
        )
    if session.status == "applying" and reconcile and _apply_lease_live(session):
        raise ToolError(
            "An apply attempt is still active; wait for its lease to expire "
            "before reconciling"
        )
    if session.status in {"applying", "needs_reconciliation", "partial", "failed"}:
        if not reconcile:
            raise ToolError(
                f"Session is {session.status}; use reconcile=true after "
                "verifying the tree"
            )
    # A proposal may have applied a selected change through the review path.
    # Exclude it before building the plan so it is never applied twice.
    proposal_applied = [
        change
        for change in session.changes
        if change.selected and change.action != "noop" and change.status == "applied"
    ]
    for change in proposal_applied:
        change.selected = False
    selected = [
        change
        for change in session.changes
        if change.selected and change.action != "noop"
    ]
    if not selected:
        if proposal_applied:
            return {
                "session_id": session.id,
                "status": "applied",
                "already_applied": True,
                "applied_change_ids": sorted(change.id for change in proposal_applied),
            }
        raise ToolError("No changes are selected for apply")
    if len(selected) > runtime.max_apply_changes:
        raise ToolError(
            f"{len(selected)} changes selected; the apply limit is "
            f"{runtime.max_apply_changes}"
        )
    plan = build_apply_plan(session)
    if plan.incompatible:
        raise ToolError(
            "Selected changes contain incompatible operations: "
            + json.dumps(plan.incompatible[:10])
        )
    if plan.missing_dependencies:
        raise ToolError(
            "Selected changes have missing dependencies: "
            + json.dumps(plan.missing_dependencies[:10])
        )
    if proposal_applied and (plan_hash is None or plan_hash != plan.plan_hash):
        return {
            "session_id": session.id,
            "requires_plan_confirmation": True,
            "plan_hash": plan.plan_hash,
            "plan": {
                "operations": [
                    _operation_summary(operation) for operation in plan.operations
                ],
                "stats": plan.stats,
            },
            "already_applied_change_ids": sorted(
                change.id for change in proposal_applied
            ),
            "dry_run": True,
        }
    conflicted = [change.id for change in selected if change.status == "conflict"]
    if plan.conflicts or conflicted:
        raise ToolError(
            "Selected changes have unresolved conflicts: "
            + ", ".join([*plan.conflicts, *conflicted][:10])
        )
    if plan_hash is None:
        return {
            "session_id": session.id,
            "requires_plan_confirmation": True,
            "plan_hash": plan.plan_hash,
            "plan": {
                "operations": [
                    _operation_summary(operation) for operation in plan.operations
                ],
                "stats": plan.stats,
            },
            "dry_run": True,
        }
    if plan_hash != plan.plan_hash:
        raise ToolError(
            "plan_hash is stale; re-fetch the session and confirm the new plan"
        )

    if reconcile and session.apply is not None:
        await _reconcile_apply(ctx, store, session)
        if all(operation.status == "applied" for operation in session.apply.operations):
            # Claim the session before recording the reconciled terminal
            # state, so this write is also protected by attempt CAS.
            session.apply.attempt_id = new_attempt_id()
            session.apply.started_at = _now()
            session.apply.started_by = _actor(ctx, actor)
            session.apply.lease_expires_at = (
                datetime.now(timezone.utc) + STALE_APPLYING_AFTER
            ).isoformat()
            session.apply.status = "applying"
            session.status = "applying"
            _claim_apply(store, session)
            session.status = "applied"
            session.apply.status = "applied"
            session.apply.result = {
                "applied": len(session.apply.operations),
                "failed": 0,
                "total": len(session.apply.operations),
                "reconciled": True,
            }
            await _persist_apply(store, session)
            return {
                "session_id": session.id,
                "status": "applied",
                "result": session.apply.result,
            }
        plan.operations = session.apply.operations

    issues, current_objects, etags, fingerprints = await _preflight(ctx, session, plan)
    already_ids = {
        issue["change_id"]
        for issue in issues
        if issue.get("already_applied") and issue.get("change_id")
    }
    if already_ids and all(issue.get("already_applied") for issue in issues):
        for change in session.changes:
            if change.id in already_ids:
                change.selected = False
                change.status = "applied"
        session = _persist_working(
            store,
            session,
            expected_revision=session.revision,
            changes=session.changes,
            conflicts=session.conflicts,
        )
        remaining = [
            change
            for change in session.changes
            if change.selected and change.action != "noop"
        ]
        if not remaining:
            return {
                "session_id": session.id,
                "status": "applied",
                "already_applied": True,
                "applied_change_ids": sorted(already_ids),
            }
        new_plan = build_apply_plan(session)
        return {
            "session_id": session.id,
            "requires_plan_confirmation": True,
            "plan_hash": new_plan.plan_hash,
            "already_applied_change_ids": sorted(already_ids),
            "issues": issues,
        }
    if issues and on_conflict == "skip":
        skip_ids = {issue["change_id"] for issue in issues if issue.get("change_id")}
        for change in session.changes:
            if change.id in skip_ids:
                change.selected = False
                change.status = "skipped"
        session = _persist_working(
            store,
            session,
            expected_revision=session.revision,
            changes=session.changes,
            conflicts=session.conflicts,
        )
        remaining = [
            change
            for change in session.changes
            if change.selected and change.action != "noop"
        ]
        if not remaining:
            return {
                "session_id": session.id,
                "requires_plan_confirmation": False,
                "plan_hash": None,
                "skipped_change_ids": sorted(skip_ids),
                "issues": issues,
                "no_changes_remaining": True,
            }
        new_plan = build_apply_plan(session)
        return {
            "session_id": session.id,
            "requires_plan_confirmation": True,
            "plan_hash": new_plan.plan_hash,
            "skipped_change_ids": sorted(skip_ids),
            "issues": issues,
        }
    if issues:
        forceable = all(issue.get("forceable") for issue in issues)
        if not force or not forceable:
            return {
                "session_id": session.id,
                "conflict": True,
                "issues": issues,
                "plan_hash": plan.plan_hash,
            }
        token = _force_token(plan.plan_hash, etags, fingerprints)
        if force_token is None:
            return {
                "session_id": session.id,
                "requires_force_confirmation": True,
                "force_token": token,
                "plan_hash": plan.plan_hash,
                "issues": issues,
            }
        if not secrets.compare_digest(force_token, token):
            raise ToolError("force_token does not match the current tree state")

    if dry_run:
        return {
            "session_id": session.id,
            "dry_run": True,
            "plan_hash": plan.plan_hash,
            "operations": [
                _operation_summary(operation) for operation in plan.operations
            ],
            "stats": plan.stats,
            "issues": issues,
        }

    delete_ops = [
        operation for operation in plan.operations if operation.op == "delete"
    ]
    if delete_ops:
        if not (runtime.allow_deletions and allow_deletions):
            raise ToolError(
                "Deletion apply requires GRAMPS_MCP_DIFF_ALLOW_DELETIONS=true "
                "and allow_deletions=true"
            )
        for operation in delete_ops:
            delete_change = next(
                (item for item in session.changes if item.id in operation.change_ids),
                None,
            )
            if delete_change and delete_change.impact.get("total"):
                if not allow_cascade:
                    raise ToolError(
                        "Deletion has referencing records; pass "
                        "allow_cascade=true after reviewing impact"
                    )
                # Reference-removal cascade updates are not implemented.
                # Refuse rather than leaving dangling references behind.
                raise ToolError(
                    "Cascade deletion is not supported for diff sessions; "
                    "remove or re-point referencing records first"
                )
    if not confirm:
        if interactive_confirm:
            await confirm_or_elicit(ctx, "gramps_apply_diff")
        else:
            raise ToolError(
                "Apply requires confirm=true after reviewing the dry-run plan"
            )

    if reconcile and session.apply is not None:
        session.apply.attempt_id = new_attempt_id()
        session.apply.started_at = _now()
        session.apply.started_by = _actor(ctx, actor)
        session.apply.lease_expires_at = (
            datetime.now(timezone.utc) + STALE_APPLYING_AFTER
        ).isoformat()
        session.apply.plan_hash = plan.plan_hash
        # A retry writes new transactions; do not associate them with the
        # previous attempt's baseline when building the undo plan.
        session.apply.base_transaction_id = await _latest_transaction_id(ctx)
        session.apply.status = "applying"
        session.apply.error = None
        session.apply.result = None
        session.status = "applying"
    else:
        session.apply = ApplyState(
            attempt_id=new_attempt_id(),
            started_at=_now(),
            started_by=_actor(ctx, actor),
            lease_expires_at=(
                datetime.now(timezone.utc) + STALE_APPLYING_AFTER
            ).isoformat(),
            plan_hash=plan.plan_hash,
            base_transaction_id=await _latest_transaction_id(ctx),
            status="applying",
            operations=plan.operations,
        )
        session.status = "applying"
    _claim_apply(store, session)
    recorder = current_recorder()
    if recorder is not None:
        recorder.set_reference("diff_session_id", session.id)
        recorder.set_reference("plan_hash", plan.plan_hash)
    result = await _execute_operations(
        ctx,
        store,
        session,
        runtime=runtime,
        force=force,
        fingerprints=fingerprints,
    )
    return {
        "session_id": session.id,
        "status": session.status,
        "result": result,
        "semantic_index_stale": True,
    }


# ---------------------------------------------------------------------------
# Undo


def _build_undo_steps(session: DiffSession) -> list[dict[str, Any]]:
    steps: list[dict[str, Any]] = []
    if session.apply is None:
        return steps
    undo_plans = list(session.apply.undo_plans)
    if not undo_plans and session.apply.undo_plan:
        undo_plans = [session.apply.undo_plan]
    # Merges execute in plan order, so their undo plans must run in reverse.
    for undo_plan in reversed(undo_plans):
        plan_steps = undo_plan.get("steps") if isinstance(undo_plan, dict) else None
        if isinstance(plan_steps, list):
            steps.extend(plan_steps)
    for operation in sorted(
        session.apply.operations, key=lambda item: item.order, reverse=True
    ):
        if operation.op == "merge":
            continue
        if operation.transaction_id is not None:
            steps.append(
                {
                    "order": len(steps) + 1,
                    "role": operation.op,
                    "transaction_id": operation.transaction_id,
                    "handle": operation.handle,
                }
            )
    return steps


async def _await_undo_result(ctx: Context, payload: Any) -> Any:
    """Wait for the background task returned by a transaction undo.

    Gramps Web answers ``POST /api/transactions/history/{id}/undo`` with a
    task. Marking the session ``undone`` before that task finishes would
    report a restore that has not happened yet.
    """

    task = payload.get("task") if isinstance(payload, dict) else None
    task_id = task.get("id") if isinstance(task, dict) else None
    if not isinstance(task_id, str) or not task_id:
        return payload
    from .quality import wait_for_task

    try:
        return await wait_for_task(ctx, task_id, timeout=120.0, poll_interval=0.5)
    except TypeError:
        # Minimal contexts in unit tests may not implement progress
        # reporting; poll the task directly instead.
        import asyncio
        import time

        started = time.monotonic()
        while time.monotonic() - started < 120.0:
            current = await client(ctx).get_json(
                f"/api/tasks/{task_id}", use_cache=False
            )
            state = str(current.get("state") or current.get("status") or "").upper()
            if state in {"SUCCESS", "SUCCEEDED"}:
                return current
            if state in {"FAILURE", "FAILED", "LOST"}:
                raise ToolError(f"Undo task {task_id} failed: {current}")
            await asyncio.sleep(0.5)
        raise ToolError(f"Undo task {task_id} did not finish in time")


def _transaction_handles(transaction: dict[str, Any]) -> set[str]:
    handles: set[str] = set()
    for change in _transaction_changes(transaction):
        for key in ("handle", "obj_handle"):
            direct = change.get(key)
            if isinstance(direct, str):
                handles.add(direct)
        for key in ("old", "new", "old_data", "new_data"):
            obj = change.get(key)
            if isinstance(obj, dict) and isinstance(obj.get("handle"), str):
                handles.add(obj["handle"])
    return handles


async def gramps_undo_diff(
    ctx: Context,
    session_id: DiffSessionId,
    dry_run: bool = False,
    confirm: bool = False,
    interactive_confirm: bool = False,
    mode: Literal["transaction", "compensate"] = "transaction",
    force: bool = False,
    transaction_ids: list[int] | None = None,
    actor: str | None = None,
    idempotency_key: Annotated[
        str | None,
        Field(
            max_length=128,
            description="Replay-safe key scoped to this tool.",
        ),
    ] = None,
    auto_backup: Annotated[
        bool | None,
        Field(description="Override GRAMPS_MCP_WRITE_AUTO_BACKUP for this call."),
    ] = None,
) -> dict[str, Any]:
    """Undo an applied/partial session through transaction history."""

    store = _store(ctx)
    session = _load_working(store, session_id)
    if session.status not in {"applied", "partial", "undo_partial"}:
        raise ToolError(
            f"Session is {session.status}; only applied/partial sessions can be undone"
        )
    if session.apply is None:
        raise ToolError("Session has no apply journal")
    steps = _build_undo_steps(session)
    if transaction_ids:
        wanted = set(transaction_ids)
        steps = [step for step in steps if step.get("transaction_id") in wanted]
    session_handles = {
        operation.handle or operation.planned_handle
        for operation in session.apply.operations
        if operation.handle or operation.planned_handle
    }
    checks: list[dict[str, Any]] = []
    if mode == "transaction":
        for step in steps:
            transaction_id = step.get("transaction_id")
            if not isinstance(transaction_id, int):
                continue
            transactions = await _history(
                ctx, pagesize=100, after_id=transaction_id - 1, sort="id"
            )
            transaction = next(
                (item for item in transactions if item.get("id") == transaction_id),
                None,
            )
            if transaction is not None:
                outside = _transaction_handles(transaction) - session_handles
                if outside and not force:
                    raise ToolError(
                        f"Transaction {transaction_id} also contains handles "
                        f"outside this session: {sorted(outside)[:5]}; "
                        "pass force=true to override"
                    )
            check = await _check_undo(ctx, transaction_id)
            checks.append({"transaction_id": transaction_id, "check": check})
            if isinstance(check, dict) and check.get("error") and not force:
                raise ToolError(
                    f"Undo check failed for transaction {transaction_id}: "
                    f"{check['error']}"
                )
    if dry_run:
        return {
            "session_id": session.id,
            "dry_run": True,
            "mode": mode,
            "steps": steps,
            "checks": checks,
        }
    if not confirm:
        if interactive_confirm:
            await confirm_or_elicit(ctx, "gramps_undo_diff")
        else:
            raise ToolError("Undo requires confirm=true after reviewing the plan")

    recorder = current_recorder()
    if recorder is not None:
        recorder.set_reference("diff_session_id", session.id)
        recorder.set_reference("undo_diff_session_id", session.id)
        if session.apply is not None and session.apply.plan_hash:
            recorder.set_reference("plan_hash", session.apply.plan_hash)

    undo = UndoState(
        attempt_id=new_attempt_id(),
        started_at=_now(),
        started_by=_actor(ctx, actor),
        status="undoing",
        mode=mode,
        steps=steps,
        transaction_ids=[
            step["transaction_id"]
            for step in steps
            if isinstance(step.get("transaction_id"), int)
        ],
    )
    session.undo = undo
    session.status = "undoing"

    def undo_mutator(current: DiffSession) -> None:
        current.status = "undoing"
        current.undo = undo

    store.update(session.id, undo_mutator, bump_revision=False)
    results: list[dict[str, Any]] = []
    manual_required: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    if not steps and mode == "transaction":
        manual_required.append(
            {
                "reason": "manual_restore_required",
                "detail": "No transaction IDs were recorded for this session.",
            }
        )
    if mode == "transaction":
        for step in steps:
            transaction_id = step.get("transaction_id")
            if not isinstance(transaction_id, int):
                continue
            try:
                payload = await client(ctx).post_json(
                    f"/api/transactions/history/{transaction_id}/undo",
                    params={"force": str(force).lower()},
                )
                results.append(
                    {
                        "transaction_id": transaction_id,
                        "result": await _await_undo_result(ctx, payload),
                    }
                )
            except Exception as exc:
                manual_required.append(
                    {
                        "transaction_id": transaction_id,
                        "error": str(exc),
                    }
                )
                if not force:
                    break
    else:
        for operation in sorted(
            session.apply.operations, key=lambda item: item.order, reverse=True
        ):
            # Never compensate an operation that did not execute.
            if operation.status != "applied":
                skipped.append(
                    {
                        "order": operation.order,
                        "op": operation.op,
                        "status": operation.status,
                        "reason": "not_applied",
                    }
                )
                continue
            if operation.op == "create" and operation.planned_handle:
                try:
                    current, _ = await _fetch_object(
                        ctx, operation.object_type, operation.planned_handle
                    )
                except GrampsApiError as exc:
                    if exc.status_code == 404:
                        results.append(
                            {
                                "order": operation.order,
                                "op": "delete_created",
                                "handle": operation.planned_handle,
                                "status": "already_absent",
                            }
                        )
                        continue
                    manual_required.append(
                        {"order": operation.order, "error": str(exc)}
                    )
                    continue
                except Exception as exc:
                    manual_required.append(
                        {"order": operation.order, "error": str(exc)}
                    )
                    continue
                if not force and not isinstance(operation.after, dict):
                    manual_required.append(
                        {
                            "order": operation.order,
                            "op": "delete_created",
                            "handle": operation.planned_handle,
                            "reason": "missing_after_image",
                        }
                    )
                    continue
                if not force and record_fingerprint(current) != record_fingerprint(
                    cast(dict[str, Any], operation.after)
                ):
                    manual_required.append(
                        {
                            "order": operation.order,
                            "op": "delete_created",
                            "handle": operation.planned_handle,
                            "reason": "concurrent_edit",
                        }
                    )
                    continue
                try:
                    await _delete(
                        ctx,
                        cast(WritableObjectType, operation.object_type),
                        operation.planned_handle,
                        confirm=True,
                    )
                    results.append(
                        {
                            "order": operation.order,
                            "op": "delete_created",
                            "handle": operation.planned_handle,
                        }
                    )
                except Exception as exc:
                    manual_required.append(
                        {"order": operation.order, "error": str(exc)}
                    )
            elif operation.op == "update" and operation.handle and operation.before:
                try:
                    current, _ = await _fetch_object(
                        ctx, operation.object_type, operation.handle
                    )
                except Exception as exc:
                    manual_required.append(
                        {"order": operation.order, "error": str(exc)}
                    )
                    continue
                if not force and (
                    not isinstance(operation.after, dict)
                    or record_fingerprint(current)
                    != record_fingerprint(operation.after)
                ):
                    manual_required.append(
                        {
                            "order": operation.order,
                            "op": "restore_update",
                            "handle": operation.handle,
                            "reason": "concurrent_edit",
                        }
                    )
                    continue
                try:
                    await _update(
                        ctx,
                        cast(WritableObjectType, operation.object_type),
                        operation.handle,
                        operation.before,
                        merge=False,
                    )
                    results.append(
                        {
                            "order": operation.order,
                            "op": "restore_update",
                            "handle": operation.handle,
                        }
                    )
                except Exception as exc:
                    manual_required.append(
                        {"order": operation.order, "error": str(exc)}
                    )
            else:
                manual_required.append(
                    {
                        "order": operation.order,
                        "op": operation.op,
                        "handle": operation.handle,
                        "reason": "manual_restore_required",
                    }
                )
    undo.result = {
        "steps": results,
        "manual_restore_required": manual_required,
        "skipped": skipped,
    }
    undo.status = "undone" if not manual_required else "undo_partial"
    session.status = "undone" if not manual_required else "undo_partial"

    def final_undo_mutator(current: DiffSession) -> None:
        current.status = session.status
        current.undo = undo

    store.update(session.id, final_undo_mutator, bump_revision=False)
    return {
        "session_id": session.id,
        "status": session.status,
        "mode": mode,
        "steps": steps,
        "checks": checks,
        "result": undo.result,
        "semantic_index_stale": True,
    }


async def _sync_proposal_status(ctx: Context, session: DiffSession) -> dict[str, Any]:
    """Refresh proposal statuses stored on changes."""

    try:
        from .tenancy import active_review_store

        review_store = active_review_store(ctx)
    except Exception:
        return {}
    statuses: dict[str, Any] = {}
    for change in session.changes:
        if not change.proposal_id:
            continue
        proposal = review_store.get(change.proposal_id)
        if proposal is None:
            statuses[change.id] = "missing"
            continue
        statuses[change.id] = proposal.status
        if proposal.status == "applied":
            change.status = "applied"
        elif proposal.status in {"rejected", "failed"}:
            change.status = proposal.status
    return statuses


def _redact_change(
    change: Change,
    policy: PrivacyPolicy,
    living: bool | None = None,
) -> dict[str, Any]:
    return redact_change_for_output(change, policy, living)


def _apply_plan(
    session: DiffSession,
    *,
    current_objects: dict[str, dict[str, Any]] | None = None,
) -> ApplyPlan:
    return build_apply_plan(session, current_objects=current_objects)


def register_diff_tools(
    mcp: MCPServer,
    *,
    toolsets: frozenset[str] = frozenset({"all"}),
    writes_enabled: bool = False,
    admin_enabled: bool = False,
    include_read: bool = True,
) -> None:
    """Register diff tools.

    ``server.py`` registers the read-only diff tools through ``READ_TOOLS``
    and calls this with ``include_read=False`` so the local-write and
    write-gated tools are added exactly once.
    """

    def enabled(name: str) -> bool:
        if name in DIFF_WRITE_TOOL_NAMES and not writes_enabled:
            return False
        if "all" in toolsets or "review" in toolsets:
            return True
        if name in DIFF_WRITE_TOOL_NAMES and "writes" in toolsets:
            return writes_enabled
        return tool_enabled(
            name,
            toolsets=toolsets,
            writes_enabled=writes_enabled,
            admin_enabled=admin_enabled,
            extra_write_names=DIFF_WRITE_TOOL_NAMES,
        )

    from .privacy_mode import privacy_guard

    func: Any
    if include_read:
        for func in (
            gramps_list_diff_sessions,
            gramps_get_diff_session,
            gramps_get_diff_change,
        ):
            if enabled(func.__name__):
                mcp.tool(
                    name=func.__name__,
                    title=DIFF_TITLES[func.__name__],
                    description=compose_description(func.__name__, func.__doc__),
                    annotations=READ_ONLY,
                )(tool_errors(privacy_guard(func)))
    for func in (
        gramps_compare_gedcom,
        gramps_compare_csv,
        gramps_compare_trees,
        gramps_resolve_diff,
        gramps_select_diff_changes,
        gramps_discard_diff_session,
        gramps_diff_to_proposals,
    ):
        if enabled(func.__name__):
            annotations = (
                OPEN_WORLD_LOCAL_WRITE if func is gramps_compare_trees else LOCAL_WRITE
            )
            mcp.tool(
                name=func.__name__,
                title=DIFF_TITLES[func.__name__],
                description=compose_description(func.__name__, func.__doc__),
                annotations=annotations,
            )(audit_tool(tool_errors(privacy_guard(func))))
    for func in (gramps_apply_diff, gramps_undo_diff):
        if enabled(func.__name__):
            journaled = journal_tool(
                origin="diff",
                destructive=True,
                requires_confirm=True,
                record_operations=False,
                backup_excluded=func is gramps_undo_diff,
            )(func)
            mcp.tool(
                name=func.__name__,
                title=DIFF_TITLES[func.__name__],
                description=compose_description(func.__name__, func.__doc__),
                annotations=DESTRUCTIVE_WRITE,
            )(audit_tool(tool_errors(journaled)))


DIFF_READ_TOOLS = [
    gramps_list_diff_sessions,
    gramps_get_diff_session,
    gramps_get_diff_change,
]
DIFF_LOCAL_WRITE_TOOLS = [
    gramps_compare_gedcom,
    gramps_compare_csv,
    gramps_compare_trees,
    gramps_resolve_diff,
    gramps_select_diff_changes,
    gramps_discard_diff_session,
    gramps_diff_to_proposals,
]
DIFF_WRITE_TOOLS = [gramps_apply_diff, gramps_undo_diff]


__all__ = [
    "DIFF_LOCAL_WRITE_TOOLS",
    "DIFF_LOCAL_WRITE_TOOL_NAMES",
    "DIFF_READ_TOOLS",
    "DIFF_READ_TOOL_NAMES",
    "DIFF_TITLES",
    "DIFF_TOOL_NAMES",
    "DIFF_WRITE_TOOLS",
    "DIFF_WRITE_TOOL_NAMES",
    "DiffRuntimeConfig",
    "OPEN_WORLD_LOCAL_WRITE",
    "gramps_apply_diff",
    "gramps_compare_csv",
    "gramps_compare_gedcom",
    "gramps_compare_trees",
    "gramps_diff_to_proposals",
    "gramps_discard_diff_session",
    "gramps_get_diff_change",
    "gramps_get_diff_session",
    "gramps_list_diff_sessions",
    "gramps_resolve_diff",
    "gramps_select_diff_changes",
    "gramps_undo_diff",
    "_apply_plan",
    "_redact_change",
    "register_diff_tools",
]

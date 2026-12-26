"""Server-wide privacy enforcement for Gramps MCP.

This module is intentionally self-contained: it is the phase-1 building
block for the server-wide privacy mode described in ``/tmp/privacy-plan.md``.
It does not modify any existing module.  Existing record-level enforcement is
reused from :mod:`gramps_mcp.privacy`; bundle-level filtering lives in
:mod:`gramps_mcp.privacy_bundles`.

The public surface is:

* :class:`ServerPrivacy` - immutable configuration and precedence rules.
* :data:`TOOL_STRATEGIES` - the strategy registry keyed by tool name.
* :func:`privacy_guard` - the registration-time decorator.
* :class:`PrivacyRedactor` - the two-phase collect/resolve/transform engine.
* :class:`PrivacyAuditWriter` - mode-0600 JSONL audit output.
* Strategy adapters for record trees, projections, relationships/timelines,
  source-enforced exports/reports/facts, opaque tasks, media/DNA, evidence and
  research, semantic search, monitoring, diff, review/transaction feeds,
  merges, and metadata.

Free text is not semantically scrubbed.  This matches the existing privacy
tools' documented limitation.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from copy import deepcopy
from functools import wraps
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError

from .formatting import summarize_items, summarize_object
from .privacy import (
    EXPORT_FORBIDDEN_OPTIONS,
    EXPORT_LIVING_MODES,
    INITIALS_WARNING,
    LIVING_NAME,
    REPORT_FORBIDDEN_OPTIONS,
    REPORT_LIVING_MODES,
    REQUIRED_REPORT_PRIVACY_OPTIONS,
    PrivacyPolicy,
    _coerce_policy,
    _collect_references,
    _count_private_entries,
    _count_private_references,
    _initials,
    _strip_private_references,
    redact_record,
    resolve_living_status,
)
from .shared import CLASS_NAMES, OBJECT_PATHS, PROFILE_TYPES, client

PrivacyMode = Literal["off", "warn", "redact", "strict"]

PRIVACY_MODES: tuple[str, ...] = ("off", "warn", "redact", "strict")
ENFORCED_MODES = frozenset({"redact", "strict"})

# Least restrictive -> most restrictive.  Used to clamp a per-call policy to
# the server policy floor.
LIVING_RESTRICTIVENESS: dict[str, int] = {
    "include_all": 0,
    "full_name_only": 1,
    "last_name_only": 2,
    "initials": 3,
    "replace_complete_name": 4,
    "exclude_all": 5,
}

STRATEGY_RECORD_TREE = "record_tree"
STRATEGY_PROJECTION = "projection"
STRATEGY_RELATIONSHIP = "relationship"
STRATEGY_SOURCE_ENFORCED = "source_enforced"
STRATEGY_OPAQUE_TASK = "opaque_task"
STRATEGY_MEDIA_DNA = "media_dna"
STRATEGY_EVIDENCE_RESEARCH = "evidence_research"
STRATEGY_SEMANTIC = "semantic"
STRATEGY_MONITORING = "monitoring"
STRATEGY_DIFF = "diff"
STRATEGY_REVIEW = "review"
STRATEGY_MERGE = "merge"
STRATEGY_METADATA = "metadata"
STRATEGY_PRIVACY_NATIVE = "privacy_native"

# Every read or event-producing tool must have an entry here.  A test asserts
# coverage against the server's registration lists so a new tool cannot
# silently bypass enforcement.
TOOL_STRATEGIES: dict[str, str] = {
    # Core read tools (server.py).
    "gramps_search": STRATEGY_RECORD_TREE,
    "gramps_list": STRATEGY_RECORD_TREE,
    "gramps_get": STRATEGY_RECORD_TREE,
    "gramps_get_many": STRATEGY_RECORD_TREE,
    "gramps_get_relationship": STRATEGY_RELATIONSHIP,
    "gramps_get_relationship_paths": STRATEGY_RELATIONSHIP,
    "gramps_get_person_timeline": STRATEGY_RELATIONSHIP,
    "gramps_get_family_timeline": STRATEGY_RELATIONSHIP,
    "gramps_get_event_span": STRATEGY_RELATIONSHIP,
    "gramps_get_ancestors": STRATEGY_RECORD_TREE,
    "gramps_get_descendants": STRATEGY_RECORD_TREE,
    "gramps_get_common_ancestors": STRATEGY_RECORD_TREE,
    "gramps_query": STRATEGY_PROJECTION,
    "gramps_query_people": STRATEGY_PROJECTION,
    "gramps_filter": STRATEGY_RECORD_TREE,
    "gramps_get_recent_changes": STRATEGY_REVIEW,
    "gramps_get_object_history": STRATEGY_REVIEW,
    "gramps_get_tree_stats": STRATEGY_METADATA,
    "gramps_get_types": STRATEGY_METADATA,
    "gramps_list_reports": STRATEGY_METADATA,
    "gramps_generate_report": STRATEGY_SOURCE_ENFORCED,
    "gramps_get_dna_matches": STRATEGY_MEDIA_DNA,
    "gramps_get_living": STRATEGY_METADATA,
    "gramps_get_capabilities": STRATEGY_METADATA,
    "gramps_find_tools": STRATEGY_METADATA,
    "gramps_describe_tool": STRATEGY_METADATA,
    # Extra read tools (extras_read.py).
    "gramps_get_person_ydna": STRATEGY_MEDIA_DNA,
    "gramps_get_people_timeline": STRATEGY_RELATIONSHIP,
    "gramps_get_families_timeline": STRATEGY_RELATIONSHIP,
    "gramps_get_place_coordinates": STRATEGY_RECORD_TREE,
    "gramps_get_facts": STRATEGY_SOURCE_ENFORCED,
    "gramps_get_name_formats": STRATEGY_METADATA,
    "gramps_get_name_groups": STRATEGY_METADATA,
    "gramps_get_bookmarks": STRATEGY_RECORD_TREE,
    "gramps_get_custom_filters": STRATEGY_METADATA,
    "gramps_get_translations": STRATEGY_METADATA,
    "gramps_translate": STRATEGY_METADATA,
    "gramps_get_holidays": STRATEGY_METADATA,
    "gramps_get_holiday": STRATEGY_METADATA,
    "gramps_get_date_formats": STRATEGY_METADATA,
    "gramps_get_metadata": STRATEGY_METADATA,
    "gramps_get_researcher": STRATEGY_METADATA,
    "gramps_get_server_metadata": STRATEGY_METADATA,
    "gramps_list_tasks": STRATEGY_OPAQUE_TASK,
    "gramps_get_task": STRATEGY_OPAQUE_TASK,
    "gramps_list_trees": STRATEGY_METADATA,
    "gramps_get_tree": STRATEGY_METADATA,
    "gramps_get_tree_config": STRATEGY_METADATA,
    "gramps_get_transaction": STRATEGY_REVIEW,
    "gramps_get_transaction_users": STRATEGY_METADATA,
    "gramps_check_undo_transaction": STRATEGY_REVIEW,
    "gramps_get_report": STRATEGY_METADATA,
    "gramps_list_exporters": STRATEGY_METADATA,
    "gramps_get_exporter": STRATEGY_METADATA,
    "gramps_export_tree": STRATEGY_SOURCE_ENFORCED,
    "gramps_download_export": STRATEGY_OPAQUE_TASK,
    "gramps_list_importers": STRATEGY_METADATA,
    "gramps_get_importer": STRATEGY_METADATA,
    "gramps_list_backups": STRATEGY_OPAQUE_TASK,
    "gramps_download_backup": STRATEGY_OPAQUE_TASK,
    "gramps_get_media_file": STRATEGY_MEDIA_DNA,
    "gramps_get_media_faces": STRATEGY_MEDIA_DNA,
    "gramps_get_media_thumbnail": STRATEGY_MEDIA_DNA,
    "gramps_get_media_cropped": STRATEGY_MEDIA_DNA,
    "gramps_get_media_tile": STRATEGY_MEDIA_DNA,
    "gramps_download_media_archive": STRATEGY_OPAQUE_TASK,
    "gramps_parse_dna_match": STRATEGY_METADATA,
    "gramps_verify_tree": STRATEGY_OPAQUE_TASK,
    # Quality tools (quality.py).
    "gramps_find_duplicate_people": STRATEGY_PROJECTION,
    "gramps_find_duplicate_candidates": STRATEGY_PROJECTION,
    "gramps_find_uncited_records": STRATEGY_PROJECTION,
    "gramps_find_broken_media": STRATEGY_RECORD_TREE,
    "gramps_wait_for_task": STRATEGY_OPAQUE_TASK,
    "gramps_get_data_quality_report": STRATEGY_OPAQUE_TASK,
    # Merge read tools (merge.py).
    "gramps_preview_merge": STRATEGY_MERGE,
    "gramps_plan_merge": STRATEGY_MERGE,
    "gramps_get_merge_undo_plan": STRATEGY_MERGE,
    # Evidence tools (evidence.py).
    "gramps_get_person_evidence": STRATEGY_EVIDENCE_RESEARCH,
    "gramps_get_fact_evidence": STRATEGY_EVIDENCE_RESEARCH,
    "gramps_find_evidence_conflicts": STRATEGY_EVIDENCE_RESEARCH,
    "gramps_get_research_log": STRATEGY_EVIDENCE_RESEARCH,
    "gramps_list_research_logs": STRATEGY_EVIDENCE_RESEARCH,
    "gramps_get_proof_summary": STRATEGY_EVIDENCE_RESEARCH,
    # Semantic tools (semantic.py).
    "gramps_semantic_index": STRATEGY_SEMANTIC,
    "gramps_semantic_search": STRATEGY_SEMANTIC,
    "gramps_semantic_index_status": STRATEGY_SEMANTIC,
    # Privacy tools (privacy.py): already privacy-aware; clamp their policy.
    "gramps_get_privacy_summary": STRATEGY_PRIVACY_NATIVE,
    "gramps_preview_redaction": STRATEGY_PRIVACY_NATIVE,
    "gramps_export_tree_redacted": STRATEGY_SOURCE_ENFORCED,
    "gramps_generate_report_redacted": STRATEGY_SOURCE_ENFORCED,
    "gramps_get_redacted_records": STRATEGY_PRIVACY_NATIVE,
    # Research-assistant tools (research_assistant.py).
    "gramps_get_person_briefing": STRATEGY_EVIDENCE_RESEARCH,
    "gramps_get_family_group_sheet": STRATEGY_EVIDENCE_RESEARCH,
    "gramps_get_source_backed_biography": STRATEGY_EVIDENCE_RESEARCH,
    "gramps_suggest_research_questions": STRATEGY_EVIDENCE_RESEARCH,
    "gramps_recommend_next_records": STRATEGY_EVIDENCE_RESEARCH,
    "gramps_research_query": STRATEGY_EVIDENCE_RESEARCH,
    "gramps_suggest_matches": STRATEGY_EVIDENCE_RESEARCH,
    "gramps_research_plan": STRATEGY_EVIDENCE_RESEARCH,
    "gramps_suggest_source_quality": STRATEGY_EVIDENCE_RESEARCH,
    "gramps_explain_conflicts": STRATEGY_EVIDENCE_RESEARCH,
    "gramps_record_match_feedback": STRATEGY_PRIVACY_NATIVE,
    # Diff read tools and record-bearing local diff tools (diff_tools.py).
    "gramps_list_diff_sessions": STRATEGY_DIFF,
    "gramps_get_diff_session": STRATEGY_DIFF,
    "gramps_get_diff_change": STRATEGY_DIFF,
    "gramps_compare_gedcom": STRATEGY_DIFF,
    "gramps_compare_csv": STRATEGY_DIFF,
    "gramps_export_csv": STRATEGY_SOURCE_ENFORCED,
    "gramps_compare_trees": STRATEGY_DIFF,
    "gramps_resolve_diff": STRATEGY_DIFF,
    "gramps_select_diff_changes": STRATEGY_DIFF,
    "gramps_discard_diff_session": STRATEGY_DIFF,
    "gramps_diff_to_proposals": STRATEGY_DIFF,
    # Monitoring read tools and event-producing local tools (monitoring.py).
    "gramps_poll_changes": STRATEGY_MONITORING,
    "gramps_list_change_subscriptions": STRATEGY_MONITORING,
    "gramps_get_change_subscription": STRATEGY_MONITORING,
    "gramps_read_change_events": STRATEGY_MONITORING,
    "gramps_list_change_deliveries": STRATEGY_MONITORING,
    "gramps_create_change_subscription": STRATEGY_MONITORING,
    "gramps_update_change_subscription": STRATEGY_MONITORING,
    "gramps_delete_change_subscription": STRATEGY_MONITORING,
    "gramps_poll_change_subscription": STRATEGY_MONITORING,
    "gramps_ack_change_events": STRATEGY_MONITORING,
    "gramps_retry_change_delivery": STRATEGY_MONITORING,
    # Review read tools (review.py).
    "gramps_list_proposals": STRATEGY_REVIEW,
    "gramps_get_proposal": STRATEGY_REVIEW,
    "gramps_get_change_feed": STRATEGY_REVIEW,
    "gramps_propose_create": STRATEGY_REVIEW,
    "gramps_propose_update": STRATEGY_REVIEW,
    "gramps_propose_merge": STRATEGY_REVIEW,
    "gramps_comment_proposal": STRATEGY_REVIEW,
    "gramps_approve_proposal": STRATEGY_REVIEW,
    "gramps_reject_proposal": STRATEGY_REVIEW,
    # Shared collaboration tools (collaboration.py).  Proposal,
    # assignment, mention, notification, and audit payloads are user-authored
    # review content; workspace/member/role metadata is not record content.
    "gramps_collaboration_status": STRATEGY_METADATA,
    "gramps_list_collaboration_members": STRATEGY_METADATA,
    "gramps_grant_collaboration_role": STRATEGY_METADATA,
    "gramps_revoke_collaboration_role": STRATEGY_METADATA,
    "gramps_list_assignments": STRATEGY_REVIEW,
    "gramps_assign_proposal": STRATEGY_REVIEW,
    "gramps_update_assignment": STRATEGY_REVIEW,
    "gramps_list_mentions": STRATEGY_REVIEW,
    "gramps_ack_mentions": STRATEGY_REVIEW,
    "gramps_list_notifications": STRATEGY_REVIEW,
    "gramps_ack_notifications": STRATEGY_REVIEW,
    "gramps_collaboration_audit": STRATEGY_REVIEW,
    # Local write-batch read tools (write_safety.py).
    "gramps_list_write_batches": STRATEGY_REVIEW,
    "gramps_get_write_batch": STRATEGY_REVIEW,
    "gramps_check_write_batch": STRATEGY_REVIEW,
}

STRATEGY_TOOLS: dict[str, frozenset[str]] = {}
for _tool_name, _strategy_name in TOOL_STRATEGIES.items():
    STRATEGY_TOOLS.setdefault(_strategy_name, frozenset())
    STRATEGY_TOOLS[_strategy_name] = STRATEGY_TOOLS[_strategy_name] | {_tool_name}


def _build_write_admin_tool_names() -> frozenset[str]:
    names = {
        f"gramps_{action}_{object_type}"
        for object_type in CLASS_NAMES
        for action in ("create", "update")
    }
    names.update(
        {
            "gramps_delete_object",
            "gramps_upload_media",
            "gramps_merge_objects",
            "gramps_set_bookmark",
            "gramps_set_name_group",
            "gramps_save_custom_filter",
            "gramps_delete_custom_filter",
            "gramps_update_researcher",
            "gramps_reindex_search",
            "gramps_upload_media_file",
            "gramps_ocr_media",
            "gramps_create_media_archive",
            "gramps_upload_media_archive_zip",
            "gramps_import_file",
            "gramps_restore_file",
            "gramps_create_backup",
            "gramps_delete_backup",
            "gramps_restore_backup",
            "gramps_restore_uploaded_backup",
            "gramps_create_objects",
            "gramps_delete_objects_by_handle",
            "gramps_edit_objects_by_handle",
            "gramps_create_tree",
            "gramps_update_tree",
            "gramps_set_tree_enabled",
            "gramps_repair_tree",
            "gramps_migrate_tree",
            "gramps_set_tree_config",
            "gramps_audit_search",
            "gramps_audit_export",
            "gramps_create_person_with_birth_death",
            "gramps_add_event_to_person",
            "gramps_link_family",
            "gramps_create_source_and_citation",
            "gramps_attach_note",
            "gramps_attach_media",
            "gramps_add_research_log_entry",
            "gramps_merge_records",
            "gramps_apply_proposal",
            "gramps_apply_diff",
            "gramps_undo_diff",
            "gramps_undo_transaction",
            "gramps_discard_write_batch",
            "gramps_recover_write_batch",
            "gramps_undo_write_batch",
        }
    )
    return frozenset(names)


WRITE_ADMIN_TOOL_NAMES = _build_write_admin_tool_names()

# Tools whose output is record-bearing and must never be wrapped as a write.
GUARDED_TOOL_NAMES = frozenset(TOOL_STRATEGIES)

_RESEARCH_POLICY_TOOLS = frozenset(
    {
        "gramps_get_person_briefing",
        "gramps_get_family_group_sheet",
        "gramps_get_source_backed_biography",
        "gramps_suggest_research_questions",
        "gramps_recommend_next_records",
        "gramps_research_query",
    }
)
_MONITORING_POLICY_TOOLS = frozenset(
    {
        # Stateless polls clamp the caller's policy for this response.
        # Subscription policies are stored unchanged and clamped at use time
        # by monitoring.py, so create/update must not be rewritten here.
        "gramps_poll_changes",
    }
)
_PRIVACY_NATIVE_POLICY_TOOLS = frozenset(
    {
        "gramps_get_privacy_summary",
        "gramps_preview_redaction",
        "gramps_get_redacted_records",
    }
)
_DIFF_COMPARE_TOOLS = frozenset(
    {"gramps_compare_gedcom", "gramps_compare_csv", "gramps_compare_trees"}
)
_DIFF_SESSION_TOOLS = frozenset(
    {"gramps_get_diff_session", "gramps_get_diff_change"}
)


def strategy_for(tool_name: str) -> str | None:
    """Return the privacy strategy for a tool, if it is guardable."""

    return TOOL_STRATEGIES.get(tool_name)


def is_write_or_admin_tool(tool_name: str) -> bool:
    return tool_name in WRITE_ADMIN_TOOL_NAMES


def is_fully_permissive(policy: PrivacyPolicy) -> bool:
    """Opaque outputs may pass only for a fully permissive policy."""

    return policy.include_private and policy.living == "include_all"


def _coerce_mode(value: Any, *, name: str = "privacy mode") -> PrivacyMode:
    mode = str(value or "").strip().lower()
    if mode not in PRIVACY_MODES:
        raise ValueError(
            f"Invalid {name} {value!r}; expected one of {', '.join(PRIVACY_MODES)}"
        )
    return mode  # type: ignore[return-value]


def _env_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _env_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    if value is None or str(value).strip() == "":
        return default
    try:
        parsed = int(str(value).strip())
    except ValueError as exc:
        raise ValueError(f"Expected an integer, got {value!r}") from exc
    return max(minimum, min(parsed, maximum))


def _env_float(value: Any, default: float, minimum: float, maximum: float) -> float:
    if value is None or str(value).strip() == "":
        return default
    try:
        parsed = float(str(value).strip())
    except ValueError as exc:
        raise ValueError(f"Expected a number, got {value!r}") from exc
    return max(minimum, min(parsed, maximum))


def parse_tool_modes(
    raw: str | None,
    *,
    registry: Mapping[str, str] | None = None,
) -> dict[str, PrivacyMode]:
    """Parse ``tool=mode`` pairs and reject unknown or write/admin tools."""

    known = registry if registry is not None else TOOL_STRATEGIES
    result: dict[str, PrivacyMode] = {}
    for item in (raw or "").split(","):
        entry = item.strip()
        if not entry:
            continue
        if "=" not in entry:
            raise ValueError(
                f"Invalid GRAMPS_MCP_PRIVACY_TOOL_MODES entry {entry!r}; "
                "expected tool=mode"
            )
        tool_name, mode_value = entry.split("=", 1)
        tool_name = tool_name.strip()
        mode = _coerce_mode(mode_value, name=f"mode for {tool_name}")
        if tool_name in WRITE_ADMIN_TOOL_NAMES:
            raise ValueError(
                f"Privacy tool override cannot target write/admin tool "
                f"{tool_name!r}"
            )
        if tool_name not in known:
            raise ValueError(
                f"Privacy tool override names unknown or non-read tool "
                f"{tool_name!r}"
            )
        result[tool_name] = mode
    return result


def clamp_policy(
    server_policy: PrivacyPolicy,
    requested_policy: PrivacyPolicy | dict[str, Any] | None,
) -> tuple[PrivacyPolicy, list[str]]:
    """Return the more restrictive combination of two policies.

    ``include_private`` is a logical AND, ``living`` uses the most
    restrictive mode, and ``years_after_death`` uses the maximum.
    """

    server = _coerce_policy(server_policy)
    requested = (
        server if requested_policy is None else _coerce_policy(requested_policy)
    )
    living = (
        server.living
        if LIVING_RESTRICTIVENESS[server.living]
        >= LIVING_RESTRICTIVENESS[requested.living]
        else requested.living
    )
    clamped = PrivacyPolicy(
        include_private=server.include_private and requested.include_private,
        living=living,
        years_after_death=max(
            server.years_after_death, requested.years_after_death
        ),
    )
    warnings: list[str] = []
    if clamped != requested:
        warnings.append(
            "The per-call privacy policy was clamped to the server privacy "
            "floor."
        )
    return clamped, warnings


@dataclass(frozen=True, slots=True)
class ServerPrivacy:
    """Immutable server-wide privacy configuration."""

    mode: PrivacyMode = "off"
    policy: PrivacyPolicy = field(default_factory=PrivacyPolicy)
    tool_modes: Mapping[str, PrivacyMode] = field(default_factory=dict)
    max_lookups: int = 100
    timeout: float = 10.0
    max_concurrency: int = 4
    audit_log: Path | None = None

    def __post_init__(self) -> None:
        if self.mode not in PRIVACY_MODES:
            raise ValueError(f"Invalid privacy mode: {self.mode!r}")
        object.__setattr__(self, "policy", _coerce_policy(self.policy))
        if self.max_lookups < 0:
            raise ValueError("max_lookups must be >= 0")
        if self.timeout < 0:
            raise ValueError("timeout must be >= 0")
        if self.max_concurrency < 1:
            raise ValueError("max_concurrency must be >= 1")
        checked: dict[str, PrivacyMode] = {}
        for tool_name, mode in dict(self.tool_modes).items():
            if tool_name in WRITE_ADMIN_TOOL_NAMES:
                raise ValueError(
                    f"Privacy tool override cannot target write/admin tool "
                    f"{tool_name!r}"
                )
            if tool_name not in TOOL_STRATEGIES:
                raise ValueError(
                    f"Privacy tool override names unknown or non-read tool "
                    f"{tool_name!r}"
                )
            checked[tool_name] = _coerce_mode(
                mode, name=f"mode for {tool_name}"
            )
        object.__setattr__(self, "tool_modes", checked)
        if self.audit_log is not None:
            object.__setattr__(
                self, "audit_log", Path(self.audit_log).expanduser()
            )

    @classmethod
    def from_env(
        cls, env: Mapping[str, str] | None = None
    ) -> ServerPrivacy:
        """Build configuration from ``GRAMPS_MCP_PRIVACY_*`` variables."""

        source: Mapping[str, str] = os.environ if env is None else env
        raw_mode = str(source.get("GRAMPS_MCP_PRIVACY_MODE", "off")).strip()
        mode = _coerce_mode(
            raw_mode or "off",
            name="GRAMPS_MCP_PRIVACY_MODE",
        )
        living_raw = (
            str(source.get("GRAMPS_MCP_PRIVACY_LIVING", "exclude_all"))
            .strip()
            .lower()
            or "exclude_all"
        )
        if living_raw not in LIVING_RESTRICTIVENESS:
            raise ValueError(
                f"Invalid GRAMPS_MCP_PRIVACY_LIVING {living_raw!r}; expected "
                f"one of {', '.join(LIVING_RESTRICTIVENESS)}"
            )
        policy = PrivacyPolicy(
            include_private=_env_bool(
                source.get("GRAMPS_MCP_PRIVACY_INCLUDE_PRIVATE"), False
            ),
            living=living_raw,  # type: ignore[arg-type]
            years_after_death=_env_int(
                source.get("GRAMPS_MCP_PRIVACY_YEARS_AFTER_DEATH"),
                0,
                0,
                100,
            ),
        )
        audit_raw = source.get("GRAMPS_MCP_PRIVACY_AUDIT_LOG")
        audit_log = (
            Path(audit_raw).expanduser()
            if audit_raw is not None and audit_raw.strip()
            else None
        )
        return cls(
            mode=mode,
            policy=policy,
            tool_modes=parse_tool_modes(
                source.get("GRAMPS_MCP_PRIVACY_TOOL_MODES")
            ),
            max_lookups=_env_int(
                source.get("GRAMPS_MCP_PRIVACY_MAX_LOOKUPS"), 100, 0, 100_000
            ),
            timeout=_env_float(
                source.get("GRAMPS_MCP_PRIVACY_TIMEOUT"), 10.0, 0.0, 600.0
            ),
            max_concurrency=_env_int(
                source.get("GRAMPS_MCP_MAX_CONCURRENCY"), 4, 1, 32
            ),
            audit_log=audit_log,
        )

    @classmethod
    def from_settings(cls, settings: Any) -> ServerPrivacy:
        """Build from a settings object when it exposes privacy fields.

        The phase-1 ``Settings`` class does not yet have these fields, so the
        fallback is environment parsing.  This keeps the guard usable before
        the config integration phase lands.
        """

        if not hasattr(settings, "privacy_mode"):
            return cls.from_env()
        policy = PrivacyPolicy(
            include_private=bool(
                getattr(settings, "privacy_include_private", False)
            ),
            living=getattr(settings, "privacy_living", "exclude_all"),
            years_after_death=int(
                getattr(settings, "privacy_years_after_death", 0)
            ),
        )
        raw_tool_modes = getattr(settings, "privacy_tool_modes", {}) or {}
        tool_modes = (
            parse_tool_modes(raw_tool_modes)
            if isinstance(raw_tool_modes, str)
            else dict(raw_tool_modes)
        )
        return cls(
            mode=getattr(settings, "privacy_mode", "off"),
            policy=policy,
            tool_modes=tool_modes,
            max_lookups=int(getattr(settings, "privacy_max_lookups", 100)),
            timeout=float(getattr(settings, "privacy_timeout", 10.0)),
            max_concurrency=int(getattr(settings, "max_concurrency", 4)),
            audit_log=getattr(settings, "privacy_audit_log", None),
        )

    def mode_for(self, tool_name: str) -> PrivacyMode:
        return self.tool_modes.get(tool_name, self.mode)

    def policy_for(
        self,
        tool_name: str,
        requested_policy: PrivacyPolicy | dict[str, Any] | None = None,
    ) -> tuple[PrivacyPolicy, list[str]]:
        requested = _coerce_policy(requested_policy)
        if self.mode_for(tool_name) in ENFORCED_MODES:
            if requested_policy is None:
                return self.policy, []
            return clamp_policy(self.policy, requested)
        return requested, []

    @property
    def audit_enabled(self) -> bool:
        return self.audit_log is not None

    def describe(self) -> dict[str, Any]:
        """Return the capabilities-facing privacy configuration."""

        return {
            "mode": self.mode,
            "policy": self.policy.model_dump(),
            "tool_modes": dict(self.tool_modes),
            "max_lookups": self.max_lookups,
            "timeout": self.timeout,
            "max_concurrency": self.max_concurrency,
            "audit_enabled": self.audit_enabled,
            "enforced_modes": sorted(ENFORCED_MODES),
        }


@dataclass(slots=True)
class PrivacyRuntime:
    """Mutable per-server state that must not live in ``ServerPrivacy``."""

    server: ServerPrivacy
    safe_artifacts: set[str] = field(default_factory=set)

    def mark_safe(self, kind: str, value: Any) -> None:
        if isinstance(value, str) and value:
            self.safe_artifacts.add(f"{kind}:{value}")

    def is_safe(self, kind: str, value: Any) -> bool:
        return isinstance(value, str) and f"{kind}:{value}" in self.safe_artifacts


@dataclass(slots=True)
class LookupBudget:
    """Per-call privacy lookup budget and wall-clock deadline."""

    limit: int = 100
    timeout: float = 10.0
    max_concurrency: int = 4
    used: int = 0
    exhausted: bool = False
    timed_out: bool = False
    started: float = field(default_factory=time.monotonic)
    living_cache: dict[str, bool | None] = field(default_factory=dict)
    private_cache: dict[str, bool] = field(default_factory=dict)
    record_cache: dict[str, Any] = field(default_factory=dict)

    def remaining(self) -> int:
        return max(self.limit - self.used, 0)

    def expired(self) -> bool:
        if self.timed_out:
            return True
        if self.timeout <= 0:
            self.timed_out = True
            self.exhausted = True
            return True
        if time.monotonic() - self.started >= self.timeout:
            self.timed_out = True
            self.exhausted = True
            return True
        return False

    def spend(self, amount: int = 1) -> bool:
        if self.exhausted or self.expired():
            self.exhausted = True
            return False
        if self.used + amount > self.limit:
            self.exhausted = True
            return False
        self.used += amount
        return True

    def remaining_seconds(self) -> float:
        if self.timeout <= 0:
            return 0.0
        return max(self.timeout - (time.monotonic() - self.started), 0.0)

    def snapshot(self) -> dict[str, Any]:
        return {
            "used": self.used,
            "budget": self.limit,
            "exhausted": bool(self.exhausted or self.timed_out),
        }


class PrivacyAuditWriter:
    """Append-only, mode-0600 JSONL audit log.

    Only low-cardinality metadata is written.  Handles, names, record
    contents, and query text are never included.
    """

    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser()

    def write(
        self,
        *,
        tool: str,
        mode: str,
        outcome: str,
        reason_codes: Iterable[str] = (),
        counts: Mapping[str, Any] | None = None,
        lookups: Mapping[str, Any] | None = None,
        duration_ms: float = 0.0,
        tenant: str | None = None,
        authenticated_actor: str | None = None,
    ) -> None:
        safe_counts = {
            str(key): value
            for key, value in dict(counts or {}).items()
            if isinstance(value, (int, float, bool)) and not isinstance(value, str)
        }
        safe_lookups = {
            str(key): value
            for key, value in dict(lookups or {}).items()
            if isinstance(value, (int, float, bool))
        }
        record = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "tool": str(tool),
            "mode": str(mode),
            "outcome": str(outcome),
            "reason_codes": sorted({str(code) for code in reason_codes}),
            "counts": safe_counts,
            "lookups": safe_lookups,
            "duration_ms": round(float(duration_ms), 3),
        }
        if tenant is not None:
            record["tenant"] = str(tenant)
        if authenticated_actor is not None:
            record["authenticated_actor"] = str(authenticated_actor)
        line = json.dumps(record, sort_keys=True, separators=(",", ":"))
        from .identity import confine_tenant_path

        path = confine_tenant_path(self.path)
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(
            path,
            os.O_WRONLY | os.O_CREAT | os.O_APPEND,
            0o600,
        )
        try:
            os.write(descriptor, (line + "\n").encode("utf-8"))
        finally:
            os.close(descriptor)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


def new_privacy_envelope(
    mode: PrivacyMode,
    policy: PrivacyPolicy,
    *,
    enforced: bool,
) -> dict[str, Any]:
    return {
        "mode": mode,
        "policy": policy.model_dump(),
        "enforced": enforced,
        "complete": True,
        "records_seen": 0,
        "records_omitted": 0,
        "records_redacted": 0,
        "private_entries_removed": 0,
        "private_references_removed": 0,
        "living_restricted": 0,
        "unknown_living": 0,
        "would_redact": 0,
        "would_omit": 0,
        "lookups": {"used": 0, "budget": 0, "exhausted": False},
        "warnings": [],
    }


class _Omit:
    __slots__ = ("reason",)

    def __init__(self, reason: str):
        self.reason = reason


@dataclass(slots=True)
class RecordSlot:
    container: Any
    key: Any
    record: dict[str, Any]
    object_type: str
    is_root: bool = False


@dataclass(slots=True)
class RedactionResult:
    value: Any
    envelope: dict[str, Any]
    root_omitted: bool = False
    root_omit_reason: str | None = None
    omitted_records: list[dict[str, Any]] = field(default_factory=list)


_CLASS_TO_TYPE = {class_name: name for name, class_name in CLASS_NAMES.items()}

# Keys whose values are records or record containers when a tool supplies an
# explicit object-type context.
_PAYLOAD_KEYS = frozenset(
    {
        "old",
        "new",
        "old_data",
        "new_data",
        "data",
        "preview",
        "result_preview",
        "plan",
        "base",
        "merge",
        "phoenix",
        "titanic",
        "left",
        "right",
    }
)
_LIST_KEYS = frozenset(
    {
        "items",
        "results",
        "rows",
        "records",
        "changes",
        "sessions",
        "proposals",
        "events",
        "matches",
        "deliveries",
        "entries",
        "candidates",
        "places",
        "bookmarks",
        "objects",
    }
)


def _record_type(
    value: dict[str, Any],
    hint: str | None,
    *,
    is_root: bool,
    allow_hint_without_handle: bool = False,
    root_is_record: bool = False,
) -> str | None:
    class_name = value.get("_class")
    if isinstance(class_name, str):
        return _CLASS_TO_TYPE.get(class_name)
    if isinstance(value.get("primary_name"), dict) and isinstance(
        value.get("handle"), str
    ):
        return "person"
    # Search-hit and batch wrappers contain the actual record under
    # ``object``; the wrapper itself is not a record.
    if isinstance(value.get("object"), dict) and (
        "ok" in value or "score" in value or "object_type" in value
    ):
        return None
    self_type = value.get("object_type")
    if (
        self_type in OBJECT_PATHS
        and isinstance(value.get("handle"), str)
        and ("private" in value or "name" in value)
        and "private_record" not in value
        and "policy" not in value
        and "action" not in value
    ):
        return self_type
    if is_root and root_is_record and hint in OBJECT_PATHS:
        return hint
    if is_root:
        return None
    if hint in OBJECT_PATHS and (
        isinstance(value.get("handle"), str) or allow_hint_without_handle
    ):
        return hint
    return None


def collect_record_slots(
    payload: Any,
    *,
    object_type: str | None = None,
    list_hints: Mapping[str, str] | None = None,
    record_payload_keys: frozenset[str] = frozenset(),
    root_is_record: bool = False,
    depth_cap: int = 12,
) -> list[RecordSlot]:
    """Collect record-shaped dictionaries without modifying ``payload``.

    The walk is iterative and depth-capped.  It understands ``_class``
    records, explicit tool object-type context, search-hit ``object``
    wrappers, ``old``/``new`` style containers, and strong person markers.
    A bare ``{"private": true}`` metadata dictionary is never a record.
    """

    hints = dict(list_hints or {})
    slots: list[RecordSlot] = []
    seen: set[int] = set()
    # (value, container, key, hint, allow_hint_without_handle, depth, is_root)
    stack: list[tuple[Any, Any, Any, str | None, bool, int, bool]] = [
        (payload, None, None, object_type, False, 0, True)
    ]
    while stack:
        (
            value,
            container,
            key,
            hint,
            allow_hint_without_handle,
            depth,
            is_root,
        ) = stack.pop()
        if depth > depth_cap:
            continue
        if isinstance(value, dict):
            if id(value) in seen:
                continue
            record_type = _record_type(
                value,
                hint,
                is_root=is_root,
                allow_hint_without_handle=allow_hint_without_handle,
                root_is_record=root_is_record,
            )
            if record_type is not None:
                seen.add(id(value))
                slots.append(
                    RecordSlot(
                        container=container,
                        key=key,
                        record=value,
                        object_type=record_type,
                        is_root=is_root,
                    )
                )
                for child_key, child in value.items():
                    if child_key == "profile":
                        continue
                    child_hint: str | None = None
                    child_allow_empty = False
                    if child_key in _PAYLOAD_KEYS:
                        child_hint = record_type
                        child_allow_empty = child_key in record_payload_keys
                    elif child_key == "object":
                        nested_type = value.get("object_type")
                        child_hint = (
                            nested_type
                            if nested_type in OBJECT_PATHS
                            else record_type
                        )
                    stack.append(
                        (
                            child,
                            value,
                            child_key,
                            child_hint,
                            child_allow_empty,
                            depth + 1,
                            False,
                        )
                    )
                continue
            for child_key, child in value.items():
                child_hint = None
                child_allow_empty = False
                if child_key in hints:
                    child_hint = hints[child_key]
                elif child_key in _LIST_KEYS or child_key in _PAYLOAD_KEYS:
                    child_hint = hint
                    child_allow_empty = child_key in record_payload_keys
                elif child_key == "object":
                    nested_type = value.get("object_type")
                    child_hint = (
                        nested_type
                        if nested_type in OBJECT_PATHS
                        else hint
                    )
                stack.append(
                    (
                        child,
                        value,
                        child_key,
                        child_hint,
                        child_allow_empty,
                        depth + 1,
                        False,
                    )
                )
        elif isinstance(value, list):
            for index in range(len(value) - 1, -1, -1):
                stack.append(
                    (
                        value[index],
                        value,
                        index,
                        hint,
                        allow_hint_without_handle,
                        depth + 1,
                        False,
                    )
                )
    return slots


def _chunks(values: Sequence[str], size: int) -> list[list[str]]:
    return [list(values[index : index + size]) for index in range(0, len(values), size)]


async def _await_with_budget(budget: LookupBudget, awaitable: Any) -> Any:
    """Await one API call within the remaining privacy deadline."""

    remaining = budget.remaining_seconds()
    if remaining <= 0:
        close = getattr(awaitable, "close", None)
        if callable(close):
            close()
        raise TimeoutError("privacy lookup deadline expired")
    return await asyncio.wait_for(awaitable, timeout=remaining)


async def fetch_record_budgeted(
    ctx: Context,
    object_type: str,
    handle: str,
    budget: LookupBudget,
    *,
    params: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Fetch one record with per-call caching and budget enforcement."""

    path = OBJECT_PATHS.get(object_type)
    if not path or not handle:
        return None
    cache_key = f"record:{object_type}:{handle}"
    if cache_key in budget.record_cache:
        cached = budget.record_cache[cache_key]
        return cached if isinstance(cached, dict) else None
    if not budget.spend():
        budget.record_cache[cache_key] = None
        return None
    try:
        payload = await _await_with_budget(
            budget,
            client(ctx).get_json(
                f"/api/{path}/{quote(handle, safe='')}",
                params=params or {"strip": "true"},
            ),
        )
    except Exception:
        budget.record_cache[cache_key] = None
        return None
    record = payload if isinstance(payload, dict) else None
    budget.record_cache[cache_key] = record
    return record


async def resolve_handles_private(
    ctx: Context,
    object_type: str,
    handles: Iterable[str],
    budget: LookupBudget,
) -> tuple[set[str], bool]:
    """Resolve private/unresolvable handles of one object type."""

    path = OBJECT_PATHS.get(object_type)
    if not path:
        return set(), True
    unique = [handle for handle in dict.fromkeys(handles) if handle]
    private_handles: set[str] = set()
    pending: list[str] = []
    for handle in unique:
        if handle in budget.private_cache:
            if budget.private_cache[handle]:
                private_handles.add(handle)
        else:
            pending.append(handle)
    complete = True
    for chunk in _chunks(pending, 100):
        found: set[str] = set()
        if not budget.spend():
            private_handles.update(chunk)
            complete = False
            for handle in chunk:
                budget.private_cache[handle] = True
            continue
        try:
            payload = await _await_with_budget(
                budget,
                client(ctx).get_list(
                    f"/api/{path}/",
                    params={
                        "handles": ",".join(chunk),
                        "keys": "handle,private",
                        "page": 1,
                        "pagesize": len(chunk),
                        "strip": "true",
                    },
                ),
            )
        except Exception:
            payload = None
        for item in (payload or {}).get("items") or []:
            if not isinstance(item, dict):
                continue
            item_handle = item.get("handle")
            if isinstance(item_handle, str) and item_handle:
                found.add(item_handle)
                if item.get("private") is True:
                    private_handles.add(item_handle)
        for handle in chunk:
            if handle in found:
                budget.private_cache[handle] = handle in private_handles
                continue
            if not budget.spend():
                private_handles.add(handle)
                budget.private_cache[handle] = True
                complete = False
                continue
            try:
                item = await _await_with_budget(
                    budget,
                    client(ctx).get_json(
                        f"/api/{path}/{quote(handle, safe='')}",
                        params={"keys": "handle,private", "strip": "true"},
                    ),
                )
            except Exception:
                private_handles.add(handle)
                budget.private_cache[handle] = True
                complete = False
                continue
            if not isinstance(item, dict):
                private_handles.add(handle)
                budget.private_cache[handle] = True
                complete = False
            elif item.get("private") is True:
                private_handles.add(handle)
                budget.private_cache[handle] = True
            else:
                budget.private_cache[handle] = False
    return private_handles, complete


async def resolve_private_references_budgeted(
    ctx: Context,
    records: Sequence[dict[str, Any]],
    policy: PrivacyPolicy,
    budget: LookupBudget,
) -> tuple[set[str], bool]:
    """Resolve references to private or unresolvable targets.

    Returns ``(private_handles, complete)``.  ``complete`` is false when a
    lookup was skipped or failed, so callers can mark safe partial output.
    """

    if policy.include_private:
        return set(), True
    refs: dict[str, set[str]] = {}
    for record in records:
        _collect_references(record, refs)
    private_handles: set[str] = set()
    complete = True
    for object_type, handles in refs.items():
        resolved, part_complete = await resolve_handles_private(
            ctx, object_type, handles, budget
        )
        private_handles.update(resolved)
        complete = complete and part_complete
    return private_handles, complete


async def resolve_living_status_budgeted(
    ctx: Context,
    handle: str,
    policy: PrivacyPolicy,
    budget: LookupBudget,
) -> tuple[bool | None, dict[str, Any], bool]:
    """Resolve one person's living status within the privacy budget."""

    if handle in budget.living_cache:
        living = budget.living_cache[handle]
        return (
            living,
            {
                "living": living,
                "known": living is not None,
                "death_year": None,
            },
            True,
        )
    if not budget.spend():
        return None, {"living": None, "known": False, "death_year": None}, False
    try:
        living, info = await _await_with_budget(
            budget, resolve_living_status(ctx, handle, policy)
        )
    except Exception:
        return None, {"living": None, "known": False, "death_year": None}, False
    budget.living_cache[handle] = living
    return living, info, True


async def resolve_living_budgeted(
    ctx: Context,
    handles: Iterable[str],
    policy: PrivacyPolicy,
    budget: LookupBudget,
) -> tuple[dict[str, bool | None], bool]:
    """Resolve living status once per unique person, within the budget."""

    unique = [handle for handle in dict.fromkeys(handles) if handle]
    if policy.living == "include_all" or not unique:
        return {}, True
    results: dict[str, bool | None] = {
        handle: budget.living_cache[handle]
        for handle in unique
        if handle in budget.living_cache
    }
    pending = [handle for handle in unique if handle not in results]
    if not pending:
        return results, True
    semaphore = asyncio.Semaphore(max(1, budget.max_concurrency))
    complete = True

    async def resolve(handle: str) -> tuple[str, bool | None, bool]:
        if not budget.spend():
            return handle, None, False
        try:
            async with semaphore:
                if budget.expired():
                    return handle, None, False
                remaining = budget.remaining_seconds()
                if remaining <= 0:
                    return handle, None, False
                living, _info = await asyncio.wait_for(
                    resolve_living_status(ctx, handle, policy),
                    timeout=remaining,
                )
                return handle, living, True
        except Exception:
            return handle, None, False

    resolved = await asyncio.gather(*(resolve(handle) for handle in pending))
    for handle, living, ok in resolved:
        results[handle] = living
        budget.living_cache[handle] = living
        if not ok:
            complete = False
    return results, complete


def _prune(value: Any) -> Any:
    if isinstance(value, dict):
        for key in list(value):
            item = value[key]
            if isinstance(item, _Omit):
                del value[key]
            else:
                _prune(item)
        return value
    if isinstance(value, list):
        kept = []
        for item in value:
            if isinstance(item, _Omit):
                continue
            kept.append(_prune(item))
        value[:] = kept
        return value
    return value


def _replace_slot(slot: RecordSlot, value: Any) -> None:
    if slot.is_root:
        return
    if isinstance(slot.container, dict):
        slot.container[slot.key] = value
    elif isinstance(slot.container, list) and isinstance(slot.key, int):
        slot.container[slot.key] = value


def _record_handle(record: Mapping[str, Any]) -> str | None:
    handle = record.get("handle")
    return handle if isinstance(handle, str) and handle else None


async def redact_payload(
    ctx: Context,
    payload: Any,
    *,
    mode: PrivacyMode,
    policy: PrivacyPolicy,
    budget: LookupBudget,
    object_type: str | None = None,
    list_hints: Mapping[str, str] | None = None,
    record_payload_keys: frozenset[str] = frozenset(),
    root_is_record: bool = False,
    depth_cap: int = 12,
    envelope: dict[str, Any] | None = None,
) -> RedactionResult:
    """Two-phase collect/resolve/transform redaction over a tool payload."""

    envelope = envelope if envelope is not None else new_privacy_envelope(
        mode, policy, enforced=mode in ENFORCED_MODES
    )
    if mode == "off":
        return RedactionResult(payload, envelope)

    slots = collect_record_slots(
        payload,
        object_type=object_type,
        list_hints=list_hints,
        record_payload_keys=record_payload_keys,
        root_is_record=root_is_record,
        depth_cap=depth_cap,
    )
    envelope["records_seen"] = len(slots)
    records = [slot.record for slot in slots]

    private_handles: set[str] = set()
    references_complete = True
    if not policy.include_private:
        for record in records:
            if record.get("private") is True:
                handle = _record_handle(record)
                if handle:
                    private_handles.add(handle)
        resolved, references_complete = await resolve_private_references_budgeted(
            ctx, records, policy, budget
        )
        private_handles.update(resolved)

    living_by_handle: dict[str, bool | None] = {}
    living_complete = True
    if policy.living != "include_all":
        person_handles = [
            handle
            for slot in slots
            if slot.object_type == "person"
            for handle in [_record_handle(slot.record)]
            if handle and handle not in private_handles
        ]
        living_by_handle, living_complete = await resolve_living_budgeted(
            ctx, person_handles, policy, budget
        )

    if not references_complete or not living_complete:
        envelope["complete"] = False
        envelope["warnings"].append(
            "Privacy analysis was incomplete; unresolved records were "
            "handled conservatively."
        )
    if budget.exhausted or budget.timed_out:
        envelope["complete"] = False
        envelope["warnings"].append(
            "Privacy lookup budget or deadline was exhausted; results may "
            "be incomplete."
        )

    unknown_living = sum(
        1 for value in living_by_handle.values() if value is None
    )
    envelope["unknown_living"] = unknown_living
    if unknown_living:
        envelope["complete"] = False

    if mode == "warn":
        for slot in slots:
            record = slot.record
            handle = _record_handle(record)
            private_record = (
                not policy.include_private and record.get("private") is True
            )
            if private_record:
                envelope["would_omit"] += 1
                continue
            if slot.object_type == "person" and policy.living != "include_all":
                living = living_by_handle.get(handle or "")
                if living is None:
                    if policy.living == "exclude_all":
                        envelope["would_omit"] += 1
                    else:
                        envelope["would_redact"] += 1
                    continue
                if living:
                    if policy.living == "exclude_all":
                        envelope["would_omit"] += 1
                    else:
                        envelope["would_redact"] += 1
                    continue
            private_entries = (
                0
                if policy.include_private
                else _count_private_entries(record)
            )
            private_refs = (
                0
                if policy.include_private
                else _count_private_references(record, private_handles)
            )
            if private_entries or private_refs:
                envelope["would_redact"] += 1
        envelope["lookups"] = budget.snapshot()
        return RedactionResult(payload, envelope)

    # Enforced modes: work on a copy so stored/raw structures are untouched.
    working = deepcopy(payload)
    working_slots = collect_record_slots(
        working,
        object_type=object_type,
        list_hints=list_hints,
        record_payload_keys=record_payload_keys,
        root_is_record=root_is_record,
        depth_cap=depth_cap,
    )
    omitted_records: list[dict[str, Any]] = []
    omitted_handles: set[str] = set()
    root_omitted = False
    root_omit_reason: str | None = None
    root_value: Any = None

    for slot in working_slots:
        record = slot.record
        handle = _record_handle(record)
        private_record = (
            not policy.include_private and record.get("private") is True
        )
        omit_reason: str | None = None
        redacted: dict[str, Any] | None = record

        if private_record:
            omit_reason = "private"
        elif slot.object_type == "person" and policy.living != "include_all":
            living = living_by_handle.get(handle or "")
            if mode == "strict" and living is None:
                omit_reason = "unverified_living"
            else:
                preserve_family = living is not False
                redacted = redact_record(
                    record,
                    "person",
                    policy,
                    living=living,
                    private_handles=private_handles,
                    preserve_family_refs=preserve_family,
                )
                if redacted is None:
                    omit_reason = (
                        "living" if living is not False else "living_unknown"
                    )
                elif living is not False:
                    envelope["living_restricted"] += 1
        else:
            redacted = redact_record(
                record,
                slot.object_type,
                policy,
                private_handles=private_handles,
            )
            if redacted is None:
                omit_reason = "private"

        if omit_reason is not None:
            if slot.is_root:
                root_omitted = True
                root_omit_reason = omit_reason
            else:
                _replace_slot(slot, _Omit(omit_reason))
            envelope["records_omitted"] += 1
            omitted_records.append(
                {
                    "object_type": slot.object_type,
                    "handle": handle,
                    "reason": omit_reason,
                }
            )
            if handle:
                omitted_handles.add(handle)
            continue

        assert redacted is not None
        if not is_fully_permissive(policy):
            redacted.pop("profile", None)
            redacted.pop("backlinks", None)
        if redacted != record:
            envelope["records_redacted"] += 1
        if not policy.include_private:
            envelope["private_entries_removed"] += _count_private_entries(
                record
            )
            envelope["private_references_removed"] += (
                _count_private_references(record, private_handles)
            )
        if slot.is_root:
            root_value = redacted
        else:
            _replace_slot(slot, redacted)

    if root_omitted and root_value is None:
        working = None
    elif root_value is not None:
        working = root_value

    # Remove references to records omitted for private/living reasons.  The
    # transformed record may be a new dict, so strip the value currently in
    # the container rather than the pre-redaction record.
    if omitted_handles:
        for slot in working_slots:
            if slot.is_root:
                current = working if isinstance(working, dict) else None
            elif isinstance(slot.container, dict):
                current = slot.container.get(slot.key)
            elif isinstance(slot.container, list) and isinstance(slot.key, int):
                current = (
                    slot.container[slot.key]
                    if 0 <= slot.key < len(slot.container)
                    else None
                )
            else:
                current = None
            if isinstance(current, dict) and not isinstance(current, _Omit):
                _strip_private_references(
                    current,
                    omitted_handles,
                    preserve_family=True,
                )

    pruned = _prune(working)
    if isinstance(pruned, _Omit):
        root_omitted = True
        root_omit_reason = pruned.reason
        pruned = None

    # Strict final verification scan.  If an adapter missed a record-shaped
    # object, strict mode fails closed rather than returning it.
    if mode == "strict" and not root_omitted:
        violations = _find_violations(
            pruned,
            policy=policy,
            living_by_handle=living_by_handle,
            private_handles=private_handles | omitted_handles,
            object_type=object_type,
            list_hints=list_hints,
            record_payload_keys=record_payload_keys,
            root_is_record=root_is_record,
            depth_cap=depth_cap,
        )
        if violations:
            envelope["complete"] = False
            for slot in violations:
                handle = _record_handle(slot.record)
                if slot.is_root:
                    root_omitted = True
                    root_omit_reason = "unverified"
                    pruned = None
                    break
                _replace_slot(slot, _Omit("unverified"))
                envelope["records_omitted"] += 1
                omitted_records.append(
                    {
                        "object_type": slot.object_type,
                        "handle": handle,
                        "reason": "unverified",
                    }
                )
            if not root_omitted:
                pruned = _prune(pruned)

    envelope["lookups"] = budget.snapshot()
    return RedactionResult(
        value=pruned,
        envelope=envelope,
        root_omitted=root_omitted,
        root_omit_reason=root_omit_reason,
        omitted_records=omitted_records,
    )


class PrivacyRedactor:
    """Reusable two-phase redaction engine for one tool invocation."""

    def __init__(
        self,
        ctx: Context,
        *,
        mode: PrivacyMode,
        policy: PrivacyPolicy,
        budget: LookupBudget | None = None,
        object_type: str | None = None,
        list_hints: Mapping[str, str] | None = None,
        record_payload_keys: frozenset[str] = frozenset(),
        root_is_record: bool = False,
        depth_cap: int = 12,
    ):
        self.ctx = ctx
        self.mode = mode
        self.policy = policy
        self.budget = budget or LookupBudget()
        self.object_type = object_type
        self.list_hints = list_hints
        self.record_payload_keys = record_payload_keys
        self.root_is_record = root_is_record
        self.depth_cap = depth_cap

    async def redact(
        self,
        payload: Any,
        *,
        envelope: dict[str, Any] | None = None,
    ) -> RedactionResult:
        return await redact_payload(
            self.ctx,
            payload,
            mode=self.mode,
            policy=self.policy,
            budget=self.budget,
            object_type=self.object_type,
            list_hints=self.list_hints,
            record_payload_keys=self.record_payload_keys,
            root_is_record=self.root_is_record,
            depth_cap=self.depth_cap,
            envelope=envelope,
        )


def _find_violations(
    payload: Any,
    *,
    policy: PrivacyPolicy,
    living_by_handle: Mapping[str, bool | None],
    private_handles: set[str],
    object_type: str | None,
    list_hints: Mapping[str, str] | None,
    record_payload_keys: frozenset[str] = frozenset(),
    root_is_record: bool = False,
    depth_cap: int = 12,
) -> list[RecordSlot]:
    violations: list[RecordSlot] = []
    for slot in collect_record_slots(
        payload,
        object_type=object_type,
        list_hints=list_hints,
        record_payload_keys=record_payload_keys,
        root_is_record=root_is_record,
        depth_cap=depth_cap,
    ):
        record = slot.record
        if not policy.include_private and record.get("private") is True:
            violations.append(slot)
            continue
        if slot.object_type == "person" and policy.living != "include_all":
            handle = _record_handle(record)
            living = living_by_handle.get(handle or "")
            if living is None:
                violations.append(slot)
                continue
            if living and policy.living == "exclude_all":
                violations.append(slot)
                continue
        if private_handles and _count_private_references(
            record, private_handles
        ):
            violations.append(slot)
    return violations


def verify_payload(
    payload: Any,
    *,
    policy: PrivacyPolicy,
    living_by_handle: Mapping[str, bool | None],
    private_handles: set[str],
    object_type: str | None = None,
    list_hints: Mapping[str, str] | None = None,
    record_payload_keys: frozenset[str] = frozenset(),
    root_is_record: bool = False,
) -> list[RecordSlot]:
    """Non-mutating strict verification scan used by adapters."""

    return _find_violations(
        payload,
        policy=policy,
        living_by_handle=living_by_handle,
        private_handles=private_handles,
        object_type=object_type,
        list_hints=list_hints,
        record_payload_keys=record_payload_keys,
        root_is_record=root_is_record,
        depth_cap=12,
    )


def _omitted_marker(
    object_type: str | None,
    handle: Any,
    reason: str | None,
) -> dict[str, Any]:
    return {
        "object_type": object_type,
        "handle": None,
        "omitted": True,
        "privacy_omitted": True,
        "reason": reason or "privacy",
    }


def _attach_privacy(
    result: Any,
    envelope: dict[str, Any],
) -> Any:
    if isinstance(result, dict):
        existing = result.get("privacy")
        if isinstance(existing, dict):
            existing["server"] = envelope
        else:
            result["privacy"] = envelope
        return result
    if isinstance(result, list):
        return {"items": result, "privacy": envelope}
    return {"result": result, "privacy": envelope}


def _merge_envelope(
    target: dict[str, Any], source: Mapping[str, Any]
) -> None:
    for key in (
        "records_seen",
        "records_omitted",
        "records_redacted",
        "private_entries_removed",
        "private_references_removed",
        "living_restricted",
        "unknown_living",
        "would_redact",
        "would_omit",
    ):
        target[key] = int(target.get(key, 0)) + int(source.get(key, 0) or 0)
    target["complete"] = bool(
        target.get("complete", True) and source.get("complete", True)
    )
    warnings = source.get("warnings")
    if isinstance(warnings, list):
        target.setdefault("warnings", []).extend(warnings)
    lookups = source.get("lookups")
    if isinstance(lookups, dict):
        target["lookups"] = lookups


def _reason_codes(envelope: Mapping[str, Any], outcome: str) -> list[str]:
    codes: list[str] = []
    if envelope.get("records_omitted"):
        codes.append("records_omitted")
    if envelope.get("records_redacted"):
        codes.append("records_redacted")
    if envelope.get("unknown_living"):
        codes.append("unknown_living")
    lookups = envelope.get("lookups") or {}
    if isinstance(lookups, dict) and lookups.get("exhausted"):
        codes.append("lookup_budget_exhausted")
    if not envelope.get("complete", True):
        codes.append("incomplete")
    if outcome in {"blocked", "error"}:
        codes.append(outcome)
    return codes


def _audit_counts(envelope: Mapping[str, Any]) -> dict[str, Any]:
    keys = (
        "records_seen",
        "records_omitted",
        "records_redacted",
        "private_entries_removed",
        "private_references_removed",
        "living_restricted",
        "unknown_living",
        "would_redact",
        "would_omit",
        "complete",
    )
    return {key: envelope.get(key, 0) for key in keys}


@dataclass(slots=True)
class GuardInvocation:
    ctx: Context
    tool_name: str
    strategy: str
    mode: PrivacyMode
    policy: PrivacyPolicy
    server: ServerPrivacy
    runtime: PrivacyRuntime
    budget: LookupBudget
    envelope: dict[str, Any]
    state: dict[str, Any] = field(default_factory=dict)


class PrivacyAdapter:
    """Base strategy adapter."""

    async def pre(
        self,
        invocation: GuardInvocation,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> tuple[tuple[Any, ...], dict[str, Any]]:
        return args, kwargs

    async def post(
        self,
        invocation: GuardInvocation,
        result: Any,
    ) -> Any:
        return result

    def rollback(self, invocation: GuardInvocation) -> None:
        return None


_BOOKMARK_NAMESPACE_TYPES = {
    "citations": "citation",
    "events": "event",
    "families": "family",
    "media": "media",
    "notes": "note",
    "people": "person",
    "places": "place",
    "repositories": "repository",
    "sources": "source",
}


async def _filter_handle_items(
    invocation: GuardInvocation,
    items: list[Any],
    object_type: str,
) -> list[Any]:
    handles: list[str] = []
    for item in items:
        if isinstance(item, str):
            handles.append(item)
        elif isinstance(item, dict) and isinstance(item.get("handle"), str):
            handles.append(item["handle"])
    private, complete = await resolve_handles_private(
        invocation.ctx, object_type, handles, invocation.budget
    )
    if not complete:
        invocation.envelope["complete"] = False
    blocked = set(private)
    if object_type == "person" and invocation.policy.living != "include_all":
        living_by_handle, living_complete = await resolve_living_budgeted(
            invocation.ctx,
            [handle for handle in handles if handle not in blocked],
            invocation.policy,
            invocation.budget,
        )
        if not living_complete:
            invocation.envelope["complete"] = False
        for living_handle, living in living_by_handle.items():
            if living is None:
                if (
                    invocation.mode == "strict"
                    or invocation.policy.living == "exclude_all"
                ):
                    blocked.add(living_handle)
            elif living and invocation.policy.living == "exclude_all":
                blocked.add(living_handle)
    kept: list[Any] = []
    for item in items:
        handle = (
            item
            if isinstance(item, str)
            else item.get("handle")
            if isinstance(item, dict)
            else None
        )
        if handle not in blocked:
            kept.append(item)
    return kept


async def _filter_bookmarks(
    invocation: GuardInvocation, value: Any
) -> Any:
    """Remove private handles from bookmark namespace lists."""

    if invocation.mode not in ENFORCED_MODES or not isinstance(value, dict):
        return value
    payload = value.get("bookmarks")
    if isinstance(payload, dict):
        filtered: dict[str, Any] = {}
        for namespace, items in payload.items():
            object_type = _BOOKMARK_NAMESPACE_TYPES.get(str(namespace))
            if object_type is None or not isinstance(items, list):
                invocation.envelope["complete"] = False
                continue
            filtered[namespace] = await _filter_handle_items(
                invocation, items, object_type
            )
        value["bookmarks"] = filtered
        return value
    if isinstance(payload, list):
        namespace = invocation.state.get("namespace")
        object_type = _BOOKMARK_NAMESPACE_TYPES.get(str(namespace or ""))
        if object_type is None:
            if payload:
                invocation.envelope["complete"] = False
                value["bookmarks"] = []
            return value
        value["bookmarks"] = await _filter_handle_items(
            invocation, payload, object_type
        )
    return value


class RecordTreeAdapter(PrivacyAdapter):
    async def pre(
        self,
        invocation: GuardInvocation,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> tuple[tuple[Any, ...], dict[str, Any]]:
        object_type = kwargs.get("object_type")
        if object_type is None and invocation.tool_name in {
            "gramps_get_ancestors",
            "gramps_get_descendants",
            "gramps_get_common_ancestors",
        }:
            object_type = "person"
        invocation.state["object_type"] = object_type
        invocation.state["types"] = kwargs.get("types")
        invocation.state["namespace"] = kwargs.get("namespace")
        invocation.state["concise"] = bool(kwargs.get("concise"))
        if invocation.mode in ENFORCED_MODES and kwargs.get("concise"):
            kwargs = dict(kwargs)
            kwargs["concise"] = False
        return args, kwargs

    async def post(
        self,
        invocation: GuardInvocation,
        result: Any,
    ) -> Any:
        object_type = invocation.state.get("object_type")
        list_hints: dict[str, str] = {}
        if invocation.tool_name == "gramps_get_place_coordinates":
            list_hints["places"] = "place"
        redacted = await redact_payload(
            invocation.ctx,
            result,
            mode=invocation.mode,
            policy=invocation.policy,
            budget=invocation.budget,
            object_type=object_type,
            list_hints=list_hints,
            envelope=invocation.envelope,
        )
        if invocation.mode == "warn":
            # Observation only: do not re-summarize, re-count, or otherwise
            # mutate the payload shape.
            return result
        if redacted.root_omitted:
            if invocation.mode == "strict":
                raise ToolError(
                    "Privacy policy does not allow returning this record."
                )
            handle = None
            if isinstance(result, dict):
                handle = result.get("handle")
            return _omitted_marker(
                object_type, handle, redacted.root_omit_reason
            )

        value = redacted.value
        if invocation.tool_name == "gramps_get_bookmarks":
            value = await _filter_bookmarks(invocation, value)
        if isinstance(value, dict):
            # Batch reads report per-handle privacy omission.
            if invocation.tool_name == "gramps_get_many":
                results = value.get("results")
                if isinstance(results, list):
                    succeeded = 0
                    failed = 0
                    for entry in results:
                        if not isinstance(entry, dict):
                            continue
                        if entry.get("ok") is True and "object" not in entry:
                            entry["ok"] = False
                            entry["privacy_omitted"] = True
                            entry["error"] = "privacy_omitted"
                            entry.pop("object", None)
                        if entry.get("ok") is True:
                            succeeded += 1
                        else:
                            failed += 1
                    value["succeeded"] = succeeded
                    value["failed"] = failed
                    if invocation.state.get("concise"):
                        for entry in results:
                            if (
                                isinstance(entry, dict)
                                and entry.get("ok") is True
                                and isinstance(entry.get("object"), dict)
                            ):
                                entry["object"] = summarize_object(
                                    object_type or "object", entry["object"]
                                )
            # Search hits are wrappers; drop hits whose object was omitted.
            if invocation.tool_name == "gramps_search":
                items = value.get("items")
                if isinstance(items, list):
                    value["items"] = [
                        item
                        for item in items
                        if not (
                            isinstance(item, dict)
                            and "object_type" in item
                            and "object" not in item
                        )
                    ]
            # Keep pagination totals, but update the returned count.
            items = value.get("items")
            if isinstance(items, list):
                value["count"] = len(items)
                value["omitted"] = invocation.envelope["records_omitted"]
                value["redacted"] = invocation.envelope["records_redacted"]
            if invocation.state.get("concise"):
                if invocation.tool_name == "gramps_get":
                    if isinstance(value, dict):
                        return summarize_object(object_type or "object", value)
                elif isinstance(items, list):
                    summary_type = object_type or "object"
                    types = invocation.state.get("types")
                    if invocation.tool_name == "gramps_search" and not (
                        types and len(types) == 1
                    ):
                        summary_type = "object"
                    value["items"] = summarize_items(summary_type, items)
                    value["count"] = len(value["items"])
        return value


class ProjectionAdapter(PrivacyAdapter):
    """Fetch full records, redact, then re-project requested dotted paths."""

    async def pre(
        self,
        invocation: GuardInvocation,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> tuple[tuple[Any, ...], dict[str, Any]]:
        invocation.state["object_type"] = kwargs.get("object_type")
        invocation.state["select"] = kwargs.get("select")
        return args, kwargs

    async def post(
        self,
        invocation: GuardInvocation,
        result: Any,
    ) -> Any:
        if invocation.mode == "warn":
            await redact_payload(
                invocation.ctx,
                result,
                mode="warn",
                policy=invocation.policy,
                budget=invocation.budget,
                object_type=invocation.state.get("object_type"),
                envelope=invocation.envelope,
            )
            return result
        if invocation.mode not in ENFORCED_MODES:
            return result

        object_type = invocation.state.get("object_type")
        if invocation.tool_name in {
            "gramps_query_people",
            "gramps_find_duplicate_people",
        }:
            object_type = "person"
        if not object_type and isinstance(result, dict):
            candidate_type = result.get("object_type")
            if isinstance(candidate_type, str):
                object_type = candidate_type
        if not object_type or object_type not in OBJECT_PATHS:
            if invocation.mode == "strict":
                raise ToolError(
                    "Privacy mode could not determine the projected object "
                    "type."
                )
            invocation.envelope["complete"] = False
            return result

        if isinstance(result, dict) and isinstance(
            result.get("candidates"), list
        ):
            return await self._project_candidates(
                invocation, result, object_type
            )

        select = invocation.state.get("select")
        rows, container, key = _projection_rows(result)
        if rows is None:
            if invocation.mode == "strict":
                raise ToolError(
                    "Privacy mode could not verify the projected result."
                )
            invocation.envelope["complete"] = False
            return result

        row_handles = [
            row.get("handle") if isinstance(row, dict) else None
            for row in rows
        ]
        by_handle, complete = await self._fetch_and_redact(
            invocation, object_type, row_handles
        )
        if not complete:
            invocation.envelope["complete"] = False

        projected: list[Any] = []
        for row, handle in zip(rows, row_handles):
            if not isinstance(handle, str) or handle not in by_handle:
                invocation.envelope["complete"] = False
                continue
            record = by_handle[handle]
            if select:
                projected.append(_project_paths(record, select))
            elif invocation.tool_name == "gramps_find_uncited_records":
                projected.append(_project_quality(row, record))
            else:
                projected.append(record)
        if container is None:
            return projected
        container[key] = projected
        if isinstance(result, dict):
            result["count"] = len(projected)
            result["omitted"] = invocation.envelope["records_omitted"]
            result["redacted"] = invocation.envelope["records_redacted"]
        return result

    async def _project_candidates(
        self,
        invocation: GuardInvocation,
        result: dict[str, Any],
        object_type: str,
    ) -> dict[str, Any]:
        candidates = result.get("candidates") or []
        handles: list[Any] = []
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            for side in ("left", "right"):
                item = candidate.get(side)
                if isinstance(item, dict):
                    handles.append(item.get("handle"))
        by_handle, complete = await self._fetch_and_redact(
            invocation, object_type, handles
        )
        if not complete:
            invocation.envelope["complete"] = False
        kept: list[dict[str, Any]] = []
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            updated = dict(candidate)
            usable = True
            for side in ("left", "right"):
                item = candidate.get(side)
                if not isinstance(item, dict):
                    continue
                handle = item.get("handle")
                if not isinstance(handle, str):
                    usable = False
                    invocation.envelope["complete"] = False
                    break
                record = by_handle.get(handle)
                if record is None:
                    usable = False
                    invocation.envelope["complete"] = False
                    break
                updated[side] = _project_quality(item, record)
            if usable:
                kept.append(updated)
        result["candidates"] = kept
        if "candidate_count" in result:
            result["candidate_count"] = len(kept)
        result["omitted"] = invocation.envelope["records_omitted"]
        result["redacted"] = invocation.envelope["records_redacted"]
        return result

    async def _fetch_and_redact(
        self,
        invocation: GuardInvocation,
        object_type: str,
        handles: Sequence[Any],
    ) -> tuple[dict[str, dict[str, Any]], bool]:
        unique = [
            handle
            for handle in dict.fromkeys(handles)
            if isinstance(handle, str) and handle
        ]
        records: list[dict[str, Any]] = []
        complete = True
        for handle in unique:
            if not invocation.budget.spend():
                complete = False
                continue
            params: dict[str, Any] = {"strip": "true"}
            if object_type in PROFILE_TYPES:
                params["profile"] = "self"
            try:
                record = await _await_with_budget(
                    invocation.budget,
                    client(invocation.ctx).get_json(
                        f"/api/{OBJECT_PATHS[object_type]}/{quote(handle, safe='')}",
                        params=params,
                    ),
                )
            except Exception:
                complete = False
                continue
            if isinstance(record, dict):
                records.append(record)
            else:
                complete = False
        redacted = await redact_payload(
            invocation.ctx,
            records,
            mode=invocation.mode,
            policy=invocation.policy,
            budget=invocation.budget,
            object_type=object_type,
            envelope=invocation.envelope,
        )
        by_handle: dict[str, dict[str, Any]] = {}
        for record in redacted.value or []:
            if not isinstance(record, dict):
                continue
            handle_value = record.get("handle")
            if isinstance(handle_value, str):
                by_handle[handle_value] = record
        return by_handle, complete


def _projection_rows(
    result: Any,
) -> tuple[list[Any] | None, Any, Any]:
    if isinstance(result, list):
        return result, None, None
    if isinstance(result, dict):
        for key in ("items", "results", "rows"):
            value = result.get(key)
            if isinstance(value, list):
                return value, result, key
    return None, None, None


def _path_value(value: Any, path: str) -> Any:
    current = value
    for part in str(path).split("."):
        if isinstance(current, dict):
            current = current.get(part)
            continue
        if isinstance(current, list):
            try:
                index = int(part)
            except ValueError:
                return None
            if index < 0 or index >= len(current):
                return None
            current = current[index]
            continue
        return None
    return current


def _project_paths(
    record: Mapping[str, Any], paths: Sequence[str]
) -> dict[str, Any]:
    projected: dict[str, Any] = {}
    for path in paths:
        value: Any = record
        for part in str(path).split("."):
            bracket = ""
            if "[" in part and part.endswith("]"):
                name, _, index = part.partition("[")
                part = name
                bracket = index[:-1]
            if isinstance(value, dict):
                value = value.get(part)
            else:
                value = None
                break
            if bracket:
                try:
                    position = int(bracket)
                except ValueError:
                    value = None
                    break
                if not isinstance(value, list) or position >= len(value):
                    value = None
                    break
                value = value[position]
        if value is not None:
            projected[path] = value
    return projected


_QUALITY_FIELD_PATHS = {
    "handle": "handle",
    "gramps_id": "gramps_id",
    "given_name": "primary_name.first_name",
    "surname": "primary_name.surname_list[0].surname",
    "birth_year": "birth.date.year",
    "death_year": "death.date.year",
    "birth_place": "birth.place.title",
    "name": "name.value",
    "place_type": "place_type",
    "lat": "lat",
    "long": "long",
    "title": "title",
    "author": "author",
    "pubinfo": "pubinfo",
    "abbrev": "abbrev",
    "desc": "desc",
    "path": "path",
    "mime": "mime",
    "checksum": "checksum",
    "father_handle": "father_handle",
    "mother_handle": "mother_handle",
    "type": "type",
}


def _quality_value(key: str, record: Mapping[str, Any]) -> Any:
    if key == "child_ref_list":
        refs = record.get("child_ref_list")
        if isinstance(refs, list):
            return [
                ref.get("ref")
                for ref in refs
                if isinstance(ref, dict) and isinstance(ref.get("ref"), str)
            ]
        return None
    path = _QUALITY_FIELD_PATHS.get(key, key)
    value = _path_value(record, path)
    if key == "birth_place" and value is None:
        value = _path_value(record, "birth.place.name")
        if value is None:
            value = _path_value(record, "birth.place")
    if isinstance(value, dict):
        value = value.get("string") or value.get("value")
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return None


def _project_quality(
    original: Mapping[str, Any], record: Mapping[str, Any]
) -> dict[str, Any]:
    projected: dict[str, Any] = {}
    for key in original:
        value = _quality_value(str(key), record)
        if value is not None:
            projected[key] = value
    return projected


class RelationshipAdapter(PrivacyAdapter):
    async def pre(
        self,
        invocation: GuardInvocation,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> tuple[tuple[Any, ...], dict[str, Any]]:
        invocation.state["kwargs"] = dict(kwargs)
        return args, kwargs

    async def post(
        self,
        invocation: GuardInvocation,
        result: Any,
    ) -> Any:
        kwargs = invocation.state.get("kwargs") or {}
        if invocation.mode == "warn":
            await redact_payload(
                invocation.ctx,
                result,
                mode="warn",
                policy=invocation.policy,
                budget=invocation.budget,
                envelope=invocation.envelope,
            )
            if invocation.tool_name in _TIMELINE_TOOLS:
                invocation.envelope["warnings"].append(
                    "Timeline profiles were not privacy-checked in warn mode."
                )
            elif invocation.tool_name in {
                "gramps_get_relationship",
                "gramps_get_relationship_paths",
            }:
                invocation.envelope["warnings"].append(
                    "Relationship labels were not sanitized in warn mode."
                )
            return result

        if invocation.mode in ENFORCED_MODES:
            anchor_handles: list[tuple[str, str]] = []
            if invocation.tool_name in {
                "gramps_get_relationship",
                "gramps_get_relationship_paths",
            }:
                for key in ("handle1", "handle2"):
                    handle = kwargs.get(key)
                    if isinstance(handle, str) and handle:
                        anchor_handles.append(("person", handle))
            elif invocation.tool_name in {
                "gramps_get_person_timeline",
                "gramps_get_event_span",
            }:
                for key in ("handle", "handle1", "handle2"):
                    handle = kwargs.get(key)
                    if isinstance(handle, str) and handle:
                        anchor_handles.append(
                            ("person" if invocation.tool_name != "gramps_get_event_span" else "event", handle)
                        )
            elif invocation.tool_name == "gramps_get_family_timeline":
                handle = kwargs.get("handle")
                if isinstance(handle, str) and handle:
                    anchor_handles.append(("family", handle))

            for anchor_type, handle in anchor_handles:
                allowed = await _anchor_allowed(
                    invocation, anchor_type, handle
                )
                if not allowed:
                    if invocation.mode == "strict":
                        raise ToolError(
                            "Privacy policy does not allow this relationship "
                            "or timeline anchor."
                        )
                    invocation.envelope["complete"] = False
                    invocation.envelope["records_omitted"] += 1
                    return {
                        "omitted": True,
                        "privacy_omitted": True,
                        "reason": "anchor_privacy",
                    }

            redacted = await redact_payload(
                invocation.ctx,
                result,
                mode=invocation.mode,
                policy=invocation.policy,
                budget=invocation.budget,
                envelope=invocation.envelope,
            )
            result = redacted.value
            if not is_fully_permissive(invocation.policy):
                result = _drop_derived_labels(result)
            if invocation.tool_name == "gramps_get_relationship":
                payload = (
                    result.get("result")
                    if isinstance(result, dict)
                    else None
                )
                if isinstance(payload, list):
                    for item in payload:
                        if isinstance(item, dict) and isinstance(
                            item.get("common_ancestors"), list
                        ):
                            item["common_ancestors"] = (
                                await _filter_handle_items(
                                    invocation,
                                    item["common_ancestors"],
                                    "person",
                                )
                            )
            elif invocation.tool_name == "gramps_get_relationship_paths":
                paths = (
                    result.get("paths")
                    if isinstance(result, dict)
                    else None
                )
                if isinstance(paths, list):
                    kept_paths = []
                    for path in paths:
                        if not (
                            isinstance(path, dict)
                            and isinstance(path.get("steps"), list)
                        ):
                            kept_paths.append(path)
                            continue
                        steps = await _filter_handle_items(
                            invocation, path["steps"], "person"
                        )
                        if len(steps) != len(path["steps"]):
                            invocation.envelope["complete"] = False
                        if steps:
                            path["steps"] = steps
                            kept_paths.append(path)
                    result["paths"] = kept_paths
            if invocation.tool_name in _TIMELINE_TOOLS:
                result = await _sanitize_timeline_result(invocation, result)
        return result


async def _anchor_allowed(
    invocation: GuardInvocation,
    object_type: str,
    handle: str,
) -> bool:
    if is_fully_permissive(invocation.policy):
        return True
    if not invocation.budget.spend():
        return False
    try:
        record = await _await_with_budget(
            invocation.budget,
            client(invocation.ctx).get_json(
                f"/api/{OBJECT_PATHS[object_type]}/{quote(handle, safe='')}",
                params={"keys": "handle,private", "strip": "true"},
            ),
        )
    except Exception:
        return False
    if not isinstance(record, dict):
        return False
    if not invocation.policy.include_private and record.get("private") is True:
        return False
    if object_type == "person" and invocation.policy.living != "include_all":
        living, complete = await resolve_living_budgeted(
            invocation.ctx, [handle], invocation.policy, invocation.budget
        )
        if not complete:
            invocation.envelope["complete"] = False
        value = living.get(handle)
        if value is None:
            return invocation.mode != "strict" and invocation.policy.living in {
                "full_name_only",
                "last_name_only",
                "initials",
                "replace_complete_name",
            }
        if value:
            return invocation.policy.living in {
                "full_name_only",
                "last_name_only",
                "initials",
                "replace_complete_name",
            }
    return True


async def _dna_anchor_allowed(
    invocation: GuardInvocation,
    handle: str,
) -> bool:
    """DNA output is blocked for any living or unverified anchor."""

    if is_fully_permissive(invocation.policy):
        return True
    if not invocation.budget.spend():
        return False
    try:
        record = await _await_with_budget(
            invocation.budget,
            client(invocation.ctx).get_json(
                f"/api/people/{quote(handle, safe='')}",
                params={"keys": "handle,private", "strip": "true"},
            ),
        )
    except Exception:
        return False
    if not isinstance(record, dict):
        return False
    if not invocation.policy.include_private and record.get("private") is True:
        return False
    if invocation.policy.living == "include_all":
        return True
    living, complete = await resolve_living_budgeted(
        invocation.ctx, [handle], invocation.policy, invocation.budget
    )
    if not complete:
        invocation.envelope["complete"] = False
    return living.get(handle) is False


def _drop_derived_labels(value: Any) -> Any:
    if isinstance(value, dict):
        for key in list(value):
            if key in {"relationship_string", "relationship", "label"}:
                del value[key]
            else:
                _drop_derived_labels(value[key])
    elif isinstance(value, list):
        for item in value:
            _drop_derived_labels(item)
    return value


_TIMELINE_TOOLS = frozenset(
    {
        "gramps_get_person_timeline",
        "gramps_get_family_timeline",
        "gramps_get_people_timeline",
        "gramps_get_families_timeline",
    }
)


def _timeline_name(given: str, surname: str, mode: str) -> tuple[str, str, str]:
    if mode == "last_name_only":
        return LIVING_NAME, surname, f"{LIVING_NAME} {surname}".strip()
    if mode == "initials":
        given_initials = _initials(given)
        surname_initials = _initials(surname)
        return (
            given_initials,
            surname_initials,
            f"{given_initials} {surname_initials}".strip(),
        )
    if mode == "replace_complete_name":
        return LIVING_NAME, LIVING_NAME, LIVING_NAME
    return given, surname, f"{given} {surname}".strip()


def _redact_timeline_person(
    profile: dict[str, Any],
    policy: PrivacyPolicy,
    living: bool | None,
) -> dict[str, Any] | None:
    """Sanitize a timeline person profile, or return None to omit it."""

    result = dict(profile)
    for key in (
        "birth",
        "death",
        "alternate_names_display",
        "relationship",
        "age",
    ):
        result.pop(key, None)
    if policy.living == "include_all" or living is False:
        return result
    given = str(result.get("name_given") or "")
    surname = str(result.get("name_surname") or "")
    if policy.living == "exclude_all":
        return None
    if policy.living == "full_name_only":
        return result
    given, surname, display = _timeline_name(given, surname, policy.living)
    result["name_given"] = given
    result["name_surname"] = surname
    result["name_display"] = display
    return result


async def _resolve_place_by_gramps_id(
    invocation: GuardInvocation,
    gramps_id: str,
) -> dict[str, Any] | None:
    cache_key = f"place:gramps_id:{gramps_id}"
    budget = invocation.budget
    if cache_key in budget.record_cache:
        cached = budget.record_cache[cache_key]
        return cached if isinstance(cached, dict) else None
    if not budget.spend():
        budget.record_cache[cache_key] = None
        return None
    try:
        payload = await _await_with_budget(
            budget,
            client(invocation.ctx).get_list(
                "/api/places/",
                params={
                    "gramps_id": gramps_id,
                    "keys": "handle,private,gramps_id",
                    "page": 1,
                    "pagesize": 2,
                    "strip": "true",
                },
            ),
        )
    except Exception:
        payload = None
    items = (payload or {}).get("items") or []
    record = next(
        (item for item in items if isinstance(item, dict)), None
    )
    budget.record_cache[cache_key] = record
    return record


async def _sanitize_timeline_item(
    invocation: GuardInvocation,
    item: Any,
) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    if is_fully_permissive(invocation.policy):
        return item
    result = dict(item)
    event_handle = result.get("handle")
    if not isinstance(event_handle, str) or not event_handle:
        return None
    event = await fetch_record_budgeted(
        invocation.ctx, "event", event_handle, invocation.budget
    )
    if event is None or (
        not invocation.policy.include_private
        and event.get("private") is True
    ):
        return None

    person_profile = result.get("person")
    if isinstance(person_profile, dict):
        person_handle = person_profile.get("handle")
        if not isinstance(person_handle, str) or not person_handle:
            return None
        person = await fetch_record_budgeted(
            invocation.ctx, "person", person_handle, invocation.budget
        )
        if person is None or (
            not invocation.policy.include_private
            and person.get("private") is True
        ):
            return None
        living: bool | None = None
        if invocation.policy.living != "include_all":
            living_map, complete = await resolve_living_budgeted(
                invocation.ctx,
                [person_handle],
                invocation.policy,
                invocation.budget,
            )
            if not complete:
                invocation.envelope["complete"] = False
            living = living_map.get(person_handle)
            if invocation.mode == "strict" and living is None:
                return None
            if invocation.policy.living == "exclude_all" and living is not False:
                return None
        redacted_person = _redact_timeline_person(
            person_profile, invocation.policy, living
        )
        if redacted_person is None:
            return None
        result["person"] = redacted_person

    place_profile = result.get("place")
    if isinstance(place_profile, dict):
        place_gramps_id = place_profile.get("gramps_id")
        place = (
            await _resolve_place_by_gramps_id(invocation, place_gramps_id)
            if isinstance(place_gramps_id, str) and place_gramps_id
            else None
        )
        if place is None or (
            not invocation.policy.include_private
            and place.get("private") is True
        ):
            result.pop("place", None)
            invocation.envelope["complete"] = False
        else:
            result["place"] = {
                key: place_profile[key]
                for key in ("name", "gramps_id", "lat", "long")
                if key in place_profile
            }

    media = result.get("media")
    if isinstance(media, list) and media:
        private_media, complete = await resolve_handles_private(
            invocation.ctx, "media", media, invocation.budget
        )
        if not complete:
            invocation.envelope["complete"] = False
        result["media"] = [
            handle for handle in media if handle not in private_media
        ]
    result.pop("age", None)
    return result


async def _sanitize_timeline_result(
    invocation: GuardInvocation,
    result: Any,
) -> Any:
    if not isinstance(result, dict) or not isinstance(
        result.get("items"), list
    ):
        return result
    if is_fully_permissive(invocation.policy):
        return result
    kept: list[dict[str, Any]] = []
    for item in result["items"]:
        sanitized = await _sanitize_timeline_item(invocation, item)
        if sanitized is None:
            invocation.envelope["records_omitted"] += 1
            invocation.envelope["complete"] = False
            continue
        kept.append(sanitized)
    result["items"] = kept
    result["count"] = len(kept)
    return result


class SourceEnforcedAdapter(PrivacyAdapter):
    async def pre(
        self,
        invocation: GuardInvocation,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> tuple[tuple[Any, ...], dict[str, Any]]:
        if invocation.mode not in ENFORCED_MODES:
            return args, kwargs
        tool = invocation.tool_name
        if tool in {"gramps_export_tree_redacted", "gramps_generate_report_redacted"}:
            requested = kwargs.get("policy")
            base = PrivacyPolicy() if requested is None else requested
            policy, warnings = clamp_policy(invocation.server.policy, base)
            if invocation.mode == "strict" and policy.living != "include_all":
                policy = policy.model_copy(update={"living": "exclude_all"})
                warnings.append(
                    "Strict mode forces ExcludeAll for generated exports "
                    "and reports."
                )
            kwargs = dict(kwargs)
            kwargs["policy"] = policy
            invocation.envelope["warnings"].extend(warnings)
            return args, kwargs

        if tool == "gramps_export_csv":
            requested = kwargs.get("privacy")
            base = PrivacyPolicy() if requested is None else requested
            policy, warnings = clamp_policy(invocation.server.policy, base)
            if invocation.mode == "strict" and policy.living != "include_all":
                policy = policy.model_copy(update={"living": "exclude_all"})
                warnings.append(
                    "Strict mode forces ExcludeAll for generated exports "
                    "and reports."
                )
            kwargs = dict(kwargs)
            kwargs["privacy"] = policy.model_dump()
            invocation.envelope["warnings"].extend(warnings)
            return args, kwargs

        if tool == "gramps_get_facts":
            kwargs = dict(kwargs)
            living, warnings = _export_living(invocation.policy, invocation.mode)
            kwargs["private"] = not invocation.policy.include_private
            kwargs["living"] = living
            invocation.envelope["warnings"].extend(warnings)
            invocation.state["applied"] = {
                "private": kwargs["private"],
                "living": living,
            }
            return args, kwargs

        if tool == "gramps_export_tree":
            kwargs = dict(kwargs)
            options = dict(kwargs.get("options") or {})
            conflicts = sorted(set(options) & EXPORT_FORBIDDEN_OPTIONS)
            if conflicts:
                invocation.envelope["warnings"].append(
                    "Caller export options attempted to override "
                    f"privacy-controlled setting(s): {', '.join(conflicts)}."
                )
            for key in EXPORT_FORBIDDEN_OPTIONS:
                options.pop(key, None)
            params, warnings = _export_params(invocation.policy, invocation.mode)
            options.update(params)
            kwargs["options"] = options
            invocation.envelope["warnings"].extend(warnings)
            invocation.state["applied"] = params
            return args, kwargs

        if tool == "gramps_generate_report":
            kwargs = dict(kwargs)
            options = dict(kwargs.get("options") or {})
            conflicts = sorted(set(options) & REPORT_FORBIDDEN_OPTIONS)
            if conflicts:
                invocation.envelope["warnings"].append(
                    "Caller report options attempted to override "
                    f"privacy-controlled setting(s): {', '.join(conflicts)}."
                )
            for key in REPORT_FORBIDDEN_OPTIONS:
                options.pop(key, None)
            report_id = str(kwargs.get("report_id") or "")
            if not invocation.budget.spend():
                raise ToolError(
                    "Privacy lookup budget exhausted before report privacy "
                    "controls could be verified."
                )
            try:
                metadata = await _await_with_budget(
                    invocation.budget,
                    client(invocation.ctx).get_json(
                        f"/api/reports/{quote(report_id, safe='')}",
                        params={"include_help": "true"},
                    ),
                )
            except Exception as exc:
                raise ToolError(
                    "Could not verify the report's privacy controls."
                ) from exc
            options_dict = (
                metadata.get("options_dict")
                if isinstance(metadata, dict)
                else None
            )
            if not isinstance(options_dict, dict):
                raise ToolError(
                    f"Report '{report_id}' does not expose options_dict; "
                    "cannot verify its privacy controls."
                )
            missing = [
                key
                for key in REQUIRED_REPORT_PRIVACY_OPTIONS
                if key not in options_dict
            ]
            if missing:
                raise ToolError(
                    f"Report '{report_id}' does not support required privacy "
                    f"option(s): {', '.join(missing)}."
                )
            report_options, warnings = _report_options(
                invocation.policy, invocation.mode
            )
            options.update(report_options)
            kwargs["options"] = options
            invocation.envelope["warnings"].extend(warnings)
            invocation.state["applied"] = report_options
            return args, kwargs
        return args, kwargs

    async def post(
        self,
        invocation: GuardInvocation,
        result: Any,
    ) -> Any:
        applied = invocation.state.get("applied")
        if applied:
            invocation.envelope["applied"] = applied
        if invocation.mode == "warn":
            invocation.envelope["warnings"].append(
                "Source-side privacy parameters were not changed in warn mode."
            )
            return result
        if invocation.mode not in ENFORCED_MODES:
            return result
        if is_fully_permissive(invocation.policy) or invocation.tool_name not in {
            "gramps_export_tree",
            "gramps_generate_report",
            "gramps_export_tree_redacted",
            "gramps_generate_report_redacted",
        }:
            return result
        task = result.get("task") if isinstance(result, dict) else None
        if isinstance(task, dict):
            task_id = task.get("id") or task.get("task_id")
            if isinstance(task_id, str) and task_id:
                invocation.runtime.mark_safe("task", task_id)
        for filename in _find_values(result, {"filename", "file_name"}):
            invocation.runtime.mark_safe("file", filename)
        return result


def _export_living(
    policy: PrivacyPolicy, mode: PrivacyMode
) -> tuple[str, list[str]]:
    warnings: list[str] = []
    if mode == "strict" and policy.living != "include_all":
        return "ExcludeAll", warnings
    if policy.living == "initials":
        warnings.append(INITIALS_WARNING)
        return EXPORT_LIVING_MODES["replace_complete_name"], warnings
    return EXPORT_LIVING_MODES[policy.living], warnings


def _export_params(
    policy: PrivacyPolicy, mode: PrivacyMode
) -> tuple[dict[str, Any], list[str]]:
    living, warnings = _export_living(policy, mode)
    return (
        {
            "private": not policy.include_private,
            "living": living,
            "years_after_death": policy.years_after_death,
        },
        warnings,
    )


def _report_options(
    policy: PrivacyPolicy, mode: PrivacyMode
) -> tuple[dict[str, str], list[str]]:
    warnings: list[str] = []
    if mode == "strict" and policy.living != "include_all":
        living_people = REPORT_LIVING_MODES["exclude_all"]
    elif policy.living == "initials":
        warnings.append(INITIALS_WARNING)
        living_people = REPORT_LIVING_MODES["replace_complete_name"]
    else:
        living_people = REPORT_LIVING_MODES[policy.living]
    return (
        {
            "incl_private": "True" if policy.include_private else "False",
            "living_people": living_people,
            "years_past_death": str(policy.years_after_death),
        },
        warnings,
    )


class OpaqueTaskAdapter(PrivacyAdapter):
    async def pre(
        self,
        invocation: GuardInvocation,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> tuple[tuple[Any, ...], dict[str, Any]]:
        invocation.state["task_id"] = kwargs.get("task_id")
        if invocation.mode not in ENFORCED_MODES:
            return args, kwargs
        if is_fully_permissive(invocation.policy):
            return args, kwargs
        tool = invocation.tool_name
        if tool == "gramps_download_export" and invocation.runtime.is_safe(
            "file", kwargs.get("filename")
        ):
            return args, kwargs
        if tool in {"gramps_get_task", "gramps_wait_for_task"}:
            task_id = kwargs.get("task_id")
            if invocation.runtime.is_safe("task", task_id):
                return args, kwargs
        if tool == "gramps_download_media_archive" and invocation.runtime.is_safe(
            "file", kwargs.get("filename")
        ):
            return args, kwargs
        raise ToolError(
            "Server privacy mode blocks this opaque or generated output "
            "unless the effective policy is fully permissive."
        )

    async def post(
        self,
        invocation: GuardInvocation,
        result: Any,
    ) -> Any:
        if invocation.mode == "warn":
            invocation.envelope["warnings"].append(
                "Opaque output was not privacy-checked in warn mode."
            )
            return result
        if invocation.mode not in ENFORCED_MODES:
            return result
        if invocation.tool_name in {"gramps_get_task", "gramps_wait_for_task"}:
            task_id = invocation.state.get("task_id")
            if invocation.runtime.is_safe("task", task_id):
                for value in _find_values(result, {"filename", "file_name"}):
                    invocation.runtime.mark_safe("file", value)
        return result


def _find_values(value: Any, keys: set[str]) -> list[str]:
    found: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            if key in keys and isinstance(item, str) and item:
                found.append(item)
            else:
                found.extend(_find_values(item, keys))
    elif isinstance(value, list):
        for item in value:
            found.extend(_find_values(item, keys))
    return found


_MEDIA_TOOLS = frozenset(
    {
        "gramps_get_media_file",
        "gramps_get_media_faces",
        "gramps_get_media_thumbnail",
        "gramps_get_media_cropped",
        "gramps_get_media_tile",
    }
)
_DNA_BLOCK_TOOLS = frozenset({"gramps_get_dna_matches"})


class MediaDnaAdapter(PrivacyAdapter):
    async def pre(
        self,
        invocation: GuardInvocation,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> tuple[tuple[Any, ...], dict[str, Any]]:
        if invocation.mode not in ENFORCED_MODES:
            return args, kwargs
        if is_fully_permissive(invocation.policy):
            return args, kwargs
        tool = invocation.tool_name
        if tool in _DNA_BLOCK_TOOLS:
            raise ToolError(
                "DNA match output is blocked unless the server privacy "
                "policy is fully permissive."
            )
        if tool in _MEDIA_TOOLS:
            handle = kwargs.get("handle")
            if not isinstance(handle, str) or not handle:
                raise ToolError("A media handle is required.")
            if not invocation.budget.spend():
                raise ToolError(
                    "Privacy lookup budget exhausted before media privacy "
                    "could be verified."
                )
            try:
                record = await _await_with_budget(
                    invocation.budget,
                    client(invocation.ctx).get_json(
                        f"/api/media/{quote(handle, safe='')}",
                        params={"keys": "handle,private", "strip": "true"},
                    ),
                )
            except Exception as exc:
                raise ToolError(
                    "Could not verify media privacy; refusing to return it."
                ) from exc
            if not isinstance(record, dict) or record.get("private") is True:
                raise ToolError(
                    "Privacy policy does not allow returning this media."
                )
            return args, kwargs
        if tool == "gramps_get_person_ydna":
            handle = kwargs.get("handle")
            if not isinstance(handle, str) or not handle:
                raise ToolError("A person handle is required.")
            allowed = await _dna_anchor_allowed(invocation, handle)
            if not allowed:
                raise ToolError(
                    "Privacy policy does not allow returning Y-DNA data for "
                    "this person."
                )
        return args, kwargs

    async def post(
        self,
        invocation: GuardInvocation,
        result: Any,
    ) -> Any:
        if invocation.mode == "warn":
            invocation.envelope["warnings"].append(
                "Media/DNA privacy was not checked in warn mode."
            )
        return result


_HANDLE_KEY_TYPES = {
    "note_handle": "note",
    "citation_handle": "citation",
    "source_handle": "source",
    "repository_handle": "repository",
    "event_handle": "event",
    "person_handle": "person",
    "family_handle": "family",
    "place_handle": "place",
    "media_handle": "media",
    "tag_handle": "tag",
    "father_handle": "person",
    "mother_handle": "person",
    "phoenix_father_handle": "person",
    "phoenix_mother_handle": "person",
}
_HANDLE_LIST_KEYS = {
    "citation_handles": "citation",
    "source_handles": "source",
    "direct_source_handles": "source",
    "inherited_source_handles": "source",
    "citation_list": "citation",
    "repository_handles": "repository",
    "note_list": "note",
    "tag_list": "tag",
    "family_list": "family",
    "parent_family_list": "family",
    "media_list": "media",
}
_REF_LIST_KEYS = {
    "event_ref_list": "event",
    "person_ref_list": "person",
    "child_ref_list": "person",
    "placeref_list": "place",
    "reporef_list": "repository",
}
_DERIVED_CONTEXT_KEYS = {
    "person": "person",
    "family": "family",
    "event": "event",
    "place": "place",
    "source": "source",
    "citation": "citation",
    "note": "note",
    "media": "media",
    "repository": "repository",
    "tag": "tag",
    "parents": "person",
    "children": "person",
    "members": "person",
    "spouses": "person",
    "places": "place",
    "known_repositories": "repository",
}


def _add_derived_handle(
    out: dict[str, set[str]], object_type: str | None, handle: Any
) -> None:
    if (
        object_type in OBJECT_PATHS
        and isinstance(handle, str)
        and handle
    ):
        out.setdefault(object_type, set()).add(handle)


def _split_record_key(
    value: Any, default_type: str | None = None
) -> tuple[str | None, str | None]:
    """Split a Gramps snapshot key (``type:handle``) when present."""

    if not isinstance(value, str) or not value:
        return None, None
    if ":" in value:
        prefix, handle = value.split(":", 1)
        if prefix in OBJECT_PATHS and handle:
            return prefix, handle
    return default_type, value


def _collect_fact_handles(
    fact: dict[str, Any], out: dict[str, set[str]]
) -> None:
    fact_key = str(fact.get("fact_key") or "")
    if fact_key.startswith("event:"):
        _add_derived_handle(out, "event", fact_key[len("event:") :])
    elif fact_key.startswith("child:"):
        parts = fact_key.split(":")
        if len(parts) >= 3:
            _add_derived_handle(out, "family", parts[1])
            _add_derived_handle(out, "person", parts[2])
    elif fact_key.startswith("parent_family:"):
        _add_derived_handle(out, "family", fact_key[len("parent_family:") :])
    elif fact_key.startswith("family:"):
        _add_derived_handle(out, "family", fact_key[len("family:") :])
    elif fact_key.startswith("association:"):
        _add_derived_handle(out, "person", fact_key[len("association:") :])
    related = fact.get("related")
    if isinstance(related, str) and related:
        fact_type = str(fact.get("fact_type") or "").strip().lower()
        related_type = {
            "person": "person",
            "family": "family",
            "event": "event",
            "place": "place",
            "media": "media",
            "source": "source",
            "citation": "citation",
            "note": "note",
            "repository": "repository",
        }.get(fact_type)
        if related_type is None:
            prefix = fact_key.split(":", 1)[0]
            if prefix in OBJECT_PATHS:
                related_type = prefix
        _add_derived_handle(out, related_type, related)


def _collect_research_log_handles(
    value: dict[str, Any], out: dict[str, set[str]]
) -> None:
    for key in ("entries", "malformed"):
        entries = value.get(key)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            _add_derived_handle(out, "note", entry.get("note_handle"))
            for origin_key in ("origin", "origins"):
                origins = entry.get(origin_key)
                if isinstance(origins, dict):
                    origins = [origins]
                if isinstance(origins, list):
                    for origin in origins:
                        if isinstance(origin, dict):
                            _add_derived_handle(
                                out,
                                origin.get("object_type"),
                                origin.get("handle"),
                            )
            for field_name, object_type in (
                ("repository", "repository"),
                ("source", "source"),
                ("citation", "citation"),
            ):
                nested = entry.get(field_name)
                if isinstance(nested, dict):
                    _add_derived_handle(
                        out, object_type, nested.get("handle")
                    )


def _collect_derived_handles(
    value: Any,
    context_type: str | None = None,
    parent_key: str | None = None,
    out: dict[str, set[str]] | None = None,
) -> dict[str, set[str]]:
    if out is None:
        out = {}
    if isinstance(value, dict):
        local_type = context_type
        class_name = value.get("_class")
        if isinstance(class_name, str) and class_name in _CLASS_TO_TYPE:
            local_type = _CLASS_TO_TYPE[class_name]
        obj_class = value.get("obj_class")
        if isinstance(obj_class, str) and obj_class in _CLASS_TO_TYPE:
            local_type = _CLASS_TO_TYPE[obj_class]
        object_class = value.get("object_class")
        if isinstance(object_class, str) and object_class in _CLASS_TO_TYPE:
            local_type = _CLASS_TO_TYPE[object_class]
        object_type = value.get("object_type")
        if isinstance(object_type, str) and object_type in OBJECT_PATHS:
            local_type = object_type
        field_type, _is_ref = _field_handle_type(
            value.get("path") or value.get("field")
        )
        if field_type is None and (
            parent_key in _HANDLE_LIST_KEYS or parent_key in _REF_LIST_KEYS
        ):
            field_type, _is_ref = _field_handle_type(parent_key)
        if field_type is not None:
            for key in _FIELD_VALUE_KEYS:
                if key in value:
                    _collect_field_value_handles(value[key], field_type, out)
        path_values = value.get("values")
        if isinstance(path_values, dict):
            for path, item in path_values.items():
                path_type, _path_is_ref = _field_handle_type(path)
                if path_type is not None:
                    _collect_field_value_handles(item, path_type, out)
        for meta_key in _META_HANDLE_KEYS:
            meta = value.get(meta_key)
            if isinstance(meta, dict):
                for target_key in meta:
                    key_type, handle = _split_record_key(
                        target_key, local_type
                    )
                    if handle:
                        _add_derived_handle(out, key_type, handle)
        for key, item in value.items():
            if key in _HANDLE_KEY_TYPES and isinstance(item, str):
                _add_derived_handle(out, _HANDLE_KEY_TYPES[key], item)
            elif key in {
                "handle",
                "obj_handle",
                "target_handle",
                "phoenix_handle",
                "titanic_handle",
                "related_handle",
                "planned_handle",
                "client_handle",
                "ref_handle",
            } and isinstance(item, str):
                if local_type:
                    _add_derived_handle(out, local_type, item)
            elif key in {"current_key", "incoming_key"} and isinstance(
                item, str
            ):
                key_type, handle = _split_record_key(item, local_type)
                if handle:
                    _add_derived_handle(out, key_type, handle)
            elif key == "dependencies" and isinstance(item, list):
                for dependency in item:
                    key_type, handle = _split_record_key(
                        dependency, local_type
                    )
                    if handle:
                        _add_derived_handle(out, key_type, handle)
            elif key in {"missing_handles", "missing"} and isinstance(
                item, dict
            ):
                for object_type, handles in item.items():
                    if isinstance(handles, list):
                        for handle in handles:
                            if isinstance(handle, str):
                                _add_derived_handle(
                                    out, object_type, handle
                                )
            elif key in _HANDLE_LIST_KEYS and isinstance(item, list):
                object_type = _HANDLE_LIST_KEYS[key]
                for handle in item:
                    if isinstance(handle, str):
                        _add_derived_handle(out, object_type, handle)
            elif key in _REF_LIST_KEYS and isinstance(item, list):
                object_type = _REF_LIST_KEYS[key]
                for entry in item:
                    if isinstance(entry, dict):
                        if isinstance(entry.get("ref"), str):
                            _add_derived_handle(
                                out, object_type, entry["ref"]
                            )
                        if isinstance(entry.get("ref_handle"), str):
                            _add_derived_handle(
                                out, object_type, entry["ref_handle"]
                            )
            elif key in {"citations", "sources", "notes", "media"} and isinstance(
                item, list
            ):
                nested_type = {
                    "citations": "citation",
                    "sources": "source",
                    "notes": "note",
                    "media": "media",
                }[key]
                _collect_derived_handles(item, nested_type, key, out)
            elif key in _DERIVED_CONTEXT_KEYS and isinstance(
                item, (dict, list)
            ):
                _collect_derived_handles(
                    item, _DERIVED_CONTEXT_KEYS[key], key, out
                )
            elif key in {
                "subject",
                "related",
                "origin",
                "origins",
                "phoenix",
                "titanic",
                "object",
                "payload",
            }:
                _collect_derived_handles(item, local_type, key, out)
            elif key == "referenced_by" and isinstance(item, dict):
                for object_type, handles in item.items():
                    if isinstance(handles, list):
                        for handle in handles:
                            if isinstance(handle, str):
                                key_type, bare = _split_record_key(
                                    handle, object_type
                                )
                                _add_derived_handle(
                                    out, key_type, bare or handle
                                )
            elif key == "facts" and isinstance(item, list):
                for fact in item:
                    if isinstance(fact, dict):
                        _collect_fact_handles(fact, out)
                        _collect_derived_handles(fact, local_type, key, out)
            elif key == "research_log" and isinstance(item, dict):
                _collect_research_log_handles(item, out)
                _collect_derived_handles(item, local_type, key, out)
            else:
                _collect_derived_handles(item, local_type, key, out)
    elif isinstance(value, list):
        for item in value:
            _collect_derived_handles(item, context_type, parent_key, out)
    return out


def _collect_derived_fact_keys(
    value: Any,
    fact_keys: set[str] | None = None,
    claim_ids: set[str] | None = None,
) -> tuple[set[str], set[str]]:
    if fact_keys is None:
        fact_keys = set()
    if claim_ids is None:
        claim_ids = set()
    if isinstance(value, dict):
        fact_key = value.get("fact_key")
        if isinstance(fact_key, str) and fact_key:
            fact_keys.add(fact_key)
        claim_id = value.get("claim_id")
        if isinstance(claim_id, str) and claim_id:
            claim_ids.add(claim_id)
        for item in value.values():
            _collect_derived_fact_keys(item, fact_keys, claim_ids)
    elif isinstance(value, list):
        for item in value:
            _collect_derived_fact_keys(item, fact_keys, claim_ids)
    return fact_keys, claim_ids


def _prune_derived_references(
    value: Any,
    fact_keys: set[str],
    claim_ids: set[str],
) -> Any:
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            if key in {
                "attached_to",
                "attached_to_direct",
                "attached_to_inherited",
            } and isinstance(item, list):
                result[key] = [
                    entry for entry in item if entry in fact_keys
                ]
                continue
            if key == "fact_keys" and isinstance(item, list):
                result[key] = [
                    entry for entry in item if entry in fact_keys
                ]
                continue
            if key == "claim_ids" and isinstance(item, list):
                result[key] = [
                    entry for entry in item if entry in claim_ids
                ]
                continue
            result[key] = _prune_derived_references(
                item, fact_keys, claim_ids
            )
        return result
    if isinstance(value, list):
        return [
            _prune_derived_references(item, fact_keys, claim_ids)
            for item in value
        ]
    return value


_FIELD_VALUE_KEYS = frozenset(
    {
        "old",
        "new",
        "current",
        "incoming",
        "base",
        "resolved_value",
        "value",
        "phoenix",
        "titanic",
        "union",
    }
)


def _field_handle_type(field: Any) -> tuple[str | None, bool]:
    """Return (object_type, is_ref_list) for a field path like note_list."""

    if not isinstance(field, str) or not field:
        return None, False
    head = field.split(".", 1)[0].split("[", 1)[0]
    if head in _HANDLE_LIST_KEYS:
        return _HANDLE_LIST_KEYS[head], False
    if head in _REF_LIST_KEYS:
        return _REF_LIST_KEYS[head], True
    if head in _SINGLE_FIELD_TYPES:
        return _SINGLE_FIELD_TYPES[head], False
    return None, False


_SINGLE_FIELD_TYPES = {
    "father_handle": "person",
    "mother_handle": "person",
    "source_handle": "source",
    "place": "place",
}
_META_HANDLE_KEYS = frozenset(
    {"current_meta", "incoming_meta", "resolved_meta"}
)


def _filter_field_value(
    value: Any,
    object_type: str,
    is_ref_list: bool,
    blocked: dict[str, set[str]],
) -> Any:
    def is_blocked(candidate: Any) -> bool:
        if not isinstance(candidate, str):
            return False
        key_type, handle = _split_record_key(candidate, object_type)
        return bool(
            handle
            and key_type
            and handle in blocked.get(key_type, set())
        )

    if isinstance(value, str):
        return None if is_blocked(value) else value
    if isinstance(value, list):
        kept = []
        for item in value:
            if is_blocked(item):
                continue
            if isinstance(item, dict) and (
                is_blocked(item.get("ref"))
                or is_blocked(item.get("ref_handle"))
            ):
                continue
            kept.append(item)
        return kept
    return value


def _collect_field_value_handles(
    value: Any, object_type: str, out: dict[str, set[str]]
) -> None:
    if isinstance(value, str):
        key_type, handle = _split_record_key(value, object_type)
        _add_derived_handle(out, key_type, handle or value)
    elif isinstance(value, list):
        for item in value:
            if isinstance(item, str):
                key_type, handle = _split_record_key(item, object_type)
                _add_derived_handle(out, key_type, handle or item)
            elif isinstance(item, dict):
                if isinstance(item.get("ref"), str):
                    key_type, handle = _split_record_key(
                        item["ref"], object_type
                    )
                    _add_derived_handle(
                        out, key_type, handle or item["ref"]
                    )
                if isinstance(item.get("ref_handle"), str):
                    key_type, handle = _split_record_key(
                        item["ref_handle"], object_type
                    )
                    _add_derived_handle(
                        out, key_type, handle or item["ref_handle"]
                    )


def _filter_unknown_handles(value: Any, blocked_union: set[str]) -> Any:
    """Drop strings matching any known-private handle from an opaque value."""

    if isinstance(value, str):
        _key_type, handle = _split_record_key(value)
        if value in blocked_union or (
            handle is not None and handle in blocked_union
        ):
            return None
        return value
    if isinstance(value, list):
        kept = []
        for item in value:
            filtered = _filter_unknown_handles(item, blocked_union)
            if filtered is None and item is not None:
                continue
            kept.append(filtered)
        return kept
    if isinstance(value, dict):
        for ref_key in ("ref", "ref_handle"):
            ref = value.get(ref_key)
            if isinstance(ref, str):
                _key_type, handle = _split_record_key(ref)
                if ref in blocked_union or (
                    handle is not None and handle in blocked_union
                ):
                    return None
        return {
            key: _filter_unknown_handles(item, blocked_union)
            for key, item in value.items()
        }
    return value


def _sanitize_resolution(
    value: dict[str, Any], blocked: dict[str, set[str]]
) -> dict[str, Any]:
    blocked_union = set().union(*blocked.values()) if blocked else set()
    result = dict(value)
    values = result.get("values")
    if isinstance(values, dict):
        cleaned: dict[str, Any] = {}
        for path, item in values.items():
            field_type, is_ref = _field_handle_type(path)
            if field_type is not None:
                cleaned[path] = _filter_field_value(
                    item, field_type, is_ref, blocked
                )
            else:
                cleaned[path] = _filter_unknown_handles(item, blocked_union)
        result["values"] = cleaned
    if "value" in result:
        field_type, is_ref = _field_handle_type(result.get("path"))
        if field_type is not None:
            result["value"] = _filter_field_value(
                result["value"], field_type, is_ref, blocked
            )
        else:
            result["value"] = _filter_unknown_handles(
                result["value"], blocked_union
            )
    return result


def _claim_has_blocked_party(
    claim: dict[str, Any], blocked: dict[str, set[str]]
) -> bool:
    subject = claim.get("subject")
    if isinstance(subject, dict):
        object_type = subject.get("object_type")
        handle = subject.get("handle")
        if (
            isinstance(object_type, str)
            and isinstance(handle, str)
            and handle in blocked.get(object_type, set())
        ):
            return True
    related = claim.get("related")
    if isinstance(related, list):
        for entry in related:
            if not isinstance(entry, dict):
                continue
            object_type = entry.get("object_type")
            handle = entry.get("handle")
            if (
                isinstance(object_type, str)
                and isinstance(handle, str)
                and handle in blocked.get(object_type, set())
            ):
                return True
    return False


def _filter_research_log_payload(
    value: dict[str, Any],
    *,
    blocked: dict[str, set[str]],
    mode: PrivacyMode,
) -> dict[str, Any]:
    def keep_entry(entry: Any) -> bool:
        if not isinstance(entry, dict):
            return False
        note_handle = entry.get("note_handle")
        if (
            isinstance(note_handle, str)
            and note_handle in blocked.get("note", set())
        ):
            return False
        if mode == "strict" and entry.get("origin_known") is False:
            return False
        for origin_key in ("origin", "origins"):
            origins = entry.get(origin_key)
            if isinstance(origins, dict):
                origins = [origins]
            if isinstance(origins, list):
                for origin in origins:
                    if not isinstance(origin, dict):
                        continue
                    object_type = origin.get("object_type")
                    handle = origin.get("handle")
                    if (
                        isinstance(object_type, str)
                        and isinstance(handle, str)
                        and handle in blocked.get(object_type, set())
                    ):
                        return False
        for field_name, object_type in (
            ("repository", "repository"),
            ("source", "source"),
            ("citation", "citation"),
        ):
            nested = entry.get(field_name)
            if isinstance(nested, dict):
                handle = nested.get("handle")
                if (
                    isinstance(handle, str)
                    and handle in blocked.get(object_type, set())
                ):
                    return False
        return True

    result = dict(value)
    entries = [
        entry for entry in value.get("entries") or [] if keep_entry(entry)
    ]
    malformed = [
        entry for entry in value.get("malformed") or [] if keep_entry(entry)
    ]
    result["entries"] = entries
    if "malformed" in result:
        result["malformed"] = malformed
    if "count" in result:
        result["count"] = len(entries)
    if "next_steps" in result:
        result["next_steps"] = [
            step
            for entry in entries
            for step in entry.get("next_steps") or []
            if isinstance(step, str) and step
        ]
    return result


def _filter_derived_facts(
    facts: list[Any],
    *,
    blocked: dict[str, set[str]],
    policy: PrivacyPolicy,
    mode: PrivacyMode,
    living_by_handle: dict[str, bool | None],
    drop_free_text: bool,
) -> list[Any]:
    kept: list[Any] = []
    for fact in facts:
        if not isinstance(fact, dict):
            continue
        fact_key = str(fact.get("fact_key") or "")
        omit = False
        if fact_key.startswith("event:"):
            handle = fact_key[len("event:") :]
            omit = handle in blocked.get("event", set())
        elif fact_key.startswith("child:"):
            parts = fact_key.split(":")
            if len(parts) >= 3:
                omit = (
                    parts[1] in blocked.get("family", set())
                    or parts[2] in blocked.get("person", set())
                )
        elif fact_key.startswith("parent_family:"):
            omit = (
                fact_key[len("parent_family:") :]
                in blocked.get("family", set())
            )
        elif fact_key.startswith("family:"):
            omit = (
                fact_key[len("family:") :] in blocked.get("family", set())
            )
        elif fact_key.startswith("media:"):
            omit = (
                fact_key[len("media:") :] in blocked.get("media", set())
            )
        elif fact_key.startswith("place:"):
            omit = (
                fact_key[len("place:") :] in blocked.get("place", set())
            )
        related_handle = fact.get("related")
        if not omit and isinstance(related_handle, str):
            omit = any(
                related_handle in handles
                for handles in blocked.values()
            )
        if omit:
            continue
        transformed = _transform_derived(
            fact,
            private_by_type=blocked,
            living_by_handle=living_by_handle,
            policy=policy,
            mode=mode,
            drop_free_text=drop_free_text,
        )
        if isinstance(transformed, _Omit):
            continue
        direct = [
            citation
            for citation in transformed.get("direct_citations") or []
            if isinstance(citation, dict)
        ]
        inherited = [
            citation
            for citation in transformed.get("inherited_citations") or []
            if isinstance(citation, dict)
        ]
        transformed["direct_citations"] = direct
        transformed["inherited_citations"] = inherited
        transformed["citations"] = [*direct, *inherited]
        transformed["direct_citation_handles"] = [
            citation.get("citation_handle")
            for citation in direct
            if isinstance(citation.get("citation_handle"), str)
        ]
        transformed["inherited_citation_handles"] = [
            citation.get("citation_handle")
            for citation in inherited
            if isinstance(citation.get("citation_handle"), str)
        ]
        transformed["citation_handles"] = [
            *transformed["direct_citation_handles"],
            *transformed["inherited_citation_handles"],
        ]
        transformed["direct_citation_count"] = len(direct)
        transformed["inherited_citation_count"] = len(inherited)
        transformed["citation_count"] = len(transformed["citations"])
        source_handles = [
            citation.get("source_handle")
            for citation in transformed["citations"]
            if isinstance(citation.get("source_handle"), str)
            and citation.get("source_handle")
        ]
        transformed["source_handles"] = list(dict.fromkeys(source_handles))
        transformed["source_count"] = len(transformed["source_handles"])
        transformed["direct_source_handles"] = [
            citation.get("source_handle")
            for citation in direct
            if isinstance(citation.get("source_handle"), str)
            and citation.get("source_handle")
        ]
        transformed["inherited_source_handles"] = [
            citation.get("source_handle")
            for citation in inherited
            if isinstance(citation.get("source_handle"), str)
            and citation.get("source_handle")
        ]
        kept.append(transformed)
    return kept


def _transform_derived(
    value: Any,
    *,
    private_by_type: dict[str, set[str]],
    living_by_handle: dict[str, bool | None],
    policy: PrivacyPolicy,
    mode: PrivacyMode,
    context_type: str | None = None,
    parent_key: str | None = None,
    drop_free_text: bool = False,
) -> Any:
    if isinstance(value, dict):
        if value.get("private") is True and not policy.include_private:
            return _Omit("private")
        class_name = value.get("_class")
        local_type = context_type
        object_type = value.get("object_type")
        if isinstance(object_type, str) and object_type in OBJECT_PATHS:
            local_type = object_type
        if isinstance(class_name, str) and class_name in _CLASS_TO_TYPE:
            local_type = _CLASS_TO_TYPE[class_name]
        obj_class = value.get("obj_class")
        if isinstance(obj_class, str) and obj_class in _CLASS_TO_TYPE:
            local_type = _CLASS_TO_TYPE[obj_class]
        object_class = value.get("object_class")
        if isinstance(object_class, str) and object_class in _CLASS_TO_TYPE:
            local_type = _CLASS_TO_TYPE[object_class]
        record_type: str | None = None
        if isinstance(class_name, str):
            record_type = _CLASS_TO_TYPE.get(class_name)
        if (
            record_type is None
            and isinstance(value.get("primary_name"), dict)
            and isinstance(value.get("handle"), str)
        ):
            record_type = "person"
        if (
            record_type is None
            and local_type in OBJECT_PATHS
            and isinstance(value.get("handle"), str)
            and parent_key
            in {
                "payload",
                "old_data",
                "new_data",
                "before",
                "after",
                "object",
                "current",
                "incoming",
                "base",
                "resolved_value",
                "value",
            }
        ):
            record_type = local_type
        if record_type is not None:
            handle = value.get("handle")
            living = (
                living_by_handle.get(handle)
                if record_type == "person" and isinstance(handle, str)
                else None
            )
            if (
                record_type == "person"
                and policy.living != "include_all"
                and mode == "strict"
                and living is None
            ):
                return _Omit("unverified_living")
            redacted = redact_record(
                value,
                record_type,
                policy,
                living=living,
                private_handles=set().union(
                    *private_by_type.values()
                )
                if private_by_type
                else set(),
            )
            if redacted is None:
                return _Omit("private")
            redacted.pop("profile", None)
            redacted.pop("backlinks", None)
            return redacted

        field_type, field_is_ref = _field_handle_type(
            value.get("path") or value.get("field")
        )
        if field_type is None and (
            parent_key in _HANDLE_LIST_KEYS or parent_key in _REF_LIST_KEYS
        ):
            field_type, field_is_ref = _field_handle_type(parent_key)
        if field_type is not None:
            value = dict(value)
            for side_key in _FIELD_VALUE_KEYS:
                if side_key in value:
                    value[side_key] = _filter_field_value(
                        value[side_key],
                        field_type,
                        field_is_ref,
                        private_by_type,
                    )

        citation_handle = value.get("citation_handle")
        if isinstance(citation_handle, str):
            if citation_handle in private_by_type.get("citation", set()):
                return _Omit("private")
            source_handle = value.get("source_handle")
            if (
                isinstance(source_handle, str)
                and source_handle in private_by_type.get("source", set())
            ):
                return _Omit("private")
        if local_type in OBJECT_PATHS:
            # Metadata rows naming a protected object are omitted whole, so
            # derived titles/summaries cannot leak the handle or its label.
            for anchor_key in (
                "handle",
                "obj_handle",
                "target_handle",
                "related_handle",
                "planned_handle",
            ):
                anchor = value.get(anchor_key)
                if (
                    isinstance(anchor, str)
                    and anchor in private_by_type.get(local_type, set())
                ):
                    return _Omit("private")

        result: dict[str, Any] = {}
        for key, item in value.items():
            if key in {"profile", "backlinks"} and not is_fully_permissive(
                policy
            ):
                continue
            if key in {
                "label",
                "relationship",
                "relationship_string",
            } and not is_fully_permissive(policy):
                continue
            if (
                key in {"narrative", "biography"}
                and drop_free_text
                and not is_fully_permissive(policy)
            ):
                continue
            if key == "note_gramps_id" and isinstance(item, str):
                note_handle = value.get("note_handle")
                if not isinstance(note_handle, str) or note_handle in (
                    private_by_type.get("note", set())
                ):
                    continue
                result[key] = item
                continue
            if key in _HANDLE_KEY_TYPES and isinstance(item, str):
                object_type = _HANDLE_KEY_TYPES[key]
                if item in private_by_type.get(str(object_type), set()):
                    continue
                result[key] = item
                continue
            if key in {
                "handle",
                "obj_handle",
                "target_handle",
                "phoenix_handle",
                "titanic_handle",
                "related_handle",
                "planned_handle",
                "client_handle",
                "ref_handle",
            } and isinstance(item, str):
                object_type = (
                    value.get("object_type")
                    if value.get("object_type") in OBJECT_PATHS
                    else local_type
                )
                if (
                    object_type
                    and item in private_by_type.get(str(object_type), set())
                ):
                    continue
                result[key] = item
                continue
            if key in _HANDLE_LIST_KEYS and isinstance(item, list):
                object_type = _HANDLE_LIST_KEYS[key]
                result[key] = [
                    handle
                    for handle in item
                    if not (
                        isinstance(handle, str)
                        and handle in private_by_type.get(str(object_type), set())
                    )
                ]
                continue
            if key in _REF_LIST_KEYS and isinstance(item, list):
                object_type = _REF_LIST_KEYS[key]
                filtered_entries = []
                for entry in item:
                    if (
                        isinstance(entry, dict)
                        and (
                            (
                                isinstance(entry.get("ref"), str)
                                and entry["ref"]
                                in private_by_type.get(
                                    str(object_type), set()
                                )
                            )
                            or (
                                isinstance(entry.get("ref_handle"), str)
                                and entry["ref_handle"]
                                in private_by_type.get(
                                    str(object_type), set()
                                )
                            )
                        )
                    ):
                        continue
                    transformed = _transform_derived(
                        entry,
                        private_by_type=private_by_type,
                        living_by_handle=living_by_handle,
                        policy=policy,
                        mode=mode,
                        context_type=local_type,
                        parent_key=key,
                        drop_free_text=drop_free_text,
                    )
                    if not isinstance(transformed, _Omit):
                        filtered_entries.append(transformed)
                result[key] = filtered_entries
                continue
            if key in _DERIVED_CONTEXT_KEYS and isinstance(
                item, (dict, list)
            ):
                transformed = _transform_derived(
                    item,
                    private_by_type=private_by_type,
                    living_by_handle=living_by_handle,
                    policy=policy,
                    mode=mode,
                    context_type=_DERIVED_CONTEXT_KEYS[key],
                    parent_key=key,
                    drop_free_text=drop_free_text,
                )
                if not isinstance(transformed, _Omit):
                    result[key] = transformed
                continue
            if key in {"citations", "sources", "notes", "media"} and isinstance(
                item, list
            ):
                nested_type = {
                    "citations": "citation",
                    "sources": "source",
                    "notes": "note",
                    "media": "media",
                }[key]
                transformed_items = [
                    _transform_derived(
                        entry,
                        private_by_type=private_by_type,
                        living_by_handle=living_by_handle,
                        policy=policy,
                        mode=mode,
                        context_type=nested_type,
                        parent_key=key,
                        drop_free_text=drop_free_text,
                    )
                    for entry in item
                ]
                result[key] = [
                    entry
                    for entry in transformed_items
                    if not isinstance(entry, _Omit)
                ]
                continue
            if key in {"related", "origins"} and isinstance(item, list):
                transformed_items = []
                for entry in item:
                    if isinstance(entry, dict):
                        object_type = entry.get("object_type")
                        handle = entry.get("handle")
                        if (
                            isinstance(object_type, str)
                            and isinstance(handle, str)
                            and handle
                            in private_by_type.get(str(object_type), set())
                        ):
                            continue
                    transformed = _transform_derived(
                        entry,
                        private_by_type=private_by_type,
                        living_by_handle=living_by_handle,
                        policy=policy,
                        mode=mode,
                        context_type=None,
                        parent_key=key,
                        drop_free_text=drop_free_text,
                    )
                    if not isinstance(transformed, _Omit):
                        transformed_items.append(transformed)
                result[key] = transformed_items
                continue
            if key in {"resolution", "merge_plan"} and isinstance(item, dict):
                cleaned_item = _sanitize_resolution(item, private_by_type)
                transformed = _transform_derived(
                    cleaned_item,
                    private_by_type=private_by_type,
                    living_by_handle=living_by_handle,
                    policy=policy,
                    mode=mode,
                    context_type=local_type,
                    parent_key=key,
                    drop_free_text=drop_free_text,
                )
                if not isinstance(transformed, _Omit):
                    result[key] = transformed
                continue
            if key in {"current_key", "incoming_key"} and isinstance(item, str):
                key_type, handle = _split_record_key(item, local_type)
                if (
                    key_type
                    and handle
                    and handle in private_by_type.get(key_type, set())
                ):
                    continue
                result[key] = item
                continue
            if key == "dependencies" and isinstance(item, list):
                kept_dependencies = []
                for dependency in item:
                    key_type, handle = _split_record_key(
                        dependency, local_type
                    )
                    if (
                        key_type
                        and handle
                        and handle in private_by_type.get(key_type, set())
                    ):
                        continue
                    kept_dependencies.append(dependency)
                result[key] = kept_dependencies
                continue
            if key in {"missing_handles", "missing"} and isinstance(
                item, dict
            ):
                filtered_missing: dict[str, Any] = {}
                for object_type, handles in item.items():
                    if isinstance(handles, list):
                        filtered_missing[object_type] = [
                            handle
                            for handle in handles
                            if not (
                                isinstance(handle, str)
                                and handle
                                in private_by_type.get(str(object_type), set())
                            )
                        ]
                    else:
                        filtered_missing[object_type] = handles
                result[key] = filtered_missing
                continue
            if key in _META_HANDLE_KEYS and isinstance(item, dict):
                filtered_meta: dict[str, Any] = {}
                for target_key, meta_value in item.items():
                    key_type, handle = _split_record_key(
                        target_key, local_type
                    )
                    if (
                        key_type
                        and handle
                        and handle
                        in private_by_type.get(key_type, set())
                    ):
                        continue
                    filtered_meta[target_key] = _transform_derived(
                        meta_value,
                        private_by_type=private_by_type,
                        living_by_handle=living_by_handle,
                        policy=policy,
                        mode=mode,
                        context_type=local_type,
                        parent_key=key,
                        drop_free_text=drop_free_text,
                    )
                result[key] = {
                    target: meta
                    for target, meta in filtered_meta.items()
                    if not isinstance(meta, _Omit)
                }
                continue
            if key == "conflicts" and isinstance(item, list):
                conflict_items = []
                for entry in item:
                    if not isinstance(entry, dict):
                        conflict_items.append(entry)
                        continue
                    transformed = _transform_derived(
                        entry,
                        private_by_type=private_by_type,
                        living_by_handle=living_by_handle,
                        policy=policy,
                        mode=mode,
                        context_type=local_type,
                        parent_key=key,
                        drop_free_text=drop_free_text,
                    )
                    if isinstance(transformed, _Omit):
                        continue
                    if not is_fully_permissive(policy):
                        transformed.pop("description", None)
                        transformed.pop("message", None)
                    conflict_items.append(transformed)
                result[key] = conflict_items
                continue
            if key == "referenced_by" and isinstance(item, dict):
                filtered_refs: dict[str, Any] = {}
                for object_type, handles in item.items():
                    if isinstance(handles, list):
                        kept_refs = []
                        for handle in handles:
                            if not isinstance(handle, str):
                                continue
                            key_type, bare = _split_record_key(
                                handle, object_type
                            )
                            if (
                                key_type
                                and bare
                                and bare
                                in private_by_type.get(key_type, set())
                            ):
                                continue
                            kept_refs.append(handle)
                        filtered_refs[object_type] = kept_refs
                    else:
                        filtered_refs[object_type] = handles
                result[key] = filtered_refs
                continue
            if key == "facts" and isinstance(item, list):
                result[key] = _filter_derived_facts(
                    item,
                    blocked=private_by_type,
                    policy=policy,
                    mode=mode,
                    living_by_handle=living_by_handle,
                    drop_free_text=drop_free_text,
                )
                continue
            if key == "research_log" and isinstance(item, dict):
                result[key] = _filter_research_log_payload(
                    item,
                    blocked=private_by_type,
                    mode=mode,
                )
                continue
            if key == "claims" and isinstance(item, list):
                claims = []
                for claim in item:
                    if isinstance(claim, dict) and _claim_has_blocked_party(
                        claim, private_by_type
                    ):
                        continue
                    transformed = _transform_derived(
                        claim,
                        private_by_type=private_by_type,
                        living_by_handle=living_by_handle,
                        policy=policy,
                        mode=mode,
                        context_type=None,
                        parent_key=key,
                        drop_free_text=drop_free_text,
                    )
                    if not isinstance(transformed, _Omit):
                        claims.append(transformed)
                result[key] = claims
                continue
            transformed = _transform_derived(
                item,
                private_by_type=private_by_type,
                living_by_handle=living_by_handle,
                policy=policy,
                mode=mode,
                context_type=local_type,
                parent_key=key,
                drop_free_text=drop_free_text,
            )
            if not isinstance(transformed, _Omit):
                result[key] = transformed
        return result
    if isinstance(value, list):
        transformed_items = [
            _transform_derived(
                item,
                private_by_type=private_by_type,
                living_by_handle=living_by_handle,
                policy=policy,
                mode=mode,
                context_type=context_type,
                parent_key=parent_key,
                drop_free_text=drop_free_text,
            )
            for item in value
        ]
        return [
            item for item in transformed_items if not isinstance(item, _Omit)
        ]
    return value


async def resolve_derived_blocks(
    ctx: Context,
    value: Any,
    *,
    mode: PrivacyMode,
    policy: PrivacyPolicy,
    budget: LookupBudget,
    envelope: dict[str, Any],
    object_type: str | None = None,
) -> tuple[dict[str, set[str]], dict[str, bool | None]]:
    """Resolve private/living handles referenced by a derived payload."""

    handles = _collect_derived_handles(value, object_type)
    blocked: dict[str, set[str]] = {}
    if not policy.include_private:
        for object_type, handles_for_type in handles.items():
            private, complete = await resolve_handles_private(
                ctx, object_type, handles_for_type, budget
            )
            if private:
                blocked.setdefault(object_type, set()).update(private)
            if not complete:
                envelope["complete"] = False
    living_by_handle: dict[str, bool | None] = {}
    person_handles = handles.get("person", set())
    if person_handles and policy.living != "include_all":
        living_by_handle, complete = await resolve_living_budgeted(
            ctx, person_handles, policy, budget
        )
        if not complete:
            envelope["complete"] = False
        for handle, living in living_by_handle.items():
            if living is None:
                if mode == "strict":
                    blocked.setdefault("person", set()).add(handle)
                elif policy.living == "exclude_all":
                    blocked.setdefault("person", set()).add(handle)
            elif living and policy.living not in {
                "include_all",
                "full_name_only",
            }:
                blocked.setdefault("person", set()).add(handle)
    return blocked, living_by_handle


async def sanitize_derived_structure(
    ctx: Context,
    value: Any,
    *,
    mode: PrivacyMode,
    policy: PrivacyPolicy,
    budget: LookupBudget,
    envelope: dict[str, Any],
    object_type: str | None = None,
    drop_free_text: bool = False,
) -> Any:
    """Remove private handles/records from derived evidence-like payloads."""

    blocked, living_by_handle = await resolve_derived_blocks(
        ctx,
        value,
        mode=mode,
        policy=policy,
        budget=budget,
        envelope=envelope,
        object_type=object_type,
    )
    transformed = _transform_derived(
        value,
        private_by_type=blocked,
        living_by_handle=living_by_handle,
        policy=policy,
        mode=mode,
        context_type=object_type,
        drop_free_text=drop_free_text,
    )
    if isinstance(transformed, _Omit):
        return None
    fact_keys, claim_ids = _collect_derived_fact_keys(transformed)
    return _prune_derived_references(transformed, fact_keys, claim_ids)


class EvidenceResearchAdapter(PrivacyAdapter):
    async def pre(
        self,
        invocation: GuardInvocation,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> tuple[tuple[Any, ...], dict[str, Any]]:
        if (
            invocation.mode in ENFORCED_MODES
            and invocation.tool_name in _RESEARCH_POLICY_TOOLS
        ):
            requested = kwargs.get("policy")
            base = PrivacyPolicy() if requested is None else requested
            policy, warnings = clamp_policy(invocation.server.policy, base)
            kwargs = dict(kwargs)
            kwargs["policy"] = policy
            invocation.envelope["warnings"].extend(warnings)
        invocation.state["kwargs"] = dict(kwargs)
        return args, kwargs

    async def post(
        self,
        invocation: GuardInvocation,
        result: Any,
    ) -> Any:
        if invocation.mode == "warn":
            await redact_payload(
                invocation.ctx,
                result,
                mode="warn",
                policy=invocation.policy,
                budget=invocation.budget,
                envelope=invocation.envelope,
            )
            invocation.envelope["warnings"].append(
                "Derived evidence was not re-filtered in warn mode."
            )
            return result
        if invocation.mode not in ENFORCED_MODES:
            return result

        tool = invocation.tool_name
        if tool in {
            "gramps_get_person_evidence",
            "gramps_get_proof_summary",
            "gramps_find_evidence_conflicts",
            "gramps_get_fact_evidence",
        }:
            return await self._filter_evidence_tool(invocation, result)
        if tool in {"gramps_get_research_log", "gramps_list_research_logs"}:
            return await self._filter_research_log_tool(invocation, result)
        return await sanitize_derived_structure(
            invocation.ctx,
            result,
            mode=invocation.mode,
            policy=invocation.policy,
            budget=invocation.budget,
            envelope=invocation.envelope,
            drop_free_text=True,
        )

    async def _filtered_bundle(
        self, invocation: GuardInvocation
    ) -> dict[str, Any] | None:
        from . import evidence

        kwargs = invocation.state.get("kwargs", {})
        tool = invocation.tool_name
        handle = kwargs.get("handle")
        if not isinstance(handle, str) or not handle:
            return None
        if tool in {
            "gramps_get_person_evidence",
            "gramps_get_proof_summary",
            "gramps_find_evidence_conflicts",
        }:
            raw = await evidence._person_bundle(
                invocation.ctx,
                handle,
                include_family=bool(kwargs.get("include_family", True)),
                include_notes=bool(kwargs.get("include_notes", True)),
                include_media=bool(kwargs.get("include_media", False)),
                max_citations=int(kwargs.get("max_citations", 100)),
                include_inherited=bool(
                    kwargs.get("include_inherited", False)
                ),
                budget=invocation.budget,
            )
        elif tool == "gramps_get_fact_evidence":
            object_type = kwargs.get("object_type")
            max_citations = int(kwargs.get("max_citations", 100))
            include_inherited = bool(
                kwargs.get("include_inherited", False)
            )
            if object_type == "person":
                raw = await evidence._person_bundle(
                    invocation.ctx,
                    handle,
                    include_family=True,
                    include_notes=False,
                    include_media=True,
                    max_citations=max_citations,
                    include_inherited=include_inherited,
                    budget=invocation.budget,
                )
            elif object_type == "family":
                raw = await evidence._family_bundle(
                    invocation.ctx,
                    handle,
                    max_citations=max_citations,
                    include_inherited=include_inherited,
                    budget=invocation.budget,
                )
            elif object_type == "event":
                raw = await evidence._event_bundle(
                    invocation.ctx,
                    handle,
                    max_citations=max_citations,
                    include_inherited=include_inherited,
                    budget=invocation.budget,
                )
            elif object_type == "place":
                raw = await evidence._place_bundle(
                    invocation.ctx,
                    handle,
                    max_citations=max_citations,
                    include_inherited=include_inherited,
                    budget=invocation.budget,
                )
            else:
                return None
        else:
            return None
        return await evidence.filter_bundle_for_server_privacy(
            invocation.ctx,
            raw,
            invocation.policy,
            include_family=bool(kwargs.get("include_family", True)),
            strict=invocation.mode == "strict",
            budget=invocation.budget,
        )

    async def _filter_evidence_tool(
        self, invocation: GuardInvocation, result: Any
    ) -> Any:
        from . import evidence

        tool = invocation.tool_name
        kwargs = invocation.state.get("kwargs", {})
        if tool == "gramps_get_fact_evidence" and kwargs.get(
            "object_type"
        ) != "person":
            anchor_type = str(kwargs.get("object_type") or "")
            handle = kwargs.get("handle")
            anchor = (
                await fetch_record_budgeted(
                    invocation.ctx,
                    anchor_type,
                    handle,
                    invocation.budget,
                )
                if isinstance(handle, str)
                else None
            )
            if anchor is None or (
                not invocation.policy.include_private
                and anchor.get("private") is True
            ):
                if invocation.mode == "strict":
                    raise ToolError(
                        "Privacy policy does not allow this evidence anchor."
                    )
                return {
                    "object_type": anchor_type,
                    "handle": None,
                    "object": {},
                    "fact_key": kwargs.get("fact_key"),
                    "count": 0,
                    "facts": [],
                    "citations": [],
                    "sources": [],
                    "missing_handles": {},
                    "truncated": False,
                    "omitted": True,
                }
            return await sanitize_derived_structure(
                invocation.ctx,
                result,
                mode=invocation.mode,
                policy=invocation.policy,
                budget=invocation.budget,
                envelope=invocation.envelope,
                object_type=anchor_type,
                drop_free_text=True,
            )

        try:
            filtered = await self._filtered_bundle(invocation)
        except Exception:
            # Budget/deadline exhaustion must yield a safe partial result,
            # not an unbounded retry or a raw payload.
            invocation.envelope["complete"] = False
            invocation.envelope["warnings"].append(
                "Evidence bundle retrieval hit the privacy lookup budget; "
                "falling back to structural filtering."
            )
            filtered = None
        if filtered is None:
            return await sanitize_derived_structure(
                invocation.ctx,
                result,
                mode=invocation.mode,
                policy=invocation.policy,
                budget=invocation.budget,
                envelope=invocation.envelope,
                drop_free_text=True,
            )

        if tool == "gramps_get_person_evidence":
            projected = {
                "person": filtered.get("person_summary") or {},
                "facts": filtered.get("facts") or [],
                "citations": filtered.get("citations") or [],
                "sources": filtered.get("sources") or [],
                "notes": filtered.get("notes") or [],
                "media": filtered.get("media") or [],
                "totals": {
                    "facts": len(filtered.get("facts") or []),
                    "citations": len(filtered.get("citations") or []),
                    "sources": len(filtered.get("sources") or []),
                    "notes": len(filtered.get("notes") or []),
                    "media": len(filtered.get("media") or []),
                },
                "missing_handles": filtered.get("missing", {}),
                "truncated": bool(filtered.get("truncated")),
            }
            return await sanitize_derived_structure(
                invocation.ctx,
                projected,
                mode=invocation.mode,
                policy=invocation.policy,
                budget=invocation.budget,
                envelope=invocation.envelope,
                object_type="person",
                drop_free_text=False,
            )

        if tool == "gramps_get_fact_evidence":
            facts = evidence._filter_facts(
                filtered.get("facts") or [], kwargs.get("fact_key")
            )
            facts, citations, sources = evidence._filter_fact_evidence(
                facts,
                filtered.get("citation_map") or {},
                filtered.get("sources") or [],
            )
            projected = {
                "object_type": "person",
                "handle": kwargs.get("handle"),
                "object": filtered.get("person_summary") or {},
                "fact_key": kwargs.get("fact_key"),
                "count": len(facts),
                "facts": facts,
                "citations": citations,
                "sources": sources,
                "missing_handles": filtered.get("missing", {}),
                "truncated": bool(filtered.get("truncated")),
            }
            return await sanitize_derived_structure(
                invocation.ctx,
                projected,
                mode=invocation.mode,
                policy=invocation.policy,
                budget=invocation.budget,
                envelope=invocation.envelope,
                object_type="person",
                drop_free_text=False,
            )

        if tool == "gramps_find_evidence_conflicts":
            conflicts = evidence._conflicts_for_group(
                filtered.get("event_infos") or [],
                evidence.PERSON_CONFLICT_TYPES,
                scope="person",
                family_handle=None,
                citation_map=filtered.get("citation_map") or {},
                tolerance_days=int(kwargs.get("date_tolerance_days", 0)),
                include_inherited=bool(
                    kwargs.get("include_inherited", False)
                ),
            )
            if kwargs.get("include_family", True):
                for family in filtered.get("families") or []:
                    family_handle = family.get("handle")
                    if not isinstance(family_handle, str):
                        continue
                    infos = [
                        info
                        for info in filtered.get("family_event_infos") or []
                        if info.get("family_handle") == family_handle
                    ]
                    conflicts.extend(
                        evidence._conflicts_for_group(
                            infos,
                            evidence.FAMILY_CONFLICT_TYPES,
                            scope="family",
                            family_handle=family_handle,
                            citation_map=filtered.get("citation_map") or {},
                            tolerance_days=int(
                                kwargs.get("date_tolerance_days", 0)
                            ),
                            include_inherited=bool(
                                kwargs.get("include_inherited", False)
                            ),
                        )
                    )
            projected = {
                "handle": kwargs.get("handle"),
                "count": len(conflicts),
                "conflicts": conflicts,
                "missing_handles": filtered.get("missing", {}),
                "place_data_complete": all(
                    info.get("place_complete", True)
                    for info in [
                        *(filtered.get("event_infos") or []),
                        *(filtered.get("family_event_infos") or []),
                    ]
                ),
                "truncated": bool(filtered.get("truncated")),
            }
            return await sanitize_derived_structure(
                invocation.ctx,
                projected,
                mode=invocation.mode,
                policy=invocation.policy,
                budget=invocation.budget,
                envelope=invocation.envelope,
                object_type="person",
                drop_free_text=False,
            )

        if tool == "gramps_get_proof_summary":
            proof = await evidence._build_proof_summary(
                invocation.ctx,
                filtered,
                include_family=bool(kwargs.get("include_family", True)),
                include_inherited=bool(
                    kwargs.get("include_inherited", False)
                ),
                include_research_log=False,
                living=filtered.get("living"),
            )
            if isinstance(result, dict) and isinstance(
                result.get("research_log"), dict
            ):
                proof["research_log"] = await sanitize_derived_structure(
                    invocation.ctx,
                    result["research_log"],
                    mode=invocation.mode,
                    policy=invocation.policy,
                    budget=invocation.budget,
                    envelope=invocation.envelope,
                    drop_free_text=False,
                )
            return await sanitize_derived_structure(
                invocation.ctx,
                proof,
                mode=invocation.mode,
                policy=invocation.policy,
                budget=invocation.budget,
                envelope=invocation.envelope,
                object_type="person",
                drop_free_text=True,
            )
        return result

    async def _filter_research_log_tool(
        self, invocation: GuardInvocation, result: Any
    ) -> Any:
        tool = invocation.tool_name
        kwargs = invocation.state.get("kwargs", {})
        if tool == "gramps_get_research_log":
            object_type = str(kwargs.get("object_type") or "")
            handle = kwargs.get("handle")
            anchor = (
                await fetch_record_budgeted(
                    invocation.ctx,
                    object_type,
                    handle,
                    invocation.budget,
                )
                if isinstance(handle, str)
                else None
            )
            allowed = anchor is not None and not (
                not invocation.policy.include_private
                and anchor.get("private") is True
            )
            if allowed and object_type == "person":
                if invocation.policy.living != "include_all":
                    living_map, complete = await resolve_living_budgeted(
                        invocation.ctx,
                        [handle],
                        invocation.policy,
                        invocation.budget,
                    )
                    if not complete:
                        invocation.envelope["complete"] = False
                    living = living_map.get(handle)
                    if invocation.mode == "strict" and living is None:
                        allowed = False
                    elif (
                        invocation.policy.living == "exclude_all"
                        and living is not False
                    ):
                        allowed = False
            if not allowed:
                if invocation.mode == "strict":
                    raise ToolError(
                        "Privacy policy does not allow this research log."
                    )
                return {
                    "object_type": object_type,
                    "handle": None,
                    "count": 0,
                    "entries": [],
                    "malformed": [],
                    "notes_scanned": 0,
                    "missing_handles": {},
                    "truncated": False,
                    "omitted": True,
                }
        if not isinstance(result, dict):
            return result
        # Research-log tools return entries at the top level; wrap them so
        # the research-log filter (note, origins, cited records) applies.
        wrapped = {"research_log": result}
        sanitized = await sanitize_derived_structure(
            invocation.ctx,
            wrapped,
            mode=invocation.mode,
            policy=invocation.policy,
            budget=invocation.budget,
            envelope=invocation.envelope,
            object_type=kwargs.get("object_type"),
            drop_free_text=False,
        )
        if not isinstance(sanitized, dict):
            return None
        filtered = sanitized.get("research_log")
        if not isinstance(filtered, dict):
            return None
        if "total" in filtered and isinstance(filtered.get("entries"), list):
            filtered["total"] = len(filtered["entries"])
        return filtered


class SemanticAdapter(PrivacyAdapter):
    async def pre(
        self,
        invocation: GuardInvocation,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> tuple[tuple[Any, ...], dict[str, Any]]:
        if invocation.mode in ENFORCED_MODES:
            from . import semantic as semantic_module

            invocation.state["semantic_privacy_token"] = (
                semantic_module._PRIVACY_MODE_OVERRIDE.set(invocation.mode)
            )
            settings_obj = _settings_from_context(invocation.ctx)
            if settings_obj is not None and bool(
                getattr(settings_obj, "semantic_include_private", False)
            ):
                invocation.envelope["warnings"].append(
                    "Semantic private-row inclusion was disabled by server "
                    "privacy mode."
                )
        return args, kwargs

    def rollback(self, invocation: GuardInvocation) -> None:
        token = invocation.state.pop("semantic_privacy_token", None)
        if token is not None:
            from . import semantic as semantic_module

            semantic_module._PRIVACY_MODE_OVERRIDE.reset(token)

    async def post(
        self,
        invocation: GuardInvocation,
        result: Any,
    ) -> Any:
        self.rollback(invocation)
        if invocation.mode == "warn":
            invocation.envelope["warnings"].append(
                "Semantic results were not re-filtered in warn mode."
            )
            return result
        if invocation.tool_name != "gramps_semantic_search":
            return result
        if not isinstance(result, dict) or not isinstance(
            result.get("results"), list
        ):
            return result
        if is_fully_permissive(invocation.policy):
            return result

        from . import semantic as semantic_module

        terms = semantic_module._tokenize(str(result.get("query") or ""))
        hits = [
            item for item in result["results"] if isinstance(item, dict)
        ]
        by_type: dict[str, list[dict[str, Any]]] = {}
        for item in hits:
            object_type = item.get("object_type")
            handle = item.get("handle")
            if (
                isinstance(object_type, str)
                and object_type in OBJECT_PATHS
                and isinstance(handle, str)
                and handle
            ):
                by_type.setdefault(object_type, []).append(item)
            else:
                invocation.envelope["complete"] = False

        redacted_by_handle: dict[str, dict[str, Any]] = {}
        for object_type, type_hits in by_type.items():
            records: list[dict[str, Any]] = []
            for item in type_hits:
                record = await fetch_record_budgeted(
                    invocation.ctx,
                    object_type,
                    str(item.get("handle")),
                    invocation.budget,
                )
                if record is None:
                    invocation.envelope["complete"] = False
                    continue
                records.append(record)
            local_envelope = new_privacy_envelope(
                invocation.mode,
                invocation.policy,
                enforced=True,
            )
            redacted = await redact_payload(
                invocation.ctx,
                records,
                mode=invocation.mode,
                policy=invocation.policy,
                budget=invocation.budget,
                object_type=object_type,
                envelope=local_envelope,
            )
            _merge_envelope(invocation.envelope, local_envelope)
            for record in redacted.value or []:
                if isinstance(record, dict) and isinstance(
                    record.get("handle"), str
                ):
                    redacted_by_handle[record["handle"]] = record

        kept: list[dict[str, Any]] = []
        for item in hits:
            handle = item.get("handle")
            object_type = item.get("object_type")
            record = (
                redacted_by_handle.get(handle)
                if isinstance(handle, str)
                else None
            )
            if record is None:
                invocation.envelope["records_omitted"] += 1
                continue
            title, body, citations, extra = semantic_module._document_parts(
                str(object_type), record
            )
            updated = dict(item)
            updated["gramps_id"] = record.get("gramps_id")
            updated["title"] = semantic_module._truncate(title, 500)
            updated["snippet"] = semantic_module._snippet(body, terms)
            updated["private"] = bool(record.get("private"))
            updated["citations"] = citations
            updated["extra"] = extra
            kept.append(updated)
        result["results"] = kept
        result["count"] = len(kept)
        return result


def _settings_from_context(ctx: Context) -> Any:
    try:
        return ctx.request_context.lifespan_context.get("settings")
    except Exception:
        return None


class MonitoringAdapter(PrivacyAdapter):
    async def pre(
        self,
        invocation: GuardInvocation,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> tuple[tuple[Any, ...], dict[str, Any]]:
        if (
            invocation.mode in ENFORCED_MODES
            and invocation.tool_name in _MONITORING_POLICY_TOOLS
        ):
            requested = kwargs.get("policy")
            if not (
                invocation.tool_name == "gramps_update_change_subscription"
                and requested is None
            ):
                # Updating a subscription without a policy must preserve the
                # stored policy; only clamp when the caller supplied one.
                base = PrivacyPolicy() if requested is None else requested
                policy, warnings = clamp_policy(
                    invocation.server.policy, base
                )
                kwargs = dict(kwargs)
                kwargs["policy"] = policy.model_dump()
                invocation.envelope["warnings"].extend(warnings)
        invocation.state["kwargs"] = dict(kwargs)
        return args, kwargs

    async def post(
        self,
        invocation: GuardInvocation,
        result: Any,
    ) -> Any:
        if invocation.mode == "warn":
            invocation.envelope["warnings"].append(
                "Monitoring payloads were not re-filtered in warn mode."
            )
            return result
        if invocation.mode not in ENFORCED_MODES:
            return result
        if invocation.tool_name in {
            "gramps_poll_changes",
            "gramps_read_change_events",
            "gramps_poll_change_subscription",
        }:
            events = result.get("events") if isinstance(result, dict) else None
            if isinstance(events, list):
                kept = []
                for event in events:
                    safe = await self._filter_event(invocation, event)
                    if safe is not None:
                        kept.append(safe)
                result["events"] = kept
                result["count"] = len(kept)
        elif invocation.tool_name == "gramps_list_change_deliveries":
            deliveries = (
                result.get("deliveries") if isinstance(result, dict) else None
            )
            if isinstance(deliveries, list):
                for delivery in deliveries:
                    if isinstance(delivery, dict) and isinstance(
                        delivery.get("payload"), (dict, list)
                    ):
                        redacted = await redact_payload(
                            invocation.ctx,
                            delivery["payload"],
                            mode=invocation.mode,
                            policy=invocation.policy,
                            budget=invocation.budget,
                            envelope=invocation.envelope,
                        )
                        delivery["payload"] = redacted.value
        return result

    async def _filter_event(
        self,
        invocation: GuardInvocation,
        event: Any,
    ) -> Any:
        if not isinstance(event, dict):
            return event
        object_type = event.get("object_type")
        if not isinstance(object_type, str):
            ref = event.get("object")
            object_type = (
                ref.get("type")
                if isinstance(ref, dict)
                and isinstance(ref.get("type"), str)
                else None
            )
        local_envelope = new_privacy_envelope(
            invocation.mode,
            invocation.policy,
            enforced=invocation.mode in ENFORCED_MODES,
        )
        payload = event.get("payload")
        if isinstance(payload, (dict, list)):
            redacted = await redact_payload(
                invocation.ctx,
                payload,
                mode=invocation.mode,
                policy=invocation.policy,
                budget=invocation.budget,
                object_type=object_type,
                envelope=local_envelope,
            )
            if invocation.mode == "strict" and redacted.root_omitted:
                return None
            event["payload"] = redacted.value
        for key in ("object", "task", "review", "research_log"):
            value = event.get(key)
            if not isinstance(value, (dict, list)):
                continue
            sanitized = await sanitize_derived_structure(
                invocation.ctx,
                value,
                mode=invocation.mode,
                policy=invocation.policy,
                budget=invocation.budget,
                envelope=local_envelope,
                object_type=object_type,
                drop_free_text=False,
            )
            if sanitized is None:
                if invocation.mode == "strict":
                    return None
                event[key] = None
            else:
                event[key] = sanitized
        _merge_envelope(invocation.envelope, local_envelope)
        if invocation.mode == "strict" and (
            local_envelope.get("records_omitted")
            or not local_envelope.get("complete", True)
        ):
            return None
        return event


class DiffAdapter(PrivacyAdapter):
    async def pre(
        self,
        invocation: GuardInvocation,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> tuple[tuple[Any, ...], dict[str, Any]]:
        if invocation.mode in ENFORCED_MODES:
            if invocation.tool_name in _DIFF_COMPARE_TOOLS:
                requested = kwargs.get("privacy")
                base = (
                    {
                        "include_private": False,
                        "living": "full_name_only",
                        "years_after_death": 0,
                    }
                    if requested is None
                    else requested
                )
                policy, warnings = clamp_policy(
                    invocation.server.policy, base
                )
                kwargs = dict(kwargs)
                kwargs["privacy"] = policy.model_dump()
                invocation.envelope["warnings"].extend(warnings)
            elif invocation.tool_name in _DIFF_SESSION_TOOLS:
                base = None
                try:
                    from .diff_tools import (
                        _load_working,
                        _policy_for,
                        _store,
                    )

                    session_id = kwargs.get("session_id")
                    if not isinstance(session_id, str):
                        raise TypeError("session_id is required")
                    session = _load_working(
                        _store(invocation.ctx), session_id
                    )
                    base = _policy_for(session, kwargs.get("privacy"))
                except Exception:
                    requested = kwargs.get("privacy")
                    base = (
                        {
                            "include_private": False,
                            "living": "full_name_only",
                            "years_after_death": 0,
                        }
                        if requested is None
                        else requested
                    )
                policy, warnings = clamp_policy(
                    invocation.server.policy, base
                )
                kwargs = dict(kwargs)
                kwargs["privacy"] = policy.model_dump()
                invocation.envelope["warnings"].extend(warnings)
        return args, kwargs

    async def post(
        self,
        invocation: GuardInvocation,
        result: Any,
    ) -> Any:
        if invocation.mode == "warn":
            invocation.envelope["warnings"].append(
                "Diff payloads were not re-verified in warn mode."
            )
            return result
        if invocation.mode not in ENFORCED_MODES:
            return result
        if not isinstance(result, dict):
            return result
        if invocation.tool_name == "gramps_get_diff_session":
            changes = result.get("changes")
            if isinstance(changes, list):
                kept = []
                for change in changes:
                    sanitized = await self._sanitize_change(
                        invocation, change
                    )
                    if sanitized is None:
                        invocation.envelope["records_omitted"] += 1
                        invocation.envelope["complete"] = False
                        continue
                    kept.append(sanitized)
                result["changes"] = kept
            conflicts = result.get("conflicts")
            if isinstance(conflicts, list):
                sanitized_conflicts = []
                for conflict in conflicts:
                    sanitized_conflict = await sanitize_derived_structure(
                        invocation.ctx,
                        conflict,
                        mode=invocation.mode,
                        policy=invocation.policy,
                        budget=invocation.budget,
                        envelope=invocation.envelope,
                        drop_free_text=False,
                    )
                    if sanitized_conflict is not None:
                        sanitized_conflicts.append(sanitized_conflict)
                result["conflicts"] = sanitized_conflicts
            session = result.get("session")
            if isinstance(session, dict):
                result["session"] = await sanitize_derived_structure(
                    invocation.ctx,
                    session,
                    mode=invocation.mode,
                    policy=invocation.policy,
                    budget=invocation.budget,
                    envelope=invocation.envelope,
                    drop_free_text=False,
                )
        elif invocation.tool_name == "gramps_get_diff_change":
            sanitized = await self._sanitize_change(invocation, result)
            if sanitized is None:
                if invocation.mode == "strict":
                    raise ToolError(
                        "Privacy mode could not verify this diff change."
                    )
                invocation.envelope["records_omitted"] += 1
                invocation.envelope["complete"] = False
                return {
                    "id": result.get("id"),
                    "omitted": True,
                    "privacy_omitted": True,
                }
            result = sanitized
        else:
            result = await sanitize_derived_structure(
                invocation.ctx,
                result,
                mode=invocation.mode,
                policy=invocation.policy,
                budget=invocation.budget,
                envelope=invocation.envelope,
                drop_free_text=False,
            )
        if not is_fully_permissive(invocation.policy):
            # Compare/select diagnostics can contain raw incoming keys that
            # cannot be verified against the effective policy.
            result.pop("warnings", None)
            result.pop("missing_dependencies", None)
            if isinstance(result.get("session"), dict):
                result["session"].pop("warnings", None)
                result["session"].pop("missing_dependencies", None)
        return result

    async def _sanitize_change(
        self,
        invocation: GuardInvocation,
        change: Any,
    ) -> dict[str, Any] | None:
        if not isinstance(change, dict):
            return None
        object_type = change.get("object_type")
        if not isinstance(object_type, str):
            object_type = None
        result = dict(change)

        payload = result.get("payload")
        payload_omitted = False
        if isinstance(payload, dict):
            local_envelope = new_privacy_envelope(
                invocation.mode,
                invocation.policy,
                enforced=invocation.mode in ENFORCED_MODES,
            )
            redacted = await redact_payload(
                invocation.ctx,
                payload,
                mode=invocation.mode,
                policy=invocation.policy,
                budget=invocation.budget,
                object_type=object_type,
                root_is_record=True,
                envelope=local_envelope,
            )
            _merge_envelope(invocation.envelope, local_envelope)
            if redacted.root_omitted:
                result["payload"] = None
                result["redacted"] = True
                payload_omitted = True
            else:
                result["payload"] = redacted.value
        if invocation.mode == "strict" and payload_omitted:
            return None

        sanitized = await sanitize_derived_structure(
            invocation.ctx,
            result,
            mode=invocation.mode,
            policy=invocation.policy,
            budget=invocation.budget,
            envelope=invocation.envelope,
            object_type=object_type,
            drop_free_text=False,
        )
        if not isinstance(sanitized, dict):
            return None
        result = sanitized

        impact = result.get("impact")
        if isinstance(impact, dict) and isinstance(
            impact.get("referenced_by"), dict
        ):
            counts = {
                key: len(value)
                for key, value in impact["referenced_by"].items()
                if isinstance(value, list)
            }
            impact["counts"] = counts
            impact["total"] = sum(counts.values())

        if invocation.mode == "strict":
            blocked, living = await resolve_derived_blocks(
                invocation.ctx,
                result,
                mode=invocation.mode,
                policy=invocation.policy,
                budget=invocation.budget,
                envelope=invocation.envelope,
                object_type=object_type,
            )
            private_handles = (
                set().union(*blocked.values()) if blocked else set()
            )
            payload = result.get("payload")
            if isinstance(payload, dict):
                violations = verify_payload(
                    payload,
                    policy=invocation.policy,
                    living_by_handle=living,
                    private_handles=private_handles,
                    object_type=object_type,
                    root_is_record=True,
                )
                if violations:
                    return None
            violations = verify_payload(
                result,
                policy=invocation.policy,
                living_by_handle=living,
                private_handles=private_handles,
                object_type=object_type,
                record_payload_keys=frozenset(
                    {
                        "payload",
                        "current",
                        "incoming",
                        "base",
                        "resolved_value",
                        "value",
                        "old",
                        "new",
                        "object",
                        "phoenix",
                        "titanic",
                        "result_preview",
                    }
                ),
            )
            if violations:
                return None
        return result


class ReviewAdapter(PrivacyAdapter):
    async def post(
        self,
        invocation: GuardInvocation,
        result: Any,
    ) -> Any:
        if invocation.mode == "warn":
            await redact_payload(
                invocation.ctx,
                result,
                mode="warn",
                policy=invocation.policy,
                budget=invocation.budget,
                envelope=invocation.envelope,
            )
            invocation.envelope["warnings"].append(
                "Transaction, proposal, and write-batch handles were not "
                "privacy-checked in warn mode."
            )
            return result
        if invocation.mode not in ENFORCED_MODES:
            return result
        if not isinstance(result, dict):
            return result

        if invocation.tool_name == "gramps_get_object_history":
            object_type = result.get("object_type")
            handle = result.get("handle")
            if isinstance(object_type, str) and isinstance(handle, str):
                allowed = await _anchor_allowed(
                    invocation, object_type, handle
                )
                if not allowed:
                    if invocation.mode == "strict":
                        raise ToolError(
                            "Privacy policy does not allow this object "
                            "history."
                        )
                    return {
                        "object_type": object_type,
                        "handle": None,
                        "count": 0,
                        "total": 0,
                        "items": [],
                        "omitted": True,
                        "privacy_omitted": True,
                    }

        object_type = result.get("object_type")
        if not isinstance(object_type, str):
            object_type = None

        if invocation.tool_name == "gramps_get_proposal":
            anchor_handle = result.get("handle")
            data = result.get("data")
            if isinstance(data, dict):
                result["data"] = await self._redact_container(
                    invocation, data, object_type, anchor_handle
                )
            preview = result.get("preview")
            if isinstance(preview, dict):
                preview_object = preview.get("object")
                if isinstance(preview_object, dict):
                    preview["object"] = await self._redact_container(
                        invocation, preview_object, object_type, anchor_handle
                    )

        return await sanitize_derived_structure(
            invocation.ctx,
            result,
            mode=invocation.mode,
            policy=invocation.policy,
            budget=invocation.budget,
            envelope=invocation.envelope,
            object_type=object_type,
            drop_free_text=False,
        )

    async def _redact_container(
        self,
        invocation: GuardInvocation,
        value: dict[str, Any],
        object_type: str | None,
        anchor_handle: Any = None,
    ) -> Any:
        if object_type not in OBJECT_PATHS:
            # Without a known record type the container cannot be safely
            # interpreted; fall back to handle-level sanitization only.
            return value
        local_envelope = new_privacy_envelope(
            invocation.mode,
            invocation.policy,
            enforced=invocation.mode in ENFORCED_MODES,
        )
        added_handle = False
        working = value
        if "handle" not in value and isinstance(anchor_handle, str):
            # Partial update data has no handle; borrow the proposal's
            # target so living status is resolved for the right person.
            working = {**value, "handle": anchor_handle}
            added_handle = True
        redacted = await redact_payload(
            invocation.ctx,
            working,
            mode=invocation.mode,
            policy=invocation.policy,
            budget=invocation.budget,
            object_type=object_type,
            root_is_record=True,
            envelope=local_envelope,
        )
        _merge_envelope(invocation.envelope, local_envelope)
        if redacted.root_omitted:
            return {}
        output = redacted.value
        if added_handle and isinstance(output, dict):
            output.pop("handle", None)
        return output


class MergeAdapter(PrivacyAdapter):
    async def pre(
        self,
        invocation: GuardInvocation,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> tuple[tuple[Any, ...], dict[str, Any]]:
        if invocation.mode not in ENFORCED_MODES:
            return args, kwargs
        if is_fully_permissive(invocation.policy):
            return args, kwargs
        object_type = kwargs.get("object_type")
        if not isinstance(object_type, str) or object_type not in OBJECT_PATHS:
            raise ToolError("A valid merge object_type is required.")
        handles: list[tuple[str, str]] = []
        for key in ("phoenix_handle", "titanic_handle"):
            handle = kwargs.get(key)
            if isinstance(handle, str) and handle:
                handles.append((object_type, handle))
        for key in ("phoenix_father_handle", "phoenix_mother_handle"):
            handle = kwargs.get(key)
            if isinstance(handle, str) and handle:
                handles.append(("person", handle))
        for record_type, handle in handles:
            if not await _merge_handle_allowed(
                invocation, record_type, handle
            ):
                raise ToolError(
                    "Privacy policy refuses a merge plan involving protected "
                    "records."
                )
            if (
                record_type == "person"
                and invocation.policy.living != "include_all"
            ):
                invocation.state.setdefault("merge_living", {})[handle] = False
        return args, kwargs

    async def post(
        self,
        invocation: GuardInvocation,
        result: Any,
    ) -> Any:
        if invocation.mode == "warn":
            invocation.envelope["warnings"].append(
                "Merge inputs were not prechecked in warn mode."
            )
            return result
        if invocation.mode not in ENFORCED_MODES:
            return result
        if not isinstance(result, dict):
            return result
        object_type = result.get("object_type")
        if not isinstance(object_type, str):
            object_type = None

        preview = result.get("result_preview")
        if isinstance(preview, dict):
            redacted = await redact_payload(
                invocation.ctx,
                preview,
                mode=invocation.mode,
                policy=invocation.policy,
                budget=invocation.budget,
                object_type=object_type,
                record_payload_keys=frozenset({"object"}),
                envelope=invocation.envelope,
            )
            if redacted.root_omitted:
                if invocation.mode == "strict":
                    raise ToolError(
                        "Privacy policy does not allow this merge preview."
                    )
                result["result_preview"] = {}
            else:
                result["result_preview"] = redacted.value

        sanitized = await sanitize_derived_structure(
            invocation.ctx,
            result,
            mode=invocation.mode,
            policy=invocation.policy,
            budget=invocation.budget,
            envelope=invocation.envelope,
            object_type=object_type,
            drop_free_text=False,
        )
        if isinstance(sanitized, dict):
            result = sanitized
        if not is_fully_permissive(invocation.policy):
            result.pop("warnings", None)
        if invocation.mode == "strict":
            blocked, living = await resolve_derived_blocks(
                invocation.ctx,
                result,
                mode=invocation.mode,
                policy=invocation.policy,
                budget=invocation.budget,
                envelope=invocation.envelope,
                object_type=object_type,
            )
            private_handles = (
                set().union(*blocked.values()) if blocked else set()
            )
            violations = verify_payload(
                result,
                policy=invocation.policy,
                living_by_handle=living,
                private_handles=private_handles,
                object_type=object_type,
                record_payload_keys=frozenset(
                    {
                        "result_preview",
                        "object",
                        "phoenix",
                        "titanic",
                        "current",
                        "incoming",
                        "base",
                        "resolved_value",
                        "value",
                    }
                ),
            )
            if violations:
                raise ToolError(
                    "Privacy verification failed for the merge plan; "
                    "refusing to return it."
                )
        return result


async def _merge_handle_allowed(
    invocation: GuardInvocation,
    object_type: str,
    handle: str,
) -> bool:
    if not invocation.budget.spend():
        return False
    try:
        record = await _await_with_budget(
            invocation.budget,
            client(invocation.ctx).get_json(
                f"/api/{OBJECT_PATHS[object_type]}/{quote(handle, safe='')}",
                params={"keys": "handle,private", "strip": "true"},
            ),
        )
    except Exception:
        return False
    if not isinstance(record, dict):
        return False
    if not invocation.policy.include_private and record.get("private") is True:
        return False
    if object_type == "person" and invocation.policy.living != "include_all":
        living, complete = await resolve_living_budgeted(
            invocation.ctx, [handle], invocation.policy, invocation.budget
        )
        if not complete:
            invocation.envelope["complete"] = False
        if living.get(handle) is not False:
            return False
    return True


class PrivacyNativeAdapter(PrivacyAdapter):
    """Clamp policy for the existing privacy-specific tools."""

    async def pre(
        self,
        invocation: GuardInvocation,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> tuple[tuple[Any, ...], dict[str, Any]]:
        if (
            invocation.mode in ENFORCED_MODES
            and invocation.tool_name in _PRIVACY_NATIVE_POLICY_TOOLS
        ):
            requested = kwargs.get("policy")
            base = PrivacyPolicy() if requested is None else requested
            policy, warnings = clamp_policy(invocation.server.policy, base)
            kwargs = dict(kwargs)
            kwargs["policy"] = policy
            invocation.envelope["warnings"].extend(warnings)
        return args, kwargs

    async def post(
        self,
        invocation: GuardInvocation,
        result: Any,
    ) -> Any:
        if invocation.mode == "warn":
            invocation.envelope["warnings"].append(
                "Privacy-tool policy was not clamped in warn mode."
            )
            return result
        if invocation.mode not in ENFORCED_MODES:
            return result
        if invocation.mode == "strict":
            result = await self._strict_filter(invocation, result)
        if isinstance(result, dict) and not is_fully_permissive(
            invocation.policy
        ):
            task = result.get("task")
            if isinstance(task, dict):
                task_id = task.get("id") or task.get("task_id")
                if isinstance(task_id, str) and task_id:
                    invocation.runtime.mark_safe("task", task_id)
            for filename in _find_values(result, {"filename", "file_name"}):
                invocation.runtime.mark_safe("file", filename)
        return result

    async def _strict_filter(
        self, invocation: GuardInvocation, result: Any
    ) -> Any:
        if not isinstance(result, dict):
            return result
        tool = invocation.tool_name
        if tool == "gramps_get_privacy_summary":
            if result.get("private_record") or result.get("excluded"):
                raise ToolError(
                    "Strict privacy mode refuses this record summary."
                )
            if (
                result.get("object_type") == "person"
                and invocation.policy.living != "include_all"
                and result.get("living") is None
            ):
                raise ToolError(
                    "Strict privacy mode could not verify living status."
                )
            return result
        if tool == "gramps_get_redacted_records":
            if invocation.policy.living == "include_all":
                return result
            items = result.get("items")
            if not isinstance(items, list):
                return result
            object_type = result.get("object_type")
            handles: list[str] = []
            for item in items:
                if isinstance(item, dict) and (
                    object_type == "person"
                    or item.get("_class") == "Person"
                ):
                    handle = item.get("handle")
                    if isinstance(handle, str):
                        handles.append(handle)
            living_map, complete = await resolve_living_budgeted(
                invocation.ctx, handles, invocation.policy, invocation.budget
            )
            if not complete:
                invocation.envelope["complete"] = False
            kept = []
            dropped = 0
            for item in items:
                if isinstance(item, dict) and (
                    object_type == "person"
                    or item.get("_class") == "Person"
                ):
                    handle = item.get("handle")
                    if (
                        isinstance(handle, str)
                        and living_map.get(handle) is None
                    ):
                        dropped += 1
                        continue
                kept.append(item)
            if dropped:
                result["items"] = kept
                result["count"] = len(kept)
                result["omitted"] = int(result.get("omitted", 0)) + dropped
                result["unknown_living"] = int(
                    result.get("unknown_living", 0)
                ) + dropped
                invocation.envelope["complete"] = False
            return result
        if tool == "gramps_preview_redaction":
            if invocation.policy.living == "include_all":
                return result
            items = result.get("items")
            if not isinstance(items, list):
                return result
            preview_handles: list[str] = []
            for entry in items:
                if (
                    isinstance(entry, dict)
                    and entry.get("object_type") == "person"
                    and isinstance(entry.get("record"), dict)
                ):
                    handle = entry["record"].get("handle")
                    if isinstance(handle, str):
                        preview_handles.append(handle)
            living_map, complete = await resolve_living_budgeted(
                invocation.ctx,
                preview_handles,
                invocation.policy,
                invocation.budget,
            )
            if not complete:
                invocation.envelope["complete"] = False
            kept = []
            dropped_by_type: dict[str, int] = {}
            for entry in items:
                if (
                    isinstance(entry, dict)
                    and entry.get("object_type") == "person"
                    and isinstance(entry.get("record"), dict)
                ):
                    handle = entry["record"].get("handle")
                    if (
                        isinstance(handle, str)
                        and living_map.get(handle) is None
                    ):
                        dropped_by_type["person"] = (
                            dropped_by_type.get("person", 0) + 1
                        )
                        continue
                kept.append(entry)
            dropped = sum(dropped_by_type.values())
            if dropped:
                result["items"] = kept
                result["count"] = len(kept)
                result["omitted"] = int(result.get("omitted", 0)) + dropped
                result["unknown_living"] = int(
                    result.get("unknown_living", 0)
                ) + dropped
                counts = result.get("counts")
                if isinstance(counts, dict):
                    for object_type, count in dropped_by_type.items():
                        type_counts = counts.get(object_type)
                        if isinstance(type_counts, dict):
                            type_counts["omitted"] = (
                                int(type_counts.get("omitted", 0)) + count
                            )
                            type_counts["included"] = max(
                                int(type_counts.get("included", 0)) - count,
                                0,
                            )
                invocation.envelope["complete"] = False
            return result
        return result


async def _protected_surnames(
    ctx: Context,
    policy: PrivacyPolicy,
    budget: LookupBudget,
) -> tuple[set[str], bool]:
    """Return surnames belonging to private or living-restricted people."""

    protected: set[str] = set()
    if is_fully_permissive(policy):
        return protected, True
    people: list[dict[str, Any]] = []
    complete = True
    page = 1
    while True:
        if not budget.spend():
            complete = False
            break
        try:
            payload = await _await_with_budget(
                budget,
                client(ctx).get_list(
                    "/api/people/",
                    params={
                        "keys": (
                            "handle,private,primary_name,alternate_names"
                        ),
                        "page": page,
                        "pagesize": 100,
                        "strip": "true",
                    },
                ),
            )
        except Exception:
            complete = False
            break
        items = (
            (payload or {}).get("items") or []
            if isinstance(payload, dict)
            else []
        )
        people.extend(item for item in items if isinstance(item, dict))
        total = (
            (payload or {}).get("total")
            if isinstance(payload, dict)
            else None
        )
        if len(items) < 100:
            break
        if isinstance(total, int) and page * 100 >= total:
            break
        page += 1

    needs_living = policy.living in {
        "exclude_all",
        "initials",
        "replace_complete_name",
    }
    living_by_handle: dict[str, bool | None] = {}
    if needs_living:
        handles = [
            handle
            for person in people
            if not (
                not policy.include_private
                and person.get("private") is True
            )
            for handle in [person.get("handle")]
            if isinstance(handle, str) and handle
        ]
        if handles:
            living_by_handle, living_complete = await resolve_living_budgeted(
                ctx, handles, policy, budget
            )
            if not living_complete:
                complete = False

    for person in people:
        private = (
            not policy.include_private and person.get("private") is True
        )
        person_handle = person.get("handle")
        living = (
            living_by_handle.get(person_handle)
            if isinstance(person_handle, str)
            else None
        )
        living_restricted = needs_living and living is not False
        if not private and not living_restricted:
            continue
        for key in ("primary_name", "alternate_names"):
            names = person.get(key)
            if isinstance(names, dict):
                names = [names]
            if not isinstance(names, list):
                continue
            for name in names:
                if not isinstance(name, dict):
                    continue
                for surname in name.get("surname_list") or []:
                    if isinstance(surname, dict) and isinstance(
                        surname.get("surname"), str
                    ):
                        protected.add(surname["surname"])
    return protected, complete


def _filter_surnames(value: Any, protected: set[str]) -> Any:
    if isinstance(value, str):
        return None if value in protected else value
    if isinstance(value, list):
        filtered = []
        for item in value:
            if isinstance(item, str) and item in protected:
                continue
            if isinstance(item, dict):
                surname = item.get("surname") or item.get("name")
                if isinstance(surname, str) and surname in protected:
                    continue
            filtered.append(item)
        return filtered
    if isinstance(value, dict):
        surname = value.get("surname") or value.get("name")
        if isinstance(surname, str) and surname in protected:
            return None
        return {
            key: item
            for key, item in value.items()
            if key not in protected
        }
    return value


class MetadataAdapter(PrivacyAdapter):
    async def pre(
        self,
        invocation: GuardInvocation,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> tuple[tuple[Any, ...], dict[str, Any]]:
        invocation.state["kwargs"] = dict(kwargs)
        return args, kwargs

    async def post(
        self,
        invocation: GuardInvocation,
        result: Any,
    ) -> Any:
        if invocation.tool_name == "gramps_get_capabilities":
            if isinstance(result, dict):
                result["privacy"] = invocation.server.describe()
                invocation.state["privacy_attached"] = True
            return result
        if invocation.mode == "warn":
            invocation.envelope["warnings"].append(
                "Metadata was not sanitized in warn mode."
            )
            return result
        if invocation.mode not in ENFORCED_MODES:
            return result
        if invocation.tool_name == "gramps_get_living":
            handle = result.get("handle") if isinstance(result, dict) else None
            if isinstance(handle, str) and handle:
                allowed = await _anchor_allowed(
                    invocation, "person", handle
                )
                if not allowed:
                    if invocation.mode == "strict":
                        raise ToolError(
                            "Privacy policy does not allow this living "
                            "estimate."
                        )
                    return {
                        "handle": None,
                        "omitted": True,
                        "privacy_omitted": True,
                    }
        if not is_fully_permissive(invocation.policy):
            if invocation.tool_name == "gramps_get_metadata" and isinstance(
                result, dict
            ):
                if result.get("surnames"):
                    protected, complete = await _protected_surnames(
                        invocation.ctx,
                        invocation.policy,
                        invocation.budget,
                    )
                    if not complete:
                        result.pop("surnames", None)
                    else:
                        result["surnames"] = _filter_surnames(
                            result["surnames"], protected
                        )
            elif invocation.tool_name == "gramps_get_name_groups":
                protected, complete = await _protected_surnames(
                    invocation.ctx,
                    invocation.policy,
                    invocation.budget,
                )
                if not complete:
                    if isinstance(result, dict):
                        result.pop("name_groups", None)
                elif isinstance(result, dict):
                    result["name_groups"] = _filter_surnames(
                        result.get("name_groups"), protected
                    )
            return _strip_default_person(result)
        return result


def _strip_default_person(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: _strip_default_person(item)
            for key, item in value.items()
            if key not in {"default_person", "default_person_handle"}
        }
    if isinstance(value, list):
        return [_strip_default_person(item) for item in value]
    return value


ADAPTERS: dict[str, PrivacyAdapter] = {
    STRATEGY_RECORD_TREE: RecordTreeAdapter(),
    STRATEGY_PROJECTION: ProjectionAdapter(),
    STRATEGY_RELATIONSHIP: RelationshipAdapter(),
    STRATEGY_SOURCE_ENFORCED: SourceEnforcedAdapter(),
    STRATEGY_OPAQUE_TASK: OpaqueTaskAdapter(),
    STRATEGY_MEDIA_DNA: MediaDnaAdapter(),
    STRATEGY_EVIDENCE_RESEARCH: EvidenceResearchAdapter(),
    STRATEGY_SEMANTIC: SemanticAdapter(),
    STRATEGY_MONITORING: MonitoringAdapter(),
    STRATEGY_DIFF: DiffAdapter(),
    STRATEGY_REVIEW: ReviewAdapter(),
    STRATEGY_MERGE: MergeAdapter(),
    STRATEGY_METADATA: MetadataAdapter(),
    STRATEGY_PRIVACY_NATIVE: PrivacyNativeAdapter(),
}


def _resolve_runtime(
    ctx: Context | None,
    explicit: ServerPrivacy | PrivacyRuntime | None,
) -> PrivacyRuntime:
    if isinstance(explicit, PrivacyRuntime):
        return explicit
    if isinstance(explicit, ServerPrivacy):
        return PrivacyRuntime(explicit)
    lifespan: Mapping[str, Any] = {}
    if ctx is not None:
        try:
            lifespan = ctx.request_context.lifespan_context
        except Exception:
            lifespan = {}
    runtime = lifespan.get("privacy_runtime")
    if isinstance(runtime, PrivacyRuntime):
        return runtime
    server = lifespan.get("privacy")
    if isinstance(server, ServerPrivacy):
        return PrivacyRuntime(server)
    settings_obj = lifespan.get("settings")
    if settings_obj is not None:
        return PrivacyRuntime(ServerPrivacy.from_settings(settings_obj))
    return PrivacyRuntime(ServerPrivacy.from_env())


class PrivacyLeakError(ValueError):
    """Raised when an AI prompt/output violates privacy or grounding rules."""


_AI_DROP = object()
_AI_PRIVATE_PLACEHOLDER = "[Private]"
_AI_LIVING_PLACEHOLDER = LIVING_NAME
_AI_NAME_KEYS = frozenset(
    {
        "name",
        "first_name",
        "given_name",
        "surname",
        "title",
        "primary_name",
        "alternate_names",
    }
)
_AI_HANDLE_KEYS = frozenset(
    {
        "handle",
        "subject_handle",
        "person_handle",
        "left_handle",
        "right_handle",
        "source_handle",
        "repository_handle",
        "event_handle",
        "family_handle",
        "note_handle",
        "media_handle",
        "place_handle",
        "child_handle",
        "father_handle",
        "mother_handle",
    }
)
_AI_HANDLE_LIST_KEYS = frozenset(
    {
        "handles",
        "evidence_handles",
        "related_handles",
        "source_handles",
        "fact_handles",
        "event_handles",
        "family_handles",
        "note_handles",
        "media_handles",
        "place_handles",
        "repository_handles",
        "child_handles",
    }
)
_AI_CITATION_KEYS = frozenset({"citation_handle"})
_AI_CITATION_LIST_KEYS = frozenset({"citation_handles"})
_AI_REFERENCE_KEYS = frozenset(
    {
        "handle",
        "gramps_id",
        "citation_list",
        "note_list",
        "media_list",
        "parent_family_list",
        "family_list",
    }
)


def _ai_is_handle_key(key: str | None) -> bool:
    if not key:
        return False
    lowered = key.casefold()
    return (
        lowered in _AI_REFERENCE_KEYS
        or lowered.endswith("_handle")
        or lowered.endswith("_handles")
    )


def _ai_replace_markers(text: str, markers: Sequence[str]) -> tuple[str, bool]:
    replaced = text
    found = False
    for marker in markers:
        if not marker:
            continue
        if marker.casefold() in replaced.casefold():
            found = True
            # Case-insensitive replacement without regex escaping surprises.
            pattern = re.compile(re.escape(marker), re.IGNORECASE)
            replaced = pattern.sub(_AI_PRIVATE_PLACEHOLDER, replaced)
    return replaced, found


def guard_ai_prompt(
    payload: Any,
    *,
    policy: PrivacyPolicy | Mapping[str, Any] | None = None,
    private_handles: Iterable[str] = (),
    living_handles: Iterable[str] = (),
    private_markers: Sequence[str] = (),
) -> tuple[Any, dict[str, Any]]:
    """Return a privacy-filtered copy of an AI prompt payload.

    Records marked ``private`` are dropped unless the policy includes private
    data.  Records explicitly identified as private or living are dropped or
    name-redacted according to ``policy``.  Configured markers are replaced in
    free text.  The returned report records omissions/redactions so callers
    can surface warnings without exposing the removed values.
    """

    resolved = _coerce_policy(policy)
    private = {str(item) for item in private_handles if item}
    living = {str(item) for item in living_handles if item}
    markers = tuple(str(item) for item in private_markers if item)
    report: dict[str, Any] = {
        "omitted_handles": [],
        "redacted_handles": [],
        "markers_replaced": 0,
        "warnings": [],
    }

    def note(bucket: str, handle: str) -> None:
        values = report[bucket]
        if handle not in values:
            values.append(handle)

    def walk(value: Any, *, key: str | None = None) -> Any:
        if isinstance(value, dict):
            handle = value.get("handle")
            handle = handle if isinstance(handle, str) and handle else None
            is_private = value.get("private") is True
            if is_private and not resolved.include_private:
                if handle:
                    note("omitted_handles", handle)
                return _AI_DROP
            if handle and handle in private and not resolved.include_private:
                note("omitted_handles", handle)
                return _AI_DROP
            living_restricted = bool(
                handle and handle in living and resolved.living != "include_all"
            )
            if living_restricted and resolved.living == "exclude_all":
                if handle is not None:
                    note("omitted_handles", handle)
                return _AI_DROP
            cleaned: dict[str, Any] = {}
            for child_key, child_value in value.items():
                child = walk(child_value, key=str(child_key))
                if child is _AI_DROP:
                    continue
                cleaned[child_key] = child
            if living_restricted:
                if handle is not None:
                    note("redacted_handles", handle)
                for name_key in _AI_NAME_KEYS:
                    if name_key in cleaned:
                        cleaned[name_key] = _redact_ai_names(
                            cleaned[name_key], resolved.living
                        )
            return cleaned
        if isinstance(value, list):
            items = []
            for child_value in value:
                child = walk(child_value, key=key)
                if child is not _AI_DROP:
                    items.append(child)
            return items
        if isinstance(value, str) and markers:
            if _ai_is_handle_key(key):
                return value
            replaced, found = _ai_replace_markers(value, markers)
            if found:
                report["markers_replaced"] += 1
                return replaced
        return value

    sanitized = walk(payload)
    if sanitized is _AI_DROP:
        sanitized = {}
    if report["omitted_handles"] or report["redacted_handles"]:
        report["warnings"].append(
            "Private or living records were removed or redacted before the "
            "AI provider call."
        )
    return sanitized, report


def _redact_ai_names(value: Any, mode: str) -> Any:
    if mode == "include_all":
        return value
    if isinstance(value, dict):
        return {
            key: _redact_ai_names(item, mode)
            for key, item in value.items()
            if key not in {"citation_list", "note_list", "media_list"}
        }
    if isinstance(value, list):
        return [_redact_ai_names(item, mode) for item in value]
    if isinstance(value, str):
        if mode == "full_name_only":
            return value
        if mode == "last_name_only":
            return _AI_LIVING_PLACEHOLDER
        if mode == "initials":
            parts = [part[:1] + "." for part in value.split() if part]
            return " ".join(parts) or _AI_LIVING_PLACEHOLDER
        return _AI_LIVING_PLACEHOLDER
    return value


def _ai_output_citations(value: Mapping[str, Any]) -> list[str]:
    citations: list[str] = []
    for key in ("citation_handles", "citations"):
        raw = value.get(key)
        if isinstance(raw, list):
            for item in raw:
                if isinstance(item, str) and item:
                    citations.append(item)
                elif isinstance(item, dict):
                    handle = item.get("citation_handle") or item.get("handle")
                    if isinstance(handle, str) and handle:
                        citations.append(handle)
    return citations


def guard_ai_output(
    payload: Any,
    *,
    allowed_handles: Iterable[str] = (),
    allowed_citations: Iterable[str] = (),
    private_markers: Sequence[str] = (),
    require_citations: bool = True,
) -> dict[str, Any]:
    """Validate handles/citations in provider output.

    Raises :class:`PrivacyLeakError` on unknown handles, unknown citations,
    missing claim citations, or private markers.  Returns a small report when
    the payload is accepted.
    """

    handles = {str(item) for item in allowed_handles if item}
    citations = {str(item) for item in allowed_citations if item}
    markers = tuple(str(item) for item in private_markers if item)
    violations: list[str] = []
    seen_handles: set[str] = set()
    seen_citations: set[str] = set()

    def check_handle(handle: str, path: str) -> None:
        seen_handles.add(handle)
        if handle not in handles:
            violations.append(f"{path}: unknown handle {handle!r}")

    def check_citation(handle: str, path: str) -> None:
        seen_citations.add(handle)
        if handle not in citations:
            violations.append(f"{path}: unknown citation {handle!r}")

    def walk(value: Any, path: str, *, key: str | None = None) -> None:
        if isinstance(value, dict):
            is_claim = "claim_id" in value or (
                "kind" in value and isinstance(value.get("text"), str)
            )
            if is_claim and require_citations:
                claim_citations = _ai_output_citations(value)
                if not claim_citations:
                    violations.append(f"{path}: claim has no citations")
            for child_key, child_value in value.items():
                child_path = f"{path}.{child_key}"
                if child_key in _AI_CITATION_KEYS and isinstance(child_value, str):
                    check_citation(child_value, child_path)
                elif child_key in _AI_CITATION_LIST_KEYS and isinstance(
                    child_value, list
                ):
                    for index, item in enumerate(child_value):
                        if isinstance(item, str):
                            check_citation(item, f"{child_path}[{index}]")
                elif child_key in _AI_HANDLE_KEYS and isinstance(child_value, str):
                    check_handle(child_value, child_path)
                elif child_key in _AI_HANDLE_LIST_KEYS and isinstance(
                    child_value, list
                ):
                    for index, item in enumerate(child_value):
                        if isinstance(item, str):
                            check_handle(item, f"{child_path}[{index}]")
                elif child_key == "citations" and isinstance(child_value, list):
                    for index, item in enumerate(child_value):
                        if isinstance(item, str):
                            check_citation(item, f"{child_path}[{index}]")
                        elif isinstance(item, dict):
                            citation_handle = item.get(
                                "citation_handle"
                            ) or item.get("handle")
                            if isinstance(citation_handle, str):
                                check_citation(
                                    citation_handle, f"{child_path}[{index}]"
                                )
                            source_handle = item.get("source_handle")
                            if isinstance(source_handle, str):
                                check_handle(
                                    source_handle,
                                    f"{child_path}[{index}].source_handle",
                                )
                walk(child_value, child_path, key=child_key)
            return
        if isinstance(value, list):
            for index, item in enumerate(value):
                walk(item, f"{path}[{index}]", key=key)
            return
        if isinstance(value, str) and markers:
            if _ai_is_handle_key(key):
                return
            for marker in markers:
                if marker and marker.casefold() in value.casefold():
                    violations.append(f"{path}: private marker present")
                    break

    walk(payload, "$")
    if violations:
        raise PrivacyLeakError("; ".join(violations[:10]))
    return {
        "handles": sorted(seen_handles),
        "citations": sorted(seen_citations),
        "warnings": [],
    }


def privacy_guard(
    func: Any = None,
    *,
    tool_name: str | None = None,
    server: ServerPrivacy | PrivacyRuntime | None = None,
) -> Any:
    """Wrap a tool function with server-wide privacy enforcement.

    Intended registration order is ``tool_errors(privacy_guard(func))`` so
    strict-mode ``ToolError`` failures retain existing telemetry and error
    behavior.  ``off`` calls the wrapped function directly with no response
    copying, no envelope, and no additional API calls.
    """

    def decorate(
        inner: Callable[..., Any],
    ) -> Callable[..., Any]:
        name = tool_name or inner.__name__

        @wraps(inner)
        async def guarded(*args: Any, **kwargs: Any) -> Any:
            ctx = args[0] if args else kwargs.get("ctx")
            if ctx is None:
                runtime = _resolve_runtime(None, server)
                if runtime.server.mode == "off":
                    return await inner(*args, **kwargs)
                raise ToolError("Privacy guard requires a tool context.")
            runtime = _resolve_runtime(ctx, server)
            mode = runtime.server.mode_for(name)
            if mode == "off":
                return await inner(*args, **kwargs)

            strategy = strategy_for(name)
            if strategy is None:
                raise ToolError(
                    f"No privacy strategy is registered for tool {name!r}."
                )
            adapter = ADAPTERS[strategy]
            policy_warnings: list[str]
            if mode == "warn":
                # Warn is observation-only: analyze against the configured
                # server policy but never clamp tool behavior.
                policy, policy_warnings = runtime.server.policy, []
            else:
                policy, policy_warnings = runtime.server.policy_for(name)
            budget = LookupBudget(
                limit=runtime.server.max_lookups,
                timeout=runtime.server.timeout,
                max_concurrency=runtime.server.max_concurrency,
            )
            envelope = new_privacy_envelope(
                mode, policy, enforced=mode in ENFORCED_MODES
            )
            envelope["warnings"].extend(policy_warnings)
            invocation = GuardInvocation(
                ctx=ctx,
                tool_name=name,
                strategy=strategy,
                mode=mode,
                policy=policy,
                server=runtime.server,
                runtime=runtime,
                budget=budget,
                envelope=envelope,
            )
            started = time.monotonic()
            outcome = "allowed"
            try:
                call_args, call_kwargs = await adapter.pre(
                    invocation, args, kwargs
                )
                effective_policy = call_kwargs.get(
                    "policy", call_kwargs.get("privacy")
                )
                if isinstance(effective_policy, PrivacyPolicy):
                    envelope["policy"] = effective_policy.model_dump()
                elif isinstance(effective_policy, dict):
                    envelope["policy"] = dict(effective_policy)
                result = await inner(*call_args, **call_kwargs)
                result = await adapter.post(invocation, result)
                if not invocation.state.get("privacy_attached"):
                    result = _attach_privacy(result, envelope)
                if mode == "warn":
                    outcome = "warned"
                elif envelope.get("records_omitted") or envelope.get(
                    "records_redacted"
                ):
                    outcome = "redacted"
                if not envelope.get("complete", True):
                    outcome = "incomplete"
                return result
            except ToolError:
                outcome = "blocked"
                raise
            except Exception:
                outcome = "error"
                raise
            finally:
                adapter.rollback(invocation)
                audit_path = runtime.server.audit_log
                if audit_path is not None:
                    try:
                        from .shared import identity_mode, tenant_paths
                        from .tenancy import audit_identity

                        if identity_mode(invocation.ctx) != "local":
                            audit_path = tenant_paths(
                                invocation.ctx
                            ).privacy_audit_log
                        if audit_path is None:
                            raise ValueError("privacy audit path unavailable")
                        attribution = audit_identity(invocation.ctx)
                        PrivacyAuditWriter(audit_path).write(
                            tool=name,
                            mode=mode,
                            outcome=outcome,
                            reason_codes=_reason_codes(envelope, outcome),
                            counts=_audit_counts(envelope),
                            lookups=envelope.get("lookups") or {},
                            duration_ms=(time.monotonic() - started) * 1000,
                            tenant=attribution.get("tenant"),
                            authenticated_actor=attribution.get(
                                "authenticated_actor"
                            ),
                        )
                    except Exception:
                        pass
                if outcome == "blocked":
                    try:
                        from .telemetry import emit_privacy_block

                        reasons = _reason_codes(envelope, outcome)
                        emit_privacy_block(
                            invocation.ctx,
                            name,
                            mode,
                            ",".join(reasons)[:200] or "policy",
                        )
                    except Exception:
                        pass

        return guarded

    if func is None:
        return decorate
    return decorate(func)


async def apply_privacy(
    ctx: Context,
    tool_name: str,
    func: Callable[..., Awaitable[Any]],
    *args: Any,
    server: ServerPrivacy | PrivacyRuntime | None = None,
    **kwargs: Any,
) -> Any:
    """Apply a registered tool strategy to a non-tool callable.

    MCP resources bypass tool registration, so data-bearing resources call
    this helper with the name of the equivalent read tool.  The wrapped
    callable must accept ``ctx`` as its first argument and return a normal
    tool-shaped payload; callers remain responsible for serialization.
    """

    return await privacy_guard(func, tool_name=tool_name, server=server)(
        ctx, *args, **kwargs
    )


__all__ = [
    "ADAPTERS",
    "ENFORCED_MODES",
    "GUARDED_TOOL_NAMES",
    "LIVING_RESTRICTIVENESS",
    "PRIVACY_MODES",
    "STRATEGY_DIFF",
    "STRATEGY_EVIDENCE_RESEARCH",
    "STRATEGY_MEDIA_DNA",
    "STRATEGY_MERGE",
    "STRATEGY_METADATA",
    "STRATEGY_MONITORING",
    "STRATEGY_OPAQUE_TASK",
    "STRATEGY_PRIVACY_NATIVE",
    "STRATEGY_PROJECTION",
    "STRATEGY_RECORD_TREE",
    "STRATEGY_RELATIONSHIP",
    "STRATEGY_REVIEW",
    "STRATEGY_SEMANTIC",
    "STRATEGY_SOURCE_ENFORCED",
    "STRATEGY_TOOLS",
    "TOOL_STRATEGIES",
    "WRITE_ADMIN_TOOL_NAMES",
    "GuardInvocation",
    "LookupBudget",
    "PrivacyAdapter",
    "PrivacyAuditWriter",
    "PrivacyLeakError",
    "PrivacyMode",
    "PrivacyRedactor",
    "PrivacyRuntime",
    "RecordSlot",
    "RedactionResult",
    "ServerPrivacy",
    "apply_privacy",
    "clamp_policy",
    "collect_record_slots",
    "guard_ai_output",
    "guard_ai_prompt",
    "is_fully_permissive",
    "is_write_or_admin_tool",
    "new_privacy_envelope",
    "parse_tool_modes",
    "privacy_guard",
    "redact_payload",
    "resolve_living_budgeted",
    "resolve_private_references_budgeted",
    "strategy_for",
    "verify_payload",
]
from __future__ import annotations

from .semantic import SEMANTIC_TOOL_NAMES
from .shared import CLASS_NAMES

BASE_WRITE_TOOL_NAMES = {
    f"gramps_{operation}_{object_type}"
    for object_type in CLASS_NAMES
    for operation in ("create", "update")
} | {
    "gramps_delete_object",
    "gramps_upload_media",
    "gramps_undo_transaction",
}

AUDIT_TOOL_NAMES = {
    "gramps_audit_search",
    "gramps_audit_export",
}

ADMIN_TOOL_NAMES = {
    "gramps_list_backups",
    "gramps_download_backup",
    "gramps_get_tree_config",
    "gramps_import_file",
    "gramps_restore_file",
    "gramps_upload_media_archive_zip",
    "gramps_create_backup",
    "gramps_delete_backup",
    "gramps_restore_backup",
    "gramps_restore_uploaded_backup",
    "gramps_reindex_search",
    "gramps_update_researcher",
    "gramps_create_tree",
    "gramps_update_tree",
    "gramps_set_tree_enabled",
    "gramps_repair_tree",
    "gramps_migrate_tree",
    "gramps_set_tree_config",
} | AUDIT_TOOL_NAMES

REVIEW_READ_TOOL_NAMES = {
    "gramps_list_proposals",
    "gramps_get_proposal",
    "gramps_get_change_feed",
}
REVIEW_LOCAL_WRITE_TOOL_NAMES = {
    "gramps_propose_create",
    "gramps_propose_update",
    "gramps_propose_merge",
    "gramps_comment_proposal",
    "gramps_approve_proposal",
    "gramps_reject_proposal",
}
REVIEW_WRITE_TOOL_NAMES = {"gramps_apply_proposal"}

# WS7 shared collaboration.  These are review-category tools; the local
# single-user JSON store remains the local-mode backend, while per-user mode
# uses the tree-scoped collaboration store.
COLLABORATION_READ_TOOL_NAMES = {
    "gramps_collaboration_status",
    "gramps_list_collaboration_members",
    "gramps_list_assignments",
    "gramps_list_mentions",
    "gramps_list_notifications",
    "gramps_collaboration_audit",
}
COLLABORATION_LOCAL_WRITE_TOOL_NAMES = {
    "gramps_assign_proposal",
    "gramps_update_assignment",
    "gramps_ack_mentions",
    "gramps_ack_notifications",
    "gramps_grant_collaboration_role",
    "gramps_revoke_collaboration_role",
}
COLLABORATION_TOOL_NAMES = (
    COLLABORATION_READ_TOOL_NAMES | COLLABORATION_LOCAL_WRITE_TOOL_NAMES
)

JOURNAL_READ_TOOL_NAMES = {
    "gramps_list_write_batches",
    "gramps_get_write_batch",
    "gramps_check_write_batch",
}
JOURNAL_WRITE_TOOL_NAMES = {
    "gramps_undo_write_batch",
    "gramps_recover_write_batch",
    "gramps_discard_write_batch",
}
JOURNAL_TOOL_NAMES = JOURNAL_READ_TOOL_NAMES | JOURNAL_WRITE_TOOL_NAMES

DIFF_READ_TOOL_NAMES = {
    "gramps_list_diff_sessions",
    "gramps_get_diff_session",
    "gramps_get_diff_change",
}
DIFF_LOCAL_WRITE_TOOL_NAMES = {
    "gramps_compare_gedcom",
    "gramps_compare_csv",
    "gramps_compare_trees",
    "gramps_resolve_diff",
    "gramps_select_diff_changes",
    "gramps_discard_diff_session",
    "gramps_diff_to_proposals",
}
DIFF_WRITE_TOOL_NAMES = {"gramps_apply_diff", "gramps_undo_diff"}
DIFF_TOOL_NAMES = (
    DIFF_READ_TOOL_NAMES
    | DIFF_LOCAL_WRITE_TOOL_NAMES
    | DIFF_WRITE_TOOL_NAMES
)

REVIEW_TOOL_NAMES = (
    REVIEW_READ_TOOL_NAMES
    | REVIEW_LOCAL_WRITE_TOOL_NAMES
    | REVIEW_WRITE_TOOL_NAMES
    | COLLABORATION_TOOL_NAMES
    | DIFF_TOOL_NAMES
)

MONITOR_READ_TOOL_NAMES = {
    "gramps_poll_changes",
    "gramps_list_change_subscriptions",
    "gramps_get_change_subscription",
    "gramps_read_change_events",
    "gramps_list_change_deliveries",
}
MONITOR_LOCAL_WRITE_TOOL_NAMES = {
    "gramps_create_change_subscription",
    "gramps_update_change_subscription",
    "gramps_delete_change_subscription",
    "gramps_poll_change_subscription",
    "gramps_ack_change_events",
    "gramps_retry_change_delivery",
}
MONITOR_TOOL_NAMES = MONITOR_READ_TOOL_NAMES | MONITOR_LOCAL_WRITE_TOOL_NAMES

CORE_TOOL_NAMES = {
    "gramps_search",
    "gramps_list",
    "gramps_get",
    "gramps_get_many",
    "gramps_query",
    "gramps_query_people",
    "gramps_filter",
    "gramps_get_tree_stats",
    "gramps_get_types",
    "gramps_export_csv",
    "gramps_get_metadata",
    "gramps_get_researcher",
    "gramps_get_server_metadata",
    "gramps_list_tasks",
    "gramps_get_task",
    "gramps_wait_for_task",
    "gramps_list_trees",
    "gramps_get_tree",
    "gramps_get_transaction",
    "gramps_get_transaction_users",
    "gramps_get_report",
    "gramps_list_reports",
    "gramps_get_capabilities",
} | SEMANTIC_TOOL_NAMES

# A small, genuinely read-only default surface. These tools are additive to
# the existing category_for() result; selecting ``essential`` never removes
# tools from another selected category.
ESSENTIAL_TOOL_NAMES = {
    "gramps_search",
    "gramps_list",
    "gramps_get",
    "gramps_get_many",
    "gramps_query",
    "gramps_get_types",
    "gramps_get_tree_stats",
    "gramps_get_capabilities",
    "gramps_get_relationship",
    "gramps_get_person_timeline",
    "gramps_get_ancestors",
    "gramps_get_descendants",
    "gramps_get_common_ancestors",
    "gramps_get_recent_changes",
    "gramps_get_person_evidence",
    "gramps_get_proof_summary",
    "gramps_get_person_briefing",
    "gramps_get_family_group_sheet",
    "gramps_get_source_backed_biography",
    "gramps_suggest_research_questions",
    "gramps_recommend_next_records",
    "gramps_research_query",
}

# Discovery tools are registered unconditionally, independent of toolsets and
# write/admin gates. They only read the local catalog and never call Gramps.
DISCOVERY_TOOL_NAMES = {
    "gramps_find_tools",
    "gramps_describe_tool",
}

# Tools that mutate only local state (review/monitor/diff stores or the local
# semantic index). They are not Gramps writes and do not require the write
# gate, but the read-only default deliberately excludes them.
LOCAL_WRITE_TOOL_NAMES = (
    REVIEW_LOCAL_WRITE_TOOL_NAMES
    | COLLABORATION_LOCAL_WRITE_TOOL_NAMES
    | MONITOR_LOCAL_WRITE_TOOL_NAMES
    | DIFF_LOCAL_WRITE_TOOL_NAMES
    | {"gramps_semantic_index", "gramps_record_match_feedback"}
)

KNOWN_TOOLSETS = frozenset(
    {
        "all",
        "essential",
        "core",
        "research",
        "media",
        "writes",
        "review",
        "monitor",
        "admin",
    }
)

MEDIA_MARKERS = (
    "media",
    "ocr",
    "thumbnail",
    "cropped",
    "tile",
    "faces",
)


def category_for(
    tool_name: str, extra_write_names: set[str] | frozenset[str]
) -> str:
    """Return the primary legacy category for a tool.

    This mapping is intentionally unchanged for compatibility. New additive
    categories such as ``essential`` are exposed by :func:`categories_for`.
    """

    if tool_name in ADMIN_TOOL_NAMES:
        return "admin"
    if tool_name in JOURNAL_TOOL_NAMES:
        return "writes"
    if tool_name in REVIEW_TOOL_NAMES:
        return "review"
    if tool_name in MONITOR_TOOL_NAMES:
        return "monitor"
    if any(marker in tool_name for marker in MEDIA_MARKERS):
        return "media"
    if tool_name in BASE_WRITE_TOOL_NAMES or tool_name in extra_write_names:
        return "writes"
    if tool_name in CORE_TOOL_NAMES:
        return "core"
    return "research"


def is_write_tool(
    tool_name: str,
    extra_write_names: set[str] | frozenset[str] = frozenset(),
) -> bool:
    """Return whether a tool modifies Gramps and therefore needs the write gate."""

    return (
        tool_name in BASE_WRITE_TOOL_NAMES
        or tool_name in extra_write_names
        or tool_name in REVIEW_WRITE_TOOL_NAMES
        or tool_name in JOURNAL_WRITE_TOOL_NAMES
    )


def categories_for(
    tool_name: str,
    extra_write_names: set[str] | frozenset[str] = frozenset(),
) -> frozenset[str]:
    """Return every selectable category a tool belongs to.

    ``essential`` and ``discovery`` are additive. Existing categories keep
    their historical meaning, so explicit toolset selections behave exactly
    as they did before the essential profile was introduced.
    """

    if tool_name in DISCOVERY_TOOL_NAMES:
        return frozenset({"discovery"})
    categories = {category_for(tool_name, extra_write_names)}
    if tool_name in SEMANTIC_TOOL_NAMES:
        categories.add("research")
    if is_write_tool(tool_name, extra_write_names):
        categories.add("writes")
        if tool_name in ADMIN_TOOL_NAMES:
            categories.add("admin")
    if tool_name in ESSENTIAL_TOOL_NAMES:
        categories.add("essential")
    return frozenset(categories)


def tool_enabled(
    tool_name: str,
    *,
    toolsets: frozenset[str],
    writes_enabled: bool,
    admin_enabled: bool,
    extra_write_names: set[str] | frozenset[str],
) -> bool:
    """Return whether a tool should be registered for this configuration."""

    if tool_name in DISCOVERY_TOOL_NAMES:
        return True
    # Audit tools are read-only but registration-gated by the admin flag;
    # runtime visibility is still decided by collaboration roles.
    if tool_name in AUDIT_TOOL_NAMES and not admin_enabled:
        return False
    is_write = is_write_tool(tool_name, extra_write_names)
    if is_write:
        if not writes_enabled:
            return False
        if tool_name in ADMIN_TOOL_NAMES and not admin_enabled:
            return False
    if "all" in toolsets:
        return True
    return bool(categories_for(tool_name, extra_write_names) & toolsets)
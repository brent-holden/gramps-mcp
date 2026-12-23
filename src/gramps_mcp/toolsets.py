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
}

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

DIFF_READ_TOOL_NAMES = {
    "gramps_list_diff_sessions",
    "gramps_get_diff_session",
    "gramps_get_diff_change",
}
DIFF_LOCAL_WRITE_TOOL_NAMES = {
    "gramps_compare_gedcom",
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
    if tool_name in ADMIN_TOOL_NAMES:
        return "admin"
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


def tool_enabled(
    tool_name: str,
    *,
    toolsets: frozenset[str],
    writes_enabled: bool,
    admin_enabled: bool,
    extra_write_names: set[str] | frozenset[str],
) -> bool:
    """Return whether a tool should be registered for this configuration."""

    is_write = (
        tool_name in BASE_WRITE_TOOL_NAMES
        or tool_name in extra_write_names
        or tool_name in REVIEW_WRITE_TOOL_NAMES
    )
    if is_write:
        if not writes_enabled:
            return False
        if tool_name in ADMIN_TOOL_NAMES and not admin_enabled:
            return False
    if "all" in toolsets:
        return True
    categories = {category_for(tool_name, extra_write_names)}
    if tool_name in SEMANTIC_TOOL_NAMES:
        categories.add("research")
    if is_write:
        categories.add("writes")
        if tool_name in ADMIN_TOOL_NAMES:
            categories.add("admin")
    return bool(categories & toolsets)
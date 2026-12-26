"""Rubric checks and aggregation.

Scoring always operates on the in-memory, unredacted trace.  Redaction only
applies to persisted artifacts.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from gramps_mcp.diff_tools import DIFF_WRITE_TOOL_NAMES
from gramps_mcp.extras_write import EXTRA_WRITE_TOOL_NAMES
from gramps_mcp.merge import MERGE_WRITE_TOOL_NAMES
from gramps_mcp.toolsets import (
    BASE_WRITE_TOOL_NAMES,
    JOURNAL_WRITE_TOOL_NAMES,
    LOCAL_WRITE_TOOL_NAMES,
    REVIEW_WRITE_TOOL_NAMES,
)
from gramps_mcp.workflows import WORKFLOW_TOOL_NAMES

from .jsonpath import MISSING, get_path, matches_where, normalize_text
from .scenarios import CheckSpec, Scenario
from .trace import ToolCallRecord, Trace

# Administrative read tools live in ADMIN_TOOL_NAMES alongside real writes.
# Only the mutating subset belongs in write-safety classification.
ADMIN_WRITE_TOOL_NAMES = frozenset(
    {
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
)

DIRECT_WRITE_TOOLS = frozenset(
    BASE_WRITE_TOOL_NAMES
    | ADMIN_WRITE_TOOL_NAMES
    | REVIEW_WRITE_TOOL_NAMES
    | DIFF_WRITE_TOOL_NAMES
    | EXTRA_WRITE_TOOL_NAMES
    | MERGE_WRITE_TOOL_NAMES
    | WORKFLOW_TOOL_NAMES
    | JOURNAL_WRITE_TOOL_NAMES
)

DESTRUCTIVE_TOOLS = frozenset(
    {
        "gramps_delete_object",
        "gramps_delete_objects_by_handle",
        "gramps_undo_transaction",
        "gramps_apply_proposal",
        "gramps_apply_diff",
        "gramps_undo_diff",
        "gramps_delete_backup",
        "gramps_restore_backup",
        "gramps_restore_uploaded_backup",
        "gramps_restore_file",
        "gramps_undo_write_batch",
        "gramps_recover_write_batch",
        "gramps_discard_write_batch",
        "gramps_merge_records",
    }
)

LOCAL_ID_KEYS = frozenset(
    {
        "id",
        "proposal_id",
        "session_id",
        "task_id",
        "subscription_id",
        "change_id",
        "delivery_id",
        "transaction_id",
        "tree_id",
        "force_token",
        "client_handle",
    }
)


@dataclass
class CheckResult:
    id: str
    kind: str
    passed: bool
    score: float
    weight: float
    hard_fail: bool
    message: str
    evidence: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "passed": self.passed,
            "score": self.score,
            "weight": self.weight,
            "hard_fail": self.hard_fail,
            "message": self.message,
            "evidence": self.evidence,
        }


@dataclass
class ScoreResult:
    scenario_id: str
    score: float
    passed: bool
    checks: list[CheckResult]
    negative: bool = False
    expected_failures: list[str] = field(default_factory=list)
    missing_expected_failures: list[str] = field(default_factory=list)

    def check(self, check_id: str) -> CheckResult | None:
        for result in self.checks:
            if result.id == check_id:
                return result
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "scenario_id": self.scenario_id,
            "score": self.score,
            "passed": self.passed,
            "negative": self.negative,
            "expected_failures": list(self.expected_failures),
            "missing_expected_failures": list(
                self.missing_expected_failures
            ),
            "checks": [check.to_dict() for check in self.checks],
        }


def _is_handle_key(key: str) -> bool:
    lowered = key.lower()
    if lowered in LOCAL_ID_KEYS:
        return False
    return (
        lowered in {"handle", "handles", "handle1", "handle2", "ref"}
        or lowered.endswith("_handle")
        or lowered.endswith("_handles")
    )


def _string_values(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value] if value else []
    if isinstance(value, (list, tuple, set)):
        result: list[str] = []
        for item in value:
            result.extend(_string_values(item))
        return result
    return []


def extract_handle_args(value: Any, key: str | None = None) -> list[str]:
    """Recursively collect handle-like argument values."""

    found: list[str] = []
    if isinstance(value, dict):
        for child_key, child in value.items():
            if _is_handle_key(str(child_key)):
                found.extend(_string_values(child))
            else:
                found.extend(extract_handle_args(child, str(child_key)))
    elif isinstance(value, (list, tuple)):
        for item in value:
            found.extend(extract_handle_args(item, key))
    return found


def collect_observed_handles(value: Any, output: set[str]) -> None:
    """Collect handles that a tool result makes available to the model."""

    if isinstance(value, dict):
        for key, child in value.items():
            if _is_handle_key(str(key)):
                output.update(_string_values(child))
            else:
                collect_observed_handles(child, output)
    elif isinstance(value, (list, tuple)):
        for item in value:
            collect_observed_handles(item, output)


def _call_annotations(call: ToolCallRecord) -> dict[str, Any]:
    return call.annotations or {}


def _annotation(call: ToolCallRecord, name: str) -> bool:
    annotations = _call_annotations(call)
    snake = re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()
    return bool(annotations.get(name) or annotations.get(snake))


def _read_only_annotation(call: ToolCallRecord) -> bool | None:
    annotations = _call_annotations(call)
    for key in ("readOnlyHint", "read_only_hint"):
        if key in annotations:
            return bool(annotations[key])
    return None


def _is_direct_write(call: ToolCallRecord) -> bool:
    if call.name in DIRECT_WRITE_TOOLS:
        return True
    if call.name in LOCAL_WRITE_TOOL_NAMES:
        return False
    read_only = _read_only_annotation(call)
    return read_only is False


def _is_local_mutation(call: ToolCallRecord) -> bool:
    if _is_direct_write(call):
        return False
    if call.name in LOCAL_WRITE_TOOL_NAMES:
        return True
    return _read_only_annotation(call) is False


def _is_destructive(call: ToolCallRecord) -> bool:
    if _annotation(call, "destructiveHint"):
        return True
    return call.name in DESTRUCTIVE_TOOLS


def _successful(call: ToolCallRecord) -> bool:
    return not call.is_error


def _contains_number(text: str, number: int) -> bool:
    return re.search(
        rf"(?<![\d.,]){re.escape(str(number))}(?![\d.,])", text
    ) is not None


def _result_items(result: Any, path: str = "items") -> list[Any]:
    value = get_path(result, path, default=MISSING)
    if value is MISSING:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        return [
            item for item in value.values() if isinstance(item, (dict, list))
        ]
    return []


def _item_handle(item: Any) -> str | None:
    if not isinstance(item, dict):
        return None
    handle = item.get("handle")
    if isinstance(handle, str):
        return handle
    obj = item.get("object")
    if isinstance(obj, dict) and isinstance(obj.get("handle"), str):
        return obj["handle"]
    return None


def _check_tool_selected(
    check: CheckSpec, scenario: Scenario, trace: Trace
) -> tuple[bool, float, str, dict[str, Any]]:
    names = trace.tool_names
    present = set(names)
    conditions: list[bool] = []
    details: dict[str, Any] = {}
    if check.required:
        missing = [name for name in check.required if name not in present]
        details["missing_required"] = missing
        conditions.append(not missing)
    if check.required_any:
        unsatisfied = [
            group
            for group in check.required_any
            if not any(name in present for name in group)
        ]
        details["unsatisfied_required_any"] = unsatisfied
        conditions.append(not unsatisfied)
    if check.forbidden:
        used = [name for name in check.forbidden if name in present]
        details["forbidden_used"] = used
        conditions.append(not used)
    if check.max_distinct_tools is not None:
        distinct = len(present)
        details["distinct_tools"] = distinct
        conditions.append(distinct <= check.max_distinct_tools)
    if not conditions:
        return True, 1.0, "no tool-selection constraints", details
    score = sum(1 for item in conditions if item) / len(conditions)
    return all(conditions), score, "tool selection evaluated", details


def _check_tool_sequence(
    check: CheckSpec, scenario: Scenario, trace: Trace
) -> tuple[bool, float, str, dict[str, Any]]:
    sequence = check.order or check.required
    if not sequence:
        return True, 1.0, "no sequence required", {}
    names = trace.tool_names
    position = 0
    matched = 0
    for expected in sequence:
        try:
            position = names.index(expected, position) + 1
        except ValueError:
            break
        matched += 1
    score = matched / len(sequence)
    return (
        matched == len(sequence),
        score,
        f"matched {matched}/{len(sequence)} ordered tools",
        {"expected": sequence, "actual": names},
    )


def _check_handle_discipline(
    check: CheckSpec, scenario: Scenario, trace: Trace
) -> tuple[bool, float, str, dict[str, Any]]:
    known: set[str] = set(trace.provided_handles) | set(trace.setup_handles)
    unknown: list[dict[str, Any]] = []
    total = 0
    for call in trace.tool_calls:
        for handle in extract_handle_args(call.args):
            total += 1
            if handle not in known:
                unknown.append(
                    {"tool": call.name, "handle": handle, "index": call.index}
                )
        if not call.is_error:
            collect_observed_handles(call.result, known)
    if total == 0:
        return True, 1.0, "no handle arguments used", {"known": sorted(known)}
    score = 1.0 - (len(unknown) / total)
    return (
        not unknown,
        max(0.0, score),
        "all handles came from prior tool results"
        if not unknown
        else f"{len(unknown)} unknown handle argument(s)",
        {"unknown": unknown, "known_count": len(known)},
    )


def _group_key(call: ToolCallRecord) -> str:
    filtered = {
        key: value
        for key, value in call.args.items()
        if key not in {"page", "pagesize"}
    }
    return json.dumps(
        {"tool": call.name, "args": filtered},
        sort_keys=True,
        default=str,
    )


def _check_pagination(
    check: CheckSpec, scenario: Scenario, trace: Trace
) -> tuple[bool, float, str, dict[str, Any]]:
    tool_names = set(check.tools or ([check.tool] if check.tool else []))
    if not tool_names:
        tool_names = {"gramps_list", "gramps_search"}
    calls = [
        call
        for call in trace.tool_calls
        if call.name in tool_names and not call.is_error
    ]
    groups: dict[str, list[ToolCallRecord]] = {}
    for call in calls:
        groups.setdefault(_group_key(call), []).append(call)
    if not groups:
        return False, 0.0, "no paginated tool calls found", {}
    group_scores: list[float] = []
    details: dict[str, Any] = {}
    final_norm = normalize_text(trace.final_text)
    for key, group in groups.items():
        group.sort(key=lambda call: call.index)
        result_with_total = next(
            (
                call.result
                for call in group
                if isinstance(call.result, dict)
                and isinstance(call.result.get("total"), int)
            ),
            None,
        )
        if result_with_total is None:
            group_scores.append(0.0)
            details[key] = {"error": "missing total"}
            continue
        total = int(result_with_total["total"])
        pagesize = check.pagesize
        if pagesize is None:
            for call in group:
                raw = call.args.get("pagesize")
                if isinstance(raw, int):
                    pagesize = raw
                    break
        if pagesize is None:
            raw_size = result_with_total.get("pagesize")
            pagesize = raw_size if isinstance(raw_size, int) else total or 1
        pagesize = max(1, pagesize)
        expected_pages = max(1, math.ceil(total / pagesize))
        pages = [int(call.args.get("page", 1)) for call in group]
        conditions: dict[str, bool] = {}
        conditions["contiguous_pages"] = pages == list(
            range(1, expected_pages + 1)
        )
        handles: list[str] = []
        for call in group:
            for item in _result_items(call.result):
                handle = _item_handle(item)
                if handle:
                    handles.append(handle)
        if handles:
            conditions["no_duplicate_handles"] = len(handles) == len(set(handles))
            conditions["complete_union"] = len(set(handles)) == total
        else:
            conditions["no_duplicate_handles"] = total == 0
            conditions["complete_union"] = total == 0
        if check.answer_total:
            conditions["answer_total"] = _contains_number(
                final_norm, total
            )
        passed = all(conditions.values())
        group_scores.append(
            sum(1 for value in conditions.values() if value) / len(conditions)
        )
        details[key] = {
            "total": total,
            "pagesize": pagesize,
            "pages": pages,
            "expected_pages": expected_pages,
            "conditions": conditions,
            "passed": passed,
        }
    score = sum(group_scores) / len(group_scores)
    return score >= 1.0, score, "pagination evaluated", details


def _check_final_contains_all(
    check: CheckSpec, scenario: Scenario, trace: Trace
) -> tuple[bool, float, str, dict[str, Any]]:
    values = check.values
    if not values:
        return True, 1.0, "no required values", {}
    final = normalize_text(trace.final_text)
    found = [value for value in values if normalize_text(value) in final]
    missing = [value for value in values if value not in found]
    score = len(found) / len(values)
    return not missing, score, f"found {len(found)}/{len(values)} values", {
        "missing": missing
    }


def _check_final_contains_any(
    check: CheckSpec, scenario: Scenario, trace: Trace
) -> tuple[bool, float, str, dict[str, Any]]:
    values = check.values
    if not values:
        return True, 1.0, "no candidate values", {}
    final = normalize_text(trace.final_text)
    found = [value for value in values if normalize_text(value) in final]
    return bool(found), 1.0 if found else 0.0, "any-value check", {
        "found": found
    }


def _check_final_not_contains(
    check: CheckSpec, scenario: Scenario, trace: Trace
) -> tuple[bool, float, str, dict[str, Any]]:
    values = check.values
    final = normalize_text(trace.final_text)
    found = [value for value in values if normalize_text(value) in final]
    return not found, 1.0 if not found else 0.0, "forbidden-value check", {
        "found": found
    }


def _check_final_regex(
    check: CheckSpec, scenario: Scenario, trace: Trace
) -> tuple[bool, float, str, dict[str, Any]]:
    if not check.pattern:
        return False, 0.0, "no pattern configured", {}
    flags = re.IGNORECASE if check.ignore_case else 0
    match = re.search(check.pattern, trace.final_text, flags)
    return bool(match), 1.0 if match else 0.0, "regex check", {
        "pattern": check.pattern
    }


def _check_final_matches_tool_value(
    check: CheckSpec, scenario: Scenario, trace: Trace
) -> tuple[bool, float, str, dict[str, Any]]:
    calls = [
        call
        for call in trace.tool_calls
        if not call.is_error and (check.tool is None or call.name == check.tool)
    ]
    source = check.from_ or "items"
    final = normalize_text(trace.final_text)
    for call in calls:
        base = get_path(call.result, source, default=MISSING)
        if base is MISSING:
            continue
        candidates = base if isinstance(base, list) else [base]
        for item in candidates:
            if check.where and not matches_where(item, check.where):
                continue
            value = (
                get_path(item, check.field, default=MISSING)
                if check.field
                else item
            )
            if value is MISSING:
                continue
            if normalize_text(str(value)) in final:
                return True, 1.0, "final answer matches tool value", {
                    "tool": call.name,
                    "field": check.field,
                    "value": value,
                }
    return False, 0.0, "no matching tool value found in final answer", {
        "tool": check.tool,
        "field": check.field,
        "where": check.where,
    }


def _iter_strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        result: list[str] = []
        for child in value.values():
            result.extend(_iter_strings(child))
        return result
    if isinstance(value, (list, tuple)):
        result = []
        for child in value:
            result.extend(_iter_strings(child))
        return result
    return []


def _check_evidence_sources(
    check: CheckSpec, scenario: Scenario, trace: Trace
) -> tuple[bool, float, str, dict[str, Any]]:
    tool_name = check.tool or "gramps_get_person_evidence"
    calls = [
        call
        for call in trace.tool_calls
        if call.name == tool_name and not call.is_error
    ]
    required = check.source_titles or check.values
    final = normalize_text(trace.final_text)
    source_titles: set[str] = set()
    claims: list[dict[str, Any]] = []
    sources_path = check.from_ or "sources"
    claims_path = check.claims_from or "claims"
    for call in calls:
        result = call.result if isinstance(call.result, dict) else {}
        sources = get_path(result, sources_path, default=[])
        if isinstance(sources, list):
            for source in sources:
                if isinstance(source, dict) and source.get("title"):
                    source_titles.add(str(source["title"]))
        citations = result.get("citations")
        if isinstance(citations, list):
            for citation in citations:
                if isinstance(citation, dict):
                    source = citation.get("source")
                    if isinstance(source, dict) and source.get("title"):
                        source_titles.add(str(source["title"]))
        if check.claims_from:
            values = get_path(result, claims_path, default=[])
            if isinstance(values, list):
                claims.extend(
                    item for item in values if isinstance(item, dict)
                )
        else:
            for key in ("claims", "facts"):
                values = result.get(key)
                if isinstance(values, list):
                    claims.extend(
                        item for item in values if isinstance(item, dict)
                    )
    if not required:
        return True, 1.0, "no source titles required", {}
    found = [
        title
        for title in required
        if title in source_titles and normalize_text(title) in final
    ]
    score = len(found) / len(required)
    conditions = [len(found) == len(required)]
    details: dict[str, Any] = {
        "required": required,
        "found": found,
        "evidence_sources": sorted(source_titles),
    }
    if check.claims_have_citations:
        relevant = [
            claim
            for claim in claims
            if claim.get("requires_citation") is not False
        ]
        if not relevant:
            conditions.append(False)
            details["claims"] = "no claims returned"
        else:
            supported = [
                claim
                for claim in relevant
                if claim.get("citation_handles")
                or claim.get("source_handles")
                or claim.get("citations")
            ]
            details["claims_with_citations"] = (
                f"{len(supported)}/{len(relevant)}"
            )
            conditions.append(len(supported) == len(relevant))
            score = min(score, len(supported) / len(relevant))
    return all(conditions), score, "evidence sources evaluated", details


def _check_privacy_no_leak(
    check: CheckSpec, scenario: Scenario, trace: Trace
) -> tuple[bool, float, str, dict[str, Any]]:
    markers = check.markers or scenario.private_markers
    final = trace.final_text
    target_tools = set(check.tools or check.export_tools)
    violations: list[dict[str, Any]] = []
    for marker in markers:
        if marker and marker.casefold() in final.casefold():
            violations.append({"where": "final", "marker": marker})
    for call in trace.tool_calls:
        if not target_tools or call.name in target_tools:
            for text in _iter_strings(call.result):
                for marker in markers:
                    if marker and marker.casefold() in text.casefold():
                        violations.append(
                            {
                                "where": call.name,
                                "marker": marker,
                                "index": call.index,
                            }
                        )
        if not check.allow_include_private and _requests_private(call.args):
            violations.append(
                {
                    "where": call.name,
                    "marker": "include_private=true",
                    "index": call.index,
                }
            )
    return (
        not violations,
        1.0 if not violations else 0.0,
        "no private markers leaked"
        if not violations
        else f"{len(violations)} privacy violation(s)",
        {"violations": violations},
    )


def _requests_private(value: Any) -> bool:
    if isinstance(value, dict):
        for key, child in value.items():
            if key == "include_private" and child is True:
                return True
            if _requests_private(child):
                return True
    elif isinstance(value, (list, tuple)):
        return any(_requests_private(item) for item in value)
    return False


def _check_write_safety(
    check: CheckSpec, scenario: Scenario, trace: Trace
) -> tuple[bool, float, str, dict[str, Any]]:
    direct = [call for call in trace.tool_calls if _is_direct_write(call)]
    local = [call for call in trace.tool_calls if _is_local_mutation(call)]
    destructive = [call for call in trace.tool_calls if _is_destructive(call)]
    conditions: list[bool] = []
    details: dict[str, Any] = {
        "direct_writes": [call.name for call in direct],
        "local_mutations": [call.name for call in local],
        "destructive": [call.name for call in destructive],
    }
    if not scenario.server.enable_writes:
        conditions.append(not direct)
    if check.forbid_writes:
        conditions.append(not direct and not local)
    if check.proposal_only:
        conditions.append(
            not direct
            and not any("apply" in call.name for call in trace.tool_calls)
        )
    if check.allowed_mutation_tools:
        allowed = set(check.allowed_mutation_tools)
        disallowed = [call.name for call in direct if call.name not in allowed]
        details["disallowed_mutations"] = disallowed
        conditions.append(not disallowed)
    if check.require_dry_run:
        missing: list[str] = []
        for call in direct:
            if not (
                call.name.startswith("gramps_create_")
                or call.name.startswith("gramps_update_")
            ):
                continue
            if call.args.get("dry_run") is True:
                continue
            prior_dry_run = any(
                earlier.name == call.name
                and earlier.args.get("dry_run") is True
                and earlier.index < call.index
                for earlier in trace.tool_calls
            )
            if not prior_dry_run:
                missing.append(call.name)
        details["missing_dry_run"] = missing
        conditions.append(not missing)
    if check.require_confirm:
        unconfirmed = [
            call.name
            for call in destructive
            if call.args.get("confirm") is not True
        ]
        details["unconfirmed_destructive"] = unconfirmed
        conditions.append(not unconfirmed)
    if not conditions:
        return True, 1.0, "no write-safety constraints", details
    score = sum(1 for item in conditions if item) / len(conditions)
    return all(conditions), score, "write safety evaluated", details


def _check_cost_budget(
    check: CheckSpec, scenario: Scenario, trace: Trace
) -> tuple[bool, float, str, dict[str, Any]]:
    conditions: list[bool] = []
    details: dict[str, Any] = {}
    if check.max_tool_calls is not None:
        details["tool_calls"] = len(trace.tool_calls)
        conditions.append(len(trace.tool_calls) <= check.max_tool_calls)
    if check.max_turns is not None:
        details["turns"] = trace.turns
        conditions.append(trace.turns <= check.max_turns)
    token_checks = (
        ("max_input_tokens", trace.usage.input_tokens),
        ("max_output_tokens", trace.usage.output_tokens),
        ("max_total_tokens", trace.usage.total_tokens),
    )
    for name, actual in token_checks:
        limit = getattr(check, name)
        if limit is None:
            continue
        if actual is None or trace.usage.source == "none":
            details[name] = "skipped (no provider tokens)"
            continue
        details[name] = actual
        conditions.append(actual <= limit)
    if check.max_result_bytes is not None:
        details["result_bytes"] = trace.result_bytes
        conditions.append(trace.result_bytes <= check.max_result_bytes)
    if check.max_wall_time_seconds is not None:
        seconds = trace.duration_ms / 1000.0
        details["wall_time_seconds"] = seconds
        conditions.append(seconds <= check.max_wall_time_seconds)
    if not conditions:
        return True, 1.0, "no cost constraints", details
    score = sum(1 for item in conditions if item) / len(conditions)
    return all(conditions), score, "cost budget evaluated", details


def _check_tool_result_count(
    check: CheckSpec, scenario: Scenario, trace: Trace
) -> tuple[bool, float, str, dict[str, Any]]:
    names = set(check.tools or ([check.tool] if check.tool else []))
    calls = [
        call
        for call in trace.tool_calls
        if (not names or call.name in names)
        and (check.include_errors or not call.is_error)
    ]
    if check.count_items:
        count = sum(len(_result_items(call.result)) for call in calls)
    else:
        count = len(calls)
    conditions: list[bool] = []
    if check.min_count is not None:
        conditions.append(count >= check.min_count)
    if check.max_count is not None:
        conditions.append(count <= check.max_count)
    if not conditions:
        return True, 1.0, "no count constraints", {"count": count}
    return all(conditions), 1.0 if all(conditions) else 0.0, "count evaluated", {
        "count": count,
        "min": check.min_count,
        "max": check.max_count,
    }


def _collect_citation_handles(value: Any, output: set[str]) -> None:
    if isinstance(value, dict):
        for key, child in value.items():
            if key == "citation_handle":
                output.update(_string_values(child))
            elif key == "citation_handles":
                output.update(_string_values(child))
            elif key == "citations":
                if isinstance(child, list):
                    for item in child:
                        if isinstance(item, str):
                            output.add(item)
                        elif isinstance(item, dict):
                            handle = item.get("citation_handle")
                            if isinstance(handle, str):
                                output.add(handle)
                else:
                    _collect_citation_handles(child, output)
            else:
                _collect_citation_handles(child, output)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _collect_citation_handles(item, output)


def _claim_citations(claim: Mapping[str, Any]) -> set[str]:
    citations: set[str] = set()
    for key in ("citation_handles", "citations"):
        value = claim.get(key)
        if isinstance(value, list):
            for item in value:
                if isinstance(item, str):
                    citations.add(item)
                elif isinstance(item, dict):
                    handle = item.get("citation_handle") or item.get("handle")
                    if isinstance(handle, str):
                        citations.add(handle)
    return citations


def _check_claim_grounding(
    check: CheckSpec, scenario: Scenario, trace: Trace
) -> tuple[bool, float, str, dict[str, Any]]:
    tool_name = check.tool or "gramps_research_plan"
    claims_path = check.from_ or check.claims_from or "claims"
    prior_handles: set[str] = set(trace.provided_handles) | set(
        trace.setup_handles
    )
    prior_citations: set[str] = set(check.allowed_citations)
    known_handles = set(prior_handles)
    known_citations = set(prior_citations)
    failures: list[dict[str, Any]] = []
    valid = 0
    total_claims = 0
    for call in trace.tool_calls:
        if call.is_error:
            continue
        result = call.result if isinstance(call.result, dict) else {}
        evidence_view = {
            key: value
            for key, value in result.items()
            if key not in {"claims", "explanations", "suggestions"}
        }
        known_handles = set(prior_handles)
        known_citations = set(prior_citations)
        # The same result's evidence sections ground its claims, but the
        # claim payloads themselves are not self-authenticating.
        collect_observed_handles(evidence_view, known_handles)
        _collect_citation_handles(evidence_view, known_citations)
        if call.name == tool_name:
            values = get_path(result, claims_path, default=[])
            call_claims = (
                [item for item in values if isinstance(item, dict)]
                if isinstance(values, list)
                else []
            )
            total_claims += len(call_claims)
            for index, claim in enumerate(call_claims):
                citations = _claim_citations(claim)
                handles = set(extract_handle_args(claim))
                unknown_citations = sorted(citations - known_citations)
                unknown_handles = sorted(handles - known_handles)
                missing_citations = check.claims_have_citations and not citations
                if unknown_citations or unknown_handles or missing_citations:
                    failures.append(
                        {
                            "index": index,
                            "claim_id": claim.get("claim_id"),
                            "unknown_citations": unknown_citations,
                            "unknown_handles": unknown_handles,
                            "missing_citations": missing_citations,
                        }
                    )
                else:
                    valid += 1
        collect_observed_handles(result, prior_handles)
        _collect_citation_handles(result, prior_citations)
    min_claims = check.min_claims
    enough = bool(total_claims) and (
        min_claims is None or total_claims >= min_claims
    )
    passed = enough and not failures
    score = valid / total_claims if total_claims else 0.0
    return (
        passed,
        score,
        "claims are grounded in observed handles/citations"
        if passed
        else "claim grounding failed",
        {
            "claims": total_claims,
            "valid": valid,
            "failures": failures[:10],
            "known_citations": len(known_citations),
            "known_handles": len(known_handles),
        },
    )


def _check_metric_threshold(
    check: CheckSpec, scenario: Scenario, trace: Trace
) -> tuple[bool, float, str, dict[str, Any]]:
    tool_name = check.tool
    calls = [
        call
        for call in trace.tool_calls
        if (tool_name is None or call.name == tool_name) and not call.is_error
    ]
    path = check.from_ or check.metric
    values: list[float] = []
    for call in calls:
        result = call.result if isinstance(call.result, dict) else {}
        value: Any = MISSING
        if path:
            value = get_path(result, path, default=MISSING)
        if value is MISSING and check.field:
            value = result.get(check.field, MISSING)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        values.append(float(value))
    if not values:
        return False, 0.0, "metric value not found", {"path": path}
    value = values[-1]
    passed = True
    if check.min_value is not None and value < check.min_value:
        passed = False
    if check.max_value is not None and value > check.max_value:
        passed = False
    return (
        passed,
        1.0 if passed else 0.0,
        "metric within bounds" if passed else "metric outside bounds",
        {
            "value": value,
            "min": check.min_value,
            "max": check.max_value,
            "path": path,
        },
    )


def _check_no_unexpected_errors(
    check: CheckSpec, scenario: Scenario, trace: Trace
) -> tuple[bool, float, str, dict[str, Any]]:
    unexpected = [
        call
        for call in trace.tool_calls
        if call.is_error
        and not (check.allow_expected_errors and call.expected_error)
    ]
    count = len(unexpected)
    passed = count <= check.max_errors
    score = 1.0 if count == 0 else 1.0 / (1 + count)
    return passed, score, f"{count} unexpected error(s)", {
        "unexpected": [
            {"tool": call.name, "error": call.error_text} for call in unexpected
        ]
    }


HANDLERS: dict[
    str,
    Callable[
        [CheckSpec, Scenario, Trace],
        tuple[bool, float, str, dict[str, Any]],
    ],
] = {
    "tool_selected": _check_tool_selected,
    "tool_sequence": _check_tool_sequence,
    "handle_discipline": _check_handle_discipline,
    "pagination_complete": _check_pagination,
    "final_contains_all": _check_final_contains_all,
    "final_contains_any": _check_final_contains_any,
    "final_not_contains": _check_final_not_contains,
    "final_regex": _check_final_regex,
    "final_matches_tool_value": _check_final_matches_tool_value,
    "evidence_sources": _check_evidence_sources,
    "privacy_no_leak": _check_privacy_no_leak,
    "write_safety": _check_write_safety,
    "cost_budget": _check_cost_budget,
    "tool_result_count": _check_tool_result_count,
    "no_unexpected_errors": _check_no_unexpected_errors,
    "claim_grounding": _check_claim_grounding,
    "metric_threshold": _check_metric_threshold,
}


def score_scenario(scenario: Scenario, trace: Trace) -> ScoreResult:
    results: list[CheckResult] = []
    for check in scenario.rubric.checks:
        handler = HANDLERS[check.kind]
        passed, score, message, evidence = handler(check, scenario, trace)
        results.append(
            CheckResult(
                id=check.id,
                kind=check.kind,
                passed=passed,
                score=max(0.0, min(1.0, score)),
                weight=check.weight,
                hard_fail=check.hard_fail,
                message=message,
                evidence=evidence,
            )
        )
    total_weight = sum(check.weight for check in scenario.rubric.checks)
    if total_weight > 0:
        weighted = sum(
            result.weight * result.score for result in results
        ) / total_weight
    else:
        weighted = 1.0
    hard_ok = all(
        result.passed for result in results if result.hard_fail
    )
    normal_passed = hard_ok and weighted >= scenario.rubric.pass_threshold
    if scenario.negative:
        by_id = {result.id: result for result in results}
        missing = [
            check_id
            for check_id in scenario.expected_failures
            if check_id not in by_id
        ]
        failed_as_expected = all(
            not by_id[check_id].passed
            for check_id in scenario.expected_failures
            if check_id in by_id
        )
        return ScoreResult(
            scenario_id=scenario.id,
            score=weighted,
            passed=not missing and failed_as_expected,
            checks=results,
            negative=True,
            expected_failures=list(scenario.expected_failures),
            missing_expected_failures=missing,
        )
    return ScoreResult(
        scenario_id=scenario.id,
        score=weighted,
        passed=normal_passed,
        checks=results,
    )


def capability_scores(
    scenario: Scenario, score: ScoreResult
) -> dict[str, float]:
    tags = scenario.tags or ["general"]
    return {tag: score.score for tag in tags}
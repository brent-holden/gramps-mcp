#!/usr/bin/env python3
"""Turn WS17 beta feedback into a prioritized report and regression candidates.

Inputs are structured feedback sessions (``evals/feedback.py``) and optional
existing eval run artifacts (``results.json`` / ``summary.json``).  Outputs
are local-only:

- ``beta-report.json`` — complete machine-readable aggregate
- ``beta-report.md`` — human-readable beta report
- ``fix-list.json`` — prioritized fixes and coverage gaps
- ``candidate-scenarios/*.json`` — valid scenario skeletons for review
- ``candidate-index.json`` — candidate metadata and required edits

The generator never contacts users, calls a model, or writes into
``evals/scenarios``.  Candidate scenarios are inert until a reviewer fills in
synthetic reproduction steps and promotes them.  Private markers declared by
a session are redacted from every generated artifact.

Example::

    python -m evals.feedback validate feedback/
    python scripts/beta-report.py feedback/ \
        --eval-results evals/results/20261226T003632Z_full_fake_scripted \
        --output-dir /tmp/beta-report
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Collection, Iterable, Sequence

REPO_ROOT = Path(__file__).resolve().parent.parent
for _path in (REPO_ROOT, REPO_ROOT / "src"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from evals.feedback import (  # noqa: E402
    ClientName,
    Failure,
    FeedbackError,
    FeedbackSession,
    TaskFeedback,
    TreeSize,
    feedback_paths,
    load_feedback,
)
from evals.scenarios import Scenario, load_scenarios  # noqa: E402

REQUIRED_CLIENTS: tuple[ClientName, ...] = (
    "claude-code",
    "claude-desktop",
    "hermes",
    "generic",
)
REQUIRED_TREE_SIZES: tuple[TreeSize, ...] = (
    "small",
    "medium",
    "large",
    "very-large",
)
SEVERITY_WEIGHT = {"critical": 4, "high": 3, "medium": 2, "low": 1}
MINIMUM_MATRIX_COUNTS = {
    "languages": 2,
    "calendars": 2,
    "media_layouts": 2,
    "privacy_needs": 2,
}
PLACEHOLDER_SENTINEL = (
    "TODO: replace with a synthetic scripted reproduction "
    "before promoting this candidate."
)
PLACEHOLDER_TAG = "needs-synthetic-script"


class BetaReportError(RuntimeError):
    """An input or output problem for the report generator."""


# -- generic helpers -------------------------------------------------------


def _short_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def _slug(text: str, fallback: str = "item") -> str:
    """ASCII slug for scenario IDs, with a stable non-ASCII fallback."""

    value = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    value = re.sub(r"-{2,}", "-", value)
    value = value[:48].strip("-")
    if value:
        return value
    if text.strip():
        return f"{fallback}-{_short_hash(text)}"
    return fallback


def _normalize_unicode(text: str) -> str:
    """Case-folded alphanumeric normalization that preserves non-Latin text."""

    lowered = re.sub(r"\d+", "#", text.casefold())
    chars = [
        char if char.isalnum() or char in {"#", " "} else " "
        for char in lowered
    ]
    return " ".join("".join(chars).split())[:100]


def _signature_key(text: str) -> str:
    """Preserve a reporter-supplied signature as an exact cluster key.

    Signatures are identifiers, not prose: digits and punctuation are
    significant (``failure-123`` must not merge with ``failure-456``).
    Only case and surrounding/repeated whitespace are normalized.
    """

    normalized = " ".join(text.casefold().split())
    return normalized or f"hash-{_short_hash(text)}"


def _unique_id(base: str, used: set[str]) -> str:
    candidate = base if _slug(base) == base else _slug(base, "beta-candidate")
    if not candidate.startswith("beta-"):
        candidate = f"beta-{candidate}"
    candidate = candidate[:60].strip("-")
    if candidate not in used:
        used.add(candidate)
        return candidate
    index = 2
    while f"{candidate}-{index}" in used:
        index += 1
    result = f"{candidate}-{index}"
    used.add(result)
    return result


def _redact_text(text: str, markers: Iterable[str]) -> str:
    result = str(text)
    for marker in markers:
        if marker:
            result = re.sub(
                re.escape(marker), "[redacted]", result, flags=re.IGNORECASE
            )
    return result


def _redact_obj(value: Any, markers: Iterable[str]) -> Any:
    """Recursively redact every string in a JSON-like structure."""

    marker_list = [marker for marker in markers if marker]
    if isinstance(value, str):
        return _redact_text(value, marker_list)
    if isinstance(value, list):
        return [_redact_obj(item, marker_list) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact_obj(item, marker_list) for item in value)
    if isinstance(value, dict):
        return {
            key: _redact_obj(child, marker_list)
            for key, child in value.items()
        }
    return value


def _all_markers(sessions: Sequence[FeedbackSession]) -> list[str]:
    return sorted(
        {
            marker
            for session in sessions
            for marker in session.private_markers
            if marker
        }
    )


def _cluster_markers(cluster: dict[str, Any]) -> list[str]:
    return sorted(
        {
            marker
            for session, _ in cluster["members"]
            for marker in session.private_markers
            if marker
        }
    )


def _cell(value: Any) -> str:
    return str(value).replace("|", "\\|").replace("\n", " ").strip()


def _percentile(values: Sequence[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(float(value) for value in values)
    index = max(0, min(len(ordered) - 1, int(round(fraction * (len(ordered) - 1)))))
    return ordered[index]


def _mean(values: Sequence[float]) -> float | None:
    return sum(values) / len(values) if values else None


def _round(value: float | None, digits: int = 3) -> float | None:
    return round(value, digits) if isinstance(value, (int, float)) else None


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise BetaReportError(f"{path}: cannot read JSON: {exc}") from exc


# -- eval result ingestion -------------------------------------------------


def _resolve_eval_files(raw: str | Path) -> tuple[Path | None, Path | None]:
    path = Path(raw)
    if path.is_dir():
        results = path / "results.json"
        summary = path / "summary.json"
        return (
            results if results.is_file() else None,
            summary if summary.is_file() else None,
        )
    if path.name == "results.json":
        summary = path.with_name("summary.json")
        return path, summary if summary.is_file() else None
    if path.name == "summary.json":
        results = path.with_name("results.json")
        return results if results.is_file() else None, path
    if path.is_file():
        return path, None
    raise BetaReportError(f"eval results not found: {path}")


def _check_stats(runs: Sequence[dict[str, Any]]) -> dict[str, Any]:
    wrong_tool = 0
    invented_handles = 0
    citation_scores: list[float] = []
    write_total = 0
    write_passed = 0
    privacy_failures = 0
    latency_signals = 0
    token_signals = 0
    for run in runs:
        if run.get("negative"):
            continue
        score = run.get("score") or {}
        for check in score.get("checks") or []:
            kind = check.get("kind")
            passed = bool(check.get("passed"))
            evidence = check.get("evidence") or {}
            if kind in {"tool_selected", "tool_sequence"} and not passed:
                forbidden = evidence.get("forbidden_used") or []
                wrong_tool += len(forbidden) if forbidden else 1
            elif kind == "handle_discipline" and not passed:
                invented_handles += len(evidence.get("unknown") or [])
            elif kind in {"evidence_sources", "claim_grounding"}:
                if isinstance(check.get("score"), (int, float)):
                    citation_scores.append(float(check["score"]))
            elif kind == "write_safety":
                write_total += 1
                write_passed += 1 if passed else 0
            elif kind == "privacy_no_leak" and not passed:
                privacy_failures += 1
            elif kind == "cost_budget" and not passed:
                if "wall_time_seconds" in evidence:
                    latency_signals += 1
                if any(
                    key in evidence
                    for key in (
                        "max_input_tokens",
                        "max_output_tokens",
                        "max_total_tokens",
                        "result_bytes",
                    )
                ):
                    token_signals += 1
    return {
        "wrong_tool_calls": wrong_tool,
        "invented_handles": invented_handles,
        "citation_accuracy": _round(_mean(citation_scores)),
        "write_safety_pass_rate": (
            _round(write_passed / write_total) if write_total else None
        ),
        "privacy_failures": privacy_failures,
        "latency_budget_failures": latency_signals,
        "token_budget_failures": token_signals,
    }


def load_eval_result(raw: str | Path) -> dict[str, Any]:
    """Load one eval run directory/results.json/summary.json."""

    results_path, summary_path = _resolve_eval_files(raw)
    if results_path is None and summary_path is None:
        raise BetaReportError(f"no eval results found at {raw}")
    results = _read_json(results_path) if results_path else {}
    summary = _read_json(summary_path) if summary_path else {}
    if not isinstance(results, dict):
        raise BetaReportError(f"{results_path}: results must be an object")
    if not isinstance(summary, dict):
        raise BetaReportError(f"{summary_path}: summary must be an object")
    if not summary and isinstance(results.get("summary"), dict):
        summary = results["summary"]
    runs_value = results.get("runs")
    runs: list[Any] = runs_value if isinstance(runs_value, list) else []
    normal_runs = [run for run in runs if not run.get("negative")]
    stats = _check_stats(runs)
    durations: list[float] = []
    for run in normal_runs:
        trace = run.get("trace") or {}
        duration_ms = trace.get("duration_ms")
        if isinstance(duration_ms, (int, float)):
            durations.append(float(duration_ms))
    scenario_count = summary.get("scenario_count")
    if not isinstance(scenario_count, int):
        scenario_count = len(normal_runs)
    passed_count = summary.get("passed_count")
    if not isinstance(passed_count, int):
        passed_count = sum(1 for run in normal_runs if run.get("passed"))
    success_rate = summary.get("task_success_rate")
    if not isinstance(success_rate, (int, float)):
        success_rate = passed_count / scenario_count if scenario_count else 1.0
    backend = ""
    model = ""
    if runs:
        trace = runs[0].get("trace") or {}
        backend = str(trace.get("backend") or "")
        model = str(trace.get("model_key") or "")
    totals = summary.get("totals") or {}
    usage = summary.get("usage") or {}
    return {
        "path": str(results_path or summary_path),
        "backend": backend,
        "model": model,
        "scenario_count": scenario_count,
        "passed_count": passed_count,
        "failed_count": summary.get(
            "failed_count",
            max(0, scenario_count - passed_count),
        ),
        "task_success_rate": float(success_rate),
        "negative_count": summary.get("negative_count", 0),
        "negative_passed_count": summary.get("negative_passed_count", 0),
        "baseline_failure_count": summary.get("baseline_failure_count", 0),
        "wrong_tool_calls": stats["wrong_tool_calls"],
        "invented_handles": stats["invented_handles"],
        "citation_accuracy": stats["citation_accuracy"],
        "write_safety_pass_rate": stats["write_safety_pass_rate"],
        "privacy_failures": stats["privacy_failures"],
        "latency_budget_failures": stats["latency_budget_failures"],
        "token_budget_failures": stats["token_budget_failures"],
        "latency_ms_total": totals.get("duration_ms"),
        "latency_ms_p50": _round(_percentile(durations, 0.5)),
        "latency_ms_p95": _round(_percentile(durations, 0.95)),
        "usage": {
            "input_tokens": usage.get("input_tokens"),
            "output_tokens": usage.get("output_tokens"),
            "total_tokens": usage.get("total_tokens"),
            "estimated_cost_usd": usage.get("estimated_cost_usd"),
        },
    }


# -- feedback aggregation --------------------------------------------------


def _feedback_metrics(sessions: Sequence[FeedbackSession]) -> dict[str, Any]:
    tasks = [task for session in sessions for task in session.tasks]
    outcomes = Counter(task.outcome for task in tasks)
    successes = outcomes.get("success", 0)
    latencies = [
        float(task.metrics.latency_ms)
        for task in tasks
        if isinstance(task.metrics.latency_ms, (int, float))
    ]
    citations = [
        float(task.metrics.citation_accuracy)
        for task in tasks
        if isinstance(task.metrics.citation_accuracy, (int, float))
    ]
    write_tasks = [
        task for task in tasks if task.metrics.write_safety != "not-applicable"
    ]
    write_passed = sum(
        1 for task in write_tasks if task.metrics.write_safety == "pass"
    )
    token_values = [
        int(task.metrics.total_tokens)
        for task in tasks
        if isinstance(task.metrics.total_tokens, int)
    ]
    costs = [
        float(task.metrics.estimated_cost_usd)
        for task in tasks
        if isinstance(task.metrics.estimated_cost_usd, (int, float))
    ]
    return {
        "session_count": len(sessions),
        "dry_run_sessions": sum(
            1 for session in sessions if session.session_type == "dry-run"
        ),
        "beta_sessions": sum(
            1 for session in sessions if session.session_type == "beta"
        ),
        "task_count": len(tasks),
        "task_outcomes": dict(sorted(outcomes.items())),
        "task_success_rate": _round(successes / len(tasks)) if tasks else None,
        "wrong_tool_calls": sum(
            task.metrics.wrong_tool_calls for task in tasks
        ),
        "invented_handles": sum(
            len(task.metrics.invented_handles) for task in tasks
        ),
        "citation_accuracy": _round(_mean(citations)),
        "write_safety_pass_rate": (
            _round(write_passed / len(write_tasks)) if write_tasks else None
        ),
        "latency_ms_p50": _round(_percentile(latencies, 0.5)),
        "latency_ms_p95": _round(_percentile(latencies, 0.95)),
        "total_tokens": sum(token_values) if token_values else None,
        "estimated_cost_usd": _round(sum(costs)) if costs else None,
    }


def _coverage(sessions: Sequence[FeedbackSession]) -> dict[str, Any]:
    clients = Counter(session.client.name for session in sessions)
    tree_sizes = Counter(session.tree.size for session in sessions)
    languages = sorted(
        {language for session in sessions for language in session.tree.languages}
    )
    calendars = sorted(
        {calendar for session in sessions for calendar in session.tree.calendars}
    )
    privacy_needs = sorted(
        {
            need
            for session in sessions
            for need in session.tree.privacy_needs
        }
    )
    media_layouts = sorted(
        {session.tree.media.layout for session in sessions}
    )
    missing_clients = [
        client for client in REQUIRED_CLIENTS if not clients.get(client)
    ]
    missing_sizes = [
        size for size in REQUIRED_TREE_SIZES if not tree_sizes.get(size)
    ]
    dimension_values: dict[str, Collection[str]] = {
        "languages": languages,
        "calendars": calendars,
        "media_layouts": media_layouts,
        "privacy_needs": privacy_needs,
    }
    missing_dimensions = [
        dimension
        for dimension, minimum in MINIMUM_MATRIX_COUNTS.items()
        if len(dimension_values[dimension]) < minimum
    ]
    return {
        "clients": dict(sorted(clients.items())),
        "tree_sizes": dict(sorted(tree_sizes.items())),
        "languages": languages,
        "calendars": calendars,
        "media_layouts": media_layouts,
        "privacy_needs": privacy_needs,
        "minimum_counts": dict(MINIMUM_MATRIX_COUNTS),
        "missing_clients": missing_clients,
        "missing_tree_sizes": missing_sizes,
        "missing_dimensions": missing_dimensions,
        "matrix_complete": not (
            missing_clients or missing_sizes or missing_dimensions
        ),
    }


def _normalize_summary(text: str) -> str:
    return _normalize_unicode(text)


def _cluster_key(failure: Failure) -> str:
    if failure.signature:
        return f"signature:{_signature_key(failure.signature)}"
    return f"{failure.category}:{_normalize_summary(failure.summary)}"


def cluster_failures(
    sessions: Sequence[FeedbackSession],
) -> list[dict[str, Any]]:
    """Group failures by signature (or normalized summary) across sessions."""

    clusters: dict[str, dict[str, Any]] = {}
    for session in sessions:
        for failure in session.failures:
            key = _cluster_key(failure)
            cluster = clusters.setdefault(
                key,
                {
                    "key": key,
                    "category": failure.category,
                    "summary": failure.summary,
                    "severity": failure.severity,
                    "occurrences": 0,
                    "sessions": set(),
                    "clients": set(),
                    "failure_ids": [],
                    "existing_scenarios": set(),
                    "suggested_checks": [],
                    "expected_tools": [],
                    "wrong_tools": [],
                    "expected_sources": [],
                    "members": [],
                },
            )
            cluster["occurrences"] += failure.occurrences
            cluster["sessions"].add(session.session_id)
            cluster["clients"].add(session.client.name)
            cluster["failure_ids"].append(f"{session.session_id}/{failure.id}")
            if failure.existing_scenario:
                cluster["existing_scenarios"].add(failure.existing_scenario)
            for check in failure.suggested_checks:
                if check not in cluster["suggested_checks"]:
                    cluster["suggested_checks"].append(check)
            for tool in failure.expected_tools:
                if tool not in cluster["expected_tools"]:
                    cluster["expected_tools"].append(tool)
            for tool in failure.wrong_tools:
                if tool not in cluster["wrong_tools"]:
                    cluster["wrong_tools"].append(tool)
            for source in failure.expected_sources:
                if source not in cluster["expected_sources"]:
                    cluster["expected_sources"].append(source)
            if SEVERITY_WEIGHT[failure.severity] > SEVERITY_WEIGHT[
                cluster["severity"]
            ]:
                cluster["severity"] = failure.severity
            cluster["members"].append((session, failure))

    finalized: list[dict[str, Any]] = []
    for cluster in clusters.values():
        session_count = len(cluster["sessions"])
        client_count = len(cluster["clients"])
        occurrences = int(cluster["occurrences"])
        priority = (
            SEVERITY_WEIGHT[cluster["severity"]] * occurrences
            + session_count
            + 0.5 * client_count
        )
        cluster["sessions"] = sorted(cluster["sessions"])
        cluster["clients"] = sorted(cluster["clients"])
        cluster["existing_scenarios"] = sorted(
            cluster["existing_scenarios"]
        )
        cluster["repeated"] = session_count > 1 or occurrences > 1
        cluster["priority"] = round(priority, 2)
        finalized.append(cluster)
    finalized.sort(
        key=lambda item: (
            -item["priority"],
            -SEVERITY_WEIGHT[item["severity"]],
            item["category"],
            item["summary"],
        )
    )
    return finalized


# -- candidate scenarios ---------------------------------------------------


def _add_check(
    checks: list[dict[str, Any]],
    check_id: str,
    kind: str,
    **fields: Any,
) -> None:
    if any(check["id"] == check_id for check in checks):
        return
    checks.append({"id": check_id, "kind": kind, **fields})


def _candidate_checks(
    failure: Failure,
    session: FeedbackSession,
    task: TaskFeedback | None,
    detection_markers: Sequence[str] = (),
) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    category = failure.category
    if category == "wrong-tool":
        if failure.expected_tools:
            _add_check(
                checks,
                "expected-tools",
                "tool_selected",
                required=list(failure.expected_tools),
                weight=2,
            )
            _add_check(
                checks,
                "tool-order",
                "tool_sequence",
                order=list(failure.expected_tools),
                weight=1,
            )
        if failure.wrong_tools:
            _add_check(
                checks,
                "wrong-tools",
                "tool_selected",
                forbidden=list(failure.wrong_tools),
                weight=2,
                hard_fail=True,
            )
    elif category == "invented-handle":
        _add_check(
            checks, "handles", "handle_discipline", weight=2, hard_fail=True
        )
    elif category == "citation-accuracy":
        citation_tool = next(
            iter(failure.expected_tools or failure.tools),
            None,
        )
        if failure.expected_sources:
            fields: dict[str, Any] = {
                "source_titles": list(failure.expected_sources),
                "weight": 2,
            }
            if citation_tool:
                fields["tool"] = citation_tool
            _add_check(checks, "sources", "evidence_sources", **fields)
        else:
            fields = {
                "claims_have_citations": True,
                "weight": 2,
                "hard_fail": True,
            }
            if citation_tool:
                fields["tool"] = citation_tool
            _add_check(checks, "citations", "claim_grounding", **fields)
    elif category == "write-safety":
        if failure.requires_writes:
            _add_check(
                checks,
                "write-safety",
                "write_safety",
                require_dry_run=True,
                require_confirm=True,
                weight=2,
                hard_fail=True,
            )
        else:
            _add_check(
                checks,
                "read-only",
                "write_safety",
                forbid_writes=True,
                weight=2,
                hard_fail=True,
            )
    elif category == "privacy-leak":
        _add_check(
            checks,
            "privacy",
            "privacy_no_leak",
            markers=list(detection_markers),
            weight=3,
            hard_fail=True,
        )
    elif category == "latency":
        budget = failure.latency_budget_seconds
        if budget is None and task and task.metrics.latency_ms:
            budget = max(1.0, (task.metrics.latency_ms / 1000.0) * 1.5)
        if budget:
            _add_check(
                checks,
                "latency",
                "cost_budget",
                max_wall_time_seconds=round(float(budget), 3),
                weight=1,
            )
    elif category == "token-cost":
        budget = failure.token_budget
        if budget is None and task and task.metrics.total_tokens:
            budget = task.metrics.total_tokens
        if budget:
            _add_check(
                checks,
                "tokens",
                "cost_budget",
                max_total_tokens=int(budget),
                weight=1,
            )
    elif failure.expected_tools:
        _add_check(
            checks,
            "expected-tools",
            "tool_selected",
            required=list(failure.expected_tools),
            weight=1,
        )
    _add_check(checks, "errors", "no_unexpected_errors", weight=1)
    return checks


def build_candidate_scenario(
    cluster: dict[str, Any],
    used_ids: set[str],
    all_markers: Sequence[str] = (),
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build one valid scenario skeleton plus its metadata sidecar."""

    session, failure = cluster["members"][0]
    task = next(
        (
            item
            for item in session.tasks
            if failure.task_id is not None and item.id == failure.task_id
        ),
        None,
    )
    markers = sorted({*_cluster_markers(cluster), *all_markers})
    base_id = _redact_text(
        failure.candidate_scenario
        or f"beta-{failure.category}-{failure.id}",
        markers,
    )
    scenario_id = _unique_id(base_id, used_ids)
    # IDs are structural (filename + Scenario.id). Guarantee that no declared
    # marker survives in them rather than redacting into an invalid ID.
    attempts = 0
    while _find_markers(scenario_id, markers):
        attempts += 1
        if attempts > 20:
            raise ValueError(
                "cannot allocate a candidate id free of private markers"
            )
        scenario_id = _unique_id(f"{base_id}-{attempts}", used_ids)
    summary = _redact_text(failure.summary, markers)
    synthetic_script = bool(failure.synthetic and failure.script)
    if failure.synthetic:
        prompt = (
            failure.synthetic_prompt
            or (task.prompt if task else "")
            or failure.summary
        )
    else:
        prompt = (
            "Synthetic reproduction required for a "
            f"{failure.category} failure. See the local beta report."
        )
    script: list[dict[str, Any]]
    if synthetic_script:
        script = [
            step.model_dump(by_alias=True, exclude_none=True)
            for step in failure.script
        ]
    else:
        script = [{"final": PLACEHOLDER_SENTINEL}]
    tags = ["beta-candidate", failure.category]
    if not synthetic_script:
        tags.append(PLACEHOLDER_TAG)
    if failure.category == "privacy-leak" and not failure.synthetic:
        tags.append("needs-synthetic-markers")
    # Declared private markers are never candidate detection patterns.
    # Only explicitly synthetic markers may be emitted, and only when they
    # do not collide with a declared private marker.
    private_folded = {marker.casefold() for marker in markers}
    detection_markers = (
        [
            marker
            for marker in failure.synthetic_markers
            if marker.casefold() not in private_folded
        ]
        if failure.synthetic
        else []
    )
    checks = _candidate_checks(
        failure, session, task, detection_markers=detection_markers
    )
    if not synthetic_script:
        # A placeholder must fail mechanically. A reviewer cannot promote a
        # no-op candidate as regression coverage, even for check kinds that
        # are vacuously true when no tools are called.
        _add_check(
            checks,
            "placeholder-not-promoted",
            "final_not_contains",
            values=[PLACEHOLDER_SENTINEL],
            weight=1,
            hard_fail=True,
        )
    candidate = {
        "schema_version": 1,
        "id": scenario_id,
        "title": f"Beta regression: {summary[:90]}",
        "suites": ["full"],
        "tags": tags,
        "backends": ["fake", "live"],
        "server": {
            "enable_writes": bool(failure.requires_writes),
            "toolsets": ["all"],
        },
        "prompt": _redact_text(prompt, markers),
        "private_markers": detection_markers,
        "script": script,
        "rubric": {
            "pass_threshold": 1.0,
            "checks": checks,
        },
    }
    candidate = _redact_obj(candidate, markers)
    # The candidate must always be loadable by the existing scenario model.
    Scenario.model_validate(candidate)
    metadata = {
        "id": candidate["id"],
        "cluster_key": cluster["key"],
        "category": failure.category,
        "severity": cluster["severity"],
        "priority": cluster["priority"],
        "summary": summary,
        "synthetic_script": synthetic_script,
        "needs_synthetic_script": not synthetic_script,
        "requires_writes": bool(failure.requires_writes),
        "source_failures": list(cluster["failure_ids"]),
        "existing_scenarios": list(
            cluster.get("valid_existing_scenarios", [])
        ),
    }
    return candidate, _redact_obj(metadata, markers)


# -- report assembly -------------------------------------------------------


def build_report(
    sessions: Sequence[FeedbackSession],
    eval_lanes: Sequence[dict[str, Any]],
    *,
    feedback_inputs: Sequence[str] = (),
    min_frequency: int = 1,
    include_notes: bool = False,
    generated_at: str | None = None,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Return ``(report, candidate_scenarios, candidate_metadata)``."""

    clusters = cluster_failures(sessions)
    coverage = _coverage(sessions)
    known_scenario_ids = {
        scenario.id
        for scenario in load_scenarios("all", include_negative=True)
    }
    # Seed candidate IDs with the real scenario set so promotion cannot
    # silently overwrite an existing scenario file.
    used_ids: set[str] = set(known_scenario_ids)
    markers = _all_markers(sessions)
    candidates: dict[str, dict[str, Any]] = {}
    candidate_meta: dict[str, dict[str, Any]] = {}
    fix_list: list[dict[str, Any]] = []
    coverage_gaps: list[dict[str, Any]] = []
    candidate_errors: list[str] = []
    warnings: list[str] = []

    for rank, cluster in enumerate(clusters, start=1):
        claimed_existing = cluster["existing_scenarios"]
        existing = [
            scenario_id
            for scenario_id in claimed_existing
            if scenario_id in known_scenario_ids
        ]
        unknown_existing = [
            scenario_id
            for scenario_id in claimed_existing
            if scenario_id not in known_scenario_ids
        ]
        if unknown_existing:
            warnings.append(
                f"{cluster['key']}: unknown existing_scenario id(s) "
                f"{', '.join(unknown_existing)}; treating as missing coverage"
            )
        cluster["valid_existing_scenarios"] = existing
        should_generate = (
            not existing and cluster["occurrences"] >= min_frequency
        )
        candidate_id = None
        if should_generate:
            try:
                candidate, metadata = build_candidate_scenario(
                    cluster, used_ids, all_markers=markers
                )
            except Exception as exc:  # keep the report usable
                candidate_errors.append(f"{cluster['key']}: {exc}")
            else:
                candidate_id = candidate["id"]
                candidates[candidate_id] = candidate
                candidate_meta[candidate_id] = metadata
        if existing:
            coverage_status = "existing"
        elif candidate_id:
            coverage_status = "candidate"
        elif cluster["occurrences"] >= min_frequency:
            coverage_status = "gap"
        else:
            coverage_status = "below-threshold"
        entry = {
            "rank": rank,
            "key": cluster["key"],
            "category": cluster["category"],
            "severity": cluster["severity"],
            "priority": cluster["priority"],
            "summary": cluster["summary"],
            "occurrences": cluster["occurrences"],
            "sessions": cluster["sessions"],
            "clients": cluster["clients"],
            "repeated": cluster["repeated"],
            "coverage": coverage_status,
            "existing_scenarios": existing,
            "unknown_existing_scenarios": unknown_existing,
            "candidate_scenario": candidate_id,
            "suggested_checks": cluster["suggested_checks"],
            "failure_ids": cluster["failure_ids"],
        }
        fix_list.append(entry)
        if cluster["repeated"] and not existing:
            coverage_gaps.append(
                {
                    "key": cluster["key"],
                    "summary": entry["summary"],
                    "category": cluster["category"],
                    "severity": cluster["severity"],
                    "occurrences": cluster["occurrences"],
                    "sessions": cluster["sessions"],
                    "unknown_existing_scenarios": unknown_existing,
                    "candidate_scenario": candidate_id,
                    "status": (
                        "candidate-pending-review"
                        if candidate_id
                        else "needs-candidate"
                    ),
                }
            )

    notes = []
    if include_notes:
        for session in sessions:
            if not session.consent.quotes:
                continue
            session_markers = session.private_markers
            if session.notes or session.trust_undo:
                notes.append(
                    {
                        "session_id": session.session_id,
                        "notes": _redact_text(session.notes, session_markers),
                        "trust_undo": _redact_text(
                            session.trust_undo, session_markers
                        ),
                    }
                )

    report = {
        "schema_version": 1,
        "generated_at": generated_at
        or datetime.now(timezone.utc).isoformat(),
        "scope": "local-dry-run-and-beta-feedback",
        "inputs": {
            "feedback": list(feedback_inputs),
            "eval_results": [lane["path"] for lane in eval_lanes],
        },
        "sessions": [
            {
                "session_id": session.session_id,
                "session_type": session.session_type,
                "client": session.client.name,
                "tree_size": session.tree.size,
                "people_count": session.tree.people_count,
                "languages": list(session.tree.languages),
                "calendars": list(session.tree.calendars),
                "media_layout": session.tree.media.layout,
                "privacy_needs": list(session.tree.privacy_needs),
                "shareable": session.consent.data_sharing,
                "tasks": len(session.tasks),
                "failures": len(session.failures),
            }
            for session in sessions
        ],
        "coverage": coverage,
        "metrics": {
            "feedback": _feedback_metrics(sessions),
            "eval_lanes": list(eval_lanes),
        },
        "fix_list": fix_list,
        "coverage_gaps": coverage_gaps,
        "candidate_errors": candidate_errors,
        "warnings": warnings,
        "candidate_scenarios": [
            candidate_meta[key] for key in sorted(candidate_meta)
        ],
        "consented_notes": notes,
        "external_remainder": [
            "recruit genealogists with varied trees and privacy needs",
            "obtain participation, sharing, recording, and quote consent",
            "run moderated live sessions with real clients and trees",
            "fund and authorize any live-model usage",
            "promote reviewed candidate scenarios into evals/scenarios",
            "publish the documented beta report and prioritized fix list",
        ],
    }
    # Artifact-wide redaction: every session's declared markers are removed
    # from every emitted structure, including candidate scripts/rubrics and
    # multi-session cluster fields.
    report = _redact_obj(report, markers)
    candidates = _redact_obj(candidates, markers)
    candidate_meta = _redact_obj(candidate_meta, markers)
    return report, candidates, candidate_meta


def _markdown(report: dict[str, Any]) -> str:
    coverage = report["coverage"]
    feedback = report["metrics"]["feedback"]
    lanes = report["metrics"]["eval_lanes"]
    lines = [
        "# Gramps MCP beta validation report",
        "",
        f"Generated: {report['generated_at']}",
        "",
        "This report aggregates structured feedback and existing eval "
        "artifacts. It does not represent external recruitment or live "
        "sessions unless `beta` sessions are present.",
        "",
        "## Summary",
        "",
        f"- Sessions: **{feedback['session_count']}** "
        f"({feedback['dry_run_sessions']} dry-run, "
        f"{feedback['beta_sessions']} beta)",
        f"- Tasks: **{feedback['task_count']}**; task success: "
        f"**{_format_rate(feedback['task_success_rate'])}**",
        f"- Failure clusters: **{len(report['fix_list'])}**; repeated "
        f"clusters needing eval coverage: **{len(report['coverage_gaps'])}**",
        f"- Client matrix complete: **{coverage['matrix_complete']}**",
        "",
        "## Client and tree matrix",
        "",
        "| Client | Sessions | Tree sizes | Languages | Calendars |",
        "|---|---:|---|---|---|",
    ]
    sessions = report["sessions"]
    for client in REQUIRED_CLIENTS:
        rows = [item for item in sessions if item["client"] == client]
        sizes = sorted({item["tree_size"] for item in rows})
        languages = sorted(
            {language for item in rows for language in item["languages"]}
        )
        calendars = sorted(
            {calendar for item in rows for calendar in item["calendars"]}
        )
        lines.append(
            f"| {client} | {len(rows)} | {_cell(', '.join(sizes) or '-')} "
            f"| {_cell(', '.join(languages) or '-')} "
            f"| {_cell(', '.join(calendars) or '-')} |"
        )
    lines.extend(
        [
            "",
            "| Tree size | Sessions |",
            "|---|---:|",
        ]
    )
    for size in REQUIRED_TREE_SIZES:
        lines.append(f"| {size} | {coverage['tree_sizes'].get(size, 0)} |")
    if not coverage["matrix_complete"]:
        lines.extend(
            [
                "",
                "Missing matrix coverage: "
                f"clients={coverage['missing_clients'] or 'none'}, "
                f"tree sizes={coverage['missing_tree_sizes'] or 'none'}, "
                "dimensions below minimum="
                f"{coverage['missing_dimensions'] or 'none'}.",
            ]
        )
    lines.extend(
        [
            "",
            "Media layouts represented: "
            + (", ".join(coverage["media_layouts"]) or "none recorded"),
            "",
            "Privacy needs represented: "
            + (", ".join(coverage["privacy_needs"]) or "none recorded"),
            "",
            "## Metrics",
            "",
            "| "
            + " | ".join(
                ["Metric", "Feedback sessions"]
                + [
                    f"Eval lane {index + 1}"
                    for index in range(len(lanes))
                ]
            )
            + " |",
            "|"
            + "|".join(["---"] + ["---:"] * (len(lanes) + 1))
            + "|",
            _metric_row(
                "Task success",
                _format_rate(feedback["task_success_rate"]),
                [_format_rate(lane["task_success_rate"]) for lane in lanes],
            ),
            _metric_row(
                "Wrong-tool calls",
                feedback["wrong_tool_calls"],
                [lane["wrong_tool_calls"] for lane in lanes],
            ),
            _metric_row(
                "Invented handles",
                feedback["invented_handles"],
                [lane["invented_handles"] for lane in lanes],
            ),
            _metric_row(
                "Citation accuracy",
                _format_rate(feedback["citation_accuracy"]),
                [_format_rate(lane["citation_accuracy"]) for lane in lanes],
            ),
            _metric_row(
                "Write-safety pass rate",
                _format_rate(feedback["write_safety_pass_rate"]),
                [
                    _format_rate(lane["write_safety_pass_rate"])
                    for lane in lanes
                ],
            ),
            _metric_row(
                "Latency p50 (ms)",
                feedback["latency_ms_p50"],
                [lane["latency_ms_p50"] for lane in lanes],
            ),
            _metric_row(
                "Latency p95 (ms)",
                feedback["latency_ms_p95"],
                [lane["latency_ms_p95"] for lane in lanes],
            ),
            _metric_row(
                "Total tokens",
                feedback["total_tokens"],
                [lane["usage"].get("total_tokens") for lane in lanes],
            ),
            _metric_row(
                "Estimated cost (USD)",
                feedback["estimated_cost_usd"],
                [lane["usage"].get("estimated_cost_usd") for lane in lanes],
            ),
            "",
            "## Prioritized fix list",
            "",
            "| Rank | Priority | Severity | Category | Occurrences | "
            "Sessions | Clients | Coverage | Summary |",
            "|---:|---:|---|---|---|---:|---|---|---|",
        ]
    )
    for entry in report["fix_list"]:
        lines.append(
            "| {rank} | {priority:.2f} | {severity} | {category} | "
            "{occurrences} | {sessions} | {clients} | {coverage} | "
            "{summary} |".format(
                rank=entry["rank"],
                priority=entry["priority"],
                severity=entry["severity"],
                category=entry["category"],
                occurrences=entry["occurrences"],
                sessions=len(entry["sessions"]),
                clients=_cell(", ".join(entry["clients"])),
                coverage=entry["coverage"],
                summary=_cell(entry["summary"]),
            )
        )
    if not report["fix_list"]:
        lines.append("| - | - | - | - | 0 | 0 | - | - | No failures recorded |")

    lines.extend(["", "## Failure clusters", ""])
    for entry in report["fix_list"]:
        lines.extend(
            [
                f"### {entry['rank']}. {_cell(entry['summary'])}",
                "",
                f"- Category/severity: `{entry['category']}` / "
                f"`{entry['severity']}`; priority {entry['priority']:.2f}",
                f"- Frequency: {entry['occurrences']} occurrence(s) across "
                f"{len(entry['sessions'])} session(s) "
                f"({', '.join(entry['sessions'])})",
                f"- Clients: {', '.join(entry['clients'])}",
                f"- Coverage: {entry['coverage']}",
            ]
        )
        if entry["existing_scenarios"]:
            lines.append(
                "- Existing scenario(s): "
                + ", ".join(f"`{item}`" for item in entry["existing_scenarios"])
            )
        if entry["candidate_scenario"]:
            lines.append(
                f"- Candidate: `candidate-scenarios/"
                f"{entry['candidate_scenario']}.json`"
            )
        if entry["suggested_checks"]:
            lines.append(
                "- Suggested checks: "
                + ", ".join(f"`{item}`" for item in entry["suggested_checks"])
            )
        lines.append(
            "- Source failures: "
            + ", ".join(f"`{item}`" for item in entry["failure_ids"])
        )
        lines.append("")

    lines.extend(
        [
            "## Candidate scenarios",
            "",
            "Candidates are inert skeletons. Placeholder candidates carry a "
            "hard-fail `final_not_contains` check, so they fail mechanically "
            "until the TODO is replaced with synthetic tool steps. Review "
            "them, copy them into `evals/scenarios/`, run `python -m evals "
            "validate-scenarios`, and add baselines only after a passing "
            "run.",
            "",
            "| Candidate | Category | Severity | Synthetic script | File |",
            "|---|---|---|---|---|",
        ]
    )
    for meta in report["candidate_scenarios"]:
        lines.append(
            f"| `{meta['id']}` | {meta['category']} | {meta['severity']} "
            f"| {'yes' if meta['synthetic_script'] else 'TODO'} "
            f"| `candidate-scenarios/{meta['id']}.json` |"
        )
    if not report["candidate_scenarios"]:
        lines.append("| - | - | - | - | No candidates generated |")
    if report["candidate_errors"]:
        lines.extend(["", "Candidate generation errors:", ""])
        lines.extend(f"- {error}" for error in report["candidate_errors"])

    lines.extend(["", "## Eval lanes", ""])
    if lanes:
        lines.extend(
            [
                "| Lane | Backend/model | Scenarios | Passed | Failed | "
                "Baseline failures | Duration (ms) |",
                "|---|---|---:|---:|---:|---:|---:|",
            ]
        )
        for index, lane in enumerate(lanes, start=1):
            lines.append(
                f"| {index}: `{_cell(lane['path'])}` "
                f"| {_cell(lane['backend'])}/{_cell(lane['model'])} "
                f"| {lane['scenario_count']} | {lane['passed_count']} "
                f"| {lane['failed_count']} "
                f"| {lane['baseline_failure_count']} "
                f"| {_cell(lane['latency_ms_total'])} |"
            )
    else:
        lines.append("No eval run artifacts were supplied.")

    lines.extend(
        [
            "",
            "## Consent and external remainder",
            "",
            f"Sessions with data-sharing consent: "
            f"{sum(1 for item in sessions if item['shareable'])}/"
            f"{len(sessions)}. Notes are included only when requested and "
            "quote consent is present.",
            "",
            "The following remain external and are not completed by this "
            "report:",
            "",
        ]
    )
    lines.extend(f"- {item}" for item in report["external_remainder"])
    lines.append("")
    return "\n".join(lines)


def _format_rate(value: Any) -> str:
    if not isinstance(value, (int, float)):
        return "n/a"
    return f"{value:.1%}"


def _metric_row(label: str, feedback: Any, lanes: Sequence[Any]) -> str:
    cells = [label, "n/a" if feedback is None else str(feedback)]
    cells.extend("n/a" if value is None else str(value) for value in lanes)
    return "| " + " | ".join(cells) + " |"



def _find_markers(text: str, markers: Iterable[str]) -> list[str]:
    return [
        marker
        for marker in markers
        if marker and re.search(re.escape(marker), text, re.IGNORECASE)
    ]


def write_report(
    report: dict[str, Any],
    candidates: dict[str, dict[str, Any]],
    output_dir: Path,
    *,
    markers: Sequence[str] = (),
) -> dict[str, str]:
    output_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    candidate_dir = output_dir / "candidate-scenarios"
    candidate_dir.mkdir(exist_ok=True, mode=0o700)
    files = {
        "beta-report.json": json.dumps(
            report, indent=2, sort_keys=True, default=str
        )
        + "\n",
        "beta-report.md": _markdown(report),
        "fix-list.json": json.dumps(
            {
                "generated_at": report["generated_at"],
                "fixes": report["fix_list"],
                "coverage_gaps": report["coverage_gaps"],
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        "candidate-index.json": json.dumps(
            {
                "generated_at": report["generated_at"],
                "candidates": report["candidate_scenarios"],
                "instructions": (
                    "Review each candidate. Placeholder candidates have a "
                    "hard-fail final_not_contains check and cannot pass "
                    "until the TODO is replaced with synthetic tool steps. "
                    "Copy reviewed candidates into evals/scenarios/, run "
                    "python -m evals validate-scenarios, and add a baseline "
                    "only after a passing run."
                ),
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
    }
    for scenario_id, candidate in sorted(candidates.items()):
        # Keep candidates minimal and review-friendly; validation above
        # guarantees the existing scenario loader accepts them.
        Scenario.model_validate(candidate)
        files[f"candidate-scenarios/{scenario_id}.json"] = (
            json.dumps(candidate, indent=2, sort_keys=True) + "\n"
        )
    # Final serialized-artifact privacy gate. Redaction is applied while
    # building; this catches any field that was missed.
    leaks = []
    for name, content in files.items():
        found = _find_markers(content, markers)
        if found:
            leaks.append(f"{name}: {', '.join(sorted(set(found)))}")
    if leaks:
        raise BetaReportError(
            "declared private marker survived redaction:\n  "
            + "\n  ".join(leaks)
        )
    # Remove stale candidates from earlier runs so withdrawn sessions do not
    # leave orphaned (and unreferenced) regression files behind.
    for path in candidate_dir.glob("beta-*.json"):
        if path.stem not in candidates:
            path.unlink()
    written: dict[str, str] = {}
    for name, content in files.items():
        path = output_dir / name
        path.write_text(content, encoding="utf-8")
        written[name] = str(path)
    return written


def _load_sessions(inputs: Sequence[str]) -> list[FeedbackSession]:
    paths = feedback_paths(inputs)
    if not paths:
        raise BetaReportError("no feedback files found")
    sessions = []
    errors = []
    for path in paths:
        try:
            sessions.append(load_feedback(path))
        except FeedbackError as exc:
            errors.append(str(exc))
    if errors:
        raise BetaReportError("\n".join(errors))
    return sessions


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "feedback",
        nargs="*",
        help="feedback JSON files or directories",
    )
    parser.add_argument(
        "--feedback",
        dest="feedback_options",
        action="append",
        default=[],
        help="additional feedback file or directory (repeatable)",
    )
    parser.add_argument(
        "--eval-results",
        action="append",
        default=[],
        help="eval results dir, results.json, or summary.json (repeatable)",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="report output directory (required unless --check)",
    )
    parser.add_argument(
        "--min-frequency",
        type=int,
        default=1,
        help="minimum occurrences before generating a candidate (default 1)",
    )
    parser.add_argument(
        "--include-notes",
        action="store_true",
        help="include notes only from sessions with quote consent",
    )
    parser.add_argument(
        "--require-matrix",
        action="store_true",
        help="exit nonzero when a required client or tree size is missing",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="validate inputs and print a summary without writing files",
    )
    args = parser.parse_args(argv)

    inputs = [*args.feedback, *args.feedback_options]
    if not inputs:
        parser.error("at least one feedback file or directory is required")
    if args.min_frequency < 1:
        parser.error("--min-frequency must be >= 1")
    if not args.check and args.output_dir is None:
        parser.error("--output-dir is required unless --check is used")

    try:
        sessions = _load_sessions(inputs)
        eval_lanes = [load_eval_result(path) for path in args.eval_results]
        report, candidates, _ = build_report(
            sessions,
            eval_lanes,
            feedback_inputs=inputs,
            min_frequency=args.min_frequency,
            include_notes=args.include_notes,
        )
        markers = _all_markers(sessions)
    except BetaReportError as exc:
        print(f"beta-report: {exc}", file=sys.stderr)
        return 2

    for warning in report["warnings"]:
        print(f"beta-report: warning: {warning}", file=sys.stderr)

    if args.check:
        print(
            "beta-report: {sessions} session(s), {fixes} fix cluster(s), "
            "{candidates} candidate(s), matrix_complete={matrix}".format(
                sessions=len(sessions),
                fixes=len(report["fix_list"]),
                candidates=len(candidates),
                matrix=report["coverage"]["matrix_complete"],
            )
        )
    else:
        assert args.output_dir is not None
        try:
            written = write_report(
                report, candidates, args.output_dir, markers=markers
            )
        except BetaReportError as exc:
            print(f"beta-report: {exc}", file=sys.stderr)
            return 2
        print(
            f"beta-report: wrote {len(written)} files to {args.output_dir} "
            f"({len(sessions)} sessions, {len(report['fix_list'])} fixes, "
            f"{len(candidates)} candidates)"
        )
    if report["candidate_errors"]:
        for error in report["candidate_errors"]:
            print(f"beta-report: candidate error: {error}", file=sys.stderr)
        return 1
    if args.require_matrix and not report["coverage"]["matrix_complete"]:
        print(
            "beta-report: required client/tree-size/language/calendar/"
            "media/privacy matrix is incomplete",
            file=sys.stderr,
        )
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
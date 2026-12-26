#!/usr/bin/env python3
"""Fail when benchmark results exceed their declared budgets.

The scale harness records deterministic request/count budgets as hard gates.
Latency and RSS budgets are noisy on shared CI runners, so this gate ignores
them unless ``--include-latency`` / ``--include-memory`` is passed.  The
script reads the JSON produced by::

    python -m benchmarks --profile ci --output results.json

It never runs the benchmarks itself and never mutates the results file.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

COUNT_MAX_CHECKS = (
    ("max_http_requests", "http_requests", "metrics"),
    ("max_logical_gets", "logical_gets", "metrics"),
    ("max_duplicate_requests", "duplicate_requests", "metrics"),
    ("max_embedding_requests", "embedding_requests", "metrics"),
    ("max_sql_statements", "sql_statements", "metrics"),
    ("max_empty_trailing_pages", "empty_trailing_pages", "metrics"),
    ("max_examined_pairs", "examined_pairs", "extra"),
    ("max_warm_http_requests", "warm_http_requests", "extra"),
    ("max_concurrent_http_requests", "concurrent_http_requests", "extra"),
)
LATENCY_MAX_CHECKS = (
    ("max_p95_ms", "latency_p95_ms", "metrics"),
    ("max_cpu_seconds", "cpu_seconds", "metrics"),
    ("max_warm_p95_ms", "warm_p95_ms", "extra"),
)
MEMORY_MAX_CHECKS = (
    ("max_rss_mb", "peak_rss_delta_mb", "metrics"),
    ("max_tracemalloc_mb", "tracemalloc_peak_mb", "metrics"),
)


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _metric(result: dict[str, Any], key: str, section: str) -> float | None:
    container = result.get(section)
    if not isinstance(container, dict):
        return None
    return _number(container.get(key))


def _check_max(
    violations: list[str],
    label: str,
    actual: float | None,
    limit: Any,
) -> None:
    if actual is None or limit is None:
        return
    if actual > float(limit):
        violations.append(f"{label}: {actual:g} > {float(limit):g}")


def _check_min(
    violations: list[str],
    label: str,
    actual: float | None,
    limit: Any,
) -> None:
    if actual is None or limit is None:
        return
    if actual < float(limit):
        violations.append(f"{label}: {actual:g} < {float(limit):g}")


def evaluate_result(
    result: dict[str, Any],
    *,
    include_latency: bool,
    include_memory: bool,
) -> list[str]:
    """Return budget violations for one scenario result."""

    budget = result.get("budget")
    if not isinstance(budget, dict):
        return ["missing budget block"]

    # The harness records only asserted budget fields; an absent key means
    # "not asserted", which is distinct from the dataclass's default values.
    def limit(name: str) -> Any:
        return budget.get(name)

    violations: list[str] = []
    for budget_key, metric_key, section in COUNT_MAX_CHECKS:
        _check_max(
            violations,
            metric_key,
            _metric(result, metric_key, section),
            limit(budget_key),
        )
    if limit("max_sql_statements_per_document") is not None:
        documents = _metric(result, "documents", "extra")
        statements = _metric(result, "sql_statements", "metrics")
        if documents and statements is not None:
            _check_max(
                violations,
                "sql_statements_per_document",
                statements / documents,
                limit("max_sql_statements_per_document"),
            )
    warm_ratio = _metric(result, "warm_cache_hit_ratio", "extra")
    _check_min(
        violations,
        "cache_hit_ratio",
        warm_ratio
        if warm_ratio is not None
        else _metric(result, "cache_hit_ratio", "metrics"),
        limit("min_cache_hit_ratio"),
    )
    if include_latency:
        for budget_key, metric_key, section in LATENCY_MAX_CHECKS:
            _check_max(
                violations,
                metric_key,
                _metric(result, metric_key, section),
                limit(budget_key),
            )
        _check_min(
            violations,
            "docs_per_second",
            _metric(result, "docs_per_second", "extra"),
            limit("min_docs_per_second"),
        )
    if include_memory:
        for budget_key, metric_key, section in MEMORY_MAX_CHECKS:
            _check_max(
                violations,
                metric_key,
                _metric(result, metric_key, section),
                limit(budget_key),
            )
    return violations


def _selected(names: Iterable[str], wanted: set[str]) -> bool:
    return not wanted or any(name in wanted for name in names)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results", type=Path, help="benchmark results JSON")
    parser.add_argument(
        "--scenario",
        default="",
        help="comma-separated scenario names to check (default: all)",
    )
    parser.add_argument(
        "--profile",
        default=None,
        help="require results to come from this benchmark profile",
    )
    parser.add_argument(
        "--require-scenarios",
        default="",
        help="comma-separated scenarios that must be present",
    )
    parser.add_argument(
        "--include-latency",
        action="store_true",
        help="enforce p95/CPU/throughput budgets (noisy on shared runners)",
    )
    parser.add_argument(
        "--include-memory",
        action="store_true",
        help="enforce RSS/tracemalloc budgets (noisy on shared runners)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="emit a machine-readable summary",
    )
    args = parser.parse_args(argv)

    try:
        payload = json.loads(args.results.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"Could not read {args.results}: {exc}", file=sys.stderr)
        return 2
    if not isinstance(payload, dict):
        print("Benchmark results must be a JSON object", file=sys.stderr)
        return 2

    if args.profile is not None:
        actual_profile = (payload.get("run_identity") or {}).get("profile")
        if actual_profile != args.profile:
            print(
                f"profile mismatch: expected {args.profile!r}, "
                f"found {actual_profile!r}",
                file=sys.stderr,
            )
            return 2

    results = payload.get("scenarios")
    if not isinstance(results, list) or not results:
        print("Benchmark results contain no scenarios", file=sys.stderr)
        return 2

    wanted = {item.strip() for item in args.scenario.split(",") if item.strip()}
    required = {
        item.strip()
        for item in args.require_scenarios.split(",")
        if item.strip()
    }
    present = {
        str(item.get("scenario"))
        for item in results
        if isinstance(item, dict)
    }
    missing = sorted(required - present)
    if missing:
        print(
            f"Missing required scenarios: {', '.join(missing)}",
            file=sys.stderr,
        )
        return 2

    failures: list[dict[str, Any]] = []
    checked = 0
    for result in results:
        if not isinstance(result, dict):
            continue
        name = str(result.get("scenario") or "unknown")
        if not _selected([name], wanted):
            continue
        checked += 1
        violations = evaluate_result(
            result,
            include_latency=args.include_latency,
            include_memory=args.include_memory,
        )
        if violations:
            failures.append({"scenario": name, "violations": violations})

    summary = {
        "results": str(args.results),
        "profile": (payload.get("run_identity") or {}).get("profile"),
        "checked": checked,
        "include_latency": args.include_latency,
        "include_memory": args.include_memory,
        "failures": failures,
        "ok": not failures,
    }
    if args.json:
        print(json.dumps(summary, sort_keys=True))
    else:
        for failure in failures:
            for violation in failure["violations"]:
                print(f"{failure['scenario']}: {violation}")
        if not failures:
            print(
                f"Budget gate passed for {checked} scenario(s) "
                f"(latency={'on' if args.include_latency else 'off'}, "
                f"memory={'on' if args.include_memory else 'off'})."
            )
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
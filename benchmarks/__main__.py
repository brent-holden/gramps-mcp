"""CLI for the scale benchmark harness.

Examples:
    python -m benchmarks --profile ci
    python -m benchmarks --profile medium --scenario semantic-index-full
    python -m benchmarks --profile ci --assert-budgets --output results.json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .harness import (
    SCENARIO_NAMES,
    ScenarioOptions,
    _worker_main,
    format_summary,
    run_suite,
)
from .synthetic_tree import PROFILE_DEFAULTS


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m benchmarks",
        description="Run deterministic scale/performance benchmarks.",
    )
    parser.add_argument(
        "--profile",
        default="ci",
        choices=sorted(PROFILE_DEFAULTS),
        help="Synthetic tree profile (default: ci).",
    )
    parser.add_argument(
        "--scenario",
        action="append",
        default=[],
        help=(
            "Scenario name; repeat or comma-separate. Default: all scenarios "
            f"applicable to the profile ({', '.join(SCENARIO_NAMES)})."
        ),
    )
    parser.add_argument(
        "--assert-budgets",
        action="store_true",
        help="Exit non-zero when a deterministic or nightly budget is exceeded.",
    )
    parser.add_argument(
        "--baseline",
        type=Path,
        help="Previous benchmark JSON to compare against.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        help="Write the full JSON result to this path ('-' for stdout).",
    )
    parser.add_argument(
        "--repetitions",
        type=int,
        default=1,
        help="Runs per scenario; the median wall-clock run is reported.",
    )
    parser.add_argument(
        "--latency-ms",
        type=float,
        default=0.0,
        help="Injected per-request server latency.",
    )
    parser.add_argument(
        "--production-throttle",
        action="store_true",
        help="Keep the client's 50 ms request spacing (off by default).",
    )
    parser.add_argument(
        "--transport",
        choices=("mock", "http"),
        default="mock",
        help="MockTransport (fast) or loopback HTTP (end-to-end).",
    )
    parser.add_argument(
        "--embedding-batch-size",
        type=int,
        default=32,
        help="Embedding batch size for semantic scenarios.",
    )
    parser.add_argument(
        "--semantic-page-size",
        type=int,
        default=200,
        help="Page size for semantic index listing.",
    )
    parser.add_argument(
        "--no-tracemalloc",
        action="store_true",
        help="Disable tracemalloc peak measurement.",
    )
    parser.add_argument(
        "--tree-dir",
        type=Path,
        help="Reuse/generate the synthetic tree in this directory.",
    )
    parser.add_argument(
        "--keep-tree",
        action="store_true",
        help="Keep temporary tree/work directories after the run.",
    )
    parser.add_argument(
        "--baseline-latency-tolerance",
        type=float,
        default=0.15,
        help="Allowed latency regression versus --baseline (default 15%%).",
    )
    parser.add_argument(
        "--baseline-memory-tolerance",
        type=float,
        default=0.10,
        help="Allowed RSS regression versus --baseline (default 10%%).",
    )
    # Hidden worker arguments used for per-scenario subprocess isolation.
    parser.add_argument("--_worker-scenario", dest="worker_scenario")
    parser.add_argument("--_worker-tree", dest="worker_tree")
    parser.add_argument("--_worker-workdir", dest="worker_workdir")
    parser.add_argument("--_worker-output", dest="worker_output")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.worker_scenario:
        if not (args.worker_tree and args.worker_workdir and args.worker_output):
            parser.error("worker mode requires tree, workdir, and output")
        return _worker_main(args)

    scenarios: list[str] = []
    for value in args.scenario:
        scenarios.extend(item.strip() for item in value.split(",") if item.strip())
    options = ScenarioOptions(
        profile=args.profile,
        transport=args.transport,
        latency_ms=args.latency_ms,
        production_throttle=args.production_throttle,
        track_memory=not args.no_tracemalloc,
        embedding_batch_size=args.embedding_batch_size,
        semantic_page_size=args.semantic_page_size,
    )
    payload = run_suite(
        profile=args.profile,
        scenarios=scenarios,
        repetitions=max(1, args.repetitions),
        options=options,
        output=args.output if args.output != Path("-") else None,
        baseline=args.baseline,
        assert_budgets=args.assert_budgets,
        latency_tolerance=args.baseline_latency_tolerance,
        memory_tolerance=args.baseline_memory_tolerance,
        keep_tree=args.keep_tree,
        tree_dir=args.tree_dir,
    )
    if args.output == Path("-"):
        print(json.dumps(payload, sort_keys=True, indent=2))
    else:
        print(format_summary(payload))
        if args.output is not None:
            # Re-write so budget_failures (added after the run) is included.
            args.output.write_text(
                json.dumps(payload, sort_keys=True, indent=2) + "\n",
                encoding="utf-8",
            )
    failures = payload.get("budget_failures") or []
    if failures:
        print("\nBudget failures:", file=sys.stderr)
        for failure in failures:
            print(f"  {failure}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

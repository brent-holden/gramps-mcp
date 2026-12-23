"""Command-line interface: run, validate, list, score, and replay."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .baselines import BaselineError
from .config import (
    DEFAULT_FIXTURE_PATH,
    DEFAULT_RESULTS_DIR,
    EvalConfigError,
    InfrastructureError,
)
from .runner import run_scenario, run_suite
from .scenarios import (
    Scenario,
    load_negative_scenarios,
    load_scenarios,
    scenario_paths,
    validate_scenarios,
)
from .scoring import score_scenario
from .transcript import read_transcript, trace_from_transcript


def _all_scenarios() -> list[Scenario]:
    return load_scenarios("all", include_negative=True)


def _find_scenario(scenario_id: str) -> Scenario:
    for scenario in _all_scenarios():
        if scenario.id == scenario_id:
            return scenario
    raise EvalConfigError(f"Unknown scenario: {scenario_id}")


def _fixture_requirement_errors(scenarios: list[Scenario]) -> list[str]:
    errors: list[str] = []
    try:
        fixture = json.loads(
            DEFAULT_FIXTURE_PATH.read_text(encoding="utf-8")
        )
    except (OSError, ValueError) as exc:
        return [f"Cannot load fake fixture: {exc}"]
    gedcom = DEFAULT_FIXTURE_PATH.parent.parent.parent / (
        "tests/fixtures/integration.ged"
    )
    if gedcom.is_file():
        digest = hashlib.sha256(gedcom.read_bytes()).hexdigest()
        if fixture.get("source_sha256") != digest:
            errors.append(
                "fake_tree.json source_sha256 does not match "
                "tests/fixtures/integration.ged; recapture the fixture"
            )
    objects = fixture.get("objects") or {}
    for scenario in scenarios:
        for requirement in scenario.requires:
            records = objects.get(requirement.object_type, [])
            if not any(
                _matches_requirement(record, requirement)
                for record in records
            ):
                errors.append(
                    f"{scenario.id}: required {requirement.object_type} "
                    f"{requirement.name or requirement.title or requirement.gramps_id} "
                    "is absent from fake_tree.json"
                )
    return errors


def _matches_requirement(record: dict[str, Any], requirement: Any) -> bool:
    if requirement.gramps_id and record.get("gramps_id") == requirement.gramps_id:
        return True
    if requirement.title and record.get("title") == requirement.title:
        return True
    if requirement.name:
        name = record.get("primary_name") or {}
        surnames = " ".join(
            str(item.get("surname") or "")
            for item in name.get("surname_list") or []
            if isinstance(item, dict)
        )
        full_name = f"{name.get('first_name', '')} {surnames}".strip()
        if full_name == requirement.name:
            return True
    return False


def _select_scenarios(args: argparse.Namespace) -> list[Scenario]:
    if args.scenario:
        return [_find_scenario(item) for item in args.scenario]
    if args.suite == "negative":
        return load_negative_scenarios()
    return load_scenarios(args.suite)


def _default_output_dir(args: argparse.Namespace) -> Path:
    if args.output_dir:
        return Path(args.output_dir)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return DEFAULT_RESULTS_DIR / f"{stamp}_{args.suite}_{args.backend}_{args.model}"


async def _run(args: argparse.Namespace) -> int:
    scenarios = _select_scenarios(args)
    if not scenarios:
        raise EvalConfigError("No scenarios matched the selection")
    unsupported = [
        scenario.id
        for scenario in scenarios
        if args.backend not in scenario.backends
    ]
    if unsupported:
        raise EvalConfigError(
            f"Scenarios do not support backend {args.backend}: "
            + ", ".join(unsupported)
        )
    replay_events = None
    if args.model == "replay":
        if not args.transcript:
            raise EvalConfigError("--model replay requires --transcript")
        replay_events = read_transcript(Path(args.transcript))
    result = await run_suite(
        scenarios,
        backend=args.backend,
        adapter=args.model,
        provider_model=args.model_name,
        replay_events=replay_events,
        assert_baseline=args.assert_baseline,
        update_baseline=args.update_baseline,
        report_only=args.report_only,
        output_dir=_default_output_dir(args),
        repeat=args.repeat,
        max_turns=args.max_turns,
        max_tool_calls=args.max_tool_calls,
    )
    summary_path = Path(result.output_dir or "") / "summary.json"
    if summary_path.is_file():
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
        if summary["scenario_count"] == 0 and summary["negative_count"]:
            print(
                "evals: {passed}/{total} mutation scenarios caught; "
                "exit {code}".format(
                    passed=summary["negative_passed_count"],
                    total=summary["negative_count"],
                    code=result.exit_code,
                )
            )
        else:
            print(
                "evals: {passed}/{total} scenarios passed "
                "(task success {rate:.1%}); exit {code}".format(
                    passed=summary["passed_count"],
                    total=summary["scenario_count"],
                    rate=summary["task_success_rate"],
                    code=result.exit_code,
                )
            )
        if summary.get("baseline_failure_count"):
            print(
                f"evals: {summary['baseline_failure_count']} baseline "
                "regression(s)"
            )
    for error in result.errors:
        print(f"evals: {error}", file=sys.stderr)
    return result.exit_code


def _validate(_args: argparse.Namespace) -> int:
    errors = validate_scenarios()
    if errors:
        for error in errors:
            print(f"error: {error}", file=sys.stderr)
        return 2
    try:
        scenarios = _all_scenarios()
        errors.extend(_fixture_requirement_errors(scenarios))
    except Exception as exc:
        print(f"error: could not load scenarios: {exc}", file=sys.stderr)
        return 2
    if errors:
        for error in errors:
            print(f"error: {error}", file=sys.stderr)
        return 2
    print(
        f"validated {len(scenarios)} scenarios "
        f"({len(scenario_paths())} files)"
    )
    return 0


def _list(args: argparse.Namespace) -> int:
    scenarios = (
        load_negative_scenarios()
        if args.suite == "negative"
        else load_scenarios(args.suite, include_negative=args.all)
    )
    for scenario in scenarios:
        print(
            "\t".join(
                [
                    scenario.id,
                    ",".join(scenario.suites),
                    ",".join(scenario.tags),
                    ",".join(scenario.backends),
                    "negative" if scenario.negative else "normal",
                ]
            )
        )
    return 0


def _load_transcript_scenario(args: argparse.Namespace) -> Scenario:
    if args.scenario:
        return _find_scenario(args.scenario)
    events = read_transcript(Path(args.transcript))
    started = next(
        (event for event in events if event.get("event") == "run_started"),
        {},
    )
    scenario_id = started.get("scenario_id")
    if not scenario_id:
        raise EvalConfigError(
            "Transcript has no scenario_id; pass --scenario explicitly"
        )
    return _find_scenario(str(scenario_id))


def _score_transcript(args: argparse.Namespace) -> int:
    scenario = _load_transcript_scenario(args)
    events = read_transcript(Path(args.transcript))
    trace = trace_from_transcript(events, scenario)
    score = score_scenario(scenario, trace)
    print(json.dumps(score.to_dict(), indent=2, sort_keys=True))
    return 0 if score.passed else 1


async def _replay(args: argparse.Namespace) -> int:
    scenario = _load_transcript_scenario(args)
    events = read_transcript(Path(args.transcript))
    output_dir = (
        Path(args.output_dir)
        if args.output_dir
        else DEFAULT_RESULTS_DIR
        / f"replay_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"
    )
    run = await run_scenario(
        scenario,
        backend=args.backend,
        adapter="replay",
        replay_events=events,
        output_dir=output_dir,
    )
    print(json.dumps(run.score.to_dict(), indent=2, sort_keys=True))
    return 0 if run.score.passed else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m evals",
        description="Gramps MCP evaluation harness",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    run = subparsers.add_parser("run", help="run evaluation scenarios")
    run.add_argument(
        "--suite",
        choices=["smoke", "full", "all", "negative"],
        default="smoke",
    )
    run.add_argument(
        "--backend", choices=["fake", "live"], default="fake"
    )
    run.add_argument(
        "--model",
        choices=["scripted", "replay", "openai", "anthropic"],
        default="scripted",
    )
    run.add_argument("--model-name", default=None)
    run.add_argument(
        "--scenario",
        action="append",
        help="run only this scenario id (repeatable)",
    )
    run.add_argument("--assert-baseline", action="store_true")
    run.add_argument("--update-baseline", action="store_true")
    run.add_argument("--report-only", action="store_true")
    run.add_argument("--repeat", type=int, default=1)
    run.add_argument("--output-dir", default=None)
    run.add_argument("--transcript", default=None)
    run.add_argument("--max-turns", type=int, default=12)
    run.add_argument("--max-tool-calls", type=int, default=24)
    run.set_defaults(func=lambda args: asyncio.run(_run(args)))

    validate = subparsers.add_parser(
        "validate-scenarios", help="validate scenario JSON and fixtures"
    )
    validate.set_defaults(func=_validate)

    list_parser = subparsers.add_parser(
        "list-scenarios", help="list available scenarios"
    )
    list_parser.add_argument(
        "--suite", choices=["smoke", "full", "all", "negative"], default="all"
    )
    list_parser.add_argument("--all", action="store_true")
    list_parser.set_defaults(func=_list)

    score = subparsers.add_parser(
        "score-transcript", help="re-score a saved transcript"
    )
    score.add_argument("transcript")
    score.add_argument("--scenario", default=None)
    score.set_defaults(func=_score_transcript)

    replay = subparsers.add_parser(
        "replay", help="replay recorded model turns"
    )
    replay.add_argument("transcript")
    replay.add_argument("--scenario", default=None)
    replay.add_argument(
        "--backend", choices=["fake", "live"], default="fake"
    )
    replay.add_argument("--output-dir", default=None)
    replay.set_defaults(func=lambda args: asyncio.run(_replay(args)))
    return parser


def main(argv: list[str] | None = None) -> int:
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("mcp").setLevel(logging.WARNING)
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (EvalConfigError, BaselineError) as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 2
    except InfrastructureError as exc:
        print(f"infrastructure error: {exc}", file=sys.stderr)
        return 3
    except KeyboardInterrupt:
        return 130
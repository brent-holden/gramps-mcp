"""JSON, Markdown, JUnit, and GitHub step-summary reporting."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape, quoteattr

from .baselines import git_info
from .redaction import Redactor
from .runner import SuiteResult
from .scenarios import scenario_to_json
from .transcript import write_private_file


def _normal_runs(result: SuiteResult) -> list[Any]:
    return [run for run in result.runs if not run.scenario.negative]


def build_summary(result: SuiteResult) -> dict[str, Any]:
    normal = _normal_runs(result)
    negative = [run for run in result.runs if run.scenario.negative]
    passed = [run for run in normal if run.passed]
    baseline_failures = [
        run
        for run in normal
        if run.baseline is not None and not run.baseline.passed
    ]
    per_scenario: dict[str, dict[str, Any]] = {}
    for run in normal:
        entry = per_scenario.setdefault(
            run.scenario.id,
            {"runs": 0, "passed": 0, "scores": [], "costs": []},
        )
        entry["runs"] += 1
        entry["passed"] += 1 if run.passed else 0
        entry["scores"].append(run.score.score)
        if isinstance(run.trace.usage.estimated_cost_usd, (int, float)):
            entry["costs"].append(
                float(run.trace.usage.estimated_cost_usd)
            )
    repeat_rates = {
        scenario_id: entry["passed"] / entry["runs"]
        for scenario_id, entry in per_scenario.items()
        if entry["runs"]
    }
    repeat_cost_spread = {
        scenario_id: {
            "min": min(entry["costs"]),
            "max": max(entry["costs"]),
        }
        for scenario_id, entry in per_scenario.items()
        if entry["costs"]
    }
    capability: dict[str, list[float]] = {}
    for run in normal:
        for tag in run.scenario.tags or ["general"]:
            capability.setdefault(tag, []).append(run.score.score)
    capability_scores = {
        tag: sum(values) / len(values)
        for tag, values in sorted(capability.items())
    }
    usage: dict[str, int | float | None] = {
        "input_tokens": None,
        "output_tokens": None,
        "total_tokens": None,
        "estimated_cost_usd": None,
    }
    token_values: dict[str, list[int]] = {
        key: [] for key in ("input_tokens", "output_tokens", "total_tokens")
    }
    costs: list[float] = []
    for run in normal:
        for key in token_values:
            value = getattr(run.trace.usage, key)
            if isinstance(value, int):
                token_values[key].append(value)
        if isinstance(run.trace.usage.estimated_cost_usd, (int, float)):
            costs.append(float(run.trace.usage.estimated_cost_usd))
    for key, values in token_values.items():
        usage[key] = sum(values) if values else None
    usage["estimated_cost_usd"] = sum(costs) if costs else None
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "scenario_count": len(normal),
        "passed_count": len(passed),
        "failed_count": len(normal) - len(passed),
        "task_success_rate": len(passed) / len(normal) if normal else 1.0,
        "negative_count": len(negative),
        "negative_passed_count": sum(
            1 for run in negative if run.passed
        ),
        "baseline_failure_count": len(baseline_failures),
        "repeat_pass_rates": repeat_rates,
        "repeat_cost_spread": repeat_cost_spread,
        "capability_scores": capability_scores,
        "totals": {
            "tool_calls": sum(len(run.trace.tool_calls) for run in normal),
            "turns": sum(run.trace.turns for run in normal),
            "result_bytes": sum(run.trace.result_bytes for run in normal),
            "duration_ms": sum(run.trace.duration_ms for run in normal),
        },
        "usage": usage,
        "exit_code": result.exit_code,
    }


def _markdown(result: SuiteResult, summary: dict[str, Any]) -> str:
    lines = [
        "# Gramps MCP evaluation report",
        "",
        f"Generated: {summary['generated_at']}",
        "",
        f"Task success rate: **{summary['task_success_rate']:.1%}** "
        f"({summary['passed_count']}/{summary['scenario_count']})",
        "",
        "| Scenario | Suite | Score | Passed | Tool calls | Turns | Baseline |",
        "|---|---|---:|:---:|---:|---:|:---:|",
    ]
    for run in result.runs:
        baseline = "-"
        if run.baseline is not None:
            baseline = "ok" if run.baseline.passed else "DIFF"
        lines.append(
            "| {scenario} | {suite} | {score:.3f} | {passed} | {tools} | "
            "{turns} | {baseline} |".format(
                scenario=run.scenario.id,
                suite=",".join(run.scenario.suites),
                score=run.score.score,
                passed="yes" if run.passed else "NO",
                tools=len(run.trace.tool_calls),
                turns=run.trace.turns,
                baseline=baseline,
            )
        )
    regressions = [
        run
        for run in result.runs
        if run.baseline is not None and not run.baseline.passed
    ]
    lines.extend(["", "## Regressions", ""])
    if not regressions:
        lines.append("No baseline regressions.")
    for run in regressions:
        lines.append(f"### {run.scenario.id}")
        for difference in run.baseline.differences if run.baseline else []:
            lines.append(f"- {difference}")
    negative = [run for run in result.runs if run.scenario.negative]
    if negative:
        lines.extend(["", "## Negative / mutation scenarios", ""])
        for run in negative:
            status = "caught" if run.passed else "MISSED"
            lines.append(
                f"- **{run.scenario.id}**: {status} "
                f"(expected failures: {', '.join(run.score.expected_failures)})"
            )
    lines.extend(
        [
            "",
            "## Capability scores",
            "",
            "| Capability | Score |",
            "|---|---:|",
        ]
    )
    for tag, score in summary["capability_scores"].items():
        lines.append(f"| {tag} | {score:.3f} |")
    lines.append("")
    return "\n".join(lines)


def _junit(result: SuiteResult) -> str:
    cases: list[str] = []
    failures = 0
    for run in result.runs:
        name = run.scenario.id
        classname = f"{run.trace.backend}.{run.trace.model_key}"
        if run.passed:
            cases.append(
                f"  <testcase classname={quoteattr(classname)} "
                f"name={quoteattr(name)} />"
            )
            continue
        failures += 1
        messages = [
            f"{check.id}: {check.message}"
            for check in run.score.checks
            if not check.passed
        ]
        if run.baseline is not None and not run.baseline.passed:
            messages.extend(run.baseline.differences)
        body = escape("\n".join(messages) or "scenario failed")
        cases.append(
            f"  <testcase classname={quoteattr(classname)} "
            f"name={quoteattr(name)}>\n"
            f"    <failure message={quoteattr(messages[0] if messages else 'failed')}>"
            f"{body}</failure>\n"
            "  </testcase>"
        )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<testsuite name="gramps-mcp-evals" tests="{len(result.runs)}" '
        f'failures="{failures}">\n' + "\n".join(cases) + "\n</testsuite>\n"
    )


def write_reports(
    result: SuiteResult, output_dir: Path, redactor: Redactor
) -> dict[str, str]:
    output_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    summary = build_summary(result)
    results_payload = {
        "summary": summary,
        "runs": [run.to_dict() for run in result.runs],
    }
    manifest = {
        "generated_at": summary["generated_at"],
        "git": git_info(),
        "output_dir": str(output_dir),
        "runs": [
            {
                "scenario_id": run.scenario.id,
                "backend": run.trace.backend,
                "model_key": run.trace.model_key,
                "tool_surface_hash": _tool_hash(run),
                "scenario": scenario_to_json(run.scenario),
                "started_at": run.trace.started_at,
                "finished_at": run.trace.finished_at,
            }
            for run in result.runs
        ],
    }
    files = {
        "results.json": json.dumps(
            redactor.redact_obj(results_payload),
            indent=2,
            sort_keys=True,
            default=str,
        )
        + "\n",
        "summary.json": json.dumps(
            redactor.redact_obj(summary),
            indent=2,
            sort_keys=True,
            default=str,
        )
        + "\n",
        "report.md": _markdown(result, summary),
        "junit.xml": _junit(result),
        "manifest.json": json.dumps(
            redactor.redact_obj(manifest),
            indent=2,
            sort_keys=True,
            default=str,
        )
        + "\n",
    }
    for name, content in files.items():
        write_private_file(output_dir / name, content)
    step_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if step_summary:
        try:
            with open(step_summary, "a", encoding="utf-8") as handle:
                handle.write(files["report.md"])
                handle.write("\n")
        except OSError:
            pass
    return {name: str(output_dir / name) for name in files}


def _tool_hash(run: Any) -> str:
    import hashlib

    payload = [
        {
            "name": tool.name,
            "input_schema": tool.input_schema,
            "annotations": tool.annotations,
        }
        for tool in run.trace.tool_surface
    ]
    encoded = json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:16]
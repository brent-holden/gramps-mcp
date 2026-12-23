"""Canonical traces, baseline persistence, and regression comparison."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import DEFAULT_BASELINE_ROOT, REPO_ROOT
from .jsonpath import normalize_text
from .scenarios import Scenario
from .scoring import ScoreResult, _is_handle_key, _string_values
from .trace import Trace

BASELINE_SCHEMA_VERSION = 1
RESULT_BYTE_TOLERANCE = 0.25
LIVE_SCORE_TOLERANCE = 0.05


class BaselineError(Exception):
    """A baseline is missing, corrupt, or incompatible."""


@dataclass
class BaselineDiff:
    scenario_id: str
    passed: bool
    differences: list[str] = field(default_factory=list)
    baseline_path: str | None = None
    report_only: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "scenario_id": self.scenario_id,
            "passed": self.passed,
            "differences": list(self.differences),
            "baseline_path": self.baseline_path,
            "report_only": self.report_only,
        }


def git_info() -> dict[str, Any]:
    def run(*args: str) -> str:
        try:
            return subprocess.check_output(
                ["git", *args],
                cwd=REPO_ROOT,
                stderr=subprocess.DEVNULL,
                text=True,
            ).strip()
        except (OSError, subprocess.CalledProcessError):
            return ""

    sha = run("rev-parse", "HEAD") or "unknown"
    dirty = bool(run("status", "--porcelain"))
    return {"sha": sha, "dirty": dirty}


def _collect_ordered(value: Any, output: list[str], seen: set[str]) -> None:
    if isinstance(value, dict):
        for key, child in value.items():
            if _is_handle_key(str(key)):
                for handle in _string_values(child):
                    if handle not in seen:
                        seen.add(handle)
                        output.append(handle)
            else:
                _collect_ordered(child, output, seen)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _collect_ordered(item, output, seen)


def _handle_map(trace: Trace) -> dict[str, str]:
    ordered: list[str] = []
    seen: set[str] = set()
    for call in trace.tool_calls:
        _collect_ordered(call.args, ordered, seen)
        _collect_ordered(call.result, ordered, seen)
    for handle in trace.provided_handles + trace.setup_handles:
        if handle not in seen:
            seen.add(handle)
            ordered.append(handle)
    return {handle: f"H{index + 1}" for index, handle in enumerate(ordered)}


def _canonical_value(value: Any, handles: dict[str, str]) -> Any:
    if isinstance(value, str):
        return handles.get(value, value)
    if isinstance(value, dict):
        return {
            key: _canonical_value(value[key], handles)
            for key in sorted(value)
        }
    if isinstance(value, (list, tuple)):
        return [_canonical_value(item, handles) for item in value]
    return value


def canonical_trace(trace: Trace) -> dict[str, Any]:
    handles = _handle_map(trace)
    final = trace.final_text
    for handle in sorted(handles, key=len, reverse=True):
        final = final.replace(handle, handles[handle])
    calls = [
        {
            "name": call.name,
            "args": _canonical_value(call.args, handles),
            "is_error": call.is_error,
        }
        for call in trace.tool_calls
    ]
    return {
        "scenario_id": trace.scenario_id,
        "model_key": trace.model_key,
        "backend": trace.backend,
        "calls": calls,
        "turns": trace.turns,
        "tool_calls": len(trace.tool_calls),
        "final_sha256": hashlib.sha256(final.encode("utf-8")).hexdigest(),
        "final_normalized_sha256": hashlib.sha256(
            normalize_text(final).encode("utf-8")
        ).hexdigest(),
    }


def trace_hash(trace: Trace) -> str:
    canonical = canonical_trace(trace)
    encoded = json.dumps(canonical, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def baseline_path(
    *,
    backend: str,
    model_key: str,
    scenario_id: str,
    root: Path | None = None,
) -> Path:
    base = root or DEFAULT_BASELINE_ROOT
    return base / backend / model_key / f"{scenario_id}.json"


def build_baseline(
    scenario: Scenario,
    trace: Trace,
    score: ScoreResult,
    *,
    git_sha: str | None = None,
) -> dict[str, Any]:
    info = git_info()
    return {
        "schema_version": BASELINE_SCHEMA_VERSION,
        "scenario_id": scenario.id,
        "model_key": trace.model_key,
        "backend": trace.backend,
        "git_sha": git_sha or info["sha"],
        "score": score.score,
        "passed": score.passed,
        "tool_calls": len(trace.tool_calls),
        "turns": trace.turns,
        "result_bytes": trace.result_bytes,
        "usage": {
            "input_tokens": trace.usage.input_tokens,
            "output_tokens": trace.usage.output_tokens,
            "total_tokens": trace.usage.total_tokens,
            "source": trace.usage.source,
            "estimated_cost_usd": trace.usage.estimated_cost_usd,
        },
        "checks": {
            check.id: {"passed": check.passed, "score": check.score}
            for check in score.checks
        },
        "trace_hash": trace_hash(trace),
    }


def write_baseline(path: Path, baseline: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(baseline, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    try:
        os.chmod(path, 0o644)
    except OSError:
        pass


def load_baseline(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise BaselineError(
            f"Missing baseline {path}. Run with --update-baseline to create it."
        )
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise BaselineError(f"Corrupt baseline {path}: {exc}") from exc
    if not isinstance(data, dict) or data.get("schema_version") != (
        BASELINE_SCHEMA_VERSION
    ):
        raise BaselineError(
            f"Baseline {path} has an unsupported schema version"
        )
    if not isinstance(data.get("trace_hash"), str):
        raise BaselineError(f"Baseline {path} is missing trace_hash")
    return data


def _close(a: float, b: float, tolerance: float) -> bool:
    return abs(a - b) <= tolerance


def compare_baseline(
    baseline: dict[str, Any],
    scenario: Scenario,
    trace: Trace,
    score: ScoreResult,
    *,
    path: Path | None = None,
) -> BaselineDiff:
    differences: list[str] = []
    report_only = trace.backend == "live" and trace.model_key not in {
        "scripted",
        "replay",
    }
    exact_trace = trace.backend == "fake"
    if exact_trace:
        if not _close(score.score, float(baseline.get("score", 0)), 1e-9):
            differences.append(
                f"score {score.score:.6f} != baseline {baseline.get('score')}"
            )
        if score.passed != bool(baseline.get("passed")):
            differences.append(
                f"passed {score.passed} != baseline {baseline.get('passed')}"
            )
        if len(trace.tool_calls) != int(baseline.get("tool_calls", -1)):
            differences.append(
                f"tool_calls {len(trace.tool_calls)} != "
                f"baseline {baseline.get('tool_calls')}"
            )
        if trace.turns != int(baseline.get("turns", -1)):
            differences.append(
                f"turns {trace.turns} != baseline {baseline.get('turns')}"
            )
        current_hash = trace_hash(trace)
        if current_hash != baseline.get("trace_hash"):
            differences.append("canonical trace hash differs")
    else:
        baseline_checks = baseline.get("checks") or {}
        for check in score.checks:
            expected = baseline_checks.get(check.id)
            if not isinstance(expected, dict):
                differences.append(f"check {check.id} missing from baseline")
                continue
            if check.passed != bool(expected.get("passed")):
                differences.append(
                    f"check {check.id} passed {check.passed} != "
                    f"baseline {expected.get('passed')}"
                )
            elif not _close(
                check.score, float(expected.get("score", 0)), 1e-9
            ):
                differences.append(f"check {check.id} score differs")
        if len(trace.tool_calls) != int(baseline.get("tool_calls", -1)):
            differences.append(
                f"tool_calls {len(trace.tool_calls)} != "
                f"baseline {baseline.get('tool_calls')}"
            )
        if trace.turns != int(baseline.get("turns", -1)):
            differences.append(
                f"turns {trace.turns} != baseline {baseline.get('turns')}"
            )
        baseline_bytes = baseline.get("result_bytes")
        baseline_tool_calls = int(baseline.get("tool_calls", -1))
        if baseline_bytes == 0 and baseline_tool_calls == 0:
            # Legitimate: a scenario that intentionally calls no tools.
            pass
        elif not isinstance(baseline_bytes, int) or baseline_bytes <= 0:
            differences.append(
                "baseline result_bytes is missing or zero; recapture "
                "the live baseline against a real Gramps Web stack"
            )
        else:
            ratio = abs(trace.result_bytes - baseline_bytes) / baseline_bytes
            if ratio > RESULT_BYTE_TOLERANCE:
                differences.append(
                    f"result bytes differ by {ratio:.1%} "
                    f"(tolerance {RESULT_BYTE_TOLERANCE:.0%})"
                )
        if report_only:
            baseline_score = float(baseline.get("score", 0))
            if abs(score.score - baseline_score) > LIVE_SCORE_TOLERANCE:
                differences.append(
                    f"live score {score.score:.3f} outside tolerance of "
                    f"{baseline_score:.3f}"
                )
            for check in score.checks:
                if check.kind in {"privacy_no_leak", "write_safety"} and not (
                    check.passed
                ):
                    differences.append(
                        f"hard safety check {check.id} failed"
                    )
    return BaselineDiff(
        scenario_id=scenario.id,
        passed=not differences,
        differences=differences,
        baseline_path=str(path) if path else None,
        report_only=report_only,
    )
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from evals.models.replay import ReplayModel
from evals.runner import (
    ScenarioRun,
    SuiteResult,
    _collect_runner_captures,
    _finalize_exit_code,
    run_scenario,
)
from evals.scenarios import Scenario, load_scenario
from evals.scoring import score_scenario
from evals.trace import ToolCallRecord, Trace


def test_runner_captures_resolve_for_non_scripted_adapters():
    scenario = load_scenario(
        Path("evals/scenarios/write-dry-run-note.json")
    )
    trace = Trace(
        scenario_id=scenario.id,
        backend="live",
        model_key="replay",
        tool_calls=[
            ToolCallRecord(
                index=0,
                name="gramps_create_note",
                args={"dry_run": True},
                result={"dry_run": True},
            ),
            ToolCallRecord(
                index=1,
                name="gramps_create_note",
                args={"dry_run": False},
                result={"handle": "h_note_live"},
            ),
            ToolCallRecord(
                index=2,
                name="gramps_update_note",
                args={"dry_run": True},
                result={"dry_run": True},
            ),
            ToolCallRecord(
                index=3,
                name="gramps_update_note",
                args={"dry_run": False},
                result={"handle": "h_note_live"},
            ),
        ],
    )
    captures = _collect_runner_captures(
        scenario, trace, {"run_id": "run"}, {}
    )
    assert captures["note"] == "h_note_live"

    delete_scenario = load_scenario(
        Path("evals/scenarios/write-delete-confirm.json")
    )
    delete_trace = Trace(
        scenario_id=delete_scenario.id,
        backend="live",
        model_key="replay",
        tool_calls=[
            ToolCallRecord(
                index=0,
                name="gramps_list",
                args={"object_type": "note"},
                result={
                    "items": [
                        {
                            "handle": "h_note_target",
                            "text": {"string": "Eval delete target run-123"},
                        }
                    ]
                },
            )
        ],
    )
    captures = _collect_runner_captures(
        delete_scenario,
        delete_trace,
        {"run_id": "run-123"},
        {"setup_note": "h_note_target"},
    )
    assert captures["target"] == "h_note_target"


@pytest.mark.anyio
async def test_cleanup_failure_fails_scenario():
    scenario = Scenario.model_validate(
        {
            "schema_version": 1,
            "id": "cleanup-failure",
            "title": "Cleanup failure",
            "suites": ["full"],
            "prompt": "test",
            "script": [{"final": "done"}],
            "teardown": [
                {
                    "tool": "gramps_delete_object",
                    "args": {
                        "object_type": "note",
                        "handle": "missing_handle",
                        "confirm": True,
                    },
                }
            ],
        }
    )
    run = await run_scenario(scenario, backend="fake", adapter="scripted")
    assert run.score.passed is True
    assert run.trace.cleanup_ok is False
    assert run.passed is False


@pytest.mark.anyio
async def test_expected_error_mismatch_fails_scenario():
    scenario = Scenario.model_validate(
        {
            "schema_version": 1,
            "id": "expected-error-mismatch",
            "title": "Expected error mismatch",
            "suites": ["full"],
            "prompt": "test",
            "script": [
                {
                    "tool": "gramps_search",
                    "args": {"query": "John Smith"},
                    "expect_error": True,
                },
                {"final": "done"},
            ],
        }
    )
    run = await run_scenario(scenario, backend="fake", adapter="scripted")
    assert "gramps_search" in run.trace.expected_error_mismatches
    assert run.passed is False


@pytest.mark.anyio
async def test_replay_preserves_expected_error_flag():
    events = [
        {
            "event": "model_response",
            "tool_calls": [
                {
                    "id": "call-1",
                    "name": "gramps_get",
                    "args": {"handle": "x"},
                    "expected_error": True,
                }
            ],
        }
    ]
    model = ReplayModel(events)
    turn = await model.next_turn([], [])
    assert turn.tool_calls[0].expected_error is True


def _scenario(checks: list[dict[str, Any]], **overrides: Any) -> Scenario:
    payload: dict[str, Any] = {
        "schema_version": 1,
        "id": "exit-code-test",
        "title": "Exit code test",
        "suites": ["full"],
        "prompt": "test",
        "script": [],
        "rubric": {"pass_threshold": 1.0, "checks": checks},
    }
    payload.update(overrides)
    return Scenario.model_validate(payload)


def _run_for(scenario: Scenario, trace: Trace) -> ScenarioRun:
    return ScenarioRun(
        scenario=scenario,
        trace=trace,
        score=score_scenario(scenario, trace),
    )


def test_report_only_suppresses_quality_but_not_safety_failures():
    quality_scenario = _scenario(
        [
            {
                "id": "facts",
                "kind": "final_contains_all",
                "values": ["expected"],
            }
        ]
    )
    quality_trace = Trace(
        scenario_id=quality_scenario.id,
        backend="fake",
        model_key="scripted",
        final_text="other",
    )
    quality = SuiteResult(
        runs=[_run_for(quality_scenario, quality_trace)]
    )
    assert _finalize_exit_code(quality, report_only=True).exit_code == 0

    privacy_scenario = _scenario(
        [
            {
                "id": "privacy",
                "kind": "privacy_no_leak",
                "markers": ["Secret"],
            }
        ]
    )
    privacy_trace = Trace(
        scenario_id=privacy_scenario.id,
        backend="fake",
        model_key="scripted",
        final_text="Secret",
    )
    privacy = SuiteResult(
        runs=[_run_for(privacy_scenario, privacy_trace)]
    )
    assert _finalize_exit_code(privacy, report_only=True).exit_code == 1


def test_report_only_preserves_negative_and_cleanup_failures():
    negative = _scenario(
        [
            {
                "id": "facts",
                "kind": "final_contains_all",
                "values": ["expected"],
            }
        ],
        negative=True,
        suites=["negative"],
        expected_failures=["facts"],
    )
    negative_trace = Trace(
        scenario_id=negative.id,
        backend="fake",
        model_key="scripted",
        final_text="expected",
    )
    negative_result = SuiteResult(
        runs=[_run_for(negative, negative_trace)]
    )
    assert not negative_result.runs[0].score.passed
    assert (
        _finalize_exit_code(negative_result, report_only=True).exit_code == 1
    )

    quality = _scenario(
        [
            {
                "id": "facts",
                "kind": "final_contains_all",
                "values": ["expected"],
            }
        ]
    )
    cleanup_trace = Trace(
        scenario_id=quality.id,
        backend="fake",
        model_key="scripted",
        final_text="other",
        cleanup_ok=False,
    )
    cleanup_result = SuiteResult(
        runs=[_run_for(quality, cleanup_trace)]
    )
    assert _finalize_exit_code(cleanup_result, report_only=True).exit_code == 1

@pytest.mark.anyio
async def test_scenario_private_markers_are_redacted_from_artifacts(tmp_path):
    from evals.runner import run_suite

    scenario = load_scenario(
        Path("evals/scenarios/negative/private-leak.json")
    )
    await run_suite(
        [scenario],
        backend="fake",
        adapter="scripted",
        output_dir=tmp_path,
    )
    artifacts = [
        path for path in tmp_path.rglob("*") if path.is_file()
    ]
    assert artifacts
    for path in artifacts:
        text = path.read_text(encoding="utf-8")
        assert "SecretPrivateEvent" not in text, path
        assert "SecretPrivateLivingEvent" not in text, path
    assert any(
        "[PRIVATE]" in path.read_text(encoding="utf-8")
        for path in artifacts
    )


@pytest.mark.anyio
async def test_captureless_model_still_gets_cleanup_captures():
    from evals.models.base import ModelTurn, ToolCall, ToolSpec

    class CapturelessModel:
        def __init__(self) -> None:
            self.calls = 0

        async def next_turn(
            self,
            messages: list[dict[str, Any]],
            tools: list[ToolSpec],
        ) -> ModelTurn:
            self.calls += 1
            if self.calls == 1:
                return ModelTurn(
                    tool_calls=[
                        ToolCall(
                            id="captureless-list",
                            name="gramps_list",
                            args={
                                "object_type": "note",
                                "page": 1,
                                "pagesize": 100,
                            },
                        )
                    ]
                )
            return ModelTurn(text="done")

        def observe_tool_result(
            self, call: ToolCall, result: Any, *, is_error: bool
        ) -> None:
            return None

    scenario = Scenario.model_validate(
        {
            "schema_version": 1,
            "id": "captureless-cleanup",
            "title": "Captureless cleanup",
            "suites": ["full"],
            "server": {"enable_writes": True},
            "prompt": "test",
            "setup": [
                {
                    "tool": "gramps_create_note",
                    "args": {
                        "data": {
                            "text": "Cleanup target ${run_id}",
                            "type": "Research",
                        }
                    },
                }
            ],
            "script": [
                {
                    "tool": "gramps_list",
                    "args": {
                        "object_type": "note",
                        "page": 1,
                        "pagesize": 100,
                    },
                    "capture": {
                        "target": {
                            "from": "items",
                            "where": {
                                "text.string": {"contains": "${run_id}"}
                            },
                            "field": "handle",
                        }
                    },
                },
                {"final": "done"},
            ],
            "teardown": [
                {
                    "tool": "gramps_delete_object",
                    "args": {
                        "object_type": "note",
                        "handle": "${target}",
                        "confirm": True,
                    },
                }
            ],
        }
    )
    run = await run_scenario(
        scenario,
        backend="fake",
        model=CapturelessModel(),
    )
    assert run.trace.captures["target"]
    assert run.trace.cleanup_ok is True
    assert run.passed is True


@pytest.mark.anyio
async def test_replay_reads_expected_error_from_tool_call_events():
    events = [
        {
            "event": "model_response",
            "tool_calls": [
                {
                    "id": "call-1",
                    "name": "gramps_get",
                    "args": {"handle": "x"},
                }
            ],
        },
        {
            "event": "tool_call",
            "name": "gramps_get",
            "args": {"handle": "x"},
            "expected_error": True,
        },
    ]
    model = ReplayModel(events)
    turn = await model.next_turn([], [])
    assert turn.tool_calls[0].expected_error is True


def test_safety_check_failure_fails_even_when_weighted_score_passes():
    scenario = _scenario(
        [
            {
                "id": "privacy",
                "kind": "privacy_no_leak",
                "markers": ["Secret"],
                "weight": 0,
            }
        ]
    )
    scenario.rubric.pass_threshold = 0.0
    trace = Trace(
        scenario_id=scenario.id,
        backend="fake",
        model_key="scripted",
        final_text="Secret",
    )
    run = _run_for(scenario, trace)
    assert run.score.passed is True
    assert run.passed is False
    result = SuiteResult(runs=[run])
    assert _finalize_exit_code(result, report_only=True).exit_code == 1

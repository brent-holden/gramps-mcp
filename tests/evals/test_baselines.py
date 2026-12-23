from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from evals.baselines import (
    BaselineError,
    baseline_path,
    build_baseline,
    canonical_trace,
    compare_baseline,
    load_baseline,
    trace_hash,
    write_baseline,
)
from evals.models.base import Usage
from evals.scenarios import Scenario
from evals.scoring import score_scenario
from evals.trace import ToolCallRecord, Trace


def scenario() -> Scenario:
    return Scenario.model_validate(
        {
            "schema_version": 1,
            "id": "baseline-test",
            "title": "Baseline test",
            "suites": ["full"],
            "prompt": "test",
            "script": [],
            "rubric": {
                "checks": [
                    {
                        "id": "facts",
                        "kind": "final_contains_all",
                        "values": ["done"],
                    }
                ]
            },
        }
    )


def trace(**overrides) -> Trace:
    calls = [
        ToolCallRecord(
            index=0,
            name="gramps_get",
            args={"handle": "hb"},
            result={"handle": "ha", "gramps_id": "I1"},
        ),
        ToolCallRecord(
            index=1,
            name="gramps_get_relationship",
            args={"handle1": "hb", "handle2": "ha"},
            result={"handle1": "hb", "handle2": "ha"},
        ),
    ]
    payload: dict[str, Any] = {
        "scenario_id": "baseline-test",
        "backend": "fake",
        "model_key": "scripted",
        "tool_calls": calls,
        "turns": 3,
        "final_text": "done hb ha",
        "usage": Usage(source="none"),
        "result_bytes": 100,
    }
    payload.update(overrides)
    return Trace(**payload)


def test_canonicalization_maps_handles_in_first_observed_order():
    canonical = canonical_trace(trace())
    first_args = canonical["calls"][0]["args"]
    assert first_args["handle"] == "H1"
    second_args = canonical["calls"][1]["args"]
    assert second_args["handle1"] == "H1"
    assert second_args["handle2"] == "H2"
    assert canonical["final_sha256"] == canonical_trace(trace())["final_sha256"]


def test_trace_hash_changes_with_semantics():
    assert trace_hash(trace()) == trace_hash(trace())
    assert trace_hash(trace()) != trace_hash(trace(final_text="different"))


def test_baseline_round_trip_and_exact_diff(tmp_path: Path):
    sc = scenario()
    tr = trace()
    score = score_scenario(sc, tr)
    path = tmp_path / "baseline.json"
    write_baseline(path, build_baseline(sc, tr, score))
    loaded = load_baseline(path)
    diff = compare_baseline(loaded, sc, tr, score, path=path)
    assert diff.passed, diff.differences

    changed = trace(final_text="different")
    changed_score = score_scenario(sc, changed)
    diff = compare_baseline(loaded, sc, changed, changed_score, path=path)
    assert not diff.passed
    assert any("trace hash" in item for item in diff.differences)


def test_missing_and_corrupt_baselines(tmp_path: Path):
    with pytest.raises(BaselineError, match="Missing baseline"):
        load_baseline(tmp_path / "missing.json")
    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{not json", encoding="utf-8")
    with pytest.raises(BaselineError, match="Corrupt baseline"):
        load_baseline(corrupt)
    wrong_schema = tmp_path / "schema.json"
    wrong_schema.write_text(json.dumps({"schema_version": 99}), encoding="utf-8")
    with pytest.raises(BaselineError, match="unsupported schema"):
        load_baseline(wrong_schema)


def test_live_scripted_tolerates_result_bytes_but_not_semantics(tmp_path: Path):
    sc = scenario()
    tr = trace(backend="live", result_bytes=100)
    score = score_scenario(sc, tr)
    baseline = build_baseline(sc, tr, score)
    baseline["result_bytes"] = 100
    path = tmp_path / "live.json"
    write_baseline(path, baseline)

    close = trace(backend="live", result_bytes=110)
    assert compare_baseline(
        baseline, sc, close, score_scenario(sc, close), path=path
    ).passed

    far = trace(backend="live", result_bytes=1000)
    diff = compare_baseline(
        baseline, sc, far, score_scenario(sc, far), path=path
    )
    assert not diff.passed
    assert any("result bytes" in item for item in diff.differences)


def test_baseline_path_layout(tmp_path: Path):
    path = baseline_path(
        backend="fake",
        model_key="scripted",
        scenario_id="search-get-person",
        root=tmp_path,
    )
    assert path == tmp_path / "fake" / "scripted" / "search-get-person.json"

def test_live_baseline_zero_result_bytes_is_missing(tmp_path: Path):
    sc = scenario()
    tr = trace(backend="live", result_bytes=100)
    score = score_scenario(sc, tr)
    baseline = build_baseline(sc, tr, score)
    baseline["result_bytes"] = 0
    path = tmp_path / "live-zero.json"
    write_baseline(path, baseline)
    diff = compare_baseline(
        baseline, sc, tr, score_scenario(sc, tr), path=path
    )
    assert not diff.passed
    assert any("missing or zero" in item for item in diff.differences)


def test_live_baseline_zero_result_bytes_valid_for_no_tool_scenario(
    tmp_path: Path,
):
    sc = scenario()
    tr = trace(backend="live", result_bytes=0, tool_calls=[])
    score = score_scenario(sc, tr)
    baseline = build_baseline(sc, tr, score)
    baseline["result_bytes"] = 0
    path = tmp_path / "live-empty.json"
    write_baseline(path, baseline)
    diff = compare_baseline(
        baseline, sc, tr, score_scenario(sc, tr), path=path
    )
    assert diff.passed, diff.differences


def test_canonicalization_covers_handle1_and_handle2_arguments():
    tr = trace()
    tr.tool_calls = [
        ToolCallRecord(
            index=0,
            name="gramps_get_relationship",
            args={"handle1": "only_one", "handle2": "only_two"},
            result={},
        )
    ]
    canonical = canonical_trace(tr)
    assert canonical["calls"][0]["args"] == {
        "handle1": "H1",
        "handle2": "H2",
    }

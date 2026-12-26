from __future__ import annotations

import pytest

from evals.runner import run_suite
from evals.scenarios import load_scenarios


@pytest.mark.anyio
async def test_every_normal_scenario_passes_and_matches_baseline(tmp_path):
    scenarios = load_scenarios("all")
    assert len(scenarios) == 16
    result = await run_suite(
        scenarios,
        backend="fake",
        adapter="scripted",
        assert_baseline=True,
        output_dir=tmp_path / "results",
    )
    assert result.exit_code == 0, [
        (run.scenario.id, run.score.to_dict(), run.baseline.to_dict())
        for run in result.runs
        if not run.passed
    ]
    assert all(run.score.passed for run in result.runs)
    assert all(
        run.baseline is not None and run.baseline.passed
        for run in result.runs
    )


@pytest.mark.anyio
async def test_smoke_suite_passes(tmp_path):
    result = await run_suite(
        load_scenarios("smoke"),
        backend="fake",
        adapter="scripted",
        output_dir=tmp_path / "results",
    )
    assert result.exit_code == 0
    assert len(result.runs) == 5
    assert (tmp_path / "results" / "summary.json").is_file()
    assert (tmp_path / "results" / "report.md").is_file()
    assert (tmp_path / "results" / "junit.xml").is_file()
    assert (tmp_path / "results" / "manifest.json").is_file()
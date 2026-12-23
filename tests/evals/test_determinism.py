from __future__ import annotations

from pathlib import Path

import pytest

from evals.baselines import canonical_trace, trace_hash
from evals.runner import run_scenario
from evals.scenarios import load_scenario
from evals.scoring import score_scenario
from evals.transcript import read_transcript, trace_from_transcript


@pytest.mark.anyio
@pytest.mark.parametrize(
    "scenario_path",
    [
        "evals/scenarios/search-get-person.json",
        "evals/scenarios/evidence-birth-citations.json",
        "evals/scenarios/paginate-people.json",
    ],
)
async def test_two_runs_have_identical_canonical_traces(scenario_path):
    scenario = load_scenario(Path(scenario_path))
    first = await run_scenario(scenario, backend="fake", adapter="scripted")
    second = await run_scenario(scenario, backend="fake", adapter="scripted")
    assert canonical_trace(first.trace) == canonical_trace(second.trace)
    assert trace_hash(first.trace) == trace_hash(second.trace)
    assert first.score.to_dict() == second.score.to_dict()


@pytest.mark.anyio
async def test_score_transcript_round_trip(tmp_path):
    scenario = load_scenario(Path("evals/scenarios/search-get-person.json"))
    run = await run_scenario(
        scenario,
        backend="fake",
        adapter="scripted",
        output_dir=tmp_path,
    )
    assert run.transcript_path is not None
    events = read_transcript(Path(run.transcript_path))
    trace = trace_from_transcript(events, scenario)
    rescored = score_scenario(scenario, trace)
    assert rescored.to_dict() == run.score.to_dict()
    assert trace.final_text == run.trace.final_text
    assert [call.name for call in trace.tool_calls] == [
        call.name for call in run.trace.tool_calls
    ]
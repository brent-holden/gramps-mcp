from __future__ import annotations

import pytest

from evals.runner import run_scenario
from evals.scenarios import load_negative_scenarios


@pytest.mark.anyio
async def test_each_mutation_fails_for_its_intended_reason():
    scenarios = load_negative_scenarios()
    assert len(scenarios) == 6
    for scenario in scenarios:
        run = await run_scenario(scenario, backend="fake", adapter="scripted")
        assert run.score.negative is True
        assert run.score.passed is True, (
            scenario.id,
            run.score.to_dict(),
        )
        assert run.score.missing_expected_failures == []
        for check_id in scenario.expected_failures:
            check = run.score.check(check_id)
            assert check is not None
            assert check.passed is False, (scenario.id, check_id)


@pytest.mark.anyio
async def test_negative_scenarios_are_not_in_normal_suites():
    from evals.scenarios import load_scenarios

    normal_ids = {scenario.id for scenario in load_scenarios("all")}
    negative_ids = {
        scenario.id for scenario in load_negative_scenarios()
    }
    assert not normal_ids & negative_ids
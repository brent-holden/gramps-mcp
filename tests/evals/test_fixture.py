from __future__ import annotations

import hashlib
import json
from pathlib import Path

from evals.cli import _fixture_requirement_errors
from evals.config import DEFAULT_FIXTURE_PATH
from evals.scenarios import (
    load_negative_scenarios,
    load_scenarios,
    validate_scenarios,
)


def test_scenario_files_validate():
    assert validate_scenarios() == []


def test_fixture_source_hash_matches_integration_ged():
    fixture = json.loads(DEFAULT_FIXTURE_PATH.read_text(encoding="utf-8"))
    gedcom = Path("tests/fixtures/integration.ged")
    assert fixture["source_sha256"] == hashlib.sha256(
        gedcom.read_bytes()
    ).hexdigest()


def test_required_entities_exist_in_fixture():
    scenarios = load_scenarios("all") + load_negative_scenarios()
    assert _fixture_requirement_errors(scenarios) == []


def test_every_normal_scenario_has_a_fake_baseline():
    for scenario in load_scenarios("all"):
        path = (
            Path("evals/baselines/fake/scripted") / f"{scenario.id}.json"
        )
        assert path.is_file(), scenario.id


def test_live_scripted_baselines_have_real_result_bytes():
    for scenario in load_scenarios("all"):
        if "live" not in scenario.backends:
            continue
        path = (
            Path("evals/baselines/live/scripted") / f"{scenario.id}.json"
        )
        assert path.is_file(), scenario.id
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("tool_calls", 0) == 0:
            assert data.get("result_bytes") == 0
        else:
            assert data.get("result_bytes", 0) > 0, scenario.id
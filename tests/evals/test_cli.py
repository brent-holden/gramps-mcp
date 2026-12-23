from __future__ import annotations

from pathlib import Path

import pytest

from evals.cli import main
from evals.config import EvalConfigError
from evals.runner import run_suite
from evals.scenarios import load_scenarios


def test_validate_returns_clean_error_for_invalid_scenario(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
):
    import evals.scenarios as scenarios_module

    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(scenarios_module, "SCENARIO_DIR", tmp_path)
    exit_code = main(["validate-scenarios"])
    captured = capsys.readouterr()
    assert exit_code == 2
    assert "error:" in captured.err
    assert "Traceback" not in captured.err


@pytest.mark.anyio
async def test_missing_baseline_is_a_config_error(tmp_path: Path):
    scenarios = load_scenarios("smoke")
    with pytest.raises(EvalConfigError, match="Missing baseline"):
        await run_suite(
            scenarios,
            backend="fake",
            adapter="scripted",
            assert_baseline=True,
            baseline_root=tmp_path / "empty-baselines",
            output_dir=tmp_path / "results",
        )


def test_baseline_error_maps_to_cli_exit_code(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch
):
    import evals.baselines as baselines_module

    monkeypatch.setattr(
        baselines_module,
        "DEFAULT_BASELINE_ROOT",
        tmp_path / "empty-baselines",
    )
    exit_code = main(
        [
            "run",
            "--suite",
            "smoke",
            "--backend",
            "fake",
            "--model",
            "scripted",
            "--assert-baseline",
            "--output-dir",
            str(tmp_path / "results"),
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 2
    assert "Missing baseline" in captured.err
    assert "Traceback" not in captured.err
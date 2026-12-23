from __future__ import annotations

from pathlib import Path

import pytest

from evals.config import EvalConfigError, is_localhost_url, validate_live_gates
from evals.scenarios import load_scenario


def read_scenario():
    return load_scenario(Path("evals/scenarios/search-get-person.json"))


def write_scenario():
    return load_scenario(Path("evals/scenarios/write-dry-run-note.json"))


def test_fake_scripted_needs_no_gates():
    validate_live_gates(
        backend="fake", adapter="scripted", scenarios=[read_scenario()], env={}
    )


def test_live_provider_requires_explicit_gate_and_key():
    with pytest.raises(EvalConfigError, match="GRAMPS_MCP_EVAL_LIVE"):
        validate_live_gates(
            backend="fake",
            adapter="openai",
            scenarios=[read_scenario()],
            env={"OPENAI_API_KEY": "key"},
        )
    with pytest.raises(EvalConfigError, match="OPENAI_API_KEY"):
        validate_live_gates(
            backend="fake",
            adapter="openai",
            scenarios=[read_scenario()],
            env={"GRAMPS_MCP_EVAL_LIVE": "1"},
        )
    validate_live_gates(
        backend="fake",
        adapter="openai",
        scenarios=[read_scenario()],
        env={"GRAMPS_MCP_EVAL_LIVE": "1", "OPENAI_API_KEY": "key"},
    )


def test_live_backend_requires_url_and_credentials():
    with pytest.raises(EvalConfigError, match="GRAMPS_API_URL"):
        validate_live_gates(
            backend="live",
            adapter="scripted",
            scenarios=[read_scenario()],
            env={},
        )
    with pytest.raises(EvalConfigError, match="GRAMPS_USERNAME"):
        validate_live_gates(
            backend="live",
            adapter="scripted",
            scenarios=[read_scenario()],
            env={"GRAMPS_API_URL": "http://127.0.0.1:5001"},
        )
    validate_live_gates(
        backend="live",
        adapter="scripted",
        scenarios=[read_scenario()],
        env={
            "GRAMPS_API_URL": "http://127.0.0.1:5001",
            "GRAMPS_USERNAME": "user",
            "GRAMPS_PASSWORD": "password",
        },
    )


def test_remote_url_refused_without_override():
    base = {
        "GRAMPS_API_URL": "https://gramps.example.com",
        "GRAMPS_USERNAME": "user",
        "GRAMPS_PASSWORD": "password",
    }
    with pytest.raises(EvalConfigError, match="non-localhost"):
        validate_live_gates(
            backend="live",
            adapter="scripted",
            scenarios=[read_scenario()],
            env=base,
        )
    validate_live_gates(
        backend="live",
        adapter="scripted",
        scenarios=[read_scenario()],
        env={**base, "GRAMPS_MCP_EVAL_ALLOW_REMOTE": "1"},
    )


def test_live_writes_require_explicit_write_gate():
    base = {
        "GRAMPS_API_URL": "http://127.0.0.1:5001",
        "GRAMPS_USERNAME": "user",
        "GRAMPS_PASSWORD": "password",
    }
    with pytest.raises(EvalConfigError, match="ALLOW_WRITES"):
        validate_live_gates(
            backend="live",
            adapter="scripted",
            scenarios=[write_scenario()],
            env=base,
        )
    validate_live_gates(
        backend="live",
        adapter="scripted",
        scenarios=[write_scenario()],
        env={**base, "GRAMPS_MCP_EVAL_ALLOW_WRITES": "1"},
    )


def test_live_llm_writes_require_both_gates():
    base = {
        "GRAMPS_API_URL": "http://127.0.0.1:5001",
        "GRAMPS_USERNAME": "user",
        "GRAMPS_PASSWORD": "password",
        "GRAMPS_MCP_EVAL_LIVE": "1",
        "OPENAI_API_KEY": "key",
    }
    with pytest.raises(EvalConfigError, match="ALLOW_WRITES"):
        validate_live_gates(
            backend="live",
            adapter="openai",
            scenarios=[write_scenario()],
            env=base,
        )
    validate_live_gates(
        backend="live",
        adapter="openai",
        scenarios=[write_scenario()],
        env={**base, "GRAMPS_MCP_EVAL_ALLOW_WRITES": "1"},
    )


def test_localhost_detection():
    assert is_localhost_url("http://127.0.0.1:5001")
    assert is_localhost_url("http://localhost:5001")
    assert not is_localhost_url("https://gramps.example.com")

def test_cost_cap_requires_rates():
    from evals.config import provider_settings

    with pytest.raises(EvalConfigError, match="requires both"):
        provider_settings(
            "openai",
            env={
                "OPENAI_API_KEY": "key",
                "GRAMPS_MCP_EVAL_MAX_COST_USD": "1.00",
            },
        )
    settings = provider_settings(
        "openai",
        env={
            "OPENAI_API_KEY": "key",
            "GRAMPS_MCP_EVAL_MAX_COST_USD": "1.00",
            "GRAMPS_MCP_EVAL_INPUT_COST_PER_1M": "0.15",
            "GRAMPS_MCP_EVAL_OUTPUT_COST_PER_1M": "0.60",
        },
    )
    assert settings.max_cost_usd == 1.0

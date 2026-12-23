"""Environment parsing and safety gates for evaluation runs."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping
from urllib.parse import urlsplit

from .scenarios import Scenario

PACKAGE_ROOT = Path(__file__).resolve().parent
REPO_ROOT = PACKAGE_ROOT.parent
DEFAULT_RESULTS_DIR = PACKAGE_ROOT / "results"
DEFAULT_FIXTURE_PATH = PACKAGE_ROOT / "fixtures" / "fake_tree.json"
DEFAULT_BASELINE_ROOT = PACKAGE_ROOT / "baselines"


class EvalConfigError(Exception):
    """A configuration problem; maps to exit code 2."""

    exit_code = 2


class InfrastructureError(Exception):
    """A provider/backend problem; maps to exit code 3."""

    exit_code = 3


class ProviderError(InfrastructureError):
    """A live model provider failed."""


class BudgetExceeded(InfrastructureError):
    """The configured spend/turn/tool budget stopped the run."""


def env_bool(name: str, default: bool = False, env: Mapping[str, str] | None = None) -> bool:
    source = env if env is not None else os.environ
    value = source.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def is_localhost_url(url: str) -> bool:
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    return host in {"localhost", "127.0.0.1", "::1"}


def _has_credentials(env: Mapping[str, str]) -> bool:
    if env.get("GRAMPS_ACCESS_TOKEN") or env.get("GRAMPS_REFRESH_TOKEN"):
        return True
    return bool(env.get("GRAMPS_USERNAME") and env.get("GRAMPS_PASSWORD"))


def validate_live_gates(
    *,
    backend: str,
    adapter: str,
    scenarios: list[Scenario],
    env: Mapping[str, str] | None = None,
) -> None:
    """Enforce the live/remote/write/provider safety gates.

    Raises :class:`EvalConfigError` with an actionable message.  The fake
    backend with the scripted model has no gates and never needs keys.
    """

    source = env if env is not None else os.environ
    write_scenarios = [item for item in scenarios if item.server.enable_writes]

    if backend == "live":
        api_url = source.get("GRAMPS_API_URL", "").strip()
        if not api_url:
            raise EvalConfigError(
                "Live backend requires GRAMPS_API_URL and credentials."
            )
        if not _has_credentials(source):
            raise EvalConfigError(
                "Live backend requires GRAMPS_USERNAME/GRAMPS_PASSWORD or "
                "GRAMPS_ACCESS_TOKEN/GRAMPS_REFRESH_TOKEN."
            )
        if not is_localhost_url(api_url) and not env_bool(
            "GRAMPS_MCP_EVAL_ALLOW_REMOTE", False, source
        ):
            raise EvalConfigError(
                "Refusing a non-localhost Gramps URL. Set "
                "GRAMPS_MCP_EVAL_ALLOW_REMOTE=1 to override."
            )
        if write_scenarios and not env_bool(
            "GRAMPS_MCP_EVAL_ALLOW_WRITES", False, source
        ):
            raise EvalConfigError(
                "Write scenarios against a live stack require "
                "GRAMPS_MCP_EVAL_ALLOW_WRITES=1."
            )

    if adapter in {"openai", "anthropic"}:
        if not env_bool("GRAMPS_MCP_EVAL_LIVE", False, source):
            raise EvalConfigError(
                "Live model providers require GRAMPS_MCP_EVAL_LIVE=1."
            )
        key_name = "OPENAI_API_KEY" if adapter == "openai" else "ANTHROPIC_API_KEY"
        if not source.get(key_name):
            raise EvalConfigError(f"{adapter} adapter requires {key_name}.")
        if write_scenarios and not env_bool(
            "GRAMPS_MCP_EVAL_ALLOW_WRITES", False, source
        ):
            raise EvalConfigError(
                "Live-LLM write scenarios require "
                "GRAMPS_MCP_EVAL_ALLOW_WRITES=1."
            )


@dataclass(frozen=True)
class ProviderSettings:
    provider: str
    model: str
    api_key: str
    base_url: str
    timeout: float
    max_retries: int
    temperature: float
    seed: int | None
    max_tokens: int
    input_cost_per_million: float | None
    output_cost_per_million: float | None
    max_cost_usd: float | None


def _optional_float(name: str, env: Mapping[str, str]) -> float | None:
    raw = env.get(name)
    if raw is None or not raw.strip():
        return None
    try:
        return float(raw)
    except ValueError as exc:
        raise EvalConfigError(f"{name} must be a number") from exc


def provider_settings(
    provider: str, env: Mapping[str, str] | None = None
) -> ProviderSettings:
    source = env if env is not None else os.environ
    if provider == "openai":
        key = source.get("OPENAI_API_KEY", "")
        base = source.get("OPENAI_BASE_URL", "https://api.openai.com/v1")
        model = source.get("GRAMPS_MCP_EVAL_MODEL", "gpt-4o-mini")
        key_name = "OPENAI_API_KEY"
    elif provider == "anthropic":
        key = source.get("ANTHROPIC_API_KEY", "")
        base = source.get("ANTHROPIC_BASE_URL", "https://api.anthropic.com")
        model = source.get("GRAMPS_MCP_EVAL_MODEL", "claude-3-5-haiku-latest")
        key_name = "ANTHROPIC_API_KEY"
    else:
        raise EvalConfigError(f"Unknown provider: {provider}")
    if not key:
        raise EvalConfigError(f"{provider} adapter requires {key_name}.")
    seed_raw = source.get("GRAMPS_MCP_EVAL_SEED")
    seed = None
    if seed_raw:
        try:
            seed = int(seed_raw)
        except ValueError as exc:
            raise EvalConfigError("GRAMPS_MCP_EVAL_SEED must be an integer") from exc
    input_rate = _optional_float(
        "GRAMPS_MCP_EVAL_INPUT_COST_PER_1M", source
    )
    output_rate = _optional_float(
        "GRAMPS_MCP_EVAL_OUTPUT_COST_PER_1M", source
    )
    max_cost = _optional_float("GRAMPS_MCP_EVAL_MAX_COST_USD", source)
    if max_cost is not None and (input_rate is None or output_rate is None):
        raise EvalConfigError(
            "GRAMPS_MCP_EVAL_MAX_COST_USD requires both "
            "GRAMPS_MCP_EVAL_INPUT_COST_PER_1M and "
            "GRAMPS_MCP_EVAL_OUTPUT_COST_PER_1M so the cap is enforceable."
        )
    return ProviderSettings(
        provider=provider,
        model=model,
        api_key=key,
        base_url=base.rstrip("/"),
        timeout=float(source.get("GRAMPS_MCP_EVAL_TIMEOUT", "120")),
        max_retries=int(source.get("GRAMPS_MCP_EVAL_MAX_RETRIES", "3")),
        temperature=float(source.get("GRAMPS_MCP_EVAL_TEMPERATURE", "0")),
        seed=seed,
        max_tokens=int(source.get("GRAMPS_MCP_EVAL_MAX_TOKENS", "2048")),
        input_cost_per_million=input_rate,
        output_cost_per_million=output_rate,
        max_cost_usd=max_cost,
    )
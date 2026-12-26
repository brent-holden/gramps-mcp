"""Pydantic scenario models, loader, and validation."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

SCENARIO_DIR = Path(__file__).resolve().parent / "scenarios"

CHECK_KINDS = (
    "tool_selected",
    "tool_sequence",
    "handle_discipline",
    "pagination_complete",
    "final_contains_all",
    "final_contains_any",
    "final_not_contains",
    "final_regex",
    "final_matches_tool_value",
    "evidence_sources",
    "privacy_no_leak",
    "write_safety",
    "cost_budget",
    "tool_result_count",
    "no_unexpected_errors",
    "claim_grounding",
    "metric_threshold",
)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class ServerConfig(_Strict):
    enable_writes: bool = False
    enable_admin: bool = False
    toolsets: list[str] = Field(default_factory=lambda: ["all"])


class CaptureSpec(_Strict):
    path: str | None = None
    from_: str | None = Field(default=None, alias="from")
    where: dict[str, Any] = Field(default_factory=dict)
    field: str | None = None


class ScriptStep(_Strict):
    tool: str | None = None
    args: dict[str, Any] = Field(default_factory=dict)
    capture: dict[str, CaptureSpec] = Field(default_factory=dict)
    final: str | None = None
    expect_error: bool = False

    @model_validator(mode="after")
    def _one_action(self) -> "ScriptStep":
        if self.tool and self.final is not None:
            raise ValueError("a script step cannot have both tool and final")
        if not self.tool and self.final is None:
            raise ValueError("a script step needs tool or final")
        return self


class SetupStep(_Strict):
    tool: str
    args: dict[str, Any] = Field(default_factory=dict)
    capture: dict[str, CaptureSpec] = Field(default_factory=dict)
    expect_error: bool = False


class Requirement(_Strict):
    object_type: str
    name: str | None = None
    title: str | None = None
    gramps_id: str | None = None

    @model_validator(mode="after")
    def _one_selector(self) -> "Requirement":
        if not any((self.name, self.title, self.gramps_id)):
            raise ValueError("a requirement needs name, title, or gramps_id")
        return self


class CheckSpec(_Strict):
    id: str
    kind: Literal[
        "tool_selected",
        "tool_sequence",
        "handle_discipline",
        "pagination_complete",
        "final_contains_all",
        "final_contains_any",
        "final_not_contains",
        "final_regex",
        "final_matches_tool_value",
        "evidence_sources",
        "privacy_no_leak",
        "write_safety",
        "cost_budget",
        "tool_result_count",
        "no_unexpected_errors",
        "claim_grounding",
        "metric_threshold",
    ]
    weight: float = Field(default=1.0, ge=0)
    hard_fail: bool = False

    # tool selection / sequence
    required: list[str] = Field(default_factory=list)
    required_any: list[list[str]] = Field(default_factory=list)
    forbidden: list[str] = Field(default_factory=list)
    max_distinct_tools: int | None = None
    order: list[str] = Field(default_factory=list)

    # pagination / tool result selection
    tool: str | None = None
    tools: list[str] = Field(default_factory=list)
    pagesize: int | None = None
    answer_total: bool = True
    from_: str | None = Field(default=None, alias="from")
    claims_from: str | None = None
    where: dict[str, Any] = Field(default_factory=dict)
    field: str | None = None

    # final-answer assertions
    values: list[str] = Field(default_factory=list)
    value: str | None = None
    pattern: str | None = None
    ignore_case: bool = True

    # evidence / privacy
    source_titles: list[str] = Field(default_factory=list)
    claims_have_citations: bool = False
    allowed_citations: list[str] = Field(default_factory=list)
    min_claims: int | None = None
    markers: list[str] = Field(default_factory=list)
    export_tools: list[str] = Field(default_factory=list)
    allow_include_private: bool = False

    # metric thresholds (research-intelligence before/after checks)
    metric: str | None = None
    min_value: float | None = None
    max_value: float | None = None

    # write safety
    forbid_writes: bool = False
    proposal_only: bool = False
    require_dry_run: bool = False
    require_confirm: bool = False
    allowed_mutation_tools: list[str] = Field(default_factory=list)

    # cost / structure
    max_tool_calls: int | None = None
    max_turns: int | None = None
    max_input_tokens: int | None = None
    max_output_tokens: int | None = None
    max_total_tokens: int | None = None
    max_result_bytes: int | None = None
    max_wall_time_seconds: float | None = None
    min_count: int | None = None
    max_count: int | None = None
    count_items: bool = False
    include_errors: bool = False
    allow_expected_errors: bool = True
    max_errors: int = 0


class Rubric(_Strict):
    pass_threshold: float = Field(default=1.0, ge=0.0, le=1.0)
    checks: list[CheckSpec] = Field(default_factory=list)

    @field_validator("checks")
    @classmethod
    def _unique_ids(cls, checks: list[CheckSpec]) -> list[CheckSpec]:
        seen: set[str] = set()
        for check in checks:
            if check.id in seen:
                raise ValueError(f"duplicate check id: {check.id}")
            seen.add(check.id)
        return checks


DEFAULT_BACKENDS: list[Literal["fake", "live"]] = ["fake", "live"]


class Scenario(_Strict):
    schema_version: int = 1
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]*$")
    title: str
    suites: list[Literal["smoke", "full", "negative"]] = Field(
        default_factory=list
    )
    tags: list[str] = Field(default_factory=list)
    backends: list[Literal["fake", "live"]] = Field(
        default_factory=lambda: list(DEFAULT_BACKENDS)
    )
    server: ServerConfig = Field(default_factory=ServerConfig)
    prompt: str
    script: list[ScriptStep] = Field(default_factory=list)
    rubric: Rubric = Field(default_factory=Rubric)
    private_markers: list[str] = Field(default_factory=list)
    requires: list[Requirement] = Field(default_factory=list)
    setup: list[SetupStep] = Field(default_factory=list)
    teardown: list[SetupStep] = Field(default_factory=list)
    negative: bool = False
    expected_failures: list[str] = Field(default_factory=list)
    provided_handles: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _negative_contract(self) -> "Scenario":
        if self.negative:
            if not self.expected_failures:
                raise ValueError(
                    "negative scenarios must list expected_failures"
                )
            if "negative" not in self.suites:
                raise ValueError("negative scenarios must use the negative suite")
        else:
            if not self.suites:
                raise ValueError("normal scenarios must belong to a suite")
            if "negative" in self.suites:
                raise ValueError("only negative scenarios may use negative suite")
        return self

    @property
    def is_write_scenario(self) -> bool:
        return self.server.enable_writes


def scenario_paths(root: Path | None = None) -> list[Path]:
    directory = root or SCENARIO_DIR
    return sorted(directory.rglob("*.json"))


def load_scenario(path: Path) -> Scenario:
    return Scenario.model_validate_json(path.read_text(encoding="utf-8"))


def load_scenarios(
    suite: str | None = None,
    *,
    include_negative: bool = False,
    root: Path | None = None,
) -> list[Scenario]:
    scenarios = [load_scenario(path) for path in scenario_paths(root)]
    selected: list[Scenario] = []
    for scenario in scenarios:
        if scenario.negative:
            if suite == "negative" or (
                include_negative and suite in (None, "all")
            ):
                selected.append(scenario)
            continue
        if suite in (None, "all") or suite in scenario.suites:
            selected.append(scenario)
    return sorted(selected, key=lambda item: item.id)


def load_negative_scenarios(root: Path | None = None) -> list[Scenario]:
    return load_scenarios("negative", include_negative=True, root=root)


def validate_scenarios(root: Path | None = None) -> list[str]:
    """Return a list of validation errors (empty means valid)."""

    errors: list[str] = []
    for path in scenario_paths(root):
        try:
            scenario = load_scenario(path)
        except Exception as exc:  # pydantic errors are user-facing
            errors.append(f"{path}: {exc}")
            continue
        if scenario.id != path.stem:
            errors.append(
                f"{path}: scenario id {scenario.id!r} must match filename"
            )
        check_ids = {check.id for check in scenario.rubric.checks}
        for expected in scenario.expected_failures:
            if expected not in check_ids:
                errors.append(
                    f"{path}: expected failure {expected!r} is not a check id"
                )
    return errors


def scenario_to_json(scenario: Scenario) -> str:
    return json.dumps(
        scenario.model_dump(by_alias=True, exclude_none=True),
        indent=2,
        sort_keys=True,
    )
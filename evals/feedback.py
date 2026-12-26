"""Structured beta feedback models, validation, and schema helpers.

WS17 collects real-world validation feedback as JSON.  The models in this
module are the single source of truth for ``feedback-schema.json``; the
schema is generated, not hand-maintained, so the two cannot drift.

The module is intentionally local and dependency-light: it imports only
pydantic and the scenario script-step model, performs no network access, and
never imports the ``gramps_mcp`` runtime.

Typical use::

    python -m evals.feedback template --output feedback.json
    python -m evals.feedback validate feedback.json
    python -m evals.feedback schema --check
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Final, Literal, Sequence

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from .scenarios import ScriptStep

SCHEMA_VERSION: Final = 1
SCHEMA_PATH = Path(__file__).resolve().with_name("feedback-schema.json")

ClientName = Literal[
    "claude-code", "claude-desktop", "hermes", "generic", "other"
]
Transport = Literal["stdio", "streamable-http"]
SessionType = Literal["dry-run", "beta"]
TreeSize = Literal["small", "medium", "large", "very-large", "unknown"]
MediaLayout = Literal[
    "none", "relative", "absolute", "mixed", "remote", "unknown"
]
Outcome = Literal["success", "partial", "failure", "blocked", "not-run"]
WriteSafety = Literal["pass", "fail", "not-applicable"]
Workflow = Literal[
    "search",
    "evidence",
    "relationship",
    "timeline",
    "pagination",
    "privacy",
    "write",
    "undo",
    "import",
    "export",
    "research",
    "media",
    "setup",
    "other",
]
FailureCategory = Literal[
    "task-failure",
    "wrong-tool",
    "invented-handle",
    "citation-accuracy",
    "write-safety",
    "privacy-leak",
    "latency",
    "token-cost",
    "confusing-tool",
    "missing-workflow",
    "trust-undo",
    "other",
]
Severity = Literal["critical", "high", "medium", "low"]

_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_PARTICIPANT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")


class FeedbackError(ValueError):
    """A feedback file could not be read or validated."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class Consent(_Strict):
    """Consent gates for collection and later use of a session.

    ``participate`` is a required literal ``true`` so the generated JSON
    Schema rejects consent-violating documents as well as the loader.
    """

    participate: Literal[True]
    data_sharing: bool = False
    recording: bool = False
    quotes: bool = False


class Participant(_Strict):
    """Pseudonymous participant identity; never a real name or email."""

    id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
    role: str = "genealogist"


class MediaProfile(_Strict):
    files: int | None = Field(default=None, ge=0)
    total_mb: float | None = Field(default=None, ge=0)
    layout: MediaLayout = "unknown"
    missing: bool = False


class TreeProfile(_Strict):
    """Pseudonymous tree characteristics used for matrix coverage."""

    label: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
    size: TreeSize = "unknown"
    people_count: int | None = Field(default=None, ge=0)
    languages: list[str] = Field(default_factory=list)
    calendars: list[str] = Field(default_factory=list)
    media: MediaProfile = Field(default_factory=MediaProfile)
    privacy_needs: list[str] = Field(default_factory=list)


class ClientInfo(_Strict):
    name: ClientName
    version: str = ""
    transport: Transport = "stdio"
    profile: str = ""
    toolsets: list[str] = Field(default_factory=list)
    config_notes: str = ""


class Environment(_Strict):
    os: str = ""
    deployment: str = ""
    gramps_web_version: str = ""
    server_version: str = ""
    provider: str = ""
    model: str = ""


class TaskMetrics(_Strict):
    """Per-task measurements using the existing eval metric vocabulary."""

    tool_calls: int | None = Field(default=None, ge=0)
    turns: int | None = Field(default=None, ge=0)
    wrong_tool_calls: int = Field(default=0, ge=0)
    invented_handles: list[str] = Field(default_factory=list)
    citation_accuracy: float | None = Field(default=None, ge=0.0, le=1.0)
    write_safety: WriteSafety = "not-applicable"
    latency_ms: float | None = Field(default=None, ge=0)
    input_tokens: int | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=0)
    total_tokens: int | None = Field(default=None, ge=0)
    estimated_cost_usd: float | None = Field(default=None, ge=0)


class TaskFeedback(_Strict):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]*$")
    workflow: Workflow = "other"
    prompt: str = ""
    outcome: Outcome = "not-run"
    metrics: TaskMetrics = Field(default_factory=TaskMetrics)
    failure_ids: list[str] = Field(default_factory=list)
    notes: str = ""


class Failure(_Strict):
    """One observed failure or confusing behavior.

    ``signature`` is a stable, reporter-supplied clustering key.  When it is
    omitted the report generator falls back to a Unicode-aware normalized
    summary.  Set ``synthetic`` only when ``script``, prompts, and markers
    contain no real tree data; only synthetic failures contribute executable
    candidate scenario steps.  ``synthetic_markers`` holds explicitly safe
    detection patterns for privacy regressions and is the only marker list
    copied into candidates; declared ``private_markers`` are always redacted.
    """

    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]*$")
    task_id: str | None = None
    category: FailureCategory = "other"
    severity: Severity = "medium"
    summary: str
    expected: str = ""
    actual: str = ""
    signature: str | None = None
    occurrences: int = Field(default=1, ge=1)
    reproducible: bool = True
    steps: list[str] = Field(default_factory=list)
    tools: list[str] = Field(default_factory=list)
    expected_tools: list[str] = Field(default_factory=list)
    wrong_tools: list[str] = Field(default_factory=list)
    expected_sources: list[str] = Field(default_factory=list)
    suggested_checks: list[str] = Field(default_factory=list)
    existing_scenario: str | None = None
    candidate_scenario: str | None = Field(
        default=None, pattern=r"^[a-z0-9][a-z0-9-]*$"
    )
    requires_writes: bool = False
    synthetic: bool = False
    synthetic_prompt: str | None = None
    synthetic_markers: list[str] = Field(default_factory=list)
    script: list[ScriptStep] = Field(default_factory=list)
    latency_budget_seconds: float | None = Field(default=None, gt=0)
    token_budget: int | None = Field(default=None, gt=0)


class FeedbackSession(_Strict):
    schema_version: Literal[1] = SCHEMA_VERSION
    session_id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]*$")
    session_type: SessionType
    recorded_at: datetime
    participant: Participant
    consent: Consent
    client: ClientInfo
    tree: TreeProfile
    environment: Environment = Field(default_factory=Environment)
    tasks: list[TaskFeedback] = Field(default_factory=list)
    failures: list[Failure] = Field(default_factory=list)
    confusing_tools: list[str] = Field(default_factory=list)
    missing_workflows: list[str] = Field(default_factory=list)
    trust_undo: str = ""
    notes: str = ""
    private_markers: list[str] = Field(default_factory=list)

    @field_validator("schema_version")
    @classmethod
    def _supported_version(cls, value: int) -> int:
        if value != SCHEMA_VERSION:
            raise ValueError(
                f"unsupported schema_version {value}; expected {SCHEMA_VERSION}"
            )
        return value

    @model_validator(mode="after")
    def _consistent_ids(self) -> "FeedbackSession":
        if not self.consent.participate:
            raise ValueError("consent.participate must be true")
        task_ids = [task.id for task in self.tasks]
        failure_ids = [failure.id for failure in self.failures]
        if len(task_ids) != len(set(task_ids)):
            raise ValueError("duplicate task id")
        if len(failure_ids) != len(set(failure_ids)):
            raise ValueError("duplicate failure id")
        known_failures = set(failure_ids)
        for task in self.tasks:
            unknown = set(task.failure_ids) - known_failures
            if unknown:
                raise ValueError(
                    f"task {task.id!r} references unknown failures: "
                    f"{sorted(unknown)}"
                )
        known_tasks = set(task_ids)
        for failure in self.failures:
            if failure.task_id is not None and failure.task_id not in known_tasks:
                raise ValueError(
                    f"failure {failure.id!r} references unknown task "
                    f"{failure.task_id!r}"
                )
        return self


# Short alias for callers that prefer ``Feedback``.
Feedback = FeedbackSession


def feedback_json_schema() -> dict[str, Any]:
    """Return the generated JSON Schema for a feedback session."""

    schema = FeedbackSession.model_json_schema()
    schema["$schema"] = "https://json-schema.org/draft/2020-12/schema"
    schema["title"] = "Gramps MCP beta feedback session"
    schema["description"] = (
        "Structural schema for WS17 beta feedback. Use pseudonymous "
        "participant/tree identifiers and synthetic reproductions; never "
        "include credentials or raw private tree data. Cross-field rules "
        "(task.failure_ids and failure.task_id referential integrity) are "
        "enforced by the loader, not by this structural schema: "
        "`python -m evals.feedback validate` is authoritative."
    )
    return schema


def schema_text() -> str:
    return json.dumps(feedback_json_schema(), indent=2, sort_keys=True) + "\n"


def feedback_template() -> dict[str, Any]:
    """Return a minimal valid feedback document with synthetic values."""

    return {
        "schema_version": SCHEMA_VERSION,
        "session_id": "beta-0000",
        "session_type": "dry-run",
        "recorded_at": "2026-01-01T12:00:00Z",
        "participant": {"id": "P00", "role": "genealogist"},
        "consent": {
            "participate": True,
            "data_sharing": False,
            "recording": False,
            "quotes": False,
        },
        "client": {
            "name": "claude-code",
            "version": "",
            "transport": "stdio",
            "profile": "claude-code",
            "toolsets": ["essential", "research"],
            "config_notes": "",
        },
        "tree": {
            "label": "synthetic-small",
            "size": "small",
            "people_count": 250,
            "languages": ["en"],
            "calendars": ["Gregorian"],
            "media": {
                "files": 0,
                "total_mb": 0,
                "layout": "none",
                "missing": False,
            },
            "privacy_needs": ["no-private-data"],
        },
        "environment": {
            "os": "",
            "deployment": "local-fake",
            "gramps_web_version": "",
            "server_version": "",
            "provider": "none",
            "model": "scripted",
        },
        "tasks": [
            {
                "id": "task-search",
                "workflow": "search",
                "prompt": "Find a synthetic person and report their Gramps ID.",
                "outcome": "success",
                "metrics": {
                    "tool_calls": 2,
                    "turns": 3,
                    "wrong_tool_calls": 0,
                    "invented_handles": [],
                    "write_safety": "not-applicable",
                    "latency_ms": 125.0,
                },
                "failure_ids": [],
                "notes": "",
            }
        ],
        "failures": [],
        "confusing_tools": [],
        "missing_workflows": [],
        "trust_undo": "",
        "notes": "",
        "private_markers": [],
    }


def load_feedback(path: str | Path) -> FeedbackSession:
    """Load and validate one feedback JSON file."""

    source = Path(path)
    try:
        raw = source.read_text(encoding="utf-8")
    except OSError as exc:
        raise FeedbackError(f"{source}: cannot read feedback: {exc}") from exc
    try:
        return FeedbackSession.model_validate_json(raw)
    except Exception as exc:
        raise FeedbackError(f"{source}: invalid feedback: {exc}") from exc


def feedback_paths(inputs: Sequence[str | Path]) -> list[Path]:
    """Expand files/directories into a deterministic feedback file list."""

    paths: list[Path] = []
    for raw in inputs:
        path = Path(raw)
        if path.is_dir():
            for child in sorted(path.glob("*.json")):
                if child.name == "feedback-schema.json":
                    continue
                paths.append(child)
        else:
            paths.append(path)
    return paths


def load_feedback_many(
    inputs: Sequence[str | Path],
) -> tuple[list[FeedbackSession], list[str]]:
    """Load every feedback file, returning ``(sessions, errors)``."""

    sessions: list[FeedbackSession] = []
    errors: list[str] = []
    paths = feedback_paths(inputs)
    if not paths:
        return sessions, ["no feedback files found"]
    for path in paths:
        try:
            sessions.append(load_feedback(path))
        except FeedbackError as exc:
            errors.append(str(exc))
    return sessions, errors


def validate_feedback(path: str | Path) -> list[str]:
    """Return validation errors for one file (empty means valid)."""

    try:
        load_feedback(path)
    except FeedbackError as exc:
        return [str(exc)]
    return []


def validate_feedback_many(inputs: Sequence[str | Path]) -> list[str]:
    _, errors = load_feedback_many(inputs)
    return errors


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    validate = subparsers.add_parser(
        "validate", help="validate feedback JSON files"
    )
    validate.add_argument("paths", nargs="+", help="feedback files or dirs")

    template = subparsers.add_parser(
        "template", help="print or write a valid feedback template"
    )
    template.add_argument("--output", type=Path, default=None)

    schema = subparsers.add_parser(
        "schema", help="print, write, or check feedback-schema.json"
    )
    schema.add_argument("--output", type=Path, default=None)
    schema.add_argument(
        "--check",
        action="store_true",
        help="verify the committed schema matches the models",
    )

    args = parser.parse_args(argv)

    if args.command == "validate":
        sessions, errors = load_feedback_many(args.paths)
        for error in errors:
            print(f"error: {error}", file=sys.stderr)
        if errors:
            return 1
        print(f"validated {len(sessions)} feedback session(s)")
        return 0

    if args.command == "template":
        text = json.dumps(feedback_template(), indent=2, sort_keys=True) + "\n"
        if args.output:
            _write(args.output, text)
            print(f"wrote feedback template to {args.output}")
        else:
            sys.stdout.write(text)
        return 0

    if args.command == "schema":
        text = schema_text()
        if args.check:
            try:
                current = SCHEMA_PATH.read_text(encoding="utf-8")
            except OSError as exc:
                print(f"error: cannot read {SCHEMA_PATH}: {exc}", file=sys.stderr)
                return 1
            if current != text:
                print(
                    f"error: {SCHEMA_PATH} is stale; regenerate with "
                    "python -m evals.feedback schema --output "
                    "evals/feedback-schema.json",
                    file=sys.stderr,
                )
                return 1
            print(f"feedback schema up to date: {SCHEMA_PATH}")
            return 0
        if args.output:
            _write(args.output, text)
            print(f"wrote feedback schema to {args.output}")
        else:
            sys.stdout.write(text)
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
"""In-memory trace types shared by the runner, scorer, and reports."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .models.base import ToolSpec, Usage


@dataclass
class ToolCallRecord:
    index: int
    name: str
    args: dict[str, Any]
    result: Any = None
    is_error: bool = False
    error_text: str | None = None
    duration_ms: float = 0.0
    result_bytes: int = 0
    annotations: dict[str, Any] = field(default_factory=dict)
    expected_error: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "name": self.name,
            "args": self.args,
            "result": self.result,
            "is_error": self.is_error,
            "error_text": self.error_text,
            "duration_ms": self.duration_ms,
            "result_bytes": self.result_bytes,
            "annotations": self.annotations,
            "expected_error": self.expected_error,
        }


@dataclass
class Trace:
    scenario_id: str
    backend: str
    model_key: str
    tool_calls: list[ToolCallRecord] = field(default_factory=list)
    turns: int = 0
    final_text: str = ""
    usage: Usage = field(default_factory=Usage)
    result_bytes: int = 0
    duration_ms: float = 0.0
    tool_surface: list[ToolSpec] = field(default_factory=list)
    started_at: str = ""
    finished_at: str = ""
    finish_reason: str = "stop"
    errors: list[str] = field(default_factory=list)
    expected_error_mismatches: list[str] = field(default_factory=list)
    cleanup_ok: bool = True
    provided_handles: list[str] = field(default_factory=list)
    setup_handles: list[str] = field(default_factory=list)
    captures: dict[str, Any] = field(default_factory=dict)

    @property
    def tool_names(self) -> list[str]:
        return [call.name for call in self.tool_calls]

    def to_dict(self) -> dict[str, Any]:
        return {
            "scenario_id": self.scenario_id,
            "backend": self.backend,
            "model_key": self.model_key,
            "tool_calls": [call.to_dict() for call in self.tool_calls],
            "turns": self.turns,
            "final_text": self.final_text,
            "usage": {
                "input_tokens": self.usage.input_tokens,
                "output_tokens": self.usage.output_tokens,
                "total_tokens": self.usage.total_tokens,
                "source": self.usage.source,
                "estimated_cost_usd": self.usage.estimated_cost_usd,
            },
            "result_bytes": self.result_bytes,
            "duration_ms": self.duration_ms,
            "tool_surface": [
                {
                    "name": tool.name,
                    "description": tool.description,
                    "input_schema": tool.input_schema,
                    "annotations": tool.annotations,
                }
                for tool in self.tool_surface
            ],
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "finish_reason": self.finish_reason,
            "errors": list(self.errors),
            "expected_error_mismatches": list(
                self.expected_error_mismatches
            ),
            "cleanup_ok": self.cleanup_ok,
            "provided_handles": list(self.provided_handles),
            "setup_handles": list(self.setup_handles),
            "captures": self.captures,
        }
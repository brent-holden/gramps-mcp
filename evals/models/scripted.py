"""Deterministic scripted model used by the no-key CI lane."""

from __future__ import annotations

from typing import Any

from ..jsonpath import MISSING, find_item, get_path, interpolate
from ..scenarios import CaptureSpec, Scenario, ScriptStep
from .base import ModelTurn, ToolCall, ToolSpec, Usage


class ScriptError(Exception):
    """A scenario script could not be executed against a tool result."""


def capture_value(
    payload: Any, spec: CaptureSpec, context: dict[str, Any]
) -> Any:
    """Resolve one capture specification against structured tool output."""

    if spec.path:
        path = interpolate(spec.path, context)
        return get_path(payload, path)
    if spec.from_:
        base = get_path(payload, interpolate(spec.from_, context))
    else:
        base = payload
    where = interpolate(spec.where, context) if spec.where else {}
    if isinstance(base, dict) and where:
        candidates: list[Any] = [
            value for value in base.values() if isinstance(value, (dict, list))
        ]
    elif isinstance(base, (list, tuple)):
        candidates = list(base)
    else:
        candidates = [base]
    item = find_item(candidates, where)
    if item is MISSING:
        raise ScriptError(f"capture matched no item (from={spec.from_!r})")
    if spec.field:
        return get_path(item, interpolate(spec.field, context))
    return item


class ScriptedModel:
    """Emit a scenario's scripted tool calls, then its final answer.

    It does not measure model intelligence.  It proves that the server,
    scenarios, rubrics, cost accounting, and baselines are deterministic.
    """

    def __init__(
        self, scenario: Scenario, *, context: dict[str, Any] | None = None
    ) -> None:
        self.scenario = scenario
        self.context = dict(context or {})
        self.captures: dict[str, Any] = {}
        self.step_index = 0
        self.turn_count = 0
        self._pending_step: ScriptStep | None = None
        self.last_step_expect_error = False
        self.expected_error_mismatches: list[str] = []

    @property
    def model_key(self) -> str:
        return "scripted"

    def _context(self) -> dict[str, Any]:
        return {**self.context, **self.captures}

    async def next_turn(
        self, messages: list[dict[str, Any]], tools: list[ToolSpec]
    ) -> ModelTurn:
        self.turn_count += 1
        if self.step_index >= len(self.scenario.script):
            return ModelTurn(text="", finish_reason="stop")
        step = self.scenario.script[self.step_index]
        self.step_index += 1
        self.last_step_expect_error = step.expect_error
        if step.final is not None:
            text = interpolate(step.final, self._context())
            return ModelTurn(text=str(text), finish_reason="stop")
        assert step.tool is not None
        args = interpolate(step.args, self._context())
        call = ToolCall(
            id=f"script-{self.scenario.id}-{self.step_index}",
            name=step.tool,
            args=args,
        )
        self._pending_step = step
        return ModelTurn(
            tool_calls=[call],
            finish_reason="tool_calls",
            usage=Usage(source="none"),
        )

    def observe_tool_result(
        self, call: ToolCall, result: Any, *, is_error: bool
    ) -> None:
        step = self._pending_step
        self._pending_step = None
        if step is None:
            return
        if step.expect_error and not is_error:
            self.expected_error_mismatches.append(call.name)
        if is_error:
            return
        for name, spec in step.capture.items():
            try:
                self.captures[name] = capture_value(
                    result, spec, self._context()
                )
            except (KeyError, ScriptError) as exc:
                raise ScriptError(
                    f"capture {name!r} failed for {call.name}: {exc}"
                ) from exc

    def observe_tool_error(self, call: ToolCall, message: str) -> None:
        self.observe_tool_result(call, {"error": message}, is_error=True)
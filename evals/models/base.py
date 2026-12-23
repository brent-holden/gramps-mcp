"""Model protocol and provider-neutral turn types."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable


@dataclass(frozen=True)
class ToolSpec:
    """Provider-neutral MCP tool description."""

    name: str
    description: str = ""
    input_schema: dict[str, Any] = field(default_factory=dict)
    annotations: dict[str, Any] = field(default_factory=dict)


@dataclass
class ToolCall:
    """One model-requested tool invocation."""

    id: str
    name: str
    args: dict[str, Any] = field(default_factory=dict)
    raw_arguments: str | None = None
    expected_error: bool = False


@dataclass
class Usage:
    """Token/cost accounting for one turn."""

    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    source: str = "none"  # provider, estimated, none
    estimated_cost_usd: float | None = None

    def add(self, other: "Usage") -> "Usage":
        def total(a: int | None, b: int | None) -> int | None:
            if a is None and b is None:
                return None
            return (a or 0) + (b or 0)

        return Usage(
            input_tokens=total(self.input_tokens, other.input_tokens),
            output_tokens=total(self.output_tokens, other.output_tokens),
            total_tokens=total(self.total_tokens, other.total_tokens),
            source=self.source if self.source == other.source else "mixed",
            estimated_cost_usd=(
                None
                if self.estimated_cost_usd is None
                and other.estimated_cost_usd is None
                else (self.estimated_cost_usd or 0.0)
                + (other.estimated_cost_usd or 0.0)
            ),
        )


@dataclass
class ModelTurn:
    """One assistant turn returned by a model adapter."""

    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    finish_reason: str = "stop"
    latency_ms: float = 0.0
    raw: Any = None


@runtime_checkable
class Model(Protocol):
    """The only interface the runner needs from a model."""

    async def next_turn(
        self, messages: list[dict[str, Any]], tools: list[ToolSpec]
    ) -> ModelTurn: ...

    def observe_tool_result(
        self, call: ToolCall, result: Any, *, is_error: bool
    ) -> None: ...


def system_message(text: str) -> dict[str, Any]:
    return {"role": "system", "content": text}


def user_message(text: str) -> dict[str, Any]:
    return {"role": "user", "content": text}


def assistant_message(
    text: str, tool_calls: list[ToolCall] | None = None
) -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": text,
        "tool_calls": [
            {"id": call.id, "name": call.name, "args": call.args}
            for call in (tool_calls or [])
        ],
    }


def tool_message(
    call: ToolCall, content: str, *, is_error: bool
) -> dict[str, Any]:
    return {
        "role": "tool",
        "tool_call_id": call.id,
        "name": call.name,
        "content": content,
        "is_error": is_error,
    }
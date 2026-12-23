"""Replay recorded model turns against a fresh backend."""

from __future__ import annotations

import json
from typing import Any

from .base import ModelTurn, ToolCall, ToolSpec, Usage


class ReplayModel:
    """Replay ``model_response`` events from a transcript.

    Tool calls are re-executed against the selected backend, so a live run's
    tool path can be reproduced without calling the provider again.
    """

    def __init__(self, events: list[dict[str, Any]]) -> None:
        self.turns = [
            event for event in events if event.get("event") == "model_response"
        ]
        self.expected_by_call: dict[tuple[str, str], bool] = {}
        for event in events:
            if event.get("event") != "tool_call":
                continue
            key = (
                str(event.get("name", "")),
                json.dumps(event.get("args") or {}, sort_keys=True, default=str),
            )
            self.expected_by_call[key] = self.expected_by_call.get(
                key, False
            ) or bool(event.get("expected_error"))
        self.index = 0

    @property
    def model_key(self) -> str:
        return "replay"

    async def next_turn(
        self, messages: list[dict[str, Any]], tools: list[ToolSpec]
    ) -> ModelTurn:
        if self.index >= len(self.turns):
            return ModelTurn(text="", finish_reason="stop")
        event = self.turns[self.index]
        self.index += 1
        calls = []
        for position, item in enumerate(event.get("tool_calls") or []):
            name = str(item.get("name", ""))
            args = dict(item.get("args") or {})
            key = (name, json.dumps(args, sort_keys=True, default=str))
            expected_error = bool(
                item.get("expected_error")
            ) or self.expected_by_call.get(key, False)
            calls.append(
                ToolCall(
                    id=str(
                        item.get("id") or f"replay-{self.index}-{position}"
                    ),
                    name=name,
                    args=args,
                    expected_error=expected_error,
                )
            )
        usage_data = event.get("usage") or {}
        usage = Usage(
            input_tokens=usage_data.get("input_tokens"),
            output_tokens=usage_data.get("output_tokens"),
            total_tokens=usage_data.get("total_tokens"),
            source=str(usage_data.get("source") or "none"),
            estimated_cost_usd=usage_data.get("estimated_cost_usd"),
        )
        return ModelTurn(
            text=str(event.get("text") or ""),
            tool_calls=calls,
            usage=usage,
            finish_reason=str(event.get("finish_reason") or "stop"),
        )

    def observe_tool_result(
        self, call: ToolCall, result: Any, *, is_error: bool
    ) -> None:
        return None
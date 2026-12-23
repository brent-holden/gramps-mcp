"""Anthropic Messages adapter (httpx only)."""

from __future__ import annotations

import json
from typing import Any

import httpx

from ..config import ProviderSettings
from ._http import post_json
from .base import ModelTurn, ToolCall, ToolSpec, Usage


def anthropic_tools(tools: list[ToolSpec]) -> list[dict[str, Any]]:
    return [
        {
            "name": tool.name,
            "description": tool.description,
            "input_schema": tool.input_schema
            or {"type": "object", "properties": {}},
        }
        for tool in tools
    ]


def anthropic_messages(
    messages: list[dict[str, Any]],
) -> tuple[str, list[dict[str, Any]]]:
    system_parts: list[str] = []
    converted: list[dict[str, Any]] = []
    for message in messages:
        role = message.get("role")
        if role == "system":
            system_parts.append(str(message.get("content") or ""))
        elif role == "user":
            converted.append(
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": str(message.get("content") or "")}
                    ],
                }
            )
        elif role == "assistant":
            blocks: list[dict[str, Any]] = []
            text = message.get("content")
            if text:
                blocks.append({"type": "text", "text": str(text)})
            for call in message.get("tool_calls") or []:
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": call["id"],
                        "name": call["name"],
                        "input": call.get("args") or {},
                    }
                )
            converted.append({"role": "assistant", "content": blocks})
        elif role == "tool":
            converted.append(
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": message.get("tool_call_id"),
                            "content": str(message.get("content") or ""),
                            "is_error": bool(message.get("is_error")),
                        }
                    ],
                }
            )
    return "\n\n".join(part for part in system_parts if part), converted


class AnthropicModel:
    def __init__(
        self,
        settings: ProviderSettings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.settings = settings
        self._client = httpx.AsyncClient(
            timeout=settings.timeout, transport=transport
        )

    @property
    def model_key(self) -> str:
        return f"anthropic_{self.settings.model}"

    async def aclose(self) -> None:
        await self._client.aclose()

    def _cost(self, input_tokens: int | None, output_tokens: int | None) -> float | None:
        if (
            self.settings.input_cost_per_million is None
            or self.settings.output_cost_per_million is None
        ):
            return None
        return (
            (input_tokens or 0) * self.settings.input_cost_per_million
            + (output_tokens or 0) * self.settings.output_cost_per_million
        ) / 1_000_000

    async def next_turn(
        self, messages: list[dict[str, Any]], tools: list[ToolSpec]
    ) -> ModelTurn:
        system, converted = anthropic_messages(messages)
        payload: dict[str, Any] = {
            "model": self.settings.model,
            "max_tokens": self.settings.max_tokens,
            "temperature": self.settings.temperature,
            "system": system,
            "messages": converted,
            "tools": anthropic_tools(tools),
        }
        headers = {
            "x-api-key": self.settings.api_key,
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
        }
        data = await post_json(
            self._client,
            f"{self.settings.base_url}/v1/messages",
            headers=headers,
            payload=payload,
            max_retries=self.settings.max_retries,
        )
        text_parts: list[str] = []
        calls: list[ToolCall] = []
        for block in data.get("content") or []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text":
                text_parts.append(str(block.get("text") or ""))
            elif block.get("type") == "tool_use":
                calls.append(
                    ToolCall(
                        id=str(block.get("id") or ""),
                        name=str(block.get("name") or ""),
                        args=dict(block.get("input") or {}),
                        raw_arguments=json.dumps(block.get("input") or {}),
                    )
                )
        usage_data = data.get("usage") or {}
        input_tokens = usage_data.get("input_tokens")
        output_tokens = usage_data.get("output_tokens")
        total = None
        if input_tokens is not None or output_tokens is not None:
            total = (input_tokens or 0) + (output_tokens or 0)
        usage = Usage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=total,
            source="provider",
            estimated_cost_usd=self._cost(input_tokens, output_tokens),
        )
        return ModelTurn(
            text="".join(text_parts),
            tool_calls=calls,
            usage=usage,
            finish_reason=str(data.get("stop_reason") or "stop"),
            raw=data,
        )

    def observe_tool_result(
        self, call: ToolCall, result: Any, *, is_error: bool
    ) -> None:
        return None
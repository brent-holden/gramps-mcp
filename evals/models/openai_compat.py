"""OpenAI-compatible chat-completions adapter (httpx only)."""

from __future__ import annotations

import json
from typing import Any

import httpx

from ..config import ProviderSettings
from ._http import json_arguments, post_json
from .base import ModelTurn, ToolCall, ToolSpec, Usage


def openai_tools(tools: list[ToolSpec]) -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": tool.name,
                "description": tool.description,
                "parameters": tool.input_schema
                or {"type": "object", "properties": {}},
            },
        }
        for tool in tools
    ]


def openai_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    converted: list[dict[str, Any]] = []
    for message in messages:
        role = message.get("role")
        if role in {"system", "user"}:
            converted.append(
                {"role": role, "content": str(message.get("content") or "")}
            )
        elif role == "assistant":
            payload: dict[str, Any] = {
                "role": "assistant",
                "content": message.get("content") or None,
            }
            calls = message.get("tool_calls") or []
            if calls:
                payload["tool_calls"] = [
                    {
                        "id": call["id"],
                        "type": "function",
                        "function": {
                            "name": call["name"],
                            "arguments": json.dumps(call.get("args") or {}),
                        },
                    }
                    for call in calls
                ]
            converted.append(payload)
        elif role == "tool":
            converted.append(
                {
                    "role": "tool",
                    "tool_call_id": message.get("tool_call_id"),
                    "content": str(message.get("content") or ""),
                }
            )
    return converted


class OpenAICompatModel:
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
        return f"openai_{self.settings.model}"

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
        payload: dict[str, Any] = {
            "model": self.settings.model,
            "messages": openai_messages(messages),
            "tools": openai_tools(tools),
            "tool_choice": "auto",
            "temperature": self.settings.temperature,
            "max_tokens": self.settings.max_tokens,
        }
        if self.settings.seed is not None:
            payload["seed"] = self.settings.seed
        headers = {
            "Authorization": f"Bearer {self.settings.api_key}",
            "Content-Type": "application/json",
        }
        data = await post_json(
            self._client,
            f"{self.settings.base_url}/chat/completions",
            headers=headers,
            payload=payload,
            max_retries=self.settings.max_retries,
        )
        choices = data.get("choices") or []
        if not choices:
            raise ValueError("Provider returned no choices")
        message = choices[0].get("message") or {}
        text = message.get("content") or ""
        calls: list[ToolCall] = []
        for index, raw in enumerate(message.get("tool_calls") or []):
            function = raw.get("function") or {}
            args, error = json_arguments(function.get("arguments"))
            call = ToolCall(
                id=str(raw.get("id") or f"openai-call-{index}"),
                name=str(function.get("name") or ""),
                args=args,
                raw_arguments=function.get("arguments"),
            )
            if error:
                call.args = {"__parse_error__": error}
            calls.append(call)
        usage_data = data.get("usage") or {}
        input_tokens = usage_data.get("prompt_tokens")
        output_tokens = usage_data.get("completion_tokens")
        total_tokens = usage_data.get("total_tokens")
        usage = Usage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=total_tokens,
            source="provider",
            estimated_cost_usd=self._cost(input_tokens, output_tokens),
        )
        return ModelTurn(
            text=str(text),
            tool_calls=calls,
            usage=usage,
            finish_reason=str(choices[0].get("finish_reason") or "stop"),
            raw=data,
        )

    def observe_tool_result(
        self, call: ToolCall, result: Any, *, is_error: bool
    ) -> None:
        return None
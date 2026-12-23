from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from evals.config import ProviderError, ProviderSettings
from evals.models._http import json_arguments
from evals.models.anthropic import (
    AnthropicModel,
    anthropic_messages,
    anthropic_tools,
)
from evals.models.base import ToolSpec
from evals.models.openai_compat import (
    OpenAICompatModel,
    openai_messages,
    openai_tools,
)


def settings(provider: str, **overrides: Any) -> ProviderSettings:
    payload: dict[str, Any] = {
        "provider": provider,
        "model": "test-model",
        "api_key": "test-key-123456",
        "base_url": "https://provider.test/v1"
        if provider == "openai"
        else "https://provider.test",
        "timeout": 5.0,
        "max_retries": 2,
        "temperature": 0.0,
        "seed": 7,
        "max_tokens": 512,
        "input_cost_per_million": 1.0,
        "output_cost_per_million": 2.0,
        "max_cost_usd": None,
    }
    payload.update(overrides)
    return ProviderSettings(**payload)


def tools() -> list[ToolSpec]:
    return [
        ToolSpec(
            name="gramps_search",
            description="Search",
            input_schema={
                "type": "object",
                "properties": {"query": {"type": "string"}},
            },
        )
    ]


def test_tool_schema_conversion():
    openai = openai_tools(tools())[0]["function"]
    assert openai["name"] == "gramps_search"
    assert openai["parameters"]["properties"]["query"]["type"] == "string"
    anthropic = anthropic_tools(tools())[0]
    assert anthropic["name"] == "gramps_search"
    assert anthropic["input_schema"]["type"] == "object"


def test_message_conversion_includes_tool_calls_and_results():
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "hello"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "c1", "name": "gramps_search", "args": {"query": "x"}}
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "c1",
            "name": "gramps_search",
            "content": "{}",
            "is_error": False,
        },
    ]
    openai = openai_messages(messages)
    assert openai[2]["tool_calls"][0]["function"]["name"] == "gramps_search"
    assert openai[3]["role"] == "tool"
    system, anthropic = anthropic_messages(messages)
    assert system == "sys"
    assert anthropic[1]["content"][0]["type"] == "tool_use"
    assert anthropic[2]["content"][0]["type"] == "tool_result"


@pytest.mark.anyio
async def test_openai_tool_call_parsing_and_usage():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/chat/completions"
        assert request.headers["Authorization"] == "Bearer test-key-123456"
        body = json.loads(request.content)
        assert body["temperature"] == 0
        assert body["seed"] == 7
        assert body["max_tokens"] == 512
        assert body["tools"][0]["function"]["name"] == "gramps_search"
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "tool_calls",
                        "message": {
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "call-1",
                                    "type": "function",
                                    "function": {
                                        "name": "gramps_search",
                                        "arguments": '{"query": "John"}',
                                    },
                                }
                            ],
                        },
                    }
                ],
                "usage": {
                    "prompt_tokens": 10,
                    "completion_tokens": 5,
                    "total_tokens": 15,
                },
            },
        )

    model = OpenAICompatModel(
        settings("openai"), transport=httpx.MockTransport(handler)
    )
    try:
        turn = await model.next_turn(
            [{"role": "user", "content": "find John"}], tools()
        )
    finally:
        await model.aclose()
    assert turn.tool_calls[0].name == "gramps_search"
    assert turn.tool_calls[0].args == {"query": "John"}
    assert turn.usage.input_tokens == 10
    assert turn.usage.output_tokens == 5
    assert turn.usage.source == "provider"
    assert turn.usage.estimated_cost_usd == pytest.approx((10 * 1 + 5 * 2) / 1e6)


@pytest.mark.anyio
async def test_openai_retries_rate_limits_and_hides_key():
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        if calls["count"] == 1:
            return httpx.Response(
                429, headers={"Retry-After": "0.1"}, json={"error": {}}
            )
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "ok"}}],
                "usage": {},
            },
        )

    model = OpenAICompatModel(
        settings("openai"), transport=httpx.MockTransport(handler)
    )
    try:
        turn = await model.next_turn([], [])
    finally:
        await model.aclose()
    assert turn.text == "ok"
    assert calls["count"] == 2

    def bad_request(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400, json={"error": {"message": "bad request"}}
        )

    model = OpenAICompatModel(
        settings("openai"), transport=httpx.MockTransport(bad_request)
    )
    try:
        with pytest.raises(ProviderError) as excinfo:
            await model.next_turn([], [])
    finally:
        await model.aclose()
    assert "test-key-123456" not in str(excinfo.value)
    assert "bad request" in str(excinfo.value)


def test_malformed_tool_arguments_are_reported():
    args, error = json_arguments("{not json")
    assert args == {}
    assert error is not None


@pytest.mark.anyio
async def test_anthropic_tool_use_and_usage():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/messages"
        assert request.headers["x-api-key"] == "test-key-123456"
        assert request.headers["anthropic-version"] == "2023-06-01"
        body = json.loads(request.content)
        assert body["system"] == "sys"
        assert body["tools"][0]["name"] == "gramps_search"
        return httpx.Response(
            200,
            json={
                "content": [
                    {"type": "text", "text": "Searching"},
                    {
                        "type": "tool_use",
                        "id": "tool-1",
                        "name": "gramps_search",
                        "input": {"query": "John"},
                    },
                ],
                "stop_reason": "tool_use",
                "usage": {"input_tokens": 12, "output_tokens": 4},
            },
        )

    model = AnthropicModel(
        settings("anthropic"), transport=httpx.MockTransport(handler)
    )
    try:
        turn = await model.next_turn(
            [
                {"role": "system", "content": "sys"},
                {"role": "user", "content": "find John"},
            ],
            tools(),
        )
    finally:
        await model.aclose()
    assert turn.text == "Searching"
    assert turn.tool_calls[0].args == {"query": "John"}
    assert turn.usage.total_tokens == 16
    assert turn.finish_reason == "tool_use"
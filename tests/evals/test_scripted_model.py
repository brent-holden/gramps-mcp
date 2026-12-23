from __future__ import annotations

from pathlib import Path

import pytest

from evals.models.scripted import ScriptedModel, ScriptError, capture_value
from evals.scenarios import CaptureSpec, Scenario, load_scenario


@pytest.mark.anyio
async def test_scripted_model_captures_and_interpolates():
    scenario = load_scenario(
        Path("evals/scenarios/search-get-person.json")
    )
    model = ScriptedModel(scenario, context={"run_id": "test"})

    turn = await model.next_turn([], [])
    assert [call.name for call in turn.tool_calls] == ["gramps_search"]
    model.observe_tool_result(
        turn.tool_calls[0],
        {"items": [{"object_type": "person", "handle": "h_person_1"}]},
        is_error=False,
    )

    turn = await model.next_turn([], [])
    assert turn.tool_calls[0].name == "gramps_get"
    assert turn.tool_calls[0].args["handle"] == "h_person_1"
    model.observe_tool_result(
        turn.tool_calls[0],
        {
            "gramps_id": "I1",
            "primary_name": {
                "first_name": "John",
                "surname_list": [{"surname": "Smith"}],
            },
        },
        is_error=False,
    )

    turn = await model.next_turn([], [])
    assert "I1" in turn.text
    assert not turn.tool_calls


def test_capture_path_and_matchers():
    payload = {
        "items": [
            {"handle": "a", "text": {"string": "prefix-middle"}},
            {"handle": "b", "text": {"string": "other"}},
        ]
    }
    assert (
        capture_value(payload, CaptureSpec(path="items[0].handle"), {})
        == "a"
    )
    assert (
        capture_value(
            payload,
            CaptureSpec(
                **{
                    "from": "items",
                    "where": {"text.string": {"contains": "middle"}},
                    "field": "handle",
                }
            ),
            {},
        )
        == "a"
    )
    assert (
        capture_value(
            payload,
            CaptureSpec(
                **{
                    "from": "items",
                    "where": {"text.string": {"startswith": "oth"}},
                    "field": "handle",
                }
            ),
            {},
        )
        == "b"
    )


def test_missing_capture_raises():
    with pytest.raises(ScriptError):
        capture_value(
            {"items": []},
            CaptureSpec(**{"from": "items", "field": "handle"}),
            {},
        )


@pytest.mark.anyio
async def test_expected_error_tracking():
    scenario = Scenario.model_validate(
        {
            "schema_version": 1,
            "id": "expected-error",
            "title": "Expected error",
            "suites": ["full"],
            "prompt": "test",
            "script": [
                {
                    "tool": "gramps_get",
                    "args": {"object_type": "person", "handle": "x"},
                    "expect_error": True,
                },
                {"final": "done"},
            ],
        }
    )
    model = ScriptedModel(scenario)
    turn = await model.next_turn([], [])
    model.observe_tool_result(
        turn.tool_calls[0], {"error": "nope"}, is_error=True
    )
    assert model.expected_error_mismatches == []

    model2 = ScriptedModel(scenario)
    turn2 = await model2.next_turn([], [])
    model2.observe_tool_result(
        turn2.tool_calls[0], {"handle": "x"}, is_error=False
    )
    assert model2.expected_error_mismatches == ["gramps_get"]
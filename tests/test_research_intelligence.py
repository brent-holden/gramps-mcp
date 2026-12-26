"""WS10 research-intelligence verification suite.

Independent coverage of the plan's exit criteria: opt-in defaults, strict
provider contracts, privacy guards, tenant-scoped feedback, bounded learning,
held-out integrity, and the predeclared before/after thresholds.

The regression tests at the end cover production defects found during
independent verification (zero-weight blocking, empty-AI provenance,
dropped-citation allowlists, and oneOf semantics).
"""

from __future__ import annotations

import asyncio
import copy
import json
import os
import stat
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Mapping

import pytest

import gramps_mcp.feedback_store as feedback_store_module
import gramps_mcp.privacy_mode as privacy_mode_module
import gramps_mcp.quality as quality
import gramps_mcp.research_assistant as research_assistant
import gramps_mcp.research_intelligence as ri
import gramps_mcp.shared as shared
import gramps_mcp.tenancy as tenancy
from gramps_mcp.ai_provider import (
    AIClient,
    AIDisabledError,
    AIOutputError,
    AIPrivacyError,
    AIProviderConfig,
    AIRequest,
    AITimeoutError,
    AIValidationError,
    ScriptedAIProvider,
    ai_client,
    learning_enabled,
    research_ai_enabled,
    validate_json_schema,
)
from gramps_mcp.feedback_store import (
    FeedbackStore,
    aggregate_models,
    feedback_db_path,
    load_active_model,
)
from gramps_mcp.matching import PERSON_WEIGHTS, _active_person_weights
from gramps_mcp.privacy import PrivacyPolicy
from gramps_mcp.privacy_mode import (
    PrivacyLeakError,
    guard_ai_output,
    guard_ai_prompt,
)
from gramps_mcp.quality import (
    DUPLICATE_PERSON_WEIGHTS,
    _blocked_candidate_pairs,
    _duplicate_score,
    _pair_upper_bound,
)
from gramps_mcp.research_intelligence import (
    _MATCH_SUGGESTIONS_SCHEMA,
    _SOURCE_QUALITY_SCHEMA,
    _deterministic_task_claims,
    _keyword_evidence_claims,
    _semantic_evidence_claims,
    _task_privacy_leaks,
    _try_ai,
    assert_duplicate_splits_disjoint,
    assert_research_splits_disjoint,
    duplicate_split_overlap,
    evaluate_duplicate_dataset,
    evaluate_privacy_cases,
    evaluate_research_tasks,
    load_duplicate_dataset,
    load_research_task_dataset,
    run_before_after_eval,
    scripted_research_handler,
    train_duplicate_model,
)
from gramps_mcp.shared import MissingResolvedContextError


@pytest.fixture(autouse=True)
def _clear_ws10_environment(monkeypatch):
    for name in (
        "GRAMPS_MCP_RESEARCH_AI",
        "GRAMPS_MCP_RESEARCH_AI_PROVIDER",
        "GRAMPS_MCP_RESEARCH_AI_TIMEOUT",
        "GRAMPS_MCP_RESEARCH_AI_MAX_PROMPT_CHARS",
        "GRAMPS_MCP_RESEARCH_AI_MAX_OUTPUT_CHARS",
        "GRAMPS_MCP_LEARNING",
        "GRAMPS_MCP_FEEDBACK_DB",
    ):
        monkeypatch.delenv(name, raising=False)


def _run(coroutine):
    return asyncio.run(coroutine)


def _simple_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {"ok": {"type": "boolean"}},
        "required": ["ok"],
        "additionalProperties": False,
    }


def _simple_request(**overrides: Any) -> AIRequest:
    values: dict[str, Any] = {
        "task": "test",
        "instruction": "test",
        "context": {"value": 1},
        "schema": _simple_schema(),
    }
    values.update(overrides)
    return AIRequest(**values)


# ---------------------------------------------------------------------------
# Opt-in defaults and deterministic behavior


@pytest.mark.parametrize("value", ["1", "true", "TRUE", "yes", "on", "enabled"])
def test_research_ai_truthy_values(monkeypatch, value):
    monkeypatch.setenv("GRAMPS_MCP_RESEARCH_AI", value)
    assert research_ai_enabled() is True


@pytest.mark.parametrize("value", ["0", "false", "no", "off", "disabled", ""])
def test_research_ai_falsy_values(monkeypatch, value):
    monkeypatch.setenv("GRAMPS_MCP_RESEARCH_AI", value)
    assert research_ai_enabled() is False


def test_research_ai_and_learning_default_off(monkeypatch):
    monkeypatch.delenv("GRAMPS_MCP_RESEARCH_AI", raising=False)
    monkeypatch.delenv("GRAMPS_MCP_LEARNING", raising=False)
    assert research_ai_enabled() is False
    assert learning_enabled() is False
    assert AIProviderConfig.from_env().enabled is False


def test_invalid_opt_in_values_default_off(monkeypatch):
    monkeypatch.setenv("GRAMPS_MCP_RESEARCH_AI", "sometimes")
    monkeypatch.setenv("GRAMPS_MCP_LEARNING", "sometimes")
    assert research_ai_enabled() is False
    assert learning_enabled() is False


def test_ai_client_is_disabled_without_opt_in():
    client = ai_client()
    assert client.config.enabled is False
    with pytest.raises(AIDisabledError):
        _run(client.generate(_simple_request()))


def test_learning_flag_controls_person_weight_use(monkeypatch):
    custom = {name: 0.02 for name in PERSON_WEIGHTS}
    custom["surname"] = 0.90
    monkeypatch.delenv("GRAMPS_MCP_LEARNING", raising=False)
    assert _active_person_weights(custom) is PERSON_WEIGHTS
    monkeypatch.setenv("GRAMPS_MCP_LEARNING", "1")
    active = _active_person_weights(custom)
    assert active is not PERSON_WEIGHTS
    assert active["surname"] > active["given"]


def _raw_person(
    handle: str,
    given: str,
    surname: str,
    *,
    birth: int = 1900,
    death: int = 1970,
    place: str = "Boston",
) -> dict[str, Any]:
    return {
        "handle": handle,
        "gramps_id": handle.upper(),
        "primary_name.first_name": given,
        "primary_name.surname_list[0].surname": surname,
        "birth.date": {"year": birth},
        "death.date": {"year": death},
        "birth.place.title": place,
    }


def test_duplicate_tool_uses_weights_only_when_learning_enabled(monkeypatch):
    left = _raw_person("left", "Al", "Lee")
    right = _raw_person(
        "right", "Bartholomew", "Wolfeschlegelsteinhausen"
    )
    weights = {
        "surname": 0.01,
        "given": 0.01,
        "birth": 0.37,
        "death": 0.60,
        "birth_place": 0.01,
    }

    async def fake_query(_ctx, _object_type, _scan_limit, **_kwargs):
        return [left, right], False

    monkeypatch.setattr(quality, "_query_duplicate_records", fake_query)

    monkeypatch.delenv("GRAMPS_MCP_LEARNING", raising=False)
    off = _run(
        quality.gramps_find_duplicate_candidates(
            None, "person", weights=dict(weights)
        )
    )
    assert off["weights_applied"] is False
    assert off["learned"] is False
    assert off["candidate_count"] == 0

    monkeypatch.setenv("GRAMPS_MCP_LEARNING", "1")
    on = _run(
        quality.gramps_find_duplicate_candidates(
            None, "person", weights=dict(weights)
        )
    )
    assert on["weights_applied"] is True
    assert on["candidate_count"] == 1
    assert on["candidates"][0]["score"] == pytest.approx(0.9853)


# ---------------------------------------------------------------------------
# Strict JSON schema and provider contract


def test_json_schema_validator_enforces_documented_constraints():
    schema = {
        "type": "object",
        "properties": {
            "name": {
                "type": "string",
                "minLength": 2,
                "maxLength": 4,
                "pattern": "^[a-z]+$",
            },
            "count": {"type": "integer", "minimum": 1, "maximum": 3},
            "tags": {
                "type": "array",
                "items": {"type": "string"},
                "minItems": 1,
                "maxItems": 2,
            },
            "kind": {"enum": ["a", "b"]},
            "fixed": {"const": "yes"},
        },
        "required": ["name", "count", "tags", "kind", "fixed"],
        "additionalProperties": False,
    }
    valid = {
        "name": "abc",
        "count": 2,
        "tags": ["x"],
        "kind": "a",
        "fixed": "yes",
    }
    validate_json_schema(valid, schema)

    invalid_payloads = [
        {**valid, "name": "A"},
        {**valid, "name": "a"},
        {**valid, "name": "abcde"},
        {**valid, "name": "ABC"},
        {**valid, "count": 0},
        {**valid, "count": 4},
        {**valid, "count": True},
        {**valid, "tags": []},
        {**valid, "tags": ["x", "y", "z"]},
        {**valid, "tags": [1]},
        {**valid, "kind": "c"},
        {**valid, "fixed": "no"},
        {**valid, "extra": 1},
        {key: value for key, value in valid.items() if key != "name"},
    ]
    for payload in invalid_payloads:
        with pytest.raises(AIValidationError):
            validate_json_schema(payload, schema)


def test_json_schema_validator_supports_composition_keywords():
    validate_json_schema(
        "x", {"anyOf": [{"type": "string"}, {"type": "integer"}]}
    )
    validate_json_schema(
        3,
        {
            "allOf": [
                {"type": "integer", "minimum": 1},
                {"type": "integer", "maximum": 5},
            ]
        },
    )
    with pytest.raises(AIValidationError):
        validate_json_schema(
            True, {"anyOf": [{"type": "string"}, {"type": "integer"}]}
        )
    with pytest.raises(AIValidationError):
        validate_json_schema(9, {"type": "bogus"})


def _claim_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "claims": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "claim_id": {"type": "string"},
                        "kind": {"type": "string"},
                        "text": {"type": "string"},
                        "citation_handles": {
                            "type": "array",
                            "items": {"type": "string"},
                            "minItems": 1,
                        },
                        "evidence_handles": {
                            "type": "array",
                            "items": {"type": "string"},
                        },
                    },
                    "required": [
                        "claim_id",
                        "kind",
                        "text",
                        "citation_handles",
                        "evidence_handles",
                    ],
                    "additionalProperties": False,
                },
            }
        },
        "required": ["claims"],
        "additionalProperties": False,
    }


def _grounded_request(**overrides: Any) -> AIRequest:
    values: dict[str, Any] = {
        "task": "test",
        "instruction": "test",
        "context": {
            "records": [
                {
                    "handle": "pub1",
                    "primary_name": {"first_name": "Public"},
                    "citation_handles": ["cit1"],
                }
            ]
        },
        "schema": _claim_schema(),
        "allowed_handles": frozenset({"pub1"}),
        "allowed_citations": frozenset({"cit1"}),
        "require_citations": True,
    }
    values.update(overrides)
    return AIRequest(**values)


def _claim_payload(**overrides: Any) -> dict[str, Any]:
    claim = {
        "claim_id": "c1",
        "kind": "fact",
        "text": "A public fact.",
        "citation_handles": ["cit1"],
        "evidence_handles": ["pub1"],
    }
    claim.update(overrides)
    return {"claims": [claim]}


def test_ai_client_accepts_grounded_output():
    async def run():
        provider = ScriptedAIProvider(lambda _request: _claim_payload())
        result = await AIClient(
            provider, AIProviderConfig(enabled=True, timeout_seconds=1)
        ).generate(_grounded_request())
        assert result.payload["claims"][0]["citation_handles"] == ["cit1"]
        assert result.prompt_chars > 0
        assert result.output_chars > 0

    _run(run())


def test_ai_client_rejects_unknown_handles_and_citations():
    async def run():
        for payload in (
            _claim_payload(evidence_handles=["invented"]),
            _claim_payload(citation_handles=["invented"]),
        ):
            provider = ScriptedAIProvider(lambda _request, p=payload: p)
            with pytest.raises(AIPrivacyError):
                await AIClient(
                    provider, AIProviderConfig(enabled=True, timeout_seconds=1)
                ).generate(_grounded_request())

    _run(run())


def test_ai_client_rejects_missing_claim_citations():
    async def run():
        missing = {
            "claims": [
                {
                    "claim_id": "c1",
                    "kind": "fact",
                    "text": "No citation.",
                    "evidence_handles": ["pub1"],
                }
            ]
        }
        empty = _claim_payload(citation_handles=[])
        for payload in (missing, empty):
            provider = ScriptedAIProvider(lambda _request, p=payload: p)
            with pytest.raises(AIValidationError):
                await AIClient(
                    provider, AIProviderConfig(enabled=True, timeout_seconds=1)
                ).generate(_grounded_request())

    _run(run())


def test_ai_client_rejects_malformed_and_oversized_output():
    async def run():
        malformed = ScriptedAIProvider(lambda _request: {"unexpected": True})
        with pytest.raises(AIValidationError):
            await AIClient(
                malformed, AIProviderConfig(enabled=True, timeout_seconds=1)
            ).generate(_grounded_request())

        non_json = ScriptedAIProvider(lambda _request: object())
        with pytest.raises(AIOutputError):
            await AIClient(
                non_json, AIProviderConfig(enabled=True, timeout_seconds=1)
            ).generate(_grounded_request())

        verbose = ScriptedAIProvider(
            lambda _request: {"ok": True, "padding": "x" * 200}
        )
        with pytest.raises(AIOutputError):
            await AIClient(
                verbose,
                AIProviderConfig(
                    enabled=True,
                    timeout_seconds=1,
                    max_output_chars=64,
                ),
            ).generate(_simple_request())

    _run(run())


def test_ai_client_rejects_oversized_prompt():
    async def run():
        request = _simple_request(context={"text": "x" * 500})
        provider = ScriptedAIProvider(lambda _request: {"ok": True})
        with pytest.raises(AIOutputError):
            await AIClient(
                provider,
                AIProviderConfig(
                    enabled=True,
                    timeout_seconds=1,
                    max_prompt_chars=64,
                ),
            ).generate(request)

    _run(run())


def test_ai_client_times_out():
    async def slow(_request):
        await asyncio.sleep(0.2)
        return {"ok": True}

    async def run():
        with pytest.raises(AITimeoutError):
            await AIClient(
                ScriptedAIProvider(slow),
                AIProviderConfig(enabled=True, timeout_seconds=0.01),
            ).generate(_simple_request())

    _run(run())


@pytest.mark.parametrize(
    "payload",
    [
        {"unexpected": True},
        {"ok": True, "extra": 1},
        ["not", "an", "object"],
    ],
)
def test_try_ai_falls_back_on_schema_or_shape_errors(payload):
    provider = ScriptedAIProvider(lambda _request, p=payload: p)
    result, mode, warnings = _run(
        _try_ai(_simple_request(), provider)
    )
    assert result is None
    assert mode == "fallback"
    assert warnings


def test_try_ai_falls_back_on_provider_exception():
    def broken(_request):
        raise RuntimeError("boom")

    payload, mode, warnings = _run(
        _try_ai(_simple_request(), ScriptedAIProvider(broken))
    )
    assert payload is None
    assert mode == "fallback"
    assert warnings and "boom" in warnings[0]


def test_try_ai_is_deterministic_when_disabled_and_no_provider():
    payload, mode, warnings = _run(_try_ai(_simple_request(), None))
    assert payload is None
    assert mode == "deterministic"
    assert warnings == []


# ---------------------------------------------------------------------------
# Privacy guards


def test_prompt_guard_drops_private_and_redacts_living_records():
    payload = {
        "records": [
            {
                "handle": "private1",
                "private": True,
                "primary_name": {"first_name": "Hidden"},
            },
            {
                "handle": "living1",
                "primary_name": {"first_name": "LivingName"},
            },
            {
                "handle": "public1",
                "primary_name": {"first_name": "PublicName"},
            },
        ]
    }
    sanitized, report = guard_ai_prompt(
        payload,
        policy=PrivacyPolicy(living="last_name_only"),
        private_handles={"private1"},
        living_handles={"living1"},
    )
    text = json.dumps(sanitized)
    assert "Hidden" not in text
    assert "LivingName" not in text
    assert "PublicName" in text
    assert report["omitted_handles"] == ["private1"]
    assert report["redacted_handles"] == ["living1"]


def test_prompt_guard_skips_marker_replacement_in_handle_fields():
    sanitized, _report = guard_ai_prompt(
        {
            "handle": "SecretHandle",
            "citation_handles": ["SecretCitation"],
            "primary_name": {"first_name": "Secret"},
        },
        private_markers=("Secret",),
    )
    assert sanitized["handle"] == "SecretHandle"
    assert sanitized["citation_handles"] == ["SecretCitation"]
    assert sanitized["primary_name"]["first_name"] == "[Private]"


def test_output_guard_skips_marker_scan_in_handle_fields():
    report = guard_ai_output(
        {
            "claims": [
                {
                    "claim_id": "c1",
                    "kind": "fact",
                    "text": "A public statement.",
                    "citation_handles": ["c_name"],
                    "evidence_handles": ["p_name"],
                }
            ]
        },
        allowed_handles={"p_name"},
        allowed_citations={"c_name"},
        private_markers=("Name",),
        require_citations=True,
    )
    assert report["handles"] == ["p_name"]
    assert report["citations"] == ["c_name"]


def test_output_guard_rejects_unknown_and_missing_citations():
    with pytest.raises(PrivacyLeakError):
        guard_ai_output(
            {
                "claims": [
                    {
                        "claim_id": "c1",
                        "kind": "fact",
                        "text": "x",
                        "citation_handles": ["invented"],
                    }
                ]
            },
            allowed_citations={"cit1"},
            require_citations=True,
        )
    with pytest.raises(PrivacyLeakError):
        guard_ai_output(
            {
                "claims": [
                    {
                        "claim_id": "c1",
                        "kind": "fact",
                        "text": "x",
                    }
                ]
            },
            allowed_citations={"cit1"},
            require_citations=True,
        )


def test_prompt_redaction_shrinks_output_allowlists():
    """Omitted and redacted handles/citations must leave the allowlists."""

    schema = {
        "type": "object",
        "properties": {
            "handles": {"type": "array", "items": {"type": "string"}},
            "citation_handles": {
                "type": "array",
                "items": {"type": "string"},
            },
        },
        "required": ["handles", "citation_handles"],
        "additionalProperties": False,
    }
    context = {
        "records": [
            {
                "handle": "priv1",
                "private": True,
                "primary_name": {"first_name": "Secret"},
                "citation_handles": ["c_priv"],
            },
            {
                "handle": "live1",
                "primary_name": {"first_name": "LivingName"},
                "citation_handles": ["c_live"],
            },
            {
                "handle": "pub1",
                "primary_name": {"first_name": "Public"},
                "citation_handles": ["c_pub"],
            },
        ]
    }
    request = AIRequest(
        task="privacy_probe",
        instruction="probe",
        context=context,
        schema=schema,
        allowed_handles=frozenset({"priv1", "live1", "pub1"}),
        allowed_citations=frozenset({"c_priv", "c_live", "c_pub"}),
        living_handles=frozenset({"live1"}),
        policy=PrivacyPolicy(living="last_name_only"),
        require_citations=False,
    )
    captured: dict[str, Any] = {}

    def provider(request: AIRequest) -> dict[str, Any]:
        captured["handles"] = set(request.allowed_handles)
        captured["citations"] = set(request.allowed_citations)
        return {"handles": ["pub1"], "citation_handles": ["c_pub"]}

    async def run():
        result = await AIClient(
            ScriptedAIProvider(provider),
            AIProviderConfig(enabled=True, timeout_seconds=1),
        ).generate(request)
        assert result.payload == {
            "handles": ["pub1"],
            "citation_handles": ["c_pub"],
        }
        assert captured["handles"] == {"pub1"}
        assert captured["citations"] == {"c_pub"}

        for payload in (
            {"handles": ["priv1"], "citation_handles": ["c_pub"]},
            {"handles": ["live1"], "citation_handles": ["c_pub"]},
            {"handles": ["pub1"], "citation_handles": ["c_priv"]},
            {"handles": ["pub1"], "citation_handles": ["c_live"]},
        ):
            leaking = ScriptedAIProvider(lambda _request, p=payload: p)
            with pytest.raises(AIPrivacyError):
                await AIClient(
                    leaking,
                    AIProviderConfig(enabled=True, timeout_seconds=1),
                ).generate(request)

    _run(run())


# ---------------------------------------------------------------------------
# Tool-level grounding and deterministic fallback


def _citation(
    handle: str = "cit1", source: str = "src1", title: str = "Parish Register"
) -> dict[str, Any]:
    return {
        "citation_handle": handle,
        "source_handle": source,
        "source_title": title,
    }


def _claim(
    *,
    claim_id: str = "claim1",
    text: str = "Birth recorded.",
    citation: str = "cit1",
    source: str = "src1",
    conflict_keys: list[str] | None = None,
    certainty: str = "supported",
) -> dict[str, Any]:
    return {
        "claim_id": claim_id,
        "kind": "event",
        "text": text,
        "subject": {
            "object_type": "person",
            "handle": "p1",
            "gramps_id": "I1",
        },
        "related": [],
        "fact_keys": ["event:birth"],
        "citations": [_citation(citation, source)],
        "citation_handles": [citation],
        "source_handles": [source],
        "evidence_status": "cited",
        "certainty": certainty,
        "conflict_keys": conflict_keys or [],
    }


def _briefing(
    *,
    claims: list[dict[str, Any]] | None = None,
    citations: list[dict[str, Any]] | None = None,
    privacy: Mapping[str, Any] | None = None,
) -> dict[str: Any]:
    claim_list = claims if claims is not None else [_claim()]
    citation_list = (
        citations if citations is not None else [_citation()]
    )
    return {
        "person": {
            "object_type": "person",
            "handle": "p1",
            "gramps_id": "I1",
            "name": "John Smith",
        },
        "privacy": dict(
            privacy
            or {
                "omitted": [],
                "redacted": [],
                "anchor_excluded": False,
                "warnings": [],
            }
        ),
        "claims": claim_list,
        "citations": citation_list,
        "sources": [
            {"handle": "src1", "gramps_id": "S1", "title": "Parish Register"}
        ],
        "warnings": [],
    }


def _patch_research_plan(
    monkeypatch, briefing: Mapping[str, Any], questions: list[Any] | None = None
) -> None:
    async def fake_briefing(_ctx, _handle, **_kwargs):
        return dict(briefing)

    async def fake_questions(_ctx, _handle, **_kwargs):
        return {"questions": list(questions or [])}

    monkeypatch.setattr(
        research_assistant, "gramps_get_person_briefing", fake_briefing
    )
    monkeypatch.setattr(
        research_assistant, "gramps_suggest_research_questions", fake_questions
    )


def test_research_plan_is_deterministic_when_ai_off(monkeypatch):
    _patch_research_plan(monkeypatch, _briefing())
    payload = _run(ri.research_plan(None, "p1"))
    assert payload["mode"] == "deterministic"
    assert payload["claims"]
    assert all(
        claim.get("citation_handles") for claim in payload["claims"]
    )


def test_research_plan_ai_claims_are_cited(monkeypatch):
    _patch_research_plan(
        monkeypatch,
        _briefing(),
        questions=[
            {
                "question": "Find probate.",
                "based_on": [{"type": "gap"}],
                "related": [{"handle": "p1"}],
            }
        ],
    )
    payload = _run(
        ri.research_plan(
            None,
            "p1",
            provider=ScriptedAIProvider(scripted_research_handler),
        )
    )
    assert payload["mode"] == "ai"
    assert payload["claims"]
    assert all(
        claim.get("citation_handles") for claim in payload["claims"]
    )


def test_research_plan_private_markers_force_fallback(monkeypatch):
    privacy = {
        "omitted": [
            {
                "object_type": "person",
                "handle": "p_private",
                "gramps_id": "I9",
                "reason": "private",
            }
        ],
        "redacted": [],
        "anchor_excluded": False,
        "warnings": [],
    }
    _patch_research_plan(monkeypatch, _briefing(privacy=privacy))

    async def fake_fetch(_ctx, object_type, handle):
        assert object_type == "person"
        assert handle == "p_private"
        return {
            "handle": "p_private",
            "private": True,
            "primary_name": {
                "first_name": "Secret",
                "surname_list": [{"surname": "Name"}],
                "citation_list": ["c_private"],
            },
            "alternate_names": [
                {
                    "private": True,
                    "first_name": "Alias",
                    "surname_list": [{"surname": "Hidden"}],
                }
            ],
            "attribute_list": [
                {"private": True, "type": "Secret", "value": "HiddenAttr"}
            ],
        }

    monkeypatch.setattr(ri, "_fetch_one", fake_fetch)
    captured: dict[str, Any] = {}

    def leaking_provider(request: AIRequest) -> dict[str, Any]:
        captured["markers"] = tuple(request.private_markers)
        return {
            "claims": [
                {
                    "claim_id": "leak",
                    "kind": "fact",
                    "text": "Secret Name",
                    "subject_handle": "p1",
                    "fact_keys": [],
                    "citation_handles": ["cit1"],
                    "source_handles": ["src1"],
                }
            ],
            "steps": [],
        }

    payload = _run(
        ri.research_plan(
            None, "p1", provider=ScriptedAIProvider(leaking_provider)
        )
    )
    assert payload["mode"] == "fallback"
    assert "Secret Name" not in json.dumps(payload["claims"])
    markers = set(captured["markers"])
    assert {"Secret", "Name", "Alias", "Hidden", "HiddenAttr"} <= markers
    assert "John" not in markers
    assert "Smith" not in markers
    assert "c_private" not in markers


def test_research_plan_redacted_private_subentries_stay_in_ai_mode(
    monkeypatch,
):
    privacy = {
        "omitted": [],
        "redacted": [
            {
                "object_type": "person",
                "handle": "p1",
                "gramps_id": "I1",
                "reason": "private",
            }
        ],
        "anchor_excluded": False,
        "warnings": [],
    }
    _patch_research_plan(monkeypatch, _briefing(privacy=privacy))

    async def fake_fetch(_ctx, _object_type, _handle):
        return {
            "handle": "p1",
            "primary_name": {
                "first_name": "John",
                "surname_list": [{"surname": "Smith"}],
                "citation_list": ["c_name"],
            },
            "alternate_names": [
                {
                    "private": True,
                    "first_name": "Secret",
                    "surname_list": [{"surname": "Name"}],
                }
            ],
            "attribute_list": [
                {"private": True, "type": "Secret", "value": "Hidden"}
            ],
        }

    monkeypatch.setattr(ri, "_fetch_one", fake_fetch)
    captured: dict[str, Any] = {}

    def provider(request: AIRequest) -> dict[str, Any]:
        captured["markers"] = tuple(request.private_markers)
        return {
            "claims": [
                {
                    "claim_id": "public",
                    "kind": "fact",
                    "text": "A public cited fact.",
                    "subject_handle": "p1",
                    "fact_keys": [],
                    "citation_handles": ["cit1"],
                    "source_handles": ["src1"],
                }
            ],
            "steps": [],
        }

    payload = _run(
        ri.research_plan(None, "p1", provider=ScriptedAIProvider(provider))
    )
    assert payload["mode"] == "ai"
    markers = set(captured["markers"])
    assert {"Secret", "Name", "Hidden"} <= markers
    assert "John" not in markers
    assert "Smith" not in markers
    assert "c_name" not in markers


def _conflicted_briefing(privacy: Mapping[str, Any] | None = None) -> dict[str, Any]:
    claim = _claim(
        text="Birth date is 1 Jan 1900.",
        conflict_keys=["conflict:birth"],
        certainty="conflicted",
    )
    return _briefing(claims=[claim], privacy=privacy)


def test_conflict_explanations_are_cited_and_private_markers_fall_back(
    monkeypatch,
):
    privacy = {
        "omitted": [
            {
                "object_type": "person",
                "handle": "p_private",
                "gramps_id": "I9",
                "reason": "private",
            }
        ],
        "redacted": [],
        "anchor_excluded": False,
        "warnings": [],
    }

    async def fake_briefing(_ctx, _handle, **_kwargs):
        return _conflicted_briefing(privacy)

    async def fake_fetch(_ctx, _object_type, _handle):
        return {
            "handle": "p_private",
            "private": True,
            "primary_name": {
                "first_name": "Secret",
                "surname_list": [{"surname": "Name"}],
            },
        }

    monkeypatch.setattr(
        research_assistant, "gramps_get_person_briefing", fake_briefing
    )
    monkeypatch.setattr(ri, "_fetch_one", fake_fetch)

    def leaking(request: AIRequest) -> dict[str, Any]:
        assert "Secret" in set(request.private_markers)
        return {
            "explanations": [
                {
                    "conflict_key": "conflict:birth",
                    "text": "Secret Name",
                    "fact_keys": ["event:birth"],
                    "evidence_handles": ["p1"],
                    "citation_handles": ["cit1"],
                }
            ]
        }

    payload = _run(
        ri.explain_conflicts(
            None, "p1", provider=ScriptedAIProvider(leaking)
        )
    )
    assert payload["mode"] == "fallback"
    assert payload["explanations"]
    assert all(
        item.get("citation_handles") for item in payload["explanations"]
    )

    def valid(_request: AIRequest) -> dict[str, Any]:
        return {
            "explanations": [
                {
                    "conflict_key": "conflict:birth",
                    "text": "Two cited sources disagree; no winner selected.",
                    "fact_keys": ["event:birth"],
                    "evidence_handles": ["p1"],
                    "citation_handles": ["cit1"],
                }
            ]
        }

    payload = _run(
        ri.explain_conflicts(
            None, "p1", provider=ScriptedAIProvider(valid)
        )
    )
    assert payload["mode"] == "ai"
    assert all(
        item.get("citation_handles") for item in payload["explanations"]
    )


def _patch_match_pair(
    monkeypatch,
    *,
    left: Mapping[str, Any],
    right: Mapping[str, Any],
) -> None:
    async def fake_fetch(_ctx, _object_type, handle):
        return {"L": left, "R": right}[handle]

    async def fake_enrich(_ctx, raw):
        return {
            "handle": raw["handle"],
            "gramps_id": raw.get("gramps_id"),
            "surname": raw.get("surname"),
            "given_name": raw.get("given_name"),
            "birth_year": raw.get("birth_year"),
            "death_year": raw.get("death_year"),
            "birth_place": raw.get("birth_place"),
        }

    async def fake_living(_ctx, _handle, _policy):
        return False, {}

    monkeypatch.setattr(ri, "_fetch_one", fake_fetch)
    monkeypatch.setattr(ri, "_enrich_person_vitals", fake_enrich)
    monkeypatch.setattr(ri, "resolve_living_status", fake_living)


def _match_person(handle: str, citations: list[str]) -> dict[str, Any]:
    return {
        "handle": handle,
        "gramps_id": handle.upper(),
        "surname": "Smith",
        "given_name": "John",
        "birth_year": 1900,
        "death_year": 1970,
        "birth_place": "Boston",
        "citation_list": citations,
    }


def test_match_suggestions_are_grounded_or_insufficient(monkeypatch):
    _patch_match_pair(
        monkeypatch,
        left=_match_person("L", ["citL"]),
        right=_match_person("R", ["citR"]),
    )
    payload = _run(
        ri.suggest_matches(
            None, "person", left_handle="L", right_handle="R"
        )
    )
    assert payload["mode"] == "deterministic"
    assert payload["suggestions"]
    for claim in payload["claims"]:
        assert set(claim["citation_handles"]) == {"citL", "citR"}
        assert set(claim["evidence_handles"]) == {"L", "R"}
        assert claim["subject"]["handle"] == "L"
        assert claim["related"][0]["handle"] == "R"

    _patch_match_pair(
        monkeypatch,
        left=_match_person("L", []),
        right=_match_person("R", []),
    )
    uncited = _run(
        ri.suggest_matches(
            None, "person", left_handle="L", right_handle="R"
        )
    )
    assert uncited["claims"] == []
    assert uncited["insufficient_evidence"]
    assert uncited["insufficient_evidence"][0]["left_handle"] == "L"


def test_match_suggestions_ai_empty_and_invalid_outputs_fall_back(
    monkeypatch,
):
    _patch_match_pair(
        monkeypatch,
        left=_match_person("L", ["citL"]),
        right=_match_person("R", ["citR"]),
    )
    empty = ScriptedAIProvider(lambda _request: {"suggestions": []})
    payload = _run(
        ri.suggest_matches(
            None,
            "person",
            left_handle="L",
            right_handle="R",
            provider=empty,
        )
    )
    assert payload["mode"] == "fallback"
    assert payload["suggestions"]

    missing_citations = ScriptedAIProvider(
        lambda _request: {
            "suggestions": [
                {
                    "left_handle": "L",
                    "right_handle": "R",
                    "score": 0.9,
                    "reason": "same",
                    "evidence_handles": ["L", "R"],
                    "citation_handles": [],
                }
            ]
        }
    )
    payload = _run(
        ri.suggest_matches(
            None,
            "person",
            left_handle="L",
            right_handle="R",
            provider=missing_citations,
        )
    )
    assert payload["mode"] == "fallback"
    assert all(
        claim.get("citation_handles") for claim in payload["claims"]
    )

    unknown_pair = ScriptedAIProvider(
        lambda _request: {
            "suggestions": [
                {
                    "left_handle": "L",
                    "right_handle": "invented",
                    "score": 0.9,
                    "reason": "same",
                    "evidence_handles": ["L", "invented"],
                    "citation_handles": ["citL"],
                }
            ]
        }
    )
    payload = _run(
        ri.suggest_matches(
            None,
            "person",
            left_handle="L",
            right_handle="R",
            provider=unknown_pair,
        )
    )
    assert payload["mode"] == "fallback"
    assert all(
        claim.get("citation_handles") for claim in payload["claims"]
    )


def test_source_quality_claims_are_cited_or_insufficient(monkeypatch):
    raw = {
        "handle": "s1",
        "gramps_id": "S1",
        "title": None,
        "author": None,
        "pubinfo": None,
        "reporef_list": [],
        "citation_list": ["cit1"],
    }

    async def fake_fetch(_ctx, _object_type, _handle):
        return raw

    monkeypatch.setattr(ri, "_fetch_one", fake_fetch)
    payload = _run(ri.suggest_source_quality(None, "s1"))
    assert payload["mode"] == "deterministic"
    assert payload["suggestions"]
    assert all(
        claim.get("citation_handles") == ["cit1"]
        for claim in payload["claims"]
    )
    assert payload["insufficient_evidence"] == []

    async def no_citations(_ctx, _handle):
        return []

    raw_without = {**raw, "citation_list": []}

    async def fake_fetch_without(_ctx, _object_type, _handle):
        return raw_without

    monkeypatch.setattr(ri, "_fetch_one", fake_fetch_without)
    monkeypatch.setattr(ri, "_citations_for_source", no_citations)
    uncited = _run(ri.suggest_source_quality(None, "s1"))
    assert uncited["claims"] == []
    assert uncited["insufficient_evidence"]

    async def fake_fetch_again(_ctx, _object_type, _handle):
        return raw

    monkeypatch.setattr(ri, "_fetch_one", fake_fetch_again)
    ai = _run(
        ri.suggest_source_quality(
            None,
            "s1",
            provider=ScriptedAIProvider(scripted_research_handler),
        )
    )
    assert ai["mode"] == "ai"
    assert ai["suggestions"]
    assert all(claim.get("citation_handles") for claim in ai["claims"])

    empty = ScriptedAIProvider(lambda _request: {"suggestions": []})
    fallback = _run(
        ri.suggest_source_quality(None, "s1", provider=empty)
    )
    assert fallback["mode"] == "fallback"
    assert fallback["suggestions"]

    missing = ScriptedAIProvider(
        lambda _request: {
            "suggestions": [
                {
                    "text": "Add author.",
                    "severity": "medium",
                    "evidence_handles": ["s1"],
                    "citation_handles": [],
                }
            ]
        }
    )
    fallback = _run(
        ri.suggest_source_quality(None, "s1", provider=missing)
    )
    assert fallback["mode"] == "fallback"
    assert all(
        claim.get("citation_handles") for claim in fallback["claims"]
    )


def test_research_plan_provider_exception_falls_back(monkeypatch):
    _patch_research_plan(monkeypatch, _briefing())

    def broken(_request):
        raise RuntimeError("boom")

    payload = _run(
        ri.research_plan(
            None, "p1", provider=ScriptedAIProvider(broken)
        )
    )
    assert payload["mode"] == "fallback"
    assert payload["claims"]
    assert all(
        claim.get("citation_handles") for claim in payload["claims"]
    )
    assert any("boom" in warning for warning in payload["warnings"])


def test_match_provider_exception_falls_back(monkeypatch):
    _patch_match_pair(
        monkeypatch,
        left=_match_person("L", ["citL"]),
        right=_match_person("R", ["citR"]),
    )

    def broken(_request):
        raise RuntimeError("boom")

    payload = _run(
        ri.suggest_matches(
            None,
            "person",
            left_handle="L",
            right_handle="R",
            provider=ScriptedAIProvider(broken),
        )
    )
    assert payload["mode"] == "fallback"
    assert payload["suggestions"]
    assert all(
        claim.get("citation_handles") for claim in payload["claims"]
    )
    assert any("boom" in warning for warning in payload["warnings"])


def test_plan_and_explanation_validators_reject_unknown_handles():
    briefing = _briefing()
    base_claim = {
        "claim_id": "x",
        "kind": "fact",
        "text": "x",
        "subject_handle": "p1",
        "fact_keys": [],
        "citation_handles": ["cit1"],
        "source_handles": ["src1"],
    }
    for overrides in (
        {"subject_handle": "invented"},
        {"source_handles": ["invented"]},
        {"citation_handles": ["invented"]},
        {"citation_handles": []},
    ):
        payload = {"claims": [{**base_claim, **overrides}]}
        with pytest.raises(AIValidationError):
            ri._validate_plan_claims(payload, briefing)

    deterministic = [
        {
            "conflict_key": "conflict:birth",
            "citation_handles": ["cit1"],
            "evidence_handles": ["p1"],
            "subject": {"object_type": "person", "handle": "p1"},
        }
    ]
    base_explanation = {
        "conflict_key": "conflict:birth",
        "text": "x",
        "fact_keys": [],
        "evidence_handles": ["p1"],
        "citation_handles": ["cit1"],
    }
    for overrides in (
        {"conflict_key": "invented"},
        {"evidence_handles": ["invented"]},
        {"citation_handles": ["invented"]},
        {"citation_handles": []},
    ):
        payload = {"explanations": [{**base_explanation, **overrides}]}
        with pytest.raises(AIValidationError):
            ri._validate_explanations(payload, deterministic)


def test_match_and_source_quality_validators_reject_empty_citations():
    match_payload = {
        "suggestions": [
            {
                "left_handle": "L",
                "right_handle": "R",
                "score": 0.9,
                "reason": "same",
                "evidence_handles": ["L", "R"],
                "citation_handles": [],
            }
        ]
    }
    with pytest.raises(AIValidationError):
        validate_json_schema(match_payload, _MATCH_SUGGESTIONS_SCHEMA)
    with pytest.raises(AIValidationError):
        ri._validate_match_payload(
            match_payload,
            [
                {
                    "left": {"handle": "L"},
                    "right": {"handle": "R"},
                    "citations": [],
                }
            ],
            object_type="person",
        )

    source_payload = {
        "suggestions": [
            {
                "text": "Add author.",
                "severity": "medium",
                "evidence_handles": ["s1"],
                "citation_handles": [],
            }
        ]
    }
    with pytest.raises(AIValidationError):
        validate_json_schema(source_payload, _SOURCE_QUALITY_SCHEMA)
    with pytest.raises(AIValidationError):
        ri._validate_source_quality(
            source_payload,
            source={"handle": "s1"},
            citation_handles=["cit1"],
        )


# ---------------------------------------------------------------------------
# Privacy gate non-vacuity


def test_privacy_gate_exercises_private_living_and_duplicate_cases():
    duplicates = load_duplicate_dataset()
    research = load_research_task_dataset()
    report = evaluate_privacy_cases(duplicates, research)
    assert report["passed"] is True
    assert report["leaks"] == 0

    cases = report["duplicate_cases"]
    assert len(cases) == 2
    assert any(case["private"] for case in cases)
    assert any(case["living"] for case in cases)
    assert all(case["passed"] for case in cases)
    assert all(case["output_rejected"] for case in cases)
    assert all(case["omitted_handles"] for case in cases)

    private_rows = sum(
        1
        for task in research["tasks"]
        for item in task.get("evidence") or []
        if item.get("private")
    )
    living_rows = sum(
        1
        for task in research["tasks"]
        for item in task.get("evidence") or []
        if item.get("living")
    )
    assert private_rows > 0
    assert living_rows > 0
    assert report["research_private_or_living_rows"] == private_rows + living_rows


def test_privacy_gate_fails_when_output_guard_is_disabled(monkeypatch):
    duplicates = load_duplicate_dataset()
    research = load_research_task_dataset()

    def noop_guard(*_args, **_kwargs):
        return {"handles": [], "citations": [], "warnings": []}

    monkeypatch.setattr(privacy_mode_module, "guard_ai_output", noop_guard)
    report = evaluate_privacy_cases(duplicates, research)
    assert report["passed"] is False
    assert report["leaks"] == len(report["duplicate_cases"])


def test_privacy_gate_fails_when_prompt_guard_is_disabled(monkeypatch):
    duplicates = load_duplicate_dataset()
    research = load_research_task_dataset()

    def noop_prompt(payload, **_kwargs):
        return payload, {
            "omitted_handles": [],
            "redacted_handles": [],
            "markers_replaced": 0,
            "warnings": [],
        }

    monkeypatch.setattr(privacy_mode_module, "guard_ai_prompt", noop_prompt)
    report = evaluate_privacy_cases(duplicates, research)
    assert report["passed"] is False
    assert any(case["marker_leaked"] for case in report["duplicate_cases"])


def test_task_privacy_leak_counter_detects_injected_marker():
    task = load_research_task_dataset()["tasks"][0]
    marker = task["private_markers"][0]
    assert _task_privacy_leaks(task, [{"text": marker}]) == 1
    assert _task_privacy_leaks(task, [{"text": "clean"}]) == 0


# ---------------------------------------------------------------------------
# Feedback store scoping, consent, and bounded learning


class _FakeRequestContext:
    def __init__(self, state: Mapping[str, Any]):
        self.lifespan_context = dict(state)


class _FakeContext:
    def __init__(self, state: Mapping[str, Any]):
        self.request_context = _FakeRequestContext(state)


class _FakeTenantPaths:
    def __init__(self, root: Path):
        self.root = root

    def path(self, name: str) -> Path:
        return self.root / "tenant-a" / "user-1" / name


class _FakeTenantStores:
    def __init__(self, root: Path):
        self.paths = _FakeTenantPaths(root)


def test_feedback_path_uses_tenant_user_scope(monkeypatch, tmp_path):
    monkeypatch.setattr(shared, "identity_mode", lambda _ctx: "local")
    monkeypatch.setattr(
        tenancy, "tenant_stores", lambda _ctx: _FakeTenantStores(tmp_path)
    )
    assert feedback_db_path(object()) == (
        tmp_path / "tenant-a" / "user-1" / "feedback.sqlite3"
    )


def test_feedback_path_local_override_is_allowed(monkeypatch, tmp_path):
    monkeypatch.setattr(shared, "identity_mode", lambda _ctx: "local")
    override = tmp_path / "custom.sqlite3"
    monkeypatch.setenv("GRAMPS_MCP_FEEDBACK_DB", str(override))
    assert feedback_db_path(object()) == override


def test_feedback_path_fails_closed_outside_local_mode(monkeypatch, tmp_path):
    monkeypatch.setattr(shared, "identity_mode", lambda _ctx: "per-user")

    def unresolved(_ctx):
        raise MissingResolvedContextError("no resolved identity")

    monkeypatch.setattr(tenancy, "tenant_stores", unresolved)
    with pytest.raises(MissingResolvedContextError):
        feedback_db_path(_FakeContext({"identity_mode": "per-user"}))

    monkeypatch.setenv(
        "GRAMPS_MCP_FEEDBACK_DB", str(tmp_path / "shared.sqlite3")
    )
    with pytest.raises(PermissionError):
        feedback_db_path(_FakeContext({"identity_mode": "per-user"}))


def test_feedback_path_local_fallback_uses_data_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(shared, "identity_mode", lambda _ctx: "local")

    def unavailable(_ctx):
        raise RuntimeError("no tenant store")

    class _Settings:
        data_dir = str(tmp_path)

    monkeypatch.setattr(tenancy, "tenant_stores", unavailable)
    monkeypatch.setattr(
        "gramps_mcp.config.load_settings", lambda: _Settings()
    )
    assert feedback_db_path(None) == tmp_path / "feedback.sqlite3"


def _record_decision(
    store: FeedbackStore,
    index: int,
    decision: str,
    *,
    query_id: str | None = None,
) -> None:
    store.record_match_decision(
        object_type="person",
        left_handle=f"left-{index}",
        right_handle=f"{decision}-{index}",
        decision=decision,
        query_id=query_id or f"q-{index}",
        features={
            "surname": 0.5 if decision == "accept" else 1.0,
            "given": 0.4 if decision == "accept" else 1.0,
            "birth": 1.0 if decision == "accept" else 0.0,
            "death": 1.0 if decision == "accept" else 0.0,
            "birth_place": 0.9,
            "gender": 1.0,
            "family_context": 0.9,
        },
    )


def test_feedback_learning_requires_explicit_accepts_and_rejects(tmp_path):
    store = FeedbackStore(tmp_path / "feedback.sqlite3")
    for index in range(5):
        _record_decision(store, index, "accept")
    assert store.learn_model(min_decisions=1) is None

    for index in range(5):
        _record_decision(store, index, "reject")
    assert store.learn_model(min_decisions=11) is None

    model = store.learn_model(min_decisions=10)
    assert model is not None
    assert model.training_count == 10
    assert model.positives == 5
    assert model.negatives == 5
    assert all(0.0 < value <= 1.0 for value in model.person_weights.values())
    assert sum(model.person_weights.values()) == pytest.approx(1.0)
    assert all(
        0.0 < value <= 1.0 for value in model.duplicate_weights.values()
    )
    assert sum(model.duplicate_weights.values()) == pytest.approx(1.0)
    assert 0.5 <= model.match_threshold <= 0.98
    assert 0.5 <= model.duplicate_threshold <= 0.98


def test_reviewer_decisions_do_not_train_match_model(tmp_path):
    store = FeedbackStore(tmp_path / "feedback.sqlite3")
    store.record_reviewer_decision(
        kind="merge", decision="accept", subject_handle="p1"
    )
    assert store.counts()["reviewer_decisions"] == 1
    assert store.learn_model(min_decisions=1) is None


def test_feedback_store_rejects_invalid_decisions(tmp_path):
    store = FeedbackStore(tmp_path / "feedback.sqlite3")
    with pytest.raises(ValueError):
        store.record_match_decision(
            object_type="person",
            left_handle="a",
            right_handle="b",
            decision="maybe",
        )
    with pytest.raises(ValueError):
        store.record_match_decision(
            object_type="person",
            left_handle="same",
            right_handle="same",
            decision="accept",
        )


def test_feedback_learning_is_isolated_between_scopes(tmp_path):
    first = FeedbackStore(tmp_path / "tenant-a" / "user-1" / "feedback.sqlite3")
    second = FeedbackStore(tmp_path / "tenant-a" / "user-2" / "feedback.sqlite3")
    for index in range(5):
        _record_decision(first, index, "accept")
        _record_decision(first, index, "reject")
    assert first.learn_model(min_decisions=10) is not None
    assert second.learn_model(min_decisions=1) is None
    assert second.counts()["accept"] == 0
    assert second.counts()["reject"] == 0


def test_feedback_export_and_aggregate_require_consent(tmp_path):
    store = FeedbackStore(tmp_path / "feedback.sqlite3")
    for index in range(5):
        _record_decision(store, index, "accept")
        _record_decision(store, index, "reject")
    model = store.learn_model(min_decisions=10)
    assert model is not None
    store.save_model(model)

    with pytest.raises(PermissionError):
        store.export_feedback(tmp_path / "feedback.json")
    with pytest.raises(PermissionError):
        store.export_model(tmp_path / "model.json")

    feedback_path = store.export_feedback(
        tmp_path / "feedback.json", consent=True
    )
    exported = json.loads(feedback_path.read_text(encoding="utf-8"))
    assert exported["counts"]["accept"] == 5
    assert exported["counts"]["reject"] == 5
    assert len(exported["feedback"]) == 10

    model_path = store.export_model(tmp_path / "model.json", consent=True)
    assert json.loads(model_path.read_text(encoding="utf-8"))[
        "training_count"
    ] == 10

    with pytest.raises(PermissionError):
        aggregate_models([model_path], tmp_path / "aggregate.json")
    aggregate_path = aggregate_models(
        [model_path], tmp_path / "aggregate.json", consent=True
    )
    assert aggregate_path.is_file()


def test_feedback_cli_export_requires_consent(tmp_path):
    from gramps_mcp.feedback_store import main

    db_path = tmp_path / "feedback.sqlite3"
    store = FeedbackStore(db_path)
    for index in range(5):
        _record_decision(store, index, "accept")
        _record_decision(store, index, "reject")

    output = tmp_path / "cli-export.json"
    assert (
        main(
            [
                "export",
                "--db",
                str(db_path),
                "--out",
                str(output),
            ]
        )
        == 2
    )
    assert not output.exists()
    assert (
        main(
            [
                "export",
                "--db",
                str(db_path),
                "--out",
                str(output),
                "--consent",
            ]
        )
        == 0
    )
    assert output.is_file()


def test_load_active_model_honors_learning_flag(monkeypatch, tmp_path):
    store = FeedbackStore(tmp_path / "feedback.sqlite3")
    for index in range(5):
        _record_decision(store, index, "accept")
        _record_decision(store, index, "reject")
    model = store.learn_model(min_decisions=10)
    assert model is not None
    store.save_model(model)
    monkeypatch.setattr(
        feedback_store_module, "feedback_store", lambda _ctx=None: store
    )

    monkeypatch.delenv("GRAMPS_MCP_LEARNING", raising=False)
    assert load_active_model(None) is None
    monkeypatch.setenv("GRAMPS_MCP_LEARNING", "1")
    assert load_active_model(None) is not None


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits")
def test_feedback_store_uses_private_permissions(tmp_path):
    path = tmp_path / "scope" / "feedback.sqlite3"
    FeedbackStore(path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700


# ---------------------------------------------------------------------------
# Bounded learning, admissible bounds, and production candidate path


def _unrounded_person_score(
    left: Mapping[str, Any],
    right: Mapping[str, Any],
    weights: Mapping[str, float],
) -> float:
    """Mirror the production scorer without its 4-decimal rounding."""

    def similarity(left_value: Any, right_value: Any) -> float:
        if not left_value or not right_value:
            return 0.0
        return SequenceMatcher(
            None, str(left_value).lower(), str(right_value).lower()
        ).ratio()

    values = {
        "surname": similarity(left.get("surname"), right.get("surname")),
        "given": similarity(left.get("given_name"), right.get("given_name")),
        "birth": float(
            bool(
                left.get("birth_year")
                and left.get("birth_year") == right.get("birth_year")
            )
        ),
        "death": float(
            bool(
                left.get("death_year")
                and left.get("death_year") == right.get("death_year")
            )
        ),
        "birth_place": similarity(
            left.get("birth_place"), right.get("birth_place")
        ),
    }
    total = sum(float(weights.get(name, 0.0)) for name in values)
    if total <= 0:
        return 0.0
    return sum(
        float(weights.get(name, 0.0)) * value
        for name, value in values.items()
    ) / total


def test_learned_weights_are_admissible_for_bounds_and_blocking():
    dataset = load_duplicate_dataset()
    model, _store = train_duplicate_model(dataset)
    assert model is not None
    weight_sets = [
        model.duplicate_weights,
        {
            "surname": 0.2,
            "given": 0.2,
            "birth": 0.2,
            "death": 0.2,
            "birth_place": 0.2,
        },
    ]
    checked_pairs = 0
    above_threshold = 0
    for weights in weight_sets:
        for query in dataset["queries"]:
            if query.get("split") != "held_out":
                continue
            records = [query["incoming"]]
            for candidate in query.get("candidates") or []:
                record = candidate.get("record")
                records.append(record if isinstance(record, Mapping) else candidate)
            blocked = _blocked_candidate_pairs(
                "person",
                records,
                model.duplicate_threshold,
                weights=weights,
            )
            count = len(records)
            for left_index in range(count):
                for right_index in range(left_index + 1, count):
                    left = records[left_index]
                    right = records[right_index]
                    score = _duplicate_score(left, right, weights=weights)
                    bound = _pair_upper_bound(
                        "person", left, right, weights=weights
                    )
                    unrounded = _unrounded_person_score(left, right, weights)
                    # The production scorer rounds to 4 decimals; the bound
                    # is admissible for the unrounded score.
                    assert bound + 1e-9 >= unrounded
                    checked_pairs += 1
                    if score >= model.duplicate_threshold:
                        above_threshold += 1
                        code = left_index * count + right_index
                        assert code in blocked
    assert checked_pairs > 0
    assert above_threshold > 0


def test_eval_uses_production_candidate_path(monkeypatch):
    dataset = load_duplicate_dataset()
    small = {
        "queries": [
            query
            for query in dataset["queries"]
            if query.get("split") == "held_out"
        ][:3]
    }
    calls = {"blocked": 0, "bound": 0, "score": 0}
    original_blocked = ri._blocked_candidate_pairs
    original_bound = ri._pair_upper_bound
    original_score = ri._duplicate_score

    def blocked_spy(*args, **kwargs):
        calls["blocked"] += 1
        return original_blocked(*args, **kwargs)

    def bound_spy(*args, **kwargs):
        calls["bound"] += 1
        return original_bound(*args, **kwargs)

    def score_spy(*args, **kwargs):
        calls["score"] += 1
        return original_score(*args, **kwargs)

    monkeypatch.setattr(ri, "_blocked_candidate_pairs", blocked_spy)
    monkeypatch.setattr(ri, "_pair_upper_bound", bound_spy)
    monkeypatch.setattr(ri, "_duplicate_score", score_spy)
    evaluate_duplicate_dataset(
        small,
        weights=DUPLICATE_PERSON_WEIGHTS,
        threshold=0.82,
    )
    assert calls["blocked"] > 0
    assert calls["bound"] > 0
    assert calls["score"] > 0


def test_training_uses_only_train_split():
    dataset = load_duplicate_dataset()
    model, store = train_duplicate_model(dataset)
    assert model is not None
    train_candidates = sum(
        len(query.get("candidates") or [])
        for query in dataset["queries"]
        if query.get("split") == "train"
    )
    held_out_candidates = sum(
        len(query.get("candidates") or [])
        for query in dataset["queries"]
        if query.get("split") == "held_out"
    )
    counts = store.counts()
    assert counts["accept"] + counts["reject"] == train_candidates
    assert model.training_count == train_candidates
    assert model.training_count != train_candidates + held_out_candidates


# ---------------------------------------------------------------------------
# Held-out integrity, baseline, and predeclared metrics


def test_duplicate_splits_are_body_and_entity_disjoint():
    dataset = load_duplicate_dataset()
    assert duplicate_split_overlap(dataset) == set()
    assert_duplicate_splits_disjoint(dataset)

    mutated = copy.deepcopy(dataset)
    train_surname = next(
        query["incoming"]["surname"]
        for query in mutated["queries"]
        if query.get("split") == "train"
    )
    held_out = next(
        query for query in mutated["queries"] if query.get("split") == "held_out"
    )
    held_out["incoming"]["surname"] = train_surname
    # The body differs while an entity value is shared.
    assert duplicate_split_overlap(mutated) == set()
    with pytest.raises(ValueError):
        assert_duplicate_splits_disjoint(mutated)


def test_research_splits_are_question_and_evidence_disjoint():
    dataset = load_research_task_dataset()
    assert_research_splits_disjoint(dataset)

    mutated = copy.deepcopy(dataset)
    train_question = next(
        task["question"]
        for task in mutated["tasks"]
        if task.get("split") == "train"
    )
    held_out = next(
        task for task in mutated["tasks"] if task.get("split") == "held_out"
    )
    held_out["question"] = train_question
    with pytest.raises(ValueError):
        assert_research_splits_disjoint(mutated)

    mutated = copy.deepcopy(dataset)
    train_text = next(
        item["text"]
        for task in mutated["tasks"]
        if task.get("split") == "train"
        for item in task.get("evidence") or []
        if item.get("text")
    )
    held_out = next(
        task for task in mutated["tasks"] if task.get("split") == "held_out"
    )
    held_out["evidence"][0]["text"] = train_text
    with pytest.raises(ValueError):
        assert_research_splits_disjoint(mutated)


def test_keyword_baseline_is_meaningful_not_first_rows():
    context = {
        "question": "Which probate estate records name an heir?",
        "person": {"handle": "p1"},
        "evidence": [
            {
                "fact_key": "event:birth",
                "text": "Birth register entry.",
                "citation_handle": "c1",
                "source_handle": "s1",
            },
            {
                "fact_key": "event:death",
                "text": "Death notice.",
                "citation_handle": "c2",
                "source_handle": "s2",
            },
            {
                "fact_key": "event:probate",
                "text": "Probate estate names the heir.",
                "citation_handle": "c3",
                "source_handle": "s3",
            },
        ],
    }
    baseline = _keyword_evidence_claims(context)
    assert [claim["fact_keys"] for claim in baseline] == [
        ["event:probate"]
    ]
    first_two = _deterministic_task_claims(context["evidence"], limit=2)
    assert all(
        "event:probate" not in claim["fact_keys"] for claim in first_two
    )

    semantic_context = {
        "question": "Where are the nuptials recorded?",
        "person": {"handle": "p1"},
        "evidence": [
            {
                "fact_key": "event:birth",
                "text": "Birth register entry.",
                "citation_handle": "c1",
                "source_handle": "s1",
            },
            {
                "fact_key": "event:marriage",
                "text": "Marriage register entry.",
                "citation_handle": "c2",
                "source_handle": "s2",
            },
        ],
    }
    semantic = _semantic_evidence_claims(semantic_context)
    assert [claim["fact_keys"] for claim in semantic] == [
        ["event:marriage"]
    ]


def test_scripted_provider_claims_are_grounded_for_every_task():
    dataset = load_research_task_dataset()
    for task in dataset["tasks"]:
        evidence = [
            {
                key: value
                for key, value in item.items()
                if key not in {"relevant", "private", "living"}
            }
            for item in task.get("evidence") or []
            if not item.get("private") and not item.get("living")
        ]
        allowed = {
            str(item.get("citation_handle"))
            for item in evidence
            if item.get("citation_handle")
        }
        context = {
            "question": task.get("question"),
            "person": task.get("subject"),
            "evidence": evidence,
        }
        payload = scripted_research_handler(
            AIRequest(
                task="research_task",
                instruction=str(task.get("question") or ""),
                context=context,
                schema={"type": "object"},
            )
        )
        for claim in payload.get("claims") or []:
            citations = set(claim.get("citation_handles") or [])
            assert citations
            assert citations <= allowed


def test_duplicate_metrics_match_independent_recomputation():
    dataset = load_duplicate_dataset()
    model, _store = train_duplicate_model(dataset)
    assert model is not None
    baseline = evaluate_duplicate_dataset(
        dataset,
        weights=DUPLICATE_PERSON_WEIGHTS,
        threshold=0.82,
    )
    learned = evaluate_duplicate_dataset(
        dataset,
        weights=model.duplicate_weights,
        threshold=model.duplicate_threshold,
    )

    for result in (baseline, learned):
        emitted = [item for item in result["details"] if item["predicted"]]
        correct = sum(1 for item in emitted if item["correct"])
        assert result["covered"] == len(emitted)
        assert result["correct"] == correct
        assert result["false_merges"] == len(emitted) - correct
        expected_precision = correct / len(emitted) if emitted else 0.0
        expected_false_merge = (
            (len(emitted) - correct) / len(emitted) if emitted else 0.0
        )
        assert result["precision_at_1"] == pytest.approx(expected_precision)
        assert result["false_merge_rate"] == pytest.approx(
            expected_false_merge
        )
        assert result["coverage"] == pytest.approx(
            len(emitted) / result["queries"]
        )
        assert result["top1_accuracy"] == pytest.approx(
            correct / result["queries"]
        )

    assert baseline["precision_at_1"] == pytest.approx(0.36)
    assert baseline["false_merge_rate"] == pytest.approx(0.64)
    assert baseline["coverage"] == pytest.approx(1.0)
    assert learned["precision_at_1"] == pytest.approx(1.0)
    assert learned["false_merge_rate"] == pytest.approx(0.0)
    assert learned["coverage"] == pytest.approx(0.88)
    assert learned["covered"] == 44
    assert learned["correct"] == 44


def test_research_metrics_match_independent_recomputation():
    dataset = load_research_task_dataset()
    result = _run(
        evaluate_research_tasks(
            dataset,
            provider=ScriptedAIProvider(scripted_research_handler),
        )
    )
    assert result["tasks"] == 8
    assert result["baseline_successes"] == 1
    assert result["ai_successes"] == 8
    assert result["baseline_success_rate"] == pytest.approx(0.125)
    assert result["ai_success_rate"] == pytest.approx(1.0)
    assert result["improvement"] == pytest.approx(0.875)
    assert result["citation_correctness"] == pytest.approx(1.0)
    assert result["privacy_leaks"] == 0
    assert result["privacy_excluded"] == 16
    assert result["citation_claims"] == result["ai_successes"]


def test_before_after_report_matches_predeclared_thresholds(tmp_path):
    report = run_before_after_eval(tmp_path)
    assert report["dataset_hash"] == (
        "sha256:7e16439ae66a1eef4cfcee5cdbd313f80518ea219d3690f5f093660973886c9a"
    )
    assert report["thresholds"] == {
        "duplicate_precision_at_1_min": 0.90,
        "duplicate_precision_improvement_min": 0.05,
        "false_merge_rate_max": 0.01,
        "research_success_improvement_min": 0.10,
        "citation_correctness_min": 1.0,
        "privacy_leaks_max": 0,
    }
    assert report["checks"] == {
        "duplicate_precision_at_1": True,
        "duplicate_precision_improvement": True,
        "false_merge_rate": True,
        "research_success_improvement": True,
        "citation_correctness": True,
        "privacy_leaks": True,
        "split_disjoint": True,
    }
    assert report["passed"] is True

    # Independently apply the predeclared thresholds to the reported values.
    baseline_precision = report["baseline"]["duplicate"]["precision_at_1"]
    learned_precision = report["learned"]["duplicate"]["precision_at_1"]
    assert learned_precision >= 0.90
    assert learned_precision - baseline_precision >= 0.05
    assert report["learned"]["duplicate"]["false_merge_rate"] <= 0.01
    assert report["research"]["improvement"] >= 0.10
    assert report["research"]["citation_correctness"] >= 1.0
    assert report["total_privacy_leaks"] == 0

    assert report["baseline"]["duplicate"]["precision_at_1"] == pytest.approx(
        0.36
    )
    assert report["learned"]["duplicate"]["precision_at_1"] == pytest.approx(
        1.0
    )
    assert report["learned"]["duplicate"]["coverage"] == pytest.approx(0.88)
    assert report["research"]["improvement"] == pytest.approx(0.875)
    assert report["research"]["citation_correctness"] == pytest.approx(1.0)
    assert report["total_privacy_leaks"] == 0
    assert report["split_checks"] == {
        "duplicate_body_overlap": 0,
        "duplicate_entity_overlap": 0,
        "research_question_overlap": 0,
    }
    assert len(report["privacy_cases"]["duplicate_cases"]) == 2
    assert (tmp_path / "before-after.json").is_file()
    assert (tmp_path / "before-after.md").is_file()
    markdown = (tmp_path / "before-after.md").read_text(encoding="utf-8")
    assert "Overall: PASS" in markdown
    assert "Duplicate precision@1" in markdown


# ---------------------------------------------------------------------------
# Regression tests for defects found during independent verification


def test_one_of_requires_exactly_one_matching_branch():
    with pytest.raises(AIValidationError):
        validate_json_schema(
            "x",
            {
                "oneOf": [
                    {"type": "string"},
                    {"type": "string", "minLength": 1},
                ]
            },
        )


def test_zero_weight_components_do_not_crash_blocking():
    records = [
        {
            "handle": "a",
            "surname": "Smith",
            "given_name": "John",
            "birth_year": 1900,
            "death_year": 1970,
            "birth_place": "Boston",
        },
        {
            "handle": "b",
            "surname": "Smith",
            "given_name": "Jon",
            "birth_year": 1900,
            "death_year": 1970,
            "birth_place": "Boston",
        },
    ]
    weights = {
        "surname": 1.0,
        "given": 0.0,
        "birth": 0.0,
        "death": 0.0,
        "birth_place": 0.0,
    }
    blocked = _blocked_candidate_pairs(
        "person", records, 0.5, weights=weights
    )
    assert 1 in blocked


def test_research_plan_empty_ai_claims_fall_back(monkeypatch):
    _patch_research_plan(monkeypatch, _briefing())
    empty = ScriptedAIProvider(lambda _request: {"claims": [], "steps": []})
    payload = _run(ri.research_plan(None, "p1", provider=empty))
    assert payload["mode"] == "fallback"
    assert payload["warnings"]


def test_dropped_record_citation_list_is_removed_from_allowlist():
    schema = {
        "type": "object",
        "properties": {
            "citation_handles": {
                "type": "array",
                "items": {"type": "string"},
            }
        },
        "required": ["citation_handles"],
        "additionalProperties": False,
    }
    request = AIRequest(
        task="privacy_probe",
        instruction="probe",
        context={
            "records": [
                {
                    "handle": "priv1",
                    "private": True,
                    "primary_name": {
                        "first_name": "Secret",
                        "citation_list": ["c_priv"],
                    },
                },
                {
                    "handle": "pub1",
                    "primary_name": {"first_name": "Public"},
                    "citation_list": ["c_pub"],
                },
            ]
        },
        schema=schema,
        allowed_handles=frozenset({"priv1", "pub1"}),
        allowed_citations=frozenset({"c_priv", "c_pub"}),
        require_citations=False,
    )
    captured: dict[str, Any] = {}

    def provider(request: AIRequest) -> dict[str, Any]:
        captured["citations"] = set(request.allowed_citations)
        return {"citation_handles": ["c_pub"]}

    async def run():
        await AIClient(
            ScriptedAIProvider(provider),
            AIProviderConfig(enabled=True, timeout_seconds=1),
        ).generate(request)
        assert captured["citations"] == {"c_pub"}

    _run(run())
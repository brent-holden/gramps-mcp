from __future__ import annotations

import asyncio
import json

import pytest

from gramps_mcp.ai_provider import (
    AIClient,
    AIPrivacyError,
    AIProviderConfig,
    AIRequest,
    AITimeoutError,
    AIValidationError,
    ScriptedAIProvider,
    validate_json_schema,
)
from gramps_mcp.feedback_store import FeedbackStore, feedback_db_path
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
    _privacy_markers_from_entries,
    _task_privacy_leaks,
    _try_ai,
    assert_duplicate_splits_disjoint,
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


def test_feedback_store_scopes_learning_and_bounds_weights(tmp_path):
    store = FeedbackStore(tmp_path / "feedback.sqlite3")
    for index in range(6):
        store.record_match_decision(
            object_type="person",
            left_handle=f"in-{index}",
            right_handle=f"true-{index}",
            decision="accept",
            query_id=f"q-{index}",
            features={
                "surname": 0.5,
                "given": 0.4,
                "birth": 1.0,
                "death": 1.0,
                "birth_place": 0.9,
                "gender": 1.0,
                "family_context": 0.9,
            },
        )
        store.record_match_decision(
            object_type="person",
            left_handle=f"in-{index}",
            right_handle=f"false-{index}",
            decision="reject",
            query_id=f"q-{index}",
            features={
                "surname": 1.0,
                "given": 1.0,
                "birth": 0.0,
                "death": 0.0,
                "birth_place": 1.0,
                "gender": 1.0,
                "family_context": 1.0,
            },
        )
    model = store.learn_model(min_decisions=10)
    assert model is not None
    assert model.training_count == 12
    assert model.positives == 6 and model.negatives == 6
    assert all(0.0 < value <= 1.0 for value in model.person_weights.values())
    assert abs(sum(model.person_weights.values()) - 1.0) < 1e-6
    assert 0.5 <= model.match_threshold <= 0.98
    store.save_model(model)
    loaded = store.load_active_model()
    assert loaded is not None
    assert loaded.person_weights == pytest.approx(model.person_weights)


def test_feedback_export_requires_consent(tmp_path):
    store = FeedbackStore(tmp_path / "feedback.sqlite3")
    with pytest.raises(PermissionError):
        store.export_feedback(tmp_path / "out.json")
    with pytest.raises(PermissionError):
        store.export_model(tmp_path / "model.json")


def test_privacy_prompt_and_output_guards():
    payload = {
        "people": [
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
        policy=PrivacyPolicy(),
        private_handles={"private1"},
        living_handles={"living1"},
    )
    text = json.dumps(sanitized)
    assert "Hidden" not in text
    assert "LivingName" not in text
    assert "PublicName" in text
    assert set(report["omitted_handles"]) == {"private1", "living1"}

    with pytest.raises(PrivacyLeakError):
        guard_ai_output(
            {"claims": [{"claim_id": "c1", "kind": "fact", "text": "x"}]},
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
                        "citation_handles": ["invented"],
                    }
                ]
            },
            allowed_citations={"cit1"},
            require_citations=True,
        )


def test_ai_client_schema_timeout_and_privacy():
    schema = {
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
                    },
                    "required": [
                        "claim_id",
                        "kind",
                        "text",
                        "citation_handles",
                    ],
                    "additionalProperties": False,
                },
            }
        },
        "required": ["claims"],
        "additionalProperties": False,
    }
    request = AIRequest(
        task="test",
        instruction="test",
        context={"value": 1},
        schema=schema,
        allowed_citations=frozenset({"cit1"}),
        require_citations=True,
    )

    async def run() -> None:
        good = ScriptedAIProvider(
            lambda _request: {
                "claims": [
                    {
                        "claim_id": "c1",
                        "kind": "fact",
                        "text": "ok",
                        "citation_handles": ["cit1"],
                    }
                ]
            }
        )
        result = await AIClient(
            good, AIProviderConfig(enabled=True, timeout_seconds=1)
        ).generate(request)
        assert result.payload["claims"][0]["citation_handles"] == ["cit1"]

        bad = ScriptedAIProvider(
            lambda _request: {
                "claims": [
                    {
                        "claim_id": "c1",
                        "kind": "fact",
                        "text": "bad",
                        "citation_handles": ["invented"],
                    }
                ]
            }
        )
        with pytest.raises(AIPrivacyError):
            await AIClient(
                bad, AIProviderConfig(enabled=True, timeout_seconds=1)
            ).generate(request)

        async def slow(_request):
            await asyncio.sleep(0.2)
            return {"claims": []}

        with pytest.raises(AITimeoutError):
            await AIClient(
                ScriptedAIProvider(slow),
                AIProviderConfig(enabled=True, timeout_seconds=0.01),
            ).generate(request)

    asyncio.run(run())


def test_json_schema_validator_rejects_extra_properties():
    schema = {
        "type": "object",
        "properties": {"ok": {"type": "boolean"}},
        "required": ["ok"],
        "additionalProperties": False,
    }
    validate_json_schema({"ok": True}, schema)
    with pytest.raises(AIValidationError):
        validate_json_schema({"ok": True, "extra": 1}, schema)


def test_fixture_eval_meets_predeclared_thresholds(tmp_path):
    report = run_before_after_eval(tmp_path)
    assert report["passed"] is True
    assert report["checks"]["duplicate_precision_at_1"] is True
    assert report["checks"]["duplicate_precision_improvement"] is True
    assert report["checks"]["false_merge_rate"] is True
    assert report["checks"]["research_success_improvement"] is True
    assert report["checks"]["citation_correctness"] is True
    assert report["checks"]["privacy_leaks"] is True
    assert (tmp_path / "before-after.json").is_file()
    assert (tmp_path / "before-after.md").is_file()


def test_duplicate_learning_uses_train_split_only():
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
    assert learned["precision_at_1"] >= 0.90
    assert learned["precision_at_1"] - baseline["precision_at_1"] >= 0.05
    assert learned["false_merge_rate"] <= 0.01


def test_research_task_scripted_provider_improves_held_out():
    dataset = load_research_task_dataset()
    result = asyncio.run(
        evaluate_research_tasks(
            dataset,
            provider=ScriptedAIProvider(scripted_research_handler),
        )
    )
    assert result["baseline_success_rate"] < 1.0
    assert result["improvement"] >= 0.10
    assert result["citation_correctness"] == 1.0
    assert result["privacy_leaks"] == 0
    assert result["privacy_excluded"] > 0


def test_offline_default_and_deterministic_fallback(monkeypatch):
    monkeypatch.delenv("GRAMPS_MCP_RESEARCH_AI", raising=False)
    monkeypatch.delenv("GRAMPS_MCP_LEARNING", raising=False)
    request = AIRequest(
        task="research_plan",
        instruction="test",
        context={"claims": []},
        schema={"type": "object"},
    )
    payload, mode, warnings = asyncio.run(_try_ai(request, None))
    assert payload is None
    assert mode == "deterministic"
    assert warnings == []

    def broken(_request):
        raise RuntimeError("boom")

    payload, mode, warnings = asyncio.run(
        _try_ai(request, ScriptedAIProvider(broken))
    )
    assert payload is None
    assert mode == "fallback"
    assert warnings and "boom" in warnings[0]


def test_feedback_stores_are_scope_isolated(tmp_path):
    first = FeedbackStore(tmp_path / "tenant-a" / "user-1" / "feedback.sqlite3")
    second = FeedbackStore(tmp_path / "tenant-a" / "user-2" / "feedback.sqlite3")
    first.record_match_decision(
        object_type="person",
        left_handle="left",
        right_handle="right",
        decision="reject",
        features={"surname": 1.0},
    )
    assert first.counts()["reject"] == 1
    assert second.counts()["reject"] == 0


class _FakeRequestContext:
    def __init__(self, state):
        self.lifespan_context = state


class _FakeContext:
    def __init__(self, state):
        self.request_context = _FakeRequestContext(state)


def test_feedback_path_fails_closed_outside_local_mode(monkeypatch):
    ctx = _FakeContext({"identity_mode": "per-user"})
    monkeypatch.delenv("GRAMPS_MCP_FEEDBACK_DB", raising=False)
    with pytest.raises(MissingResolvedContextError):
        feedback_db_path(ctx)
    monkeypatch.setenv("GRAMPS_MCP_FEEDBACK_DB", "/tmp/shared-feedback.sqlite3")
    with pytest.raises(PermissionError):
        feedback_db_path(ctx)


def test_precision_at_1_uses_emitted_predictions_and_coverage_is_separate():
    dataset = {
        "queries": [
            {
                "query_id": "q1",
                "split": "held_out",
                "incoming": {
                    "handle": "in1",
                    "surname": "Smith",
                    "given_name": "William",
                    "birth_year": 1900,
                    "death_year": 1970,
                    "birth_place": "Boston",
                },
                "candidates": [
                    {
                        "handle": "true1",
                        "label": 1,
                        "record": {
                            "handle": "true1",
                            "surname": "Smith",
                            "given_name": "William",
                            "birth_year": 1900,
                            "death_year": 1970,
                            "birth_place": "Boston",
                        },
                    }
                ],
            },
            {
                "query_id": "q2",
                "split": "held_out",
                "incoming": {
                    "handle": "in2",
                    "surname": "Smith",
                    "given_name": "William",
                    "birth_year": 1900,
                    "death_year": 1970,
                    "birth_place": "Boston",
                },
                "candidates": [
                    {
                        "handle": "low",
                        "label": 1,
                        "record": {
                            "handle": "low",
                            "surname": "Johnson",
                            "given_name": "Bartholomew",
                            "birth_year": 1850,
                            "death_year": 1920,
                            "birth_place": "Cambridge",
                        },
                    }
                ],
            },
        ]
    }
    result = evaluate_duplicate_dataset(
        dataset, weights=DUPLICATE_PERSON_WEIGHTS, threshold=0.82
    )
    assert result["covered"] == 1
    assert result["correct"] == 1
    assert result["precision_at_1"] == 1.0
    assert result["coverage"] == 0.5
    assert result["top1_accuracy"] == 0.5


def test_privacy_gate_is_non_vacuous_and_mutation_fails():
    duplicates = load_duplicate_dataset()
    research = load_research_task_dataset()
    report = evaluate_privacy_cases(duplicates, research)
    assert report["passed"] is True
    assert report["duplicate_cases"]
    assert report["research_private_or_living_rows"] > 0
    task = research["tasks"][0]
    marker = task["private_markers"][0]
    assert _task_privacy_leaks(task, [{"text": marker}]) == 1


def test_prompt_redaction_removes_handles_from_output_allowlist():
    schema = {
        "type": "object",
        "properties": {
            "handles": {"type": "array", "items": {"type": "string"}}
        },
        "required": ["handles"],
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
                    "primary_name": {"first_name": "Secret"},
                },
                {
                    "handle": "pub1",
                    "primary_name": {"first_name": "Public"},
                },
            ]
        },
        schema=schema,
        allowed_handles=frozenset({"priv1", "pub1"}),
        require_citations=False,
    )

    async def run() -> None:
        leaking = ScriptedAIProvider(
            lambda _request: {"handles": ["priv1"]}
        )
        with pytest.raises(AIPrivacyError):
            await AIClient(
                leaking, AIProviderConfig(enabled=True, timeout_seconds=1)
            ).generate(request)
        allowed = ScriptedAIProvider(lambda _request: {"handles": ["pub1"]})
        result = await AIClient(
            allowed, AIProviderConfig(enabled=True, timeout_seconds=1)
        ).generate(request)
        assert result.payload == {"handles": ["pub1"]}

    asyncio.run(run())


def test_privacy_entries_supply_private_markers(monkeypatch):
    import gramps_mcp.research_intelligence as ri

    async def fake_fetch(_ctx, object_type, handle):
        assert object_type == "person"
        assert handle == "p1"
        return {
            "handle": "p1",
            "primary_name": {
                "first_name": "John",
                "surname_list": [{"surname": "Smith"}],
                "citation_list": ["c_name"],
            },
            "alternate_names": [
                {
                    "first_name": "Johnny",
                    "surname_list": [{"surname": "Smith"}],
                },
                {
                    "private": True,
                    "first_name": "Secret",
                    "surname_list": [{"surname": "Name"}],
                },
            ],
            "attribute_list": [
                {"type": "Occupation", "value": "Farmer"},
                {"private": True, "type": "Secret", "value": "Hidden"},
            ],
        }

    monkeypatch.setattr(ri, "_fetch_one", fake_fetch)
    markers = asyncio.run(
        _privacy_markers_from_entries(
            None,
            {
                "omitted": [
                    {
                        "object_type": "person",
                        "handle": "p1",
                        "gramps_id": "I1",
                        "reason": "private",
                    }
                ]
            },
        )
    )
    assert set(markers) == {"Secret", "Name", "Hidden"}
    assert "John" not in markers
    assert "Smith" not in markers
    assert "c_name" not in markers
    assert "Johnny" not in markers
    assert "Farmer" not in markers


def test_match_and_source_quality_schemas_require_citations():
    match_payload = {
        "suggestions": [
            {
                "left_handle": "l",
                "right_handle": "r",
                "score": 0.9,
                "reason": "same",
                "evidence_handles": ["l", "r"],
                "citation_handles": [],
            }
        ]
    }
    with pytest.raises(AIValidationError):
        validate_json_schema(match_payload, _MATCH_SUGGESTIONS_SCHEMA)
    source_payload = {
        "suggestions": [
            {
                "text": "Add author.",
                "severity": "medium",
                "evidence_handles": ["s"],
                "citation_handles": [],
            }
        ]
    }
    with pytest.raises(AIValidationError):
        validate_json_schema(source_payload, _SOURCE_QUALITY_SCHEMA)


def test_learned_weights_are_admissible_for_candidate_pruning():
    dataset = load_duplicate_dataset()
    model, _store = train_duplicate_model(dataset)
    assert model is not None
    left = {
        "handle": "left",
        "surname": "Lee",
        "given_name": "Al",
        "birth_year": 1900,
        "death_year": 1970,
        "birth_place": "Boston",
    }
    right = {
        "handle": "right",
        "surname": "Wolfeschlegelsteinhausen",
        "given_name": "Bartholomew",
        "birth_year": 1900,
        "death_year": 1970,
        "birth_place": "Boston",
    }
    score = _duplicate_score(
        left, right, weights=model.duplicate_weights
    )
    bound = _pair_upper_bound(
        "person", left, right, weights=model.duplicate_weights
    )
    assert bound + 1e-9 >= score
    assert 1 in _blocked_candidate_pairs(
        "person",
        [left, right],
        model.duplicate_threshold,
        weights=model.duplicate_weights,
    )


def test_duplicate_splits_are_entity_and_template_disjoint():
    import copy

    dataset = load_duplicate_dataset()
    assert duplicate_split_overlap(dataset) == set()
    assert_duplicate_splits_disjoint(dataset)

    mutated = copy.deepcopy(dataset)
    duplicate = copy.deepcopy(mutated["queries"][0])
    duplicate["split"] = "held_out"
    duplicate["query_id"] = "q-held-copy"
    mutated["queries"].append(duplicate)
    assert duplicate_split_overlap(mutated)
    with pytest.raises(ValueError):
        assert_duplicate_splits_disjoint(mutated)


def test_duplicate_candidate_tool_uses_learned_weights(monkeypatch):
    import gramps_mcp.quality as quality
    from gramps_mcp.research_intelligence import load_duplicate_dataset

    dataset = load_duplicate_dataset()
    model, _store = train_duplicate_model(dataset)
    assert model is not None
    left = {
        "handle": "left",
        "gramps_id": "I1",
        "primary_name.first_name": "Al",
        "primary_name.surname_list[0].surname": "Lee",
        "birth.date": {"year": 1900},
        "death.date": {"year": 1970},
        "birth.place.title": "Boston",
    }
    right = {
        "handle": "right",
        "gramps_id": "I2",
        "primary_name.first_name": "Bartholomew",
        "primary_name.surname_list[0].surname": "Wolfeschlegelsteinhausen",
        "birth.date": {"year": 1900},
        "death.date": {"year": 1970},
        "birth.place.title": "Boston",
    }

    async def fake_query(_ctx, _object_type, _scan_limit, **_kwargs):
        return [left, right], False

    monkeypatch.setattr(quality, "_query_duplicate_records", fake_query)
    monkeypatch.setattr(
        quality, "_learned_duplicate_model", lambda _ctx: model
    )
    result = asyncio.run(
        quality.gramps_find_duplicate_candidates(None, "person")
    )
    assert result["learned"] is True
    assert result["weights_applied"] is True
    assert result["candidate_count"] == 1
    assert result["candidates"][0]["left"]["handle"] == "left"
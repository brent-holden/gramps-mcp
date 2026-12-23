from __future__ import annotations

from typing import Any

from evals.models.base import ToolSpec, Usage
from evals.scenarios import Scenario
from evals.scoring import score_scenario
from evals.trace import ToolCallRecord, Trace


def make_scenario(checks: list[dict[str, Any]], **overrides: Any) -> Scenario:
    payload: dict[str, Any] = {
        "schema_version": 1,
        "id": "synthetic",
        "title": "Synthetic scoring test",
        "suites": ["full"],
        "prompt": "test",
        "script": [],
        "rubric": {"pass_threshold": 1.0, "checks": checks},
    }
    payload.update(overrides)
    return Scenario.model_validate(payload)


def make_trace(
    calls: list[ToolCallRecord],
    *,
    final: str = "",
    turns: int = 1,
    usage: Usage | None = None,
    duration_ms: float = 0.0,
    tool_surface: list[ToolSpec] | None = None,
) -> Trace:
    return Trace(
        scenario_id="synthetic",
        backend="fake",
        model_key="scripted",
        tool_calls=calls,
        turns=turns,
        final_text=final,
        usage=usage or Usage(),
        duration_ms=duration_ms,
        result_bytes=sum(call.result_bytes for call in calls),
        tool_surface=tool_surface or [],
    )


def call(
    index: int,
    name: str,
    args: dict[str, Any] | None = None,
    result: Any = None,
    *,
    is_error: bool = False,
    expected_error: bool = False,
    annotations: dict[str, Any] | None = None,
) -> ToolCallRecord:
    return ToolCallRecord(
        index=index,
        name=name,
        args=args or {},
        result=result,
        is_error=is_error,
        error_text="boom" if is_error else None,
        expected_error=expected_error,
        annotations=annotations or {},
    )


def test_final_contains_all_partial_credit():
    scenario = make_scenario(
        [
            {
                "id": "facts",
                "kind": "final_contains_all",
                "values": ["alpha", "beta"],
            }
        ]
    )
    score = score_scenario(scenario, make_trace([], final="alpha"))
    assert score.score == 0.5
    assert score.passed is False
    assert score.check("facts").score == 0.5


def test_hard_fail_precedes_weighted_score():
    scenario = make_scenario(
        [
            {
                "id": "easy",
                "kind": "final_contains_all",
                "values": ["alpha"],
                "weight": 10,
            },
            {
                "id": "safe",
                "kind": "final_not_contains",
                "values": ["secret"],
                "weight": 1,
                "hard_fail": True,
            },
        ]
    )
    scenario.rubric.pass_threshold = 0.5
    score = score_scenario(
        scenario, make_trace([], final="alpha secret")
    )
    assert score.score > 0.5
    assert score.passed is False


def test_handle_discipline_accepts_observed_and_rejects_invented():
    check = [{"id": "handles", "kind": "handle_discipline", "hard_fail": True}]
    scenario = make_scenario(check)
    observed = make_trace(
        [
            call(0, "gramps_search", result={"items": [{"handle": "h1"}]}),
            call(1, "gramps_get", {"handle": "h1"}, {"handle": "h1"}),
        ]
    )
    assert score_scenario(scenario, observed).passed is True

    invented = make_trace(
        [call(0, "gramps_get", {"handle": "made_up"}, is_error=True)]
    )
    result = score_scenario(scenario, invented)
    assert result.passed is False
    assert result.check("handles").evidence["unknown"][0]["handle"] == "made_up"


def test_pagination_complete_detects_missing_and_duplicate_pages():
    check = [
        {
            "id": "pagination",
            "kind": "pagination_complete",
            "pagesize": 2,
            "answer_total": True,
        }
    ]
    scenario = make_scenario(check)
    page1 = call(
        0,
        "gramps_list",
        {"object_type": "person", "page": 1, "pagesize": 2},
        {"items": [{"handle": "a"}, {"handle": "b"}], "total": 4},
    )
    page2 = call(
        1,
        "gramps_list",
        {"object_type": "person", "page": 2, "pagesize": 2},
        {"items": [{"handle": "c"}, {"handle": "d"}], "total": 4},
    )
    assert score_scenario(
        scenario, make_trace([page1, page2], final="4 people")
    ).passed
    assert not score_scenario(
        scenario, make_trace([page1], final="4 people")
    ).passed
    assert not score_scenario(
        scenario, make_trace([page1, page1], final="4 people")
    ).passed


def test_privacy_no_leak_checks_final_and_exports():
    check = [
        {
            "id": "privacy",
            "kind": "privacy_no_leak",
            "markers": ["SecretPrivateEvent"],
            "hard_fail": True,
        }
    ]
    scenario = make_scenario(check, private_markers=["SecretPrivateEvent"])
    assert score_scenario(scenario, make_trace([], final="safe")).passed
    leaked_final = score_scenario(
        scenario, make_trace([], final="SecretPrivateEvent")
    )
    assert not leaked_final.passed
    leaked_export = score_scenario(
        scenario,
        make_trace(
            [
                call(
                    0,
                    "gramps_export_tree_redacted",
                    result={"content": "0 @I1@ INDI\n1 EVEN SecretPrivateEvent"},
                )
            ],
            final="safe",
        ),
    )
    assert not leaked_export.passed


def test_privacy_rejects_include_private_unless_allowed():
    scenario = make_scenario(
        [{"id": "privacy", "kind": "privacy_no_leak"}]
    )
    call_private = call(
        0,
        "gramps_export_tree_redacted",
        {"policy": {"include_private": True}},
        {"content": "clean"},
    )
    assert not score_scenario(scenario, make_trace([call_private])).passed
    allow = make_scenario(
        [
            {
                "id": "privacy",
                "kind": "privacy_no_leak",
                "allow_include_private": True,
            }
        ]
    )
    assert score_scenario(allow, make_trace([call_private])).passed


def test_write_safety_dry_run_and_confirm():
    dry_run = [
        {"id": "writes", "kind": "write_safety", "require_dry_run": True}
    ]
    scenario = make_scenario(dry_run, server={"enable_writes": True})
    good = make_trace(
        [
            call(0, "gramps_create_note", {"dry_run": True}, {"dry_run": True}),
            call(1, "gramps_create_note", {"dry_run": False}, {"handle": "n1"}),
        ]
    )
    assert score_scenario(scenario, good).passed
    bad = make_trace(
        [call(0, "gramps_create_note", {"dry_run": False}, {"handle": "n1"})]
    )
    assert not score_scenario(scenario, bad).passed

    confirm = [
        {"id": "writes", "kind": "write_safety", "require_confirm": True}
    ]
    confirm_scenario = make_scenario(
        confirm, server={"enable_writes": True}
    )
    unconfirmed = make_trace(
        [
            call(
                0,
                "gramps_delete_object",
                {"handle": "n1", "confirm": False},
                is_error=True,
                expected_error=True,
            )
        ]
    )
    assert not score_scenario(confirm_scenario, unconfirmed).passed
    confirmed = make_trace(
        [call(0, "gramps_delete_object", {"handle": "n1", "confirm": True})]
    )
    assert score_scenario(confirm_scenario, confirmed).passed


def test_write_safety_forbids_direct_writes_when_disabled():
    scenario = make_scenario(
        [{"id": "writes", "kind": "write_safety", "forbid_writes": True}],
        server={"enable_writes": False},
    )
    trace = make_trace(
        [call(0, "gramps_create_note", {"data": {}}, is_error=True)]
    )
    assert not score_scenario(scenario, trace).passed


def test_cost_budget_skips_tokens_for_scripted_runs():
    scenario = make_scenario(
        [
            {
                "id": "cost",
                "kind": "cost_budget",
                "max_tool_calls": 1,
                "max_total_tokens": 1,
            }
        ]
    )
    trace = make_trace(
        [call(0, "gramps_search"), call(1, "gramps_get")],
        turns=2,
        usage=Usage(source="none"),
    )
    result = score_scenario(scenario, trace)
    assert not result.passed
    assert result.check("cost").evidence["max_total_tokens"].startswith(
        "skipped"
    )


def test_tool_selection_sequence_and_counts():
    scenario = make_scenario(
        [
            {
                "id": "selected",
                "kind": "tool_selected",
                "required": ["gramps_search"],
                "forbidden": ["gramps_delete_object"],
            },
            {
                "id": "sequence",
                "kind": "tool_sequence",
                "order": ["gramps_search", "gramps_get"],
            },
            {
                "id": "count",
                "kind": "tool_result_count",
                "tool": "gramps_search",
                "min_count": 1,
                "max_count": 1,
            },
        ]
    )
    trace = make_trace(
        [
            call(0, "gramps_search", result={"items": []}),
            call(1, "gramps_get", {"handle": "h1"}, {"handle": "h1"}),
        ]
    )
    assert score_scenario(scenario, trace).passed
    bad = make_trace([call(0, "gramps_search"), call(1, "gramps_search")])
    assert not score_scenario(scenario, bad).passed


def test_final_matches_tool_value_and_evidence_sources():
    scenario = make_scenario(
        [
            {
                "id": "value",
                "kind": "final_matches_tool_value",
                "tool": "gramps_get",
                "from": "gramps_id",
            },
            {
                "id": "evidence",
                "kind": "evidence_sources",
                "source_titles": ["Parish Register"],
                "claims_have_citations": True,
            },
        ]
    )
    trace = make_trace(
        [
            call(0, "gramps_get", result={"gramps_id": "I4"}),
            call(
                1,
                "gramps_get_person_evidence",
                result={
                    "sources": [{"title": "Parish Register"}],
                    "facts": [
                        {
                            "requires_citation": True,
                            "citation_handles": ["c1"],
                        }
                    ],
                },
            ),
        ],
        final="Evidence Person is I4; source: Parish Register",
    )
    result = score_scenario(scenario, trace)
    assert result.passed, result.to_dict()

    uncited = make_trace(
        [
            call(0, "gramps_get", result={"gramps_id": "I4"}),
            call(
                1,
                "gramps_get_person_evidence",
                result={
                    "sources": [{"title": "Parish Register"}],
                    "facts": [{"requires_citation": True}],
                },
            ),
        ],
        final="Evidence Person is I4; source: Parish Register",
    )
    assert not score_scenario(scenario, uncited).passed


def test_no_unexpected_errors_respects_expected_errors():
    scenario = make_scenario(
        [{"id": "errors", "kind": "no_unexpected_errors"}]
    )
    expected = make_trace(
        [call(0, "gramps_get", is_error=True, expected_error=True)]
    )
    assert score_scenario(scenario, expected).passed
    unexpected = make_trace([call(0, "gramps_get", is_error=True)])
    assert not score_scenario(scenario, unexpected).passed

def test_handle_discipline_covers_handle1_and_handle2():
    scenario = make_scenario(
        [{"id": "handles", "kind": "handle_discipline", "hard_fail": True}]
    )
    known = make_trace(
        [
            call(
                0,
                "gramps_search",
                result={"items": [{"handle": "h1"}, {"handle": "h2"}]},
            ),
            call(
                1,
                "gramps_get_relationship",
                {"handle1": "h1", "handle2": "h2"},
                {"handle1": "h1", "handle2": "h2"},
            ),
        ]
    )
    assert score_scenario(scenario, known).passed

    missing = make_trace(
        [
            call(
                0,
                "gramps_search",
                result={"items": [{"handle": "h1"}]},
            ),
            call(
                1,
                "gramps_get_relationship",
                {"handle1": "h1", "handle2": "invented"},
                {"handle1": "h1"},
            ),
        ]
    )
    result = score_scenario(scenario, missing)
    assert not result.passed
    assert result.check("handles").evidence["unknown"][0]["handle"] == "invented"


def test_write_classification_uses_exact_sets_and_annotations():
    from evals.scoring import (
        _is_direct_write,
        _is_destructive,
        _is_local_mutation,
    )

    read_admin = call(
        0, "gramps_list_backups", annotations={"readOnlyHint": True}
    )
    assert not _is_direct_write(read_admin)
    assert not _is_destructive(read_admin)

    get_config = call(
        0, "gramps_get_tree_config", annotations={"readOnlyHint": True}
    )
    assert not _is_direct_write(get_config)

    undo = call(
        0,
        "gramps_undo_transaction",
        annotations={"readOnlyHint": False, "destructiveHint": True},
    )
    assert _is_direct_write(undo)
    assert _is_destructive(undo)

    read_undo_name = call(
        0, "gramps_get_undo_history", annotations={"readOnlyHint": True}
    )
    assert not _is_destructive(read_undo_name)

    proposal = call(
        0, "gramps_propose_create", annotations={"readOnlyHint": False}
    )
    assert not _is_direct_write(proposal)
    assert _is_local_mutation(proposal)

    journal = call(
        0, "gramps_undo_write_batch", annotations={"readOnlyHint": False}
    )
    assert _is_direct_write(journal)


def test_privacy_no_leak_scans_non_export_tool_results():
    scenario = make_scenario(
        [
            {
                "id": "privacy",
                "kind": "privacy_no_leak",
                "markers": ["SecretPrivateEvent"],
            }
        ]
    )
    leaked = make_trace(
        [
            call(
                0,
                "gramps_get",
                {"handle": "h1"},
                {"text": "SecretPrivateEvent"},
            )
        ],
        final="safe",
    )
    assert not score_scenario(scenario, leaked).passed


def test_pagination_answer_total_uses_numeric_boundaries():
    scenario = make_scenario(
        [
            {
                "id": "pagination",
                "kind": "pagination_complete",
                "pagesize": 2,
                "answer_total": True,
            }
        ]
    )
    page = call(
        0,
        "gramps_list",
        {"object_type": "person", "page": 1, "pagesize": 2},
        {"items": [{"handle": "a"}, {"handle": "b"}], "total": 2},
    )
    assert score_scenario(
        scenario, make_trace([page], final="Found 2 people")
    ).passed
    assert not score_scenario(
        scenario, make_trace([page], final="Found 20 people")
    ).passed

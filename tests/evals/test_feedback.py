from __future__ import annotations

import asyncio
import copy
import importlib.util
import json
from pathlib import Path

import pytest

from evals.feedback import (
    SCHEMA_PATH,
    FeedbackError,
    feedback_json_schema,
    feedback_template,
    load_feedback,
    schema_text,
    validate_feedback,
)
from evals.runner import run_suite
from evals.scenarios import load_scenario, validate_scenarios

ROOT = Path(__file__).resolve().parent.parent.parent
SCRIPT = ROOT / "scripts" / "beta-report.py"


def load_beta_report_module():
    spec = importlib.util.spec_from_file_location("beta_report", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def beta_report():
    return load_beta_report_module()


def make_session(client: str = "claude-code", size: str = "small") -> dict:
    session = copy.deepcopy(feedback_template())
    session["session_id"] = f"beta-{client}-{size}"
    session["client"]["name"] = client
    session["tree"]["size"] = size
    session["tree"]["label"] = f"synthetic-{size}"
    session["tasks"] = []
    session["failures"] = []
    return session


def add_failure(session: dict, **overrides) -> None:
    failure = {
        "id": "failure-one",
        "task_id": None,
        "category": "wrong-tool",
        "severity": "high",
        "summary": "Search used list instead of search",
        "expected": "gramps_search",
        "actual": "gramps_list",
        "signature": "search-used-list",
        "occurrences": 1,
        "expected_tools": ["gramps_search"],
        "wrong_tools": ["gramps_list"],
        "synthetic": True,
    }
    failure.update(overrides)
    session["failures"].append(failure)


def write_session(directory: Path, session: dict) -> Path:
    path = directory / f"{session['session_id']}.json"
    path.write_text(json.dumps(session), encoding="utf-8")
    return path


def test_committed_schema_matches_models() -> None:
    assert SCHEMA_PATH.is_file()
    assert SCHEMA_PATH.read_text(encoding="utf-8") == schema_text()


def test_template_is_valid(tmp_path: Path) -> None:
    path = tmp_path / "feedback.json"
    path.write_text(json.dumps(feedback_template()), encoding="utf-8")
    assert validate_feedback(path) == []
    session = load_feedback(path)
    assert session.session_type == "dry-run"
    assert session.consent.participate is True


def test_feedback_requires_participation_consent(tmp_path: Path) -> None:
    session = feedback_template()
    session["consent"]["participate"] = False
    path = tmp_path / "feedback.json"
    path.write_text(json.dumps(session), encoding="utf-8")
    errors = validate_feedback(path)
    assert errors and "consent.participate" in errors[0]


def test_feedback_rejects_unknown_fields_and_bad_references(
    tmp_path: Path,
) -> None:
    session = feedback_template()
    session["unexpected"] = True
    path = tmp_path / "extra.json"
    path.write_text(json.dumps(session), encoding="utf-8")
    assert any("unexpected" in error for error in validate_feedback(path))

    session = feedback_template()
    session["tasks"][0]["failure_ids"] = ["missing"]
    path = tmp_path / "bad-ref.json"
    path.write_text(json.dumps(session), encoding="utf-8")
    assert any("unknown failures" in error for error in validate_feedback(path))


def test_feedback_rejects_duplicate_failure_ids(tmp_path: Path) -> None:
    session = feedback_template()
    add_failure(session)
    add_failure(session)
    path = tmp_path / "duplicate.json"
    path.write_text(json.dumps(session), encoding="utf-8")
    assert any("duplicate failure" in error for error in validate_feedback(path))


def test_report_prioritizes_repeated_failures_and_writes_candidates(
    beta_report, tmp_path: Path
) -> None:
    sessions = []
    first = make_session("claude-code", "small")
    add_failure(first)
    sessions.append(first)

    second = make_session("claude-desktop", "medium")
    add_failure(
        second,
        id="failure-two",
        category="invented-handle",
        severity="critical",
        summary="Get used an invented handle",
        signature="invented-handle-get",
        occurrences=2,
        expected_tools=["gramps_get"],
        wrong_tools=[],
        synthetic=False,
    )
    sessions.append(second)

    paths = [write_session(tmp_path, session) for session in sessions]
    loaded = [load_feedback(path) for path in paths]
    report, candidates, metadata = beta_report.build_report(
        loaded, [], generated_at="2026-01-01T00:00:00+00:00"
    )

    assert report["coverage"]["matrix_complete"] is False
    assert report["fix_list"][0]["category"] == "invented-handle"
    assert report["fix_list"][0]["priority"] > report["fix_list"][1]["priority"]
    assert len(candidates) == 2
    assert report["coverage_gaps"][0]["status"] == "candidate-pending-review"

    output = tmp_path / "report"
    beta_report.write_report(report, candidates, output)
    assert (output / "beta-report.json").is_file()
    assert (output / "beta-report.md").is_file()
    assert (output / "fix-list.json").is_file()
    assert (output / "candidate-index.json").is_file()

    candidate_dir = output / "candidate-scenarios"
    assert validate_scenarios(candidate_dir) == []
    for path in candidate_dir.glob("*.json"):
        scenario = load_scenario(path)
        assert scenario.id == path.stem
        assert "beta-candidate" in scenario.tags
    invented = next(
        item for item in metadata.values() if item["category"] == "invented-handle"
    )
    assert invented["needs_synthetic_script"] is True


def test_private_markers_are_redacted_from_report(
    beta_report, tmp_path: Path
) -> None:
    session = make_session()
    session["private_markers"] = ["Real Private Name"]
    add_failure(
        session,
        summary="Real Private Name appeared in the answer",
        synthetic=False,
    )
    path = write_session(tmp_path, session)
    session = load_feedback(path)
    report, candidates, _ = beta_report.build_report(
        [session], [], generated_at="2026-01-01T00:00:00+00:00"
    )
    output = tmp_path / "report"
    beta_report.write_report(
        report,
        candidates,
        output,
        markers=beta_report._all_markers([session]),
    )
    for artifact in output.rglob("*"):
        if artifact.is_file():
            assert "Real Private Name" not in artifact.read_text(
                encoding="utf-8"
            )


def test_min_frequency_defers_single_failures(
    beta_report, tmp_path: Path
) -> None:
    session = make_session()
    add_failure(session, occurrences=1)
    path = write_session(tmp_path, session)
    report, candidates, _ = beta_report.build_report(
        [load_feedback(path)], [], min_frequency=2
    )
    assert candidates == {}
    assert report["fix_list"][0]["coverage"] == "below-threshold"
    assert report["coverage_gaps"] == []


def test_cli_check_and_matrix_gate(beta_report, tmp_path: Path) -> None:
    session = make_session("claude-code", "small")
    write_session(tmp_path, session)
    assert beta_report.main([str(tmp_path), "--check"]) == 0
    assert (
        beta_report.main([str(tmp_path), "--check", "--require-matrix"]) == 2
    )


def test_eval_result_ingestion(beta_report, tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    summary = {
        "scenario_count": 2,
        "passed_count": 1,
        "failed_count": 1,
        "task_success_rate": 0.5,
        "negative_count": 0,
        "negative_passed_count": 0,
        "baseline_failure_count": 0,
        "totals": {"duration_ms": 1234.5},
        "usage": {"total_tokens": 42},
    }
    results = {
        "summary": summary,
        "runs": [
            {
                "scenario_id": "one",
                "negative": False,
                "passed": False,
                "trace": {
                    "backend": "fake",
                    "model_key": "scripted",
                    "duration_ms": 1000,
                },
                "score": {
                    "checks": [
                        {
                            "kind": "handle_discipline",
                            "passed": False,
                            "score": 0.0,
                            "evidence": {"unknown": ["bad-handle"]},
                        },
                        {
                            "kind": "tool_selected",
                            "passed": False,
                            "score": 0.0,
                            "evidence": {"forbidden_used": ["gramps_list"]},
                        },
                    ]
                },
            }
        ],
    }
    (run_dir / "summary.json").write_text(json.dumps(summary), encoding="utf-8")
    (run_dir / "results.json").write_text(json.dumps(results), encoding="utf-8")
    lane = beta_report.load_eval_result(run_dir)
    assert lane["task_success_rate"] == 0.5
    assert lane["invented_handles"] == 1
    assert lane["wrong_tool_calls"] == 1
    assert lane["usage"]["total_tokens"] == 42
    assert lane["latency_ms_total"] == 1234.5


def test_load_feedback_missing_file_raises() -> None:
    with pytest.raises(FeedbackError):
        load_feedback("/nonexistent/feedback.json")


def _marker_session(
    session_id: str,
    client: str,
    marker: str,
    summary: str,
    signature: str,
) -> dict:
    session = make_session(client, "small")
    session["session_id"] = session_id
    session["private_markers"] = [marker]
    session["tree"]["languages"] = [marker]
    session["tree"]["calendars"] = [marker]
    session["tree"]["privacy_needs"] = [marker]
    session["tree"]["media"]["layout"] = "relative"
    session["tasks"] = [
        {
            "id": "task-marker",
            "workflow": "evidence",
            "prompt": marker,
            "outcome": "failure",
            "metrics": {},
            "failure_ids": ["failure-marker"],
            "notes": marker,
        }
    ]
    session["failures"] = [
        {
            "id": "failure-marker",
            "task_id": "task-marker",
            "category": "citation-accuracy",
            "severity": "high",
            "summary": summary,
            "signature": signature,
            "occurrences": 1,
            "expected_sources": [marker],
            "suggested_checks": [marker],
            "synthetic": True,
            "synthetic_markers": [marker, "SAFE_DETECTION_MARKER"],
            "script": [
                {
                    "tool": "gramps_get_person_evidence",
                    "args": {"handle": marker},
                },
                {"final": marker},
            ],
        }
    ]
    return session


def test_redaction_covers_scripts_rubrics_sessions_and_clusters(
    beta_report, tmp_path: Path
) -> None:
    first = _marker_session(
        "beta-marker-a",
        "claude-code",
        "Real Private Name",
        "Shared summary",
        "shared-signature",
    )
    second = _marker_session(
        "beta-marker-b",
        "claude-desktop",
        "Other Secret",
        "Shared summary",
        "shared-signature",
    )
    sessions = [
        load_feedback(write_session(tmp_path, item))
        for item in (first, second)
    ]
    report, candidates, _ = beta_report.build_report(
        sessions, [], generated_at="2026-01-01T00:00:00+00:00"
    )
    output = tmp_path / "report"
    beta_report.write_report(
        report,
        candidates,
        output,
        markers=beta_report._all_markers(sessions),
    )

    for artifact in output.rglob("*"):
        if not artifact.is_file():
            continue
        text = artifact.read_text(encoding="utf-8")
        assert "Real Private Name" not in text, artifact
        assert "Other Secret" not in text, artifact

    candidate_files = list((output / "candidate-scenarios").glob("*.json"))
    assert len(candidate_files) == 1
    candidate = json.loads(candidate_files[0].read_text(encoding="utf-8"))
    assert candidate["private_markers"] == ["SAFE_DETECTION_MARKER"]
    assert candidate["script"][0]["args"]["handle"] == "[redacted]"
    assert candidate["script"][1]["final"] == "[redacted]"
    assert candidate["rubric"]["checks"][0]["source_titles"] == ["[redacted]"]
    assert report["sessions"][0]["languages"] == ["[redacted]"]
    assert report["coverage"]["languages"] == ["[redacted]", "[redacted]"]


@pytest.mark.parametrize("last_session_has_marker", [True, False])
def test_include_notes_preserves_artifact_wide_marker_union(
    beta_report, tmp_path: Path, last_session_has_marker: bool
) -> None:
    first = _marker_session(
        "beta-notes-a",
        "claude-code",
        "Real Private Name",
        "Shared summary",
        "notes-signature",
    )
    first["consent"]["quotes"] = True
    first["notes"] = "Real Private Name note"
    first["trust_undo"] = "Real Private Name undo"
    if last_session_has_marker:
        second = _marker_session(
            "beta-notes-b",
            "claude-desktop",
            "Other Secret",
            "Shared summary",
            "notes-signature",
        )
        second["consent"]["quotes"] = True
        second["notes"] = "Other Secret note"
        second["trust_undo"] = "Other Secret undo"
    else:
        second = make_session("claude-desktop", "small")
        second["session_id"] = "beta-notes-b"
        second["consent"]["quotes"] = True
        second["notes"] = "no declared markers"

    sessions = [
        load_feedback(write_session(tmp_path, item))
        for item in (first, second)
    ]
    report, candidates, _ = beta_report.build_report(
        sessions,
        [],
        include_notes=True,
        generated_at="2026-01-01T00:00:00+00:00",
    )
    serialized = json.dumps(report)
    assert "Real Private Name" not in serialized
    assert "Other Secret" not in serialized
    assert len(report["consented_notes"]) == 2
    for candidate in candidates.values():
        assert "Real Private Name" not in json.dumps(candidate)
        assert "Other Secret" not in json.dumps(candidate)


def test_serialized_artifact_gate_fails_on_surviving_marker(
    beta_report, tmp_path: Path
) -> None:
    session_dict = make_session()
    session_dict["private_markers"] = ["Real Private Name"]
    session = load_feedback(write_session(tmp_path, session_dict))
    report, candidates, _ = beta_report.build_report(
        [session], [], generated_at="2026-01-01T00:00:00+00:00"
    )
    report["scope"] = "Real Private Name"
    with pytest.raises(beta_report.BetaReportError):
        beta_report.write_report(
            report,
            candidates,
            tmp_path / "report",
            markers=beta_report._all_markers([session]),
        )


def test_placeholder_candidates_fail_fake_scripted_lane(
    beta_report, tmp_path: Path
) -> None:
    categories = [
        "task-failure",
        "wrong-tool",
        "invented-handle",
        "citation-accuracy",
        "write-safety",
        "privacy-leak",
        "latency",
        "token-cost",
        "confusing-tool",
        "missing-workflow",
        "trust-undo",
        "other",
    ]
    sessions = []
    for index, category in enumerate(categories):
        session = make_session()
        session["session_id"] = f"beta-placeholder-{index}"
        add_failure(
            session,
            id=f"failure-{index}",
            category=category,
            summary=f"{category} placeholder",
            signature=f"placeholder-{category}",
            synthetic=False,
        )
        sessions.append(load_feedback(write_session(tmp_path, session)))

    report, candidates, _ = beta_report.build_report(
        sessions, [], generated_at="2026-01-01T00:00:00+00:00"
    )
    assert len(candidates) == len(categories)
    assert all(
        beta_report.PLACEHOLDER_TAG in candidate["tags"]
        for candidate in candidates.values()
    )

    output = tmp_path / "report"
    beta_report.write_report(
        report,
        candidates,
        output,
        markers=beta_report._all_markers(sessions),
    )
    scenarios = [
        load_scenario(path)
        for path in sorted((output / "candidate-scenarios").glob("*.json"))
    ]
    assert len(scenarios) == len(categories)
    result = asyncio.run(
        run_suite(
            scenarios,
            backend="fake",
            adapter="scripted",
            output_dir=tmp_path / "placeholder-run",
        )
    )
    assert len(result.runs) == len(categories)
    for run in result.runs:
        assert run.passed is False, run.scenario.id
        placeholder = run.score.check("placeholder-not-promoted")
        assert placeholder is not None, run.scenario.id
        assert placeholder.passed is False, run.scenario.id


def test_unknown_existing_scenario_is_warning_and_gap(
    beta_report, tmp_path: Path
) -> None:
    session = make_session()
    add_failure(
        session,
        id="failure-typo",
        occurrences=3,
        existing_scenario="search-get-personn",
        synthetic=False,
    )
    loaded = load_feedback(write_session(tmp_path, session))
    report, candidates, _ = beta_report.build_report(
        [loaded], [], generated_at="2026-01-01T00:00:00+00:00"
    )
    assert len(candidates) == 1
    assert "unknown existing_scenario" in report["warnings"][0]
    entry = report["fix_list"][0]
    assert entry["coverage"] == "candidate"
    assert entry["existing_scenarios"] == []
    assert entry["unknown_existing_scenarios"] == ["search-get-personn"]
    assert report["coverage_gaps"][0]["candidate_scenario"]

    valid = make_session()
    add_failure(
        valid,
        id="failure-valid",
        existing_scenario="search-get-person",
        synthetic=False,
    )
    valid_loaded = load_feedback(write_session(tmp_path, valid))
    valid_report, valid_candidates, _ = beta_report.build_report(
        [valid_loaded], [], generated_at="2026-01-01T00:00:00+00:00"
    )
    assert valid_candidates == {}
    assert valid_report["fix_list"][0]["coverage"] == "existing"
    assert valid_report["coverage_gaps"] == []


def test_non_latin_summaries_and_signatures_do_not_collapse(
    beta_report, tmp_path: Path
) -> None:
    summaries = [
        ("beta-jp-1", "検索が失敗しました"),
        ("beta-jp-2", "取得が失敗しました"),
        ("beta-jp-3", "検索が失敗しました"),
        ("beta-zh", "搜索失败"),
        ("beta-he", "חיפוש נכשל"),
        ("beta-accent", "Café search failed"),
    ]
    sessions = []
    for index, (session_id, summary) in enumerate(summaries):
        session = make_session()
        session["session_id"] = session_id
        add_failure(
            session,
            id=f"failure-{index}",
            category="task-failure",
            summary=summary,
            signature=None,
            synthetic=False,
        )
        sessions.append(load_feedback(write_session(tmp_path, session)))
    clusters = beta_report.cluster_failures(sessions)
    assert len(clusters) == 5
    counts = sorted(cluster["occurrences"] for cluster in clusters)
    assert counts == [1, 1, 1, 1, 2]

    signature_sessions = []
    for index, signature in enumerate(
        ["検索失敗", "取得失敗", "検索失敗"]
    ):
        session = make_session()
        session["session_id"] = f"beta-signature-{index}"
        add_failure(
            session,
            id=f"signature-failure-{index}",
            category="task-failure",
            summary=f"summary {index}",
            signature=signature,
            synthetic=False,
        )
        signature_sessions.append(
            load_feedback(write_session(tmp_path, session))
        )
    signature_clusters = beta_report.cluster_failures(signature_sessions)
    assert len(signature_clusters) == 2
    assert {
        cluster["key"]: cluster["occurrences"]
        for cluster in signature_clusters
    } == {"signature:検索失敗": 2, "signature:取得失敗": 1}


def test_digit_distinct_signatures_do_not_collide(
    beta_report, tmp_path: Path
) -> None:
    signatures = [
        "failure-123",
        "failure-456",
        "issue-2026-01",
        "issue-2026-02",
        "failure-123",  # repeated equivalent signature must still merge
    ]
    sessions = []
    for index, signature in enumerate(signatures):
        session = make_session()
        session["session_id"] = f"beta-digits-{index}"
        add_failure(
            session,
            id=f"digit-failure-{index}",
            category="task-failure",
            summary="shared summary",
            signature=signature,
            synthetic=False,
        )
        sessions.append(load_feedback(write_session(tmp_path, session)))

    clusters = beta_report.cluster_failures(sessions)
    assert len(clusters) == 4
    counts = {
        cluster["key"]: cluster["occurrences"] for cluster in clusters
    }
    assert counts == {
        "signature:failure-123": 2,
        "signature:failure-456": 1,
        "signature:issue-2026-01": 1,
        "signature:issue-2026-02": 1,
    }


def test_matrix_gate_requires_documented_dimensions(
    beta_report, tmp_path: Path
) -> None:
    sessions = []
    for index, (client, size) in enumerate(
        [
            ("claude-code", "small"),
            ("claude-desktop", "medium"),
            ("hermes", "large"),
            ("generic", "very-large"),
        ]
    ):
        session = make_session(client, size)
        session["session_id"] = f"beta-narrow-{index}"
        session["tree"]["languages"] = ["en"]
        session["tree"]["calendars"] = ["Gregorian"]
        session["tree"]["media"]["layout"] = "none"
        session["tree"]["privacy_needs"] = ["no-private-data"]
        sessions.append(load_feedback(write_session(tmp_path, session)))

    report, _, _ = beta_report.build_report(
        sessions, [], generated_at="2026-01-01T00:00:00+00:00"
    )
    assert report["coverage"]["missing_clients"] == []
    assert report["coverage"]["missing_tree_sizes"] == []
    assert report["coverage"]["matrix_complete"] is False
    assert set(report["coverage"]["missing_dimensions"]) == {
        "languages",
        "calendars",
        "media_layouts",
        "privacy_needs",
    }
    assert (
        beta_report.main([str(tmp_path), "--check", "--require-matrix"]) == 2
    )


def test_schema_field_invariants_are_encoded() -> None:
    schema = feedback_json_schema()
    consent = schema["$defs"]["Consent"]
    assert consent["required"] == ["participate"]
    assert consent["properties"]["participate"]["const"] is True
    assert schema["properties"]["schema_version"]["const"] == 1
    assert "session_type" in schema["required"]
    assert "referential integrity" in schema["description"]


def test_schema_rejects_loader_rejected_consent_and_version(
    tmp_path: Path,
) -> None:
    jsonschema = pytest.importorskip("jsonschema")
    validator = jsonschema.Draft202012Validator(feedback_json_schema())

    consent_false = feedback_template()
    consent_false["consent"]["participate"] = False
    assert list(validator.iter_errors(consent_false))

    bad_version = feedback_template()
    bad_version["schema_version"] = 999
    assert list(validator.iter_errors(bad_version))

    missing_type = feedback_template()
    del missing_type["session_type"]
    assert list(validator.iter_errors(missing_type))

    # Referential integrity is intentionally loader-only; document that the
    # structural schema accepts it while the CLI remains authoritative.
    dangling = feedback_template()
    dangling["tasks"][0]["failure_ids"] = ["missing-failure"]
    assert list(validator.iter_errors(dangling)) == []
    path = tmp_path / "dangling.json"
    path.write_text(json.dumps(dangling), encoding="utf-8")
    assert validate_feedback(path)
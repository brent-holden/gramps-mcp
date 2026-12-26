"""Independent WS17 tests for the beta feedback kit and report generator.

These tests complement ``tests/evals/test_feedback.py``.  They focus on the
contract boundaries called out in the approved plan and the independent
review: schema/loader strictness, artifact-wide redaction, placeholder
candidate safety, existing-scenario validation, Unicode-aware clustering,
matrix gating, generated-scenario validity, and the local-only guarantee.
"""

from __future__ import annotations

import ast
import asyncio
import copy
import importlib.util
import json
import re
import socket
from pathlib import Path

import pytest

from evals.feedback import (
    SCHEMA_PATH,
    FeedbackSession,
    feedback_json_schema,
    feedback_paths,
    feedback_template,
    load_feedback,
    load_feedback_many,
    schema_text,
    validate_feedback,
)
from evals.runner import run_suite
from evals.scenarios import (
    Scenario,
    load_scenario,
    scenario_paths,
    validate_scenarios,
)

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "beta-report.py"
BETA_DOCS = ROOT / "docs" / "beta-program.md"
EVALS_README = ROOT / "evals" / "README.md"


def load_beta_report_module():
    spec = importlib.util.spec_from_file_location("beta_report_ws17", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def beta_report():
    return load_beta_report_module()


def make_session(
    client: str = "claude-code",
    size: str = "small",
    session_id: str | None = None,
) -> dict:
    session = copy.deepcopy(feedback_template())
    session["session_id"] = session_id or f"beta-{client}-{size}"
    session["client"]["name"] = client
    session["tree"]["size"] = size
    session["tree"]["label"] = f"synthetic-{size}"
    session["tasks"] = []
    session["failures"] = []
    return session


def add_failure(session: dict, **overrides) -> dict:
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
    return failure


def write_session(directory: Path, session: dict) -> Path:
    path = Path(directory) / f"{session['session_id']}.json"
    path.write_text(json.dumps(session), encoding="utf-8")
    return path


def load_session(directory: Path, session: dict) -> FeedbackSession:
    return load_feedback(write_session(directory, session))


def build_report(beta_report, sessions, **kwargs):
    return beta_report.build_report(
        sessions,
        [],
        generated_at="2026-01-01T00:00:00+00:00",
        **kwargs,
    )


def matrix_sessions(tmp_path: Path, **overrides) -> list[FeedbackSession]:
    options = {
        "clients": ("claude-code", "claude-desktop", "hermes", "generic"),
        "sizes": ("small", "medium", "large", "very-large"),
        "languages": ("en", "es"),
        "calendars": ("Gregorian", "Julian"),
        "layouts": ("none", "relative"),
        "privacy": ("no-private-data", "living-redaction"),
    }
    options.update(overrides)
    sessions = []
    for index, (client, size) in enumerate(
        zip(options["clients"], options["sizes"])
    ):
        session = make_session(client, size, session_id=f"beta-matrix-{index}")
        session["tree"]["languages"] = list(options["languages"])
        session["tree"]["calendars"] = list(options["calendars"])
        session["tree"]["media"]["layout"] = options["layouts"][
            index % len(options["layouts"])
        ]
        session["tree"]["privacy_needs"] = list(options["privacy"])
        sessions.append(load_session(tmp_path, session))
    return sessions


def marker_session(
    session_id: str,
    client: str,
    marker: str,
    *,
    signature: str,
    summary: str,
    safe_marker: str,
) -> dict:
    session = make_session(client, "small", session_id)
    session["private_markers"] = [marker]
    session["tree"]["languages"] = [marker, "en"]
    session["tree"]["calendars"] = [marker, "Gregorian"]
    session["tree"]["privacy_needs"] = [marker, "no-private-data"]
    session["tree"]["media"]["layout"] = "relative"
    session["consent"]["quotes"] = True
    session["notes"] = f"{marker} note"
    session["trust_undo"] = f"{marker} undo"
    session["tasks"] = [
        {
            "id": "task-marker",
            "workflow": "evidence",
            "prompt": f"Ask about {marker}",
            "outcome": "failure",
            "metrics": {},
            "failure_ids": ["failure-marker"],
            "notes": f"{marker} task note",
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
            "expected_sources": [marker, "Safe Source"],
            "suggested_checks": [marker, "evidence_sources"],
            "synthetic": True,
            "synthetic_markers": [marker, safe_marker],
            "script": [
                {
                    "tool": "gramps_get_person_evidence",
                    "args": {
                        "handle": marker,
                        "nested": {"value": marker},
                    },
                },
                {"final": f"Answer mentions {marker}"},
            ],
        }
    ]
    return session


# -- feedback schema and loader strictness ---------------------------------


def test_shipped_schema_matches_models_and_is_valid_draft_2020_12() -> None:
    jsonschema = pytest.importorskip("jsonschema")
    schema = feedback_json_schema()
    jsonschema.Draft202012Validator.check_schema(schema)

    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    assert SCHEMA_PATH.read_text(encoding="utf-8") == schema_text()
    assert schema["properties"]["schema_version"]["const"] == 1
    assert schema["$defs"]["Consent"]["properties"]["participate"]["const"] is True
    assert schema["$defs"]["Consent"]["required"] == ["participate"]
    assert "session_type" in schema["required"]
    assert schema["additionalProperties"] is False


def test_schema_and_loader_reject_consent_version_and_session_type(
    tmp_path: Path,
) -> None:
    jsonschema = pytest.importorskip("jsonschema")
    validator = jsonschema.Draft202012Validator(feedback_json_schema())

    consent_false = feedback_template()
    consent_false["consent"]["participate"] = False

    bad_version = feedback_template()
    bad_version["schema_version"] = 999

    missing_type = feedback_template()
    del missing_type["session_type"]

    bad_type = feedback_template()
    bad_type["session_type"] = "live"

    for index, document in enumerate(
        (consent_false, bad_version, missing_type, bad_type)
    ):
        assert list(validator.iter_errors(document)), index
        path = tmp_path / f"invalid-{index}.json"
        path.write_text(json.dumps(document), encoding="utf-8")
        assert validate_feedback(path), index


def test_loader_rejects_dangling_references_while_schema_is_structural(
    tmp_path: Path,
) -> None:
    jsonschema = pytest.importorskip("jsonschema")
    validator = jsonschema.Draft202012Validator(feedback_json_schema())

    task_ref = feedback_template()
    task_ref["tasks"][0]["failure_ids"] = ["missing-failure"]

    failure_ref = feedback_template()
    failure_ref["failures"] = [
        {"id": "failure-x", "task_id": "missing-task", "summary": "dangling"}
    ]

    for index, document in enumerate((task_ref, failure_ref)):
        # Referential integrity is deliberately loader-only; the generated
        # schema documents that split rather than pretending to enforce it.
        assert list(validator.iter_errors(document)) == [], index
        path = tmp_path / f"dangling-{index}.json"
        path.write_text(json.dumps(document), encoding="utf-8")
        assert validate_feedback(path), index

    extra = feedback_template()
    extra["surprise"] = True
    assert list(validator.iter_errors(extra))
    extra_path = tmp_path / "extra.json"
    extra_path.write_text(json.dumps(extra), encoding="utf-8")
    assert any("surprise" in error for error in validate_feedback(extra_path))

    duplicate = feedback_template()
    duplicate["tasks"].append(copy.deepcopy(duplicate["tasks"][0]))
    duplicate_path = tmp_path / "duplicate.json"
    duplicate_path.write_text(json.dumps(duplicate), encoding="utf-8")
    assert any(
        "duplicate task" in error for error in validate_feedback(duplicate_path)
    )


def test_feedback_directory_loading_skips_schema_and_collects_errors(
    tmp_path: Path,
) -> None:
    write_session(tmp_path, make_session())
    (tmp_path / "feedback-schema.json").write_text("{}", encoding="utf-8")
    bad = make_session(session_id="beta-bad")
    bad["consent"]["participate"] = False
    (tmp_path / "bad.json").write_text(json.dumps(bad), encoding="utf-8")

    paths = feedback_paths([tmp_path])
    assert [path.name for path in paths] == [
        "bad.json",
        "beta-claude-code-small.json",
    ]

    sessions, errors = load_feedback_many([tmp_path])
    assert len(sessions) == 1
    assert len(errors) == 1
    assert "bad.json" in errors[0]

    sessions, errors = load_feedback_many([tmp_path / "missing"])
    assert sessions == []
    assert errors and "cannot read feedback" in errors[0]

    sessions, errors = load_feedback_many([])
    assert sessions == []
    assert errors == ["no feedback files found"]


# -- artifact-wide redaction ------------------------------------------------


def test_redaction_is_artifact_wide_and_cross_session(
    beta_report, tmp_path: Path
) -> None:
    first = marker_session(
        "beta-marker-a",
        "claude-code",
        "Real Private Name",
        signature="shared-signature",
        summary="Real Private Name summary",
        safe_marker="SAFE_A",
    )
    second = marker_session(
        "beta-marker-b",
        "claude-desktop",
        "Other Secret",
        signature="shared-signature",
        summary="Other Secret summary",
        safe_marker="SAFE_B",
    )
    sessions = [
        load_session(tmp_path, first),
        load_session(tmp_path, second),
    ]
    report, candidates, metadata = build_report(beta_report, sessions)
    output = tmp_path / "report"
    beta_report.write_report(
        report,
        candidates,
        output,
        markers=beta_report._all_markers(sessions),
    )

    for artifact in output.rglob("*"):
        if artifact.is_file():
            text = artifact.read_text(encoding="utf-8")
            assert "Real Private Name" not in text, artifact
            assert "Other Secret" not in text, artifact

    assert len(candidates) == 1
    candidate = next(iter(candidates.values()))
    # Declared private markers are never candidate detection patterns, even
    # when a reporter mistakenly lists one in synthetic_markers.
    assert candidate["private_markers"] == ["SAFE_A"]
    assert candidate["script"][0]["args"]["handle"] == "[redacted]"
    assert candidate["script"][0]["args"]["nested"]["value"] == "[redacted]"
    assert candidate["script"][1]["final"] == "Answer mentions [redacted]"
    source_check = next(
        check
        for check in candidate["rubric"]["checks"]
        if check["kind"] == "evidence_sources"
    )
    assert source_check["source_titles"] == ["[redacted]", "Safe Source"]

    entry = report["fix_list"][0]
    assert entry["summary"] == "[redacted] summary"
    assert entry["suggested_checks"] == [
        "[redacted]",
        "evidence_sources",
        "[redacted]",
    ]
    assert entry["failure_ids"] == [
        "beta-marker-a/failure-marker",
        "beta-marker-b/failure-marker",
    ]

    assert report["sessions"][0]["languages"] == ["[redacted]", "en"]
    assert report["sessions"][0]["calendars"] == ["[redacted]", "Gregorian"]
    assert report["sessions"][0]["privacy_needs"] == [
        "[redacted]",
        "no-private-data",
    ]
    assert set(report["coverage"]["languages"]) == {"[redacted]", "en"}
    assert metadata[candidate["id"]]["summary"] == "[redacted] summary"


@pytest.mark.parametrize("last_session_has_marker", [True, False])
def test_include_notes_preserves_artifact_wide_marker_union(
    beta_report, tmp_path: Path, last_session_has_marker: bool
) -> None:
    """Regression test for the include_notes marker-shadowing defect.

    ``build_report`` reassigns the artifact-wide ``markers`` variable inside
    the quote-consented notes loop, so the final ``_redact_obj`` call uses
    only the last consenting session's markers.  Earlier sessions' markers
    (and every marker when the last session declares none) survive.
    """

    first = marker_session(
        "beta-marker-a",
        "claude-code",
        "Real Private Name",
        signature="shared-signature",
        summary="Real Private Name summary",
        safe_marker="SAFE_A",
    )
    if last_session_has_marker:
        second = marker_session(
            "beta-marker-b",
            "claude-desktop",
            "Other Secret",
            signature="shared-signature",
            summary="Other Secret summary",
            safe_marker="SAFE_B",
        )
    else:
        second = make_session("claude-desktop", "small", "beta-marker-b")
        second["consent"]["quotes"] = True
        second["notes"] = "no declared markers"
    sessions = [
        load_session(tmp_path, first),
        load_session(tmp_path, second),
    ]
    report, candidates, _ = build_report(
        beta_report, sessions, include_notes=True
    )
    serialized = json.dumps(report)
    assert "Real Private Name" not in serialized
    assert "Other Secret" not in serialized
    for candidate in candidates.values():
        assert "Real Private Name" not in json.dumps(candidate)
        assert "Other Secret" not in json.dumps(candidate)


def test_privacy_candidate_uses_only_safe_synthetic_markers(
    beta_report, tmp_path: Path
) -> None:
    session = make_session()
    session["private_markers"] = ["Real Private Name"]
    add_failure(
        session,
        id="failure-leak",
        category="privacy-leak",
        summary="Private name leaked",
        signature="privacy-leak-synthetic",
        synthetic=True,
        synthetic_markers=["Real Private Name", "SAFE_DETECTION_MARKER"],
        script=[
            {"tool": "gramps_search", "args": {"query": "synthetic"}},
            {"final": "No private data."},
        ],
    )
    loaded = load_session(tmp_path, session)
    _, candidates, _ = build_report(beta_report, [loaded])

    candidate = next(iter(candidates.values()))
    assert candidate["private_markers"] == ["SAFE_DETECTION_MARKER"]
    privacy_check = next(
        check
        for check in candidate["rubric"]["checks"]
        if check["kind"] == "privacy_no_leak"
    )
    assert privacy_check["markers"] == ["SAFE_DETECTION_MARKER"]
    assert "Real Private Name" not in json.dumps(candidate)


def test_write_report_leak_gate_blocks_report_candidate_and_key_injections(
    beta_report, tmp_path: Path
) -> None:
    session = make_session()
    session["private_markers"] = ["Leak Marker"]
    add_failure(
        session,
        id="failure-leak-gate",
        summary="clean summary",
        signature="clean-signature",
        synthetic=False,
    )
    loaded = load_session(tmp_path, session)
    report, candidates, _ = build_report(beta_report, [loaded])
    candidate_id = next(iter(candidates))

    report_injection = copy.deepcopy(report)
    report_injection["scope"] = "leak marker"  # case-insensitive match

    candidate_injection = copy.deepcopy(candidates)
    candidate_injection[candidate_id]["prompt"] = "Leak Marker"

    key_injection = copy.deepcopy(report)
    key_injection["nested"] = {"Leak Marker": "value"}

    for index, (bad_report, bad_candidates) in enumerate(
        (
            (report_injection, copy.deepcopy(candidates)),
            (copy.deepcopy(report), candidate_injection),
            (key_injection, copy.deepcopy(candidates)),
        )
    ):
        output = tmp_path / f"blocked-{index}"
        with pytest.raises(
            beta_report.BetaReportError, match="survived redaction"
        ):
            beta_report.write_report(
                bad_report,
                bad_candidates,
                output,
                markers=["Leak Marker"],
            )
        assert not (output / "beta-report.json").exists()
        assert not (output / "candidate-index.json").exists()


def test_write_report_removes_stale_candidate_files(
    beta_report, tmp_path: Path
) -> None:
    session = make_session()
    add_failure(
        session,
        id="failure-stale",
        summary="stale candidate",
        signature="stale-signature",
        synthetic=False,
    )
    loaded = load_session(tmp_path, session)
    report, candidates, _ = build_report(beta_report, [loaded])
    output = tmp_path / "report"
    beta_report.write_report(report, candidates, output, markers=[])
    assert len(list((output / "candidate-scenarios").glob("beta-*.json"))) == 1

    stale = output / "candidate-scenarios" / "beta-stale.json"
    stale.write_text("{}", encoding="utf-8")

    empty = load_session(tmp_path, make_session(session_id="beta-empty"))
    empty_report, empty_candidates, _ = build_report(beta_report, [empty])
    assert empty_candidates == {}
    beta_report.write_report(
        empty_report, empty_candidates, output, markers=[]
    )

    assert not stale.exists()
    assert list((output / "candidate-scenarios").glob("*.json")) == []


def test_notes_require_quote_consent_and_are_redacted(
    beta_report, tmp_path: Path
) -> None:
    no_quotes = make_session(session_id="beta-no-quotes")
    no_quotes["notes"] = "private note"
    no_quotes["private_markers"] = ["private note"]
    no_quotes["consent"]["quotes"] = False

    yes_quotes = make_session(session_id="beta-yes-quotes")
    yes_quotes["notes"] = "Real Private Name note"
    yes_quotes["trust_undo"] = "Real Private Name undo"
    yes_quotes["private_markers"] = ["Real Private Name"]
    yes_quotes["consent"]["quotes"] = True

    sessions = [
        load_session(tmp_path, no_quotes),
        load_session(tmp_path, yes_quotes),
    ]
    report, _, _ = build_report(beta_report, sessions, include_notes=True)
    assert report["consented_notes"] == [
        {
            "session_id": "beta-yes-quotes",
            "notes": "[redacted] note",
            "trust_undo": "[redacted] undo",
        }
    ]


# -- placeholder candidates and generated regressions ----------------------


def test_placeholder_candidates_fail_with_zero_tool_calls(
    beta_report, tmp_path: Path
) -> None:
    categories = ["task-failure", "privacy-leak", "write-safety"]
    sessions = []
    for index, category in enumerate(categories):
        session = make_session(session_id=f"beta-placeholder-{index}")
        add_failure(
            session,
            id=f"failure-{index}",
            category=category,
            summary=f"{category} placeholder",
            signature=f"placeholder-{category}",
            synthetic=False,
        )
        sessions.append(load_session(tmp_path, session))

    report, candidates, _ = build_report(beta_report, sessions)
    assert len(candidates) == len(categories)
    for candidate in candidates.values():
        assert beta_report.PLACEHOLDER_TAG in candidate["tags"]
        assert candidate["script"] == [
            {"final": beta_report.PLACEHOLDER_SENTINEL}
        ]
        check = next(
            item
            for item in candidate["rubric"]["checks"]
            if item["id"] == "placeholder-not-promoted"
        )
        assert check["kind"] == "final_not_contains"
        assert check["hard_fail"] is True
        assert check["values"] == [beta_report.PLACEHOLDER_SENTINEL]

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
        assert run.trace.tool_calls == [], run.scenario.id
        assert run.trace.final_text == beta_report.PLACEHOLDER_SENTINEL
        check = run.score.check("placeholder-not-promoted")
        assert check is not None, run.scenario.id
        assert check.passed is False, run.scenario.id


def test_non_synthetic_privacy_placeholder_requires_markers(
    beta_report, tmp_path: Path
) -> None:
    session = make_session()
    add_failure(
        session,
        id="failure-privacy-placeholder",
        category="privacy-leak",
        summary="private data appeared",
        signature="privacy-placeholder",
        synthetic=False,
    )
    loaded = load_session(tmp_path, session)
    _, candidates, _ = build_report(beta_report, [loaded])
    candidate = next(iter(candidates.values()))
    assert "needs-synthetic-markers" in candidate["tags"]
    assert beta_report.PLACEHOLDER_TAG in candidate["tags"]
    assert candidate["private_markers"] == []
    privacy_check = next(
        check
        for check in candidate["rubric"]["checks"]
        if check["kind"] == "privacy_no_leak"
    )
    assert privacy_check["markers"] == []


def test_synthetic_privacy_candidate_without_markers_is_vacuous_current_behavior(
    beta_report, tmp_path: Path
) -> None:
    """Review observation O1: synthetic privacy candidates need safe markers.

    A synthetic privacy-leak failure with a valid script but no
    ``synthetic_markers`` produces an empty ``privacy_no_leak`` check.  The
    fake/scripted lane passes it, so it is not real regression coverage until
    a reviewer supplies detection markers.
    """

    session = make_session()
    add_failure(
        session,
        id="failure-vacuous-privacy",
        category="privacy-leak",
        summary="synthetic privacy leak",
        signature="vacuous-privacy",
        synthetic=True,
        script=[
            {
                "tool": "gramps_search",
                "args": {"query": "Synthetic Person", "types": ["person"]},
            },
            {"final": "No private data."},
        ],
    )
    loaded = load_session(tmp_path, session)
    report, candidates, _ = build_report(beta_report, [loaded])
    candidate = next(iter(candidates.values()))
    privacy_check = next(
        check
        for check in candidate["rubric"]["checks"]
        if check["kind"] == "privacy_no_leak"
    )
    assert privacy_check["markers"] == []
    assert "needs-synthetic-markers" not in candidate["tags"]

    output = tmp_path / "report"
    beta_report.write_report(report, candidates, output, markers=[])
    scenario = load_scenario(
        output / "candidate-scenarios" / f"{candidate['id']}.json"
    )
    result = asyncio.run(
        run_suite(
            [scenario],
            backend="fake",
            adapter="scripted",
            output_dir=tmp_path / "vacuous-privacy-run",
        )
    )
    assert result.runs[0].passed is True
    assert result.runs[0].score.score == 1.0


def test_synthetic_candidate_is_valid_regression_and_passes_fake_lane(
    beta_report, tmp_path: Path
) -> None:
    session = make_session()
    add_failure(
        session,
        id="failure-synthetic",
        category="wrong-tool",
        summary="Synthetic wrong tool reproduction",
        signature="synthetic-wrong-tool",
        synthetic=True,
        expected_tools=["gramps_search"],
        wrong_tools=["gramps_list"],
        script=[
            {
                "tool": "gramps_search",
                "args": {"query": "Synthetic Person", "types": ["person"]},
            },
            {"final": "Found the synthetic person."},
        ],
    )
    loaded = load_session(tmp_path, session)
    report, candidates, metadata = build_report(beta_report, [loaded])
    assert len(candidates) == 1
    candidate_id = next(iter(candidates))
    assert metadata[candidate_id]["synthetic_script"] is True
    assert metadata[candidate_id]["needs_synthetic_script"] is False

    output = tmp_path / "report"
    beta_report.write_report(report, candidates, output, markers=[])
    assert validate_scenarios(output / "candidate-scenarios") == []
    scenario = load_scenario(
        output / "candidate-scenarios" / f"{candidate_id}.json"
    )
    assert scenario.id == candidate_id

    result = asyncio.run(
        run_suite(
            [scenario],
            backend="fake",
            adapter="scripted",
            output_dir=tmp_path / "synthetic-run",
        )
    )
    run = result.runs[0]
    assert run.passed is True
    assert run.score.score == 1.0
    assert run.trace.tool_names == ["gramps_search"]


# -- existing_scenario validation ------------------------------------------


def test_unknown_existing_scenario_warns_and_generates_candidate_and_gap(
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
    loaded = load_session(tmp_path, session)
    report, candidates, metadata = build_report(beta_report, [loaded])

    assert len(candidates) == 1
    assert any(
        "unknown existing_scenario" in warning
        and "search-get-personn" in warning
        for warning in report["warnings"]
    )
    entry = report["fix_list"][0]
    assert entry["coverage"] == "candidate"
    assert entry["existing_scenarios"] == []
    assert entry["unknown_existing_scenarios"] == ["search-get-personn"]
    assert entry["candidate_scenario"] in candidates
    assert metadata[entry["candidate_scenario"]]["existing_scenarios"] == []

    assert len(report["coverage_gaps"]) == 1
    gap = report["coverage_gaps"][0]
    assert gap["status"] == "candidate-pending-review"
    assert gap["candidate_scenario"] == entry["candidate_scenario"]


def test_known_existing_scenario_suppresses_candidate_and_gap(
    beta_report, tmp_path: Path
) -> None:
    session = make_session()
    add_failure(
        session,
        id="failure-known",
        occurrences=3,
        existing_scenario="search-get-person",
        synthetic=False,
    )
    loaded = load_session(tmp_path, session)
    report, candidates, _ = build_report(beta_report, [loaded])

    assert candidates == {}
    entry = report["fix_list"][0]
    assert entry["coverage"] == "existing"
    assert entry["existing_scenarios"] == ["search-get-person"]
    assert entry["unknown_existing_scenarios"] == []
    assert entry["candidate_scenario"] is None
    assert report["coverage_gaps"] == []
    assert report["warnings"] == []


def test_mixed_known_and_unknown_existing_scenarios_warns_but_uses_known(
    beta_report, tmp_path: Path
) -> None:
    session = make_session()
    add_failure(
        session,
        id="failure-known",
        signature="shared-existing",
        existing_scenario="search-get-person",
        synthetic=False,
    )
    add_failure(
        session,
        id="failure-unknown",
        signature="shared-existing",
        existing_scenario="bogus-scenario",
        synthetic=False,
    )
    loaded = load_session(tmp_path, session)
    report, candidates, _ = build_report(beta_report, [loaded])

    assert candidates == {}
    entry = report["fix_list"][0]
    assert entry["coverage"] == "existing"
    assert entry["existing_scenarios"] == ["search-get-person"]
    assert entry["unknown_existing_scenarios"] == ["bogus-scenario"]
    assert any("bogus-scenario" in warning for warning in report["warnings"])


def test_candidate_id_cannot_overwrite_existing_scenario(
    beta_report, monkeypatch, tmp_path: Path
) -> None:
    existing = Scenario(
        id="beta-collision",
        title="Existing scenario",
        suites=["full"],
        prompt="existing",
    )
    monkeypatch.setattr(
        beta_report, "load_scenarios", lambda *args, **kwargs: [existing]
    )
    session = make_session()
    add_failure(
        session,
        id="failure-collision",
        candidate_scenario="beta-collision",
        summary="collision",
        signature="collision-signature",
        synthetic=False,
    )
    loaded = load_session(tmp_path, session)
    report, candidates, _ = build_report(beta_report, [loaded])

    assert list(candidates) == ["beta-collision-2"]
    assert report["candidate_scenarios"][0]["id"] == "beta-collision-2"
    output = tmp_path / "report"
    beta_report.write_report(report, candidates, output, markers=[])
    assert (
        output / "candidate-scenarios" / "beta-collision-2.json"
    ).is_file()
    assert not (
        output / "candidate-scenarios" / "beta-collision.json"
    ).exists()


# -- Unicode-aware clustering ----------------------------------------------


def test_unicode_summary_clusters_stay_distinct_and_merge_equivalents(
    beta_report, tmp_path: Path
) -> None:
    cases = [
        ("beta-jp-1", "検索が失敗しました"),
        ("beta-jp-2", "検索が失敗しました"),
        ("beta-zh", "搜索失败"),
        ("beta-he", "חיפוש נכשל"),
        ("beta-accent-1", "Café search failed"),
        ("beta-accent-2", "CAFÉ SEARCH FAILED"),
    ]
    sessions = []
    for index, (session_id, summary) in enumerate(cases):
        session = make_session(session_id=session_id)
        add_failure(
            session,
            id=f"failure-{index}",
            category="task-failure",
            summary=summary,
            signature=None,
            synthetic=False,
        )
        sessions.append(load_session(tmp_path, session))

    clusters = beta_report.cluster_failures(sessions)
    assert len(clusters) == 4
    assert sorted(cluster["occurrences"] for cluster in clusters) == [1, 1, 2, 2]
    assert {cluster["key"] for cluster in clusters} == {
        "task-failure:検索が失敗しました",
        "task-failure:搜索失败",
        "task-failure:חיפוש נכשל",
        "task-failure:café search failed",
    }


def test_signature_clusters_preserve_digits_and_punctuation(
    beta_report, tmp_path: Path
) -> None:
    signatures = [
        "failure-123",
        "failure-456",
        "issue-2026-01",
        "issue-2026-02",
        "failure.123",
        "failure-123",
        "  FAILURE-123  ",
        "検索失敗",
        "取得失敗",
    ]
    sessions = []
    for index, signature in enumerate(signatures):
        session = make_session(session_id=f"beta-signature-{index}")
        add_failure(
            session,
            id=f"failure-{index}",
            category="task-failure",
            summary="shared summary",
            signature=signature,
            synthetic=False,
        )
        sessions.append(load_session(tmp_path, session))

    clusters = beta_report.cluster_failures(sessions)
    assert {
        cluster["key"]: cluster["occurrences"] for cluster in clusters
    } == {
        "signature:failure-123": 3,
        "signature:failure-456": 1,
        "signature:issue-2026-01": 1,
        "signature:issue-2026-02": 1,
        "signature:failure.123": 1,
        "signature:検索失敗": 1,
        "signature:取得失敗": 1,
    }


def test_summary_digit_normalization_merges_prose_numbers(
    beta_report, tmp_path: Path
) -> None:
    sessions = []
    for index, summary in enumerate(
        ("failure 123 happened", "failure 456 happened")
    ):
        session = make_session(session_id=f"beta-summary-digits-{index}")
        add_failure(
            session,
            id=f"failure-{index}",
            category="task-failure",
            summary=summary,
            signature=None,
            synthetic=False,
        )
        sessions.append(load_session(tmp_path, session))

    clusters = beta_report.cluster_failures(sessions)
    assert len(clusters) == 1
    assert clusters[0]["key"] == "task-failure:failure # happened"
    assert clusters[0]["occurrences"] == 2


# -- matrix gate ------------------------------------------------------------


def test_complete_matrix_passes_require_matrix_gate(
    beta_report, tmp_path: Path
) -> None:
    sessions = matrix_sessions(tmp_path)
    report, _, _ = build_report(beta_report, sessions)
    coverage = report["coverage"]
    assert coverage["matrix_complete"] is True
    assert coverage["missing_clients"] == []
    assert coverage["missing_tree_sizes"] == []
    assert coverage["missing_dimensions"] == []
    assert beta_report.main([str(tmp_path), "--check", "--require-matrix"]) == 0


@pytest.mark.parametrize(
    ("overrides", "expected_missing"),
    [
        ({"languages": ["en"]}, ["languages"]),
        ({"calendars": ["Gregorian"]}, ["calendars"]),
        ({"layouts": ["none"]}, ["media_layouts"]),
        ({"privacy": ["no-private-data"]}, ["privacy_needs"]),
    ],
)
def test_matrix_dimension_minimums_are_enforced(
    beta_report, tmp_path: Path, overrides: dict, expected_missing: list[str]
) -> None:
    sessions = matrix_sessions(tmp_path, **overrides)
    report, _, _ = build_report(beta_report, sessions)
    assert report["coverage"]["matrix_complete"] is False
    assert report["coverage"]["missing_dimensions"] == expected_missing
    assert beta_report.main([str(tmp_path), "--check", "--require-matrix"]) == 2


def test_matrix_requires_every_client_and_tree_size(
    beta_report, tmp_path: Path
) -> None:
    sessions = matrix_sessions(
        tmp_path,
        clients=("claude-code", "claude-desktop", "hermes"),
        sizes=("small", "medium", "large"),
    )
    report, _, _ = build_report(beta_report, sessions)
    coverage = report["coverage"]
    assert coverage["missing_clients"] == ["generic"]
    assert coverage["missing_tree_sizes"] == ["very-large"]
    assert coverage["matrix_complete"] is False
    assert beta_report.main([str(tmp_path), "--check", "--require-matrix"]) == 2


def test_unknown_media_layout_counts_toward_minimum_current_behavior(
    beta_report, tmp_path: Path
) -> None:
    # Review observation O2: ``unknown`` is currently a represented layout.
    # This test documents the behavior so a future tightening is deliberate.
    sessions = matrix_sessions(tmp_path, layouts=("none", "unknown"))
    report, _, _ = build_report(beta_report, sessions)
    assert report["coverage"]["media_layouts"] == ["none", "unknown"]
    assert report["coverage"]["matrix_complete"] is True


# -- generated artifacts, docs, and local-only guarantees ------------------


def test_report_outputs_are_valid_and_do_not_touch_scenario_tree(
    beta_report, tmp_path: Path
) -> None:
    before = set(scenario_paths())

    first = make_session("claude-code", "small", "beta-output-1")
    add_failure(
        first,
        id="failure-output-synthetic",
        category="wrong-tool",
        summary="synthetic wrong tool",
        signature="output-synthetic",
        synthetic=True,
        expected_tools=["gramps_search"],
        wrong_tools=["gramps_list"],
        suggested_checks=["tool_selected"],
        script=[
            {
                "tool": "gramps_search",
                "args": {"query": "Synthetic Person", "types": ["person"]},
            },
            {"final": "Found the synthetic person."},
        ],
    )
    second = make_session("claude-desktop", "medium", "beta-output-2")
    add_failure(
        second,
        id="failure-output-placeholder",
        category="invented-handle",
        summary="placeholder invented handle",
        signature="output-placeholder",
        synthetic=False,
    )
    sessions = [
        load_session(tmp_path, first),
        load_session(tmp_path, second),
    ]
    report, candidates, metadata = build_report(beta_report, sessions)
    output = tmp_path / "report"
    written = beta_report.write_report(
        report,
        candidates,
        output,
        markers=beta_report._all_markers(sessions),
    )

    assert set(written) == {
        "beta-report.json",
        "beta-report.md",
        "fix-list.json",
        "candidate-index.json",
        *(f"candidate-scenarios/{cid}.json" for cid in candidates),
    }
    assert validate_scenarios(output / "candidate-scenarios") == []

    index = json.loads(
        (output / "candidate-index.json").read_text(encoding="utf-8")
    )
    assert {item["id"] for item in index["candidates"]} == set(candidates)

    fix_list = json.loads(
        (output / "fix-list.json").read_text(encoding="utf-8")
    )
    assert fix_list["fixes"] == report["fix_list"]
    assert fix_list["coverage_gaps"] == report["coverage_gaps"]

    saved_report = json.loads(
        (output / "beta-report.json").read_text(encoding="utf-8")
    )
    assert saved_report["schema_version"] == 1
    markdown = (output / "beta-report.md").read_text(encoding="utf-8")
    assert "# Gramps MCP beta validation report" in markdown

    for candidate_id in candidates:
        assert candidate_id in markdown
        scenario = load_scenario(
            output / "candidate-scenarios" / f"{candidate_id}.json"
        )
        assert scenario.id == candidate_id
        assert metadata[candidate_id]["id"] == candidate_id

    assert set(scenario_paths()) == before


def test_beta_docs_include_valid_example_and_dry_run_results() -> None:
    text = BETA_DOCS.read_text(encoding="utf-8")
    assert "Local dry runs" in text
    assert "16/16 scenarios" in text
    assert "7/7 mutation scenarios" in text
    assert "13/13 eval scenarios" in text
    assert "does **not** recruit users" in text
    assert "live-model sessions" in text

    blocks = re.findall(r"```json\n(.*?)```", text, re.DOTALL)
    examples = [
        json.loads(block)
        for block in blocks
        if '"session_id": "beta-0001"' in block
    ]
    assert examples, "documented feedback example not found"
    session = FeedbackSession.model_validate(examples[0])
    assert session.session_type == "dry-run"
    assert session.consent.participate is True

    readme = EVALS_README.read_text(encoding="utf-8")
    assert "beta-report.py" in readme
    assert "feedback-schema.json" in readme
    assert "existing_scenario" in readme


def test_report_generation_and_cli_make_no_network_calls(
    beta_report, monkeypatch, tmp_path: Path
) -> None:
    session = make_session()
    add_failure(
        session,
        id="failure-offline",
        summary="offline",
        signature="offline-signature",
        synthetic=False,
    )
    write_session(tmp_path, session)

    def blocked(*args, **kwargs):
        raise AssertionError("network access attempted")

    monkeypatch.setattr(socket, "socket", blocked)
    monkeypatch.setattr(socket, "create_connection", blocked)
    monkeypatch.setattr(socket, "getaddrinfo", blocked)

    loaded = load_feedback(tmp_path / f"{session['session_id']}.json")
    report, candidates, _ = build_report(beta_report, [loaded])
    beta_report.write_report(
        report, candidates, tmp_path / "direct-report", markers=[]
    )
    assert (
        beta_report.main(
            [str(tmp_path), "--output-dir", str(tmp_path / "cli-report")]
        )
        == 0
    )
    assert (tmp_path / "cli-report" / "beta-report.json").is_file()


def test_feedback_and_report_sources_have_no_network_or_live_model_imports() -> None:
    forbidden = {
        "anthropic",
        "httpx",
        "openai",
        "requests",
        "smtplib",
        "socket",
        "urllib.request",
    }
    for path in (ROOT / "evals" / "feedback.py", SCRIPT):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module)
        assert not (imported & forbidden), (path, imported & forbidden)


def test_candidate_errors_are_reported_without_losing_report(
    beta_report, monkeypatch, tmp_path: Path
) -> None:
    session = make_session()
    add_failure(
        session,
        id="failure-error",
        occurrences=2,
        summary="candidate failure",
        signature="candidate-error",
        synthetic=False,
    )
    write_session(tmp_path, session)
    loaded = load_feedback(tmp_path / f"{session['session_id']}.json")

    def fail(*args, **kwargs):
        raise ValueError("cannot build candidate")

    monkeypatch.setattr(beta_report, "build_candidate_scenario", fail)
    report, candidates, _ = build_report(beta_report, [loaded])
    assert candidates == {}
    assert report["candidate_errors"] == [
        "signature:candidate-error: cannot build candidate"
    ]
    assert report["fix_list"][0]["coverage"] == "gap"
    assert report["coverage_gaps"][0]["status"] == "needs-candidate"
    assert beta_report.main([str(tmp_path), "--check"]) == 1
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from gramps_mcp.compatibility import (
    mcp_sdk_summary,
    schema_versions,
    version_summary,
    version_tuple,
)
from gramps_mcp.config import Settings
from gramps_mcp.telemetry import (
    emit_background_task,
    emit_privacy_block,
    emit_write_outcome,
)
from gramps_mcp.write_journal import (
    TreeIdentity,
    WriteBatch,
    WriteJournalStore,
    new_batch_id,
    record_batch_outcome,
)
from gramps_mcp.write_safety import BatchRecorder

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).parent / "fixtures"


class Recorder:
    def __init__(self) -> None:
        self.privacy: list[tuple[Any, ...]] = []
        self.writes: list[tuple[Any, ...]] = []
        self.background: list[tuple[Any, ...]] = []

    def record_privacy_block(self, *args: Any) -> None:
        self.privacy.append(args)

    def record_write_outcome(self, *args: Any) -> None:
        self.writes.append(args)

    def record_background_task(self, *args: Any) -> None:
        self.background.append(args)


def test_emit_helpers_use_available_recorder_methods() -> None:
    recorder = Recorder()
    emit_privacy_block(recorder, "gramps_get", "strict", "records_omitted")
    emit_write_outcome(
        recorder,
        "gramps_create_person",
        "ok",
        source="direct",
    )
    emit_background_task(recorder, "monitor.poll", "ok", 0.25)
    assert recorder.privacy == [
        ("gramps_get", "strict", "records_omitted")
    ]
    assert recorder.writes == [
        ("gramps_create_person", "ok", "direct", None)
    ]
    assert recorder.background == [("monitor.poll", "ok", 0.25)]


def test_journal_outcome_preserves_terminal_status() -> None:
    recorder = Recorder()
    ctx = SimpleNamespace(
        request_context=SimpleNamespace(
            lifespan_context={"telemetry": recorder}
        )
    )
    batch = SimpleNamespace(tool="gramps_apply_diff", status="failed")
    record_batch_outcome(ctx, batch)
    assert recorder.writes == [
        ("gramps_apply_diff", "failed", "journal", None)
    ]


def test_otel_metric_names_and_attributes_when_sdk_available() -> None:
    pytest.importorskip("opentelemetry.sdk")
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader

    from gramps_mcp.telemetry import OTelTelemetry

    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    telemetry = OTelTelemetry(None, provider.get_meter("test"))
    telemetry.record_privacy_block("gramps_get", "strict", "policy")
    telemetry.record_write_outcome(
        "gramps_create_person",
        "error",
        source="direct",
        error_type="ToolError",
    )
    telemetry.record_background_task("monitor.poll", "ok", 0.5)

    metrics: dict[str, set[str]] = {}
    metrics_data = reader.get_metrics_data()
    assert metrics_data is not None
    for resource_metrics in metrics_data.resource_metrics:
        for scope_metrics in resource_metrics.scope_metrics:
            for metric in scope_metrics.metrics:
                attributes: set[str] = set()
                for point in metric.data.data_points:
                    point_attributes = point.attributes
                    if point_attributes is not None:
                        attributes.update(point_attributes.keys())
                metrics[metric.name] = attributes
    assert {
        "gramps_mcp.privacy.blocks",
        "gramps_mcp.write.outcomes",
        "gramps_mcp.background.tasks",
        "gramps_mcp.background.duration",
    } <= set(metrics)
    assert "mcp.tool.name" in metrics["gramps_mcp.privacy.blocks"]
    assert "privacy.mode" in metrics["gramps_mcp.privacy.blocks"]
    assert "privacy.reason" in metrics["gramps_mcp.privacy.blocks"]
    assert "mcp.tool.outcome" in metrics["gramps_mcp.write.outcomes"]
    assert "write.source" in metrics["gramps_mcp.write.outcomes"]
    assert "error.type" in metrics["gramps_mcp.write.outcomes"]
    assert "background.task" in metrics["gramps_mcp.background.tasks"]
    assert "background.outcome" in metrics["gramps_mcp.background.tasks"]


def test_dashboard_json_covers_ws8_panels() -> None:
    path = ROOT / "deploy" / "dashboards" / "gramps-mcp-overview.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["title"] == "Gramps MCP Overview"
    titles = {panel["title"] for panel in payload["panels"]}
    assert {
        "Tool latency (p50 / p95)",
        "Errors",
        "Cache hit ratio",
        "Privacy blocks",
        "Write outcomes",
        "Background tasks",
    } <= titles
    assert {
        "gramps_mcp.privacy.blocks",
        "gramps_mcp.write.outcomes",
        "gramps_mcp.background.tasks",
        "gramps_mcp.background.duration",
    } <= set(payload["gramps_mcp"]["otel_metrics"])
    cache_panel = next(
        panel for panel in payload["panels"] if panel["title"] == "Cache hit ratio"
    )
    assert 'event=~"hit|miss"' in cache_panel["targets"][0]["expr"]


def _budget_result(http_requests: int) -> dict[str, Any]:
    return {
        "run_identity": {"profile": "ci"},
        "scenarios": [
            {
                "scenario": "evidence",
                "budget": {"max_http_requests": 1},
                "metrics": {
                    "http_requests": http_requests,
                    "duplicate_requests": 5,
                },
                "extra": {},
            }
        ],
    }


def test_performance_budget_gate_pass_fail_and_absent_fields(
    tmp_path: Path,
) -> None:
    script = ROOT / "scripts" / "check-performance-budgets.py"
    passing = tmp_path / "pass.json"
    passing.write_text(json.dumps(_budget_result(1)), encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(script), str(passing), "--json"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(result.stdout)["ok"] is True

    failing = tmp_path / "fail.json"
    failing.write_text(json.dumps(_budget_result(2)), encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(script), str(failing), "--json"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert json.loads(result.stdout)["ok"] is False


def test_inert_automation_and_dr_script() -> None:
    dependabot = ROOT / ".github" / "dependabot.yml.disabled"
    security = ROOT / ".github" / "workflows" / "security.yml.disabled"
    benchmarks = ROOT / ".github" / "workflows" / "benchmarks.yml.disabled"
    for path in (dependabot, security, benchmarks):
        assert path.is_file(), path
    for path in (security, benchmarks):
        text = path.read_text(encoding="utf-8")
        assert "workflow_dispatch" in text
        assert not any(
            line.lstrip().startswith("schedule:")
            for line in text.splitlines()
        )
    result = subprocess.run(
        ["bash", "-n", str(ROOT / "scripts" / "dr-drill.sh")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_upgrade_matrix_matches_live_compatibility() -> None:
    matrix = json.loads(
        (FIXTURES / "upgrade-matrix.json").read_text(encoding="utf-8")
    )
    assert schema_versions() == matrix["stores"]
    api = version_summary()
    assert api["minimum"] == matrix["gramps_api"]["minimum"]
    assert api["tested"] == matrix["gramps_api"]["tested"]
    assert api["latest_tested"] == matrix["gramps_api"]["latest_tested"]
    sdk = mcp_sdk_summary()
    assert sdk["minimum"] == matrix["mcp_sdk"]["minimum"]
    assert sdk["requirement"] == matrix["mcp_sdk"]["requirement"]
    assert sdk["tested"] == matrix["mcp_sdk"]["tested"]


def test_audit_tools_are_admin_registration_gated(monkeypatch) -> None:
    from gramps_mcp.server import build_server

    monkeypatch.setenv("GRAMPS_MCP_CONFIG", "/tmp/missing-gramps-mcp.env")
    monkeypatch.setenv("GRAMPS_API_URL", "http://gramps.test")
    monkeypatch.setenv("GRAMPS_USERNAME", "tester")
    monkeypatch.setenv("GRAMPS_PASSWORD", "secret")
    without_admin = {
        tool.name
        for tool in anyio.run(
            build_server(
                enable_writes=False,
                enable_admin=False,
                toolsets=frozenset({"all"}),
                serving=False,
            ).list_tools
        )
    }
    with_admin = {
        tool.name
        for tool in anyio.run(
            build_server(
                enable_writes=False,
                enable_admin=True,
                toolsets=frozenset({"all"}),
                serving=False,
            ).list_tools
        )
    }
    assert "gramps_audit_search" not in without_admin
    assert "gramps_audit_export" not in without_admin
    assert {"gramps_audit_search", "gramps_audit_export"} <= with_admin


def test_privacy_guard_emits_block_metric_only_when_blocked() -> None:
    from gramps_mcp.privacy import PrivacyPolicy
    from gramps_mcp.privacy_mode import ServerPrivacy, privacy_guard

    async def gramps_download_backup(ctx: Any, backup_id: str = "b1") -> Any:
        return {"backup_id": backup_id}

    recorder = Recorder()
    ctx = SimpleNamespace(
        request_context=SimpleNamespace(
            lifespan_context={"telemetry": recorder}
        )
    )
    blocked = ServerPrivacy(
        mode="redact",
        policy=PrivacyPolicy(living="exclude_all"),
    )
    with pytest.raises(ToolError):
        asyncio.run(
            privacy_guard(gramps_download_backup, server=blocked)(ctx)
        )
    assert len(recorder.privacy) == 1
    tool, mode, reason = recorder.privacy[0]
    assert (tool, mode) == ("gramps_download_backup", "redact")
    assert reason

    allowed_recorder = Recorder()
    allowed_ctx = SimpleNamespace(
        request_context=SimpleNamespace(
            lifespan_context={"telemetry": allowed_recorder}
        )
    )
    permissive = ServerPrivacy(
        mode="redact",
        policy=PrivacyPolicy(
            include_private=True,
            living="include_all",
        ),
    )
    result = asyncio.run(
        privacy_guard(gramps_download_backup, server=permissive)(allowed_ctx)
    )
    assert result["backup_id"] == "b1"
    assert allowed_recorder.privacy == []


def test_direct_write_metrics_emit_and_skip_when_journaled(
    monkeypatch,
) -> None:
    from gramps_mcp import writes as writes_module

    recorder = Recorder()
    ctx = SimpleNamespace(
        request_context=SimpleNamespace(
            lifespan_context={"telemetry": recorder}
        )
    )
    wrap = writes_module._direct_write_metrics("gramps_create_person")

    async def created(ctx: Any) -> Any:
        return {"operation": "created"}

    async def dry_run(ctx: Any) -> Any:
        return {"dry_run": True}

    async def conflict(ctx: Any) -> Any:
        return {"conflict": True}

    async def partial(ctx: Any) -> Any:
        return {"status": "partial"}

    async def failed(ctx: Any) -> Any:
        raise ValueError("boom")

    assert asyncio.run(wrap(created)(ctx)) == {"operation": "created"}
    assert recorder.writes[-1] == (
        "gramps_create_person",
        "ok",
        "direct",
        None,
    )
    asyncio.run(wrap(dry_run)(ctx))
    assert recorder.writes[-1][1] == "dry_run"
    asyncio.run(wrap(conflict)(ctx))
    assert recorder.writes[-1][1] == "conflict"
    asyncio.run(wrap(partial)(ctx))
    assert recorder.writes[-1][1] == "partial"
    with pytest.raises(ValueError, match="boom"):
        asyncio.run(wrap(failed)(ctx))
    assert recorder.writes[-1] == (
        "gramps_create_person",
        "error",
        "direct",
        "ValueError",
    )

    before = len(recorder.writes)
    monkeypatch.setattr(writes_module, "current_recorder", lambda: object())
    asyncio.run(wrap(created)(ctx))
    assert len(recorder.writes) == before


def test_journal_outcome_statuses_and_finalize_emission(
    tmp_path: Path,
) -> None:
    recorder = Recorder()
    ctx = SimpleNamespace(
        request_context=SimpleNamespace(
            lifespan_context={"telemetry": recorder}
        )
    )
    for status in (
        "applied",
        "failed",
        "partial",
        "needs_reconciliation",
        "conflict",
    ):
        recorder.writes.clear()
        batch = SimpleNamespace(tool="gramps_apply_diff", status=status)
        record_batch_outcome(ctx, batch)
        assert recorder.writes == [
            ("gramps_apply_diff", status, "journal", None)
        ]

    store = WriteJournalStore(tmp_path / "journal")
    tree = TreeIdentity(
        api_url="http://gramps.test",
        account_id="tester",
        tree_id="tree1",
        tree_identity_verified=True,
    )
    batch = store.create_batch(
        WriteBatch(
            id=new_batch_id(),
            tool="gramps_create_note",
            origin="direct",
            tree=tree,
        )
    )
    recorder.writes.clear()
    journal = BatchRecorder(store, batch.id, ctx=ctx)
    journal.finalize("applied", result={"ok": True})
    assert recorder.writes == [
        ("gramps_create_note", "applied", "journal", None)
    ]


def test_monitor_poll_loop_emits_background_metrics(monkeypatch) -> None:
    from gramps_mcp.monitoring import ChangeMonitor

    recorder = Recorder()
    settings = SimpleNamespace(monitor_poll_interval=0)
    store = SimpleNamespace(list_subscriptions=lambda: [])
    gramps = SimpleNamespace(telemetry=recorder)
    monitor = ChangeMonitor(
        gramps=gramps,
        settings=settings,
        store=store,
    )

    async def ok() -> dict[str, Any]:
        return {"subscriptions": []}

    monkeypatch.setattr(monitor, "poll_once", ok)
    asyncio.run(monitor._poll_loop())
    assert len(recorder.background) == 1
    task, outcome, duration = recorder.background[0]
    assert (task, outcome) == ("monitor.poll", "ok")
    assert isinstance(duration, float) and duration >= 0

    recorder.background.clear()

    async def failed() -> dict[str, Any]:
        raise RuntimeError("boom")

    monkeypatch.setattr(monitor, "poll_once", failed)
    asyncio.run(monitor._poll_loop())
    assert len(recorder.background) == 1
    task, outcome, _duration = recorder.background[0]
    assert (task, outcome) == ("monitor.poll", "error")


def test_dashboard_json_is_well_formed_and_uses_ws8_metrics() -> None:
    path = ROOT / "deploy" / "dashboards" / "gramps-mcp-overview.json"
    payload = json.loads(path.read_text(encoding="utf-8"))

    assert isinstance(payload["schemaVersion"], int)
    assert payload["uid"]
    panel_ids = [panel["id"] for panel in payload["panels"]]
    assert len(panel_ids) == len(set(panel_ids))

    expressions: list[str] = []
    for panel in payload["panels"]:
        assert panel["type"]
        assert panel["targets"]
        for target in panel["targets"]:
            assert isinstance(target["expr"], str)
            assert target["expr"].strip()
            expressions.append(target["expr"])
    joined = "\n".join(expressions)
    for metric in (
        "gramps_mcp.privacy.blocks",
        "gramps_mcp.write.outcomes",
        "gramps_mcp.background.tasks",
        "gramps_mcp.background.duration",
    ):
        assert metric.replace(".", "_") in joined


def test_upgrade_matrix_fixture_is_complete_and_consistent() -> None:
    matrix = json.loads(
        (FIXTURES / "upgrade-matrix.json").read_text(encoding="utf-8")
    )
    assert matrix["schema"] == "gramps-mcp.upgrade-matrix/v1"

    live = schema_versions()
    assert set(matrix["stores"]) == set(live)
    assert all(
        type(value) is int and value >= 1
        for value in matrix["stores"].values()
    )

    tested_api = matrix["gramps_api"]["tested"]
    assert tested_api == sorted(tested_api, key=version_tuple)
    assert version_tuple(matrix["gramps_api"]["minimum"]) <= version_tuple(
        tested_api[0]
    )
    assert version_tuple(
        matrix["gramps_api"]["latest_tested"]
    ) == version_tuple(tested_api[-1])

    sdk = mcp_sdk_summary()
    assert sdk["requirement"] == matrix["mcp_sdk"]["requirement"]
    assert sdk["installed"] is not None
    assert sdk["status"] in {"tested", "newer"}
    assert version_tuple(sdk["installed"]) >= version_tuple(
        matrix["mcp_sdk"]["minimum"]
    )
    assert version_tuple(sdk["installed"]) < (3,)


def test_store_schema_versions_match_upgrade_fixture(
    tmp_path: Path,
) -> None:
    from gramps_mcp.collaboration_store import (
        COLLABORATION_SCHEMA_VERSION,
        CollaborationStore,
    )
    from gramps_mcp.identity import TenantId, UserId

    matrix = json.loads(
        (FIXTURES / "upgrade-matrix.json").read_text(encoding="utf-8")
    )
    settings = Settings(
        api_url="http://gramps.test",
        username="u",
        password="p",
        data_dir=tmp_path / "data",
    )
    store = CollaborationStore(
        settings, TenantId("http://gramps.test", "tree1")
    )
    store.initialize(UserId("https://idp.example.com", "alice"))
    with store._read() as connection:
        version = int(
            connection.execute("PRAGMA user_version").fetchone()[0]
        )
    assert version == matrix["stores"]["collaboration"]
    assert version == COLLABORATION_SCHEMA_VERSION

    journal = WriteJournalStore(tmp_path / "journal")
    tree = TreeIdentity(
        api_url="http://gramps.test",
        account_id="tester",
        tree_id="tree1",
        tree_identity_verified=True,
    )
    batch = journal.create_batch(
        WriteBatch(
            id=new_batch_id(),
            tool="gramps_create_note",
            origin="direct",
            tree=tree,
        )
    )
    assert journal.load_batch(batch.id).schema_version == matrix["stores"][
        "journal"
    ]


def test_performance_budget_gate_opt_in_latency_and_memory(
    tmp_path: Path,
) -> None:
    script = ROOT / "scripts" / "check-performance-budgets.py"
    payload = {
        "run_identity": {"profile": "ci"},
        "scenarios": [
            {
                "scenario": "evidence",
                "budget": {
                    "max_http_requests": 10,
                    "max_p95_ms": 100.0,
                    "max_rss_mb": 32.0,
                },
                "metrics": {
                    "http_requests": 1,
                    "latency_p95_ms": 250.0,
                    "peak_rss_delta_mb": 64.0,
                },
                "extra": {},
            }
        ],
    }
    results = tmp_path / "results.json"
    results.write_text(json.dumps(payload), encoding="utf-8")

    def run(*extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(script), str(results), "--json", *extra],
            capture_output=True,
            text=True,
            check=False,
        )

    default = run()
    assert default.returncode == 0, default.stdout + default.stderr
    assert json.loads(default.stdout)["ok"] is True

    latency = run("--include-latency")
    assert latency.returncode == 1
    latency_summary = json.loads(latency.stdout)
    assert latency_summary["ok"] is False
    assert any(
        "latency_p95_ms" in violation
        for failure in latency_summary["failures"]
        for violation in failure["violations"]
    )

    memory = run("--include-memory")
    assert memory.returncode == 1
    memory_summary = json.loads(memory.stdout)
    assert memory_summary["ok"] is False
    assert any(
        "peak_rss_delta_mb" in violation
        for failure in memory_summary["failures"]
        for violation in failure["violations"]
    )


def test_operational_budgets_cover_ws8_scenarios() -> None:
    from benchmarks.budgets import (
        OPERATIONAL_BUDGETS,
        operational_budget_names,
    )

    assert set(OPERATIONAL_BUDGETS) == {
        "audit-search",
        "audit-export",
        "dr-restore",
    }
    assert OPERATIONAL_BUDGETS["audit-search"].max_http_requests == 0
    assert OPERATIONAL_BUDGETS["audit-export"].max_http_requests == 0
    assert OPERATIONAL_BUDGETS["dr-restore"].max_p95_ms == 15 * 60 * 1000.0
    assert operational_budget_names() == tuple(sorted(OPERATIONAL_BUDGETS))


def test_inert_automation_has_no_active_schedule_triggers() -> None:
    active_paths = (
        ROOT / ".github" / "dependabot.yml",
        ROOT / ".github" / "workflows" / "security.yml",
        ROOT / ".github" / "workflows" / "benchmarks.yml",
    )
    for path in active_paths:
        assert not path.exists(), f"{path} would be active in GitHub"

    for name in ("security.yml.disabled", "benchmarks.yml.disabled"):
        path = ROOT / ".github" / "workflows" / name
        text = path.read_text(encoding="utf-8")
        assert "workflow_dispatch:" in text
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            assert not stripped.startswith("schedule:")
            assert not stripped.startswith("cron:")
            assert not stripped.startswith("push:")
            assert not stripped.startswith("pull_request:")

    dependabot = ROOT / ".github" / "dependabot.yml.disabled"
    text = dependabot.read_text(encoding="utf-8")
    assert "version: 2" in text
    assert "package-ecosystem:" in text


def test_dr_drill_script_has_required_phases() -> None:
    script = ROOT / "scripts" / "dr-drill.sh"
    text = script.read_text(encoding="utf-8")
    assert text.startswith("#!")
    assert "set -euo pipefail" in text
    for token in (
        "backup",
        "restore",
        "rpo_seconds",
        "rto_seconds",
        "gramps-mcp.dr-drill/v1",
    ):
        assert token in text
    result = subprocess.run(
        ["bash", "-n", str(script)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
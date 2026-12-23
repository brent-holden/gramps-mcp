from __future__ import annotations

import os

import pytest
from hypothesis import HealthCheck, settings

settings.register_profile(
    "ci",
    max_examples=50,
    derandomize=True,
    deadline=2_000,
    suppress_health_check=[HealthCheck.too_slow],
)
settings.register_profile(
    "nightly",
    max_examples=1_000,
    derandomize=False,
    deadline=None,
)
settings.register_profile(
    "dev",
    max_examples=100,
    derandomize=False,
    deadline=1_000,
    suppress_health_check=[HealthCheck.too_slow],
)
settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "dev"))

_CLEARED_ENV = (
    "GRAMPS_MCP_PROFILE",
    "GRAMPS_MCP_CACHE_MAX_ENTRIES",
    "GRAMPS_MCP_CACHE_MAX_ENTRY_BYTES",
    "GRAMPS_MCP_CACHE_MAX_BYTES",
    "GRAMPS_MCP_MAX_CONCURRENCY",
    "GRAMPS_MCP_BATCH_MAX_ITEMS",
    "GRAMPS_MCP_HTTP_INTROSPECTION_URL",
    "GRAMPS_MCP_HTTP_INTROSPECTION_CLIENT_ID",
    "GRAMPS_MCP_HTTP_INTROSPECTION_CLIENT_SECRET",
    "GRAMPS_MCP_HTTP_INTROSPECTION_AUTH_METHOD",
    "GRAMPS_MCP_HTTP_INTROSPECTION_CACHE_TTL",
    "GRAMPS_MCP_HTTP_INTROSPECTION_TIMEOUT",
    "GRAMPS_MCP_HTTP_TOKEN",
    "GRAMPS_MCP_HTTP_ISSUER_URL",
    "GRAMPS_MCP_HTTP_RESOURCE_URL",
    "GRAMPS_MCP_HTTP_REQUIRED_SCOPES",
    "GRAMPS_MCP_HTTP_VALIDATE_TOKEN_RESOURCE",
    "GRAMPS_MCP_OTEL_ENABLED",
    "GRAMPS_MCP_OTEL_SERVICE_NAME",
    "GRAMPS_MCP_DIFF_DIR",
    "GRAMPS_MCP_DIFF_MAX_BYTES",
    "GRAMPS_MCP_DIFF_MAX_RECORDS",
    "GRAMPS_MCP_DIFF_MAX_CHANGES",
    "GRAMPS_MCP_DIFF_MAX_SESSIONS",
    "GRAMPS_MCP_DIFF_MAX_APPLY_CHANGES",
    "GRAMPS_MCP_DIFF_RETENTION_DAYS",
    "GRAMPS_MCP_DIFF_FUZZY_THRESHOLD",
    "GRAMPS_MCP_DIFF_AUTO_MATCH_THRESHOLD",
    "GRAMPS_MCP_DIFF_MATCH_MARGIN",
    "GRAMPS_MCP_DIFF_MAX_CANDIDATES",
    "GRAMPS_MCP_DIFF_DELETION_MIN_MATCH_RATIO",
    "GRAMPS_MCP_DIFF_ALLOWED_PROFILES",
    "GRAMPS_MCP_DIFF_ALLOW_DELETIONS",
    "GRAMPS_MCP_DIFF_ACTOR",
    "GRAMPS_MCP_IMPORT_ROOT",
    "GRAMPS_MCP_TOOLSETS",
    "GRAMPS_MCP_CLIENT_PROFILE",
    "GRAMPS_MCP_ENABLE_WRITES",
    "GRAMPS_MCP_ENABLE_ADMIN",
    "GRAMPS_MCP_WRITE_JOURNAL",
    "GRAMPS_MCP_JOURNAL_DIR",
    "GRAMPS_MCP_JOURNAL_MAX_BATCHES",
    "GRAMPS_MCP_JOURNAL_RETENTION_DAYS",
    "GRAMPS_MCP_JOURNAL_MAX_BATCH_BYTES",
    "GRAMPS_MCP_JOURNAL_MAX_SNAPSHOT_BYTES",
    "GRAMPS_MCP_JOURNAL_MAX_OPERATIONS",
    "GRAMPS_MCP_JOURNAL_SNAPSHOT_MODE",
    "GRAMPS_MCP_JOURNAL_CAPTURE_TRANSACTIONS",
    "GRAMPS_MCP_JOURNAL_IDEMPOTENCY_DAYS",
    "GRAMPS_MCP_WRITE_AUTO_BACKUP",
    "GRAMPS_MCP_WRITE_AUTO_BACKUP_BEST_EFFORT",
    "GRAMPS_MCP_WRITE_AUTO_BACKUP_TIMEOUT",
    "GRAMPS_MCP_PRIVACY_MODE",
    "GRAMPS_MCP_PRIVACY_INCLUDE_PRIVATE",
    "GRAMPS_MCP_PRIVACY_LIVING",
    "GRAMPS_MCP_PRIVACY_YEARS_AFTER_DEATH",
    "GRAMPS_MCP_PRIVACY_TOOL_MODES",
    "GRAMPS_MCP_PRIVACY_MAX_LOOKUPS",
    "GRAMPS_MCP_PRIVACY_TIMEOUT",
    "GRAMPS_MCP_PRIVACY_AUDIT_LOG",
    "CLAUDECODE",
)


@pytest.fixture(autouse=True)
def _hermetic_operations_env(monkeypatch, tmp_path):
    """Keep host profiles, caches, auth, and telemetry out of unit tests."""

    if os.environ.get("GRAMPS_MCP_LIVE_TESTS") == "1":
        yield
        return
    monkeypatch.setenv(
        "GRAMPS_MCP_PROFILES_FILE", str(tmp_path / "missing-profiles.json")
    )
    monkeypatch.setenv("GRAMPS_MCP_CACHE_TTL", "0")
    for name in _CLEARED_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(
        "GRAMPS_MCP_JOURNAL_DIR", str(tmp_path / "journal")
    )
    monkeypatch.setenv("GRAMPS_MCP_WRITE_JOURNAL", "true")
    monkeypatch.setenv("GRAMPS_MCP_WRITE_AUTO_BACKUP", "off")
    yield
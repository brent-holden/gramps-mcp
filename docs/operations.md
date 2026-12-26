# Operations

This guide covers the local operational surface of Gramps MCP: telemetry,
metrics, dashboards, audit-log access, background tasks, and the inert
automation templates. Hosted dashboards, alert destinations, and enabling
CI schedules are explicit external steps.

## Telemetry

Telemetry is disabled by default and uses a no-op sink. Enable the optional
OpenTelemetry SDK and OTLP/HTTP exporters with:

```bash
pip install 'gramps-web-mcp[otel]'
export GRAMPS_MCP_OTEL_ENABLED=true
export GRAMPS_MCP_OTEL_SERVICE_NAME=gramps-mcp
# Standard OTEL_EXPORTER_OTLP_* variables configure the collector endpoint.
```

The server records only low-cardinality metadata. Attribute names containing
`token`, `secret`, `password`, `authorization`, `cookie`, `query`, `params`,
`arguments`, `body`, `content`, `headers`, or `statement` are dropped before
export.

### Metric catalog

| OTel metric | Type | Meaning |
|---|---|---|
| `gramps_mcp.tool.calls` | counter | MCP tool invocations (`mcp.tool.name`, `mcp.tool.outcome`, `error.type`) |
| `gramps_mcp.tool.duration` | histogram (s) | MCP tool latency |
| `gramps_mcp.http.requests` | counter | Gramps Web requests (`http.request.method`, `http.response.status_class`) |
| `gramps_mcp.http.duration` | histogram (s) | Gramps Web request latency |
| `gramps_mcp.cache.events` | counter | Response cache events (`event=hit|miss|stale|...`) |
| `gramps_mcp.privacy.blocks` | counter | Privacy denials (`mcp.tool.name`, `privacy.mode`, `privacy.reason`) |
| `gramps_mcp.write.outcomes` | counter | Write outcomes (`mcp.tool.name`, `mcp.tool.outcome`, `write.source`) |
| `gramps_mcp.background.tasks` | counter | Background executions (`background.task`, `background.outcome`) |
| `gramps_mcp.background.duration` | histogram (s) | Background execution latency |

`write.source` is `direct` for direct write tools (including dry-run and
journaling-disabled mode) or `journal` for terminal journal batches. Journal
outcomes include `applied`, `partial`, `failed`, and
`needs_reconciliation`.

### Dashboard

`deploy/dashboards/gramps-mcp-overview.json` is a Grafana dashboard covering
latency, errors, cache hit ratio, privacy blocks, write outcomes, and
background tasks. Import it into a Grafana instance connected to a
Prometheus-compatible store that receives the OTLP metrics. Panel queries use
the Prometheus OTLP translation (for example
`gramps_mcp_tool_duration_seconds_bucket`); the exact OTel names are recorded
in the dashboard's `gramps_mcp.otel_metrics` field. Adjust metric names if
your collector uses a different translation.

## Audit-log access

Two read-only tools expose the audit log:

- `gramps_audit_search` — bounded search (default 100, maximum 500 events).
- `gramps_audit_export` — bounded redacted JSONL export (default/maximum
  1,000 events and 1 MiB).

Both are registered only when `GRAMPS_MCP_ENABLE_ADMIN=true`; that variable is
a **tool-registration gate only**. Runtime authorization is independent of
OAuth scopes:

| Identity mode | Who may read | Scope |
|---|---|---|
| `local` | The single local principal when `GRAMPS_MCP_ENABLE_ADMIN=true` | Only the configured local `GRAMPS_MCP_AUDIT_LOG` |
| `per-user` / `service` | Collaboration `owner` | Every user's audit log in the tenant |
| `per-user` / `service` | Collaboration `reviewer` | Only the caller's own entries |
| `per-user` / `service` | `viewer`, `commenter`, non-members, uninitialized workspaces | Denied |

Multi-user audit access requires the shared SQLite collaboration role store.
`per-user` mode selects it by default; `service` mode must set
`GRAMPS_MCP_COLLABORATION_BACKEND=sqlite` explicitly (its default is the
private `file` backend, which has no role store and therefore denies audit
access).

`audit:read` and `audit:read:all` are derived from the WS7 role store
(`reviewer` receives `audit:read`; `owner` receives both). There is no tenant
parameter: cross-tenant queries are impossible by construction, even with
`GRAMPS_MCP_ENABLE_ADMIN=true`. Results are streamed with line/byte bounds,
redacted through a field allowlist, and never include raw payloads or tokens.
Audit logging itself remains opt-in via `GRAMPS_MCP_AUDIT_LOG`.

Reads start at the current tail, so recent events remain reachable in large
logs. Owner file enumeration is paginated rather than silently capped:
`file_offset` (zero-based) and `file_limit` (maximum 100) select a page, and
`user` selects one 16-hex user scope directly. Responses include
`files_total`, `files_scanned`, `next_file_offset`, `files_truncated`,
`user_scopes`, and an overall `truncated` flag. A `truncated` response means
older events, additional files, or overlong lines remain outside the bounded
scan; use the next file offset or a narrower user/time filter to continue.

## Background tasks

The local lifespan starts the client-pool reaper, the optional change monitor,
and (in multi-user mode) the monitor supervisor. Monitor poll and webhook
delivery loops emit `gramps_mcp.background.tasks` and
`gramps_mcp.background.duration`; monitor/supervisor startup outcomes are
emitted by the server lifespan. Background tasks are best-effort and never
change write or polling behavior.

## Inert automation

The following files are intentionally **inert** because of their `.disabled`
suffix. GitHub does not read them, and no schedule is active:

- `.github/dependabot.yml.disabled`
- `.github/workflows/security.yml.disabled`
- `.github/workflows/benchmarks.yml.disabled`

Activation is an explicit, user-approved external step:

```bash
git mv .github/dependabot.yml.disabled .github/dependabot.yml
git mv .github/workflows/security.yml.disabled .github/workflows/security.yml
git mv .github/workflows/benchmarks.yml.disabled .github/workflows/benchmarks.yml
```

The security template runs pip-audit, OSV-Scanner, and Trivy (filesystem and
optional image) on `workflow_dispatch` only. The benchmark template runs the
scale harness and `scripts/check-performance-budgets.py` on
`workflow_dispatch` only. Add a `schedule` only after reviewing the cost and
alert routing. Hosted dashboards, alert destinations, and branch-protection
changes are outside this repository's local automation.

## Performance budget gate

`scripts/check-performance-budgets.py` reads a benchmark result file and
checks the deterministic request/count budgets. Latency and memory budgets
are opt-in because shared CI runners are noisy:

```bash
python -m benchmarks --profile ci --output results.json
python scripts/check-performance-budgets.py results.json
python scripts/check-performance-budgets.py results.json \
  --include-latency --include-memory --json
```

The script exits non-zero on violations and can require a profile or specific
scenarios with `--profile` and `--require-scenarios`.

## Beta validation reports

The WS17 [beta validation program](beta-program.md) is local and inert: it
does not recruit users, contact participants, or call live models. Operators can
validate the feedback kit and produce a local report without changing the
runtime server:

```bash
python -m evals.feedback validate feedback/
python -m evals.feedback schema --check
python scripts/beta-report.py feedback/ \
  --eval-results evals/results/<run> \
  --output-dir /tmp/beta-report
```

The report aggregates existing `results.json` / `summary.json` metrics with
structured feedback, ranks failures by severity and frequency, and writes
`beta-report.json`, `beta-report.md`, `fix-list.json`, `candidate-index.json`,
and inert `candidate-scenarios/*.json`. Use `--require-matrix` to fail when a
required client, tree-size bucket, or minimum language/calendar/media/privacy
dimension is missing, and `--check` to validate inputs without writing
artifacts.

Feedback requires literal participation consent, an explicit `session_type`,
and pseudonymous participant/tree IDs. Declared private markers are redacted
from every generated artifact using the union of all sessions' markers, and
the generator refuses to write output if a marker survives serialization;
free-text notes are excluded unless `--include-notes` is set and quote consent
is present. Keep feedback and reports in access-controlled local storage and
do not share them externally without the matching consent. Candidate
scenarios are not eval coverage until reviewed, filled with synthetic steps,
copied into `evals/scenarios/`, validated, and baselined. Placeholder
candidates carry a hard-fail check, so they fail the fake/scripted lane until
the `TODO` is replaced.

Recruitment, real-tree sessions, live-model budget, and publication of the
final beta report remain external, authorization-gated steps.
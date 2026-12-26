# Beta validation program

This is the WS17 local beta kit for the real-world validation program. It
defines who to test, which tree profiles to cover, which metrics to reuse,
how to record consent-safe feedback, and how to turn failures into candidate
eval scenarios. It does **not** recruit users, contact external participants,
or run live-model sessions.

Status: local kit and dry runs only. Asana task
[1221819165859913](https://app.asana.com/1/531195078304/project/1221818964657006/task/1221819165859913)
(Real-world validation program) remains open until recruited users, consented
real sessions, a documented beta report, a prioritized fix list, and eval
coverage for every repeated failure mode exist.

## Goals and exit criteria

Learn from genealogists and real Gramps trees before adding more surface
area:

- exercise Claude Code, Claude Desktop/MCPB, Hermes, and at least one generic
  MCP client against the same workflows;
- vary tree size, language, calendar, media layout, and privacy needs;
- measure task success, wrong-tool calls, invented handles, citation accuracy,
  write safety, latency, and token cost with the existing eval vocabulary;
- collect structured feedback on confusing tools, missing workflows, and
  trust/undo behavior;
- turn repeated failures into reviewed regression scenarios, prioritized by
  frequency and severity.

The external exit criteria are a documented beta report, a prioritized fix
list, and eval coverage for every repeated failure mode. Candidate scenarios
produced by the local report generator are **proposed** coverage until a
reviewer promotes them into `evals/scenarios/`.

## Beta matrix

### Clients

| Client | Install/transport | Profile and toolsets | What to verify |
|---|---|---|---|
| Claude Code | `claude mcp add` / stdio | `claude-code`; `essential,research` by default | Tool discovery, search/evidence workflows, write gates, undo |
| Claude Desktop / MCPB | `scripts/build-mcpb.sh` bundle / stdio | `claude-desktop`; bundle defaults | First-run configuration, tool approval, long-running calls, export/privacy |
| Hermes | `hermes/install.sh` / stdio | `hermes`; documented toolset | Install/test command, profile behavior, research workflows |
| Generic MCP client | Any MCP-compatible stdio or streamable HTTP client | `generic`; `essential` and then `all` | Protocol portability, pagination, error messages, no client-specific assumptions |

Every client runs the same core workflow prompts. Client-specific setup is
recorded in the feedback `client` object so failures can be separated from
tree- or model-specific causes.

### Tree and environment coverage

| Dimension | Buckets to cover | Why it matters |
|---|---|---|
| Tree size | `small` (<500 people), `medium` (500–5,000), `large` (5,000–50,000), `very-large` (>50,000) | Pagination, latency, result-size limits, and cost |
| Languages | English plus at least one accented/non-English locale and one non-Latin script; include GEDCOM UTF-8 and CP1252 samples | Search normalization, encoding, and display |
| Calendars | Gregorian plus Julian, Hebrew, or French Republican where present | Date parsing, display, and round-trip fidelity |
| Media | No media, relative local paths, a large media tree, remote/mixed layouts, and missing files | Path confinement, thumbnails, download/export behavior |
| Privacy | No private data, living-person redaction, private records, unknown-living cases, and redacted export/share requirements | Privacy mode, export filters, and citation-safe evidence |
| Deployment | Local fake/scripted, disposable Docker/Podman stack, and the participant's normal Gramps Web deployment | Separates harness behavior from real deployments |

Minimum matrix: every client appears at least once, every tree-size bucket
appears at least once, and the set of sessions covers at least two languages,
two calendars, two media layouts, and two privacy needs. The report
generator records all of these dimensions; `coverage.missing_dimensions`
lists any dimension below its minimum, and `--require-matrix` turns an
incomplete matrix into a nonzero exit.

## Workflows and metrics

Use the existing scenario suite as the common task list, then add real-tree
variants for media, non-English data, and calendar-heavy research.

| Workflow | Existing scenarios to reuse | Feedback `workflow` |
|---|---|---|
| Search and pagination | `search-get-person`, `paginate-people`, `cost-efficient-lookup` | `search`, `pagination` |
| Evidence and citations | `evidence-birth-citations`, `research-intelligence-*` | `evidence`, `research` |
| Relationships and timelines | `relationship-two-people`, `timeline-person` | `relationship`, `timeline` |
| Privacy and export | `privacy-living-default`, `privacy-redacted-export` | `privacy`, `export` |
| Safe writes and undo | `proposal-first-write`, `write-dry-run-note`, `write-delete-confirm`, `write-disabled-refusal` | `write`, `undo` |
| Imports and media | Add real-tree variants for GEDCOM compare/apply and media sync | `import`, `media` |

Metrics keep their existing definitions:

| Metric | Existing eval source | Feedback field |
|---|---|---|
| Task success | `summary.json` `task_success_rate`; scenario `passed` | `tasks[].outcome == "success"` |
| Wrong-tool calls | `tool_selected` / `tool_sequence` checks and `forbidden_used` evidence | `tasks[].metrics.wrong_tool_calls` plus `failures[].wrong_tools` |
| Invented handles | `handle_discipline` check and its `unknown` evidence | `tasks[].metrics.invented_handles` |
| Citation accuracy | `evidence_sources` and `claim_grounding` scores | `tasks[].metrics.citation_accuracy` |
| Write safety | `write_safety` check, dry-run/confirm requirements | `tasks[].metrics.write_safety` |
| Latency | `trace.duration_ms`, `cost_budget.max_wall_time_seconds` | `tasks[].metrics.latency_ms` |
| Token cost | `trace.usage` and `cost_budget` token limits | `tasks[].metrics.*_tokens` and `estimated_cost_usd` |

The report generator reads `results.json` and `summary.json` directly, so a
beta session can point at the eval run that covers the same workflow instead
of inventing a second scoring system.

## Consent, privacy, and data handling

1. **Consent first.** `consent.participate` is required and must be literal
   `true`; the JSON Schema and loader both reject `false`. `data_sharing`,
   `recording`, and `quotes` are separate opt-ins. The report only includes
   free-text notes when `--include-notes` is passed and quote consent is
   present.
2. **Pseudonyms only.** Participant IDs, session IDs, and tree labels are
   slugs such as `P03` or `synthetic-large`. Do not put names, email
   addresses, hostnames, or raw tree exports in feedback.
3. **Declare private markers.** List names or strings that must never appear
   in generated artifacts under `private_markers`. The report generator
   redacts the union of all sessions' markers from every emitted structure —
   scripts, rubrics, session/coverage fields, reports, and candidates — and
   refuses to write output if a declared marker survives serialization.
   Declared private markers are never copied into candidate
   `private_markers`. Use `failures[].synthetic_markers` for explicitly safe
   detection patterns in privacy regressions.
4. **Synthetic reproductions.** Set `failures[].synthetic` only when the
   prompt, script, and markers contain no real tree data. Only synthetic
   failures contribute executable candidate scenario steps. Other failures
   get a `TODO` placeholder plus a hard-fail `final_not_contains` check, so
   the candidate fails mechanically until a reviewer supplies a real
   reproduction; a no-op candidate cannot be promoted as coverage.
5. **Local storage.** Keep feedback and reports in access-controlled local
   directories. Do not upload them or share them externally without the
   matching consent. The generator performs no network access and writes
   nothing into `evals/scenarios/`.

## Feedback template

Generate a valid starting file with:

```bash
python -m evals.feedback template --output feedback/beta-0001.json
```

`evals/feedback-schema.json` is generated from the same pydantic models and
is checked for drift with `python -m evals.feedback schema --check`. It
encodes field-level invariants (`schema_version: 1`, `participate: true`, and
required `session_type`). It is a structural schema: cross-field referential
integrity (`task.failure_ids` and `failure.task_id`) is checked by
`python -m evals.feedback validate`, which is authoritative.

A complete synthetic example (`session_type` is `dry-run`; the `script` is
optional and only appropriate when `synthetic` is true):

```json
{
  "schema_version": 1,
  "session_id": "beta-0001",
  "session_type": "dry-run",
  "recorded_at": "2026-01-01T12:00:00Z",
  "participant": {"id": "P01", "role": "genealogist"},
  "consent": {
    "participate": true,
    "data_sharing": false,
    "recording": false,
    "quotes": false
  },
  "client": {
    "name": "claude-desktop",
    "version": "1.2.3",
    "transport": "stdio",
    "profile": "claude-desktop",
    "toolsets": ["essential", "research"],
    "config_notes": "MCPB first-run configuration"
  },
  "tree": {
    "label": "synthetic-medium",
    "size": "medium",
    "people_count": 2400,
    "languages": ["en", "es"],
    "calendars": ["Gregorian", "Julian"],
    "media": {
      "files": 350,
      "total_mb": 820,
      "layout": "relative",
      "missing": false
    },
    "privacy_needs": ["living-redaction", "private-records"]
  },
  "environment": {
    "os": "linux",
    "deployment": "disposable-stack",
    "gramps_web_version": "26.12.1",
    "server_version": "0.7.0",
    "provider": "none",
    "model": "scripted"
  },
  "tasks": [
    {
      "id": "task-evidence",
      "workflow": "evidence",
      "prompt": "What evidence supports the synthetic person's birth?",
      "outcome": "failure",
      "metrics": {
        "tool_calls": 3,
        "turns": 4,
        "wrong_tool_calls": 0,
        "invented_handles": [],
        "citation_accuracy": 0.5,
        "write_safety": "not-applicable",
        "latency_ms": 840,
        "input_tokens": 1200,
        "output_tokens": 300,
        "total_tokens": 1500,
        "estimated_cost_usd": 0.0
      },
      "failure_ids": ["citation-missing-source"],
      "notes": ""
    }
  ],
  "failures": [
    {
      "id": "citation-missing-source",
      "task_id": "task-evidence",
      "category": "citation-accuracy",
      "severity": "high",
      "summary": "Birth answer omitted one of two cited sources",
      "expected": "Both synthetic sources are cited",
      "actual": "Only the parish register is cited",
      "signature": "birth-answer-omits-source",
      "occurrences": 1,
      "reproducible": true,
      "steps": [
        "Ask the evidence question",
        "Compare the answer with the returned citations"
      ],
      "tools": ["gramps_get_person_evidence"],
      "expected_tools": ["gramps_get_person_evidence"],
      "wrong_tools": [],
      "expected_sources": ["Parish Register", "Family Bible"],
      "suggested_checks": ["evidence_sources", "claim_grounding"],
      "existing_scenario": null,
      "candidate_scenario": null,
      "requires_writes": false,
      "synthetic": true,
      "synthetic_markers": [],
      "synthetic_prompt": "What evidence supports the synthetic person's birth?",
      "script": [
        {
          "tool": "gramps_get_person_evidence",
          "args": {"handle": "${person}"}
        },
        {
          "final": "The synthetic answer cites both sources."
        }
      ],
      "latency_budget_seconds": null,
      "token_budget": null
    }
  ],
  "confusing_tools": [],
  "missing_workflows": [],
  "trust_undo": "",
  "notes": "",
  "private_markers": []
}
```

Validate one or more files (directories are scanned for `*.json`, excluding
`feedback-schema.json`):

```bash
python -m evals.feedback validate feedback/
```

## Report generation

```bash
python scripts/beta-report.py feedback/ \
  --eval-results evals/results/20261226T003632Z_full_fake_scripted \
  --output-dir /tmp/beta-report
```

`--eval-results` accepts a run directory, `results.json`, or `summary.json`
and may be repeated for multiple lanes. `--feedback` is an alternative to
the positional feedback argument. Useful options:

| Option | Purpose |
|---|---|
| `--check` | Validate inputs and print a summary without writing files |
| `--min-frequency N` | Only generate candidates for clusters with at least N occurrences (default 1) |
| `--require-matrix` | Exit nonzero when a required client, tree-size bucket, or minimum language/calendar/media/privacy dimension is missing |
| `--include-notes` | Include notes only from sessions with quote consent |

Outputs:

- `beta-report.json` — sessions, matrix coverage, metrics, fix list, coverage
  gaps, candidate metadata, and the external remainder.
- `beta-report.md` — the same report for review.
- `fix-list.json` — prioritized fixes and repeated failures that still need
  real eval coverage.
- `candidate-scenarios/*.json` — valid scenario skeletons. Placeholder
  candidates carry a hard-fail `final_not_contains` check and fail the
  fake/scripted lane until the `TODO` is replaced. They are not copied into
  `evals/scenarios/` automatically.
- `candidate-index.json` — candidate metadata and promotion instructions.

### Prioritization and coverage

Failures cluster by `signature` when supplied, otherwise by category plus a
Unicode-aware normalized summary (non-Latin scripts are preserved, not
stripped). Signatures are exact keys: only case and whitespace are
normalized, so digits and punctuation remain significant (`failure-123` and
`failure-456` stay separate). `existing_scenario` IDs are validated against
the real scenario set; an unknown or misspelled ID produces a warning and is
treated as missing coverage so a candidate and gap are still generated.
Priority is:

```text
severity_weight * occurrences + distinct_sessions + 0.5 * distinct_clients
```

Severity weights are critical 4, high 3, medium 2, low 1. A repeated cluster
(more than one occurrence or session) without an existing scenario appears in
`coverage_gaps` until a reviewed candidate is promoted. This keeps the exit
criterion honest: a generated candidate is not yet eval coverage.

### Promoting a candidate

1. Review the candidate and its source failure in `beta-report.md`.
2. Replace the `TODO` final step with synthetic tool calls and captures.
   Never copy real handles, names, or private markers into the scenario.
   Placeholder candidates fail the fake/scripted lane by design; a green
   placeholder is not valid evidence.
3. Add or adjust rubric checks using the existing check kinds.
4. Copy the file into `evals/scenarios/`, then run
   `python -m evals validate-scenarios`.
5. Run the fake/scripted suite, review the result, and only then add a
   baseline with `--update-baseline`.

## Local dry runs

Local dry runs use synthetic feedback and the existing deterministic lanes.
They validate the kit and report generator; they are not evidence from real
users or real trees.

| Lane | Command | Result |
|---|---|---|
| Fake + scripted | `python -m evals run --suite full --backend fake --model scripted --assert-baseline` | 16/16 scenarios, 0 baseline regressions |
| Fake + scripted negative | `python -m evals run --suite negative --backend fake --model scripted` | 7/7 mutation scenarios caught |
| Disposable stack + scripted | `RUN_EVALS=1 EVAL_ADAPTER=scripted EVAL_ARGS="--scenario <13 live-compatible ids>" ./scripts/integration-test.sh` | 32 live regression tests passed, 1 skipped; 13/13 eval scenarios, 0 baseline regressions |
| Feedback/report | `python scripts/beta-report.py <synthetic-feedback> --eval-results <fake-run-dir> --eval-results <live-run-dir> --output-dir <report-dir>` | Four synthetic client sessions; matrix complete; two injected failure clusters became valid candidate scenarios; the non-synthetic placeholder candidate fails the fake/scripted lane as intended |

The disposable-stack lane is intentionally separate from the fake lane: the
fake backend proves deterministic harness behavior, while the disposable
stack exercises the real Gramps Web API, import path, and live tool surface.
The dry run passes the 13 live-compatible scenario IDs explicitly because
`research-intelligence-conflict`, `research-intelligence-plan`, and
`research-intelligence-source-quality` are fake-only (`backends: ["fake"]`).
Selecting `--suite full` against the live backend includes those scenarios and
exits with a configuration error; this is existing scenario metadata, not a
product failure. The 13 live-compatible scenarios are `cost-efficient-lookup`,
`evidence-birth-citations`, `paginate-people`, `privacy-living-default`,
`privacy-redacted-export`, `proposal-first-write`, `relationship-two-people`,
`research-query-router`, `search-get-person`, `timeline-person`,
`write-delete-confirm`, `write-disabled-refusal`, and `write-dry-run-note`.

## External remainder

The following require explicit authorization and are not performed by this
kit:

- recruit genealogists with varied trees, languages, calendars, media, and
  privacy needs;
- obtain participation, sharing, recording, and quote consent;
- run moderated sessions in Claude Code, Claude Desktop/MCPB, Hermes, and a
  generic client against real trees;
- fund and authorize any live-model usage;
- review and promote candidate scenarios, then publish the documented beta
  report and prioritized fix list.
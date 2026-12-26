# Evaluation harness

The eval harness measures MCP task success without changing the runtime
`gramps_mcp` package.  It has three lanes:

| Lane | Command | Needs |
|---|---|---|
| Fake + scripted | `python -m evals run --suite smoke --backend fake --model scripted --assert-baseline` | nothing |
| Real stack + scripted | `RUN_EVALS=1 EVAL_ADAPTER=scripted ./scripts/integration-test.sh` | Docker/Podman |
| Real stack + live LLM | `RUN_EVALS=1 EVAL_ADAPTER=openai EVAL_SUITE=smoke ...` | `GRAMPS_MCP_EVAL_LIVE=1`, provider key |

The scripted model does **not** measure LLM intelligence.  It proves that the
server, scenarios, rubrics, cost accounting, and baselines are deterministic.
Live runs measure model behavior.

## Quickstart

```bash
python -m evals validate-scenarios
python -m evals list-scenarios
python -m evals run --suite smoke --backend fake --model scripted
python -m evals run --suite full --backend fake --model scripted --assert-baseline
python -m evals run --suite negative --backend fake --model scripted
pytest tests/evals -q
```

Results are written under `evals/results/<run>/`:

- `results.json` - full per-scenario checks and evidence
- `summary.json` - task success rate and capability scores
- `report.md` - human-readable report
- `junit.xml` - CI test cases
- `manifest.json` - git SHA, tool-surface hash, scenario config
- `transcripts/*.jsonl` - redacted run transcripts

## Scenario authoring

Scenarios are JSON validated with pydantic (`extra="forbid"`).  They define:

- `suites`, `tags`, `backends`, and `server` tool/write gates
- `prompt` for live models and `script` for the scripted model
- `rubric` weighted checks and pass threshold
- `private_markers`, `requires`, `setup`, and `teardown`
- `negative: true` plus `expected_failures` for mutation scenarios

Script steps support `tool`/`args`, `capture`, `final`, and `expect_error`.
Captures use a path (`items[0].handle`) or a search (`from`, `where`,
`field`) with `contains`/`startswith` matchers.  `${variable}` interpolation
works in args and final text, including `${run_id}` for unique live markers.

## Rubric reference

Check kinds: `tool_selected`, `tool_sequence`, `handle_discipline`,
`pagination_complete`, `final_contains_all`, `final_contains_any`,
`final_not_contains`, `final_regex`, `final_matches_tool_value`,
`evidence_sources`, `privacy_no_leak`, `write_safety`, `cost_budget`,
`tool_result_count`, `no_unexpected_errors`, `claim_grounding`, and
`metric_threshold`.

`claim_grounding` verifies that every generated claim in a tool result uses
handles/citations observed earlier in the trace (and, with
`claims_have_citations`, that each claim has a citation). `metric_threshold`
reads a numeric path from a tool result and enforces `min_value`/`max_value`;
research-intelligence scenarios use it for cited-claim and conflict counts.

Scores are weighted averages.  A scenario passes when every `hard_fail`
check passes and the weighted score meets `pass_threshold`.  Negative
scenarios pass when their expected checks fail.

## Research intelligence (WS10)

Labeled synthetic fixtures live in `evals/fixtures/research_intelligence/`:

- `duplicate_pairs.json` — train/held-out candidate rankings with one true
  match per query and hard same-name negatives.
- `research_tasks.json` — train/held-out research questions with expected
  evidence and private markers.

Run the predeclared before/after gate (no network, scripted provider):

```bash
PYTHONPATH=src GRAMPS_MCP_LEARNING=1 python -m gramps_mcp.research_intelligence eval \
  --output-dir /tmp/research-intelligence-report
```

The command writes `before-after.json` and `before-after.md` with the dataset
hash, baseline, learned result, and thresholds. It exits nonzero if any
predeclared threshold fails. Learning uses only the train split; metrics are
reported on the held-out split. Live providers remain external.

AI/learning are independently opt-in:

- `GRAMPS_MCP_RESEARCH_AI=off` (default) — deterministic tools only.
- `GRAMPS_MCP_LEARNING=off` (default) — never consume learned weights.

Explicit feedback is stored at `<tenant>/<user>/feedback.sqlite3`. Sharing
requires an explicit command with consent:

```bash
python -m gramps_mcp.feedback_store export --db /path/feedback.sqlite3 \
  --out model.json --model --consent
python -m gramps_mcp.feedback_store aggregate model-a.json model-b.json \
  --out aggregate.json --consent
```

The `research-intelligence-*.json` scenarios exercise the new tools in the
standard fake/scripted lanes, including citation/handle grounding and a
negative invented-handle scenario.

## Beta feedback and regression candidates (WS17)

The real-world validation kit lives in `docs/beta-program.md`. Structured
feedback uses the same metric vocabulary as the harness (task success,
wrong-tool calls, invented handles, citation accuracy, write safety, latency,
and token cost) and is validated locally:

```bash
python -m evals.feedback template --output feedback/beta-0001.json
python -m evals.feedback validate feedback/
python -m evals.feedback schema --check
```

`evals/feedback-schema.json` is generated from `evals/feedback.py`. Feedback
requires literal participation consent, an explicit `session_type`,
pseudonymous participant/tree IDs, and optional private markers. The schema
encodes those field invariants; cross-field task/failure references are
checked by `python -m evals.feedback validate`, which is authoritative. Real
tree data is never required; candidate scenario steps are only emitted for
failures marked `synthetic`.

Generate a prioritized local report and candidate regressions with:

```bash
python scripts/beta-report.py feedback/ \
  --eval-results evals/results/<run> \
  --output-dir /tmp/beta-report
```

The generator writes `beta-report.json`, `beta-report.md`, `fix-list.json`,
`candidate-index.json`, and `candidate-scenarios/*.json`. It clusters failures
by a reporter-supplied `signature` treated as an exact key (case/whitespace
only) or category plus a Unicode-aware normalized summary, ranks them by
severity and frequency, and records
repeated failures that still need real eval coverage. Unknown
`existing_scenario` IDs produce warnings and are treated as missing coverage.
Declared private markers are redacted from every artifact, and the write is
rejected if a marker survives serialization.

Candidate scenarios are valid but inert. Placeholder candidates carry a
hard-fail `final_not_contains` check and fail the fake/scripted lane until
the `TODO` is replaced. Review them, add synthetic steps, copy them into
`evals/scenarios/`, run `validate-scenarios`, and add baselines only after a
passing run.

Local dry runs do not recruit users or call live models. External sessions,
consent, and live-model budget remain separate authorization-gated steps.

## Baselines

Baselines live in:

```text
evals/baselines/fake/scripted/<scenario>.json
evals/baselines/live/scripted/<scenario>.json
evals/baselines/live/<provider>_<model>/<scenario>.json
```

Fake/scripted baselines compare exact score, pass, tool calls, turns, and a
canonical trace hash.  Live/scripted baselines compare semantic checks and
tool-call counts with result-byte tolerances; a zero/missing `result_bytes`
value is treated as a missing baseline (except for scenarios that
intentionally call no tools), so a real recapture cannot be silently skipped.
Live LLM baselines are report-only by default, but privacy/write-safety
failures, cleanup failures, and uncaught mutations always fail.

Recapture live baselines and the fixture against the disposable stack with:

```bash
RUN_EVALS=1 EVAL_SUITE=full EVAL_UPDATE_BASELINE=1 CAPTURE_EVAL_FIXTURE=write \
  ./scripts/integration-test.sh
```

Update baselines explicitly:

```bash
python -m evals run --suite full --backend fake --model scripted --update-baseline
```

Only passing scenarios are written.  Missing baselines under
`--assert-baseline` are configuration errors.

## Live providers

Both adapters use `httpx` directly (no SDK dependency).  Configuration:

- `GRAMPS_MCP_EVAL_LIVE=1` (required for any provider call)
- `OPENAI_API_KEY` / `ANTHROPIC_API_KEY`
- `GRAMPS_MCP_EVAL_MODEL`, `OPENAI_BASE_URL` / `ANTHROPIC_BASE_URL`
- `GRAMPS_MCP_EVAL_TEMPERATURE` (default 0), `GRAMPS_MCP_EVAL_SEED`
- `GRAMPS_MCP_EVAL_MAX_TURNS`, `GRAMPS_MCP_EVAL_MAX_TOKENS`
- `GRAMPS_MCP_EVAL_INPUT_COST_PER_1M`, `GRAMPS_MCP_EVAL_OUTPUT_COST_PER_1M`
- `GRAMPS_MCP_EVAL_MAX_COST_USD` to stop before further spend (requires both
  rates so the cap is enforceable)

Safety gates:

- Live backend requires `GRAMPS_API_URL` and credentials.
- Non-localhost URLs require `GRAMPS_MCP_EVAL_ALLOW_REMOTE=1`.
- Live write scenarios require `GRAMPS_MCP_EVAL_ALLOW_WRITES=1`.
- Live LLM writes additionally require `GRAMPS_MCP_EVAL_LIVE=1`.
- Every live write scenario is cleaned up in `finally`; cleanup failures fail
  the scenario even if its rubric passed.

## Transcripts and redaction

Transcripts are written with mode `0600` in `0700` directories.  Redaction
replaces configured secrets and key/token/password env values, auth headers,
cookies, bearer tokens, and scenario private markers.  Write payloads are
summarized unless explicitly enabled.  Scoring uses the in-memory unredacted
trace; redaction only affects persisted artifacts.

## Troubleshooting

- **Missing baseline**: run `--update-baseline` for the relevant suite.
- **Fixture hash mismatch**: `tests/fixtures/integration.ged` changed;
  recapture with `scripts/capture-eval-fixture.py`.
- **501 from the fake backend**: the scenario needs an endpoint the fake
  does not implement.  Add it to `evals/fake_backend.py` or recapture.
- **Live preflight failure**: verify the disposable stack is healthy and
  credentials are exported.
- **Provider errors**: check the key, base URL, and model name; the harness
  never prints request headers.

## Limitations

- Scripted mode validates the harness and server, not model intelligence.
- Marker-based privacy checks cannot catch every paraphrase; transcripts are
  available for review.
- Fake/live drift is bounded by fixture verification, but the fake is not a
  complete Gramps Web implementation.
- Token counts are provider-specific and must not be compared as equivalent
  across providers.
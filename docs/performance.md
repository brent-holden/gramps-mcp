# Scale and performance

This document describes the deterministic scale benchmark harness, its
budgets, and the profiling workflow. The harness lives in `benchmarks/` and
is intentionally separate from the production package: it generates a
synthetic tree, serves it through an in-process Gramps Web fixture, and runs
the real MCP tool functions against it.

> Status: Phase 0 (generator, fixture, harness, baseline capture). Production
> optimizations are tracked separately; the budgets below are the initial
> targets from the scale plan, not yet all met.

## Profiles

| Profile | People | Approx. total objects | Embeddings | Use |
|---|---:|---:|---:|---|
| `ci` | 1,000 | 4,000 | 512 x 64 | PR tests |
| `medium` | 10,000 | 45,000 | 20,000 x 768 | nightly |
| `large` | 100,000 | 450,000 | semantic capped separately | manual/nightly diff and pagination |
| `duplicates-2k` | 2,000 | matching records | none | duplicate scaling |
| `duplicates-10k` | 10,000 | matching records | none | duplicate scaling |

`TreeSpec` resolves profile defaults. Counts can be overridden for focused
tests, for example `TreeSpec(profile="ci", people=250, seed=42)`.
`citations_per_event` controls how many citations each event receives
(including fractional averages); `private_rate` and `dangling_rate` control
the planted privacy/missing-reference cases, and the manifest only lists
examples that were actually planted.

## Reproducibility

Generation uses only `random.Random(seed)` and fixed name/place/source
tables. It never reads the wall clock, process hash order, or network. The
output directory contains one JSONL file per object type and a
`manifest.json` recording:

- generator name/version, profile, seed, and resolved spec;
- object counts and embedding count/dimensions;
- SHA-256, byte size, and record count for every JSONL file;
- planted duplicate ground truth and same-name control pairs;
- planted private/missing references and research-log note counts.

No generated tree is committed. Use a temporary directory and verify a run:

```bash
python - <<'PY'
from benchmarks.synthetic_tree import TreeSpec, generate, SyntheticTree

tree = generate(TreeSpec.for_profile("ci"), "/tmp/gramps-tree-ci")
assert tree.verify()
reloaded = SyntheticTree.load("/tmp/gramps-tree-ci")
assert reloaded.verify()
PY
```

The same spec and seed produce byte-identical JSONL and manifests. Different
seeds produce different records. `write_gramps_json()` optionally emits a
flat Gramps-JSON-style export for seeding a disposable Gramps Web instance;
the default benchmark path uses the same data through the in-process API
fixture.

## Harness commands

```bash
# Fast CI profile (MockTransport, no 50 ms client throttle)
python -m benchmarks --profile ci

# One scenario or a comma-separated subset
python -m benchmarks --profile ci --scenario evidence,semantic-index-full

# Nightly-style runs
python -m benchmarks --profile medium --scenario semantic
python -m benchmarks --profile large --scenario diff-full,pagination

# End-to-end loopback HTTP (also used for the embedding endpoint)
python -m benchmarks --profile ci --transport http --scenario semantic-search

# Latency injection / production request spacing
python -m benchmarks --profile ci --latency-ms 10 --production-throttle

# Budget enforcement and baseline comparison
python -m benchmarks --profile ci --assert-budgets --output results.json
python -m benchmarks --profile medium --baseline baseline.json \
  --assert-budgets --output results.json
```

Each scenario runs in a fresh subprocess so peak RSS is isolated. Current
RSS is sampled during the scenario; `peak_rss_delta_mb` is the sampled
scenario-local peak above its starting RSS, not a subtraction of two
high-water marks. The CLI supports `--repetitions` (median wall-clock run is
reported), `--output`, `--baseline`, `--assert-budgets`, `--latency-ms`,
`--production-throttle`, `--transport mock|http`, `--tree-dir`, and
`--keep-tree`.

`--baseline` only compares like-for-like runs. The payload records a
`run_identity` containing profile, transport, injected latency, throttle
mode, semantic page size, embedding batch size, generator version, seed, and
a hash of the resolved spec. Identity mismatches are reported and fail
`--assert-budgets`; memory comparisons use `peak_rss_delta_mb`.

## Metrics

Per scenario the harness emits JSON with:

- **Requests:** logical GETs (client-level), actual HTTP requests, requests
  by normalized route, duplicate HTTP requests, duplicate logical lookups,
  bytes in/out, and max in-flight requests.
- **Latency/CPU/memory:** request latency p50/p95/p99, scenario wall time,
  CPU time, absolute peak RSS, scenario-local peak RSS delta, and
  `tracemalloc` peak.
- **Cache:** hit/miss/stale/revalidation/eviction deltas and hit ratio.
  Single-flight shares and deduplicated requests are included only when the
  client exposes those counters; they are omitted rather than reported as
  misleading zeros.
- **SQL:** statement count via `sqlite3.set_trace_callback`, semantic index
  bytes, document/embedding counts, and documents/second.
- **Duplicates:** `examined`, `examined_pairs`, and `candidate_pairs`.
- **Pagination:** pages requested per route and empty trailing pages.

Logical lookups and HTTP requests are reported separately so caching cannot
hide an N+1 pattern.

## Budgets

Count-based budgets are deterministic hard gates. Latency and RSS are
nightly gates with 15% latency / 10% memory tolerance against the last
successful `main` baseline. The initial targets are:

| Scenario | Request/work budget | Latency/throughput budget | Memory budget |
|---|---|---|---|
| Person evidence, typical refs | ≤ 9 HTTP requests; zero duplicate requests | p95 ≤ 100 ms CPU | ≤ 32 MB |
| Person briefing, 50 related people | ≤ 15 non-living + ≤ 50 living requests | p95 ≤ 500 ms | ≤ 64 MB |
| Family group sheet, 12 members | ≤ 35 total requests | p95 ≤ 500 ms | ≤ 96 MB |
| Privacy preview, 50 records | 1 list + ref chunks + distinct living + fallbacks | p95 ≤ 500 ms | ≤ 64 MB |
| Monitoring poll, 100 tx, 10 subscriptions | ≤ 10 history pages + 1 task call + chunks | p95 ≤ 750 ms | ≤ 96 MB |
| Research semantic hits, 20 hits | 1 batch fetch + 20 living lookups | p95 ≤ 250 ms | ≤ 64 MB |
| Scoped diff read, 500 objects | `2 + 9 * ceil(handles / 100)` + fallbacks | p95 ≤ 1 s | ≤ 128 MB |
| Full diff read, medium | `2 + Σ ceil(type_count / 100)` | p95 ≤ 4 s at 10 ms latency, concurrency 4 | ≤ 512 MB |
| Duplicate discovery, 2k | ≤ 3 requests; ≤ 100k scored pairs | ≤ 1 s CPU | ≤ 64 MB |
| Duplicate discovery, 10k | ≤ 10 requests; ≤ 500k scored pairs | ≤ 4 s CPU | ≤ 128 MB |
| Semantic full index, 45k docs | one listing scan | ≥ 2,000 docs/s lexical | ≤ 256 MB |
| Semantic unchanged incremental | one scan; zero document/FTS writes | ≥ 4,000 docs/s | ≤ 256 MB |
| Semantic embeddings, 20k x 768 | `ceil(pending / batch_size)` calls | ≥ 500 docs/s | ≤ 256 MB |
| Semantic search, 20k x 768 | one query embedding + bounded SQL | p95 ≤ 750 ms exact path | ≤ 64 MB |
| Warm cache repeat | zero network requests; hit ratio ≥ 95% | p95 ≤ 10 ms | within cache bytes |
| Parallel pagination | no empty trailing page; exact page count | ≥ 2.5x at concurrency 4 over 100 pages | ≤ 512 MB |

`max_rss_mb` is evaluated against the scenario's sampled peak-RSS delta so
the Python interpreter and preloaded fixture do not consume the whole budget.
`peak_rss_mb` (absolute process peak) remains in the JSON for diagnostics.
The duplicate-discovery budget is 499,500 examined pairs for the current
1,000-person tool cap; the 100k scored-pairs target returns with the blocked
implementation's `candidate_pairs` diagnostic.

## Baseline results

Phase 0 captures the baseline before optimization. Populate this table from
`python -m benchmarks --profile ci --output baseline-ci.json` and the nightly
medium/large runs; keep raw JSON and profiles as CI artifacts, not in git.

| Scenario | HTTP | Logical GETs | Duplicate requests | p95 (ms) | Peak RSS delta (MB) | SQL statements | Notes |
|---|---:|---:|---:|---:|---:|---:|---|
| evidence | - | - | - | - | - | - | - |
| briefing | - | - | - | - | - | - | - |
| family-group-sheet | - | - | - | - | - | - | - |
| monitoring-poll | - | - | - | - | - | - | - |
| diff-full | - | - | - | - | - | - | - |
| semantic-index-full | - | - | - | - | - | - | - |
| semantic-index-incremental | - | - | - | - | - | - | - |
| duplicates | - | - | - | - | - | - | - |

## Profiling recipes

1. **Request profile.** Group fixture requests by normalized route and
   params; flag repeated identical requests and routes whose count scales
   with tree size rather than result size. The harness already reports
   `requests_by_route`, `pages_by_route`, and duplicate counts.
2. **CPU.**

   ```bash
   python -m cProfile -o /tmp/evidence.prof -m benchmarks \
     --profile ci --scenario evidence
   python - <<'PY'
   import pstats
   pstats.Stats("/tmp/evidence.prof").sort_stats("cumulative").print_stats(30)
   PY
   ```

   `py-spy record -- python -m benchmarks ...` is useful for wall-clock/I/O
   waits.
3. **Memory.** The harness records `tracemalloc` peaks. For allocation
   sites, take snapshots before/after a scenario and print the top 20
   differences; use `resource.getrusage` for peak RSS. For semantic indexes,
   also report SQLite file size and `dbstat` usage.
4. **SQL.** Use `EXPLAIN QUERY PLAN` for lexical/vector queries and the
   harness's trace-callback count per 1,000 documents.
5. **Cache.** Compare `cache_stats()` deltas around cold, warm, and
   concurrent runs; report hit ratio, revalidation rate, evictions, and
   single-flight shares.

Store raw profiles and benchmark JSON as CI artifacts, not in git. Commit
only the summarized budget table and notable before/after results.

## Optimization changelog

Record behavior-preserving optimizations here with before/after numbers.

| Date | Area | Change | Before | After |
|---|---|---|---|---|
| - | - | Phase 0: harness only; no production changes | - | - |

## Notes

- Benchmark latency depends on `--latency-ms` and `--production-throttle`;
  query-count budgets are deterministic and do not.
- The duplicate scenario currently calls `gramps_find_duplicate_people`,
  which is capped at the first 1,000 people. The baseline therefore records
  `examined`, `examined_pairs`, and `has_more` rather than claiming 2k/10k
  coverage; the optimized paginated/blocked implementation will update the
  scenario to pass an explicit `scan_limit`.
- The fixture implements the API subset used by the tools: list endpoints
  with pagination, `handles`, `keys`, and `X-Total-Count`; object GETs with
  ETags; query endpoints with `after`/`next_after`; living and living-dates;
  transactions/history; tasks; search; trees; and an embedding endpoint. It
  records every request. `strip`, `profile`, and `extend` are accepted for
  compatibility but are not applied, and backlink expansion is not
  implemented. Rule queries return the root person's disconnected family
  cluster (at most 32 people), so scoped reads stay bounded on large trees.
  The fixture therefore measures request structure, not server-side
  projection/expansion behavior.
## Budget gate

`scripts/check-performance-budgets.py` is the standalone gate for a result
file produced by `python -m benchmarks --output`. It enforces the
deterministic request/count budgets by default and treats latency and memory
as opt-in checks because shared CI runners are noisy:

```bash
python -m benchmarks --profile ci --output results.json
python scripts/check-performance-budgets.py results.json
python scripts/check-performance-budgets.py results.json \
  --include-latency --include-memory --json
```

The gate understands the harness's "absent means not asserted" budget
encoding, can require a profile or named scenarios, and exits non-zero on
violations. The inert `benchmarks.yml.disabled` template runs the same gate
on `workflow_dispatch`; activating it is a user-approved external step.

Operational (non-harness) targets live in
`benchmarks/budgets.py::OPERATIONAL_BUDGETS`:

| Scenario | Budget | Notes |
|---|---|---|
| `audit-search` | p95 ≤ 250 ms, RSS ≤ 32 MB, no Gramps HTTP calls | Local JSONL audit search |
| `audit-export` | p95 ≤ 1,000 ms, RSS ≤ 64 MB, no Gramps HTTP calls | Bounded redacted JSONL export |
| `dr-restore` | RTO ≤ 15 minutes | Disposable-stack restore drill |

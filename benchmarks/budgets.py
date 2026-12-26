"""Profile-specific performance budgets for the scale harness.

Count-based budgets (HTTP requests, logical lookups, SQL statements,
comparison counts, empty pages) are deterministic and intended to become
hard CI gates.  Latency and RSS budgets are enforced by the nightly
benchmark job with tolerances because shared CI runners are noisy.

The values below are the initial targets from the scale plan.  Phase 0
records the baseline; a target that must move is changed with a documented
reason in ``docs/performance.md``.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace

from .synthetic_tree import OBJECT_TYPES

INDEX_TYPES = ("note", "source", "citation", "person", "event", "place")
READ_TYPES = (
    "person",
    "family",
    "event",
    "place",
    "source",
    "citation",
    "note",
    "media",
    "repository",
)


@dataclass(frozen=True, slots=True)
class Budget:
    """A single scenario's budget.

    ``None`` means "not asserted".  Request/count budgets are hard gates;
    latency/RSS are nightly gates.
    """

    max_http_requests: int | None = None
    max_logical_gets: int | None = None
    max_duplicate_requests: int | None = 0
    max_embedding_requests: int | None = None
    max_sql_statements: int | None = None
    max_sql_statements_per_document: float | None = None
    max_examined_pairs: int | None = None
    max_empty_trailing_pages: int | None = 0
    max_p95_ms: float | None = None
    max_cpu_seconds: float | None = None
    max_rss_mb: float | None = None
    max_tracemalloc_mb: float | None = None
    min_docs_per_second: float | None = None
    min_cache_hit_ratio: float | None = None
    max_warm_p95_ms: float | None = None
    max_warm_http_requests: int | None = None
    max_concurrent_http_requests: int | None = None
    notes: str = ""


# Base budgets are the CI-profile targets.  Profile-specific overrides are
# applied by ``resolve_budget``.
BASE_BUDGETS: dict[str, Budget] = {
    "evidence": Budget(
        max_http_requests=9,
        max_duplicate_requests=0,
        max_p95_ms=100.0,
        max_rss_mb=32.0,
        notes="Typical person evidence; general bound 1 + sum(ceil(refs/100)).",
    ),
    "briefing": Budget(
        max_http_requests=65,
        max_duplicate_requests=0,
        max_p95_ms=500.0,
        max_rss_mb=64.0,
        notes="15 non-living requests plus at most 50 living lookups.",
    ),
    "family-group-sheet": Budget(
        max_http_requests=35,
        max_duplicate_requests=0,
        max_p95_ms=500.0,
        max_rss_mb=96.0,
        notes="12 members; independent of member count except living lookups.",
    ),
    "privacy-preview": Budget(
        max_http_requests=128,
        max_duplicate_requests=0,
        max_p95_ms=500.0,
        max_rss_mb=64.0,
        notes="1 list + reference chunks + distinct living + missing fallbacks.",
    ),
    "redacted-records": Budget(
        max_http_requests=128,
        max_duplicate_requests=0,
        max_p95_ms=500.0,
        max_rss_mb=64.0,
        notes="50 handles; list batching plus missing-handle fallbacks.",
    ),
    "redacted-records-page": Budget(
        max_http_requests=128,
        max_duplicate_requests=0,
        max_p95_ms=500.0,
        max_rss_mb=64.0,
        notes="Page of 50; reference chunks plus distinct living lookups.",
    ),
    "research-query": Budget(
        max_http_requests=80,
        max_duplicate_requests=0,
        max_p95_ms=500.0,
        max_rss_mb=64.0,
    ),
    "semantic-hits": Budget(
        max_http_requests=21,
        max_duplicate_requests=0,
        max_p95_ms=250.0,
        max_rss_mb=64.0,
        notes="20 hits: one batch fetch plus 20 living lookups.",
    ),
    "duplicate-filter": Budget(
        max_http_requests=64,
        max_duplicate_requests=0,
        max_p95_ms=500.0,
        max_rss_mb=64.0,
    ),
    "monitoring-poll": Budget(
        max_http_requests=32,
        max_duplicate_requests=0,
        max_p95_ms=750.0,
        max_rss_mb=96.0,
        notes="100 transactions, 10 subscriptions, identical policies.",
    ),
    "monitoring-poll-minimal": Budget(
        max_http_requests=4,
        max_duplicate_requests=0,
        max_p95_ms=750.0,
        max_rss_mb=96.0,
        notes="No payloads, tasks, or research logs; one history page.",
    ),
    "diff-full": Budget(
        max_duplicate_requests=None,
        max_empty_trailing_pages=0,
        max_p95_ms=4_000.0,
        max_rss_mb=512.0,
        notes=(
            "2 + sum(ceil(type_count / 100)) list requests; the two "
            "transaction-bound reads are intentionally repeated."
        ),
    ),
    "diff-scoped": Budget(
        max_http_requests=64,
        max_duplicate_requests=None,
        max_p95_ms=1_000.0,
        max_rss_mb=128.0,
        notes="500 objects: 2 + 9 * ceil(handles / 100) plus fallbacks.",
    ),
    "semantic-index-full": Budget(
        max_duplicate_requests=0,
        max_empty_trailing_pages=0,
        max_sql_statements_per_document=4.0,
        min_docs_per_second=2_000.0,
        max_rss_mb=256.0,
        notes="One listing scan; batched document writes; ≤4 SQL statements/doc.",
    ),
    "semantic-index-incremental": Budget(
        max_duplicate_requests=0,
        max_empty_trailing_pages=0,
        max_sql_statements_per_document=1.0,
        min_docs_per_second=4_000.0,
        max_rss_mb=256.0,
        notes=(
            "One listing scan; zero document/FTS rewrites when unchanged; "
            "≤1 SQL statement/doc."
        ),
    ),
    "semantic-index-changed": Budget(
        max_duplicate_requests=0,
        max_empty_trailing_pages=0,
        max_sql_statements_per_document=1.5,
        min_docs_per_second=4_000.0,
        max_rss_mb=256.0,
        notes="One changed record; one listing scan and bounded rewrites.",
    ),
    "semantic-embeddings": Budget(
        max_duplicate_requests=0,
        max_empty_trailing_pages=0,
        min_docs_per_second=500.0,
        max_rss_mb=256.0,
        notes="ceil(pending / batch_size) embedding calls.",
    ),
    "semantic-search": Budget(
        max_http_requests=2,
        max_duplicate_requests=0,
        max_p95_ms=750.0,
        max_rss_mb=64.0,
        notes="One query embedding plus bounded SQL.",
    ),
    "semantic-search-lexical": Budget(
        max_http_requests=0,
        max_duplicate_requests=0,
        max_p95_ms=750.0,
        max_rss_mb=64.0,
        notes="Local FTS/LIKE query; no network.",
    ),
    "semantic-search-semantic": Budget(
        max_http_requests=1,
        max_duplicate_requests=0,
        max_p95_ms=750.0,
        max_rss_mb=64.0,
        notes="One query embedding plus bounded vector scan.",
    ),
    "duplicates": Budget(
        max_http_requests=3,
        max_duplicate_requests=0,
        # The current tool caps at 1,000 people, i.e. 499,500 exhaustive
        # pairs.  The 100k target applies to the blocked implementation and
        # will be restored with its scored-pairs diagnostic.
        max_examined_pairs=499_500,
        max_cpu_seconds=1.0,
        max_rss_mb=64.0,
        notes="2k profile; baseline capped at 1,000 examined people.",
    ),
    "duplicates-10k": Budget(
        max_http_requests=10,
        max_duplicate_requests=0,
        max_examined_pairs=500_000,
        max_cpu_seconds=4.0,
        max_rss_mb=128.0,
        notes="10k profile; baseline capped at 1,000 examined people.",
    ),
    "cache": Budget(
        max_duplicate_requests=0,
        min_cache_hit_ratio=0.95,
        max_warm_p95_ms=10.0,
        max_warm_http_requests=0,
        max_concurrent_http_requests=1,
        notes="Cold, warm repeat, and 20 concurrent identical reads.",
    ),
    "pagination": Budget(
        max_http_requests=10,
        max_duplicate_requests=0,
        max_empty_trailing_pages=0,
        max_rss_mb=512.0,
        notes="1,000 people at pagesize 100: exactly 10 pages.",
    ),
}


# Operational (non-harness) budgets.  These are checked by deployment
# smoke tests and the WS8 budget gate rather than the synthetic-tree harness.
OPERATIONAL_BUDGETS: dict[str, Budget] = {
    "audit-search": Budget(
        max_http_requests=0,
        max_p95_ms=250.0,
        max_rss_mb=32.0,
        notes="Local JSONL audit search; no Gramps API calls.",
    ),
    "audit-export": Budget(
        max_http_requests=0,
        max_p95_ms=1_000.0,
        max_rss_mb=64.0,
        notes="Bounded redacted JSONL export; no Gramps API calls.",
    ),
    "dr-restore": Budget(
        max_p95_ms=15 * 60 * 1000.0,
        notes="Disposable-stack restore RTO target (15 minutes).",
    ),
}


def _scan_pages(counts: dict[str, int], page_size: int) -> int:
    return sum(
        max(1, math.ceil(counts.get(object_type, 0) / max(1, page_size)))
        for object_type in INDEX_TYPES
    )


def _full_read_pages(counts: dict[str, int]) -> int:
    return 2 + sum(
        max(1, math.ceil(counts.get(object_type, 0) / 100))
        for object_type in READ_TYPES
    )


def resolve_budget(
    scenario: str,
    profile: str,
    *,
    counts: dict[str, int] | None = None,
    page_size: int = 200,
    embedding_count: int = 0,
    embedding_batch_size: int = 32,
) -> Budget:
    """Return the budget for ``scenario`` under ``profile``."""

    if scenario == "duplicates" and profile == "duplicates-10k":
        return BASE_BUDGETS["duplicates-10k"]
    budget = BASE_BUDGETS.get(scenario, Budget())
    counts = counts or {}
    if scenario == "diff-full" and counts:
        budget = replace(budget, max_http_requests=_full_read_pages(counts))
    elif (
        scenario
        in {
            "semantic-index-full",
            "semantic-index-incremental",
            "semantic-index-changed",
        }
        and counts
    ):
        budget = replace(budget, max_http_requests=_scan_pages(counts, page_size) + 1)
    elif scenario == "semantic-embeddings" and counts:
        scan = _scan_pages(counts, page_size)
        embedding_calls = (
            math.ceil(embedding_count / max(1, embedding_batch_size))
            if embedding_count
            else 0
        )
        budget = replace(
            budget,
            max_http_requests=scan + 1 + embedding_calls,
            max_embedding_requests=embedding_calls,
        )
    elif scenario == "pagination" and counts:
        budget = replace(
            budget,
            max_http_requests=max(1, math.ceil(counts.get("person", 0) / 100)),
        )
    return budget


def budget_names() -> tuple[str, ...]:
    return tuple(sorted(BASE_BUDGETS))


def operational_budget_names() -> tuple[str, ...]:
    return tuple(sorted(OPERATIONAL_BUDGETS))


__all__ = [
    "BASE_BUDGETS",
    "OPERATIONAL_BUDGETS",
    "Budget",
    "INDEX_TYPES",
    "OBJECT_TYPES",
    "READ_TYPES",
    "budget_names",
    "operational_budget_names",
    "resolve_budget",
]

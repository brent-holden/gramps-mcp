# mypy: disable-error-code="import-untyped"

"""Benchmark harness: scenarios, transports, metrics, and budget checks.

Scenarios call the real MCP tool functions against the deterministic
synthetic API fixture.  The fast path uses ``httpx.MockTransport``; the
``http`` transport runs the same fixture behind a loopback HTTP server so
end-to-end behavior (including the embedding endpoint) is exercised.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import resource
import sqlite3
import sys
import tempfile
import threading
import time
import tracemalloc
from dataclasses import asdict, dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Awaitable, Callable, Sequence

import httpx

from gramps_mcp.cache import freeze_params
from gramps_mcp.client import GrampsClient
from gramps_mcp.config import Settings
from gramps_mcp.evidence import gramps_get_person_evidence
from gramps_mcp.monitor_store import MonitorStore
from gramps_mcp.monitoring import poll_subscriptions
from gramps_mcp.privacy import (
    PrivacyPolicy,
    gramps_get_redacted_records,
    gramps_preview_redaction,
)
from gramps_mcp.quality import gramps_find_duplicate_people
from gramps_mcp.research_assistant import (
    _filter_duplicate_candidates,
    _normalize_semantic_hits,
    gramps_get_family_group_sheet,
    gramps_get_person_briefing,
    gramps_research_query,
)
from gramps_mcp.semantic import gramps_semantic_index, gramps_semantic_search
from gramps_mcp.telemetry import NullTelemetry
from gramps_mcp.tree_reader import TreeScope, _read_all_type, read_gramps_tree

from .budgets import Budget, resolve_budget
from .synthetic_tree import (
    COLLECTION_TYPES,
    GENERATOR_VERSION,
    SyntheticApi,
    SyntheticTree,
    TreeSpec,
    generate,
)

SCENARIO_GROUPS: dict[str, tuple[str, ...]] = {
    "semantic": (
        "semantic-index-full",
        "semantic-index-incremental",
        "semantic-index-changed",
        "semantic-embeddings",
        "semantic-search",
        "semantic-search-lexical",
        "semantic-search-semantic",
    ),
    "diff": ("diff-full", "diff-scoped"),
    "privacy": (
        "privacy-preview",
        "redacted-records",
        "redacted-records-page",
    ),
    "research": ("research-query", "semantic-hits", "duplicate-filter"),
    "monitoring": ("monitoring-poll", "monitoring-poll-minimal"),
    "evidence-all": ("evidence", "briefing", "family-group-sheet"),
}

SCENARIO_NAMES = (
    "evidence",
    "briefing",
    "family-group-sheet",
    "privacy-preview",
    "redacted-records",
    "redacted-records-page",
    "research-query",
    "semantic-hits",
    "duplicate-filter",
    "monitoring-poll",
    "monitoring-poll-minimal",
    "diff-full",
    "diff-scoped",
    "semantic-index-full",
    "semantic-index-incremental",
    "semantic-index-changed",
    "semantic-embeddings",
    "semantic-search",
    "semantic-search-lexical",
    "semantic-search-semantic",
    "duplicates",
    "cache",
    "pagination",
)


@dataclass(frozen=True, slots=True)
class ScenarioOptions:
    profile: str = "ci"
    transport: str = "mock"
    latency_ms: float = 0.0
    production_throttle: bool = False
    track_memory: bool = True
    embedding_batch_size: int = 32
    semantic_page_size: int = 200


class BenchContext:
    """Minimal MCP context exposing the lifespan values tools read."""

    def __init__(self, client: GrampsClient, settings: Settings) -> None:
        self.request_context = SimpleNamespace(
            lifespan_context={
                "client": client,
                "settings": settings,
                "server_config": {
                    "toolsets": ["all"],
                    "writes_enabled": False,
                    "admin_enabled": False,
                },
                "telemetry": NullTelemetry(),
            }
        )


def normalize_route(path: str) -> str:
    if path == "/embeddings":
        return path
    if path.startswith("/api/living/"):
        suffix = path[len("/api/living/") :]
        if suffix.endswith("/dates"):
            return "/api/living/{handle}/dates"
        return "/api/living/{handle}"
    parts = [part for part in path.split("/") if part]
    if len(parts) >= 2 and parts[0] == "api":
        collection = parts[1]
        if collection in COLLECTION_TYPES:
            if len(parts) == 2:
                return f"/api/{collection}/"
            if len(parts) == 3 and parts[2] == "query":
                return f"/api/{collection}/query/"
            if len(parts) == 3:
                return f"/api/{collection}/{{handle}}"
    return path


def _percentile(values: Sequence[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    position = (len(ordered) - 1) * fraction
    lower = int(math.floor(position))
    upper = int(math.ceil(position))
    if lower == upper:
        return float(ordered[lower])
    weight = position - lower
    return float(ordered[lower] * (1 - weight) + ordered[upper] * weight)


def _rss_mb() -> float:
    """Absolute peak RSS (high-water mark) for this process."""

    usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    if sys.platform == "darwin":
        return usage / (1024.0 * 1024.0)
    return usage / 1024.0


def _current_rss_mb() -> float | None:
    """Current resident RSS, or None when the platform cannot report it."""

    try:
        with open("/proc/self/statm", encoding="ascii") as handle:
            fields = handle.read().split()
        resident_pages = int(fields[1])
        page_size = int(os.sysconf("SC_PAGE_SIZE"))
    except (OSError, ValueError, IndexError):
        return None
    return resident_pages * page_size / (1024.0 * 1024.0)


class _RssSampler:
    """Sample current RSS so scenario-local peaks are not lost to high-water marks."""

    def __init__(self) -> None:
        self.start_mb = 0.0
        self.peak_mb = 0.0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        current = _current_rss_mb()
        self.start_mb = current if current is not None else _rss_mb()
        self.peak_mb = self.start_mb
        if current is not None:
            self._thread = threading.Thread(
                target=self._run, name="rss-sampler", daemon=True
            )
            self._thread.start()

    def _run(self) -> None:
        while not self._stop.wait(0.001):
            current = _current_rss_mb()
            if current is not None and current > self.peak_mb:
                self.peak_mb = current

    def stop(self) -> float:
        if self._thread is not None:
            self._stop.set()
            self._thread.join(timeout=1.0)
            self._thread = None
        return self.peak_mb


def _cache_metrics(
    cache_delta: dict[str, int],
    cache_now: dict[str, Any],
    cache_start: dict[str, Any],
    hit_ratio: float,
) -> dict[str, Any]:
    metrics: dict[str, Any] = {
        **cache_delta,
        "hit_ratio": round(hit_ratio, 6),
        "entries": int(cache_now.get("entries", 0)),
        "bytes": int(cache_now.get("bytes", 0)),
    }
    # Single-flight and request-deduplication counters are added by the
    # client/cache optimization phase.  Do not report misleading zeros for
    # fields the current client does not expose.
    if "inflight_shares" in cache_now:
        metrics["single_flight_shares"] = int(
            cache_now.get("inflight_shares", 0)
        ) - int(cache_start.get("inflight_shares", 0))
    if "deduped_requests" in cache_now:
        metrics["deduped_requests"] = int(cache_now.get("deduped_requests", 0)) - int(
            cache_start.get("deduped_requests", 0)
        )
    return metrics


class MetricsCollector:
    """Collect request, cache, SQL, CPU, and memory metrics for one run."""

    def __init__(
        self,
        api: SyntheticApi,
        client: GrampsClient,
        *,
        track_sql: bool = False,
        track_memory: bool = True,
    ) -> None:
        self.api = api
        self.client = client
        self.track_sql = track_sql
        self.track_memory = track_memory
        self.logical: list[tuple[str, Any, bool]] = []
        self._sql_count = [0]
        self._original_connect: Any = None
        self._request_start = 0
        self._logical_start = 0
        self._embedding_start = 0
        self._cache_start: dict[str, Any] = {}
        self._started = 0.0
        self._cpu_started = 0.0
        self._rss_sampler: _RssSampler | None = None
        self._tracemalloc_started = False

    def attach(self) -> None:
        original = self.client._get_cached

        async def wrapped(
            path: str,
            *,
            params: dict[str, Any] | None = None,
            use_cache: bool = True,
        ) -> Any:
            self.logical.append((path, freeze_params(params or {}), use_cache))
            return await original(path, params=params, use_cache=use_cache)

        self.client._get_cached = wrapped  # type: ignore[method-assign]

        if self.track_sql:
            self._original_connect = sqlite3.connect
            counter = self._sql_count
            original_connect = self._original_connect

            def counting_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
                connection = original_connect(*args, **kwargs)
                connection.set_trace_callback(
                    lambda _statement: counter.__setitem__(0, counter[0] + 1)
                )
                return connection

            sqlite3.connect = counting_connect  # type: ignore[assignment]

    def close(self) -> None:
        if self._rss_sampler is not None:
            self._rss_sampler.stop()
            self._rss_sampler = None
        if self._original_connect is not None:
            sqlite3.connect = self._original_connect  # type: ignore[assignment]
            self._original_connect = None

    async def start(self) -> None:
        self._request_start = len(self.api.requests)
        self._logical_start = len(self.logical)
        self._embedding_start = self.api.embedding_requests
        self._sql_count[0] = 0
        self.api.max_in_flight = 0
        self._cache_start = await self.client.cache_stats()
        if self.track_memory:
            tracemalloc.start()
            self._tracemalloc_started = True
        self._rss_sampler = _RssSampler()
        self._rss_sampler.start()
        self._started = time.perf_counter()
        self._cpu_started = time.process_time()

    async def stop(self) -> dict[str, Any]:
        wall_ms = (time.perf_counter() - self._started) * 1000.0
        cpu_seconds = time.process_time() - self._cpu_started
        tracemalloc_peak = 0
        if self._tracemalloc_started:
            _current, tracemalloc_peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()
            self._tracemalloc_started = False
        sampled_rss = (
            self._rss_sampler.stop() if self._rss_sampler is not None else _rss_mb()
        )
        rss_start = (
            self._rss_sampler.start_mb if self._rss_sampler is not None else sampled_rss
        )
        if _current_rss_mb() is not None:
            rss_delta = max(0.0, sampled_rss - rss_start)
        else:
            # Platforms without /proc fall back to the scenario-local
            # tracemalloc peak rather than a high-water-mark delta.
            rss_delta = tracemalloc_peak / (1024 * 1024)
        self._rss_sampler = None

        requests = self.api.requests[self._request_start :]
        logical = self.logical[self._logical_start :]
        cache_now = await self.client.cache_stats()
        cache_delta = {
            key: int(cache_now.get(key, 0)) - int(self._cache_start.get(key, 0))
            for key in (
                "hits",
                "misses",
                "stale",
                "revalidations",
                "not_modified",
                "stores",
                "invalidations",
                "evictions",
            )
        }
        cache_lookups = cache_delta["hits"] + cache_delta["misses"]
        hit_ratio = cache_delta["hits"] / cache_lookups if cache_lookups else 0.0

        route_counts: dict[str, int] = {}
        logical_route_counts: dict[str, int] = {}
        pages_by_route: dict[str, list[int]] = {}
        http_keys: set[tuple[Any, ...]] = set()
        duplicate_http = 0
        empty_trailing_pages = 0
        request_bytes = 0
        response_bytes = 0
        durations: list[float] = []
        for record in requests:
            route = normalize_route(record["path"])
            route_counts[route] = route_counts.get(route, 0) + 1
            key = (
                record["method"],
                record["path"],
                freeze_params(record["params"]),
                record.get("body_sha256", ""),
            )
            if key in http_keys:
                duplicate_http += 1
            else:
                http_keys.add(key)
            request_bytes += int(record["request_bytes"])
            response_bytes += int(record["response_bytes"])
            durations.append(float(record["duration_ms"]))
            page_raw = record["params"].get("page")
            pagesize_raw = record["params"].get("pagesize")
            total = record.get("total")
            if page_raw is not None and pagesize_raw is not None:
                try:
                    page = int(page_raw)
                    pagesize = int(pagesize_raw)
                except ValueError:
                    page = 0
                    pagesize = 0
                if page > 0 and pagesize > 0:
                    pages_by_route.setdefault(route, []).append(page)
                    if (
                        page > 1
                        and isinstance(total, int)
                        and (page - 1) * pagesize >= total
                    ):
                        empty_trailing_pages += 1

        logical_keys: set[tuple[Any, ...]] = set()
        duplicate_logical = 0
        for path, params_key, _use_cache in logical:
            route = normalize_route(path)
            logical_route_counts[route] = logical_route_counts.get(route, 0) + 1
            logical_key = (path, params_key)
            if logical_key in logical_keys:
                duplicate_logical += 1
            else:
                logical_keys.add(logical_key)

        return {
            "wall_ms": round(wall_ms, 3),
            "cpu_seconds": round(cpu_seconds, 6),
            "latency_p50_ms": round(_percentile(durations, 0.50), 3),
            "latency_p95_ms": round(_percentile(durations, 0.95), 3),
            "latency_p99_ms": round(_percentile(durations, 0.99), 3),
            "http_requests": len(requests),
            "logical_gets": len(logical),
            "duplicate_requests": duplicate_http,
            "logical_duplicate_requests": duplicate_logical,
            "embedding_requests": self.api.embedding_requests - self._embedding_start,
            "request_bytes": request_bytes,
            "response_bytes": response_bytes,
            "max_in_flight": self.api.max_in_flight,
            "empty_trailing_pages": empty_trailing_pages,
            "requests_by_route": dict(sorted(route_counts.items())),
            "logical_by_route": dict(sorted(logical_route_counts.items())),
            "pages_by_route": {
                route: sorted(set(pages))
                for route, pages in sorted(pages_by_route.items())
            },
            "cache": _cache_metrics(
                cache_delta,
                cache_now,
                self._cache_start,
                hit_ratio,
            ),
            "cache_hit_ratio": round(hit_ratio, 6),
            "sql_statements": self._sql_count[0] if self.track_sql else 0,
            "peak_rss_mb": round(max(_rss_mb(), sampled_rss), 3),
            "peak_rss_delta_mb": round(rss_delta, 3),
            "tracemalloc_peak_mb": round(tracemalloc_peak / (1024 * 1024), 3),
        }


def _make_settings(
    tree: SyntheticTree,
    workdir: Path,
    *,
    api_url: str,
    embedding_url: str | None,
    cache_ttl: float,
    options: ScenarioOptions,
) -> Settings:
    counts = tree.manifest["counts"]
    total_objects = sum(int(value) for value in counts.values())
    return Settings(
        api_url=api_url,
        access_token="benchmark-token",
        cache_ttl=cache_ttl,
        max_concurrency=4,
        data_dir=workdir,
        semantic_index_path=workdir / "semantic.sqlite3",
        semantic_index_path_explicit=True,
        semantic_tree_id="tree-bench",
        semantic_include_private=False,
        embedding_api_url=embedding_url,
        embedding_model="benchmark-embedding" if embedding_url else None,
        embedding_timeout=30.0,
        embedding_batch_size=options.embedding_batch_size,
        semantic_page_size=options.semantic_page_size,
        semantic_max_objects=max(100_000, total_objects + 1),
        semantic_max_objects_per_type=max(
            25_000, max(int(value) for value in counts.values()) + 1
        ),
        semantic_max_embeddings=int(tree.spec.embedding_count or 0),
        semantic_embedding_chars=6_000,
        semantic_max_chars_per_object=20_000,
        semantic_max_index_chars=64_000_000,
        monitor_db_path=workdir / "monitor.sqlite3",
        monitor_db_path_explicit=True,
        monitor_poll_interval=0.0,
        monitor_retention_events=1_000,
        review_dir=workdir / "reviews",
        diff_dir=workdir / "diffs",
        import_root=workdir,
    )


def _pick_person(
    api: SyntheticApi,
    *,
    require_family: bool = False,
    require_deceased: bool = False,
) -> str:
    for handle in api.store.handles("person"):
        person = api.store.get("person", handle)
        if person is None:
            continue
        if person.get("private") is True:
            continue
        if require_family and not (
            person.get("family_list") or person.get("parent_family_list")
        ):
            continue
        if require_deceased and api._living(handle):
            continue
        return handle
    return api.store.handles("person")[0]


def _pick_family(api: SyntheticApi) -> str:
    handles = api.store.handles("family")
    return handles[0] if handles else "f00000000"


def _person_handles(api: SyntheticApi, limit: int) -> list[str]:
    return api.store.handles("person")[:limit]


async def _scenario_evidence(
    ctx: BenchContext,
    tree: SyntheticTree,
    api: SyntheticApi,
    collector: MetricsCollector,
    workdir: Path,
    options: ScenarioOptions,
) -> dict[str, Any]:
    handle = _pick_person(api, require_family=True)
    result = await gramps_get_person_evidence(
        ctx,
        handle,
        include_family=True,
        include_notes=True,
        include_media=False,
        max_citations=100,
    )
    return {
        "anchor": handle,
        "facts": result["totals"]["facts"],
        "citations": result["totals"]["citations"],
    }


async def _scenario_briefing(
    ctx: BenchContext,
    tree: SyntheticTree,
    api: SyntheticApi,
    collector: MetricsCollector,
    workdir: Path,
    options: ScenarioOptions,
) -> dict[str, Any]:
    handle = _pick_person(api, require_family=True, require_deceased=True)
    result = await gramps_get_person_briefing(
        ctx,
        handle,
        include_family=True,
        include_notes=False,
        include_research_log=True,
        policy=PrivacyPolicy(),
    )
    return {
        "anchor": handle,
        "claims": len(result.get("claims") or []),
        "truncated": bool(result.get("truncated")),
    }


async def _scenario_family_group_sheet(
    ctx: BenchContext,
    tree: SyntheticTree,
    api: SyntheticApi,
    collector: MetricsCollector,
    workdir: Path,
    options: ScenarioOptions,
) -> dict[str, Any]:
    family = _pick_family(api)
    result = await gramps_get_family_group_sheet(
        ctx,
        family_handle=family,
        max_citations=100,
        max_members=12,
        policy=PrivacyPolicy(),
    )
    return {
        "family": family,
        "members": len(result.get("parents") or []) + len(result.get("children") or []),
        "needs_disambiguation": bool(result.get("needs_disambiguation")),
    }


async def _scenario_privacy_preview(
    ctx: BenchContext,
    tree: SyntheticTree,
    api: SyntheticApi,
    collector: MetricsCollector,
    workdir: Path,
    options: ScenarioOptions,
) -> dict[str, Any]:
    result = await gramps_preview_redaction(
        ctx,
        PrivacyPolicy(),
        ["person"],
        50,
    )
    return {
        "fetched": result["total"],
        "omitted": result["omitted"],
        "redacted": result["redacted"],
    }


async def _scenario_redacted_records(
    ctx: BenchContext,
    tree: SyntheticTree,
    api: SyntheticApi,
    collector: MetricsCollector,
    workdir: Path,
    options: ScenarioOptions,
) -> dict[str, Any]:
    handles = _person_handles(api, 50)
    result = await gramps_get_redacted_records(
        ctx,
        "person",
        handles=handles,
        policy=PrivacyPolicy(),
    )
    return {
        "requested": len(handles),
        "count": result["count"],
        "omitted": result["omitted"],
    }


async def _scenario_redacted_records_page(
    ctx: BenchContext,
    tree: SyntheticTree,
    api: SyntheticApi,
    collector: MetricsCollector,
    workdir: Path,
    options: ScenarioOptions,
) -> dict[str, Any]:
    result = await gramps_get_redacted_records(
        ctx,
        "person",
        page=1,
        pagesize=50,
        policy=PrivacyPolicy(),
    )
    return {
        "count": result["count"],
        "total": result["total"],
        "omitted": result["omitted"],
    }


async def _scenario_research_query(
    ctx: BenchContext,
    tree: SyntheticTree,
    api: SyntheticApi,
    collector: MetricsCollector,
    workdir: Path,
    options: ScenarioOptions,
) -> dict[str, Any]:
    handle = _pick_person(api, require_family=True, require_deceased=True)
    result = await gramps_research_query(
        ctx,
        "Prepare an evidence-backed briefing",
        mode="briefing",
        person_handle=handle,
        limit=5,
        policy=PrivacyPolicy(),
    )
    return {
        "anchor": handle,
        "intent": result.get("routing", {}).get("intent"),
        "tools_called": len(result.get("routing", {}).get("tools_called") or []),
    }


async def _scenario_semantic_hits(
    ctx: BenchContext,
    tree: SyntheticTree,
    api: SyntheticApi,
    collector: MetricsCollector,
    workdir: Path,
    options: ScenarioOptions,
) -> dict[str, Any]:
    handles = _person_handles(api, 20)
    items = [
        {"object_type": "person", "handle": handle, "score": 1.0} for handle in handles
    ]
    hits, truncated = await _normalize_semantic_hits(
        ctx,
        items,
        policy=PrivacyPolicy(),
        limit=20,
    )
    return {"requested": len(items), "hits": len(hits), "truncated": truncated}


async def _scenario_duplicate_filter(
    ctx: BenchContext,
    tree: SyntheticTree,
    api: SyntheticApi,
    collector: MetricsCollector,
    workdir: Path,
    options: ScenarioOptions,
) -> dict[str, Any]:
    pairs = tree.expected_pairs("person")[:10]
    candidates = [
        {"left": {"handle": left}, "right": {"handle": right}} for left, right in pairs
    ]
    filtered = await _filter_duplicate_candidates(ctx, candidates, PrivacyPolicy())
    return {"candidates": len(candidates), "kept": len(filtered)}


async def _monitoring_poll(
    ctx: BenchContext,
    workdir: Path,
    filter_payload: dict[str, Any],
) -> dict[str, Any]:
    store = MonitorStore(workdir / "monitor.sqlite3")
    store.initialize("tree-bench")
    try:
        filter_json = json.dumps(filter_payload)
        for index in range(10):
            store.create_subscription(
                name=f"bench-{index}",
                filter_json=filter_json,
                transaction_cursor=0,
                subscription_id=f"sub{index:02d}",
            )
        result = await poll_subscriptions(
            ctx,
            store,
            publish=False,
            deliver=False,
            now="2024-01-01T00:00:00+00:00",
        )
        return {
            "subscriptions": len(result["subscriptions"]),
            "events": result["events"],
            "has_more": result["has_more"],
        }
    finally:
        store.close()


async def _scenario_monitoring_poll(
    ctx: BenchContext,
    tree: SyntheticTree,
    api: SyntheticApi,
    collector: MetricsCollector,
    workdir: Path,
    options: ScenarioOptions,
) -> dict[str, Any]:
    return await _monitoring_poll(
        ctx,
        workdir,
        {
            "include_payload": True,
            "include_research_log": True,
            "include_tasks": True,
            "policy": {},
        },
    )


async def _scenario_monitoring_poll_minimal(
    ctx: BenchContext,
    tree: SyntheticTree,
    api: SyntheticApi,
    collector: MetricsCollector,
    workdir: Path,
    options: ScenarioOptions,
) -> dict[str, Any]:
    return await _monitoring_poll(ctx, workdir, {})


async def _scenario_diff_full(
    ctx: BenchContext,
    tree: SyntheticTree,
    api: SyntheticApi,
    collector: MetricsCollector,
    workdir: Path,
    options: ScenarioOptions,
) -> dict[str, Any]:
    snapshot = await read_gramps_tree(
        collector.client,
        max_objects=600_000,
    )
    return {
        "records": len(snapshot.records),
        "issues": len(snapshot.issues),
    }


async def _scenario_diff_scoped(
    ctx: BenchContext,
    tree: SyntheticTree,
    api: SyntheticApi,
    collector: MetricsCollector,
    workdir: Path,
    options: ScenarioOptions,
) -> dict[str, Any]:
    handle = _pick_person(api, require_family=True)
    snapshot = await read_gramps_tree(
        collector.client,
        scope=TreeScope(root=handle, direction="both", generations=2),
        max_objects=100_000,
    )
    return {
        "anchor": handle,
        "records": len(snapshot.records),
        "issues": len(snapshot.issues),
    }


async def _semantic_index(ctx: BenchContext, *, full: bool) -> dict[str, Any]:
    return await gramps_semantic_index(ctx, full=full)


async def _scenario_semantic_index_full(
    ctx: BenchContext,
    tree: SyntheticTree,
    api: SyntheticApi,
    collector: MetricsCollector,
    workdir: Path,
    options: ScenarioOptions,
) -> dict[str, Any]:
    result = await _semantic_index(ctx, full=True)
    index_path = Path(str(result["index_path"]))
    return {
        "documents": int(result.get("total_documents") or 0),
        "embeddings": int(result.get("total_embeddings") or 0),
        "index_bytes": index_path.stat().st_size if index_path.exists() else 0,
        "fts_enabled": bool(result.get("fts_enabled")),
    }


async def _setup_semantic_incremental(
    ctx: BenchContext,
    tree: SyntheticTree,
    api: SyntheticApi,
    collector: MetricsCollector,
    workdir: Path,
    options: ScenarioOptions,
) -> None:
    await _semantic_index(ctx, full=True)


async def _setup_semantic_changed(
    ctx: BenchContext,
    tree: SyntheticTree,
    api: SyntheticApi,
    collector: MetricsCollector,
    workdir: Path,
    options: ScenarioOptions,
) -> None:
    await _semantic_index(ctx, full=True)
    handle = api.store.handles("note")[0]
    api.patch_record(
        "note",
        handle,
        {"text": {"string": ("Changed synthetic note body for incremental indexing.")}},
    )


async def _scenario_semantic_index_incremental(
    ctx: BenchContext,
    tree: SyntheticTree,
    api: SyntheticApi,
    collector: MetricsCollector,
    workdir: Path,
    options: ScenarioOptions,
) -> dict[str, Any]:
    result = await _semantic_index(ctx, full=False)
    return {
        "documents": int(result.get("total_documents") or 0),
        "counts": result.get("counts") or {},
        "warnings": len(result.get("warnings") or []),
    }


async def _scenario_semantic_index_changed(
    ctx: BenchContext,
    tree: SyntheticTree,
    api: SyntheticApi,
    collector: MetricsCollector,
    workdir: Path,
    options: ScenarioOptions,
) -> dict[str, Any]:
    result = await _semantic_index(ctx, full=False)
    return {
        "documents": int(result.get("total_documents") or 0),
        "counts": result.get("counts") or {},
        "warnings": len(result.get("warnings") or []),
        "changed": True,
    }


async def _scenario_semantic_embeddings(
    ctx: BenchContext,
    tree: SyntheticTree,
    api: SyntheticApi,
    collector: MetricsCollector,
    workdir: Path,
    options: ScenarioOptions,
) -> dict[str, Any]:
    result = await _semantic_index(ctx, full=True)
    index_path = Path(str(result["index_path"]))
    return {
        "documents": int(result.get("total_documents") or 0),
        "embeddings": int(result.get("total_embeddings") or 0),
        "embeddings_added": int(result.get("embeddings_added") or 0),
        "index_bytes": index_path.stat().st_size if index_path.exists() else 0,
    }


async def _setup_semantic_search(
    ctx: BenchContext,
    tree: SyntheticTree,
    api: SyntheticApi,
    collector: MetricsCollector,
    workdir: Path,
    options: ScenarioOptions,
) -> None:
    await _semantic_index(ctx, full=True)


async def _scenario_semantic_search(
    ctx: BenchContext,
    tree: SyntheticTree,
    api: SyntheticApi,
    collector: MetricsCollector,
    workdir: Path,
    options: ScenarioOptions,
) -> dict[str, Any]:
    result = await gramps_semantic_search(
        ctx,
        "synthetic census",
        mode="hybrid",
        limit=10,
    )
    return {
        "results": len(result.get("results") or []),
        "mode": result.get("mode"),
        "warnings": len(result.get("warnings") or []),
    }


async def _scenario_semantic_search_lexical(
    ctx: BenchContext,
    tree: SyntheticTree,
    api: SyntheticApi,
    collector: MetricsCollector,
    workdir: Path,
    options: ScenarioOptions,
) -> dict[str, Any]:
    result = await gramps_semantic_search(
        ctx,
        "synthetic census",
        mode="lexical",
        limit=10,
    )
    return {
        "results": len(result.get("results") or []),
        "mode": result.get("mode"),
        "warnings": len(result.get("warnings") or []),
    }


async def _scenario_semantic_search_semantic(
    ctx: BenchContext,
    tree: SyntheticTree,
    api: SyntheticApi,
    collector: MetricsCollector,
    workdir: Path,
    options: ScenarioOptions,
) -> dict[str, Any]:
    result = await gramps_semantic_search(
        ctx,
        "synthetic census",
        mode="semantic",
        limit=10,
    )
    return {
        "results": len(result.get("results") or []),
        "mode": result.get("mode"),
        "warnings": len(result.get("warnings") or []),
    }


async def _scenario_duplicates(
    ctx: BenchContext,
    tree: SyntheticTree,
    api: SyntheticApi,
    collector: MetricsCollector,
    workdir: Path,
    options: ScenarioOptions,
) -> dict[str, Any]:
    result = await gramps_find_duplicate_people(
        ctx,
        threshold=0.82,
        limit=20,
    )
    examined = int(result.get("examined") or 0)
    return {
        "examined": examined,
        "examined_pairs": examined * (examined - 1) // 2,
        "candidate_pairs": len(result.get("candidates") or []),
        "has_more": bool(result.get("has_more")),
    }


async def _scenario_cache(
    ctx: BenchContext,
    tree: SyntheticTree,
    api: SyntheticApi,
    collector: MetricsCollector,
    workdir: Path,
    options: ScenarioOptions,
) -> dict[str, Any]:
    client = collector.client
    handles = _person_handles(api, 20)

    async def fetch_all() -> None:
        for handle in handles:
            await client.get_json(f"/api/people/{handle}", params={"strip": "true"})

    async def timed(
        call: Callable[[], Awaitable[None]],
    ) -> tuple[float, int, int, int]:
        request_start = len(api.requests)
        logical_start = len(collector.logical)
        started = time.perf_counter()
        await call()
        elapsed = (time.perf_counter() - started) * 1000.0
        return (
            elapsed,
            len(api.requests) - request_start,
            len(collector.logical) - logical_start,
            request_start,
        )

    cold_ms, cold_http, cold_logical, cold_start = await timed(fetch_all)
    cache_before_warm = await client.cache_stats()
    warm_ms, warm_http, warm_logical, warm_start = await timed(fetch_all)
    cache_after_warm = await client.cache_stats()
    warm_hits = int(cache_after_warm.get("hits", 0)) - int(
        cache_before_warm.get("hits", 0)
    )
    warm_misses = int(cache_after_warm.get("misses", 0)) - int(
        cache_before_warm.get("misses", 0)
    )
    warm_lookups = warm_hits + warm_misses
    warm_hit_ratio = warm_hits / warm_lookups if warm_lookups else 0.0

    concurrent_handle = _person_handles(api, 200)[-1]
    request_start = len(api.requests)
    logical_start = len(collector.logical)
    # Force overlap so the no-single-flight baseline is visible.  Without
    # injected latency the mock transport can complete each request before
    # the next task starts, making a plain cache look like single-flight.
    original_latency = api.latency_ms
    api.latency_ms = max(original_latency, 5.0)
    started = time.perf_counter()
    try:
        await asyncio.gather(
            *(
                client.get_json(
                    f"/api/people/{concurrent_handle}",
                    params={"strip": "true"},
                )
                for _ in range(20)
            )
        )
    finally:
        api.latency_ms = original_latency
    concurrent_ms = (time.perf_counter() - started) * 1000.0
    concurrent_http = len(api.requests) - request_start
    concurrent_logical = len(collector.logical) - logical_start

    def phase_p95(start_index: int, end_index: int) -> float:
        durations = [
            float(record["duration_ms"])
            for record in api.requests[start_index:end_index]
        ]
        return _percentile(durations, 0.95)

    cold_p95 = phase_p95(cold_start, warm_start)
    warm_p95 = phase_p95(warm_start, request_start)
    concurrent_p95 = phase_p95(request_start, len(api.requests))
    return {
        "cold_http_requests": cold_http,
        "warm_http_requests": warm_http,
        "concurrent_http_requests": concurrent_http,
        "cold_logical_gets": cold_logical,
        "warm_logical_gets": warm_logical,
        "concurrent_logical_gets": concurrent_logical,
        "cold_wall_ms": round(cold_ms, 3),
        "warm_wall_ms": round(warm_ms, 3),
        "concurrent_wall_ms": round(concurrent_ms, 3),
        "cold_p95_ms": round(cold_p95, 3),
        "warm_p95_ms": round(warm_p95, 3),
        "concurrent_p95_ms": round(concurrent_p95, 3),
        "warm_cache_hit_ratio": round(warm_hit_ratio, 6),
        "phases": {
            "cold": {
                "wall_ms": round(cold_ms, 3),
                "p95_ms": round(cold_p95, 3),
                "http": cold_http,
            },
            "warm": {
                "wall_ms": round(warm_ms, 3),
                "p95_ms": round(warm_p95, 3),
                "http": warm_http,
            },
            "concurrent": {
                "wall_ms": round(concurrent_ms, 3),
                "p95_ms": round(concurrent_p95, 3),
                "http": concurrent_http,
            },
        },
        "phase_request_p95_ms": {
            "cold": round(cold_p95, 3),
            "warm": round(warm_p95, 3),
            "concurrent": round(concurrent_p95, 3),
        },
    }


async def _scenario_pagination(
    ctx: BenchContext,
    tree: SyntheticTree,
    api: SyntheticApi,
    collector: MetricsCollector,
    workdir: Path,
    options: ScenarioOptions,
) -> dict[str, Any]:
    items, truncated = await _read_all_type(
        collector.client, "person", max_objects=600_000
    )
    pages = [
        int(record["params"]["page"])
        for record in api.requests
        if record["path"] == "/api/people/"
        and record["params"].get("page", "").isdigit()
    ]
    people = int(tree.manifest["counts"]["person"])
    empty_pages = [page for page in pages if page > 1 and (page - 1) * 100 >= people]
    return {
        "people": len(items),
        "truncated": truncated,
        "page_count": len(pages),
        "pages": pages,
        "empty_pages": empty_pages,
    }


@dataclass(frozen=True, slots=True)
class Scenario:
    name: str
    description: str
    run: Callable[..., Awaitable[dict[str, Any]]]
    setup: Callable[..., Awaitable[None]] | None = None
    needs_embeddings: bool = False
    track_sql: bool = False
    applies_to: Callable[[TreeSpec], bool] = field(default=lambda spec: True)


SCENARIOS: dict[str, Scenario] = {
    "evidence": Scenario(
        "evidence", "Person evidence with citations and sources", _scenario_evidence
    ),
    "briefing": Scenario(
        "briefing", "Privacy-filtered person briefing", _scenario_briefing
    ),
    "family-group-sheet": Scenario(
        "family-group-sheet",
        "Family group sheet for a 12-member family",
        _scenario_family_group_sheet,
    ),
    "privacy-preview": Scenario(
        "privacy-preview",
        "Preview redaction over 50 people",
        _scenario_privacy_preview,
    ),
    "redacted-records": Scenario(
        "redacted-records",
        "Redacted records by explicit handles",
        _scenario_redacted_records,
    ),
    "redacted-records-page": Scenario(
        "redacted-records-page",
        "Redacted records by page",
        _scenario_redacted_records_page,
    ),
    "research-query": Scenario(
        "research-query", "Research query routed to briefing", _scenario_research_query
    ),
    "semantic-hits": Scenario(
        "semantic-hits",
        "Normalize 20 semantic hits",
        _scenario_semantic_hits,
    ),
    "duplicate-filter": Scenario(
        "duplicate-filter",
        "Privacy-filter duplicate candidates",
        _scenario_duplicate_filter,
    ),
    "monitoring-poll": Scenario(
        "monitoring-poll",
        "Poll 100 transactions for 10 subscriptions with payloads",
        _scenario_monitoring_poll,
    ),
    "monitoring-poll-minimal": Scenario(
        "monitoring-poll-minimal",
        "Poll 100 transactions for 10 subscriptions without payloads",
        _scenario_monitoring_poll_minimal,
    ),
    "diff-full": Scenario("diff-full", "Full tree read for diff", _scenario_diff_full),
    "diff-scoped": Scenario(
        "diff-scoped", "Scoped tree read for diff", _scenario_diff_scoped
    ),
    "semantic-index-full": Scenario(
        "semantic-index-full",
        "Full lexical semantic index build",
        _scenario_semantic_index_full,
        track_sql=True,
        applies_to=lambda spec: int(spec.people or 0) > 0,
    ),
    "semantic-index-incremental": Scenario(
        "semantic-index-incremental",
        "Unchanged incremental semantic index refresh",
        _scenario_semantic_index_incremental,
        setup=_setup_semantic_incremental,
        track_sql=True,
    ),
    "semantic-index-changed": Scenario(
        "semantic-index-changed",
        "Incremental semantic refresh after a one-record change",
        _scenario_semantic_index_changed,
        setup=_setup_semantic_changed,
        track_sql=True,
        applies_to=lambda spec: int(spec.people or 0) <= 10_000,
    ),
    "semantic-embeddings": Scenario(
        "semantic-embeddings",
        "Full index with embedding generation",
        _scenario_semantic_embeddings,
        needs_embeddings=True,
        track_sql=True,
        applies_to=lambda spec: int(spec.embedding_count or 0) > 0,
    ),
    "semantic-search": Scenario(
        "semantic-search",
        "Hybrid semantic search over embedded index",
        _scenario_semantic_search,
        setup=_setup_semantic_search,
        needs_embeddings=True,
        track_sql=True,
        applies_to=lambda spec: int(spec.embedding_count or 0) > 0,
    ),
    "semantic-search-lexical": Scenario(
        "semantic-search-lexical",
        "Lexical semantic search over the local index",
        _scenario_semantic_search_lexical,
        setup=_setup_semantic_search,
        track_sql=True,
    ),
    "semantic-search-semantic": Scenario(
        "semantic-search-semantic",
        "Vector semantic search over embedded index",
        _scenario_semantic_search_semantic,
        setup=_setup_semantic_search,
        needs_embeddings=True,
        track_sql=True,
        applies_to=lambda spec: int(spec.embedding_count or 0) > 0,
    ),
    "duplicates": Scenario(
        "duplicates",
        "Duplicate people discovery",
        _scenario_duplicates,
        applies_to=lambda spec: spec.profile in {"duplicates-2k", "duplicates-10k"},
    ),
    "cache": Scenario(
        "cache", "Cold, warm, and concurrent cache behavior", _scenario_cache
    ),
    "pagination": Scenario(
        "pagination", "Exact-multiple tree pagination", _scenario_pagination
    ),
}


class FixtureServer:
    """Loopback HTTP server exposing a :class:`SyntheticApi`."""

    def __init__(self, api: SyntheticApi) -> None:
        self.api = api
        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), self._make_handler())
        self._httpd.daemon_threads = True
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        host = str(self._httpd.server_address[0])
        port = int(self._httpd.server_address[1])
        return f"http://{host}:{port}"

    def _make_handler(self) -> type[BaseHTTPRequestHandler]:
        api = self.api

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self) -> None:  # noqa: N802
                self._handle()

            def do_POST(self) -> None:  # noqa: N802
                self._handle()

            def do_PUT(self) -> None:  # noqa: N802
                self._handle()

            def do_DELETE(self) -> None:  # noqa: N802
                self._handle()

            def _handle(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                address = getattr(self.server, "server_address")
                port = int(address[1])
                request = httpx.Request(
                    self.command,
                    f"http://127.0.0.1:{port}{self.path}",
                    content=body,
                    headers={
                        key: value
                        for key, value in self.headers.items()
                        if key.lower() != "host"
                    },
                )
                response = api.handle_sync(request)
                payload = response.content
                self.send_response(response.status_code)
                for key, value in response.headers.items():
                    if key.lower() in {"content-length", "connection"}:
                        continue
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                if payload:
                    self.wfile.write(payload)

            def log_message(self, *args: Any) -> None:
                return

        return Handler

    def __enter__(self) -> FixtureServer:
        self._thread.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=5)


def _budget_violations(
    budget: Budget,
    metrics: dict[str, Any],
    extra: dict[str, Any],
) -> list[str]:
    violations: list[str] = []

    def check_max(name: str, actual: Any, limit: Any) -> None:
        if limit is None or actual is None:
            return
        if float(actual) > float(limit):
            violations.append(f"{name}: {actual} > {limit}")

    def check_min(name: str, actual: Any, limit: Any) -> None:
        if limit is None or actual is None:
            return
        if float(actual) < float(limit):
            violations.append(f"{name}: {actual} < {limit}")

    check_max("http_requests", metrics.get("http_requests"), budget.max_http_requests)
    check_max("logical_gets", metrics.get("logical_gets"), budget.max_logical_gets)
    check_max(
        "duplicate_requests",
        metrics.get("duplicate_requests"),
        budget.max_duplicate_requests,
    )
    check_max(
        "embedding_requests",
        metrics.get("embedding_requests"),
        budget.max_embedding_requests,
    )
    check_max(
        "sql_statements",
        metrics.get("sql_statements"),
        budget.max_sql_statements,
    )
    if budget.max_sql_statements_per_document is not None:
        documents = extra.get("documents")
        if isinstance(documents, (int, float)) and documents > 0:
            check_max(
                "sql_statements_per_document",
                float(metrics.get("sql_statements", 0)) / float(documents),
                budget.max_sql_statements_per_document,
            )
    check_max(
        "empty_trailing_pages",
        metrics.get("empty_trailing_pages"),
        budget.max_empty_trailing_pages,
    )
    check_max("p95_ms", metrics.get("latency_p95_ms"), budget.max_p95_ms)
    check_max("cpu_seconds", metrics.get("cpu_seconds"), budget.max_cpu_seconds)
    check_max(
        "peak_rss_delta_mb",
        metrics.get("peak_rss_delta_mb"),
        budget.max_rss_mb,
    )
    check_max(
        "tracemalloc_peak_mb",
        metrics.get("tracemalloc_peak_mb"),
        budget.max_tracemalloc_mb,
    )
    check_max(
        "examined_pairs",
        extra.get("examined_pairs"),
        budget.max_examined_pairs,
    )
    check_min(
        "docs_per_second",
        extra.get("docs_per_second"),
        budget.min_docs_per_second,
    )
    check_min(
        "cache_hit_ratio",
        extra.get("warm_cache_hit_ratio", metrics.get("cache_hit_ratio")),
        budget.min_cache_hit_ratio,
    )
    check_max("warm_p95_ms", extra.get("warm_p95_ms"), budget.max_warm_p95_ms)
    check_max(
        "warm_http_requests",
        extra.get("warm_http_requests"),
        budget.max_warm_http_requests,
    )
    check_max(
        "concurrent_http_requests",
        extra.get("concurrent_http_requests"),
        budget.max_concurrent_http_requests,
    )
    return violations


def _scenario_for_profile(name: str, spec: TreeSpec) -> bool:
    scenario = SCENARIOS[name]
    return bool(scenario.applies_to(spec))


def applicable_scenarios(spec: TreeSpec) -> list[str]:
    return [name for name in SCENARIO_NAMES if _scenario_for_profile(name, spec)]


async def run_scenario(
    name: str,
    *,
    tree_dir: str | Path,
    workdir: str | Path,
    options: ScenarioOptions,
) -> dict[str, Any]:
    """Run one scenario in the current process and return its result."""

    if name not in SCENARIOS:
        raise ValueError(f"Unknown scenario: {name}")
    scenario = SCENARIOS[name]
    tree = SyntheticTree.load(tree_dir)
    api = SyntheticApi(tree, latency_ms=options.latency_ms)
    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)

    server: FixtureServer | None = None
    if options.transport == "http" or scenario.needs_embeddings:
        server = FixtureServer(api)
        server.__enter__()
    try:
        api_url = (
            server.url
            if options.transport == "http" and server
            else "http://gramps.test"
        )
        embedding_url = server.url if scenario.needs_embeddings and server else None
        settings = _make_settings(
            tree,
            workdir,
            api_url=api_url,
            embedding_url=embedding_url,
            cache_ttl=60.0 if name == "cache" else 0.0,
            options=options,
        )
        transport = (
            None
            if options.transport == "http"
            else httpx.MockTransport(api.handle_async)
        )
        client = GrampsClient(settings, transport=transport)
        if not options.production_throttle:
            client._min_interval = 0.0
        ctx = BenchContext(client, settings)
        collector = MetricsCollector(
            api,
            client,
            track_sql=scenario.track_sql,
            track_memory=options.track_memory,
        )
        collector.attach()
        try:
            if scenario.setup is not None:
                await scenario.setup(ctx, tree, api, collector, workdir, options)
            api.reset()
            collector.logical.clear()
            await collector.start()
            extra = await scenario.run(ctx, tree, api, collector, workdir, options)
            metrics = await collector.stop()
        finally:
            collector.close()
            await client.aclose()
    finally:
        if server is not None:
            server.__exit__(None, None, None)

    documents = extra.get("documents") if isinstance(extra, dict) else None
    if isinstance(documents, (int, float)) and documents > 0:
        metrics["sql_statements_per_document"] = round(
            float(metrics.get("sql_statements", 0)) / float(documents), 6
        )
        if metrics["wall_ms"] > 0:
            extra["docs_per_second"] = round(
                float(documents) / (metrics["wall_ms"] / 1000.0), 3
            )
    budget = resolve_budget(
        name,
        options.profile,
        counts=tree.manifest["counts"],
        page_size=options.semantic_page_size,
        embedding_count=int(tree.spec.embedding_count or 0),
        embedding_batch_size=options.embedding_batch_size,
    )
    violations = _budget_violations(budget, metrics, extra)
    return {
        "scenario": name,
        "profile": options.profile,
        "description": scenario.description,
        "metrics": metrics,
        "extra": extra,
        "budget": {
            key: value for key, value in asdict(budget).items() if value is not None
        },
        "budget_violations": violations,
    }


def _worker_main(args: Any) -> int:
    result = asyncio.run(
        run_scenario(
            args.worker_scenario,
            tree_dir=args.worker_tree,
            workdir=args.worker_workdir,
            options=ScenarioOptions(
                profile=args.profile,
                transport=args.transport,
                latency_ms=args.latency_ms,
                production_throttle=args.production_throttle,
                track_memory=not args.no_tracemalloc,
                embedding_batch_size=args.embedding_batch_size,
                semantic_page_size=args.semantic_page_size,
            ),
        )
    )
    Path(args.worker_output).write_text(
        json.dumps(result, sort_keys=True) + "\n", encoding="utf-8"
    )
    return 0


def _select_median_run(runs: list[dict[str, Any]]) -> dict[str, Any]:
    if len(runs) == 1:
        return runs[0]
    ordered = sorted(
        runs,
        key=lambda item: item.get("metrics", {}).get("wall_ms", float("inf")),
    )
    return ordered[len(ordered) // 2]


def _run_identity(
    *,
    profile: str,
    options: ScenarioOptions,
    tree_manifest: dict[str, Any],
) -> dict[str, Any]:
    spec_payload = json.dumps(
        tree_manifest.get("spec", {}), sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return {
        "profile": profile,
        "transport": options.transport,
        "latency_ms": options.latency_ms,
        "production_throttle": options.production_throttle,
        "semantic_page_size": options.semantic_page_size,
        "embedding_batch_size": options.embedding_batch_size,
        "generator_version": tree_manifest.get("generator_version", GENERATOR_VERSION),
        "seed": tree_manifest.get("seed"),
        "spec_sha256": hashlib.sha256(spec_payload).hexdigest(),
    }


def _compare_baseline(
    current: dict[str, Any],
    baseline: dict[str, Any],
    *,
    latency_tolerance: float,
    memory_tolerance: float,
) -> dict[str, Any]:
    identity_mismatches: list[str] = []
    current_identity = current.get("run_identity", {})
    baseline_identity = baseline.get("run_identity", {})
    for key in (
        "profile",
        "transport",
        "latency_ms",
        "production_throttle",
        "semantic_page_size",
        "embedding_batch_size",
        "generator_version",
        "seed",
        "spec_sha256",
    ):
        if key not in baseline_identity:
            identity_mismatches.append(f"{key}: missing from baseline")
        elif baseline_identity.get(key) != current_identity.get(key):
            identity_mismatches.append(
                f"{key}: baseline={baseline_identity.get(key)!r} "
                f"current={current_identity.get(key)!r}"
            )

    baseline_scenarios = {
        item["scenario"]: item for item in baseline.get("scenarios", [])
    }
    comparisons: dict[str, Any] = {}
    regressions: list[str] = []
    for result in current.get("scenarios", []):
        name = result["scenario"]
        previous = baseline_scenarios.get(name)
        if previous is None:
            continue
        current_metrics = result["metrics"]
        previous_metrics = previous.get("metrics", {})
        scenario_comparison: dict[str, Any] = {}
        for metric in (
            "wall_ms",
            "latency_p95_ms",
            "cpu_seconds",
            "peak_rss_delta_mb",
            "http_requests",
            "logical_gets",
            "sql_statements",
        ):
            old = previous_metrics.get(metric)
            new = current_metrics.get(metric)
            if not isinstance(old, (int, float)) or not isinstance(new, (int, float)):
                continue
            change = None if old == 0 else (new - old) / old
            scenario_comparison[metric] = {
                "baseline": old,
                "current": new,
                "change_ratio": change,
            }
            if metric in {"wall_ms", "latency_p95_ms"} and change is not None:
                if change > latency_tolerance:
                    regressions.append(
                        f"{name}.{metric}: +{change:.1%} "
                        f"(tolerance {latency_tolerance:.0%})"
                    )
            elif metric == "peak_rss_delta_mb" and change is not None:
                if change > memory_tolerance:
                    regressions.append(
                        f"{name}.{metric}: +{change:.1%} "
                        f"(tolerance {memory_tolerance:.0%})"
                    )
            elif metric in {"http_requests", "logical_gets", "sql_statements"}:
                if new > old:
                    regressions.append(f"{name}.{metric}: {old} -> {new}")
        comparisons[name] = scenario_comparison
    return {
        "identity_mismatches": identity_mismatches,
        "scenarios": comparisons,
        "regressions": regressions,
    }


def run_suite(
    *,
    profile: str,
    scenarios: Sequence[str],
    repetitions: int,
    options: ScenarioOptions,
    output: Path | None,
    baseline: Path | None,
    assert_budgets: bool,
    latency_tolerance: float,
    memory_tolerance: float,
    keep_tree: bool,
    tree_dir: Path | None,
) -> dict[str, Any]:
    """Run scenarios in isolated subprocesses and aggregate the results."""

    spec = TreeSpec.for_profile(profile)
    selected = list(scenarios) or applicable_scenarios(spec)
    expanded: list[str] = []
    for name in selected:
        expanded.extend(SCENARIO_GROUPS.get(name, (name,)))
    selected = expanded
    unknown = [name for name in selected if name not in SCENARIOS]
    if unknown:
        raise ValueError(f"Unknown scenario(s): {', '.join(unknown)}")
    skipped = [name for name in selected if not _scenario_for_profile(name, spec)]
    selected = [name for name in selected if name not in skipped]

    owned_temp: tempfile.TemporaryDirectory[str] | None = None
    if tree_dir is None:
        owned_temp = tempfile.TemporaryDirectory(prefix="gramps-bench-")
        tree_path = Path(owned_temp.name) / "tree"
        generate(spec, tree_path)
    else:
        tree_path = Path(tree_dir)
        if not (tree_path / "manifest.json").is_file():
            generate(spec, tree_path)
    tree_manifest = json.loads((tree_path / "manifest.json").read_text("utf-8"))

    work_root = Path(tempfile.mkdtemp(prefix="gramps-bench-work-"))
    results: list[dict[str, Any]] = []
    try:
        for name in selected:
            runs: list[dict[str, Any]] = []
            for repetition in range(max(1, repetitions)):
                workdir = work_root / f"{name}-{repetition}"
                workdir.mkdir(parents=True, exist_ok=True)
                worker_output = work_root / f"{name}-{repetition}.json"
                command = [
                    sys.executable,
                    "-m",
                    "benchmarks",
                    "--_worker-scenario",
                    name,
                    "--_worker-tree",
                    str(tree_path),
                    "--_worker-workdir",
                    str(workdir),
                    "--_worker-output",
                    str(worker_output),
                    "--profile",
                    profile,
                    "--transport",
                    options.transport,
                    "--latency-ms",
                    str(options.latency_ms),
                    "--embedding-batch-size",
                    str(options.embedding_batch_size),
                    "--semantic-page-size",
                    str(options.semantic_page_size),
                ]
                if options.production_throttle:
                    command.append("--production-throttle")
                if not options.track_memory:
                    command.append("--no-tracemalloc")
                completed = subprocess_run(command)
                if completed.returncode != 0 or not worker_output.is_file():
                    runs.append(
                        {
                            "scenario": name,
                            "profile": profile,
                            "error": completed.stderr.strip()
                            or completed.stdout.strip()
                            or f"worker exited {completed.returncode}",
                            "metrics": {},
                            "extra": {},
                            "budget_violations": ["worker failed"],
                        }
                    )
                    continue
                runs.append(json.loads(worker_output.read_text("utf-8")))
            selected_run = _select_median_run(runs)
            if len(runs) > 1:
                # Copy before attaching the run list: the median run is
                # itself an element of ``runs`` and would otherwise create a
                # circular reference.
                selected_run = dict(selected_run)
                selected_run["repetitions"] = runs
            results.append(selected_run)
    finally:
        if owned_temp is not None and not keep_tree:
            owned_temp.cleanup()
        if not keep_tree:
            import shutil

            shutil.rmtree(work_root, ignore_errors=True)

    payload: dict[str, Any] = {
        "generator": {
            "profile": profile,
            "spec": spec.resolved_dict(),
            "tree_dir": str(tree_path) if keep_tree else None,
        },
        "run_identity": _run_identity(
            profile=profile,
            options=options,
            tree_manifest=tree_manifest,
        ),
        "scenarios": results,
        "skipped": skipped,
    }
    if baseline is not None:
        payload["baseline"] = _compare_baseline(
            payload,
            json.loads(Path(baseline).read_text("utf-8")),
            latency_tolerance=latency_tolerance,
            memory_tolerance=memory_tolerance,
        )
    if output is not None:
        output.write_text(
            json.dumps(payload, sort_keys=True, indent=2) + "\n",
            encoding="utf-8",
        )
    if assert_budgets:
        failures = [
            f"{item['scenario']}: {violation}"
            for item in results
            for violation in item.get("budget_violations", [])
        ]
        if baseline is not None:
            failures.extend(payload["baseline"]["regressions"])
            failures.extend(
                f"baseline identity: {mismatch}"
                for mismatch in payload["baseline"]["identity_mismatches"]
            )
        payload["budget_failures"] = failures
    return payload


def subprocess_run(command: Sequence[str]) -> Any:
    import subprocess

    # Production code uses sets in several traversal paths.  A fixed hash
    # seed keeps request counts (and therefore budget checks) reproducible
    # across worker processes.
    env = dict(os.environ)
    env["PYTHONHASHSEED"] = "0"
    return subprocess.run(
        list(command),
        cwd=Path(__file__).resolve().parent.parent,
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )


def format_summary(payload: dict[str, Any]) -> str:
    lines = []
    header = (
        f"{'scenario':28} {'http':>6} {'logical':>8} {'dup':>4} "
        f"{'p95_ms':>9} {'rss_mb':>8} {'sql':>8} {'budget':>7}"
    )
    lines.append(header)
    lines.append("-" * len(header))
    for result in payload.get("scenarios", []):
        metrics = result.get("metrics", {})
        violations = result.get("budget_violations", [])
        lines.append(
            f"{result['scenario']:28} "
            f"{metrics.get('http_requests', 0):>6} "
            f"{metrics.get('logical_gets', 0):>8} "
            f"{metrics.get('duplicate_requests', 0):>4} "
            f"{metrics.get('latency_p95_ms', 0):>9.2f} "
            f"{metrics.get('peak_rss_mb', 0):>8.1f} "
            f"{metrics.get('sql_statements', 0):>8} "
            f"{'FAIL' if violations else 'ok':>7}"
        )
        for violation in violations:
            lines.append(f"    {violation}")
    if payload.get("skipped"):
        lines.append(f"skipped: {', '.join(payload['skipped'])}")
    return "\n".join(lines)


__all__ = [
    "BenchContext",
    "FixtureServer",
    "MetricsCollector",
    "SCENARIOS",
    "SCENARIO_GROUPS",
    "SCENARIO_NAMES",
    "Scenario",
    "ScenarioOptions",
    "applicable_scenarios",
    "format_summary",
    "normalize_route",
    "run_scenario",
    "run_suite",
]

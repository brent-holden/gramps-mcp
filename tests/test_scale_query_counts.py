"""Deterministic HTTP request-count checks for the scale phase 1 client.

These tests count actual transport requests separately from logical GETs so
single-flight, batch deduplication, and exact pagination cannot regress into
N+1 behavior.
"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest

from gramps_mcp.client import GrampsClient
from gramps_mcp.config import Settings


@pytest.fixture
def anyio_backend():
    return "asyncio"


def make_settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "api_url": "http://gramps.test",
        "access_token": "token",
        "cache_ttl": 60.0,
    }
    values.update(overrides)
    return Settings(**values)


@pytest.mark.anyio
async def test_concurrent_identical_gets_make_one_http_request():
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.01)
        return httpx.Response(200, json={"handle": "p1"})

    client = GrampsClient(make_settings(), transport=httpx.MockTransport(handler))
    client._min_interval = 0
    try:
        results = await asyncio.gather(
            *(client.get_json("/api/people/p1") for _ in range(20))
        )
        stats = await client.cache_stats()
    finally:
        await client.aclose()

    assert calls == 1
    assert len(results) == 20
    assert stats["inflight_shares"] == 19


@pytest.mark.anyio
async def test_get_many_duplicate_handles_make_unique_requests():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        handle = request.url.path.rsplit("/", 1)[-1]
        calls.append(handle)
        return httpx.Response(200, json={"handle": handle})

    client = GrampsClient(
        make_settings(cache_ttl=0),
        transport=httpx.MockTransport(handler),
    )
    client._min_interval = 0
    try:
        requests = [
            ("/api/people/p1", None),
            ("/api/people/p1", None),
            ("/api/people/p2", None),
            ("/api/people/p2", None),
            ("/api/people/p1", None),
        ]
        results = await client.get_many_json(requests)
        stats = await client.cache_stats()
    finally:
        await client.aclose()

    assert sorted(calls) == ["p1", "p2"]
    assert [item.data["handle"] for item in results] == [
        "p1",
        "p1",
        "p2",
        "p2",
        "p1",
    ]
    assert stats["deduped_requests"] == 3


@pytest.mark.anyio
async def test_exact_multiple_pagination_has_no_empty_trailing_page():
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["page"])
        pagesize = int(request.url.params["pagesize"])
        calls.append(page)
        total = 200
        start = (page - 1) * pagesize
        items = [
            {"handle": f"p{index}"}
            for index in range(start, min(start + pagesize, total))
        ]
        return httpx.Response(200, json=items, headers={"X-Total-Count": str(total)})

    client = GrampsClient(
        make_settings(cache_ttl=0),
        transport=httpx.MockTransport(handler),
    )
    client._min_interval = 0
    try:
        pages = [
            payload
            async for payload in client.iter_list_pages(
                "/api/people/", page_size=100, use_cache=False
            )
        ]
    finally:
        await client.aclose()

    assert calls == [1, 2]
    assert [len(payload["items"]) for payload in pages] == [100, 100]


# ---------------------------------------------------------------------------
# Phase 2 structural batching regressions


def _request_key(record):
    return (
        record["method"],
        record["path"],
        tuple(sorted(record["params"].items())),
        record.get("body_sha256", ""),
    )


def _route_count(api, suffix):
    return sum(1 for record in api.requests if record["path"].endswith(suffix))


@pytest.fixture(scope="module")
def ci_tree():
    from benchmarks.synthetic_tree import TreeSpec, generate

    return generate(TreeSpec.for_profile("ci"))


def _bench_client(tree, workdir, *, cache_ttl=0.0):
    from benchmarks.harness import BenchContext, ScenarioOptions, _make_settings
    from benchmarks.synthetic_tree import SyntheticApi

    api = SyntheticApi(tree)
    settings = _make_settings(
        tree,
        workdir,
        api_url="http://gramps.test",
        embedding_url=None,
        cache_ttl=cache_ttl,
        options=ScenarioOptions(),
    )
    client = GrampsClient(settings, transport=httpx.MockTransport(api.handle_async))
    client._min_interval = 0.0
    return api, client, BenchContext(client, settings)


def _person_with_family(api):
    for handle in api.store.handles("person"):
        person = api.store.get("person", handle)
        if person and (person.get("family_list") or person.get("parent_family_list")):
            return handle
    return api.store.handles("person")[0]


@pytest.mark.anyio
async def test_person_evidence_uses_one_batch_per_type(ci_tree, tmp_path):
    from gramps_mcp.evidence import gramps_get_person_evidence

    api, client, ctx = _bench_client(ci_tree, tmp_path)
    try:
        api.reset()
        await gramps_get_person_evidence(
            ctx,
            _person_with_family(api),
            include_family=True,
            include_notes=True,
            include_media=False,
            max_citations=100,
        )
    finally:
        await client.aclose()

    keys = [_request_key(record) for record in api.requests]
    assert len(api.requests) <= 9
    assert len(keys) == len(set(keys))


@pytest.mark.anyio
async def test_family_group_sheet_shares_union_of_member_records(ci_tree, tmp_path):
    from gramps_mcp.privacy import PrivacyPolicy
    from gramps_mcp.research_assistant import gramps_get_family_group_sheet

    api, client, ctx = _bench_client(ci_tree, tmp_path)
    family = api.store.handles("family")[0]
    try:
        api.reset()
        await gramps_get_family_group_sheet(
            ctx,
            family_handle=family,
            max_citations=100,
            max_members=12,
            policy=PrivacyPolicy(),
        )
    finally:
        await client.aclose()

    keys = [_request_key(record) for record in api.requests]
    assert len(api.requests) <= 35
    assert len(keys) == len(set(keys))
    living = [
        record["path"]
        for record in api.requests
        if record["path"].startswith("/api/living/")
    ]
    assert len(living) == len(set(living))


@pytest.mark.anyio
async def test_semantic_hit_normalization_batches_record_fetches(ci_tree, tmp_path):
    from gramps_mcp.privacy import PrivacyPolicy
    from gramps_mcp.research_assistant import _normalize_semantic_hits

    api, client, ctx = _bench_client(ci_tree, tmp_path)
    handles = api.store.handles("person")[:20]
    items = [
        {"object_type": "person", "handle": handle, "score": 1.0} for handle in handles
    ]
    try:
        api.reset()
        hits, _truncated = await _normalize_semantic_hits(
            ctx, items, policy=PrivacyPolicy(), limit=20
        )
    finally:
        await client.aclose()

    assert len(hits) <= 20
    assert len(api.requests) <= 21
    assert _route_count(api, "/api/people/") == 1


@pytest.mark.anyio
async def test_redacted_records_by_handle_use_list_batching(ci_tree, tmp_path):
    from gramps_mcp.privacy import PrivacyPolicy, gramps_get_redacted_records

    api, client, ctx = _bench_client(ci_tree, tmp_path)
    handles = api.store.handles("person")[:50]
    try:
        api.reset()
        result = await gramps_get_redacted_records(
            ctx,
            "person",
            handles=handles,
            policy=PrivacyPolicy(),
        )
    finally:
        await client.aclose()

    assert result["total"] == 50
    assert 1 <= _route_count(api, "/api/people/") <= 4
    assert not any(
        record["path"].startswith("/api/people/p") for record in api.requests
    )
    keys = [_request_key(record) for record in api.requests]
    assert len(keys) == len(set(keys))


@pytest.mark.anyio
async def test_monitoring_fanout_is_independent_of_subscriptions(ci_tree, tmp_path):
    from gramps_mcp.monitor_store import MonitorStore
    from gramps_mcp.monitoring import SubscriptionFilter, poll_subscriptions

    api, client, ctx = _bench_client(ci_tree, tmp_path)
    store = MonitorStore(tmp_path / "monitor.sqlite3")
    store.initialize("tree-bench")
    filter_json = SubscriptionFilter().model_dump_json()
    for index in range(10):
        store.create_subscription(
            name=f"bench-{index}",
            filter_json=filter_json,
            transaction_cursor=0,
            subscription_id=f"sub{index:02d}",
        )
    try:
        api.reset()
        await poll_subscriptions(ctx, store, publish=False)
    finally:
        await client.aclose()

    assert len(api.requests) <= 32
    keys = [_request_key(record) for record in api.requests]
    assert len(keys) == len(set(keys))


@pytest.mark.anyio
async def test_scoped_diff_read_uses_handle_batches(ci_tree, tmp_path):
    from gramps_mcp.tree_reader import TreeScope, read_gramps_tree

    api, client, ctx = _bench_client(ci_tree, tmp_path)
    root = api.store.handles("person")[0]
    try:
        api.reset()
        await read_gramps_tree(client, scope=TreeScope(root=root))
    finally:
        await client.aclose()

    assert len(api.requests) <= 64
    list_calls = [
        record
        for record in api.requests
        if record["path"].endswith("/") and record["params"].get("handles")
    ]
    assert list_calls


@pytest.mark.anyio
async def test_incremental_semantic_index_uses_one_listing_scan(ci_tree, tmp_path):
    from gramps_mcp.semantic import gramps_semantic_index

    api, client, ctx = _bench_client(ci_tree, tmp_path)
    try:
        await gramps_semantic_index(ctx, full=True)
        full_requests = len(api.requests)
        api.reset()
        await gramps_semantic_index(ctx, full=False)
        incremental_requests = len(api.requests)
    finally:
        await client.aclose()

    assert incremental_requests == full_requests
    keys = [_request_key(record) for record in api.requests]
    assert len(keys) == len(set(keys))


def test_blocked_duplicate_candidates_match_exhaustive(ci_tree):
    from gramps_mcp.quality import (
        _DUPLICATE_SELECTS,
        _blocked_candidate_pairs,
        _duplicate_evidence,
        _normalize_duplicate_record,
        _pair_upper_bound,
    )
    from benchmarks.synthetic_tree import SyntheticApi

    api = SyntheticApi(ci_tree)
    raw = list(api.store.iter_type("person"))
    projected = [
        api._project_query("person", record, _DUPLICATE_SELECTS["person"])
        for record in raw
    ]
    records = [_normalize_duplicate_record("person", record) for record in projected]
    threshold = 0.82
    required = threshold - 0.00005
    blocked = _blocked_candidate_pairs("person", records, threshold)
    expected = set()
    for left in range(len(records)):
        for right in range(left + 1, len(records)):
            score, _evidence = _duplicate_evidence(
                "person", records[left], records[right]
            )
            if score >= threshold:
                expected.add((left, right))
    actual = set()
    for code in blocked:
        left, right = divmod(code, len(records))
        if _pair_upper_bound("person", records[left], records[right]) >= required:
            score, _evidence = _duplicate_evidence(
                "person", records[left], records[right]
            )
            if score >= threshold:
                actual.add((left, right))
    assert actual == expected


@pytest.mark.anyio
async def test_duplicate_people_paginates_past_one_thousand(tmp_path):
    from gramps_mcp.quality import gramps_find_duplicate_people
    from benchmarks.synthetic_tree import TreeSpec, generate

    tree = generate(TreeSpec.for_profile("duplicates-2k"))
    api, client, ctx = _bench_client(tree, tmp_path)
    try:
        api.reset()
        result = await gramps_find_duplicate_people(
            ctx, threshold=0.82, limit=5, scan_limit=2000
        )
    finally:
        await client.aclose()

    assert result["examined"] == 2000
    assert result["has_more"] is False
    assert _route_count(api, "/api/people/query/") == 2
    assert result["candidate_pairs"] >= 0

# mypy: disable-error-code="import-untyped"

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from benchmarks.budgets import resolve_budget
from benchmarks.harness import (
    ScenarioOptions,
    _compare_baseline,
    _current_rss_mb,
    _RssSampler,
    run_scenario,
    run_suite,
)
from benchmarks.synthetic_tree import (
    GENERATOR_VERSION,
    OBJECT_TYPES,
    RecordStore,
    SyntheticApi,
    SyntheticTree,
    TreeSpec,
    _cluster_for_family,
    _cluster_for_person,
    generate,
    planned_counts,
)
from gramps_mcp.quality import _duplicate_score, _normalize_duplicate_record
from gramps_mcp.research_log import MARKER, is_research_log, parse_entry


def _small_spec(seed: int = 42, **overrides: Any) -> TreeSpec:
    values: dict[str, Any] = {"profile": "ci", "people": 250, "seed": seed}
    values.update(overrides)
    return TreeSpec(**values)


def test_profile_defaults_and_derived_counts() -> None:
    ci = TreeSpec.for_profile("ci")
    assert ci.people == 1_000
    assert ci.embedding_count == 512
    assert ci.embedding_dimensions == 64

    medium = TreeSpec.for_profile("medium")
    assert medium.people == 10_000
    assert medium.embedding_count == 20_000
    assert medium.embedding_dimensions == 768

    large = TreeSpec.for_profile("large")
    assert large.people == 100_000
    assert planned_counts(large)["person"] == 100_000
    assert planned_counts(large)["event"] > 200_000

    duplicates = TreeSpec.for_profile("duplicates-2k")
    assert duplicates.people == 2_000
    assert duplicates.embedding_count == 0
    assert TreeSpec.for_profile("duplicates-10k").people == 10_000


def test_same_seed_and_spec_are_byte_identical(tmp_path: Path) -> None:
    spec = _small_spec()
    first = generate(spec, tmp_path / "first")
    second = generate(spec, tmp_path / "second")

    assert first.manifest == second.manifest
    assert first.manifest["generator_version"] == GENERATOR_VERSION
    for filename in first.manifest["files"]:
        assert (first.directory / filename).read_bytes() == (
            second.directory / filename
        ).read_bytes()


def test_different_seed_changes_manifest_and_records(tmp_path: Path) -> None:
    first = generate(_small_spec(seed=1), tmp_path / "first")
    second = generate(_small_spec(seed=2), tmp_path / "second")

    assert first.manifest != second.manifest
    assert (
        first.manifest["files"]["person.jsonl"]["sha256"]
        != second.manifest["files"]["person.jsonl"]["sha256"]
    )


def test_manifest_hashes_counts_and_files(tmp_path: Path) -> None:
    tree = generate(_small_spec(), tmp_path / "tree")
    assert tree.verify()

    expected_files = {f"{object_type}.jsonl" for object_type in OBJECT_TYPES}
    expected_files.add("manifest.json")
    assert {path.name for path in tree.directory.iterdir()} == expected_files

    for object_type in OBJECT_TYPES:
        filename = f"{object_type}.jsonl"
        info = tree.manifest["files"][filename]
        with (tree.directory / filename).open("rb") as handle:
            lines = sum(1 for _ in handle)
        assert lines == tree.manifest["counts"][object_type]
        assert info["records"] == tree.manifest["counts"][object_type]

    # Small test trees must stay small; large artifacts belong in temp dirs.
    total_bytes = sum(
        (tree.directory / filename).stat().st_size
        for filename in tree.manifest["files"]
    )
    assert total_bytes < 5 * 1024 * 1024


def test_duplicate_ground_truth_matches_exhaustive_scoring(
    tmp_path: Path,
) -> None:
    spec = _small_spec(
        profile="duplicates-2k",
        people=500,
        duplicate_rate=0.05,
        seed=7,
    )
    tree = generate(spec, tmp_path / "tree")
    api = SyntheticApi(tree)
    payload = api._query_records(
        "person",
        {
            "select": [
                "handle",
                "gramps_id",
                "primary_name.first_name",
                "primary_name.surname_list[0].surname",
                "birth.date",
                "death.date",
                "birth.place.title",
            ],
            "limit": 1_000,
        },
    )
    records = {
        item["handle"]: _normalize_duplicate_record("person", item)
        for item in payload["items"]
    }

    expected = tree.expected_pairs("person")
    assert expected
    for left, right in expected:
        score = _duplicate_score(records[left], records[right])
        assert score >= 0.82, (left, right, score)

    controls = tree.manifest["expected_duplicate_pairs"]["controls"]
    assert controls
    for left, right in controls:
        score = _duplicate_score(records[left], records[right])
        assert score < 0.82, (left, right, score)


def test_cross_type_duplicate_ground_truth(tmp_path: Path) -> None:
    tree = generate(
        _small_spec(people=500, duplicate_rate=0.05, seed=11),
        tmp_path / "tree",
    )
    for object_type in ("place", "source"):
        pairs = tree.expected_pairs(object_type)
        assert pairs
        for left, right in pairs:
            left_record = tree.get(object_type, left)
            right_record = tree.get(object_type, right)
            assert left_record is not None
            assert right_record is not None
            if object_type == "place":
                assert left_record["name"] == right_record["name"]
            else:
                assert left_record["title"] == right_record["title"]
                assert left_record["author"] == right_record["author"]


def test_private_and_dangling_references_are_planted(tmp_path: Path) -> None:
    tree = generate(
        _small_spec(private_rate=0.25, dangling_rate=1.0),
        tmp_path / "tree",
    )
    assert any(record.get("private") is True for record in tree.iter_records("person"))
    assert any(
        ref.get("ref", "").startswith("missing_event_")
        for record in tree.iter_records("person")
        for ref in record.get("event_ref_list", [])
    )
    assert any(
        ref.get("ref", "").startswith("missing_person_")
        for record in tree.iter_records("family")
        for ref in record.get("child_ref_list", [])
    )
    assert any(
        record.get("place", "").startswith("missing_place_")
        for record in tree.iter_records("event")
    )
    assert any(
        record.get("source_handle", "").startswith("missing_source_")
        for record in tree.iter_records("citation")
    )
    assert tree.manifest["planted"]["missing_reference_examples"]


def test_research_log_markers_include_valid_and_malformed(tmp_path: Path) -> None:
    tree = generate(_small_spec(people=500), tmp_path / "tree")
    valid = 0
    malformed = 0
    for note in tree.iter_records("note"):
        text = note["text"]["string"]
        if not is_research_log(text):
            continue
        try:
            entry = parse_entry(text)
        except ValueError:
            malformed += 1
        else:
            assert entry["objective"]
            valid += 1
    assert valid > 0
    assert malformed > 0
    assert valid == tree.manifest["planted"]["research_log_notes"]["valid"]
    assert malformed == tree.manifest["planted"]["research_log_notes"]["malformed"]
    assert any(MARKER in note["text"]["string"] for note in tree.iter_records("note"))


def test_record_store_lazy_matches_eager(tmp_path: Path) -> None:
    tree = generate(_small_spec(), tmp_path / "tree")
    eager = RecordStore(tree)
    lazy = RecordStore(tree, eager_limit=0)
    assert not lazy.eager
    for object_type in OBJECT_TYPES:
        assert lazy.handles(object_type) == eager.handles(object_type)
        for handle in eager.handles(object_type)[:5]:
            assert lazy.get(object_type, handle) == eager.get(object_type, handle)
        assert len(list(lazy.iter_type(object_type))) == len(
            list(eager.iter_type(object_type))
        )


def test_gramps_json_export_is_valid(tmp_path: Path) -> None:
    tree = generate(_small_spec(), tmp_path / "tree")
    destination = tree.write_gramps_json(tmp_path / "export.json")
    payload = json.loads(destination.read_text("utf-8"))
    assert isinstance(payload, list)
    assert len(payload) == sum(tree.manifest["counts"].values())


def test_fixture_list_object_living_query_and_embedding(tmp_path: Path) -> None:
    tree = generate(_small_spec(), tmp_path / "tree")
    api = SyntheticApi(tree)

    async def exercise() -> None:
        transport = httpx.MockTransport(api.handle_async)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://gramps.test"
        ) as client:
            response = await client.get(
                "/api/people/", params={"page": 1, "pagesize": 10}
            )
            assert response.status_code == 200
            assert len(response.json()) == 10
            assert int(response.headers["X-Total-Count"]) == 250

            handles = [f"p{index:08d}" for index in range(3)]
            response = await client.get(
                "/api/people/",
                params={
                    "handles": ",".join(handles),
                    "keys": "handle,private",
                    "pagesize": 10,
                },
            )
            payload = response.json()
            assert {item["handle"] for item in payload} == set(handles)
            assert all(set(item) <= {"handle", "private"} for item in payload)

            response = await client.get("/api/people/p00000000")
            assert response.status_code == 200
            etag = response.headers["ETag"]
            cached = await client.get(
                "/api/people/p00000000",
                headers={"If-None-Match": etag},
            )
            assert cached.status_code == 304

            response = await client.get("/api/living/p00000000")
            assert response.status_code == 200
            assert isinstance(response.json()["living"], bool)

            query = {
                "select": [
                    "handle",
                    "primary_name.first_name",
                    "primary_name.surname_list[0].surname",
                    "birth.date",
                    "death.date",
                    "birth.place.title",
                ],
                "limit": 5,
                "count": True,
            }
            first_page = (await client.post("/api/people/query/", json=query)).json()
            assert len(first_page["items"]) == 5
            assert first_page["next_after"] == "5"
            query["after"] = first_page["next_after"]
            second_page = (await client.post("/api/people/query/", json=query)).json()
            assert len(second_page["items"]) == 5
            assert second_page["items"][0] != first_page["items"][0]

            response = await client.get(
                "/api/search/",
                params={"query": "Smith", "type": "person", "pagesize": 5},
            )
            assert response.status_code == 200
            for item in response.json():
                assert item["object_type"] == "person"
                assert "object" in item

            response = await client.get(
                "/api/transactions/history/",
                params={"page": 1, "pagesize": 10, "old": "true", "new": "true"},
            )
            assert response.status_code == 200
            transactions = response.json()
            assert len(transactions) == 10
            assert int(response.headers["X-Total-Count"]) == 100

            response = await client.post(
                "/embeddings",
                json={"model": "benchmark", "input": ["hello", "world"]},
            )
            assert response.status_code == 200
            vectors = response.json()["data"]
            assert len(vectors) == 2
            assert len(vectors[0]["embedding"]) == 64
            assert api.embedding_requests == 1

    asyncio.run(exercise())


def test_fixture_records_requests(tmp_path: Path) -> None:
    tree = generate(_small_spec(), tmp_path / "tree")
    api = SyntheticApi(tree)

    async def exercise() -> None:
        request = httpx.Request("GET", "http://gramps.test/api/people/p00000000")
        await api.handle_async(request)
        await api.handle_async(request)
        assert len(api.requests) == 2
        assert api.requests[0]["path"] == "/api/people/p00000000"
        assert api.requests[0]["status"] == 200
        assert api.requests[0]["body_sha256"] == ""
        api.reset()
        assert api.requests == []

    asyncio.run(exercise())


def test_harness_evidence_smoke(tmp_path: Path) -> None:
    from benchmarks.harness import ScenarioOptions, run_scenario

    tree = generate(_small_spec(), tmp_path / "tree")
    result = asyncio.run(
        run_scenario(
            "evidence",
            tree_dir=tree.directory,
            workdir=tmp_path / "work",
            options=ScenarioOptions(profile="ci"),
        )
    )
    assert result["metrics"]["http_requests"] <= 9
    assert result["metrics"]["duplicate_requests"] == 0
    assert result["budget_violations"] == []


def test_load_round_trip(tmp_path: Path) -> None:
    tree = generate(_small_spec(), tmp_path / "tree")
    loaded = SyntheticTree.load(tree.directory)
    assert loaded.manifest == tree.manifest
    assert loaded.verify()
    assert loaded.get("person", "p00000000") == tree.get("person", "p00000000")


def test_family_graph_is_partitioned_into_disconnected_clusters(
    tmp_path: Path,
) -> None:
    spec = _small_spec(people=500)
    tree = generate(spec, tmp_path / "tree")
    parent = {
        record["handle"]: record["handle"] for record in tree.iter_records("person")
    }

    def find(handle: str) -> str:
        while parent[handle] != handle:
            parent[handle] = parent[parent[handle]]
            handle = parent[handle]
        return handle

    def union(left: str, right: str) -> None:
        left_root, right_root = find(left), find(right)
        if left_root != right_root:
            parent[right_root] = left_root

    for family in tree.iter_records("family"):
        members = [
            handle
            for handle in (
                family.get("father_handle"),
                family.get("mother_handle"),
            )
            if isinstance(handle, str)
        ]
        members.extend(
            ref["ref"]
            for ref in family.get("child_ref_list", [])
            if isinstance(ref, dict)
            and isinstance(ref.get("ref"), str)
            and not ref["ref"].startswith("missing_")
        )
        for member in members[1:]:
            union(members[0], member)

    components: dict[str, int] = {}
    for handle in parent:
        root = find(handle)
        components[root] = components.get(root, 0) + 1
    assert len(components) > 1
    assert max(components.values()) <= 32

    for person in tree.iter_records("person"):
        person_index = int(person["handle"][1:])
        person_cluster = _cluster_for_person(spec, person_index)
        assert person_cluster is not None
        for family_handle in person.get("family_list", []) + person.get(
            "parent_family_list", []
        ):
            family_cluster = _cluster_for_family(spec, int(family_handle[1:]))
            assert family_cluster is not None
            assert family_cluster[0].index == person_cluster[0].index


def test_diff_scoped_reads_stay_within_one_cluster(tmp_path: Path) -> None:
    tree = generate(TreeSpec.for_profile("ci"), tmp_path / "tree")
    result = asyncio.run(
        run_scenario(
            "diff-scoped",
            tree_dir=tree.directory,
            workdir=tmp_path / "work",
            options=ScenarioOptions(profile="ci"),
        )
    )
    assert result["extra"]["records"] < 500
    assert result["metrics"]["http_requests"] < 500


def test_rss_sampler_observes_scenario_allocation() -> None:
    if _current_rss_mb() is None:
        pytest.skip("current RSS is unavailable on this platform")
    sampler = _RssSampler()
    sampler.start()
    block = bytearray(32 * 1024 * 1024)
    for index in range(0, len(block), 4096):
        block[index] = 1
    time.sleep(0.02)
    peak = sampler.stop()
    assert peak - sampler.start_mb > 8.0


def test_duplicate_pair_budgets_match_current_cap() -> None:
    assert resolve_budget("duplicates", "duplicates-2k").max_examined_pairs == 499_500
    assert resolve_budget("duplicates", "duplicates-10k").max_examined_pairs == 500_000


def test_cache_p95_fields_are_request_percentiles(tmp_path: Path) -> None:
    tree = generate(_small_spec(), tmp_path / "tree")
    result = asyncio.run(
        run_scenario(
            "cache",
            tree_dir=tree.directory,
            workdir=tmp_path / "work",
            options=ScenarioOptions(profile="ci"),
        )
    )
    extra = result["extra"]
    assert extra["warm_p95_ms"] == extra["phase_request_p95_ms"]["warm"]
    assert extra["warm_p95_ms"] == extra["phases"]["warm"]["p95_ms"]
    assert "warm_wall_ms" in extra
    assert extra["warm_p95_ms"] <= extra["warm_wall_ms"]


def test_baseline_identity_mismatches_are_reported() -> None:
    identity = {
        "profile": "ci",
        "transport": "mock",
        "latency_ms": 0.0,
        "production_throttle": False,
        "semantic_page_size": 200,
        "embedding_batch_size": 32,
        "generator_version": GENERATOR_VERSION,
        "seed": 1,
        "spec_sha256": "abc",
    }
    current = {"run_identity": dict(identity), "scenarios": []}
    baseline = {
        "run_identity": {**identity, "transport": "http"},
        "scenarios": [],
    }
    result = _compare_baseline(
        current,
        baseline,
        latency_tolerance=0.15,
        memory_tolerance=0.10,
    )
    assert any("transport" in mismatch for mismatch in result["identity_mismatches"])


def test_baseline_memory_comparison_uses_rss_delta() -> None:
    current: dict[str, Any] = {
        "run_identity": {},
        "scenarios": [
            {
                "scenario": "x",
                "metrics": {
                    "peak_rss_mb": 1_000.0,
                    "peak_rss_delta_mb": 10.0,
                },
            }
        ],
    }
    baseline: dict[str, Any] = {
        "run_identity": {},
        "scenarios": [
            {
                "scenario": "x",
                "metrics": {
                    "peak_rss_mb": 100.0,
                    "peak_rss_delta_mb": 10.0,
                },
            }
        ],
    }
    result = _compare_baseline(
        current,
        baseline,
        latency_tolerance=0.15,
        memory_tolerance=0.10,
    )
    assert not any("peak_rss" in regression for regression in result["regressions"])

    baseline["scenarios"][0]["metrics"]["peak_rss_delta_mb"] = 5.0
    result = _compare_baseline(
        current,
        baseline,
        latency_tolerance=0.15,
        memory_tolerance=0.10,
    )
    assert any(
        "peak_rss_delta_mb" in regression for regression in result["regressions"]
    )


def test_run_suite_records_run_identity(tmp_path: Path) -> None:
    payload = run_suite(
        profile="ci",
        scenarios=["evidence"],
        repetitions=1,
        options=ScenarioOptions(profile="ci"),
        output=None,
        baseline=None,
        assert_budgets=False,
        latency_tolerance=0.15,
        memory_tolerance=0.10,
        keep_tree=False,
        tree_dir=tmp_path / "tree",
    )
    identity = payload["run_identity"]
    assert identity["profile"] == "ci"
    assert identity["transport"] == "mock"
    assert identity["generator_version"] == GENERATOR_VERSION
    assert identity["seed"] == TreeSpec.for_profile("ci").seed
    assert len(identity["spec_sha256"]) == 64


def test_citations_per_event_controls_event_citations(
    tmp_path: Path,
) -> None:
    low = generate(_small_spec(citations_per_event=0.0), tmp_path / "low")
    high = generate(_small_spec(citations_per_event=1.0), tmp_path / "high")
    assert (
        sum(len(record["citation_list"]) for record in low.iter_records("event")) == 0
    )
    assert (
        sum(len(record["citation_list"]) for record in high.iter_records("event")) > 0
    )


def test_planted_summary_respects_zero_rates(tmp_path: Path) -> None:
    tree = generate(
        _small_spec(private_rate=0.0, dangling_rate=0.0),
        tmp_path / "tree",
    )
    planted = tree.manifest["planted"]
    assert "tag" not in planted["private_handles"]
    assert all(not handles for handles in planted["private_handles"].values())
    assert planted["missing_reference_examples"] == []


def test_planted_summary_private_handles_match_records(
    tmp_path: Path,
) -> None:
    tree = generate(
        _small_spec(private_rate=0.2, dangling_rate=1.0),
        tmp_path / "tree",
    )
    planted = tree.manifest["planted"]
    assert planted["missing_reference_examples"]
    for object_type, handles in planted["private_handles"].items():
        for handle in handles:
            record = tree.get(object_type, handle)
            assert record is not None
            assert record.get("private") is True


def test_zero_dimension_embeddings_are_rejected(tmp_path: Path) -> None:
    spec = TreeSpec(
        profile="duplicates-2k",
        people=50,
        embedding_count=0,
        embedding_dimensions=0,
    )
    tree = generate(spec, tmp_path / "tree")
    api = SyntheticApi(tree)

    async def exercise() -> None:
        request = httpx.Request(
            "POST",
            "http://gramps.test/embeddings",
            json={"model": "benchmark", "input": ["hello"]},
        )
        response = await api.handle_async(request)
        assert response.status_code == 400

    asyncio.run(exercise())
    with pytest.raises(ValueError):
        api._embedding_vector("hello")


def test_fixture_accepts_compat_query_params(tmp_path: Path) -> None:
    tree = generate(_small_spec(), tmp_path / "tree")
    api = SyntheticApi(tree)

    async def exercise() -> None:
        transport = httpx.MockTransport(api.handle_async)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://gramps.test"
        ) as client:
            response = await client.get(
                "/api/people/",
                params={
                    "strip": "true",
                    "profile": "self",
                    "extend": "all",
                    "pagesize": 1,
                },
            )
            assert response.status_code == 200
            assert len(response.json()) == 1

    asyncio.run(exercise())


def test_cache_metrics_include_available_counters(tmp_path: Path) -> None:
    tree = generate(_small_spec(), tmp_path / "tree")
    result = asyncio.run(
        run_scenario(
            "evidence",
            tree_dir=tree.directory,
            workdir=tmp_path / "work",
            options=ScenarioOptions(profile="ci"),
        )
    )
    cache = result["metrics"]["cache"]
    assert "hit_ratio" in cache
    assert "single_flight_shares" in cache
    assert "deduped_requests" in cache


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))

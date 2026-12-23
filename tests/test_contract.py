from __future__ import annotations

import gzip
import json
from pathlib import Path

import pytest

from gramps_mcp.compatibility import MINIMUM_API_VERSION, TESTED_API_VERSIONS
from gramps_mcp.coverage import EXCLUDED_ENDPOINTS, covered_endpoints

FIXTURES = Path(__file__).parent / "fixtures"
LATEST_FIXTURE = FIXTURES / "openapi-3.27.2.json.gz"
MANIFEST = json.loads((FIXTURES / "api-versions.json").read_text())
HTTP_METHODS = {"get", "post", "put", "delete", "patch"}


def load_spec_endpoints(fixture: Path) -> set[tuple[str, str]]:
    with gzip.open(fixture, "rt", encoding="utf-8") as handle:
        spec = json.load(handle)
    endpoints = set()
    for path, item in spec["paths"].items():
        for method in item:
            if method.lower() in HTTP_METHODS:
                endpoints.add((method.upper(), path))
    return endpoints


def test_manifest_matches_compatibility_policy():
    assert MANIFEST["minimum_api_version"] == ".".join(
        str(part) for part in MINIMUM_API_VERSION
    )
    assert [entry["api_version"] for entry in MANIFEST["tested"]] == list(
        TESTED_API_VERSIONS
    )
    assert all(entry["spec"] for entry in MANIFEST["tested"])
    assert all(entry["web_image"] for entry in MANIFEST["tested"])


def test_covered_endpoints_exist_in_the_api_spec():
    spec_endpoints = load_spec_endpoints(LATEST_FIXTURE)
    missing = sorted(covered_endpoints() - spec_endpoints)
    assert missing == []


@pytest.mark.parametrize(
    "entry",
    MANIFEST["tested"],
    ids=[entry["api_version"] for entry in MANIFEST["tested"]],
)
def test_all_api_endpoints_are_covered_or_explicitly_excluded(entry):
    fixture = FIXTURES / entry["spec"]
    if not fixture.is_file():
        pytest.skip(f"OpenAPI fixture has not been captured: {fixture.name}")
    spec_endpoints = load_spec_endpoints(fixture)
    excluded = {
        (method, path)
        for method, path in spec_endpoints
        if path in EXCLUDED_ENDPOINTS
    }
    uncovered = sorted(spec_endpoints - covered_endpoints() - excluded)
    assert uncovered == []


def test_exclusions_have_reasons():
    assert all(reason.strip() for reason in EXCLUDED_ENDPOINTS.values())
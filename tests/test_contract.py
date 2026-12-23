from __future__ import annotations

import gzip
import json
from pathlib import Path

from gramps_mcp.coverage import EXCLUDED_ENDPOINTS, covered_endpoints

FIXTURE = Path(__file__).parent / "fixtures" / "openapi-3.27.2.json.gz"
HTTP_METHODS = {"get", "post", "put", "delete", "patch"}


def load_spec_endpoints() -> set[tuple[str, str]]:
    with gzip.open(FIXTURE, "rt", encoding="utf-8") as handle:
        spec = json.load(handle)
    endpoints = set()
    for path, item in spec["paths"].items():
        for method in item:
            if method.lower() in HTTP_METHODS:
                endpoints.add((method.upper(), path))
    return endpoints


def test_covered_endpoints_exist_in_the_api_spec():
    spec_endpoints = load_spec_endpoints()
    missing = sorted(covered_endpoints() - spec_endpoints)
    assert missing == []


def test_all_api_endpoints_are_covered_or_explicitly_excluded():
    spec_endpoints = load_spec_endpoints()
    excluded = {
        (method, path)
        for method, path in spec_endpoints
        if path in EXCLUDED_ENDPOINTS
    }
    uncovered = sorted(spec_endpoints - covered_endpoints() - excluded)
    assert uncovered == []


def test_exclusions_have_reasons():
    assert all(reason.strip() for reason in EXCLUDED_ENDPOINTS.values())
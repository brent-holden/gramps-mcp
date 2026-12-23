#!/usr/bin/env python3
"""Capture and canonicalize a Gramps Web fixture for the eval harness.

Run against the disposable integration stack after importing
``tests/fixtures/integration.ged``:

    python scripts/capture-eval-fixture.py
    python scripts/capture-eval-fixture.py --verify

Handles are rewritten to stable ``h_<type>_<n>`` values so the fake backend
is deterministic across fresh imports.  ``--verify`` recaptures and compares
a stable fingerprint of the scenario-relevant records, which catches fake /
live drift without failing on unrelated Gramps Web metadata.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUTPUT = ROOT / "evals" / "fixtures" / "fake_tree.json"
GEDCOM = ROOT / "tests" / "fixtures" / "integration.ged"
OBJECT_TYPES = (
    "person",
    "family",
    "event",
    "place",
    "source",
    "citation",
    "note",
    "media",
    "repository",
    "tag",
)
PLURALS = {
    "person": "people",
    "family": "families",
    "event": "events",
    "place": "places",
    "source": "sources",
    "citation": "citations",
    "note": "notes",
    "media": "media",
    "repository": "repositories",
    "tag": "tags",
}

# Only fields consumed by the eval scenarios/fake backend are fingerprinted.
# Gramps Web adds version-specific metadata that should not cause drift.
FIELDS: dict[str, tuple[str, ...]] = {
    "person": (
        "_class",
        "handle",
        "gramps_id",
        "gender",
        "private",
        "primary_name",
        "alternate_names",
        "event_ref_list",
        "family_list",
        "parent_family_list",
        "citation_list",
        "note_list",
        "media_list",
        "attribute_list",
        "address_list",
        "person_ref_list",
    ),
    "family": (
        "_class",
        "handle",
        "gramps_id",
        "private",
        "type",
        "father_handle",
        "mother_handle",
        "child_ref_list",
        "event_ref_list",
        "citation_list",
        "note_list",
        "media_list",
        "attribute_list",
    ),
    "event": (
        "_class",
        "handle",
        "gramps_id",
        "private",
        "type",
        "date",
        "place",
        "description",
        "citation_list",
        "note_list",
        "media_list",
        "attribute_list",
    ),
    "place": (
        "_class",
        "handle",
        "gramps_id",
        "private",
        "name",
        "place_type",
        "lat",
        "long",
    ),
    "source": (
        "_class",
        "handle",
        "gramps_id",
        "private",
        "title",
        "author",
        "pubinfo",
        "reporef_list",
        "note_list",
        "media_list",
    ),
    "citation": (
        "_class",
        "handle",
        "gramps_id",
        "private",
        "source_handle",
        "page",
        "confidence",
        "note_list",
        "media_list",
    ),
    "note": (
        "_class",
        "handle",
        "gramps_id",
        "private",
        "type",
        "text",
    ),
    "media": (
        "_class",
        "handle",
        "gramps_id",
        "private",
        "desc",
        "path",
        "mime",
    ),
    "repository": (
        "_class",
        "handle",
        "gramps_id",
        "private",
        "name",
        "type",
    ),
    "tag": (
        "_class",
        "handle",
        "gramps_id",
        "name",
        "color",
    ),
}


def _project_name(name: Any) -> Any:
    if not isinstance(name, dict):
        return name
    return {
        key: _project_nested(key, name[key])
        for key in ("_class", "first_name", "surname_list", "citation_list")
        if key in name
    }


def _project_nested(key: str, value: Any) -> Any:
    if key in {"primary_name"}:
        return _project_name(value)
    if key in {"alternate_names"} and isinstance(value, list):
        return [_project_name(item) for item in value]
    if key == "surname_list" and isinstance(value, list):
        return [
            {
                nested: item[nested]
                for nested in ("_class", "surname")
                if isinstance(item, dict) and nested in item
            }
            for item in value
            if isinstance(item, dict)
        ]
    if key in {"event_ref_list", "child_ref_list", "person_ref_list"}:
        if not isinstance(value, list):
            return value
        return [
            {
                nested: item[nested]
                for nested in ("_class", "ref", "role", "rel")
                if nested in item
            }
            for item in value
            if isinstance(item, dict)
        ]
    if key in {"media_list", "reporef_list"} and isinstance(value, list):
        return [
            {
                nested: item[nested]
                for nested in ("_class", "ref")
                if nested in item
            }
            for item in value
            if isinstance(item, dict)
        ]
    if key in {
        "citation_list",
        "note_list",
        "family_list",
        "parent_family_list",
    }:
        return list(value) if isinstance(value, list) else value
    if key == "date" and isinstance(value, dict):
        return {
            nested: value[nested]
            for nested in ("_class", "dateval", "text")
            if nested in value
        }
    if key == "name" and isinstance(value, dict):
        return {
            nested: value[nested]
            for nested in ("_class", "value")
            if nested in value
        }
    if key == "text" and isinstance(value, dict):
        return {
            nested: value[nested]
            for nested in ("_class", "string")
            if nested in value
        }
    if key in {"attribute_list", "address_list"} and isinstance(value, list):
        allowed = (
            ("_class", "type", "value")
            if key == "attribute_list"
            else ("_class", "city", "country", "state", "postal")
        )
        return [
            {
                nested: item[nested]
                for nested in allowed
                if nested in item
            }
            for item in value
            if isinstance(item, dict)
        ]
    return value


def project(object_type: str, record: dict[str, Any]) -> dict[str, Any]:
    fields = FIELDS.get(object_type, ("_class", "handle", "gramps_id"))
    return {
        key: _project_nested(key, record[key])
        for key in fields
        if key in record
    }


def canonicalize(value: Any, mapping: dict[str, str]) -> Any:
    if isinstance(value, str):
        return mapping.get(value, value)
    if isinstance(value, dict):
        return {key: canonicalize(item, mapping) for key, item in value.items()}
    if isinstance(value, list):
        return [canonicalize(item, mapping) for item in value]
    return value


def build_mapping(objects: dict[str, list[dict[str, Any]]]) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for object_type in OBJECT_TYPES:
        records = objects.get(object_type, [])
        ordered = sorted(
            records,
            key=lambda record: (
                str(record.get("gramps_id") or ""),
                str(record.get("handle") or ""),
            ),
        )
        for index, record in enumerate(ordered, start=1):
            handle = record.get("handle")
            if isinstance(handle, str) and handle:
                mapping[handle] = f"h_{object_type}_{index}"
    return mapping


def scenario_search_queries() -> list[str]:
    queries: set[str] = set()
    for path in (ROOT / "evals" / "scenarios").rglob("*.json"):
        try:
            scenario = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            continue
        for step in scenario.get("script") or []:
            if step.get("tool") == "gramps_search":
                query = (step.get("args") or {}).get("query")
                if isinstance(query, str) and query:
                    queries.add(query)
    return sorted(queries)


class Capture:
    def __init__(self, base_url: str, username: str, password: str) -> None:
        self.client = httpx.Client(base_url=base_url, timeout=60)
        response = self.client.post(
            "/api/token/",
            json={"username": username, "password": password},
        )
        response.raise_for_status()
        token = response.json()["access_token"]
        self.client.headers["Authorization"] = f"Bearer {token}"

    def close(self) -> None:
        self.client.close()

    def get(self, path: str, **params: Any) -> Any:
        response = self.client.get(path, params=params)
        response.raise_for_status()
        return response.json()

    def list_all(self, object_type: str) -> list[dict[str, Any]]:
        plural = PLURALS[object_type]
        records: list[dict[str, Any]] = []
        page = 1
        while True:
            response = self.client.get(
                f"/api/{plural}/",
                params={"page": page, "pagesize": 100, "strip": "true"},
            )
            response.raise_for_status()
            payload = response.json()
            items = payload if isinstance(payload, list) else payload.get("items", [])
            records.extend(item for item in items if isinstance(item, dict))
            total_raw = response.headers.get("X-Total-Count")
            total = int(total_raw) if total_raw and total_raw.isdigit() else None
            if total is None or len(records) >= total or not items:
                break
            page += 1
        return records

    def get_object(
        self, object_type: str, handle: str, *, profile: str | None = None
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"strip": "true"}
        if profile:
            params["profile"] = profile
        payload = self.get(
            f"/api/{PLURALS[object_type]}/{handle}", **params
        )
        return payload if isinstance(payload, dict) else {}


def capture(base_url: str, username: str, password: str) -> dict[str, Any]:
    client = Capture(base_url, username, password)
    try:
        raw_objects: dict[str, list[dict[str, Any]]] = {}
        profile_objects: dict[str, list[dict[str, Any]]] = {}
        for object_type in OBJECT_TYPES:
            listed = client.list_all(object_type)
            raw_objects[object_type] = [
                project(object_type, record) for record in listed
            ]
            profile_objects[object_type] = [
                project(
                    object_type,
                    client.get_object(
                        object_type,
                        str(record["handle"]),
                        profile="self",
                    ),
                )
                for record in listed
                if record.get("handle")
            ]
        mapping = build_mapping(profile_objects)
        canonical_objects = {
            object_type: [
                canonicalize(record, mapping) for record in records
            ]
            for object_type, records in profile_objects.items()
        }
        canonical_raw = {
            object_type: [
                canonicalize(record, mapping) for record in records
            ]
            for object_type, records in raw_objects.items()
        }
        living: dict[str, bool] = {}
        for record in profile_objects["person"]:
            original = str(record.get("handle"))
            canonical = mapping.get(original, original)
            try:
                payload = client.get(f"/api/living/{original}")
            except httpx.HTTPError:
                continue
            if isinstance(payload, dict) and isinstance(
                payload.get("living"), bool
            ):
                living[canonical] = payload["living"]
        searches: dict[str, Any] = {}
        for query in scenario_search_queries():
            payload = client.get(
                "/api/search/",
                query=query,
                page=1,
                pagesize=20,
                profile="self",
                strip="true",
            )
            searches[query] = canonicalize(payload, mapping)
        people = [
            str(record["handle"])
            for record in profile_objects["person"]
            if record.get("handle")
        ]
        relations: dict[str, Any] = {}
        for index, first in enumerate(people):
            for second in people[index + 1 :]:
                try:
                    payload = client.get(f"/api/relations/{first}/{second}")
                except httpx.HTTPError:
                    continue
                key = f"{mapping.get(first, first)}/{mapping.get(second, second)}"
                relations[key] = canonicalize(payload, mapping)
        timelines: dict[str, Any] = {}
        for handle in people:
            try:
                payload = client.get(
                    f"/api/people/{handle}/timeline",
                    page=1,
                    pagesize=100,
                    strip="true",
                )
            except httpx.HTTPError:
                continue
            timelines[mapping.get(handle, handle)] = canonicalize(
                payload, mapping
            )
        exports: dict[str, str] = {}
        for name, params in (
            ("redacted", {"private": "true", "living": "ExcludeAll"}),
            (
                "everything",
                {"private": "false", "living": "IncludeAll"},
            ),
        ):
            response = client.client.get(
                "/api/exporters/ged/file",
                params={**params, "compress": "false"},
            )
            if response.status_code == 200:
                exports[name] = response.text
        return {
            "schema_version": 1,
            "source": "tests/fixtures/integration.ged",
            "source_sha256": hashlib.sha256(GEDCOM.read_bytes()).hexdigest(),
            "objects": canonical_objects,
            "raw_objects": canonical_raw,
            "living": living,
            "captures": {
                "search": searches,
                "relations": relations,
                "timelines": timelines,
                "exports": exports,
            },
        }
    finally:
        client.close()


def _strip_empty(value: Any) -> Any:
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, child in value.items():
            cleaned = _strip_empty(child)
            if cleaned == "" or cleaned == [] or cleaned == {}:
                continue
            result[key] = cleaned
        return result
    if isinstance(value, list):
        return [_strip_empty(item) for item in value]
    return value


def fingerprint(fixture: dict[str, Any]) -> str:
    projected = {
        object_type: [
            project(object_type, record)
            for record in fixture.get("objects", {}).get(object_type, [])
            if isinstance(record, dict)
        ]
        for object_type in OBJECT_TYPES
    }
    stable = {
        "objects": _strip_empty(projected),
        "living": fixture.get("living", {}),
    }
    encoded = json.dumps(stable, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument(
        "--verify",
        action="store_true",
        help="recapture and compare the stable fingerprint",
    )
    args = parser.parse_args(argv)

    base_url = os.environ.get("GRAMPS_API_URL", "").rstrip("/")
    username = os.environ.get("GRAMPS_USERNAME", "")
    password = os.environ.get("GRAMPS_PASSWORD", "")
    if not base_url or not username or not password:
        print(
            "GRAMPS_API_URL, GRAMPS_USERNAME, and GRAMPS_PASSWORD are "
            "required to capture a fixture",
            file=sys.stderr,
        )
        return 2
    try:
        captured = capture(base_url, username, password)
    except httpx.HTTPError as exc:
        print(f"capture failed: {exc}", file=sys.stderr)
        return 3

    if args.verify:
        if not args.output.is_file():
            print(f"missing committed fixture: {args.output}", file=sys.stderr)
            return 2
        committed = json.loads(args.output.read_text(encoding="utf-8"))
        expected = fingerprint(committed)
        actual = fingerprint(captured)
        if expected != actual:
            print(
                "fixture drift detected:\n"
                f"  committed fingerprint: {expected}\n"
                f"  recaptured fingerprint: {actual}\n"
                "Review the recapture and update the fixture if the change "
                "is intentional.",
                file=sys.stderr,
            )
            return 1
        print("fixture fingerprint matches")
        return 0

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(captured, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    print(f"wrote {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
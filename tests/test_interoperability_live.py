"""Live GEDCOM and native Gramps round trips on throwaway Gramps Web trees.

These tests require a multi-tree Gramps Web 3.27+ instance and a site-admin
account.  They create isolated trees through ``/api/trees/``, create a
short-lived user bound to each tree, and disable the trees afterwards.  The
normal integration stack provides the admin credentials through
``GRAMPS_MCP_INTEROP_ADMIN_USERNAME``/``GRAMPS_MCP_INTEROP_ADMIN_PASSWORD``.

Run with::

    GRAMPS_MCP_LIVE_TESTS=1 GRAMPS_MCP_LIVE_WRITE_TESTS=1 \
    GRAMPS_MCP_INTEROP_ADMIN_USERNAME=admin \
    GRAMPS_MCP_INTEROP_ADMIN_PASSWORD=secret \
    pytest tests/test_interoperability_live.py -q -m "not fuzz_long"
"""

from __future__ import annotations

import os
import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest

from gramps_mcp.gedcom import parse_gedcom
from gramps_mcp.tree_model import TreeSnapshot, from_gedcom, from_gramps_objects
from support.roundtrip import (
    LIVE_GEDCOM_ALLOWLIST,
    LIVE_NATIVE_ALLOWLIST,
    assert_roundtrip_equal,
)

LIVE = os.environ.get("GRAMPS_MCP_LIVE_TESTS") == "1"
LIVE_WRITES = os.environ.get("GRAMPS_MCP_LIVE_WRITE_TESTS") == "1"
ADMIN_USER = os.environ.get("GRAMPS_MCP_INTEROP_ADMIN_USERNAME", "")
ADMIN_PASSWORD = os.environ.get("GRAMPS_MCP_INTEROP_ADMIN_PASSWORD", "")
API_URL = os.environ.get("GRAMPS_API_URL", "http://127.0.0.1:5001")
FIXTURE = (
    Path(__file__).resolve().parent
    / "fixtures"
    / "gedcom_corpus"
    / "files"
    / "roundtrip_core.ged"
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not LIVE,
        reason="Set GRAMPS_MCP_LIVE_TESTS=1 to run against a real Gramps Web",
    ),
    pytest.mark.skipif(
        not LIVE_WRITES,
        reason=(
            "Set GRAMPS_MCP_LIVE_WRITE_TESTS=1; these tests create and "
            "disable throwaway trees"
        ),
    ),
    pytest.mark.skipif(
        not (ADMIN_USER and ADMIN_PASSWORD),
        reason=(
            "Set GRAMPS_MCP_INTEROP_ADMIN_USERNAME and "
            "GRAMPS_MCP_INTEROP_ADMIN_PASSWORD to a site-admin account"
        ),
    ),
]

OBJECT_PATHS = {
    "person": "people",
    "family": "families",
    "event": "events",
    "place": "places",
    "source": "sources",
    "citation": "citations",
    "note": "notes",
    "media": "media",
    "repository": "repositories",
}
SNAPSHOT_TYPES = tuple(OBJECT_PATHS)


@dataclass
class TreeContext:
    tree_id: str
    username: str
    password: str
    client: httpx.Client


def _token(client: httpx.Client, username: str, password: str) -> str:
    """Fetch a token, tolerating the API's one-request-per-second limit."""

    last = ""
    for _ in range(15):
        response = client.post(
            "/api/token/", json={"username": username, "password": password}
        )
        if response.status_code == 200:
            return str(response.json()["access_token"])
        last = f"{response.status_code}: {response.text[:300]}"
        if response.status_code != 429:
            break
        time.sleep(1.1)
    raise AssertionError(f"Could not obtain a token for {username!r}: {last}")


def _authed_client(username: str, password: str) -> httpx.Client:
    client = httpx.Client(base_url=API_URL, timeout=180, follow_redirects=True)
    client.headers["Authorization"] = f"Bearer {_token(client, username, password)}"
    return client


def _create_tree(admin: httpx.Client, name: str) -> str:
    response = admin.post("/api/trees/", json={"name": name})
    if response.status_code == 405:
        pytest.skip("Gramps Web is in single-tree mode; multi-tree API required")
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


def _create_tree_user(admin: httpx.Client, tree_id: str) -> tuple[str, str]:
    username = f"interop-{secrets.token_hex(4)}"
    password = secrets.token_urlsafe(24)
    response = admin.post(
        f"/api/users/{username}/",
        json={
            "email": f"{username}@example.invalid",
            "full_name": "Interoperability Test",
            "password": password,
            "role": 4,
            "tree": tree_id,
        },
    )
    assert response.status_code == 201, response.text
    # The 3.27 API exposes the ``tree`` query parameter on the users
    # collection.  Use it to confirm the new account is scoped to the
    # throwaway tree; data endpoints derive the tree from the user's token.
    response = admin.get("/api/users/", params={"tree": tree_id})
    assert response.status_code == 200, response.text
    assert username in {user.get("name") for user in response.json()}
    return username, password


def _delete_user(admin: httpx.Client, username: str) -> None:
    response = admin.delete(f"/api/users/{username}/")
    assert response.status_code in {200, 204, 404}, response.text


def _disable_tree(admin: httpx.Client, tree_id: str) -> None:
    response = admin.post(f"/api/trees/{tree_id}/disable")
    assert response.status_code in {200, 201, 204, 404}, response.text


def _discover_extension(client: httpx.Client, kind: str, module: str) -> str:
    response = client.get(f"/api/{kind}/")
    assert response.status_code == 200, response.text
    for item in response.json():
        if item.get("module") == module:
            return str(item["extension"])
    raise AssertionError(f"No {kind} entry for module {module!r}: {response.text}")


def _wait_for_task(client: httpx.Client, payload: Any) -> Any:
    task = payload.get("task") if isinstance(payload, dict) else None
    task_id = task.get("id") if isinstance(task, dict) else None
    if not task_id:
        return payload
    for _ in range(180):
        response = client.get(f"/api/tasks/{task_id}")
        assert response.status_code == 200, response.text
        body = response.json()
        state = str(body.get("state") or body.get("status") or "").upper()
        if state in {"SUCCESS", "SUCCEEDED"}:
            return body
        if state in {"FAILURE", "FAILED", "LOST"}:
            raise AssertionError(f"Background task failed: {body}")
        time.sleep(1)
    raise AssertionError(f"Background task {task_id} did not finish in time")


def _import_file(client: httpx.Client, extension: str, content: bytes) -> Any:
    response = client.post(
        f"/api/importers/{extension}/file",
        params={"dry_run": "false"},
        content=content,
        headers={"Content-Type": "application/octet-stream"},
    )
    assert response.status_code in {200, 201, 202}, response.text
    return _wait_for_task(client, response.json())


def _export_file(client: httpx.Client, extension: str, **params: str) -> bytes:
    query = {"compress": "false", **params}
    response = client.get(f"/api/exporters/{extension}/file", params=query)
    assert response.status_code == 200, response.text
    assert response.content, "Exporter returned an empty file"
    return response.content


def _fetch_all(client: httpx.Client, object_type: str, pagesize: int = 100) -> list[dict]:
    path = f"/api/{OBJECT_PATHS[object_type]}/"
    items: list[dict] = []
    page = 1
    while True:
        response = client.get(
            path,
            params={"page": page, "pagesize": pagesize, "strip": "true"},
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        page_items = (
            payload
            if isinstance(payload, list)
            else payload.get("items", [])
            if isinstance(payload, dict)
            else []
        )
        items.extend(page_items)
        if len(page_items) < pagesize:
            return items
        page += 1


def _fetch_snapshot(client: httpx.Client) -> TreeSnapshot:
    return from_gramps_objects(
        {object_type: _fetch_all(client, object_type) for object_type in SNAPSHOT_TYPES}
    )


@pytest.fixture(scope="module")
def admin_client():
    client = _authed_client(ADMIN_USER, ADMIN_PASSWORD)
    try:
        yield client
    finally:
        client.close()


@pytest.fixture(scope="module")
def tree_factory(admin_client):
    """Create throwaway trees and their tree-scoped users, then clean up."""

    created: list[tuple[str, str, httpx.Client]] = []

    def factory(label: str) -> TreeContext:
        suffix = secrets.token_hex(4)
        tree_id = _create_tree(admin_client, f"interop-{label}-{suffix}")
        try:
            username, password = _create_tree_user(admin_client, tree_id)
        except Exception:
            _disable_tree(admin_client, tree_id)
            raise
        try:
            client = _authed_client(username, password)
        except Exception:
            _delete_user(admin_client, username)
            _disable_tree(admin_client, tree_id)
            raise
        created.append((tree_id, username, client))
        return TreeContext(tree_id, username, password, client)

    yield factory

    for tree_id, username, client in reversed(created):
        client.close()
        try:
            _delete_user(admin_client, username)
        finally:
            _disable_tree(admin_client, tree_id)


@pytest.fixture(scope="module")
def source_tree(tree_factory) -> TreeContext:
    """A throwaway tree seeded with the reviewed round-trip fixture."""

    context = tree_factory("source")
    gedcom_extension = _discover_extension(
        context.client, "importers", "importgedcom"
    )
    _import_file(context.client, gedcom_extension, FIXTURE.read_bytes())
    return context


def test_gedcom_roundtrip_stabilizes(source_tree):
    """GEDCOM -> Gramps -> GEDCOM preserves the documented projection."""

    exporter = _discover_extension(source_tree.client, "exporters", "exportgedcom")
    original = FIXTURE.read_bytes()
    first_export = _export_file(
        source_tree.client, exporter, include_media="false"
    )
    second_export = _export_file(
        source_tree.client, exporter, include_media="false"
    )

    assert b"0 HEAD" in first_export
    assert b"0 TRLR" in first_export

    before = from_gedcom(parse_gedcom(original))
    after_first = from_gedcom(parse_gedcom(first_export))
    after_second = from_gedcom(parse_gedcom(second_export))

    assert_roundtrip_equal(before, after_first, allow=LIVE_GEDCOM_ALLOWLIST)
    # Re-exporting the imported tree must not keep changing the projection.
    assert_roundtrip_equal(after_first, after_second, allow=LIVE_GEDCOM_ALLOWLIST)


def test_native_gramps_xml_roundtrip(source_tree, tree_factory):
    """Gramps XML export/import preserves the canonical API projection."""

    exporter = _discover_extension(source_tree.client, "exporters", "exportxml")
    importer = _discover_extension(source_tree.client, "importers", "importxml")
    xml = _export_file(source_tree.client, exporter)

    target = tree_factory("native-target")
    _import_file(target.client, importer, xml)

    before = _fetch_snapshot(source_tree.client)
    after = _fetch_snapshot(target.client)
    assert before.records, "The source tree has no records"
    assert after.records, "The target tree has no records"
    assert_roundtrip_equal(before, after, allow=LIVE_NATIVE_ALLOWLIST)
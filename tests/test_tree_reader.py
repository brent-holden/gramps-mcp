from __future__ import annotations

from typing import Any

import pytest

from gramps_mcp.tree_reader import expand_scope, read_gramps_tree


class FakeResponse:
    def __init__(self, payload: Any):
        self._payload = payload
        self.headers: dict[str, str] = {}

    def json(self) -> Any:
        return self._payload


class FakeClient:
    def __init__(
        self,
        *,
        people: dict[str, dict[str, Any]] | None = None,
        rule_handles: list[str] | None = None,
        list_people: list[dict[str, Any]] | None = None,
    ):
        self.people = people or {}
        self.rule_handles = rule_handles or []
        self.list_people = list_people or []
        self.get_json_calls: list[str] = []
        self.get_list_calls: list[tuple[str, dict[str, Any]]] = []

    async def get_json(
        self, path: str, *, params: dict[str, Any] | None = None, use_cache: bool = True
    ) -> Any:
        self.get_json_calls.append(path)
        if path in self.people:
            return self.people[path]
        if path == "/api/transactions/history/":
            return []
        raise RuntimeError("not found")

    async def get_list(
        self, path: str, *, params: dict[str, Any] | None = None, use_cache: bool = True
    ) -> dict[str, Any]:
        self.get_list_calls.append((path, params or {}))
        if path == "/api/people/" and params and "rules" in params:
            return {
                "items": [{"handle": handle} for handle in self.rule_handles],
                "total": len(self.rule_handles),
            }
        if path == "/api/people/":
            return {"items": self.list_people, "total": len(self.list_people)}
        return {"items": [], "total": 0}

    async def get_response(
        self, path: str, *, params: dict[str, Any] | None = None, use_cache: bool = True
    ) -> FakeResponse:
        return FakeResponse({})


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_expand_scope_resolves_handle_explicitly():
    client = FakeClient(
        people={
            "/api/people/I-am-a-handle": {
                "handle": "I-am-a-handle",
                "gramps_id": "I1",
            }
        },
        rule_handles=["p2", "p3"],
    )
    handles = await expand_scope(
        client, {"root": "I-am-a-handle", "direction": "both", "generations": 2}
    )
    assert "/api/people/I-am-a-handle" in client.get_json_calls
    assert handles == {"I-am-a-handle", "p2", "p3"}
    assert client.get_list_calls


@pytest.mark.anyio
async def test_expand_scope_treats_unresolved_root_as_gramps_id():
    client = FakeClient(rule_handles=["p1"])
    handles = await expand_scope(
        client, {"root": "I1", "direction": "ancestors", "generations": 3}
    )
    assert handles == {"p1"}
    assert client.get_list_calls
    assert "I1" not in handles


@pytest.mark.anyio
async def test_read_gramps_tree_exposes_truncation_issue():
    client = FakeClient(
        list_people=[
            {"_class": "Person", "handle": "p1", "gramps_id": "I1"},
            {"_class": "Person", "handle": "p2", "gramps_id": "I2"},
        ]
    )
    snapshot = await read_gramps_tree(client, max_objects=1)
    assert len(snapshot.records) == 1
    assert any("diff_max_records" in issue.message for issue in snapshot.issues)


@pytest.mark.anyio
async def test_scoped_handle_reads_fall_back_for_thin_list_rows():
    from gramps_mcp.tree_reader import _fetch_handles

    full_person = {
        "_class": "Person",
        "handle": "p1",
        "gramps_id": "I1",
        "primary_name": {"first_name": "Alice"},
    }
    client = FakeClient(
        people={"/api/people/p1": full_person},
        list_people=[{"handle": "p1", "private": False}],
    )
    records = await _fetch_handles(client, "person", ["p1"])
    assert records == [full_person]
    assert "/api/people/p1" in client.get_json_calls


@pytest.mark.anyio
async def test_scoped_handle_reads_keep_full_list_rows_without_extra_get():
    from gramps_mcp.tree_reader import _fetch_handles

    full_person = {
        "_class": "Person",
        "handle": "p1",
        "gramps_id": "I1",
        "primary_name": {"first_name": "Alice"},
    }
    client = FakeClient(list_people=[full_person])
    records = await _fetch_handles(client, "person", ["p1"])
    assert records == [full_person]
    assert "/api/people/p1" not in client.get_json_calls

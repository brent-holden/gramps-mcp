from __future__ import annotations

import copy
import json
from typing import Any

import httpx
import pytest
from mcp import Client
from mcp import types as mcp_types

import gramps_mcp.server as server_module
from gramps_mcp.client import GrampsClient
from gramps_mcp.merge import MERGE_READ_TOOLS, MERGE_WRITE_TOOL_NAMES
from gramps_mcp.server import build_server


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def merge_env(monkeypatch, tmp_path):
    monkeypatch.setenv("GRAMPS_MCP_CONFIG", str(tmp_path / "missing.env"))
    monkeypatch.setenv("GRAMPS_API_URL", "http://gramps.test")
    monkeypatch.setenv("GRAMPS_USERNAME", "tester")
    monkeypatch.setenv("GRAMPS_PASSWORD", "secret")
    monkeypatch.setenv("GRAMPS_MCP_ENABLE_WRITES", "false")
    monkeypatch.setenv("GRAMPS_MCP_REVIEW_DIR", str(tmp_path / "reviews"))
    monkeypatch.setenv("GRAMPS_MCP_REVIEW_ACTOR", "tester")
    return tmp_path


def token_response(request: httpx.Request) -> httpx.Response | None:
    if request.url.path == "/api/token/":
        return httpx.Response(
            200, json={"access_token": "access", "refresh_token": "refresh"}
        )
    return None


def connect(monkeypatch, handler, *, writes: bool = False, admin: bool = False):
    real_client = GrampsClient

    def factory(settings):
        return real_client(settings, transport=httpx.MockTransport(handler))

    monkeypatch.setattr(server_module, "GrampsClient", factory)
    return Client(
        build_server(
            enable_writes=writes,
            enable_admin=admin,
            toolsets=frozenset({"all"}),
        )
    )


def person(handle: str, given: str, surname: str, **overrides: Any) -> dict[str, Any]:
    record = {
        "_class": "Person",
        "handle": handle,
        "gramps_id": f"I-{handle}",
        "gender": 1,
        "primary_name": {
            "_class": "Name",
            "first_name": given,
            "surname_list": [{"surname": surname}],
        },
        "alternate_names": [],
        "event_ref_list": [],
        "family_list": [],
        "parent_family_list": [],
        "note_list": [],
        "citation_list": [],
        "media_list": [],
        "tag_list": [],
        "private": False,
    }
    record.update(overrides)
    return record


class MergeState:
    """Stateful Gramps mock for exercising pre/merge/post writes."""

    def __init__(
        self,
        phoenix: dict[str, Any],
        titanic: dict[str, Any],
        *,
        merge_status: int = 200,
        mutate_titanic_on_pre_update: bool = False,
        mutate_phoenix_on_pre_update: bool = False,
        fail_phoenix_reread_after_pre: bool = False,
        fail_titanic_reread_after_pre: bool = False,
        merge_commits_then_status: int | None = None,
        concurrent_phoenix_update_after_merge: bool = False,
        mutate_phoenix_on_second_reread: bool = False,
        mutate_phoenix_on_merge_post: bool = False,
        raise_timeout_after_commit: bool = False,
    ):
        self.records = {
            phoenix["handle"]: copy.deepcopy(phoenix),
            titanic["handle"]: copy.deepcopy(titanic),
        }
        self.etags = {
            phoenix["handle"]: '"phoenix-v1"',
            titanic["handle"]: '"titanic-v1"',
        }
        self.transactions: list[dict[str, Any]] = []
        self.requests: list[tuple[str, str, dict[str, Any]]] = []
        self.merge_status = merge_status
        self.mutate_titanic_on_pre_update = mutate_titanic_on_pre_update
        self.mutate_phoenix_on_pre_update = mutate_phoenix_on_pre_update
        self.fail_phoenix_reread_after_pre = fail_phoenix_reread_after_pre
        self.fail_titanic_reread_after_pre = fail_titanic_reread_after_pre
        self.merge_commits_then_status = merge_commits_then_status
        self.concurrent_phoenix_update_after_merge = (
            concurrent_phoenix_update_after_merge
        )
        self.mutate_phoenix_on_second_reread = (
            mutate_phoenix_on_second_reread
        )
        self.mutate_phoenix_on_merge_post = mutate_phoenix_on_merge_post
        self.raise_timeout_after_commit = raise_timeout_after_commit
        self.pre_update_done = False
        self.object_type = "person"
        self.plural = "people"

    def add_transaction(self, changes: list[dict[str, Any]]) -> int:
        transaction_id = len(self.transactions) + 1
        self.transactions.append({"id": transaction_id, "changes": changes})
        return transaction_id

    def _apply_merge(self) -> None:
        phoenix = self.records["p1"]
        titanic = self.records["p2"]
        old_phoenix = copy.deepcopy(phoenix)
        # Gramps-like semantics: privacy OR, list union, phoenix name.
        phoenix["private"] = bool(
            phoenix.get("private") or titanic.get("private")
        )
        phoenix["note_list"] = list(
            dict.fromkeys(
                [
                    *(phoenix.get("note_list") or []),
                    *(titanic.get("note_list") or []),
                ]
            )
        )
        phoenix["alternate_names"] = [
            *(phoenix.get("alternate_names") or []),
            *(titanic.get("alternate_names") or []),
        ]
        self.add_transaction(
            [
                {
                    "_class": "Person",
                    "handle": "p1",
                    "old": old_phoenix,
                    "new": copy.deepcopy(phoenix),
                },
                {
                    "_class": "Person",
                    "handle": "p2",
                    "old": copy.deepcopy(titanic),
                },
            ]
        )
        del self.records["p2"]
        self.etags["p1"] = '"phoenix-merged"'

    def handler(self, request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        body = json.loads(request.content or b"{}")
        self.requests.append((request.method, request.url.path, body))
        if request.url.path == "/api/transactions/history/":
            return httpx.Response(
                200,
                json=sorted(
                    copy.deepcopy(self.transactions),
                    key=lambda item: item["id"],
                    reverse=request.url.params.get("sort") == "-id",
                ),
            )
        if request.url.path.startswith(
            "/api/transactions/history/"
        ) and request.url.path.endswith("/undo"):
            return httpx.Response(200, json={"conflicts": []})
        if request.url.path.startswith("/api/transactions/history/"):
            transaction_id = int(request.url.path.rsplit("/", 1)[-1])
            for transaction in self.transactions:
                if transaction["id"] == transaction_id:
                    return httpx.Response(200, json=transaction)
            return httpx.Response(404, json={"message": "not found"})
        if request.method == "GET":
            handle = request.url.path.rsplit("/", 1)[-1]
            if (
                handle == "p1"
                and self.pre_update_done
                and self.fail_phoenix_reread_after_pre
            ):
                return httpx.Response(500, json={"message": "phoenix read failed"})
            if (
                handle == "p2"
                and self.pre_update_done
                and self.fail_titanic_reread_after_pre
            ):
                return httpx.Response(500, json={"message": "titanic read failed"})
            if (
                handle == "p2"
                and self.pre_update_done
                and self.mutate_phoenix_on_second_reread
            ):
                self.records["p1"]["primary_name"]["first_name"] = (
                    "ConcurrentBeforePost"
                )
                self.etags["p1"] = '"phoenix-concurrent-before-post"'
            if handle not in self.records:
                return httpx.Response(404, json={"message": "not found"})
            return httpx.Response(
                200,
                json=copy.deepcopy(self.records[handle]),
                headers={"ETag": self.etags[handle]},
            )
        if request.method == "PUT":
            handle = request.url.path.rsplit("/", 1)[-1]
            old = copy.deepcopy(self.records[handle])
            self.records[handle] = copy.deepcopy(body)
            self.etags[handle] = f'"{handle}-v{len(self.transactions) + 2}"'
            self.add_transaction(
                [
                    {
                        "_class": "Person",
                        "handle": handle,
                        "old": old,
                        "new": copy.deepcopy(body),
                    }
                ]
            )
            if handle == "p1":
                self.pre_update_done = True
                if self.mutate_phoenix_on_pre_update:
                    self.records["p1"]["primary_name"]["first_name"] = (
                        "ConcurrentPhoenix"
                    )
                    self.etags["p1"] = '"phoenix-concurrent"'
                if self.mutate_titanic_on_pre_update:
                    self.records["p2"]["primary_name"]["first_name"] = (
                        "Concurrent"
                    )
                    self.etags["p2"] = '"titanic-v2"'
            return httpx.Response(200, json=[{"new": body}])
        if request.method == "POST" and request.url.path.endswith("/merge/p2"):
            if self.merge_status != 200:
                return httpx.Response(
                    self.merge_status, json={"message": "merge conflict"}
                )
            if self.mutate_phoenix_on_merge_post:
                self.records["p1"]["primary_name"]["first_name"] = (
                    "ConcurrentAtMerge"
                )
                self.etags["p1"] = '"phoenix-concurrent-at-merge"'
            self._apply_merge()
            if self.raise_timeout_after_commit:
                raise httpx.ReadTimeout("merge response timed out", request=request)
            if self.merge_commits_then_status is not None:
                return httpx.Response(
                    self.merge_commits_then_status,
                    json={"message": "merge response lost"},
                )
            if self.concurrent_phoenix_update_after_merge:
                old_phoenix = copy.deepcopy(self.records["p1"])
                self.records["p1"]["primary_name"]["first_name"] = (
                    "ConcurrentAfterMerge"
                )
                self.etags["p1"] = '"phoenix-concurrent-after-merge"'
                self.add_transaction(
                    [
                        {
                            "_class": "Person",
                            "handle": "p1",
                            "old": old_phoenix,
                            "new": copy.deepcopy(self.records["p1"]),
                        }
                    ]
                )
            return httpx.Response(200, json={})
        return httpx.Response(404, json={"message": "unexpected"})


@pytest.mark.anyio
async def test_duplicate_candidates_all_types(merge_env, monkeypatch):
    people = [
        {
            "handle": "p1",
            "gramps_id": "I1",
            "primary_name.first_name": "Ada",
            "primary_name.surname_list[0].surname": "Lovelace",
            "birth.date": {"year": 1815},
            "death.date": {"year": 1852},
            "birth.place.title": "London",
        },
        {
            "handle": "p2",
            "gramps_id": "I2",
            "primary_name.first_name": "Ada",
            "primary_name.surname_list[0].surname": "Lovelace",
            "birth.date": {"year": 1815},
            "death.date": {"year": 1852},
            "birth.place.title": "London",
        },
        {
            "handle": "p3",
            "gramps_id": "I3",
            "primary_name.first_name": "Grace",
            "primary_name.surname_list[0].surname": "Hopper",
            "birth.date": {"year": 1906},
        },
    ]
    places = [
        {
            "handle": "pl1",
            "gramps_id": "P1",
            "name.value": "Boston",
            "place_type": "City",
            "lat": "42.3",
            "long": "-71.0",
        },
        {
            "handle": "pl2",
            "gramps_id": "P2",
            "name.value": "Boston",
            "place_type": "City",
            "lat": "42.3",
            "long": "-71.0",
        },
    ]
    sources = [
        {
            "handle": "s1",
            "gramps_id": "S1",
            "title": "Parish Register",
            "author": "A. Author",
            "pubinfo": "Boston, 1900",
            "abbrev": "PR",
        },
        {
            "handle": "s2",
            "gramps_id": "S2",
            "title": "Parish Register",
            "author": "A. Author",
            "pubinfo": "Boston, 1900",
            "abbrev": "PR",
        },
    ]
    media = [
        {
            "handle": "m1",
            "gramps_id": "M1",
            "desc": "Portrait",
            "path": "/photos/portrait.jpg",
            "mime": "image/jpeg",
            "checksum": "abc123",
        },
        {
            "handle": "m2",
            "gramps_id": "M2",
            "desc": "Portrait",
            "path": "/other/portrait.jpg",
            "mime": "image/jpeg",
            "checksum": "abc123",
        },
    ]
    families = [
        {
            "handle": "f1",
            "gramps_id": "F1",
            "father_handle": "p1",
            "mother_handle": "p2",
            "child_ref_list": [{"ref": "c1"}],
            "type": "Married",
            "father_surname": "Smith",
            "mother_surname": "Doe",
        },
        {
            "handle": "f2",
            "gramps_id": "F2",
            "father_handle": "p3",
            "mother_handle": "p4",
            "child_ref_list": [{"ref": "c1"}],
            "type": "Married",
            "father_surname": "Smith",
            "mother_surname": "Doe",
        },
    ]
    payloads = {
        "/api/people/query/": people,
        "/api/places/query/": places,
        "/api/sources/query/": sources,
        "/api/media/query/": media,
        "/api/families/query/": families,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.url.path in payloads:
            return httpx.Response(
                200, json={"items": payloads[request.url.path], "count": 3}
            )
        return httpx.Response(404, json={"message": "unexpected"})

    async with connect(monkeypatch, handler) as client:
        for object_type in ("person", "place", "source", "media", "family"):
            result = await client.call_tool(
                "gramps_find_duplicate_candidates",
                {"object_type": object_type},
            )
            assert result.is_error is False, result.content
            payload = result.structured_content
            assert payload["object_type"] == object_type
            assert payload["examined"] >= 2
            assert payload["candidate_count"] >= 1
            candidate = payload["candidates"][0]
            assert candidate["score"] >= payload["threshold"]
            assert candidate["evidence"]
            assert candidate["suggested_phoenix_handle"] in {
                candidate["left"]["handle"],
                candidate["right"]["handle"],
            }
            # The lexicographically smaller handle wins equal completeness.
            assert candidate["suggested_phoenix_handle"] == min(
                candidate["left"]["handle"], candidate["right"]["handle"]
            )


@pytest.mark.anyio
async def test_duplicate_candidates_paginates_and_reports_has_more(
    merge_env, monkeypatch
):
    calls: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        body = json.loads(request.content or b"{}")
        calls.append(body)
        return httpx.Response(
            200,
            json={
                "items": [
                    {
                        "handle": "p1",
                        "gramps_id": "I1",
                        "primary_name.first_name": "Ada",
                        "primary_name.surname_list[0].surname": "Lovelace",
                        "birth.date": {"year": 1815},
                        "death.date": {"year": 1852},
                        "birth.place.title": "London",
                    },
                    {
                        "handle": "p2",
                        "gramps_id": "I2",
                        "primary_name.first_name": "Ada",
                        "primary_name.surname_list[0].surname": "Lovelace",
                        "birth.date": {"year": 1815},
                        "death.date": {"year": 1852},
                        "birth.place.title": "London",
                    },
                ],
                "next_after": "next-cursor",
            },
        )

    async with connect(monkeypatch, handler) as client:
        result = await client.call_tool(
            "gramps_find_duplicate_candidates",
            {"object_type": "person", "scan_limit": 2},
        )
        assert result.is_error is False
        payload = result.structured_content
        assert payload["examined"] == 2
        assert payload["has_more"] is True
        assert payload["candidate_count"] == 1
        assert len(calls) == 1
        assert calls[0]["limit"] == 2


@pytest.mark.anyio
async def test_preview_merge_is_read_only_and_reports_conflicts(
    merge_env, monkeypatch
):
    phoenix = person(
        "p1",
        "Ada",
        "Lovelace",
        event_ref_list=[{"_class": "EventRef", "ref": "e1", "role": "Primary"}],
        note_list=["n1", "shared"],
        private=False,
    )
    titanic = person(
        "p2",
        "Augusta",
        "Byron",
        note_list=["n2", "shared"],
        private=True,
    )
    methods: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        methods.append(request.method)
        if request.url.path == "/api/people/p1":
            return httpx.Response(200, json=phoenix, headers={"ETag": '"p1-v1"'})
        if request.url.path == "/api/people/p2":
            return httpx.Response(200, json=titanic, headers={"ETag": '"p2-v1"'})
        return httpx.Response(404, json={"message": "unexpected"})

    async with connect(monkeypatch, handler) as client:
        result = await client.call_tool(
            "gramps_preview_merge",
            {
                "object_type": "person",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
            },
        )
        assert result.is_error is False
        payload = result.structured_content
        assert payload["phoenix"] == {
            "handle": "p1",
            "gramps_id": "I-p1",
            "label": "Ada Lovelace",
        }
        assert payload["conflicts"] == ["primary_name"]
        assert payload["unresolved_conflicts"] == ["primary_name"]
        assert payload["merge_behavior"]["titanic_deleted"] is True
        fields = {field["path"]: field for field in payload["fields"]}
        assert fields["primary_name"]["status"] == "different"
        assert fields["primary_name"]["conflict"] is True
        assert fields["event_ref_list"]["kind"] == "managed"
        assert fields["note_list"]["overlap"] == {
            "phoenix": 2,
            "titanic": 2,
            "common": 1,
            "phoenix_only": 1,
            "titanic_only": 1,
        }
        assert payload["suggested_plan"]["choices"]["private"] == "titanic"
        assert payload["suggested_plan"]["choices"]["event_ref_list"] == "union"
    assert methods == ["GET", "GET"]


@pytest.mark.anyio
async def test_plan_merge_choices_custom_values_and_validation(
    merge_env, monkeypatch
):
    phoenix = person("p1", "Ada", "Lovelace")
    titanic = person("p2", "Augusta", "Byron")

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.url.path == "/api/people/p1":
            return httpx.Response(200, json=phoenix, headers={"ETag": '"p1-v1"'})
        if request.url.path == "/api/people/p2":
            return httpx.Response(200, json=titanic, headers={"ETag": '"p2-v1"'})
        return httpx.Response(404, json={"message": "unexpected"})

    async with connect(monkeypatch, handler) as client:
        result = await client.call_tool(
            "gramps_plan_merge",
            {
                "object_type": "person",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
                "choices": {"primary_name": "titanic"},
                "values": {
                    "gender": "female",
                    "note_list": ["n3"],
                    "alternate_names": [
                        {"first_name": "Custom", "surname_list": [{"surname": "Name"}]}
                    ],
                },
            },
        )
        assert result.is_error is False, result.content
        payload = result.structured_content
        plan = payload["plan"]
        assert plan["version"] == 1
        assert plan["phoenix_fingerprint"].startswith("sha256:")
        assert plan["values"]["gender"] == 0
        assert plan["values"]["note_list"] == ["n3"]
        assert plan["values"]["alternate_names"][0]["_class"] == "Name"
        assert plan["choices"]["primary_name"] == "titanic"
        assert plan["unresolved_conflicts"] == []
        assert payload["result_preview"]["object"]["primary_name"]["first_name"] == (
            "Augusta"
        )
        assert payload["pre_update_fields"]
        assert "alternate_names" in payload["enforced_fields"]

        bad_calls = [
            {"choices": {"gender": "union"}},
            {"choices": {"unknown_field": "phoenix"}},
            {"choices": {"event_ref_list": "phoenix"}},
            {"values": {"gender": 9}},
            {"values": {"note_list": ["not a handle"]}},
            {"values": {"confidence": 9}},
        ]
        for extra in bad_calls:
            bad = await client.call_tool(
                "gramps_plan_merge",
                {
                    "object_type": "person",
                    "phoenix_handle": "p1",
                    "titanic_handle": "p2",
                    **extra,
                },
            )
            assert bad.is_error is True, extra


@pytest.mark.anyio
async def test_family_parent_choice_rules(merge_env, monkeypatch):
    phoenix = {
        "_class": "Family",
        "handle": "f1",
        "gramps_id": "F1",
        "father_handle": "father1",
        "mother_handle": "mother1",
        "type": "Married",
        "child_ref_list": [{"_class": "ChildRef", "ref": "c1"}],
        "private": False,
    }
    titanic = {
        "_class": "Family",
        "handle": "f2",
        "gramps_id": "F2",
        "father_handle": "father2",
        "mother_handle": "mother1",
        "type": "Married",
        "child_ref_list": [{"_class": "ChildRef", "ref": "c2"}],
        "private": False,
    }
    empty_father = {**phoenix, "father_handle": None}

    def handler_for(left: dict[str, Any], right: dict[str, Any]):
        def handler(request: httpx.Request) -> httpx.Response:
            token = token_response(request)
            if token:
                return token
            if request.url.path == "/api/families/f1":
                return httpx.Response(200, json=left, headers={"ETag": '"f1-v1"'})
            if request.url.path == "/api/families/f2":
                return httpx.Response(200, json=right, headers={"ETag": '"f2-v1"'})
            return httpx.Response(404, json={"message": "unexpected"})

        return handler

    async with connect(monkeypatch, handler_for(phoenix, titanic)) as client:
        default = await client.call_tool(
            "gramps_plan_merge",
            {
                "object_type": "family",
                "phoenix_handle": "f1",
                "titanic_handle": "f2",
            },
        )
        assert default.is_error is False
        payload = default.structured_content
        assert payload["unresolved_conflicts"] == ["father_handle"]
        assert payload["plan"]["phoenix_father_handle"] == "father1"

        chosen = await client.call_tool(
            "gramps_plan_merge",
            {
                "object_type": "family",
                "phoenix_handle": "f1",
                "titanic_handle": "f2",
                "choices": {"father_handle": "titanic"},
            },
        )
        assert chosen.is_error is False
        assert chosen.structured_content["plan"]["phoenix_father_handle"] == (
            "father2"
        )
        assert chosen.structured_content["unresolved_conflicts"] == []

        bad_child = await client.call_tool(
            "gramps_plan_merge",
            {
                "object_type": "family",
                "phoenix_handle": "f1",
                "titanic_handle": "f2",
                "choices": {"child_ref_list": "phoenix"},
            },
        )
        assert bad_child.is_error is True
        union_child = await client.call_tool(
            "gramps_plan_merge",
            {
                "object_type": "family",
                "phoenix_handle": "f1",
                "titanic_handle": "f2",
                "choices": {"child_ref_list": "union"},
            },
        )
        assert union_child.is_error is False

    async with connect(monkeypatch, handler_for(empty_father, titanic)) as client:
        empty_choice = await client.call_tool(
            "gramps_plan_merge",
            {
                "object_type": "family",
                "phoenix_handle": "f1",
                "titanic_handle": "f2",
                "choices": {"father_handle": "phoenix"},
            },
        )
        assert empty_choice.is_error is True


@pytest.mark.anyio
async def test_merge_requires_confirmation_and_defaults_to_dry_run(
    merge_env, monkeypatch
):
    state = MergeState(person("p1", "Ada", "Lovelace"), person("p2", "Augusta", "Byron"))
    async with connect(monkeypatch, state.handler, writes=True) as client:
        before = len(state.requests)
        missing_confirm = await client.call_tool(
            "gramps_merge_records",
            {
                "object_type": "person",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
                "dry_run": False,
            },
        )
        assert missing_confirm.is_error is True
        assert len(state.requests) == before

        dry_run = await client.call_tool(
            "gramps_merge_records",
            {
                "object_type": "person",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
            },
        )
        assert dry_run.is_error is False
        assert dry_run.structured_content["operation"] == "merge_dry_run"
        assert dry_run.structured_content["dry_run"] is True
        assert not any(method == "PUT" for method, _, _ in state.requests)
        assert not any(
            method == "POST" and path.endswith("/merge/p2")
            for method, path, _ in state.requests
        )


@pytest.mark.anyio
async def test_merge_rejects_stale_plan(merge_env, monkeypatch):
    state = MergeState(person("p1", "Ada", "Lovelace"), person("p2", "Augusta", "Byron"))

    async with connect(monkeypatch, state.handler, writes=True) as client:
        planned = await client.call_tool(
            "gramps_plan_merge",
            {
                "object_type": "person",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
            },
        )
        plan = planned.structured_content["plan"]
        state.etags["p2"] = '"titanic-v2"'
        state.records["p2"]["primary_name"]["first_name"] = "Changed"
        before = len(state.requests)
        result = await client.call_tool(
            "gramps_merge_records",
            {
                "object_type": "person",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
                "plan": plan,
                "dry_run": False,
                "confirm": True,
            },
        )
        assert result.is_error is True
        assert "changed" in result.content[0].text.lower()
        assert not any(
            method == "PUT" or (method == "POST" and path.endswith("/merge/p2"))
            for method, path, _ in state.requests[before:]
        )


@pytest.mark.anyio
async def test_merge_executes_pre_update_merge_post_update_and_builds_undo_plan(
    merge_env, monkeypatch
):
    phoenix = person(
        "p1", "Ada", "Lovelace", note_list=["n1"], private=False
    )
    titanic = person(
        "p2", "Augusta", "Byron", note_list=["n2"], private=True
    )
    state = MergeState(phoenix, titanic)
    async with connect(monkeypatch, state.handler, writes=True) as client:
        planned = await client.call_tool(
            "gramps_plan_merge",
            {
                "object_type": "person",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
                "choices": {
                    "primary_name": "titanic",
                    "private": "phoenix",
                    "note_list": "phoenix",
                },
            },
        )
        assert planned.is_error is False, planned.content
        plan = planned.structured_content["plan"]
        result = await client.call_tool(
            "gramps_merge_records",
            {
                "object_type": "person",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
                "plan": plan,
                "dry_run": False,
                "confirm": True,
            },
        )
        assert result.is_error is False, result.content
        payload = result.structured_content
        assert payload["operation"] == "merged"
        assert payload["titanic_deleted"] is True
        assert payload["pre_merge_update"]["performed"] is True
        assert payload["pre_merge_update"]["transaction_id"] == 1
        assert payload["merge"]["transaction_id"] == 2
        assert payload["post_merge_update"]["performed"] is True
        assert payload["post_merge_update"]["transaction_id"] == 3
        assert set(payload["post_merge_update"]["fields"]) == {
            "private",
            "note_list",
        }
        assert [step["role"] for step in payload["undo_plan"]["steps"]] == [
            "post_merge_update",
            "merge",
            "pre_merge_update",
        ]
        assert payload["undo_plan"]["complete"] is True
        assert payload["phoenix"]["primary_name"]["first_name"] == "Augusta"
        assert payload["phoenix"]["private"] is False
        assert payload["phoenix"]["note_list"] == ["n1"]

        writes = [
            (method, path, body)
            for method, path, body in state.requests
            if method in {"PUT", "POST"}
            and path != "/api/token/"
            and not path.endswith("/query/")
        ]
        assert [method for method, _, _ in writes] == ["PUT", "POST", "PUT"]
        assert writes[1][1] == "/api/people/p1/merge/p2"
        assert writes[1][2] == {"family_merger": True}
        assert writes[0][2]["primary_name"]["first_name"] == "Augusta"
        assert writes[2][2]["private"] is False
        assert writes[2][2]["note_list"] == ["n1"]


@pytest.mark.anyio
async def test_merge_post_update_enforces_privacy_and_lists(
    merge_env, monkeypatch
):
    phoenix = person("p1", "Ada", "Lovelace", note_list=["n1"], private=False)
    titanic = person("p2", "Augusta", "Byron", note_list=["n2"], private=True)
    state = MergeState(phoenix, titanic)
    async with connect(monkeypatch, state.handler, writes=True) as client:
        planned = await client.call_tool(
            "gramps_plan_merge",
            {
                "object_type": "person",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
                "choices": {
                    "primary_name": "phoenix",
                    "private": "phoenix",
                    "note_list": "phoenix",
                },
            },
        )
        plan = planned.structured_content["plan"]
        result = await client.call_tool(
            "gramps_merge_records",
            {
                "object_type": "person",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
                "plan": plan,
                "dry_run": False,
                "confirm": True,
            },
        )
        payload = result.structured_content
        post = payload["post_merge_update"]
        assert post["performed"] is True
        assert set(post["fields"]) == {"private", "note_list"}
        changes = {change["path"]: change for change in post["changes"]}
        assert changes["private"]["to"] is False
        assert changes["note_list"]["to"] == ["n1"]


@pytest.mark.anyio
async def test_merge_aborts_if_titanic_changes_after_pre_update(
    merge_env, monkeypatch
):
    state = MergeState(
        person("p1", "Ada", "Lovelace"),
        person("p2", "Augusta", "Byron"),
        mutate_titanic_on_pre_update=True,
    )
    async with connect(monkeypatch, state.handler, writes=True) as client:
        planned = await client.call_tool(
            "gramps_plan_merge",
            {
                "object_type": "person",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
                "choices": {"primary_name": "phoenix"},
            },
        )
        result = await client.call_tool(
            "gramps_merge_records",
            {
                "object_type": "person",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
                "plan": planned.structured_content["plan"],
                "dry_run": False,
                "confirm": True,
            },
        )
        assert result.is_error is False, result.content
        payload = result.structured_content
        assert payload["operation"] == "aborted"
        assert payload["conflict"] is True
        assert payload["pre_merge_update"]["performed"] is True
        assert [step["role"] for step in payload["undo_plan"]["steps"]] == [
            "pre_merge_update"
        ]
        assert not any(
            method == "POST" and path.endswith("/merge/p2")
            for method, path, _ in state.requests
        )


@pytest.mark.anyio
async def test_merge_failure_returns_structured_undo_plan(
    merge_env, monkeypatch
):
    state = MergeState(
        person("p1", "Ada", "Lovelace"),
        person("p2", "Augusta", "Byron"),
        merge_status=409,
    )
    async with connect(monkeypatch, state.handler, writes=True) as client:
        planned = await client.call_tool(
            "gramps_plan_merge",
            {
                "object_type": "person",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
                "choices": {"primary_name": "phoenix"},
            },
        )
        result = await client.call_tool(
            "gramps_merge_records",
            {
                "object_type": "person",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
                "plan": planned.structured_content["plan"],
                "dry_run": False,
                "confirm": True,
            },
        )
        assert result.is_error is False, result.content
        payload = result.structured_content
        assert payload["operation"] == "merge_failed"
        assert payload["status_code"] == 409
        assert payload["conflict"] is True
        assert [step["role"] for step in payload["undo_plan"]["steps"]] == [
            "pre_merge_update"
        ]


@pytest.mark.anyio
async def test_merge_undo_plan_from_history(merge_env, monkeypatch):
    transactions = [
        {
            "id": 104,
            "changes": [
                {
                    "_class": "Person",
                    "handle": "p1",
                    "old": {"handle": "p1"},
                    "new": {"handle": "p1", "note": "later"},
                }
            ],
        },
        {
            "id": 103,
            "changes": [
                {
                    "_class": "Person",
                    "handle": "p1",
                    "old": {"handle": "p1"},
                    "new": {"handle": "p1", "note": "post"},
                }
            ],
        },
        {
            "id": 102,
            "changes": [
                {
                    "_class": "Person",
                    "handle": "p2",
                    "old": {"handle": "p2"},
                }
            ],
        },
        {
            "id": 101,
            "changes": [
                {
                    "_class": "Person",
                    "handle": "p1",
                    "old": {"handle": "p1"},
                    "new": {"handle": "p1", "note": "pre"},
                }
            ],
        },
    ]
    checks: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.url.path == "/api/transactions/history/":
            reverse = request.url.params.get("sort") == "-id"
            return httpx.Response(
                200,
                json=sorted(
                    transactions,
                    key=lambda item: item["id"],
                    reverse=reverse,
                ),
            )
        if request.url.path.startswith("/api/transactions/history/"):
            transaction_id = int(request.url.path.split("/")[-2])
            checks.append(transaction_id)
            return httpx.Response(200, json={"transaction_id": transaction_id})
        return httpx.Response(404, json={"message": "unexpected"})

    async with connect(monkeypatch, handler) as client:
        auto = await client.call_tool(
            "gramps_get_merge_undo_plan",
            {
                "object_type": "person",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
            },
        )
        assert auto.is_error is False, auto.content
        payload = auto.structured_content
        assert [step["transaction_id"] for step in payload["steps"]] == [102]
        assert payload["complete"] is False
        assert payload["pre_merge_candidate"]["transaction_id"] == 101
        assert payload["post_merge_candidate"]["transaction_id"] == 103
        assert payload["steps"][0]["check_result"] == {"transaction_id": 102}
        assert checks == [102]

        explicit = await client.call_tool(
            "gramps_get_merge_undo_plan",
            {
                "object_type": "person",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
                "merge_transaction_id": 102,
                "pre_merge_transaction_id": 101,
                "post_merge_transaction_id": 103,
            },
        )
        assert explicit.is_error is False
        assert [
            (step["role"], step["transaction_id"])
            for step in explicit.structured_content["steps"]
        ] == [
            ("post_merge_update", 103),
            ("merge", 102),
            ("pre_merge_update", 101),
        ]
        assert explicit.structured_content["complete"] is True


@pytest.mark.anyio
async def test_workbench_supports_all_merge_types(merge_env, monkeypatch):
    records = {
        "person": person("p1", "Ada", "Lovelace"),
        "family": {
            "_class": "Family",
            "handle": "f1",
            "gramps_id": "F1",
            "father_handle": "fa1",
            "mother_handle": "mo1",
            "type": "Married",
            "child_ref_list": [],
            "private": False,
        },
        "event": {
            "_class": "Event",
            "handle": "e1",
            "gramps_id": "E1",
            "type": "Birth",
            "date": {"_class": "Date", "text": "1815"},
            "place": "pl1",
            "description": "Birth",
            "private": False,
        },
        "place": {
            "_class": "Place",
            "handle": "pl1",
            "gramps_id": "P1",
            "name": {"_class": "PlaceName", "value": "London"},
            "place_type": "City",
            "lat": "51.5",
            "long": "-0.1",
            "private": False,
        },
        "source": {
            "_class": "Source",
            "handle": "s1",
            "gramps_id": "S1",
            "title": "Parish Register",
            "author": "A. Author",
            "pubinfo": "1900",
            "abbrev": "PR",
            "private": False,
        },
        "citation": {
            "_class": "Citation",
            "handle": "c1",
            "gramps_id": "C1",
            "source_handle": "s1",
            "page": "1",
            "confidence": 2,
            "date": {"_class": "Date", "text": "1900"},
            "private": False,
        },
        "media": {
            "_class": "Media",
            "handle": "m1",
            "gramps_id": "M1",
            "desc": "Portrait",
            "path": "portrait.jpg",
            "mime": "image/jpeg",
            "checksum": "abc",
            "private": False,
        },
        "note": {
            "_class": "Note",
            "handle": "n1",
            "gramps_id": "N1",
            "text": {"_class": "StyledText", "string": "Note"},
            "type": "Research",
            "format": 0,
            "private": False,
        },
        "repository": {
            "_class": "Repository",
            "handle": "r1",
            "gramps_id": "R1",
            "name": "Archive",
            "type": "Archive",
            "private": False,
        },
    }

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        parts = request.url.path.strip("/").split("/")
        if len(parts) == 3 and parts[0] == "api":
            record = records.get(parts[1][:-1] if parts[1].endswith("s") else parts[1])
            # Match by the handle suffix instead of guessing plurals.
            for candidate in records.values():
                if candidate["handle"] == parts[2]:
                    record = candidate
                    break
            if record is not None:
                return httpx.Response(
                    200, json=record, headers={"ETag": f'"{parts[2]}-v1"'}
                )
        return httpx.Response(404, json={"message": "unexpected"})

    async with connect(monkeypatch, handler) as client:
        for object_type, record in list(records.items()):
            other = copy.deepcopy(record)
            other["handle"] = f"{record['handle']}-2"
            other["gramps_id"] = f"{record['gramps_id']}-2"
            records[other["handle"]] = other
            try:
                result = await client.call_tool(
                    "gramps_preview_merge",
                    {
                        "object_type": object_type,
                        "phoenix_handle": record["handle"],
                        "titanic_handle": other["handle"],
                    },
                )
                assert result.is_error is False, (
                    object_type,
                    result.content,
                )
                payload = result.structured_content
                assert payload["fields"]
                assert payload["merge_behavior"]["description"]
                assert payload["suggested_plan"]["object_type"] == object_type
            finally:
                del records[other["handle"]]


@pytest.mark.anyio
async def test_merge_tool_gating_and_annotations(merge_env, monkeypatch):
    read_only = {
        tool.name: tool
        for tool in await build_server(
            enable_writes=False, toolsets=frozenset({"all"})
        ).list_tools()
    }
    for func in MERGE_READ_TOOLS:
        assert func.__name__ in read_only
        assert read_only[func.__name__].annotations.read_only_hint is True
    assert "gramps_find_duplicate_candidates" in read_only
    assert "gramps_merge_records" not in read_only

    with_writes = {
        tool.name: tool
        for tool in await build_server(
            enable_writes=True,
            enable_admin=True,
            toolsets=frozenset({"all"}),
        ).list_tools()
    }
    for name in MERGE_WRITE_TOOL_NAMES:
        tool = with_writes[name]
        assert tool.annotations.read_only_hint is False
        assert tool.annotations.destructive_hint is True
        assert tool.annotations.idempotent_hint is False
    assert with_writes["gramps_merge_objects"].annotations.destructive_hint is True
    assert with_writes["gramps_apply_proposal"].annotations.destructive_hint is True


@pytest.mark.anyio
async def test_merge_interactive_confirmation_and_dry_run_skip(
    merge_env, monkeypatch
):
    state = MergeState(person("p1", "Ada", "Lovelace"), person("p2", "Augusta", "Byron"))
    real_client = GrampsClient

    def factory(settings):
        return real_client(settings, transport=httpx.MockTransport(state.handler))

    monkeypatch.setattr(server_module, "GrampsClient", factory)
    calls: list[str] = []

    async def accept(_context, _params):
        calls.append("elicit")
        return mcp_types.ElicitResult(action="accept", content={"confirm": True})

    async with Client(
        build_server(enable_writes=True, toolsets=frozenset({"all"})),
        elicitation_callback=accept,
        mode="legacy",
    ) as client:
        dry = await client.call_tool(
            "gramps_merge_records",
            {
                "object_type": "person",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
                "interactive_confirm": True,
            },
        )
        assert dry.is_error is False, dry.content
        assert dry.structured_content["operation"] == "merge_dry_run"
        assert calls == []

        executed = await client.call_tool(
            "gramps_merge_records",
            {
                "object_type": "person",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
                "dry_run": False,
                "interactive_confirm": True,
                "acknowledge_conflicts": True,
            },
        )
        assert executed.is_error is False, executed.content
        assert executed.structured_content["operation"] == "merged"
        assert calls == ["elicit"]


@pytest.mark.anyio
async def test_audit_redacts_merge_plan_and_values(
    merge_env, monkeypatch, tmp_path
):
    audit_path = tmp_path / "audit.log"
    monkeypatch.setenv("GRAMPS_MCP_AUDIT_LOG", str(audit_path))
    phoenix = person("p1", "Ada", "Lovelace")
    titanic = person("p2", "Augusta", "Byron")

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.url.path == "/api/people/p1":
            return httpx.Response(200, json=phoenix, headers={"ETag": '"p1-v1"'})
        if request.url.path == "/api/people/p2":
            return httpx.Response(200, json=titanic, headers={"ETag": '"p2-v1"'})
        return httpx.Response(404, json={"message": "unexpected"})

    async with connect(monkeypatch, handler, writes=True) as client:
        planned = await client.call_tool(
            "gramps_plan_merge",
            {
                "object_type": "person",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
            },
        )
        plan = planned.structured_content["plan"]
        result = await client.call_tool(
            "gramps_merge_records",
            {
                "object_type": "person",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
                "plan": plan,
                "choices": None,
                "values": {"note_list": ["secret-note-handle"]},
                "dry_run": True,
            },
        )
        # plan and values are mutually exclusive; use a separate dry run for
        # the values redaction assertion.
        assert result.is_error is True
        direct = await client.call_tool(
            "gramps_merge_records",
            {
                "object_type": "person",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
                "values": {"note_list": ["secret-note-handle"]},
                "choices": {"primary_name": "phoenix"},
                "dry_run": True,
            },
        )
        assert direct.is_error is False, direct.content

    events = [json.loads(line) for line in audit_path.read_text().splitlines()]
    merge_events = [
        event for event in events if event["tool"] == "gramps_merge_records"
    ]
    assert merge_events
    last = merge_events[-1]
    assert last["arguments"]["values"] == "<redacted>"
    assert last["arguments"]["choices"] == {"primary_name": "phoenix"}
    assert "secret-note-handle" not in audit_path.read_text()
    plan_event = merge_events[0]
    assert plan_event["arguments"]["plan"] == "<redacted>"
    assert "secret-note-handle" not in json.dumps(plan_event)

@pytest.mark.anyio
async def test_undo_plan_reads_live_transaction_shape(merge_env, monkeypatch):
    """Gramps returns obj_class/obj_handle/trans_type/old_data/new_data."""

    transactions = [
        {
            "id": 5,
            "changes": [
                {
                    "obj_class": "Note",
                    "obj_handle": "n2",
                    "trans_type": 2,
                    "old_data": {"_class": "Note", "handle": "n2"},
                    "new_data": {},
                }
            ],
        },
        {
            "id": 4,
            "changes": [
                {
                    "obj_class": "Note",
                    "obj_handle": "n1",
                    "trans_type": 1,
                    "old_data": {"_class": "Note", "handle": "n1"},
                    "new_data": {"_class": "Note", "handle": "n1"},
                }
            ],
        },
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.url.path == "/api/transactions/history/":
            return httpx.Response(200, json=transactions)
        if request.url.path.startswith("/api/transactions/history/"):
            return httpx.Response(200, json={"conflicts": []})
        return httpx.Response(404, json={"message": "unexpected"})

    async with connect(monkeypatch, handler) as client:
        result = await client.call_tool(
            "gramps_get_merge_undo_plan",
            {
                "object_type": "note",
                "phoenix_handle": "n1",
                "titanic_handle": "n2",
            },
        )
        assert result.is_error is False, result.content
        payload = result.structured_content
        assert [step["transaction_id"] for step in payload["steps"]] == [5]
        assert payload["pre_merge_candidate"]["transaction_id"] == 4


@pytest.mark.anyio
async def test_merge_aborts_when_phoenix_changes_after_pre_update(
    merge_env, monkeypatch
):
    state = MergeState(
        person("p1", "Ada", "Lovelace"),
        person("p2", "Augusta", "Byron"),
        mutate_phoenix_on_pre_update=True,
    )
    async with connect(monkeypatch, state.handler, writes=True) as client:
        planned = await client.call_tool(
            "gramps_plan_merge",
            {
                "object_type": "person",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
                "choices": {"primary_name": "titanic"},
            },
        )
        result = await client.call_tool(
            "gramps_merge_records",
            {
                "object_type": "person",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
                "plan": planned.structured_content["plan"],
                "dry_run": False,
                "confirm": True,
            },
        )
        assert result.is_error is False, result.content
        payload = result.structured_content
        assert payload["operation"] == "aborted"
        assert payload["reason"] == "phoenix_changed_after_pre_update"
        assert payload["conflict"] is True
        assert payload["pre_merge_update"]["transaction_id"] == 1
        assert [step["role"] for step in payload["undo_plan"]["steps"]] == [
            "pre_merge_update"
        ]
    assert not any(
        method == "POST" and path.endswith("/merge/p2")
        for method, path, _ in state.requests
    )


@pytest.mark.anyio
async def test_merge_aborts_with_undo_when_phoenix_reread_fails(
    merge_env, monkeypatch
):
    state = MergeState(
        person("p1", "Ada", "Lovelace"),
        person("p2", "Augusta", "Byron"),
        fail_phoenix_reread_after_pre=True,
    )
    async with connect(monkeypatch, state.handler, writes=True) as client:
        planned = await client.call_tool(
            "gramps_plan_merge",
            {
                "object_type": "person",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
                "choices": {"primary_name": "titanic"},
            },
        )
        result = await client.call_tool(
            "gramps_merge_records",
            {
                "object_type": "person",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
                "plan": planned.structured_content["plan"],
                "dry_run": False,
                "confirm": True,
            },
        )
        assert result.is_error is False, result.content
        payload = result.structured_content
        assert payload["operation"] == "aborted"
        assert payload["reason"] == "phoenix_reread_failed"
        assert payload["conflict"] is False
        assert payload["retryable"] is True
        assert payload["pre_merge_update"]["transaction_id"] == 1
        assert [step["role"] for step in payload["undo_plan"]["steps"]] == [
            "pre_merge_update"
        ]
    assert not any(
        method == "POST" and path.endswith("/merge/p2")
        for method, path, _ in state.requests
    )


@pytest.mark.anyio
async def test_merge_aborts_with_undo_when_titanic_reread_fails(
    merge_env, monkeypatch
):
    state = MergeState(
        person("p1", "Ada", "Lovelace"),
        person("p2", "Augusta", "Byron"),
        fail_titanic_reread_after_pre=True,
    )
    async with connect(monkeypatch, state.handler, writes=True) as client:
        planned = await client.call_tool(
            "gramps_plan_merge",
            {
                "object_type": "person",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
                "choices": {"primary_name": "titanic"},
            },
        )
        result = await client.call_tool(
            "gramps_merge_records",
            {
                "object_type": "person",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
                "plan": planned.structured_content["plan"],
                "dry_run": False,
                "confirm": True,
            },
        )
        assert result.is_error is False, result.content
        payload = result.structured_content
        assert payload["operation"] == "aborted"
        assert payload["reason"] == "titanic_reread_failed"
        assert payload["conflict"] is False
        assert payload["retryable"] is True
        assert payload["pre_merge_update"]["transaction_id"] == 1
        assert [step["role"] for step in payload["undo_plan"]["steps"]] == [
            "pre_merge_update"
        ]
    assert not any(
        method == "POST" and path.endswith("/merge/p2")
        for method, path, _ in state.requests
    )


@pytest.mark.anyio
async def test_merge_recovers_when_response_is_lost_but_history_commits(
    merge_env, monkeypatch
):
    state = MergeState(
        person("p1", "Ada", "Lovelace", note_list=["n1"], private=False),
        person("p2", "Augusta", "Byron", note_list=["n2"], private=True),
        merge_commits_then_status=500,
    )
    async with connect(monkeypatch, state.handler, writes=True) as client:
        planned = await client.call_tool(
            "gramps_plan_merge",
            {
                "object_type": "person",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
                "choices": {
                    "primary_name": "titanic",
                    "private": "phoenix",
                    "note_list": "phoenix",
                },
            },
        )
        result = await client.call_tool(
            "gramps_merge_records",
            {
                "object_type": "person",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
                "plan": planned.structured_content["plan"],
                "dry_run": False,
                "confirm": True,
            },
        )
        assert result.is_error is False, result.content
        payload = result.structured_content
        assert payload["operation"] == "merged"
        assert payload["recovered_from_history"] is True
        assert payload["merge"]["transaction_id"] == 2
        assert payload["post_merge_update"]["transaction_id"] == 3
        assert [step["role"] for step in payload["undo_plan"]["steps"]] == [
            "post_merge_update",
            "merge",
            "pre_merge_update",
        ]


@pytest.mark.anyio
async def test_ambiguous_merge_failure_returns_unknown_outcome(
    merge_env, monkeypatch
):
    state = MergeState(
        person("p1", "Ada", "Lovelace"),
        person("p2", "Augusta", "Byron"),
        merge_status=500,
    )
    async with connect(monkeypatch, state.handler, writes=True) as client:
        planned = await client.call_tool(
            "gramps_plan_merge",
            {
                "object_type": "person",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
                "choices": {"primary_name": "titanic"},
            },
        )
        result = await client.call_tool(
            "gramps_merge_records",
            {
                "object_type": "person",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
                "plan": planned.structured_content["plan"],
                "dry_run": False,
                "confirm": True,
            },
        )
        assert result.is_error is False, result.content
        payload = result.structured_content
        assert payload["operation"] == "merge_failed"
        assert payload["ambiguous"] is True
        assert payload["retry_safe"] is False
        assert payload["merge"]["performed"] is None
        assert payload["pre_merge_update"]["transaction_id"] == 1
        assert [step["role"] for step in payload["undo_plan"]["steps"]] == [
            "pre_merge_update"
        ]
        assert any(
            "may have reached Gramps" in warning
            for warning in payload["warnings"]
        )


@pytest.mark.anyio
async def test_merge_skips_post_corrections_when_phoenix_edited_after_merge(
    merge_env, monkeypatch
):
    state = MergeState(
        person("p1", "Ada", "Lovelace", note_list=["n1"], private=False),
        person("p2", "Augusta", "Byron", note_list=["n2"], private=True),
        concurrent_phoenix_update_after_merge=True,
    )
    async with connect(monkeypatch, state.handler, writes=True) as client:
        planned = await client.call_tool(
            "gramps_plan_merge",
            {
                "object_type": "person",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
                "choices": {
                    "primary_name": "titanic",
                    "private": "phoenix",
                    "note_list": "phoenix",
                },
            },
        )
        result = await client.call_tool(
            "gramps_merge_records",
            {
                "object_type": "person",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
                "plan": planned.structured_content["plan"],
                "dry_run": False,
                "confirm": True,
            },
        )
        assert result.is_error is False, result.content
        payload = result.structured_content
        assert payload["operation"] == "merged"
        assert payload["post_merge_update"]["performed"] is False
        assert (
            payload["post_merge_update"]["skipped_reason"]
            == "concurrent_phoenix_change"
        )
        assert payload["phoenix"]["primary_name"]["first_name"] == (
            "ConcurrentAfterMerge"
        )
        assert any(
            "concurrent phoenix edit" in warning
            for warning in payload["warnings"]
        )
    assert sum(1 for method, _, _ in state.requests if method == "PUT") == 1


@pytest.mark.anyio
async def test_plan_merge_rejects_null_values(merge_env, monkeypatch):
    phoenix = person("p1", "Ada", "Lovelace")
    titanic = person("p2", "Augusta", "Byron")

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.url.path == "/api/people/p1":
            return httpx.Response(200, json=phoenix, headers={"ETag": '"p1-v1"'})
        if request.url.path == "/api/people/p2":
            return httpx.Response(200, json=titanic, headers={"ETag": '"p2-v1"'})
        return httpx.Response(404, json={"message": "unexpected"})

    async with connect(monkeypatch, handler) as client:
        for field in ("private", "gender", "primary_name"):
            result = await client.call_tool(
                "gramps_plan_merge",
                {
                    "object_type": "person",
                    "phoenix_handle": "p1",
                    "titanic_handle": "p2",
                    "values": {field: None},
                },
            )
            assert result.is_error is True, field

        planned = await client.call_tool(
            "gramps_plan_merge",
            {
                "object_type": "person",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
            },
        )
        plan = planned.structured_content["plan"]
        plan["values"] = {"gender": None}
        direct = await client.call_tool(
            "gramps_merge_records",
            {
                "object_type": "person",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
                "plan": plan,
                "dry_run": True,
            },
        )
        assert direct.is_error is True


@pytest.mark.anyio
async def test_auto_undo_plan_is_incomplete_with_pre_and_post_candidates(
    merge_env, monkeypatch
):
    transactions = [
        {
            "id": 7,
            "changes": [
                {
                    "_class": "Person",
                    "handle": "p2",
                    "old": {"handle": "p2"},
                }
            ],
        }
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        if request.url.path == "/api/transactions/history/":
            return httpx.Response(200, json=transactions)
        if request.url.path.startswith("/api/transactions/history/"):
            return httpx.Response(200, json={"conflicts": []})
        return httpx.Response(404, json={"message": "unexpected"})

    async with connect(monkeypatch, handler) as client:
        result = await client.call_tool(
            "gramps_get_merge_undo_plan",
            {
                "object_type": "person",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
            },
        )
        assert result.is_error is False, result.content
        payload = result.structured_content
        assert [step["transaction_id"] for step in payload["steps"]] == [7]
        assert payload["complete"] is True
        assert "pre_merge_candidate" not in payload
        assert "post_merge_candidate" not in payload


@pytest.mark.anyio
async def test_merge_rechecks_phoenix_immediately_before_post(
    merge_env, monkeypatch
):
    state = MergeState(
        person("p1", "Ada", "Lovelace"),
        person("p2", "Augusta", "Byron"),
        mutate_phoenix_on_second_reread=True,
    )
    async with connect(monkeypatch, state.handler, writes=True) as client:
        planned = await client.call_tool(
            "gramps_plan_merge",
            {
                "object_type": "person",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
                "choices": {"primary_name": "titanic"},
            },
        )
        result = await client.call_tool(
            "gramps_merge_records",
            {
                "object_type": "person",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
                "plan": planned.structured_content["plan"],
                "dry_run": False,
                "confirm": True,
            },
        )
        assert result.is_error is False, result.content
        payload = result.structured_content
        assert payload["operation"] == "aborted"
        assert payload["reason"] == "phoenix_changed_before_merge"
        assert payload["conflict"] is True
        assert payload["pre_merge_update"]["transaction_id"] == 1
        assert [step["role"] for step in payload["undo_plan"]["steps"]] == [
            "pre_merge_update"
        ]
    assert not any(
        method == "POST" and path.endswith("/merge/p2")
        for method, path, _ in state.requests
    )


@pytest.mark.anyio
async def test_merge_skips_corrections_when_edit_lands_before_post(
    merge_env, monkeypatch
):
    state = MergeState(
        person("p1", "Ada", "Lovelace", note_list=["n1"], private=False),
        person("p2", "Augusta", "Byron", note_list=["n2"], private=True),
        mutate_phoenix_on_merge_post=True,
    )
    async with connect(monkeypatch, state.handler, writes=True) as client:
        planned = await client.call_tool(
            "gramps_plan_merge",
            {
                "object_type": "person",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
                "choices": {
                    "primary_name": "titanic",
                    "private": "phoenix",
                    "note_list": "phoenix",
                },
            },
        )
        result = await client.call_tool(
            "gramps_merge_records",
            {
                "object_type": "person",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
                "plan": planned.structured_content["plan"],
                "dry_run": False,
                "confirm": True,
            },
        )
        assert result.is_error is False, result.content
        payload = result.structured_content
        assert payload["operation"] == "merged"
        assert payload["concurrent_edit_consumed_by_merge"] is True
        assert payload["phoenix"]["primary_name"]["first_name"] == (
            "ConcurrentAtMerge"
        )
        assert payload["post_merge_update"]["performed"] is False
        assert (
            payload["post_merge_update"]["skipped_reason"]
            == "concurrent_phoenix_change"
        )
        assert any(
            "merge transaction's pre-merge phoenix state" in warning
            for warning in payload["warnings"]
        )
    assert sum(1 for method, _, _ in state.requests if method == "PUT") == 1


@pytest.mark.anyio
async def test_merge_recovers_from_read_timeout_after_commit(
    merge_env, monkeypatch
):
    state = MergeState(
        person("p1", "Ada", "Lovelace", note_list=["n1"], private=False),
        person("p2", "Augusta", "Byron", note_list=["n2"], private=True),
        raise_timeout_after_commit=True,
    )
    async with connect(monkeypatch, state.handler, writes=True) as client:
        planned = await client.call_tool(
            "gramps_plan_merge",
            {
                "object_type": "person",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
                "choices": {
                    "primary_name": "titanic",
                    "private": "phoenix",
                    "note_list": "phoenix",
                },
            },
        )
        result = await client.call_tool(
            "gramps_merge_records",
            {
                "object_type": "person",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
                "plan": planned.structured_content["plan"],
                "dry_run": False,
                "confirm": True,
            },
        )
        assert result.is_error is False, result.content
        payload = result.structured_content
        assert payload["operation"] == "merged"
        assert payload["recovered_from_history"] is True
        assert payload["merge"]["transaction_id"] == 2
        assert payload["post_merge_update"]["transaction_id"] == 3
        assert [step["role"] for step in payload["undo_plan"]["steps"]] == [
            "post_merge_update",
            "merge",
            "pre_merge_update",
        ]


@pytest.mark.anyio
async def test_equal_change_token_edit_after_pre_update_is_detected(
    merge_env, monkeypatch
):
    state = MergeState(
        person("p1", "Ada", "Lovelace", change=100),
        person("p2", "Augusta", "Byron", change=100),
        mutate_phoenix_on_pre_update=True,
    )
    async with connect(monkeypatch, state.handler, writes=True) as client:
        planned = await client.call_tool(
            "gramps_plan_merge",
            {
                "object_type": "person",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
                "choices": {"primary_name": "titanic"},
            },
        )
        result = await client.call_tool(
            "gramps_merge_records",
            {
                "object_type": "person",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
                "plan": planned.structured_content["plan"],
                "dry_run": False,
                "confirm": True,
            },
        )
        assert result.is_error is False, result.content
        payload = result.structured_content
        assert payload["operation"] == "aborted"
        assert payload["reason"] == "phoenix_changed_after_pre_update"
        assert payload["conflict"] is True
        assert payload["pre_merge_update"]["transaction_id"] == 1
    assert not any(
        method == "POST" and path.endswith("/merge/p2")
        for method, path, _ in state.requests
    )


@pytest.mark.anyio
async def test_equal_change_token_edit_at_merge_post_is_detected(
    merge_env, monkeypatch
):
    state = MergeState(
        person(
            "p1", "Ada", "Lovelace", note_list=["n1"], private=False, change=100
        ),
        person(
            "p2", "Augusta", "Byron", note_list=["n2"], private=True, change=100
        ),
        mutate_phoenix_on_merge_post=True,
    )
    async with connect(monkeypatch, state.handler, writes=True) as client:
        planned = await client.call_tool(
            "gramps_plan_merge",
            {
                "object_type": "person",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
                "choices": {
                    "primary_name": "titanic",
                    "private": "phoenix",
                    "note_list": "phoenix",
                },
            },
        )
        result = await client.call_tool(
            "gramps_merge_records",
            {
                "object_type": "person",
                "phoenix_handle": "p1",
                "titanic_handle": "p2",
                "plan": planned.structured_content["plan"],
                "dry_run": False,
                "confirm": True,
            },
        )
        assert result.is_error is False, result.content
        payload = result.structured_content
        assert payload["operation"] == "merged"
        assert payload["concurrent_edit_consumed_by_merge"] is True
        assert payload["phoenix"]["primary_name"]["first_name"] == (
            "ConcurrentAtMerge"
        )
        assert payload["post_merge_update"]["performed"] is False
        assert (
            payload["post_merge_update"]["skipped_reason"]
            == "concurrent_phoenix_change"
        )
    assert sum(1 for method, _, _ in state.requests if method == "PUT") == 1

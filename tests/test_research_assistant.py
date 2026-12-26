from __future__ import annotations

import json
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest

import gramps_mcp.research_assistant as research_assistant_module
from mcp.server.mcpserver.exceptions import ToolError

from gramps_mcp.ai_provider import ScriptedAIProvider
from gramps_mcp.client import GrampsClient
from gramps_mcp.config import load_settings
from gramps_mcp.research_assistant import (
    RESEARCH_ASSISTANT_TITLES,
    RESEARCH_ASSISTANT_TOOL_NAMES,
    RESEARCH_ASSISTANT_TOOLS,
    RESEARCH_SCHEMAS,
    gramps_get_family_group_sheet,
    gramps_get_person_briefing,
    gramps_get_source_backed_biography,
    gramps_list_research_logs,
    gramps_recommend_next_records,
    gramps_research_query,
    gramps_suggest_research_questions,
)
from gramps_mcp.research_log import MARKER, build_entry, render_entry
from gramps_mcp.toolsets import category_for, tool_enabled


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def gramps_env(monkeypatch, tmp_path):
    monkeypatch.setenv("GRAMPS_MCP_CONFIG", str(tmp_path / "missing.env"))
    monkeypatch.setenv("GRAMPS_API_URL", "http://gramps.test")
    monkeypatch.setenv("GRAMPS_USERNAME", "tester")
    monkeypatch.setenv("GRAMPS_PASSWORD", "secret")
    monkeypatch.setenv("GRAMPS_MCP_ENABLE_WRITES", "false")
    return tmp_path


class FakeRequestContext:
    def __init__(self, lifespan_context: dict[str, Any]):
        self.lifespan_context = lifespan_context


class FakeContext:
    def __init__(self, lifespan_context: dict[str, Any]):
        self.request_context = FakeRequestContext(lifespan_context)


@asynccontextmanager
async def make_ctx(handler, *, toolsets=("all",), writes=False):
    settings = load_settings()
    gramps = GrampsClient(
        settings, transport=httpx.MockTransport(handler)
    )
    try:
        yield FakeContext(
            {
                "client": gramps,
                "settings": settings,
                "server_config": {
                    "toolsets": list(toolsets),
                    "writes_enabled": writes,
                    "admin_enabled": False,
                },
            }
        )
    finally:
        await gramps.aclose()


def token_response(request: httpx.Request) -> httpx.Response | None:
    if request.url.path == "/api/token/":
        return httpx.Response(
            200, json={"access_token": "access", "refresh_token": "refresh"}
        )
    return None


def handles_param(request: httpx.Request) -> list[str]:
    raw = request.url.params.get("handles", "")
    return [handle for handle in raw.split(",") if handle]


class Tree:
    """In-memory Gramps Web double for research-assistant tests."""

    def __init__(self) -> None:
        self.living: dict[str, Any] = {}
        self.people: dict[str, dict[str, Any]] = {
            "p1": {
                "_class": "Person",
                "handle": "p1",
                "gramps_id": "I1",
                "gender": 1,
                "primary_name": {
                    "first_name": "John",
                    "surname_list": [{"surname": "Smith"}],
                    "citation_list": ["c_name"],
                },
                "alternate_names": [
                    {
                        "first_name": "Johnny",
                        "surname_list": [{"surname": "Smith"}],
                        "citation_list": [],
                    },
                    {
                        "private": True,
                        "first_name": "Secret",
                        "surname_list": [{"surname": "Name"}],
                        "citation_list": [],
                    },
                ],
                "event_ref_list": [
                    {"ref": "e_birth", "role": "Primary"},
                    {"ref": "e_death", "role": "Primary"},
                    {"ref": "e_undated", "role": "Primary"},
                    {"ref": "e_missing_place", "role": "Primary"},
                ],
                "family_list": ["f1"],
                "parent_family_list": ["f2"],
                "citation_list": ["c_person"],
                "note_list": ["n1", "n_private"],
                "attribute_list": [
                    {
                        "type": "Occupation",
                        "value": "Farmer",
                        "citation_list": ["c_attr"],
                    },
                    {
                        "private": True,
                        "type": "Secret",
                        "value": "Hidden",
                        "citation_list": [],
                    },
                ],
                "address_list": [
                    {"city": "Boston", "citation_list": []}
                ],
                "lds_ord_list": [],
                "person_ref_list": [
                    {"ref": "p3", "rel": "Friend", "citation_list": []}
                ],
                "media_list": [],
            },
            "p_mom": {
                "_class": "Person",
                "handle": "p_mom",
                "gramps_id": "I2",
                "gender": 0,
                "primary_name": {
                    "first_name": "Mary",
                    "surname_list": [{"surname": "Smith"}],
                },
                "event_ref_list": [],
                "family_list": ["f1", "f2"],
                "parent_family_list": [],
                "citation_list": [],
                "note_list": [],
            },
            "p_dad": {
                "_class": "Person",
                "handle": "p_dad",
                "gramps_id": "I3",
                "gender": 1,
                "primary_name": {
                    "first_name": "Robert",
                    "surname_list": [{"surname": "Smith"}],
                },
                "event_ref_list": [],
                "family_list": ["f2"],
                "parent_family_list": [],
                "citation_list": [],
                "note_list": [],
            },
            "p_child": {
                "_class": "Person",
                "handle": "p_child",
                "gramps_id": "I4",
                "gender": 1,
                "primary_name": {
                    "first_name": "Child",
                    "surname_list": [{"surname": "Smith"}],
                },
                "event_ref_list": [{"ref": "e_child_birth"}],
                "family_list": [],
                "parent_family_list": ["f1"],
                "citation_list": [],
                "note_list": [],
            },
            "p_living": {
                "_class": "Person",
                "handle": "p_living",
                "gramps_id": "I5",
                "gender": 0,
                "primary_name": {
                    "first_name": "Living",
                    "surname_list": [{"surname": "Person"}],
                },
                "event_ref_list": [{"ref": "e_living_birth"}],
                "family_list": [],
                "parent_family_list": [],
                "citation_list": [],
                "note_list": [],
            },
            "p_private": {
                "_class": "Person",
                "handle": "p_private",
                "gramps_id": "I6",
                "private": True,
                "gender": 1,
                "primary_name": {
                    "first_name": "Hidden",
                    "surname_list": [{"surname": "Person"}],
                },
                "event_ref_list": [],
                "family_list": [],
                "parent_family_list": [],
                "citation_list": [],
                "note_list": [],
            },
            "p_unknown": {
                "_class": "Person",
                "handle": "p_unknown",
                "gramps_id": "I7",
                "gender": 2,
                "primary_name": {
                    "first_name": "Unknown",
                    "surname_list": [{"surname": "Living"}],
                },
                "event_ref_list": [],
                "family_list": [],
                "parent_family_list": [],
                "citation_list": [],
                "note_list": [],
            },
            "p_multi": {
                "_class": "Person",
                "handle": "p_multi",
                "gramps_id": "I8",
                "gender": 1,
                "primary_name": {
                    "first_name": "Multi",
                    "surname_list": [{"surname": "Family"}],
                },
                "event_ref_list": [],
                "family_list": ["f1", "f3"],
                "parent_family_list": [],
                "citation_list": [],
                "note_list": [],
            },
            "p_conflict": {
                "_class": "Person",
                "handle": "p_conflict",
                "gramps_id": "I9",
                "gender": 1,
                "primary_name": {
                    "first_name": "Conflicted",
                    "surname_list": [{"surname": "Person"}],
                },
                "event_ref_list": [
                    {"ref": "e_conflict_birth1"},
                    {"ref": "e_conflict_birth2"},
                ],
                "family_list": [],
                "parent_family_list": [],
                "citation_list": [],
                "note_list": [],
            },
            "p_private_birth": {
                "_class": "Person",
                "handle": "p_private_birth",
                "gramps_id": "I10",
                "gender": 1,
                "primary_name": {
                    "first_name": "Private",
                    "surname_list": [{"surname": "Birth"}],
                },
                "event_ref_list": [{"ref": "e_private_birth"}],
                "family_list": [],
                "parent_family_list": [],
                "citation_list": [],
                "note_list": [],
            },
            "p_private_citation": {
                "_class": "Person",
                "handle": "p_private_citation",
                "gramps_id": "I11",
                "gender": 1,
                "primary_name": {
                    "first_name": "Private",
                    "surname_list": [{"surname": "Citation"}],
                },
                "event_ref_list": [{"ref": "e_private_cite"}],
                "family_list": [],
                "parent_family_list": [],
                "citation_list": [],
                "note_list": [],
            },
            "p_private_source": {
                "_class": "Person",
                "handle": "p_private_source",
                "gramps_id": "I12",
                "gender": 1,
                "primary_name": {
                    "first_name": "Private",
                    "surname_list": [{"surname": "Source"}],
                },
                "event_ref_list": [{"ref": "e_private_source"}],
                "family_list": [],
                "parent_family_list": [],
                "citation_list": [],
                "note_list": [],
            },
            "p_uncited": {
                "_class": "Person",
                "handle": "p_uncited",
                "gramps_id": "I13",
                "gender": 1,
                "primary_name": {
                    "first_name": "Uncited",
                    "surname_list": [{"surname": "Person"}],
                },
                "event_ref_list": [{"ref": "e_uncited_birth"}],
                "family_list": [],
                "parent_family_list": [],
                "citation_list": [],
                "note_list": [],
            },
            "p3": {
                "_class": "Person",
                "handle": "p3",
                "gramps_id": "I14",
                "gender": 2,
                "primary_name": {
                    "first_name": "Friend",
                    "surname_list": [{"surname": "Person"}],
                },
                "event_ref_list": [],
                "family_list": [],
                "parent_family_list": [],
                "citation_list": [],
                "note_list": [],
            },
            "p_private_spouse": {
                "_class": "Person",
                "handle": "p_private_spouse",
                "gramps_id": "I15",
                "gender": 1,
                "primary_name": {
                    "first_name": "Private",
                    "surname_list": [{"surname": "Spouse"}],
                },
                "event_ref_list": [],
                "family_list": ["f_private_spouse"],
                "parent_family_list": [],
                "citation_list": [],
                "note_list": [],
            },
            "p_private_parents": {
                "_class": "Person",
                "handle": "p_private_parents",
                "gramps_id": "I16",
                "gender": 1,
                "primary_name": {
                    "first_name": "Private",
                    "surname_list": [{"surname": "Parents"}],
                },
                "event_ref_list": [],
                "family_list": [],
                "parent_family_list": ["f_private_parent"],
                "citation_list": [],
                "note_list": [],
            },
            "p_private_place": {
                "_class": "Person",
                "handle": "p_private_place",
                "gramps_id": "I17",
                "gender": 1,
                "primary_name": {
                    "first_name": "Private",
                    "surname_list": [{"surname": "Place"}],
                },
                "event_ref_list": [{"ref": "e_private_place"}],
                "family_list": [],
                "parent_family_list": [],
                "citation_list": [],
                "note_list": [],
            },
            "p_missing_source": {
                "_class": "Person",
                "handle": "p_missing_source",
                "gramps_id": "I18",
                "gender": 1,
                "primary_name": {
                    "first_name": "Missing",
                    "surname_list": [{"surname": "Source"}],
                },
                "event_ref_list": [{"ref": "e_missing_source_cite"}],
                "family_list": [],
                "parent_family_list": [],
                "citation_list": [],
                "note_list": [],
            },
            "p_family_log": {
                "_class": "Person",
                "handle": "p_family_log",
                "gramps_id": "I19",
                "gender": 1,
                "primary_name": {
                    "first_name": "Family",
                    "surname_list": [{"surname": "Log"}],
                },
                "event_ref_list": [],
                "family_list": ["f_log"],
                "parent_family_list": [],
                "citation_list": [],
                "note_list": [],
            },
            "p_missing_private_source": {
                "_class": "Person",
                "handle": "p_missing_private_source",
                "gramps_id": "I20",
                "gender": 1,
                "primary_name": {
                    "first_name": "Missing",
                    "surname_list": [{"surname": "PrivateSource"}],
                },
                "event_ref_list": [
                    {"ref": "e_missing_private_source_cite"}
                ],
                "family_list": [],
                "parent_family_list": [],
                "citation_list": [],
                "note_list": [],
            },
            "p_missing_private_citation": {
                "_class": "Person",
                "handle": "p_missing_private_citation",
                "gramps_id": "I21",
                "gender": 1,
                "primary_name": {
                    "first_name": "Missing",
                    "surname_list": [{"surname": "PrivateCitation"}],
                },
                "event_ref_list": [{"ref": "e_missing_private_cite"}],
                "family_list": [],
                "parent_family_list": [],
                "citation_list": [],
                "note_list": [],
            },
            "p_malformed": {
                "_class": "Person",
                "handle": "p_malformed",
                "gramps_id": "I22",
                "gender": 1,
                "primary_name": {
                    "first_name": "Malformed",
                    "surname_list": [{"surname": "Notes"}],
                },
                "event_ref_list": [],
                "family_list": [],
                "parent_family_list": [],
                "citation_list": [],
                "note_list": [
                    "n_malformed_private",
                    "n_malformed_public",
                ],
            },
            "p_orphan_repo": {
                "_class": "Person",
                "handle": "p_orphan_repo",
                "gramps_id": "I23",
                "gender": 1,
                "primary_name": {
                    "first_name": "Orphan",
                    "surname_list": [{"surname": "Repository"}],
                },
                "event_ref_list": [],
                "family_list": ["f_orphan_repo"],
                "parent_family_list": [],
                "citation_list": [],
                "note_list": [],
            },
            "p_multi_repo": {
                "_class": "Person",
                "handle": "p_multi_repo",
                "gramps_id": "I24",
                "gender": 1,
                "primary_name": {
                    "first_name": "Multi",
                    "surname_list": [{"surname": "Repository"}],
                },
                "event_ref_list": [{"ref": "e_multi_repo"}],
                "family_list": [],
                "parent_family_list": [],
                "citation_list": [],
                "note_list": [],
            },
        }
        self.families: dict[str, dict[str, Any]] = {
            "f1": {
                "_class": "Family",
                "handle": "f1",
                "gramps_id": "F1",
                "type": "Married",
                "father_handle": "p1",
                "mother_handle": "p_mom",
                "child_ref_list": [
                    {
                        "ref": "p_child",
                        "citation_list": ["c_child"],
                    },
                    {
                        "private": True,
                        "ref": "p_secret_child",
                        "citation_list": [],
                    },
                ],
                "event_ref_list": [{"ref": "e_marr", "role": "Family"}],
                "citation_list": ["c_family"],
                "attribute_list": [
                    {
                        "private": True,
                        "type": "Secret",
                        "value": "Family secret",
                    }
                ],
                "note_list": [],
            },
            "f2": {
                "_class": "Family",
                "handle": "f2",
                "gramps_id": "F2",
                "type": "Married",
                "father_handle": "p_dad",
                "mother_handle": "p_mom",
                "child_ref_list": [
                    {"ref": "p1", "citation_list": ["c_parent_child"]}
                ],
                "event_ref_list": [],
                "citation_list": ["c_parent_family"],
                "note_list": [],
            },
            "f3": {
                "_class": "Family",
                "handle": "f3",
                "gramps_id": "F3",
                "type": "Unmarried",
                "father_handle": "p_multi",
                "mother_handle": "p_mom",
                "child_ref_list": [],
                "event_ref_list": [],
                "citation_list": [],
                "note_list": [],
            },
            "f_private_spouse": {
                "_class": "Family",
                "handle": "f_private_spouse",
                "gramps_id": "F4",
                "private": True,
                "type": "Married",
                "father_handle": "p_private_spouse",
                "mother_handle": "p_mom",
                "child_ref_list": [{"ref": "p_child"}],
                "event_ref_list": [{"ref": "e_marr"}],
                "citation_list": ["c_family"],
                "note_list": [],
            },
            "f_private_parent": {
                "_class": "Family",
                "handle": "f_private_parent",
                "gramps_id": "F5",
                "private": True,
                "type": "Married",
                "father_handle": "p_dad",
                "mother_handle": "p_mom",
                "child_ref_list": [{"ref": "p_private_parents"}],
                "event_ref_list": [],
                "citation_list": ["c_parent_family"],
                "note_list": [],
            },
            "f_event_ref": {
                "_class": "Family",
                "handle": "f_event_ref",
                "gramps_id": "F6",
                "type": "Married",
                "father_handle": "p1",
                "mother_handle": "p_mom",
                "child_ref_list": [],
                "event_ref_list": [{"ref": "e_marr", "private": True}],
                "citation_list": ["c_family"],
                "note_list": [],
            },
            "f_log": {
                "_class": "Family",
                "handle": "f_log",
                "gramps_id": "F7",
                "private": True,
                "type": "Married",
                "father_handle": "p_family_log",
                "mother_handle": "p_mom",
                "child_ref_list": [],
                "event_ref_list": [],
                "citation_list": [],
                "note_list": ["n_family_log"],
            },
            "f_orphan_repo": {
                "_class": "Family",
                "handle": "f_orphan_repo",
                "gramps_id": "F8",
                "type": "Married",
                "father_handle": "p_orphan_repo",
                "mother_handle": "p_mom",
                "child_ref_list": [
                    {
                        "ref": "p_child",
                        "private": True,
                        "citation_list": ["c_orphan"],
                    }
                ],
                "event_ref_list": [],
                "citation_list": [],
                "note_list": [],
            },
        }
        self.events: dict[str, dict[str, Any]] = {
            "e_birth": {
                "_class": "Event",
                "handle": "e_birth",
                "gramps_id": "E1",
                "type": "Birth",
                "date": {
                    "dateval": [1, 1, 1900, False],
                    "sortval": 19000101,
                    "text": "",
                },
                "place": "pl_boston",
                "citation_list": ["c1"],
                "note_list": [],
            },
            "e_death": {
                "_class": "Event",
                "handle": "e_death",
                "gramps_id": "E2",
                "type": "Death",
                "date": {
                    "dateval": [3, 3, 1970, False],
                    "sortval": 19700303,
                    "text": "",
                },
                "place": "pl_boston",
                "citation_list": [],
                "note_list": [],
            },
            "e_marr": {
                "_class": "Event",
                "handle": "e_marr",
                "gramps_id": "E3",
                "type": "Marriage",
                "date": {
                    "dateval": [1, 6, 1920, False],
                    "sortval": 19200601,
                    "text": "",
                },
                "place": "pl_boston",
                "citation_list": ["c3"],
                "note_list": [],
            },
            "e_undated": {
                "_class": "Event",
                "handle": "e_undated",
                "gramps_id": "E4",
                "type": "Occupation",
                "date": {},
                "place": "",
                "description": "Farmer",
                "citation_list": ["c_attr"],
                "note_list": [],
            },
            "e_missing_place": {
                "_class": "Event",
                "handle": "e_missing_place",
                "gramps_id": "E5",
                "type": "Residence",
                "date": {
                    "dateval": [1, 1, 1910, False],
                    "sortval": 19100101,
                    "text": "",
                },
                "place": "pl_missing",
                "citation_list": ["c1"],
                "note_list": [],
            },
            "e_child_birth": {
                "_class": "Event",
                "handle": "e_child_birth",
                "gramps_id": "E6",
                "type": "Birth",
                "date": {
                    "dateval": [2, 2, 1925, False],
                    "sortval": 19250202,
                    "text": "",
                },
                "place": "pl_boston",
                "citation_list": ["c_child"],
                "note_list": [],
            },
            "e_conflict_birth1": {
                "_class": "Event",
                "handle": "e_conflict_birth1",
                "gramps_id": "E7",
                "type": "Birth",
                "date": {
                    "dateval": [1, 1, 1800, False],
                    "sortval": 18000101,
                    "text": "",
                },
                "place": "pl_boston",
                "citation_list": ["c1"],
                "note_list": [],
            },
            "e_conflict_birth2": {
                "_class": "Event",
                "handle": "e_conflict_birth2",
                "gramps_id": "E8",
                "type": "Birth",
                "date": {
                    "dateval": [2, 2, 1801, False],
                    "sortval": 18010202,
                    "text": "",
                },
                "place": "pl_cambridge",
                "citation_list": ["c2"],
                "note_list": [],
            },
            "e_private_birth": {
                "_class": "Event",
                "handle": "e_private_birth",
                "gramps_id": "E9",
                "private": True,
                "type": "Birth",
                "date": {
                    "dateval": [1, 1, 1850, False],
                    "sortval": 18500101,
                    "text": "",
                },
                "place": "pl_boston",
                "citation_list": ["c1"],
                "note_list": ["n_private_event_log"],
            },
            "e_private_cite": {
                "_class": "Event",
                "handle": "e_private_cite",
                "gramps_id": "E10",
                "type": "Birth",
                "date": {
                    "dateval": [1, 1, 1860, False],
                    "sortval": 18600101,
                    "text": "",
                },
                "place": "pl_boston",
                "citation_list": ["c_private"],
                "note_list": [],
            },
            "e_private_source": {
                "_class": "Event",
                "handle": "e_private_source",
                "gramps_id": "E11",
                "type": "Birth",
                "date": {
                    "dateval": [1, 1, 1870, False],
                    "sortval": 18700101,
                    "text": "",
                },
                "place": "pl_boston",
                "citation_list": ["c_private_source"],
                "note_list": [],
            },
            "e_uncited_birth": {
                "_class": "Event",
                "handle": "e_uncited_birth",
                "gramps_id": "E12",
                "type": "Birth",
                "date": {
                    "dateval": [1, 1, 1880, False],
                    "sortval": 18800101,
                    "text": "",
                },
                "place": "pl_boston",
                "citation_list": [],
                "note_list": [],
            },
            "e_living_birth": {
                "_class": "Event",
                "handle": "e_living_birth",
                "gramps_id": "E13",
                "type": "Birth",
                "date": {
                    "dateval": [1, 1, 2000, False],
                    "sortval": 20000101,
                    "text": "",
                },
                "place": "pl_boston",
                "citation_list": ["c1"],
                "note_list": [],
            },
            "e_private_place": {
                "_class": "Event",
                "handle": "e_private_place",
                "gramps_id": "E14",
                "type": "Birth",
                "date": {
                    "dateval": [5, 5, 1900, False],
                    "sortval": 19000505,
                    "text": "",
                },
                "place": "pl_private",
                "citation_list": ["c1"],
                "note_list": [],
            },
            "e_missing_source_cite": {
                "_class": "Event",
                "handle": "e_missing_source_cite",
                "gramps_id": "E15",
                "type": "Birth",
                "date": {
                    "dateval": [1, 1, 1890, False],
                    "sortval": 18900101,
                    "text": "",
                },
                "place": "pl_boston",
                "citation_list": ["c_missing_source"],
                "note_list": [],
            },
            "e_missing_private_source_cite": {
                "_class": "Event",
                "handle": "e_missing_private_source_cite",
                "gramps_id": "E16",
                "type": "Birth",
                "date": {
                    "dateval": [1, 1, 1895, False],
                    "sortval": 18950101,
                    "text": "",
                },
                "place": "pl_boston",
                "citation_list": ["c_missing_private_source"],
                "note_list": [],
            },
            "e_missing_private_cite": {
                "_class": "Event",
                "handle": "e_missing_private_cite",
                "gramps_id": "E17",
                "type": "Birth",
                "date": {
                    "dateval": [1, 1, 1896, False],
                    "sortval": 18960101,
                    "text": "",
                },
                "place": "pl_boston",
                "citation_list": ["c_missing_private"],
                "note_list": [],
            },
            "e_multi_repo": {
                "_class": "Event",
                "handle": "e_multi_repo",
                "gramps_id": "E18",
                "type": "Birth",
                "date": {
                    "dateval": [1, 1, 1897, False],
                    "sortval": 18970101,
                    "text": "",
                },
                "place": "pl_boston",
                "citation_list": ["c_multi_repo"],
                "note_list": [],
            },
        }
        self.places: dict[str, dict[str, Any]] = {
            "pl_boston": {
                "_class": "Place",
                "handle": "pl_boston",
                "gramps_id": "P1",
                "title": "Boston",
                "citation_list": [],
            },
            "pl_cambridge": {
                "_class": "Place",
                "handle": "pl_cambridge",
                "gramps_id": "P2",
                "title": "Cambridge",
                "citation_list": [],
            },
            "pl_private": {
                "_class": "Place",
                "handle": "pl_private",
                "gramps_id": "P3",
                "private": True,
                "title": "Secret Place",
                "citation_list": [],
            },
        }
        self.citations: dict[str, dict[str, Any]] = {
            "c1": {
                "_class": "Citation",
                "handle": "c1",
                "gramps_id": "C1",
                "source_handle": "s1",
                "page": "1",
                "confidence": 3,
                "note_list": [],
                "media_list": [],
            },
            "c2": {
                "_class": "Citation",
                "handle": "c2",
                "gramps_id": "C2",
                "source_handle": "s2",
                "page": "2",
                "confidence": 2,
                "note_list": [],
                "media_list": [],
            },
            "c3": {
                "_class": "Citation",
                "handle": "c3",
                "gramps_id": "C3",
                "source_handle": "s1",
                "page": "3",
                "confidence": 2,
                "note_list": [],
                "media_list": [],
            },
            "c_name": {
                "_class": "Citation",
                "handle": "c_name",
                "gramps_id": "C4",
                "source_handle": "s1",
                "confidence": 2,
                "note_list": [],
                "media_list": [],
            },
            "c_person": {
                "_class": "Citation",
                "handle": "c_person",
                "gramps_id": "C5",
                "source_handle": "s1",
                "confidence": 2,
                "note_list": [],
                "media_list": [],
            },
            "c_attr": {
                "_class": "Citation",
                "handle": "c_attr",
                "gramps_id": "C6",
                "source_handle": "s2",
                "confidence": 1,
                "note_list": [],
                "media_list": [],
            },
            "c_family": {
                "_class": "Citation",
                "handle": "c_family",
                "gramps_id": "C7",
                "source_handle": "s1",
                "confidence": 2,
                "note_list": [],
                "media_list": [],
            },
            "c_child": {
                "_class": "Citation",
                "handle": "c_child",
                "gramps_id": "C8",
                "source_handle": "s2",
                "confidence": 2,
                "note_list": [],
                "media_list": [],
            },
            "c_parent_child": {
                "_class": "Citation",
                "handle": "c_parent_child",
                "gramps_id": "C9",
                "source_handle": "s1",
                "confidence": 2,
                "note_list": [],
                "media_list": [],
            },
            "c_parent_family": {
                "_class": "Citation",
                "handle": "c_parent_family",
                "gramps_id": "C10",
                "source_handle": "s2",
                "confidence": 2,
                "note_list": [],
                "media_list": [],
            },
            "c_private": {
                "_class": "Citation",
                "handle": "c_private",
                "gramps_id": "C11",
                "private": True,
                "source_handle": "s1",
                "page": "9",
                "confidence": 4,
                "note_list": [],
                "media_list": [],
            },
            "c_private_source": {
                "_class": "Citation",
                "handle": "c_private_source",
                "gramps_id": "C12",
                "source_handle": "s_private",
                "page": "4",
                "confidence": 2,
                "note_list": [],
                "media_list": [],
            },
            "c_missing_source": {
                "_class": "Citation",
                "handle": "c_missing_source",
                "gramps_id": "C13",
                "source_handle": "s_missing",
                "page": "1",
                "confidence": 2,
                "note_list": [],
                "media_list": [],
            },
            "c_missing_private_source": {
                "_class": "Citation",
                "handle": "c_missing_private_source",
                "gramps_id": "C14",
                "source_handle": "s_missing_private",
                "page": "1",
                "confidence": 2,
                "note_list": [],
                "media_list": [],
            },
            "c_missing_private": {
                "_class": "Citation",
                "handle": "c_missing_private",
                "gramps_id": "C15",
                "private": True,
                "source_handle": "s1",
                "page": "1",
                "confidence": 2,
                "note_list": [],
                "media_list": [],
            },
            "c_multi_repo": {
                "_class": "Citation",
                "handle": "c_multi_repo",
                "gramps_id": "C16",
                "source_handle": "s_multi_repo",
                "page": "1",
                "confidence": 2,
                "note_list": [],
                "media_list": [],
            },
            "c_orphan": {
                "_class": "Citation",
                "handle": "c_orphan",
                "gramps_id": "C17",
                "source_handle": "s_orphan",
                "page": "1",
                "confidence": 2,
                "note_list": [],
                "media_list": [],
            },
        }
        self.sources: dict[str, dict[str, Any]] = {
            "s1": {
                "_class": "Source",
                "handle": "s1",
                "gramps_id": "S1",
                "title": "Parish Register",
                "author": "A. Author",
                "pubinfo": "Boston, 1900",
                "reporef_list": [{"ref": "r1"}],
            },
            "s2": {
                "_class": "Source",
                "handle": "s2",
                "gramps_id": "S2",
                "title": "Family Bible",
                "author": "",
                "pubinfo": "",
                "reporef_list": [],
            },
            "s_private": {
                "_class": "Source",
                "handle": "s_private",
                "gramps_id": "S3",
                "private": True,
                "title": "Secret Source",
                "author": "Hidden",
                "pubinfo": "",
                "reporef_list": [{"ref": "r_private"}],
            },
            "s_missing_private": {
                "_class": "Source",
                "handle": "s_missing_private",
                "gramps_id": "S4",
                "private": True,
                "title": "Missing Private Source",
                "author": "Hidden",
                "pubinfo": "",
                "reporef_list": [],
            },
            "s_orphan": {
                "_class": "Source",
                "handle": "s_orphan",
                "gramps_id": "S5",
                "title": "Orphan Source",
                "author": "",
                "pubinfo": "",
                "reporef_list": [{"ref": "r_orphan"}],
            },
            "s_multi_repo": {
                "_class": "Source",
                "handle": "s_multi_repo",
                "gramps_id": "S6",
                "title": "Multi Repo Source",
                "author": "",
                "pubinfo": "",
                "reporef_list": [
                    {"ref": "r1"},
                    {"ref": "r_orphan"},
                ],
            },
        }
        self.repositories: dict[str, dict[str, Any]] = {
            "r1": {
                "_class": "Repository",
                "handle": "r1",
                "gramps_id": "R1",
                "name": "Archive",
            },
            "r_private": {
                "_class": "Repository",
                "handle": "r_private",
                "gramps_id": "R2",
                "private": True,
                "name": "Secret Archive",
            },
            "r_orphan": {
                "_class": "Repository",
                "handle": "r_orphan",
                "gramps_id": "R3",
                "name": "Orphan Archive",
            },
        }
        entry = build_entry(
            objective="Find birth",
            result="found",
            findings="Two records",
            conclusion="Both are indexed",
            next_steps=["Check probate"],
            researcher="Tester",
            entry_id="entry1",
            created_at="2026-01-01T00:00:00+00:00",
        )
        private_entry = build_entry(
            objective="Secret research",
            result="found",
            findings="Hidden",
            next_steps=["Secret step"],
            entry_id="entry2",
            created_at="2026-01-02T00:00:00+00:00",
        )
        event_entry = build_entry(
            objective="Private event research",
            result="found",
            findings="Attached to a private event",
            entry_id="entry_event",
            created_at="2026-01-03T00:00:00+00:00",
        )
        family_entry = build_entry(
            objective="Private family research",
            result="found",
            findings="Attached to a private family",
            entry_id="entry_family",
            created_at="2026-01-04T00:00:00+00:00",
        )
        self.notes: dict[str, dict[str, Any]] = {
            "n1": {
                "_class": "Note",
                "handle": "n1",
                "gramps_id": "N1",
                "type": "Research",
                "text": {
                    "_class": "StyledText",
                    "string": render_entry(entry),
                },
            },
            "n_private": {
                "_class": "Note",
                "handle": "n_private",
                "gramps_id": "N2",
                "private": True,
                "type": "Research",
                "text": {
                    "_class": "StyledText",
                    "string": render_entry(private_entry),
                },
            },
            "n_private_event_log": {
                "_class": "Note",
                "handle": "n_private_event_log",
                "gramps_id": "N3",
                "type": "Research",
                "text": {
                    "_class": "StyledText",
                    "string": render_entry(event_entry),
                },
            },
            "n_family_log": {
                "_class": "Note",
                "handle": "n_family_log",
                "gramps_id": "N4",
                "type": "Research",
                "text": {
                    "_class": "StyledText",
                    "string": render_entry(family_entry),
                },
            },
            "n_malformed_private": {
                "_class": "Note",
                "handle": "n_malformed_private",
                "gramps_id": "N5",
                "private": True,
                "type": "Research",
                "text": {
                    "_class": "StyledText",
                    "string": f"{MARKER}\n{{}}",
                },
            },
            "n_malformed_public": {
                "_class": "Note",
                "handle": "n_malformed_public",
                "gramps_id": "N6",
                "type": "Research",
                "text": {
                    "_class": "StyledText",
                    "string": f"{MARKER}\n{{}}",
                },
            },
        }
        self.media: dict[str, dict[str, Any]] = {}
        self.living = {
            "p1": False,
            "p_mom": False,
            "p_dad": False,
            "p_child": True,
            "p_living": True,
            "p_private": False,
            "p_multi": False,
            "p_conflict": False,
            "p_private_birth": False,
            "p_private_citation": False,
            "p_private_source": False,
            "p_uncited": False,
            "p3": False,
            "p_private_spouse": False,
            "p_private_parents": False,
            "p_private_place": False,
            "p_missing_source": False,
            "p_family_log": False,
            "p_missing_private_source": False,
            "p_missing_private_citation": False,
            "p_malformed": False,
            "p_orphan_repo": False,
            "p_multi_repo": False,
        }
        self.search_results: list[dict[str, Any]] = []
        self.duplicate_candidates: list[dict[str, Any]] = []
        self.uncited_items: list[dict[str, Any]] = []
        self.writes: list[tuple[str, str]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        token = token_response(request)
        if token:
            return token
        path = request.url.path
        method = request.method
        if method == "GET" and path == "/api/search/":
            return self._search(request)
        if method == "POST" and path == "/api/people/query/":
            body = json.loads(request.content or b"{}")
            if body.get("where_expr") == "len(citations) == 0":
                return httpx.Response(
                    200,
                    json={
                        "items": self.uncited_items,
                        "next_after": None,
                    },
                )
            return httpx.Response(
                200,
                json={
                    "items": self._duplicate_people(),
                    "next_after": None,
                },
            )
        if method == "GET" and path == "/api/people/":
            return self._list(self.people, request)
        if method == "GET" and path.startswith("/api/living/"):
            return self._living(path)
        if method == "GET" and path.startswith("/api/relations/"):
            return httpx.Response(200, json={"relationship": "related"})
        for prefix, objects in (
            ("/api/people/", self.people),
            ("/api/families/", self.families),
            ("/api/events/", self.events),
            ("/api/places/", self.places),
            ("/api/citations/", self.citations),
            ("/api/sources/", self.sources),
            ("/api/repositories/", self.repositories),
            ("/api/notes/", self.notes),
            ("/api/media/", self.media),
        ):
            if method == "GET" and path == prefix:
                return self._list(objects, request)
            if method == "GET" and path.startswith(prefix):
                return self._single(objects, path)
        self.writes.append((method, path))
        return httpx.Response(404, json={"message": f"unexpected {method} {path}"})

    def _living(self, path: str) -> httpx.Response:
        parts = path.strip("/").split("/")
        handle = parts[2] if len(parts) > 2 else ""
        if path.endswith("/dates"):
            return httpx.Response(200, json={"death": None})
        if handle not in self.living:
            return httpx.Response(500, json={"message": "unknown"})
        return httpx.Response(200, json={"living": self.living[handle]})

    def _search(self, request: httpx.Request) -> httpx.Response:
        query = request.url.params.get("query", "")
        types = request.url.params.get("type", "")
        selected = set(types.split(",")) if types else set()
        if self.search_results:
            return httpx.Response(200, json=self.search_results)
        results: list[dict[str, Any]] = []
        lowered = query.casefold()
        for object_type, objects in (
            ("person", self.people),
            ("family", self.families),
            ("event", self.events),
            ("place", self.places),
            ("source", self.sources),
            ("citation", self.citations),
            ("repository", self.repositories),
            ("note", self.notes),
        ):
            if selected and object_type not in selected:
                continue
            for obj in objects.values():
                title = _search_title(object_type, obj)
                if lowered and lowered not in title.casefold():
                    continue
                results.append(
                    {
                        "handle": obj.get("handle"),
                        "object_type": object_type,
                        "object": obj,
                        "score": 1.0,
                    }
                )
        return httpx.Response(200, json=results)

    def _duplicate_people(self) -> list[dict[str, Any]]:
        if self.duplicate_candidates:
            return self.duplicate_candidates
        items = []
        for handle in ("p1", "p_mom"):
            person = self.people[handle]
            items.append(
                {
                    "handle": handle,
                    "gramps_id": person.get("gramps_id"),
                    "primary_name.first_name": person["primary_name"]["first_name"],
                    "primary_name.surname_list[0].surname": person[
                        "primary_name"
                    ]["surname_list"][0]["surname"],
                    "birth.date": {},
                    "death.date": {},
                    "birth.place.title": "Boston",
                }
            )
        return items

    @staticmethod
    def _single(objects: dict[str, dict[str, Any]], path: str):
        handle = path.rsplit("/", 1)[-1]
        if handle in objects:
            return httpx.Response(200, json=objects[handle])
        return httpx.Response(404, json={"message": "not found"})

    @staticmethod
    def _list(objects: dict[str, dict[str, Any]], request: httpx.Request):
        handles = handles_param(request)
        gramps_id = request.url.params.get("gramps_id")
        if handles:
            items = [objects[h] for h in handles if h in objects]
        elif gramps_id:
            items = [
                obj
                for obj in objects.values()
                if obj.get("gramps_id") == gramps_id
            ]
        else:
            items = list(objects.values())
            page = int(request.url.params.get("page", "1"))
            pagesize = int(request.url.params.get("pagesize", "50"))
            start = (page - 1) * pagesize
            items = items[start : start + pagesize]
        return httpx.Response(
            200,
            json=items,
            headers={"X-Total-Count": str(len(objects))},
        )


def _search_title(object_type: str, obj: dict[str, Any]) -> str:
    if object_type == "person":
        name = obj.get("primary_name") or {}
        surnames = " ".join(
            str(item.get("surname") or "")
            for item in name.get("surname_list") or []
            if isinstance(item, dict)
        )
        return f"{name.get('first_name', '')} {surnames}".strip()
    if object_type == "source":
        return str(obj.get("title") or "")
    if object_type == "place":
        return str(obj.get("title") or "")
    if object_type == "event":
        return str(obj.get("type") or "")
    if object_type == "family":
        return str(obj.get("type") or "")
    if object_type == "citation":
        return str(obj.get("gramps_id") or "")
    if object_type == "repository":
        return str(obj.get("name") or "")
    if object_type == "note":
        return str(obj.get("gramps_id") or "")
    return str(obj.get("gramps_id") or "")


def _claim(claims, kind):
    return next(claim for claim in claims if claim["kind"] == kind)


def _section(narrative, heading):
    return next(
        section
        for section in narrative["sections"]
        if section["heading"] == heading
    )


@pytest.mark.anyio
async def test_briefing_citations_and_uncited_narrative(gramps_env):
    tree = Tree()
    async with make_ctx(tree.handler) as ctx:
        payload = await gramps_get_person_briefing(ctx, "p1")

    assert payload["schema"] == "gramps-mcp.research-assistant/v1"
    assert payload["person"]["handle"] == "p1"
    assert payload["person"]["name"] == "John Smith"
    assert payload["person"]["living"] is False
    birth = _claim(payload["claims"], "birth")
    assert birth["text"] == "John Smith was born on 1900-01-01 in Boston."
    assert birth["citation_handles"] == ["c1"]
    assert birth["source_handles"] == ["s1"]
    assert birth["evidence_status"] == "cited"
    assert birth["certainty"] == "supported"
    assert birth["citations"][0]["source_title"] == "Parish Register"
    assert birth["citations"][0]["confidence_label"] == "High"

    death = _claim(payload["claims"], "death")
    assert death["evidence_status"] == "uncited"
    assert death["certainty"] == "uncited"
    assert death["claim_id"] not in payload["narrative"]["claims_used"]
    assert {
        "claim_id": death["claim_id"],
        "reason": "uncited",
    } in payload["narrative"]["claims_omitted"]

    assert "John Smith was born on 1900-01-01 in Boston." in payload["narrative"]["text"]
    assert "[1]" in payload["narrative"]["text"]
    reference = payload["narrative"]["references"][0]
    assert reference["citation_handle"] == "c1"
    assert reference["source_handle"] == "s1"
    assert reference["source_title"] == "Parish Register"
    assert reference["label"].startswith("Parish Register")

    used = set(payload["narrative"]["claims_used"])
    assert used <= {claim["claim_id"] for claim in payload["claims"]}
    citation_handles = {
        citation["citation_handle"] for citation in payload["citations"]
    }
    for ref in payload["narrative"]["references"]:
        assert ref["citation_handle"] in citation_handles

    assert payload["summary"]["birth_claim_id"] == birth["claim_id"]
    assert payload["summary"]["death_claim_id"] == death["claim_id"]
    assert payload["summary"]["counts"]["cited_facts"] >= 1
    assert payload["summary"]["counts"]["uncited_facts"] >= 1
    assert payload["research_log"]["next_steps"] == ["Check probate"]
    assert payload["research_log"]["count"] == 1

    async with make_ctx(tree.handler) as ctx:
        with_uncited = await gramps_get_person_briefing(
            ctx, "p1", include_uncited=True
        )
    assert "[uncited]" in with_uncited["narrative"]["text"]
    assert death["claim_id"] in with_uncited["narrative"]["claims_used"]


@pytest.mark.anyio
async def test_briefing_private_anchor_and_unknown_living(gramps_env):
    tree = Tree()
    async with make_ctx(tree.handler) as ctx:
        private = await gramps_get_person_briefing(ctx, "p_private")
        assert private["privacy"]["anchor_excluded"] is True
        assert private["privacy"]["anchor_exclusion_reason"] == "private"
        assert private["claims"] == []
        assert private["narrative"] is None
        assert private["person"] == {
            "handle": "p_private",
            "gramps_id": "I6",
        }

        unknown = await gramps_get_person_briefing(ctx, "p_unknown")
        assert unknown["privacy"]["anchor_excluded"] is True
        assert unknown["privacy"]["anchor_exclusion_reason"] == "living"

        included = await gramps_get_person_briefing(
            ctx,
            "p_living",
            policy={"living": "include_all"},
        )
        assert included["privacy"]["anchor_excluded"] is False
        assert included["person"]["name"] == "Living Person"


@pytest.mark.anyio
async def test_biography_order_sections_and_no_fabrication(gramps_env):
    tree = Tree()
    async with make_ctx(tree.handler) as ctx:
        payload = await gramps_get_source_backed_biography(
            ctx, "p1", include_uncited=True
        )

    texts = [claim["text"] for claim in payload["claims"]]
    assert texts[0].startswith("John Smith was born on 1900-01-01")
    assert any("married Mary Smith" in text for text in texts)
    assert texts[-1].startswith("John Smith: Occupation")
    assert "None" not in payload["narrative"]["text"]
    assert "pl_missing" not in payload["narrative"]["text"]
    assert any(
        "place was not available" in warning
        for warning in payload["warnings"]
    )
    assert _section(payload["narrative"], "Early life")["claim_ids"]
    assert _section(payload["narrative"], "Marriage and family")["claim_ids"]
    assert _section(payload["narrative"], "Later life")["claim_ids"]

    undated = next(
        claim for claim in payload["claims"] if "Occupation" in claim["text"]
    )
    assert undated["claim_id"] == payload["claims"][-1]["claim_id"]
    assert "1900-01-01" not in undated["text"]


@pytest.mark.anyio
async def test_biography_conflicts_are_not_asserted_as_truth(gramps_env):
    tree = Tree()
    async with make_ctx(tree.handler) as ctx:
        payload = await gramps_get_source_backed_biography(ctx, "p_conflict")

    assert payload["conflicts"]
    conflict_section = _section(
        payload["narrative"], "Conflicting evidence"
    )
    assert len(conflict_section["claim_ids"]) == 2
    assert "1800-01-01" in conflict_section["text"]
    assert "1801-02-02" in conflict_section["text"]
    for section in payload["narrative"]["sections"]:
        if section["heading"] == "Conflicting evidence":
            continue
        assert "1800-01-01" not in section["text"]
        assert "1801-02-02" not in section["text"]
    for claim in payload["claims"]:
        assert claim["certainty"] == "conflicted"
        assert claim["conflict_keys"]
        assert claim["claim_id"] in conflict_section["claim_ids"]
        assert claim["claim_id"] in payload["narrative"]["claims_used"]
        assert claim["claim_id"] not in {
            item["claim_id"]
            for item in payload["narrative"]["claims_omitted"]
        }


@pytest.mark.anyio
async def test_biography_empty_cited_facts_fallback(gramps_env):
    tree = Tree()
    async with make_ctx(tree.handler) as ctx:
        payload = await gramps_get_source_backed_biography(ctx, "p_uncited")
    assert payload["claims"]
    assert payload["claims"][0]["evidence_status"] == "uncited"
    assert (
        payload["narrative"]["text"]
        == "No cited facts are available for this person."
    )
    assert payload["narrative"]["sections"] == []


@pytest.mark.anyio
async def test_private_nested_entries_events_citations_and_sources(gramps_env):
    tree = Tree()
    async with make_ctx(tree.handler) as ctx:
        briefing = await gramps_get_person_briefing(ctx, "p1")
        fact_keys = {
            key
            for claim in briefing["claims"]
            for key in claim["fact_keys"]
        }
        assert "name:alternate:1" not in fact_keys
        assert "attribute:1" not in fact_keys
        # The private family attribute collides with person attribute:0, so
        # the merged claim is dropped conservatively.
        assert "attribute:0" not in fact_keys
        assert "child:f1:p_secret_child" not in fact_keys
        assert all(
            "Hidden" not in claim["text"] for claim in briefing["claims"]
        )

        private_birth = await gramps_get_person_briefing(
            ctx, "p_private_birth"
        )
        gap_types = {
            gap["type"] for gap in private_birth["research_gaps"]
        }
        assert "missing_birth" not in gap_types
        assert "incomplete_event_data" in gap_types
        assert all(
            "1850-01-01" not in claim["text"]
            for claim in private_birth["claims"]
        )

        private_citation = await gramps_get_person_briefing(
            ctx, "p_private_citation"
        )
        claim = _claim(private_citation["claims"], "birth")
        assert claim["evidence_status"] == "unknown"
        assert claim["certainty"] == "unknown"
        assert claim["citation_handles"] == []
        assert claim["claim_id"] not in private_citation["narrative"]["claims_used"]
        assert {
            "claim_id": claim["claim_id"],
            "reason": "unknown_evidence",
        } in private_citation["narrative"]["claims_omitted"]

        private_source = await gramps_get_person_briefing(
            ctx, "p_private_source"
        )
        claim = _claim(private_source["claims"], "birth")
        assert claim["evidence_status"] == "unknown"
        assert claim["citation_handles"] == ["c_private_source"]
        assert claim["citations"][0]["source_handle"] is None
        assert claim["citations"][0]["source_title"] is None
        assert claim["citations"][0]["source_status"] == "missing"
        assert all(
            source["handle"] != "s_private"
            for source in private_source["sources"]
        )
        gap_types = {
            gap["type"] for gap in private_source["research_gaps"]
        }
        assert "citation_without_source" not in gap_types


@pytest.mark.anyio
async def test_private_research_log_notes_are_dropped(gramps_env):
    tree = Tree()
    async with make_ctx(tree.handler) as ctx:
        payload = await gramps_get_person_briefing(
            ctx, "p1", include_research_log=True
        )
    assert payload["research_log"]["count"] == 1
    assert payload["research_log"]["entries"][0]["entry_id"] == "entry1"
    assert all(
        entry["entry_id"] != "entry2"
        for entry in payload["research_log"]["entries"]
    )
    assert "Secret step" not in payload["research_log"]["next_steps"]


@pytest.mark.anyio
async def test_related_living_names_are_redacted_or_omitted(gramps_env):
    tree = Tree()
    async with make_ctx(tree.handler) as ctx:
        default = await gramps_get_person_briefing(ctx, "p1")
        child_entries = default["summary"]["children"]
        assert all(
            entry["person"]["handle"] != "p_child"
            for entry in child_entries
        )
        assert all(
            "Child Smith" not in claim["text"]
            for claim in default["claims"]
        )

        redacted = await gramps_get_person_briefing(
            ctx,
            "p1",
            policy={"living": "last_name_only"},
        )
        names = {
            entry["person"]["handle"]: entry["name"]
            for entry in redacted["summary"]["children"]
        }
        assert names.get("p_child") == "[Living] Smith"
        assert any(
            "[Living] Smith" in claim["text"]
            for claim in redacted["claims"]
        )

        included = await gramps_get_person_briefing(
            ctx,
            "p1",
            policy={"living": "include_all"},
        )
        names = {
            entry["person"]["handle"]: entry["name"]
            for entry in included["summary"]["children"]
        }
        assert names.get("p_child") == "Child Smith"


@pytest.mark.anyio
async def test_family_group_sheet_disambiguation_and_members(gramps_env):
    tree = Tree()
    async with make_ctx(tree.handler) as ctx:
        disambiguation = await gramps_get_family_group_sheet(
            ctx, person_handle="p_multi"
        )
        assert disambiguation["needs_disambiguation"] is True
        assert disambiguation["narrative"] is None
        assert {fam["handle"] for fam in disambiguation["families"]} == {
            "f1",
            "f3",
        }
        assert disambiguation["claims"] == []

        sheet = await gramps_get_family_group_sheet(
            ctx,
            family_handle="f1",
            policy={"living": "include_all"},
        )
        assert sheet["family"] == {
            "handle": "f1",
            "gramps_id": "F1",
            "type": "Married",
        }
        roles = {entry["role"]: entry for entry in sheet["parents"]}
        assert roles["father"]["name"] == "John Smith"
        assert roles["mother"]["name"] == "Mary Smith"
        assert roles["father"]["claim_ids"]
        assert roles["mother"]["claim_ids"] == []
        child_names = {entry["name"] for entry in sheet["children"]}
        assert "Child Smith" in child_names
        assert all(
            entry["person"]["handle"] != "p_secret_child"
            for entry in sheet["children"]
        )
        assert any(
            claim["kind"] == "birth" for claim in sheet["claims"]
        )
        assert sheet["narrative"]["sections"][0]["heading"] == "Parents"
        assert any(
            section["heading"] == "Family events"
            for section in sheet["narrative"]["sections"]
        )
        assert sheet["citations"]
        assert sheet["sources"]
        valid_ids = {claim["claim_id"] for claim in sheet["claims"]}
        for entry in [*sheet["parents"], *sheet["children"]]:
            assert set(entry["claim_ids"]) <= valid_ids

        capped = await gramps_get_family_group_sheet(
            ctx,
            family_handle="f1",
            max_members=2,
            policy={"living": "include_all"},
        )
        assert capped["truncated"] is True
        assert capped["children"] == []
        assert len(capped["parents"]) == 2


@pytest.mark.anyio
async def test_questions_and_recommendations_are_grounded(gramps_env):
    tree = Tree()
    async with make_ctx(tree.handler) as ctx:
        questions = await gramps_suggest_research_questions(ctx, "p1")
        types = {
            item["type"]
            for question in questions["questions"]
            for item in question["based_on"]
        }
        assert "uncited_fact" in types
        assert "single_source_fact" in types
        assert questions["prior_next_steps"] == [
            {
                "text": "Check probate",
                "entry_id": "entry1",
                "note_handle": "n1",
            }
        ]
        assert questions["counts"]["questions"] == len(
            questions["questions"]
        )
        for question in questions["questions"]:
            assert question["status"] == "open"
            assert question["question_id"].startswith("question_")
            assert question["question"]

        recommendations = await gramps_recommend_next_records(ctx, "p1")
        assert recommendations["recommendations"]
        record_types = {
            item["record_type"]
            for item in recommendations["recommendations"]
        }
        assert "original_record_for_fact" in record_types
        assert "independent_vital_record" in record_types
        places = {
            place["title"] for place in recommendations["context"]["places"]
        }
        assert places == {"Boston"}
        assert all(
            "Suffolk" not in place["title"]
            for place in recommendations["context"]["places"]
        )
        dates = {
            date["value"] for date in recommendations["context"]["dates"]
        }
        assert dates <= {"1900-01-01", "1970-03-03", "1920-06-01", "1910-01-01"}
        repos = recommendations["known_repositories"]
        assert repos == [
            {
                "handle": "r1",
                "gramps_id": "R1",
                "name": "Archive",
                "source_handles": ["s1"],
                "note": (
                    "Already referenced in this tree; not a claim of "
                    "holdings."
                ),
            }
        ]
        for recommendation in recommendations["recommendations"]:
            assert recommendation["recommendation_id"].startswith(
                "recommendation_"
            )
            assert recommendation["rationale"]
            assert recommendation["based_on"]


@pytest.mark.anyio
async def test_questions_skip_gap_generation_for_restricted_living(gramps_env):
    tree = Tree()
    async with make_ctx(tree.handler) as ctx:
        payload = await gramps_suggest_research_questions(
            ctx,
            "p_living",
            policy={"living": "last_name_only"},
        )
    assert payload["questions"] == []
    assert any(
        "restricted by privacy policy" in warning
        for warning in payload["warnings"]
    )
    assert payload["person"]["name"] == "[Living] Person"


@pytest.mark.anyio
async def test_research_plan_private_marker_falls_back(gramps_env):
    from gramps_mcp.research_intelligence import research_plan

    tree = Tree()

    def leaking_provider(request):
        citations = []
        for claim in request.context.get("claims") or []:
            citations.extend(claim.get("citation_handles") or [])
        return {
            "claims": [
                {
                    "claim_id": "leak",
                    "kind": "fact",
                    "text": "Secret Name",
                    "subject_handle": "p1",
                    "fact_keys": [],
                    "citation_handles": citations[:1] or ["c_person"],
                    "source_handles": [],
                }
            ],
            "steps": [],
        }

    async with make_ctx(tree.handler) as ctx:
        payload = await research_plan(
            ctx, "p1", provider=ScriptedAIProvider(leaking_provider)
        )
    assert payload["mode"] == "fallback"
    assert "Secret Name" not in json.dumps(payload["claims"])


@pytest.mark.anyio
async def test_research_plan_redacted_records_stay_in_ai_mode(gramps_env):
    from gramps_mcp.research_intelligence import research_plan

    tree = Tree()
    captured: dict[str, Any] = {}

    def provider(request):
        captured["markers"] = tuple(request.private_markers)
        citations = []
        for claim in request.context.get("claims") or []:
            citations.extend(claim.get("citation_handles") or [])
        return {
            "claims": [
                {
                    "claim_id": "public",
                    "kind": "fact",
                    "text": "A public cited fact.",
                    "subject_handle": "p1",
                    "fact_keys": [],
                    "citation_handles": citations[:1] or ["c_person"],
                    "source_handles": [],
                }
            ],
            "steps": [],
        }

    async with make_ctx(tree.handler) as ctx:
        payload = await research_plan(
            ctx, "p1", provider=ScriptedAIProvider(provider)
        )
    assert payload["mode"] == "ai"
    markers = set(captured["markers"])
    assert "Secret" in markers
    assert "Hidden" in markers
    assert "John" not in markers
    assert "Johnny" not in markers
    assert "Farmer" not in markers
    assert "c_name" not in markers


@pytest.mark.anyio
async def test_router_intents_and_answers(gramps_env, monkeypatch):
    tree = Tree()

    async def fake_semantic(ctx, query, object_types=None, mode="hybrid", limit=10):
        return {
            "mode_used": "hybrid",
            "warnings": [],
            "results": [
                {
                    "object_type": "person",
                    "handle": "p1",
                    "gramps_id": "I1",
                    "title": "John Smith",
                    "score": 0.9,
                    "private": False,
                    "citations": {"count": 1, "items": ["c1"]},
                    "snippet": "John Smith",
                }
            ],
        }

    async def fake_duplicates(ctx, surname=None, threshold=0.82, limit=20):
        return {
            "threshold": threshold,
            "examined": 2,
            "has_more": False,
            "candidates": [
                {
                    "score": 0.9,
                    "left": {"handle": "p1", "given_name": "John"},
                    "right": {"handle": "p_mom", "given_name": "Mary"},
                }
            ],
        }

    async def fake_uncited(ctx, object_type, limit=100):
        return {
            "object_type": object_type,
            "count": 1,
            "has_more": False,
            "items": [{"handle": "p_uncited", "gramps_id": "I13"}],
        }

    monkeypatch.setattr(
        "gramps_mcp.research_assistant.gramps_semantic_search", fake_semantic
    )
    monkeypatch.setattr(
        "gramps_mcp.research_assistant.gramps_find_duplicate_people",
        fake_duplicates,
    )
    monkeypatch.setattr(
        "gramps_mcp.research_assistant.gramps_find_uncited_records",
        fake_uncited,
    )

    async with make_ctx(tree.handler) as ctx:
        evidence = await gramps_research_query(
            ctx, "evidence for John Smith", person_handle="p1"
        )
        assert evidence["routing"]["intent"] == "evidence"
        assert "intent:evidence" in evidence["routing"]["matched_rules"]
        assert evidence["results"]["evidence"]["facts"]
        assert evidence["answer"]["claims"]

        conflicts = await gramps_research_query(
            ctx, "conflicts for John Smith", person_handle="p1"
        )
        assert conflicts["routing"]["intent"] == "conflicts"
        assert "conflicts" in conflicts["results"]

        semantic = await gramps_research_query(
            ctx, "semantic search for John Smith", person_handle="p1"
        )
        assert semantic["routing"]["intent"] == "semantic"
        assert semantic["results"]["semantic"]["count"] == 1
        assert semantic["answer"] is None

        duplicates = await gramps_research_query(ctx, "duplicate people")
        assert duplicates["routing"]["intent"] == "duplicates"
        assert duplicates["results"]["duplicates"]["candidates"]

        uncited = await gramps_research_query(ctx, "uncited records")
        assert uncited["routing"]["intent"] == "uncited"
        assert uncited["results"]["uncited"]["items"] == [
            {
                "handle": "p_uncited",
                "gramps_id": "I13",
                "primary_name.first_name": "Uncited",
                "primary_name.surname_list[0].surname": "Person",
            }
        ]

        research_log = await gramps_research_query(
            ctx, "research log", person_handle="p1"
        )
        assert research_log["routing"]["intent"] == "research_log"
        entries = research_log["results"]["research_log"]["entries"]
        assert [entry["entry_id"] for entry in entries] == ["entry1"]

        briefing = await gramps_research_query(
            ctx, "briefing for John Smith", person_handle="p1"
        )
        assert briefing["routing"]["intent"] == "briefing"
        assert briefing["answer"]["claims"]

        family_sheet = await gramps_research_query(
            ctx, "family group sheet", family_handle="f1"
        )
        assert family_sheet["routing"]["intent"] == "family_group_sheet"
        assert family_sheet["results"]["family_group_sheet"]["family"]

        biography = await gramps_research_query(
            ctx, "biography of John Smith", person_handle="p1"
        )
        assert biography["routing"]["intent"] == "biography"
        assert biography["answer"]["claims"]

        questions = await gramps_research_query(
            ctx,
            "what should I research for John Smith",
            person_handle="p1",
        )
        assert questions["routing"]["intent"] == "questions"
        assert questions["results"]["questions"]["questions"]

        recommendations = await gramps_research_query(
            ctx,
            "what records should I look for John Smith",
            person_handle="p1",
        )
        assert recommendations["routing"]["intent"] == "recommendations"
        assert recommendations["results"]["recommendations"]["recommendations"]

        default = await gramps_research_query(
            ctx, "John Smith", person_handle="p1"
        )
        assert default["routing"]["intent"] == "search"
        assert default["answer"] is None
        assert default["results"]["hits"]


@pytest.mark.anyio
async def test_router_person_resolution_and_disambiguation(gramps_env):
    tree = Tree()
    async with make_ctx(tree.handler) as ctx:
        resolved = await gramps_research_query(
            ctx, "evidence for John Smith"
        )
        assert resolved["routing"]["needs_disambiguation"] is False
        assert "person:search" in resolved["routing"]["matched_rules"]
        assert resolved["answer"]["claims"]

        ambiguous = await gramps_research_query(
            ctx, "evidence for Smith"
        )
        assert ambiguous["routing"]["needs_disambiguation"] is True
        assert ambiguous["results"] == {}
        assert ambiguous["answer"] is None
        handles = {
            candidate["handle"]
            for candidate in ambiguous["routing"]["candidates"]
        }
        assert "p1" in handles
        assert "p_child" not in handles  # living, privacy-filtered
        assert "p_private" not in handles


@pytest.mark.anyio
async def test_router_toolset_gating_and_no_write_routes(gramps_env):
    tree = Tree()
    async with make_ctx(tree.handler, toolsets=("research",)) as ctx:
        skipped = await gramps_research_query(ctx, "I1 evidence")
        skipped_names = {
            item["name"]: item["reason"]
            for item in skipped["routing"]["tools_skipped"]
        }
        assert skipped_names.get("gramps_list") == "toolset_disabled"
        assert skipped_names.get("gramps_search") == "toolset_disabled"
        assert skipped["results"] == {}

        evidence = await gramps_research_query(
            ctx, "evidence for John Smith", person_handle="p1"
        )
        assert evidence["results"]["evidence"]["facts"]
        called = {
            item["name"] for item in evidence["routing"]["tools_called"]
        }
        assert "gramps_get_person_evidence" in called
        assert not any(
            "create" in name
            or "update" in name
            or "delete" in name
            or "apply" in name
            or "semantic_index" in name
            for name in called
        )
        assert (
            tool_enabled(
                "gramps_create_person",
                toolsets=frozenset({"research"}),
                writes_enabled=False,
                admin_enabled=False,
                extra_write_names=frozenset(),
            )
            is False
        )


@pytest.mark.anyio
async def test_router_semantic_fallback_and_forced_errors(gramps_env, monkeypatch):
    tree = Tree()

    async def missing_semantic(
        ctx, query, object_types=None, mode="hybrid", limit=10
    ):
        raise ToolError("No usable semantic index exists yet.")

    monkeypatch.setattr(
        "gramps_mcp.research_assistant.gramps_semantic_search",
        missing_semantic,
    )
    async with make_ctx(tree.handler) as ctx:
        fallback = await gramps_research_query(
            ctx, "John Smith", person_handle="p1"
        )
        assert fallback["results"]["search"]["count"] >= 1
        assert fallback["results"]["hits"]
        assert any(
            "Semantic search was unavailable" in warning
            for warning in fallback["routing"]["warnings"]
        )
        with pytest.raises(ToolError, match="Semantic search is unavailable"):
            await gramps_research_query(
                ctx,
                "semantic meaning",
                mode="semantic",
            )
        with pytest.raises(ToolError, match="Evidence mode requires"):
            await gramps_research_query(
                ctx,
                "evidence",
                mode="evidence",
            )


@pytest.mark.anyio
async def test_router_hits_are_privacy_filtered_and_deduped(
    gramps_env, monkeypatch
):
    tree = Tree()
    tree.search_results = [
        {
            "handle": "p1",
            "object_type": "person",
            "object": tree.people["p1"],
            "score": 0.5,
        },
        {
            "handle": "p_private",
            "object_type": "person",
            "object": tree.people["p_private"],
            "score": 0.9,
        },
        {
            "handle": "p_living",
            "object_type": "person",
            "object": tree.people["p_living"],
            "score": 0.8,
        },
        {
            "handle": "s1",
            "object_type": "source",
            "object": tree.sources["s1"],
            "score": 0.4,
        },
    ]

    async def fake_semantic(ctx, query, object_types=None, mode="hybrid", limit=10):
        return {
            "mode_used": "hybrid",
            "warnings": [],
            "results": [
                {
                    "object_type": "person",
                    "handle": "p1",
                    "gramps_id": "I1",
                    "title": "John Smith",
                    "score": 0.95,
                    "private": False,
                    "citations": {"count": 1, "items": ["c1"]},
                    "snippet": "John Smith",
                },
                {
                    "object_type": "person",
                    "handle": "p_private",
                    "gramps_id": "I6",
                    "title": "Hidden Person",
                    "score": 0.9,
                    "private": True,
                    "citations": {"count": 0, "items": []},
                    "snippet": "Hidden",
                },
                {
                    "object_type": "person",
                    "handle": "p_living",
                    "gramps_id": "I5",
                    "title": "Living Person",
                    "score": 0.8,
                    "private": False,
                    "citations": {"count": 0, "items": []},
                    "snippet": "Living",
                },
                {
                    "object_type": "note",
                    "handle": "n1",
                    "gramps_id": "N1",
                    "title": "Note N1",
                    "score": 0.7,
                    "private": False,
                    "citations": {"count": 0, "items": []},
                    "snippet": "Research log text",
                },
            ],
        }

    monkeypatch.setattr(
        "gramps_mcp.research_assistant.gramps_semantic_search", fake_semantic
    )
    async with make_ctx(tree.handler) as ctx:
        payload = await gramps_research_query(
            ctx, "anything", person_handle="p1"
        )
    hits = payload["results"]["hits"]
    keys = [(hit["object_type"], hit["handle"]) for hit in hits]
    assert len(keys) == len(set(keys))
    assert ("person", "p1") in keys
    assert ("person", "p_private") not in keys
    assert ("person", "p_living") not in keys
    assert ("source", "s1") in keys
    note = next(hit for hit in hits if hit["object_type"] == "note")
    assert note["snippet"] is None
    person_hit = next(
        hit for hit in hits if hit["object_type"] == "person"
    )
    assert person_hit["source"] == "semantic"
    assert person_hit["score"] == 0.95


def test_research_assistant_registration_surface():
    assert RESEARCH_ASSISTANT_TOOL_NAMES == [
        "gramps_get_person_briefing",
        "gramps_get_family_group_sheet",
        "gramps_get_source_backed_biography",
        "gramps_suggest_research_questions",
        "gramps_recommend_next_records",
        "gramps_research_query",
        "gramps_suggest_matches",
        "gramps_research_plan",
        "gramps_suggest_source_quality",
        "gramps_explain_conflicts",
    ]
    assert [tool.__name__ for tool in RESEARCH_ASSISTANT_TOOLS] == (
        RESEARCH_ASSISTANT_TOOL_NAMES
    )
    assert set(RESEARCH_ASSISTANT_TITLES) == set(
        RESEARCH_ASSISTANT_TOOL_NAMES
    )
    assert set(RESEARCH_SCHEMAS) == set(RESEARCH_ASSISTANT_TOOL_NAMES)
    for name in RESEARCH_ASSISTANT_TOOL_NAMES:
        assert category_for(name, frozenset()) == "research"
        assert (
            tool_enabled(
                name,
                toolsets=frozenset({"research"}),
                writes_enabled=False,
                admin_enabled=False,
                extra_write_names=frozenset(),
            )
            is True
        )
        assert (
            tool_enabled(
                name,
                toolsets=frozenset({"core"}),
                writes_enabled=False,
                admin_enabled=False,
                extra_write_names=frozenset(),
            )
            is False
        )
        assert (
            tool_enabled(
                name,
                toolsets=frozenset({"all"}),
                writes_enabled=False,
                admin_enabled=False,
                extra_write_names=frozenset(),
            )
            is True
        )


@pytest.mark.anyio
async def test_inherited_citations_and_handle_markers(gramps_env):
    tree = Tree()
    async with make_ctx(tree.handler) as ctx:
        default = await gramps_get_person_briefing(ctx, "p1")
        marriage = _claim(default["claims"], "marriage")
        assert marriage["citation_handles"] == ["c3"]

        inherited = await gramps_get_person_briefing(
            ctx, "p1", include_inherited=True
        )
        marriage = _claim(inherited["claims"], "marriage")
        assert set(marriage["citation_handles"]) == {"c3", "c_family"}

        handles = await gramps_get_person_briefing(
            ctx, "p1", citation_style="handles"
        )
        assert "[cite:c1]" in handles["narrative"]["text"]
        assert handles["narrative"]["references"]
        assert all(
            ref["marker"].startswith("[cite:")
            for ref in handles["narrative"]["references"]
        )


@pytest.mark.anyio
async def test_restricted_living_redacts_name_and_prunes_evidence(gramps_env):
    tree = Tree()
    async with make_ctx(tree.handler) as ctx:
        payload = await gramps_get_person_briefing(
            ctx, "p_living", policy={"living": "last_name_only"}
        )
        assert payload["person"]["name"] == "[Living] Person"
        assert payload["citations"] == []
        assert payload["sources"] == []
        assert payload["narrative"]["references"] == []
        biography = await gramps_get_source_backed_biography(
            ctx, "p_living", policy={"living": "last_name_only"}
        )
        assert biography["citations"] == []
        assert biography["sources"] == []
        for claim in payload["claims"]:
            assert "Living Person" not in claim["text"]
            assert "2000-01-01" not in claim["text"]
        name_claim = next(
            claim
            for claim in payload["claims"]
            if "name:primary" in claim["fact_keys"]
        )
        assert "[Living] Person" in name_claim["text"]

        routed = await gramps_research_query(
            ctx,
            "evidence for this person",
            person_handle="p_living",
            policy={"living": "last_name_only"},
        )
        evidence = routed["results"]["evidence"]
        assert all(
            fact["fact_key"] != "event:e_living_birth"
            for fact in evidence["facts"]
        )
        assert evidence["citations"] == []
        assert evidence["sources"] == []
        assert all(
            "Living Person" not in claim["text"]
            for claim in routed["answer"]["claims"]
        )


@pytest.mark.anyio
async def test_private_spouse_family_facts_do_not_leak(gramps_env):
    tree = Tree()
    async with make_ctx(tree.handler) as ctx:
        payload = await gramps_get_person_briefing(
            ctx, "p_private_spouse"
        )
        fact_keys = {
            key
            for claim in payload["claims"]
            for key in claim["fact_keys"]
        }
        assert "family:f_private_spouse" not in fact_keys
        assert "event:e_marr" not in fact_keys
        assert "child:f_private_spouse:p_child" not in fact_keys
        assert payload["citations"] == []
        assert payload["sources"] == []
        for gap in payload["research_gaps"]:
            fact_key = str(gap.get("fact_key") or "")
            assert not fact_key.startswith(
                ("family:", "child:", "event:")
            )

        routed = await gramps_research_query(
            ctx,
            "evidence for this person",
            person_handle="p_private_spouse",
        )
        for fact in routed["results"]["evidence"]["facts"]:
            fact_key = str(fact.get("fact_key") or "")
            assert not fact_key.startswith(
                ("family:", "child:", "event:")
            )

        questions = await gramps_suggest_research_questions(
            ctx, "p_private_spouse"
        )
        for question in questions["questions"]:
            fact_key = str(
                (question["based_on"][0] or {}).get("fact_key") or ""
            )
            assert not fact_key.startswith(
                ("family:", "child:", "event:")
            )

        recommendations = await gramps_recommend_next_records(
            ctx, "p_private_spouse"
        )
        assert recommendations["context"]["places"] == []
        assert recommendations["context"]["dates"] == []
        for recommendation in recommendations["recommendations"]:
            fact_key = str(
                (recommendation["based_on"][0] or {}).get("fact_key") or ""
            )
            assert not fact_key.startswith(
                ("family:", "child:", "event:")
            )


@pytest.mark.anyio
async def test_private_place_value_is_not_exposed(gramps_env):
    tree = Tree()
    async with make_ctx(tree.handler) as ctx:
        payload = await gramps_get_person_briefing(
            ctx, "p_private_place"
        )
        birth = _claim(payload["claims"], "birth")
        assert "Secret Place" not in birth["text"]
        assert "pl_private" not in birth["text"]
        assert all(
            ref["object_type"] != "place" for ref in birth["related"]
        )

        routed = await gramps_research_query(
            ctx,
            "evidence for Private Place",
            person_handle="p_private_place",
        )
        for fact in routed["results"]["evidence"]["facts"]:
            assert "Secret Place" not in str(fact.get("value"))

        questions = await gramps_suggest_research_questions(
            ctx, "p_private_place"
        )
        assert all(
            "Secret Place" not in question["question"]
            for question in questions["questions"]
        )

        recommendations = await gramps_recommend_next_records(
            ctx, "p_private_place"
        )
        assert all(
            place["title"] != "Secret Place"
            for place in recommendations["context"]["places"]
        )


@pytest.mark.anyio
async def test_private_parent_family_does_not_create_missing_parents(
    gramps_env,
):
    tree = Tree()
    async with make_ctx(tree.handler) as ctx:
        payload = await gramps_get_person_briefing(
            ctx, "p_private_parents"
        )
    gap_types = {gap["type"] for gap in payload["research_gaps"]}
    assert "missing_parents" not in gap_types
    assert "incomplete_parent_data" in gap_types
    assert all(
        "parent_family:f_private_parent" not in claim["fact_keys"]
        for claim in payload["claims"]
    )


@pytest.mark.anyio
async def test_known_missing_records_are_not_private(gramps_env):
    tree = Tree()
    async with make_ctx(tree.handler) as ctx:
        payload = await gramps_get_person_briefing(
            ctx, "p_missing_source"
        )
        citation = payload["citations"][0]
        assert citation["citation_handle"] == "c_missing_source"
        assert citation["source_status"] == "missing"
        assert citation["source_handle"] == "s_missing"
        assert "s_missing" in payload["missing_handles"].get("source", [])
        assert all(
            not (
                omission["object_type"] == "source"
                and omission["handle"] == "s_missing"
                and omission["reason"] == "private"
            )
            for omission in payload["privacy"]["omitted"]
        )
        gap_types = {gap["type"] for gap in payload["research_gaps"]}
        assert "citation_without_source" in gap_types

        briefing = await gramps_get_person_briefing(ctx, "p1")
        assert "pl_missing" in briefing["missing_handles"].get("place", [])
        assert all(
            not (
                omission["object_type"] == "place"
                and omission["handle"] == "pl_missing"
                and omission["reason"] == "private"
            )
            for omission in briefing["privacy"]["omitted"]
        )


@pytest.mark.anyio
async def test_research_log_private_origins_and_fail_closed(
    gramps_env, monkeypatch
):
    tree = Tree()
    async with make_ctx(tree.handler) as ctx:
        private_event = await gramps_get_person_briefing(
            ctx, "p_private_birth"
        )
        assert private_event["research_log"]["entries"] == []

        private_family = await gramps_get_person_briefing(
            ctx, "p_family_log"
        )
        assert private_family["research_log"]["entries"] == []

        original_fetch_many = research_assistant_module._fetch_many

        async def fail_note_lookup(ctx, object_type, handles, cap):
            if object_type == "note":
                raise RuntimeError("note lookup failed")
            return await original_fetch_many(ctx, object_type, handles, cap)

        monkeypatch.setattr(
            research_assistant_module,
            "_fetch_many",
            fail_note_lookup,
        )
        failed = await gramps_get_person_briefing(ctx, "p1")
        assert failed["research_log"]["entries"] == []
        assert failed["research_log"]["truncated"] is True

        async def fail_origin_lookup(ctx, object_type, handles, cap):
            if object_type == "person":
                raise RuntimeError("origin lookup failed")
            return await original_fetch_many(ctx, object_type, handles, cap)

        monkeypatch.setattr(
            research_assistant_module,
            "_fetch_many",
            fail_origin_lookup,
        )
        failed_origins = await gramps_get_person_briefing(ctx, "p1")
        assert failed_origins["research_log"]["entries"] == []
        assert failed_origins["research_log"]["truncated"] is True


@pytest.mark.anyio
async def test_router_duplicate_and_uncited_redaction(
    gramps_env, monkeypatch
):
    tree = Tree()

    async def fake_duplicates(ctx, surname=None, threshold=0.82, limit=20):
        return {
            "threshold": threshold,
            "examined": 1,
            "has_more": True,
            "candidates": [
                {
                    "score": 0.9,
                    "left": {
                        "handle": "p_living",
                        "given_name": "Living",
                        "surname": "Person",
                        "birth_year": 2000,
                        "death_year": None,
                        "birth_place": "Boston",
                    },
                    "right": {
                        "handle": "p_living",
                        "given_name": "Living",
                        "surname": "Person",
                        "birth_year": 2000,
                        "death_year": None,
                        "birth_place": "Boston",
                    },
                }
            ],
        }

    async def fake_uncited(ctx, object_type, limit=100):
        return {
            "object_type": object_type,
            "count": 1,
            "has_more": True,
            "items": [
                {
                    "handle": "p_living",
                    "gramps_id": "I5",
                    "primary_name.first_name": "Living",
                    "primary_name.surname_list[0].surname": "Person",
                }
            ],
        }

    monkeypatch.setattr(
        "gramps_mcp.research_assistant.gramps_find_duplicate_people",
        fake_duplicates,
    )
    monkeypatch.setattr(
        "gramps_mcp.research_assistant.gramps_find_uncited_records",
        fake_uncited,
    )
    async with make_ctx(tree.handler) as ctx:
        duplicates = await gramps_research_query(
            ctx,
            "duplicate people",
            policy={"living": "last_name_only"},
        )
        candidate = duplicates["results"]["duplicates"]["candidates"][0]
        for side in ("left", "right"):
            assert candidate[side]["given_name"] == "[Living]"
            assert candidate[side]["surname"] == "Person"
            assert candidate[side]["birth_year"] is None
            assert candidate[side]["death_year"] is None
            assert candidate[side]["birth_place"] is None
        assert duplicates["truncated"] is True

        uncited = await gramps_research_query(
            ctx,
            "uncited records",
            policy={"living": "last_name_only"},
        )
        item = uncited["results"]["uncited"]["items"][0]
        assert item["primary_name.first_name"] == "[Living]"
        assert item["primary_name.surname_list[0].surname"] == "Person"
        assert uncited["truncated"] is True


@pytest.mark.anyio
async def test_router_family_sheet_disambiguation(gramps_env):
    tree = Tree()
    async with make_ctx(tree.handler) as ctx:
        payload = await gramps_research_query(
            ctx,
            "family group sheet",
            person_handle="p_multi",
        )
    assert payload["routing"]["needs_disambiguation"] is True
    assert {
        candidate["handle"]
        for candidate in payload["routing"]["candidates"]
    } == {"f1", "f3"}
    assert all(
        candidate["object_type"] == "family"
        for candidate in payload["routing"]["candidates"]
    )
    assert payload["answer"] is None
    assert payload["results"]["family_group_sheet"][
        "needs_disambiguation"
    ] is True


@pytest.mark.anyio
async def test_gap_truncation_propagates(gramps_env, monkeypatch):
    tree = Tree()
    original = research_assistant_module._research_gaps

    def truncated_gaps(*args, **kwargs):
        gaps, _truncated = original(*args, **kwargs)
        return gaps, True

    monkeypatch.setattr(
        research_assistant_module, "_research_gaps", truncated_gaps
    )
    async with make_ctx(tree.handler) as ctx:
        questions = await gramps_suggest_research_questions(ctx, "p1")
        assert questions["truncated"] is True
        recommendations = await gramps_recommend_next_records(ctx, "p1")
        assert recommendations["truncated"] is True


@pytest.mark.anyio
async def test_family_sheet_dedupes_sources(gramps_env):
    tree = Tree()
    async with make_ctx(tree.handler) as ctx:
        sheet = await gramps_get_family_group_sheet(
            ctx,
            family_handle="f1",
            policy={"living": "include_all"},
        )
    handles = [source["handle"] for source in sheet["sources"]]
    assert len(handles) == len(set(handles))


@pytest.mark.anyio
async def test_router_records_subject_resolution_calls(gramps_env):
    tree = Tree()
    async with make_ctx(tree.handler) as ctx:
        by_id = await gramps_research_query(ctx, "I1 evidence")
        assert "gramps_list" in {
            call["name"] for call in by_id["routing"]["tools_called"]
        }
        by_search = await gramps_research_query(
            ctx, "evidence for John Smith"
        )
        assert "gramps_search" in {
            call["name"] for call in by_search["routing"]["tools_called"]
        }


@pytest.mark.anyio
async def test_marriage_claims_include_spouse_in_related(gramps_env):
    tree = Tree()
    async with make_ctx(tree.handler) as ctx:
        briefing = await gramps_get_person_briefing(ctx, "p1")
        marriage = _claim(briefing["claims"], "marriage")
        assert any(
            ref["object_type"] == "person" and ref["handle"] == "p_mom"
            for ref in marriage["related"]
        )

        sheet = await gramps_get_family_group_sheet(
            ctx,
            family_handle="f1",
            policy={"living": "include_all"},
        )
        marriage = _claim(sheet["claims"], "marriage")
        assert any(
            ref["object_type"] == "person" and ref["handle"] == "p_mom"
            for ref in marriage["related"]
        )


@pytest.mark.anyio
async def test_family_anchor_private_event_ref_is_filtered(gramps_env):
    tree = Tree()
    async with make_ctx(tree.handler) as ctx:
        sheet = await gramps_get_family_group_sheet(
            ctx,
            family_handle="f_event_ref",
            policy={"living": "include_all"},
        )
    assert all(claim["kind"] != "marriage" for claim in sheet["claims"])
    assert all(
        "married" not in claim["text"] for claim in sheet["claims"]
    )


@pytest.mark.anyio
async def test_relationship_results_are_privacy_filtered(gramps_env):
    tree = Tree()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/relations/p1/p_mom":
            return httpx.Response(
                200,
                json={
                    "relationship": "spouse",
                    "people": [
                        tree.people["p1"],
                        tree.people["p_living"],
                        tree.people["p_private"],
                    ],
                },
            )
        return tree.handler(request)

    async with make_ctx(handler) as ctx:
        payload = await gramps_research_query(
            ctx,
            "relationship between p1 and p_mom",
            person_handle="p1",
            other_person_handle="p_mom",
        )
        result = payload["results"]["relationship"]["result"]
        assert [person["handle"] for person in result["people"]] == ["p1"]

        descendants = await gramps_research_query(
            ctx, "descendants of p1", person_handle="p1"
        )
        handles = {
            item["handle"]
            for item in descendants["results"]["relationship"]["items"]
        }
        assert "p1" in handles
        assert "p_private" not in handles
        assert "p_living" not in handles
        assert "p_child" not in handles
        assert "p_unknown" not in handles

        included = await gramps_research_query(
            ctx,
            "descendants of p1",
            person_handle="p1",
            policy={"include_private": True, "living": "include_all"},
        )
        handles = {
            item["handle"]
            for item in included["results"]["relationship"]["items"]
        }
        assert "p_private" in handles
        assert "p_living" in handles


@pytest.mark.anyio
async def test_known_repositories_use_claim_pruned_sources(gramps_env):
    tree = Tree()
    async with make_ctx(tree.handler) as ctx:
        payload = await gramps_recommend_next_records(
            ctx, "p_orphan_repo"
        )
    assert payload["known_repositories"] == []


@pytest.mark.anyio
async def test_router_evidence_honors_gaps_suppressed(gramps_env):
    tree = Tree()
    async with make_ctx(tree.handler) as ctx:
        payload = await gramps_research_query(
            ctx,
            "evidence for this person",
            person_handle="p_living",
            policy={"living": "last_name_only"},
        )
    assert payload["results"]["evidence"]["research_gaps"] == []


@pytest.mark.anyio
async def test_missing_private_sources_and_citations_stay_private(gramps_env):
    tree = Tree()

    def handler(request: httpx.Request) -> httpx.Response:
        if (
            request.url.path == "/api/sources/"
            and "s_missing_private" in handles_param(request)
        ):
            return tree._list(
                {
                    key: value
                    for key, value in tree.sources.items()
                    if key != "s_missing_private"
                },
                request,
            )
        if (
            request.url.path == "/api/citations/"
            and "c_missing_private" in handles_param(request)
        ):
            return tree._list(
                {
                    key: value
                    for key, value in tree.citations.items()
                    if key != "c_missing_private"
                },
                request,
            )
        return tree.handler(request)

    async with make_ctx(handler) as ctx:
        source_payload = await gramps_get_person_briefing(
            ctx, "p_missing_private_source"
        )
        claim = _claim(source_payload["claims"], "birth")
        assert claim["evidence_status"] == "unknown"
        assert claim["citations"][0]["source_status"] == "missing"
        gap_types = {
            gap["type"] for gap in source_payload["research_gaps"]
        }
        assert "citation_without_source" not in gap_types

        citation_payload = await gramps_get_person_briefing(
            ctx, "p_missing_private_citation"
        )
        claim = _claim(citation_payload["claims"], "birth")
        assert claim["evidence_status"] == "unknown"
        assert claim["citation_handles"] == []


@pytest.mark.anyio
async def test_malformed_private_research_notes_are_filtered(gramps_env):
    tree = Tree()
    async with make_ctx(tree.handler) as ctx:
        payload = await gramps_get_person_briefing(ctx, "p_malformed")
    handles = {
        entry["note_handle"]
        for entry in payload["research_log"]["malformed"]
    }
    assert "n_malformed_private" not in handles
    assert "n_malformed_public" in handles
    assert payload["research_log"]["truncated"] is True


@pytest.mark.anyio
async def test_include_family_false_does_not_mark_parent_data_incomplete(
    gramps_env,
):
    tree = Tree()
    async with make_ctx(tree.handler) as ctx:
        payload = await gramps_get_person_briefing(
            ctx, "p1", include_family=False
        )
        gap_types = {gap["type"] for gap in payload["research_gaps"]}
        assert "incomplete_parent_data" not in gap_types
        assert "missing_parents" not in gap_types

        questions = await gramps_suggest_research_questions(
            ctx, "p1", include_family=False
        )
        assert all(
            question["based_on"][0]["type"] != "incomplete_parent_data"
            for question in questions["questions"]
        )
        assert all(
            "ParentFamily" not in question["question"]
            for question in questions["questions"]
        )

        recommendations = await gramps_recommend_next_records(
            ctx, "p1", include_family=False
        )
        assert all(
            recommendation["based_on"][0]["type"]
            != "incomplete_parent_data"
            for recommendation in recommendations["recommendations"]
        )

        private_parents_excluded = await gramps_get_person_briefing(
            ctx, "p_private_parents", include_family=False
        )
        excluded_gap_types = {
            gap["type"]
            for gap in private_parents_excluded["research_gaps"]
        }
        assert "incomplete_parent_data" not in excluded_gap_types
        assert "missing_parents" not in excluded_gap_types

        private_parents = await gramps_suggest_research_questions(
            ctx, "p_private_parents"
        )
        question = next(
            item
            for item in private_parents["questions"]
            if item["based_on"][0]["type"] == "incomplete_parent_data"
        )
        assert question["question"] == (
            "What records could identify Private Parents's parents?"
        )


@pytest.mark.anyio
async def test_repository_truncation_and_missing_sets_envelope_truncated(
    gramps_env, monkeypatch
):
    tree = Tree()
    original_fetch_many = research_assistant_module._fetch_many

    async def missing_repository(ctx, object_type, handles, cap):
        if object_type == "repository":
            return [], False, ["r_missing"]
        return await original_fetch_many(ctx, object_type, handles, cap)

    async with make_ctx(tree.handler) as ctx:
        monkeypatch.setattr(
            research_assistant_module, "_fetch_many", missing_repository
        )
        missing = await gramps_recommend_next_records(
            ctx, "p_multi_repo"
        )
        assert missing["truncated"] is True
        assert missing["known_repositories"] == []

        monkeypatch.setattr(
            research_assistant_module,
            "_fetch_many",
            original_fetch_many,
        )
        monkeypatch.setattr(
            research_assistant_module, "MAX_KNOWN_REPOSITORIES", 1
        )
        capped = await gramps_recommend_next_records(
            ctx, "p_multi_repo"
        )
        assert capped["truncated"] is True
        assert len(capped["known_repositories"]) == 1


@pytest.mark.anyio
async def test_semantic_intent_does_not_search_notes_by_default(
    gramps_env, monkeypatch
):
    tree = Tree()
    captured: dict[str, Any] = {}

    async def fake_semantic(
        ctx, query, object_types=None, mode="hybrid", limit=10
    ):
        captured["object_types"] = object_types
        return {
            "mode_used": "hybrid",
            "warnings": [],
            "results": [],
        }

    monkeypatch.setattr(
        "gramps_mcp.research_assistant.gramps_semantic_search",
        fake_semantic,
    )
    async with make_ctx(tree.handler) as ctx:
        await gramps_research_query(
            ctx,
            "semantic search for John Smith",
            person_handle="p1",
        )
    assert captured["object_types"] is not None
    assert "note" not in captured["object_types"]
    assert "family" not in captured["object_types"]
    assert set(captured["object_types"]) <= {
        "person",
        "event",
        "place",
        "source",
        "citation",
    }


@pytest.mark.anyio
async def test_semantic_non_person_hits_use_live_redaction(
    gramps_env, monkeypatch
):
    tree = Tree()

    async def fake_semantic(
        ctx, query, object_types=None, mode="hybrid", limit=10
    ):
        return {
            "mode_used": "hybrid",
            "warnings": [],
            "results": [
                {
                    "object_type": "source",
                    "handle": "s_private",
                    "gramps_id": "S3",
                    "title": "Stale Secret Source",
                    "score": 0.9,
                    "private": False,
                    "citations": {"count": 0, "items": []},
                    "snippet": "Stale secret",
                },
                {
                    "object_type": "source",
                    "handle": "s1",
                    "gramps_id": "S1",
                    "title": "Stale Title",
                    "score": 0.8,
                    "private": False,
                    "citations": {"count": 0, "items": []},
                    "snippet": "Stale snippet",
                },
                {
                    "object_type": "note",
                    "handle": "n_private",
                    "gramps_id": "N2",
                    "title": "Stale Note",
                    "score": 0.7,
                    "private": False,
                    "citations": {"count": 0, "items": []},
                    "snippet": "Stale note",
                },
            ],
        }

    monkeypatch.setattr(
        "gramps_mcp.research_assistant.gramps_semantic_search",
        fake_semantic,
    )
    async with make_ctx(tree.handler) as ctx:
        payload = await gramps_research_query(
            ctx,
            "semantic search for sources",
            person_handle="p1",
        )
    hits = payload["results"]["semantic"]["results"]
    assert [hit["handle"] for hit in hits] == ["s1"]
    assert hits[0]["title"] == "Parish Register"
    assert "Stale" not in (hits[0]["snippet"] or "")


@pytest.mark.anyio
async def test_global_research_log_origins_are_filtered(gramps_env):
    tree = Tree()
    public_entry = build_entry(
        objective="Public unattached research",
        result="found",
        entry_id="entry_public",
        created_at="2026-02-01T00:00:00+00:00",
    )
    tree.notes["n_public_log"] = {
        "_class": "Note",
        "handle": "n_public_log",
        "gramps_id": "N7",
        "type": "Research",
        "text": {
            "_class": "StyledText",
            "string": render_entry(public_entry),
        },
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/notes/n1":
            return httpx.Response(
                200,
                json={
                    **tree.notes["n1"],
                    "backlinks": {"person": ["p_private"]},
                },
            )
        if request.url.path == "/api/notes/n_public_log":
            return httpx.Response(
                200,
                json={**tree.notes["n_public_log"], "backlinks": {}},
            )
        if request.url.path in {
            "/api/notes/n_private",
            "/api/notes/n_malformed_private",
            "/api/notes/n_malformed_public",
        }:
            handle = request.url.path.rsplit("/", 1)[-1]
            return httpx.Response(
                200,
                json={**tree.notes[handle], "backlinks": {}},
            )
        return tree.handler(request)

    async with make_ctx(handler) as ctx:
        payload = await gramps_research_query(ctx, "research log")
    entries = payload["results"]["research_log"]["entries"]
    assert [entry["note_handle"] for entry in entries] == ["n_public_log"]
    assert entries[0]["origin"] is None
    assert entries[0]["origins"] == []
    assert entries[0]["origin_known"] is True
    malformed = payload["results"]["research_log"]["malformed"]
    assert [entry["note_handle"] for entry in malformed] == [
        "n_malformed_public"
    ]

    async with make_ctx(tree.handler) as ctx:
        direct = await gramps_list_research_logs(ctx)
    direct_entry = next(
        entry for entry in direct["entries"] if entry["note_handle"] == "n1"
    )
    assert "origin" in direct_entry
    assert "origins" in direct_entry
    assert direct_entry["origin_known"] is False


@pytest.mark.anyio
async def test_malformed_research_entries_include_origins(gramps_env):
    tree = Tree()
    async with make_ctx(tree.handler) as ctx:
        payload = await gramps_get_person_briefing(ctx, "p_malformed")
    malformed = {
        entry["note_handle"]: entry
        for entry in payload["research_log"]["malformed"]
    }
    assert set(malformed) == {"n_malformed_public"}
    assert malformed["n_malformed_public"]["origin"] == {
        "object_type": "person",
        "handle": "p_malformed",
        "gramps_id": "I22",
    }
    assert malformed["n_malformed_public"]["origins"] == [
        {
            "object_type": "person",
            "handle": "p_malformed",
            "gramps_id": "I22",
        }
    ]
    assert malformed["n_malformed_public"]["origin_known"] is True


@pytest.mark.anyio
async def test_person_and_family_record_citations_are_retained(gramps_env):
    tree = Tree()
    async with make_ctx(tree.handler) as ctx:
        briefing = await gramps_get_person_briefing(ctx, "p1")
        briefing_citations = {
            citation["citation_handle"]
            for citation in briefing["citations"]
        }
        assert {"c_person", "c_name", "c_family"} <= briefing_citations

        biography = await gramps_get_source_backed_biography(ctx, "p1")
        biography_citations = {
            citation["citation_handle"]
            for citation in biography["citations"]
        }
        assert {"c_person", "c_name", "c_family"} <= biography_citations

        sheet = await gramps_get_family_group_sheet(
            ctx,
            family_handle="f1",
            policy={"living": "include_all"},
        )
        sheet_citations = {
            citation["citation_handle"] for citation in sheet["citations"]
        }
        assert "c_family" in sheet_citations
        assert "c_person" in sheet_citations

        routed = await gramps_research_query(
            ctx,
            "evidence for this person",
            person_handle="p1",
        )
        routed_citations = {
            citation["citation_handle"]
            for citation in routed["results"]["evidence"]["citations"]
        }
        assert {"c_person", "c_name", "c_family"} <= routed_citations


@pytest.mark.anyio
async def test_router_person_resolution_uses_total_for_disambiguation(
    gramps_env,
):
    tree = Tree()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/search/":
            return httpx.Response(
                200,
                json=[
                    {
                        "handle": "p1",
                        "object_type": "person",
                        "object": tree.people["p1"],
                        "score": 1.0,
                    }
                ],
                headers={"X-Total-Count": "5"},
            )
        return tree.handler(request)

    async with make_ctx(handler) as ctx:
        payload = await gramps_research_query(
            ctx, "evidence for John Smith"
        )
    assert payload["routing"]["needs_disambiguation"] is True
    assert [
        candidate["handle"]
        for candidate in payload["routing"]["candidates"]
    ] == ["p1"]
    assert payload["truncated"] is True
    assert payload["results"] == {}
    assert payload["answer"] is None


@pytest.mark.anyio
async def test_router_disambiguates_when_privacy_reduces_results(
    gramps_env,
):
    tree = Tree()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/search/":
            return httpx.Response(
                200,
                json=[
                    {
                        "handle": "p1",
                        "object_type": "person",
                        "object": tree.people["p1"],
                        "score": 1.0,
                    },
                    {
                        "handle": "p_living",
                        "object_type": "person",
                        "object": tree.people["p_living"],
                        "score": 0.9,
                    },
                ],
                headers={"X-Total-Count": "2"},
            )
        return tree.handler(request)

    async with make_ctx(handler) as ctx:
        payload = await gramps_research_query(
            ctx, "evidence for John Smith"
        )
    assert payload["routing"]["needs_disambiguation"] is True
    assert [
        candidate["handle"]
        for candidate in payload["routing"]["candidates"]
    ] == ["p1"]
    assert payload["truncated"] is True


@pytest.mark.anyio
async def test_default_search_uses_total_and_semantic_has_more(
    gramps_env, monkeypatch
):
    tree = Tree()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/search/":
            return httpx.Response(
                200,
                json=[
                    {
                        "handle": "p1",
                        "object_type": "person",
                        "object": tree.people["p1"],
                        "score": 1.0,
                    },
                    {
                        "handle": "s1",
                        "object_type": "source",
                        "object": tree.sources["s1"],
                        "score": 0.5,
                    },
                ],
                headers={"X-Total-Count": "10"},
            )
        return tree.handler(request)

    async def fake_semantic(
        ctx, query, object_types=None, mode="hybrid", limit=10
    ):
        return {
            "mode_used": "hybrid",
            "warnings": [],
            "has_more": True,
            "results": [],
        }

    monkeypatch.setattr(
        "gramps_mcp.research_assistant.gramps_semantic_search",
        fake_semantic,
    )
    async with make_ctx(handler) as ctx:
        payload = await gramps_research_query(
            ctx,
            "John Smith",
            person_handle="p1",
            mode="search",
        )
        assert payload["results"]["search"]["total"] == 10
        assert payload["results"]["search"]["has_more"] is True
        assert payload["truncated"] is True

        hybrid = await gramps_research_query(
            ctx,
            "John Smith",
            person_handle="p1",
        )
        assert hybrid["truncated"] is True
        assert hybrid["results"]["semantic"]["count"] == 0


@pytest.mark.anyio
async def test_relationship_caps_propagate_truncation(gramps_env):
    tree = Tree()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/people/":
            return httpx.Response(
                200,
                json=[tree.people["p1"]],
                headers={"X-Total-Count": "5"},
            )
        return tree.handler(request)

    async with make_ctx(handler) as ctx:
        payload = await gramps_research_query(
            ctx, "descendants of p1", person_handle="p1"
        )
    relationship = payload["results"]["relationship"]
    assert relationship["count"] == 1
    assert relationship["total"] == 5
    assert relationship["has_more"] is True
    assert payload["truncated"] is True


@pytest.mark.anyio
async def test_research_log_origin_living_and_unknown_checks(
    gramps_env,
):
    tree = Tree()
    living_entry = build_entry(
        objective="Living person research",
        result="found",
        entry_id="entry_living",
        created_at="2026-03-01T00:00:00+00:00",
    )
    event_entry = build_entry(
        objective="Event research",
        result="found",
        entry_id="entry_event_public",
        created_at="2026-03-02T00:00:00+00:00",
    )
    family_entry = build_entry(
        objective="Family research",
        result="found",
        entry_id="entry_family_public",
        created_at="2026-03-03T00:00:00+00:00",
    )
    unknown_entry = build_entry(
        objective="Unknown origin research",
        result="found",
        entry_id="entry_unknown_origin",
        created_at="2026-03-04T00:00:00+00:00",
    )
    tree.notes["n_living_origin"] = {
        "_class": "Note",
        "handle": "n_living_origin",
        "gramps_id": "N8",
        "type": "Research",
        "text": {
            "_class": "StyledText",
            "string": render_entry(living_entry),
        },
    }
    tree.notes["n_event_origin"] = {
        "_class": "Note",
        "handle": "n_event_origin",
        "gramps_id": "N9",
        "type": "Research",
        "text": {
            "_class": "StyledText",
            "string": render_entry(event_entry),
        },
    }
    tree.notes["n_family_origin"] = {
        "_class": "Note",
        "handle": "n_family_origin",
        "gramps_id": "N10",
        "type": "Research",
        "text": {
            "_class": "StyledText",
            "string": render_entry(family_entry),
        },
    }
    tree.notes["n_unknown_origin"] = {
        "_class": "Note",
        "handle": "n_unknown_origin",
        "gramps_id": "N11",
        "type": "Research",
        "text": {
            "_class": "StyledText",
            "string": render_entry(unknown_entry),
        },
    }
    tree.families["f_living_origin"] = {
        "_class": "Family",
        "handle": "f_living_origin",
        "gramps_id": "F9",
        "type": "Married",
        "father_handle": "p1",
        "mother_handle": "p_mom",
        "child_ref_list": [{"ref": "p_child"}],
        "event_ref_list": [],
        "citation_list": [],
        "note_list": [],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/notes/n_living_origin":
            return httpx.Response(
                200,
                json={
                    **tree.notes["n_living_origin"],
                    "backlinks": {"person": ["p_living"]},
                },
            )
        if request.url.path == "/api/notes/n_event_origin":
            return httpx.Response(
                200,
                json={
                    **tree.notes["n_event_origin"],
                    "backlinks": {"event": ["e_birth"]},
                },
            )
        if request.url.path == "/api/notes/n_family_origin":
            return httpx.Response(
                200,
                json={
                    **tree.notes["n_family_origin"],
                    "backlinks": {"family": ["f_living_origin"]},
                },
            )
        if request.url.path == "/api/events/e_birth":
            return httpx.Response(
                200,
                json={
                    **tree.events["e_birth"],
                    "backlinks": {"person": ["p_living"]},
                },
            )
        if request.url.path == "/api/notes/n_unknown_origin":
            # No backlinks key: origin cannot be checked.
            return httpx.Response(
                200, json=tree.notes["n_unknown_origin"]
            )
        return tree.handler(request)

    async with make_ctx(handler) as ctx:
        default = await gramps_research_query(ctx, "research log")
        default_handles = {
            entry["note_handle"]
            for entry in default["results"]["research_log"]["entries"]
        }
        assert "n_living_origin" not in default_handles
        assert "n_event_origin" not in default_handles
        assert "n_family_origin" not in default_handles
        assert "n_unknown_origin" not in default_handles

        included = await gramps_research_query(
            ctx,
            "research log",
            policy={"include_private": True, "living": "include_all"},
        )
        included_handles = {
            entry["note_handle"]
            for entry in included["results"]["research_log"]["entries"]
        }
        assert "n_living_origin" in included_handles
        assert "n_event_origin" in included_handles
        assert "n_family_origin" in included_handles
        # include_private does not bypass unknown-origin checks.
        assert "n_unknown_origin" not in included_handles


@pytest.mark.anyio
async def test_router_evidence_uses_privacy_surviving_facts(gramps_env):
    tree = Tree()
    async with make_ctx(tree.handler) as ctx:
        payload = await gramps_research_query(
            ctx,
            "evidence for this person",
            person_handle="p1",
        )
    evidence = payload["results"]["evidence"]
    fact_keys = {
        fact["fact_key"] for fact in evidence["facts"]
    }
    assert "person" in fact_keys
    assert "name:primary" in fact_keys
    assert "family:f1" in fact_keys
    fact_citations = {
        handle
        for fact in evidence["facts"]
        for handle in fact.get("citation_handles") or []
    }
    citation_handles = {
        citation["citation_handle"]
        for citation in evidence["citations"]
    }
    assert citation_handles <= fact_citations
    assert {"c_person", "c_name", "c_family"} <= citation_handles


@pytest.mark.anyio
async def test_person_resolution_without_total_uses_extra_row(gramps_env):
    tree = Tree()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/search/":
            pagesize = int(request.url.params.get("pagesize", "10"))
            people = [tree.people["p1"], tree.people["p_mom"]]
            return httpx.Response(
                200,
                json=[
                    {
                        "handle": person["handle"],
                        "object_type": "person",
                        "object": person,
                        "score": 1.0,
                    }
                    for person in people[:pagesize]
                ],
            )
        return tree.handler(request)

    async with make_ctx(handler) as ctx:
        payload = await gramps_research_query(
            ctx,
            "evidence for John Smith",
            limit=1,
        )
        assert payload["routing"]["needs_disambiguation"] is True
        assert payload["truncated"] is True
        assert len(payload["routing"]["candidates"]) == 1

        search = await gramps_research_query(
            ctx,
            "John Smith",
            person_handle="p1",
            mode="search",
            limit=1,
        )
        assert search["results"]["search"]["total"] == 2
        assert search["results"]["search"]["has_more"] is True
        assert len(search["results"]["search"]["items"]) == 1
        assert search["truncated"] is True

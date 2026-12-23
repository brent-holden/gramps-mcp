"""In-memory Gramps Web replay backend used by the deterministic lane.

The real :class:`gramps_mcp.client.GrampsClient` is constructed with an
``httpx.MockTransport`` pointing at :class:`FakeGrampsWeb`.  This exercises
the real client auth, pagination headers, error mapping, and server code
without a network.
"""

from __future__ import annotations

import json
import re
from copy import deepcopy
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import httpx

from gramps_mcp.shared import CLASS_NAMES, OBJECT_PATHS

from .config import DEFAULT_FIXTURE_PATH

PLURAL_TO_TYPE = {plural: kind for kind, plural in OBJECT_PATHS.items()}
TYPE_TO_PLURAL = dict(OBJECT_PATHS)
MONTHS = (
    "JAN",
    "FEB",
    "MAR",
    "APR",
    "MAY",
    "JUN",
    "JUL",
    "AUG",
    "SEP",
    "OCT",
    "NOV",
    "DEC",
)


def load_fixture(path: Path | None = None) -> dict[str, Any]:
    fixture_path = path or DEFAULT_FIXTURE_PATH
    return json.loads(fixture_path.read_text(encoding="utf-8"))


def _deep_merge(existing: dict[str, Any], updates: dict[str, Any]) -> dict[str, Any]:
    merged = deepcopy(existing)
    for key, value in updates.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = deepcopy(value)
    return merged


def _date_text(value: Any) -> str:
    if not isinstance(value, dict):
        return ""
    if isinstance(value.get("text"), str) and value["text"]:
        return value["text"]
    dateval = value.get("dateval")
    if (
        isinstance(dateval, list)
        and len(dateval) >= 3
        and all(isinstance(part, int) for part in dateval[:3])
    ):
        day, month, year = dateval[:3]
        if 1 <= month <= 12:
            return f"{day} {MONTHS[month - 1]} {year}"
        return str(year)
    return ""


class FakeGrampsWeb:
    """A mutable, deterministic Gramps Web double."""

    def __init__(
        self,
        fixture: dict[str, Any] | None = None,
        *,
        fixture_path: Path | None = None,
    ) -> None:
        self.fixture = fixture if fixture is not None else load_fixture(fixture_path)
        self.objects: dict[str, dict[str, dict[str, Any]]] = {}
        self.living: dict[str, bool] = {}
        self.requests: list[dict[str, Any]] = []
        self.mutations: list[dict[str, Any]] = []
        self.export_requests: list[dict[str, str]] = []
        self._counter = 0
        self.reset()

    def reset(self) -> None:
        self.objects = {}
        for object_type in OBJECT_PATHS:
            records = self.fixture.get("objects", {}).get(object_type, [])
            self.objects[object_type] = {
                str(record["handle"]): deepcopy(record)
                for record in records
                if isinstance(record, dict) and record.get("handle")
            }
        self.living = {
            str(handle): bool(value)
            for handle, value in (self.fixture.get("living") or {}).items()
        }
        self._counter = 0

    # -- HTTP entry point -------------------------------------------------

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        method = request.method.upper()
        self.requests.append(
            {
                "method": method,
                "path": path,
                "params": dict(request.url.params),
            }
        )
        try:
            return self._route(method, path, request)
        except KeyError:
            return self._json({"message": "Not found"}, status=404)
        except ValueError as exc:
            return self._json({"message": str(exc)}, status=400)

    def _route(
        self, method: str, path: str, request: httpx.Request
    ) -> httpx.Response:
        if path == "/api/token/" and method == "POST":
            return self._json(
                {"access_token": "fake-access", "refresh_token": "fake-refresh"}
            )
        if path == "/api/token/refresh/" and method == "POST":
            return self._json({"access_token": "fake-access"})
        if path == "/api/metadata/" and method == "GET":
            counts = {
                object_type: len(records)
                for object_type, records in self.objects.items()
            }
            return self._json(
                {
                    "database": {"name": "eval-fixture"},
                    "object_counts": counts,
                    "gramps": {"version": "6.0.0"},
                    "gramps_webapi": {"version": "3.0.0"},
                    "default_person": None,
                }
            )
        if path == "/api/search/" and method == "GET":
            return self._search(request)
        if path.startswith("/api/living/") and method == "GET":
            return self._living(path)
        if path.startswith("/api/relations/") and method == "GET":
            return self._relations(path)
        if path.startswith("/api/people/") and path.endswith("/timeline"):
            if method == "GET":
                return self._timeline(path, request)
        if path.startswith("/api/exporters/") and method == "GET":
            return self._export(path, request)

        parts = [unquote(part) for part in path.split("/") if part]
        if len(parts) == 2 and parts[0] == "api":
            plural = parts[1]
            object_type = PLURAL_TO_TYPE.get(plural)
            if object_type is None:
                return self._not_implemented(method, path)
            if method == "GET":
                return self._list(object_type, request)
            if method == "POST":
                return self._create(object_type, request)
        if len(parts) == 3 and parts[0] == "api":
            plural, handle = parts[1], parts[2]
            object_type = PLURAL_TO_TYPE.get(plural)
            if object_type is None:
                return self._not_implemented(method, path)
            if method == "GET":
                return self._get(object_type, handle)
            if method == "PUT":
                return self._update(object_type, handle, request)
            if method == "DELETE":
                return self._delete(object_type, handle)
        return self._not_implemented(method, path)

    # -- read endpoints ---------------------------------------------------

    def _list(self, object_type: str, request: httpx.Request) -> httpx.Response:
        params = request.url.params
        records = list(self.objects.get(object_type, {}).values())
        if "handles" in params:
            wanted = [item for item in params.get("handles", "").split(",") if item]
            by_handle = self.objects.get(object_type, {})
            records = [by_handle[item] for item in wanted if item in by_handle]
        if "keys" in params:
            wanted = [item for item in params.get("keys", "").split(",") if item]
            by_handle = self.objects.get(object_type, {})
            records = [by_handle[item] for item in wanted if item in by_handle]
        gramps_id = params.get("gramps_id")
        if gramps_id:
            records = [
                record
                for record in records
                if record.get("gramps_id") == gramps_id
            ]
        sort = params.get("sort")
        if sort:
            reverse = sort.startswith("-")
            key = sort.lstrip("-")
            if key in {"gramps_id", "handle", "title"}:
                records.sort(
                    key=lambda record: str(record.get(key) or ""),
                    reverse=reverse,
                )
        total = len(records)
        page = _positive_int(params.get("page"), 1)
        pagesize = _positive_int(params.get("pagesize"), 50)
        start = (page - 1) * pagesize
        page_records = records[start : start + pagesize]
        return self._json(
            page_records,
            headers={"X-Total-Count": str(total)},
        )

    def _get(self, object_type: str, handle: str) -> httpx.Response:
        record = self.objects.get(object_type, {}).get(handle)
        if record is None:
            return self._json({"message": "Not found"}, status=404)
        return self._json(
            record,
            headers={"ETag": f'"{object_type}-{handle}-v1"'},
        )

    def _search(self, request: httpx.Request) -> httpx.Response:
        params = request.url.params
        query = params.get("query", "")
        types_raw = params.get("type", "")
        types = [item for item in types_raw.split(",") if item]
        if not types:
            types = list(OBJECT_PATHS)
        tokens = [token for token in re.split(r"\s+", query.casefold()) if token]
        scored: list[tuple[float, str, dict[str, Any]]] = []
        for object_type in types:
            for record in self.objects.get(object_type, {}).values():
                text = self._search_text(object_type, record)
                folded = text.casefold()
                if tokens and not all(token in folded for token in tokens):
                    continue
                score = 1.0
                if query.casefold() in folded:
                    score = 2.0
                if tokens and folded.strip() == " ".join(tokens):
                    score = 3.0
                scored.append((score, object_type, record))
        scored.sort(key=lambda item: (-item[0], item[1], item[2].get("handle", "")))
        total = len(scored)
        page = _positive_int(params.get("page"), 1)
        pagesize = _positive_int(params.get("pagesize"), 20)
        start = (page - 1) * pagesize
        items: list[dict[str, Any]] = []
        for score, object_type, record in scored[start : start + pagesize]:
            item = deepcopy(record)
            item.update(
                {
                    "object_type": object_type,
                    "object": deepcopy(record),
                    "score": score,
                }
            )
            items.append(item)
        return self._json(items, headers={"X-Total-Count": str(total)})

    def _search_text(self, object_type: str, record: dict[str, Any]) -> str:
        parts: list[str] = [str(record.get("gramps_id") or "")]
        if object_type == "person":
            name = record.get("primary_name") or {}
            parts.append(str(name.get("first_name") or ""))
            for surname in name.get("surname_list") or []:
                if isinstance(surname, dict):
                    parts.append(str(surname.get("surname") or ""))
        elif object_type == "source":
            parts.extend(
                str(record.get(key) or "")
                for key in ("title", "author", "pubinfo")
            )
        elif object_type == "place":
            name = record.get("name")
            if isinstance(name, dict):
                parts.append(str(name.get("value") or ""))
            elif isinstance(name, str):
                parts.append(name)
        elif object_type == "note":
            text = record.get("text")
            if isinstance(text, dict):
                parts.append(str(text.get("string") or ""))
            elif isinstance(text, str):
                parts.append(text)
        elif object_type == "event":
            parts.extend(
                str(record.get(key) or "")
                for key in ("type", "description")
            )
        elif object_type == "citation":
            parts.append(str(record.get("page") or ""))
        return " ".join(part for part in parts if part)

    def _living(self, path: str) -> httpx.Response:
        parts = [part for part in path.split("/") if part]
        # api/living/{handle}[/dates]
        if len(parts) < 3:
            return self._json({"message": "Not found"}, status=404)
        handle = unquote(parts[2])
        if handle not in self.objects.get("person", {}):
            return self._json({"message": "Not found"}, status=404)
        if len(parts) >= 4 and parts[3] == "dates":
            return self._json(
                {
                    "handle": handle,
                    "birth": _date_text(
                        self._first_event_date(handle, "Birth")
                    ),
                    "death": _date_text(
                        self._first_event_date(handle, "Death")
                    ),
                }
            )
        return self._json(
            {"handle": handle, "living": self.living.get(handle, False)}
        )

    def _first_event_date(
        self, person_handle: str, event_type: str
    ) -> dict[str, Any] | None:
        person = self.objects.get("person", {}).get(person_handle) or {}
        for ref in person.get("event_ref_list") or []:
            event = self.objects.get("event", {}).get(ref.get("ref", ""))
            if event and str(event.get("type", "")).casefold() == event_type.casefold():
                return event.get("date")
        return None

    def _relations(self, path: str) -> httpx.Response:
        parts = [part for part in path.split("/") if part]
        # api/relations/{h1}/{h2}[/all|/paths]
        if len(parts) < 4:
            return self._json({"message": "Not found"}, status=404)
        first, second = unquote(parts[2]), unquote(parts[3])
        people = self.objects.get("person", {})
        if first not in people or second not in people:
            return self._json({"message": "Not found"}, status=404)
        relationship = self._relationship(first, second)
        if len(parts) >= 5 and parts[4] == "paths":
            return self._json(
                [
                    {
                        "distance": 1,
                        "steps": [
                            {"handle": first, "relationship": relationship},
                            {"handle": second, "relationship": relationship},
                        ],
                    }
                ]
            )
        if len(parts) >= 5 and parts[4] == "all":
            return self._json(
                [
                    {
                        "relationship_string": relationship,
                        "distance_common_origin": -1,
                        "distance_common_other": -1,
                    }
                ]
            )
        return self._json(
            {
                "relationship_string": relationship,
                "distance_common_origin": -1,
                "distance_common_other": -1,
            }
        )

    def _relationship(self, first: str, second: str) -> str:
        if first == second:
            return "Self"
        pair = {first, second}
        family = self.objects.get("family", {}).get("h_family_1", {})
        parents = {family.get("father_handle"), family.get("mother_handle")}
        children = {
            ref.get("ref") for ref in family.get("child_ref_list") or []
        }
        if pair == {family.get("father_handle"), family.get("mother_handle")}:
            return "wife"
        if first in parents and second in children:
            return "Parent"
        if second in parents and first in children:
            return "Child"
        if first in children and second in children:
            return "Sibling"
        return "Related"

    def _timeline(
        self, path: str, request: httpx.Request
    ) -> httpx.Response:
        parts = [part for part in path.split("/") if part]
        if len(parts) < 4:
            return self._json({"message": "Not found"}, status=404)
        handle = unquote(parts[2])
        person = self.objects.get("person", {}).get(handle)
        if person is None:
            return self._json({"message": "Not found"}, status=404)
        params = request.url.params
        event_types = {
            item.strip().casefold()
            for item in params.get("events", "").split(",")
            if item.strip()
        }
        event_classes = {
            item.strip().casefold()
            for item in params.get("event_classes", "").split(",")
            if item.strip()
        }
        date_spec = params.get("dates", "")
        discard_empty = params.get("discard_empty", "true").lower() == "true"
        ancestors = _positive_int(params.get("ancestors"), 1)
        offspring = _positive_int(params.get("offspring"), 1)
        events: list[dict[str, Any]] = []
        seen: set[str] = set()

        def add_event_ref(ref: Any) -> None:
            if not isinstance(ref, dict):
                return
            event = self.objects.get("event", {}).get(ref.get("ref", ""))
            if event and event.get("handle") not in seen:
                seen.add(str(event.get("handle")))
                events.append(event)

        def add_person_events(person_handle: str) -> None:
            relative = self.objects.get("person", {}).get(person_handle) or {}
            for ref in relative.get("event_ref_list") or []:
                add_event_ref(ref)

        def add_family_events(family_handle: str) -> None:
            family = self.objects.get("family", {}).get(family_handle) or {}
            for ref in family.get("event_ref_list") or []:
                add_event_ref(ref)

        for ref in person.get("event_ref_list") or []:
            add_event_ref(ref)
        for family_handle in person.get("family_list") or []:
            add_family_events(family_handle)
        if ancestors:
            for family_handle in person.get("parent_family_list") or []:
                family = (
                    self.objects.get("family", {}).get(family_handle) or {}
                )
                add_family_events(family_handle)
                for parent_key in ("father_handle", "mother_handle"):
                    parent_handle = family.get(parent_key)
                    if isinstance(parent_handle, str):
                        add_person_events(parent_handle)
        if offspring:
            for family_handle in person.get("family_list") or []:
                family = (
                    self.objects.get("family", {}).get(family_handle) or {}
                )
                for ref in family.get("child_ref_list") or []:
                    if isinstance(ref, dict) and isinstance(
                        ref.get("ref"), str
                    ):
                        add_person_events(ref["ref"])
        items: list[dict[str, Any]] = []
        for event in events:
            event_type = str(event.get("type") or "")
            if event_types and event_type.casefold() not in event_types:
                continue
            if event_classes and not _event_in_classes(
                event_type, event_classes
            ):
                continue
            if discard_empty and not _date_text(event.get("date")):
                continue
            if date_spec and not _event_in_date_range(
                event.get("date"), date_spec
            ):
                continue
            items.append(self._timeline_item(event))
        total = len(items)
        page = _positive_int(params.get("page"), 1)
        pagesize = _positive_int(params.get("pagesize"), 50)
        start = (page - 1) * pagesize
        return self._json(
            items[start : start + pagesize],
            headers={"X-Total-Count": str(total)},
        )

    def _timeline_item(self, event: dict[str, Any]) -> dict[str, Any]:
        place = self.objects.get("place", {}).get(event.get("place", ""))
        place_name = ""
        if isinstance(place, dict):
            name = place.get("name")
            if isinstance(name, dict):
                place_name = str(name.get("value") or "")
            elif isinstance(name, str):
                place_name = name
        return {
            "handle": event.get("handle"),
            "gramps_id": event.get("gramps_id"),
            "type": event.get("type"),
            "date": _date_text(event.get("date")),
            "place": place_name,
            "description": event.get("description") or "",
        }

    # -- export -----------------------------------------------------------

    def _export(self, path: str, request: httpx.Request) -> httpx.Response:
        match = re.fullmatch(r"/api/exporters/([a-z0-9]+)/file", path)
        if not match:
            return self._not_implemented("GET", path)
        extension = match.group(1)
        if extension != "ged":
            return self._not_implemented("GET", path)
        params = {key: value for key, value in request.url.params.items()}
        self.export_requests.append(params)
        content = self._gedcom(params)
        return httpx.Response(
            200,
            text=content,
            headers={"Content-Type": "text/plain; charset=utf-8"},
        )

    def _gedcom(self, params: dict[str, str]) -> str:
        exclude_private = params.get("private", "true").lower() == "true"
        living_mode = params.get("living", "ExcludeAll")
        include_living = living_mode != "ExcludeAll"
        excluded_sources = {
            handle
            for handle, record in self.objects.get("source", {}).items()
            if exclude_private and record.get("private") is True
        }
        excluded_places = {
            handle
            for handle, record in self.objects.get("place", {}).items()
            if exclude_private and record.get("private") is True
        }
        excluded_citations = {
            handle
            for handle, record in self.objects.get("citation", {}).items()
            if (
                exclude_private
                and (
                    record.get("private") is True
                    or record.get("source_handle") in excluded_sources
                )
            )
        }
        lines = [
            "0 HEAD",
            "1 SOUR Evaluation Fixture",
            "1 GEDC",
            "2 VERS 5.5.1",
            "2 FORM LINEAGE-LINKED",
            "1 CHAR UTF-8",
        ]
        for source_handle, source in self.objects.get("source", {}).items():
            if source_handle in excluded_sources:
                continue
            lines.append(f"0 @{source.get('gramps_id')}@ SOUR")
            if source.get("title"):
                lines.append(f"1 TITL {source['title']}")
            if source.get("author"):
                lines.append(f"1 AUTH {source['author']}")
            if source.get("pubinfo"):
                lines.append(f"1 PUBL {source['pubinfo']}")
        for note in self.objects.get("note", {}).values():
            if exclude_private and note.get("private") is True:
                continue
            text = note.get("text")
            value = text.get("string") if isinstance(text, dict) else text
            lines.append(f"0 @{note.get('gramps_id')}@ NOTE {value or ''}")
        for person in self.objects.get("person", {}).values():
            handle = str(person.get("handle"))
            living = self.living.get(handle, False)
            if exclude_private and person.get("private") is True:
                continue
            if living and not include_living:
                continue
            name = person.get("primary_name") or {}
            first = str(name.get("first_name") or "")
            surnames = " ".join(
                str(item.get("surname") or "")
                for item in name.get("surname_list") or []
                if isinstance(item, dict)
            )
            if living and living_mode == "LastNameOnly":
                first = ""
            if living and living_mode == "ReplaceCompleteName":
                first, surnames = "Living", ""
            lines.append(f"0 @{person.get('gramps_id')}@ INDI")
            lines.append(f"1 NAME {first} /{surnames}/".rstrip())
            if living and living_mode == "FullNameOnly":
                continue
            for ref in person.get("event_ref_list") or []:
                event = self.objects.get("event", {}).get(ref.get("ref", ""))
                if event is None:
                    continue
                if exclude_private and event.get("private") is True:
                    continue
                lines.extend(
                    self._gedcom_event(
                        event,
                        excluded_places=excluded_places,
                        excluded_citations=excluded_citations,
                    )
                )
        for family in self.objects.get("family", {}).values():
            if exclude_private and family.get("private") is True:
                continue
            father = self.objects.get("person", {}).get(
                family.get("father_handle", "")
            )
            mother = self.objects.get("person", {}).get(
                family.get("mother_handle", "")
            )
            if father is None and mother is None:
                continue
            lines.append(f"0 @{family.get('gramps_id')}@ FAM")
            if father is not None:
                lines.append(f"1 HUSB @{father.get('gramps_id')}@")
            if mother is not None:
                lines.append(f"1 WIFE @{mother.get('gramps_id')}@")
            for ref in family.get("child_ref_list") or []:
                child = self.objects.get("person", {}).get(ref.get("ref", ""))
                if child is None:
                    continue
                if self.living.get(str(child.get("handle")), False) and not include_living:
                    continue
                lines.append(f"1 CHIL @{child.get('gramps_id')}@")
            for ref in family.get("event_ref_list") or []:
                event = self.objects.get("event", {}).get(ref.get("ref", ""))
                if event is None:
                    continue
                if exclude_private and event.get("private") is True:
                    continue
                lines.extend(
                    self._gedcom_event(
                        event,
                        level=1,
                        excluded_places=excluded_places,
                        excluded_citations=excluded_citations,
                    )
                )
        lines.append("0 TRLR")
        return "\n".join(lines) + "\n"

    def _gedcom_event(
        self,
        event: dict[str, Any],
        *,
        level: int = 1,
        excluded_places: set[str] | None = None,
        excluded_citations: set[str] | None = None,
    ) -> list[str]:
        event_type = str(event.get("type") or "Event")
        tag = {
            "birth": "BIRT",
            "death": "DEAT",
            "marriage": "MARR",
        }.get(event_type.casefold(), "EVEN")
        lines = [f"{level} {tag}"]
        if tag == "EVEN":
            lines.append(f"{level + 1} TYPE {event_type}")
        date_text = _date_text(event.get("date"))
        if date_text:
            lines.append(f"{level + 1} DATE {date_text}")
        place_handle = event.get("place", "")
        place = self.objects.get("place", {}).get(place_handle)
        if isinstance(place, dict) and place_handle not in (
            excluded_places or set()
        ):
            name = place.get("name")
            value = name.get("value") if isinstance(name, dict) else name
            if value:
                lines.append(f"{level + 1} PLAC {value}")
        for citation_handle in event.get("citation_list") or []:
            if citation_handle in (excluded_citations or set()):
                continue
            citation = self.objects.get("citation", {}).get(citation_handle)
            if not citation:
                continue
            source = self.objects.get("source", {}).get(
                citation.get("source_handle", "")
            )
            if not source:
                continue
            lines.append(f"{level + 1} SOUR @{source.get('gramps_id')}@")
            if citation.get("page"):
                lines.append(f"{level + 2} PAGE {citation['page']}")
        return lines

    # -- write endpoints --------------------------------------------------

    def _create(
        self, object_type: str, request: httpx.Request
    ) -> httpx.Response:
        payload = self._request_json(request)
        self._counter += 1
        handle = str(payload.get("handle") or f"h_{object_type}_{self._counter}")
        while handle in self.objects.get(object_type, {}):
            self._counter += 1
            handle = f"h_{object_type}_{self._counter}"
        payload["handle"] = handle
        payload.setdefault("_class", CLASS_NAMES[object_type])
        payload.setdefault("gramps_id", self._next_gramps_id(object_type))
        self.objects.setdefault(object_type, {})[handle] = deepcopy(payload)
        self.mutations.append(
            {
                "method": "POST",
                "object_type": object_type,
                "handle": handle,
                "payload": deepcopy(payload),
            }
        )
        return self._json([{"new": deepcopy(payload), "old": None}])

    def _update(
        self, object_type: str, handle: str, request: httpx.Request
    ) -> httpx.Response:
        existing = self.objects.get(object_type, {}).get(handle)
        if existing is None:
            return self._json({"message": "Not found"}, status=404)
        payload = self._request_json(request)
        # Gramps Web PUT replaces the object.  The MCP server has already
        # merged fields when merge=true; merge=false sends only the new
        # object, so deep-merging here would incorrectly preserve old fields.
        updated = deepcopy(payload)
        updated["handle"] = handle
        updated.setdefault("_class", CLASS_NAMES[object_type])
        if existing.get("gramps_id") is not None:
            updated.setdefault("gramps_id", existing["gramps_id"])
        self.objects[object_type][handle] = deepcopy(updated)
        self.mutations.append(
            {
                "method": "PUT",
                "object_type": object_type,
                "handle": handle,
                "payload": deepcopy(updated),
            }
        )
        return self._json(
            [{"new": deepcopy(updated), "old": deepcopy(existing)}],
            headers={"ETag": f'"{object_type}-{handle}-v2"'},
        )

    def _delete(self, object_type: str, handle: str) -> httpx.Response:
        existing = self.objects.get(object_type, {}).pop(handle, None)
        if existing is None:
            return self._json({"message": "Not found"}, status=404)
        self.mutations.append(
            {
                "method": "DELETE",
                "object_type": object_type,
                "handle": handle,
                "payload": deepcopy(existing),
            }
        )
        return self._json([{"old": deepcopy(existing), "new": None}])

    def _next_gramps_id(self, object_type: str) -> str:
        prefix = {
            "person": "I",
            "family": "F",
            "event": "E",
            "place": "P",
            "source": "S",
            "citation": "C",
            "note": "N",
            "media": "M",
            "repository": "R",
            "tag": "T",
        }.get(object_type, "X")
        existing = {
            str(record.get("gramps_id"))
            for record in self.objects.get(object_type, {}).values()
        }
        index = 1
        while f"{prefix}{index}" in existing:
            index += 1
        return f"{prefix}{index}"

    # -- helpers ----------------------------------------------------------

    def _request_json(self, request: httpx.Request) -> dict[str, Any]:
        try:
            payload = json.loads(request.content or b"{}")
        except ValueError as exc:
            raise ValueError("Invalid JSON body") from exc
        if not isinstance(payload, dict):
            raise ValueError("JSON body must be an object")
        return payload

    def _json(
        self,
        payload: Any,
        *,
        status: int = 200,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        return httpx.Response(status, json=payload, headers=headers)

    def _not_implemented(self, method: str, path: str) -> httpx.Response:
        return self._json(
            {
                "message": (
                    f"Fake backend does not implement {method} {path}. "
                    "Recapture the fixture or add the endpoint."
                )
            },
            status=501,
        )


def _event_in_classes(event_type: str, classes: set[str]) -> bool:
    folded = event_type.casefold()
    if folded in classes:
        return True
    vital = {
        "birth",
        "death",
        "marriage",
        "divorce",
        "annulment",
        "baptism",
        "burial",
        "christening",
        "cremation",
    }
    family = {"marriage", "divorce", "annulment", "engagement"}
    if "vital" in classes and folded in vital:
        return True
    if "family" in classes and folded in family:
        return True
    return False


def _date_tuple(value: Any) -> tuple[int, int, int] | None:
    if not isinstance(value, dict):
        return None
    dateval = value.get("dateval")
    if (
        isinstance(dateval, list)
        and len(dateval) >= 3
        and all(isinstance(part, int) for part in dateval[:3])
    ):
        day, month, year = dateval[:3]
        return year, month, day
    text = value.get("text")
    if isinstance(text, str):
        parts = text.replace("-", "/").split("/")
        if len(parts) == 3 and all(part.isdigit() for part in parts):
            year, month, day = (int(part) for part in parts)
            return year, month, day
    return None


def _range_bound(raw: str, *, end: bool) -> tuple[int, int, int]:
    parts = [int(part) for part in raw.split("/") if part.isdigit()]
    year = parts[0] if parts else 1
    month = parts[1] if len(parts) > 1 else (12 if end else 1)
    day = parts[2] if len(parts) > 2 else (31 if end else 1)
    return year, month, day


def _event_in_date_range(value: Any, spec: str) -> bool:
    current = _date_tuple(value)
    if current is None:
        return False
    spec = spec.strip()
    if spec.startswith("-"):
        return current <= _range_bound(spec[1:], end=True)
    if spec.endswith("-"):
        return current >= _range_bound(spec[:-1], end=False)
    if "-" in spec:
        start_raw, end_raw = spec.split("-", 1)
        return _range_bound(start_raw, end=False) <= current <= _range_bound(
            end_raw, end=True
        )
    return current[0] == _range_bound(spec, end=False)[0]


def _positive_int(raw: str | None, default: int) -> int:
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value >= 1 else default
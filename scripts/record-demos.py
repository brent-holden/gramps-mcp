#!/usr/bin/env python3
"""Record deterministic terminal demos against the synthetic fake backend.

The seven scenarios (install, search, evidence, privacy mode, dry-run
writes, undo, and GEDCOM diff) run the real MCP server in-process with
``evals.fake_backend.FakeGrampsWeb``.  No network, Gramps Web instance, or
real family-tree data is involved.

Regenerate the committed assets with::

    python scripts/record-demos.py

Verify that the committed casts/SVGs are current, parseable, and free of
secret/private markers with::

    python scripts/record-demos.py --check

Casts are asciinema v2 JSON.  SVGs are rendered locally by this script so
regeneration does not require asciinema or any network access.

Ambient ``GRAMPS_*``/``GRAMPS_MCP_*`` settings are scrubbed before any
``gramps_mcp`` import, and each scenario runs under a complete synthetic
environment, so the caller's Gramps configuration cannot change the output.
"""

from __future__ import annotations

import argparse
import asyncio
import itertools
import json
import logging
import os
import re
import secrets
import sys
import tempfile
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Sequence
from unittest.mock import patch
from xml.etree import ElementTree as ET

REPO_ROOT = Path(__file__).resolve().parent.parent
for _path in (REPO_ROOT, REPO_ROOT / "src"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

def _bootstrap_environment() -> tuple[Any, dict[str, str]]:
    """Scrub ambient Gramps configuration before importing server code.

    ``gramps_mcp.server`` builds a module-level server at import time, so
    per-user/HTTP/privacy settings from the caller's shell can otherwise
    crash or alter the demo harness before ``_environment`` runs.  The
    caller's environment is restored after imports; generation is isolated
    separately by ``_environment``.
    """

    saved = os.environ.copy()
    for key in list(os.environ):
        if key.startswith(("GRAMPS_", "GRAMPS_MCP_")):
            os.environ.pop(key, None)
    os.environ.pop("CLAUDECODE", None)

    sandbox = tempfile.TemporaryDirectory(prefix="gramps-mcp-demos-bootstrap-")
    root = Path(sandbox.name)
    os.environ["HOME"] = str(root)
    os.environ["USERPROFILE"] = str(root)
    os.environ["XDG_CONFIG_HOME"] = str(root / ".config")
    os.environ["XDG_DATA_HOME"] = str(root / ".local" / "share")
    os.environ["XDG_STATE_HOME"] = str(root / ".local" / "state")
    os.environ["GRAMPS_MCP_NON_SERVING"] = "1"
    os.environ["GRAMPS_MCP_CONFIG"] = str(root / "missing.env")
    os.environ["GRAMPS_MCP_PROFILES_FILE"] = str(root / "missing-profiles.json")
    return sandbox, saved


_BOOTSTRAP_SANDBOX, _BOOTSTRAP_ENV = _bootstrap_environment()

import httpx  # noqa: E402
from mcp import Client  # noqa: E402

import gramps_mcp.doctor as doctor_module  # noqa: E402
import gramps_mcp.server as server_module  # noqa: E402
from gramps_mcp import __version__  # noqa: E402
from gramps_mcp.client import GrampsClient  # noqa: E402
from gramps_mcp.server import build_server  # noqa: E402
from evals.fake_backend import FakeGrampsWeb  # noqa: E402

# Imports are complete; do not leak the bootstrap scrub into the caller.
os.environ.clear()
os.environ.update(_BOOTSTRAP_ENV)

DEMOS_DIR = REPO_ROOT / "demos"
CAST_TIMESTAMP = 1767225600  # 2026-01-01T00:00:00Z
FIXED_INSTANT = "2026-01-01T12:00:00+00:00"
DEMO_API_URL = "https://gramps.example.com"
DEMO_ACTOR = "demo"
CAST_WIDTH = 100
CAST_HEIGHT = 30

SCENARIOS = (
    "install",
    "search",
    "evidence",
    "privacy-mode",
    "dry-run-writes",
    "undo",
    "gedcom-diff",
)

# High-signal markers that must never appear in committed demo assets.
SECRET_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{22,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
    re.compile(r"(?i)\bpassword\s*[:=]\s*\S+"),
    re.compile(r"(?i)\bauthorization:\s*\S+"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._-]{12,}"),
)
PRIVATE_MARKERS = (
    "SecretPrivateEvent",
    "SecretPrivateLivingEvent",
    "Living /Person/",
    '"first_name": "Living"',
    "Living Person",
)
HOST_MARKERS = (
    "/home/",
    "localhost",
    "127.0.0.1",
    "gramps.test",
)

ISO_TIMESTAMP = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?"
)


class DemoError(RuntimeError):
    """Raised when a demo cannot be generated or validated."""


@dataclass(frozen=True)
class Step:
    """One command and the output it prints."""

    command: str
    output: str = ""


class DemoFakeGrampsWeb(FakeGrampsWeb):
    """Fake backend with the tested Gramps Web version advertised."""

    def _route(
        self, method: str, path: str, request: httpx.Request
    ) -> httpx.Response:
        if path == "/api/metadata/" and method == "GET":
            counts = {
                object_type: len(records)
                for object_type, records in self.objects.items()
            }
            return self._json(
                {
                    "database": {"name": "demo-tree"},
                    "object_counts": counts,
                    "gramps": {"version": "6.0.8"},
                    "gramps_webapi": {"version": "3.27.2"},
                    "default_person": None,
                }
            )
        return super()._route(method, path, request)


def _json(payload: Any) -> str:
    return json.dumps(payload, indent=2, ensure_ascii=False)


def _terminal(text: str) -> str:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if not normalized.endswith("\n"):
        normalized += "\n"
    return normalized.replace("\n", "\r\n")


def _tool_command(name: str, arguments: dict[str, Any]) -> str:
    return f"mcp call {name} '{json.dumps(arguments, separators=(',', ':'))}'"


def _name(record: dict[str, Any]) -> str:
    primary = record.get("primary_name") or {}
    surnames = " ".join(
        str(item.get("surname") or "")
        for item in primary.get("surname_list") or []
        if isinstance(item, dict)
    )
    return f"{primary.get('first_name', '')} {surnames}".strip()


def _normalize_dynamic(text: str) -> str:
    """Remove run-specific timestamps from rendered output."""

    return ISO_TIMESTAMP.sub(FIXED_INSTANT, text)


@contextmanager
def _environment(root: Path, *, writes: bool, privacy: str = "off",
                 living: str = "exclude_all", toolsets: str = "all") -> Iterator[None]:
    home = root / "home"
    config = root / "config"
    data = root / "data"
    state = root / "state"
    for directory in (
        home,
        config,
        data,
        state,
        root / "reviews",
        root / "diffs",
        root / "imports",
        root / "journal",
    ):
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    overrides = {
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(config),
        "XDG_DATA_HOME": str(data),
        "XDG_STATE_HOME": str(state),
        "GRAMPS_MCP_CONFIG": str(root / "missing.env"),
        "GRAMPS_MCP_PROFILES_FILE": str(root / "missing-profiles.json"),
        "GRAMPS_API_URL": DEMO_API_URL,
        "GRAMPS_USERNAME": "demo-user",
        "GRAMPS_PASSWORD": "demo-password",
        "GRAMPS_MCP_ENABLE_WRITES": "true" if writes else "false",
        "GRAMPS_MCP_ENABLE_ADMIN": "false",
        "GRAMPS_MCP_TOOLSETS": toolsets,
        "GRAMPS_MCP_REVIEW_DIR": str(root / "reviews"),
        "GRAMPS_MCP_REVIEW_ACTOR": DEMO_ACTOR,
        "GRAMPS_MCP_DIFF_DIR": str(root / "diffs"),
        "GRAMPS_MCP_DIFF_ACTOR": DEMO_ACTOR,
        "GRAMPS_MCP_IMPORT_ROOT": str(root / "imports"),
        "GRAMPS_MCP_JOURNAL_DIR": str(root / "journal"),
        "GRAMPS_MCP_WRITE_JOURNAL": "true",
        "GRAMPS_MCP_WRITE_AUTO_BACKUP": "off",
        "GRAMPS_MCP_DATA_DIR": str(data),
        "GRAMPS_MCP_CACHE_TTL": "0",
        "GRAMPS_MCP_MONITOR_POLL_INTERVAL": "0",
        "GRAMPS_MCP_OTEL_ENABLED": "false",
        "GRAMPS_MCP_LOG_LEVEL": "WARNING",
        "GRAMPS_MCP_PRIVACY_MODE": privacy,
        "GRAMPS_MCP_PRIVACY_LIVING": living,
        "GRAMPS_MCP_NON_SERVING": "1",
    }
    # Snapshot the whole environment: every GRAMPS_* / GRAMPS_MCP_*
    # setting is removed, not just a fixed allowlist, so ambient diff,
    # privacy, identity, auth, and profile settings cannot affect output.
    saved = os.environ.copy()
    for key in list(os.environ):
        if key.startswith(("GRAMPS_", "GRAMPS_MCP_")):
            os.environ.pop(key, None)
    os.environ.pop("CLAUDECODE", None)
    os.environ.update(overrides)
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved)


@contextmanager
def _deterministic_ids() -> Iterator[None]:
    """Make all opaque IDs stable for the duration of one recording."""

    hex_counter = itertools.count(1)
    uuid_counter = itertools.count(1)

    def token_hex(nbytes: int = 32) -> str:
        value = next(hex_counter)
        return f"{value:0{nbytes * 2}x}"[-nbytes * 2 :]

    def fake_uuid4() -> uuid.UUID:
        return uuid.UUID(int=next(uuid_counter))

    with patch.object(secrets, "token_hex", token_hex), patch.object(
        uuid, "uuid4", fake_uuid4
    ):
        yield


@contextmanager
def _fixed_clock() -> Iterator[None]:
    """Freeze timestamps in the modules that stamp demo-visible records."""

    real_datetime = datetime

    class FrozenDateTime(real_datetime):  # type: ignore[misc, valid-type]
        @classmethod
        def now(cls, tz: Any = None) -> Any:
            fixed = real_datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
            if tz is None:
                return fixed.replace(tzinfo=None)
            return fixed.astimezone(tz)

        @classmethod
        def utcnow(cls) -> Any:
            return real_datetime(2026, 1, 1, 12, 0, 0)

    module_names = (
        "gramps_mcp.audit",
        "gramps_mcp.diff",
        "gramps_mcp.diff_store",
        "gramps_mcp.diff_tools",
        "gramps_mcp.evidence",
        "gramps_mcp.privacy",
        "gramps_mcp.privacy_mode",
        "gramps_mcp.research_assistant",
        "gramps_mcp.review",
        "gramps_mcp.review_store",
        "gramps_mcp.server",
        "gramps_mcp.write_journal",
        "gramps_mcp.write_safety",
    )
    patches = []
    for name in module_names:
        module = sys.modules.get(name)
        if module is not None and getattr(module, "datetime", None) is real_datetime:
            patches.append(patch.object(module, "datetime", FrozenDateTime))
    for item in patches:
        item.start()
    try:
        yield
    finally:
        for item in reversed(patches):
            item.stop()


async def _call(client: Client, name: str, arguments: dict[str, Any]) -> Any:
    result = await client.call_tool(name, arguments)
    if result.is_error:
        text = ""
        for block in getattr(result, "content", []) or []:
            text = getattr(block, "text", "") or text
        raise DemoError(f"{name} failed: {text or 'tool error'}")
    return result.structured_content


async def _client_for(
    fake: FakeGrampsWeb, *, writes: bool
) -> Any:
    real_client = GrampsClient

    def factory(settings: Any, transport: Any = None) -> GrampsClient:
        return real_client(
            settings, transport=httpx.MockTransport(fake.handler)
        )

    server = build_server(enable_writes=writes, toolsets=frozenset({"all"}))
    patcher = patch.object(server_module, "GrampsClient", factory)
    patcher.start()
    client_context = Client(server)
    client = await client_context.__aenter__()
    return client, client_context, patcher


async def _close_client(client_context: Any, patcher: Any) -> None:
    try:
        await client_context.__aexit__(None, None, None)
    finally:
        patcher.stop()


# -- scenario projections -------------------------------------------------


def _search_projection(payload: dict[str, Any]) -> dict[str, Any]:
    items = []
    for item in payload.get("items", []):
        items.append(
            {
                "handle": item.get("handle"),
                "gramps_id": item.get("gramps_id"),
                "name": _name(item),
                "object_type": item.get("object_type"),
            }
        )
    return {
        "query": payload.get("query"),
        "page": payload.get("page"),
        "pagesize": payload.get("pagesize"),
        "count": payload.get("count"),
        "total": payload.get("total"),
        "items": items,
    }


def _evidence_projection(payload: dict[str, Any]) -> dict[str, Any]:
    wanted = {"event:h_event_5", "event:h_event_6", "event:h_event_7"}
    facts = []
    for fact in payload.get("facts", []):
        if fact.get("fact_key") not in wanted:
            continue
        citations = []
        for citation in fact.get("citations", []):
            source = citation.get("source") or {}
            citations.append(
                {
                    "page": citation.get("page"),
                    "confidence": citation.get("confidence_label"),
                    "source": source.get("title"),
                }
            )
        facts.append(
            {
                "fact_key": fact.get("fact_key"),
                "fact_type": fact.get("fact_type"),
                "value": fact.get("value"),
                "evidence_status": fact.get("evidence_status"),
                "citations": citations,
            }
        )
    sources = [
        {"handle": source.get("handle"), "title": source.get("title")}
        for source in payload.get("sources", [])
    ]
    return {
        "person": payload.get("person"),
        "facts": facts,
        "sources": sources,
        "totals": payload.get("totals"),
    }


def _conflict_projection(payload: dict[str, Any]) -> dict[str, Any]:
    conflicts = []
    for conflict in payload.get("conflicts", []):
        if conflict.get("event_type") != "Birth":
            continue
        assertions = []
        for assertion in conflict.get("assertions", []):
            assertions.append(
                {
                    "fact_key": assertion.get("fact_key"),
                    "value": assertion.get("value"),
                    "source_handles": assertion.get("source_handles"),
                }
            )
        conflicts.append(
            {
                "event_type": conflict.get("event_type"),
                "dimension": conflict.get("dimension"),
                "severity": conflict.get("severity"),
                "fact_keys": conflict.get("fact_keys"),
                "assertions": assertions,
            }
        )
    return {"count": len(conflicts), "conflicts": conflicts}


def _privacy_projection(payload: dict[str, Any]) -> dict[str, Any]:
    privacy = payload.get("privacy") or {}
    keys = (
        "mode",
        "policy",
        "enforced",
        "complete",
        "records_seen",
        "records_redacted",
        "private_references_removed",
        "living_restricted",
        "unknown_living",
    )
    return {
        "handle": payload.get("handle"),
        "gramps_id": payload.get("gramps_id"),
        "primary_name": payload.get("primary_name"),
        "privacy": {key: privacy.get(key) for key in keys},
    }


def _privacy_summary_projection(payload: dict[str, Any]) -> dict[str, Any]:
    keys = (
        "object_type",
        "handle",
        "gramps_id",
        "living",
        "living_known",
        "living_restricted",
        "would_redact",
        "action",
    )
    return {key: payload.get(key) for key in keys}


def _create_projection(payload: dict[str, Any]) -> dict[str, Any]:
    keys = (
        "operation",
        "object_type",
        "handle",
        "gramps_id",
        "change_count",
        "write_batch_id",
        "write_batch_status",
    )
    return {key: payload.get(key) for key in keys}


def _undo_dry_projection(payload: dict[str, Any]) -> dict[str, Any]:
    steps = []
    for step in payload.get("steps", []):
        steps.append(
            {
                "kind": step.get("kind"),
                "object_type": step.get("object_type"),
                "handle": step.get("handle"),
                "ok": step.get("ok"),
            }
        )
    return {
        "batch_id": payload.get("batch_id"),
        "dry_run": payload.get("dry_run"),
        "mode": payload.get("mode"),
        "steps": steps,
        "covers_all_applied": payload.get("covers_all_applied"),
    }


def _undo_done_projection(payload: dict[str, Any]) -> dict[str, Any]:
    steps = []
    for item in payload.get("steps", []):
        step = item.get("step") or {}
        result = item.get("result") or {}
        steps.append(
            {
                "kind": step.get("kind"),
                "result": {
                    "status": result.get("status"),
                    "handle": result.get("handle"),
                },
            }
        )
    return {
        "batch_id": payload.get("batch_id"),
        "status": payload.get("status"),
        "mode": payload.get("mode"),
        "steps": steps,
        "write_batch_id": payload.get("write_batch_id"),
        "write_batch_status": payload.get("write_batch_status"),
    }


def _batch_projection(payload: dict[str, Any]) -> dict[str, Any]:
    batch = payload.get("batch")
    if isinstance(batch, dict):
        payload = batch
    operations = [
        {
            "op": operation.get("op"),
            "object_type": operation.get("object_type"),
            "status": operation.get("status"),
        }
        for operation in payload.get("operations", [])
    ]
    return {
        "id": payload.get("id"),
        "tool": payload.get("tool"),
        "status": payload.get("status"),
        "operations": operations,
    }


def _compare_projection(payload: dict[str, Any]) -> dict[str, Any]:
    source = payload.get("source") or {}
    match = payload.get("match") or {}
    return {
        "session_id": payload.get("session_id"),
        "status": payload.get("status"),
        "source": {
            "filename": source.get("filename"),
            "gedcom_version": source.get("gedcom_version"),
            "record_counts": source.get("record_counts"),
        },
        "stats": payload.get("stats"),
        "match": {
            key: match.get(key)
            for key in (
                "incoming",
                "current",
                "matched",
                "unmatched_incoming",
                "unmatched_current",
                "conflicts",
            )
        },
        "change_count": payload.get("change_count"),
        "conflict_count": payload.get("conflict_count"),
    }


def _diff_session_projection(payload: dict[str, Any]) -> dict[str, Any]:
    changes = [
        {
            "id": change.get("id"),
            "action": change.get("action"),
            "object_type": change.get("object_type"),
            "status": change.get("status"),
            "gramps_id": change.get("gramps_id"),
        }
        for change in payload.get("changes", [])
    ]
    return {
        "session_id": (payload.get("session") or {}).get("id"),
        "page": payload.get("page"),
        "pagesize": payload.get("pagesize"),
        "total": payload.get("total"),
        "changes": changes,
    }


def _diff_change_projection(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": payload.get("id"),
        "action": payload.get("action"),
        "object_type": payload.get("object_type"),
        "status": payload.get("status"),
        "payload": payload.get("payload"),
        "dependencies": payload.get("dependencies"),
    }


def _apply_projection(payload: dict[str, Any]) -> dict[str, Any]:
    plan = payload.get("plan") or {}
    operations = [
        {
            "order": operation.get("order"),
            "op": operation.get("op"),
            "object_type": operation.get("object_type"),
            "handle": operation.get("handle"),
            "status": operation.get("status"),
        }
        for operation in plan.get("operations", [])
    ]
    return {
        "session_id": payload.get("session_id"),
        "dry_run": payload.get("dry_run"),
        "requires_plan_confirmation": payload.get(
            "requires_plan_confirmation"
        ),
        "plan": {"stats": plan.get("stats"), "operations": operations},
    }


def _doctor_projection(payload: dict[str, Any]) -> dict[str, Any]:
    privacy = payload.get("privacy") or {}
    return {
        "ok": payload.get("ok"),
        "server_version": payload.get("server_version"),
        "api_url": payload.get("api_url"),
        "api_version": payload.get("api_version"),
        "gramps_version": payload.get("gramps_version"),
        "compatible": payload.get("compatible"),
        "writes_enabled": payload.get("writes_enabled"),
        "toolsets": payload.get("toolsets"),
        "tools": payload.get("tools"),
        "privacy": {
            "mode": privacy.get("mode"),
            "policy": privacy.get("policy"),
        },
    }


# -- scenario runners -----------------------------------------------------


async def _run_install(root: Path) -> list[Step]:
    steps = [
        Step("python3.11 -m venv .venv"),
        Step(
            ".venv/bin/python -m pip install -e .",
            f"Successfully installed gramps-web-mcp-{__version__}\n",
        ),
        Step(
            'claude mcp add --scope user gramps -- "$PWD/.venv/bin/gramps-mcp"',
            "Added stdio MCP server gramps\n",
        ),
    ]
    with _environment(root, writes=False, toolsets="essential,research"):
        fake = DemoFakeGrampsWeb()
        real_client = GrampsClient

        def factory(settings: Any, transport: Any = None) -> GrampsClient:
            return real_client(
                settings, transport=httpx.MockTransport(fake.handler)
            )

        with patch.object(doctor_module, "GrampsClient", factory):
            result = await doctor_module._check()
    steps.append(
        Step(
            ".venv/bin/gramps-mcp-doctor",
            _json(_doctor_projection(result)) + "\n",
        )
    )
    return steps


async def _run_search(root: Path) -> list[Step]:
    with _environment(root, writes=False):
        fake = DemoFakeGrampsWeb()
        client, context, patcher = await _client_for(fake, writes=False)
        try:
            arguments = {"query": "Smith", "types": ["person"], "pagesize": 10}
            payload = await _call(client, "gramps_search", arguments)
            output = _json(_search_projection(payload)) + "\n"
        finally:
            await _close_client(context, patcher)
    return [Step(_tool_command("gramps_search", arguments), output)]


async def _run_evidence(root: Path) -> list[Step]:
    steps = []
    with _environment(root, writes=False):
        fake = DemoFakeGrampsWeb()
        client, context, patcher = await _client_for(fake, writes=False)
        try:
            evidence_args = {"handle": "h_person_4"}
            payload = await _call(
                client, "gramps_get_person_evidence", evidence_args
            )
            steps.append(
                Step(
                    _tool_command("gramps_get_person_evidence", evidence_args),
                    _json(_evidence_projection(payload)) + "\n",
                )
            )
            conflict_args = {"handle": "h_person_4"}
            conflicts = await _call(
                client, "gramps_find_evidence_conflicts", conflict_args
            )
            steps.append(
                Step(
                    _tool_command(
                        "gramps_find_evidence_conflicts", conflict_args
                    ),
                    _json(_conflict_projection(conflicts)) + "\n",
                )
            )
        finally:
            await _close_client(context, patcher)
    return steps


async def _run_privacy(root: Path) -> list[Step]:
    steps = []
    with _environment(
        root,
        writes=False,
        privacy="redact",
        living="replace_complete_name",
    ):
        fake = DemoFakeGrampsWeb()
        client, context, patcher = await _client_for(fake, writes=False)
        try:
            get_args = {"object_type": "person", "handle": "h_person_5"}
            payload = await _call(client, "gramps_get", get_args)
            steps.append(
                Step(
                    _tool_command("gramps_get", get_args),
                    _json(_privacy_projection(payload)) + "\n",
                )
            )
            summary_args = {
                "object_type": "person",
                "handle": "h_person_5",
                "policy": {"living": "replace_complete_name"},
            }
            summary = await _call(
                client, "gramps_get_privacy_summary", summary_args
            )
            steps.append(
                Step(
                    _tool_command("gramps_get_privacy_summary", summary_args),
                    _json(_privacy_summary_projection(summary)) + "\n",
                )
            )
        finally:
            await _close_client(context, patcher)
    return steps


async def _run_dry_run_writes(root: Path) -> list[Step]:
    steps = []
    with _environment(root, writes=True):
        fake = DemoFakeGrampsWeb()
        client, context, patcher = await _client_for(fake, writes=True)
        try:
            create_args = {
                "data": {"text": {"string": "Draft research note"}},
                "dry_run": True,
            }
            created = await _call(client, "gramps_create_note", create_args)
            steps.append(
                Step(
                    _tool_command("gramps_create_note", create_args),
                    _json(created) + "\n",
                )
            )
            update_args = {
                "handle": "h_note_1",
                "data": {"text": {"string": "Evidence note (reviewed)"}},
                "dry_run": True,
            }
            updated = await _call(client, "gramps_update_note", update_args)
            steps.append(
                Step(
                    _tool_command("gramps_update_note", update_args),
                    _json(updated) + "\n",
                )
            )
            get_args = {"object_type": "note", "handle": "h_note_1"}
            unchanged = await _call(client, "gramps_get", get_args)
            steps.append(
                Step(
                    _tool_command("gramps_get", get_args),
                    _json(
                        {
                            "handle": unchanged.get("handle"),
                            "gramps_id": unchanged.get("gramps_id"),
                            "text": unchanged.get("text"),
                        }
                    )
                    + "\n",
                )
            )
        finally:
            await _close_client(context, patcher)
    return steps


async def _run_undo(root: Path) -> list[Step]:
    steps = []
    with _environment(root, writes=True):
        fake = DemoFakeGrampsWeb()
        client, context, patcher = await _client_for(fake, writes=True)
        try:
            create_args = {"data": {"text": {"string": "Temporary note"}}}
            created = await _call(client, "gramps_create_note", create_args)
            batch_id = created["write_batch_id"]
            steps.append(
                Step(
                    _tool_command("gramps_create_note", create_args),
                    _json(_create_projection(created)) + "\n",
                )
            )
            dry_args = {
                "batch_id": batch_id,
                "dry_run": True,
                "force": True,
            }
            preview = await _call(client, "gramps_undo_write_batch", dry_args)
            steps.append(
                Step(
                    _tool_command("gramps_undo_write_batch", dry_args),
                    _json(_undo_dry_projection(preview)) + "\n",
                )
            )
            undo_args = {
                "batch_id": batch_id,
                "dry_run": False,
                "confirm": True,
                "force": True,
            }
            undone = await _call(client, "gramps_undo_write_batch", undo_args)
            steps.append(
                Step(
                    _tool_command("gramps_undo_write_batch", undo_args),
                    _json(_undo_done_projection(undone)) + "\n",
                )
            )
            batch_args = {"batch_id": batch_id}
            batch = await _call(client, "gramps_get_write_batch", batch_args)
            steps.append(
                Step(
                    _tool_command("gramps_get_write_batch", batch_args),
                    _json(_batch_projection(batch)) + "\n",
                )
            )
        finally:
            await _close_client(context, patcher)
    return steps


async def _run_gedcom_diff(root: Path) -> list[Step]:
    steps = []
    gedcom = (
        "0 HEAD\n"
        "1 SOUR Demo\n"
        "1 GEDC\n"
        "2 VERS 5.5.1\n"
        "1 CHAR UTF-8\n"
        "0 @I0001@ INDI\n"
        "1 NAME John /Smith/\n"
        "1 SEX M\n"
        "1 BIRT\n"
        "2 DATE 1 JAN 1900\n"
        "2 PLAC Boston\n"
        "0 @I0009@ INDI\n"
        "1 NAME New /Person/\n"
        "1 SEX F\n"
        "1 BIRT\n"
        "2 DATE 4 APR 1950\n"
        "0 TRLR\n"
    )
    (root / "imports").mkdir(parents=True, exist_ok=True, mode=0o700)
    (root / "imports" / "demo.ged").write_text(gedcom, encoding="utf-8")
    with _environment(root, writes=True):
        fake = DemoFakeGrampsWeb()
        client, context, patcher = await _client_for(fake, writes=True)
        try:
            compare_args = {"file_path": "demo.ged"}
            compared = await _call(
                client, "gramps_compare_gedcom", compare_args
            )
            session_id = compared["session_id"]
            steps.append(
                Step(
                    _tool_command("gramps_compare_gedcom", compare_args),
                    _json(_compare_projection(compared)) + "\n",
                )
            )
            session_args = {"session_id": session_id, "pagesize": 10}
            session = await _call(
                client, "gramps_get_diff_session", session_args
            )
            steps.append(
                Step(
                    _tool_command("gramps_get_diff_session", session_args),
                    _json(_diff_session_projection(session)) + "\n",
                )
            )
            add_change = next(
                change
                for change in session.get("changes", [])
                if change.get("action") == "add"
                and change.get("object_type") == "person"
            )
            change_args = {
                "session_id": session_id,
                "change_id": add_change["id"],
            }
            change = await _call(
                client, "gramps_get_diff_change", change_args
            )
            steps.append(
                Step(
                    _tool_command("gramps_get_diff_change", change_args),
                    _json(_diff_change_projection(change)) + "\n",
                )
            )
            apply_args = {"session_id": session_id, "dry_run": True}
            applied = await _call(client, "gramps_apply_diff", apply_args)
            steps.append(
                Step(
                    _tool_command("gramps_apply_diff", apply_args),
                    _json(_apply_projection(applied)) + "\n",
                )
            )
        finally:
            await _close_client(context, patcher)
    return steps


RUNNERS = {
    "install": _run_install,
    "search": _run_search,
    "evidence": _run_evidence,
    "privacy-mode": _run_privacy,
    "dry-run-writes": _run_dry_run_writes,
    "undo": _run_undo,
    "gedcom-diff": _run_gedcom_diff,
}


# -- rendering ------------------------------------------------------------


def _cast_text(steps: Sequence[Step]) -> str:
    header = {
        "version": 2,
        "width": CAST_WIDTH,
        "height": CAST_HEIGHT,
        "timestamp": CAST_TIMESTAMP,
        "env": {"SHELL": "/bin/bash", "TERM": "xterm-256color"},
    }
    lines = [json.dumps(header, separators=(",", ":"))]
    clock = 0.0
    for step in steps:
        command_lines = step.command.splitlines() or [""]
        for index, line in enumerate(command_lines):
            prompt = "$ " if index == 0 else "> "
            lines.append(
                json.dumps(
                    [round(clock, 3), "o", prompt + line + "\r\n"],
                    separators=(",", ":"),
                )
            )
            clock += 0.05
        clock += 0.25
        if step.output:
            for line in _terminal(_normalize_dynamic(step.output)).split("\r\n")[:-1]:
                lines.append(
                    json.dumps(
                        [round(clock, 3), "o", line + "\r\n"],
                        separators=(",", ":"),
                    )
                )
                clock += 0.02
        clock += 0.45
    return "\n".join(lines) + "\n"


def _svg_escape(text: str) -> str:
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _svg_text(cast: str, title: str) -> str:
    events = []
    for line in cast.splitlines()[1:]:
        if not line.strip():
            continue
        event = json.loads(line)
        if len(event) >= 3 and event[1] == "o":
            events.append(str(event[2]))
    text = "".join(events).replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()

    font_size = 13
    line_height = 19
    padding_x = 18
    padding_y = 16
    title_height = 34
    longest = max((len(line) for line in lines), default=40)
    width = max(720, min(1100, int(longest * 7.8) + padding_x * 2))
    height = title_height + padding_y * 2 + max(1, len(lines)) * line_height

    parts = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" '
        f'height="{height}" viewBox="0 0 {width} {height}" role="img" '
        f'aria-labelledby="title desc">',
        f"<title id=\"title\">{_svg_escape(title)}</title>",
        "<desc id=\"desc\">Deterministic terminal demo recorded against "
        "the synthetic Gramps MCP fake backend.</desc>",
        f'<rect width="{width}" height="{height}" rx="10" fill="#0d1117"/>',
        f'<rect width="{width}" height="{title_height}" rx="10" '
        'fill="#161b22"/>',
        f'<rect y="{title_height - 8}" width="{width}" height="8" '
        'fill="#161b22"/>',
        '<circle cx="20" cy="17" r="6" fill="#ff5f56"/>',
        '<circle cx="40" cy="17" r="6" fill="#ffbd2e"/>',
        '<circle cx="60" cy="17" r="6" fill="#27c93f"/>',
        f'<text x="{width / 2}" y="22" fill="#8b949e" '
        f'font-family="sans-serif" font-size="12" text-anchor="middle">'
        f"{_svg_escape(title)}</text>",
        f'<g font-family="\'DejaVu Sans Mono\', \'Liberation Mono\', '
        f'monospace" font-size="{font_size}" fill="#c9d1d9">',
    ]
    y = title_height + padding_y + font_size
    for line in lines:
        if line.startswith("$ "):
            parts.append(
                f'<text x="{padding_x}" y="{y}" xml:space="preserve">'
                f'<tspan fill="#7ee787">$</tspan>'
                f'<tspan fill="#f0f6fc">{_svg_escape(line[1:])}</tspan>'
                "</text>"
            )
        elif line.startswith("#"):
            parts.append(
                f'<text x="{padding_x}" y="{y}" fill="#8b949e" '
                f'xml:space="preserve">{_svg_escape(line)}</text>'
            )
        else:
            parts.append(
                f'<text x="{padding_x}" y="{y}" xml:space="preserve">'
                f"{_svg_escape(line)}</text>"
            )
        y += line_height
    parts.append("</g>")
    parts.append("</svg>")
    return "\n".join(parts) + "\n"


def _validate_cast(name: str, text: str) -> None:
    lines = text.splitlines()
    if not lines:
        raise DemoError(f"{name}: empty cast")
    header = json.loads(lines[0])
    if header.get("version") != 2:
        raise DemoError(f"{name}: cast version is not 2")
    if not isinstance(header.get("width"), int) or not isinstance(
        header.get("height"), int
    ):
        raise DemoError(f"{name}: cast dimensions missing")
    previous = 0.0
    for line in lines[1:]:
        event = json.loads(line)
        if not isinstance(event, list) or len(event) != 3:
            raise DemoError(f"{name}: malformed cast event")
        if event[1] != "o" or not isinstance(event[2], str):
            raise DemoError(f"{name}: unsupported cast event")
        if float(event[0]) < previous:
            raise DemoError(f"{name}: cast timestamps are not monotonic")
        previous = float(event[0])


def _validate_svg(name: str, text: str) -> None:
    root = ET.fromstring(text)
    if not root.tag.endswith("svg"):
        raise DemoError(f"{name}: root element is not svg")
    if "terminal demo" not in text:
        raise DemoError(f"{name}: SVG description missing")


def _scan_text(name: str, text: str) -> list[str]:
    findings = []
    for pattern in SECRET_PATTERNS:
        if pattern.search(text):
            findings.append(f"{name}: secret pattern {pattern.pattern!r}")
    for marker in (*PRIVATE_MARKERS, *HOST_MARKERS):
        if marker in text:
            findings.append(f"{name}: forbidden marker {marker!r}")
    return findings


def _scan_assets(assets: dict[str, str]) -> list[str]:
    findings = []
    for name, text in sorted(assets.items()):
        findings.extend(_scan_text(name, text))
    return findings


async def _generate() -> dict[str, str]:
    assets: dict[str, str] = {}
    with tempfile.TemporaryDirectory(prefix="gramps-mcp-demos-") as tmp:
        root = Path(tmp)
        with _deterministic_ids(), _fixed_clock():
            for scenario in SCENARIOS:
                scenario_root = root / scenario
                scenario_root.mkdir(mode=0o700)
                steps = await RUNNERS[scenario](scenario_root)
                cast = _cast_text(steps)
                _validate_cast(scenario, cast)
                svg = _svg_text(cast, f"gramps-mcp — {scenario}")
                _validate_svg(scenario, svg)
                assets[f"{scenario}.cast"] = cast
                assets[f"{scenario}.svg"] = svg
    return assets


def _read_assets(directory: Path) -> dict[str, str]:
    assets = {}
    for scenario in SCENARIOS:
        for extension in ("cast", "svg"):
            path = directory / f"{scenario}.{extension}"
            if not path.is_file():
                raise DemoError(f"missing {path}")
            assets[path.name] = path.read_text(encoding="utf-8")
    return assets


def _write_assets(directory: Path, assets: dict[str, str]) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for name, text in sorted(assets.items()):
        (directory / name).write_text(text, encoding="utf-8")


def _check(directory: Path) -> int:
    expected = asyncio.run(_generate())
    try:
        actual = _read_assets(directory)
    except DemoError as exc:
        print(f"demos: {exc}", file=sys.stderr)
        return 1
    errors = []
    for name in sorted(expected):
        if actual.get(name) != expected[name]:
            errors.append(f"{name}: out of date")
    for name, text in sorted(actual.items()):
        try:
            if name.endswith(".cast"):
                _validate_cast(name, text)
            elif name.endswith(".svg"):
                _validate_svg(name, text)
        except Exception as exc:
            errors.append(f"{name}: {exc}")
    errors.extend(_scan_assets(actual))
    if errors:
        for error in errors:
            print(f"demos: {error}", file=sys.stderr)
        return 1
    print(f"demos: {len(SCENARIOS)} scenarios up to date; casts/SVGs valid")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEMOS_DIR,
        help="directory for generated assets (default: demos/)",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="verify committed assets instead of rewriting them",
    )
    parser.add_argument(
        "--scenario",
        choices=SCENARIOS,
        help="record only one scenario (debugging)",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    if args.check:
        return _check(args.output_dir)

    if args.scenario:
        with tempfile.TemporaryDirectory(prefix="gramps-mcp-demos-") as tmp:
            root = Path(tmp)
            with _deterministic_ids(), _fixed_clock():
                steps = asyncio.run(RUNNERS[args.scenario](root))
            cast = _cast_text(steps)
            svg = _svg_text(cast, f"gramps-mcp — {args.scenario}")
            _validate_cast(args.scenario, cast)
            _validate_svg(args.scenario, svg)
            assets = {f"{args.scenario}.cast": cast, f"{args.scenario}.svg": svg}
        scenario_count = 1
    else:
        assets = asyncio.run(_generate())
        scenario_count = len(SCENARIOS)

    findings = _scan_assets(assets)
    if findings:
        for finding in findings:
            print(f"demos: {finding}", file=sys.stderr)
        return 1
    _write_assets(args.output_dir, assets)
    print(
        f"demos: wrote {len(assets)} assets for {scenario_count} scenario(s) "
        f"to {args.output_dir}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
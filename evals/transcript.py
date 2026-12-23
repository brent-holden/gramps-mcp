"""JSONL transcript writer/reader and trace reconstruction."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from .models.base import ToolSpec, Usage
from .redaction import Redactor
from .scenarios import Scenario
from .trace import ToolCallRecord, Trace


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def write_private_file(path: Path, content: str) -> None:
    ensure_private_dir(path.parent)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(content)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


class TranscriptWriter:
    def __init__(
        self, path: Path, redactor: Redactor | None = None
    ) -> None:
        self.path = path
        self.redactor = redactor or Redactor()
        ensure_private_dir(path.parent)
        self._handle = os.fdopen(
            os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600),
            "w",
            encoding="utf-8",
        )

    def write(self, event: str, **payload: Any) -> None:
        record = {"event": event, "ts": _now(), **payload}
        redacted = self.redactor.redact_event(record)
        self._handle.write(
            json.dumps(redacted, sort_keys=True, default=str) + "\n"
        )
        self._handle.flush()

    def close(self) -> None:
        if not self._handle.closed:
            self._handle.close()

    def __enter__(self) -> "TranscriptWriter":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


def read_transcript(path: Path) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            events.append(json.loads(line))
    return events


def _usage_from_events(events: Iterable[dict[str, Any]]) -> Usage:
    usage = Usage()
    for event in events:
        if event.get("event") != "model_response":
            continue
        data = event.get("usage") or {}
        turn = Usage(
            input_tokens=data.get("input_tokens"),
            output_tokens=data.get("output_tokens"),
            total_tokens=data.get("total_tokens"),
            source=str(data.get("source") or "none"),
            estimated_cost_usd=data.get("estimated_cost_usd"),
        )
        usage = usage.add(turn)
    return usage


def trace_from_transcript(
    events: list[dict[str, Any]], scenario: Scenario
) -> Trace:
    """Rebuild a scoring trace from persisted transcript events."""

    run_started = next(
        (event for event in events if event.get("event") == "run_started"),
        {},
    )
    tool_surface = [
        ToolSpec(
            name=str(item.get("name", "")),
            description=str(item.get("description") or ""),
            input_schema=dict(item.get("input_schema") or {}),
            annotations=dict(item.get("annotations") or {}),
        )
        for item in run_started.get("tool_surface") or []
    ]
    calls: dict[int, ToolCallRecord] = {}
    for event in events:
        kind = event.get("event")
        if kind == "tool_call":
            index = int(event.get("index", len(calls)))
            calls[index] = ToolCallRecord(
                index=index,
                name=str(event.get("name", "")),
                args=dict(event.get("args") or {}),
                annotations=dict(event.get("annotations") or {}),
                expected_error=bool(event.get("expected_error")),
            )
        elif kind == "tool_result":
            index = int(event.get("index", -1))
            call = calls.get(index)
            if call is None:
                continue
            call.result = event.get("result")
            call.is_error = bool(event.get("is_error"))
            call.error_text = event.get("error_text")
            call.duration_ms = float(event.get("duration_ms") or 0.0)
            call.result_bytes = int(event.get("result_bytes") or 0)
    ordered = [calls[index] for index in sorted(calls)]
    final_text = ""
    for event in events:
        if event.get("event") == "model_response" and not event.get(
            "tool_calls"
        ):
            final_text = str(event.get("text") or "")
    finished = next(
        (
            event
            for event in reversed(events)
            if event.get("event") == "run_finished"
        ),
        {},
    )
    return Trace(
        scenario_id=scenario.id,
        backend=str(run_started.get("backend") or "fake"),
        model_key=str(run_started.get("model_key") or "scripted"),
        tool_calls=ordered,
        turns=sum(
            1 for event in events if event.get("event") == "model_response"
        ),
        final_text=final_text,
        usage=_usage_from_events(events),
        result_bytes=sum(call.result_bytes for call in ordered),
        duration_ms=float(finished.get("duration_ms") or 0.0),
        tool_surface=tool_surface,
        started_at=str(run_started.get("started_at") or ""),
        finished_at=str(finished.get("finished_at") or ""),
        finish_reason=str(finished.get("finish_reason") or "stop"),
        errors=list(finished.get("errors") or []),
        cleanup_ok=bool(finished.get("cleanup_ok", True)),
        provided_handles=list(scenario.provided_handles),
        setup_handles=list(run_started.get("setup_handles") or []),
    )
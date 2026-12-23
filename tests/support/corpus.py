"""Manifest loading and license/privacy checks for the GEDCOM corpus."""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any, Iterable

REPO_ROOT = Path(__file__).resolve().parents[2]
CORPUS_ROOT = REPO_ROOT / "tests" / "fixtures" / "gedcom_corpus"
GEDCOM7_ROOT = REPO_ROOT / "tests" / "fixtures" / "gedcom7"
REQUIRED_FIELDS = (
    "id",
    "path",
    "sha256",
    "bytes",
    "source",
    "source_url",
    "license",
    "license_file",
    "privacy",
    "reviewed_on",
    "gedcom_version",
    "encoding",
    "features",
    "expected",
)
PRIVACY_CLASSES = {"synthetic", "anonymized", "public-historical"}
EXPECTED_OUTCOMES = {"ok", "warnings", "error"}
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_PHONE_RE = re.compile(r"(?<!\d)(?:\+?\d{1,3}[ .()-]?)?(?:\d{3}[ .()-]?){2}\d{4}(?!\d)")
_STREET_RE = re.compile(
    r"\b\d+\s+[A-Za-z0-9.'-]+\s+(?:Street|St|Road|Rd|Avenue|Ave|Lane|Ln|"
    r"Drive|Dr|Boulevard|Blvd|Court|Ct|Way|Place|Pl)\b",
    re.IGNORECASE,
)


def corpus_root() -> Path:
    return CORPUS_ROOT


def manifest_path() -> Path:
    return CORPUS_ROOT / "manifest.json"


def load_manifest(path: Path | None = None) -> dict[str, Any]:
    target = path or manifest_path()
    with target.open(encoding="utf-8") as handle:
        payload = json.load(handle)
    if not isinstance(payload, dict) or not isinstance(payload.get("entries"), list):
        raise ValueError("corpus manifest must contain an 'entries' list")
    return payload


def iter_entries(manifest: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    payload = manifest or load_manifest()
    return [entry for entry in payload["entries"] if isinstance(entry, dict)]


def entry_path(entry: dict[str, Any], root: Path | None = None) -> Path:
    base = (root or CORPUS_ROOT).resolve()
    relative = Path(str(entry["path"]))
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError(f"unsafe corpus path {entry['path']!r}")
    resolved = (base / relative).resolve()
    if base != resolved and base not in resolved.parents:
        raise ValueError(f"corpus path escapes root: {entry['path']!r}")
    return resolved


def golden_path(entry: dict[str, Any], root: Path | None = None) -> Path:
    base = root or CORPUS_ROOT
    name = str(entry.get("golden") or f"golden/{entry['id']}.json")
    return entry_path({"path": name}, base)


def verify_entry(entry: dict[str, Any], root: Path | None = None) -> list[str]:
    """Return a list of manifest/hash/license problems for one entry."""

    problems: list[str] = []
    for field_name in REQUIRED_FIELDS:
        if field_name not in entry or entry[field_name] in (None, ""):
            problems.append(f"{entry.get('id', '?')}: missing {field_name}")
    if entry.get("privacy") not in PRIVACY_CLASSES:
        problems.append(f"{entry.get('id', '?')}: invalid privacy class")
    if entry.get("expected") not in EXPECTED_OUTCOMES:
        problems.append(f"{entry.get('id', '?')}: invalid expected outcome")
    try:
        path = entry_path(entry, root)
    except ValueError as exc:
        return [*problems, str(exc)]
    if not path.is_file():
        return [*problems, f"{entry.get('id', '?')}: file is missing"]
    data = path.read_bytes()
    if len(data) != entry.get("bytes"):
        problems.append(
            f"{entry.get('id', '?')}: byte count {len(data)} != {entry.get('bytes')}"
        )
    digest = hashlib.sha256(data).hexdigest()
    if digest != entry.get("sha256"):
        problems.append(f"{entry.get('id', '?')}: sha256 mismatch")
    license_file = entry.get("license_file")
    if license_file:
        license_path = entry_path({"path": license_file}, root)
        if not license_path.is_file():
            problems.append(f"{entry.get('id', '?')}: license file is missing")
    return problems


def local_corpus_dir() -> Path | None:
    value = os.environ.get("GRAMPS_MCP_GEDCOM_CORPUS")
    if not value:
        return None
    path = Path(value).expanduser()
    return path if path.is_dir() else None


def load_local_entries() -> list[dict[str, Any]]:
    """Load an opt-in local corpus without requiring manifest hashes."""

    root = local_corpus_dir()
    if root is None:
        return []
    manifest = root / "manifest.json"
    if manifest.is_file():
        payload = load_manifest(manifest)
        return [{**entry, "_root": str(root)} for entry in iter_entries(payload)]
    return [
        {"id": path.stem, "path": str(path), "_root": str(root), "local": True}
        for path in sorted(root.rglob("*"))
        if path.is_file()
    ]


def unexpected_files(manifest: dict[str, Any] | None = None) -> list[str]:
    payload = manifest or load_manifest()
    expected = {str(entry["path"]) for entry in iter_entries(payload)}
    expected.update(
        str(entry["license_file"])
        for entry in iter_entries(payload)
        if entry.get("license_file")
    )
    expected.update({"manifest.json", "README.md"})
    expected.update(
        str(entry.get("golden") or f"golden/{entry['id']}.json")
        for entry in iter_entries(payload)
    )
    actual = {
        str(path.relative_to(CORPUS_ROOT))
        for path in CORPUS_ROOT.rglob("*")
        if path.is_file() and "__pycache__" not in path.parts
    }
    return sorted(actual - expected)


def privacy_flags(text: str) -> list[str]:
    flags: list[str] = []
    if _EMAIL_RE.search(text):
        flags.append("email-like text")
    if _PHONE_RE.search(text):
        flags.append("phone-like text")
    if _STREET_RE.search(text):
        flags.append("street-address-like text")
    return flags


def document_text(document: Any) -> str:
    """Return all record and descendant values for privacy scanning."""

    parts: list[str] = []
    for record in document.records:
        if record.value:
            parts.append(record.value)
        parts.extend(node.value for node in record.iter_tag())
    return "\n".join(parts)


def living_person_flags(document: Any, *, current_year: int = 2026) -> list[str]:
    """Heuristic flags for likely living people in public-historical files."""

    from gramps_mcp.gedcom import child, parse_date

    flags: list[str] = []
    threshold = current_year - 100
    for person in document.records_by_tag("INDI"):
        if child(person, "DEAT") is not None:
            continue
        dated_events: list[tuple[str, int]] = []
        for event in person.children:
            date_node = child(event, "DATE")
            if date_node is None:
                continue
            parsed = parse_date(date_node.value)
            if parsed.year is not None:
                dated_events.append((event.tag, parsed.year))
        recent = [
            (tag, year) for tag, year in dated_events if year >= threshold
        ]
        if recent:
            tag, year = recent[0]
            flags.append(
                f"person {person.xref or '?'} has {tag} {year} and no DEAT"
            )
        elif not dated_events:
            flags.append(
                f"person {person.xref or '?'} has no DEAT or dated event"
            )
    return flags


def check_corpus(*, strict: bool = False) -> list[str]:
    """Validate the committed corpus; return human-readable problems."""

    problems: list[str] = []
    try:
        manifest = load_manifest()
    except (OSError, ValueError) as exc:
        return [f"manifest: {exc}"]
    seen_ids: set[str] = set()
    for entry in iter_entries(manifest):
        entry_id = str(entry.get("id", "?"))
        if entry_id in seen_ids:
            problems.append(f"{entry_id}: duplicate id")
        seen_ids.add(entry_id)
        problems.extend(verify_entry(entry))
        if entry.get("privacy") == "synthetic":
            from gramps_mcp.gedcom import GedcomError, decode_gedcom

            try:
                raw = entry_path(entry).read_bytes()
            except OSError:
                continue
            try:
                text, _ = decode_gedcom(raw)
            except GedcomError:
                text = raw.decode("utf-8", errors="ignore")
            if "SYNTHETIC" not in text.upper():
                problems.append(f"{entry_id}: synthetic file is not marked SYNTHETIC")
        if entry.get("privacy") == "public-historical":
            from gramps_mcp.gedcom import GedcomError, parse_gedcom

            try:
                document = parse_gedcom(entry_path(entry).read_bytes())
            except GedcomError as exc:
                problems.append(f"{entry_id}: cannot privacy-check: {exc}")
                continue
            text = document_text(document)
            flags = privacy_flags(text)
            flags.extend(living_person_flags(document))
            for flag in flags:
                problems.append(f"{entry_id}: review {flag}")
    problems.extend(f"unexpected file: {path}" for path in unexpected_files(manifest))
    if strict:
        return problems
    return problems


def iter_all_corpus_files() -> Iterable[tuple[dict[str, Any], Path]]:
    for entry in iter_entries():
        yield entry, entry_path(entry)
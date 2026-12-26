#!/usr/bin/env bash
# Verify the documentation site: generated tool-reference freshness, a
# strict MkDocs build, required pages, internal links/anchors, and a
# high-signal secret scan of the rendered site.
#
# A missing MkDocs dependency is a failure, not a skip. The build happens in
# a temporary directory so the working tree stays clean.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

if [ -n "${PYTHON:-}" ]; then
  :
elif [ -x "$ROOT/.venv/bin/python" ]; then
  PYTHON="$ROOT/.venv/bin/python"
else
  PYTHON="python3"
fi

if ! "$PYTHON" - <<'PY'
import importlib.util
import sys

missing = [
    name for name in ("mkdocs", "material")
    if importlib.util.find_spec(name) is None
]
if missing:
    print(
        "Missing documentation dependencies: " + ", ".join(missing),
        file=sys.stderr,
    )
    print(
        "Install them with: python -m pip install -e '.[dev,docs]'",
        file=sys.stderr,
    )
    raise SystemExit(1)
PY
then
  exit 1
fi

printf 'Checking generated tool reference...\n'
"$PYTHON" -m gramps_mcp.tool_docs --check

printf 'Checking documented tool counts against the manifest...\n'
"$PYTHON" - <<'PY'
import json
import sys
from pathlib import Path

manifest = json.loads(
    Path("src/gramps_mcp/tool_manifest.json").read_text(encoding="utf-8")
)
profiles = manifest["profiles"]
total = len(manifest["tools"])
counts = {name: profile["counts"] for name, profile in profiles.items()}

expected = {
    "README.md": [
        f"{total} tools",
        f"{total} total",
        f"{counts['legacy']['read_only']}-tool read-only",
        f"{counts['claude-code']['read_only']}-tool `claude-code`",
        f"{counts['hermes']['read_only']} tools",
        f"| {counts['generic']['read_only']} | {counts['generic']['writes']} | {counts['generic']['admin']} |",
        f"| {counts['claude-code']['read_only']} | {counts['claude-code']['writes']} | {counts['claude-code']['admin']} |",
        f"| {counts['hermes']['read_only']} | {counts['hermes']['writes']} | {counts['hermes']['admin']} |",
        f"| {counts['legacy']['read_only']} | {counts['legacy']['writes']} | {counts['legacy']['admin']} |",
    ],
    "docs/index.md": [
        f"{total} tools",
        f"{counts['generic']['read_only']}-tool read-only essential surface",
    ],
    "docs/quickstarts/claude-code.md": [
        f"{counts['claude-code']['read_only']}-tool `claude-code`",
    ],
    "docs/quickstarts/hermes.md": [
        f"{counts['hermes']['read_only']} read-only tools",
        f"{counts['hermes']['read_only']} tools",
    ],
    "docs/troubleshooting.md": [
        f"({counts['claude-code']['read_only']} tools)",
        f"{counts['hermes']['read_only']}-tool read-only",
    ],
    "hermes/README.md": [
        f"{counts['hermes']['read_only']} read-only tools",
        f"{counts['hermes']['admin']} tools",
        f"**{counts['hermes']['read_only']} tools**",
    ],
}

errors: list[str] = []
for filename, needles in expected.items():
    text = Path(filename).read_text(encoding="utf-8")
    for needle in needles:
        if needle not in text:
            errors.append(f"{filename}: missing {needle!r}")
if errors:
    print("Documented tool counts are stale:", file=sys.stderr)
    for item in errors:
        print(f"  {item}", file=sys.stderr)
    print(
        "Update the docs from src/gramps_mcp/tool_manifest.json.",
        file=sys.stderr,
    )
    raise SystemExit(1)
print(
    f"  catalog={total}; "
    + ", ".join(
        f"{name}={counts[name]['read_only']}"
        for name in ("generic", "claude-code", "hermes", "legacy")
    )
)
PY

SITE="$(mktemp -d "${TMPDIR:-/tmp}/gramps-mcp-docs.XXXXXX")"
trap 'rm -rf "$SITE"' EXIT

printf 'Building documentation site (strict)...\n'
"$PYTHON" -m mkdocs build --strict --clean --site-dir "$SITE"

printf 'Checking required pages and internal links...\n'
"$PYTHON" - "$SITE" <<'PY'
from __future__ import annotations

import sys
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlsplit

site = Path(sys.argv[1]).resolve()

required = [
    "index.html",
    "tool-catalog.json",
    "security/index.html",
]
required += [
    f"{name}/index.html"
    for name in (
        "tool-reference",
        "privacy",
        "write-safety",
        "troubleshooting",
        "client-profiles",
        "operations",
        "upgrades",
        "disaster-recovery",
        "performance",
        "gedcom-interoperability",
        "gedcom-7-support",
        "csv-interoperability",
        "gedcomx",
        "dna-media-sync",
        "security/identity-design",
        "security/threat-model",
    )
]
required += [
    f"quickstarts/{name}/index.html"
    for name in (
        "claude-code",
        "claude-desktop",
        "hermes",
        "docker",
        "homebrew",
        "nix",
        "nomad",
    )
]

missing = [name for name in required if not (site / name).is_file()]
if missing:
    print("Missing built pages:", file=sys.stderr)
    for name in missing:
        print(f"  {name}", file=sys.stderr)
    raise SystemExit(1)


class Links(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.refs: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        for key, value in attrs:
            if key in {"href", "src"} and value:
                self.refs.append(value)


def target_for(page: Path, ref: str) -> tuple[Path, str] | None:
    parts = urlsplit(ref)
    if parts.scheme or parts.netloc:
        return None
    if ref.startswith("//"):
        return None
    path = unquote(parts.path)
    if not path:
        return page, parts.fragment
    if path.startswith("/"):
        target = site / path.lstrip("/")
    else:
        target = page.parent / path
    target = target.resolve()
    if target.is_dir() or not target.suffix:
        target = target / "index.html"
    return target, parts.fragment


errors: list[str] = []
pages = sorted(site.rglob("*.html"))
for page in pages:
    parser = Links()
    parser.feed(page.read_text(encoding="utf-8"))
    for ref in parser.refs:
        resolved = target_for(page, ref)
        if resolved is None:
            continue
        target, fragment = resolved
        try:
            target.relative_to(site)
        except ValueError:
            errors.append(f"{page.relative_to(site)}: escapes site: {ref}")
            continue
        if not target.is_file():
            errors.append(f"{page.relative_to(site)}: missing target: {ref}")
            continue
        if fragment and target.suffix == ".html":
            html = target.read_text(encoding="utf-8")
            if f'id="{fragment}"' not in html and f"id='{fragment}'" not in html:
                errors.append(
                    f"{page.relative_to(site)}: missing anchor #{fragment}: {ref}"
                )

if errors:
    print("Broken internal links:", file=sys.stderr)
    for item in errors[:100]:
        print(f"  {item}", file=sys.stderr)
    if len(errors) > 100:
        print(f"  ... {len(errors) - 100} more", file=sys.stderr)
    raise SystemExit(1)

print(f"  {len(required)} required pages present; {len(pages)} HTML pages checked")
PY

printf 'Scanning built site for high-signal secrets...\n'
SECRET_PATTERNS=(
  '-----BEGIN [A-Z ]*PRIVATE KEY-----'
  '\bgh[pousr]_[A-Za-z0-9]{36,}\b'
  '\bgithub_pat_[A-Za-z0-9_]{22,}\b'
  '\bAKIA[0-9A-Z]{16}\b'
  '\bxox[baprs]-[A-Za-z0-9-]{10,}\b'
  '\bAIza[0-9A-Za-z_-]{35}\b'
)
found=0
for pattern in "${SECRET_PATTERNS[@]}"; do
  if grep -RInE --exclude='*.png' --exclude='*.jpg' --exclude='*.jpeg' \
      --exclude='*.gif' --exclude='*.webp' -- "$pattern" "$SITE"; then
    found=1
  fi
done
if [ "$found" -ne 0 ]; then
  echo "High-signal secret pattern found in the built site" >&2
  exit 1
fi

printf 'Documentation checks passed.\n'
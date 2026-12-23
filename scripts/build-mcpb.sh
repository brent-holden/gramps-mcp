#!/usr/bin/env bash
# Build a .mcpb bundle using the UV runtime.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VERSION="$(python3 -c 'import tomllib, pathlib; print(tomllib.loads(pathlib.Path("pyproject.toml").read_text())["project"]["version"])' 2>/dev/null || echo "0.0.0")"
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT

cp "$ROOT/pyproject.toml" "$ROOT/README.md" "$ROOT/LICENSE" "$STAGE/"
cp "$ROOT/mcpb/manifest.json" "$STAGE/manifest.json"
(cd "$ROOT" && tar --exclude='__pycache__' --exclude='*.egg-info' -cf - src) | (cd "$STAGE" && tar -xf -)
mkdir -p "$ROOT/dist"
OUTPUT="$ROOT/dist/gramps-mcp-$VERSION.mcpb"

if command -v mcpb >/dev/null 2>&1; then
  mcpb pack "$STAGE" "$OUTPUT"
else
  npx --yes @anthropic-ai/mcpb pack "$STAGE" "$OUTPUT"
fi
printf 'Built %s\n' "$OUTPUT"
#!/usr/bin/env bash
# Build a .mcpb bundle using the UV runtime.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MCPB_CLI_VERSION="${MCPB_CLI_VERSION:-2.1.2}"
VERSION="$(python3 -c 'import tomllib, pathlib, sys; print(tomllib.loads(pathlib.Path(sys.argv[1]).read_text())["project"]["version"])' "$ROOT/pyproject.toml")"
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT

if command -v mcpb >/dev/null 2>&1; then
  MCPB=(mcpb)
else
  MCPB=(npx --yes "@anthropic-ai/mcpb@${MCPB_CLI_VERSION}")
fi

"${MCPB[@]}" validate "$ROOT/mcpb/manifest.json"

cp "$ROOT/pyproject.toml" "$ROOT/README.md" "$ROOT/LICENSE" "$STAGE/"
cp "$ROOT/mcpb/manifest.json" "$STAGE/manifest.json"
(cd "$ROOT" && tar --exclude='__pycache__' --exclude='*.egg-info' -cf - src) | (cd "$STAGE" && tar -xf -)
mkdir -p "$ROOT/dist"
OUTPUT="$ROOT/dist/gramps-mcp-$VERSION.mcpb"

"${MCPB[@]}" pack "$STAGE" "$OUTPUT"
# This script never signs.  Label local artifacts explicitly; the release
# workflow overwrites this file with the authoritative signing outcome.
if command -v sha256sum >/dev/null 2>&1; then
  SHA256=(sha256sum)
else
  SHA256=(shasum -a 256)
fi
{
  printf 'MCPB signing: unsigned local build (scripts/build-mcpb.sh does not sign)\n'
  printf 'Release bundles are signed only when maintainer signing secrets are configured.\n'
  "${SHA256[@]}" "$OUTPUT"
} > "$ROOT/dist/MCPB-SIGNING.txt"
printf 'Built %s\n' "$OUTPUT"
printf 'Wrote unsigned-build label %s\n' "$ROOT/dist/MCPB-SIGNING.txt"

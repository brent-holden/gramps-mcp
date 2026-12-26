#!/usr/bin/env bash
# Verify the Nix flake, package, and console scripts.
#
# Uses a native nix when available. Otherwise runs the pinned
# docker.io/nixos/nix:2.28.3 image through podman or docker, with a named
# store volume so repeated runs reuse downloaded paths.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

NIX_IMAGE="${NIX_IMAGE:-docker.io/nixos/nix:2.28.3}"
NIX_STORE_VOLUME="${NIX_STORE_VOLUME:-gramps-mcp-nix-store}"
NIX_FEATURES="nix-command flakes"

# Nix git-flake builds only see tracked files. When the working tree has
# untracked non-ignored files, verify an equivalent temporary git snapshot
# so new modules are included without touching the real index.
VERIFY_ROOT="$ROOT"
SNAPSHOT=""

cleanup() {
  if [[ -n "$SNAPSHOT" ]]; then
    rm -rf "$SNAPSHOT"
  fi
}
trap cleanup EXIT

# Arm cleanup before creating the snapshot so any failure in the copy/commit
# block still removes the temporary working-tree copy.
if git rev-parse --is-inside-work-tree >/dev/null 2>&1 \
  && [[ -n "$(git ls-files --others --exclude-standard)" ]]; then
  SNAPSHOT="$(mktemp -d)"
  printf 'note: untracked files present; verifying a temporary snapshot\n' >&2
  (
    cd "$ROOT"
    git ls-files -co --exclude-standard -z \
      | while IFS= read -r -d '' path; do
          if [[ -e "$path" ]]; then
            printf '%s\0' "$path"
          fi
        done \
      | tar --null --files-from=- -cf -
  ) | tar -xf - -C "$SNAPSHOT"
  git -C "$SNAPSHOT" init -q
  git -C "$SNAPSHOT" add -A
  # Do not inherit global signing, hooks, or identity settings.
  git -C "$SNAPSHOT" \
    -c commit.gpgsign=false \
    -c core.hooksPath=/dev/null \
    -c user.name=nix-verify \
    -c user.email=nix-verify@localhost \
    commit -qm "nix-verify working tree snapshot"
  VERIFY_ROOT="$SNAPSHOT"
fi

cd "$VERIFY_ROOT"

if [[ ! -s flake.lock ]]; then
  printf 'flake.lock is missing or empty; run nix flake lock first\n' >&2
  exit 1
fi

if command -v nix >/dev/null 2>&1; then
  nix_cmd=(nix --extra-experimental-features "$NIX_FEATURES")
  run() {
    "$@"
  }
elif command -v podman >/dev/null 2>&1; then
  container=(podman run --rm
    -v "$NIX_STORE_VOLUME:/nix"
    -v "$VERIFY_ROOT:/work:Z"
    -w /work
    "$NIX_IMAGE")
  nix_cmd=("${container[@]}" nix --extra-experimental-features "$NIX_FEATURES")
  run() {
    "${container[@]}" "$@"
  }
elif command -v docker >/dev/null 2>&1; then
  container=(docker run --rm
    -v "$NIX_STORE_VOLUME:/nix"
    -v "$VERIFY_ROOT:/work:Z"
    -w /work
    "$NIX_IMAGE")
  nix_cmd=("${container[@]}" nix --extra-experimental-features "$NIX_FEATURES")
  run() {
    "${container[@]}" "$@"
  }
else
  printf 'nix, podman, or docker is required for Nix verification\n' >&2
  exit 1
fi

printf 'Checking flake outputs (locked)...\n'
"${nix_cmd[@]}" flake check --no-update-lock-file

printf 'Building .#gramps-web-mcp (locked)...\n'
"${nix_cmd[@]}" build --no-update-lock-file .#gramps-web-mcp

printf 'Smoke-testing console scripts from ./result/bin...\n'
run ./result/bin/gramps-mcp --help >/dev/null
run ./result/bin/gramps-mcp-doctor --help >/dev/null
run ./result/bin/gramps-mcp-tool-docs --help >/dev/null

printf 'Nix verification passed\n'
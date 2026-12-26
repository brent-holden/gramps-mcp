#!/usr/bin/env bash
# Install the Gramps MCP server into a local directory and print a Hermes
# config snippet. Does not modify Hermes config.
set -euo pipefail

TARGET="${1:-$HOME/.local/share/gramps-mcp}"
REPO_URL="${GRAMPS_MCP_REPO:-https://github.com/brent-holden/gramps-web-mcp.git}"
PYTHON="${PYTHON:-python3}"
ENV_FILE="${GRAMPS_MCP_CONFIG:-$HOME/.config/gramps-mcp/gramps.env}"
REF="${GRAMPS_MCP_REF:-}"

if ! command -v "$PYTHON" >/dev/null 2>&1; then
  echo "Python interpreter not found: $PYTHON" >&2
  echo "Set PYTHON=python3.11 (or newer) and try again." >&2
  exit 1
fi

sync_checkout() {
  repo="$1"
  ref="$2"
  if [ -n "$ref" ]; then
    git -C "$repo" fetch --tags origin
    if [ "$ref" != "HEAD" ] && git -C "$repo" show-ref --verify --quiet "refs/remotes/origin/$ref"; then
      # Branch ref: reset the local branch to the freshly fetched origin ref
      # instead of reusing a stale local branch or a detached HEAD.
      git -C "$repo" checkout --force -B "$ref" "origin/$ref"
      git -C "$repo" reset --hard "origin/$ref"
    else
      # Tag or commit SHA.
      git -C "$repo" checkout --force "$ref"
    fi
    return
  fi

  git -C "$repo" fetch origin
  branch="$(git -C "$repo" symbolic-ref --short -q HEAD || true)"
  if [ -z "$branch" ]; then
    # A previous tag install leaves a detached HEAD; return to the default
    # branch before updating.
    branch="$(git -C "$repo" symbolic-ref --short refs/remotes/origin/HEAD 2>/dev/null || true)"
    branch="${branch#origin/}"
    if [ -z "$branch" ]; then
      git -C "$repo" remote set-head origin --auto >/dev/null 2>&1 || true
      branch="$(git -C "$repo" symbolic-ref --short refs/remotes/origin/HEAD 2>/dev/null || true)"
      branch="${branch#origin/}"
    fi
    branch="${branch:-main}"
    git -C "$repo" checkout --force -B "$branch" "origin/$branch"
  fi
  if git -C "$repo" show-ref --verify --quiet "refs/remotes/origin/$branch"; then
    git -C "$repo" reset --hard "origin/$branch"
  else
    git -C "$repo" pull --ff-only
  fi
}

if [ -d "$TARGET/.git" ]; then
  sync_checkout "$TARGET" "$REF"
elif [ -e "$TARGET" ]; then
  echo "Target exists but is not a git checkout: $TARGET" >&2
  exit 1
else
  mkdir -p "$(dirname "$TARGET")"
  git clone "$REPO_URL" "$TARGET"
  if [ -n "$REF" ]; then
    sync_checkout "$TARGET" "$REF"
  fi
fi

if [ ! -x "$TARGET/.venv/bin/python" ]; then
  "$PYTHON" -m venv "$TARGET/.venv"
fi
"$TARGET/.venv/bin/python" -m pip install --upgrade pip -q
"$TARGET/.venv/bin/python" -m pip install -e "$TARGET" -q

cat <<EOF
Installed Gramps MCP into $TARGET${REF:+ (ref: $REF)}

Add this to your Hermes config.yaml:

mcp_servers:
  gramps:
    command: "$TARGET/.venv/bin/gramps-mcp"
    env:
      GRAMPS_MCP_CONFIG: "$ENV_FILE"
      GRAMPS_MCP_CLIENT_PROFILE: "hermes"
    enabled: true
    timeout: 30

Then verify:
  hermes mcp test gramps
EOF
#!/usr/bin/env bash
# Install the Gramps MCP server into a local directory and print a Hermes
# config snippet. Does not modify Hermes config.
set -euo pipefail

TARGET="${1:-$HOME/.local/share/gramps-mcp}"
REPO_URL="${GRAMPS_MCP_REPO:-https://github.com/brent-holden/gramps-mcp.git}"
PYTHON="${PYTHON:-python3}"
ENV_FILE="${GRAMPS_MCP_CONFIG:-$HOME/.config/gramps-mcp/gramps.env}"

if ! command -v "$PYTHON" >/dev/null 2>&1; then
  echo "Python interpreter not found: $PYTHON" >&2
  echo "Set PYTHON=python3.11 (or newer) and try again." >&2
  exit 1
fi

if [ -d "$TARGET/.git" ]; then
  git -C "$TARGET" pull --ff-only
elif [ -e "$TARGET" ]; then
  echo "Target exists but is not a git checkout: $TARGET" >&2
  exit 1
else
  mkdir -p "$(dirname "$TARGET")"
  git clone "$REPO_URL" "$TARGET"
fi

if [ ! -x "$TARGET/.venv/bin/python" ]; then
  "$PYTHON" -m venv "$TARGET/.venv"
fi
"$TARGET/.venv/bin/python" -m pip install --upgrade pip -q
"$TARGET/.venv/bin/python" -m pip install -e "$TARGET" -q

cat <<EOF
Installed Gramps MCP into $TARGET

Add this to your Hermes config.yaml:

mcp_servers:
  gramps:
    command: "$TARGET/.venv/bin/gramps-mcp"
    env:
      GRAMPS_MCP_CONFIG: "$ENV_FILE"
    enabled: true
    timeout: 30

Then verify:
  hermes mcp test gramps
EOF
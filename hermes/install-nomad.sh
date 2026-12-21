#!/usr/bin/env bash
# Install the Gramps MCP server into a Hermes data volume on Nomad.
# Does not modify Hermes config; prints the snippet to add to the job template.
set -euo pipefail

JOB="${HERMES_JOB:-hermes}"
TASK="${HERMES_TASK:-gateway}"
HERMES_USER="${HERMES_USER:-hermes}"
DATA_DIR="${HERMES_DATA_DIR:-/opt/data}"
TARGET="$DATA_DIR/gramps-mcp"
REPO_URL="${GRAMPS_MCP_REPO:-https://github.com/brent-holden/gramps-mcp.git}"
ENV_FILE="${1:-$HOME/.config/gramps-mcp/gramps.env}"

if ! command -v nomad >/dev/null 2>&1; then
  echo "nomad CLI is required" >&2
  exit 1
fi
if [ ! -f "$ENV_FILE" ]; then
  echo "Gramps env file not found: $ENV_FILE" >&2
  echo "Pass its path as the first argument or set GRAMPS_MCP_CONFIG." >&2
  exit 1
fi

ALLOC="${NOMAD_ALLOC:-}"
if [ -z "$ALLOC" ]; then
  ALLOC="$(nomad status "$JOB" 2>/dev/null | grep -E '^[0-9a-f]{8}' | head -1 | cut -d' ' -f1)"
fi
if [ -z "$ALLOC" ]; then
  echo "Could not find a running allocation for job $JOB" >&2
  exit 1
fi

echo "Installing Gramps MCP into $TARGET on allocation $ALLOC"
nomad alloc exec -task "$TASK" "$ALLOC" su -s /bin/sh "$HERMES_USER" -c '
  set -e
  TARGET="$1"
  REPO_URL="$2"
  if [ -d "$TARGET/.git" ]; then
    git -C "$TARGET" pull --ff-only
  elif [ -e "$TARGET" ]; then
    echo "Target exists but is not a git checkout: $TARGET" >&2
    exit 1
  else
    git clone "$REPO_URL" "$TARGET"
  fi
  if [ ! -x "$TARGET/.venv/bin/python" ]; then
    python3 -m venv "$TARGET/.venv"
  fi
  "$TARGET/.venv/bin/python" -m pip install --upgrade pip -q
  "$TARGET/.venv/bin/python" -m pip install -e "$TARGET" -q
' _ "$TARGET" "$REPO_URL"

# Copy the env file without leaving an interactive stdin session open.
encoded="$(base64 < "$ENV_FILE" | tr -d '\n')"
nomad alloc exec -task "$TASK" "$ALLOC" su -s /bin/sh "$HERMES_USER" -c '
  set -e
  printf "%s" "$1" | base64 -d > "$2"
  chmod 600 "$2"
' _ "$encoded" "$TARGET/gramps.env"

cat <<EOF
Installed Gramps MCP into $TARGET and copied the env file.

Add this to the Hermes config template (default profile: config.yaml;
other profiles: profiles/<name>/config.yaml):

mcp_servers:
  gramps:
    command: "$TARGET/.venv/bin/gramps-mcp"
    env:
      GRAMPS_MCP_CONFIG: "$TARGET/gramps.env"
    enabled: true
    timeout: 30

Then redeploy the Hermes job and verify:
  nomad alloc exec -task $TASK <alloc> su -s /bin/sh $HERMES_USER -c 'HERMES_HOME=/opt/data /opt/hermes/bin/hermes mcp test gramps'
EOF
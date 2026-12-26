#!/usr/bin/env bash
# Install the Gramps MCP server into a Hermes data volume on Nomad.
# Does not modify Hermes config; prints the snippet to add to the job template.
set -euo pipefail

JOB="${HERMES_JOB:-hermes}"
TASK="${HERMES_TASK:-gateway}"
HERMES_USER="${HERMES_USER:-hermes}"
DATA_DIR="${HERMES_DATA_DIR:-/opt/data}"
TARGET="$DATA_DIR/gramps-mcp"
REPO_URL="${GRAMPS_MCP_REPO:-https://github.com/brent-holden/gramps-web-mcp.git}"
REF="${GRAMPS_MCP_REF:-}"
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
# The remote script is intentionally single-quoted; arguments are passed below.
# shellcheck disable=SC2016
nomad alloc exec -task "$TASK" "$ALLOC" su -s /bin/sh "$HERMES_USER" -c '
  set -e
  TARGET="$1"
  REPO_URL="$2"
  REF="$3"
  sync_checkout() {
    repo="$1"
    ref="$2"
    if [ -n "$ref" ]; then
      git -C "$repo" fetch --tags origin
      if [ "$ref" != "HEAD" ] && git -C "$repo" show-ref --verify --quiet "refs/remotes/origin/$ref"; then
        git -C "$repo" checkout --force -B "$ref" "origin/$ref"
        git -C "$repo" reset --hard "origin/$ref"
      else
        git -C "$repo" checkout --force "$ref"
      fi
      return
    fi
    git -C "$repo" fetch origin
    branch="$(git -C "$repo" symbolic-ref --short -q HEAD || true)"
    if [ -z "$branch" ]; then
      branch="$(git -C "$repo" symbolic-ref --short refs/remotes/origin/HEAD 2>/dev/null || true)"
      branch="${branch#origin/}"
      if [ -z "$branch" ]; then
        git -C "$repo" remote set-head origin --auto >/dev/null 2>&1 || true
        branch="$(git -C "$repo" symbolic-ref --short refs/remotes/origin/HEAD 2>/dev/null || true)"
        branch="${branch#origin/}"
      fi
    fi
    branch="${branch:-main}"
    git -C "$repo" checkout --force -B "$branch" "origin/$branch"
    git -C "$repo" reset --hard "origin/$branch"
  }
  if [ -d "$TARGET/.git" ]; then
    sync_checkout "$TARGET" "$REF"
  elif [ -e "$TARGET" ]; then
    echo "Target exists but is not a git checkout: $TARGET" >&2
    exit 1
  else
    git clone "$REPO_URL" "$TARGET"
    if [ -n "$REF" ]; then
      sync_checkout "$TARGET" "$REF"
    fi
  fi
  if [ ! -x "$TARGET/.venv/bin/python" ]; then
    python3 -m venv "$TARGET/.venv"
  fi
  "$TARGET/.venv/bin/python" -m pip install --upgrade pip -q
  "$TARGET/.venv/bin/python" -m pip install -e "$TARGET" -q
' _ "$TARGET" "$REPO_URL" "$REF"

# Pipe the env file over stdin so credentials never appear in argv.
# shellcheck disable=SC2016
base64 < "$ENV_FILE" | nomad alloc exec -i -t=false -task "$TASK" "$ALLOC" su -s /bin/sh "$HERMES_USER" -c '
  set -e
  base64 -d > "$1"
  chmod 600 "$1"
' _ "$TARGET/gramps.env"

cat <<EOF
Installed Gramps MCP into $TARGET${REF:+ (ref: $REF)} and copied the env file.

Add this to the Hermes config template (default profile: config.yaml;
other profiles: profiles/<name>/config.yaml):

mcp_servers:
  gramps:
    command: "$TARGET/.venv/bin/gramps-mcp"
    env:
      GRAMPS_MCP_CONFIG: "$TARGET/gramps.env"
      GRAMPS_MCP_CLIENT_PROFILE: "hermes"
    enabled: true
    timeout: 30

Then redeploy the Hermes job and verify:
  nomad alloc exec -task $TASK <alloc> su -s /bin/sh $HERMES_USER -c 'HERMES_HOME=/opt/data /opt/hermes/bin/hermes mcp test gramps'
EOF
#!/usr/bin/env bash
# Run the live regression suite against a disposable Gramps Web stack.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

read -r -a COMPOSE <<< "${COMPOSE:-docker compose}"
COMPOSE_FILE="${COMPOSE_FILE:-docker-compose.integration.yml}"
USERNAME="integration-$(python3 -c 'import secrets; print(secrets.token_hex(4))')"
PASSWORD="$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')"
REVIEW_DIR="$(mktemp -d)"
SEMANTIC_DIR="$(mktemp -d)"
DIFF_DIR="$(mktemp -d)"
IMPORT_DIR="$(mktemp -d)"

cleanup() {
  "${COMPOSE[@]}" -f "$COMPOSE_FILE" down -v >/dev/null 2>&1 || true
  rm -rf "$REVIEW_DIR" "$SEMANTIC_DIR" "$DIFF_DIR" "$IMPORT_DIR"
}
trap cleanup EXIT

"${COMPOSE[@]}" -f "$COMPOSE_FILE" up -d

printf 'Waiting for Gramps Web'
for _ in $(seq 1 60); do
  if curl -fsS http://127.0.0.1:5001/ >/dev/null 2>&1; then
    printf ' ready\n'
    break
  fi
  printf '.'
  sleep 2
done

"${COMPOSE[@]}" -f "$COMPOSE_FILE" exec -T web \
  python3 -m gramps_webapi user add "$USERNAME" "$PASSWORD" \
  --fullname "Integration Test" --role 4

if [ -x "$ROOT/.venv/bin/python" ]; then
  PYTHON="$ROOT/.venv/bin/python"
else
  PYTHON="${PYTHON:-python3}"
fi

export GRAMPS_API_URL="http://127.0.0.1:5001"
export GRAMPS_USERNAME="$USERNAME"
export GRAMPS_PASSWORD="$PASSWORD"
export GRAMPS_MCP_CONFIG=/tmp/gramps-mcp-integration-missing.env
export GRAMPS_MCP_LIVE_TESTS=1
export GRAMPS_MCP_LIVE_WRITE_TESTS=1
export GRAMPS_MCP_ENABLE_WRITES=true
export GRAMPS_MCP_ENABLE_ADMIN=true
export GRAMPS_MCP_LOG_LEVEL=WARNING
export GRAMPS_MCP_REVIEW_DIR="$REVIEW_DIR"
export GRAMPS_MCP_REVIEW_ACTOR=integration-test
export GRAMPS_MCP_DATA_DIR="$SEMANTIC_DIR"
export GRAMPS_MCP_SEMANTIC_INDEX_PATH="$SEMANTIC_DIR/semantic.sqlite3"
export GRAMPS_MCP_DIFF_DIR="$DIFF_DIR"
export GRAMPS_MCP_IMPORT_ROOT="$IMPORT_DIR"
export GRAMPS_MCP_DIFF_ALLOW_DELETIONS=true

"$PYTHON" - <<'PY'
import os
import time

import httpx

base = os.environ["GRAMPS_API_URL"]
with httpx.Client(base_url=base, timeout=60) as client:
    response = client.post(
        "/api/token/",
        json={
            "username": os.environ["GRAMPS_USERNAME"],
            "password": os.environ["GRAMPS_PASSWORD"],
        },
    )
    response.raise_for_status()
    token = response.json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    with open("tests/fixtures/integration.ged", "rb") as handle:
        content = handle.read()
    response = client.post(
        "/api/importers/ged/file",
        params={"dry_run": "false"},
        content=content,
        headers={**headers, "Content-Type": "application/octet-stream"},
    )
    response.raise_for_status()
    payload = response.json()
    task = payload.get("task") if isinstance(payload, dict) else None
    if task and task.get("id"):
        for _ in range(60):
            status = client.get(f"/api/tasks/{task['id']}", headers=headers)
            status.raise_for_status()
            body = status.json()
            state = str(body.get("state") or body.get("status") or "").upper()
            if state in {"SUCCESS", "SUCCEEDED"}:
                break
            if state in {"FAILURE", "FAILED", "LOST"}:
                raise SystemExit(f"Import failed: {body}")
            time.sleep(1)
        else:
            raise SystemExit("Import did not finish in time")
PY

"$PYTHON" -m pytest tests/test_live_regression.py -q

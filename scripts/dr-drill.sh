#!/usr/bin/env bash
# Disposable-stack disaster-recovery drill.
#
# Starts a throwaway Gramps Web stack, imports a known fixture, creates and
# downloads a backup, restores it into a freshly created tree, verifies
# metadata and sample records, and records RPO/RTO in a JSON report.
#
# This script is intentionally manual.  It requires Docker/Podman Compose and
# never runs in CI unless a user explicitly wires it there.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

read -r -a COMPOSE <<< "${COMPOSE:-docker compose}"
COMPOSE_FILE="${COMPOSE_FILE:-docker-compose.integration.yml}"
OUTPUT="${DR_DRILL_OUTPUT:-}"
KEEP=0

usage() {
  cat <<'EOF'
Usage: scripts/dr-drill.sh [--output PATH] [--keep] [--compose-file FILE]

Environment:
  COMPOSE          Compose command (default: "docker compose")
  COMPOSE_FILE     Compose file (default: docker-compose.integration.yml)
  DR_DRILL_OUTPUT  Report path (default: a temporary file)
  PYTHON           Python interpreter (default: .venv/bin/python or python3)
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --output)
      OUTPUT="${2:?--output requires a path}"
      shift 2
      ;;
    --keep)
      KEEP=1
      shift
      ;;
    --compose-file)
      COMPOSE_FILE="${2:?--compose-file requires a path}"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown argument: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

if [ -x "$ROOT/.venv/bin/python" ]; then
  PYTHON="${PYTHON:-$ROOT/.venv/bin/python}"
else
  PYTHON="${PYTHON:-python3}"
fi

WORK="$(mktemp -d)"
if [ -z "$OUTPUT" ]; then
  OUTPUT="${TMPDIR:-/tmp}/gramps-mcp-dr-drill-$(date +%Y%m%dT%H%M%S)-$$.json"
fi
ADMIN_USERNAME="dr-admin-$("$PYTHON" -c 'import secrets; print(secrets.token_hex(4))')"
ADMIN_PASSWORD="$("$PYTHON" -c 'import secrets; print(secrets.token_urlsafe(24))')"
SOURCE_USERNAME="dr-source-$("$PYTHON" -c 'import secrets; print(secrets.token_hex(4))')"
SOURCE_PASSWORD="$("$PYTHON" -c 'import secrets; print(secrets.token_urlsafe(24))')"
TARGET_USERNAME="dr-target-$("$PYTHON" -c 'import secrets; print(secrets.token_hex(4))')"
TARGET_PASSWORD="$("$PYTHON" -c 'import secrets; print(secrets.token_urlsafe(24))')"

cleanup() {
  if [ "$KEEP" -eq 0 ]; then
    "${COMPOSE[@]}" -f "$COMPOSE_FILE" down -v >/dev/null 2>&1 || true
  fi
  rm -rf "$WORK"
}
trap cleanup EXIT

"${COMPOSE[@]}" -f "$COMPOSE_FILE" up -d

printf 'Waiting for disposable Gramps Web'
ready=0
for _ in $(seq 1 90); do
  if curl -fsS http://127.0.0.1:5001/ >/dev/null 2>&1; then
    ready=1
    printf ' ready\n'
    break
  fi
  printf '.'
  sleep 2
done
if [ "$ready" -ne 1 ]; then
  echo "Disposable Gramps Web did not become ready" >&2
  exit 1
fi

"${COMPOSE[@]}" -f "$COMPOSE_FILE" exec -T web \
  python3 -m gramps_webapi user add "$ADMIN_USERNAME" "$ADMIN_PASSWORD" \
  --fullname "DR Drill Admin" --role 5

new_tree() {
  DR_ADMIN_USERNAME="$ADMIN_USERNAME" \
  DR_ADMIN_PASSWORD="$ADMIN_PASSWORD" \
    "$PYTHON" - <<'PY'
import os
import httpx

base = "http://127.0.0.1:5001"
with httpx.Client(base_url=base, timeout=60) as client:
    response = client.post(
        "/api/token/",
        json={
            "username": os.environ["DR_ADMIN_USERNAME"],
            "password": os.environ["DR_ADMIN_PASSWORD"],
        },
    )
    response.raise_for_status()
    headers = {"Authorization": f"Bearer {response.json()['access_token']}"}
    response = client.post(
        "/api/trees/",
        json={"name": f"dr-drill-{os.getpid()}-{os.urandom(3).hex()}"},
        headers=headers,
    )
    response.raise_for_status()
    print(response.json()["id"])
PY
}

SOURCE_TREE="$(new_tree)"
TARGET_TREE="$(new_tree)"
if [ -z "$SOURCE_TREE" ] || [ -z "$TARGET_TREE" ]; then
  echo "Could not create drill trees" >&2
  exit 1
fi

"${COMPOSE[@]}" -f "$COMPOSE_FILE" exec -T web \
  python3 -m gramps_webapi user add "$SOURCE_USERNAME" "$SOURCE_PASSWORD" \
  --fullname "DR Source User" --role 4 --tree "$SOURCE_TREE"
"${COMPOSE[@]}" -f "$COMPOSE_FILE" exec -T web \
  python3 -m gramps_webapi user add "$TARGET_USERNAME" "$TARGET_PASSWORD" \
  --fullname "DR Target User" --role 4 --tree "$TARGET_TREE"

DR_SOURCE_USERNAME="$SOURCE_USERNAME" \
DR_SOURCE_PASSWORD="$SOURCE_PASSWORD" \
DR_TARGET_USERNAME="$TARGET_USERNAME" \
DR_TARGET_PASSWORD="$TARGET_PASSWORD" \
DR_SOURCE_TREE="$SOURCE_TREE" \
DR_TARGET_TREE="$TARGET_TREE" \
DR_DRILL_OUTPUT="$OUTPUT" \
DR_FIXTURE="$ROOT/tests/fixtures/integration.ged" \
  "$PYTHON" - <<'PY'
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

BASE = "http://127.0.0.1:5001"
COUNT_PATHS = (
    "people",
    "families",
    "events",
    "places",
    "sources",
    "citations",
    "notes",
    "media",
    "repositories",
    "tags",
)


def token(client: httpx.Client, username: str, password: str) -> str:
    for _ in range(20):
        response = client.post(
            "/api/token/", json={"username": username, "password": password}
        )
        if response.status_code == 200:
            return str(response.json()["access_token"])
        if response.status_code != 429:
            response.raise_for_status()
        time.sleep(1.1)
    raise SystemExit("Could not obtain a drill token")


def headers(value: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {value}"}


def task_id(payload: Any) -> str | None:
    if not isinstance(payload, dict):
        return None
    for key in ("task_id", "task"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            return value
        if isinstance(value, dict) and value.get("id"):
            return str(value["id"])
    return None


def wait_task(client: httpx.Client, auth: dict[str, str], value: str) -> None:
    for _ in range(300):
        response = client.get(f"/api/tasks/{value}", headers=auth)
        response.raise_for_status()
        payload = response.json()
        state = str(
            payload.get("state") or payload.get("status") or ""
        ).upper()
        if state in {"SUCCESS", "SUCCEEDED"}:
            return
        if state in {"FAILURE", "FAILED", "LOST", "REVOKED"}:
            raise SystemExit(f"Drill task failed: {payload}")
        time.sleep(1)
    raise SystemExit("Drill task did not finish in time")


def counts(client: httpx.Client, auth: dict[str, str]) -> dict[str, int]:
    result: dict[str, int] = {}
    for path in COUNT_PATHS:
        response = client.get(
            f"/api/{path}/", params={"pagesize": 1}, headers=auth
        )
        response.raise_for_status()
        total = response.headers.get("X-Total-Count")
        if total is not None and total.isdigit():
            result[path] = int(total)
            continue
        payload = response.json()
        if isinstance(payload, dict) and isinstance(payload.get("total"), int):
            result[path] = int(payload["total"])
        elif isinstance(payload, list):
            result[path] = len(payload)
        else:
            result[path] = 0
    return result


def metadata(client: httpx.Client, auth: dict[str, str]) -> dict[str, Any]:
    response = client.get("/api/metadata/", headers=auth)
    response.raise_for_status()
    payload = response.json()
    return payload if isinstance(payload, dict) else {}


def sample_people(
    client: httpx.Client, auth: dict[str, str], limit: int = 5
) -> list[dict[str, Any]]:
    response = client.get(
        "/api/people/", params={"pagesize": limit}, headers=auth
    )
    response.raise_for_status()
    payload = response.json()
    items = payload if isinstance(payload, list) else payload.get("items", [])
    samples: list[dict[str, Any]] = []
    for item in items[:limit]:
        if not isinstance(item, dict) or not item.get("handle"):
            continue
        name = item.get("primary_name") or {}
        surname = ""
        surnames = name.get("surname_list") or []
        if surnames and isinstance(surnames[0], dict):
            surname = str(surnames[0].get("surname") or "")
        samples.append(
            {
                "handle": str(item["handle"]),
                "gramps_id": str(item.get("gramps_id") or ""),
                "first_name": str(name.get("first_name") or ""),
                "surname": surname,
            }
        )
    return samples


def stable_metadata(payload: dict[str, Any]) -> dict[str, Any]:
    stable: dict[str, Any] = {}
    for key, value in payload.items():
        lowered = key.lower()
        if "version" in lowered or lowered in {"locale", "database.type"}:
            if isinstance(value, (str, int, float, bool)) or value is None:
                stable[key] = value
    return stable


with httpx.Client(base_url=BASE, timeout=120) as client:
    source_auth = headers(
        token(
            client,
            os.environ["DR_SOURCE_USERNAME"],
            os.environ["DR_SOURCE_PASSWORD"],
        )
    )
    target_auth = headers(
        token(
            client,
            os.environ["DR_TARGET_USERNAME"],
            os.environ["DR_TARGET_PASSWORD"],
        )
    )

    fixture = Path(os.environ["DR_FIXTURE"]).read_bytes()
    response = client.post(
        "/api/importers/ged/file",
        params={"dry_run": "false"},
        content=fixture,
        headers={**source_auth, "Content-Type": "application/octet-stream"},
    )
    response.raise_for_status()
    imported = response.json()
    imported_task = task_id(imported)
    if imported_task:
        wait_task(client, source_auth, imported_task)

    source_counts = counts(client, source_auth)
    source_samples = sample_people(client, source_auth)
    source_metadata = stable_metadata(metadata(client, source_auth))
    if not source_samples:
        raise SystemExit("Source fixture produced no sample people")

    backup_started = time.monotonic()
    response = client.post("/api/backups/", headers=source_auth)
    response.raise_for_status()
    backup_payload = response.json()
    backup_task = task_id(backup_payload)
    if backup_task:
        wait_task(client, source_auth, backup_task)
    response = client.get("/api/backups/", headers=source_auth)
    response.raise_for_status()
    backups = response.json()
    if isinstance(backups, dict):
        backups = backups.get("backups", backups.get("items", []))
    if not backups:
        raise SystemExit("Backup was not created")
    latest = backups[-1]
    backup_id = latest if isinstance(latest, str) else latest.get("id")
    if not backup_id:
        raise SystemExit(f"Could not identify backup: {latest!r}")
    # RPO is measured from backup completion, not from the end of the
    # download: the archive transfer is part of the recovery window.
    backup_finished = time.monotonic()
    download_started = time.monotonic()
    response = client.get(f"/api/backups/{backup_id}", headers=source_auth)
    response.raise_for_status()
    archive = response.content
    download_seconds = time.monotonic() - download_started
    if not archive:
        raise SystemExit("Downloaded backup is empty")

    restore_started = time.monotonic()
    rpo_seconds = max(0.0, restore_started - backup_finished)
    response = client.post(
        "/api/backups/restore",
        params={
            "dry_run": "false",
            "data": "true",
            "tree_settings": "false",
            "users": "false",
        },
        content=archive,
        headers={
            **target_auth,
            "Content-Type": "application/x-tar",
        },
    )
    response.raise_for_status()
    restore_payload = response.json()
    restore_task = task_id(restore_payload)
    if restore_task:
        wait_task(client, target_auth, restore_task)
    restore_task_seconds = time.monotonic() - restore_started

    target_counts = counts(client, target_auth)
    target_metadata = stable_metadata(metadata(client, target_auth))
    count_mismatches = {
        key: {"source": source_counts.get(key), "target": target_counts.get(key)}
        for key in sorted(set(source_counts) | set(target_counts))
        if source_counts.get(key) != target_counts.get(key)
    }

    sample_results: list[dict[str, Any]] = []
    for sample in source_samples:
        response = client.get(
            f"/api/people/{sample['handle']}", headers=target_auth
        )
        matched = response.status_code == 200
        detail: dict[str, Any] = {}
        if matched:
            payload = response.json()
            name = payload.get("primary_name") or {}
            surnames = name.get("surname_list") or []
            surname = ""
            if surnames and isinstance(surnames[0], dict):
                surname = str(surnames[0].get("surname") or "")
            detail = {
                "gramps_id": str(payload.get("gramps_id") or ""),
                "first_name": str(name.get("first_name") or ""),
                "surname": surname,
            }
            matched = all(detail[key] == sample[key] for key in detail)
        sample_results.append(
            {"handle": sample["handle"], "matched": matched, "detail": detail}
        )

    metadata_match = source_metadata == target_metadata
    # RTO includes verification, matching the documented "verified restore".
    rto_seconds = time.monotonic() - restore_started
    ok = (
        not count_mismatches
        and all(item["matched"] for item in sample_results)
        and metadata_match
    )
    report = {
        "schema": "gramps-mcp.dr-drill/v1",
        "ok": ok,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source_tree": os.environ["DR_SOURCE_TREE"],
        "target_tree": os.environ["DR_TARGET_TREE"],
        "backup_id": str(backup_id),
        "backup_bytes": len(archive),
        "backup_seconds": round(backup_finished - backup_started, 3),
        "backup_download_seconds": round(download_seconds, 3),
        "restore_task_seconds": round(restore_task_seconds, 3),
        "rpo_seconds": round(rpo_seconds, 3),
        "rto_seconds": round(rto_seconds, 3),
        "counts": source_counts,
        "count_mismatches": count_mismatches,
        "metadata_match": metadata_match,
        "source_metadata": source_metadata,
        "target_metadata": target_metadata,
        "samples": sample_results,
    }
    output = Path(os.environ["DR_DRILL_OUTPUT"])
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    print(json.dumps(report, indent=2, sort_keys=True))
    if not ok:
        raise SystemExit("DR drill verification failed")
PY

printf 'DR drill report: %s\n' "$OUTPUT"
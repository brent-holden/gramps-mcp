#!/usr/bin/env bash
# Verify a published multi-architecture container image.
#
# Checks that every tag resolves to one manifest-list digest, that the index
# contains the required platforms, and (unless --skip-run is given) that each
# platform starts and serves /health. Uses docker buildx or skopeo for registry
# inspection and docker or podman for runtime checks.
set -euo pipefail

IMAGE=""
TAGS=()
PLATFORMS=()
EXPECTED_VERSION=""
SKIP_RUN=false
SKIP_MANIFEST=false
RETRIES=10
INTERVAL=15
PORT_BASE=18000
HEALTH_ATTEMPTS=30
HEALTH_INTERVAL=2
TLS_VERIFY=true

usage() {
  cat <<'EOF'
Usage: scripts/verify-container-manifest.sh --image REPOSITORY --tag TAG [options]

Verify one digest for all tags, required platforms in the manifest list, and
healthy startup on each architecture.

Required:
  --image REPOSITORY   Image repository, for example
                       ghcr.io/brent-holden/gramps-web-mcp
  --tag TAG            Tag to verify; repeatable (for example X.Y.Z, vX.Y.Z,
                       and latest)

Options:
  --platform PLATFORM  Required platform; repeatable
                       (default: linux/amd64 and linux/arm64)
  --expected-version V Require this version in the /health response
  --skip-run           Verify the manifest list only; do not start containers
  --skip-manifest      Skip registry checks and only run health checks
  --retries N          Manifest verification attempts (default: 10)
  --interval SECONDS   Delay between manifest attempts (default: 15)
  --port PORT          First host port for health checks (default: 18000)
  --tls-verify BOOL    Verify registry TLS certificates (default: true;
                       skopeo/podman only, for local test registries)
  -h, --help           Show this help

Examples:
  scripts/verify-container-manifest.sh \
    --image ghcr.io/brent-holden/gramps-web-mcp \
    --tag 0.7.0 --tag v0.7.0 --tag latest --expected-version 0.7.0

  # Anonymous-pull check from a host without docker buildx:
  scripts/verify-container-manifest.sh \
    --image ghcr.io/brent-holden/gramps-web-mcp --tag 0.7.0 --skip-run
EOF
}

while (($#)); do
  case "$1" in
    --image) IMAGE="$2"; shift 2 ;;
    --tag) TAGS+=("$2"); shift 2 ;;
    --platform) PLATFORMS+=("$2"); shift 2 ;;
    --expected-version) EXPECTED_VERSION="$2"; shift 2 ;;
    --skip-run) SKIP_RUN=true; shift ;;
    --skip-manifest) SKIP_MANIFEST=true; shift ;;
    --retries) RETRIES="$2"; shift 2 ;;
    --interval) INTERVAL="$2"; shift 2 ;;
    --port) PORT_BASE="$2"; shift 2 ;;
    --tls-verify) TLS_VERIFY="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) printf 'unknown argument: %s\n' "$1" >&2; usage >&2; exit 2 ;;
  esac
done

if [[ -z "$IMAGE" ]]; then
  printf 'verify-container-manifest: --image is required\n' >&2
  usage >&2
  exit 2
fi
if ((${#TAGS[@]} == 0)); then
  printf 'verify-container-manifest: at least one --tag is required\n' >&2
  usage >&2
  exit 2
fi
if ((${#PLATFORMS[@]} == 0)); then
  PLATFORMS=("linux/amd64" "linux/arm64")
fi
if ! [[ "$RETRIES" =~ ^[1-9][0-9]*$ ]]; then
  printf 'verify-container-manifest: --retries must be a positive integer\n' >&2
  exit 2
fi
if [[ "$TLS_VERIFY" != true && "$TLS_VERIFY" != false ]]; then
  printf 'verify-container-manifest: --tls-verify must be true or false\n' >&2
  exit 2
fi

MANIFEST_TOOL=""
if command -v docker >/dev/null 2>&1 && docker buildx version >/dev/null 2>&1; then
  MANIFEST_TOOL="buildx"
elif command -v skopeo >/dev/null 2>&1; then
  MANIFEST_TOOL="skopeo"
elif [[ "$SKIP_MANIFEST" != true ]]; then
  printf 'verify-container-manifest: need docker buildx or skopeo\n' >&2
  exit 1
fi

RUN_ENGINE=""
if command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; then
  RUN_ENGINE="docker"
elif command -v podman >/dev/null 2>&1; then
  RUN_ENGINE="podman"
elif [[ "$SKIP_RUN" != true ]]; then
  printf 'verify-container-manifest: need docker or podman for health checks\n' >&2
  exit 1
fi

manifest_digest() {
  if [[ "$MANIFEST_TOOL" == "buildx" ]]; then
    docker buildx imagetools inspect "$1" --format '{{.Manifest.Digest}}'
  else
    skopeo inspect --tls-verify="$TLS_VERIFY" --format '{{.Digest}}' "docker://$1"
  fi
}

manifest_raw() {
  if [[ "$MANIFEST_TOOL" == "buildx" ]]; then
    docker buildx imagetools inspect "$1" --raw
  else
    skopeo inspect --tls-verify="$TLS_VERIFY" --raw "docker://$1"
  fi
}

VERIFIED_DIGEST=""
verify_manifest() {
  local tag digest first="" raw
  for tag in "${TAGS[@]}"; do
    if ! digest="$(manifest_digest "${IMAGE}:${tag}")"; then
      printf 'could not resolve %s:%s\n' "$IMAGE" "$tag" >&2
      return 1
    fi
    if [[ -z "$digest" ]]; then
      printf 'empty digest for %s:%s\n' "$IMAGE" "$tag" >&2
      return 1
    fi
    printf '%s:%s -> %s\n' "$IMAGE" "$tag" "$digest"
    if [[ -z "$first" ]]; then
      first="$digest"
    elif [[ "$digest" != "$first" ]]; then
      printf 'tag digest mismatch: %s:%s is %s, expected %s\n' \
        "$IMAGE" "$tag" "$digest" "$first" >&2
      return 1
    fi
  done
  if ! raw="$(manifest_raw "${IMAGE}:${TAGS[0]}")"; then
    printf 'could not read manifest list for %s:%s\n' "$IMAGE" "${TAGS[0]}" >&2
    return 1
  fi
  if ! printf '%s' "$raw" | python3 -c '
import json
import sys

wanted = set(sys.argv[1].split(","))
index = json.load(sys.stdin)
manifests = index.get("manifests")
if not manifests:
    raise SystemExit("reference is not a multi-architecture manifest list")
have = set()
seen = set()
duplicates = set()
for entry in manifests:
    platform = entry.get("platform", {})
    os_name = platform.get("os")
    arch = platform.get("architecture")
    if not os_name or not arch or os_name == "unknown":
        continue
    variant = platform.get("variant")
    base = f"{os_name}/{arch}"
    key = base
    if variant:
        key = f"{base}/{variant}"
    if key in seen:
        duplicates.add(key)
    seen.add(key)
    have.add(base)
    if variant:
        have.add(key)
if duplicates:
    raise SystemExit(
        f"manifest has duplicate platform entries: {sorted(duplicates)}"
    )
missing = wanted - have
if missing:
    raise SystemExit(
        f"manifest is missing platforms {sorted(missing)}; has {sorted(have)}"
    )
print("Manifest platforms:", ", ".join(sorted(have)))
' "$(IFS=,; printf '%s' "${PLATFORMS[*]}")"; then
    return 1
  fi
  VERIFIED_DIGEST="$first"
  return 0
}

expected_machine() {
  case "$1" in
    linux/amd64) printf 'x86_64\n' ;;
    linux/arm64) printf 'aarch64\n' ;;
    linux/arm/v7) printf 'armv7l\n' ;;
    linux/arm/v6) printf 'armv6l\n' ;;
    linux/ppc64le) printf 'ppc64le\n' ;;
    linux/s390x) printf 's390x\n' ;;
    *) printf '\n' ;;
  esac
}

CONTAINERS=()
cleanup() {
  local name
  for name in ${CONTAINERS[@]+"${CONTAINERS[@]}"}; do
    "$RUN_ENGINE" rm -f "$name" >/dev/null 2>&1 || true
  done
}
trap cleanup EXIT

check_platform() {
  local platform="$1" index="$2"
  local ref="${IMAGE}:${TAGS[0]}"
  if [[ -n "$VERIFIED_DIGEST" ]]; then
    ref="${IMAGE}@${VERIFIED_DIGEST}"
  fi
  local name="gramps-mcp-verify-${index}-$$"
  local port=$((PORT_BASE + index))
  local expected actual attempt
  expected="$(expected_machine "$platform")"
  printf 'Pulling %s for %s\n' "$ref" "$platform"
  if [[ "$RUN_ENGINE" == "podman" ]]; then
    "$RUN_ENGINE" pull --tls-verify="$TLS_VERIFY" --platform "$platform" "$ref" >/dev/null
  else
    "$RUN_ENGINE" pull --platform "$platform" "$ref" >/dev/null
  fi
  "$RUN_ENGINE" run -d --name "$name" --platform "$platform" \
    -e GRAMPS_API_URL=http://127.0.0.1:59999 \
    -e GRAMPS_USERNAME=test \
    -e GRAMPS_PASSWORD=test \
    -p "127.0.0.1:${port}:8000" \
    "$ref" >/dev/null
  CONTAINERS+=("$name")
  for attempt in $(seq 1 "$HEALTH_ATTEMPTS"); do
    if curl -fsS "http://127.0.0.1:${port}/health" >/tmp/gramps-health.json 2>/dev/null; then
      cat /tmp/gramps-health.json
      printf '\n'
      python3 - "$EXPECTED_VERSION" <<'PY'
import json
import sys

with open("/tmp/gramps-health.json", encoding="utf-8") as handle:
    payload = json.load(handle)
assert payload.get("status") == "healthy", payload
expected = sys.argv[1]
if expected:
    assert payload.get("version") == expected, payload
PY
      actual="$("$RUN_ENGINE" exec "$name" uname -m)"
      if [[ -n "$expected" && "$actual" != "$expected" ]]; then
        printf 'architecture mismatch for %s: expected %s, got %s\n' \
          "$platform" "$expected" "$actual" >&2
        return 1
      fi
      printf 'OK: %s runs as %s and serves /health\n' "$platform" "$actual"
      return 0
    fi
    sleep "$HEALTH_INTERVAL"
  done
  printf 'health check failed for %s (%s)\n' "$ref" "$platform" >&2
  "$RUN_ENGINE" logs "$name" >&2 || true
  return 1
}

if [[ "$SKIP_MANIFEST" != true ]]; then
  attempt=0
  until verify_manifest; do
    attempt=$((attempt + 1))
    if ((attempt >= RETRIES)); then
      printf 'manifest verification failed after %s attempt(s)\n' "$attempt" >&2
      exit 1
    fi
    printf 'manifest verification attempt %s failed; retrying in %ss\n' \
      "$attempt" "$INTERVAL" >&2
    sleep "$INTERVAL"
  done
  printf 'Verified digest for all tags: %s\n' "$VERIFIED_DIGEST"
fi

if [[ "$SKIP_RUN" != true ]]; then
  index=0
  for platform in "${PLATFORMS[@]}"; do
    check_platform "$platform" "$index"
    index=$((index + 1))
  done
fi

printf 'Container verification passed: %s (%s)\n' \
  "${IMAGE}:${TAGS[0]}" "${PLATFORMS[*]}"
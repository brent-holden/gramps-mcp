#!/usr/bin/env bash
# Build the container image for linux/amd64 and linux/arm64 and prove that
# each architecture starts and serves /health.
#
# Local builds use buildah/podman manifest lists when available, or docker
# buildx per-platform images. Nothing is pushed unless --push is given.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
IMAGE="${IMAGE:-localhost/gramps-mcp}"
TAGS=()
PLATFORMS="linux/amd64,linux/arm64"
PUSH=false
RUN_HEALTH=true
PORT_BASE=18000
EXPECTED_VERSION=""
TLS_VERIFY=true
ENGINE_CHOICE="auto"
BUILDX_BUILDER="${BUILDX_BUILDER:-gramps-mcp-multiarch}"

usage() {
  cat <<'EOF'
Usage: scripts/build-multiarch.sh [options]

Build linux/amd64 and linux/arm64 images and verify /health on each.

Options:
  --image REPOSITORY   Image repository (default: localhost/gramps-mcp)
  --tag TAG            Image tag; repeatable (default: multiarch)
  --platform LIST      Comma-separated platforms
                       (default: linux/amd64,linux/arm64)
  --expected-version V Require this version in the /health response
                       (default: version from pyproject.toml)
  --port PORT          First host port for health checks (default: 18000)
  --skip-health        Build only; do not start containers
  --push               Push all tags after a successful build (authorized
                       release operation; never used by local verification)
  --tls-verify BOOL    Verify registry TLS certificates (default: true;
                       buildah/podman only, for local test registries)
  --engine ENGINE      auto, buildah, or buildx (default: auto)
  --builder NAME       docker-container builder for buildx --push
                       (default: gramps-mcp-multiarch)
  -h, --help           Show this help

Examples:
  scripts/build-multiarch.sh
  scripts/build-multiarch.sh --image ghcr.io/brent-holden/gramps-web-mcp \
    --tag 0.7.0 --tag v0.7.0 --tag latest --push
EOF
}

while (($#)); do
  case "$1" in
    --image) IMAGE="$2"; shift 2 ;;
    --tag) TAGS+=("$2"); shift 2 ;;
    --platform) PLATFORMS="$2"; shift 2 ;;
    --expected-version) EXPECTED_VERSION="$2"; shift 2 ;;
    --port) PORT_BASE="$2"; shift 2 ;;
    --skip-health) RUN_HEALTH=false; shift ;;
    --push) PUSH=true; shift ;;
    --tls-verify) TLS_VERIFY="$2"; shift 2 ;;
    --engine) ENGINE_CHOICE="$2"; shift 2 ;;
    --builder) BUILDX_BUILDER="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) printf 'unknown argument: %s\n' "$1" >&2; usage >&2; exit 2 ;;
  esac
done

if ((${#TAGS[@]} == 0)); then
  TAGS=("multiarch")
fi
if [[ "$TLS_VERIFY" != true && "$TLS_VERIFY" != false ]]; then
  printf 'build-multiarch: --tls-verify must be true or false\n' >&2
  exit 2
fi
if [[ -z "$EXPECTED_VERSION" ]]; then
  EXPECTED_VERSION="$(python3 -c 'import pathlib, sys, tomllib; print(tomllib.loads(pathlib.Path(sys.argv[1]).read_text())["project"]["version"])' "$ROOT/pyproject.toml")"
fi

if [[ "$ENGINE_CHOICE" != auto && "$ENGINE_CHOICE" != buildah \
  && "$ENGINE_CHOICE" != buildx ]]; then
  printf 'build-multiarch: --engine must be auto, buildah, or buildx\n' >&2
  exit 2
fi
ENGINE=""
if [[ "$ENGINE_CHOICE" == auto || "$ENGINE_CHOICE" == buildah ]]; then
  if command -v buildah >/dev/null 2>&1 \
    && command -v podman >/dev/null 2>&1; then
    ENGINE="buildah"
  elif [[ "$ENGINE_CHOICE" == buildah ]]; then
    printf 'build-multiarch: --engine buildah requires buildah and podman\n' >&2
    exit 1
  fi
fi
if [[ -z "$ENGINE" ]]; then
  if command -v docker >/dev/null 2>&1 \
    && docker buildx version >/dev/null 2>&1 \
    && docker info >/dev/null 2>&1; then
    ENGINE="buildx"
  elif [[ "$ENGINE_CHOICE" == buildx ]]; then
    printf 'build-multiarch: --engine buildx requires a running docker daemon with buildx\n' >&2
    exit 1
  fi
fi
if [[ -z "$ENGINE" ]]; then
  printf 'build-multiarch: need buildah+podman or docker buildx\n' >&2
  exit 1
fi

platform_list() {
  printf '%s\n' "${PLATFORMS//,/$'\n'}"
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

container() {
  if [[ "$ENGINE" == "buildah" ]]; then
    podman "$@"
  else
    docker "$@"
  fi
}

remove_buildah_ref() {
  local ref="$1"
  if buildah manifest inspect "$ref" >/dev/null 2>&1; then
    buildah manifest rm "$ref" >/dev/null 2>&1 || true
  fi
  if buildah inspect --type image "$ref" >/dev/null 2>&1; then
    buildah rmi -f "$ref" >/dev/null 2>&1 || true
  fi
}

ensure_buildx_push_builder() {
  local driver=""
  if docker buildx inspect "$BUILDX_BUILDER" >/dev/null 2>&1; then
    driver="$(docker buildx inspect "$BUILDX_BUILDER" \
      | awk '$1 == "Driver:" { print $2 }')"
    if [[ "$driver" != "docker-container" ]]; then
      printf 'buildx builder %s uses driver %s; multi-platform push requires docker-container\n' \
        "$BUILDX_BUILDER" "${driver:-unknown}" >&2
      printf 'Set --builder to a docker-container builder or remove the existing one.\n' >&2
      exit 1
    fi
    docker buildx inspect --bootstrap "$BUILDX_BUILDER" >/dev/null
  else
    printf 'Creating buildx builder %s (docker-container)\n' "$BUILDX_BUILDER"
    docker buildx create --name "$BUILDX_BUILDER" \
      --driver docker-container --bootstrap >/dev/null
  fi
}

CONTAINERS=()
cleanup() {
  local name
  for name in ${CONTAINERS[@]+"${CONTAINERS[@]}"}; do
    container rm -f "$name" >/dev/null 2>&1 || true
  done
}
trap cleanup EXIT

check_health() {
  local platform="$1" ref="$2" port="$3" name="$4"
  local expected actual pull_policy=""
  local run_args=()
  expected="$(expected_machine "$platform")"
  if [[ "$ENGINE" == "buildx" ]]; then
    if [[ "$PUSH" == true ]]; then
      pull_policy="always"
    else
      pull_policy="never"
    fi
  fi
  printf 'Starting %s (%s) on port %s\n' "$ref" "$platform" "$port"
  run_args=(run -d --name "$name" --platform "$platform")
  if [[ -n "$pull_policy" ]]; then
    run_args+=(--pull="$pull_policy")
  fi
  run_args+=(
    -e GRAMPS_API_URL=http://127.0.0.1:59999
    -e GRAMPS_USERNAME=test
    -e GRAMPS_PASSWORD=test
    -p "127.0.0.1:${port}:8000"
  )
  container "${run_args[@]}" "$ref" >/dev/null
  CONTAINERS+=("$name")
  for _ in $(seq 1 30); do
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
      actual="$(container exec "$name" uname -m)"
      if [[ -n "$expected" && "$actual" != "$expected" ]]; then
        printf 'architecture mismatch for %s: expected %s, got %s\n' \
          "$platform" "$expected" "$actual" >&2
        return 1
      fi
      printf 'OK: %s reports %s and serves /health\n' "$platform" "$actual"
      return 0
    fi
    sleep 2
  done
  printf 'health check failed for %s (%s)\n' "$ref" "$platform" >&2
  container logs "$name" >&2 || true
  return 1
}

HEALTH_REFS=()
HEALTH_PLATFORMS=()

if [[ "$ENGINE" == "buildah" ]]; then
  MANIFEST="${IMAGE}:${TAGS[0]}"
  # buildah build --manifest appends to an existing list, so remove every
  # target ref first. This prevents stale images from being selected by
  # health checks or published ahead of the new build.
  for tag in "${TAGS[@]}"; do
    remove_buildah_ref "${IMAGE}:${tag}"
  done
  printf 'Building %s for %s with buildah\n' "$MANIFEST" "$PLATFORMS"
  buildah build --platform "$PLATFORMS" --manifest "$MANIFEST" \
    --format docker -f "$ROOT/Dockerfile" "$ROOT"
  for tag in "${TAGS[@]:1}"; do
    buildah tag "$MANIFEST" "${IMAGE}:${tag}"
  done
  buildah manifest inspect "$MANIFEST" | python3 -c '
import json
import sys

wanted = set(sys.argv[1].split(","))
index = json.load(sys.stdin)
have = set()
for entry in index.get("manifests", []):
    platform = entry.get("platform", {})
    os_name = platform.get("os")
    arch = platform.get("architecture")
    if os_name and arch:
        have.add(f"{os_name}/{arch}")
        variant = platform.get("variant")
        if variant:
            have.add(f"{os_name}/{arch}/{variant}")
missing = wanted - have
if missing:
    raise SystemExit(f"manifest is missing platforms: {sorted(missing)}")
print("Manifest platforms:", ", ".join(sorted(have)))
' "$PLATFORMS"
  while IFS= read -r platform; do
    HEALTH_PLATFORMS+=("$platform")
    HEALTH_REFS+=("$MANIFEST")
  done < <(platform_list)
else
  if [[ "$PUSH" == true ]]; then
    printf 'Building and pushing %s for %s with buildx\n' "$IMAGE" "$PLATFORMS"
    ensure_buildx_push_builder
    build_args=(
      buildx build
      --builder "$BUILDX_BUILDER"
      --platform "$PLATFORMS"
      -f "$ROOT/Dockerfile"
    )
    for tag in "${TAGS[@]}"; do
      build_args+=(-t "${IMAGE}:${tag}")
    done
    docker "${build_args[@]}" --push "$ROOT"
    while IFS= read -r platform; do
      HEALTH_PLATFORMS+=("$platform")
      HEALTH_REFS+=("${IMAGE}:${TAGS[0]}")
    done < <(platform_list)
  else
    while IFS= read -r platform; do
      arch="${platform#linux/}"
      ref="${IMAGE}:${TAGS[0]}-${arch//\//-}"
      printf 'Building %s for %s with buildx\n' "$ref" "$platform"
      docker buildx build --builder default --platform "$platform" \
        -t "$ref" --load -f "$ROOT/Dockerfile" "$ROOT"
      for tag in "${TAGS[@]:1}"; do
        docker tag "$ref" "${IMAGE}:${tag}-${arch//\//-}"
      done
      HEALTH_PLATFORMS+=("$platform")
      HEALTH_REFS+=("$ref")
    done < <(platform_list)
  fi
fi

if [[ "$RUN_HEALTH" == true ]]; then
  index=0
  for platform in "${HEALTH_PLATFORMS[@]}"; do
    check_health "$platform" "${HEALTH_REFS[$index]}" \
      "$((PORT_BASE + index))" "gramps-mcp-multiarch-$$-$index"
    index=$((index + 1))
  done
fi

if [[ "$PUSH" == true && "$ENGINE" == "buildah" ]]; then
  for tag in "${TAGS[@]}"; do
    printf 'Pushing %s:%s\n' "$IMAGE" "$tag"
    buildah manifest push --all --tls-verify="$TLS_VERIFY" \
      "$MANIFEST" "docker://${IMAGE}:${tag}"
  done
fi

printf 'Multi-architecture build complete: %s:%s (%s)\n' \
  "$IMAGE" "${TAGS[0]}" "$PLATFORMS"
#!/usr/bin/env bash
# Verify the Homebrew formula by tapping, fetching, building, installing, and
# testing it on a Homebrew host.
#
# The default tap source is this checkout, matching the explicit-URL tap in
# RELEASING.md. After the dedicated tap is published, pass:
#
#   --tap-url https://github.com/brent-holden/homebrew-gramps-web-mcp
#
# An existing tap is reused only when its source matches the requested source.
# A mismatch fails and requires --retap, so a checkout tap can never be
# mistaken for the dedicated tap (or vice versa).
#
# This script never creates a GitHub repository and never pushes. It only
# creates a local Homebrew tap (a checkout under Homebrew's tap directory).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

TAP_NAME="brent-holden/gramps-web-mcp"
TAP_SOURCE="$ROOT"
FORMULA_NAME="gramps-web-mcp"
SKIP_INSTALL=false
SKIP_TEST=false
RUN_AUDIT=false
RETAP=false
TRUST=false

usage() {
  cat <<'EOF'
Usage: scripts/verify-homebrew.sh [options]

Tap, fetch, build/install, and test the Gramps MCP Homebrew formula. Run this
on a Homebrew host (macOS or Linux with Homebrew). It never creates a
repository; it only manages a local Homebrew tap.

An existing tap is reused only when its source matches the requested source.
A mismatch fails and requires --retap.

Options:
  --tap-name NAME   Local tap name (default: brent-holden/gramps-web-mcp)
  --tap-url URL     Tap source directory or Git URL
                    (default: this checkout)
  --formula NAME    Formula name (default: gramps-web-mcp)
  --skip-install    Only tap, fetch, and optionally audit; do not install
  --skip-test       Install but do not run `brew test`
  --audit           Also run `brew audit --formula` after fetch
  --trust           Trust the formula with `brew trust --formula` before
                    fetching (required once on Homebrew versions that
                    enforce tap trust for third-party taps)
  --retap           Replace an existing tap with the requested source
                    (uninstall the formula first if it is installed)
  -h, --help        Show this help

Examples:
  # Verify the formula in this checkout.
  scripts/verify-homebrew.sh

  # Verify the dedicated tap after it is published. If the checkout tap is
  # present, uninstall the formula first, then replace the tap:
  #   brew uninstall brent-holden/gramps-web-mcp/gramps-web-mcp
  #   brew untap brent-holden/gramps-web-mcp
  scripts/verify-homebrew.sh \
    --trust \
    --tap-url https://github.com/brent-holden/homebrew-gramps-web-mcp
EOF
}

require_value() {
  if [[ $# -lt 2 || -z "${2:-}" ]]; then
    printf '%s requires a value\n' "$1" >&2
    usage >&2
    exit 2
  fi
}

while (($#)); do
  case "$1" in
    --tap-name) require_value "$@"; TAP_NAME="$2"; shift 2 ;;
    --tap-url|--source) require_value "$@"; TAP_SOURCE="$2"; shift 2 ;;
    --formula) require_value "$@"; FORMULA_NAME="$2"; shift 2 ;;
    --skip-install) SKIP_INSTALL=true; shift ;;
    --skip-test) SKIP_TEST=true; shift ;;
    --audit) RUN_AUDIT=true; shift ;;
    --trust) TRUST=true; shift ;;
    --retap) RETAP=true; shift ;;
    -h|--help) usage; exit 0 ;;
    *) printf 'unknown argument: %s\n' "$1" >&2; usage >&2; exit 2 ;;
  esac
done

if ! command -v brew >/dev/null 2>&1; then
  printf 'Homebrew (brew) is required for Homebrew verification.\n' >&2
  printf 'Install it from https://brew.sh or run this script on a Homebrew host.\n' >&2
  exit 1
fi

FORMULA_REF="${TAP_NAME}/${FORMULA_NAME}"

# Capture listings instead of piping into `grep -q`: with pipefail, grep can
# exit on the first match and SIGPIPE the producer, turning a match into 141.
tap_exists() {
  local taps
  taps="$(brew tap)"
  grep -qx "$TAP_NAME" <<<"$taps"
}

formula_installed() {
  local formulae
  formulae="$(brew list --formula)"
  grep -qx "$FORMULA_NAME" <<<"$formulae"
}

normalize_source() {
  local value="${1%/}"
  printf '%s\n' "${value%.git}"
}

describe_source() {
  local source="$1"
  if [[ -d "$source" ]]; then
    printf 'local path %s' "$(cd "$source" && pwd -P)"
  else
    printf 'Git URL %s' "$source"
  fi
}

describe_tap_source() {
  local tap_path="$1" remote
  if [[ -L "$tap_path" ]]; then
    # `brew tap NAME /local/path` creates a symlink to that checkout.
    printf 'local path %s' "$(cd "$tap_path" && pwd -P)"
  elif [[ -d "$tap_path/.git" ]]; then
    remote="$(git -C "$tap_path" remote get-url origin 2>/dev/null || true)"
    if [[ -n "$remote" ]]; then
      printf 'Git URL %s' "$remote"
    else
      printf 'local path %s' "$(cd "$tap_path" && pwd -P)"
    fi
  else
    printf 'local path %s' "$(cd "$tap_path" && pwd -P)"
  fi
}

tap_source_matches() {
  local tap_path="$1" desired="$2" desired_path existing_path existing_remote
  if [[ -d "$desired" ]]; then
    desired_path="$(cd "$desired" && pwd -P)"
    existing_path="$(cd "$tap_path" && pwd -P)"
    [[ "$existing_path" == "$desired_path" ]]
    return
  fi
  existing_remote="$(git -C "$tap_path" remote get-url origin 2>/dev/null || true)"
  [[ -n "$existing_remote" ]] || return 1
  [[ "$(normalize_source "$existing_remote")" == "$(normalize_source "$desired")" ]]
}

if tap_exists; then
  if [[ "$RETAP" == true ]]; then
    printf 'Removing existing tap %s\n' "$TAP_NAME"
    if ! brew untap "$TAP_NAME"; then
      printf 'Could not untap %s.\n' "$TAP_NAME" >&2
      printf 'If %s is installed from that tap, uninstall it first:\n  brew uninstall %s\n  brew untap %s\n' \
        "$FORMULA_REF" "$FORMULA_REF" "$TAP_NAME" >&2
      exit 1
    fi
  else
    tap_path="$(brew --repository "$TAP_NAME")"
    if ! tap_source_matches "$tap_path" "$TAP_SOURCE"; then
      printf 'Tap %s already exists with a different source.\n' "$TAP_NAME" >&2
      printf '  existing:  %s\n' "$(describe_tap_source "$tap_path")" >&2
      printf '  requested: %s\n' "$(describe_source "$TAP_SOURCE")" >&2
      printf 'Re-run with --retap to replace the tap.\n' >&2
      printf 'If %s is installed from the existing tap, uninstall it first:\n  brew uninstall %s\n  brew untap %s\n' \
        "$FORMULA_REF" "$FORMULA_REF" "$TAP_NAME" >&2
      exit 1
    fi
    printf 'Using existing tap %s (%s)\n' \
      "$TAP_NAME" "$(describe_tap_source "$tap_path")"
  fi
fi

if ! tap_exists; then
  printf 'Tapping %s from %s\n' "$TAP_NAME" "$TAP_SOURCE"
  brew tap "$TAP_NAME" "$TAP_SOURCE"
fi

if [[ "$TRUST" == true ]]; then
  printf 'Trusting %s\n' "$FORMULA_REF"
  brew trust --formula "$FORMULA_REF"
fi

printf 'Fetching %s\n' "$FORMULA_REF"
brew fetch --formula "$FORMULA_REF"

if [[ "$RUN_AUDIT" == true ]]; then
  printf 'Auditing %s\n' "$FORMULA_REF"
  brew audit --formula "$FORMULA_REF"
fi

if [[ "$SKIP_INSTALL" == true ]]; then
  printf 'Skipping install/test (--skip-install)\n'
  printf 'Homebrew tap/fetch verification passed: %s (source: %s)\n' \
    "$FORMULA_REF" "$(describe_source "$TAP_SOURCE")"
  exit 0
fi

if formula_installed; then
  printf 'Reinstalling %s from source\n' "$FORMULA_REF"
  brew reinstall --build-from-source "$FORMULA_REF"
else
  printf 'Installing %s from source\n' "$FORMULA_REF"
  brew install --build-from-source "$FORMULA_REF"
fi

if [[ "$SKIP_TEST" != true ]]; then
  printf 'Testing %s\n' "$FORMULA_REF"
  brew test "$FORMULA_REF"
fi

printf 'Homebrew verification passed: %s (source: %s)\n' \
  "$FORMULA_REF" "$(describe_source "$TAP_SOURCE")"
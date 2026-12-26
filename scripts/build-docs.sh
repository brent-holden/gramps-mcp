#!/usr/bin/env bash
# Build the local MkDocs Material site into site/.
#
# The docs extra is mandatory: a missing MkDocs dependency is a failure, not
# a skipped build. Nothing is published; hosting is an explicit external
# decision.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

if [ -n "${PYTHON:-}" ]; then
  :
elif [ -x "$ROOT/.venv/bin/python" ]; then
  PYTHON="$ROOT/.venv/bin/python"
else
  PYTHON="python3"
fi

if ! "$PYTHON" - <<'PY'
import importlib.util
import sys

missing = [
    name for name in ("mkdocs", "material")
    if importlib.util.find_spec(name) is None
]
if missing:
    print(
        "Missing documentation dependencies: " + ", ".join(missing),
        file=sys.stderr,
    )
    print(
        "Install them with: python -m pip install -e '.[dev,docs]'",
        file=sys.stderr,
    )
    raise SystemExit(1)
PY
then
  exit 1
fi

exec "$PYTHON" -m mkdocs build --strict --clean "$@"
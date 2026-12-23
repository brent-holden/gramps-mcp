#!/usr/bin/env python3
"""Refresh Formula/gramps-web-mcp.rb from the published PyPI sdist.

The formula SHA must be the SHA-256 of the sdist that PyPI actually serves,
which is not necessarily the SHA of a local ``python -m build`` artifact.
This script downloads the published sdist, verifies its checksum against the
PyPI metadata, and updates the formula URL/SHA. It uses only the standard
library.

Typical release use:

    python scripts/refresh-formula.py --version X.Y.Z

Validate without writing:

    python scripts/refresh-formula.py --version X.Y.Z --check
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_FORMULA = ROOT / "Formula/gramps-web-mcp.rb"
PYPI_JSON = "https://pypi.org/pypi/gramps-web-mcp/{version}/json"
USER_AGENT = "gramps-mcp-release"


def log(message: str) -> None:
    print(message, flush=True)


def fetch(url: str, *, attempts: int = 10, delay: float = 15.0) -> bytes:
    """Fetch a URL, retrying while a new PyPI release propagates."""
    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            request = urllib.request.Request(
                url, headers={"User-Agent": USER_AGENT}
            )
            with urllib.request.urlopen(request, timeout=60) as response:
                return response.read()
        except urllib.error.HTTPError as exc:
            last_error = exc
            retryable = exc.code == 404 or 500 <= exc.code < 600
        except urllib.error.URLError as exc:
            last_error = exc
            retryable = True
        if not retryable or attempt == attempts:
            break
        log(
            f"Fetch failed ({last_error}); retrying in {delay:.0f}s "
            f"[{attempt}/{attempts}]"
        )
        time.sleep(delay)
    raise SystemExit(f"ERROR: could not fetch {url}: {last_error}")


def pyproject_version() -> str:
    import tomllib

    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    return str(data["project"]["version"])


def sdist_from_metadata(metadata: object, version: str) -> tuple[str, str]:
    """Return the verified (url, sha256) for the release's sdist.

    PyPI JSON is external input: validate the version, URL, and digest before
    letting them rewrite the formula.
    """

    if not isinstance(metadata, dict):
        raise SystemExit("ERROR: PyPI metadata is not a JSON object")
    info = metadata.get("info")
    if isinstance(info, dict):
        published_name = info.get("name")
        if published_name is not None and str(published_name) != "gramps-web-mcp":
            raise SystemExit(
                f"ERROR: PyPI metadata is for {published_name!r}, not "
                "'gramps-web-mcp'"
            )
        published_version = info.get("version")
        if published_version is not None and str(published_version) != version:
            raise SystemExit(
                f"ERROR: PyPI metadata version {published_version!r} does not "
                f"match requested version {version!r}"
            )
    urls = metadata.get("urls")
    if not isinstance(urls, list):
        raise SystemExit("ERROR: PyPI metadata is missing the urls list")
    sdists = [
        item
        for item in urls
        if isinstance(item, dict) and item.get("packagetype") == "sdist"
    ]
    if len(sdists) != 1:
        raise SystemExit(
            f"ERROR: expected one sdist for gramps-web-mcp {version} on PyPI, "
            f"found {len(sdists)}"
        )
    sdist = sdists[0]
    url = sdist.get("url")
    if not isinstance(url, str) or not url.startswith("https://"):
        raise SystemExit(f"ERROR: PyPI sdist URL is not HTTPS: {url!r}")
    expected_name = f"gramps_web_mcp-{version}.tar.gz"
    if url.rsplit("/", 1)[-1] != expected_name:
        raise SystemExit(
            f"ERROR: PyPI sdist URL must end with {expected_name}: {url!r}"
        )
    digests = sdist.get("digests")
    expected_sha = digests.get("sha256") if isinstance(digests, dict) else None
    if not isinstance(expected_sha, str) or re.fullmatch(
        r"[0-9a-f]{64}", expected_sha
    ) is None:
        raise SystemExit(
            f"ERROR: PyPI sdist has no valid sha256 digest: {expected_sha!r}"
        )
    return url, expected_sha


def set_github_output(name: str, value: str) -> None:
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a", encoding="utf-8") as handle:
            handle.write(f"{name}={value}\n")


def replace_field(text: str, field: str, value: str) -> tuple[str, bool]:
    pattern = rf'^(\s*{field}\s+")[^"]+(")'

    def replacement(match: re.Match[str]) -> str:
        return f"{match.group(1)}{value}{match.group(2)}"

    updated, count = re.subn(
        pattern, replacement, text, count=1, flags=re.MULTILINE
    )
    if count != 1:
        raise SystemExit(f"ERROR: could not find formula {field} field")
    return updated, updated != text


def field_value(text: str, field: str) -> str | None:
    match = re.search(rf'^\s*{field}\s+"([^"]+)"', text, re.MULTILINE)
    return match.group(1) if match else None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--version",
        help="release version (default: pyproject.toml version)",
    )
    parser.add_argument(
        "--formula",
        type=Path,
        default=DEFAULT_FORMULA,
        help="formula path (default: Formula/gramps-web-mcp.rb)",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="verify the formula against PyPI without modifying it",
    )
    parser.add_argument(
        "--retries",
        type=int,
        default=10,
        help="number of PyPI fetch attempts (default: 10)",
    )
    parser.add_argument(
        "--retry-delay",
        type=float,
        default=15.0,
        help="seconds between PyPI fetch attempts (default: 15)",
    )
    args = parser.parse_args()

    version = args.version or pyproject_version()
    version = version[1:] if version.startswith("v") else version
    local_version = pyproject_version()
    if version != local_version:
        raise SystemExit(
            f"ERROR: requested version {version!r} does not match "
            f"pyproject.toml version {local_version!r}; refusing to update "
            "the formula"
        )

    metadata = json.loads(
        fetch(
            PYPI_JSON.format(version=version),
            attempts=args.retries,
            delay=args.retry_delay,
        )
    )
    url, expected_sha = sdist_from_metadata(metadata, version)

    log(f"Downloading {url}")
    payload = fetch(
        url, attempts=args.retries, delay=args.retry_delay
    )
    actual_sha = hashlib.sha256(payload).hexdigest()
    if actual_sha != expected_sha:
        raise SystemExit(
            "ERROR: downloaded sdist SHA-256 does not match PyPI metadata: "
            f"{actual_sha} != {expected_sha}"
        )
    log(f"Verified PyPI sdist SHA-256: {actual_sha}")

    formula_path: Path = args.formula
    text = formula_path.read_text(encoding="utf-8")

    if args.check:
        problems = []
        for field, expected in (
            ("version", version),
            ("url", url),
            ("sha256", actual_sha),
        ):
            found = field_value(text, field)
            if found != expected:
                problems.append(
                    f"{field} must be {expected!r}, found {found!r}"
                )
        if problems:
            for problem in problems:
                print(f"ERROR: {problem}", file=sys.stderr)
            return 1
        log(f"Formula already matches gramps-web-mcp {version} on PyPI.")
        return 0

    updated = text
    changed = False
    for field, value in (
        ("version", version),
        ("url", url),
        ("sha256", actual_sha),
    ):
        updated, field_changed = replace_field(updated, field, value)
        changed = changed or field_changed

    if changed:
        formula_path.write_text(updated, encoding="utf-8")
        log(f"Updated {formula_path} for gramps-web-mcp {version}.")
    else:
        log(f"{formula_path} is already up to date.")
    set_github_output("changed", "true" if changed else "false")
    set_github_output("version", version)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

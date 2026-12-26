#!/usr/bin/env python3
"""Bump the release version consistently across distribution files.

Updates ``pyproject.toml``, ``src/gramps_mcp/__init__.py``,
``mcpb/manifest.json``, the Homebrew formula version, and the Nomad GHCR
image tags. A real version change is detected from the canonical version in
``pyproject.toml`` and moves the formula URL to the new GitHub tag, even if a
pre-bumped formula already references the new version's PyPI sdist. A valid
non-zero SHA is preserved until ``scripts/refresh-formula.py`` replaces the
URL/SHA with the verified PyPI sdist after publishing. Re-running the same
version leaves an already-current formula untouched.

Usage:

    python scripts/bump-version.py 0.7.0
    python scripts/bump-version.py 0.7.0rc1 --dry-run
"""

from __future__ import annotations

import argparse
import hashlib
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VERSION_PATTERN = re.compile(
    r"^\d+\.\d+\.\d+(?:(?:a|b|rc)\d+)?(?:\.post\d+)?(?:\.dev\d+)?$"
)
GITHUB_TAG_URL = (
    "https://github.com/brent-holden/gramps-web-mcp/archive/refs/tags/v{version}.tar.gz"
)
# SHA-256 of an empty input: a non-zero, syntactically valid placeholder for
# a formula that has no usable SHA yet. Real SHAs are never overwritten.
PLACEHOLDER_SHA = hashlib.sha256(b"").hexdigest()


def valid_version(version: str) -> bool:
    return VERSION_PATTERN.fullmatch(version) is not None


def usable_sha(value: str | None) -> bool:
    return (
        value is not None
        and re.fullmatch(r"[0-9a-f]{64}", value) is not None
        and value != "0" * 64
    )


def project_version(root: Path) -> str | None:
    """Return the canonical project version from pyproject.toml."""
    path = root / "pyproject.toml"
    if not path.is_file():
        return None
    match = re.search(
        r'^version\s*=\s*"([^"]+)"',
        path.read_text(encoding="utf-8"),
        re.MULTILINE,
    )
    return match.group(1) if match else None


def replace_one(
    text: str, pattern: str, replacement: str, *, label: str
) -> tuple[str, bool]:
    updated, count = re.subn(pattern, replacement, text, count=1, flags=re.MULTILINE)
    if count != 1:
        raise SystemExit(f"ERROR: could not find {label}")
    return updated, updated != text


def bump_file(
    path: Path,
    pattern: str,
    replacement: str,
    *,
    label: str,
    dry_run: bool,
) -> bool:
    text = path.read_text(encoding="utf-8")
    updated, changed = replace_one(text, pattern, replacement, label=label)
    if changed and not dry_run:
        path.write_text(updated, encoding="utf-8")
    return changed


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("version", help="new PEP 440 version, e.g. 0.7.0")
    parser.add_argument(
        "--root",
        type=Path,
        default=ROOT,
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="report files that would change without writing them",
    )
    args = parser.parse_args()

    version = args.version.strip()
    if version.startswith("v"):
        version = version[1:]
    if not valid_version(version):
        raise SystemExit(
            f"ERROR: {args.version!r} is not a supported PEP 440 release "
            "version (expected X.Y.Z, X.Y.ZrcN, X.Y.Z.postN, or X.Y.Z.devN)"
        )

    root: Path = args.root
    # pyproject.toml is the canonical version source. Capture it before the
    # bump so a real transition can be distinguished from a same-version
    # rerun even when the formula was pre-bumped to the target version.
    previous_version = project_version(root)
    version_transition = previous_version != version
    changed: list[str] = []

    def record(path: Path, did_change: bool) -> None:
        if did_change:
            changed.append(str(path.relative_to(root)))

    record(
        root / "pyproject.toml",
        bump_file(
            root / "pyproject.toml",
            r'^(version\s*=\s*")[^"]+(")',
            rf'\g<1>{version}\g<2>',
            label="pyproject.toml project.version",
            dry_run=args.dry_run,
        ),
    )
    record(
        root / "src/gramps_mcp/__init__.py",
        bump_file(
            root / "src/gramps_mcp/__init__.py",
            r"^(__version__\s*=\s*['\"])[^'\"]+(['\"])",
            rf'\g<1>{version}\g<2>',
            label="src/gramps_mcp/__init__.py __version__",
            dry_run=args.dry_run,
        ),
    )
    record(
        root / "mcpb/manifest.json",
        bump_file(
            root / "mcpb/manifest.json",
            r'^(\s*"version"\s*:\s*")[^"]+(")',
            rf'\g<1>{version}\g<2>',
            label="mcpb/manifest.json version",
            dry_run=args.dry_run,
        ),
    )

    formula_path = root / "Formula/gramps-web-mcp.rb"
    formula = formula_path.read_text(encoding="utf-8")
    formula, version_changed = replace_one(
        formula,
        r'^(\s*version\s+")[^"]+(")',
        rf'\g<1>{version}\g<2>',
        label="formula version",
    )
    target_github_url = GITHUB_TAG_URL.format(version=version)
    target_pypi_sdist = f"gramps_web_mcp-{version}.tar.gz"
    url_match = re.search(r'^\s*url\s+"([^"]+)"', formula, re.MULTILINE)
    current_url = url_match.group(1) if url_match else None
    if version_transition:
        # A real version change always points the formula at the new GitHub
        # tag, even if a pre-bumped formula already references the target
        # version's PyPI sdist.
        url_is_current = current_url == target_github_url
    else:
        # A same-version rerun leaves an already-current formula untouched,
        # whether it points at the GitHub tag or the refreshed PyPI sdist.
        url_is_current = current_url is not None and (
            current_url == target_github_url or target_pypi_sdist in current_url
        )
    if url_is_current:
        url_changed = False
    else:
        formula, url_changed = replace_one(
            formula,
            r'^(\s*url\s+")[^"]+(")',
            rf'\g<1>{target_github_url}\g<2>',
            label="formula url",
        )
    sha_match = re.search(r'^\s*sha256\s+"([^"]+)"', formula, re.MULTILINE)
    if usable_sha(sha_match.group(1) if sha_match else None):
        sha_changed = False
    else:
        formula, sha_changed = replace_one(
            formula,
            r'^(\s*sha256\s+")[^"]+(")',
            rf'\g<1>{PLACEHOLDER_SHA}\g<2>',
            label="formula sha256",
        )
    if (version_changed or url_changed or sha_changed) and not args.dry_run:
        formula_path.write_text(formula, encoding="utf-8")
    record(
        formula_path, version_changed or url_changed or sha_changed
    )

    for relative in (
        "deploy/nomad/gramps-mcp.nomad.hcl",
        "deploy/nomad/gramps-mcp.vars.hcl.example",
    ):
        path = root / relative
        record(
            path,
            bump_file(
                path,
                r"(ghcr\.io/brent-holden/gramps-web-mcp:)[^\"\s]+",
                rf"\g<1>{version}",
                label=f"{relative} GHCR image tag",
                dry_run=args.dry_run,
            ),
        )

    if not changed:
        print(f"All files already at {version}; nothing to do.")
        return 0
    verb = "Would update" if args.dry_run else "Updated"
    print(f"{verb} {len(changed)} file(s) to {version}:")
    for name in changed:
        print(f"  - {name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
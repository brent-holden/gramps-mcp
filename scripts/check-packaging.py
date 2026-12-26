#!/usr/bin/env python3
"""Validate that distribution metadata agrees across packaging artifacts.

Standard library only. Run from anywhere:

    python scripts/check-packaging.py
    python scripts/check-packaging.py --wheel dist/gramps_web_mcp-*.whl
"""

from __future__ import annotations

import argparse
import configparser
import glob
import json
import re
import sys
import tomllib
import zipfile
from email import policy
from email.parser import BytesParser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EXPECTED_NAME = "gramps-web-mcp"
EXPECTED_SCRIPTS = {
    "gramps-mcp": "gramps_mcp.server:main",
    "gramps-mcp-doctor": "gramps_mcp.doctor:run_doctor",
    "gramps-mcp-tool-docs": "gramps_mcp.tool_docs:main",
    "gramps-mcp-credentials": "gramps_mcp.credentials_cli:main",
}
REQUIRED_WHEEL_FILES = ("gramps_mcp/tool_manifest.json",)
GHCR_IMAGE = "ghcr.io/brent-holden/gramps-web-mcp"
GITHUB_TAG_URL = (
    "https://github.com/brent-holden/gramps-web-mcp/archive/refs/tags/v{version}.tar.gz"
)


def read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def formula_source_errors(formula: str, version: str) -> list[str]:
    """Check the formula version, source URL, and SHA.

    The pre-release formula may point at the GitHub tag tarball (which keeps
    ``brew audit`` happy before PyPI exists). After publishing,
    ``refresh-formula.py`` replaces it with the PyPI sdist URL, either the
    short ``.../gramps_web_mcp-X.Y.Z.tar.gz`` form or a full
    ``files.pythonhosted.org`` URL.
    """

    errors: list[str] = []
    formula_version = re.search(r'^\s*version\s+"([^"]+)"', formula, re.MULTILINE)
    if formula_version is None or formula_version.group(1) != version:
        found = formula_version.group(1) if formula_version else None
        errors.append(
            f"Formula/gramps-web-mcp.rb version must be {version!r}, got {found!r}"
        )

    url_match = re.search(r'^\s*url\s+"([^"]+)"', formula, re.MULTILINE)
    url = url_match.group(1) if url_match else None
    pypi_sdist = f"gramps_web_mcp-{version}.tar.gz"
    github_url = GITHUB_TAG_URL.format(version=version)
    if url is None:
        errors.append("Formula/gramps-web-mcp.rb must have a url")
    elif pypi_sdist not in url and url != github_url:
        errors.append(
            "Formula/gramps-web-mcp.rb url must reference "
            f"{pypi_sdist} (PyPI) or {github_url} (GitHub tag), got {url!r}"
        )

    formula_sha = re.search(r'^\s*sha256\s+"([^"]+)"', formula, re.MULTILINE)
    sha_value = formula_sha.group(1) if formula_sha else None
    if (
        sha_value is None
        or re.fullmatch(r"[0-9a-f]{64}", sha_value) is None
        or sha_value == "0" * 64
    ):
        errors.append(
            "Formula/gramps-web-mcp.rb must have a 64-character lowercase hex "
            "sha256 (an all-zero placeholder is not allowed)"
        )
    return errors


def wheel_errors(wheel: Path, version: str) -> list[str]:
    """Inspect a built wheel's METADATA and console entry points."""

    errors: list[str] = []

    def check(condition: bool, message: str) -> None:
        if not condition:
            errors.append(message)

    try:
        with zipfile.ZipFile(wheel) as archive:
            names = archive.namelist()
            for required in REQUIRED_WHEEL_FILES:
                check(
                    required in names,
                    f"{wheel}: missing required package data {required!r}",
                )
            metadata_names = [
                name for name in names if name.endswith(".dist-info/METADATA")
            ]
            check(
                len(metadata_names) == 1,
                f"{wheel}: expected one .dist-info/METADATA, "
                f"found {len(metadata_names)}",
            )
            if len(metadata_names) == 1:
                metadata = BytesParser(policy=policy.default).parsebytes(
                    archive.read(metadata_names[0])
                )
                check(
                    metadata.get("Name") == EXPECTED_NAME,
                    f"{wheel}: METADATA Name must be {EXPECTED_NAME!r}, "
                    f"got {metadata.get('Name')!r}",
                )
                check(
                    metadata.get("Version") == version,
                    f"{wheel}: METADATA Version must be {version!r}, "
                    f"got {metadata.get('Version')!r}",
                )

            entry_names = [
                name
                for name in names
                if name.endswith(".dist-info/entry_points.txt")
            ]
            check(
                len(entry_names) == 1,
                f"{wheel}: expected one .dist-info/entry_points.txt, "
                f"found {len(entry_names)}",
            )
            if len(entry_names) == 1:
                entry_points = configparser.ConfigParser()
                entry_points.optionxform = str  # type: ignore[assignment]
                entry_points.read_string(
                    archive.read(entry_names[0]).decode("utf-8")
                )
                check(
                    entry_points.has_section("console_scripts"),
                    f"{wheel}: entry_points.txt has no [console_scripts]",
                )
                if entry_points.has_section("console_scripts"):
                    for command, target in EXPECTED_SCRIPTS.items():
                        actual = entry_points.get(
                            "console_scripts", command, fallback=None
                        )
                        check(
                            actual == target,
                            f"{wheel}: console script {command!r} must be "
                            f"{target!r}, got {actual!r}",
                        )
    except (OSError, zipfile.BadZipFile) as exc:
        errors.append(f"cannot inspect wheel {wheel}: {exc}")
    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--wheel",
        action="append",
        default=[],
        metavar="PATH",
        help="wheel to inspect (repeatable; shell globs are expanded)",
    )
    parser.add_argument(
        "--release-tag",
        metavar="TAG",
        help="release tag to compare with pyproject/mcpb versions "
        "(a leading 'v' is optional)",
    )
    args = parser.parse_args()

    errors: list[str] = []

    def check(condition: bool, message: str) -> None:
        if not condition:
            errors.append(message)

    pyproject_path = ROOT / "pyproject.toml"
    try:
        pyproject = tomllib.loads(read_text(pyproject_path))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        print(f"ERROR: cannot read {pyproject_path}: {exc}", file=sys.stderr)
        return 1

    project = pyproject.get("project", {})
    version = str(project.get("version", ""))
    check(
        project.get("name") == EXPECTED_NAME,
        f"pyproject.toml project.name must be {EXPECTED_NAME!r}, "
        f"got {project.get('name')!r}",
    )
    check(bool(version), "pyproject.toml project.version is missing")
    scripts = project.get("scripts", {})
    for command, target in EXPECTED_SCRIPTS.items():
        check(
            scripts.get(command) == target,
            f"pyproject.toml project.scripts[{command!r}] must be {target!r}, "
            f"got {scripts.get(command)!r}",
        )
    package_data = (
        pyproject.get("tool", {})
        .get("setuptools", {})
        .get("package-data", {})
    )
    check(
        "tool_manifest.json" in package_data.get("gramps_mcp", []),
        "pyproject.toml [tool.setuptools.package-data] must include "
        "gramps_mcp/tool_manifest.json",
    )

    init_path = ROOT / "src/gramps_mcp/__init__.py"
    try:
        init_text = read_text(init_path)
    except OSError as exc:
        errors.append(f"cannot read {init_path.relative_to(ROOT)}: {exc}")
        init_text = ""
    init_match = re.search(
        r"""^__version__\s*=\s*['"]([^'"]+)['"]""", init_text, re.MULTILINE
    )
    init_version = init_match.group(1) if init_match else None
    check(
        init_version == version,
        f"{init_path.relative_to(ROOT)} __version__ must be {version!r}, "
        f"got {init_version!r}",
    )

    manifest_path = ROOT / "mcpb/manifest.json"
    try:
        manifest = json.loads(read_text(manifest_path))
    except (OSError, json.JSONDecodeError) as exc:
        errors.append(f"cannot read {manifest_path.relative_to(ROOT)}: {exc}")
        manifest = {}
    check(
        manifest.get("name") == "gramps-mcp",
        f"mcpb/manifest.json name must be 'gramps-mcp', "
        f"got {manifest.get('name')!r}",
    )
    check(
        manifest.get("version") == version,
        f"mcpb/manifest.json version must be {version!r}, "
        f"got {manifest.get('version')!r}",
    )

    if args.release_tag:
        tag = args.release_tag.strip()
        tag_version = tag[1:] if tag.startswith("v") else tag
        check(
            tag_version == version,
            f"release tag {tag!r} does not match pyproject.toml version "
            f"{version!r}",
        )
        check(
            manifest.get("version") == tag_version,
            f"release tag {tag!r} does not match mcpb/manifest.json version "
            f"{manifest.get('version')!r}",
        )

    formula_path = ROOT / "Formula/gramps-web-mcp.rb"
    try:
        formula = read_text(formula_path)
    except OSError as exc:
        errors.append(f"cannot read {formula_path.relative_to(ROOT)}: {exc}")
        formula = ""
    errors.extend(formula_source_errors(formula, version))

    for relative in (
        "deploy/nomad/gramps-mcp.nomad.hcl",
        "deploy/nomad/gramps-mcp.vars.hcl.example",
    ):
        path = ROOT / relative
        try:
            text = read_text(path)
        except OSError as exc:
            errors.append(f"cannot read {relative}: {exc}")
            continue
        check(
            f"{GHCR_IMAGE}:{version}" in text,
            f"{relative} must use {GHCR_IMAGE}:{version}",
        )

    release_path = ROOT / ".github/workflows/release.yml"
    try:
        release = read_text(release_path)
    except OSError as exc:
        errors.append(f"cannot read {release_path.relative_to(ROOT)}: {exc}")
        release = ""
    check(
        "pypa/gh-action-pypi-publish" in release,
        ".github/workflows/release.yml must use pypa/gh-action-pypi-publish",
    )
    check(
        re.search(r"id-token:\s*write", release) is not None,
        ".github/workflows/release.yml must grant id-token: write",
    )

    wheel_paths: list[Path] = []
    for pattern in args.wheel:
        matches = sorted(glob.glob(pattern))
        if not matches and Path(pattern).is_file():
            matches = [pattern]
        if not matches:
            errors.append(f"no wheel matches {pattern!r}")
        wheel_paths.extend(Path(match) for match in matches)

    for wheel in wheel_paths:
        errors.extend(wheel_errors(wheel, version))

    if errors:
        print("Packaging checks failed:", file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        return 1

    suffix = f"; checked {len(wheel_paths)} wheel(s)" if wheel_paths else ""
    print(f"Packaging metadata is consistent for {EXPECTED_NAME} {version}{suffix}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

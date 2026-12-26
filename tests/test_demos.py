"""Regression tests for the deterministic terminal-demo harness."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from xml.etree import ElementTree as ET

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "record-demos.py"
DEMOS = ROOT / "demos"
DOCS = ROOT / "docs"
SCENARIOS = (
    "install",
    "search",
    "evidence",
    "privacy-mode",
    "dry-run-writes",
    "undo",
    "gedcom-diff",
)
EXPECTED_ASSETS = frozenset(
    f"{scenario}.{extension}"
    for scenario in SCENARIOS
    for extension in ("cast", "svg")
)
CAST_TIMESTAMP = 1767225600  # 2026-01-01T00:00:00Z
SVG_NAMESPACE = "{http://www.w3.org/2000/svg}"

# Ambient settings that previously crashed the import-time server build or
# changed diff matching. The harness must ignore all of them.
HOSTILE_ENV = {
    "GRAMPS_MCP_IDENTITY_MODE": "per-user",
    "GRAMPS_MCP_DIFF_FUZZY_THRESHOLD": "0.1",
    "GRAMPS_MCP_DIFF_AUTO_MATCH_THRESHOLD": "0.1",
    "GRAMPS_MCP_DIFF_ALLOW_DELETIONS": "true",
    "GRAMPS_MCP_PRIVACY_MODE": "strict",
    "GRAMPS_MCP_ENABLE_WRITES": "true",
    "GRAMPS_MCP_TOOLSETS": "essential",
    "GRAMPS_API_URL": "http://127.0.0.1:9",
    "GRAMPS_USERNAME": "hostile-user",
    "GRAMPS_PASSWORD": "hostile-password",
    "CLAUDECODE": "1",
}

# Independent high-signal scan. The recorder has its own copy; keeping a
# separate test copy ensures the committed assets stay clean even if the
# recorder's scan is accidentally weakened.
SECRET_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{22,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
    re.compile(r"(?i)\bpassword\s*[:=]\s*\S+"),
    re.compile(r"(?i)\bauthorization:\s*\S+"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._-]{12,}"),
)
FORBIDDEN_MARKERS = (
    "SecretPrivateEvent",
    "SecretPrivateLivingEvent",
    "Living /Person/",
    '"first_name": "Living"',
    "Living Person",
    "/home/",
    "/Users/",
    "localhost",
    "127.0.0.1",
    "gramps.test",
)


def _hostile_environment(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env.update(HOSTILE_ENV)
    if extra:
        env.update(extra)
    return env


def _run(
    *args: str, extra_env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=ROOT,
        env=_hostile_environment(extra_env),
        capture_output=True,
        text=True,
        timeout=180,
    )


def _copy_demos(destination: Path) -> Path:
    work = destination / "demos"
    shutil.copytree(DEMOS, work)
    return work


def _cast_output_text(scenario: str) -> str:
    """Return the rendered terminal text from a committed cast."""

    lines = (DEMOS / f"{scenario}.cast").read_text(
        encoding="utf-8"
    ).splitlines()
    return "".join(json.loads(line)[2] for line in lines[1:])


def test_all_seven_scenarios_have_committed_cast_and_svg() -> None:
    actual = {path.name for path in DEMOS.iterdir() if path.is_file()}
    missing = EXPECTED_ASSETS - actual
    assert not missing, f"missing demo assets: {sorted(missing)}"
    for name in sorted(EXPECTED_ASSETS):
        assert (DEMOS / name).stat().st_size > 0, f"empty asset: {name}"


def test_check_passes_under_hostile_gramps_environment() -> None:
    result = _run("--check")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "up to date" in result.stdout


def test_check_ignores_hostile_config_file_and_http_auth(
    tmp_path: Path,
) -> None:
    """A caller config/identity/HTTP setup must not reach the harness."""

    hostile_config = tmp_path / "hostile.env"
    hostile_config.write_text(
        "GRAMPS_MCP_IDENTITY_MODE=per-user\n"
        "GRAMPS_MCP_PRIVACY_MODE=bogus\n"
        "GRAMPS_MCP_DIFF_FUZZY_THRESHOLD=0.1\n"
        "GRAMPS_API_URL=http://127.0.0.1:9\n",
        encoding="utf-8",
    )
    # Also plant a default config under a caller-controlled HOME/XDG path.
    hostile_home = tmp_path / "hostile-home"
    default_config = hostile_home / ".config" / "gramps-mcp" / "gramps.env"
    default_config.parent.mkdir(parents=True)
    default_config.write_text(
        "GRAMPS_MCP_IDENTITY_MODE=per-user\n"
        "GRAMPS_MCP_PRIVACY_MODE=bogus\n",
        encoding="utf-8",
    )
    result = _run(
        "--check",
        extra_env={
            "HOME": str(hostile_home),
            "XDG_CONFIG_HOME": str(hostile_home / ".config"),
            "GRAMPS_MCP_CONFIG": str(hostile_config),
            "GRAMPS_MCP_IDENTITY_MODE": "per-user",
            "GRAMPS_MCP_TRANSPORT": "streamable-http",
            "GRAMPS_MCP_HTTP_TOKEN": "hostile-token",
            "GRAMPS_MCP_HTTP_ISSUER_URL": "https://issuer.example.com",
            "GRAMPS_MCP_PRIVACY_MODE": "bogus",
        },
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "up to date" in result.stdout


def test_regeneration_is_byte_identical_under_hostile_environment(
    tmp_path: Path,
) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"
    # Different hash seeds catch accidental dependence on set/dict iteration
    # order in addition to ordinary run-to-run nondeterminism.
    for output_dir, seed in ((first, "1"), (second, "2")):
        result = _run(
            "--output-dir",
            str(output_dir),
            extra_env={"PYTHONHASHSEED": seed},
        )
        assert result.returncode == 0, result.stdout + result.stderr

    for scenario in SCENARIOS:
        for extension in ("cast", "svg"):
            name = f"{scenario}.{extension}"
            first_bytes = (first / name).read_bytes()
            assert first_bytes == (second / name).read_bytes(), name
            assert first_bytes == (DEMOS / name).read_bytes(), name


def test_committed_casts_are_valid_asciinema_v2() -> None:
    for scenario in SCENARIOS:
        cast_path = DEMOS / f"{scenario}.cast"
        raw = cast_path.read_text(encoding="utf-8")
        assert raw.endswith("\n"), f"{scenario}: missing trailing newline"
        lines = raw.splitlines()
        assert lines, f"{scenario}: empty cast"

        header = json.loads(lines[0])
        assert header["version"] == 2
        assert isinstance(header["width"], int) and header["width"] > 0
        assert isinstance(header["height"], int) and header["height"] > 0
        assert header["timestamp"] == CAST_TIMESTAMP
        assert header["env"] == {
            "SHELL": "/bin/bash",
            "TERM": "xterm-256color",
        }

        assert len(lines) > 1, f"{scenario}: cast has no events"
        previous = 0.0
        for line in lines[1:]:
            event = json.loads(line)
            assert isinstance(event, list) and len(event) == 3
            elapsed, kind, payload = event
            assert isinstance(elapsed, (int, float)) and not isinstance(
                elapsed, bool
            )
            assert elapsed >= previous
            assert kind == "o"
            assert isinstance(payload, str) and payload
            previous = float(elapsed)
        first_event = json.loads(lines[1])
        assert first_event[2].startswith("$ "), scenario


def test_committed_svgs_are_valid_and_render_terminal_text() -> None:
    for scenario in SCENARIOS:
        svg_path = DEMOS / f"{scenario}.svg"
        text = svg_path.read_text(encoding="utf-8")
        root = ET.fromstring(text)
        assert root.tag == f"{SVG_NAMESPACE}svg"
        assert int(root.attrib["width"]) > 0
        assert int(root.attrib["height"]) > 0
        assert root.attrib["viewBox"].startswith("0 0 ")

        title = root.find(f"{SVG_NAMESPACE}title")
        assert title is not None and scenario in (title.text or "")
        desc = root.find(f"{SVG_NAMESPACE}desc")
        assert desc is not None and "terminal demo" in (desc.text or "")

        text_nodes = root.findall(f".//{SVG_NAMESPACE}text")
        assert text_nodes, f"{scenario}: SVG has no terminal text"
        assert any(
            "$" in "".join(node.itertext()) for node in text_nodes
        ), f"{scenario}: SVG has no command prompt"
        assert not root.findall(
            f".//{SVG_NAMESPACE}script"
        ), f"{scenario}: SVG must not contain scripts"


def test_committed_casts_and_svgs_parse() -> None:
    """Keep the original lightweight parse check as a fast smoke test."""

    for scenario in SCENARIOS:
        cast_path = DEMOS / f"{scenario}.cast"
        lines = cast_path.read_text(encoding="utf-8").splitlines()
        header = json.loads(lines[0])
        assert header["version"] == 2
        assert isinstance(header["width"], int)
        assert isinstance(header["height"], int)
        previous = 0.0
        for line in lines[1:]:
            event = json.loads(line)
            assert len(event) == 3
            assert event[1] == "o"
            assert isinstance(event[2], str)
            assert float(event[0]) >= previous
            previous = float(event[0])

        root = ET.parse(DEMOS / f"{scenario}.svg").getroot()
        assert root.tag.endswith("svg")


def test_committed_assets_have_no_secret_or_private_markers() -> None:
    paths = [
        *sorted(DEMOS.glob("*.cast")),
        *sorted(DEMOS.glob("*.svg")),
        DEMOS / "README.md",
        DOCS / "demos.md",
    ]
    for path in paths:
        text = path.read_text(encoding="utf-8")
        for pattern in SECRET_PATTERNS:
            match = pattern.search(text)
            assert match is None, (
                f"{path.relative_to(ROOT)} matches {pattern.pattern!r}: "
                f"{match.group(0)!r}"
            )
        for marker in FORBIDDEN_MARKERS:
            assert marker not in text, (
                f"{path.relative_to(ROOT)} contains {marker!r}"
            )


def test_demos_use_fake_backend_and_fixed_synthetic_data() -> None:
    install = _cast_output_text("install")
    assert "https://gramps.example.com" in install
    assert '"api_version": "3.27.2"' in install
    assert '"gramps_version": "6.0.8"' in install

    search = _cast_output_text("search")
    assert '"handle": "h_person_1"' in search
    assert '"name": "John Smith"' in search

    undo = _cast_output_text("undo")
    assert '"handle": "00000000000000000000000000000005"' in undo
    assert '"write_batch_id": "wb_0000000000000002"' in undo
    assert '"status": "undone"' in undo


def test_demos_are_linked_from_docs_site_and_readme() -> None:
    mkdocs = (ROOT / "mkdocs.yml").read_text(encoding="utf-8")
    assert re.search(r"^\s*-\s*Demos:\s*demos\.md\s*$", mkdocs, re.M), (
        "mkdocs.yml nav does not link demos.md"
    )

    docs_page = DOCS / "demos.md"
    assert docs_page.is_file(), "docs/demos.md is missing"
    docs_text = docs_page.read_text(encoding="utf-8")
    index_text = (DOCS / "index.md").read_text(encoding="utf-8")
    readme_text = (DEMOS / "README.md").read_text(encoding="utf-8")
    assert "demos.md" in index_text
    for scenario in SCENARIOS:
        assert f"{scenario}.cast" in docs_text, scenario
        assert f"{scenario}.svg" in docs_text, scenario
        assert f"{scenario}.cast" in readme_text, scenario
        assert f"{scenario}.svg" in readme_text, scenario


def test_check_detects_drift_without_writing(tmp_path: Path) -> None:
    work = _copy_demos(tmp_path)
    target = work / "search.svg"
    target.write_text(
        target.read_text(encoding="utf-8").replace(
            "</svg>", "<!-- drift -->\n</svg>"
        ),
        encoding="utf-8",
    )
    before = {path.name: path.read_bytes() for path in work.iterdir()}

    result = _run("--check", "--output-dir", str(work))

    assert result.returncode == 1, result.stdout + result.stderr
    assert "search.svg: out of date" in result.stderr
    after = {path.name: path.read_bytes() for path in work.iterdir()}
    assert after == before, "--check must not modify the assets"


def test_check_detects_injected_secrets_and_private_markers(
    tmp_path: Path,
) -> None:
    work = _copy_demos(tmp_path)
    target = work / "privacy-mode.svg"
    injection = (
        "<!-- ghp_" + "a" * 36 + " password=hunter2 "
        'SecretPrivateEvent /home/demo "first_name": "Living" -->'
    )
    target.write_text(
        target.read_text(encoding="utf-8").replace(
            "</svg>", injection + "\n</svg>"
        ),
        encoding="utf-8",
    )

    result = _run("--check", "--output-dir", str(work))

    assert result.returncode == 1, result.stdout + result.stderr
    assert "secret pattern" in result.stderr
    assert "password" in result.stderr
    assert "forbidden marker 'SecretPrivateEvent'" in result.stderr
    assert "forbidden marker '\"first_name\": \"Living\"'" in result.stderr
    assert "forbidden marker '/home/'" in result.stderr


def test_check_detects_missing_asset(tmp_path: Path) -> None:
    work = _copy_demos(tmp_path)
    (work / "undo.cast").unlink()

    result = _run("--check", "--output-dir", str(work))

    assert result.returncode == 1, result.stdout + result.stderr
    assert "missing" in result.stderr
    assert "undo.cast" in result.stderr
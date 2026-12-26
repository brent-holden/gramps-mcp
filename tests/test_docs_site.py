from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
import tomllib
import venv
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest
import yaml  # type: ignore[import-untyped]

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"
QUICKSTARTS = DOCS / "quickstarts"
MANIFEST_PATH = ROOT / "src" / "gramps_mcp" / "tool_manifest.json"
CHECK_DOCS = ROOT / "scripts" / "check-docs.sh"

QUICKSTART_NAMES = (
    "claude-code",
    "claude-desktop",
    "hermes",
    "docker",
    "homebrew",
    "nix",
    "nomad",
)

# Commands each quickstart must document. These are checked against the
# repository artifacts below so the guides cannot drift to nonexistent
# installers or binaries.
QUICKSTART_COMMANDS = {
    "claude-code.md": (
        "claude mcp add --scope user gramps",
        "gramps-mcp-doctor",
    ),
    "claude-desktop.md": (
        "./scripts/build-mcpb.sh",
        "claude_desktop_config.json",
    ),
    "hermes.md": (
        "./hermes/install.sh",
        "hermes mcp test gramps",
    ),
    "docker.md": (
        "install -m 600 .env.example .env",
        "docker compose up -d --build",
        "docker build -t gramps-mcp",
        "docker run",
    ),
    "homebrew.md": (
        "brew install --build-from-source",
        "$(brew --prefix)/bin/gramps-mcp",
    ),
    "nix.md": (
        "nix build .#gramps-web-mcp",
        "./result/bin/gramps-mcp",
    ),
    "nomad.md": (
        "nomad volume create",
        "nomad var put",
        "nomad job run",
    ),
}

QUICKSTART_ARTIFACTS = (
    "Formula/gramps-web-mcp.rb",
    "hermes/install.sh",
    "hermes/install-nomad.sh",
    "scripts/build-mcpb.sh",
    "mcpb/manifest.json",
    "flake.nix",
    "Dockerfile",
    ".env.example",
    "deploy/nomad/README.md",
    "deploy/nomad/gramps-mcp.nomad.hcl",
    "deploy/nomad/gramps-mcp-config.volume.hcl.example",
    "deploy/nomad/gramps-mcp.vars.hcl.example",
)

REQUIRED_NAV_SECTIONS = {
    "Home",
    "Quickstarts",
    "Guides",
    "Tool reference",
    "Interoperability",
    "Performance",
    "Security",
}

REQUIRED_NAV_PAGES = {
    "index.md",
    "quickstarts/claude-code.md",
    "quickstarts/claude-desktop.md",
    "quickstarts/hermes.md",
    "quickstarts/docker.md",
    "quickstarts/homebrew.md",
    "quickstarts/nix.md",
    "quickstarts/nomad.md",
    "privacy.md",
    "write-safety.md",
    "troubleshooting.md",
    "client-profiles.md",
    "operations.md",
    "upgrades.md",
    "disaster-recovery.md",
    "tool-reference.md",
    "gedcom-interoperability.md",
    "gedcom-7-support.md",
    "csv-interoperability.md",
    "gedcomx.md",
    "dna-media-sync.md",
    "performance.md",
    "security/index.md",
    "security/identity-design.md",
    "security/threat-model.md",
}

REQUIRED_SITE_PAGES = [
    "index.html",
    "tool-catalog.json",
    "security/index.html",
    "tool-reference/index.html",
    "privacy/index.html",
    "write-safety/index.html",
    "troubleshooting/index.html",
    "client-profiles/index.html",
    "operations/index.html",
    "upgrades/index.html",
    "disaster-recovery/index.html",
    "performance/index.html",
    "gedcom-interoperability/index.html",
    "gedcom-7-support/index.html",
    "csv-interoperability/index.html",
    "gedcomx/index.html",
    "dna-media-sync/index.html",
    "security/identity-design/index.html",
    "security/threat-model/index.html",
]
REQUIRED_SITE_PAGES += [
    f"quickstarts/{name}/index.html" for name in QUICKSTART_NAMES
]

SECRET_SAMPLES = (
    "-----BEGIN RSA PRIVATE KEY-----",
    "ghp_" + "a" * 36,
    "github_pat_" + "a" * 22,
    "AKIA" + "A" * 16,
    "xoxb-" + "a" * 10,
    "AIza" + "a" * 35,
)


def load_manifest() -> dict:
    return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))


def iter_nav_values(node: object) -> list[str]:
    values: list[str] = []
    if isinstance(node, str):
        values.append(node)
    elif isinstance(node, list):
        for item in node:
            values.extend(iter_nav_values(item))
    elif isinstance(node, dict):
        for value in node.values():
            values.extend(iter_nav_values(value))
    return values


def check_docs_secret_patterns() -> list[str]:
    """Read the exact high-signal patterns used by scripts/check-docs.sh."""
    text = CHECK_DOCS.read_text(encoding="utf-8")
    match = re.search(r"SECRET_PATTERNS=\(\n(.*?)\n\)", text, re.DOTALL)
    assert match is not None, "SECRET_PATTERNS array missing from check-docs.sh"
    patterns = [
        line.strip()[1:-1]
        for line in match.group(1).splitlines()
        if line.strip().startswith("'") and line.strip().endswith("'")
    ]
    assert patterns, "no secret patterns parsed from check-docs.sh"
    return patterns


def test_docs_dependencies_are_installed() -> None:
    """The docs lane must fail loudly, never skip, without MkDocs."""
    assert importlib.util.find_spec("mkdocs") is not None, (
        "MkDocs is required for tests/test_docs_site.py; install the docs "
        "extra with: python -m pip install -e '.[dev,docs]'"
    )
    assert importlib.util.find_spec("material") is not None, (
        "MkDocs Material is required for tests/test_docs_site.py; install "
        "the docs extra with: python -m pip install -e '.[dev,docs]'"
    )


def test_mkdocs_config_exists_and_nav_covers_required_sections() -> None:
    config_path = ROOT / "mkdocs.yml"
    assert config_path.is_file(), "mkdocs.yml is missing"
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))

    assert config["docs_dir"] == "docs"
    assert config["theme"]["name"] == "material"

    nav = config["nav"]
    top_level = {
        next(iter(item)) for item in nav if isinstance(item, dict) and item
    }
    missing_sections = REQUIRED_NAV_SECTIONS - top_level
    assert not missing_sections, (
        f"mkdocs.yml nav missing sections: {sorted(missing_sections)}"
    )

    targets = set(iter_nav_values(nav))
    missing_pages = REQUIRED_NAV_PAGES - targets
    assert not missing_pages, (
        f"mkdocs.yml nav missing pages: {sorted(missing_pages)}"
    )

    for target in targets:
        if "://" in target or target.startswith("#"):
            continue
        assert (DOCS / target).is_file(), f"nav target does not exist: {target}"


def test_all_seven_quickstarts_exist() -> None:
    for name in QUICKSTART_NAMES:
        path = QUICKSTARTS / f"{name}.md"
        assert path.is_file(), f"missing quickstart: {path.name}"
        assert path.read_text(encoding="utf-8").strip(), f"empty: {path.name}"


def test_quickstarts_reference_real_commands_and_artifacts() -> None:
    for filename, needles in QUICKSTART_COMMANDS.items():
        text = (QUICKSTARTS / filename).read_text(encoding="utf-8")
        for needle in needles:
            assert needle in text, f"{filename}: missing command {needle!r}"
    for relative in QUICKSTART_ARTIFACTS:
        assert (ROOT / relative).exists(), (
            f"quickstart references missing artifact: {relative}"
        )


def test_quickstarts_only_reference_tools_in_the_manifest() -> None:
    tools = set(load_manifest()["tools"])
    # Package/parameter names that share the gramps_ prefix but are not tools.
    allowed_non_tools = {"gramps_mcp", "gramps_id"}
    for path in sorted(QUICKSTARTS.glob("*.md")):
        tokens = set(
            re.findall(
                r"\bgramps_[a-z][a-z0-9_]*",
                path.read_text(encoding="utf-8"),
            )
        )
        unknown = tokens - tools - allowed_non_tools
        assert not unknown, (
            f"{path.name}: references names absent from tool_manifest.json: "
            f"{sorted(unknown)}"
        )


def test_quickstarts_use_gramps_get_not_gramps_get_person() -> None:
    for path in sorted(QUICKSTARTS.glob("*.md")):
        text = path.read_text(encoding="utf-8")
        assert re.search(r"\bgramps_get_person\b", text) is None, (
            f"{path.name}: gramps_get_person is not a registered tool"
        )

    desktop = (QUICKSTARTS / "claude-desktop.md").read_text(encoding="utf-8")
    assert "`gramps_search`" in desktop
    assert "`gramps_get`" in desktop


def test_documented_tool_counts_match_manifest() -> None:
    manifest = load_manifest()
    total = len(manifest["tools"])
    counts = {
        name: profile["counts"]
        for name, profile in manifest["profiles"].items()
    }

    expected = {
        "README.md": [
            f"{total} tools",
            f"{total} total",
            f"{counts['legacy']['read_only']}-tool read-only",
            f"{counts['claude-code']['read_only']}-tool `claude-code`",
            f"{counts['hermes']['read_only']} tools",
            f"| {counts['generic']['read_only']} | "
            f"{counts['generic']['writes']} | {counts['generic']['admin']} |",
            f"| {counts['claude-desktop']['read_only']} | "
            f"{counts['claude-desktop']['writes']} | "
            f"{counts['claude-desktop']['admin']} |",
            f"| {counts['claude-code']['read_only']} | "
            f"{counts['claude-code']['writes']} | "
            f"{counts['claude-code']['admin']} |",
            f"| {counts['hermes']['read_only']} | "
            f"{counts['hermes']['writes']} | {counts['hermes']['admin']} |",
            f"| {counts['legacy']['read_only']} | "
            f"{counts['legacy']['writes']} | {counts['legacy']['admin']} |",
        ],
        "docs/index.md": [
            f"{total} tools",
            f"{counts['generic']['read_only']}-tool read-only essential surface",
        ],
        "docs/quickstarts/claude-code.md": [
            f"{counts['claude-code']['read_only']}-tool `claude-code`",
        ],
        "docs/quickstarts/hermes.md": [
            f"{counts['hermes']['read_only']} read-only tools",
            f"{counts['hermes']['read_only']} tools",
        ],
        "docs/troubleshooting.md": [
            f"({counts['claude-code']['read_only']} tools)",
            f"{counts['hermes']['read_only']}-tool read-only",
        ],
        "hermes/README.md": [
            f"{counts['hermes']['read_only']} read-only tools",
            f"{counts['hermes']['admin']} tools",
            f"**{counts['hermes']['read_only']} tools**",
        ],
    }

    for filename, needles in expected.items():
        text = (ROOT / filename).read_text(encoding="utf-8")
        for needle in needles:
            assert needle in text, f"{filename}: missing {needle!r}"


def test_tool_reference_generation_is_current() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "gramps_mcp.tool_docs", "--check"],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, (
        f"tool reference is stale\nstdout:\n{result.stdout}\n"
        f"stderr:\n{result.stderr}"
    )
    assert "up to date" in result.stdout


def test_docs_extra_is_declared_in_pyproject() -> None:
    pyproject = tomllib.loads(
        (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    )
    docs_extra = pyproject["project"]["optional-dependencies"]["docs"]
    assert any(
        dependency.startswith("mkdocs-material") for dependency in docs_extra
    ), f"docs extra does not include mkdocs-material: {docs_extra}"


def test_site_directory_is_gitignored() -> None:
    lines = [
        line.strip()
        for line in (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    ]
    assert "site/" in lines, ".gitignore does not ignore site/"


def test_docker_quickstart_uses_mode_600_for_env_file() -> None:
    text = (QUICKSTARTS / "docker.md").read_text(encoding="utf-8")
    assert "install -m 600 .env.example .env" in text
    assert "0600" in text
    assert re.search(r"^\s*cp\s+\.env\.example\s+\.env\s*$", text, re.M) is None


@pytest.fixture(scope="module")
def built_site(tmp_path_factory: pytest.TempPathFactory) -> Path:
    site = tmp_path_factory.mktemp("docs-site")
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "mkdocs",
            "build",
            "--strict",
            "--clean",
            "--site-dir",
            str(site),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, (
        f"strict MkDocs build failed\nstdout:\n{result.stdout}\n"
        f"stderr:\n{result.stderr}"
    )
    return site


def test_strict_build_contains_required_pages(built_site: Path) -> None:
    missing = [
        page for page in REQUIRED_SITE_PAGES if not (built_site / page).is_file()
    ]
    assert not missing, f"strict build missing pages: {missing}"


class LinkCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.refs: list[str] = []

    def handle_starttag(
        self, tag: str, attrs: list[tuple[str, str | None]]
    ) -> None:
        for key, value in attrs:
            if key in {"href", "src"} and value:
                self.refs.append(value)


def resolve_target(site: Path, page: Path, ref: str) -> tuple[Path, str] | None:
    parts = urlsplit(ref)
    if parts.scheme or parts.netloc or ref.startswith("//"):
        return None
    path = unquote(parts.path)
    if not path:
        return page, parts.fragment
    if path.startswith("/"):
        target = site / path.lstrip("/")
    else:
        target = page.parent / path
    target = target.resolve()
    if target.is_dir() or not target.suffix:
        target = target / "index.html"
    return target, parts.fragment


def test_strict_build_has_no_broken_internal_links_or_anchors(
    built_site: Path,
) -> None:
    errors: list[str] = []
    pages = sorted(built_site.rglob("*.html"))
    assert pages, "strict build produced no HTML pages"

    for page in pages:
        parser = LinkCollector()
        parser.feed(page.read_text(encoding="utf-8"))
        for ref in parser.refs:
            resolved = resolve_target(built_site, page, ref)
            if resolved is None:
                continue
            target, fragment = resolved
            try:
                target.relative_to(built_site)
            except ValueError:
                errors.append(f"{page.relative_to(built_site)}: escapes site: {ref}")
                continue
            if not target.is_file():
                errors.append(
                    f"{page.relative_to(built_site)}: missing target: {ref}"
                )
                continue
            if fragment and target.suffix == ".html":
                html = target.read_text(encoding="utf-8")
                if (
                    f'id="{fragment}"' not in html
                    and f"id='{fragment}'" not in html
                ):
                    errors.append(
                        f"{page.relative_to(built_site)}: "
                        f"missing anchor #{fragment}: {ref}"
                    )

    assert not errors, "broken internal links:\n" + "\n".join(errors[:100])


def test_check_docs_secret_scan_patterns_detect_high_signal_tokens() -> None:
    patterns = check_docs_secret_patterns()
    assert len(patterns) >= 6, f"unexpected secret pattern set: {patterns}"
    for sample in SECRET_SAMPLES:
        assert any(re.search(pattern, sample) for pattern in patterns), (
            f"no check-docs.sh pattern detects sample {sample!r}"
        )


def test_docs_sources_have_no_high_signal_secrets() -> None:
    patterns = check_docs_secret_patterns()
    sources = [
        *DOCS.rglob("*.md"),
        *DOCS.rglob("*.json"),
        ROOT / "README.md",
        ROOT / "hermes" / "README.md",
        ROOT / "mkdocs.yml",
    ]
    for path in sources:
        text = path.read_text(encoding="utf-8")
        for pattern in patterns:
            match = re.search(pattern, text)
            assert match is None, (
                f"{path.relative_to(ROOT)} matches {pattern!r}: "
                f"{match.group(0)!r}"
            )


def test_built_site_has_no_high_signal_secrets(built_site: Path) -> None:
    patterns = check_docs_secret_patterns()
    excluded_suffixes = {".png", ".jpg", ".jpeg", ".gif", ".webp"}
    for path in built_site.rglob("*"):
        if not path.is_file() or path.suffix.lower() in excluded_suffixes:
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        for pattern in patterns:
            match = re.search(pattern, text)
            assert match is None, (
                f"{path.relative_to(built_site)} matches {pattern!r}: "
                f"{match.group(0)!r}"
            )


def test_check_docs_script_passes_with_docs_extra() -> None:
    env = os.environ.copy()
    env["PYTHON"] = sys.executable
    result = subprocess.run(
        [str(CHECK_DOCS)],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, (
        f"check-docs.sh failed\nstdout:\n{result.stdout}\n"
        f"stderr:\n{result.stderr}"
    )
    assert "Documentation checks passed." in result.stdout


def test_check_docs_script_fails_when_mkdocs_is_missing(
    tmp_path: Path,
) -> None:
    """Simulate a Python environment without the docs extra."""
    env_dir = tmp_path / "venv-without-docs"
    venv.EnvBuilder(with_pip=False).create(env_dir)
    bin_dir = "Scripts" if os.name == "nt" else "bin"
    executable = "python.exe" if os.name == "nt" else "python"
    bare_python = env_dir / bin_dir / executable
    assert bare_python.exists(), "failed to create a bare test venv"

    env = os.environ.copy()
    env["PYTHON"] = str(bare_python)
    result = subprocess.run(
        [str(CHECK_DOCS)],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1, (
        "check-docs.sh must fail (not skip) when MkDocs is missing\n"
        f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )
    assert "Missing documentation dependencies" in result.stderr
    assert "mkdocs" in result.stderr
    assert "Documentation checks passed." not in result.stdout


def markdown_section(text: str, start_heading: str, end_heading: str) -> str:
    start = text.index(start_heading)
    end = text.index(end_heading, start)
    return text[start:end]


def test_homebrew_runbook_requires_clean_host_or_uninstall_first() -> None:
    """The external runbook must not allow a checkout-tap false pass."""
    releasing = (ROOT / "RELEASING.md").read_text(encoding="utf-8")
    section = markdown_section(releasing, "## 11.", "## 12.")
    assert "clean Homebrew host" in section
    uninstall = "brew uninstall brent-holden/gramps-web-mcp/gramps-web-mcp"
    untap = "brew untap brent-holden/gramps-web-mcp"
    assert uninstall in section
    assert untap in section
    assert section.index(uninstall) < section.index(untap)
    assert "do not proceed while the tap still points" in section
    assert "--retap" in section
    assert "only after the formula is" in section
    assert (
        re.search(
            r"skip\w*.{0,60}untap|untap.{0,60}skip\w*",
            section,
            re.IGNORECASE | re.DOTALL,
        )
        is None
    ), "runbook must not suggest skipping the untap step"


@pytest.mark.parametrize("relative", ["README.md", "docs/quickstarts/homebrew.md"])
def test_homebrew_docs_cover_source_match_and_uninstall_first(
    relative: str,
) -> None:
    text = (ROOT / relative).read_text(encoding="utf-8")
    assert "source matches" in text
    assert "brew uninstall brent-holden/gramps-web-mcp/gramps-web-mcp" in text
    assert "brew untap brent-holden/gramps-web-mcp" in text
    assert "--retap" in text
    assert (
        "--tap-url https://github.com/brent-holden/homebrew-gramps-web-mcp" in text
    )
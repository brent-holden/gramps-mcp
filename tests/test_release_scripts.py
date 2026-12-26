from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import re
import shutil
import subprocess
import sys
import textwrap
import tomllib
import urllib.error
import zipfile
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
VERIFY_HOMEBREW = SCRIPTS / "verify-homebrew.sh"
HOMEBREW_TAP = "brent-holden/gramps-web-mcp"
HOMEBREW_FORMULA = "gramps-web-mcp"
HOMEBREW_REF = f"{HOMEBREW_TAP}/{HOMEBREW_FORMULA}"
DEDICATED_TAP_URL = "https://github.com/brent-holden/homebrew-gramps-web-mcp"


def current_version() -> str:
    return tomllib.loads((ROOT / "pyproject.toml").read_text())["project"][
        "version"
    ]


def load_script(name: str) -> Any:
    path = SCRIPTS / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def check_packaging() -> Any:
    return load_script("check-packaging")


@pytest.fixture(scope="module")
def refresh_formula() -> Any:
    return load_script("refresh-formula")


@pytest.fixture(scope="module")
def bump_version() -> Any:
    return load_script("bump-version")


def make_wheel(
    path: Path,
    *,
    name: str,
    version: str,
    entry_points: str,
    include_manifest: bool = True,
) -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            f"gramps_web_mcp-{version}.dist-info/METADATA",
            f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n",
        )
        archive.writestr(
            f"gramps_web_mcp-{version}.dist-info/entry_points.txt", entry_points
        )
        if include_manifest:
            archive.writestr("gramps_mcp/tool_manifest.json", "{}\n")
    return path


GOOD_ENTRY_POINTS = """[console_scripts]
gramps-mcp = gramps_mcp.server:main
gramps-mcp-doctor = gramps_mcp.doctor:run_doctor
gramps-mcp-tool-docs = gramps_mcp.tool_docs:main
gramps-mcp-credentials = gramps_mcp.credentials_cli:main
"""


def test_check_packaging_accepts_current_tree():
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"][
        "version"
    ]
    result = subprocess.run(
        [
            sys.executable,
            "scripts/check-packaging.py",
            "--release-tag",
            f"v{version}",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


def test_check_packaging_rejects_mismatched_release_tag():
    result = subprocess.run(
        [sys.executable, "scripts/check-packaging.py", "--release-tag", "v9.9.9"],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert "does not match" in result.stderr


def test_formula_accepts_github_tag_and_pypi_urls(check_packaging):
    github = f"""class GrampsWebMcp < Formula
  url "{check_packaging.GITHUB_TAG_URL.format(version="0.6.0")}"
  version "0.6.0"
  sha256 "{"a" * 64}"
end
"""
    pypi = """class GrampsWebMcp < Formula
  url "https://files.pythonhosted.org/packages/ab/cd/gramps_web_mcp-0.6.0.tar.gz"
  version "0.6.0"
  sha256 "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
end
"""
    assert check_packaging.formula_source_errors(github, "0.6.0") == []
    assert check_packaging.formula_source_errors(pypi, "0.6.0") == []


def test_formula_rejects_missing_sdist_filename(check_packaging):
    formula = """class GrampsWebMcp < Formula
  url "https://example.com/gramps-mcp.tar.gz"
  version "0.6.0"
  sha256 "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
end
"""
    errors = check_packaging.formula_source_errors(formula, "0.6.0")
    assert any("url must reference" in error for error in errors)


def test_formula_rejects_bad_version_and_sha(check_packaging):
    formula = """class GrampsWebMcp < Formula
  url "https://github.com/brent-holden/gramps-web-mcp/archive/refs/tags/v0.6.0.tar.gz"
  version "0.5.0"
  sha256 "not-a-sha"
end
"""
    errors = check_packaging.formula_source_errors(formula, "0.6.0")
    assert any("version must be" in error for error in errors)
    assert any("sha256" in error for error in errors)


def test_formula_rejects_all_zero_sha(check_packaging):
    formula = f"""class GrampsWebMcp < Formula
  url "https://github.com/brent-holden/gramps-web-mcp/archive/refs/tags/v0.6.0.tar.gz"
  version "0.6.0"
  sha256 "{"0" * 64}"
end
"""
    errors = check_packaging.formula_source_errors(formula, "0.6.0")
    assert any("all-zero" in error for error in errors)


def test_wheel_metadata_and_entry_points(check_packaging, tmp_path):
    good = make_wheel(
        tmp_path / "good.whl",
        name="gramps-web-mcp",
        version="0.6.0",
        entry_points=GOOD_ENTRY_POINTS,
    )
    assert check_packaging.wheel_errors(good, "0.6.0") == []

    bad = make_wheel(
        tmp_path / "bad.whl",
        name="wrong-name",
        version="9.9.9",
        entry_points="[console_scripts]\ngramps-mcp = wrong:main\n",
    )
    errors = check_packaging.wheel_errors(bad, "0.6.0")
    assert any("METADATA Name" in error for error in errors)
    assert any("METADATA Version" in error for error in errors)
    assert any("gramps-mcp-doctor" in error for error in errors)
    assert any("gramps-mcp" in error for error in errors)


def test_wheel_missing_entry_points(check_packaging, tmp_path):
    wheel = tmp_path / "no-entry.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr(
            "gramps_web_mcp-0.6.0.dist-info/METADATA",
            "Name: gramps-web-mcp\nVersion: 0.6.0\n",
        )
        archive.writestr("gramps_mcp/tool_manifest.json", "{}\n")
    errors = check_packaging.wheel_errors(wheel, "0.6.0")
    assert any("entry_points.txt" in error for error in errors)


def test_wheel_missing_tool_manifest(check_packaging, tmp_path):
    wheel = make_wheel(
        tmp_path / "no-manifest.whl",
        name="gramps-web-mcp",
        version="0.6.0",
        entry_points=GOOD_ENTRY_POINTS,
        include_manifest=False,
    )
    errors = check_packaging.wheel_errors(wheel, "0.6.0")
    assert any("tool_manifest.json" in error for error in errors)


def pypi_metadata(version: str, payload: bytes, *, sha: str | None = None) -> dict:
    return {
        "info": {"version": version},
        "urls": [
            {
                "packagetype": "sdist",
                "url": (
                    "https://files.pythonhosted.org/packages/ab/cd/"
                    f"gramps_web_mcp-{version}.tar.gz"
                ),
                "digests": {
                    "sha256": sha or hashlib.sha256(payload).hexdigest()
                },
            }
        ],
    }


def write_formula(
    path: Path, *, version: str | None = None, url: str, sha: str
) -> None:
    version = version or current_version()
    path.write_text(
        f"""class GrampsWebMcp < Formula
  url "{url}"
  version "{version}"
  sha256 "{sha}"
end
""",
        encoding="utf-8",
    )


def test_refresh_formula_updates_url_version_and_sha(
    refresh_formula, monkeypatch, tmp_path
):
    version = current_version()
    payload = b"published sdist"
    metadata = pypi_metadata(version, payload)
    formula = tmp_path / "gramps-web-mcp.rb"
    write_formula(
        formula,
        version="0.0.1",
        url="https://github.com/brent-holden/gramps-web-mcp/archive/refs/tags/v0.0.1.tar.gz",
        sha="a" * 64,
    )
    responses = iter(
        [json.dumps(metadata).encode(), payload]
    )
    monkeypatch.setattr(refresh_formula, "fetch", lambda *a, **k: next(responses))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "refresh-formula.py",
            "--version",
            version,
            "--formula",
            str(formula),
        ],
    )
    assert refresh_formula.main() == 0
    text = formula.read_text()
    assert f'version "{version}"' in text
    assert f"gramps_web_mcp-{version}.tar.gz" in text
    assert hashlib.sha256(payload).hexdigest() in text


def test_refresh_formula_check_mode(refresh_formula, monkeypatch, tmp_path):
    version = current_version()
    payload = b"published sdist"
    sha = hashlib.sha256(payload).hexdigest()
    metadata = pypi_metadata(version, payload)
    url = metadata["urls"][0]["url"]
    formula = tmp_path / "gramps-web-mcp.rb"
    write_formula(formula, version=version, url=url, sha=sha)
    monkeypatch.setattr(
        refresh_formula,
        "fetch",
        lambda *a, **k: json.dumps(metadata).encode()
        if "pypi.org" in a[0]
        else payload,
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "refresh-formula.py",
            "--version",
            version,
            "--formula",
            str(formula),
            "--check",
        ],
    )
    assert refresh_formula.main() == 0

    write_formula(formula, version=version, url=url, sha="0" * 64)
    assert refresh_formula.main() == 1


def test_refresh_formula_rejects_sha_mismatch(
    refresh_formula, monkeypatch, tmp_path
):
    version = current_version()
    payload = b"published sdist"
    # A valid non-zero digest that does not match the payload, so validation
    # passes and the download reaches the SHA-256 comparison.
    metadata = pypi_metadata(version, payload, sha="ab" * 32)
    responses = iter([json.dumps(metadata).encode(), payload])
    monkeypatch.setattr(refresh_formula, "fetch", lambda *a, **k: next(responses))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "refresh-formula.py",
            "--version",
            version,
            "--formula",
            str(tmp_path / "formula.rb"),
        ],
    )
    with pytest.raises(SystemExit, match="SHA-256"):
        refresh_formula.main()


def test_refresh_formula_rejects_version_mismatch(refresh_formula, monkeypatch):
    monkeypatch.setattr(
        sys, "argv", ["refresh-formula.py", "--version", "9.9.9"]
    )
    with pytest.raises(SystemExit, match="does not match"):
        refresh_formula.main()


def test_refresh_formula_validates_pypi_metadata(refresh_formula):
    payload = b"sdist"
    valid = pypi_metadata("0.6.0", payload)
    url, sha = refresh_formula.sdist_from_metadata(valid, "0.6.0")
    assert url.endswith("gramps_web_mcp-0.6.0.tar.gz")
    assert sha == hashlib.sha256(payload).hexdigest()

    wrong_version = pypi_metadata("0.6.0", payload)
    wrong_version["info"]["version"] = "0.5.0"
    with pytest.raises(SystemExit, match="does not match"):
        refresh_formula.sdist_from_metadata(wrong_version, "0.6.0")

    bad_url = pypi_metadata("0.6.0", payload)
    bad_url["urls"][0]["url"] = "http://example.com/gramps_web_mcp-0.6.0.tar.gz"
    with pytest.raises(SystemExit, match="HTTPS"):
        refresh_formula.sdist_from_metadata(bad_url, "0.6.0")

    bad_digest = pypi_metadata("0.6.0", payload)
    bad_digest["urls"][0]["digests"]["sha256"] = "xyz"
    with pytest.raises(SystemExit, match="sha256"):
        refresh_formula.sdist_from_metadata(bad_digest, "0.6.0")


def test_fetch_retries_404_then_succeeds(refresh_formula, monkeypatch):
    calls = {"count": 0}

    def fake_urlopen(request, timeout):
        calls["count"] += 1
        if calls["count"] < 3:
            raise urllib.error.HTTPError(
                request.full_url, 404, "not found", {}, None
            )
        return io.BytesIO(b"ok")

    monkeypatch.setattr(refresh_formula.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(refresh_formula.time, "sleep", lambda _seconds: None)
    assert refresh_formula.fetch("https://pypi.org/x", attempts=5, delay=0) == b"ok"
    assert calls["count"] == 3


def test_fetch_does_not_retry_403(refresh_formula, monkeypatch):
    calls = {"count": 0}

    def fake_urlopen(request, timeout):
        calls["count"] += 1
        raise urllib.error.HTTPError(
            request.full_url, 403, "forbidden", {}, None
        )

    monkeypatch.setattr(refresh_formula.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(refresh_formula.time, "sleep", lambda _seconds: None)
    with pytest.raises(SystemExit, match="could not fetch"):
        refresh_formula.fetch("https://pypi.org/x", attempts=5, delay=0)
    assert calls["count"] == 1


VERSIONED_FILES = (
    "pyproject.toml",
    "src/gramps_mcp/__init__.py",
    "mcpb/manifest.json",
    "Formula/gramps-web-mcp.rb",
    "deploy/nomad/gramps-mcp.nomad.hcl",
    "deploy/nomad/gramps-mcp.vars.hcl.example",
)


def copy_versioned_tree(destination: Path) -> None:
    for relative in VERSIONED_FILES:
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / relative, target)


def snapshot_versioned_tree(root: Path) -> dict[str, str]:
    """Capture every versioned file so tests can prove no writes occurred."""
    return {
        relative: (root / relative).read_text(encoding="utf-8")
        for relative in VERSIONED_FILES
    }


def rewrite_versioned_tree(
    root: Path,
    version: str,
    *,
    formula_url: str,
    formula_sha: str,
) -> None:
    """Force a copied tree into an explicit pre-bump state.

    The fixture must not depend on the checkout's current version or on
    whether the formula currently points at a GitHub tag or a refreshed PyPI
    sdist.
    """

    def replace(path: Path, pattern: str, replacement: str) -> None:
        text = path.read_text()
        updated, count = re.subn(
            pattern, replacement, text, count=1, flags=re.MULTILINE
        )
        assert count == 1, f"could not rewrite {path}"
        path.write_text(updated)

    replace(
        root / "pyproject.toml",
        r'^version\s*=\s*"([^"]+)"',
        rf'version = "{version}"',
    )
    replace(
        root / "src/gramps_mcp/__init__.py",
        r"^(__version__\s*=\s*['\"])[^'\"]+(['\"])",
        rf'\g<1>{version}\g<2>',
    )
    replace(
        root / "mcpb/manifest.json",
        r'^(\s*"version"\s*:\s*")[^"]+(")',
        rf'\g<1>{version}\g<2>',
    )
    formula = root / "Formula/gramps-web-mcp.rb"
    replace(
        formula,
        r'^(\s*version\s+")[^"]+(")',
        rf'\g<1>{version}\g<2>',
    )
    replace(
        formula,
        r'^(\s*url\s+")[^"]+(")',
        rf'\g<1>{formula_url}\g<2>',
    )
    replace(
        formula,
        r'^(\s*sha256\s+")[^"]+(")',
        rf'\g<1>{formula_sha}\g<2>',
    )
    for relative in (
        "deploy/nomad/gramps-mcp.nomad.hcl",
        "deploy/nomad/gramps-mcp.vars.hcl.example",
    ):
        replace(
            root / relative,
            r"(ghcr\.io/brent-holden/gramps-web-mcp:)[^\"\s]+",
            rf"\g<1>{version}",
        )


PRE_BUMP_VERSION = "0.6.0"
PRE_BUMP_PYPI_URL = (
    "https://files.pythonhosted.org/packages/ab/cd/"
    f"gramps_web_mcp-{PRE_BUMP_VERSION}.tar.gz"
)
USABLE_SHA = "a" * 64


def pypi_formula_url(version: str) -> str:
    return (
        "https://files.pythonhosted.org/packages/ab/cd/"
        f"gramps_web_mcp-{version}.tar.gz"
    )


def test_bump_version_updates_all_files(bump_version, monkeypatch, tmp_path):
    copy_versioned_tree(tmp_path)
    rewrite_versioned_tree(
        tmp_path,
        PRE_BUMP_VERSION,
        formula_url=PRE_BUMP_PYPI_URL,
        formula_sha=USABLE_SHA,
    )
    monkeypatch.setattr(
        sys, "argv", ["bump-version.py", "0.7.0", "--root", str(tmp_path)]
    )
    assert bump_version.main() == 0

    assert 'version = "0.7.0"' in (tmp_path / "pyproject.toml").read_text()
    assert '__version__ = "0.7.0"' in (
        tmp_path / "src/gramps_mcp/__init__.py"
    ).read_text()
    assert '"version": "0.7.0"' in (
        tmp_path / "mcpb/manifest.json"
    ).read_text()
    formula = (tmp_path / "Formula/gramps-web-mcp.rb").read_text()
    assert 'version "0.7.0"' in formula
    assert "archive/refs/tags/v0.7.0.tar.gz" in formula
    assert f'sha256 "{USABLE_SHA}"' in formula
    assert 'sha256 "' + "0" * 64 + '"' not in formula
    for relative in (
        "deploy/nomad/gramps-mcp.nomad.hcl",
        "deploy/nomad/gramps-mcp.vars.hcl.example",
    ):
        assert "ghcr.io/brent-holden/gramps-web-mcp:0.7.0" in (
            tmp_path / relative
        ).read_text()


def test_bump_version_transition_repoints_prebumped_pypi_formula(
    bump_version, monkeypatch, tmp_path
):
    """A real transition must not leave a pre-bumped PyPI URL in place."""
    copy_versioned_tree(tmp_path)
    target = "0.7.0"
    prebumped_sha = "b" * 64
    rewrite_versioned_tree(
        tmp_path,
        PRE_BUMP_VERSION,
        formula_url=pypi_formula_url(target),
        formula_sha=prebumped_sha,
    )
    monkeypatch.setattr(
        sys, "argv", ["bump-version.py", target, "--root", str(tmp_path)]
    )
    assert bump_version.main() == 0

    formula = (tmp_path / "Formula/gramps-web-mcp.rb").read_text()
    assert f'version "{target}"' in formula
    assert f"archive/refs/tags/v{target}.tar.gz" in formula
    assert f"gramps_web_mcp-{target}.tar.gz" not in formula
    assert f'sha256 "{prebumped_sha}"' in formula


def test_bump_version_dry_run_writes_nothing(
    bump_version, monkeypatch, tmp_path, capsys
):
    copy_versioned_tree(tmp_path)
    rewrite_versioned_tree(
        tmp_path,
        "0.7.0",
        formula_url=pypi_formula_url("0.7.0"),
        formula_sha=USABLE_SHA,
    )
    before = snapshot_versioned_tree(tmp_path)
    monkeypatch.setattr(
        sys,
        "argv",
        ["bump-version.py", "0.7.0rc1", "--root", str(tmp_path), "--dry-run"],
    )
    assert bump_version.main() == 0
    assert snapshot_versioned_tree(tmp_path) == before
    output = capsys.readouterr().out
    assert "Would update 6 file(s) to 0.7.0rc1" in output


@pytest.mark.parametrize("url_form", ["github_tag", "pypi_sdist"])
def test_bump_version_same_version_preserves_formula(
    bump_version, monkeypatch, tmp_path, url_form
):
    """A same-version rerun must keep either accepted formula URL form."""
    copy_versioned_tree(tmp_path)
    version = current_version()
    if url_form == "github_tag":
        formula_url = bump_version.GITHUB_TAG_URL.format(version=version)
    else:
        formula_url = pypi_formula_url(version)
    rewrite_versioned_tree(
        tmp_path,
        version,
        formula_url=formula_url,
        formula_sha=USABLE_SHA,
    )
    before = snapshot_versioned_tree(tmp_path)
    monkeypatch.setattr(
        sys, "argv", ["bump-version.py", version, "--root", str(tmp_path)]
    )
    assert bump_version.main() == 0
    assert snapshot_versioned_tree(tmp_path) == before
    # A second identical invocation must also be a no-op.
    assert bump_version.main() == 0
    assert snapshot_versioned_tree(tmp_path) == before
    assert formula_url in before["Formula/gramps-web-mcp.rb"]
    assert f'sha256 "{USABLE_SHA}"' in before["Formula/gramps-web-mcp.rb"]


def test_bump_version_replaces_all_zero_sha(
    bump_version, monkeypatch, tmp_path
):
    copy_versioned_tree(tmp_path)
    version = current_version()
    rewrite_versioned_tree(
        tmp_path,
        version,
        formula_url=pypi_formula_url(version),
        formula_sha="0" * 64,
    )
    monkeypatch.setattr(
        sys, "argv", ["bump-version.py", version, "--root", str(tmp_path)]
    )
    assert bump_version.main() == 0
    formula = (tmp_path / "Formula/gramps-web-mcp.rb").read_text()
    assert 'sha256 "' + "0" * 64 + '"' not in formula
    assert f'sha256 "{bump_version.PLACEHOLDER_SHA}"' in formula


def test_bump_version_rejects_invalid_version(bump_version, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["bump-version.py", "not-a-version"])
    with pytest.raises(SystemExit, match="not a supported PEP 440"):
        bump_version.main()


# ---------------------------------------------------------------------------
# WS16: Homebrew verification wrapper
# ---------------------------------------------------------------------------

FAKE_BREW = r"""
#!/usr/bin/env bash
set -euo pipefail
state="${FAKE_BREW_STATE:?}"
printf 'brew %s\n' "$*" >> "$state/calls.log"

tap_dir() { printf '%s/taps/%s' "$state" "${1//\//__}"; }

tap_listed() {
  local name="$1"
  [[ -f "$state/taps.list" ]] || return 1
  grep -qxF "$name" "$state/taps.list"
}

cmd="${1:-}"
shift || true
case "$cmd" in
  tap)
    if [[ $# -eq 0 ]]; then
      if [[ -f "$state/taps.list" ]]; then cat "$state/taps.list"; fi
      exit 0
    fi
    name="${1:-}"
    source="${2:-}"
    dir="$(tap_dir "$name")"
    rm -rf "$dir"
    mkdir -p "$(dirname "$dir")"
    if [[ -d "$source" ]]; then
      ln -s "$(cd "$source" && pwd -P)" "$dir"
    else
      mkdir -p "$dir/.git"
      printf '%s\n' "$source" > "$dir/.fake-remote"
    fi
    if ! tap_listed "$name"; then
      printf '%s\n' "$name" >> "$state/taps.list"
    fi
    exit 0
    ;;
  untap)
    name="${1:-}"
    if [[ -f "$state/installed" && -f "$state/installed_tap" ]] &&
       [[ "$(cat "$state/installed_tap")" == "$name" ]]; then
      printf 'Error: refusing to untap %s because it contains the installed formula\n' \
        "$name" >&2
      exit 1
    fi
    rm -rf "$(tap_dir "$name")"
    if [[ -f "$state/taps.list" ]]; then
      grep -vxF "$name" "$state/taps.list" > "$state/taps.list.tmp" || true
      mv "$state/taps.list.tmp" "$state/taps.list"
    fi
    exit 0
    ;;
  --repository)
    name="${1:-}"
    dir="$(tap_dir "$name")"
    if [[ -d "$dir" || -L "$dir" ]]; then
      printf '%s\n' "$dir"
      exit 0
    fi
    exit 1
    ;;
  list)
    if [[ -f "$state/installed" ]]; then cat "$state/installed"; fi
    exit 0
    ;;
  fetch|audit|test)
    exit 0
    ;;
  install|reinstall)
    ref=""
    while [[ $# -gt 0 ]]; do
      case "$1" in
        -*) shift ;;
        *) ref="$1"; shift ;;
      esac
    done
    printf '%s\n' "${ref##*/}" > "$state/installed"
    printf '%s\n' "${ref%/*}" > "$state/installed_tap"
    exit 0
    ;;
  uninstall)
    rm -f "$state/installed" "$state/installed_tap"
    exit 0
    ;;
esac
exit 0
"""

FAKE_GIT = r"""
#!/usr/bin/env bash
set -euo pipefail
state="${FAKE_BREW_STATE:?}"
printf 'git %s\n' "$*" >> "$state/calls.log"
if [[ "${1:-}" == "-C" && "${3:-}" == "remote" && "${4:-}" == "get-url" ]]; then
  if [[ -f "${2:-}/.fake-remote" ]]; then
    cat "$2/.fake-remote"
    exit 0
  fi
  exit 2
fi
printf 'unsupported fake git invocation\n' >&2
exit 2
"""


def write_executable(path: Path, content: str) -> None:
    path.write_text(textwrap.dedent(content).lstrip("\n"), encoding="utf-8")
    path.chmod(0o755)


class FakeBrewScenario:
    """Isolated Homebrew state for one wrapper scenario.

    Each scenario gets its own PATH, tap directory, installed-formula state,
    and call log. Nothing touches the host's Homebrew installation.
    """

    def __init__(self, root: Path) -> None:
        self.root = root
        self.state = root / "state"
        self.state.mkdir(parents=True)
        self.bin = root / "bin"
        self.bin.mkdir()
        for tool in (
            "bash",
            "cat",
            "dirname",
            "grep",
            "ln",
            "mkdir",
            "mv",
            "rm",
        ):
            source = shutil.which(tool)
            assert source is not None, f"required test utility {tool!r} not found"
            (self.bin / tool).symlink_to(source)
        write_executable(self.bin / "brew", FAKE_BREW)
        write_executable(self.bin / "git", FAKE_GIT)

    @property
    def calls_path(self) -> Path:
        return self.state / "calls.log"

    def calls(self) -> list[str]:
        if not self.calls_path.exists():
            return []
        return self.calls_path.read_text(encoding="utf-8").splitlines()

    def run(self, *args: str, timeout: int = 30) -> subprocess.CompletedProcess[str]:
        env = {
            "PATH": str(self.bin),
            "HOME": str(self.root),
            "FAKE_BREW_STATE": str(self.state),
            "LC_ALL": "C",
        }
        return subprocess.run(
            ["/bin/bash", str(VERIFY_HOMEBREW), *args],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )

    def add_checkout_tap(self, name: str = HOMEBREW_TAP, source: Path = ROOT) -> None:
        tap_dir = self.state / "taps" / name.replace("/", "__")
        tap_dir.parent.mkdir(parents=True, exist_ok=True)
        tap_dir.symlink_to(source, target_is_directory=True)
        self._record_tap(name)

    def add_git_tap(
        self, url: str = DEDICATED_TAP_URL, name: str = HOMEBREW_TAP
    ) -> None:
        tap_dir = self.state / "taps" / name.replace("/", "__")
        (tap_dir / ".git").mkdir(parents=True, exist_ok=True)
        (tap_dir / ".fake-remote").write_text(f"{url}\n", encoding="utf-8")
        self._record_tap(name)

    def _record_tap(self, name: str) -> None:
        with (self.state / "taps.list").open("a", encoding="utf-8") as handle:
            handle.write(f"{name}\n")

    def install_formula(
        self, tap: str = HOMEBREW_TAP, formula: str = HOMEBREW_FORMULA
    ) -> None:
        (self.state / "installed").write_text(f"{formula}\n", encoding="utf-8")
        (self.state / "installed_tap").write_text(f"{tap}\n", encoding="utf-8")

    def uninstall_formula(self) -> None:
        for name in ("installed", "installed_tap"):
            (self.state / name).unlink(missing_ok=True)

    def assert_no_mutating_brew_calls(self) -> None:
        mutating = (
            "brew fetch",
            "brew install",
            "brew reinstall",
            "brew test",
            "brew audit",
        )
        assert not any(
            line.startswith(mutating) for line in self.calls()
        ), self.calls()


def test_verify_homebrew_script_is_executable_and_valid_bash():
    assert VERIFY_HOMEBREW.is_file()
    assert VERIFY_HOMEBREW.stat().st_mode & 0o111
    result = subprocess.run(
        ["/bin/bash", "-n", str(VERIFY_HOMEBREW)],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(shutil.which("shellcheck") is None, reason="shellcheck missing")
def test_verify_homebrew_shellcheck():
    result = subprocess.run(
        ["shellcheck", str(VERIFY_HOMEBREW)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_verify_homebrew_has_no_repository_creation_or_push():
    """The wrapper may inspect a tap remote, but never create or push one."""
    text = VERIFY_HOMEBREW.read_text(encoding="utf-8")
    code = "\n".join(
        line for line in text.splitlines() if not line.lstrip().startswith("#")
    )
    assert "gh repo create" not in code
    assert "git clone" not in code
    assert "git push" not in code
    assert "brew create" not in code
    git_invocations = [
        line for line in code.splitlines() if re.search(r"\bgit\s+-C\b", line)
    ]
    assert git_invocations, "expected read-only git remote inspection"
    assert all("remote get-url" in line for line in git_invocations)


def test_verify_homebrew_missing_brew_exits_one(tmp_path: Path):
    scenario = FakeBrewScenario(tmp_path / "no-brew")
    (scenario.bin / "brew").unlink()
    (scenario.bin / "git").unlink()

    result = scenario.run()

    assert result.returncode == 1
    assert "Homebrew (brew) is required" in result.stderr
    assert "https://brew.sh" in result.stderr
    assert scenario.calls() == []


def test_verify_homebrew_fresh_checkout_flow_names_source(tmp_path: Path):
    scenario = FakeBrewScenario(tmp_path / "fresh")

    result = scenario.run()

    assert result.returncode == 0, result.stderr
    assert f"Tapping {HOMEBREW_TAP} from {ROOT}" in result.stdout
    assert f"Installing {HOMEBREW_REF} from source" in result.stdout
    assert f"Testing {HOMEBREW_REF}" in result.stdout
    assert (
        f"Homebrew verification passed: {HOMEBREW_REF} "
        f"(source: local path {ROOT})" in result.stdout
    )
    assert scenario.calls() == [
        "brew tap",
        "brew tap",
        f"brew tap {HOMEBREW_TAP} {ROOT}",
        f"brew fetch --formula {HOMEBREW_REF}",
        "brew list --formula",
        f"brew install --build-from-source {HOMEBREW_REF}",
        f"brew test {HOMEBREW_REF}",
    ]
    assert not any(line.startswith("git ") for line in scenario.calls())


def test_verify_homebrew_reuses_matching_checkout_tap(tmp_path: Path):
    scenario = FakeBrewScenario(tmp_path / "reuse")
    scenario.add_checkout_tap()

    result = scenario.run()

    assert result.returncode == 0, result.stderr
    assert (
        f"Using existing tap {HOMEBREW_TAP} (local path {ROOT})" in result.stdout
    )
    assert not any(
        line.startswith(f"brew tap {HOMEBREW_TAP} ") for line in scenario.calls()
    )
    assert f"brew install --build-from-source {HOMEBREW_REF}" in scenario.calls()


def test_verify_homebrew_checkout_tap_rejects_dedicated_url(tmp_path: Path):
    scenario = FakeBrewScenario(tmp_path / "mismatch")
    scenario.add_checkout_tap()

    result = scenario.run("--tap-url", DEDICATED_TAP_URL)

    assert result.returncode == 1
    assert "already exists with a different source" in result.stderr
    assert f"existing:  local path {ROOT}" in result.stderr
    assert f"requested: Git URL {DEDICATED_TAP_URL}" in result.stderr
    assert "Re-run with --retap to replace the tap." in result.stderr
    assert f"brew uninstall {HOMEBREW_REF}" in result.stderr
    scenario.assert_no_mutating_brew_calls()


def test_verify_homebrew_dedicated_tap_rejects_default_checkout(tmp_path: Path):
    scenario = FakeBrewScenario(tmp_path / "inverse")
    scenario.add_git_tap()

    result = scenario.run()

    assert result.returncode == 1
    assert "already exists with a different source" in result.stderr
    assert f"existing:  Git URL {DEDICATED_TAP_URL}" in result.stderr
    assert f"requested: local path {ROOT}" in result.stderr
    assert "Re-run with --retap to replace the tap." in result.stderr
    scenario.assert_no_mutating_brew_calls()


def test_verify_homebrew_retap_blocked_by_installed_formula(tmp_path: Path):
    scenario = FakeBrewScenario(tmp_path / "blocked")
    scenario.add_checkout_tap()
    scenario.install_formula()

    result = scenario.run("--retap", "--tap-url", DEDICATED_TAP_URL)

    assert result.returncode == 1
    assert f"Could not untap {HOMEBREW_TAP}." in result.stderr
    assert f"brew uninstall {HOMEBREW_REF}" in result.stderr
    assert f"brew untap {HOMEBREW_TAP}" in result.stderr
    assert not any(
        line.startswith(f"brew tap {HOMEBREW_TAP} ") for line in scenario.calls()
    )
    scenario.assert_no_mutating_brew_calls()


def test_verify_homebrew_uninstall_then_retap_succeeds(tmp_path: Path):
    scenario = FakeBrewScenario(tmp_path / "retap")
    scenario.add_checkout_tap()
    scenario.install_formula()

    blocked = scenario.run("--retap", "--tap-url", DEDICATED_TAP_URL)
    assert blocked.returncode == 1

    scenario.uninstall_formula()
    result = scenario.run("--retap", "--tap-url", DEDICATED_TAP_URL)

    assert result.returncode == 0, result.stderr
    assert f"Removing existing tap {HOMEBREW_TAP}" in result.stdout
    assert f"Tapping {HOMEBREW_TAP} from {DEDICATED_TAP_URL}" in result.stdout
    assert (
        f"Homebrew verification passed: {HOMEBREW_REF} "
        f"(source: Git URL {DEDICATED_TAP_URL})" in result.stdout
    )
    calls = scenario.calls()
    untap_index = calls.index(f"brew untap {HOMEBREW_TAP}")
    tap_index = calls.index(f"brew tap {HOMEBREW_TAP} {DEDICATED_TAP_URL}")
    assert untap_index < tap_index
    assert f"brew install --build-from-source {HOMEBREW_REF}" in calls
    assert f"brew test {HOMEBREW_REF}" in calls


def test_verify_homebrew_retap_replaces_same_source(tmp_path: Path):
    scenario = FakeBrewScenario(tmp_path / "retap-same")
    scenario.add_checkout_tap()

    result = scenario.run("--retap")

    assert result.returncode == 0, result.stderr
    calls = scenario.calls()
    assert calls.index(f"brew untap {HOMEBREW_TAP}") < calls.index(
        f"brew tap {HOMEBREW_TAP} {ROOT}"
    )
    assert (
        f"Homebrew verification passed: {HOMEBREW_REF} "
        f"(source: local path {ROOT})" in result.stdout
    )


def test_verify_homebrew_skip_install_runs_audit_after_fetch(tmp_path: Path):
    scenario = FakeBrewScenario(tmp_path / "skip-install")

    result = scenario.run("--skip-install", "--audit")

    assert result.returncode == 0, result.stderr
    assert f"Auditing {HOMEBREW_REF}" in result.stdout
    assert "Skipping install/test (--skip-install)" in result.stdout
    assert (
        f"Homebrew tap/fetch verification passed: {HOMEBREW_REF} "
        f"(source: local path {ROOT})" in result.stdout
    )
    calls = scenario.calls()
    assert calls.index(f"brew fetch --formula {HOMEBREW_REF}") < calls.index(
        f"brew audit --formula {HOMEBREW_REF}"
    )
    assert not any(
        line.startswith(("brew install", "brew reinstall", "brew test"))
        for line in calls
    )


def test_verify_homebrew_skip_test_installs_without_testing(tmp_path: Path):
    scenario = FakeBrewScenario(tmp_path / "skip-test")

    result = scenario.run("--skip-test")

    assert result.returncode == 0, result.stderr
    assert f"brew install --build-from-source {HOMEBREW_REF}" in scenario.calls()
    assert not any(line.startswith("brew test") for line in scenario.calls())
    assert f"Testing {HOMEBREW_REF}" not in result.stdout
    assert f"Homebrew verification passed: {HOMEBREW_REF}" in result.stdout


@pytest.mark.parametrize("option", ["--tap-name", "--tap-url", "--formula"])
@pytest.mark.parametrize("value", [None, ""])
def test_verify_homebrew_missing_option_values_exit_two(
    tmp_path: Path, option: str, value: str | None
):
    scenario = FakeBrewScenario(tmp_path / f"missing-{option[2:]}-{value!r}")
    args = (option,) if value is None else (option, value)

    result = scenario.run(*args)

    assert result.returncode == 2
    assert f"{option} requires a value" in result.stderr
    assert "Usage:" in result.stderr
    assert scenario.calls() == []
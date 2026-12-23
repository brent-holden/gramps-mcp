from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import re
import shutil
import subprocess
import sys
import tomllib
import urllib.error
import zipfile
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"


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
  url "https://github.com/brent-holden/gramps-mcp/archive/refs/tags/v0.6.0.tar.gz"
  version "0.5.0"
  sha256 "not-a-sha"
end
"""
    errors = check_packaging.formula_source_errors(formula, "0.6.0")
    assert any("version must be" in error for error in errors)
    assert any("sha256" in error for error in errors)


def test_formula_rejects_all_zero_sha(check_packaging):
    formula = f"""class GrampsWebMcp < Formula
  url "https://github.com/brent-holden/gramps-mcp/archive/refs/tags/v0.6.0.tar.gz"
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
        url="https://github.com/brent-holden/gramps-mcp/archive/refs/tags/v0.0.1.tar.gz",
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


def copy_versioned_tree(destination: Path) -> None:
    for relative in (
        "pyproject.toml",
        "src/gramps_mcp/__init__.py",
        "mcpb/manifest.json",
        "Formula/gramps-web-mcp.rb",
        "deploy/nomad/gramps-mcp.nomad.hcl",
        "deploy/nomad/gramps-mcp.vars.hcl.example",
    ):
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / relative, target)


def test_bump_version_updates_all_files(bump_version, monkeypatch, tmp_path):
    copy_versioned_tree(tmp_path)
    original_formula = (tmp_path / "Formula/gramps-web-mcp.rb").read_text()
    original_sha = re.search(r'^\s*sha256\s+"([^"]+)"', original_formula, re.M)
    assert original_sha is not None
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
    assert f'sha256 "{original_sha.group(1)}"' in formula
    assert 'sha256 "' + "0" * 64 + '"' not in formula
    for relative in (
        "deploy/nomad/gramps-mcp.nomad.hcl",
        "deploy/nomad/gramps-mcp.vars.hcl.example",
    ):
        assert "ghcr.io/brent-holden/gramps-mcp:0.7.0" in (
            tmp_path / relative
        ).read_text()


def test_bump_version_dry_run_writes_nothing(
    bump_version, monkeypatch, tmp_path, capsys
):
    copy_versioned_tree(tmp_path)
    before = (tmp_path / "pyproject.toml").read_text()
    monkeypatch.setattr(
        sys,
        "argv",
        ["bump-version.py", "0.7.0rc1", "--root", str(tmp_path), "--dry-run"],
    )
    assert bump_version.main() == 0
    assert (tmp_path / "pyproject.toml").read_text() == before
    assert "Would update" in capsys.readouterr().out


def test_bump_version_same_version_preserves_formula(
    bump_version, monkeypatch, tmp_path
):
    copy_versioned_tree(tmp_path)
    monkeypatch.setattr(
        sys, "argv", ["bump-version.py", "0.7.0", "--root", str(tmp_path)]
    )
    assert bump_version.main() == 0
    formula_path = tmp_path / "Formula/gramps-web-mcp.rb"
    first = formula_path.read_text()
    assert bump_version.main() == 0
    assert formula_path.read_text() == first


def test_bump_version_replaces_all_zero_sha(
    bump_version, monkeypatch, tmp_path
):
    copy_versioned_tree(tmp_path)
    formula_path = tmp_path / "Formula/gramps-web-mcp.rb"
    formula_path.write_text(
        re.sub(
            r'^(\s*sha256\s+")[^"]+(")',
            rf'\g<1>{"0" * 64}\g<2>',
            formula_path.read_text(),
            count=1,
            flags=re.MULTILINE,
        )
    )
    monkeypatch.setattr(
        sys, "argv", ["bump-version.py", "0.7.0", "--root", str(tmp_path)]
    )
    assert bump_version.main() == 0
    formula = formula_path.read_text()
    assert 'sha256 "' + "0" * 64 + '"' not in formula
    assert f'sha256 "{bump_version.PLACEHOLDER_SHA}"' in formula


def test_bump_version_rejects_invalid_version(bump_version, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["bump-version.py", "not-a-version"])
    with pytest.raises(SystemExit, match="not a supported PEP 440"):
        bump_version.main()
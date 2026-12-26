from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import textwrap
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FLAKE_LOCK = ROOT / "flake.lock"
FLAKE_NIX = ROOT / "flake.nix"
NIX_VERIFY = ROOT / "scripts" / "nix-verify.sh"
PINNED_NIX_IMAGE = "docker.io/nixos/nix:2.28.3"
CONSOLE_SCRIPTS = ("gramps-mcp", "gramps-mcp-doctor", "gramps-mcp-tool-docs")


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def write_executable(path: Path, content: str) -> None:
    path.write_text(textwrap.dedent(content), encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def git_commit(repo: Path, message: str) -> None:
    subprocess.run(
        [
            "git",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "user.name=nix-verify-test",
            "-c",
            "user.email=nix-verify-test@example.com",
            "commit",
            "-qm",
            message,
        ],
        cwd=repo,
        check=True,
    )


def make_repo(base: Path, *, untracked: bool, lock: bool = True) -> Path:
    """Build a tiny git repo containing the real nix-verify.sh."""
    repo = base / "repo"
    (repo / "scripts").mkdir(parents=True)
    shutil.copy2(NIX_VERIFY, repo / "scripts" / "nix-verify.sh")
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    (repo / "tracked.txt").write_text("tracked\n", encoding="utf-8")
    if lock:
        (repo / "flake.lock").write_text("{}\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    git_commit(repo, "initial")
    if untracked:
        (repo / "untracked.txt").write_text("untracked\n", encoding="utf-8")
    return repo


def isolated_env(tmp_path: Path, fakebin: Path) -> dict[str, str]:
    tmpdir = tmp_path / "tmp"
    tmpdir.mkdir(exist_ok=True)
    env = os.environ.copy()
    env["PATH"] = f"{fakebin}:{env['PATH']}"
    env["TMPDIR"] = str(tmpdir)
    return env


def run_verify(repo: Path, env: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(repo / "scripts" / "nix-verify.sh")],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
    )


def job_block(text: str, job: str) -> str:
    match = re.search(
        rf"^  {re.escape(job)}:\n(.*?)(?=^  \S|\Z)", text, re.MULTILINE | re.DOTALL
    )
    assert match is not None, f"job {job!r} not found"
    return match.group(1)


# --- flake.lock -------------------------------------------------------------


def test_flake_lock_is_a_real_v7_nixpkgs_lock():
    assert FLAKE_LOCK.is_file()
    assert FLAKE_LOCK.stat().st_size > 0
    lock = json.loads(read(FLAKE_LOCK))
    assert lock["version"] == 7
    assert lock["root"] == "root"
    assert lock["nodes"]["root"]["inputs"]["nixpkgs"] == "nixpkgs"

    nixpkgs = lock["nodes"]["nixpkgs"]
    assert nixpkgs["original"] == {
        "owner": "NixOS",
        "ref": "nixos-unstable",
        "repo": "nixpkgs",
        "type": "github",
    }
    locked = nixpkgs["locked"]
    assert locked["type"] == "github"
    assert locked["owner"] == "NixOS"
    assert locked["repo"] == "nixpkgs"
    assert re.fullmatch(r"[0-9a-f]{40}", locked["rev"])
    assert locked["narHash"].startswith("sha256-")
    assert isinstance(locked["lastModified"], int)
    assert locked["lastModified"] > 0


def test_flake_lock_is_tracked_and_not_ignored():
    tracked = subprocess.run(
        ["git", "ls-files", "--error-unmatch", "flake.lock"],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    assert tracked.returncode == 0, tracked.stderr
    ignored = subprocess.run(
        ["git", "check-ignore", "-q", "flake.lock"], cwd=ROOT
    )
    assert ignored.returncode == 1, "flake.lock must not be git-ignored"


# --- flake.nix --------------------------------------------------------------


def test_flake_nix_declares_direct_pyjwt_and_cryptography():
    flake = read(FLAKE_NIX)
    start = flake.index("gramps = py.buildPythonApplication")
    end = flake.index("doCheck = false;", start)
    package = flake[start:end]
    assert "py.pyjwt" in package
    assert "py.cryptography" in package

    requirements = tomllib.loads(read(ROOT / "pyproject.toml"))["project"][
        "dependencies"
    ]
    assert any(re.match(r"pyjwt\b", requirement) for requirement in requirements)
    assert any(
        re.match(r"cryptography\b", requirement) for requirement in requirements
    )


def test_flake_nix_smoke_checks_cover_all_console_scripts():
    flake = read(FLAKE_NIX)
    assert 'smoke = pkgs.runCommand "gramps-web-mcp-smoke"' in flake
    for script in CONSOLE_SCRIPTS:
        assert f"${{gramps}}/bin/{script} --help" in flake
    assert 'tool-docs = pkgs.runCommand "gramps-web-mcp-tool-docs-smoke"' in flake
    assert "python -m gramps_mcp.tool_docs" in flake
    # Nix's Python 3.13+ strips docstring indentation; --check stays in the
    # authoritative Python 3.12 test/release lanes instead.
    assert "--check" not in flake


# --- scripts/nix-verify.sh --------------------------------------------------


def test_nix_verify_is_executable_and_uses_locked_commands():
    assert NIX_VERIFY.is_file()
    assert NIX_VERIFY.stat().st_mode & 0o111, "nix-verify.sh must be executable"
    script = read(NIX_VERIFY)
    assert f'NIX_IMAGE="${{NIX_IMAGE:-{PINNED_NIX_IMAGE}}}"' in script
    assert '"${nix_cmd[@]}" flake check --no-update-lock-file' in script
    assert '"${nix_cmd[@]}" build --no-update-lock-file .#gramps-web-mcp' in script
    for script_name in CONSOLE_SCRIPTS:
        assert f"./result/bin/{script_name} --help" in script
    # Snapshot support for untracked modules in a dirty working tree.
    assert "git ls-files --others --exclude-standard" in script
    assert "git ls-files -co --exclude-standard" in script
    # Hermetic snapshot commit.
    assert "commit.gpgsign=false" in script
    assert "core.hooksPath=/dev/null" in script
    assert "user.name=nix-verify" in script
    assert "user.email=nix-verify@localhost" in script


def test_nix_verify_cleanup_trap_is_armed_before_snapshot_creation():
    lines = read(NIX_VERIFY).splitlines()
    cleanup_def = next(
        i for i, line in enumerate(lines) if line.startswith("cleanup()")
    )
    snapshot_init = next(
        i for i, line in enumerate(lines) if line.strip() == 'SNAPSHOT=""'
    )
    trap = next(i for i, line in enumerate(lines) if "trap cleanup EXIT" in line)
    snapshot = next(
        i for i, line in enumerate(lines) if 'SNAPSHOT="$(mktemp -d)"' in line
    )
    assert cleanup_def < trap
    assert snapshot_init < trap
    assert trap < snapshot


def test_nix_verify_passes_bash_syntax_check():
    result = subprocess.run(
        ["bash", "-n", str(NIX_VERIFY)], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr


def test_nix_verify_tar_failure_leaves_no_temp_dirs(tmp_path: Path):
    repo = make_repo(tmp_path, untracked=True)
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    write_executable(fakebin / "tar", "#!/usr/bin/env bash\nexit 1\n")
    env = isolated_env(tmp_path, fakebin)

    result = run_verify(repo, env)

    assert result.returncode != 0
    assert "untracked files present" in result.stderr
    assert list((tmp_path / "tmp").iterdir()) == []


def test_nix_verify_git_commit_failure_leaves_no_temp_dirs(tmp_path: Path):
    repo = make_repo(tmp_path, untracked=True)
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    real_git = shutil.which("git")
    assert real_git is not None
    log = tmp_path / "git-invocations.log"
    write_executable(
        fakebin / "git",
        f"""#!/usr/bin/env bash
        printf '%s\n' "$*" >> {shlex.quote(str(log))}
        for arg in "$@"; do
          if [[ "$arg" == "commit" ]]; then
            exit 1
          fi
        done
        exec {shlex.quote(real_git)} "$@"
        """,
    )
    env = isolated_env(tmp_path, fakebin)

    result = run_verify(repo, env)

    assert result.returncode != 0
    assert "commit" in log.read_text(encoding="utf-8")
    assert list((tmp_path / "tmp").iterdir()) == []


def test_injected_signing_config_would_break_a_normal_commit(tmp_path: Path):
    """Control: prove the GIT_CONFIG_* signing injection is effective."""
    repo = tmp_path / "plain"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    (repo / "file.txt").write_text("x", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    env = os.environ.copy()
    env.update(
        {
            "HOME": str(tmp_path),
            "XDG_CONFIG_HOME": str(tmp_path),
            "GIT_CONFIG_COUNT": "4",
            "GIT_CONFIG_KEY_0": "user.name",
            "GIT_CONFIG_VALUE_0": "Global User",
            "GIT_CONFIG_KEY_1": "user.email",
            "GIT_CONFIG_VALUE_1": "global@example.com",
            "GIT_CONFIG_KEY_2": "commit.gpgsign",
            "GIT_CONFIG_VALUE_2": "true",
            "GIT_CONFIG_KEY_3": "gpg.program",
            "GIT_CONFIG_VALUE_3": "/bin/false",
        }
    )

    result = subprocess.run(
        ["git", "commit", "-qm", "should fail"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
    )

    assert result.returncode != 0


def test_nix_verify_snapshot_commit_is_hermetic(tmp_path: Path):
    """Global signing, hooks, and identity must not affect the snapshot."""
    repo = make_repo(tmp_path, untracked=True)
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    nix_log = tmp_path / "nix-invocations.log"
    write_executable(
        fakebin / "nix",
        f"""#!/usr/bin/env bash
        set -euo pipefail
        printf '%s\n' "$*" >> {shlex.quote(str(nix_log))}
        for arg in "$@"; do
          if [[ "$arg" == "build" ]]; then
            mkdir -p "$PWD/result/bin"
            for name in gramps-mcp gramps-mcp-doctor gramps-mcp-tool-docs; do
              printf '#!/usr/bin/env bash\nexit 0\n' > "$PWD/result/bin/$name"
              chmod +x "$PWD/result/bin/$name"
            done
          fi
        done
        exit 0
        """,
    )
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    write_executable(hooks / "pre-commit", "#!/usr/bin/env bash\nexit 1\n")
    home = tmp_path / "home"
    home.mkdir()
    xdg = tmp_path / "xdg"
    xdg.mkdir()
    env = isolated_env(tmp_path, fakebin)
    env.update(
        {
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(xdg),
            "GIT_CONFIG_COUNT": "5",
            "GIT_CONFIG_KEY_0": "commit.gpgsign",
            "GIT_CONFIG_VALUE_0": "true",
            "GIT_CONFIG_KEY_1": "gpg.program",
            "GIT_CONFIG_VALUE_1": "/bin/false",
            "GIT_CONFIG_KEY_2": "user.name",
            "GIT_CONFIG_VALUE_2": "Global User",
            "GIT_CONFIG_KEY_3": "user.email",
            "GIT_CONFIG_VALUE_3": "global@example.com",
            "GIT_CONFIG_KEY_4": "core.hooksPath",
            "GIT_CONFIG_VALUE_4": str(hooks),
        }
    )

    result = run_verify(repo, env)

    assert result.returncode == 0, result.stderr
    assert "Nix verification passed" in result.stdout
    log = nix_log.read_text(encoding="utf-8")
    assert "flake check --no-update-lock-file" in log
    assert "build --no-update-lock-file .#gramps-web-mcp" in log
    assert list((tmp_path / "tmp").iterdir()) == []


def test_nix_verify_requires_flake_lock(tmp_path: Path):
    repo = make_repo(tmp_path, untracked=False, lock=False)
    env = os.environ.copy()
    env["TMPDIR"] = str(tmp_path)

    result = run_verify(repo, env)

    assert result.returncode == 1
    assert "flake.lock is missing or empty" in result.stderr


def test_nix_verify_requires_a_nix_runner(tmp_path: Path):
    repo = make_repo(tmp_path, untracked=False, lock=False)
    (repo / "flake.lock").write_text("{}\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    git_commit(repo, "add lock")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for tool in ("bash", "git", "dirname"):
        source = shutil.which(tool)
        assert source is not None
        os.symlink(source, bindir / tool)
    env = {
        "PATH": str(bindir),
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
    }

    result = subprocess.run(
        ["bash", str(repo / "scripts" / "nix-verify.sh")],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 1
    assert "nix, podman, or docker is required" in result.stderr


# --- Documentation and authoritative lanes ---------------------------------


def test_no_update_lock_file_substitution_is_documented():
    for relative in ("RELEASING.md", "docs/quickstarts/nix.md", "CHANGELOG.md"):
        text = read(ROOT / relative)
        assert "--no-update-lock-file" in text, relative
        assert "nix flake check --locked" not in text, relative
        assert "nix build --locked" not in text, relative
    for relative in ("RELEASING.md", "docs/quickstarts/nix.md"):
        assert PINNED_NIX_IMAGE in read(ROOT / relative), relative


def test_tool_docs_deviation_is_documented_and_check_remains_authoritative():
    releasing = read(ROOT / "RELEASING.md")
    assert "generation smoke test" in releasing
    assert "3.13" in releasing
    assert "Python 3.12" in releasing
    assert "python -m gramps_mcp.tool_docs --check" in releasing

    tests_workflow = read(ROOT / ".github" / "workflows" / "test.yml")
    assert 'python-version: ["3.11", "3.12", "3.13"]' in tests_workflow
    assert "python -m gramps_mcp.tool_docs --check" in tests_workflow

    release = read(ROOT / ".github" / "workflows" / "release.yml")
    release_test = job_block(release, "test")
    assert 'python-version: "3.12"' in release_test
    assert "python -m gramps_mcp.tool_docs --check" in release_test
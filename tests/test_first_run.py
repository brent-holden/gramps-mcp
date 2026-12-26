"""Independent WS12 coverage for the MCPB first-run experience.

The production tests in ``test_mcpb_manifest.py`` cover the happy path.  This
module exercises the plan's required behavior end to end: manifest wiring,
idempotent private directory creation, POSIX permission/ACL semantics,
strictly read-only status/``--check`` paths, repair paths, redacted doctor
output, the UV console entrypoint under an isolated HOME, and unsigned bundle
labeling/workflow structure.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
from pathlib import Path

import anyio
import httpx
import pytest

import gramps_mcp.doctor as doctor_module
import gramps_mcp.first_run as first_run_module
import gramps_mcp.server as server_module
from gramps_mcp.client import GrampsClient
from gramps_mcp.config import load_settings
from gramps_mcp.doctor import run_doctor
from gramps_mcp.first_run import (
    DIRECTORY_MODE,
    FILE_MODE,
    FIRST_RUN_DIRECTORY_NAMES,
    SENSITIVE_ENV_NAMES,
    build_first_run_report,
    ensure_private_directory,
    first_run_status,
    main as first_run_main,
    redact_secrets,
    resolve_first_run_paths,
)

ROOT = Path(__file__).resolve().parent.parent
POSIX_ONLY = pytest.mark.skipif(
    os.name == "nt", reason="POSIX mode bits require a POSIX platform"
)
WINDOWS_ONLY = pytest.mark.skipif(
    os.name != "nt", reason="Windows ACL assertions require Windows"
)
UV_AVAILABLE = shutil.which("uv") is not None

SECRET_VALUES = {
    "GRAMPS_PASSWORD": "first-run-password-secret",
    "GRAMPS_ACCESS_TOKEN": "first-run-access-token-secret",
    "GRAMPS_API_TOKEN": "first-run-api-token-secret",
    "GRAMPS_REFRESH_TOKEN": "first-run-refresh-token-secret",
    "GRAMPS_MCP_CREDENTIAL_KEY": "first-run-credential-key-secret",
    "GRAMPS_MCP_HTTP_TOKEN": "first-run-http-token-secret",
    "GRAMPS_MCP_HTTP_INTROSPECTION_CLIENT_SECRET": (
        "first-run-introspection-secret"
    ),
    "GRAMPS_MCP_EMBEDDING_API_KEY": "first-run-embedding-key-secret",
}


def isolate_first_run_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    secrets: bool = True,
) -> Path:
    """Point every first-run path at ``tmp_path`` and clear host config."""

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("GRAMPS_MCP_CONFIG", str(tmp_path / "missing.env"))
    for name in (
        "GRAMPS_MCP_DATA_DIR",
        "GRAMPS_MCP_REVIEW_DIR",
        "GRAMPS_MCP_DIFF_DIR",
        "GRAMPS_MCP_JOURNAL_DIR",
        "GRAMPS_MCP_CREDENTIAL_STORE",
        "GRAMPS_MCP_CREDENTIAL_KEY_FILE",
    ):
        monkeypatch.delenv(name, raising=False)
    if secrets:
        for name, value in SECRET_VALUES.items():
            monkeypatch.setenv(name, value)
    return tmp_path


def directory_modes(report: dict) -> dict[str, int]:
    return {
        name: stat.S_IMODE(Path(info["path"]).stat().st_mode)
        for name, info in report["directories"].items()
    }


def assert_private_directory(path: Path) -> None:
    assert path.is_dir(), path
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == DIRECTORY_MODE, path


def test_first_run_paths_match_load_settings(monkeypatch, tmp_path):
    """The credential-free resolver must not drift from config.py rules."""

    isolate_first_run_env(monkeypatch, tmp_path)
    monkeypatch.setenv("GRAMPS_USERNAME", "tester")
    monkeypatch.setenv("GRAMPS_PASSWORD", "path-consistency-secret")

    settings = load_settings()
    paths = resolve_first_run_paths()

    assert paths.data == settings.data_dir
    assert paths.review == settings.review_dir
    assert paths.diff == settings.diff_dir
    assert paths.journal == settings.journal_dir
    assert paths.temp == paths.data / "tmp"

    custom = tmp_path / "custom"
    monkeypatch.setenv("GRAMPS_MCP_DATA_DIR", str(custom / "data"))
    monkeypatch.setenv("GRAMPS_MCP_REVIEW_DIR", str(custom / "review"))
    monkeypatch.setenv("GRAMPS_MCP_DIFF_DIR", str(custom / "diff"))
    monkeypatch.setenv("GRAMPS_MCP_JOURNAL_DIR", str(custom / "journal"))

    settings = load_settings()
    paths = resolve_first_run_paths()

    assert paths.data == settings.data_dir == custom / "data"
    assert paths.review == settings.review_dir == custom / "review"
    assert paths.diff == settings.diff_dir == custom / "diff"
    assert paths.journal == settings.journal_dir == custom / "journal"
    assert paths.temp == custom / "data" / "tmp"


@POSIX_ONLY
def test_first_run_creates_private_directories_and_is_idempotent(
    monkeypatch, tmp_path
):
    isolate_first_run_env(monkeypatch, tmp_path)

    first = build_first_run_report(create=True, probe=True)

    assert first["ok"] is True, first
    assert first["applied"] is True
    assert first["initialized"] is True
    assert set(first["directories"]) == set(FIRST_RUN_DIRECTORY_NAMES)
    assert set(first["created"]) == set(FIRST_RUN_DIRECTORY_NAMES)
    assert first["missing"] == []
    assert first["unwritable"] == []
    assert first["repaired"] == []
    assert first["drifted"] == []
    assert first["identity"]["mode"] == "local"
    assert first["credentials"]["key_configured"] is True
    for info in first["directories"].values():
        path = Path(info["path"])
        assert_private_directory(path)
        assert info["created"] is True
        assert info["writable"] is True
        assert info["mode"] == "0700"
        assert info["mode_ok"] is True
        assert info["probe"]["ok"] is True
        assert info["probe"]["mode"] == f"{FILE_MODE:04o}"
        assert info["probe"]["removed"] is True
        assert not list(path.glob(".gramps-mcp-first-run-*"))

    rendered = json.dumps(first)
    for value in SECRET_VALUES.values():
        assert value not in rendered

    before = directory_modes(first)
    second = build_first_run_report(create=True, probe=True)

    assert second["ok"] is True, second
    assert second["created"] == []
    assert second["repaired"] == []
    assert second["drifted"] == []
    assert second["missing"] == []
    assert second["unwritable"] == []
    assert directory_modes(second) == before


@POSIX_ONLY
def test_first_run_status_is_read_only_and_reports_actual_drift(
    monkeypatch, tmp_path
):
    isolate_first_run_env(monkeypatch, tmp_path)
    created = build_first_run_report(create=True, probe=True)
    targets = [
        Path(created["directories"][name]["path"])
        for name in ("data", "review", "diff")
    ]
    for path in targets:
        path.chmod(0o755)
    before = {path: stat.S_IMODE(path.stat().st_mode) for path in targets}

    def forbidden_probe(_path):
        raise AssertionError("read-only status must not write a probe file")

    monkeypatch.setattr(first_run_module, "_write_probe", forbidden_probe)
    status = first_run_status()

    assert status["ok"] is False
    assert status["applied"] is False
    assert status["repaired"] == []
    assert status["created"] == []
    assert set(status["drifted"]) == {"data", "review", "diff"}
    for name in ("data", "review", "diff"):
        info = status["directories"][name]
        assert info["mode"] == "0755"
        assert info["expected_mode"] == "0700"
        assert info["mode_ok"] is False
        assert info["drifted"] is True
        assert info["repaired"] is False
        assert info["ok"] is False
    assert before == {
        path: stat.S_IMODE(path.stat().st_mode) for path in targets
    }


@POSIX_ONLY
def test_first_run_check_is_read_only_and_exits_nonzero_on_drift(
    monkeypatch, tmp_path, capsys
):
    isolate_first_run_env(monkeypatch, tmp_path)
    created = build_first_run_report(create=True, probe=True)
    data_dir = Path(created["directories"]["data"]["path"])
    data_dir.chmod(0o755)

    def forbidden_probe(_path):
        raise AssertionError("--check must not write a probe file")

    monkeypatch.setattr(first_run_module, "_write_probe", forbidden_probe)

    assert first_run_main(["--check"]) == 1
    payload = json.loads(capsys.readouterr().out)

    assert payload["ok"] is False
    report = payload["first_run"]
    assert report["applied"] is False
    assert report["created"] == []
    assert report["repaired"] == []
    assert report["drifted"] == ["data"]
    assert report["directories"]["data"]["mode"] == "0755"
    assert report["directories"]["data"]["mode_ok"] is False
    assert stat.S_IMODE(data_dir.stat().st_mode) == 0o755

    data_dir.chmod(0o700)
    assert first_run_main(["--check"]) == 0
    healthy = json.loads(capsys.readouterr().out)
    assert healthy["ok"] is True
    assert healthy["first_run"]["created"] == []
    assert healthy["first_run"]["repaired"] == []
    assert healthy["first_run"]["drifted"] == []


def test_first_run_check_does_not_create_missing_directories(
    monkeypatch, tmp_path, capsys
):
    isolate_first_run_env(monkeypatch, tmp_path)

    assert first_run_main(["--check"]) == 1
    payload = json.loads(capsys.readouterr().out)

    assert payload["ok"] is False
    assert payload["first_run"]["applied"] is False
    assert set(payload["first_run"]["missing"]) == set(
        FIRST_RUN_DIRECTORY_NAMES
    )
    for path in resolve_first_run_paths().as_dict().values():
        assert not path.exists()


@POSIX_ONLY
def test_doctor_and_server_initialization_repair_permissions(
    monkeypatch, tmp_path, capsys
):
    isolate_first_run_env(monkeypatch, tmp_path)
    created = build_first_run_report(create=True, probe=True)
    targets = [
        Path(created["directories"][name]["path"])
        for name in FIRST_RUN_DIRECTORY_NAMES
    ]
    for path in targets:
        path.chmod(0o755)

    assert run_doctor(["--first-run"]) == 0
    payload = json.loads(capsys.readouterr().out)

    assert payload["ok"] is True
    assert set(payload["first_run"]["repaired"]) == set(
        FIRST_RUN_DIRECTORY_NAMES
    )
    assert payload["first_run"]["drifted"] == []
    for path in targets:
        assert stat.S_IMODE(path.stat().st_mode) == DIRECTORY_MODE

    for path in targets[:2]:
        path.chmod(0o755)
    server_module._initialize_first_run_directories()
    for path in targets:
        assert stat.S_IMODE(path.stat().st_mode) == DIRECTORY_MODE


@POSIX_ONLY
def test_server_first_run_is_idempotent_and_skips_non_local(
    monkeypatch, tmp_path
):
    isolate_first_run_env(monkeypatch, tmp_path)

    server_module.build_server(first_run=True, serving=False)
    paths = resolve_first_run_paths()
    for path in paths.as_dict().values():
        assert_private_directory(path)
    first_modes = {
        name: stat.S_IMODE(path.stat().st_mode)
        for name, path in paths.as_dict().items()
    }

    server_module._initialize_first_run_directories()
    assert first_modes == {
        name: stat.S_IMODE(path.stat().st_mode)
        for name, path in paths.as_dict().items()
    }

    other_home = tmp_path / "per-user-home"
    monkeypatch.setenv("HOME", str(other_home))
    monkeypatch.setenv("XDG_DATA_HOME", str(other_home / "data"))
    monkeypatch.setenv("XDG_STATE_HOME", str(other_home / "state"))
    monkeypatch.setenv("GRAMPS_MCP_IDENTITY_MODE", "per-user")
    server_module._initialize_first_run_directories()
    assert not (other_home / "data").exists()
    assert not (other_home / "state").exists()


def test_doctor_first_run_section_is_present_read_only_and_redacted(
    monkeypatch, tmp_path
):
    isolate_first_run_env(monkeypatch, tmp_path)
    monkeypatch.setenv("GRAMPS_USERNAME", "tester")
    monkeypatch.setenv("GRAMPS_API_URL", "http://gramps.test")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/token/":
            return httpx.Response(
                200, json={"access_token": "access", "refresh_token": "refresh"}
            )
        if request.url.path == "/api/metadata/":
            return httpx.Response(
                200,
                json={
                    "gramps_webapi": {"version": "3.27.2"},
                    "gramps": {"version": "6.0.8"},
                },
            )
        return httpx.Response(404, json={})

    real_client = GrampsClient
    monkeypatch.setattr(
        doctor_module,
        "GrampsClient",
        lambda settings: real_client(
            settings, transport=httpx.MockTransport(handler)
        ),
    )

    # Normal doctor status must report missing directories without creating
    # them, and must not include configured secret values.
    result = anyio.run(doctor_module._check)
    assert result["ok"] is True
    assert "first_run" in result
    assert result["first_run"]["ok"] is False
    assert set(result["first_run"]["missing"]) == set(
        FIRST_RUN_DIRECTORY_NAMES
    )
    for path in resolve_first_run_paths().as_dict().values():
        assert not path.exists()
    rendered = json.dumps(result)
    for value in SECRET_VALUES.values():
        assert value not in rendered

    build_first_run_report(create=True, probe=True)
    result = anyio.run(doctor_module._check)
    assert result["first_run"]["ok"] is True
    assert result["first_run"]["created"] == []
    assert result["first_run"]["credentials"]["key_configured"] is True
    rendered = json.dumps(result)
    for value in SECRET_VALUES.values():
        assert value not in rendered


@pytest.mark.parametrize("name", SENSITIVE_ENV_NAMES)
def test_redact_secrets_covers_sensitive_environment(monkeypatch, name):
    secret = f"redact-{name.lower()}-value"
    monkeypatch.setenv(name, secret)
    assert redact_secrets(f"before {secret} after") == (
        "before [redacted] after"
    )


def test_doctor_first_run_output_contains_no_sensitive_values(
    monkeypatch, tmp_path, capsys
):
    isolate_first_run_env(monkeypatch, tmp_path)

    assert run_doctor(["--first-run"]) == 0
    output = capsys.readouterr().out

    payload = json.loads(output)
    assert payload["ok"] is True
    for value in SECRET_VALUES.values():
        assert value not in output


@POSIX_ONLY
def test_first_run_rejects_files_and_symlinks(monkeypatch, tmp_path):
    isolate_first_run_env(monkeypatch, tmp_path)
    paths = resolve_first_run_paths()
    paths.data.parent.mkdir(parents=True, exist_ok=True)
    paths.data.write_text("not a directory", encoding="utf-8")

    result = ensure_private_directory(paths.data, name="data")
    assert result["ok"] is False
    assert "not a directory" in result["error"]

    paths.data.unlink()
    real_dir = tmp_path / "real-directory"
    real_dir.mkdir()
    paths.data.symlink_to(real_dir, target_is_directory=True)

    result = ensure_private_directory(paths.data, name="data")
    assert result["ok"] is False
    assert "symbolic link" in result["error"]


@WINDOWS_ONLY
def test_windows_first_run_uses_user_only_acls(monkeypatch, tmp_path):
    isolate_first_run_env(monkeypatch, tmp_path)

    report = build_first_run_report(create=True, probe=True)

    assert report["ok"] is True, report
    for info in report["directories"].values():
        assert info["permission_model"] == "acl"
        assert info["acl_user_only"] is True, info
        assert info["mode"] is None
        assert info["probe"]["ok"] is True
        assert info["probe"]["removed"] is True


def test_manifest_first_run_settings_are_complete():
    manifest = json.loads(
        (ROOT / "mcpb" / "manifest.json").read_text(encoding="utf-8")
    )
    env = manifest["server"]["mcp_config"]["env"]
    user_config = manifest["user_config"]

    expected = {
        "GRAMPS_MCP_IDENTITY_MODE": "identity_mode",
        "GRAMPS_MCP_SERVICE_PRINCIPAL": "service_principal",
        "GRAMPS_MCP_TREE_ID": "tree_id",
        "GRAMPS_MCP_CREDENTIAL_STORE": "credential_store",
        "GRAMPS_MCP_CREDENTIAL_KEY": "credential_key",
        "GRAMPS_MCP_CREDENTIAL_KEY_FILE": "credential_key_file",
        "GRAMPS_MCP_CREDENTIAL_WRITE_BACK": "credential_write_back",
        "GRAMPS_MCP_DATA_DIR": "data_dir",
        "GRAMPS_MCP_REVIEW_DIR": "review_dir",
        "GRAMPS_MCP_DIFF_DIR": "diff_dir",
        "GRAMPS_MCP_JOURNAL_DIR": "journal_dir",
    }
    for env_name, key in expected.items():
        assert env[env_name] == f"${{user_config.{key}}}"
        assert key in user_config

    assert user_config["identity_mode"]["default"] == "local"
    assert user_config["diff_dir"]["type"] == "directory"
    assert user_config["data_dir"]["type"] == "directory"
    assert user_config["review_dir"]["type"] == "directory"
    assert user_config["journal_dir"]["type"] == "directory"
    for key in (
        "password",
        "access_token",
        "credential_key",
        "embedding_api_key",
    ):
        assert user_config[key]["sensitive"] is True
    assert "sensitive" not in user_config["credential_key_file"]


def test_unsigned_bundle_labeling_and_packaging_workflow_structure():
    script = (ROOT / "scripts" / "build-mcpb.sh").read_text(encoding="utf-8")
    assert "MCPB signing: unsigned local build" in script
    assert "MCPB-SIGNING.txt" in script
    assert "sha256sum" in script or "shasum" in script

    packaging = (
        ROOT / ".github" / "workflows" / "packaging.yml"
    ).read_text(encoding="utf-8")
    assert "First-run doctor from the extracted bundle with an isolated HOME" in (
        packaging
    )
    assert "Verify the UV entrypoint initializes directories on first launch" in (
        packaging
    )
    assert "gramps-mcp-doctor --first-run" in packaging
    assert "mcpb-first-run-secret" in packaging
    assert "mcpb-credential-key-secret" in packaging
    assert "0o700" in packaging
    assert 'report["created"] == []' in packaging
    assert "scripts/smoke-stdio.py" in packaging

    release = (
        ROOT / ".github" / "workflows" / "release.yml"
    ).read_text(encoding="utf-8")
    assert "MCPB-SIGNING.txt" in release
    assert "MCPB signing: unsigned (no signing secrets configured)" in release


@POSIX_ONLY
@pytest.mark.skipif(not UV_AVAILABLE, reason="uv is not installed")
@pytest.mark.timeout(300)
def test_uv_entrypoint_initializes_isolated_home(tmp_path):
    """The manifest's `uv run ... gramps-mcp` path initializes directories."""

    uv = shutil.which("uv")
    assert uv is not None
    home = tmp_path / "uv-home"
    home.mkdir()
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("GRAMPS_MCP_")
        and not key.startswith("GRAMPS_")
        and key
        not in {
            "GRAMPS_API_URL",
            "GRAMPS_USERNAME",
            "GRAMPS_PASSWORD",
            "GRAMPS_ACCESS_TOKEN",
        }
    }
    env.update(
        {
            "HOME": str(home),
            "XDG_DATA_HOME": str(home / "data"),
            "XDG_STATE_HOME": str(home / "state"),
            "UV_CACHE_DIR": str(tmp_path / "uv-cache"),
            "UV_PROJECT_ENVIRONMENT": str(tmp_path / "uv-project-venv"),
            "RUNNER_TEMP": str(tmp_path),
            "GRAMPS_MCP_CONFIG": str(home / "missing.env"),
            "GRAMPS_PASSWORD": "uv-first-run-secret",
            "GRAMPS_MCP_CREDENTIAL_KEY": "uv-credential-key-secret",
        }
    )
    doctor_cmd = [
        uv,
        "run",
        "--directory",
        str(ROOT),
        "gramps-mcp-doctor",
        "--first-run",
    ]
    smoke = [
        uv,
        "run",
        "--directory",
        str(ROOT),
        "python",
        str(ROOT / "scripts" / "smoke-stdio.py"),
        "--expect",
        "read",
        "--",
        uv,
        "run",
        "--directory",
        str(ROOT),
        "gramps-mcp",
    ]
    expected = {
        "data": home / "data" / "gramps-mcp",
        "temp": home / "data" / "gramps-mcp" / "tmp",
        "review": home / "state" / "gramps-mcp" / "reviews",
        "diff": home / "state" / "gramps-mcp" / "diffs",
        "journal": home / "state" / "gramps-mcp" / "journal",
    }

    # Launch the actual manifest entrypoint first.  Nothing has created the
    # directories yet, so this proves `uv run ... gramps-mcp` initializes them.
    launched = subprocess.run(
        smoke, env=env, capture_output=True, text=True, timeout=240
    )
    assert launched.returncode == 0, launched.stderr
    assert "stdio smoke passed" in launched.stdout
    for name, path in expected.items():
        assert path.is_dir(), (name, path)
        assert stat.S_IMODE(path.stat().st_mode) == DIRECTORY_MODE, (
            name,
            oct(stat.S_IMODE(path.stat().st_mode)),
        )

    # A doctor run immediately afterwards is a no-op and must not leak the
    # secrets passed to the bundle.
    first = subprocess.run(
        doctor_cmd, env=env, capture_output=True, text=True, timeout=180
    )
    assert first.returncode == 0, first.stderr
    first_payload = json.loads(first.stdout)
    assert first_payload["ok"] is True
    assert first_payload["first_run"]["created"] == []
    assert first_payload["first_run"]["repaired"] == []
    assert first_payload["first_run"]["missing"] == []
    assert "uv-first-run-secret" not in first.stdout
    assert "uv-credential-key-secret" not in first.stdout

    # Drift the directories, then prove the UV server entrypoint repairs them
    # on the next launch (the same code path MCPB uses).
    for name in ("data", "review"):
        expected[name].chmod(0o755)
    relaunched = subprocess.run(
        smoke, env=env, capture_output=True, text=True, timeout=240
    )
    assert relaunched.returncode == 0, relaunched.stderr
    for name in ("data", "review"):
        mode = stat.S_IMODE(expected[name].stat().st_mode)
        assert mode == DIRECTORY_MODE, (name, oct(mode))
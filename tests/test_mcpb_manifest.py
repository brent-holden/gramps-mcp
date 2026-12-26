from __future__ import annotations

import json
import os
import re
import stat
import tomllib
from pathlib import Path

import pytest

from gramps_mcp.doctor import run_doctor
from gramps_mcp.first_run import (
    FIRST_RUN_DIRECTORY_NAMES,
    build_first_run_report,
    first_run_status,
    main as first_run_main,
    resolve_first_run_paths,
)

ROOT = Path(__file__).resolve().parent.parent
MANIFEST = ROOT / "mcpb" / "manifest.json"
REFERENCE = re.compile(r"\$\{([^}]+)\}")
ENV_NAME = re.compile(r"^[A-Z_][A-Z0-9_]*$")
POSIX_ONLY = pytest.mark.skipif(
    os.name == "nt", reason="POSIX mode bits require POSIX"
)


def isolate_first_run_env(monkeypatch, tmp_path):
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
    ):
        monkeypatch.delenv(name, raising=False)


def load_manifest() -> dict:
    return json.loads(MANIFEST.read_text(encoding="utf-8"))


def test_manifest_version_matches_pyproject():
    manifest = load_manifest()
    pyproject = tomllib.loads(
        (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    )
    assert manifest["version"] == pyproject["project"]["version"]
    assert manifest["name"] == "gramps-mcp"


def test_user_config_references_are_defined():
    manifest = load_manifest()
    defined = set(manifest["user_config"])
    references = {
        match.group(1).split(".", 1)[1]
        for value in manifest["server"]["mcp_config"]["env"].values()
        for match in REFERENCE.finditer(value)
        if match.group(1).startswith("user_config.")
    }
    assert references <= defined, f"undefined user_config keys: {references - defined}"
    assert references, "expected the manifest to pass user configuration"


def test_blank_toolsets_defers_to_claude_desktop_profile():
    manifest = load_manifest()
    toolsets = manifest["user_config"]["toolsets"]
    assert toolsets["default"] == ""
    assert "essential" in toolsets["description"]
    assert "monitor" in toolsets["description"]

    profile = manifest["user_config"]["client_profile"]
    assert profile["default"] == "claude-desktop"

    env = manifest["server"]["mcp_config"]["env"]
    assert env["GRAMPS_MCP_CLIENT_PROFILE"] == "${user_config.client_profile}"


def test_env_names_are_valid():
    manifest = load_manifest()
    env = manifest["server"]["mcp_config"]["env"]
    invalid = sorted(name for name in env if ENV_NAME.fullmatch(name) is None)
    assert invalid == []


def test_uv_entrypoint_is_intact():
    manifest = load_manifest()
    server = manifest["server"]
    assert server["type"] == "uv"
    assert server["entry_point"] == "src/gramps_mcp/server.py"
    config = server["mcp_config"]
    assert config["command"] == "uv"
    assert config["args"][:2] == ["run", "--directory"]
    assert "${__dirname}" in config["args"]
    assert config["args"][-1] == "gramps-mcp"


def test_only_known_placeholders_are_used():
    manifest = load_manifest()
    allowed = {"__dirname", "HOME"}
    unknown = set()
    for value in manifest["server"]["mcp_config"]["env"].values():
        for match in REFERENCE.finditer(value):
            token = match.group(1)
            if token.startswith("user_config.") or token in allowed:
                continue
            unknown.add(token)
    for key, spec in manifest["user_config"].items():
        default = spec.get("default")
        if not isinstance(default, str):
            continue
        for match in REFERENCE.finditer(default):
            token = match.group(1)
            if token not in allowed:
                unknown.add(f"{key}:{token}")
    assert unknown == set()


def test_identity_and_credential_settings_are_wired():
    manifest = load_manifest()
    env = manifest["server"]["mcp_config"]["env"]
    expected = {
        "GRAMPS_MCP_IDENTITY_MODE": "identity_mode",
        "GRAMPS_MCP_SERVICE_PRINCIPAL": "service_principal",
        "GRAMPS_MCP_TREE_ID": "tree_id",
        "GRAMPS_MCP_CREDENTIAL_STORE": "credential_store",
        "GRAMPS_MCP_CREDENTIAL_KEY": "credential_key",
        "GRAMPS_MCP_CREDENTIAL_KEY_FILE": "credential_key_file",
        "GRAMPS_MCP_CREDENTIAL_WRITE_BACK": "credential_write_back",
        "GRAMPS_MCP_DIFF_DIR": "diff_dir",
    }
    for env_name, key in expected.items():
        assert env[env_name] == f"${{user_config.{key}}}"
        assert key in manifest["user_config"]


def test_secret_fields_are_marked_sensitive():
    manifest = load_manifest()
    for key in (
        "password",
        "access_token",
        "credential_key",
        "embedding_api_key",
    ):
        assert manifest["user_config"][key]["sensitive"] is True


def test_unsigned_bundle_labeling_is_explicit():
    script = (ROOT / "scripts" / "build-mcpb.sh").read_text(encoding="utf-8")
    assert "MCPB signing: unsigned local build" in script
    assert "MCPB-SIGNING.txt" in script

    release = (ROOT / ".github" / "workflows" / "release.yml").read_text(
        encoding="utf-8"
    )
    assert "MCPB signing: unsigned (no signing secrets configured)" in release
    assert "MCPB signing: unsigned (incomplete signing secrets)" in release
    assert "MCPB-SIGNING.txt" in release


def test_first_run_paths_follow_environment(monkeypatch, tmp_path):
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
    ):
        monkeypatch.delenv(name, raising=False)

    paths = resolve_first_run_paths()
    if os.name == "nt":
        assert paths.data == tmp_path / "localappdata" / "gramps-mcp"
        assert paths.journal == (
            tmp_path / "localappdata" / "gramps-mcp" / "journal"
        )
    else:
        assert paths.data == tmp_path / "data" / "gramps-mcp"
        assert paths.journal == tmp_path / "state" / "gramps-mcp" / "journal"
    assert paths.review == tmp_path / "state" / "gramps-mcp" / "reviews"
    assert paths.diff == tmp_path / "state" / "gramps-mcp" / "diffs"
    assert paths.temp == paths.data / "tmp"


@POSIX_ONLY
def test_first_run_initialization_is_idempotent(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("GRAMPS_MCP_CONFIG", str(tmp_path / "missing.env"))
    for name in (
        "GRAMPS_MCP_DATA_DIR",
        "GRAMPS_MCP_REVIEW_DIR",
        "GRAMPS_MCP_DIFF_DIR",
        "GRAMPS_MCP_JOURNAL_DIR",
    ):
        monkeypatch.delenv(name, raising=False)

    first = build_first_run_report(create=True, probe=True)
    assert first["ok"] is True, first
    assert set(first["directories"]) == set(FIRST_RUN_DIRECTORY_NAMES)
    for name, info in first["directories"].items():
        path = Path(info["path"])
        assert path.is_dir(), (name, path)
        assert info["writable"] is True, (name, info)
        assert stat.S_IMODE(path.stat().st_mode) == 0o700, (name, info)
        assert info["probe"]["mode"] == "0600", (name, info)
        assert info["probe"]["removed"] is True, (name, info)

    second = build_first_run_report(create=True, probe=True)
    assert second["ok"] is True, second
    assert second["created"] == []
    assert second["repaired"] == []


@POSIX_ONLY
def test_first_run_status_is_read_only_for_permission_drift(
    monkeypatch, tmp_path
):
    isolate_first_run_env(monkeypatch, tmp_path)
    created = build_first_run_report(create=True, probe=True)
    assert created["ok"] is True, created
    targets = [
        Path(created["directories"][name]["path"])
        for name in ("data", "review")
    ]
    for path in targets:
        path.chmod(0o755)
    before = {path: stat.S_IMODE(path.stat().st_mode) for path in targets}

    status = first_run_status()

    assert status["ok"] is False
    assert status["applied"] is False
    assert status["repaired"] == []
    assert set(status["drifted"]) >= {"data", "review"}
    for name in ("data", "review"):
        info = status["directories"][name]
        assert info["mode"] == "0755"
        assert info["mode_ok"] is False
        assert info["drifted"] is True
        assert info["repaired"] is False
        assert info["ok"] is False
    assert before == {
        path: stat.S_IMODE(path.stat().st_mode) for path in targets
    }


@POSIX_ONLY
def test_first_run_check_does_not_repair_and_exits_nonzero(
    monkeypatch, tmp_path, capsys
):
    isolate_first_run_env(monkeypatch, tmp_path)
    created = build_first_run_report(create=True, probe=True)
    data_dir = Path(created["directories"]["data"]["path"])
    data_dir.chmod(0o755)

    assert first_run_main(["--check"]) == 1
    payload = json.loads(capsys.readouterr().out)

    assert payload["ok"] is False
    report = payload["first_run"]
    assert report["applied"] is False
    assert report["repaired"] == []
    assert report["directories"]["data"]["mode"] == "0755"
    assert report["directories"]["data"]["drifted"] is True
    assert report["directories"]["data"]["ok"] is False
    assert stat.S_IMODE(data_dir.stat().st_mode) == 0o755


@POSIX_ONLY
def test_first_run_repairs_drift_when_requested(
    monkeypatch, tmp_path, capsys
):
    isolate_first_run_env(monkeypatch, tmp_path)
    created = build_first_run_report(create=True, probe=True)
    targets = [
        Path(created["directories"][name]["path"])
        for name in ("data", "review")
    ]
    for path in targets:
        path.chmod(0o755)

    assert run_doctor(["--first-run"]) == 0
    payload = json.loads(capsys.readouterr().out)

    assert payload["ok"] is True
    report = payload["first_run"]
    assert set(report["repaired"]) >= {"data", "review"}
    assert report["drifted"] == []
    for path in targets:
        assert stat.S_IMODE(path.stat().st_mode) == 0o700


def test_first_run_status_does_not_create_missing_directories(
    monkeypatch, tmp_path
):
    isolate_first_run_env(monkeypatch, tmp_path)

    status = first_run_status()

    assert status["ok"] is False
    assert status["applied"] is False
    assert set(status["missing"]) == set(FIRST_RUN_DIRECTORY_NAMES)
    for path in resolve_first_run_paths().as_dict().values():
        assert not path.exists()


def test_doctor_first_run_output_is_redacted(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("GRAMPS_MCP_CONFIG", str(tmp_path / "missing.env"))
    monkeypatch.setenv("GRAMPS_PASSWORD", "first-run-super-secret")
    monkeypatch.setenv(
        "GRAMPS_MCP_CREDENTIAL_KEY", "first-run-credential-secret"
    )
    for name in (
        "GRAMPS_MCP_DATA_DIR",
        "GRAMPS_MCP_REVIEW_DIR",
        "GRAMPS_MCP_DIFF_DIR",
        "GRAMPS_MCP_JOURNAL_DIR",
    ):
        monkeypatch.delenv(name, raising=False)

    assert run_doctor(["--first-run"]) == 0
    output = capsys.readouterr().out
    assert "first-run-super-secret" not in output
    assert "first-run-credential-secret" not in output
    payload = json.loads(output)
    assert payload["ok"] is True
    assert payload["first_run"]["identity"]["mode"] == "local"
    assert payload["first_run"]["credentials"]["key_configured"] is True
    assert set(payload["first_run"]["directories"]) == set(
        FIRST_RUN_DIRECTORY_NAMES
    )
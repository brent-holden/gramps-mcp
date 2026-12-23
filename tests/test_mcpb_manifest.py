from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MANIFEST = ROOT / "mcpb" / "manifest.json"
REFERENCE = re.compile(r"\$\{([^}]+)\}")
ENV_NAME = re.compile(r"^[A-Z_][A-Z0-9_]*$")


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
    for key in ("review_dir", "data_dir"):
        for match in REFERENCE.finditer(manifest["user_config"][key]["default"]):
            token = match.group(1)
            if token not in allowed:
                unknown.add(token)
    assert unknown == set()
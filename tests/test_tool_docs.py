from __future__ import annotations

import json
from pathlib import Path

from gramps_mcp import __version__
from gramps_mcp.toolsets import ESSENTIAL_TOOL_NAMES
from gramps_mcp.tool_docs import (
    DOCS_DIR,
    MANIFEST_PATH,
    build_manifest,
    generate_all,
)


def test_generation_is_deterministic():
    first = build_manifest()
    second = build_manifest()
    assert first == second
    assert first["server_version"] == __version__


def test_manifest_contains_deterministic_content_hashes():
    first = build_manifest()
    second = build_manifest()
    for name, entry in first["tools"].items():
        assert entry["schema_hash"].startswith("sha256:"), name
        assert entry["description_hash"].startswith("sha256:"), name
        assert entry["schema_hash"] == second["tools"][name]["schema_hash"], name
        assert (
            entry["description_hash"]
            == second["tools"][name]["description_hash"]
        ), name


def test_check_passes_on_checked_in_tree():
    assert generate_all(check=True) == 0


def test_reference_contains_every_tool_and_essential_examples():
    reference = (DOCS_DIR / "tool-reference.md").read_text(encoding="utf-8")
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    for name in manifest["tools"]:
        assert f"`{name}`" in reference, name
    for name in ESSENTIAL_TOOL_NAMES:
        assert f"`{name}`" in reference
    assert "Example" in reference


def test_generated_files_exist_and_are_sorted():
    manifest_text = MANIFEST_PATH.read_text(encoding="utf-8")
    catalog_text = (DOCS_DIR / "tool-catalog.json").read_text(
        encoding="utf-8"
    )
    assert manifest_text == catalog_text
    assert manifest_text.endswith("\n")
    parsed = json.loads(manifest_text)
    assert list(parsed) == sorted(parsed)
    assert (DOCS_DIR / "client-profiles.md").is_file()
    assert Path(DOCS_DIR / "tool-reference.md").is_file()
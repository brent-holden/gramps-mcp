"""Mechanical traceability checks for the security threat model.

The threat model is only useful as a verification artifact if its mitigation
and test references stay real.  These tests parse the Markdown tables and
resolve every referenced test node ID against the test sources, so a renamed
or deleted control test cannot silently leave a mitigation unmapped.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_THREAT_MODEL = _ROOT / "docs" / "security" / "threat-model.md"


def _section(text: str, heading: str, next_heading: str) -> str:
    return text.split(heading, 1)[1].split(next_heading, 1)[0]


def _ids(rows: list[tuple[str, str]], prefix: str) -> set[str]:
    """Return the contiguous ``PREFIX-01..NN`` set declared by ``rows``."""

    values = [row_id for row_id, _ in rows]
    assert len(values) == len(set(values)), f"duplicate {prefix} IDs"
    expected = {f"{prefix}-{index:02d}" for index in range(1, len(values) + 1)}
    assert set(values) == expected
    return set(values)


def _table_rows(section: str, prefix: str) -> list[tuple[str, str]]:
    rows: list[tuple[str, str]] = []
    for line in section.splitlines():
        match = re.match(rf"\| ({prefix}-\d+) \|", line)
        if match:
            rows.append((match.group(1), line))
    return rows


def _test_references(section: str) -> list[tuple[str, str]]:
    """Return ``(mitigation, node_id)`` pairs from the traceability table."""

    references: list[tuple[str, str]] = []
    current_file: str | None = None
    for mitigation, row in _table_rows(section, "M"):
        for span in re.findall(r"`([^`]+)`", row):
            if span.startswith("tests/"):
                current_file = span.split("::", 1)[0]
                references.append((mitigation, span))
            elif span.startswith("::") and current_file is not None:
                references.append((mitigation, current_file + span))
    return references


def _defined_tests(path: Path) -> set[str]:
    """Collect top-level and class-based test node IDs from one module."""

    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    names: set[str] = set()

    def visit(body: list[ast.stmt], prefix: str = "") -> None:
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.name.startswith("test_"):
                    names.add(prefix + node.name)
            elif isinstance(node, ast.ClassDef):
                visit(node.body, prefix=f"{node.name}::")

    visit(tree.body)
    return names


def test_threat_and_mitigation_ids_are_complete() -> None:
    text = _THREAT_MODEL.read_text(encoding="utf-8")
    threat_section = _section(
        text, "## 10. STRIDE threat register", "## 11."
    )
    mitigation_section = _section(
        text, "## 12. Mitigation-to-test traceability", "## 13."
    )
    _ids(_table_rows(threat_section, "T"), "T")
    _ids(_table_rows(mitigation_section, "M"), "M")


def test_every_threat_references_defined_mitigations() -> None:
    text = _THREAT_MODEL.read_text(encoding="utf-8")
    threat_section = _section(
        text, "## 10. STRIDE threat register", "## 11."
    )
    mitigation_section = _section(
        text, "## 12. Mitigation-to-test traceability", "## 13."
    )
    mitigations = _ids(_table_rows(mitigation_section, "M"), "M")
    for threat, row in _table_rows(threat_section, "T"):
        referenced = set(re.findall(r"M-\d+", row))
        assert referenced, f"{threat} has no mitigation"
        assert referenced <= mitigations, threat


def test_every_mitigation_has_a_resolvable_test() -> None:
    text = _THREAT_MODEL.read_text(encoding="utf-8")
    section = _section(
        text, "## 12. Mitigation-to-test traceability", "## 13."
    )
    mitigations = _ids(_table_rows(section, "M"), "M")
    references = _test_references(section)
    by_mitigation: dict[str, list[str]] = {}
    for mitigation, node_id in references:
        by_mitigation.setdefault(mitigation, []).append(node_id)
    assert set(by_mitigation) == mitigations

    cache: dict[Path, set[str]] = {}
    missing: list[str] = []
    for mitigation, node_ids in sorted(by_mitigation.items()):
        assert node_ids, f"{mitigation} has no test reference"
        for node_id in node_ids:
            path_text, separator, test_name = node_id.partition("::")
            assert separator and test_name, node_id
            path = _ROOT / path_text
            if not path.is_file():
                missing.append(f"{mitigation}: {node_id} (file missing)")
                continue
            if path not in cache:
                cache[path] = _defined_tests(path)
            if test_name not in cache[path]:
                missing.append(f"{mitigation}: {node_id}")
    assert not missing, "unresolved threat-model test references:\n" + "\n".join(
        missing
    )


@pytest.mark.parametrize(
    "reference",
    [
        "tests/security/test_path_isolation.py::test_tenant_path_rejects_traversal_and_symlink_escape",
        "tests/security/test_notification_isolation.py::test_change_subscription_id_non_delivery_and_bounded_wait",
        "tests/security/test_credential_store.py::test_whole_file_restore_replays_previous_generation",
    ],
)
def test_traceability_resolver_accepts_known_nodes(reference: str) -> None:
    path_text, _, test_name = reference.partition("::")
    assert test_name in _defined_tests(_ROOT / path_text)
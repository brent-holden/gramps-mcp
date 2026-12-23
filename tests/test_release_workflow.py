from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"


def read_workflow(name: str) -> str:
    return (WORKFLOWS / name).read_text(encoding="utf-8")


def job_block(text: str, job: str) -> str:
    match = re.search(
        rf"^  {re.escape(job)}:\n(.*?)(?=^  \S|\Z)", text, re.MULTILINE | re.DOTALL
    )
    assert match is not None, f"job {job!r} not found"
    return match.group(1)


def step_block(job: str, step_name: str) -> str:
    match = re.search(
        rf"^      - name: {re.escape(step_name)}\n(.*?)(?=^      - |\Z)",
        job,
        re.MULTILINE | re.DOTALL,
    )
    assert match is not None, f"step {step_name!r} not found"
    return match.group(1)


@pytest.fixture(scope="module")
def release() -> str:
    return read_workflow("release.yml")


@pytest.fixture(scope="module")
def packaging() -> str:
    return read_workflow("packaging.yml")


@pytest.fixture(scope="module")
def tests_workflow() -> str:
    return read_workflow("test.yml")


def test_release_has_test_gate(release: str):
    test_job = job_block(release, "test")
    assert "ruff check src tests" in test_job
    assert "mypy src/gramps_mcp" in test_job
    assert "pytest -q" in test_job
    assert "python -m gramps_mcp.tool_docs --check" in test_job
    assert "needs: test" in job_block(release, "verify")


@pytest.mark.parametrize("job", ["pypi", "container", "mcpb"])
def test_publishing_jobs_depend_on_verify(release: str, job: str):
    assert re.search(r"needs:\s*(\[[^]]*\bverify\b[^]]*\b|verify\b)", job_block(release, job))


def test_pypi_uses_trusted_publishing(release: str):
    pypi = job_block(release, "pypi")
    assert "id-token: write" in pypi
    assert "pypa/gh-action-pypi-publish" in pypi
    assert "PYPI_API_TOKEN" not in pypi
    assert "password:" not in pypi
    assert "continue-on-error" not in pypi
    assert "if: always()" not in pypi


def test_formula_depends_on_pypi_and_skips_prereleases(release: str):
    formula = job_block(release, "formula")
    assert re.search(r"needs:\s*\[verify,\s*pypi\]", formula)
    assert "!github.event.release.prerelease" in formula
    assert "brew install --build-from-source" in formula
    assert "brew test" in formula


def test_ghcr_tags_use_verified_version(release: str):
    container = job_block(release, "container")
    assert "type=raw,value=latest" in container
    assert "needs.verify.outputs.tag" in container
    assert "needs.verify.outputs.version" in container
    assert "!github.event.release.prerelease" in container


def test_mcpb_signing_and_assets(release: str):
    mcpb = job_block(release, "mcpb")
    assert "MCPB_SIGNING_CERT" in mcpb
    assert "MCPB_SIGNING_KEY" in mcpb
    assert "MCPB_SIG_V1" in mcpb
    assert "MCPB_SIG_END" in mcpb
    assert "MCPB-SIGNING.txt" in mcpb
    assert "dist/*.mcpb" in mcpb
    assert "signing failed" in mcpb


def test_mcpb_info_is_non_gating(release: str):
    mcpb = job_block(release, "mcpb")
    info = step_block(mcpb, "Show MCPB bundle info (non-gating)")
    assert "continue-on-error: true" in info
    assert "mcpb@${MCPB_CLI_VERSION}\" info" in info or "mcpb@${MCPB_CLI_VERSION} info" in info


def test_post_publish_smoke_jobs(release: str):
    for job, dependency in (
        ("pypi-smoke", "pypi"),
        ("ghcr-smoke", "container"),
        ("mcpb-smoke", "mcpb"),
    ):
        block = job_block(release, job)
        assert re.search(rf"needs:\s*\[[^]]*\b{dependency}\b", block)
        assert "for attempt in $(seq 1 10)" in block


def test_mcpb_smoke_scopes_token_to_download(release: str):
    job = job_block(release, "mcpb-smoke")
    job_env = job.split("steps:", 1)[0]
    assert "GH_TOKEN" not in job_env
    download = step_block(job, "Download release assets with retries")
    assert "GH_TOKEN: ${{ secrets.GITHUB_TOKEN }}" in download


def test_release_has_concurrency_and_timeouts(release: str):
    assert re.search(r"^concurrency:", release, re.MULTILINE)
    assert "cancel-in-progress: false" in release
    for job in (
        "test",
        "verify",
        "pypi",
        "container",
        "mcpb",
        "pypi-smoke",
        "ghcr-smoke",
        "mcpb-smoke",
        "formula",
    ):
        assert "timeout-minutes:" in job_block(release, job), job


def test_packaging_has_dispatch_artifacts_and_smokes(packaging: str):
    assert re.search(r"^\s+workflow_dispatch:", packaging, re.MULTILINE)
    assert "actions/upload-artifact" in packaging
    assert "python-dist" in packaging
    assert "name: mcpb" in packaging
    assert "scripts/smoke-stdio.py" in packaging
    assert "./hermes/install.sh /tmp/gramps-hermes-smoke" in packaging
    assert "GRAMPS_MCP_REF" in packaging


def test_lint_workflow_has_actionlint_shellcheck_and_py_compile(tests_workflow: str):
    assert re.search(r"^permissions:\n  contents: read", tests_workflow, re.M)
    assert "python -m gramps_mcp.tool_docs --check" in tests_workflow
    assert "actionlint" in tests_workflow
    assert "shellcheck" in tests_workflow
    assert "bash -n" in tests_workflow
    assert "py_compile" in tests_workflow
    assert "scripts/bump-version.py" in tests_workflow


def test_release_prep_workflow_exists():
    prep = read_workflow("release-prep.yml")
    assert re.search(r"^\s+workflow_dispatch:", prep, re.MULTILINE)
    assert "scripts/bump-version.py" in prep
    assert "python -m gramps_mcp.tool_docs" in prep
    assert "python -m gramps_mcp.tool_docs --check" in prep
    assert "tests/fixtures/read_tools.txt" in prep
    for path in (
        "src/gramps_mcp/tool_manifest.json",
        "docs/tool-catalog.json",
        "docs/tool-reference.md",
        "docs/client-profiles.md",
    ):
        assert path in prep
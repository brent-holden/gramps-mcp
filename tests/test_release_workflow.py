from __future__ import annotations

import ast
import json
import os
import re
import shutil
import subprocess
import sys
import textwrap
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"


def project_version() -> str:
    return tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))[
        "project"
    ]["version"]


FAKE_BUILDAH = r"""
#!/usr/bin/env bash
set -euo pipefail
state="${FAKE_BUILD_STATE:?}"
printf 'buildah %s\n' "$*" >> "$state/calls.log"
key_for() { printf '%s' "$1" | tr '/:' '__'; }
cmd="${1:-}"
shift || true
case "$cmd" in
  manifest)
    sub="${1:-}"; shift || true
    case "$sub" in
      inspect)
        ref="${1:-}"; key="$(key_for "$ref")"
        if [[ -f "$state/entries_$key" ]]; then
          python3 - "$state/entries_$key" <<'PY'
import json
import sys

with open(sys.argv[1], encoding="utf-8") as handle:
    entries = [json.loads(line) for line in handle if line.strip()]
print(json.dumps({"manifests": entries}))
PY
          exit 0
        fi
        exit 1
        ;;
      rm)
        ref="${1:-}"; key="$(key_for "$ref")"
        rm -f "$state/entries_$key" "$state/image_$key"
        exit 0
        ;;
      push)
        printf 'manifest-push %s\n' "$*" >> "$state/push.log"
        exit 0
        ;;
    esac
    ;;
  inspect)
    if [[ "${1:-}" == "--type" ]]; then shift 2; fi
    ref="${1:-}"; key="$(key_for "$ref")"
    if [[ -f "$state/image_$key" ]]; then echo '{}'; exit 0; fi
    exit 1
    ;;
  rmi)
    ref=""
    while (($#)); do
      case "$1" in
        -*) shift ;;
        *) ref="$1"; shift ;;
      esac
    done
    key="$(key_for "$ref")"
    rm -f "$state/image_$key" "$state/entries_$key"
    exit 0
    ;;
  build)
    manifest=""; platforms=""
    while (($#)); do
      case "$1" in
        --manifest) manifest="$2"; shift 2 ;;
        --platform) platforms="$2"; shift 2 ;;
        *) shift ;;
      esac
    done
    key="$(key_for "$manifest")"
    IFS=',' read -ra plats <<< "$platforms"
    for platform in "${plats[@]}"; do
      os_name="${platform%%/*}"
      rest="${platform#*/}"
      arch="${rest%%/*}"
      if [[ "$rest" == */* ]]; then
        printf '{"platform":{"os":"%s","architecture":"%s","variant":"%s"}}\n' \
          "$os_name" "$arch" "${rest#*/}"
      else
        printf '{"platform":{"os":"%s","architecture":"%s"}}\n' \
          "$os_name" "$arch"
      fi
    done >> "$state/entries_$key"
    exit 0
    ;;
  tag)
    src_key="$(key_for "$1")"; dst_key="$(key_for "$2")"
    if [[ -f "$state/entries_$src_key" ]]; then
      cp "$state/entries_$src_key" "$state/entries_$dst_key"
    fi
    exit 0
    ;;esac
exit 0
"""

FAKE_PODMAN = r"""
#!/usr/bin/env bash
printf 'podman %s\n' "$*" >> "${FAKE_BUILD_STATE:?}/calls.log"
exit 0
"""

FAKE_DOCKER = r"""
#!/usr/bin/env bash
set -euo pipefail
state="${FAKE_DOCKER_STATE:?}"
printf 'docker %s\n' "$*" >> "$state/calls.log"
key_for() { printf '%s' "$1" | tr '/:' '__'; }
cmd="${1:-}"
shift || true
case "$cmd" in
  buildx)
    sub="${1:-}"; shift || true
    case "$sub" in
      version) exit 0 ;;
      inspect)
        if [[ "${1:-}" == "--bootstrap" ]]; then shift; fi
        name="${1:-}"
        if [[ -f "$state/builder_$name" ]]; then
          printf 'Name: %s\nDriver: %s\n' "$name" "$(cat "$state/builder_$name")"
          exit 0
        fi
        exit 1
        ;;
      create)
        name=""; driver=""
        while (($#)); do
          case "$1" in
            --name) name="$2"; shift 2 ;;
            --driver) driver="$2"; shift 2 ;;
            *) shift ;;
          esac
        done
        printf '%s' "$driver" > "$state/builder_$name"
        exit 0
        ;;
      build)
        printf 'buildx-build %s\n' "$*" >> "$state/build.log"
        exit 0
        ;;
      imagetools)
        action="${1:-}"; shift || true
        ref="${1:-}"; shift || true
        key="$(key_for "$ref")"
        mode=""
        while (($#)); do
          case "$1" in
            --raw) mode=raw; shift ;;
            --format) mode=format; shift 2 ;;
            *) shift ;;
          esac
        done
        if [[ "$mode" == raw ]]; then
          [[ -f "$state/raw_$key" ]] && cat "$state/raw_$key" || exit 1
        else
          [[ -f "$state/digest_$key" ]] && cat "$state/digest_$key" || exit 1
        fi
        exit 0
        ;;
    esac
    ;;
  info) exit 0 ;;
  run)
    name=""; platform=""
    while (($#)); do
      case "$1" in
        --name) name="$2"; shift 2 ;;
        --platform) platform="$2"; shift 2 ;;
        *) shift ;;
      esac
    done
    printf '%s' "$platform" > "$state/container_$name"
    echo fake-container-id
    exit 0
    ;;
  exec)
    name="${1:-}"; shift || true
    if [[ "${1:-}" == "uname" ]]; then
      platform="$(cat "$state/container_$name" 2>/dev/null || true)"
      case "$platform" in
        linux/amd64) echo x86_64 ;;
        linux/arm64) echo aarch64 ;;
        linux/arm/v7) echo armv7l ;;
        *) echo unknown ;;
      esac
    fi
    exit 0
    ;;
  pull|tag|rm|logs) exit 0 ;;
esac
exit 0
"""

FAKE_CURL = r"""
#!/usr/bin/env bash
printf 'curl %s\n' "$*" >> "${FAKE_DOCKER_STATE:?}/calls.log"
printf '{"status":"healthy","version":"%s"}\n' "${FAKE_VERSION:-0.7.0}"
"""


def write_executable(path: Path, content: str) -> None:
    path.write_text(textwrap.dedent(content).lstrip("\n"), encoding="utf-8")
    path.chmod(0o755)


def make_sandbox(
    tmp_path: Path, *, buildah: bool = False, docker: bool = False, curl: bool = False
) -> Path:
    """Create a minimal PATH with fake container tools.

    Only the requested fakes plus the utilities the scripts invoke are exposed,
    so engine auto-detection sees exactly the tools a test intends.
    """
    bindir = tmp_path / "bin"
    bindir.mkdir()
    tools = [
        "bash",
        "cat",
        "cp",
        "dirname",
        "grep",
        "mkdir",
        "rm",
        "sed",
        "seq",
        "sleep",
        "tr",
        "awk",
    ]
    for tool in tools:
        source = shutil.which(tool)
        assert source is not None, f"required test utility {tool!r} not found"
        (bindir / tool).symlink_to(source)
    (bindir / "python3").symlink_to(sys.executable)
    if buildah:
        write_executable(bindir / "buildah", FAKE_BUILDAH)
        write_executable(bindir / "podman", FAKE_PODMAN)
    if docker:
        write_executable(bindir / "docker", FAKE_DOCKER)
    if curl:
        write_executable(bindir / "curl", FAKE_CURL)
    return bindir


def run_script(
    script: str,
    args: list[str],
    *,
    path: Path,
    env_extra: dict[str, str],
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": str(path),
        "HOME": str(path.parent),
        "FAKE_VERSION": project_version(),
    }
    env.update(env_extra)
    return subprocess.run(
        ["/bin/bash", str(ROOT / "scripts" / script), *args],
        cwd=cwd or ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def state_key(ref: str) -> str:
    return ref.replace("/", "_").replace(":", "_")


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
    assert re.search(
        r"needs:\s*(\[[^]]*\bverify\b[^]]*\b|verify\b)", job_block(release, job)
    )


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


def test_container_builds_multiarch_with_pinned_qemu_and_buildx(release: str):
    container = job_block(release, "container")
    assert re.search(r"docker/setup-qemu-action@[0-9a-f]{40}\s+# v3", container)
    assert re.search(r"docker/setup-buildx-action@[0-9a-f]{40}\s+# v3", container)
    assert (
        "docker/setup-qemu-action@c7c53464625b32c7a7e944ae62b3e17d2b600130 # v3"
        in container
    )
    assert (
        "docker/setup-buildx-action@8d2750c68a42422c14e847fe6c8ac0403b4cbd6f # v3"
        in container
    )
    assert re.search(r"docker/build-push-action@[0-9a-f]{40}\s+# v6", container)
    assert "platforms: linux/amd64,linux/arm64" in container
    assert "push: true" in container


def test_ghcr_smoke_verifies_manifest_and_both_architectures(release: str):
    smoke = job_block(release, "ghcr-smoke")
    assert re.search(r"docker/setup-qemu-action@[0-9a-f]{40}", smoke)
    assert "scripts/verify-container-manifest.sh" in smoke
    assert "--platform linux/amd64" in smoke
    assert "--platform linux/arm64" in smoke
    assert "--expected-version" in smoke
    assert "for attempt in $(seq 1 10)" in smoke


@pytest.mark.parametrize(
    "script", ["build-multiarch.sh", "verify-container-manifest.sh"]
)
def test_multiarch_scripts_exist_and_cover_platforms(script: str):
    path = ROOT / "scripts" / script
    assert path.is_file()
    assert path.stat().st_mode & 0o111, f"{script} must be executable"
    text = path.read_text(encoding="utf-8")
    assert "linux/amd64" in text
    assert "linux/arm64" in text
    assert "/health" in text


def test_verify_container_manifest_checks_digest_and_platforms():
    text = (ROOT / "scripts" / "verify-container-manifest.sh").read_text(
        encoding="utf-8"
    )
    assert "Manifest.Digest" in text
    assert "imagetools inspect" in text
    assert "skopeo" in text
    assert "manifest is missing platforms" in text
    assert "manifest has duplicate platform entries" in text
    assert "empty digest" in text
    assert "${IMAGE}@${VERIFIED_DIGEST}" in text
    assert "uname -m" in text


@pytest.mark.parametrize(
    "script", ["build-multiarch.sh", "verify-container-manifest.sh"]
)
def test_embedded_python_is_python311_compatible(script: str):
    text = (ROOT / "scripts" / script).read_text(encoding="utf-8")
    snippets = re.findall(r"python3 -c '([^']*)'", text, re.DOTALL)
    snippets += re.findall(r"<<'PY'\n(.*?)\nPY", text, re.DOTALL)
    assert snippets, f"no embedded Python found in {script}"
    for snippet in snippets:
        # PEP 701 f-string syntax is 3.12+; the project supports 3.11.
        ast.parse(snippet, filename=script, feature_version=(3, 11))


def run_manifest_parser(payload: dict, platforms: str = "linux/amd64,linux/arm64"):
    text = (ROOT / "scripts" / "verify-container-manifest.sh").read_text(
        encoding="utf-8"
    )
    snippet = re.findall(r"python3 -c '([^']*)'", text, re.DOTALL)[0]
    return subprocess.run(
        [sys.executable, "-c", snippet, platforms],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        check=False,
    )


def test_verify_manifest_rejects_duplicate_and_missing_platforms():
    def entry(arch: str) -> dict:
        return {"platform": {"os": "linux", "architecture": arch}}

    valid = run_manifest_parser({"manifests": [entry("amd64"), entry("arm64")]})
    assert valid.returncode == 0, valid.stderr
    assert "linux/amd64, linux/arm64" in valid.stdout

    # Docker Hub and buildkit may emit arm64 as linux/arm64/v8. The
    # variant-qualified entry must still satisfy a linux/arm64 requirement.
    variant_entry = {
        "platform": {"os": "linux", "architecture": "arm64", "variant": "v8"}
    }
    variant = run_manifest_parser({"manifests": [entry("amd64"), variant_entry]})
    assert variant.returncode == 0, variant.stderr
    assert "linux/arm64" in variant.stdout
    assert "linux/arm64/v8" in variant.stdout

    duplicate = run_manifest_parser(
        {"manifests": [entry("amd64"), entry("arm64"), entry("amd64")]}
    )
    assert duplicate.returncode != 0
    assert "duplicate platform entries" in duplicate.stderr

    duplicate_variant = run_manifest_parser(
        {"manifests": [entry("amd64"), variant_entry, variant_entry]}
    )
    assert duplicate_variant.returncode != 0
    assert "linux/arm64/v8" in duplicate_variant.stderr

    missing = run_manifest_parser({"manifests": [entry("amd64")]})
    assert missing.returncode != 0
    assert "manifest is missing platforms" in missing.stderr


def test_build_multiarch_recreates_buildah_targets():
    text = (ROOT / "scripts" / "build-multiarch.sh").read_text(encoding="utf-8")
    assert "buildah manifest rm" in text
    assert "buildah rmi -f" in text
    assert text.index("remove_buildah_ref") < text.index("buildah build --platform")


def test_build_multiarch_buildx_push_uses_container_builder_and_fresh_pull():
    text = (ROOT / "scripts" / "build-multiarch.sh").read_text(encoding="utf-8")
    assert "docker buildx create" in text
    assert "--driver docker-container" in text
    assert '--builder "$BUILDX_BUILDER"' in text
    assert 'pull_policy="always"' in text
    assert '--pull="$pull_policy"' in text


def test_multiarch_release_docs_exist():
    releasing = (ROOT / "RELEASING.md").read_text(encoding="utf-8")
    assert "linux/amd64" in releasing
    assert "linux/arm64" in releasing
    assert "scripts/build-multiarch.sh" in releasing
    assert "scripts/verify-container-manifest.sh" in releasing
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "multi-architecture" in readme.lower()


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
    assert (
        'mcpb@${MCPB_CLI_VERSION}" info' in info
        or "mcpb@${MCPB_CLI_VERSION} info" in info
    )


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


def test_packaging_nix_job_uses_committed_lock(packaging: str):
    nix = job_block(packaging, "nix")
    assert "cachix/install-nix-action" in nix
    assert "experimental-features = nix-command flakes" in nix
    assert "test -s flake.lock" in nix
    assert "nix flake check --no-update-lock-file" in nix
    assert "nix build --no-update-lock-file .#gramps-web-mcp" in nix
    # The old ephemeral `nix flake lock` step must stay gone.
    assert "nix flake lock" not in nix
    for script in ("gramps-mcp", "gramps-mcp-doctor", "gramps-mcp-tool-docs"):
        assert f"./result/bin/{script} --help" in nix


def test_packaging_nix_path_filters_cover_lock_and_wrapper(packaging: str):
    path_blocks = re.findall(r"^    paths:\n((?:      - [^\n]*\n)+)", packaging, re.M)
    assert len(path_blocks) == 2, "expected push and pull_request path filters"
    for block in path_blocks:
        for path in ("flake.nix", "flake.lock", "scripts/nix-verify.sh"):
            assert f'"{path}"' in block, path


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


# ---------------------------------------------------------------------------
# WS14: multi-architecture build/verify behavior
# ---------------------------------------------------------------------------


def run_buildah_manifest_parser(
    payload: dict, platforms: str = "linux/amd64,linux/arm64"
) -> subprocess.CompletedProcess[str]:
    text = (ROOT / "scripts" / "build-multiarch.sh").read_text(encoding="utf-8")
    snippets = re.findall(r"python3 -c '([^']*)'", text, re.DOTALL)
    parser = next(
        (snippet for snippet in snippets if 'index.get("manifests"' in snippet),
        None,
    )
    assert parser is not None, "manifest parser not found in build-multiarch.sh"
    return subprocess.run(
        [sys.executable, "-c", parser, platforms],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        check=False,
    )


def test_build_multiarch_embedded_manifest_parser_runtime_python311():
    """The buildah manifest parser must stay 3.11-compatible and runnable."""
    text = (ROOT / "scripts" / "build-multiarch.sh").read_text(encoding="utf-8")
    snippets = re.findall(r"python3 -c '([^']*)'", text, re.DOTALL)
    parser = next(snippet for snippet in snippets if 'index.get("manifests"' in snippet)
    ast.parse(parser, filename="build-multiarch.sh", feature_version=(3, 11))

    def entry(arch: str, variant: str | None = None) -> dict:
        platform = {"os": "linux", "architecture": arch}
        if variant:
            platform["variant"] = variant
        return {"platform": platform}

    valid = run_buildah_manifest_parser({"manifests": [entry("amd64"), entry("arm64")]})
    assert valid.returncode == 0, valid.stderr
    assert "linux/amd64, linux/arm64" in valid.stdout

    variant = run_buildah_manifest_parser(
        {"manifests": [entry("amd64"), entry("arm64", "v8")]}
    )
    assert variant.returncode == 0, variant.stderr
    assert "linux/arm64" in variant.stdout
    assert "linux/arm64/v8" in variant.stdout

    missing = run_buildah_manifest_parser({"manifests": [entry("amd64")]})
    assert missing.returncode != 0
    assert "manifest is missing platforms" in missing.stderr
    assert "linux/arm64" in missing.stderr


def buildah_usable() -> bool:
    if shutil.which("buildah") is None or shutil.which("podman") is None:
        return False
    return (
        subprocess.run(["buildah", "info"], capture_output=True, check=False).returncode
        == 0
    )


@pytest.mark.skipif(
    not buildah_usable(),
    reason="a working buildah and podman are required for the real manifest test",
)
def test_build_multiarch_rebuild_replaces_manifest_and_plain_image(tmp_path: Path):
    """A rebuild must not append to the previous manifest list.

    buildah build --manifest appends, so two builds without cleanup produce
    four entries. The script must remove the target first. The same applies
    when the target name is a regular (non-manifest) image.
    """
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    script = scripts / "build-multiarch.sh"
    shutil.copy2(ROOT / "scripts" / "build-multiarch.sh", script)
    (tmp_path / "Dockerfile").write_text(
        "FROM scratch\nCOPY payload.txt /payload.txt\n", encoding="utf-8"
    )
    (tmp_path / "payload.txt").write_text("ws14\n", encoding="utf-8")
    image = f"localhost/gramps-mcp-ws14-{os.getpid()}-{tmp_path.name}"
    version = project_version()

    def build(tag: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                str(script),
                "--image",
                image,
                "--tag",
                tag,
                "--expected-version",
                version,
                "--skip-health",
            ],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=False,
        )

    def manifest_count(tag: str) -> int:
        inspected = subprocess.run(
            ["buildah", "manifest", "inspect", f"{image}:{tag}"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert inspected.returncode == 0, inspected.stderr
        return len(json.loads(inspected.stdout)["manifests"])

    try:
        for _ in range(2):
            result = build("t1")
            assert result.returncode == 0, result.stderr
            assert manifest_count("t1") == 2

        plain = subprocess.run(
            [
                "buildah",
                "build",
                "-f",
                str(tmp_path / "Dockerfile"),
                "-t",
                f"{image}:plain",
                str(tmp_path),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert plain.returncode == 0, plain.stderr
        assert (
            subprocess.run(
                ["buildah", "manifest", "inspect", f"{image}:plain"],
                capture_output=True,
                check=False,
            ).returncode
            != 0
        ), "test setup should create a non-manifest image"

        replaced = build("plain")
        assert replaced.returncode == 0, replaced.stderr
        assert manifest_count("plain") == 2
    finally:
        for tag in ("t1", "plain"):
            subprocess.run(
                ["buildah", "manifest", "rm", f"{image}:{tag}"],
                capture_output=True,
                check=False,
            )
            subprocess.run(
                ["buildah", "rmi", "-f", f"{image}:{tag}"],
                capture_output=True,
                check=False,
            )


def test_engine_option_validation_and_auto_detection(tmp_path: Path):
    version = project_version()
    both = tmp_path / "both"
    both.mkdir()
    both_state = tmp_path / "both-state"
    both_state.mkdir()
    both_bin = make_sandbox(both, buildah=True, docker=True)
    env = {
        "FAKE_BUILD_STATE": str(both_state),
        "FAKE_DOCKER_STATE": str(both_state),
    }

    invalid = run_script(
        "build-multiarch.sh",
        ["--engine", "bogus", "--skip-health"],
        path=both_bin,
        env_extra=env,
    )
    assert invalid.returncode == 2
    assert "--engine must be auto, buildah, or buildx" in invalid.stderr

    auto_buildah = run_script(
        "build-multiarch.sh",
        [
            "--engine",
            "auto",
            "--image",
            "localhost/test",
            "--tag",
            "t1",
            "--expected-version",
            version,
            "--skip-health",
        ],
        path=both_bin,
        env_extra=env,
    )
    assert auto_buildah.returncode == 0, auto_buildah.stderr
    assert "with buildah" in auto_buildah.stdout

    docker_only = tmp_path / "docker-only"
    docker_only.mkdir()
    docker_state = tmp_path / "docker-state"
    docker_state.mkdir()
    docker_bin = make_sandbox(docker_only, docker=True)
    docker_env = {"FAKE_DOCKER_STATE": str(docker_state)}

    auto_buildx = run_script(
        "build-multiarch.sh",
        [
            "--engine",
            "auto",
            "--image",
            "localhost/test",
            "--tag",
            "t1",
            "--expected-version",
            version,
            "--skip-health",
        ],
        path=docker_bin,
        env_extra=docker_env,
    )
    assert auto_buildx.returncode == 0, auto_buildx.stderr
    assert "with buildx" in auto_buildx.stdout

    missing_buildah = run_script(
        "build-multiarch.sh",
        [
            "--engine",
            "buildah",
            "--image",
            "localhost/test",
            "--tag",
            "t1",
            "--expected-version",
            version,
            "--skip-health",
        ],
        path=docker_bin,
        env_extra=docker_env,
    )
    assert missing_buildah.returncode == 1
    assert "--engine buildah requires buildah and podman" in missing_buildah.stderr


def test_buildah_push_only_when_requested(tmp_path: Path):
    version = project_version()
    state = tmp_path / "state"
    state.mkdir()
    bindir = make_sandbox(tmp_path, buildah=True)
    env = {"FAKE_BUILD_STATE": str(state)}
    base_args = [
        "--engine",
        "buildah",
        "--image",
        "localhost/test",
        "--tag",
        "t1",
        "--expected-version",
        version,
        "--skip-health",
    ]

    local = run_script("build-multiarch.sh", base_args, path=bindir, env_extra=env)
    assert local.returncode == 0, local.stderr
    assert not (state / "push.log").exists(), "local build must not push"
    assert "manifest-push" not in (state / "calls.log").read_text(encoding="utf-8")

    pushed = run_script(
        "build-multiarch.sh", [*base_args, "--push"], path=bindir, env_extra=env
    )
    assert pushed.returncode == 0, pushed.stderr
    push_log = (state / "push.log").read_text(encoding="utf-8")
    assert "manifest-push" in push_log
    assert "docker://localhost/test:t1" in push_log


def test_buildx_local_uses_default_builder_load_and_pull_never(tmp_path: Path):
    version = project_version()
    state = tmp_path / "state"
    state.mkdir()
    bindir = make_sandbox(tmp_path, docker=True, curl=True)
    env = {"FAKE_DOCKER_STATE": str(state)}

    result = run_script(
        "build-multiarch.sh",
        [
            "--engine",
            "buildx",
            "--image",
            "localhost/test",
            "--tag",
            "local",
            "--tag",
            "extra",
            "--expected-version",
            version,
            "--port",
            "18310",
        ],
        path=bindir,
        env_extra=env,
    )
    assert result.returncode == 0, result.stderr

    build_log = (state / "build.log").read_text(encoding="utf-8")
    assert "--builder default" in build_log
    assert "--load" in build_log
    assert "--push" not in build_log
    assert "-t localhost/test:local-amd64" in build_log
    assert "-t localhost/test:local-arm64" in build_log

    calls = (state / "calls.log").read_text(encoding="utf-8")
    assert "docker tag localhost/test:local-amd64 localhost/test:extra-amd64" in calls
    assert "docker tag localhost/test:local-arm64 localhost/test:extra-arm64" in calls
    run_lines = [line for line in calls.splitlines() if line.startswith("docker run ")]
    assert len(run_lines) == 2
    assert all("--pull=never" in line for line in run_lines)
    assert any(
        "--platform linux/amd64" in line and "localhost/test:local-amd64" in line
        for line in run_lines
    )
    assert any(
        "--platform linux/arm64" in line and "localhost/test:local-arm64" in line
        for line in run_lines
    )


def test_buildx_push_creates_container_builder_and_uses_pull_always(tmp_path: Path):
    version = project_version()
    state = tmp_path / "state"
    state.mkdir()
    bindir = make_sandbox(tmp_path, docker=True, curl=True)
    env = {"FAKE_DOCKER_STATE": str(state)}

    result = run_script(
        "build-multiarch.sh",
        [
            "--engine",
            "buildx",
            "--push",
            "--image",
            "localhost/test",
            "--tag",
            "p1",
            "--tag",
            "p2",
            "--expected-version",
            version,
            "--port",
            "18320",
        ],
        path=bindir,
        env_extra=env,
    )
    assert result.returncode == 0, result.stderr

    calls = (state / "calls.log").read_text(encoding="utf-8")
    assert (
        "docker buildx create --name gramps-mcp-multiarch "
        "--driver docker-container --bootstrap" in calls
    )

    build_log = (state / "build.log").read_text(encoding="utf-8")
    assert "--builder gramps-mcp-multiarch" in build_log
    assert "--platform linux/amd64,linux/arm64" in build_log
    assert "-t localhost/test:p1" in build_log
    assert "-t localhost/test:p2" in build_log
    assert "--push" in build_log
    assert "--load" not in build_log

    run_lines = [line for line in calls.splitlines() if line.startswith("docker run ")]
    assert len(run_lines) == 2
    assert all("--pull=always" in line for line in run_lines)
    assert any("--platform linux/amd64" in line for line in run_lines)
    assert any("--platform linux/arm64" in line for line in run_lines)
    assert all("localhost/test:p1" in line for line in run_lines)


def test_buildx_push_rejects_incompatible_builder_driver(tmp_path: Path):
    state = tmp_path / "state"
    state.mkdir()
    (state / "builder_gramps-mcp-multiarch").write_text("docker", encoding="utf-8")
    bindir = make_sandbox(tmp_path, docker=True)
    env = {"FAKE_DOCKER_STATE": str(state)}

    result = run_script(
        "build-multiarch.sh",
        [
            "--engine",
            "buildx",
            "--push",
            "--image",
            "localhost/test",
            "--tag",
            "t1",
            "--expected-version",
            project_version(),
            "--skip-health",
        ],
        path=bindir,
        env_extra=env,
    )
    assert result.returncode == 1
    assert "multi-platform push requires docker-container" in result.stderr
    assert not (state / "build.log").exists(), "build must not start"


def test_buildx_push_accepts_existing_container_builder(tmp_path: Path):
    state = tmp_path / "state"
    state.mkdir()
    (state / "builder_custom").write_text("docker-container", encoding="utf-8")
    bindir = make_sandbox(tmp_path, docker=True)
    env = {"FAKE_DOCKER_STATE": str(state)}

    result = run_script(
        "build-multiarch.sh",
        [
            "--engine",
            "buildx",
            "--push",
            "--builder",
            "custom",
            "--image",
            "localhost/test",
            "--tag",
            "t1",
            "--expected-version",
            project_version(),
            "--skip-health",
        ],
        path=bindir,
        env_extra=env,
    )
    assert result.returncode == 0, result.stderr
    calls = (state / "calls.log").read_text(encoding="utf-8")
    assert "docker buildx inspect --bootstrap custom" in calls
    assert "docker buildx create" not in calls
    assert "--builder custom" in (state / "build.log").read_text(encoding="utf-8")


def write_verify_state(
    state: Path, digests: dict[str, str], raw: dict | None, raw_tag: str = "t1"
) -> None:
    for ref, digest in digests.items():
        (state / f"digest_{state_key(ref)}").write_text(digest, encoding="utf-8")
    if raw is not None:
        (state / f"raw_{state_key(f'localhost/test:{raw_tag}')}").write_text(
            json.dumps(raw), encoding="utf-8"
        )


def test_verify_container_manifest_pulls_exact_verified_digest(tmp_path: Path):
    version = project_version()
    digest = "sha256:" + "a" * 64
    state = tmp_path / "state"
    state.mkdir()
    write_verify_state(
        state,
        {"localhost/test:t1": digest, "localhost/test:t2": digest},
        {
            "manifests": [
                {"platform": {"os": "linux", "architecture": "amd64"}},
                {
                    "platform": {
                        "os": "linux",
                        "architecture": "arm64",
                        "variant": "v8",
                    }
                },
            ]
        },
    )
    bindir = make_sandbox(tmp_path, docker=True, curl=True)
    env = {"FAKE_DOCKER_STATE": str(state)}

    result = run_script(
        "verify-container-manifest.sh",
        [
            "--image",
            "localhost/test",
            "--tag",
            "t1",
            "--tag",
            "t2",
            "--expected-version",
            version,
            "--retries",
            "1",
            "--interval",
            "0",
            "--port",
            "18330",
        ],
        path=bindir,
        env_extra=env,
    )
    assert result.returncode == 0, result.stderr
    assert f"localhost/test:t1 -> {digest}" in result.stdout
    assert f"localhost/test:t2 -> {digest}" in result.stdout
    assert "linux/arm64/v8" in result.stdout
    assert f"Verified digest for all tags: {digest}" in result.stdout

    calls = (state / "calls.log").read_text(encoding="utf-8")
    pulls = [line for line in calls.splitlines() if line.startswith("docker pull ")]
    runs = [line for line in calls.splitlines() if line.startswith("docker run ")]
    assert len(pulls) == 2
    assert len(runs) == 2
    for line in pulls + runs:
        assert f"localhost/test@{digest}" in line
        assert ":t1" not in line and ":t2" not in line


def test_verify_container_manifest_rejects_empty_digest(tmp_path: Path):
    state = tmp_path / "state"
    state.mkdir()
    write_verify_state(state, {"localhost/test:t1": ""}, None)
    bindir = make_sandbox(tmp_path, docker=True)
    env = {"FAKE_DOCKER_STATE": str(state)}

    result = run_script(
        "verify-container-manifest.sh",
        [
            "--image",
            "localhost/test",
            "--tag",
            "t1",
            "--skip-run",
            "--retries",
            "1",
            "--interval",
            "0",
        ],
        path=bindir,
        env_extra=env,
    )
    assert result.returncode == 1
    assert "empty digest for localhost/test:t1" in result.stderr


def test_verify_container_manifest_rejects_tag_digest_mismatch(tmp_path: Path):
    state = tmp_path / "state"
    state.mkdir()
    write_verify_state(
        state,
        {
            "localhost/test:t1": "sha256:" + "a" * 64,
            "localhost/test:t2": "sha256:" + "b" * 64,
        },
        None,
    )
    bindir = make_sandbox(tmp_path, docker=True)
    env = {"FAKE_DOCKER_STATE": str(state)}

    result = run_script(
        "verify-container-manifest.sh",
        [
            "--image",
            "localhost/test",
            "--tag",
            "t1",
            "--tag",
            "t2",
            "--skip-run",
            "--retries",
            "1",
            "--interval",
            "0",
        ],
        path=bindir,
        env_extra=env,
    )
    assert result.returncode == 1
    assert "tag digest mismatch" in result.stderr


@pytest.mark.parametrize(
    ("manifests", "expected_error"),
    [
        (
            [
                {"platform": {"os": "linux", "architecture": "amd64"}},
                {"platform": {"os": "linux", "architecture": "arm64"}},
                {"platform": {"os": "linux", "architecture": "amd64"}},
            ],
            "duplicate platform entries",
        ),
        (
            [{"platform": {"os": "linux", "architecture": "amd64"}}],
            "manifest is missing platforms",
        ),
    ],
)
def test_verify_container_manifest_rejects_bad_platform_sets(
    tmp_path: Path, manifests: list[dict], expected_error: str
):
    state = tmp_path / "state"
    state.mkdir()
    write_verify_state(
        state,
        {"localhost/test:t1": "sha256:" + "a" * 64},
        {"manifests": manifests},
    )
    bindir = make_sandbox(tmp_path, docker=True)
    env = {"FAKE_DOCKER_STATE": str(state)}

    result = run_script(
        "verify-container-manifest.sh",
        [
            "--image",
            "localhost/test",
            "--tag",
            "t1",
            "--skip-run",
            "--retries",
            "1",
            "--interval",
            "0",
        ],
        path=bindir,
        env_extra=env,
    )
    assert result.returncode == 1
    assert expected_error in result.stderr


def test_multiarch_build_script_does_not_push_by_default():
    text = (ROOT / "scripts" / "build-multiarch.sh").read_text(encoding="utf-8")
    assert re.search(r"^PUSH=false$", text, re.MULTILINE)
    assert re.search(r"--push\) PUSH=true; shift ;;", text)
    assert re.search(
        r'if \[\[ "\$PUSH" == true && "\$ENGINE" == "buildah" \]\]; then',
        text,
    )

    push_start = text.index("    ensure_buildx_push_builder")
    push_end = text.index("  else\n    while IFS= read -r platform; do", push_start)
    push_buildx = text[push_start:push_end]
    assert '--push "$ROOT"' in push_buildx
    assert "--load" not in push_buildx

    local_start = text.index('      arch="${platform#linux/}"')
    local_end = text.index("    done < <(platform_list)\n  fi\nfi", local_start)
    local_buildx = text[local_start:local_end]
    assert "--load" in local_buildx
    assert "--push" not in local_buildx


def test_ghcr_smoke_verifies_single_digest_for_all_release_tags(release: str):
    smoke = job_block(release, "ghcr-smoke")
    assert re.search(r"needs:\s*\[verify,\s*container\]", smoke)
    assert "actions/checkout@" in smoke
    assert '--tag "$VERSION"' in smoke
    assert '--tag "$TAG"' in smoke
    assert 'if [[ "$PRERELEASE" != "true" ]]' in smoke
    assert "args+=(--tag latest)" in smoke
    assert smoke.count("scripts/verify-container-manifest.sh") == 1
    assert "verified=false" in smoke
    assert 'if [[ "$verified" != true ]]' in smoke


def test_release_has_no_cross_repository_tap_push(release: str):
    """WS16 external tap publication must stay out of the release workflow."""
    assert "homebrew-gramps-mcp" not in release
    assert "create-github-app-token" not in release
    formula = job_block(release, "formula")
    pushes = [
        line.strip() for line in formula.splitlines() if "git push" in line
    ]
    assert pushes == [
        'git push --force-with-lease --set-upstream origin "$branch"'
    ]
    assert "homebrew" not in " ".join(pushes).lower()

# Releasing

> **Release history:** `v0.6.0` exists as a Git tag and GitHub release, but it
> has **not** been published to PyPI because no trusted publisher was
> configured. Do not retag or recreate `v0.6.0`. The checked-in packaging now
> targets `0.7.0`; configure the pending PyPI publisher described below, then
> ship `0.7.0` through the `release-prep` workflow so the new pipeline and
> regenerated tool docs are exercised end to end.

## 1. Version bump

Update the version consistently in:

- `pyproject.toml`;
- `src/gramps_mcp/__init__.py`;
- `mcpb/manifest.json`;
- `Formula/gramps-web-mcp.rb` (`version`; the URL moves to the new GitHub tag
  and a valid non-zero `sha256` is preserved until the post-publish PyPI
  refresh; regenerate resources if dependencies changed);
- `deploy/nomad/gramps-mcp.nomad.hcl` and
  `deploy/nomad/gramps-mcp.vars.hcl.example` (the GHCR image tag).

`flake.nix` reads `project.version` from `pyproject.toml`, so it needs no
manual version edit. The checked-in packaging currently targets `0.7.0`; all
of these files must be reconciled to the release version before tagging.

For future releases, update all of them in one step (or run the `release-prep`
workflow, which also regenerates fixtures and opens a PR):

```bash
python scripts/bump-version.py X.Y.Z
# Prereleases use PEP 440: python scripts/bump-version.py 0.7.0rc1
```

The bump script points the formula at the new GitHub tag URL and preserves a
valid non-zero SHA. If no usable SHA exists it writes a non-zero placeholder;
all-zero SHAs are rejected. Re-running the same version leaves an
already-current formula untouched. `refresh-formula.py` replaces the URL/SHA
with the verified PyPI sdist after the release.

Use semantic versioning: patch for fixes, minor for features, major for
breaking changes.

If tools were added, removed, or renamed, regenerate the regression fixtures:

```bash
.venv/bin/python - <<'PY'
from pathlib import Path
import anyio
from gramps_mcp.server import build_server

read = sorted(
    tool.name
    for tool in anyio.run(build_server(enable_writes=False).list_tools)
)
write = sorted(
    tool.name
    for tool in anyio.run(
        build_server(enable_writes=True, enable_admin=True).list_tools
    )
    if tool.name not in set(read)
)
Path("tests/fixtures/read_tools.txt").write_text("\n".join(read) + "\n")
Path("tests/fixtures/write_tools.txt").write_text("\n".join(write) + "\n")
PY
```

Regenerate the runtime tool manifest and reference docs whenever the version
or tool surface changes. The `release-prep` workflow does this automatically
and stages the results:

```bash
gramps-mcp-tool-docs          # or: python -m gramps_mcp.tool_docs
python -m gramps_mcp.tool_docs --check  # verify checked-in files
```

This updates `src/gramps_mcp/tool_manifest.json`,
`docs/tool-catalog.json`, `docs/tool-reference.md`, and
`docs/client-profiles.md`. Commit them with the release prep PR.

### Next-version release flow

1. Configure the pending PyPI trusted publisher (section 4) before the first
   PyPI publish.
2. Run the `release-prep` workflow with the **next** version. It bumps version
   files, regenerates fixtures, regenerates the tool manifest/docs, runs the
   full suite, and opens a PR.
3. Review and merge that PR. Do not move or recreate the existing `v0.6.0`
   tag/release.
4. Create a new GitHub release for the next version. The release workflow
   runs tests and `python -m gramps_mcp.tool_docs --check` before any
   publishing, then
   publishes PyPI/GHCR/MCPB and refreshes the formula from PyPI.

## 2. Pre-release checks

Run the test and packaging checks:

```bash
ruff check src tests
mypy src/gramps_mcp --ignore-missing-imports
python scripts/check_gedcom_corpus.py --strict
HYPOTHESIS_PROFILE=ci pytest tests/fuzz -q -m "not fuzz_long"
pytest tests/protocol -q
python scripts/mcp_smoke.py >/tmp/mcp-smoke.json
pytest -q
python -m gramps_mcp.tool_docs --check
./scripts/integration-test.sh

python scripts/check-packaging.py
rm -rf dist/release
python -m build --outdir dist/release
python scripts/check-packaging.py --wheel dist/release/gramps_web_mcp-*.whl
python -m twine check dist/release/*
```

Validate each distribution artifact where the tooling is available:

```bash
# Homebrew formula syntax and style (macOS/Linux with Homebrew)
ruby -c Formula/gramps-web-mcp.rb
brew tap brent-holden/gramps-mcp "$PWD"
brew style brent-holden/gramps-mcp/gramps-web-mcp

# Nix package, app, and checks. `nix flake lock` creates an ephemeral lock
# in CI; commit a real flake.lock when Nix is available.
nix flake lock
nix flake check
nix build .#gramps-web-mcp
./result/bin/gramps-mcp --help

# Nomad job template
nomad fmt -check deploy/nomad/gramps-mcp.nomad.hcl
nomad job validate deploy/nomad/gramps-mcp.nomad.hcl

# Claude Desktop bundle
npx --yes @anthropic-ai/mcpb@2.1.2 validate mcpb/manifest.json
MCPB_CLI_VERSION=2.1.2 ./scripts/build-mcpb.sh
npx --yes @anthropic-ai/mcpb@2.1.2 info dist/gramps-mcp-*.mcpb

# Container
docker build -t gramps-mcp:test .
```

The `packaging` workflow runs equivalent checks in CI, including real MCP
sessions against the extracted MCPB (stdio) and the Docker image
(streamable HTTP) via `scripts/mcp_smoke.py`. Homebrew install/test runs
against the stable PyPI URL, so those are post-publish checks. The `tests`
workflow also runs the corpus checker, deterministic fuzz smoke, the
Python 3.11-3.13 / MCP SDK 2.4.0-and-latest protocol matrix, `actionlint`,
`shellcheck`, `bash -n`, and `py_compile` over the release scripts and
workflows. The nightly `fuzz` workflow runs the `nightly` Hypothesis profile
with a fixed time budget and uploads only synthetic failing examples.

`./scripts/integration-test.sh` starts the disposable stack in multi-tree
mode, creates a site admin and an isolated tree, runs the live regression
suite, and runs `tests/test_interoperability_live.py` for GEDCOM and native
Gramps XML round trips. Throwaway trees are disabled and their users deleted
at the end; the compose volume is removed on exit.

## 3. Release outputs

Commit, merge to `main`, and create a GitHub release tagged `vX.Y.Z`. A
`verify` job first asserts that the release tag matches `pyproject.toml` and
`mcpb/manifest.json`; every publishing job depends on it. The release workflow
then:

- builds the `gramps-web-mcp` distribution, runs the metadata/wheel checks,
  and publishes to PyPI using trusted publishing;
- pushes `ghcr.io/brent-holden/gramps-mcp` with `latest`, `vX.Y.Z`, and `X.Y.Z`
  tags. Prereleases do not move `latest`;
- builds the `.mcpb`, signs it when signing secrets are configured, and
  attaches the bundle plus `MCPB-SIGNING.txt` to the GitHub release;
- refreshes the Homebrew formula from the published PyPI sdist and opens a PR
  (non-prerelease releases only).

The container and MCPB jobs are independent of PyPI. A missing or misconfigured
PyPI trusted publisher fails only the PyPI job. The formula job runs after
PyPI and fails the workflow if the published sdist cannot be downloaded,
verified, or fetched by Homebrew.

## 4. One-time PyPI setup

The distribution name is **`gramps-web-mcp`**. Keep the naming straight:

| Thing | Name |
|---|---|
| PyPI distribution | `gramps-web-mcp` |
| Python import package | `gramps_mcp` |
| Console commands | `gramps-mcp`, `gramps-mcp-doctor`, `gramps-mcp-tool-docs` |
| Unrelated PyPI project | `gramps-mcp` |

For a new project, create a **pending trusted publisher** at
<https://pypi.org/manage/account/publishing/> with:

- PyPI project: `gramps-web-mcp`
- Owner: `brent-holden`
- Repository: `gramps-mcp`
- Workflow: `release.yml`
- Environment: leave blank unless the workflow is changed to use one

No PyPI API token is used. The workflow's `id-token: write` permission lets
PyPI verify the GitHub Actions publisher. Until the publisher exists, the PyPI
job fails; the container and MCPB jobs still publish their artifacts, and the
formula job is skipped because it needs PyPI.

The `v0.6.0` release remains in this state: the Git tag and GitHub release
exist, but PyPI has no `gramps-web-mcp` release. Do not retag `v0.6.0`;
configure the pending publisher and let the `0.7.0` release create the PyPI
project through OIDC.

## 5. Homebrew refresh after PyPI publish

The formula's stable URL and SHA must come from the sdist that PyPI actually
serves, not from a local `python -m build` artifact. The release workflow
automates this for non-prerelease releases:

1. The `formula` job runs after the PyPI job.
2. `scripts/refresh-formula.py` downloads the published sdist, verifies its
   SHA-256 against PyPI metadata, updates `Formula/gramps-web-mcp.rb`, and
   writes `changed=true` to the job output.
3. `brew fetch` validates the refreshed formula URL and SHA with Homebrew.
4. If anything changed, the job opens a PR against `main` with the refreshed
   formula. Merge that PR to publish the updated formula.

If the sdist cannot be downloaded or verified, the formula job fails the
release workflow. To run the same refresh manually:

```bash
python scripts/refresh-formula.py --version X.Y.Z
# Validate without writing:
python scripts/refresh-formula.py --version X.Y.Z --check
```

Then regenerate the Python resources with Homebrew:

```bash
brew tap brent-holden/gramps-mcp "$PWD"
brew update-python-resources brent-holden/gramps-mcp/gramps-web-mcp
```

Keep the `pypi_packages exclude_packages` list so `certifi`, `cryptography`,
`pydantic`, and `rpds-py` come from Homebrew. Re-run
`brew update-python-resources` whenever `pyproject.toml` dependencies change.
After publishing, validate the formula:

```bash
brew fetch --formula brent-holden/gramps-mcp/gramps-web-mcp
brew install --build-from-source brent-holden/gramps-mcp/gramps-web-mcp
brew test brent-holden/gramps-mcp/gramps-web-mcp
brew audit --formula brent-holden/gramps-mcp/gramps-web-mcp
```

## 6. MCPB signing

The release workflow signs the bundle when these repository secrets exist:

| Secret | Required | Format |
|---|---|---|
| `MCPB_SIGNING_CERT` | Yes, to sign | PEM leaf/code-signing certificate |
| `MCPB_SIGNING_KEY` | Yes, to sign | Unencrypted PEM private key |
| `MCPB_SIGNING_INTERMEDIATES` | No | One or more PEM intermediate certificates, concatenated |

Set them with `gh secret set NAME < file` or the GitHub UI. Never commit them.

Signing behavior:

- Both certificate and key present: the bundle is signed.
- Neither present: the workflow logs a notice and publishes an unsigned
  bundle.
- Only one present: the workflow logs a warning and publishes an unsigned
  bundle.
- If signing is configured but fails, the job fails rather than silently
  downgrading to an unsigned release.

The result is recorded in the workflow log, the job summary, and the release
asset `MCPB-SIGNING.txt`.

CI checks for the `MCPB_SIG_V1`/`MCPB_SIG_END` signature block but does **not**
gate the release on `mcpb verify`. Verification requires the certificate chain
to be trusted by the OS, so a valid signature from a private or self-signed CA
will still report as untrusted on the runner. `mcpb info` and `mcpb verify`
report this OS-trust result and may describe a signed bundle as "not signed" on
a machine that does not trust the chain; that does not mean the signature block
is absent. Verify locally on a machine that trusts the signing certificate:

```bash
npx --yes @anthropic-ai/mcpb@2.1.2 verify dist/gramps-mcp-X.Y.Z.mcpb
```

## 7. Nix and Nomad release notes

- Nix reads the package version from `pyproject.toml`. The flake pins `mcp` and
  `mcp-types` 2.4.1 wheels because nixpkgs currently has `mcp` 2.3.0; revisit
  those overrides when nixpkgs catches up. CI runs `nix flake lock` before
  `nix flake check`, but that lock is ephemeral. `flake.lock` is intentionally
  not committed yet because Nix is unavailable in the authoring environment;
  until a maintainer commits it, Nix builds are not fully reproducible.
- The Nomad template is a job file, not a Nomad Pack. Update its image tag
  when bumping the release, and see `deploy/nomad/README.md` for volume,
  secret, validation, and deployment steps.

## 8. Release notes and changelog

- Add a `CHANGELOG.md` entry for every release. Call out distribution changes,
  compatibility, verification steps, and known limitations.
- `.github/release.yml` groups `--generate-notes` output into features, fixes,
  docs, and maintenance. Use labels on PRs so the generated notes are useful.
- For v0.6.0 the notes cover everything since `v0.4.0`; `0.5.0` was not
  published and its changes are included in `0.6.0`.
- Include the MCPB signing status, the location of `MCPB-SIGNING.txt`, and the
  compare link. Do not claim a bundle is signed unless the workflow summary
  and signature block confirm it.

## 9. Go/no-go checklist

Before publishing the GitHub release:

- [ ] `main` is frozen at the release commit; no version bump until the
      formula refresh PR is merged.
- [ ] `tests`, `packaging`, and the manual `integration` workflow are green on
      that commit, including `python -m gramps_mcp.tool_docs --check`, the
      corpus checker, the protocol matrix, and the throwaway-tree GEDCOM and
      native XML round trips.
- [ ] The latest nightly `fuzz` run is green, or any synthetic failing
      examples have been triaged.
- [ ] The release-prep PR includes regenerated tool fixtures,
      `src/gramps_mcp/tool_manifest.json`, and `docs/` reference files.
- [ ] `python scripts/check-packaging.py` and
      `python scripts/check-packaging.py --release-tag vX.Y.Z` pass.
- [ ] Wheel/sdist build, `twine check`, MCPB validate/build/info, and container
      build pass in the `packaging` workflow, including the MCPB stdio and
      Docker streamable-HTTP smoke sessions.
- [ ] The PyPI pending trusted publisher exists (first release only).
- [ ] MCPB signing secrets are configured, or the unsigned fallback is
      explicitly accepted and documented in the release notes.
- [ ] The release notes include install/upgrade commands, compatibility,
      verification, and known limitations.
- [ ] The release is created as a draft, assets and notes are reviewed, then
      published. Publishing triggers `release.yml`.

## 10. PyPI failure matrix

| Failure | Effect | Recovery |
|---|---|---|
| `invalid-publisher`/403 | Only `pypi` fails; GHCR/MCPB still publish; formula is skipped | Fix the pending publisher, then re-run failed jobs. If the formula job does not resume, run `python scripts/refresh-formula.py --version X.Y.Z` manually and open the PR. |
| File already exists | Re-run after a successful upload | Do not retry. The version is immutable; use a new patch version. |
| Build/`twine check` failure | No upload | Fix metadata/build and re-run. |
| PyPI JSON/sdist unavailable | Formula fails after retries | Re-run after propagation, or refresh manually. Never substitute a locally built sdist SHA. |
| Formula SHA mismatch | Formula job stops | Treat as a supply-chain incident; re-download and investigate. |
| `brew fetch` fails after refresh | No formula PR | Check URL/SHA and stale Python resources; regenerate resources if dependencies changed. |

A PR created by `GITHUB_TOKEN` does not trigger normal PR workflows. Check out
the formula PR locally and run `ruby -c`, `brew style`, `brew fetch`, and
ideally `brew install --build-from-source`/`brew test` before merging.

## 11. Homebrew tap naming

This repository is named `gramps-mcp`, not `homebrew-gramps-mcp`. A plain
`brew tap brent-holden/gramps-mcp` would look for the latter, so user-facing
commands must use the explicit URL:

```bash
brew tap brent-holden/gramps-mcp https://github.com/brent-holden/gramps-mcp
```

If a dedicated `homebrew-gramps-mcp` tap is created later, the shorter tap
command works and the formula-refresh automation must be updated to push to
that repository with a cross-repository token or GitHub App.

## 12. Post-release verification

The release workflow runs PyPI, GHCR, and MCPB smoke jobs after publishing.
Also verify manually where tooling exists:

```bash
# PyPI (clean environment, retry while the index propagates)
python3 -m venv /tmp/gramps-pypi-verify
/tmp/gramps-pypi-verify/bin/pip install --no-cache-dir 'gramps-web-mcp==X.Y.Z'
/tmp/gramps-pypi-verify/bin/python -c 'import gramps_mcp; assert gramps_mcp.__version__ == "X.Y.Z"'
/tmp/gramps-pypi-verify/bin/gramps-mcp --help
uvx --from 'gramps-web-mcp==X.Y.Z' gramps-mcp --help

# GHCR: all non-prerelease tags must resolve to one digest
docker buildx imagetools inspect ghcr.io/brent-holden/gramps-mcp:X.Y.Z
docker buildx imagetools inspect ghcr.io/brent-holden/gramps-mcp:vX.Y.Z
docker buildx imagetools inspect ghcr.io/brent-holden/gramps-mcp:latest

# MCPB
npx --yes @anthropic-ai/mcpb@2.1.2 info gramps-mcp-X.Y.Z.mcpb
python scripts/smoke-stdio.py --expect read -- uv run --directory /tmp/mcpb-smoke gramps-mcp

# Homebrew, after the formula refresh PR merges
brew fetch --formula brent-holden/gramps-mcp/gramps-web-mcp
brew install --build-from-source brent-holden/gramps-mcp/gramps-web-mcp
brew test brent-holden/gramps-mcp/gramps-web-mcp
```

For Claude Desktop, install the `.mcpb`, leave writes/admin disabled, and
confirm the server connects with the documented tool count. `mcpb verify`
requires the host to trust the signing chain; a valid signature can report as
untrusted on another OS.

## 13. Rollback

- **Before PyPI publication:** fix and re-run. If the tag is wrong, delete the
  GitHub release and tag, fix, and recreate it; fixing `main` alone does not
  change tagged files.
- **PyPI:** do not delete and re-upload the same version. Yank `X.Y.Z` with a
  reason and publish `X.Y.Z+1` with the fix. Yanked versions may still install
  when exactly pinned.
- **GHCR:** retag `latest` to the previous good digest and delete bad version
  tags through the Packages UI/API if necessary.
- **GitHub release/MCPB:** mark the release draft/prerelease or add a warning;
  replace bad assets and update `MCPB-SIGNING.txt` and the notes.
- **Homebrew:** revert the formula refresh PR. If the PyPI release is yanked,
  the formula must not remain pointed at it.
- **Nix/source/Hermes:** fix forward with a patch tag; Hermes can reinstall a
  previous tag with `GRAMPS_MCP_REF=vX.Y.Z`.

## 14. Prereleases

Use PEP 440 versions and matching tags: `0.7.0rc1` / `v0.7.0rc1`. The release
workflow derives GHCR tags from the verified `pyproject.toml` version, so
prereleases get `0.7.0rc1` and `v0.7.0rc1` without moving `latest`. The
formula job is skipped for prereleases; run the Homebrew refresh when the
final release publishes.

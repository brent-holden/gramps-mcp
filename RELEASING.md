# Releasing

## 1. Version bump

Update the version consistently in:

- `pyproject.toml`;
- `src/gramps_mcp/__init__.py`;
- `mcpb/manifest.json`;
- `Formula/gramps-web-mcp.rb` (`version`, sdist URL, and `sha256`; regenerate
  resources if dependencies changed);
- `deploy/nomad/gramps-mcp.nomad.hcl` and
  `deploy/nomad/gramps-mcp.vars.hcl.example` (the GHCR image tag).

`flake.nix` reads `project.version` from `pyproject.toml`, so it needs no
manual version edit. The checked-in packaging currently targets `0.6.0`; all
of these files must be reconciled to the release version before tagging.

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

## 2. Pre-release checks

Run the test and packaging checks:

```bash
ruff check src tests
mypy src/gramps_mcp --ignore-missing-imports
pytest -q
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

The `packaging` workflow runs equivalent checks in CI. Homebrew install/test
runs against the stable PyPI URL, so those are post-publish checks.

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
| Console commands | `gramps-mcp`, `gramps-mcp-doctor` |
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
job fails; the container and MCPB jobs still publish their artifacts.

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

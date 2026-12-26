# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[semantic versioning](https://semver.org/).

## [Unreleased]

## [0.8.0] - 2026-12-26

### Highlights

- Multi-user security foundation: `local`, `per-user`, and `service` identity
  modes with asynchronous, fail-closed identity/tenant resolution; tenant- and
  user-scoped storage for journals, reviews, diffs, semantic indexes, monitor
  databases, audit logs, temp, and downloads; tenant-scoped subscription
  delivery; and a per-tenant background monitor supervisor.
- OAuth/OIDC resource server support with issuer discovery, JWKS/key rotation,
  JWT validation, audience/scope checks, and unknown-`kid` throttling and
  negative caching. Static and introspection auth remain explicit
  alternatives.
- Encrypted per-user credential storage with a documented key source,
  AEAD identity binding, refresh-token write-back, atomic key rotation, and
  redacted diagnostics.
- Inbound abuse controls: per-user/IP rate limits, concurrency limits, request
  budgets, validated non-zero multi-user policy, trusted-proxy handling, and
  clear quota errors.
- Shared collaboration: a per-tree SQLite store with explicit owner bootstrap,
  roles, assignments, mentions, notifications, per-user audit history,
  optimistic concurrency, and consent-based migration from the local JSON
  store. Local mode keeps the private JSON store.
- Operational maturity: privacy-block, write-outcome, and background-task
  telemetry; authorized audit search/export with role-derived `audit:read`;
  bounded/redacted audit reading; dashboard, DR drill, upgrade matrix,
  performance-budget gate, and inert Dependabot/security/benchmark templates.
- Richer interoperability: promoted GEDCOM 7 mappings, bounded CSV
  export/diff import with privacy and formula-injection protections, DNA/segment
  import with provenance, media path-remap/checksum/duplicate detection, a
  documented GEDCOM X subset with local fidelity reports, and a corpus
  fidelity gate.
- Research intelligence: opt-in provider interface with strict JSON-schema
  outputs, tenant/user-scoped feedback learning, citation/handle enforcement,
  privacy guards, deterministic fallback, and held-out evaluation reports.
  Defaults are off (`GRAMPS_MCP_RESEARCH_AI=off`,
  `GRAMPS_MCP_LEARNING=off`).
- Documentation site (MkDocs Material) with seven quickstarts, generated tool
  reference, strict link/secret checks, and a mandatory docs build.
- MCPB first-run experience: idempotent directory initialization, redacted
  doctor output, `--first-run`, and isolated-HOME packaging checks.
- Nix verification: committed `flake.lock`, `scripts/nix-verify.sh`, and
  packaging checks that run `nix flake check --no-update-lock-file`, build
  `.#gramps-web-mcp`, and smoke-test both console scripts and tool-docs.
- Multi-architecture container images: one `linux/amd64` + `linux/arm64`
  manifest list with per-architecture health verification, plus
  `scripts/build-multiarch.sh` and
  `scripts/verify-container-manifest.sh`.
- Terminal demos: seven deterministic asciinema/SVG scenarios with a
  hermetic regeneration/check harness.
- Homebrew tap `brent-holden/gramps-web-mcp` and a verification wrapper with
  source-match and tap-trust handling. Beta-validation kit with feedback
  schema, report generator, and local dry runs.

### Distribution

- Repository renamed to `brent-holden/gramps-web-mcp`; future GHCR releases
  publish to `ghcr.io/brent-holden/gramps-web-mcp`. Existing `0.7.0` images
  remain under `ghcr.io/brent-holden/gramps-mcp`.
- Homebrew tap renamed to `brent-holden/homebrew-gramps-web-mcp`; install with
  `brew tap brent-holden/gramps-web-mcp`, `brew trust
  brent-holden/gramps-web-mcp` (one-time on Homebrew versions with tap
  trust), and `brew install gramps-web-mcp`.
- PyPI trusted publishing must point at the renamed repository before this
  release is published.
- Nix flake, Nomad image pins, MCPB bundle, and tool reference refreshed for
  `0.8.0`.

### Compatibility and known limitations

- `local` identity mode preserves existing paths and single-user behavior.
- Public deployment remains gated on an independent human security review.
  Windows `per-user` mode remains blocked until Windows CI validates the
  owner/DACL checks for the credential key and store.
- Live IdP integration, FamilySearch API access, licensed corpora, beta
  recruitment, and hosted CI activation remain external steps.

## [0.7.0] - 2026-12-23

### Highlights

- Server-wide privacy modes (`off`, `warn`, `redact`, `strict`) with per-tool
  overrides, policy clamping, bounded privacy lookups, optional JSONL audit
  logging, and enforcement across reads, exports, semantic search, monitoring,
  diff, review, merge, and research outputs.
- Unified write-ahead journal for direct writes, workflows, merges, review
  applies, and diff apply/undo. Adds idempotency keys, snapshots, transaction
  capture, recovery/reconciliation, retention controls, automatic pre-write
  backups, and `gramps_undo_write_batch`.
- Tool discoverability: always-on `gramps_find_tools` and
  `gramps_describe_tool`, a smaller `essential` default surface, generated
  tool manifest/reference/catalog docs, and client profiles for Claude
  Desktop, Claude Code, and Hermes.
- LLM evaluation harness under `evals/` with deterministic fake/scripted
  lanes, live provider adapters, privacy and write-safety rubrics, baselines,
  transcripts, and JUnit reports.
- Scale and performance harness under `benchmarks/` with deterministic
  synthetic trees, CI/medium/large profiles, request/latency budgets, and a
  profiling workflow.
- GEDCOM 7.0 bounded support and interoperability hardening: UTF-8
  enforcement, version metadata, unknown-structure preservation, date/media
  edge cases, round-trip corpora, and live multi-tree interoperability tests.
- Release engineering: `release-prep` workflow, `bump-version.py`,
  `smoke-stdio.py`, packaging/workflow regression tests, trusted-publishing
  documentation, formula refresh safeguards, and post-publish PyPI, GHCR,
  and MCPB smoke jobs.

### Distribution

- PyPI publishing uses OIDC trusted publishing. `v0.6.0` was tagged on GitHub
  but never published to PyPI, so `0.7.0` is prepared as the first PyPI
  release of `gramps-web-mcp`; it publishes once the trusted publisher is
  configured and the release workflow succeeds. The unrelated `gramps-mcp`
  project on PyPI is not this package.
- GHCR images tagged `latest`, `v0.7.0`, and `0.7.0`.
- Claude Desktop `.mcpb` bundle. Signing status is recorded in
  `MCPB-SIGNING.txt` and the release workflow summary.
- Homebrew formula refreshed from the verified PyPI sdist, Nix flake, and
  Nomad image pins at `0.7.0`.
- New `gramps-mcp-tool-docs` command for regenerating the runtime tool
  manifest and reference documentation.

### Compatibility

- Python 3.11 or newer.
- Gramps Web API 3.27 or newer.
- Read-only by default. Write tools require `GRAMPS_MCP_ENABLE_WRITES=true`;
  administrative tools also require `GRAMPS_MCP_ENABLE_ADMIN=true`.
- The full catalog is available with `GRAMPS_MCP_TOOLSETS=all`; client
  profiles select smaller default surfaces.
- Privacy enforcement is opt-in with `GRAMPS_MCP_PRIVACY_MODE`; journaling is
  enabled for mutations by default and can be tuned or disabled with
  `GRAMPS_MCP_JOURNAL_*` settings.

### Verification

- See [RELEASING.md](RELEASING.md) for the release checklist, post-publish
  verification, and rollback procedures.
- Compare all changes since the previous release:
  [v0.6.0...v0.7.0](https://github.com/brent-holden/gramps-web-mcp/compare/v0.6.0...v0.7.0).

### Known limitations

- The Homebrew formula refresh PR may still be open immediately after the
  release; the formula in the tap updates when that PR merges.
- `flake.lock` is not committed yet, so Nix builds are not fully reproducible.
- MCPB signature verification depends on the host OS trusting the signing
  chain. The presence of the signature block is the release gate, not OS trust.
- Privacy mode does not semantically scrub free text, and multi-record writes
  are recoverable/auditable rather than atomic.

## [0.6.0] - 2026-12-23

This release includes everything that was staged for the unpublished 0.5.0
line. Version 0.5.0 was never tagged or published, so upgrading from 0.4.0
jumps directly to 0.6.0.

### Highlights

- Local review and proposal workflow with dry-run plans, approval gates, and
  auditable write application.
- Evidence-based research workflows: source-backed biographies, person
  briefings, family group sheets, research questions, and record
  recommendations.
- Local semantic search over a private, per-tree index with optional
  OpenAI-compatible embeddings.
- Privacy-aware sharing, redaction previews, and redacted exports/reports.
- Change monitoring, polling, subscriptions, webhook delivery, and local
  acknowledgement state.
- GEDCOM/tree diff and merge workbench with duplicate discovery, ETag and
  fingerprint safety, and undo planning.
- Natural-language research assistant that routes questions only to enabled
  read-only tools.

### Distribution

- PyPI publishing was prepared but not completed: `v0.6.0` remains
  unpublished on PyPI because no trusted publisher was configured. The
  unrelated `gramps-mcp` project on PyPI is not this package.
- GHCR images tagged `latest`, `v0.6.0`, and `0.6.0`.
- Claude Desktop `.mcpb` bundle. Signing status is recorded in the release
  asset `MCPB-SIGNING.txt` and the release workflow summary.
- Homebrew formula with PyPI-verified URL and SHA-256, refreshed by the
  release workflow.
- Nix flake and Nomad image pinning at `0.6.0`.

### Compatibility

- Python 3.11 or newer.
- Gramps Web API 3.27 or newer.
- Read-only by default. Write tools require `GRAMPS_MCP_ENABLE_WRITES=true`;
  administrative tools also require `GRAMPS_MCP_ENABLE_ADMIN=true`.
- The full catalog is available with `GRAMPS_MCP_TOOLSETS=all`; client
  profiles select smaller default surfaces.

### Verification

- See [RELEASING.md](RELEASING.md) for the release checklist, post-publish
  verification, and rollback procedures.
- Compare all changes since the previous release:
  [v0.4.0...v0.6.0](https://github.com/brent-holden/gramps-web-mcp/compare/v0.4.0...v0.6.0).

### Known limitations

- The Homebrew formula refresh PR may still be open immediately after the
  release; the formula in the tap updates when that PR merges.
- `flake.lock` is not committed yet, so Nix builds are not fully reproducible.
- MCPB signature verification depends on the host OS trusting the signing
  chain. The presence of the signature block is the release gate, not OS trust.

[Unreleased]: https://github.com/brent-holden/gramps-web-mcp/compare/v0.8.0...HEAD
[0.8.0]: https://github.com/brent-holden/gramps-web-mcp/compare/v0.7.0...v0.8.0
[0.7.0]: https://github.com/brent-holden/gramps-web-mcp/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/brent-holden/gramps-web-mcp/compare/v0.4.0...v0.6.0
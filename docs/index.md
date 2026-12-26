# Gramps MCP

Gramps MCP is a [Model Context Protocol](https://modelcontextprotocol.io/)
server for [Gramps Web](https://www.grampsweb.org/). It gives an MCP client
structured, privacy-aware access to a family tree: search, structured queries,
relationships, timelines, ancestors, descendants, reports, DNA matches,
change history, exports, backups, media processing, and opt-in writes.

The server is **read-only by default**. Write and administrative tools are
registered only when explicitly enabled, and every journaled mutation can be
inspected and, where possible, undone. The full catalog contains 213 tools;
the default `generic` profile exposes a 24-tool read-only essential surface.

## Choose a quickstart

| Client or platform | Guide | Typical transport |
|---|---|---|
| Claude Code | [Claude Code quickstart](quickstarts/claude-code.md) | stdio |
| Claude Desktop, including the `.mcpb` bundle | [Claude Desktop / MCPB quickstart](quickstarts/claude-desktop.md) | stdio |
| Hermes Agent | [Hermes quickstart](quickstarts/hermes.md) | stdio |
| Docker or Docker Compose | [Docker quickstart](quickstarts/docker.md) | stdio or streamable HTTP |
| Homebrew | [Homebrew quickstart](quickstarts/homebrew.md) | stdio |
| Nix flake | [Nix quickstart](quickstarts/nix.md) | stdio |
| Nomad | [Nomad quickstart](quickstarts/nomad.md) | streamable HTTP |

Every quickstart follows the same shape: install, create a mode-`0600`
configuration file, register the server, and verify the connection. The
[full README](https://github.com/brent-holden/gramps-web-mcp#readme) remains the
complete configuration reference.

## Safety and privacy first

- [Privacy mode](privacy.md) explains the server-wide `off`, `warn`,
  `redact`, and `strict` modes, per-call `PrivacyPolicy` objects, rollout
  order, and audit logging.
- [Write safety and undo](write-safety.md) explains the write/admin gates,
  dry runs, ETag concurrency checks, the write-ahead journal, idempotency
  keys, automatic backups, and undo/recovery limits.
- [Security overview](security/index.md) links the threat model, identity and
  tenant design, deployment gate, and responsible-disclosure guidance.

## Reference and operations

- [Tool reference](tool-reference.md) is generated from the runtime tool
  manifest by `python -m gramps_mcp.tool_docs`. It lists every tool, its
  safety class, profile membership, parameters, and examples. The matching
  machine-readable catalog is
  [tool-catalog.json](tool-catalog.json).
- [Client profiles](client-profiles.md) describes the `generic`,
  `claude-desktop`, `claude-code`, `hermes`, and `legacy` surfaces.
- [Operations](operations.md), [upgrades](upgrades.md), and
  [disaster recovery](disaster-recovery.md) cover telemetry, audit access,
  schema compatibility, backups, and restore drills.
- [Performance](performance.md) documents the scale harness, deterministic
  request budgets, and profiling recipes.
- [Terminal demos](demos.md) contains seven deterministic, synthetic-data
  walkthroughs of search, evidence, privacy mode, dry-run writes, undo, and
  GEDCOM diff.
- Interoperability guides cover
  [GEDCOM](gedcom-interoperability.md),
  [GEDCOM 7.0](gedcom-7-support.md), [CSV](csv-interoperability.md),
  [GEDCOM X](gedcomx.md), and [DNA/media sync](dna-media-sync.md).

## Build this site locally

```bash
python -m pip install -e '.[dev,docs]'
./scripts/build-docs.sh     # writes site/
./scripts/check-docs.sh     # strict build, link/nav checks, secret scan
```

The build is fully local and does not publish anything. Hosting, CI
activation, and deployment require an explicit maintainer decision.
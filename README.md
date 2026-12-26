# Gramps MCP Server

A [Model Context Protocol](https://modelcontextprotocol.io/) server for
[Gramps Web](https://www.grampsweb.org/). It gives an MCP client structured
access to a family tree: search, query, relationships, timelines, ancestors,
descendants, reports, DNA matches, change history, exports, backups, media
processing, and more. The full catalog contains 213 tools, including two
always-on discovery meta-tools. The default `generic` profile exposes a
24-tool read-only essential surface; write and admin tools remain **disabled
by default**.

## Why this server?

| Capability | This server | [cabout-me/gramps-mcp](https://github.com/cabout-me/gramps-mcp) |
|------------|-------------|-------------------------|
| Tools | **213 total**, including discovery; **24 read-only essential tools by default**, with opt-in write/admin surfaces | 16 documented tools |
| Object types | 10: person, family, event, place, source, citation, note, media, repository, tag | 9 documented types |
| Search and retrieval | Full-text search, local lexical/semantic/hybrid index, paginated lists, native filters, structured queries for every object type | Search, GQL, person/family detail |
| Analysis | Relationship paths, ancestors, descendants, common ancestors, consolidated timelines, event spans, living estimates, DNA/Y-DNA, facts, reports, verification, exports, media metadata | Ancestors, descendants, recent changes |
| Writes | Create/update all 10 types, guided workflows, field-level merge workbench, selective GEDCOM/tree diff-and-merge, bulk edit/delete, bookmarks, custom filters, imports, backups, media processing, tree administration; **off by default** | Create/update for 9 types |
| Safety | Read-only default, explicit write gate, merge/delete/undo confirmation, destructive annotations, ETag/fingerprint checks, media-root confinement, output limits | JWT auth, environment config, Pydantic validation |
| Transports | stdio, streamable HTTP, SSE | stdio, streamable HTTP |
| Deployment | pip/venv, uv, Docker, Docker Compose | Docker, Docker Compose, uv |

The other project is a good implementation; this comparison is about feature
coverage, not a criticism of its quality.

> **Upgrade note:** when neither `GRAMPS_MCP_TOOLSETS` nor
> `GRAMPS_MCP_CLIENT_PROFILE` is set, the `generic` profile exposes the
> 24-tool essential read-only surface instead of the full 148-tool read-only
> surface. Claude Code auto-selects the 78-tool `claude-code` profile via
> `CLAUDECODE=1`. Restore the previous surface with `GRAMPS_MCP_TOOLSETS=all`
> or `GRAMPS_MCP_CLIENT_PROFILE=legacy`. Existing explicit
> `GRAMPS_MCP_TOOLSETS` values are unchanged except for the two always-on
> discovery tools. When writes/admin are enabled without explicit toolsets,
> the active profile adds those categories automatically.

## Quick start

### Prerequisites

- Python 3.11+ with `venv` and `pip` (or [uv](https://docs.astral.sh/uv/))
- A Gramps Web URL and a user with read access
- For writes, a separate Gramps Web user with an editor/owner role

### 1. Install

```bash
git clone https://github.com/brent-holden/gramps-web-mcp.git
cd gramps-mcp
python3.11 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -e .
```

If you prefer `uv`:

```bash
uv venv --python 3.11 .venv
uv pip install --python .venv/bin/python -e .
```

On macOS or Linux with [Homebrew](https://brew.sh/), install from the public
tap:

```bash
brew tap brent-holden/gramps-web-mcp
brew trust brent-holden/gramps-web-mcp   # one-time on Homebrew with tap trust
brew install gramps-web-mcp
```

`brew trust` is a one-time Homebrew security step for third-party taps. Use
`brew trust --formula brent-holden/gramps-web-mcp/gramps-web-mcp` to trust only
this formula. The checkout also ships `Formula/gramps-web-mcp.rb` as a
fallback. To verify the formula end to end from the checkout:

```bash
brew tap brent-holden/gramps-web-mcp "$PWD"
./scripts/verify-homebrew.sh
```

The wrapper taps, fetches, builds/installs, and tests the formula; it exits
with a clear message when `brew` is unavailable and never creates a
repository. It reuses an existing tap only when the source matches, and fails
rather than verifying a different source than requested. Pass `--trust` on
Homebrew versions that require tap trust.

To verify the published tap instead of the checkout, replace the checkout tap
first. If the formula is installed from the checkout tap, uninstall it first
(`brew untap` refuses while the formula is installed), then untap and verify:

```bash
brew uninstall brent-holden/gramps-web-mcp/gramps-web-mcp  # if installed
brew untap brent-holden/gramps-web-mcp
./scripts/verify-homebrew.sh \
  --trust \
  --tap-url https://github.com/brent-holden/homebrew-gramps-web-mcp
```

`--retap` performs the untap/tap replacement, but only after the formula is
uninstalled. Maintainers: the external tap-creation, publication, and
verification runbook is in
[RELEASING.md §11](RELEASING.md#11-homebrew-tap-naming-and-external-runbook);
the in-repo formula remains the fallback source of truth.

### 2. Configure credentials

Create the config directory and open the env file in your editor:

```bash
install -d -m 700 ~/.config/gramps-mcp
${EDITOR:-nano} ~/.config/gramps-mcp/gramps.env
```

Add:

```dotenv
GRAMPS_API_URL=https://gramps.example.com
GRAMPS_USERNAME=your-username
GRAMPS_PASSWORD=your-password
```

Then restrict permissions:

```bash
chmod 600 ~/.config/gramps-mcp/gramps.env
```

Environment variables take precedence over the file. Instead of a username and
password, you can set `GRAMPS_ACCESS_TOKEN` or `GRAMPS_REFRESH_TOKEN`.

The server is read-only unless you explicitly add:

```dotenv
GRAMPS_MCP_ENABLE_WRITES=true
```

Only enable that with a Gramps Web user that is allowed to edit. See
[Write tools](#write-tools) for the additional media-upload setting.

Administrative tools (imports, restores, backups, tree repair/migration, and
search reindexing) have a second gate:

```dotenv
GRAMPS_MCP_ENABLE_ADMIN=true
```

Both gates must be enabled for those tools. To reduce tool overload, select a
client profile or explicit categories:

```dotenv
# Optional profile: generic, claude-desktop, claude-code, hermes, legacy
GRAMPS_MCP_CLIENT_PROFILE=claude-code

# Optional explicit categories (overrides the profile):
# all, essential, core, research, media, writes, review, monitor, admin
GRAMPS_MCP_TOOLSETS=core,research
```

Optional settings:

```dotenv
# Require a bearer token for streamable HTTP/SSE
GRAMPS_MCP_HTTP_TOKEN=replace-with-a-long-random-token
# Append redacted write audit events
GRAMPS_MCP_AUDIT_LOG=~/.local/state/gramps-mcp/audit.log
# Save exports/backups/media to disk instead of returning base64
GRAMPS_MCP_DOWNLOAD_DIR=~/Downloads/gramps-mcp
```

### 3. Add it to your MCP client

#### Claude Code

From the cloned `gramps-mcp` directory:

```bash
claude mcp add --scope user gramps -- "$PWD/.venv/bin/gramps-mcp"
cd ~
claude mcp get gramps
```

Run the verification from a trusted directory such as your home directory.
From an untrusted project folder, Claude Code may report `Not checked (folder
not trusted)` instead of actually connecting to the server.

Restart Claude Code after registering the server. The server reads
`~/.config/gramps-mcp/gramps.env`, so no secret is stored in Claude's MCP
configuration.

#### Claude Desktop

Merge this into `claude_desktop_config.json`, replacing the paths:

```json
{
  "mcpServers": {
    "gramps": {
      "command": "/absolute/path/to/gramps-mcp/.venv/bin/gramps-mcp",
      "args": [],
      "env": {
        "GRAMPS_MCP_CONFIG": "/absolute/path/to/gramps.env"
      }
    }
  }
}
```

Config locations:

- macOS: `~/Library/Application Support/Claude/claude_desktop_config.json`
- Windows: `%APPDATA%\Claude\claude_desktop_config.json`
- Linux: `~/.config/Claude/claude_desktop_config.json`

Fully quit and restart Claude Desktop after saving. If Claude Desktop runs on a
different machine, the command and env-file paths must exist on that machine.

#### Hermes Agent

Hermes Agent supports stdio MCP servers through `mcp_servers` in `config.yaml`.
See **[hermes/README.md](hermes/README.md)** for local and Nomad install
scripts. A typical entry is:

```yaml
mcp_servers:
  gramps:
    command: "/path/to/gramps-mcp/.venv/bin/gramps-mcp"
    env:
      GRAMPS_MCP_CONFIG: "/path/to/gramps.env"
      GRAMPS_MCP_CLIENT_PROFILE: "hermes"
    enabled: true
    timeout: 30
```

Verify with `hermes mcp test gramps`. With
`GRAMPS_MCP_CLIENT_PROFILE=hermes`, Hermes should report **89 tools** in the
read-only default.

### Reusable prompt for Claude or ChatGPT

Give this prompt to an AI assistant that can edit files and run commands:

```text
Configure the Gramps MCP server for my MCP client.

Repository: https://github.com/brent-holden/gramps-web-mcp

1. Clone the repository and install it with Python 3.11+ (no uv required):
   git clone https://github.com/brent-holden/gramps-web-mcp.git
   cd gramps-mcp
   python3.11 -m venv .venv
   .venv/bin/python -m pip install --upgrade pip
   .venv/bin/python -m pip install -e .

2. Ask me for my Gramps Web URL, username, and password. Create
   ~/.config/gramps-mcp/gramps.env with those values and chmod 600 it.
   Do not print or commit the password.

3. Add a stdio MCP server named "gramps":
   - For Claude Code, run:
     claude mcp add --scope user gramps -- /absolute/path/to/gramps-mcp/.venv/bin/gramps-mcp
     Then verify from a trusted directory: cd ~ && claude mcp get gramps
   - For Claude Desktop, merge a "gramps" entry into claude_desktop_config.json
     using /absolute/path/to/gramps-mcp/.venv/bin/gramps-mcp as the command and
     GRAMPS_MCP_CONFIG=/absolute/path/to/gramps.env in its environment.

4. Verify the server connects, then list the available gramps_* tools. The
   object_type/type values are singular: person, family, event, place, source,
   citation, note, media, repository, tag.

Keep GRAMPS_MCP_ENABLE_WRITES unset or false. Do not enable writes unless I
explicitly ask for them.

For Hermes Agent, follow hermes/README.md instead of the Claude Desktop steps.
```

## Tools

The default `generic` client profile exposes the **essential** surface: 22
read-only tools plus the two always-on discovery tools. The complete catalog,
including disabled tools and enablement guidance, is available through
`gramps_find_tools`, `gramps_describe_tool`, and the generated references:

- [docs/tool-reference.md](docs/tool-reference.md) — every tool by category,
  with safety, profiles, parameters, examples, and related tools.
- [docs/tool-catalog.json](docs/tool-catalog.json) — machine-readable catalog.
- [docs/client-profiles.md](docs/client-profiles.md) — profile matrix and
  Claude Code/Desktop/Hermes configuration snippets.

At runtime, read `gramps://tool-guide` for the active surface and safety rules,
`gramps://tool-catalog` for compact JSON, and
`gramps://tool-reference/{category}` for one category.

### Essential tools (default)

| Tool | Purpose |
|------|---------|
| `gramps_search` | Full-text search across people, families, events, places, sources, and more |
| `gramps_list` | Paginated listing of one object type, with optional Gramps ID filtering |
| `gramps_get` | Fetch one object by its opaque handle |
| `gramps_get_many` | Fetch up to 100 handles of one type in a bounded read-only batch |
| `gramps_query` | Run Gramps' structured query language against any object type |
| `gramps_get_types` | List default and custom Gramps type vocabularies |
| `gramps_get_tree_stats` | Get object counts and version information |
| `gramps_get_capabilities` | Report the active profile, toolsets, gates, and tool counts |
| `gramps_get_relationship` | Find direct or all relationships between two people |
| `gramps_get_person_timeline` | Get a person's timeline plus 1–5 generations of relatives |
| `gramps_get_ancestors` | List ancestors as structured JSON |
| `gramps_get_descendants` | List descendants as structured JSON |
| `gramps_get_common_ancestors` | Find people sharing an ancestor with a person |
| `gramps_get_recent_changes` | List recent transactions |
| `gramps_get_person_evidence` | Collect a person's facts with citations and sources |
| `gramps_get_proof_summary` | Assemble facts, conflicts, gaps, and research logs |
| `gramps_get_person_briefing` | Build a privacy-filtered, citation-backed briefing |
| `gramps_get_family_group_sheet` | Build a cited family group sheet |
| `gramps_get_source_backed_biography` | Render a chronological biography from cited events |
| `gramps_suggest_research_questions` | Derive research questions from gaps and conflicts |
| `gramps_recommend_next_records` | Suggest record types to search from known gaps |
| `gramps_research_query` | Route a natural-language research question to enabled tools |

Two discovery tools are registered in every profile and explicit toolset:

| Tool | Purpose |
|------|---------|
| `gramps_find_tools` | Deterministic intent search over the full catalog, including disabled tools, enable hints, and recipes |
| `gramps_describe_tool` | Full parameter table, example, safety, related tools, and enablement for one tool |

### Toolsets and client profiles

`essential` is additive: selecting it alongside `research`, `review`, or any
other category only adds tools. The existing `all`, `core`, `research`,
`media`, `writes`, `review`, `monitor`, and `admin` categories keep their
previous semantics. Explicit `GRAMPS_MCP_TOOLSETS` values do not auto-expand
when write/admin gates are enabled.

Client profiles choose a starting surface:

| Profile | Base toolsets | Read-only | With writes | With writes + admin |
|---|---|---:|---:|---:|
| `generic` | `essential` | 24 | 75 | 95 |
| `claude-desktop` | `essential` | 24 | 75 | 95 |
| `claude-code` | `essential,research` | 78 | 129 | 149 |
| `hermes` | `essential,research,monitor` | 89 | 140 | 160 |
| `legacy` | `all` | 148 | 196 | 213 |

Profile-derived selections automatically add `writes` when
`GRAMPS_MCP_ENABLE_WRITES=true`, and `admin` when both gates are true.
Claude Code is auto-detected via `CLAUDECODE=1`. See
[docs/client-profiles.md](docs/client-profiles.md) for configuration snippets.

### Local-write and write tools

Review proposals, diff sessions, monitor subscriptions, and the semantic index
are local-write tools: they change local state only, not the Gramps tree. They
are excluded from the essential default and enabled by their `review`,
`monitor`, `core`, or `research` categories.

Write tools are registered only when `GRAMPS_MCP_ENABLE_WRITES=true` is set
before the server starts. For each object type there are
`gramps_create_<type>` and `gramps_update_<type>` tools, where `<type>` is one
of `person`, `family`, `event`, `place`, `source`, `citation`, `note`, `media`,
`repository`, or `tag`. Additional write tools cover deletes, media uploads,
merges, imports, backups, tree administration, guided workflows, and review
application. Browse them in the
[generated reference](docs/tool-reference.md) or find one with
`gramps_find_tools`.

The write tools accept native Gramps object dictionaries, with a few friendly
aliases such as `given_name`/`surname`, `text` for notes, `name` for places,
and `source_handle` for citations. Use `gramps_get` on an existing object to
learn the full Gramps shape before creating or updating complex records.

To allow media uploads, set a directory that the server may read:

```dotenv
GRAMPS_MCP_MEDIA_ROOT=/srv/genealogy/media
# Optional; default is 25 MiB
GRAMPS_MCP_MAX_UPLOAD_BYTES=26214400
```

Paths outside that directory, including symlink escapes, are rejected.

Imports and backup restores use a separate root, which falls back to
`GRAMPS_MCP_MEDIA_ROOT` when unset:

```dotenv
GRAMPS_MCP_IMPORT_ROOT=/srv/genealogy/imports
```

Imports, restores, and media ZIP uploads default to `dry_run=true` where the
API supports it. Non-dry-run imports/restores require `confirm=true`.

### Change monitoring tools (`monitor` toolset)

`gramps_poll_changes` is read-only. Subscription management
(`gramps_create_change_subscription`, `gramps_update_change_subscription`,
`gramps_delete_change_subscription`, `gramps_poll_change_subscription`,
`gramps_ack_change_events`, `gramps_retry_change_delivery`) changes only local
SQLite state; it never modifies the Gramps tree. Read tools include
`gramps_list_change_subscriptions`, `gramps_get_change_subscription`,
`gramps_read_change_events`, and `gramps_list_change_deliveries`.

Resources: `gramps://changes` lists subscriptions, and
`gramps://changes/{subscription_id}` returns a subscription summary plus up
to 50 events after its read cursor. Reading a resource does not advance the
cursor. The `hermes` profile includes this surface; other profiles can add the
`monitor` toolset explicitly.

### Write safety and previews

- Every write is validated before it reaches Gramps. Common field types,
  handles, Gramps IDs, gender, and confidence values are checked locally.
- Updates fetch the current object and send its `ETag` as `If-Match`, so a
  concurrent edit produces a conflict instead of a silent overwrite.
- `gramps_create_<type>` and `gramps_update_<type>` accept `dry_run=true`.
  Updates return a structural diff; creates return the normalized object.
- Destructive tools require `confirm=true`. Clients that support MCP
  elicitation can instead set `interactive_confirm=true` to approve the action
  interactively.
- Write audit events can be appended to `GRAMPS_MCP_AUDIT_LOG` with payloads
  redacted. Events include the `write_batch_id` and a hashed idempotency key
  when available; raw keys and payloads are never logged.
- Every journaled mutation returns a `write_batch_id`. Direct writes,
  workflows, extras, merge, review apply, and diff apply/undo all share one
  write-ahead journal, while merge undo plans and diff session journals keep
  their existing formats.

### Unified write journal, idempotency, and undo

The write journal lives in `GRAMPS_MCP_JOURNAL_DIR` (default
`~/.local/state/gramps-mcp/journal`, directories `0700`, files `0600`). Each
batch records intent before the mutation, then before/after snapshots, ETags,
fingerprints, transaction IDs, and outcomes. A hash-chained event log makes
interrupted writes recoverable. Snapshots contain full historical records, so
treat the directory as sensitive genealogical data.

```text
gramps_list_write_batches(status="needs_reconciliation")
gramps_get_write_batch(batch_id="wb_...")
gramps_check_write_batch(batch_id="wb_...")
gramps_undo_write_batch(batch_id="wb_...", dry_run=true)
gramps_undo_write_batch(batch_id="wb_...", dry_run=false, confirm=true)
gramps_recover_write_batch(batch_id="wb_...", action="reconcile")
gramps_discard_write_batch(batch_id="wb_...", confirm=true)
```

- `gramps_list_write_batches`, `gramps_get_write_batch`, and
  `gramps_check_write_batch` are read-only. Snapshot and event contents require
  write access because they contain full records.
- `gramps_undo_write_batch` dispatches by origin: direct/workflow writes use
  transaction undo when IDs resolve and snapshot compensation otherwise;
  extras use per-operation recovery; merge batches execute the stored
  `undo_plan`; review batches use native compensation or the merge plan; diff
  batches delegate to `gramps_undo_diff`. System/undo batches are audit
  records and cannot be undone.
- Undo defaults to `dry_run=true` and requires `confirm=true` to execute.
  `mode="auto"` prefers transaction undo, `mode="transaction"` requires it,
  `mode="compensate"` restores snapshots, and `mode="restore_backup"` is
  admin-only and requires `force=true`. Drift, deletes, and transactions that
  touch records outside the batch require `force=true`.
- `gramps_recover_write_batch` reconciles unknown outcomes by reading the
  tree, retries only operations that are safe to replay, or abandons a batch.
  Interrupted background imports/bulk tasks are reconciled through task state.
- Cross-tree undo/recovery is refused when the API URL, account, or tree
  identity differs. Unverified tree identity requires `force=true`.

**Idempotency keys.** Every Gramps-mutating tool accepts an optional
`idempotency_key` (1–128 characters). Scope is `(tool, key)`. A same-key,
same-request replay returns the stored result with `idempotent_replay: true`
and performs no Gramps call; a different request raises a conflict. Failed
batches that never started a mutation can retry under the same key. Keys are
hashed before storage, expire after `GRAMPS_MCP_JOURNAL_IDEMPOTENCY_DAYS`
(default 7), and are rejected when journaling is disabled. Dry-runs neither
claim keys nor create batches.

Transaction IDs are captured from write responses when available
(`GRAMPS_MCP_JOURNAL_CAPTURE_TRANSACTIONS=true`) and otherwise resolved
lazily from history at undo/check time, so ordinary writes do not pay for a
baseline history request.

**Automatic pre-write backups.** `GRAMPS_MCP_WRITE_AUTO_BACKUP` is `off`
(default), `destructive` (deletes, merges, imports/restores, bulk edit/delete,
media replacement, tree repair/migration, diff apply, proposal apply), or
`all`. A per-call `auto_backup` boolean overrides the mode. Backups run lazily
after validation and immediately before the first mutation, require the admin
gate, and abort the write on failure unless
`GRAMPS_MCP_WRITE_AUTO_BACKUP_BEST_EFFORT=true`.
`GRAMPS_MCP_WRITE_AUTO_BACKUP_TIMEOUT` bounds task waiting (default 300s).

**Retention and limits.** Terminal batches are cleaned after
`GRAMPS_MCP_JOURNAL_RETENTION_DAYS` (default 30); `partial`,
`needs_reconciliation`, `applying`, `undoing`, and `undo_partial` batches are
protected. Bounds include `GRAMPS_MCP_JOURNAL_MAX_BATCHES`,
`GRAMPS_MCP_JOURNAL_MAX_BATCH_BYTES`,
`GRAMPS_MCP_JOURNAL_MAX_SNAPSHOT_BYTES`, and
`GRAMPS_MCP_JOURNAL_MAX_OPERATIONS`.
`GRAMPS_MCP_JOURNAL_SNAPSHOT_MODE=metadata` stores only hashes/ETags and
disables snapshot compensation while retaining transaction undo.

**Honest limitations.** Multi-record writes are not atomic; the journal makes
outcomes recoverable and auditable rather than rolling them back as one unit.
Compensation is best-effort and refuses concurrent drift unless forced.
Delete recreation requires `force=true` and may not restore references from
other records. Exactly-once delivery is impossible across a network, so an
ambiguous outcome must be reconciled, never blindly retried. The journal is
local and single-host, like the review and diff stores.

### Object type names

`gramps_list`, `gramps_get`, `gramps_query`, and `gramps_filter` take an
`object_type`, and `gramps_search` takes optional `types`. Use the
**singular** values `person`, `family`, `event`, `place`, `source`,
`citation`, `note`, `media`, `repository`, and `tag`—not plural forms like
`people` or `families`.

### Query examples

Structured query against any type:

```json
{
  "object_type": "person",
  "where_expr": "gender == Person.MALE and surname == 'Smith'",
  "select": ["gramps_id", "primary_name.first_name", "birth.date"],
  "limit": 20
}
```

Native filter rules:

```json
{
  "object_type": "person",
  "rules": {
    "function": "and",
    "rules": [
      {"name": "IsLessThanNthGenerationDescendantOf", "values": ["I0001", "4"]}
    ]
  }
}
```

## Privacy-aware sharing

The privacy tools apply a `PrivacyPolicy` to exports, reports, and local JSON
records:

```json
{
  "include_private": false,
  "living": "exclude_all",
  "years_after_death": 0
}
```

- `include_private=false` omits records marked private. Export and report
  options that could bypass the policy (`private`, `living`, `sequence`,
  `incl_private`, `living_people`, and related keys) are rejected.
- `living` supports `exclude_all`, `full_name_only`, `last_name_only`,
  `initials`, `replace_complete_name`, and `include_all`. The Gramps API has no
  `initials` mode, so export/report calls fall back to
  `ReplaceCompleteName` and return a warning. Local JSON redaction supports
  initials directly.
- `years_after_death` keeps recently deceased people protected. Local
  redaction consults `/api/living/{handle}/dates`. Only exact death dates are
  used: `about`, `after`, `from`, ranges, and other uncertain dates are
  treated as unknown and fail closed.
- Local redaction removes private list entries (attributes, addresses,
  alternate names, event/media references, and so on), replaces private
  primary names with `Private`, and for living people preserves only
  `handle`, `gramps_id`, `gender`, public `family_list` and
  `parent_family_list` handles, and the policy-appropriate name. Unknown
  living status fails closed.
- References to private records are removed, and references whose privacy
  cannot be resolved are also dropped (fail closed). Public family handles
  are retained while private family handles are filtered. Text exports are
  requested with `compress=false` so gzipped XML is not decoded as text.

`gramps_get_privacy_summary` explains what would happen to one record,
`gramps_preview_redaction` samples records across object types,
`gramps_get_redacted_records` returns locally redacted JSON,
`gramps_export_tree_redacted` delegates filtering to the exporter, and
`gramps_generate_report_redacted` preflights the report's `options_dict` and
refuses to run if the report cannot enforce the requested privacy controls.

## Server-wide privacy mode

The tools above accept a per-call `PrivacyPolicy`. A server-wide privacy mode
adds a common enforcement floor across read tools, resources, semantic search,
monitoring, diff, review, merge, evidence, and research outputs:

| Mode | Data behavior | Unknown living status | Per-call policy |
|---|---|---|---|
| `off` | Existing behavior; no extra lookups | Existing behavior | Existing behavior |
| `warn` | Return data unchanged with `privacy` counts/warnings | Return unchanged; warn that analysis was incomplete | Not clamped |
| `redact` | Omit private records, remove private entries/references, apply living policy | Treat as living; return safe partial results with `complete: false` | Clamped to the server floor |
| `strict` | Same as `redact`, plus fail-closed handling of generated/opaque output | Omit unverified people; single-record/opaque tools raise `ToolError` | Clamped to the server floor |

`warn` is an observation mode, not a security boundary. `strict` is
recommended for HTTP or multi-client deployments. Fully permissive means
`include_private=true` and `living=include_all`; only then may opaque outputs
such as backups pass without additional checks.

Configure the mode and policy floor:

```dotenv
GRAMPS_MCP_PRIVACY_MODE=redact
GRAMPS_MCP_PRIVACY_INCLUDE_PRIVATE=false
GRAMPS_MCP_PRIVACY_LIVING=exclude_all
GRAMPS_MCP_PRIVACY_YEARS_AFTER_DEATH=0
GRAMPS_MCP_PRIVACY_TOOL_MODES=gramps_get=warn,gramps_download_backup=off
GRAMPS_MCP_PRIVACY_MAX_LOOKUPS=100
GRAMPS_MCP_PRIVACY_TIMEOUT=10
GRAMPS_MCP_PRIVACY_AUDIT_LOG=~/.local/state/gramps-mcp/privacy-audit.log
```

Per-tool overrides take precedence over the global mode. Unknown tool names,
unknown modes, and write/admin tools are rejected at startup. A per-tool `off`
is an explicit administrator escape hatch and is reported by
`gramps_get_capabilities`. In `redact` and `strict`, the effective policy is
the more restrictive combination of server and per-call policy:
`include_private` is ANDed, `living` uses the most restrictive mode, and
`years_after_death` uses the maximum.

Enforcement is applied at tool registration. Strategies cover record trees,
concise/projection output, relationships/timelines, source-enforced
exports/reports/facts, opaque tasks, media/DNA, evidence/research, semantic
search, monitoring, diff, review/transaction feeds, merges, and metadata.
Guarded responses include a `privacy` block with mode, policy, counts,
`complete`, lookup usage, and warnings. Existing `privacy` blocks gain a
`server` sub-object rather than being replaced.

Strict mode additionally:

- Omits people whose living status cannot be verified, even in name modes.
- Removes unresolved private-reference targets and omits records that cannot
  be made safe.
- Drops unverifiable derived fields such as `profile` and `backlinks` unless
  the effective policy is fully permissive.
- Uses conservative server-side living filtering for exports, reports, and
  facts because generated contents cannot be inspected record by record.
- Runs a final verification scan and fails closed if record-shaped output
  still violates policy.

Exports, reports, and facts use Gramps' source-side controls. Note that on
those endpoints `private=true` means *exclude* private records; living modes
map to `IncludeAll`, `FullNameOnly`, `LastNameOnly`, `ReplaceCompleteName`,
and `ExcludeAll`. `initials` falls back to `ReplaceCompleteName` with a
warning. Reports are preflighted and refused if they do not expose the
required privacy options.

The optional audit log is JSONL with mode `0600`. It records timestamp, tool,
mode, outcome, reason codes, counts, lookup usage, and duration. Handles,
names, record contents, and query text are never written. Privacy lookups are
deduplicated per call, reference lookups use bulk chunks, and
`GRAMPS_MCP_PRIVACY_MAX_LOOKUPS` / `GRAMPS_MCP_PRIVACY_TIMEOUT` bound the work.
`off` performs no privacy lookups and does not copy responses.

Free text is not semantically scrubbed, matching the existing privacy-tool
limitation. Semantic indexing in an enforced mode forces private-row
exclusion and purges previously indexed private rows; reindex after returning
to `off` to restore them. Monitoring subscription policies and diff session
policies are stored unchanged and clamped at use/read time. Rollback is
`GRAMPS_MCP_PRIVACY_MODE=off`; no stored data is rewritten except semantic
private-row purging during an enforced index run.

Recommended rollout: `off` → `warn` with audit logging → `redact` with
targeted per-tool overrides → `strict`.

## Review proposals

The `review` toolset adds a local, file-backed review workflow. It lets an AI
propose changes without modifying the tree, then have a human or another
agent approve and apply them.

```text
gramps_propose_update(object_type="person", handle="...", data={"surname": "Byron"})
gramps_list_proposals(status="pending")
gramps_get_proposal(proposal_id="prop_...", check_current=true)
gramps_approve_proposal(proposal_id="prop_...")
gramps_apply_proposal(proposal_id="prop_...", confirm=true)
```

- Proposal creation, comments, approval, and rejection work with the
  **read-only** server. `gramps_apply_proposal` requires
  `GRAMPS_MCP_ENABLE_WRITES=true`.
- Update proposals capture the object's ETag and a structural diff. Apply
  refuses to overwrite a record that changed after the proposal was created;
  `force=true` explicitly overrides that check.
- Merge proposals capture both records' ETags and preflight them before
  calling the merge endpoint. `gramps_propose_merge(workbench=true)` stores a
  field-level plan and preview; `merge_plan=...` accepts a plan returned by
  `gramps_plan_merge`. Applying a workbench proposal uses the safe merge
  engine and requires `acknowledge_conflicts=true` when unresolved conflicts
  remain.
- Applying a proposal creates a unified write batch linked by
  `references.proposal_id`. Create/update applies record before/after
  snapshots; workbench merges reuse the merge undo plan; legacy merges record
  their own operation. `gramps_undo_write_batch` can undo the apply while the
  proposal store remains authoritative for proposal status.
- Proposal files live in `GRAMPS_MCP_REVIEW_DIR` (default
  `~/.local/state/gramps-mcp/reviews`), mode `0700`, with files mode `0600`.
  Each file has a SHA-256 integrity hash.
- `gramps_get_change_feed` polls transaction history. Use `after_id` and the
  returned `next_after_id` as a cursor.
- Resources: `gramps://review-queue/{status}` and
  `gramps://recent-changes/{after_id}`.
- Evidence resources: `gramps://evidence-model` and
  `gramps://research-log-schema`; prompts: `gramps_research_person` and
  `gramps_proof_summary`.

### Shared review workspaces

`local` mode keeps the private JSON store described above. In `per-user` mode
review state is shared by everyone working on the same Gramps tree through one
SQLite collaboration database per `(API instance, tree)`. Proposals, comments,
decisions, assignments, @mentions, notifications, and per-user audit history
are shared; journals, diffs, semantic indexes, monitor state, caches, and
credentials remain private per user. `service` mode opts into the shared store
only with `GRAMPS_MCP_COLLABORATION_BACKEND=sqlite`; the service principal is
the single collaboration member.

A new workspace has **no members** and does not trust the first caller. An
operator initializes it explicitly:

```bash
gramps-mcp-collab init --tree TREE_ID \
  --owner https://idp.example.com alice
# or set GRAMPS_MCP_COLLABORATION_BOOTSTRAP_OWNER once at database creation
gramps-mcp-collab status --tree TREE_ID
```

Until initialized, shared review tools return a clear "workspace not
initialized" error. Roles are `viewer`, `commenter`, `reviewer`, and `owner`;
only owners grant/revoke roles, the last owner cannot be removed, and every
role change is audited. `expected_revision` on comment/approve/reject/apply
mutations provides optimistic concurrency with explicit conflict responses.
Review notifications are published through the tenant-scoped subscription bus
only to listeners whose authenticated principal is a member of that tree.

Legacy JSON proposals can be imported with a dry-run-first, consent-based
migration. The operator names the owning user and tree; imports are private to
that owner unless `--share` is given, sharing records consent in the audit
log, and source files are never deleted:

```bash
gramps-mcp-collab migrate --tree TREE_ID \
  --owner https://idp.example.com alice --source ~/.local/state/gramps-mcp/reviews
gramps-mcp-collab migrate --tree TREE_ID \
  --owner https://idp.example.com alice --apply          # private import
gramps-mcp-collab migrate --tree TREE_ID \
  --owner https://idp.example.com alice --apply --share  # explicit consent
```

Set `GRAMPS_MCP_COLLABORATION_BACKEND=file` to roll back to the private
per-user JSON store; the SQLite file is left untouched for diagnosis.

**Honest limitation:** `local` mode remains a single-host workflow, not a
multi-user authorization system: actor names are labels, not authenticated
identities. In `per-user` mode, shared review uses authenticated
`(issuer, subject)` actors and role checks in the store, but anyone who can
call a write-enabled server can still use the direct write tools. Approval is
a workflow marker, not a substitute for Gramps-side authorization.

## GEDCOM and tree diff/merge

The diff workflow is the selective, reviewable alternative to
`gramps_import_file`, which still imports a whole GEDCOM through Gramps'
own importer (`dry_run=true` remains available for its preview). A diff
compares an incoming GEDCOM 5.5.1 file, or another tree read through a
named connection profile, with the active tree; stores a local session; and
lets you inspect, resolve, and select changes before anything is written.
All diff tools are in the `review` toolset. Comparison, inspection,
resolution, selection, discard, and proposal conversion work on the
read-only server; `gramps_apply_diff` and `gramps_undo_diff` also require
`GRAMPS_MCP_ENABLE_WRITES=true` (and appear in the `writes` toolset).

```text
gramps_compare_gedcom(file_path="cousin.ged")              # source_mode="patch"
gramps_get_diff_session(session_id="diff_...", action="update")
gramps_get_diff_change(session_id="diff_...", change_id="chg_...")
gramps_resolve_diff(session_id="diff_...", resolutions=[
    {"change_id": "chg_...", "path": "primary_name", "action": "use_current"}])
gramps_select_diff_changes(session_id="diff_...", change_ids=["chg_..."])
gramps_apply_diff(session_id="diff_...")                   # returns plan + plan_hash
gramps_apply_diff(session_id="diff_...", plan_hash="...", dry_run=true)
gramps_apply_diff(session_id="diff_...", plan_hash="...", confirm=true)
gramps_undo_diff(session_id="diff_...", dry_run=true)
gramps_undo_diff(session_id="diff_...", confirm=true)
```

Tree-to-tree comparison uses `gramps_compare_trees(source_profile="archive")`.
The source client only issues GETs and is always closed; restrict usable
profiles with `GRAMPS_MCP_DIFF_ALLOWED_PROFILES`.

**Source modes and deletion safety.** `patch` (the GEDCOM default) treats
records missing from the source as out of scope; only additions and
updates are proposed. `full` (the tree default) also proposes current-only
records as deletions; `detect_deletions` overrides the mode. Deletions are
suppressed entirely when fewer than `GRAMPS_MCP_DIFF_DELETION_MIN_MATCH_RATIO`
(default 0.8) of the current records of the compared types matched, so a
poorly matched file cannot propose mass deletion. Private records and
living/unknown-status people are never proposed for deletion, deletions are
never auto-selected, and applying one requires both
`GRAMPS_MCP_DIFF_ALLOW_DELETIONS=true` and `allow_deletions=true`, plus
`allow_cascade=true` when other records reference it.

**Matching.** Records match by Gramps ID; by REFN/RIN/_UID/XREF only when
the value resolves to an existing Gramps ID; by exact source, repository,
note, media, and place keys; then by fuzzy person scoring (names, birth,
death, birth place, gender, family context), family matching from matched
spouses/children, and event/citation matching inside matched parents.
Auto-match needs a score of at least `GRAMPS_MCP_DIFF_AUTO_MATCH_THRESHOLD`
(0.93), a margin of `GRAMPS_MCP_DIFF_MATCH_MARGIN` (0.05) over the next
candidate, and a strong feature such as a date or family context. Scores
from `GRAMPS_MCP_DIFF_FUZZY_THRESHOLD` (0.82) up to the auto threshold become
identity conflicts, and two incoming records claiming one current record
become a `duplicate_identity` conflict. Fuzzy matches are review aids:
check identity conflicts before applying. Gramps renumbers GEDCOM XREFs on
import (`@I1@` becomes `I0001`), so a re-imported file normally matches
through fuzzy scoring rather than IDs.

**Conflicts and selection.** Empty incoming values never erase current
data and lists are unioned unless `apply_removals`/`replace_lists` are set;
private flags are never cleared by default. Two different non-empty
scalars, incompatible dates, and different primary names become field
conflicts. `gramps_resolve_diff` accepts `use_current`, `use_incoming`,
`custom`, `union`, `skip`, `match`/`unmatch`/`create` for identities, and
`merge` (a real merge-workbench plan); every resolution bumps the session revision and
invalidates the plan hash. `auto_select="safe"` (the default) selects only
conflict-free additions and updates. Selecting a change pulls in the new
records it references (`include_dependencies=true`); apply refuses missing
dependencies and unresolved selected conflicts.

**Proposals.** `gramps_diff_to_proposals` converts selected updates,
independent creates (keeping their planned client handle), and merges
(with the workbench plan) into ordinary review proposals for
`gramps_approve_proposal`/`gramps_apply_proposal`. Deletions and creates
that depend on other new records are skipped; use `gramps_apply_diff` for
those. Apply refuses changes that still have an active proposal.

**Privacy.** Session output uses a privacy policy (default
`include_private=false`, living mode `full_name_only`); override it per call
with `privacy`. Private records are returned with `payload: null` and
`redacted: true`; living or unknown-status people show only name, gender,
and family links. Incoming-only people are treated as living unless a death
or a birth more than 110 years ago is known. The server-wide privacy floor is
applied when the session is read, and strict mode omits changes whose payload
cannot be verified.

**Apply, transactions, and undo.** Apply requires the exact `plan_hash`
(calling without one returns the plan without writing), then `confirm=true`
or `interactive_confirm=true`. ETags for every update/delete/merge target
are captured at comparison time and checked in a preflight; a stale record
aborts with no writes unless `force=true` is confirmed with the returned
`force_token`, and `on_conflict="skip"` deselects conflicting changes and
returns a new plan hash. Gramps Web ignores `If-Match` on DELETE, so the
ETag is rechecked immediately before each delete; a small race remains.
Creates use stable client handles so new records can reference each other.
Apply is **not atomic across records**: operations run in dependency order
and are journaled, so a failure leaves the session `partial` or `failed`
with an explicit record of what ran; `reconcile=true` verifies interrupted
operations before retrying. `gramps_undo_diff` replays the recorded Gramps
transactions in reverse order after `gramps_check_undo_transaction`-style
checks and refuses transactions that touch handles outside the session
unless `force=true`. Undo depends on transaction history;
`mode="compensate"` restores update before-images and deletes created
records, and reports `manual_restore_required` for deletions and merges.
An undone session cannot be re-applied; compare again instead. Apply and
undo return `semantic_index_stale: true`: refresh `gramps_semantic_index`
and re-check evidence (`gramps_get_person_evidence`,
`gramps_find_evidence_conflicts`) after large changes.

Diff apply and undo also create **envelope** batches in the unified write
journal. The envelope stores only the `diff_session_id`, plan hash, and a
read-safe result summary; `DiffStore`, `journal.json`, `apply.json`,
`undo.json`, and `gramps_undo_diff` keep their existing behavior.
`gramps_undo_write_batch` delegates to the native diff undo for these
batches.

**Supported GEDCOM.** The bounded internal parser handles GEDCOM 5.5.1
(5.5 with a warning) and a documented bounded subset of GEDCOM 7.0: `HEAD`,
`INDI`, `FAM`, `SOUR`, `NOTE`/`SNOTE`, `OBJE`, `REPO`, `SUBM`, CONC/CONT,
UTF-8/UTF-16/ANSEL encodings for 5.5.1, UTF-8-only 7.0, dates with modifiers,
ranges, B.C., dual years, and calendar escapes, name pieces, place
hierarchies and coordinates, citations with `QUAY`, `UID`/`EXID`,
`SCHMA`, `@VOID@`, `ASSO.ROLE`, `RESI`, `SDATE`, `CREA`/`CHAN`,
`CALN.MEDI`, and `RESN`/`_PRIV`. Other 7.x versions are
parsed as 7.0 with an `untested version` warning; 8.0 and later are
rejected. Unknown or custom tags are preserved as `GEDCOM:<tag>` attributes
with a warning, so nothing is dropped silently. Media files are not
uploaded; only media metadata is compared. See
[docs/gedcom-7-support.md](docs/gedcom-7-support.md) for the structure
matrix.

**Bounded CSV.** `gramps_export_csv` writes a privacy-filtered people and
vital-events CSV with encoding/delimiter detection on import, formula-prefix
escaping, and explicit row/byte limits. `gramps_compare_csv` parses that CSV
into a canonical snapshot and creates a normal diff session, so CSV changes
are reviewable/applyable through the same safety path as GEDCOM imports; it
never writes directly to Gramps. See
[docs/csv-interoperability.md](docs/csv-interoperability.md) for the column
contract and privacy semantics.

**DNA/segment and media sync.** `gramps_mcp.dna_import` parses a bounded set
of synthetic-safe vendor CSV formats (Ancestry, MyHeritage, FTDNA, GEDmatch,
and 23andMe), recording the format, source SHA-256, and import batch. Parsed
imports become reviewable note-attachment plans whose writes use the normal
journal/undo path. `gramps_mcp.media_sync` adds root-confined path-remap
planning, checksum verification (including Gramps' MD5 values), and
duplicate-media detection; applying a plan updates only media record paths,
never files, and is reversible through the write journal. See
[docs/dna-media-sync.md](docs/dna-media-sync.md) for formats, limits, and
safety semantics.

**Round-trip guarantees.** Offline tests use a deterministic test-only
emitter; live integration tests use Gramps Web's real GEDCOM and Gramps XML
importer/exporter in throwaway trees. Equality is semantic, not byte
equality: a handle-independent projection compares people, families,
events, places, sources, citations, notes, media metadata, and repositories,
with an explicit allowlist of known losses (XREF/handle/Gramps ID changes,
`CHAN` removal, place merging, inline-source sharing, default note types,
media checksum/file exclusion, Roman-calendar text fallback, Gramps
name-type normalization, and live-only Gramps behaviors documented in
[docs/gedcom-interoperability.md](docs/gedcom-interoperability.md)). There
is deliberately no production GEDCOM writer.

Sessions live in `GRAMPS_MCP_DIFF_DIR` (default
`~/.local/state/gramps-mcp/diffs`, mode `0700`, files `0600`) with integrity
hashes, size limits, and compare-and-swap revisions. They contain source
genealogical data, so treat the directory as sensitive. The resource
`gramps://diff-sessions/{status}` (`active`, `all`, or a status) lists
sessions when the diff tools are enabled. Audit events record session IDs,
change IDs, plan hashes, and gates, never GEDCOM content, payloads, or
resolution values.

## Change monitoring and notifications

The `monitor` toolset tracks Gramps record changes, background task status,
local review decisions, and research-log entries. Monitoring state is
tree-scoped SQLite under `GRAMPS_MCP_DATA_DIR` (default
`~/.local/share/gramps-mcp`), with files mode `0600` and directories mode
`0700`. Subscription tools are local writes: they never modify Gramps.

### Polling and subscriptions

Use stateless polling when the client can hold a cursor:

```text
first = gramps_poll_changes()
page = gramps_poll_changes(
    after_id=first["next_after_id"],
    object_types=["person"],
    change_types=["add", "update"],
    include_payload=true,
)
```

`gramps_poll_changes` returns `events`, `next_after_id`, `has_more`, and
`warnings`. Omit `after_id` to initialize a cursor at the latest transaction
without replaying history. The existing `gramps_get_change_feed` remains
available for compatibility.

Use a named subscription when the server should hold the cursor:

```text
created = gramps_create_change_subscription(
    name="people",
    object_types=["person"],
    start="latest",                 # or "beginning" / after_id=...
)
subscription_id = created["subscription"]["id"]
gramps_poll_change_subscription(subscription_id=subscription_id)
events = gramps_read_change_events(subscription_id=subscription_id)
gramps_ack_change_events(
    subscription_id=subscription_id,
    through_event_id=events["next_after_event_id"],
)
```

Reads do not advance the saved read cursor. Acknowledgment is monotonic and
idempotent. If retention removed events the client had not read, the response
sets `truncated: true` and reports the oldest available event ID rather than
silently skipping history.

Filters include `object_types`, `change_types`, `handles`, and `users` for
record events; `include_tasks`/`task_states`; `include_review`/
`review_statuses`; and `include_research_log`/`research_log_results`.
Research-log events identify the note and entry; use the research-log tools
to find the object the note is attached to.

Set `GRAMPS_MCP_MONITOR_POLL_INTERVAL` to change the background polling
interval (default 60 seconds). `0` disables automatic polling while leaving
on-demand polling and webhook delivery available.
`gramps_get_capabilities` reports `monitoring.enabled`,
`monitoring.background_polling`, `monitoring.poll_interval`,
`monitoring.subscriptions`, `monitoring.webhooks`, `monitoring.supervisor`,
and the `monitoring.push` support flags. In `per-user` and `service` identity
modes, background monitoring is opt-in: set
`GRAMPS_MCP_MONITOR_SUPERVISOR_ENABLED=true` and select the `monitor` (or
`all`) toolset. The supervisor then runs one `ChangeMonitor` and one monitor
store per `(tenant, user)`, starts them lazily when an enabled subscription
exists, and stops/closes them on subscription deletion, credential eviction,
or shutdown. Each monitor uses its owner's pooled client and explicit
`ResolvedContext`; it never uses a process-wide client or the lifespan
fallback. Without the explicit opt-in, the `monitor`/`all` toolset is
rejected at startup. If the supervisor is explicitly enabled but fails to
become healthy, the server keeps running and monitor tools/resources return
an explicit disabled response.

### Privacy and payloads

Events always contain identifiers and metadata. Payloads are omitted by
default. With `include_payload=true`, the existing `PrivacyPolicy` is applied
before anything is stored:

- Private records are omitted when `include_private=false`.
- People are checked with the living-status resolver; unknown status fails
  closed as living.
- References to private or unresolvable records are removed.
- Privacy lookups are bounded to 25 records per poll. Exhausting the budget
  omits remaining payloads with `payload_omitted="privacy_lookup_budget"`.
- Payloads larger than 64 KiB are omitted with
  `payload_omitted="too_large"`.
- Research-log events always include note/entry IDs, result, and creation
  time. The objective is truncated unless the note is private; findings,
  conclusions, and next steps require `include_payload=true`.

Changing a subscription policy affects new events only. Stored subscription
policies are clamped to the server privacy floor at use time; webhook
deliveries are re-filtered against the current server policy immediately
before sending, and strict mode drops protected events.

### Webhooks

Subscriptions may configure an HTTPS webhook. HTTP is accepted only for
`localhost`, `127.0.0.1`, and `[::1]`. Embedded credentials and fragments are
rejected. Optional controls:

```dotenv
GRAMPS_MCP_WEBHOOK_ALLOWED_HOSTS=hooks.example.com
GRAMPS_MCP_WEBHOOK_ALLOW_PRIVATE=false
GRAMPS_MCP_WEBHOOK_TIMEOUT=10
```

DNS is resolved and private, link-local, and loopback destinations are
rejected unless `GRAMPS_MCP_WEBHOOK_ALLOW_PRIVATE=true`; targets are
revalidated at delivery time. Redirects are not followed.

The body is
`{"schema": ..., "delivery_id": ..., "subscription_id": ..., "sent_at": ..., "event": ...}`.
Headers include `X-Gramps-MCP-Event`, `X-Gramps-MCP-Delivery`,
`X-Gramps-MCP-Timestamp`, and `X-Gramps-MCP-Signature: sha256=<hmac>`.
The signature is HMAC-SHA256 over the raw request body using the
per-subscription secret. Generated secrets are returned once at creation or
rotation; only `webhook_secret_set` is exposed afterward.

```python
import hashlib
import hmac

def verify(secret: str, body: bytes, signature_header: str) -> bool:
    expected = "sha256=" + hmac.new(
        secret.encode(), body, hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expected, signature_header)
```

Delivery is at-least-once. Retries back off at 30 seconds, 2 minutes, 10
minutes, 1 hour, 6 hours, and 24 hours, then become `dead` after 10 attempts.
Delivery IDs are stable across retries so receivers can deduplicate. Any 2xx
response succeeds; `410 Gone` disables the webhook; other responses retry.

### Transport support and limitations

| Transport / client | Polling | MCP push |
|---|---|---|
| stdio, `2026-07-28` client | Yes | Yes, `subscriptions/listen` |
| stdio, `2024-11-05` through `2025-11-25` client | Yes | No |
| Streamable HTTP, modern client | Yes | Yes, listen response is SSE |
| Streamable HTTP, legacy client | Yes | No |
| SSE transport | Yes | No |
| Webhooks | N/A | Yes, independent of MCP transport |

Notifications carry only the resource URI; read
`gramps://changes/{subscription_id}` to obtain events. There is no
notification replay: a disconnected client must re-listen and refetch. The
local event log is the catch-up mechanism. The bus is in-process, so this
feature assumes one server process. Legacy `resources/subscribe` is not
emulated. Polling and webhooks remain available when push is unavailable.

## Merge workbench

The merge workbench is a field-level alternative to the raw
`gramps_merge_objects` endpoint. It never writes during discovery or planning.
The recommended workflow is:

```text
gramps_find_duplicate_candidates(object_type="person")   # review aid only
gramps_preview_merge(object_type="person", phoenix_handle="...", titanic_handle="...")
gramps_plan_merge(..., choices={"primary_name": "titanic"}, values={...})
gramps_propose_merge(..., workbench=true, choices={...})
gramps_get_proposal(proposal_id="prop_...", check_current=true)
gramps_approve_proposal(proposal_id="prop_...")
gramps_apply_proposal(proposal_id="prop_...", confirm=true)
```

For a writes-only direct path, `gramps_merge_records(..., dry_run=false,
confirm=true)` executes the same engine. It defaults to `dry_run=true`, and
unresolved conflicts require explicit choices or `acknowledge_conflicts=true`.
`gramps_propose_merge` remains available on the read-only server because it
only writes local review state.

A plan is a versioned, self-contained JSON object:

```json
{
  "version": 1,
  "object_type": "person",
  "phoenix_handle": "p1",
  "titanic_handle": "p2",
  "phoenix_fingerprint": "sha256:...",
  "titanic_fingerprint": "sha256:...",
  "phoenix_etag": "\"p1-v1\"",
  "titanic_etag": "\"p2-v1\"",
  "choices": {
    "primary_name": "titanic",
    "gender": "phoenix",
    "private": "phoenix",
    "alternate_names": "union",
    "event_ref_list": "union",
    "family_list": "union",
    "note_list": "phoenix"
  },
  "values": {},
  "family_merger": true,
  "phoenix_father_handle": null,
  "phoenix_mother_handle": null,
  "preserve_non_surviving_names": true,
  "explicit_choices": ["primary_name", "note_list"],
  "unresolved_conflicts": []
}
```

Scalar choices are `phoenix` or `titanic`; list choices also allow `union`.
`values` overrides `choices`. `handle`, `gramps_id`, `_class`, and derived
fields are never choosable. Unknown future fields are shown as unmanaged.

Conflict defaults:

- Equal values use `phoenix`; a single non-empty value wins; two different
  non-empty scalars default to `phoenix` and are marked as conflicts.
- Lists default to `union`, preserving phoenix order followed by titanic-only
  items, deduplicated by per-field identity.
- `private` defaults to the private side. Gramps ORs privacy during a merge, so
  an explicit public choice is restored by the post-merge correction pass.
- Person gender `2` (unknown) is treated as empty. Non-surviving primary names
  are preserved in `alternate_names`; place names are preserved in `alt_names`.
- Media `path`, `mime`, `checksum`, and `date` default as a group from the
  record supplying `path`. Place coordinates default as a pair when only one
  record has both.
- Family `father_handle`/`mother_handle` are passed to the merge endpoint.
  Different non-empty parents can merge the parent person records and produce
  an explicit warning. `child_ref_list` is union-only.
- Person `event_ref_list`, `family_list`, `parent_family_list`,
  `birth_ref_index`, and `death_ref_index` are managed by Gramps, not rewritten.
  Event type/date/place/description, source title/author/pubinfo, note
  text/type/format, and repository name/type need the pre-update because
  Gramps does not merge them. Citation confidence is restored after Gramps'
  priority-based choice.

Execution is guarded at every step:

1. The plan envelope, handles, type, and version are validated.
2. Both records are re-read. ETags are compared with the plan (or the
   proposal's captured ETags); fingerprints are the fallback when ETags are
   unavailable. A mismatch raises an ETag conflict before any write.
3. A pre-merge PUT applies the selected values to phoenix, so fields Gramps
   does not merge still survive. `If-Match` protects the update.
4. Titanic is re-read after the pre-update. If it changed, the operation
   aborts before the merge POST.
5. The merge endpoint deletes titanic. A failed merge returns a structured
   `merge_failed` result, including a 409/412 conflict flag when applicable.
6. Phoenix is re-read and all enforceable scalar/list choices are verified.
   Gramps' privacy OR, list unions, and confidence priority are corrected with
   a second ETag-protected PUT when necessary. Family parent links are only
   reported, never rewritten with a raw PUT.

Every execution returns an `undo_plan` ordered post-merge update, merge,
pre-merge update. Use `gramps_check_undo_transaction` and then
`gramps_undo_transaction(confirm=true)` in that order. If history is
unavailable, the merge is not rolled back; the plan is marked incomplete and
points to `gramps_get_recent_changes`. `gramps_get_merge_undo_plan` can
reconstruct a plan later. A preceding phoenix update is only a candidate
unless its transaction ID is supplied explicitly, so an unrelated edit is not
undone by accident.

`gramps_merge_records` also writes a unified batch with `origin="merge"`.
The batch records both records' initial snapshots, pre-update and merge-post
phases, and the resulting `undo_plan` in its references.
`gramps_undo_write_batch` executes that stored plan rather than reimplementing
merge reversal; `gramps_get_merge_undo_plan` and the plan format are
unchanged.

Legacy `gramps_merge_objects` and merge proposals without a workbench plan
remain available and keep their original behavior. Legacy merges are recorded
in the journal with a manual undo note because they have no stored undo plan.

## Local semantic search

`gramps_semantic_index` builds a private SQLite index of notes, sources,
citations, people, events, and places. It never writes to Gramps. The index
lives in `GRAMPS_MCP_DATA_DIR` (default `~/.local/share/gramps-mcp`) with a
filename derived from the Gramps API URL, so separate trees do not collide.
Files are mode `0600` and directories mode `0700`.

Lexical search works without any additional service and uses SQLite FTS5, with
a `LIKE` fallback when FTS5 is unavailable. Optional semantic/hybrid ranking
uses an OpenAI-compatible embeddings endpoint:

```dotenv
GRAMPS_MCP_EMBEDDING_API_URL=https://embeddings.example.com/v1
GRAMPS_MCP_EMBEDDING_MODEL=text-embedding-3-small
GRAMPS_MCP_EMBEDDING_API_KEY=your-key
```

Then run `gramps_semantic_index` once, and use
`gramps_semantic_search(query="...", mode="hybrid")`. Results include Gramps
handles and citation handles for follow-up with `gramps_get` and the evidence
tools. `gramps_semantic_index_status` reports freshness, counts, size, and
whether the index matches the configured embedding model. Changing the model
marks old embeddings stale and re-embeds the corpus on the next refresh.

The index is available in the `core`, `research`, and `all` toolsets. Limits
for objects, characters, and embeddings are configurable; see `.env.example`.

Private records are excluded by default. `GRAMPS_MCP_SEMANTIC_INCLUDE_PRIVATE=true`
opts in, but an enforced server-wide privacy mode overrides that setting,
purges private rows during indexing, and filters person results plus
citation/source handles at query time. `gramps_semantic_index_status` reports
the effective `include_private` value.

## Natural-language research assistant

Six read-only tools compose the evidence, privacy, semantic, quality, and
research-log primitives into a deterministic research-assistant layer. The
server has no LLM: narratives are template renderings of structured claims,
not generated prose. Every factual sentence traces to a `fact_key` plus
citation/source handles; missing, private, conflicting, ambiguous, or truncated
data is reported rather than filled in.

| Tool | Purpose | Example prompt |
|------|---------|----------------|
| `gramps_get_person_briefing` | Privacy-filtered facts, family, conflicts, gaps, research log, and narrative for one person | “Give me a cited briefing for this person.” |
| `gramps_get_family_group_sheet` | Parents, children, vital claims, and family events for one family | “Build a family group sheet for this family.” |
| `gramps_get_source_backed_biography` | Chronological, source-backed life events with conflict sections | “Write a source-backed biography for this person.” |
| `gramps_suggest_research_questions` | Deterministic questions from privacy-filtered gaps, conflicts, and prior next steps | “What should I research next for this person?” |
| `gramps_recommend_next_records` | Suggested record types to search, with rationale and known-fact context | “What records should I look for next?” |
| `gramps_research_query` | Deterministic natural-language router across enabled read-only tools | “What evidence supports this person's birth?” |

### Claims, citations, and narratives

All six tools return an envelope with `schema`, `generated_at`, `privacy`,
`warnings`, `truncated`, and `missing_handles`. A `Claim` includes `claim_id`,
`kind`, `text`, `subject`, `fact_keys`, related handles, citation/source
handles, `evidence_status`, confidence, and `certainty`. A `Narrative` renders
only claims that pass the citation and privacy filters.

- `citation_style="footnotes"` numbers references like `[1]`;
  `citation_style="handles"` uses markers like `[cite:c1]`.
- `claims_used` lists the claim IDs rendered into the narrative;
  `claims_omitted` explains omissions such as `uncited`.
- Uncited claims remain visible in `claims` but are omitted from narratives by
  default. Pass `include_uncited=true` to render them with `[uncited]`.
- Conflicting facts are never resolved by picking a winner. They appear
  together in a `Conflicting evidence` section with all values and citations.
- Place text is used only when the place was fetched; missing, private, or
  truncated places are omitted with a warning. Source titles come only from
  fetched sources.

### Privacy defaults and overrides

The default policy is `include_private=false`, `living="exclude_all"`, and
`years_after_death=0`. Private or living-excluded anchors return
`privacy.anchor_excluded=true` with empty claims and `narrative=null`. Related
living people are omitted or shown with a policy-appropriate name such as
`[Living]`. Unknown living status fails closed. Private events do not create
false research gaps, and a fact whose only citation is private becomes
`evidence_status="unknown"` rather than `uncited`.

Override the policy per call:

```json
{
  "include_private": true,
  "living": "include_all",
  "years_after_death": 0
}
```

Free-text notes and research-log findings are never interpolated into
narratives, and they are not semantically redacted.

### Toolsets and router limitations

The six tools are in the `research` toolset (and `all`), not `core`. The router
checks `tool_enabled` before every route and records unavailable tools in
`routing.tools_skipped`. It never invokes write, admin, review-apply, or
semantic-index tools.

Routing is deterministic, not an NLU model:

- Explicit `person_handle`, `family_handle`, and `other_person_handle` win.
- Otherwise Gramps-ID-like tokens are resolved with `gramps_list`, then a
  conservative person query is run with `gramps_search`.
- One person match proceeds; multiple matches return
  `needs_disambiguation=true` with candidates; zero matches skips the
  person-dependent route with an explanation. The router never guesses a
  handle.
- Search/semantic-only routes return normalized hits with `answer=null`;
  snippets are not turned into factual narratives. Present handles/titles and
  ask which one to investigate.
- `mode="auto"` falls back to full-text search with a warning when semantic
  search is unavailable. Forced `mode="semantic"` returns a clear `ToolError`.

### Honest limitations

- Prose is template-based and deliberately plain.
- Person resolution is conservative and may ask for disambiguation.
- The server has no external record access.
- Recommendations are search suggestions, not evidence. `known_repositories`
  only lists repositories already referenced by the person's sources and is
  not a holdings claim.

Two static resources support the layer:

- `gramps://research-assistant-guide` — usage, safety, and routing guide.
- `gramps://research-schemas` — JSON response schemas for all six tools.

## Caching and performance

Safe GET responses are cached in memory per server process. The cache is
bounded by entry count, individual body size, and total body bytes:

```dotenv
GRAMPS_MCP_CACHE_TTL=60                  # fresh lifetime in seconds
GRAMPS_MCP_CACHE_MAX_ENTRIES=512
GRAMPS_MCP_CACHE_MAX_ENTRY_BYTES=262144
GRAMPS_MCP_CACHE_MAX_BYTES=33554432
```

Set any limit, or the TTL, to `0` to disable caching. Cache keys include the
path and canonicalized query parameters, so parameter order does not create
duplicate entries. Fresh hits avoid token refresh, throttling, and network I/O.
Expired entries with an `ETag` or `Last-Modified` validator use a conditional
GET; a `304` refreshes the stored response, while a `200` replaces it. Responses
with `Cache-Control: no-store` or `Vary: *` are never stored.

Only successful `GET` responses are cached. Task and transaction endpoints are
always fetched live. Any successful write invalidates the cache, except for
explicitly safe POSTs used by query, translation, DNA parsing, tree
verification, and report/export task creation. Background task completion also
clears the cache, covering imports, restores, and repairs. Read-modify-write
paths such as object updates and reference appends bypass cached ETags.

`gramps_get_capabilities` reports cache configuration and counters (`hits`,
`misses`, `stale`, `revalidations`, `not_modified`, `stores`, `invalidations`,
and `evictions`). External changes made by another client can remain visible
for up to one TTL; writes through this server invalidate immediately.

## Batch fetching

`gramps_get_many` fetches 1–100 handles of one object type with the same
`profile`, `extend`, `backlinks`, and `concise` options as `gramps_get`. It
returns an ordered `results` list with one `{handle, ok, object}` or
`{handle, ok, error, status_code}` entry per handle, plus `requested`,
`succeeded`, and `failed` counts. One missing handle does not fail the batch.

```dotenv
GRAMPS_MCP_MAX_CONCURRENCY=4   # 1-32 concurrent requests
GRAMPS_MCP_BATCH_MAX_ITEMS=50  # runtime handle limit, 1-100
```

The schema caps a call at 100 handles; `GRAMPS_MCP_BATCH_MAX_ITEMS` can lower
the runtime limit. Requests still pass through the normal throttle and 429
backoff, and cached members avoid repeat network calls.

## Multiple trees and connection profiles

Named profiles let one installation target several Gramps Web trees without
rewriting environment files. The default file is
`~/.config/gramps-mcp/profiles.json`; override it with
`GRAMPS_MCP_PROFILES_FILE`:

```json
{
  "default": "home",
  "profiles": {
    "home": {
      "api_url": "https://gramps.example.com",
      "username": "reader",
      "password": "change-me"
    },
    "archive": {
      "api_url": "https://gramps.example.com",
      "access_token": "change-me"
    }
  }
}
```

Selection precedence is `--profile NAME`, then `GRAMPS_MCP_PROFILE`, then the
file's `default`, then the legacy `GRAMPS_API_URL`/`GRAMPS_USERNAME` variables.
Profile connection fields are authoritative; writes, toolsets, cache,
telemetry, and HTTP auth remain server-wide environment settings. Use
`gramps-mcp --list-profiles` to inspect names and the file path without
secrets. Profile files should be mode `0600`; the server warns when they are
group/world accessible.

A Gramps access token is tree-scoped, so a process uses one profile for its
lifetime. To expose several trees simultaneously, configure separate MCP
server entries with different `GRAMPS_MCP_PROFILE` values. There is
deliberately no per-request tree-switching header.

## HTTP authentication

Static bearer authentication remains the default for HTTP transport:

```bash
export GRAMPS_MCP_HTTP_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
gramps-mcp --transport streamable-http
```

For OAuth/OIDC deployments, the server can act as a resource server and
validate opaque tokens with RFC 7662 introspection:

```dotenv
GRAMPS_MCP_HTTP_INTROSPECTION_URL=https://idp.example.com/introspect
GRAMPS_MCP_HTTP_INTROSPECTION_CLIENT_ID=gramps-mcp
GRAMPS_MCP_HTTP_INTROSPECTION_CLIENT_SECRET=change-me
GRAMPS_MCP_HTTP_INTROSPECTION_AUTH_METHOD=client_secret_basic
GRAMPS_MCP_HTTP_ISSUER_URL=https://idp.example.com
GRAMPS_MCP_HTTP_RESOURCE_URL=https://mcp.example.com
GRAMPS_MCP_HTTP_REQUIRED_SCOPES=gramps
GRAMPS_MCP_HTTP_VALIDATE_TOKEN_RESOURCE=true
```

Introspection requires HTTPS except on localhost, plus explicit issuer and
resource URLs. `client_secret_post` and `none` are also supported. Positive
introspection results are cached for
`GRAMPS_MCP_HTTP_INTROSPECTION_CACHE_TTL` (default 60 seconds), so revocation
can take that long to propagate; failures fail closed. Static and
introspection verifiers can be combined. Tokens are cached only by SHA-256
digest and are never logged.

For JWT access tokens, the server can validate signatures and claims locally
with OIDC discovery and JWKS:

```dotenv
GRAMPS_MCP_HTTP_JWT_ENABLED=true
GRAMPS_MCP_HTTP_ISSUER_URL=https://idp.example.com
GRAMPS_MCP_HTTP_RESOURCE_URL=https://mcp.example.com
# Optional; defaults to <issuer>/.well-known/openid-configuration
GRAMPS_MCP_HTTP_OIDC_DISCOVERY_URL=https://idp.example.com/.well-known/openid-configuration
# Optional explicit JWKS endpoint (skips discovery)
# GRAMPS_MCP_HTTP_JWKS_URL=https://idp.example.com/jwks
# Optional audience override; defaults to the resource URL
# GRAMPS_MCP_HTTP_JWT_AUDIENCE=https://mcp.example.com
```

Only asymmetric algorithms are accepted (`RS*`, `PS*`, `ES*`, `EdDSA`);
`HS*` and `none` are rejected, as are tokens with a bad signature, issuer,
audience, time window, or missing subject. `scope` and `scp` claims map to MCP
scopes. JWKS responses are cached for `GRAMPS_MCP_HTTP_JWKS_CACHE_TTL`
(default 300 seconds); refreshes are single-flight and rate-limited by
`GRAMPS_MCP_HTTP_JWKS_MIN_REFRESH_INTERVAL` (default 30 seconds), and unknown
key IDs are negatively cached for `GRAMPS_MCP_HTTP_JWKS_NEGATIVE_TTL`
(default 30 seconds). Static, introspection, and JWT verifiers can be combined;
static is tried first, then introspection, then JWT. JWT, discovery, and JWKS
failures fail closed and tokens are never logged.

For browser-based OIDC or dynamic client registration, put an authenticating
reverse proxy (for example oauth2-proxy) in front of a localhost-bound server
and let it inject the static MCP bearer token. This server does not embed an
authorization server or token exchange.

### Identity modes

`GRAMPS_MCP_IDENTITY_MODE` selects how callers map to Gramps credentials and
local state. The default, `local`, is unchanged single-user behavior.

| Mode | Use | Requirements |
|---|---|---|
| `local` | One user; stdio or HTTP | None (default) |
| `per-user` | Several users, each with their own Gramps credentials and private state | HTTP with JWT, or introspection with `GRAMPS_MCP_HTTP_REQUIRE_SUBJECT=true`; no static token |
| `service` | Shared service account with an explicit service principal | Gramps service credentials |

`service` callers share the configured Gramps service credentials and tree.
Private stores, notification scopes, and principal rate/concurrency/budget
keys are per `principal.user_id`: subjectless callers share the configured
service principal's state and quota bucket, while stable `(issuer, subject)`
callers get separate private state and quota buckets.

In `per-user` and `service` modes, identity, credentials, and the Gramps tree
are resolved before each request. A request without a stable subject, without
registered credentials, or for a mismatched tree fails closed, and the
process-wide client is never used as a fallback.

`per-user` mode uses the encrypted credential store. It is global (outside
tenant roots) and keyed by `(issuer, subject, Gramps API instance)`. Records
are sealed with AES-256-GCM and bound to that identity, so ciphertext cannot be
swapped between users. Configure one key source and back it up; key loss is
unrecoverable by design:

```bash
# Base64-encoded 32-byte key, or a private key file (POSIX mode 0600;
# Windows user-only ACL).
export GRAMPS_MCP_CREDENTIAL_KEY="$(python -c 'import os,base64; print(base64.b64encode(os.urandom(32)).decode())')"
# export GRAMPS_MCP_CREDENTIAL_KEY_FILE=~/.config/gramps-mcp/credential-key

gramps-mcp-credentials set \
  --issuer https://idp.example.com --subject alice \
  --api-instance https://gramps.example.com \
  --username alice --password-env GRAMPS_ALICE_PASSWORD
gramps-mcp-credentials list    # metadata only; never prints secrets
gramps-mcp-credentials check
```

The store defaults to
`~/.local/share/gramps-mcp/credentials/credentials.json` (or
`GRAMPS_MCP_DATA_DIR/credentials/credentials.json`); set
`GRAMPS_MCP_CREDENTIAL_STORE` to override it. Refreshed access/refresh tokens
are written back through an async token sink and increment the credential
version; old-version pooled clients are evicted and closed. If write-back
fails, the credential is marked unhealthy and resolution fails closed. Set
`GRAMPS_MCP_CREDENTIAL_WRITE_BACK=false` to restrict `per-user` mode to
username/password credentials when token persistence is not wanted. Rotate
keys with `gramps-mcp-credentials rotate --generate-key-file PATH`; rotation
re-encrypts every record atomically and prints only non-secret key ids.

On Windows, the key file, store directory, and store file must be owned by
the current user and grant access only to that user, SYSTEM, and
Administrators; the effective security descriptor is checked. Windows
`per-user` mode is a release blocker until Windows ACL CI coverage passes.

Journal, diff, semantic, audit, privacy-audit, monitor, download, and
temporary paths are resolved per tenant/user from the request's
`TenantContext`. Review is the one intentionally shared store: `per-user`
mode uses a tree-scoped collaboration database with authenticated roles, while
`service` mode shares only when `GRAMPS_MCP_COLLABORATION_BACKEND=sqlite` is
explicit. Resource-update notifications are delivered only within the same
tenant/user scope, except review events, which fan out only to authenticated
members of the same tree. Legacy local files are never auto-claimed or
auto-shared. Multi-user background monitoring is opt-in through
`GRAMPS_MCP_MONITOR_SUPERVISOR_ENABLED=true`; the supervisor keeps one
monitor and monitor store per `(tenant, user)`, uses the owner's pooled
client, and publishes only to the owner's notification scope. Without the
opt-in, the `monitor`/`all` toolset is rejected in multi-user mode and
monitor resources report an explicit disabled response. See
[docs/security/identity-design.md](docs/security/identity-design.md).

To move legacy local state into a private tenant/user scope, use the explicit
dry-run-first migration helper. It never runs automatically, requires an
owner and tree, copies (never moves) files, writes a backup archive, and
verifies SHA-256 integrity. Default derived semantic/monitor filenames are
mapped to the tenant's runtime paths, semantic owner metadata is rebound, and
journal tree identity is re-sealed for the owner so migrated state is usable:

```bash
python -m gramps_mcp.migration --owner local --tree TREE_ID            # dry run
python -m gramps_mcp.migration --owner local --tree TREE_ID --apply --consent
```

### Abuse controls

Inbound abuse controls are disabled by default in local mode. In `per-user`
and `service` modes they are mandatory: the server refuses to start with a
missing, disabled, or zero-valued policy unless
`GRAMPS_MCP_ABUSE_ALLOW_UNLIMITED=true` is set explicitly. That override logs
a prominent security warning and should only be used for a deliberately
unlimited deployment.

The default multi-user policy is:

| Limit | Default | Scope |
|---|---|---|
| Sustained request rate | 60 requests/minute, burst 20 | resolved `(tenant, user)` |
| Concurrent requests / open listen streams | 4 | resolved `(tenant, user)` |
| Request rate | 120 requests/minute | client IP |
| Concurrent requests | 32 | client IP |
| Request budget | 2,000 requests/hour | resolved `(tenant, user)` |

The IP limiter runs before identity resolution and covers every MCP request,
including unauthenticated `initialize` and requests rejected by the HTTP
bearer-auth layer. A pre-auth HTTP 429 response carries the same JSON-RPC
error data described below. Pre-auth body handling is bounded by the SDK's
request-body limit (4 MiB by default): oversized declared bodies are rejected
with 413 before reading, bodies are IP-admitted before the read, and
slow/incomplete bodies time out. JSON-RPC notifications are passed through
without consuming net request capacity (the admission is refunded) or
raising into the SDK notification handler. The
principal limiter runs after identity resolution for `tools/list`,
`tools/call`, resource reads, and `subscriptions/listen`, so it is keyed by
the authenticated subject rather than a caller-supplied value. A
`subscriptions/listen` stream holds one concurrency slot for its lifetime.
Limiters use monotonic clocks and bounded LRU/TTL state.

The client IP is the socket peer by default. `X-Forwarded-For` is ignored
unless the peer belongs to `GRAMPS_MCP_TRUSTED_PROXIES`; trusted chains are
parsed right-to-left, skipping trusted proxies, so spoofed left-most entries
cannot select a bucket. Importing `gramps_mcp.server` sets
`FORWARDED_ALLOW_IPS=""` process-wide so uvicorn cannot rewrite the peer
before the policy sees it. This is a process-global safeguard: an external
launcher that explicitly passes `--forwarded-allow-ips` or
`forwarded_allow_ips=` overrides it and can re-enable peer rewriting, so leave
those options unset or use the provided server entry point. When a limit is
exceeded, the MCP error includes `retry_after_seconds`, a stable `limit`
name, and a non-identifying `scope` (`ip` or `user`); tokens and other users'
identifiers are never included. Caller-visible capabilities report only
whether controls are enabled and the effective limits, not proxy CIDRs or
override settings. See `.env.example` for all settings.

## Telemetry

OpenTelemetry is optional and disabled by default. Install the extra and set:

```bash
python -m pip install 'gramps-web-mcp[otel]'
export GRAMPS_MCP_OTEL_ENABLED=true
export GRAMPS_MCP_OTEL_SERVICE_NAME=gramps-mcp
```

Standard `OTEL_EXPORTER_OTLP_*` variables configure exporters. The server emits
`mcp.tool` and `gramps.http.request` spans plus tool, HTTP, and cache metrics.
Tool arguments, query strings, request/response bodies, headers, tokens, and
exception messages are never attached; metric attributes are limited to
low-cardinality names, methods, outcomes, and status classes. Telemetry
failures never fail a tool call. Without the extra installed, enabling
telemetry produces an actionable startup error.

## Compatibility

The supported API floor is 3.27. Tested versions are 3.27.0 and 3.27.2.
`gramps_get_capabilities` reports the policy, and `gramps-mcp-doctor` reports
`version_status` (`tested`, `untested`, `newer`, `unsupported`, or `unknown`),
`version_match`, `compatible`, and warnings. Newer or untested versions remain
usable; older versions are rejected. The doctor exit codes are 0 for
compatible, 1 for operational/configuration errors, and 2 for incompatible
APIs.

## API coverage

The tools cover the genealogy-relevant parts of the Gramps Web API:

- All object collections: people, families, events, places, sources,
  citations, notes, media, repositories, and tags, including list, get,
  create, update, delete, structured query, search, and native filters.
- Person and family timelines, consolidated timelines, relationship paths,
  ancestors/descendants, common ancestors, event spans, living estimates,
  DNA matches, Y-DNA, and the DNA match parser.
- Record facts, place coordinates, name formats/groups, bookmarks, custom
  filters, translations, holidays, date formats, metadata, researcher, and
  server information.
- Reports, exporters, importers, backups, tasks, trees, tree configuration,
  tree verification, transaction history, and search reindexing.
- Media files, thumbnails, crops, map tiles, face detection, OCR, and media
  archives.
- Merges, bulk create/edit/delete, and transaction undo.

Deliberately not exposed: raw transaction replay and bulk deletion of entire
namespaces (both can corrupt a tree), user/OIDC/token administration, server
configuration, chat, and the anniversaries feed (which needs a separately
scoped access token). These are administrative, authentication-related, or
dangerous low-level endpoints rather than genealogy research tools.

## HTTP transport and Docker

### Streamable HTTP

```bash
gramps-mcp --transport streamable-http --host 127.0.0.1 --port 8000
# equivalent positional form:
gramps-mcp streamable-http --host 127.0.0.1 --port 8000
```

- MCP endpoint: `http://127.0.0.1:8000/mcp`
- Health check: `http://127.0.0.1:8000/health`

Add it to Claude Code:

```bash
claude mcp add --transport http gramps http://127.0.0.1:8000/mcp
```

By default the HTTP server has no MCP-level authentication. Keep it on
localhost, or set `GRAMPS_MCP_HTTP_TOKEN` to require a bearer token. Native
OAuth/OIDC JWT/JWKS validation, token introspection, and an authenticating
reverse-proxy pattern are described in
[HTTP authentication](#http-authentication):

```bash
export GRAMPS_MCP_HTTP_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
gramps-mcp --transport streamable-http --host 127.0.0.1 --port 8000
```

Clients must then send `Authorization: Bearer <token>`. For internet-facing
 deployments, use an authenticating reverse proxy as well.

### Docker Compose

```bash
install -m 600 .env.example .env
${EDITOR:-nano} .env
docker compose up -d --build
```

The compose file binds the HTTP endpoint to `127.0.0.1:8000`, mounts
`./media` read-only for optional media uploads, and persists the write
journal at `/data/journal` on the `gramps-mcp-data` volume. With Podman, use
`podman compose` or build with `podman build --format docker`.

For a stdio container instead:

```bash
docker build -t gramps-mcp .
docker run --rm -i --env-file .env gramps-mcp stdio
```

To upload media from a host directory:

```bash
docker run --rm -i \
  --env-file .env \
  -e GRAMPS_MCP_MEDIA_ROOT=/media \
  -v /absolute/path/to/media:/media:ro \
  gramps-mcp stdio
```

### Multi-architecture images

Release images are manifest lists for `linux/amd64` and `linux/arm64`.
Docker, Podman, and Kubernetes select the native architecture automatically;
no separate `-arm64` tag is needed. Build and verify both architectures
locally with:

```bash
./scripts/build-multiarch.sh
```

The script uses buildah/podman or docker buildx, starts each architecture
(under QEMU where needed), checks `/health`, and never pushes unless `--push`
is explicitly supplied. To verify a published image, including that all tags
resolve to one digest and both platforms start:

```bash
./scripts/verify-container-manifest.sh \
  --image ghcr.io/brent-holden/gramps-web-mcp \
  --tag 0.7.0 --tag v0.7.0 --tag latest \
  --expected-version 0.7.0
```

Authorized publish commands and the release checklist are in
[RELEASING.md](RELEASING.md#multi-architecture-container-publishing).

## Distribution

- **PyPI:** the release workflow builds and publishes with trusted publishing.
  After the first release, `pip install gramps-web-mcp` or
  `uvx --from gramps-web-mcp gramps-mcp` will be the shortest install path.
  The distribution name is `gramps-web-mcp`; the command remains `gramps-mcp`.
- **Container:** the release workflow publishes
  `ghcr.io/brent-holden/gramps-web-mcp` as a multi-architecture image
  (`linux/amd64` and `linux/arm64`).
- **Claude Desktop bundle:** `./scripts/build-mcpb.sh` creates a `.mcpb` using
  the UV runtime. The release workflow attaches it to GitHub releases.
- **Diagnostics:** run `gramps-mcp-doctor` to check configuration,
  connectivity, API version, toolsets, and enabled gates.
- **Release process:** see [RELEASING.md](RELEASING.md) for versioning,
  checks, and the one-time PyPI trusted-publisher setup.

### First-run directories

Local installs and the Claude Desktop bundle keep private state in five
directories:

| Name | Default | Contents |
|---|---|---|
| `data` | `~/.local/share/gramps-mcp` | Semantic index, monitor database, encrypted credential store |
| `review` | `~/.local/state/gramps-mcp/reviews` | Proposed-change review records |
| `diff` | `~/.local/state/gramps-mcp/diffs` | GEDCOM/tree diff sessions |
| `journal` | `~/.local/state/gramps-mcp/journal` | Write-ahead batches, snapshots, idempotency records |
| `temp` | `<data>/tmp` | Private temporary files |

`gramps-mcp-doctor --first-run` creates and verifies all five, repairs POSIX
permissions to `0700` directories and `0600` probe files, and prints redacted
JSON with paths, modes, writability, uv availability, and credential-store
status. It never prints passwords, tokens, or key material. The check is
idempotent, so it is safe to run on every launch; the UV/`gramps-mcp`
entrypoint performs the same initialization automatically in local identity
mode. On Windows the directories use the user-profile ACL and the report
includes the ACL check instead of POSIX mode bits.

```bash
gramps-mcp-doctor --first-run
python -m gramps_mcp.first_run --check   # report only, no changes
```

`--check` never creates, repairs, or chmods anything. It reports the actual
modes and exits non-zero when directories are missing or permissions drift
from `0700`.

## Documentation site

A local [MkDocs Material](https://squidfunk.github.io/mkdocs-material/) site
combines the README, generated tool reference, quickstarts, and the
operational/security guides:

- **Quickstarts:** [Claude Code](docs/quickstarts/claude-code.md),
  [Claude Desktop / MCPB](docs/quickstarts/claude-desktop.md),
  [Hermes](docs/quickstarts/hermes.md),
  [Docker](docs/quickstarts/docker.md),
  [Homebrew](docs/quickstarts/homebrew.md),
  [Nix](docs/quickstarts/nix.md), and [Nomad](docs/quickstarts/nomad.md).
- **Guides:** [privacy mode](docs/privacy.md),
  [write safety and undo](docs/write-safety.md), and
  [troubleshooting](docs/troubleshooting.md).
- **Reference:** [tool reference](docs/tool-reference.md),
  [client profiles](docs/client-profiles.md),
  [performance](docs/performance.md),
  [GEDCOM interoperability](docs/gedcom-interoperability.md), and the
  [security overview](docs/security/index.md).
- **Demos:** [terminal demos](docs/demos.md) with deterministic casts and
  rendered SVGs for install, search, evidence, privacy mode, dry-run writes,
  undo, and GEDCOM diff.

Build and verify locally (the docs extra is mandatory, not optional):

```bash
python -m pip install -e '.[dev,docs]'
./scripts/build-docs.sh     # writes site/
./scripts/check-docs.sh     # strict build, link/nav checks, secret scan
```

The build is fully local and publishes nothing. `site/` is ignored; hosting
and CI activation require an explicit maintainer decision.

## Security model

- **Read-only default:** write tools are not registered unless explicitly
  enabled. The server never exposes arbitrary URL fetching or shell commands.
- **Transport:** stdio is appropriate for a single-user local server. HTTP
  binds to localhost by default. Set `GRAMPS_MCP_HTTP_TOKEN` to require a
  bearer token; use a reverse proxy for internet-facing deployments.
- **Toolsets and admin gate:** `GRAMPS_MCP_TOOLSETS` limits exposed
  categories, including `monitor`. Administrative writes also require
  `GRAMPS_MCP_ENABLE_ADMIN`.
- **Monitoring state:** change subscriptions are local-only and never write
  to Gramps. Stored payloads pass through the privacy policy, webhook targets
  are validated against SSRF, and webhook secrets are returned only once and
  redacted from audit logs.
- **Write integrity:** common fields are validated locally, updates use
  ETag/`If-Match` to prevent lost updates, and dry-run diffs are available.
- **Audit:** `GRAMPS_MCP_AUDIT_LOG` records redacted write events.
- **Credentials:** read from the environment, a named profile, or a
  mode-0600 env file; never embedded in the MCP client configuration. Profile
  files warn when group/world accessible and secrets are excluded from
  diagnostics.
- **HTTP authentication:** static bearer tokens use constant-time comparison;
  introspection requires HTTPS off localhost, caches only token digests, fails
  closed, and never logs tokens. Required scopes and RFC 8707 resource
  validation are configurable.
- **Identity:** the default `local` mode is single-user; review actor names
  are labels, not authenticated identities. `per-user` mode keys users by
  `(issuer, subject)` and tenants by `(Gramps API, tree ID)`, rejects static
  tokens, stdio, and tokens without a subject, and fails closed when a request
  has no resolved identity. `service` mode uses only explicit service
  credentials. Per-user Gramps credentials are sealed with AES-256-GCM in a
  global store, bound to `(issuer, subject, API instance)`, and never written
  to logs, diagnostics, or CLI output. Each pooled Gramps client, and its
  cache, belongs to one user.
  Journal, diff, semantic, audit, monitor, and temp state is private per
  tenant/user. Review proposals/comments/decisions are shared only through the
  tree-scoped collaboration store in `per-user` mode (or explicit `service`
  sqlite mode), with role checks in SQL; subscription notifications never
  cross tenant/user scopes except review events to authenticated tree members.
  Multi-user background monitoring requires the explicit WS2b supervisor
  opt-in and runs one owner-scoped monitor per tenant/user.
  See [docs/security/identity-design.md](docs/security/identity-design.md).
- **Threat model and independent review:** the
  [security threat model](docs/security/threat-model.md) documents assets,
  trust boundaries, STRIDE threats, abuse cases, residual risk, and a
  mitigation-to-test traceability table for stdio, static HTTP,
  introspection, JWT, service, and per-user modes. Public deployment is
  blocked until an independent human security review artifact exists;
  pipeline/agent reviews are not public-deployment approval.
- **Caching:** only successful GETs are cached, task/transaction state bypasses
  the cache, writes invalidate it, and read-modify-write paths use fresh ETags.
  Cached responses drop cookies and hop-by-hop headers.
- **Telemetry:** disabled unless explicitly enabled; payloads, query strings,
  credentials, and exception messages are excluded from spans and metrics.
- **Least privilege:** use a read-only Gramps user for normal use and a
  separate editor/owner only when writes are required.
- **Explicit destructive actions:** delete and undo require `confirm=true`.
  `gramps_merge_records` defaults to `dry_run=true`; executing it requires
  `confirm=true`. `gramps_apply_proposal` requires an approved proposal and
  `confirm=true`, plus `acknowledge_conflicts=true` when a workbench plan has
  unresolved conflicts. Merge, apply, and raw merge tools are annotated as
  destructive and non-idempotent.
- **Diff apply:** `gramps_apply_diff` requires the exact plan hash and
  `confirm=true`, preflights captured ETags, refuses unresolved conflicts,
  missing dependencies, and active proposals, and applies deletions only
  with `GRAMPS_MCP_DIFF_ALLOW_DELETIONS=true` plus `allow_deletions=true`.
  Diff sessions are local files (mode `0600`) containing source data.
- **Input validation:** handles, object types, sort keys, profile names,
  query limits, and pagination values are constrained before any API request.
- **File safety:** uploads/imports are confined to `GRAMPS_MCP_MEDIA_ROOT` and
  `GRAMPS_MCP_IMPORT_ROOT`, with configurable size limits. Symlink escapes are
  rejected.
- **Output limits:** list/search tools are paginated (maximum 100 items per
  page), reports are capped at 5 MiB, and downloads are capped at 25 MiB by
  default (`GRAMPS_MCP_MAX_DOWNLOAD_BYTES`).
- **Rate limiting:** outbound API calls are throttled and back off on HTTP 429.
- **Errors:** API failures become MCP tool errors with actionable messages;
  stack traces and credentials are not returned to the model.
- **Destructive operations:** imports, restores, repairs, migrations, tree
  availability changes, and bulk edits require explicit confirmation. Raw
  transaction replay and namespace-wide deletion are not exposed. Merge plans
  are validated, fingerprinted, and ETag-checked before any write; merge and
  apply outcomes are recorded in the audit log.

## Development

```bash
.venv/bin/python -m pip install -e '.[dev]'
.venv/bin/python -m pytest -q
```

The suite covers token login/refresh, 429 backoff, pagination, actionable API
errors, deterministic tool registration, write/admin gating, toolsets,
validation, ETag concurrency, dry-run diffs, audit redaction, concise output,
download directories, resources/prompts, quality tools, interactive
confirmation, cache revalidation and invalidation, batch concurrency,
connection profiles, introspection auth, telemetry safety, compatibility
policy, and API contract coverage against a bundled OpenAPI 3.27.2 spec.
Tests that need a Gramps instance are skipped when no credentials are
configured.

```bash
ruff check src tests
pytest -q
python -m build
./scripts/build-mcpb.sh
```

For an end-to-end run against a disposable Gramps Web stack (Docker or
Podman), use:

```bash
./scripts/integration-test.sh
# or, with Podman Compose:
COMPOSE=podman-compose ./scripts/integration-test.sh
```

Hermetic interoperability checks (no credentials or network) are:

```bash
python scripts/check_gedcom_corpus.py --strict   # hashes, licenses, privacy
HYPOTHESIS_PROFILE=ci pytest tests/fuzz -q -m "not fuzz_long"
pytest tests/security tests/protocol -q          # security + protocol isolation
pytest tests/protocol -q                         # stdio/HTTP/SSE/in-memory
```

The disposable integration stack runs the live regression suite and the
throwaway-tree interoperability tests (GEDCOM and native Gramps XML round
trips). It uses multi-tree mode, creates a site admin plus an isolated tree
and tree-scoped users, and disables the throwaway trees afterwards. To run
the interoperability tests against an existing multi-tree Gramps Web:

```bash
GRAMPS_API_URL=http://127.0.0.1:5001 \
GRAMPS_MCP_LIVE_TESTS=1 GRAMPS_MCP_LIVE_WRITE_TESTS=1 \
GRAMPS_MCP_INTEROP_ADMIN_USERNAME=admin \
GRAMPS_MCP_INTEROP_ADMIN_PASSWORD=secret \
  .venv/bin/python -m pytest tests/test_interoperability_live.py -q \
  -m "not fuzz_long"
```

**MCP compatibility.** CI exercises the in-memory client, a real stdio
subprocess, streamable HTTP, and SSE on Python 3.11-3.13 against both the
minimum supported MCP SDK (`2.4.0`) and the latest allowed (`<3`). Packaged
artifacts are also checked with real MCP sessions: the extracted `.mcpb`
over stdio and the Docker image over streamable HTTP, both via
`scripts/mcp_smoke.py`. For manual checks, use MCP Inspector or a desktop
client with the same stdio command or HTTP endpoint; automated coverage stays
on the SDK clients.

Regenerate the tool manifest and reference docs after changing tool metadata:

```bash
.venv/bin/python -m gramps_mcp.tool_docs
# CI/verification: fail if generated files drift
.venv/bin/python -m gramps_mcp.tool_docs --check
```

To run the opt-in live regression suite against an existing instance:

```bash
GRAMPS_MCP_LIVE_TESTS=1 .venv/bin/python -m pytest tests/test_live_regression.py -q
# Include the write round-trip test only with a writable Gramps user:
GRAMPS_MCP_LIVE_TESTS=1 GRAMPS_MCP_LIVE_WRITE_TESTS=1 \
  .venv/bin/python -m pytest tests/test_live_regression.py -q
```

The suite covers the essential default, every client profile, discovery
search and enablement hints, generated documentation, and the full legacy
surface, plus live read and write sweeps against Gramps Web 3.27.2, a
seeded disposable integration stack, and throwaway-tree GEDCOM/native XML
interoperability.

## Example prompts

- “Find everyone named Smith born in Ohio.”
- “Show me the relationship between these two people.”
- “List this person's ancestors and descendants as structured data.”
- “Generate an Ahnentafel report for this person.”
- “What changed in the tree this week?”
- “Find sources mentioning naturalization.”
- “Give me a cited briefing for this person.”
- “Build a family group sheet for this family.”
- “Write a source-backed biography for this person.”
- “What unresolved research questions does this person have?”
- “What records should I search for next, and why?”
- “What evidence supports this person's birth?”
- “Create a note recording this research lead.” *(writes must be enabled)*
- “Add a birth event for this person and link it to this place.” *(writes must
  be enabled)*

## Notes

- Handles are opaque identifiers returned by `gramps_search` and `gramps_list`;
  do not construct them manually.
- `gramps_query` uses Gramps' query language. See the API's `QueryBodyArgs`
  schema for `where_expr`, `select`, and `order_by` syntax.
- `gramps_get_ancestors` and `gramps_get_descendants` include the anchor
  person in their results. Use `gramps_generate_report` when you want a
  formatted report instead of JSON.
- Write tools are intentionally separate from the read-only default so an
  MCP client cannot modify the tree by accident.
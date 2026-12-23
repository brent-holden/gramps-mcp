# Gramps MCP Server

A [Model Context Protocol](https://modelcontextprotocol.io/) server for
[Gramps Web](https://www.grampsweb.org/). It gives an MCP client structured
access to a family tree: search, query, relationships, timelines, ancestors,
descendants, reports, DNA matches, change history, exports, backups, media
processing, and more. The server covers the Gramps Web API broadly, including
79 read/analysis tools and 56 write tools, plus the local review
workflow's 9 read-only tools and 1 write tool (88 read + 57 write = 145
total). Write tools are **disabled by default**.

## Why this server?

| Capability | This server | [cabout-me/gramps-mcp](https://github.com/cabout-me/gramps-mcp) |
|------------|-------------|-------------------------|
| Tools | **79 read + 56 opt-in write = 135**, plus 9 review read + 1 review write = 145 total | 16 documented tools |
| Object types | 10: person, family, event, place, source, citation, note, media, repository, tag | 9 documented types |
| Search and retrieval | Full-text search, local lexical/semantic/hybrid index, paginated lists, native filters, structured queries for every object type | Search, GQL, person/family detail |
| Analysis | Relationship paths, ancestors, descendants, common ancestors, consolidated timelines, event spans, living estimates, DNA/Y-DNA, facts, reports, verification, exports, media metadata | Ancestors, descendants, recent changes |
| Writes | Create/update all 10 types, guided workflows, merge, bulk edit/delete, bookmarks, custom filters, imports, backups, media processing, tree administration; **off by default** | Create/update for 9 types |
| Safety | Read-only default, explicit write gate, delete/undo confirmation, media-root confinement, output limits | JWT auth, environment config, Pydantic validation |
| Transports | stdio, streamable HTTP, SSE | stdio, streamable HTTP |
| Deployment | pip/venv, uv, Docker, Docker Compose | Docker, Docker Compose, uv |

The other project is a good implementation; this comparison is about feature
coverage, not a criticism of its quality.

## Quick start

### Prerequisites

- Python 3.11+ with `venv` and `pip` (or [uv](https://docs.astral.sh/uv/))
- A Gramps Web URL and a user with read access
- For writes, a separate Gramps Web user with an editor/owner role

### 1. Install

```bash
git clone https://github.com/brent-holden/gramps-mcp.git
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

Both gates must be enabled for those tools. To reduce tool overload, select
only the categories a client needs:

```dotenv
# all (default), core, research, media, writes, review, admin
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
    enabled: true
    timeout: 30
```

Verify with `hermes mcp test gramps`; Hermes should report **88 tools** with
the read-only default.

### Reusable prompt for Claude or ChatGPT

Give this prompt to an AI assistant that can edit files and run commands:

```text
Configure the Gramps MCP server for my MCP client.

Repository: https://github.com/brent-holden/gramps-mcp

1. Clone the repository and install it with Python 3.11+ (no uv required):
   git clone https://github.com/brent-holden/gramps-mcp.git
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

### Read and analysis tools (always available)

| Tool | Purpose |
|------|---------|
| `gramps_search` | Full-text search across people, families, events, places, sources, and more |
| `gramps_list` | Paginated listing of one object type, with optional Gramps ID filtering |
| `gramps_get` | Fetch one object by its opaque handle, with optional backlinks |
| `gramps_get_relationship` | Find direct or all relationships between two people |
| `gramps_get_relationship_paths` | Find chains of family links between two people |
| `gramps_get_person_timeline` | Get a person's timeline plus 1–5 generations of relatives |
| `gramps_get_family_timeline` | Get a combined timeline for a family |
| `gramps_get_event_span` | Get elapsed time between two events, optionally as an age |
| `gramps_get_ancestors` | List ancestors as structured JSON |
| `gramps_get_descendants` | List descendants as structured JSON |
| `gramps_get_common_ancestors` | Find people sharing an ancestor with a person |
| `gramps_query` | Run Gramps' structured query language against any object type |
| `gramps_query_people` | Person-specific structured query, kept for convenience |
| `gramps_filter` | Filter any object type with Gramps' native filter-rule JSON |
| `gramps_get_recent_changes` | List recent transactions |
| `gramps_get_object_history` | List the transaction history of one object |
| `gramps_get_tree_stats` | Get object counts and version information |
| `gramps_get_types` | List default and custom Gramps type vocabularies |
| `gramps_list_reports` | List available reports and their options |
| `gramps_generate_report` | Generate a report as text or base64-encoded binary |
| `gramps_get_dna_matches` | Get DNA matches and segments for a person |
| `gramps_get_living` | Estimate living status, optionally with date ranges |
| `gramps_get_person_ydna` | Get Y-DNA clade information for a person |
| `gramps_get_people_timeline` | Get a consolidated timeline for many people |
| `gramps_get_families_timeline` | Get a consolidated timeline for many families |
| `gramps_get_place_coordinates` | Get names and coordinates for all places |
| `gramps_get_facts` | Get record facts and statistics |
| `gramps_get_person_evidence` | Collect a person's facts with citations and sources |
| `gramps_get_fact_evidence` | Get evidence for one fact or an exact fact key |
| `gramps_find_evidence_conflicts` | Find conflicting dates or places for vital events |
| `gramps_get_research_log` | Read structured research-log notes on an object |
| `gramps_list_research_logs` | Scan notes for research-log entries |
| `gramps_get_proof_summary` | Assemble facts, conflicts, gaps, and research logs |
| `gramps_get_name_formats` | List configured name formats |
| `gramps_get_name_groups` | List surname-to-group mappings |
| `gramps_get_bookmarks` | List bookmarks |
| `gramps_get_custom_filters` | List custom filters and their rules |
| `gramps_get_translations` | List available translations |
| `gramps_translate` | Translate strings into a Gramps locale |
| `gramps_get_holidays` | List holiday calendars |
| `gramps_get_holiday` | Get holiday names for a country and date |
| `gramps_get_date_formats` | List locale date formats |
| `gramps_get_metadata` | Get full database, search, researcher, and server metadata |
| `gramps_get_researcher` | Get researcher information |
| `gramps_get_server_metadata` | Get tree-independent server metadata |
| `gramps_list_tasks` | List background tasks |
| `gramps_get_task` | Get a background task's status and result |
| `gramps_list_trees` | List trees visible to the user |
| `gramps_get_tree` | Get details for one tree |
| `gramps_get_tree_config` | Get a tree's configuration blob |
| `gramps_get_transaction` | Get one transaction with its changes |
| `gramps_get_transaction_users` | List users in the transaction history |
| `gramps_get_report` | Get one report's metadata and options |
| `gramps_list_exporters` | List export formats |
| `gramps_get_exporter` | Get one export format's options |
| `gramps_export_tree` | Export the tree as text or base64 |
| `gramps_download_export` | Download a generated export |
| `gramps_list_importers` | List import formats |
| `gramps_get_importer` | Get one import format's options |
| `gramps_list_backups` | List stored backups |
| `gramps_download_backup` | Download a stored backup |
| `gramps_get_media_file` | Download a media file as text or base64 |
| `gramps_get_media_faces` | Get detected face regions |
| `gramps_get_media_thumbnail` | Get a media thumbnail |
| `gramps_get_media_cropped` | Get a cropped media image |
| `gramps_get_media_tile` | Get a map tile for georeferenced media |
| `gramps_download_media_archive` | Download a generated media ZIP |
| `gramps_parse_dna_match` | Parse a raw DNA match string |
| `gramps_verify_tree` | Run Gramps' data verification checks |
| `gramps_find_duplicate_people` | Find possible duplicate people with evidence scores |
| `gramps_find_uncited_records` | List records that have no citations |
| `gramps_find_broken_media` | List media records whose files are missing |
| `gramps_wait_for_task` | Wait for a background task to finish |
| `gramps_get_data_quality_report` | Run verification and return parsed findings |
| `gramps_check_undo_transaction` | Check whether a transaction can be undone cleanly |
| `gramps_get_capabilities` | Report server version, toolsets, and write/admin gates |
| `gramps_list_proposals` | List local change proposals and review-queue counts |
| `gramps_get_proposal` | Inspect a proposal, its preview, comments, and history |
| `gramps_get_change_feed` | Poll Gramps transaction history with a cursor |
| `gramps_propose_create` | Propose a new record without modifying the tree |
| `gramps_propose_update` | Propose an update with an ETag-backed diff preview |
| `gramps_propose_merge` | Propose a merge with both records' ETags captured |
| `gramps_comment_proposal` | Add a local comment to a proposal |
| `gramps_approve_proposal` | Mark a proposal approved for application |
| `gramps_reject_proposal` | Reject a proposal |
| `gramps_semantic_index` | Build or refresh the local lexical/semantic index |
| `gramps_semantic_search` | Search the local index with lexical, semantic, or hybrid ranking |
| `gramps_semantic_index_status` | Report index location, size, counts, freshness, and embeddings |

The `gramps_propose_*`, comment, approve, and reject tools are local workflow
actions: they work with the read-only server but are annotated as writes
because they change local review state, not the Gramps tree.
`gramps_semantic_index` is also a local write: it updates an index file on
the MCP server and never modifies the Gramps tree. Read tools that do not
change local state are annotated read-only and idempotent.

### Write tools (opt-in)

Write tools are registered only when `GRAMPS_MCP_ENABLE_WRITES=true` is set
before the server starts. For each object type there are two tools:

- `gramps_create_<type>` — create a record
- `gramps_update_<type>` — update a record by handle; omitted fields are
  preserved unless `merge=false`

where `<type>` is one of `person`, `family`, `event`, `place`, `source`,
`citation`, `note`, `media`, `repository`, or `tag`.

Additional write tools:

| Tool | Purpose |
|------|---------|
| `gramps_delete_object` | Delete an object; requires `confirm=true` |
| `gramps_upload_media` | Upload a file from `GRAMPS_MCP_MEDIA_ROOT` and create its media record |
| `gramps_undo_transaction` | Undo a transaction; requires `confirm=true` |
| `gramps_merge_objects` | Merge two records; the survivor is `phoenix`, the deleted duplicate is `titanic` |
| `gramps_set_bookmark` | Add or remove a bookmark |
| `gramps_set_name_group` | Map a surname to a canonical name group |
| `gramps_save_custom_filter` | Create or update a custom filter |
| `gramps_delete_custom_filter` | Delete a custom filter; requires `confirm=true` |
| `gramps_update_researcher` | Update the tree's researcher information |
| `gramps_reindex_search` | Trigger a full or incremental search reindex |
| `gramps_upload_media_file` | Replace or restore a media record's file |
| `gramps_ocr_media` | Run OCR on a media file |
| `gramps_create_media_archive` | Create a ZIP archive of media files |
| `gramps_upload_media_archive_zip` | Import a ZIP of media files |
| `gramps_import_file` | Import a file, with `dry_run=true` by default |
| `gramps_restore_file` | Replace tree contents from a file, with `dry_run=true` by default |
| `gramps_create_backup` | Create a stored backup |
| `gramps_delete_backup` | Delete a stored backup; requires `confirm=true` |
| `gramps_restore_backup` | Restore a stored backup, with `dry_run=true` by default |
| `gramps_restore_uploaded_backup` | Restore an uploaded backup, with `dry_run=true` by default |
| `gramps_create_objects` | Create up to 100 objects in one transaction |
| `gramps_delete_objects_by_handle` | Delete specific objects in bulk |
| `gramps_edit_objects_by_handle` | Add/remove tags or set privacy on many objects |
| `gramps_create_tree` | Create a tree in multi-tree setups |
| `gramps_update_tree` | Update a tree's name or quotas |
| `gramps_set_tree_enabled` | Enable or disable a tree |
| `gramps_repair_tree` | Run Gramps' database check and repair |
| `gramps_migrate_tree` | Upgrade a tree's database schema |
| `gramps_set_tree_config` | Replace a tree's configuration blob |
| `gramps_create_person_with_birth_death` | Create a person and optional birth/death events |
| `gramps_add_event_to_person` | Create an event and attach it to a person |
| `gramps_link_family` | Create a family from parent and child handles |
| `gramps_create_source_and_citation` | Create a source and citation, optionally attached |
| `gramps_attach_note` | Create a note and attach it to any object |
| `gramps_attach_media` | Attach existing media to any object |
| `gramps_add_research_log_entry` | Create a structured research-log note and attach it |
| `gramps_apply_proposal` | Apply an approved proposal; requires write access and confirmation |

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
  redacted.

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
  calling the merge endpoint.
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

**Honest limitation:** this is a local, single-host workflow, not a
multi-user authorization system. Actor names are labels, not authenticated
identities. Anyone who can call a write-enabled server can apply proposals or
use the direct write tools. Approval is a workflow marker, not a security
boundary.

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
localhost, or set `GRAMPS_MCP_HTTP_TOKEN` to require a bearer token:

```bash
export GRAMPS_MCP_HTTP_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
gramps-mcp --transport streamable-http --host 127.0.0.1 --port 8000
```

Clients must then send `Authorization: Bearer <token>`. For internet-facing
 deployments, use an authenticating reverse proxy as well.

### Docker Compose

```bash
cp .env.example .env
${EDITOR:-nano} .env
docker compose up -d --build
```

The compose file binds the HTTP endpoint to `127.0.0.1:8000` and mounts
`./media` read-only for optional media uploads. With Podman, use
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

## Distribution

- **PyPI:** the release workflow builds and publishes with trusted publishing.
  After the first release, `pip install gramps-web-mcp` or
  `uvx --from gramps-web-mcp gramps-mcp` will be the shortest install path.
  The distribution name is `gramps-web-mcp`; the command remains `gramps-mcp`.
- **Container:** the release workflow publishes
  `ghcr.io/brent-holden/gramps-mcp`.
- **Claude Desktop bundle:** `./scripts/build-mcpb.sh` creates a `.mcpb` using
  the UV runtime. The release workflow attaches it to GitHub releases.
- **Diagnostics:** run `gramps-mcp-doctor` to check configuration,
  connectivity, API version, toolsets, and enabled gates.
- **Release process:** see [RELEASING.md](RELEASING.md) for versioning,
  checks, and the one-time PyPI trusted-publisher setup.

## Security model

- **Read-only default:** write tools are not registered unless explicitly
  enabled. The server never exposes arbitrary URL fetching or shell commands.
- **Transport:** stdio is appropriate for a single-user local server. HTTP
  binds to localhost by default. Set `GRAMPS_MCP_HTTP_TOKEN` to require a
  bearer token; use a reverse proxy for internet-facing deployments.
- **Toolsets and admin gate:** `GRAMPS_MCP_TOOLSETS` limits exposed
  categories. Administrative writes also require `GRAMPS_MCP_ENABLE_ADMIN`.
- **Write integrity:** common fields are validated locally, updates use
  ETag/`If-Match` to prevent lost updates, and dry-run diffs are available.
- **Audit:** `GRAMPS_MCP_AUDIT_LOG` records redacted write events.
- **Credentials:** read from the environment or a mode-0600 env file; never
  embedded in the MCP client configuration.
- **Least privilege:** use a read-only Gramps user for normal use and a
  separate editor/owner only when writes are required.
- **Explicit destructive actions:** delete and undo require `confirm=true`.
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
  transaction replay and namespace-wide deletion are not exposed.

## Development

```bash
.venv/bin/python -m pip install -e '.[dev]'
.venv/bin/python -m pytest -q
```

The suite covers token login/refresh, 429 backoff, pagination, actionable API
errors, deterministic tool registration, write/admin gating, toolsets,
validation, ETag concurrency, dry-run diffs, audit redaction, concise output,
download directories, resources/prompts, quality tools, interactive
confirmation, and API contract coverage against a bundled OpenAPI 3.27.2
spec. Tests that need a Gramps instance are skipped when no credentials are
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

To run the opt-in live regression suite against an existing instance:

```bash
GRAMPS_MCP_LIVE_TESTS=1 .venv/bin/python -m pytest tests/test_live_regression.py -q
# Include the write round-trip test only with a writable Gramps user:
GRAMPS_MCP_LIVE_TESTS=1 GRAMPS_MCP_LIVE_WRITE_TESTS=1 \
  .venv/bin/python -m pytest tests/test_live_regression.py -q
```

Current status: **57 tests passing, 8 live tests skipped by default**, plus
live read and write sweeps against Gramps Web 3.27.2 and a seeded disposable
integration stack.

## Example prompts

- “Find everyone named Smith born in Ohio.”
- “Show me the relationship between these two people.”
- “List this person's ancestors and descendants as structured data.”
- “Generate an Ahnentafel report for this person.”
- “What changed in the tree this week?”
- “Find sources mentioning naturalization.”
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
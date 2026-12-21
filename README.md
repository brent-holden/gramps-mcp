# Gramps MCP Server

A [Model Context Protocol](https://modelcontextprotocol.io/) server for
[Gramps Web](https://www.grampsweb.org/). It gives an MCP client structured
access to a family tree: search, query, relationships, timelines, ancestors,
descendants, reports, DNA matches, and change history. Write tools are
available for every Gramps object type but are **disabled by default**.

## Why this server?

| Capability | This server | [cabout-me/gramps-mcp](https://github.com/cabout-me/gramps-mcp) |
|------------|-------------|-------------------------|
| Tools | **22 read + 23 opt-in write = 45** | 16 documented tools |
| Object types | 10: person, family, event, place, source, citation, note, media, repository, tag | 9 documented types |
| Search and retrieval | Full-text search, paginated lists, native filters, structured queries for every object type | Search, GQL, person/family detail |
| Analysis | Relationship paths, ancestors, descendants, common ancestors, person/family timelines, event spans, living estimates, DNA matches, report generation | Ancestors, descendants, recent changes |
| Writes | Create/update all 10 types, delete, media upload, transaction undo; **off by default** | Create/update for 9 types |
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

Verify with `hermes mcp test gramps`; Hermes should report **22 tools** with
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

All read tools are annotated read-only and idempotent.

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

The HTTP server has no MCP-level authentication. Keep it on localhost, or put
it behind an authenticating reverse proxy before exposing it to a network.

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

## Security model

- **Read-only default:** write tools are not registered unless explicitly
  enabled. The server never exposes arbitrary URL fetching or shell commands.
- **Transport:** stdio is appropriate for a single-user local server. HTTP
  binds to localhost by default and has no built-in authentication.
- **Credentials:** read from the environment or a mode-0600 env file; never
  embedded in the MCP client configuration.
- **Least privilege:** use a read-only Gramps user for normal use and a
  separate editor/owner only when writes are required.
- **Explicit destructive actions:** delete and undo require `confirm=true`.
- **Input validation:** handles, object types, sort keys, profile names,
  query limits, and pagination values are constrained before any API request.
- **Media safety:** uploads are confined to `GRAMPS_MCP_MEDIA_ROOT` and a
  configurable size limit.
- **Output limits:** list/search tools are paginated (maximum 100 items per
  page) and reports are capped at 5 MiB.
- **Rate limiting:** outbound API calls are throttled and back off on HTTP 429.
- **Errors:** API failures become MCP tool errors with actionable messages;
  stack traces and credentials are not returned to the model.

## Development

```bash
.venv/bin/python -m pip install -e '.[dev]'
.venv/bin/python -m pytest -q
```

The suite covers token login/refresh, 429 backoff, pagination, actionable API
errors, deterministic tool registration, write gating, create/update/delete
payloads, ancestor filters, report generation, media-root confinement, live
search/get calls, and invalid-input/unknown-tool errors. Tests that need a
Gramps instance are skipped when no credentials are configured.

Current status: **17 tests passing**, plus live read and write sweeps against
Gramps Web 3.27.2.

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
# Gramps MCP Server

A read-only [Model Context Protocol](https://modelcontextprotocol.io/) server
for [Gramps Web](https://www.grampsweb.org/). It lets an MCP client search and
inspect a family tree through the Gramps Web REST API.

## Quick start

### Prerequisites

- Python 3.11+ with `venv` and `pip` (or [uv](https://docs.astral.sh/uv/))
- A Gramps Web URL and a user with read access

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
- Linux (standard): `~/.config/Claude/claude_desktop_config.json`
- Linux (Flatpak): `~/.var/app/com.anthropic.ClaudeDesktop/config/Claude/claude_desktop_config.json`

For the Flatpak app, the server must be launchable inside the sandbox. If the
repository and virtualenv live on the host, use `flatpak-spawn --host`:

```json
{
  "mcpServers": {
    "gramps": {
      "command": "flatpak-spawn",
      "args": [
        "--host",
        "/absolute/path/to/gramps-mcp/.venv/bin/gramps-mcp"
      ],
      "env": {
        "GRAMPS_MCP_CONFIG": "/absolute/path/to/gramps.env"
      }
    }
  }
}
```

Fully quit and restart Claude Desktop after saving. If Claude Desktop runs on a
different machine, the command and env-file paths must exist on that machine.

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
     Use the Flatpak config path and flatpak-spawn --host form if Claude
     Desktop is installed as a Flatpak.

4. Verify the server connects, then list the available gramps_* tools. The
   object_type/type values are singular: person, family, event, place, source,
   citation, note, media, repository, tag.
```

## Tools

| Tool | Purpose |
|------|---------|
| `gramps_search` | Full-text search across people, families, events, places, sources, and more |
| `gramps_list` | Paginated listing of one object type, with optional Gramps ID filtering |
| `gramps_get` | Fetch one object by its opaque handle |
| `gramps_get_relationship` | Find direct or all relationships between two people |
| `gramps_get_person_timeline` | Get a person's timeline, optionally including relatives |
| `gramps_query_people` | Run Gramps' structured query language for advanced filtering |
| `gramps_get_tree_stats` | Get object counts and version information |

All tools are annotated read-only and idempotent. The server never exposes
arbitrary URL fetching, shell commands, or write endpoints.

`gramps_list` and `gramps_get` take an `object_type`, and `gramps_search` takes
optional `types`. Use the **singular** values `person`, `family`, `event`,
`place`, `source`, `citation`, `note`, `media`, `repository`, and `tag`—not
plural forms like `people` or `families`.

## Security model

- **Transport:** stdio, appropriate for a single-user local MCP server.
- **Credentials:** read from the environment or a mode-0600 env file; they are
  never embedded in the MCP client configuration.
- **Least privilege:** use a Gramps user with read access. The server cannot
  modify the tree.
- **Input validation:** handles, object types, sort keys, profile names, and
  pagination values are constrained before any API request.
- **Output limits:** list and search tools are paginated (maximum 100 items per
  page) and request stripped responses.
- **Rate limiting:** outbound API calls are throttled and back off on HTTP 429.
- **Errors:** API failures become MCP tool errors with actionable messages; stack
  traces and credentials are not returned to the model.

## Development

```bash
.venv/bin/python -m pip install -e '.[dev]'
.venv/bin/python -m pytest -q
```

The suite covers token login, refresh, 429 backoff, pagination, actionable API
errors, deterministic read-only tool registration, live search/get calls, and
invalid-input/unknown-tool errors. Tests that need a Gramps instance are skipped
when no credentials are configured.

Current status: **9 tests passing**, plus a live sweep of every object type and
tool against Gramps Web 3.27.2.

## Example prompts

- “Find everyone named Smith born in Ohio.”
- “Show me the relationship between these two people.”
- “What events are in this person's timeline?”
- “How many people, families, and sources are in the tree?”
- “Search for sources mentioning naturalization.”

## Notes

- Handles are opaque identifiers returned by `gramps_search` and `gramps_list`;
  do not construct them manually.
- `gramps_query_people` uses Gramps' query language. See the API's
  `QueryBodyArgs` schema for `where_expr`, `select`, and `order_by` syntax.
- This server is read-only by design. Write tools should be added separately
  with explicit user confirmation and a credential that has write permissions.
- `GRAMPS_MCP_ENABLE_WRITES` is reserved for future write tools; the current
  server is read-only regardless of its value.
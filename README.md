# Gramps MCP Server

A read-only [Model Context Protocol](https://modelcontextprotocol.io/) server
for [Gramps Web](https://www.grampsweb.org/). It lets an MCP client search and
inspect the family tree through the Gramps Web REST API.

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

## Security model

- **Transport:** stdio, appropriate for a single-user local MCP server.
- **Credentials:** read from the environment or a mode-0600 env file; they are
  never embedded in Claude's MCP configuration.
- **Least privilege:** the provided setup creates a `claude-mcp` user with the
  `member` role (read access, including private records). It cannot modify the
  tree.
- **Input validation:** handles, object types, sort keys, profile names, and
  pagination values are constrained before any API request.
- **Output limits:** list and search tools are paginated (maximum 100 items per
  page) and request stripped responses.
- **Rate limiting:** outbound API calls are throttled to avoid overwhelming
  Gramps Web.
- **Errors:** API failures become MCP tool errors with actionable messages; stack
  traces and credentials are not returned to the model.

## Configuration

The server reads `~/.config/gramps-mcp/gramps.env` by default. Override the path
with `GRAMPS_MCP_CONFIG`.

```dotenv
GRAMPS_API_URL=http://localhost:5001
GRAMPS_USERNAME=claude-mcp
GRAMPS_PASSWORD=<generated-password>
GRAMPS_MCP_ENABLE_WRITES=false
```

Environment variables take precedence over the file. Instead of a username and
password, you can set `GRAMPS_ACCESS_TOKEN` or `GRAMPS_REFRESH_TOKEN`.

`GRAMPS_MCP_ENABLE_WRITES` is reserved for future write tools; the current
server is read-only regardless of its value.

## Install

```bash
cd mcp
uv venv --python 3.11 .venv
uv pip install --python .venv/bin/python -e '.[dev]'
```

Run directly:

```bash
.venv/bin/gramps-mcp
```

## Register with Claude Code

```bash
claude mcp add --scope user gramps -- \
  /absolute/path/to/gramps-mcp/.venv/bin/gramps-mcp
```

The server reads `~/.config/gramps-mcp/gramps.env`, so no secret needs to be
passed to `claude mcp add`. Restart Claude Code after registering a new server.

## Development

```bash
cd mcp
.venv/bin/python -m pytest -q
```

The test suite covers:

- token login, refresh, and 429 backoff behavior;
- pagination and actionable API errors;
- deterministic, read-only tool registration;
- live search/get calls against the configured Gramps Web instance;
- invalid-input and unknown-tool errors.

Current status: **8 tests passing**, plus a live sweep of every object type and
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
# Claude Code quickstart

This guide installs Gramps MCP from a source checkout and registers it with
[Claude Code](https://docs.anthropic.com/en/docs/claude-code) over stdio.
The server reads its own mode-`0600` env file, so no Gramps secret is stored in
Claude's MCP configuration.

## Prerequisites

- Python 3.11+ with `venv` and `pip`, or [uv](https://docs.astral.sh/uv/).
- Git and the Claude Code CLI (`claude`).
- A Gramps Web URL and a user with read access. For writes, use a separate
  Gramps Web user with an editor/owner role.

## 1. Install the server

```bash
git clone https://github.com/brent-holden/gramps-web-mcp.git
cd gramps-mcp
python3.11 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -e .
```

With uv:

```bash
uv venv --python 3.11 .venv
uv pip install --python .venv/bin/python -e .
```

## 2. Configure credentials

```bash
install -d -m 700 ~/.config/gramps-mcp
${EDITOR:-nano} ~/.config/gramps-mcp/gramps.env
chmod 600 ~/.config/gramps-mcp/gramps.env
```

Minimum contents:

```dotenv
GRAMPS_API_URL=https://gramps.example.com
GRAMPS_USERNAME=your-username
GRAMPS_PASSWORD=your-password
```

Environment variables take precedence over this file. You can use
`GRAMPS_ACCESS_TOKEN` or `GRAMPS_REFRESH_TOKEN` instead of a username and
password. Leave writes disabled for the first connection.

## 3. Register with Claude Code

From the checkout directory:

```bash
claude mcp add --scope user gramps -- "$PWD/.venv/bin/gramps-mcp"
```

Then verify from a trusted directory such as your home directory:

```bash
cd ~
claude mcp get gramps
```

Restart Claude Code after registering the server. If you run the verification
from an untrusted project folder, Claude Code may report
`Not checked (folder not trusted)` instead of connecting.

`CLAUDECODE=1` automatically selects the 78-tool `claude-code` profile. To pin
a different surface, set `GRAMPS_MCP_CLIENT_PROFILE` or
`GRAMPS_MCP_TOOLSETS` in the env file; see
[client profiles](../client-profiles.md).

## 4. Verify

1. Run `claude mcp get gramps` and confirm the server is connected.
2. In Claude Code, ask: “Use the Gramps tools to show my tree's object
   counts.” The assistant should call `gramps_get_facts` or
   `gramps_get_tree_stats`.
3. Run `gramps-mcp-doctor` from the checkout to check configuration,
   connectivity, API version, toolsets, and gates:

   ```bash
   .venv/bin/gramps-mcp-doctor
   ```

## Optional: enable writes

Only with a Gramps Web user that may edit:

```dotenv
GRAMPS_MCP_ENABLE_WRITES=true
```

Administrative imports, restores, backups, and tree repair have a second
gate, `GRAMPS_MCP_ENABLE_ADMIN=true`. Start with dry runs and read the
[write-safety guide](../write-safety.md) before enabling either gate.

## Next steps

- [Privacy mode](../privacy.md) for `warn`, `redact`, or `strict`
  enforcement.
- [Troubleshooting](../troubleshooting.md) for connection, authentication,
  and tool-count problems.
- [Tool reference](../tool-reference.md) for the complete generated
  catalog.
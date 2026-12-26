# Claude Desktop / MCPB quickstart

Claude Desktop can run Gramps MCP in two ways:

1. **Manual stdio configuration** in `claude_desktop_config.json`.
2. **The `.mcpb` bundle**, which packages the server with the UV runtime and
   presents a first-run configuration form.

Both paths use the same Gramps Web credentials and read-only defaults.

## Prerequisites

- A Gramps Web URL and credentials.
- For manual configuration: Python 3.11+ and a checkout of this repository.
- For MCPB: [uv](https://docs.astral.sh/uv/) and either the `mcpb` CLI or
  Node.js/`npx` to build the bundle. Claude Desktop runs the bundled server
  with `uv run`.

## Option A: manual stdio configuration

Install the server as in the
[Claude Code quickstart](claude-code.md#1-install-the-server), then merge this
into `claude_desktop_config.json`, replacing the paths:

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

Configuration file locations:

- macOS: `~/Library/Application Support/Claude/claude_desktop_config.json`
- Windows: `%APPDATA%\Claude\claude_desktop_config.json`
- Linux: `~/.config/Claude/claude_desktop_config.json`

Fully quit and restart Claude Desktop after saving. If Claude Desktop runs on
a different machine, the command and env-file paths must exist on that
machine.

## Option B: build and install the MCPB bundle

From the repository root:

```bash
./scripts/build-mcpb.sh
```

The script validates `mcpb/manifest.json` and writes
`dist/gramps-mcp-<version>.mcpb`. It uses `mcpb` when available and otherwise
`npx --yes @anthropic-ai/mcpb@2.1.2`.

Install the bundle by opening the `.mcpb` file with Claude Desktop (or your
client's bundle-install flow). The configuration form asks for:

- Gramps Web URL, username/password or access token;
- optional write and admin gates;
- server-wide privacy mode and living-person policy;
- toolsets/client profile;
- review, journal, and data directories;
- optional semantic-search embedding endpoint.

Secrets are stored by the client and passed to the server as environment
variables. On first launch the UV entrypoint creates private `data`, `review`,
`diff`, `journal`, and `temp` directories (POSIX modes `0700`/`0600`). To
inspect or repair them explicitly, run `gramps-mcp-doctor --first-run` from
the bundle environment; its redacted JSON reports paths, writability, uv
availability, and credential-store status without printing secrets.

Release bundles are signed only when the maintainer's signing
secrets are configured; an unsigned bundle is still usable but should be
treated as a local build artifact. Verify a signed bundle on a machine that
trusts the signing certificate:

```bash
npx --yes @anthropic-ai/mcpb@2.1.2 verify dist/gramps-mcp-<version>.mcpb
```

## Configure the env file (manual path)

```bash
install -d -m 700 ~/.config/gramps-mcp
${EDITOR:-nano} ~/.config/gramps-mcp/gramps.env
chmod 600 ~/.config/gramps-mcp/gramps.env
```

```dotenv
GRAMPS_API_URL=https://gramps.example.com
GRAMPS_USERNAME=your-username
GRAMPS_PASSWORD=your-password
```

## Verify

1. Restart Claude Desktop.
2. Open a conversation and ask: “List the Gramps tools you can use.”
3. Confirm read-only tools such as `gramps_search` and `gramps_get` are
   available. Write tools should be absent unless you enabled them.
4. Run `gramps-mcp-doctor` from the checkout or bundle environment to check
   connectivity, API compatibility, and active gates.

## Next steps

- [Client profiles](../client-profiles.md) to choose the exposed surface.
- [Privacy mode](../privacy.md) before sharing data with a hosted model.
- [Write safety and undo](../write-safety.md) before enabling edits.
- [Troubleshooting](../troubleshooting.md) for startup and authentication
  failures.
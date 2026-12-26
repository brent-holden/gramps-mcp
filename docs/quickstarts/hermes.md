# Hermes Agent quickstart

[Hermes Agent](https://github.com/NousResearch/hermes-agent) supports stdio
MCP servers through `mcp_servers` in `config.yaml`. The `hermes` profile
exposes 89 read-only tools by default, including change monitoring and the
natural-language research assistant.

## Prerequisites

- Hermes Agent v1.0.0 or newer.
- Python 3.11+.
- A Gramps Web URL and a read-access user.

## Option A: local install script

From the repository root:

```bash
./hermes/install.sh
```

This installs the server into `~/.local/share/gramps-mcp` and prints a config
snippet. To install elsewhere:

```bash
./hermes/install.sh /path/to/gramps-mcp
```

Set `PYTHON=python3.11` if your default `python3` is older than 3.11.

Create the env file referenced by the snippet:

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

Merge the printed snippet into `~/.hermes/config.yaml`:

```yaml
mcp_servers:
  gramps:
    command: "/home/you/.local/share/gramps-mcp/.venv/bin/gramps-mcp"
    env:
      GRAMPS_MCP_CONFIG: "/home/you/.config/gramps-mcp/gramps.env"
      GRAMPS_MCP_CLIENT_PROFILE: "hermes"
    enabled: true
    timeout: 30
```

If an older installer prints a snippet without
`GRAMPS_MCP_CLIENT_PROFILE: "hermes"`, add it manually.

## Option B: Hermes CLI

```bash
hermes mcp add gramps \
  --command "$HOME/.local/share/gramps-mcp/.venv/bin/gramps-mcp" \
  --env GRAMPS_MCP_CONFIG="$HOME/.config/gramps-mcp/gramps.env"
```

This opens Hermes's tool-selection UI. For headless or declarative setups,
use the YAML form instead.

## Verify

```bash
hermes mcp test gramps
```

You should see `Connected` and **89 tools** with the read-only `hermes`
profile. If you see 24 tools, `GRAMPS_MCP_CLIENT_PROFILE=hermes` is missing
from the server's env block. A running Hermes gateway watches `config.yaml`;
in an active chat session you can also run `/reload mcp`.

## Option C: Hermes in Docker or Nomad

Install the server onto the persistent Hermes data volume. For the Nomad
deployment, run from the repository root:

```bash
./hermes/install-nomad.sh ~/.config/gramps-mcp/gramps.env
```

The script clones/updates the server under `/opt/data/gramps-mcp`, creates a
virtualenv, copies the env file with mode `0600`, and prints the
`mcp_servers` snippet. Add the snippet to the declarative config template
(`secrets/config.yaml` or `profiles/<name>/config.yaml`) rather than the live
`config.yaml`, which a redeploy may overwrite.

Verify from the gateway container:

```bash
nomad alloc exec -task gateway <alloc> su -s /bin/sh hermes -c \
  'HERMES_HOME=/opt/data /opt/hermes/bin/hermes mcp test gramps'
```

See the [Nomad quickstart](nomad.md) for the server job itself.

## Next steps

- [Privacy mode](../privacy.md) and
  [write safety](../write-safety.md).
- [Troubleshooting](../troubleshooting.md) for `Connection closed`,
  authentication errors, and profile/tool-count mismatches.
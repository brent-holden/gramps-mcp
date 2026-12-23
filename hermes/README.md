# Hermes Agent setup

[Hermes Agent](https://github.com/NousResearch/hermes-agent) supports local
stdio MCP servers through `mcp_servers` in `config.yaml`. The Gramps MCP server
works with Hermes v1.0.0 and exposes 79 read/analysis tools plus the local
review workflow by default (88 read-only tools; 145 when writes and
administration are explicitly enabled).

## Option A: local Hermes install

From the root of this repository:

```bash
./hermes/install.sh
```

This installs the server into `~/.local/share/gramps-mcp` and prints a config
snippet. To install elsewhere:

```bash
./hermes/install.sh /path/to/gramps-mcp
```

Set `PYTHON=python3.11` if your default `python3` is older than 3.11.

Merge the printed snippet into `~/.hermes/config.yaml`:

```yaml
mcp_servers:
  gramps:
    command: "/home/you/.local/share/gramps-mcp/.venv/bin/gramps-mcp"
    env:
      GRAMPS_MCP_CONFIG: "/home/you/.config/gramps-mcp/gramps.env"
    enabled: true
    timeout: 30
```

Then verify:

```bash
hermes mcp test gramps
```

You should see `Connected` and **88 tools** with the read-only default.

### CLI alternative

Hermes can also add the server interactively:

```bash
hermes mcp add gramps \
  --command "$HOME/.local/share/gramps-mcp/.venv/bin/gramps-mcp" \
  --env GRAMPS_MCP_CONFIG="$HOME/.config/gramps-mcp/gramps.env"
```

This opens Hermes's tool-selection UI. For headless or declarative setups, use
the YAML form instead.

## Option B: Hermes in Docker or Nomad

Install the server onto the persistent Hermes data volume. For the Nomad
deployment, run this from the repository root:

```bash
./hermes/install-nomad.sh ~/.config/gramps-mcp/gramps.env
```

The script:

- clones/updates the server under `/opt/data/gramps-mcp`;
- creates a virtualenv and installs the package;
- copies the env file to `/opt/data/gramps-mcp/gramps.env` with mode `0600`;
- prints the `mcp_servers` snippet to add to the Hermes job's config template.

Add the snippet under `mcp_servers` in the default profile's config template
(`secrets/config.yaml` in the job). For other profiles, add it to their
`profiles/<name>/config.yaml` template instead.

Then redeploy the Hermes job and verify from the gateway container:

```bash
nomad alloc exec -task gateway <alloc> su -s /bin/sh hermes -c \
  'HERMES_HOME=/opt/data /opt/hermes/bin/hermes mcp test gramps'
```

**Important:** `hermes mcp add` writes to the live `config.yaml`, but a
Nomad/Docker deployment may overwrite that file on restart. Put the
`mcp_servers` block in the declarative config template for a permanent setup.

## Reloading

A running Hermes gateway watches `config.yaml`; new or changed servers connect
automatically. In an active chat session you can also run:

```text
/reload mcp
```

## Troubleshooting

- **`hermes mcp test gramps` shows 88 tools:** the server is working.
- **`Connection closed`:** check that `command` points to the virtualenv's
  `gramps-mcp` executable and that the env file is readable by the Hermes user.
- **Authentication errors:** verify `GRAMPS_API_URL`, `GRAMPS_USERNAME`, and
  `GRAMPS_PASSWORD` in the env file. The server needs a Gramps Web user with
  read access.
- **No tools in a profile:** confirm the `mcp_servers` block is in that profile's
  config, not just the default profile.
- **Startup logs:** check Hermes's `agent.log` for MCP registration failures.
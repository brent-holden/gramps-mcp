# Hermes Agent setup

[Hermes Agent](https://github.com/NousResearch/hermes-agent) supports local
stdio MCP servers through `mcp_servers` in `config.yaml`. The Gramps MCP server
works with Hermes v1.0.0. With `GRAMPS_MCP_CLIENT_PROFILE=hermes` it exposes
89 read-only tools by default, including change monitoring and the
natural-language research assistant, or 160 tools when writes and
administration are explicitly enabled. Without a profile or explicit
toolsets, the server uses the 24-tool essential read-only surface.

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
      GRAMPS_MCP_CLIENT_PROFILE: "hermes"
    enabled: true
    timeout: 30
```

If an older installer prints a snippet without
`GRAMPS_MCP_CLIENT_PROFILE: "hermes"`, add it manually so the profile applies.

Then verify:

```bash
hermes mcp test gramps
```

You should see `Connected` and **89 tools** with the read-only `hermes`
profile.

### CLI alternative

Hermes can also add the server interactively:

```bash
hermes mcp add gramps \
  --command "$HOME/.local/share/gramps-mcp/.venv/bin/gramps-mcp" \
  --env GRAMPS_MCP_CONFIG="$HOME/.config/gramps-mcp/gramps.env"
```

This opens Hermes's tool-selection UI. For headless or declarative setups, use
the YAML form instead.

The `hermes` profile includes the essential and research toolsets plus the
`monitor` toolset for change polling and subscriptions. Subscription
management is local-write only; it never modifies Gramps. Set
`GRAMPS_MCP_MONITOR_POLL_INTERVAL=0` in the env file to disable background
polling, or `GRAMPS_MCP_TOOLSETS` to select an explicit surface (which
replaces the profile). Use `gramps_find_tools` to discover tools outside the
active profile and get exact enable hints.
`gramps_merge_records` and `gramps_apply_proposal` appear only when
`GRAMPS_MCP_ENABLE_WRITES=true`; merges require explicit confirmation and
support dry-run previews, ETag/fingerprint checks, and ordered undo plans.

The `review` toolset also includes GEDCOM/tree diff-and-merge:
`gramps_compare_gedcom` (files under `GRAMPS_MCP_IMPORT_ROOT`),
`gramps_compare_trees` (another named profile), and the session tools for
inspecting, resolving, selecting, discarding, and converting changes to
proposals. These only write local session files (`GRAMPS_MCP_DIFF_DIR`).
`gramps_apply_diff` and `gramps_undo_diff` appear only with
`GRAMPS_MCP_ENABLE_WRITES=true`; applying deletions also needs
`GRAMPS_MCP_DIFF_ALLOW_DELETIONS=true`. See the main README's **GEDCOM and
tree diff/merge** section.

The `hermes` profile also includes the six natural-language
research-assistant tools in the `research` toolset:
`gramps_get_person_briefing`, `gramps_get_family_group_sheet`,
`gramps_get_source_backed_biography`, `gramps_suggest_research_questions`,
`gramps_recommend_next_records`, and `gramps_research_query`. They return
privacy-filtered claims with citation/source handles and deterministic
narratives; the router only invokes tools enabled in the active toolset and
never invokes write, admin, review-apply, or semantic-index tools. See the
main README's **Natural-language research assistant** section and the
`gramps://research-assistant-guide` resource for usage and limitations.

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

- **`hermes mcp test gramps` shows 89 tools:** the `hermes` profile is active.
  If it shows 24, `GRAMPS_MCP_CLIENT_PROFILE=hermes` is missing from the
  server's env block.
- **`Connection closed`:** check that `command` points to the virtualenv's
  `gramps-mcp` executable and that the env file is readable by the Hermes user.
- **Authentication errors:** verify `GRAMPS_API_URL`, `GRAMPS_USERNAME`, and
  `GRAMPS_PASSWORD` in the env file. The server needs a Gramps Web user with
  read access.
- **No tools in a profile:** confirm the `mcp_servers` block is in that profile's
  config, not just the default profile.
- **Startup logs:** check Hermes's `agent.log` for MCP registration failures.
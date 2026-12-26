# Troubleshooting

Start with the built-in diagnostics:

```bash
gramps-mcp-doctor
```

From a source checkout, use `.venv/bin/gramps-mcp-doctor`. The doctor checks
configuration, connectivity, API version, toolsets, and enabled gates without
printing secrets. For a running HTTP server, also check `/health`.

## Installation and startup

### `gramps-mcp: command not found`

The console script is inside the virtualenv or package-manager prefix:

- source checkout: `/path/to/gramps-mcp/.venv/bin/gramps-mcp`;
- Homebrew: `$(brew --prefix)/bin/gramps-mcp`;
- Nix profile: `~/.nix-profile/bin/gramps-mcp`;
- MCPB: the bundle uses `uv run --directory <bundle> gramps-mcp`, so `uv` must
  be installed and on `PATH`.

Use the absolute path in the MCP client configuration.

### Claude Code reports `Not checked (folder not trusted)`

Run `claude mcp get gramps` from a trusted directory such as your home
directory, then restart Claude Code. This is a client trust check, not a
server failure.

### Claude Desktop shows no Gramps tools

1. Fully quit and restart Claude Desktop after editing
   `claude_desktop_config.json`.
2. Confirm the `command` path exists on the machine running Claude Desktop.
3. Confirm `GRAMPS_MCP_CONFIG` points to a readable env file.
4. Check the Claude Desktop MCP logs for Python tracebacks or `uv` errors.
5. Run the same command manually; it should start a stdio server and wait for
   input rather than exit immediately.

### Hermes reports `Connection closed`

- Check that `command` points to the virtualenv's `gramps-mcp` executable.
- Check that the env file is readable by the Hermes user.
- Confirm the `mcp_servers` block is in the active profile's config, not only
  the default profile.
- Inspect Hermes's `agent.log` for MCP registration failures.

## Configuration and authentication

### HTTP 401/403 from Gramps Web

- Verify `GRAMPS_API_URL`, `GRAMPS_USERNAME`, and `GRAMPS_PASSWORD` in the
  env file. The URL is the Gramps Web base URL; do not append `/api`.
- Confirm the user can log in to the Gramps Web UI and has read access to the
  tree.
- If using `GRAMPS_ACCESS_TOKEN` or `GRAMPS_REFRESH_TOKEN`, confirm the token
  is still valid. Environment variables override the env file.
- Check for a proxy or SSO layer that requires additional authentication.

### The wrong env file is used

`GRAMPS_MCP_CONFIG` overrides the default
`~/.config/gramps-mcp/gramps.env`. Environment variables override both. The
doctor output identifies the active configuration path without revealing
secrets.

### Permission warnings for the env file

The server expects a mode-`0600` env file in a mode-`0700` directory:

```bash
chmod 700 ~/.config/gramps-mcp
chmod 600 ~/.config/gramps-mcp/gramps.env
```

On Windows, use a user-only ACL. Profile files and credential key files have
the same requirement.

## Tool surface

### Only 24 tools appear

The `generic` profile is active. This is expected when neither
`GRAMPS_MCP_TOOLSETS` nor `GRAMPS_MCP_CLIENT_PROFILE` is set.

- Claude Code normally auto-selects `claude-code` (78 tools) via
  `CLAUDECODE=1`.
- Hermes needs `GRAMPS_MCP_CLIENT_PROFILE=hermes` for its 89-tool read-only
  surface.
- Set `GRAMPS_MCP_TOOLSETS=all` or `GRAMPS_MCP_CLIENT_PROFILE=legacy` to
  restore the full pre-essential surface.

See [client profiles](client-profiles.md) for the exact matrix.

### Write tools are missing

Write tools are registered only when `GRAMPS_MCP_ENABLE_WRITES=true`. Admin
tools additionally require `GRAMPS_MCP_ENABLE_ADMIN=true`. Restart the server
after changing either gate. The Gramps Web user must also have edit/admin
rights; the local gate does not grant server-side permissions.

### A tool is denied or returns `complete: false`

The server-wide privacy mode may be filtering the result:

- `warn` returns data unchanged with warnings.
- `redact` omits private/living data and marks partial results.
- `strict` fails closed for unknown living status and unverifiable output.

Check `gramps_get_capabilities` for the active mode and per-tool overrides.
See [privacy mode](privacy.md).

## Transport and HTTP

### `/health` fails

- Confirm the process is running and listening on the expected host/port.
- For Docker Compose, the default is `127.0.0.1:8000`.
- For Nomad, the default host port is 8000 and the job registers
  `gramps-mcp.service.consul`.
- Check container/allocation logs for startup validation errors, especially
  privacy, identity, and abuse-control settings.

### HTTP 401 from the MCP endpoint

`GRAMPS_MCP_HTTP_TOKEN` requires `Authorization: Bearer <token>` on MCP
requests. `/health` remains a health endpoint. For internet-facing
deployments, use a TLS reverse proxy and the authentication design in the
[security overview](security/index.md).

### Docker cannot write the journal or downloads

The image runs as UID/GID 10001. Named volumes created by Compose are
initialized correctly; bind mounts must be writable by that UID/GID. On
SELinux systems, add the appropriate volume label or use named volumes.

## Writes and recovery

### A write reports a conflict

The object changed after it was read. Fetch the current object, review the
new ETag/fingerprint, and retry. Do not force an update unless you intend to
overwrite the concurrent change.

### A batch is `partial` or `needs_reconciliation`

Do not blindly retry. Inspect it:

```text
gramps_list_write_batches(status="needs_reconciliation")
gramps_get_write_batch(batch_id="wb_...")
gramps_check_write_batch(batch_id="wb_...")
gramps_recover_write_batch(batch_id="wb_...", action="reconcile")
```

See [write safety and undo](write-safety.md).

## Documentation build

### `mkdocs: command not found` or an import error

Install the docs extra in the environment that runs the build:

```bash
python -m pip install -e '.[dev,docs]'
```

`./scripts/check-docs.sh` treats a missing MkDocs dependency as a failure.
It does not skip the build.

### Strict build reports warnings

MkDocs warnings are errors in the docs verification lane. Common causes are
a page missing from `mkdocs.yml` navigation, a broken relative link, or an
anchor that no longer matches a heading. Fix the source or navigation; do
not suppress the warning.

## Still stuck?

Open an issue with the doctor output (redacted), the client and transport,
the server version, and the relevant log excerpt. Never include passwords,
tokens, private keys, or identifiable living-person data.
# Docker quickstart

Gramps MCP ships a `Dockerfile` and a Compose file. The container runs the
streamable HTTP transport by default and exposes `/health` and `/mcp` on port
8000. A stdio container is also supported.

## Prerequisites

- Docker with Compose, or Podman (`podman compose` / `podman build`).
- A Gramps Web URL reachable from the container.
- A read-access Gramps Web user. For writes, an editor/owner user.

## Option A: Docker Compose (streamable HTTP)

From the repository root:

```bash
install -m 600 .env.example .env
${EDITOR:-nano} .env
docker compose up -d --build
```

At minimum set:

```dotenv
GRAMPS_API_URL=https://gramps.example.com
GRAMPS_USERNAME=your-username
GRAMPS_PASSWORD=your-password
```

The compose file:

- binds the HTTP endpoint to `127.0.0.1:8000`;
- mounts `./media` read-only for optional media uploads;
- persists the write journal on the `gramps-mcp-data` volume at
  `/data/journal`.

Verify:

```bash
curl -fsS http://127.0.0.1:8000/health
```

Register the HTTP endpoint with an MCP client. For Claude Code:

```bash
claude mcp add --transport http gramps http://127.0.0.1:8000/mcp
```

For a non-local deployment, set a long random
`GRAMPS_MCP_HTTP_TOKEN` in `.env` and send
`Authorization: Bearer <token>`. Put TLS and authentication in front of the
service; do not expose an unauthenticated port to the internet.

## Option B: stdio container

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

For an MCP client, use the `docker run` command as the stdio command. Keep
`--env-file` pointed at a mode-`0600` file and never bake credentials into an
image.

## Configuration notes

- `GRAMPS_MCP_CONFIG=/config/gramps.env` is the image default. Compose uses
  `.env` for the container environment instead.
- The container runs as UID/GID 10001. Mounted config/journal directories
  must be writable by that user.
- `GRAMPS_MCP_DOWNLOAD_DIR`, `GRAMPS_MCP_AUDIT_LOG`, and
  `GRAMPS_MCP_JOURNAL_DIR` can be pointed at persistent volumes. The journal
  contains full before/after snapshots; protect it as sensitive
  genealogical data.
- With Podman, use `podman compose` or
  `podman build --format docker`.

## Verify

1. `curl -fsS http://127.0.0.1:8000/health` returns success.
2. The MCP client lists Gramps tools.
3. `docker compose logs` shows no authentication or privacy-startup errors.

## Next steps

- [Nomad quickstart](nomad.md) for a scheduled deployment.
- [Operations](../operations.md) for telemetry, audit access, and dashboards.
- [Disaster recovery](../disaster-recovery.md) for backup/restore guidance.
- [Troubleshooting](../troubleshooting.md) for container-specific failures.
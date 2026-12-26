# Nomad deployment

This directory contains a **Nomad job template**, matching the sibling
repositories' deployment convention. It is not a Nomad Pack and does not
require a pack registry.

The job runs the GHCR image with Podman, host networking, a static HTTP port,
Consul service registration, and a node-local host volume for audit logs,
downloads, and the unified write journal. Secrets are rendered from a Nomad
variable directly into the server task environment; no credentials are written
to the host volume.

## Prerequisites

- A Nomad client with the Podman driver and a `mkdir` host-volume plugin.
- Consul available to the clients for service registration and the default
  `grampsweb.service.consul` API address.
- A Gramps Web instance reachable from the Nomad client.
- A GHCR image tag for the release you intend to run. The checked-in defaults
  use `0.7.0`; reconcile the image tag with `pyproject.toml` at release time.
- A Nomad variable named `nomad/jobs/gramps-mcp` containing the Gramps
  credentials and MCP HTTP token.

## 1. Create the host volume

The volume is node-specific, so create it on the node that will run the job.
Copy the example, replace `node_id` with the Nomad **node ID** (not the
hostname), and create it:

```bash
cp deploy/nomad/gramps-mcp-config.volume.hcl.example /tmp/gramps-mcp-config.volume.hcl
$EDITOR /tmp/gramps-mcp-config.volume.hcl
nomad volume create /tmp/gramps-mcp-config.volume.hcl
```

The `name` must match the job's `config_volume` variable
(`gramps-mcp-config` by default). The job's `node_name` variable is a hostname
constraint; set it to the node's `attr.unique.hostname` so the allocation lands
on the node that owns the volume. An empty `node_name` matches any node and is
only safe when the volume exists on every eligible node.

## 2. Create the Nomad variable

Create `nomad/jobs/gramps-mcp` with **all** of these keys. Use empty strings
for unused credential modes:

```bash
nomad var put nomad/jobs/gramps-mcp \
  username='YOUR_GRAMPS_USERNAME' \
  password='YOUR_GRAMPS_PASSWORD' \
  access_token='' \
  refresh_token='' \
  http_token='REPLACE_WITH_A_LONG_RANDOM_TOKEN'
```

Notes:

- `username`/`password` and `access_token`/`refresh_token` are alternative
  credential modes. Unused keys must still exist because the job template
  renders every key.
- `http_token` becomes `GRAMPS_MCP_HTTP_TOKEN`. An empty value disables MCP
  HTTP authentication, which is unsafe with host networking.
- `nomad var put` replaces the entire variable. Include every key on each
  update.
- Avoid `if`/`ne` tests on individual `nomadVar` values in templates; sibling
  deployments found they are struct-like values and do not behave as plain
  strings in those comparisons.
- The rendered template lives in the task's secrets directory and is parsed
  into the server environment. It is not stored on the host volume. Values are
  JSON-quoted before dotenv parsing so whitespace, `#`, quotes, backslashes,
  and newlines cannot truncate or inject entries.
- Treat the Nomad variable and host volume as secret material. Encrypt backups
  of both.

## 3. Configure job variables

Copy the non-secret variables example and edit it:

```bash
cp deploy/nomad/gramps-mcp.vars.hcl.example /tmp/gramps-mcp.vars.hcl
$EDITOR /tmp/gramps-mcp.vars.hcl
```

Important values:

| Variable | Default | Purpose |
|---|---|---|
| `region` | `global` | Nomad region |
| `namespace` | `default` | Nomad namespace |
| `datacenters` | `["dc1"]` | Eligible datacenters |
| `node_name` | `""` | Exact hostname owning the config volume; empty matches any node |
| `http_port` | `8000` | Host port for the MCP HTTP endpoint |
| `image` | `ghcr.io/brent-holden/gramps-web-mcp:0.7.0` | Pinned server image |
| `config_volume` | `gramps-mcp-config` | Host volume for the audit log, downloads, and write journal |
| `api_url` | `http://grampsweb.service.consul:5001` | Gramps Web base URL, without `/api` |
| `toolsets` | `all` | Enabled tool categories |
| `enable_writes` | `false` | Write gate |
| `enable_admin` | `false` | Admin gate; requires writes |
| `log_level` | `INFO` | Server log level |

## 4. Validate and deploy

```bash
nomad job validate -var-file=/tmp/gramps-mcp.vars.hcl deploy/nomad/gramps-mcp.nomad.hcl
nomad job plan -var-file=/tmp/gramps-mcp.vars.hcl deploy/nomad/gramps-mcp.nomad.hcl
nomad job run -var-file=/tmp/gramps-mcp.vars.hcl deploy/nomad/gramps-mcp.nomad.hcl

nomad status gramps-mcp
curl -fsS http://gramps-mcp.service.consul:8000/health
```

The MCP endpoint is `http://<node-or-consul-name>:8000/mcp`.

The prestart task runs as root (the BusyBox image default) only to create
`/config`, `/config/downloads`, and `/config/journal` on the host volume,
owned by UID/GID 10001 with mode 0700. The server task runs as UID/GID 10001.

Secrets are rendered into the server task environment with an `env=true`
template. The template lives in the task's secrets directory, not on the host
volume, and `change_mode = "restart"` restarts the server when the Nomad
variable changes. The audit log (`/config/audit.log`), downloads
(`/config/downloads`), and write journal (`/config/journal`) persist on the
host volume. The journal contains full before/after record snapshots; treat
the volume as sensitive genealogical data.

## 5. Upgrades

1. Update the `image` variable to the new release tag in your var file.
2. Run `nomad job plan` and review the diff.
3. Run `nomad job run`.

The job uses `max_parallel = 1`, health-gated updates, and `auto_revert`.
Changing the Nomad variable re-renders the server environment and restarts the
server task.

## 6. Backup and restore

Back up the host volume, which contains `audit.log`, `downloads/`, and the
`journal/` write-ahead batches and snapshots, and back up the Nomad variable
separately (`nomad var get nomad/jobs/gramps-mcp`). The variable contains
credentials and the journal contains historical record data; encrypt backups
and restrict access. To restore, stop the job, restore the files with UID/GID
10001, re-create the Nomad variable, and run the job again.

## Security notes

- Host networking exposes the MCP HTTP port on the node. Set `http_token` or
  restrict the port with host firewall rules; do not expose it to the internet
  without a TLS reverse proxy.
- The job is read-only unless `enable_writes` is true. `enable_admin` requires
  `enable_writes` and a Gramps user with administrative rights.
- The container runs as UID/GID 10001 and only needs the mounted config
  volume. It does not need access to the Podman socket.
- Treat the Nomad variable and host volume as secret material. The prestart
  task runs as root only to create and chown the volume directories; the
  server task runs as UID/GID 10001.

# Nomad quickstart

`deploy/nomad/` contains a Nomad job template that runs the GHCR image with
the Podman driver, host networking, a static HTTP port, Consul service
registration, and a node-local host volume for audit logs, downloads, and the
write journal. Secrets are rendered from a Nomad variable into the task
environment; they are not written to the host volume.

The authoritative deployment guide is
[deploy/nomad/README.md](https://github.com/brent-holden/gramps-web-mcp/blob/main/deploy/nomad/README.md).
This page is the short path.

## Prerequisites

- A Nomad client with the Podman driver and a `mkdir` host-volume plugin.
- Consul for service registration and the default
  `grampsweb.service.consul` API address.
- A Gramps Web instance reachable from the client.
- A GHCR image tag for the release you intend to run. The checked-in default
  is `ghcr.io/brent-holden/gramps-web-mcp:0.7.0`; reconcile it with the release
  you deploy.

## 1. Create the host volume

The volume is node-specific. Copy the example, replace `node_id` with the
Nomad **node ID** (not the hostname), and create it:

```bash
cp deploy/nomad/gramps-mcp-config.volume.hcl.example /tmp/gramps-mcp-config.volume.hcl
$EDITOR /tmp/gramps-mcp-config.volume.hcl
nomad volume create /tmp/gramps-mcp-config.volume.hcl
```

The volume name must match the job's `config_volume` variable. Set the job's
`node_name` to the node's `attr.unique.hostname` so the allocation lands on
the node that owns the volume.

## 2. Create the Nomad variable

Create `nomad/jobs/gramps-mcp` with every key, using empty strings for unused
credential modes:

```bash
nomad var put nomad/jobs/gramps-mcp \
  username='YOUR_GRAMPS_USERNAME' \
  password='YOUR_GRAMPS_PASSWORD' \
  access_token='' \
  refresh_token='' \
  http_token='REPLACE_WITH_A_LONG_RANDOM_TOKEN'
```

`http_token` becomes `GRAMPS_MCP_HTTP_TOKEN`. An empty value disables MCP
HTTP authentication, which is unsafe with host networking. `nomad var put`
replaces the entire variable, so include every key on each update.

## 3. Configure and deploy

```bash
cp deploy/nomad/gramps-mcp.vars.hcl.example /tmp/gramps-mcp.vars.hcl
$EDITOR /tmp/gramps-mcp.vars.hcl

nomad job validate -var-file=/tmp/gramps-mcp.vars.hcl deploy/nomad/gramps-mcp.nomad.hcl
nomad job plan -var-file=/tmp/gramps-mcp.vars.hcl deploy/nomad/gramps-mcp.nomad.hcl
nomad job run -var-file=/tmp/gramps-mcp.vars.hcl deploy/nomad/gramps-mcp.nomad.hcl
nomad status gramps-mcp
```

Important variables include `region`, `namespace`, `datacenters`,
`node_name`, `http_port` (default 8000), `image`, `config_volume`, `api_url`,
`toolsets`, `enable_writes`, `enable_admin`, and `log_level`.

## 4. Verify

```bash
curl -fsS http://gramps-mcp.service.consul:8000/health
```

The MCP endpoint is `http://<node-or-consul-name>:8000/mcp`. Clients must
send the bearer token when `http_token` is set:

```text
Authorization: Bearer <http_token>
```

The prestart task creates `/config`, `/config/downloads`, and
`/config/journal` owned by UID/GID 10001 with mode 0700. The server task runs
as UID/GID 10001. The audit log, downloads, and write journal persist on the
host volume; the journal contains full historical snapshots, so treat the
volume as sensitive genealogical data.

## Upgrades and backup

1. Update the `image` variable and run `nomad job plan` then `nomad job run`.
   The job uses health-gated updates and `auto_revert`.
2. Back up the host volume and the Nomad variable separately
   (`nomad var get nomad/jobs/gramps-mcp`). Encrypt both.
3. To restore, stop the job, restore files with UID/GID 10001, re-create the
   variable, and run the job again.

## Hermes in Nomad

To add Gramps MCP to a Hermes gateway allocation, run
`./hermes/install-nomad.sh` and put the printed `mcp_servers` block in the
declarative Hermes config template. See the
[Hermes quickstart](hermes.md#option-c-hermes-in-docker-or-nomad).

## Security notes

- Host networking exposes the MCP port on the node. Set `http_token` or
  restrict the port with host firewall rules; do not expose it to the
  internet without a TLS reverse proxy.
- The job is read-only unless `enable_writes` is true. `enable_admin`
  requires `enable_writes` and a Gramps user with administrative rights.
- Treat the Nomad variable and host volume as secret material.

## Next steps

- [Operations](../operations.md), [upgrades](../upgrades.md), and
  [disaster recovery](../disaster-recovery.md).
- [Troubleshooting](../troubleshooting.md) for health, authentication, and
  volume-permission failures.
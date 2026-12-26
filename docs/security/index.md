# Security overview

Gramps MCP is designed to be useful to an AI assistant without giving that
assistant ambient authority over a family tree. The controls below are
layered: transport and identity, tool registration, per-call validation,
privacy enforcement, and an auditable write journal.

## Security documents

- [Threat model and security verification](threat-model.md) — assets, trust
  boundaries, STRIDE threats, abuse cases, residual risk, and a
  mitigation-to-test traceability table for stdio, static HTTP,
  introspection, JWT, service, and per-user modes.
- [Identity and tenant design](identity-design.md) — identity modes,
  `(issuer, subject)` keying, tenant isolation, the encrypted per-user
  credential store, client pooling, and store classification.

## Defaults and boundaries

| Area | Default / control |
|---|---|
| Tool surface | Read-only. Writes require `GRAMPS_MCP_ENABLE_WRITES=true`; admin tools also require `GRAMPS_MCP_ENABLE_ADMIN=true`. |
| Transport | stdio for local single-user use. HTTP binds to localhost by default; set `GRAMPS_MCP_HTTP_TOKEN` or use an authenticating reverse proxy. |
| Credentials | Environment, named profile, or mode-`0600` env file. Never embedded in MCP client configuration; excluded from diagnostics. |
| HTTP auth | Static bearer tokens use constant-time comparison. Introspection requires HTTPS off localhost, caches only token digests, and fails closed. JWT/JWKS validation is asymmetric-only. |
| Identity | `local` is single-user. `per-user` keys users by `(issuer, subject)` and tenants by `(Gramps API, tree ID)`, rejects static tokens/stdio, and fails closed without a resolved identity. `service` uses explicit service credentials. |
| Tenant state | Journal, diff, semantic, audit, monitor, and temp state is private per tenant/user. Review collaboration is shared only through the tree-scoped store with SQL role checks. |
| Privacy | Server-wide `off`, `warn`, `redact`, or `strict`; `strict` is recommended for HTTP/multi-client deployments. See [privacy mode](../privacy.md). |
| Writes | Local validation, ETag/`If-Match`, dry-run diffs, destructive confirmation, redacted audit, and a write-ahead journal with undo/recovery. See [write safety](../write-safety.md). |
| Outbound requests | No arbitrary URL fetching or shell commands. Webhook targets are validated against SSRF and webhook secrets are returned once and redacted from logs. |
| Media/imports | `GRAMPS_MCP_MEDIA_ROOT` and `GRAMPS_MCP_IMPORT_ROOT` confine file access. Uploads/downloads have byte limits. |
| Abuse controls | Bounded per-user/IP rate, concurrency, and budget limiters; trusted proxy parsing is explicit. Multi-user modes enable them by default and refuse a zero-limit configuration unless explicitly allowed. |

## Deployment gate

Public deployment is blocked until an independent human security review
artifact exists. Pipeline or agent reviews are not public-deployment
approval. The threat model's
[independent review gate](threat-model.md#14-independent-review-gate)
describes the required artifact, and
[residual risk](threat-model.md#13-residual-risk-and-accepted-limitations)
lists accepted limitations.

Before exposing the server beyond localhost:

1. Choose an identity mode and read the
   [identity design](identity-design.md).
2. Set `GRAMPS_MCP_PRIVACY_MODE=strict` (or a reviewed `redact` policy).
3. Require authenticated transport with TLS, preferably through a reviewed
   reverse proxy.
4. Keep writes disabled unless they are required; use a dedicated Gramps
   user and the write journal.
5. Configure audit logging, backups, and the
   [disaster-recovery](../disaster-recovery.md) procedure.
6. Complete the independent review and record it as described in the threat
   model.

## Reporting a vulnerability

Please report suspected vulnerabilities privately rather than opening a
public issue with exploit details. Use
[GitHub private vulnerability reporting](https://github.com/brent-holden/gramps-web-mcp/security/advisories/new)
when available, or contact the maintainer through the repository. Include
the affected version, configuration mode, reproduction steps, and impact.
Do not include real credentials or private family-tree data in a report.

## Operational security references

- [Operations](../operations.md) — telemetry redaction, audit-log access,
  and inert automation templates.
- [Upgrades and compatibility](../upgrades.md) — schema versions and safe
  upgrade/rollback order.
- [Disaster recovery](../disaster-recovery.md) — what to back up, restore
  order, and the disposable-stack DR drill.
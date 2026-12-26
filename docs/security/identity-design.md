# Identity and tenant design

Status: accepted for the G0 foundation (WS1), with WS3 JWT/JWKS resource-server
validation. This record covers the identity model, claim mapping, store
classification, tree binding, local compatibility, and the recommended
integration identity provider. Later workstreams add the encrypted credential
store (WS4), abuse controls (WS5), tenant-scoped stores and notifications
(WS2), and shared collaboration (WS7).

## Goals

- Keep the default single-user `local` mode exactly as it was in v0.7.0.
- Give each authenticated user separate Gramps credentials, caches, and
  private state when the server runs in multi-user mode.
- Fail closed. A missing subject, missing credentials, an unresolved tree, or
  a request that skipped identity resolution is an error, never a fallback to
  someone else's client or files.

## Identity model

| Concept | Definition | Notes |
|---|---|---|
| Tenant | `TenantId = (normalized Gramps API instance, stable tree ID)` | The tree ID comes from Gramps tree metadata or `GRAMPS_MCP_TREE_ID`, never from a token. |
| User | `UserId = (issuer, subject)` | Both parts must be non-empty strings. |
| Principal | `UserId`, client ID, scopes, auth method, safe claims | Holds no raw token or password. |
| Tenant context | `TenantId`, `Principal`, identity mode, credential version | Request-scoped. |
| Credential | Per-user Gramps username/password or tokens | An attribute of a user, never a tenant key. |

`account_identity()` (a username, or a hash of a Gramps token) is kept only as
a local-mode, legacy attribute for existing semantic-index and monitor
filenames. It does not key tenant paths. Because tenant and user keys contain
no credential material, rotating an MCP bearer token or a Gramps refresh token
changes only the pooled client key, never tenant paths.

API instances are normalized before comparison: lower-case scheme and host,
default ports removed, and no trailing slash.

## Identity modes

Set the mode with `GRAMPS_MCP_IDENTITY_MODE`.

| Mode | Allowed auth / transport | User identity | Gramps credentials | Private stores |
|---|---|---|---|---|
| `local` (default) | stdio, static token, introspection, JWT, or none | `local` (single user) | Environment or profile | v0.7.0 local paths |
| `per-user` | HTTP with JWT, or introspection that returns `sub` | `(issuer, subject)` | Per-user record (WS4) | Tenant + user |
| `service` | Explicitly configured; static, introspection, or JWT | Token `(issuer, subject)` when stable, otherwise `service:<name>` | Configured service credentials only | Tenant + service principal (or tenant + subject) |

### Startup validation

`validate_identity_config()` runs in `build_server()` and again in the server
lifespan. In `per-user` mode, startup fails if:

- the transport is stdio (no user identity);
- HTTP authentication is disabled;
- a static bearer token is configured, alone or in a composite verifier;
- introspection is enabled without `GRAMPS_MCP_HTTP_REQUIRE_SUBJECT=true`;
- no verifier can produce a subject (JWT or subject-enforcing
  introspection).

In `service` mode, startup fails without explicit Gramps service credentials.

Serving builds require an explicit transport for `per-user` mode. The only
accepted values are the exact strings `streamable-http` and `sse`; stdio,
empty, unknown, case-variant, and whitespace-padded values are rejected. An
unknown transport (the module-level compatibility server, or
`build_server()` with neither an argument nor `GRAMPS_MCP_TRANSPORT`) fails
closed just like stdio. `main()` always passes its resolved transport and
forces `serving=True`.
Non-serving consumers use `build_server(serving=False)`; the doctor import
sets `GRAMPS_MCP_NON_SERVING=1` only while importing the module-level
compatibility object, then restores the environment.

### Request-time subject rules

In `per-user` mode, a token is rejected if its auth method is not
introspection or JWT, or if its subject or issuer is missing, empty,
whitespace-only, or not a string. There is no fallback to a shared user,
`static:<client_id>`, or `(issuer, None)`.

In `service` mode, a token with a stable subject keeps that subject as the
audit actor. A token without one (for example a static token) maps to the
configured service principal, which has its own namespace. Service principals
never read or write a per-user user's private stores and are never recorded as
a per-user audit actor.

## Claim mapping

| Source | Mapping |
|---|---|
| `AccessToken.subject`, else claim `sub` | `UserId.subject` |
| claim `iss` | `UserId.issuer` |
| `AccessToken.client_id` | `Principal.client_id` |
| `AccessToken.scopes` | `Principal.scopes` |
| claim `auth_method` (`static`, `introspection`, `jwt`) | `Principal.auth_method` |

The verifiers in `http_auth.py` add `auth_method`. The static verifier sets no
subject. Only an allow-list of non-secret claims (`iss`, `sub`, `aud`, scope
fields, `client_id`, `azp`, `auth_method`, and time claims) is copied into the
principal. The raw bearer token is never copied.

## JWT/JWKS resource-server validation

`JwtTokenVerifier` validates compact JWT access tokens locally:

- OIDC discovery defaults to
  `<issuer>/.well-known/openid-configuration`; an explicit
  `GRAMPS_MCP_HTTP_JWKS_URL` skips discovery. Discovery and JWKS endpoints
  must be HTTPS except on localhost, and discovery's `issuer` must match the
  configured issuer.
- Only asymmetric JWS algorithms are accepted (`RS*`, `PS*`, `ES*`,
  `EdDSA`). `none`, HMAC algorithms, algorithm confusion, missing `kid`, bad
  signatures, and unknown keys are rejected.
- `iss` must match exactly. `aud` may be a string or list and is compared
  with RFC 8707-style URL normalization against
  `GRAMPS_MCP_HTTP_JWT_AUDIENCE` (default: the resource URL).
- `exp`, `nbf`, and `iat` are validated with
  `GRAMPS_MCP_HTTP_CLOCK_SKEW` (default 60 seconds); `exp`, `iss`, `aud`, and
  a non-empty string `sub` are required.
- `scope` (string or list) or `scp` (list or string) maps to
  `AccessToken.scopes`; `sub`, `resource`, and claims are set for WS1, with
  `auth_method="jwt"` overriding any token-supplied value.

The JWKS cache is bounded by `GRAMPS_MCP_HTTP_JWKS_CACHE_TTL` (default 300
seconds). Refreshes are single-flight per verifier, forced refreshes are
limited by `GRAMPS_MCP_HTTP_JWKS_MIN_REFRESH_INTERVAL` (default 30 seconds),
and unknown key IDs are negatively cached for
`GRAMPS_MCP_HTTP_JWKS_NEGATIVE_TTL` (default 30 seconds) so random `kid`
values cannot amplify outbound fetches. Key rotation is picked up on the next
permitted refresh. Discovery/JWKS errors fail closed. Static and
introspection verifiers remain explicit alternatives; composite order is
static, introspection, then JWT.

## Async resolution

`IdentityMiddleware` is an SDK `ServerMiddleware`. In `per-user` and `service`
modes it runs before every request (notifications are not resolved), calls
`await IdentityResolver.resolve()`, stores the result in a request-scoped
`contextvar`, and resets it after dispatch. Any identity failure becomes a
generic `Authentication failed` protocol error. Only the exception type is
logged, never its message, the token, or the subject.

`IdentityResolver.resolve()`:

1. Reads the `AccessToken` from the SDK auth context and applies the subject
   rules above.
2. In `per-user` mode, loads the caller's credential record from the WS4
   `CredentialProvider`, keyed by `(issuer, subject, api_instance)`. A
   missing record fails closed and never uses service credentials. In
   `service` mode, it uses only the configured service credentials.
3. Gets a bootstrap client keyed by `(api_instance, user, credential version)`
   and resolves the stable tree ID through the existing async tree metadata
   path. An explicit `GRAMPS_MCP_TREE_ID` must match the API's tree. Tree IDs
   are cached per user and credential version with a TTL and a bounded size
   (default 1024 entries); expired entries are purged on lookup and insert.
4. Enforces any credential tree binding: a record bound to tree X fails
   against tree Y.
5. Gets or creates the tenant-bound client from the pool, keyed by
   `(tenant, user, credential version)`. When the tree was configured, the
   bootstrap client is promoted into this entry.

## Sync accessor fallback contract

`shared.client(ctx)`, `principal(ctx)`, `tenant(ctx)`, and `tenant_paths(ctx)`
perform no I/O.

- If a resolved context exists, they return its values.
- With no resolved context in `local` mode, they return the lifespan client
  and the exact v0.7.0 local paths. Existing unit fixtures that build
  `lifespan_context={"client": ..., "settings": ...}` take this path, because
  a missing `identity_mode` means local.
- With no resolved context in `per-user` or `service` mode, they raise
  `MissingResolvedContextError`. There is no process-wide client, path, store,
  or bus fallback. Background tasks in these modes must build an explicit
  resolved context for their owner (WS2b), or not run. `tool_errors` maps the
  exception to the generic tool error `Authorization failed`; internal
  wording and identity details are not returned.

The effective mode comes from immutable server lifespan state, never from
tool arguments. In multi-user modes the lifespan does not create the shared
client, journal store, tree identity, or background monitor.

## Client pool

`ClientPool` is bounded (`GRAMPS_MCP_CLIENT_POOL_MAX`, default 32) and evicts
idle clients after `GRAMPS_MCP_CLIENT_POOL_IDLE_TTL` seconds (default 300). An
idle reaper runs as a lifespan task. Eviction (least recently used when full)
and shutdown await `aclose()`. Each pooled client owns its own response
cache, so caches are never shared across users.

`get()` returns a `Checkout` handle that references one exact pool entry and
its client. `release(checkout)` returns that checkout, and
`promote(checkout, target)` moves that checkout's lease. Handles make checkout
identity explicit: overlapping bootstrap generations, or another caller's
retired entry, can never be decremented, retired, or closed on this caller's
behalf. `ResolvedContext.release` closes over the request's checkout, and the
middleware invokes it in a `finally` block.

Eviction, idle reaping, promotion, credential-version invalidation, and
shutdown only close entries with zero active leases. If every resident client
is checked out, a new caller may temporarily exceed `max_clients` rather than
having an active transport closed; idle clients are evicted back to the bound
on release and reaping. `promote()` moves the exact checkout: if the target
already exists, only that checkout's lease transfers; the source entry stays
resident for its other checkouts (or is retired only when it was already
retired). The source client closes when its own last lease is released. A
checkout whose entry was retired by credential-version eviction can still be
promoted; only that named checkout's lease moves.

Token write-back goes through the WS4 async token sink.
`ClientPool.write_back_tokens()` fails closed with `CredentialWriteBackError`
if the sink fails, and evicts the failed client generation. When the sink
returns a higher credential version, all of that user's clients for older
versions are evicted and closed. In-flight requests finish on their existing
client. `CredentialTokenSink` binds the sink to the `(issuer, subject, API
instance)` record used to build the client; it does not construct `Checkout`
handles directly.

## Encrypted credential store

`credentials.py` implements the global store. The default path is
`<data dir>/credentials/credentials.json`, overridable with
`GRAMPS_MCP_CREDENTIAL_STORE`. The key comes from
`GRAMPS_MCP_CREDENTIAL_KEY` (base64 32 bytes) or
`GRAMPS_MCP_CREDENTIAL_KEY_FILE` (POSIX 0600; Windows user-only ACL). On
POSIX the store directory and file must be 0700/0600; reads, writes, and
`check` fail closed on broader modes. On Windows the key file, store
directory, and store file must be owned by the current user and grant access
only to that user, SYSTEM, and Administrators; the effective security
descriptor is verified. Windows `per-user` mode remains a release blocker
until Windows ACL CI coverage passes. Records are keyed by
`(issuer, subject, API instance)`; identity metadata and secret material are
encrypted separately with AES-256-GCM. The secret ciphertext's associated
data is the canonical record key plus schema version, and the metadata
ciphertext is bound to the record id, so neither can be swapped between users
and the file contains no plaintext credentials or subjects.

Mutations use an in-process async lock plus a cross-process `flock`/`msvcrt`
lock around read-modify-write-rename, with fsync and atomic rename. Token
write-back increments `credential_version`; a failed write-back marks the
record unhealthy and evicts the stale client generation. `rotate` uses a key
ring, re-encrypts every record, writes a recoverable backup, and emits only
key ids and record counts. `gramps-mcp-credentials set/delete/list/rotate/
check` never prints secret material.

## Store classification

This table is authoritative for WS2, WS2b, and WS7.

| Store | Scope | Sharing rule |
|---|---|---|
| Response cache | Tenant + user + credential version | Private; one cache per pooled client |
| Write journal and idempotency | Tenant + user | Private |
| Diff sessions | Tenant + user | Private |
| Audit and privacy audit | Tenant + user | Private; tenant admins may query within the tenant only through WS8 authorization |
| Semantic index | Tenant + user | Private; identity from `TenantContext`, not settings |
| Monitor DB and subscriptions | Tenant + user | Private; multi-user background monitoring is opt-in via the WS2b supervisor (`GRAMPS_MCP_MONITOR_SUPERVISOR_ENABLED`), one monitor/store per scope |
| Resource-update notifications | Tenant + user (monitor); tenant + collaboration membership (review, WS7) | Never process-wide in `per-user` or `service` mode |
| Temporary files | Tenant + user | Private |
| Legacy review JSON store | Tenant + user in `local` mode or explicit file backend | Private; never auto-shared |
| Collaboration SQLite | Tenant (tree) | Shared only within the tree, with roles and per-user audit (G2) |
| Credential store | Global, outside tenant roots | Keyed by `(issuer, subject, API instance)` |
| Feedback/learning store | Tenant + user | Private; sharing needs explicit export consent |
| Service-mode state | Tenant + service principal | Never shared with per-user users |

`TenantPaths.for_scope()` lays out private paths as
`<data_dir>/tenants/<api-instance-hash>/<tree-id>/<user-hash>/`. Tree IDs that
are not safe path segments are replaced by a hash, and the user segment is
always a hash, so subjects never appear in paths. `TenantPaths.path()` rejects
traversal and symlink escapes. WS2 routes journal/idempotency, the legacy
review JSON store, diff, semantic, audit, privacy-audit, monitor, download,
and temp stores through these paths via `tenancy.py` factories/caches keyed by
`(identity mode, tenant, user)`; credential version is deliberately excluded,
so token rotation never moves state. Local mode keeps the v0.7.0 paths and
lifespan singletons.

WS7 adds one intentionally shared store. Its path is
`<data_dir>/tenants/<api-instance-hash>/<tree-id>/<tree-scope-hash>/collaboration.sqlite3`,
where the final segment is a domain-separated hash of the tenant rather than
a user. The same `confine_tenant_path` checks therefore apply without giving
any user ownership of the file. `per-user` mode uses it by default; `service`
mode uses it only with `GRAMPS_MCP_COLLABORATION_BACKEND=sqlite`; `local` and
the explicit `file` backend keep the private JSON store. A new database has
no members: `gramps-mcp-collab init` or the one-time bootstrap-owner env var
must create the first owner, and the first caller never auto-escalates.

Resource-update notifications use `notifications.TenantSubscriptionBus`.
Each `subscriptions/listen` stream is tagged with the resolved
`NotificationScope`; `publish_scoped()` delivers only to an exact scope match.
Background publishers must pass an explicit scope. An unscoped publish in
`per-user`/`service` mode is dropped rather than broadcast, and
`gramps://changes/{subscription_id}` reads return "not found"/disabled for
another scope's ID. Without the WS2b opt-in, the multi-user monitor toolset
is rejected at startup. If the supervisor is explicitly enabled but fails to
become healthy, the server keeps running and monitor tools/resources return
an explicit disabled response. With a healthy supervisor, each monitor uses
its owner's pooled client and `ResolvedContext`, and publishes only through
`publish_scoped` to the owner's scope.

## Tree binding

Multi-user resolution requires either `GRAMPS_MCP_TREE_ID` or a successful
async tree lookup. An unresolved or mismatched tree fails closed; no shared
`_unresolved` directory is created. A credential record's optional tree
binding is enforced on every resolution.

## Local compatibility and migration

`local` is the default and the rollback switch. It keeps v0.7.0 paths, the
single lifespan client, and the background monitor. New audit and journal
fields are optional (schema-additive), so legacy readers ignore them.

Moving legacy local data into a tenant is never automatic. WS2 adds a
dry-run-first migration that needs an explicit owner and tree. Imported data
stays private to that owner, and sharing into the collaboration store (WS7)
needs explicit consent. The helper copies (never moves) files, writes a
backup archive, and verifies SHA-256 integrity. Semantic and monitor sources
are matched by their stored tree identity (including default derived
filenames) and copied to the tenant's fixed runtime paths; semantic
`account_id`/`source_api_url` metadata and journal `tree` identity are
rebound/re-sealed for the owner, and the report verifies the migrated stores
through the tenant runtime before reporting success:

```
python -m gramps_mcp.migration --owner local --tree TREE_ID
python -m gramps_mcp.migration --owner local --tree TREE_ID --apply --consent
```

## Integration identity provider

Keycloak is the recommended optional identity provider for local integration
testing. It is self-hostable in a container, issues JWTs with `iss` and
`sub`, publishes OIDC discovery and JWKS, and supports RFC 7662
introspection, so it exercises both the introspection path and the WS3 JWT
path. Selecting and provisioning a shared test IdP and running integration
tests against it is an external step for task 11. Unit, protocol, and
security tests stay hermetic and use local fakes.

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `GRAMPS_MCP_IDENTITY_MODE` | `local` | `local`, `per-user`, or `service` |
| `GRAMPS_MCP_SERVICE_PRINCIPAL` | `service:local` | Service principal name (`service:<name>`) |
| `GRAMPS_MCP_TREE_ID` | unset | Expected stable tree ID (verified against the API) |
| `GRAMPS_MCP_HTTP_REQUIRE_SUBJECT` | `false` | Declares that introspection must return `sub`; mandatory for `per-user`, where the resolver rejects subjectless tokens |
| `GRAMPS_MCP_HTTP_JWT_ENABLED` | `false` | Enables local JWT/JWKS validation |
| `GRAMPS_MCP_HTTP_OIDC_DISCOVERY_URL` | `<issuer>/.well-known/openid-configuration` | OIDC discovery document |
| `GRAMPS_MCP_HTTP_JWKS_URL` | unset | Explicit JWKS endpoint; skips discovery |
| `GRAMPS_MCP_HTTP_JWT_ALGORITHMS` | `RS*,PS*,ES*,EdDSA` | Asymmetric JWS allow-list |
| `GRAMPS_MCP_HTTP_JWT_AUDIENCE` | resource URL | Expected `aud`, compared with URL normalization |
| `GRAMPS_MCP_HTTP_CLOCK_SKEW` | `60` | Leeway for `exp`/`nbf`/`iat` |
| `GRAMPS_MCP_HTTP_JWKS_CACHE_TTL` | `300` | JWKS cache lifetime |
| `GRAMPS_MCP_HTTP_JWKS_MIN_REFRESH_INTERVAL` | `30` | Minimum seconds between outbound JWKS attempts |
| `GRAMPS_MCP_HTTP_JWKS_NEGATIVE_TTL` | `30` | Unknown-`kid` negative-cache lifetime |
| `GRAMPS_MCP_CLIENT_POOL_MAX` | `32` | Maximum pooled clients |
| `GRAMPS_MCP_CLIENT_POOL_IDLE_TTL` | `300` | Idle seconds before a pooled client is closed |
| `GRAMPS_MCP_CLIENT_POOL_REAPER_INTERVAL` | `30` | Seconds between idle sweeps |

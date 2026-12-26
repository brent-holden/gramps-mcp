# Gramps MCP threat model and security verification

- Status: local security-verification artifact for the WS1-WS8 controls.
- Date: 2026-12-25.
- Scope: the `gramps-mcp` server in `local`, `service`, and `per-user` identity
  modes, with stdio, static HTTP bearer, RFC 7662 introspection, and OIDC
  JWT/JWKS authentication. Tenant-scoped stores, notifications, credential
  storage, inbound abuse controls, shared collaboration, and role-derived
  audit access are in scope. Hosted deployment, external IdP provisioning,
  and hosted WS8 operations (CI activation, dashboards, alert destinations)
  are explicitly out of scope. WS2b per-tenant monitoring is in scope when
  explicitly enabled.
- **This document is not a public-deployment approval.** Independent human
  security review remains an external gate; see
  [Independent review gate](#14-independent-review-gate).

## 1. System and security objectives

Gramps MCP exposes a Gramps Web API as MCP tools/resources. The security
objectives are:

1. A caller can act only as the authenticated principal and only on the
   Gramps tree/tenant resolved for that principal.
2. Per-user credentials, private stores, subscription IDs, and audit records
   are never readable or observable by another user or tenant.
3. A request that bypasses identity middleware fails closed instead of using
   a process-wide client, path, store, or subscription bus.
4. Tokens, credential material, and key material are not disclosed in logs,
   errors, diagnostics, CLI output, or generated artifacts.
5. A single caller or IP cannot exhaust another caller's request, concurrency,
   listener, or outbound JWKS capacity.
6. Local single-user behavior remains compatible and is not silently
   re-labelled as multi-user isolation.

## 2. Assets

| Asset | Security property |
|---|---|
| Gramps username/password, access token, refresh token | Confidentiality; use only for the owning `(issuer, subject, api_instance)` |
| Encrypted credential store and its AES-256-GCM key | Confidentiality, integrity, availability; key loss is unrecoverable |
| Static bearer token, introspection client secret, JWT signing keys | Confidentiality; no logging or echo |
| Tenant identity `(api_instance, tree_id)` and user identity `(issuer, subject)` | Integrity and stability across token rotation |
| Per-user journal/idempotency records, diff sessions, semantic index, monitor DB, audit/privacy-audit logs, temp/downloads | Confidentiality and integrity within one `(tenant, user)` scope |
| Shared review proposals, comments, decisions, assignments, mentions, notifications, and collaboration audit | Integrity and role-scoped confidentiality within one `(tenant)` collaboration workspace; private imports stay owner-only |
| `gramps://changes/{subscription_id}` IDs, subscription names, event timing, review-queue activity | Confidentiality across users/tenants; review events only to authenticated tree members |
| Write integrity (ETags, journal hash chain, idempotency keys) | Integrity and replay protection per user |
| Audit attribution (`tenant`, `authenticated_actor`) | Integrity and non-repudiation |
| Request/listener/JWKS capacity | Availability and fair sharing |

## 3. Actors

| Actor | Capabilities and trust |
|---|---|
| Local OS user (stdio/local) | Trusted to own the process, environment, and local files; not a multi-user boundary |
| Remote unauthenticated caller | Can reach the HTTP endpoint and send arbitrary headers/bodies |
| Authenticated caller in `local` or `service` mode | Holds a valid static/introspection/JWT credential; shares the mode's Gramps credentials/tree; private state and quota keys follow `principal.user_id` |
| Authenticated per-user caller | Has a stable `(issuer, subject)` and a registered credential record; may be malicious toward other users |
| Another tenant/user | Controls their own credentials, subscriptions, and requests; attempts cross-scope reads, subscriptions, and timing inference |
| Operator | Configures env/keys, reverse proxy, trusted proxies, and credential records; trusted but must not be given unsafe defaults |
| OIDC provider / introspection endpoint / JWKS endpoint | Trusted for token/key assertions; network failures and malicious responses must fail closed |
| Gramps Web API | Trusted for tree data; a credential may be revoked or replaced |
| Reverse proxy (optional) | Trusted only for explicitly configured proxy CIDRs; otherwise its forwarding headers are ignored |

## 4. Trust boundaries and modes

### 4.1 Boundaries

1. **MCP transport boundary**: stdio inherits the local OS user's authority;
   HTTP crosses from an untrusted network into the server.
2. **HTTP authentication boundary**: static/introspection/JWT verification
   produces an `AccessToken`; it does not by itself choose a tenant.
3. **Identity middleware boundary**: `IdentityMiddleware` resolves the
   principal, credential record, tree, pooled client, and `TenantPaths` into a
   request-scoped `ResolvedContext`.
4. **Store boundary**: every private store is resolved from the
   `ResolvedContext`; multi-user access without it raises
   `MissingResolvedContextError`.
5. **Notification boundary**: listeners and publishers are tagged with a
   `NotificationScope`; unscoped multi-user publishes are dropped.
6. **Outbound boundary**: Gramps API, introspection, OIDC discovery, and JWKS
   calls leave the process; URLs are validated and failures fail closed.
7. **Filesystem boundary**: tenant paths are rooted below the configured data
   directory; traversal and symlink escapes are rejected. The credential
   store is a separate global, permission-checked file.
8. **Proxy boundary**: the socket peer is authoritative unless the peer is in
   an explicitly configured trusted-proxy CIDR.

### 4.2 Identity-mode and authentication matrix

| Identity mode | Transport | Authentication | Caller identity | Gramps credentials | Private state |
|---|---|---|---|---|---|
| `local` (default) | stdio or HTTP | none, static bearer, introspection, or JWT | One `local/local` principal | Process env/profile | Legacy local paths; no tenant isolation |
| `service` | stdio or HTTP | none/static/introspection/JWT | Subjectless callers use explicit `service:<name>`; stable `(issuer, subject)` callers keep that user ID and are also marked as service actors | Only explicit service credentials; all callers share the Gramps service account/tree | Per `principal.user_id`: subjectless callers share the service principal's private state/quota; stable subjects get separate private state/quota |
| `per-user` | `streamable-http` or `sse` only | JWT, or introspection with subject enforcement; static tokens rejected | `(issuer, subject)` from the verified token | Per-user credential record keyed by `(issuer, subject, api_instance)` | Per `(tenant, user)` |

Important consequences:

- Static HTTP is an **authentication method**, not a user identity. In
  `local` mode all static-token callers are the single local user; in
  `service` mode subjectless static callers share the configured service
  principal's private state and quota bucket. `per-user` startup rejects
  static-only and static-in-composite configurations.
- stdio has no caller subject. It is valid for `local` and explicit `service`
  mode, and is rejected for `per-user`.
- Introspection may omit `sub`; `per-user` startup requires
  `GRAMPS_MCP_HTTP_REQUIRE_SUBJECT=true` and request-time resolution rejects
  missing, empty, whitespace, non-string, or oversized subjects.
- JWT requires `exp`, `iss`, `aud`, and `sub`; `nbf`/`iat` are validated when
  present but are not mandatory.

## 5. Tenant, user, and store model

### 5.1 Identity

- `TenantId = (normalize_api_instance(api_url), tree_id)`. Token rotation does
  not change it.
- `UserId = (issuer, subject)`. Both parts are trimmed, non-empty, bounded
  (512 characters), and reject control characters.
- The legacy `account_id` is a credential/legacy attribute only. It is not a
  tenant key and cannot move tenant state.
- Tenant paths are
  `<data_dir>/tenants/<api-hash>/<safe-tree>/<user-hash>/`. Unsafe tree IDs
  become a stable SHA-256-derived segment; subjects and issuers never appear
  as path segments.

### 5.2 Store classification

| Store | Scope | Location / rule |
|---|---|---|
| Credential store | Global, outside tenant paths | `<data dir>/credentials/credentials.json`; identity-bound AEAD; strict permissions |
| Journal and idempotency | `(tenant, user)` | `<tenant root>/state/journal`; batch carries `tenant` and `authenticated_actor` |
| Legacy review JSON store | `(tenant, user)` in `local` mode or explicit `file` backend | `<tenant root>/state/reviews`; private; never auto-shared |
| Collaboration SQLite | `tenant` (tree) in `per-user` mode, or `service` with explicit sqlite | `<data dir>/tenants/<api-hash>/<tree>/<tree-scope-hash>/collaboration.sqlite3`; roles and per-user audit; private imports owner-only |
| Diff sessions | `(tenant, user)` | `<tenant root>/state/diffs` |
| Semantic index | `(tenant, user)` | `<tenant root>/data/semantic.sqlite3`; identity comes from `TenantContext`, not local `semantic_tree_id` |
| Monitor DB/subscriptions | `(tenant, user)` | `<tenant root>/data/monitor.sqlite3`; multi-user background monitoring is opt-in via the WS2b supervisor |
| Audit / privacy audit | `(tenant, user)`, opt-in | `<tenant root>/state/audit.jsonl` and `privacy-audit.jsonl` |
| Temp / downloads | `(tenant, user)` | `<tenant root>/tmp` and `<tenant root>/downloads` |
| Subscription bus | Process-local, scoped | Listener scope is `(mode, tenant, user)`; unscoped multi-user publish is dropped |
| Local mode stores | Single local user | Legacy configured paths; never adopted by multi-user mode |

## 6. Credential key lifecycle

1. **Generation and sources**: a 32-byte AES-256-GCM key comes from
   `GRAMPS_MCP_CREDENTIAL_KEY` (base64) or
   `GRAMPS_MCP_CREDENTIAL_KEY_FILE` (raw or base64). Configuring both is an
   error. POSIX key files must be `0600`; Windows uses the effective security
   descriptor (owner plus only the current user, SYSTEM, and Administrators).
2. **Storage**: records are sealed with associated data
   `canonical(issuer, subject, api_instance) || schema_version`. Identity
   metadata is sealed separately. Whole-record and secret-only ciphertext
   swaps fail authentication.
3. **File protections**: directories are created `0700`, files `0600`; existing
   group/world-accessible stores are refused rather than chmodded. Mutations
   use temp-file + fsync + atomic rename, an in-process lock, and a
   cross-process lock around the read-modify-write cycle.
4. **Runtime use**: the resolver loads only the record matching the caller and
   API instance. Token refresh writes back through a generation-bound token
   sink, increments the credential version, and retires older pooled clients.
   Stale sinks cannot overwrite a replacement record or mark it unhealthy.
5. **Rotation**: `gramps-mcp-credentials rotate` builds a key ring, re-encrypts
   every record, writes a backup, atomically installs the new file, and removes
   the backup on success. A crash before rename leaves the old file; mutation
   paths refuse to roll a newer primary back to a stale backup.
6. **Failure behavior**: write-back failure marks the record unhealthy, evicts
   the stale client generation, and fails closed. `check`/doctor report only
   non-secret metadata.
7. **Backup**: the operator must back up the key. Loss of the only key is
   unrecoverable by design.

## 7. Authentication controls

### 7.1 Static HTTP

- Exact comparison uses `secrets.compare_digest`; empty and near-match tokens
  are rejected.
- The static verifier sets `auth_method="static"` and no subject. It can never
  satisfy `per-user` startup or request-time subject rules.
- HTTP without a configured token has no MCP-level authentication; localhost
  binding and an authenticating reverse proxy remain deployment requirements.

### 7.2 Introspection

- HTTPS is required except on localhost; issuer and resource are explicit.
- Only active tokens are accepted. `exp`, `iss`, and resource/audience are
  checked; failures and outages fail closed.
- Cache keys are SHA-256 token digests; cached entries store a redacted token
  and restore only the presented bearer for the caller.
- `auth_method` is fixed to `introspection`, so an introspection response
  cannot select the JWT or static identity path.
- `sub` is optional at the verifier. `per-user` mode requires
  `require_subject` at startup and rejects missing/non-string/blank subjects
  during resolution.

### 7.3 JWT/JWKS

- Only asymmetric algorithms (`RS*`, `PS*`, `ES*`, `EdDSA`) are accepted;
  `none` and `HS*` are rejected in configuration and per token. A `kid` is
  required and only `use=sig`/verify asymmetric JWKS entries are loaded.
- Discovery and JWKS URLs must be HTTPS except localhost; redirects are not
  followed; discovery `issuer` must match when present.
- `exp`, `iss`, `aud`, and `sub` are required. Audience uses strict RFC
  8707-style normalization: query and path are significant, at most one
  trailing slash is ignored, and userinfo, fragments, empty query delimiters,
  and repeated trailing slashes are rejected.
- `auth_method` is overwritten to `jwt`; a token cannot select another
  verifier's identity path.
- JWKS refreshes are single-flight, rate-limited, and negatively cache unknown
  `kid` values (bounded). Outages do not poison the negative cache and fail
  closed until a successful refresh.

### 7.4 Service identity

- `service` mode uses only explicitly configured service credentials. A
  subjectless static caller maps to the configured service principal.
- A stable token subject never changes the Gramps credential or tree. It does
  select `principal.user_id`, so it also selects that caller's private stores,
  notification scope, and principal quota bucket. Subjectless callers share
  the configured service principal's state and quota.
- `per-user` mode never falls back to service credentials when a user record
  is missing or unhealthy.

### 7.5 Required scopes

- `GRAMPS_MCP_HTTP_REQUIRED_SCOPES` is enforced by the MCP bearer-auth layer
  before tool dispatch. A valid token that lacks a required scope receives
  403; authentication alone is not authorization.
- The static verifier uses its configured scopes. Introspection and JWT map
  `scope`/`scp` claims to `AccessToken.scopes`. Toolset and admin gates are
  separate authorization layers and never substitute for scope checks.

## 8. Trusted-proxy and abuse controls

- The socket peer is authoritative by default. `X-Forwarded-For` is honored
  only when the peer is inside `GRAMPS_MCP_TRUSTED_PROXIES`; the chain is
  parsed right-to-left, skipping trusted hops. Malformed chains fall back to
  the peer.
- `gramps_mcp.server` sets `FORWARDED_ALLOW_IPS=""` so uvicorn cannot rewrite
  the peer before the application policy runs. An explicit external-launcher
  `--forwarded-allow-ips` can still override this process-global safeguard.
- Middleware order is ASGI IP admission, SDK bearer authentication,
  `IdentityMiddleware`, then principal admission. Unauthenticated
  `initialize` is IP-limited before identity resolution; principal limits use
  the resolved `(tenant, user)`, never a caller-supplied value.
- Multi-user startup requires a non-zero policy unless
  `GRAMPS_MCP_ABUSE_ALLOW_UNLIMITED=true` is explicitly set (with a security
  warning). Defaults include per-user rate/burst/concurrency/hourly budget and
  per-IP rate/concurrency.
- Limiter state is bounded (LRU + TTL). Active concurrency entries are never
  reaped; a full active table fails closed. Concurrency permits are
  identity-based and released under cancellation shielding.
- ASGI admission happens before body reads. Declared oversized bodies get
  413, slow bodies get 408, deeply nested JSON is passed to the SDK's normal
  parse error, and notifications are refunded after classification.
- Limit errors are non-identifying: no token, subject, IP, or tenant is echoed.

## 9. Audit and authorization

- Audit and privacy-audit logs are opt-in and tenant/user-scoped. Journal
  batches and audit events carry `tenant`, `authenticated_actor`, and
  `actor_issuer`/`actor_subject`; legacy records without those additive
  fields remain verifiable.
- `GRAMPS_MCP_ENABLE_ADMIN` is a tool-registration gate, **not** a principal
  authorization boundary. It must never be treated as permission to read
  another tenant's data.
- `gramps_audit_search` and `gramps_audit_export` require `audit:read`, a
  permission derived from the WS7 collaboration role store, never from OAuth
  scopes. Tenant `owner` may read every user's log in the tenant; `reviewer`
  may read only its own entries; `viewer`, `commenter`, non-members, and
  uninitialized workspaces are denied. There is no tenant parameter, so
  cross-tenant reads are impossible by construction. `service` mode requires
  the explicit SQLite collaboration backend; `local` mode uses the separate
  `GRAMPS_MCP_ENABLE_ADMIN` local-admin source and can read only the local
  audit log.
- Audit reads are bounded and redacted. Reverse/tail scanning reaches current
  events without loading the whole log; line and byte budgets are enforced
  before a line is materialized; owner file enumeration is paginated and
  reports `truncated`/`next_file_offset`; unknown fields, raw payloads, and
  token-like arguments are never returned.
- Regression coverage: `tests/test_audit_tools.py` (authorization matrix,
  tail reachability, file-cap pagination, long-line bounds, redaction) and
  `tests/test_operations_maturity.py` (metrics, dashboard, budget gate,
  upgrade matrix).

## 10. STRIDE threat register

| ID | STRIDE | Threat / abuse case | Modes | Mitigations |
|---|---|---|---|---|
| T-01 | Spoofing | `per-user` with static token, stdio, or composite static config collapses all callers into one identity | per-user | M-01, M-02 |
| T-02 | Spoofing | Introspection/JWT token without a usable `sub` maps to a shared `(issuer, None)` identity | per-user | M-02 |
| T-03 | Spoofing | Token claims (`auth_method`, `sub`) select another verifier or impersonate a subject | all HTTP | M-05, M-06 |
| T-04 | Spoofing | Algorithm confusion (`none`, HS256 with a public key) or a rogue JWKS key forges a JWT | JWT | M-05, M-07 |
| T-05 | Spoofing | `X-Forwarded-For` spoofing creates fresh IP buckets or hides the real peer | HTTP | M-18 |
| T-06 | Spoofing | Service-mode caller is treated as a per-user actor or per-user resolution falls back to service credentials | service/per-user | M-04 |
| T-07 | Tampering | Credential ciphertext is swapped between users, a stale `.bak` is used for mutation, or an old client generation writes back after replacement. Whole-file rollback of a valid older store is **not** prevented | per-user | M-12, M-13, M-14 |
| T-08 | Tampering | Journal/review/diff records are modified or replayed across users | per-user | M-09, M-19, M-29 |
| T-09 | Tampering | Tenant path traversal or symlink escape reads/writes outside the private root | all multi-user | M-08 |
| T-10 | Tampering | Legacy migration silently shares or adopts another user's data | local -> per-user | M-20, M-29 |
| T-11 | Repudiation | Write/audit records lack an authenticated actor or can be attributed to the wrong user | per-user/service | M-19, M-29 |
| T-12 | Information disclosure | Cross-tenant reads of journal, review, diff, semantic, monitor, audit, temp, or download state | per-user | M-09, M-24, M-29 |
| T-13 | Information disclosure | Another user's `gramps://changes/{subscription_id}` ID, subscription name, event content, or activity timing is observed | per-user | M-10, M-11 |
| T-14 | Information disclosure | Tokens, subjects, credentials, keys, IPs, or tenant IDs leak through logs, errors, CLI, doctor, or capabilities | all | M-15, M-26, M-27 |
| T-15 | Denial of service | One user/IP exhausts another's rate, concurrency, budget, or listener capacity | multi-user | M-16, M-17 |
| T-16 | Denial of service | Oversized/slow bodies, deeply nested JSON, or notification floods consume memory/CPU or bypass admission | HTTP | M-17 |
| T-17 | Denial of service | Random `kid` values amplify outbound JWKS refreshes | JWT | M-07 |
| T-18 | Elevation of privilege | A middleware bypass uses the lifespan client, journal, paths, or unscoped bus | per-user/service | M-03 |
| T-19 | Elevation of privilege | An in-process stale credential generation remains usable after refresh/replacement/deletion (whole-file replay is a separate, unmitigated residual risk) | per-user | M-13, M-14, M-22 |
| T-20 | Elevation of privilege | `GRAMPS_MCP_ENABLE_ADMIN` is treated as cross-tenant authorization; an admin tool uses the lifespan/service client or another user's store | all | M-09, M-19, plus role-derived `audit:read` tests in `tests/test_audit_tools.py` |
| T-21 | Spoofing | An unauthenticated network caller invokes MCP tools when HTTP bearer auth is absent or invalid | HTTP | M-25, M-16 |
| T-22 | Elevation of privilege | A valid token without the required OAuth scopes invokes tools outside its authorization | HTTP | M-28 |

## 11. Abuse cases

1. **Identity collapse**: an operator enables `per-user` with the default
   static token, or an IdP emits tokens without `sub`. Startup/request-time
   validation rejects the configuration/token; no shared fallback principal
   exists.
2. **Verifier confusion**: a JWT carries `auth_method="static"`, or an
   introspection response carries `auth_method="jwt"`. The verifier overwrites
   the method and the resolver uses only the verifier-provided subject.
3. **Middleware bypass**: a tool, resource read, journaled write, or
   `subscriptions/listen` reaches dispatch without `ResolvedContext`. In
   `per-user`/`service` modes the accessor raises
   `MissingResolvedContextError`; the lifespan client is never used.
4. **Cross-tenant subscription**: user B subscribes to
   `gramps://changes/{A-subscription}` and watches timing while A works. The
   scoped bus delivers only to A's scope; B receives nothing within a bounded
   wait, and reading A's ID returns `not_found` without the subscription name.
5. **Credential theft/swap**: an attacker with file access copies ciphertext
   between records, uses a stale `.bak` for a mutation, or races token refresh.
   AEAD associated data, generation/version high-water marks, stale-sink
   checks, and atomic rotation fail closed for those cases. A whole-file
   restore of an older complete store is different: the counters live in the
   same JSON container, so the restored counters and valid ciphertext are
   accepted after restart and the old credential becomes active again. This
   is a documented residual risk, not a mitigated threat; an external
   anti-rollback anchor is not implemented.
6. **Path escape**: a tree ID, subject, or store-relative path contains `..`,
   an absolute path, or a symlink. Safe-segment encoding and `TenantPaths.path`
   confine resolution to the private root.
7. **Proxy spoofing**: a client sends `X-Forwarded-For` directly or through an
   untrusted proxy. The socket peer remains the key unless the peer is an
   explicitly trusted CIDR.
8. **Resource exhaustion**: unauthenticated `initialize` floods, slow bodies,
   huge declared bodies, deeply nested JSON, notification floods, or random
   JWT `kid` values. IP-first admission, bounded body reads, 413/408, JSON
   parse handling, notification refunds, and JWKS single-flight/negative
   caching bound the work.
9. **Service confusion**: a per-user caller with no credential record attempts
   to use the service account. Resolution fails closed; service mode uses only
   explicit service credentials.

## 12. Mitigation-to-test traceability

Every mitigation above maps to at least one automated test. Test node IDs are
relative to the repository root; parametrized tests are referenced by their
base node ID.

| Mitigation | Control | Tests |
|---|---|---|
| M-01 | `per-user` startup rejects static-only, stdio, composite-static, and non-allowlisted transports | `tests/security/test_identity_modes.py::test_build_server_rejects_per_user_static_token`; `::test_build_server_rejects_per_user_stdio`; `::test_per_user_unknown_transport_fails_closed`; `::test_per_user_rejects_non_http_transport_variants`; `::test_per_user_rejects_non_allowlisted_transports`; `::test_module_level_mcp_fails_closed_for_per_user_stdio`; `tests/security/test_auth_security.py::test_static_token_cannot_be_used_in_per_user_mode`; `tests/test_identity.py::test_validate_identity_config_rejects_unsafe_modes` |
| M-02 | Request-time subject enforcement for introspection/JWT, including empty/whitespace/non-string/oversized `sub` | `tests/security/test_auth_security.py::test_per_user_rejects_static_method_even_with_a_subject`; `::test_introspection_auth_method_is_fixed_and_subject_is_required`; `tests/protocol/test_identity_context.py::test_per_user_rejects_introspection_without_subject`; `tests/security/test_jwt_validation.py::test_time_claims_and_missing_subject_are_enforced`; `::test_required_claims_and_subject_shape_are_enforced`; `tests/fuzz/test_auth_properties.py::test_per_user_rejects_non_string_or_blank_claim_subject`; `::test_per_user_rejects_oversized_subject`; `tests/test_identity.py::test_per_user_rejects_static_and_subjectless_tokens` |
| M-03 | Lifespan fallback is local-only; multi-user tool/resource/journal/store access fails closed; SDK listen handler rejects missing scope and registers no listener in per-user and service modes | `tests/security/test_identity_modes.py::test_tool_and_resource_fail_closed_when_middleware_is_bypassed`; `::test_journaled_write_fails_closed_when_middleware_is_bypassed`; `::test_service_mode_journaled_write_never_touches_lifespan_client`; `::test_local_legacy_lifespan_context_serves_tool_and_resource`; `tests/security/test_tenant_isolation.py::test_every_private_store_fails_closed_without_resolved_context`; `tests/security/test_notification_isolation.py::test_listen_handler_fails_closed_without_resolved_context`; `::test_service_mode_bus_scope_uses_service_principal`; `tests/test_identity.py::test_sync_accessors_local_fallback_and_multitenant_fail_closed`; `::test_tool_errors_maps_missing_context_to_generic_authorization` |
| M-04 | Explicit service principal and credentials; no per-user-to-service fallback; stable subjects get distinct private state/quota keys | `tests/test_identity.py::test_service_mode_uses_service_principal_and_never_user_fallback`; `::test_per_user_missing_record_does_not_use_service_credentials`; `tests/protocol/test_identity_context.py::test_service_mode_static_token_resolves_service_principal`; `tests/security/test_auth_security.py::test_service_mode_uses_explicit_service_principal`; `::test_service_mode_stable_subjects_have_distinct_state_and_quota_keys`; `tests/security/test_abuse_controls.py::test_static_service_callers_share_service_principal_limit` |
| M-05 | Verifier separation, exact static comparison, fixed `auth_method`, asymmetric-only JWT, authoritative verifier subject | `tests/security/test_auth_security.py::test_static_token_is_exact_and_subjectless`; `::test_jwt_auth_method_claim_cannot_select_another_verifier`; `::test_introspection_auth_method_is_fixed_and_subject_is_required`; `::test_verifier_subject_is_authoritative_over_claims`; `tests/security/test_jwt_validation.py::test_bad_signature_none_and_algorithm_confusion_are_rejected`; `::test_jwks_ignores_non_signing_symmetric_and_malformed_keys`; `::test_jwt_algorithms_reject_symmetric_and_none` |
| M-06 | JWT claim/audience validation and total parsing of untrusted claims | `tests/security/test_jwt_validation.py::test_issuer_audience_and_normalized_resource_are_enforced`; `::test_audience_rejects_query_fragment_userinfo_and_extra_slashes`; `::test_audience_query_is_significant_when_configured`; `::test_required_claims_and_subject_shape_are_enforced`; `::test_clock_skew_leeway_accepts_recent_and_rejects_beyond`; `tests/fuzz/test_auth_properties.py::test_jwt_audience_normalization_rejects_unsafe_components`; `::test_jwt_verification_is_total_for_arbitrary_tokens`; `::test_scope_parsing_only_returns_strings`; `::test_safe_claims_drops_untrusted_nested_values` |
| M-07 | JWKS discovery validation, single-flight refresh, negative caching, rotation, outage fail-closed | `tests/security/test_jwt_validation.py::test_unknown_kid_refresh_is_rate_limited_and_negative_cached`; `::test_negative_cache_suppresses_repeated_unknown_kid`; `::test_key_rotation_replaces_cached_keys`; `::test_discovery_and_jwks_outages_fail_closed_then_recover`; `::test_discovery_issuer_mismatch_and_insecure_jwks_uri_fail_closed`; `::test_concurrent_unknown_kids_share_single_flight_refresh`; `::test_negative_cache_is_bounded_under_many_random_kids` |
| M-08 | Safe tenant segments, traversal/symlink rejection, subject-free paths, rotation-stable identity | `tests/security/test_path_isolation.py::test_tenant_path_segments_reject_traversal_and_overlong_ids`; `::test_tenant_path_rejects_traversal_and_symlink_escape`; `::test_tenant_paths_do_not_embed_subject`; `tests/fuzz/test_auth_properties.py::test_safe_segment_is_a_single_safe_path_component`; `::test_tenant_paths_stay_under_base_and_never_embed_user`; `::test_tenant_path_resolution_never_escapes_root`; `::test_api_instance_segment_is_fixed_width_hex`; `tests/test_identity.py::test_tenant_identity_and_paths_survive_token_rotation` |
| M-09 | Private per-`(tenant,user)` stores (with the explicit file review backend); cross-user ID reads fail; token rotation does not move state; admin tools use the caller's client and tenant paths | `tests/security/test_tenant_isolation.py::test_tenant_roots_and_cache_keys_are_disjoint_and_rotation_stable`; `::test_cross_user_journal_and_review_ids_are_not_readable`; `::test_admin_tools_stay_within_the_callers_tenant`; `tests/test_tenant_isolation.py::test_tenant_stores_are_per_user_and_token_rotation_stable`; `::test_two_trees_for_one_user_have_distinct_stores`; `::test_two_trees_for_one_user_isolate_every_private_store`; `::test_tool_and_resource_isolation_per_user`; `::test_review_read_and_comment_are_private_per_user`; `::test_journaled_write_and_idempotency_are_isolated_per_user`; `tests/protocol/test_identity_context.py::test_per_user_two_tokens_are_isolated` |
| M-10 | `TenantSubscriptionBus` scoped delivery, unscoped-drop, no direct publishers, bounded-wait non-delivery and ID non-disclosure, including cross-tree review events | `tests/protocol/test_tenant_notifications.py::test_scoped_delivery_and_unscoped_drop`; `::test_listen_streams_do_not_cross_users_on_one_tree`; `::test_listen_streams_do_not_cross_trees`; `::test_listen_streams_do_not_cross_review_events`; `::test_legacy_bus_drops_unscoped_multi_user_event`; `::test_no_direct_bus_publish_outside_notifications`; `tests/security/test_notification_isolation.py::test_cross_scope_publish_has_no_delivery_or_timing_signal`; `::test_change_subscription_id_non_delivery_and_bounded_wait`; `::test_review_events_do_not_cross_trees`; `tests/security/test_tenant_isolation.py::test_cross_user_change_subscription_id_is_not_disclosed` |
| M-11 | Listener scope requirements, per-scope limits, and scope stability across credential rotation | `tests/protocol/test_tenant_notifications.py::test_multi_user_subscribe_requires_resolved_scope`; `::test_per_scope_listener_limit`; `::test_scope_is_stable_across_credential_versions`; `::test_listener_scope_survives_credential_rotation` |
| M-12 | Identity-bound AEAD, ciphertext-swap detection, key/store permissions | `tests/test_credentials.py::test_save_load_and_ciphertext_only_disk`; `::test_wrong_key_and_ciphertext_swap_fail_closed`; `::test_whole_record_swap_fails_metadata_authentication`; `::test_keyring_decrypt_only_and_rotation_reencrypts`; `::test_malformed_nonce_raises_decryption_error`; `::test_posix_store_permissions`; `::test_broad_store_permissions_fail_closed`; `tests/security/test_credential_store.py::test_key_file_must_be_private`; `::test_cli_check_fails_on_broad_store_permissions` |
| M-13 | Atomic rotation, stale-backup/schema protection, generation/version high-water marks, stale-client eviction. Does **not** prevent whole-file rollback; the regression test documents the accepted replay | `tests/test_credentials.py::test_rotation_reencrypts_all_records_and_recovers`; `::test_interrupted_rotation_leaves_previous_file_and_backup`; `::test_stale_backup_cannot_roll_back_rotation_via_mutations`; `::test_unsupported_schema_primary_is_not_overwritten_from_backup`; `::test_rotation_and_delete_preserve_high_water_counters`; `::test_delete_recreate_stale_sink_cannot_overwrite`; `::test_delete_recreate_stale_mark_unhealthy_is_noop`; `::test_delete_recreate_is_immediately_usable_with_live_pool`; `::test_cross_version_promote_does_not_rekey_stale_client`; `::test_pool_version_floor_rejects_stale_reinsertion`; `::test_concurrent_refresh_after_reload_retries_with_latest`; `tests/security/test_credential_store.py::test_whole_file_restore_replays_previous_generation` |
| M-14 | Generation-bound token write-back, version increments, old-client eviction, serialized multi-process refresh | `tests/test_credentials.py::test_token_write_back_increments_version_and_evicts_pool`; `::test_write_back_failure_marks_unhealthy_and_evicts`; `::test_gramps_client_persists_rotated_refresh_token`; `::test_gramps_client_write_back_failure_fails_closed`; `::test_bootstrap_refresh_uses_latest_credential_version`; `::test_stale_token_sink_cannot_overwrite_replacement`; `::test_stale_sink_failure_does_not_mark_replacement_unhealthy`; `::test_same_generation_refreshes_still_write`; `::test_concurrent_refreshes_keep_all_records`; `::test_subprocess_refreshes_do_not_lose_records`; `::test_concurrent_saves_do_not_lose_records`; `::test_cross_process_lock_blocks_mutations` |
| M-15 | Secret/token/key redaction in CLI, doctor, repr, exceptions, and logs | `tests/security/test_credential_store.py::test_cli_never_echoes_secrets`; `::test_doctor_reports_store_without_secrets`; `::test_cli_rotate_never_prints_key_material`; `::test_cli_rotate_new_key_env_never_prints_key`; `::test_cli_secret_file_and_stdin_never_echo`; `::test_cli_unexpected_exception_prints_only_class`; `::test_doctor_malformed_key_does_not_echo_secret`; `tests/test_credentials.py::test_secret_redaction_in_repr`; `::test_exception_text_does_not_expose_secrets`; `tests/security/test_jwt_validation.py::test_jwt_token_and_key_material_are_not_logged`; `::test_http_auth_config_repr_hides_secrets`; `tests/test_identity.py::test_identity_failures_do_not_log_tokens_or_subjects` |
| M-16 | Mandatory multi-user abuse policy, per-user/IP isolation, non-identifying limit errors, and service-mode quota keys per `principal.user_id` | `tests/security/test_abuse_controls.py::test_multi_user_startup_rejects_zero_abuse_policy`; `::test_multi_user_startup_accepts_explicit_unlimited`; `::test_unauthenticated_initialize_is_ip_limited_before_identity`; `::test_principal_limit_uses_resolved_subject_not_caller_value`; `::test_static_service_callers_share_service_principal_limit`; `tests/security/test_auth_security.py::test_service_mode_stable_subjects_have_distinct_state_and_quota_keys`; `tests/test_abuse_controls.py::test_token_bucket_is_isolated_per_key`; `::test_budget_is_per_user_and_resets_each_window`; `::test_concurrency_release_and_isolation`; `::test_listen_stream_holds_principal_concurrency_slot`; `::test_limit_errors_do_not_leak_tokens_or_subjects`; `::test_limit_error_contract_is_exact_and_non_identifying` |
| M-17 | Bounded body reads, 413/408, nested-JSON handling, cancellation-safe permits, notification refunds | `tests/security/test_abuse_controls.py::test_declared_oversized_body_gets_413_without_body`; `::test_deeply_nested_json_gets_sdk_parse_error`; `::test_asgi_and_middleware_do_not_double_count_ip`; `tests/test_abuse_controls.py::test_asgi_slow_small_body_consumes_ip_capacity`; `::test_asgi_receive_exception_releases_permit`; `::test_asgi_send_exception_releases_permit`; `::test_asgi_body_read_times_out`; `::test_asgi_notification_refunds_admission`; `::test_buffer_body_hard_cap_stops_reading`; `::test_deeply_nested_json_is_not_a_notification`; `::test_concurrency_release_survives_anyio_cancellation` |
| M-18 | Socket-peer authority, trusted-CIDR right-to-left parsing, uvicorn safeguard | `tests/security/test_abuse_controls.py::test_spoofed_forwarding_header_is_ignored_by_default`; `::test_untrusted_proxy_cidr_ignores_forwarding_header`; `::test_trusted_proxy_uses_right_to_left_client_ip`; `tests/test_abuse_controls.py::test_trusted_proxy_requires_peer_cidr_and_parses_right_to_left`; `::test_resolve_client_ip_handles_chain_edges_and_ipv6`; `::test_parse_trusted_proxies_rejects_invalid_entries`; `::test_asgi_untrusted_spoofed_headers_collapse_to_one_key`; `::test_asgi_trusted_proxy_key_cardinality_is_bounded`; `::test_server_import_disables_uvicorn_proxy_header_trust` |
| M-19 | Per-user audit attribution and legacy schema-additive verification | `tests/test_tenant_isolation.py::test_journal_batches_are_private_and_carry_attribution`; `::test_tool_and_resource_isolation_per_user`; `::test_legacy_journal_record_without_attribution_still_verifies`; `::test_local_legacy_v1_review_hash_fixture_remains_readable` |
| M-20 | Dry-run-first, consent-bound migration with runtime verification | `tests/test_tenant_isolation.py::test_migration_is_dry_run_first_and_consent_bound`; `::test_migration_rebinds_default_derived_semantic_monitor_and_journal`; `::test_migration_uses_derived_paths_and_is_runtime_searchable` |
| M-21 | Local/stdio compatibility without weakening multi-user controls | `tests/security/test_identity_modes.py::test_local_legacy_lifespan_context_serves_tool_and_resource`; `tests/protocol/test_identity_context.py::test_local_mode_legacy_client_serves_protocol`; `tests/protocol/test_auth.py::test_stdio_remains_usable_with_http_auth_configured`; `tests/test_tenant_isolation.py::test_local_mode_keeps_legacy_paths`; `::test_local_legacy_review_diff_journal_fixtures_remain_readable`; `::test_local_legacy_v1_review_hash_fixture_remains_readable` |
| M-22 | Per-user pooled clients, awaited close, checkout-safe promotion, no cross-user client reuse | `tests/test_identity.py::test_two_users_on_one_tree_get_distinct_clients_and_paths`; `::test_client_pool_bounds_eviction_and_async_close`; `::test_client_pool_idle_reap_and_version_invalidation`; `::test_pool_does_not_close_checked_out_clients_under_pressure`; `::test_promote_older_checkout_does_not_close_newer_generation`; `::test_promote_target_checkout_leaves_other_generation_alone`; `::test_concurrent_resolver_calls_release_all_leases`; `tests/protocol/test_identity_context.py::test_per_user_two_tokens_are_isolated` |
| M-23 | Credential tree binding and re-resolution on credential replacement | `tests/test_identity.py::test_credential_tree_binding_mismatch_fails_closed`; `tests/test_credentials.py::test_tree_binding_rejects_other_tree`; `::test_credential_replacement_during_bootstrap_reresolves_tree` |
| M-24 | Semantic/monitor identity comes from `TenantContext`, not local settings | `tests/test_tenant_isolation.py::test_semantic_and_monitor_identity_use_tenant_context`; `::test_semantic_index_resolution_ignores_local_settings` |
| M-25 | HTTP bearer enforcement and local stdio compatibility | `tests/protocol/test_auth.py::test_http_requires_bearer_token_when_configured`; `::test_stdio_remains_usable_with_http_auth_configured`; `tests/security/test_auth_security.py::test_static_token_is_exact_and_subjectless` |
| M-26 | Non-identifying errors and no token/subject/IP echo | `tests/test_abuse_controls.py::test_limit_errors_do_not_leak_tokens_or_subjects`; `::test_ip_limit_error_does_not_leak_client_ip`; `::test_limit_error_contract_is_exact_and_non_identifying`; `tests/security/test_abuse_controls.py::test_http_auth_rejections_consume_ip_budget`; `tests/test_identity.py::test_identity_failures_do_not_log_tokens_or_subjects` |
| M-27 | Property-based coverage of segment encoding, claim parsing, and subject validation (including the empty string) | `tests/fuzz/test_auth_properties.py::test_safe_segment_is_a_single_safe_path_component`; `::test_tenant_paths_stay_under_base_and_never_embed_user`; `::test_tenant_path_resolution_never_escapes_root`; `::test_api_instance_segment_is_fixed_width_hex`; `::test_per_user_rejects_non_string_or_blank_claim_subject`; `::test_per_user_rejects_oversized_subject`; `::test_distinct_subjects_map_to_distinct_principals`; `::test_jwt_audience_normalization_rejects_unsafe_components`; `::test_scope_parsing_only_returns_strings`; `::test_safe_claims_drops_untrusted_nested_values`; `::test_jwt_verification_is_total_for_arbitrary_tokens` |
| M-28 | Required OAuth scope enforcement at the HTTP auth boundary, with introspection/JWT scope mapping | `tests/protocol/test_oidc.py::test_jwt_bearer_reaches_ws1_principal`; `tests/protocol/test_auth.py::test_introspection_required_scopes_are_enforced`; `tests/test_operations.py::test_introspection_active_token_and_request_shape`; `::test_introspection_scope_and_audience_variants`; `::test_static_token_verifier_supports_scopes_and_non_ascii` |
| M-29 | Explicit owner bootstrap, role checks in SQL, last-owner protection, private import visibility, optimistic revisions, member-scoped review notifications, consent-based migration, immutable IDs/authorship, and shared diff/write-journal review state | `tests/test_collaboration.py::test_owner_bootstrap_roles_and_audit`; `::test_shared_tree_and_private_visibility`; `::test_optimistic_concurrency_and_comment_mirrors`; `::test_review_tools_share_only_the_collaboration_store`; `::test_review_notifications_only_reach_tree_members`; `::test_migration_is_dry_run_first_private_and_consent_based`; `::test_commenter_cannot_change_proposal_id`; `::test_json_store_rejects_id_and_authorship_mutation`; `::test_commenter_cannot_rewrite_authorship_or_timestamps`; `::test_private_mentions_are_not_delivered`; `::test_diff_and_write_batch_use_shared_review_backend` |

## 13. Residual risk and accepted limitations

- **Independent review is not complete.** No independent human security
  review artifact exists; public deployment remains blocked.
- **Windows ACL coverage is unexercised here.** The Windows owner/DACL checks
  are implemented and have Windows-only tests, but this Linux environment
  could not run them. Windows `per-user` mode remains a release blocker until
  Windows CI passes.
- **Limiters are process-local.** Multi-replica deployments need an external
  shared limiter for global fairness. LRU eviction under extreme key churn can
  reset an evicted bucket; this is the bounded-memory tradeoff.
- **Revocation is bounded by caches.** Introspection positive caching (default
  60s), JWKS cache/minimum refresh/negative TTL (default 30-300s), and the
  per-user tree cache (300s) can delay revocation or tree changes.
- **JWT time claims**: `nbf` and `iat` are validated when present but are not
  mandatory. Deployments that require them must add them to the required-claim
  policy.
- **No live IdP interoperability evidence.** JWT/JWKS tests are hermetic with
  local RSA/EC keys and mock discovery/JWKS. Keycloak or another real IdP
  remains an external remainder of task 11.
- **Multi-user monitoring is opt-in.** The notification tests exercise the
  scoped bus and real listen streams with synthetic publishes. The WS2b
  per-tenant monitor supervisor runs only when explicitly enabled and
  healthy; each monitor uses its owner's pooled client and explicit resolved
  context, and credential eviction stops it rather than falling back.
- **Collaboration is tree-scoped, not cross-tenant.** In `per-user` mode the
  review store is the shared SQLite collaboration DB; `local` and the
  explicit `file` backend keep private JSON. The workspace is inert until an
  operator bootstraps an owner, roles are enforced in SQL, and private
  imports remain owner-only. SQLite serializes writers, so a busy tree can
  contend on the single writer; the DB is not a cross-tree or hosted
  multi-tenant service.
- **Audit search is tenant-scoped and role-gated.** An owner can read every
  user's audit log in the tenant by design; a reviewer can read only its own
  entries, and the local admin source can read only the local log. Cross-tenant
  access remains denied even with `GRAMPS_MCP_ENABLE_ADMIN=true`. Enumeration
  is paginated and reported as truncated rather than silently capped.
- **Credential store scale and durability**: the store is one JSON file, so
  mutations serialize through one cross-process lock. Generation/version
  counters are integrity-protected by file permissions and the key, not by
  AEAD; an attacker who can rewrite the file can already delete/corrupt it.
- **Whole-file credential rollback is not prevented.** The generation/version
  high-water counters live in the same JSON container as the records, so
  restoring an older complete file restores its counters and valid ciphertext.
  After a restart the old password/tokens are active again; the in-process
  version floor cannot help. Detecting this requires an external
  anti-rollback anchor (for example a TPM-backed monotonic counter or remote
  state), which is not implemented.
  `tests/security/test_credential_store.py::test_whole_file_restore_replays_previous_generation`
  intentionally documents the current behavior.
- **Local and service modes intentionally share Gramps credentials, not
  necessarily private state.** `local` is a single-user boundary. `service`
  callers share the configured Gramps service credentials and tree. Private
  stores, notification scopes, and principal quota keys are per
  `principal.user_id`: subjectless callers share the configured service
  principal's state and quota bucket, while stable `(issuer, subject)` callers
  get separate state and quota buckets.
- **Proxy safeguard can be overridden.** An explicit external-launcher
  `--forwarded-allow-ips` can re-enable uvicorn's proxy-header rewriting.
- **Pool shutdown race (non-blocking)**: a checkout promoted after
  `ClientPool.aclose()` can reinsert a retired entry; it is reclaimed at
  process exit. A guard is tracked as hardening.

## 14. Independent review gate

Before **any public deployment** (internet-facing HTTP, multi-user service,
shared container image, or published package intended for such use), an
independent human security reviewer must produce an artifact at
`docs/security/independent-review.md` (or a linked external report) containing:

1. reviewer identity, date, and the exact commit/release reviewed;
2. scope covering identity modes, tenant isolation, credential storage,
   notification scoping, abuse controls, and deployment configuration;
3. findings with severity, disposition, and links to fixes/tests;
4. an explicit public-deployment decision and any conditions;
5. confirmation that the `tests/security`, `tests/protocol`, and auth
   property suites were run on that commit.

Pipeline/agent code reviews, including the WS1-WS5 review reports, are useful
inputs but **do not** satisfy this gate. Until that artifact exists and is
accepted, public deployment remains blocked.

## 15. Verification and CI

Local verification for this artifact:

```bash
HYPOTHESIS_PROFILE=ci .venv/bin/pytest tests/security tests/protocol -q
HYPOTHESIS_PROFILE=ci .venv/bin/pytest tests/fuzz -q -m "not fuzz_long"
```

The `security` job in `.github/workflows/test.yml` runs the security/protocol
suite and `tests/fuzz/test_auth_properties.py` across the existing Python
3.11/3.12/3.13 matrix. It uses only local fake Gramps/introspection/JWKS
endpoints and mock transports; no external services are required.
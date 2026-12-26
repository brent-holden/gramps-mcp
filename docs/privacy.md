# Privacy mode and privacy-aware sharing

Gramps MCP has two complementary privacy layers:

1. **Per-call `PrivacyPolicy`** on export, report, redaction, and research
   tools.
2. **Server-wide privacy mode** that applies a common enforcement floor
   across read tools, resources, semantic search, monitoring, diff, review,
   merge, evidence, and research outputs.

The server-wide mode is the right starting point for any deployment that
sends data to a hosted model.

## Server-wide modes

| Mode | Data behavior | Unknown living status | Per-call policy |
|---|---|---|---|
| `off` | Existing behavior; no extra lookups | Existing behavior | Existing behavior |
| `warn` | Return data unchanged with `privacy` counts/warnings | Return unchanged; warn that analysis was incomplete | Not clamped |
| `redact` | Omit private records, remove private entries/references, apply the living policy | Treat as living; return safe partial results with `complete: false` | Clamped to the server floor |
| `strict` | Same as `redact`, plus fail-closed handling of generated/opaque output | Omit unverified people; single-record/opaque tools raise `ToolError` | Clamped to the server floor |

`warn` is an observation mode, **not a security boundary**. `strict` is
recommended for HTTP or multi-client deployments.

Configure the mode and policy floor in the env file:

```dotenv
GRAMPS_MCP_PRIVACY_MODE=redact
GRAMPS_MCP_PRIVACY_INCLUDE_PRIVATE=false
GRAMPS_MCP_PRIVACY_LIVING=exclude_all
GRAMPS_MCP_PRIVACY_YEARS_AFTER_DEATH=0
GRAMPS_MCP_PRIVACY_TOOL_MODES=gramps_get=warn,gramps_download_backup=off
GRAMPS_MCP_PRIVACY_MAX_LOOKUPS=100
GRAMPS_MCP_PRIVACY_TIMEOUT=10
GRAMPS_MCP_PRIVACY_AUDIT_LOG=~/.local/state/gramps-mcp/privacy-audit.log
```

- `include_private=false` omits records marked private.
- `living` supports `exclude_all`, `full_name_only`, `last_name_only`,
  `initials`, `replace_complete_name`, and `include_all`.
- `years_after_death` keeps recently deceased people protected. Only exact
  death dates are used; uncertain dates are treated as unknown and fail
  closed.
- Per-tool overrides take precedence over the global mode. Unknown tool
  names, unknown modes, and write/admin tools are rejected at startup.
  Per-tool `off` is an explicit administrator escape hatch and is reported
  by `gramps_get_capabilities`.
- In `redact` and `strict`, the effective policy is the more restrictive
  combination of server and per-call policy: `include_private` is ANDed,
  `living` uses the most restrictive mode, and `years_after_death` uses the
  maximum.

## What enforcement does

Enforcement is applied at tool registration. Strategies cover record trees,
concise/projection output, relationships/timelines, source-enforced
exports/reports/facts, opaque tasks, media/DNA, evidence/research, semantic
search, monitoring, diff, review/transaction feeds, merges, and metadata.

Guarded responses include a `privacy` block with mode, policy, counts,
`complete`, lookup usage, and warnings. Existing `privacy` blocks gain a
`server` sub-object rather than being replaced.

Strict mode additionally:

- omits people whose living status cannot be verified, even in name modes;
- removes unresolved private-reference targets and omits records that cannot
  be made safe;
- drops unverifiable derived fields such as `profile` and `backlinks` unless
  the effective policy is fully permissive;
- uses conservative server-side living filtering for exports, reports, and
  facts because generated contents cannot be inspected record by record;
- runs a final verification scan and fails closed if record-shaped output
  still violates policy.

Exports, reports, and facts use Gramps' source-side controls. On those
endpoints `private=true` means *exclude* private records; living modes map to
`IncludeAll`, `FullNameOnly`, `LastNameOnly`, `ReplaceCompleteName`, and
`ExcludeAll`. `initials` falls back to `ReplaceCompleteName` with a warning.
Reports are preflighted and refused if they do not expose the required
privacy options.

## Per-call privacy tools

The privacy tools accept a `PrivacyPolicy` directly:

```json
{
  "include_private": false,
  "living": "exclude_all",
  "years_after_death": 0
}
```

Useful tools:

- `gramps_get_privacy_summary` explains what would happen to one record.
- `gramps_preview_redaction` samples records across object types.
- `gramps_get_redacted_records` returns locally redacted JSON.
- `gramps_export_tree_redacted` delegates filtering to the exporter.
- `gramps_generate_report_redacted` preflights report options and refuses to
  run if the report cannot enforce the requested controls.

Local redaction removes private list entries, replaces private primary names
with `Private`, and for living people preserves only `handle`, `gramps_id`,
`gender`, public family handles, and the policy-appropriate name. References
to private or unresolvable records are dropped (fail closed).

## Audit log

The optional privacy audit log is JSONL with mode `0600`. It records
timestamp, tool, mode, outcome, reason codes, counts, lookup usage, and
duration. Handles, names, record contents, and query text are never written.
Privacy lookups are deduplicated per call, reference lookups use bulk chunks,
and `GRAMPS_MCP_PRIVACY_MAX_LOOKUPS` / `GRAMPS_MCP_PRIVACY_TIMEOUT` bound the
work. `off` performs no privacy lookups and does not copy responses.

## Rollout and limitations

Recommended rollout: `off` → `warn` with audit logging → `redact` with
targeted per-tool overrides → `strict`.

- Free text is not semantically scrubbed, matching the existing privacy-tool
  limitation. Do not put living-person details in notes and assume redaction
  will find them.
- Semantic indexing in an enforced mode forces private-row exclusion and
  purges previously indexed private rows. Reindex after returning to `off`
  to restore them.
- Monitoring subscription policies and diff session policies are stored
  unchanged and clamped at use/read time.
- Rollback is `GRAMPS_MCP_PRIVACY_MODE=off`; no stored data is rewritten
  except semantic private-row purging during an enforced index run.

See also [write safety and undo](write-safety.md) and the
[security overview](security/index.md).
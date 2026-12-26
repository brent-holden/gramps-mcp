# Write safety and undo

Gramps MCP is read-only by default. Writes are an explicit, layered opt-in:
the local registration gates must be enabled, the Gramps Web user must have
server-side permission, and individual destructive operations still require
confirmation.

## Gates

```dotenv
# Register create/update/delete/import tools.
GRAMPS_MCP_ENABLE_WRITES=true

# Additionally register backups, restores, tree repair/migration,
# search reindexing, and other administrative tools.
GRAMPS_MCP_ENABLE_ADMIN=true
```

Both gates are required for administrative tools. Enabling them does not
grant permissions in Gramps Web; use a dedicated editor/owner user rather
than a personal administrator account.

## Per-write protections

- **Local validation.** Common field types, handles, Gramps IDs, gender, and
  confidence values are checked before the request reaches Gramps.
- **Optimistic concurrency.** Updates fetch the current object and send its
  ETag as `If-Match`. A concurrent edit produces a conflict instead of a
  silent overwrite.
- **Dry runs.** `gramps_create_<type>` and `gramps_update_<type>` accept
  `dry_run=true`. Updates return a structural diff; creates return the
  normalized object.
- **Confirmation.** Destructive tools require `confirm=true`. Clients that
  support MCP elicitation can instead set `interactive_confirm=true`.
- **Audit.** `GRAMPS_MCP_AUDIT_LOG` appends redacted write events with the
  `write_batch_id` and a hashed idempotency key when available. Raw keys and
  payloads are never logged.

## The write-ahead journal

The journal lives in `GRAMPS_MCP_JOURNAL_DIR` (default
`~/.local/state/gramps-mcp/journal`, directories `0700`, files `0600`). Each
batch records intent before the mutation, then before/after snapshots,
ETags, fingerprints, transaction IDs, and outcomes. A hash-chained event log
makes interrupted writes recoverable. Snapshots contain full historical
records, so treat the directory as sensitive genealogical data.

Inspect batches with read-only tools:

```text
gramps_list_write_batches(status="needs_reconciliation")
gramps_get_write_batch(batch_id="wb_...")
gramps_check_write_batch(batch_id="wb_...")
```

Snapshot and event contents require write access because they contain full
records.

### Undo

```text
gramps_undo_write_batch(batch_id="wb_...", dry_run=true)
gramps_undo_write_batch(batch_id="wb_...", dry_run=false, confirm=true)
```

Undo defaults to `dry_run=true`. Dispatch depends on the batch origin:

- direct/workflow writes use transaction undo when IDs resolve and snapshot
  compensation otherwise;
- extras use per-operation recovery;
- merge batches execute the stored `undo_plan`;
- review batches use native compensation or the merge plan;
- diff batches delegate to `gramps_undo_diff`;
- system/undo batches are audit records and cannot be undone.

`mode="auto"` prefers transaction undo, `mode="transaction"` requires it,
`mode="compensate"` restores snapshots, and `mode="restore_backup"` is
admin-only and requires `force=true`. Drift, deletes, and transactions that
touch records outside the batch require `force=true`.

### Recovery

`gramps_recover_write_batch` reconciles unknown outcomes by reading the tree,
retries only operations that are safe to replay, or abandons a batch.
Interrupted background imports/bulk tasks are reconciled through task state.
Cross-tree undo/recovery is refused when the API URL, account, or tree
identity differs. Unverified tree identity requires `force=true`.

## Idempotency keys

Every Gramps-mutating tool accepts an optional `idempotency_key` (1–128
characters). Scope is `(tool, key)`.

- A same-key, same-request replay returns the stored result with
  `idempotent_replay: true` and performs no Gramps call.
- A different request under the same key raises a conflict.
- Failed batches that never started a mutation can retry under the same key.
- Keys are hashed before storage, expire after
  `GRAMPS_MCP_JOURNAL_IDEMPOTENCY_DAYS` (default 7), and are rejected when
  journaling is disabled.
- Dry-runs neither claim keys nor create batches.

## Automatic pre-write backups

`GRAMPS_MCP_WRITE_AUTO_BACKUP` is `off` (default), `destructive` (deletes,
merges, imports/restores, bulk edit/delete, media replacement, tree
repair/migration, diff apply, proposal apply), or `all`. A per-call
`auto_backup` boolean overrides the mode.

Backups run lazily after validation and immediately before the first
mutation, require the admin gate, and abort the write on failure unless
`GRAMPS_MCP_WRITE_AUTO_BACKUP_BEST_EFFORT=true`.
`GRAMPS_MCP_WRITE_AUTO_BACKUP_TIMEOUT` bounds task waiting (default 300s).

## Retention and limits

Terminal batches are cleaned after `GRAMPS_MCP_JOURNAL_RETENTION_DAYS`
(default 30). `partial`, `needs_reconciliation`, `applying`, `undoing`, and
`undo_partial` batches are protected. Bounds include
`GRAMPS_MCP_JOURNAL_MAX_BATCHES`, `GRAMPS_MCP_JOURNAL_MAX_BATCH_BYTES`,
`GRAMPS_MCP_JOURNAL_MAX_SNAPSHOT_BYTES`, and
`GRAMPS_MCP_JOURNAL_MAX_OPERATIONS`.
`GRAMPS_MCP_JOURNAL_SNAPSHOT_MODE=metadata` stores only hashes/ETags and
disables snapshot compensation while retaining transaction undo.

## Honest limitations

- Multi-record writes are not atomic. The journal makes outcomes recoverable
  and auditable rather than rolling them back as one unit.
- Compensation is best-effort and refuses concurrent drift unless forced.
- Delete recreation requires `force=true` and may not restore references
  from other records.
- Exactly-once delivery is impossible across a network. Reconcile ambiguous
  outcomes; never blindly retry them.
- The journal is local and single-host, like the review and diff stores.
  Back it up with the tree, as described in
  [disaster recovery](disaster-recovery.md).

See also [privacy mode](privacy.md) and the
[security overview](security/index.md).
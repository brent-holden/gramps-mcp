# Disaster recovery

This document describes what must be backed up, how to restore it, and how to
rehearse the procedure with `scripts/dr-drill.sh`. The drill is local and
manual; hosted backup schedules, off-site retention, and alert destinations
are deployment-specific external steps.

## Recovery objectives

| Objective | Target | How it is measured |
|---|---|---|
| RPO (recovery point objective) | Time since the last successful backup | The drill records `backup_finished` to restore-start elapsed time as `rpo_seconds` |
| RTO (recovery time objective) | 15 minutes for the disposable-stack restore | The drill records restore-start to verified-restore elapsed time as `rto_seconds` |
| Verification | Metadata and sample records match | Object counts, stable metadata fields, and up to five sample people are compared between source and restored trees |

The 15-minute RTO is the `dr-restore` entry in
`benchmarks/budgets.py::OPERATIONAL_BUDGETS`. Tighten it for a production
deployment after measuring real data volumes.

## What to protect

A complete recovery needs both the Gramps Web tree and the MCP server's local
state:

1. **Gramps Web tree data** — use the Gramps Web backup API/UI or a database
   snapshot. The drill downloads a tree backup archive and restores it into a
   fresh tree with `POST /api/backups/restore` (`data=true`,
   `tree_settings=false`, `users=false`).
2. **MCP state directory** — the configured data/state directories contain:
   - write journal (`journal/`), including idempotency records;
   - review proposals (`reviews/`) and diff sessions (`diffs/`);
   - collaboration database (`tenants/<api-hash>/<tree>/<tree-scope>/collaboration.sqlite3`);
   - monitor database (`monitor.sqlite3`);
   - semantic index (`semantic.sqlite3`);
   - audit logs (`audit.jsonl`, `privacy-audit.jsonl`);
   - credential store (when file-backed) and migration backups.
3. **Configuration and secrets** — the environment file, OIDC/client
   credentials, and `GRAMPS_MCP_*` settings. Store these in a secrets manager,
   not in the same archive as the tree data.

Back up the Gramps tree and MCP state consistently enough that a journal entry
never refers to a tree state that no longer exists. For a single-node
installation, stop writes (or take a filesystem snapshot) while copying the
state directory.

## DR drill

`scripts/dr-drill.sh` performs the full local rehearsal:

```bash
# Requires Docker Compose (or COMPOSE=podman-compose) and curl.
./scripts/dr-drill.sh --output /tmp/gramps-mcp-dr-report.json

# Keep the disposable stack for debugging:
./scripts/dr-drill.sh --keep
```

The script:

1. Starts `docker-compose.integration.yml` (override with `COMPOSE_FILE`).
2. Creates a site admin, two fresh trees, and tree-scoped users.
3. Imports `tests/fixtures/integration.ged` into the source tree.
4. Captures object counts, stable metadata, and sample people.
5. Creates and downloads a backup, restores it into the fresh target tree,
   and verifies counts, metadata, and sample records.
6. Writes a `gramps-mcp.dr-drill/v1` JSON report with `rpo_seconds`,
   `rto_seconds`, `backup_seconds`, `count_mismatches`, `metadata_match`, and
   per-sample results.

The exit status is non-zero if verification fails. The stack and temporary
files are removed on exit unless `--keep` is passed.

## Restore procedure

1. **Stop MCP writes.** Set `GRAMPS_MCP_ENABLE_WRITES=false` and stop the
   server so the journal and collaboration store are quiescent.
2. **Restore Gramps Web.** Restore the tree backup into a fresh tree (or a
   rebuilt Gramps Web instance). Do not restore tree users unless the backup
   is trusted to contain the intended account set.
3. **Restore MCP state.** Restore the state directory with mode `0700`
   directories and `0600` files. Preserve the tenant path layout exactly;
   `confine_tenant_path` rejects symlinked tenant components.
4. **Verify schema versions.** Start the server and check
   `gramps_get_capabilities` plus the upgrade matrix in `docs/upgrades.md`.
   A store with a newer schema must not be opened by an older server.
5. **Reconcile writes.** Inspect `gramps_list_write_batches` for
   `needs_reconciliation`, `partial`, or `undo_partial` batches before
   re-enabling writes. Use `gramps_check_write_batch` and the recovery tools
   rather than replaying blindly.
6. **Re-enable writes and validate.** Confirm a small read, then a dry-run
   write, before resuming normal traffic.

## Failure modes

- **Journal/tree mismatch:** restore the tree and journal from the same
  recovery point. If that is impossible, keep writes disabled and reconcile
  affected batches manually.
- **Collaboration DB unavailable:** set
  `GRAMPS_MCP_COLLABORATION_BACKEND=file` to return to the private JSON review
  store; leave the SQLite file untouched for diagnosis.
- **Credential store mismatch:** restore the credential store and its backup
  together. A stale generation is rejected rather than silently accepted.
- **Semantic index corruption:** delete and rebuild the index; it is derived
  data and is not a system of record.
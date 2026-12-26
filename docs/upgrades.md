# Upgrades and compatibility

This document is the upgrade contract for the server, its local stores, the
Gramps Web API, and the MCP SDK. It is local guidance; publishing a release or
activating a CI matrix remains an external, user-approved step.

## Compatibility policy

| Component | Minimum | Tested / supported | Source of truth |
|---|---|---|---|
| Gramps Web API | 3.27 | 3.27.0, 3.27.2 | `src/gramps_mcp/compatibility.py`, `tests/fixtures/api-versions.json` |
| MCP SDK | 2.4.0 | 2.4.0 and latest `<3` in the protocol matrix | `pyproject.toml`, `mcp_sdk_summary()` |
| Python | 3.11 | 3.11, 3.12, 3.13 | `pyproject.toml`, test/release workflows |

Gramps API versions newer than the latest tested version are reported as
`newer` and remain usable; versions below the minimum are `unsupported`.
`gramps_get_capabilities` exposes the API compatibility summary, and
`gramps-mcp-doctor` reports the version status of the configured instance.

## Local schema versions

| Store | Version | Upgrade behavior |
|---|---:|---|
| Write journal (`journal/`) | 1 | Batches carry `schema_version`; unsupported versions are rejected. Legacy batches without attribution remain readable. |
| Review JSON (`reviews/`) | 1 | `extra="ignore"` keeps additive fields readable; the v1 content hash is still accepted. |
| Collaboration SQLite | 1 | `PRAGMA user_version`; a newer DB is rejected. WAL and foreign keys are enabled. |
| Monitor SQLite | 1 | Schema version is checked before use. |
| Semantic SQLite | 2 | Schema mismatch triggers a rebuild path; the index is derived data. |
| Credential store | 1 | Container schema and generation checks reject stale/unknown data. |

`tests/fixtures/upgrade-matrix.json` records the current matrix for upgrade
tests. `gramps_mcp.compatibility.schema_versions()` returns the same values
from the live code so tests can assert that the fixture is not stale.

## Upgrade procedure

1. **Read the release notes** for schema or configuration changes.
2. **Back up first** using `docs/disaster-recovery.md`. Include the journal,
   review, collaboration, monitor, semantic, credential, and audit paths.
3. **Stop writes** (`GRAMPS_MCP_ENABLE_WRITES=false`) and stop the server.
4. **Upgrade the package/container/Nix profile** using the same channel that
   installed it (Homebrew, PyPI, Docker, Nix, or a source checkout).
5. **Run diagnostics**:

   ```bash
   gramps-mcp-doctor
   python - <<'PY'
   from gramps_mcp.compatibility import (
       mcp_sdk_summary,
       schema_versions,
       version_summary,
   )
   print(version_summary())
   print(mcp_sdk_summary())
   print(schema_versions())
   PY
   ```

6. **Start the server and verify** `gramps_get_capabilities`, a read, and a
   dry-run write. Review any `needs_reconciliation` batches before enabling
   writes.
7. **Re-enable writes** after the checks pass.

## Rollback

- Restore the previous package/container version and the matching state
  backup. Do not open a newer store with an older binary.
- The collaboration backend can be rolled back independently with
  `GRAMPS_MCP_COLLABORATION_BACKEND=file`; leave the SQLite file untouched for
  diagnosis.
- The semantic index can be deleted and rebuilt at any time.
- Journal batches are append-only and versioned; do not hand-edit them.

## Upgrade tests

The WS8 upgrade suite (added separately) covers:

- journal, review, and collaboration schema fixtures;
- Gramps API minimum/tested/newer/unsupported classification;
- MCP SDK minimum and latest-allowed (`<3`) protocol runs;
- the checked-in upgrade matrix against `schema_versions()` and
  `mcp_sdk_summary()`.

Run the local subset with:

```bash
pytest tests/test_operations.py tests/test_tenant_isolation.py \
  tests/test_write_journal.py tests/test_review.py \
  tests/test_collaboration_store.py -q
```
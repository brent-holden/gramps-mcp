# DNA/segment import and media synchronization

WS9b adds bounded, local building blocks for vendor DNA exports and media
maintenance. It does **not** contact a vendor, read a genetic database, or
write directly to Gramps. All fixtures shipped with the project are
synthetic; no real DNA match or genotype is included.

## DNA import

`gramps_mcp.dna_import` parses a documented set of CSV exports:

| Format id | Vendor shape | Records |
| --- | --- | --- |
| `ancestry_segments` | `Name`/`Match Name`, `Chromosome`, `Start Location`, `End Location`, `Centimorgans`, `SNPs` | segments |
| `myheritage_segments` | `DNA Match Name`, `Chromosome`, `Start Location`, `End Location`, `Shared cM`, `SNPs` | segments |
| `ftdna_segments` | `Match Name`, `Chromosome`, `Start Location`, `End Location`, `Centimorgans`, `Matching SNPs` | segments |
| `gedmatch_segments` | `Kit1`, `Kit2`/`Kit Number`, `Name`, `Chromosome`, `Start`, `End`, `cM`, `SNPs` | segments |
| `ancestry_matches` | `Name`, `Shared DNA`, `Shared Segments`, `Relationship`, `User ID` | match list |
| `myheritage_matches` | `Name`, `Total Shared cM`, `Shared Segments`, `Relationship` | match list |
| `23andme_matches` | `Display Name`, `Predicted Relationship`, `% DNA Shared`, `# DNA Segments Shared` | match list |

Header names are case-insensitive. Unknown headers are rejected. Headers that
satisfy both a segment format and a match-list format are rejected as
ambiguous unless the caller passes an explicit `format`.
The parser is intentionally not a general CSV mapping tool.

### Provenance

Every parse returns a `DnaImport` with `DnaProvenance`:

- `format`: one of the ids above;
- `source_sha256` / `source_hash`: SHA-256 of the exact source bytes;
- `import_batch`: a caller-supplied id or a deterministic
  `imp_<hash>` derived from format and source hash;
- `source_name`, `row_count`, `byte_count`, `encoding`, `delimiter`, and
  `parser_version`.

The same bytes and format therefore produce the same default batch id.

### Review and undo

`build_dna_import_plan()` creates a deterministic dry-run plan that stores the
parsed payload as one or more private notes (split at 200,000 characters) and
links them to a target person. Note handles include a hash of the target
person, so the same source imported for two people creates distinct notes.
Re-importing the same source to the same person is idempotent: an identical
note is reused, while a same-handle note with different content is a conflict.
The note text contains the provenance and the full parsed JSON.
`apply_dna_import()`:

1. defaults to `dry_run=True`;
2. requires `confirm=true` for a real apply;
3. requires an active write-journal recorder;
4. records the import batch/provenance on the journal batch;
5. creates the notes and updates the person's `note_list` through the
   existing `_create`/`_update` journal operations.

`gramps_undo_write_batch` restores the person's previous `note_list` and
removes the created notes. There is no direct-write fallback when journaling
is disabled.

### Limits

- 16 MiB source bytes, 100,000 data rows, 10,000 characters per cell, and
  128 columns.
- Chromosomes `1`–`22`, `X`, `Y`, `M`/`MT` (plus numeric `23`–`26` aliases)
  are accepted; `chr` prefixes and leading zeroes are normalized.
- Strict parsing rejects the first malformed row. `strict=False` skips
  malformed rows and returns warnings.

## Media synchronization

`gramps_mcp.media_sync` plans and verifies media changes without touching
files:

- `confine_media_path()` resolves a path below a configured root, including
  symlinks, and rejects escapes, missing files when requested, oversized
  files, empty/current-directory roots, and roots that are not directories.
- `verify_media_checksum()` supports bare digests and `algorithm:digest`
  values for MD5, SHA-1, and SHA-256. Bare digests are matched by length so
  mismatch results report the correct algorithm. Unsupported algorithms
  (for example `crc32:` or `shake_128:`) return an `unsupported` result
  instead of aborting the batch.
- `plan_media_path_remap()` supports root-to-root or prefix remaps. Lexical
  source names are preserved, so distinct symlinks do not collapse onto one
  target path and a symlinked target root keeps its configured spelling.
  Source checksum mismatches, target files with different content, escaping
  paths, and duplicate target paths are explicit per-record conflicts;
  missing sources are skipped. One bad record does not abort the plan.
- `find_duplicate_media()` groups records by stored checksum, normalized
  path, and (when `verify=True`) actual file content. It never merges or
  deletes.
- `plan_media_sync()` combines checksum, duplicate, and remap review data.

`apply_media_sync()` only updates media **record paths**. It never moves,
overwrites, or deletes a file. It defaults to `dry_run=True`, refuses any
plan containing conflicts, requires `confirm=true`, and requires an active
write journal. Each update is a normal journaled media update, so
`gramps_undo_write_batch` restores the previous paths.

## Tests

Production tests live in `tests/test_dna_import_production.py` and
`tests/test_media_sync_production.py`; independent WS9b tests use the
synthetic fixtures in `tests/fixtures/dna/` and
`tests/fixtures/media_sync/`.
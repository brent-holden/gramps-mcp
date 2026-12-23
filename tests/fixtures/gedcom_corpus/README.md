# GEDCOM interoperability corpus

This directory is a small, hermetic corpus used by the parser, mapper,
round-trip, and fuzz tests.  It is intentionally synthetic: every committed
file was written for this project, describes fictional people, and carries a
`SYNTHETIC TEST DATA` marker plus the CC0 dedication in
`licenses/SYNTHETIC-CC0.txt`.

## Layout

- `manifest.json` — provenance, hash, license, privacy, and expectations for
  every file.
- `files/` — GEDCOM 5.5.1 inputs (and intentionally malformed variants).
- `golden/` — reviewed semantic projections produced by
  `tests/support/roundtrip.py`.
- `licenses/` — redistribution terms for each distinct source.

## Adding a file

1. Confirm redistribution rights.  Prefer synthetic, public-domain, CC0, or
   explicitly licensed test data.  Do not assume a repository-level license
   covers a data file; review each file individually.
2. Classify privacy as `synthetic`, `anonymized`, or `public-historical`.
   Public-historical files must not contain likely living people, private
   notes, email addresses, phone numbers, or street addresses.
3. Add the file under `files/` and a `licenses/` entry if it has a distinct
   source.
4. Add a manifest entry with `id`, `path`, `sha256`, `bytes`, `source`,
   `source_url`, `license`, `license_file`, `privacy`, `reviewed_on`,
   `gedcom_version`, `encoding`, `features`, `expected`, and optional record
   counts/warning fragments.
5. Generate the reviewed golden projection with
   `UPDATE_GOLDEN=1 pytest tests/test_gedcom_corpus.py -q`, inspect the diff,
   and commit it.  Normal CI runs never update goldens.

Run the strict checker before committing:

```bash
python scripts/check_gedcom_corpus.py --strict
```

## Local-only real-world corpus

Private or non-redistributable files must never be committed.  To run the same
invariant tests against a local directory, set:

```bash
export GRAMPS_MCP_GEDCOM_CORPUS=/path/to/local/corpus
pytest tests/test_gedcom_corpus.py -q
```

A local directory may contain an optional `manifest.json`; otherwise every
regular file is treated as an unmanifested local input.  Local failures never
print record contents, and local files are never used for mutation fuzzing or
uploaded as CI artifacts.
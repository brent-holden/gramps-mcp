# CSV interoperability

`gramps-mcp` provides a **bounded people-and-vital-events CSV** surface.  It is
not a full Gramps export.  The goal is a spreadsheet-friendly interchange that
can be reviewed through the existing diff/apply safety path without silently
writing to the tree.

## Tools

| Tool | Purpose |
| --- | --- |
| `gramps_export_csv` | Read the active tree and return privacy-filtered UTF-8 CSV text. |
| `gramps_compare_csv` | Read a CSV from `GRAMPS_MCP_IMPORT_ROOT` and create a local diff session. No Gramps records are changed. |

Both tools are additive and gated: `gramps_export_csv` is a read tool in the
`core` category; `gramps_compare_csv` is a local-write tool in the `review`
category (it only writes the local diff store).

## Column contract

The header is fixed and case-insensitive on import.  Unknown columns are
ignored with a warning.  At least one of `handle`, `gramps_id`, `given`, or
`surname` must be present.

| Column | Meaning |
| --- | --- |
| `handle` | Gramps handle.  Preserves exact identity on a same-tree round trip. |
| `gramps_id` | Gramps ID (for example `I0001`). |
| `given`, `surname`, `suffix`, `title`, `nickname`, `name_type` | Primary-name fields. |
| `gender` | `M`, `F`, `X`, or `U`. |
| `birth_event_handle`, `death_event_handle` | Event handles for exact same-tree matching. |
| `birth_private`, `death_private` | Event privacy flags (`true`/`false`). |
| `birth_date`, `death_date` | GEDCOM-style date text, or a canonical `Date` JSON object for values that cannot be represented exactly. |
| `birth_description`, `death_description` | Event descriptions. |
| `birth_place_handle`, `death_place_handle` | Place handles for exact same-tree matching. |
| `birth_place`, `death_place` | Place title. |
| `birth_place_type`, `death_place_type` | Place type string (for example `City`). |
| `birth_place_lat`, `birth_place_long` | Place coordinates as stored in Gramps. |
| `birth_place_private`, `death_place_private` | Place privacy flags. |
| `private` | Person privacy flag. |

Only the first birth and first death event are exported.  Families, notes,
sources, citations, media, alternate names, and non-vital events are outside
this bounded subset.

## Encoding and delimiter detection

- UTF-8 (with or without BOM), UTF-16 LE/BE (BOM or BOM-less NUL heuristic),
  and CP1252 are accepted.  UTF-32 and binary/NUL-containing input is rejected.
- The delimiter is detected from a bounded 64 KiB probe using comma, semicolon,
  tab, or pipe.  Export always writes comma-delimited UTF-8.
- Input is bounded by `GRAMPS_MCP_DIFF_MAX_BYTES`,
  `GRAMPS_MCP_DIFF_MAX_RECORDS`, a 1,000,000-character cell limit, and a
  128-column limit.  The parser raises Python's CSV field limit to the
  configured cell bound for the duration of the parse and converts CSV
  parser failures to `CsvError`.  For native CSV the limit applies to the
  unescaped value, so a formula-escaped cell may be one character longer on
  disk.  Export truncates over-limit cells and marks the result `truncated`;
  over-limit date cells are replaced with an empty value rather than being
  cut into unparseable canonical JSON.

## Spreadsheet formula safety

Cells whose first non-whitespace character is `=`, `+`, `-`, or `@` are
prefixed with an apostrophe on export.  Apostrophe-leading values are escaped
too, so the transform is injective: `unescape(escape(value)) == value`.

Only files with the exact native header are unescaped on import.  Foreign
CSVs are imported literally, so an apostrophe-prefixed cell such as `'=1` is
never turned into a live formula.  This prevents spreadsheet formula
execution (including negative coordinates such as `-71.0`) while preserving
same-tree round trips.

## Privacy

Export reuses the existing `PrivacyPolicy`, `redact_record`, and living-status
machinery:

- `include_private=false` omits private people, events, and places.
- `include_private=true` preserves the person's private flag even for
  living-restricted exports, so a private living person is not re-imported
  as public.
- `living=exclude_all` omits living or unknown-status people.
- `living=full_name_only` keeps the name but drops events; `last_name_only`,
  `initials`, and `replace_complete_name` redact the name.
- `living=include_all` exports all records, subject to `include_private`.
- The requested policy is clamped to the server privacy floor in enforced
  modes.

Import applies the same policy before records enter the diff session:

- Private person rows are skipped unless `include_private=true`.
- Private events are skipped unless `include_private=true`; a public event
  with a private place keeps the event but omits the place.
- Living/unknown rows are skipped for `exclude_all`, `last_name_only`,
  `initials`, and `replace_complete_name`.
- `full_name_only` imports identity/name fields only (no events).
- `include_all` imports the full bounded row.
- Strict privacy mode forces `exclude_all` for generated exports, matching
  the other export paths.

Skipped rows/events/places are reported in the `csv` section of the compare
result; they are never silently dropped.

## Diff/review round trip

`gramps_compare_csv` maps rows to a canonical snapshot and passes it to the
same `_compare_and_store` path used by GEDCOM and tree comparisons.  The
original CSV bytes are stored with the diff session, and apply/undo use the
existing journal and review controls.  CSV import never writes to Gramps
directly.

A same-tree export followed by `gramps_compare_csv` with the same policy
produces no-op changes for the supported fields.  The test suite exercises
this round trip, including private events/places and exact date values.

Place handles are the primary place identity, so distinct places with the
same name/coordinates do not merge.  Handle-less rows are deduplicated by
normalized name/coordinates.  Shared event handles are reused: two people
may reference the same event, and conflicting definitions of one handle are
rejected.

## Limits and non-goals

- This is not a full-tree backup.  Use `gramps_export_tree` (GEDCOM) for that.
- No family relationships are exported or inferred.
- No media files are read or written.
- CSV is a projection: fields outside the column contract are not compared.
- `truncated: true` means the export hit the configured row/byte/cell limit
  or the underlying tree read stopped at `diff_max_records`/could not read
  scoped records.  The result is explicitly incomplete, and the reason is
  included in `warnings`.
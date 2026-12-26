# GEDCOM interoperability and round-trip testing

This guide describes the hermetic interoperability harness: the synthetic
corpus, semantic round-trip projection, property/fuzz tests, and MCP protocol
matrix.  It is intentionally independent of a live Gramps server.

## Test commands

```bash
# Corpus integrity, licenses, hashes, and privacy checks
python scripts/check_gedcom_corpus.py --strict

# Local fidelity report for GEDCOM 7, CSV, and the GEDCOM X subset
python scripts/check_gedcom_corpus.py --strict --fidelity-report /tmp/fidelity.json
# Or stream one format to stdout
python scripts/check_gedcom_corpus.py --fidelity-report - --format gedcomx

# Unit, corpus, round-trip, encoding/date/media, and protocol tests
pytest -q

# Deterministic property tests (the CI profile)
HYPOTHESIS_PROFILE=ci pytest tests/fuzz -q -m "not fuzz_long"

# Nightly-style mutation fuzzing
HYPOTHESIS_PROFILE=nightly pytest tests/fuzz -q -m fuzz_long

# MCP transport/auth contract
pytest tests/protocol -q

# Real stdio MCP smoke (also used by packaging CI)
python scripts/mcp_smoke.py

# Disposable Gramps Web stack: live regression + throwaway-tree round trips
COMPOSE="podman-compose" ./scripts/integration-test.sh
```

`tests/conftest.py` registers three Hypothesis profiles:

- `ci`: derandomized, 50 examples, short deadline.
- `dev`: 100 examples, the local default.
- `nightly`: 1,000 examples, random seed, no deadline.

The `fuzz_long`, `integration`, and `protocol` markers are registered.  Long
mutation tests are marked `fuzz_long`; live Gramps tests remain opt-in.

## Corpus

`tests/fixtures/gedcom_corpus` contains only synthetic, fictional files with
CC0 dedications.  `manifest.json` records the SHA-256, byte count, source,
license, privacy class, review date, expected parse outcome, encoding,
features, record counts, and warning counts for every file.  `golden/` holds
reviewed semantic projections.

The checker verifies:

- every file is manifested and its hash and byte count match;
- license and review fields are present;
- no unexpected files exist;
- synthetic files carry a `SYNTHETIC` marker;
- public-historical files have no likely living people, email addresses,
  phone numbers, or street-address-like text.

To use private or non-redistributable files locally, point
`GRAMPS_MCP_GEDCOM_CORPUS` at a directory.  The same invariant tests run
there, but the directory is never required by CI, local files are never used
as mutation-fuzz seeds, and failure messages do not print record contents.

## Round-trip strategy

There is deliberately no production GEDCOM writer.  Offline tests use the
small deterministic emitter in `tests/support/gedcom_emitter.py`.  It is
spec-oriented and independent of parser heuristics, and it must never be
imported by the runtime package.

Two round trips are exercised:

1. `GEDCOM -> canonical -> test-emitted GEDCOM -> canonical` for generated
   records and every non-error corpus file.
2. `from_gramps_objects -> build_gramps_payload -> validate_payload ->
   from_gramps_objects` for every object type.

`tests/fixtures/gedcom_corpus/files/roundtrip_core.ged` is a hand-written
fixture with a reviewed golden projection so the emitter cannot hide parser
bugs by sharing assumptions.

### Semantic projection

`tests/support/roundtrip.py` compares a deterministic, handle-independent
projection.  It covers:

- people: names, gender, privacy, identifiers, events, family links,
  associations, notes, citations, and media;
- families: spouse/child links, type, events, notes, citations, and media;
- events: type, date, place, description, attributes, notes, citations, and
  media;
- sources/citations: title/author/publication, repository call numbers, page,
  confidence, and citation date;
- notes: text, type, and privacy;
- places: name/title, type, coordinates, notes, and citations;
- media: normalized path comparison key, MIME, description, privacy, and
  attributes (checksum and file contents are excluded);
- repositories: name, type, addresses, URLs, and notes.

Records are paired by stable identifiers first, then by
`matching.match_records`.  Unmatched or ambiguous records are errors, not
silently ignored.  `compare_snapshots` is not the pass/fail oracle because its
leniency is intended for merge review.

### Allowlisted differences

The projection explicitly allows the following known losses:

- XREF, handle, and Gramps ID changes;
- `CHAN` removal;
- place deduplication;
- an inline source becoming a shared source;
- default note-type differences;
- media checksum and file-content exclusion;
- Roman-calendar-to-text fallback;
- Gramps name-type normalization.

`tests/test_roundtrip.py` has an explicit test for each allowlist entry, and a
strict variant that removes the allowance and confirms the difference is
visible.

### Live Gramps round trips

`tests/test_interoperability_live.py` runs against the disposable multi-tree
Gramps Web stack and uses only API calls:

1. create a throwaway tree through `POST /api/trees/` and a short-lived
   tree-scoped user (the user's token carries the tree claim);
2. import `roundtrip_core.ged` through the discovered `importgedcom`
   endpoint;
3. export through the discovered `exportgedcom` endpoint with
   `include_media=false`, then parse and compare the semantic projection;
4. export a second time and assert the projection has stabilized;
5. export the same tree as Gramps XML through `exportxml`, import it into a
   second throwaway tree through `importxml`, read both trees with paginated
   API GETs, and compare `from_gramps_objects` snapshots.

The trees are disabled and the temporary users deleted afterwards. The
compose volume is destroyed by `scripts/integration-test.sh` regardless.

Live Gramps adds a small, explicit allowlist on top of the offline one:

- `LIVE_NATIVE_ALLOWLIST`: `date-text` (Gramps may drop the display text of a
  structured date while preserving its value);
- `LIVE_GEDCOM_ALLOWLIST`: the native allowance plus
  - `name-type-default` (Gramps assigns `Birth Name` when GEDCOM omits
    `NAME.TYPE`);
  - `media-path-rebase` (Gramps rebases relative media paths into its media
    directory; only the final path component is compared);
  - `place-type-loss` (the GEDCOM 5.5.1 exporter does not emit Gramps place
    types);
  - `place-title-dedup` (Gramps merges same-titled places on import and the
    coordinate-bearing copy is preferred);
  - `repository-address-street` (the exporter writes both `ADDR` and
    structured `CITY`/`CTRY`, so the importer synthesizes a street);
  - `import-generated-notes` (Gramps adds a `Records not imported into OBJE`
    diagnostic note for missing media files).

These allowances are deliberately excluded from the hermetic offline
projection so parser/emitter regressions remain visible. Each entry has a
positive and a strict negative test in `tests/test_roundtrip.py`.

## Parser hardening notes

Encoding:

- Line splitting uses only CR, LF, and CRLF boundaries.  Unicode line
  separators (U+2028/U+2029), NEL, VT, FF, and FS/GS/RS remain value content
  and cannot inject GEDCOM structure.
- The early `CHAR` and `HEAD.GEDC.VERS` probes are structural and scoped to
  `HEAD`; a `NOTE` or other record cannot spoof them.
- BOM-labelled UTF-16 decode failures are wrapped as `GedcomError`.
- BOM-less UTF-16 endianness is inferred from the `0 HEAD` prefix and NUL
  distribution instead of always assuming little-endian.
- UTF-32 is rejected with a controlled error.
- Declared ASCII/ANSI input that is actually valid non-ASCII UTF-8 is labeled
  UTF-8 and produces a `CHAR` mismatch warning.
- The `CHAR`/`VERS` probe reads the first 8 KiB.  Later declarations are still
  parsed and checked after decoding, but cannot influence the initial decode
  choice.  A late 7.x version is rejected unless the selected encoding is
  UTF-8 (or an ASCII/ANSEL/ANSI label whose bytes are valid UTF-8).
- The full ANSEL byte table is differential-tested against an independent
  table-driven reference decoder, including combining-mark ordering and
  orphan marks.

Dates:

- Gregorian and Julian leap-year rules are calendar-specific.
- Hebrew and French intercalary months are validated with calendar-specific
  month/day bounds.
- Unknown calendar escapes are preserved rather than silently becoming
  Gregorian.
- `BCE`, `FRENCH_R`, `INT ... (phrase)`, dual years, and text fallbacks keep
  the original input.  One-digit dual years use the same decade (`1731/2` is
  `1731/1732`), and year-less dates still validate month/day bounds.
- Caller-supplied depth limits are capped at 500 so recursive traversal cannot
  leak `RecursionError`.

Media:

- Paths are data.  No parser, mapper, or test reads, stats, or resolves a
  media target.  MIME detection uses a static table only; it never consults
  the host `mimetypes` database or reads `/etc/mime.types`.
- `media.py` classifies relative, absolute, Windows/UNC, `file://`, HTTP(S),
  and malformed references, and produces a separate comparison key.
- NUL/control characters and traversal segments are flagged without
  rewriting the stored path.
- Common MIME types use a static deterministic map; `mimetypes` is only a
  fallback.  GEDCOM 7 `FILE.FORM` values containing `/` are used directly.
- `BLOB` content is skipped with a warning.

## GEDCOM X subset

`src/gramps_mcp/gedcomx.py` implements a separate, documented GEDCOM X JSON
subset (persons, relationships, facts, places, sources/citations, and
repository agents).  It is a local library surface, not an MCP toolset and not
a full GEDCOM X implementation.  `docs/gedcomx.md` is the field-level contract.

The subset has local round-trip fidelity reports:

```python
from gramps_mcp.gedcomx import roundtrip_gedcomx

result = roundtrip_gedcomx(snapshot)
assert result.report.exact       # supported fields survived
assert not result.report.complete  # local extension carries some fields
```

`exact` and `complete` are deliberately separate.  A tree containing media or
other unsupported records can still round-trip its supported subset exactly,
while the report lists every skipped structure.  Canonical keys, exact dates,
private flags, family grouping, and citation metadata are preserved only
through the documented local extension, so they are listed in
`local_extension` and make `complete` false.  Unknown JSON members, extension
namespaces, type URIs, broken references, and top-level collections are
reported, never silently dropped.

FamilySearch synchronization is behind the `FamilySearchSyncClient` protocol.
The local `UnconfiguredFamilySearchSync` implementation raises
`FamilySearchNotConfiguredError`; credentials, application approval, and
licensing are external, and this repository never contacts FamilySearch.

The corpus checker's `--fidelity-report` option extends the same explicit
accounting to all three local formats:

- GEDCOM 7: corpus parse/canonical/test-emitter round trips plus the
  standalone GEDCOM 7 fixtures (known fixture gaps are itemized);
- CSV: people/first-birth/first-death projection round trip, with
  `complete: false` because CSV is intentionally a projection;
- GEDCOM X: corpus export/import/compare plus the synthetic
  `tests/fixtures/gedcomx/` fixtures.

## MCP protocol matrix

`tests/protocol` runs without credentials or network access:

- in-memory `Client(build_server(...))`;
- a real stdio subprocess using `mcp.client.stdio.stdio_client`;
- streamable HTTP via `streamable_http_app()` on an ephemeral localhost port;
- SSE via `sse_app()` on an ephemeral localhost port.

The tests compare tool lists and schemas, server info/version, negotiated
protocol version, capabilities, resources, resource templates, a
fake-API-backed read, pagination, Unicode content, and error shapes.  Static
bearer-token auth is checked for HTTP, while stdio remains usable when HTTP
auth is configured.

For manual client checks, use MCP Inspector or a desktop client against the
same stdio command or HTTP endpoint.  Automated coverage stays on the SDK
clients so it can run in CI.
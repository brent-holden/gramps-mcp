# GEDCOM X subset and fidelity reporting

`gramps_mcp.gedcomx` provides a **bounded GEDCOM X JSON subset** and local
round-trip fidelity reports.  It is not a complete GEDCOM X implementation and
it never contacts FamilySearch.  The goal is deterministic interchange for the
structures the canonical tree model can represent without guessing.

## Supported subset

| GEDCOM X resource | Supported members | Canonical mapping |
| --- | --- | --- |
| `persons` | `id`, `identifiers`, `names`, `gender`, `facts`, `sources`, `notes`, local `extension` | person, names, gender, identifiers, events, citations, notes |
| `relationships` | `id`, `type` (`Couple`, `ParentChild`), `person1`, `person2`, `facts`, `sources`, `notes`, `identifiers`, local `extension` | family, parents, children, family events, citations, notes |
| `places` | `id`, `names`, `type`, `latitude`, `longitude`, `identifiers`, `sources`, `notes`, local `extension` | place, title, type, coordinates, citations, notes |
| `sourceDescriptions` | `id`, `resourceType`, `titles`, `citations`, `sources`, `repository`, `identifiers`, `notes`, local `extension` | source or citation, title/publication, citation page/confidence/date, repository link, notes |
| `agents` | `id`, `identifiers`, `names`, `notes`, local `extension` | repository |

The importer accepts a small number of standard metadata members (`lang`,
`description`, `attribution`, `links`) but reports structured metadata that is
not imported.  It also reports unknown JSON members, extension namespaces,
type URIs, broken references, and top-level collections outside the subset.
Nothing unsupported is silently discarded.

### Names

Names use `nameForms[0].fullText` and `parts` with these part types:

- `http://gedcomx.org/Given`, `Surname`, `Prefix`, `Suffix`, `Nickname`;
- the local `https://example.invalid/gramps-mcp/name-part/surname-prefix`
  type for a surname prefix.

Name types map to `BirthName`, `MarriedName`, `AlsoKnownAs`, `Nickname`,
`Formal`, and `Religious`.  Other name types are preserved in the local
extension.  `preferred` selects the primary name.

### Gender

`Female`, `Male`, and `Unknown` map to Gramps genders 0, 1, and 2.  Gramps
gender 3 (other) is preserved in the local extension; the standard gender is
written as `Unknown` for other consumers.

### Facts and dates

Person facts become canonical events, and relationship facts become family
events.  Common event types use the standard `http://gedcomx.org/` fact type
URI.  Other event types use a local URI under
`https://example.invalid/gramps-mcp/fact-type/` so the exact Gramps type
survives a local round trip; the export report records this as a fidelity gap.

Date objects include:

- `original`: a GEDCOM-style date string (for example `10 DEC 1815`,
  `BET 1 JAN 1900 AND 2 JAN 1900`, `@#DJULIAN@ 1 JAN 1700`);
- `formal`: emitted only for exact Gregorian dates (`+1815-12-10`);
- `normalized`: the Gramps display/phrase text when present;
- the local `grampsDate` extension with the exact canonical `Date` fields.

The local extension is what makes dates lossless for this subset, including
modifiers, calendars, quality, dual-year flags, and text.  Standard consumers
can use `original`/`formal`.

### Relationships and family grouping

A canonical family is represented as:

- one `Couple` relationship for the parents (when at least one parent exists);
- one `ParentChild` relationship per parent/child pair;
- a child-only `ParentChild` relationship when no parent is known.

GEDCOM X has no family record.  To keep local round trips exact, each generated
relationship carries the local `familyKey`, `familyType`, `fatherKey`, and
`motherKey` extension values.  The importer groups relationships by
`familyKey`.  For external GEDCOM X documents without that extension, it uses
documented heuristics: couples establish a family, parent/child links attach to
a parent's couple family, and otherwise a parent- or child-scoped family is
created.  Ambiguous external groupings are reported.

Empty families (no parents or children) are preserved in the local top-level
`familyRecords` extension, including their notes, citations, and family events.
Events not referenced by any person or family are preserved in the local
top-level `orphanEvents` extension rather than being dropped.

### Sources, citations, repositories, and notes

- A source is a `sourceDescription` with `resourceType=Collection`, `titles`,
  `citations` (publication information), `repository`, and local
  `author`/`abbrev` values.
- A citation is a `sourceDescription` with `resourceType=Record`, a `sources`
  reference to the source, `citations[0].value` for the page, and local
  `confidence` and `date` values.  `recordType=citation` in the local
  extension makes the role explicit.
- A repository is an `agent`; sources reference it through `repository`.
  Call number and media type are preserved in the local extension.
- Notes are embedded on the owning person, relationship, fact, place, source,
  citation, or agent.  Notes referenced only by unsupported records (for
  example media) are preserved in the local top-level `orphanNotes`
  extension.  Events with no person/family owner are preserved in
  `orphanEvents`.

### Identifiers

The local identifier namespace is
`https://example.invalid/gramps-mcp/identifier/`:

| Identifier | URI |
| --- | --- |
| canonical record key | `.../canonical-key` |
| Gramps ID | `http://gedcomx.org/Primary` |
| REFN / RIN / UID / AFN / RFN | `.../refn`, `.../rin`, `.../uid`, `.../afn`, `.../rfn` |
| EXID | `.../exid` or `.../exid/<type>` |

The canonical-key identifier is what makes a local export/import round trip
key-stable.  External documents without it use IDs to derive canonical keys.

## Local extension namespace

The extension namespace is `https://example.invalid/gramps-mcp/gedcomx` (the
short key `grampsMcp` is also accepted on import).  It is non-resolving and
reserved.  Used members are:

`canonicalKey`, `private`, `gender`, `birthRefIndex`, `deathRefIndex`,
`nameType`, `noteType`, `grampsDate`, `latText`, `longText`, `author`,
`abbrev`, `repositoryCallNumber`, `repositoryMediaType`, `repositoryType`,
`recordType`, `confidence`, `date`, `familyKey`, `familyType`, `fatherKey`,
`motherKey`, `orphanNotes`, `orphanEvents`, `familyRecords`.

Unknown extension namespaces and unknown members inside the local extension
are reported as unsupported.

## Privacy

GEDCOM X has no standard private flag.  The local extension preserves
`private` on people, relationships, facts, places, sources, citations, notes,
and repositories.  The GEDCOM X surface is a local library API; it does not
apply `PrivacyPolicy` redaction itself.  Callers that need a filtered export
must apply the existing privacy machinery to the canonical snapshot first.

## Fidelity reports

Every export/import returns a `FidelityReport`:

- `exact`: no supported field changed;
- `complete`: no unsupported structure was skipped and no data required the
  local extension or local identifier/type URIs;
- `unsupported`: explicit fidelity gaps (JSON path, code, message);
- `local_extension`: data that survives only through the local extension or
  local identifier/type URIs (canonical keys, private flags, exact dates,
  family grouping, citation metadata, and so on);
- `losses`: supported fields that changed or references that could not be
  resolved;
- `warnings` and `counts`.

A projection can be `exact` but not `complete`: for example, a tree with media
exports its supported person/event/place/source data exactly while the report
records that media metadata was outside the subset.  Likewise, a normal export
uses the local extension for canonical keys and exact dates, so `complete` is
false even when every supported field round-trips.

```python
from gramps_mcp.gedcomx import (
    export_gedcomx,
    import_gedcomx,
    roundtrip_gedcomx,
)

exported = export_gedcomx(snapshot)
print(exported.report.to_dict())
print(exported.to_json())

imported = import_gedcomx(exported.document)
print(imported.report.to_dict())

roundtrip = roundtrip_gedcomx(snapshot)
assert roundtrip.report.exact          # supported fields survived
assert not roundtrip.report.complete   # local extension carries some fields
```

`to_gedcomx`/`snapshot_to_gedcomx` return just the document;
`from_gedcomx`/`gedcomx_to_snapshot` return just the snapshot;
`parse_gedcomx` is an alias for `import_gedcomx`; `dumps_gedcomx` returns JSON
text; `read_gedcomx`/`write_gedcomx` handle files; and
`gedcomx_fidelity_report` returns the round-trip report.

## FamilySearch synchronization

FamilySearch access is external.  `FamilySearchSyncClient` is a protocol with
`fetch_person`, `push_person`, and `sync_snapshot`.  The local
`UnconfiguredFamilySearchSync` implementation (returned by
`get_familysearch_sync_client`) raises `FamilySearchNotConfiguredError` with a
clear message; `sync_with_familysearch` does the same.  No credentials are
read and no network call is made.

## Limits and non-goals

- Input is bounded by bytes (64 MiB), top-level resources (100,000),
  nesting depth (100), and string length (1,000,000 characters).
- Duplicate JSON members are rejected.
- GEDCOM X XML, the full GEDCOM X model, media payloads, arbitrary extension
  vocabularies, and FamilySearch synchronization are out of scope.
- This is not a full-tree backup format.  Use the GEDCOM export path for that.

## Fixtures and checks

`tests/fixtures/gedcomx/` contains only synthetic CC0 data:

- `core.json`: the supported subset with a family, facts, places, source,
  citation, repository, and note;
- `unsupported.json`: deliberately unsupported collections/members/types.

```bash
# Corpus integrity plus all-format fidelity report
python scripts/check_gedcom_corpus.py --strict --fidelity-report /tmp/fidelity.json

# Or stream the JSON report to stdout
python scripts/check_gedcom_corpus.py --fidelity-report - --format gedcomx
```

The report covers GEDCOM 7 (corpus and standalone fixtures), CSV
(people/vital-events projection), and GEDCOM X (corpus round trips plus the
synthetic fixtures).
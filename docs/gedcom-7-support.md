# GEDCOM 7.0 bounded support

`gramps-mcp` accepts GEDCOM 7.0 as a **bounded, documented subset**.  It is not
a full GEDCOM 7.0 validator and does not claim complete conformance.  The
goal is to read useful 7.0 data without silently discarding structures the
canonical model does not understand.

## Version and encoding

| Construct | Behavior |
| --- | --- |
| `HEAD.GEDC.VERS 7.0` | Accepted. `GedcomDocument.version_major=7`, `version_minor=0`. |
| Other `7.x` versions | Parsed as 7.0 with an `untested version` warning. |
| `8.0` and later | Rejected with `GedcomError`. |
| UTF-8 input | Required for 7.x. A UTF-8 BOM is accepted. |
| UTF-16 / UTF-32 input | Rejected for 7.x, including BOM-labelled and BOM-less input. There is no ANSEL or UTF-16 fallback. |
| Invalid UTF-8 bytes | Rejected with a clear `GedcomError`; they are never reinterpreted as ANSEL. |
| `CHAR` | Not part of 7.0. A warning is emitted and the structure is ignored; UTF-8 is always used. |
| `GEDC.FORM` | Not part of 7.0. A warning is emitted and the structure is ignored. |
| `CONC` | Not part of 7.0. It is not merged into the parent value; the child is preserved and a warning is emitted. |
| `CONT` | Supported for line continuation. |

The early version probe reads at most the first 8 KiB and is scoped to
`HEAD.GEDC.VERS`; a `NOTE` cannot spoof it.  If a 7.x version is only visible
later in an unusually large header, the parser rejects any non-UTF-8 selected
encoding (including BOM-less UTF-16) before returning a document.

## Structure and tag matrix

| Structure | Status | Canonical behavior |
| --- | --- | --- |
| `SNOTE` records | Supported | Mapped to note records. |
| `SNOTE` pointers | Supported | Added to the referring record's `note_list`; `@VOID@` is ignored. |
| `UID` | Supported | Added to `IdentifierSet.uid`. |
| `EXID` with `TYPE` | Supported, conservative matching | Value and type are stored. Only type-qualified EXIDs participate in deterministic matching. |
| Bare `EXID` | Preserved | Stored on the record but not used as a deterministic match key. |
| `HEAD.SCHMA.TAG` | Supported metadata | Stored in `GedcomDocument.extension_tags`. URIs are never fetched. |
| `@VOID@` | Supported | Treated as a null pointer: no undefined-XREF warning and no empty inline record. |
| `DATE.PHRASE` | Supported | Used as the date's text. If the formal date is valid its components are retained; otherwise a text date is produced. |
| `DATE.TIME` | Preserved with warning | Appended to the date text and reported. |
| `MIME` | Preserved with warning | Stored as `GEDCOM:MIME` where there is no dedicated canonical field. |
| `LANG` | Preserved with warning | Stored as `GEDCOM:LANG` or as part of a preserved `TRAN` structure. |
| `TRAN` | Preserved with warning | Stored as `GEDCOM:TRAN`, including nested `LANG` and other children. |
| `NO` | Preserved with warning | Stored as a `GEDCOM:NO` attribute with its child structures serialized. |
| `SDATE` | Preserved with warning | Stored as a `GEDCOM:SDATE` attribute. |
| `CREA` | Preserved with warning | Stored as a `GEDCOM:CREA` attribute; it is not confused with the ignored 5.5.1 `CHAN` timestamp. |
| `OBJE.FILE.FORM` containing `/` | Supported | Used directly as the MIME type. |
| `OBJE.FILE.TITL` | Supported | Mapped to the media description. |
| `OBJE.FILE.TRAN` | Preserved with warning | Stored as `GEDCOM:TRAN`. |
| `OBJE.FILE.CROP` | Preserved with warning | Stored as `GEDCOM:CROP`; unit semantics are not assumed. |
| `ASSO.ROLE` | Supported | Mapped to the person-reference `rel` metadata. A `ROLE.PHRASE` value is preferred when present. |
| XREF characters outside `[A-Za-z0-9_-]` | Warning | Parsed for compatibility but reported as outside 7.0 syntax. |
| `BCE` / `B.C.E.` | Supported | Parsed as a B.C. date. |
| `@#DFRENCH_R@` | Supported | Normalized to the French calendar, as is `@#DFRENCH R@`. |
| Dual years (`1731/32`, `1731/1732`) | Bounded compatibility | The first year and dual-year flag are retained in the Gramps `Date` shape. One-digit forms use the same decade (`1731/2` = 1732). This is not a claim of full 7.0 grammar validation. |
| Unknown calendar escapes | Preserved | The date is marked `calendar="unknown"` and the original text is retained; it is not silently treated as Gregorian. |
| Unknown tags and structures | Preserved with warning | Serialized into bounded `GEDCOM:<tag>` attributes, including child tags, so data is not silently dropped. |
| `BLOB` | Skipped with warning | Embedded media bytes are never decoded or stored. |

## Out of scope

- Full GEDCOM 7.0 schema validation or a claim of complete conformance.
- Fetching `SCHMA` URIs or extension schemas.
- A production GEDCOM writer/exporter.  The deterministic emitter used by
  tests is test-only.
- Resolving or reading media files.  Media paths are metadata only.
- Decoding `BLOB` payloads.
- Automatic conversion of every 7.0 structure into a first-class Gramps field.
  Preservation with an explicit warning is preferred over lossy guesses.

## Fixtures and tests

Synthetic 7.0 fixtures live in `tests/fixtures/gedcom7/files`:

- `core.ged` — `SNOTE`, `UID`, typed `EXID`, `SCHMA`, `ASSO.ROLE`,
  `DATE.PHRASE`, `NO`, `MIME`/`LANG`/`TRAN`, `OBJE.FILE` with MIME `FORM`,
  `TITL`, `TRAN`, `CROP`, and `@VOID@`.
- `conc_char.ged` — legacy `CONC`, `CHAR`, and `GEDC.FORM` handling.
- `extensions.ged` — `SCHMA.TAG` and an extension tag.
- `dual_year.ged` — dual-year compatibility.
- `invalid_utf8.ged` and `utf16.ged` — required UTF-8 enforcement.

Run them with:

```bash
pytest tests/test_gedcom7.py tests/test_tree_model_gedcom7.py -q
```
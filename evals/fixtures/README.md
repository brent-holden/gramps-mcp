# Eval fixtures

`fake_tree.json` is the deterministic Gramps Web fixture used by the fake
backend.  Its names and facts come from `tests/fixtures/integration.ged`.
Handles are canonicalized (`h_person_1`, `h_source_1`, ...) so scenarios never
hardcode a real Gramps handle.

The `source_sha256` field ties the fixture to the GEDCOM file.  If the GEDCOM
changes, `python -m evals validate-scenarios` fails until the fixture is
recaptured.

## Recapture and verify

Against the disposable integration stack (after importing `integration.ged`):

```bash
python scripts/capture-eval-fixture.py
python scripts/capture-eval-fixture.py --verify
```

The capture script:

1. Reads every object type, both raw and with `profile=self`.
2. Canonicalizes handles deterministically and rewrites references.
3. Captures scenario searches, living status, relationships, timelines, and
   redacted/full exports for diagnostics.
4. Writes `objects`, `raw_objects`, `living`, and `captures`.

`--verify` compares a stable fingerprint of the scenario-relevant records.
Unrelated Gramps Web metadata is intentionally excluded so version-specific
fields do not create false drift.  The weekly integration workflow runs
`--verify` to catch real changes in the imported tree.
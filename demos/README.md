# Terminal demos

Seven deterministic terminal walkthroughs of Gramps MCP. Every session runs
the real MCP server in-process against `evals/fake_backend.py` with the
synthetic `evals/fixtures/fake_tree.json` tree. No network, Gramps Web
instance, real credentials, or real family data is used. The harness scrubs
all ambient `GRAMPS_*`/`GRAMPS_MCP_*` settings before importing server code,
so caller configuration cannot change the output.

| Demo | What it shows | Cast | Rendered |
|---|---|---|---|
| Install | venv install, Claude Code registration, `gramps-mcp-doctor` | [install.cast](install.cast) | [install.svg](install.svg) |
| Search | `gramps_search` for a person, with opaque handles | [search.cast](search.cast) | [search.svg](search.svg) |
| Evidence | `gramps_get_person_evidence` plus `gramps_find_evidence_conflicts` | [evidence.cast](evidence.cast) | [evidence.svg](evidence.svg) |
| Privacy mode | `redact` mode replacing a living person's name | [privacy-mode.cast](privacy-mode.cast) | [privacy-mode.svg](privacy-mode.svg) |
| Dry-run writes | `gramps_create_note` / `gramps_update_note` previews and an unchanged record | [dry-run-writes.cast](dry-run-writes.cast) | [dry-run-writes.svg](dry-run-writes.svg) |
| Undo | A journaled note create followed by `gramps_undo_write_batch` | [undo.cast](undo.cast) | [undo.svg](undo.svg) |
| GEDCOM diff | `gramps_compare_gedcom`, change inspection, and a dry-run apply | [gedcom-diff.cast](gedcom-diff.cast) | [gedcom-diff.svg](gedcom-diff.svg) |

## Regenerate

From the repository root, with the development environment installed:

```bash
.venv/bin/python scripts/record-demos.py
```

Check that the committed assets are current, parseable, and free of
secret/private markers:

```bash
.venv/bin/python scripts/record-demos.py --check
```

`--output-dir PATH` writes to another directory; `--scenario NAME` records a
single scenario for debugging.

## Format and determinism

- Casts are [asciinema v2](https://docs.asciinema.org/manual/asciicast/v2/) JSON.
  Play one with `asciinema play demos/search.cast`.
- SVGs are rendered locally by `scripts/record-demos.py`; no asciinema binary,
  browser, or network access is required. Open them in any browser.
- The harness freezes timestamps, seeds opaque IDs, uses the reserved
  `https://gramps.example.com` URL, and normalizes run-specific timestamps.
  Two independent regenerations are byte-identical.
- `mcp call TOOL '{...}'` is a compact notation for an MCP tool invocation.
  The JSON below each command is the real structured result from the server,
  projected to the fields that matter for the walkthrough. Install commands
  are abbreviated; the [quickstarts](../docs/quickstarts/) are authoritative.
- The undo demo passes `force=true` because the fake backend has no verified
  tree identity. Real deployments should prefer the normal verified path.

Produced video tutorials are a separate, deferred work item. These assets are
scripted terminal recordings only.
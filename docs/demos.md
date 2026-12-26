# Terminal demos

Seven scripted terminal walkthroughs show the final behavior of install,
search, evidence, privacy mode, dry-run writes, undo, and GEDCOM diff. They
are fully local and deterministic: the real MCP server runs against the
synthetic eval fixture, with no network, Gramps Web instance, real
credentials, or real family data.

The assets live in the repository's
[`demos/`](https://github.com/brent-holden/gramps-web-mcp/tree/main/demos)
directory. Each scenario has an asciinema v2 cast and a rendered SVG.

| Demo | What it shows | Cast | Rendered |
|---|---|---|---|
| Install | venv install, Claude Code registration, doctor output | [install.cast](https://github.com/brent-holden/gramps-web-mcp/blob/main/demos/install.cast) | [install.svg](https://github.com/brent-holden/gramps-web-mcp/blob/main/demos/install.svg) |
| Search | `gramps_search` with opaque handles | [search.cast](https://github.com/brent-holden/gramps-web-mcp/blob/main/demos/search.cast) | [search.svg](https://github.com/brent-holden/gramps-web-mcp/blob/main/demos/search.svg) |
| Evidence | Cited facts and conflicting birth evidence | [evidence.cast](https://github.com/brent-holden/gramps-web-mcp/blob/main/demos/evidence.cast) | [evidence.svg](https://github.com/brent-holden/gramps-web-mcp/blob/main/demos/evidence.svg) |
| Privacy mode | Living-person redaction under `redact` mode | [privacy-mode.cast](https://github.com/brent-holden/gramps-web-mcp/blob/main/demos/privacy-mode.cast) | [privacy-mode.svg](https://github.com/brent-holden/gramps-web-mcp/blob/main/demos/privacy-mode.svg) |
| Dry-run writes | Preview create/update without mutating the tree | [dry-run-writes.cast](https://github.com/brent-holden/gramps-web-mcp/blob/main/demos/dry-run-writes.cast) | [dry-run-writes.svg](https://github.com/brent-holden/gramps-web-mcp/blob/main/demos/dry-run-writes.svg) |
| Undo | Journaled create followed by `gramps_undo_write_batch` | [undo.cast](https://github.com/brent-holden/gramps-web-mcp/blob/main/demos/undo.cast) | [undo.svg](https://github.com/brent-holden/gramps-web-mcp/blob/main/demos/undo.svg) |
| GEDCOM diff | Compare, inspect changes, and dry-run apply | [gedcom-diff.cast](https://github.com/brent-holden/gramps-web-mcp/blob/main/demos/gedcom-diff.cast) | [gedcom-diff.svg](https://github.com/brent-holden/gramps-web-mcp/blob/main/demos/gedcom-diff.svg) |

## Regenerate locally

```bash
python -m pip install -e '.[dev]'
python scripts/record-demos.py          # rewrite demos/
python scripts/record-demos.py --check  # verify without writing
```

The check mode parses every cast, validates every SVG, and scans for
secret/private markers. Regeneration is byte-identical. See
[`demos/README.md`](https://github.com/brent-holden/gramps-web-mcp/blob/main/demos/README.md)
for format details and playback instructions.

Produced video tutorials are tracked separately and remain out of scope.
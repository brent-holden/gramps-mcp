# GEDCOM X fixtures

Synthetic, fictional GEDCOM X JSON documents authored for this project.
Every person, place, source, and event is invented; no real person or private
data is represented.  The files are dedicated to the public domain under CC0
(see `licenses/SYNTHETIC-CC0.txt`).

- `core.json` exercises the documented subset: persons, names, gender,
  identifiers, facts, places, a couple relationship, parent/child
  relationships, a source, a citation, a repository agent, a note, and the
  local family-grouping extension.
- `unsupported.json` deliberately contains top-level collections, members,
  and type URIs outside the subset.  Importers must report them explicitly
  rather than silently dropping them.
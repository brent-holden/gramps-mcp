from __future__ import annotations

import pytest
from hypothesis import given, settings, strategies as st

from gramps_mcp.gedcom import GedcomError, parse_gedcom
from gramps_mcp.tree_model import from_gedcom
from support.corpus import entry_path, iter_entries
from support.gedcom_strategies import mutated_bytes

# Mutation seeds are synthetic corpus files only.  Private/local corpora are
# never used for fuzzing or CI artifacts.
SEED_BYTES = tuple(
    entry_path(entry).read_bytes()[:4096]
    for entry in iter_entries()
    if entry["expected"] != "error"
)

pytestmark = pytest.mark.timeout(30)


@settings(max_examples=100)
@given(seed=st.sampled_from(SEED_BYTES), data=st.data())
def test_mutated_synthetic_inputs_are_controlled(seed, data):
    mutated = data.draw(mutated_bytes(seed=seed))
    assert len(mutated) <= 8192
    try:
        document = parse_gedcom(
            mutated,
            max_bytes=16_384,
            max_records=100,
            max_line_length=2_000,
            max_depth=20,
            max_warnings=50,
        )
    except GedcomError:
        return
    snapshot = from_gedcom(document)
    assert len(snapshot.records) <= 100
    assert len(snapshot.issues) <= 1_000


@pytest.mark.fuzz_long
@settings(max_examples=2_000, deadline=None)
@given(seed=st.sampled_from(SEED_BYTES), data=st.data())
def test_long_mutation_fuzz_budget(seed, data):
    mutated = data.draw(mutated_bytes(seed=seed))
    try:
        document = parse_gedcom(mutated, max_bytes=65_536, max_warnings=100)
    except GedcomError:
        return
    assert len(document.warnings) <= 100
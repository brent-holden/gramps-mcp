from __future__ import annotations

from hypothesis import given, settings

from gramps_mcp.gedcom import parse_gedcom
from gramps_mcp.tree_model import (
    build_gramps_payload,
    from_gedcom,
    from_gramps_objects,
    validate_payload,
)
from support.gedcom_emitter import emit_gedcom
from support.gedcom_strategies import tree_snapshots
from support.roundtrip import assert_roundtrip_equal


@settings(max_examples=50)
@given(snapshot=tree_snapshots())
def test_generated_records_survive_gramps_payload_roundtrip(snapshot):
    handle_map = {
        key: f"handle-{index}" for index, key in enumerate(sorted(snapshot.records))
    }
    objects: dict[str, list[dict]] = {}
    for record in snapshot.records.values():
        payload = build_gramps_payload(
            record, handle_map=handle_map, preserve_ids=True
        )
        validate_payload(record.object_type, payload)
        objects.setdefault(record.object_type, []).append(payload)
    rebuilt = from_gramps_objects(objects)
    assert_roundtrip_equal(snapshot, rebuilt)


@settings(max_examples=50)
@given(snapshot=tree_snapshots())
def test_generated_records_survive_test_emitter(snapshot):
    emitted = emit_gedcom(snapshot)
    reparsed = from_gedcom(parse_gedcom(emitted))
    assert_roundtrip_equal(snapshot, reparsed)
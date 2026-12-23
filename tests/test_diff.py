from __future__ import annotations

from typing import Any

from gramps_mcp.diff import (
    Change,
    Conflict,
    DiffOptions,
    DiffSession,
    FieldChange,
    build_apply_plan,
    classify_deletions,
    compare_snapshots,
    compute_impact,
    compute_plan_hash,
    diff_record,
    recompute_change,
    redact_change_for_output,
    redact_conflict_for_output,
    resolve_conflict,
)
from gramps_mcp.matching import MatchInfo, MatchPlan, match_records
from gramps_mcp.privacy import LIVING_NAME, PrivacyPolicy
from gramps_mcp.tree_model import CanonicalRecord, TreeSnapshot


def date(year: int, month: int = 1, day: int = 1) -> dict[str, Any]:
    return {
        "_class": "Date",
        "calendar": 0,
        "dateval": [day, month, year, False],
        "modifier": 0,
        "quality": 0,
    }


def person_record(
    key: str,
    given: str,
    surname: str,
    *,
    handle: str | None = None,
    gramps_id: str | None = None,
    birth: dict[str, Any] | None = None,
    death: dict[str, Any] | None = None,
    private: bool = False,
    notes: list[str] | None = None,
    events: list[str] | None = None,
) -> CanonicalRecord:
    facts: dict[str, Any] = {}
    if birth is not None:
        facts["birth"] = {"date": birth, "place": ""}
    if death is not None:
        facts["death"] = {"date": death, "place": ""}
    return CanonicalRecord(
        key=key,
        object_type="person",
        handle=handle,
        gramps_id=gramps_id,
        private=private,
        data={
            "primary_name": {
                "_class": "Name",
                "first_name": given,
                "surname_list": [{"_class": "Surname", "surname": surname}],
            },
            "alternate_names": [],
            "gender": 1,
            "private": private,
            "event_ref_list": [],
            "family_list": [],
            "parent_family_list": [],
            "note_list": [],
            "citation_list": [],
            "media_list": [],
            "tag_list": [],
        },
        refs={
            "event_ref_list": list(events or []),
            "note_list": list(notes or []),
            "family_list": [],
            "parent_family_list": [],
            "citation_list": [],
            "media_list": [],
        },
        facts=facts,
    )


def test_add_update_delete_noop_classification():
    incoming = TreeSnapshot(
        records={
            "person:I1": person_record(
                "person:I1", "John", "Smith", gramps_id="I1", birth=date(1900)
            ),
            "person:I2": person_record(
                "person:I2", "New", "Person", gramps_id="I2"
            ),
        }
    )
    current = TreeSnapshot(
        records={
            "person:h1": person_record(
                "person:h1",
                "Johnny",
                "Smith",
                handle="h1",
                gramps_id="I1",
                birth=date(1900),
            ),
            "person:h3": person_record(
                "person:h3", "Gone", "Person", handle="h3", gramps_id="I3"
            ),
        }
    )
    matches = match_records(incoming, current)
    patch = compare_snapshots(
        incoming, current, matches, options=DiffOptions(source_mode="patch")
    )
    actions = {change.incoming_key or change.current_key: change.action for change in patch.changes}
    assert actions["person:I1"] == "update"
    assert actions["person:I2"] == "add"
    assert "person:h3" not in actions

    full = compare_snapshots(
        incoming,
        current,
        matches,
        options=DiffOptions(
            source_mode="full",
            deletion_min_match_ratio=0.4,
            protect_living=False,
        ),
    )
    full_actions = {
        change.incoming_key or change.current_key: change.action
        for change in full.changes
    }
    assert full_actions["person:h3"] == "delete"


def test_scalar_conflict_list_union_and_empty_incoming_preservation():
    current = person_record(
        "person:h1",
        "John",
        "Smith",
        handle="h1",
        notes=["note:n1"],
    )
    incoming = person_record(
        "person:I1",
        "Johnny",
        "Smith",
        notes=["note:n1", "note:n2"],
    )
    change, conflicts = diff_record(incoming, current)
    name_field = next(field for field in change.fields if field.path == "primary_name")
    assert name_field.kind == "conflict"
    assert any(conflict.path == "primary_name" for conflict in conflicts)
    note_field = next(field for field in change.fields if field.path == "note_list")
    assert note_field.kind == "add"
    assert note_field.resolved_value == ["note:n1", "note:n2"]

    # An empty incoming scalar must not erase a populated current value.
    incoming_empty = person_record("person:I1", "", "")
    change_empty, _ = diff_record(incoming_empty, current)
    empty_name = next(
        field for field in change_empty.fields if field.path == "primary_name"
    )
    assert empty_name.kind == "same"
    assert change_empty.action == "noop"


def test_date_precision_update_and_incompatible_conflict():
    current = CanonicalRecord(
        key="event:h1",
        object_type="event",
        handle="h1",
        data={
            "type": {"_class": "EventType", "string": "Birth"},
            "date": {
                "_class": "Date",
                "calendar": 0,
                "dateval": [0, 0, 1900, False],
                "modifier": 0,
                "quality": 0,
            },
            "description": "",
            "private": False,
        },
    )
    incoming = CanonicalRecord(
        key="event:E1",
        object_type="event",
        data={
            "type": {"_class": "EventType", "string": "Birth"},
            "date": date(1900, 1, 1),
            "description": "",
            "private": False,
        },
    )
    change, _ = diff_record(incoming, current)
    date_field = next(field for field in change.fields if field.path == "date")
    assert date_field.kind == "change"
    assert date_field.resolved_value == date(1900, 1, 1)

    incompatible = CanonicalRecord(
        key="event:E1",
        object_type="event",
        data={
            "type": {"_class": "EventType", "string": "Birth"},
            "date": date(1901, 1, 1),
            "description": "",
            "private": False,
        },
    )
    conflict_change, conflicts = diff_record(incompatible, current)
    date_conflict = next(
        field for field in conflict_change.fields if field.path == "date"
    )
    assert date_conflict.kind == "conflict"
    assert any(conflict.path == "date" for conflict in conflicts)


def test_patch_full_deletion_and_match_coverage_guard():
    incoming = TreeSnapshot(
        records={
            "person:I1": person_record("person:I1", "John", "Smith", gramps_id="I1")
        }
    )
    current = TreeSnapshot(
        records={
            "person:h1": person_record(
                "person:h1", "John", "Smith", handle="h1", gramps_id="I1"
            ),
            "person:h2": person_record(
                "person:h2", "Other", "Person", handle="h2", gramps_id="I2"
            ),
            "person:h3": person_record(
                "person:h3", "Third", "Person", handle="h3", gramps_id="I3"
            ),
        }
    )
    matches = match_records(incoming, current)
    # Only one of three current people matched: coverage 1/3 < 0.8.
    changes, warnings = classify_deletions(
        incoming, current, matches, options=DiffOptions(source_mode="full")
    )
    assert changes == []
    assert any("coverage" in warning for warning in warnings)

    high_coverage = MatchPlan(
        matches={
            "person:I1": MatchInfo(
                incoming_key="person:I1", current_key="person:h1", method="gramps_id"
            ),
            "person:I2": MatchInfo(
                incoming_key="person:I2", current_key="person:h2", method="gramps_id"
            ),
            "person:I3": MatchInfo(
                incoming_key="person:I3", current_key="person:h3", method="gramps_id"
            ),
        }
    )
    changes, _ = classify_deletions(
        incoming, current, high_coverage, options=DiffOptions(source_mode="full")
    )
    assert changes == []  # all current records are matched

    only_one_match = MatchPlan(
        matches={
            "person:I1": MatchInfo(
                incoming_key="person:I1", current_key="person:h1", method="gramps_id"
            )
        }
    )
    changes, _ = classify_deletions(
        incoming,
        current,
        only_one_match,
        options=DiffOptions(
            source_mode="full",
            deletion_min_match_ratio=0.3,
            protect_living=False,
        ),
    )
    assert {change.current_key for change in changes} == {"person:h2", "person:h3"}


def test_private_and_living_deletion_protection():
    incoming = TreeSnapshot(records={})
    current = TreeSnapshot(
        records={
            "source:private": CanonicalRecord(
                key="source:private",
                object_type="source",
                handle="sp",
                private=True,
                data={"title": "Private", "private": True},
            ),
            "person:living": person_record(
                "person:living", "Living", "Person", handle="pl"
            ),
            "person:dead": person_record(
                "person:dead",
                "Dead",
                "Person",
                handle="pd",
                death=date(1900),
            ),
        }
    )
    changes, warnings = classify_deletions(
        incoming,
        current,
        MatchPlan(),
        options=DiffOptions(
            source_mode="full",
            deletion_min_match_ratio=0.0,
            deletion_types=("source", "person"),
        ),
    )
    assert {change.current_key for change in changes} == {"person:dead"}
    assert any("private" in warning for warning in warnings)
    assert any("living" in warning for warning in warnings)


def test_identity_unmatch_rematch_and_reference_recomputation():
    incoming = TreeSnapshot(
        records={
            "person:I1": person_record(
                "person:I1", "John", "Smith", gramps_id="I1", events=["event:E1"]
            ),
            "event:E1": CanonicalRecord(
                key="event:E1",
                object_type="event",
                data={
                    "type": {"_class": "EventType", "string": "Birth"},
                    "date": date(1900),
                    "description": "",
                    "private": False,
                },
            ),
        }
    )
    current = TreeSnapshot(
        records={
            "person:h1": person_record(
                "person:h1",
                "Johnny",
                "Smith",
                handle="h1",
                gramps_id="I1",
                events=["event:h10"],
            ),
            "event:h10": CanonicalRecord(
                key="event:h10",
                object_type="event",
                handle="h10",
                data={
                    "type": {"_class": "EventType", "string": "Birth"},
                    "date": date(1900),
                    "description": "",
                    "private": False,
                },
            ),
        }
    )
    matches = match_records(incoming, current)
    result = compare_snapshots(
        incoming, current, matches, options=DiffOptions(source_mode="patch")
    )
    session = DiffSession(
        id="diff_0123456789abcdef",
        created_at="now",
        updated_at="now",
        options=DiffOptions().to_dict(),
    )
    session.changes = result.changes
    session.conflicts = result.conflicts
    session.incoming_snapshot = incoming
    session.current_snapshot = current
    change = next(change for change in session.changes if change.object_type == "person")
    assert change.action == "update"

    unmatched = resolve_conflict(
        session, {"change_id": change.id, "action": "unmatch"}
    )
    assert unmatched.action == "add"
    assert unmatched.handle is None
    assert unmatched.current_key is None

    rematched = resolve_conflict(
        session,
        {
            "change_id": change.id,
            "action": "match",
            "target_handle": "h1",
        },
    )
    assert rematched.action == "update"
    assert rematched.current_key == "person:h1"
    assert rematched.handle == "h1"

    recomputed = recompute_change(session, "person:I1", "h1")
    assert recomputed.current_key == "person:h1"


def test_apply_plan_ordering_stable_handles_and_hash_changes():
    changes = [
        Change(
            id=f"chg_{index:016x}",
            action="add",
            object_type=object_type,
            incoming_key=f"{object_type}:{index}",
            planned_handle=f"handle{index:016x}",
            payload={"handle": f"handle{index:016x}"},
            selected=True,
        )
        for index, object_type in enumerate(
            ["family", "person", "event", "place", "source", "repository"]
        )
    ]
    session = DiffSession(
        id="diff_0123456789abcdef",
        created_at="now",
        updated_at="now",
        options=DiffOptions().to_dict(),
        changes=changes,
    )
    plan = build_apply_plan(session)
    assert [operation.object_type for operation in plan.operations] == [
        "repository",
        "source",
        "place",
        "event",
        "person",
        "family",
    ]
    first_handles = [operation.planned_handle for operation in plan.operations]
    second_plan = build_apply_plan(session)
    assert [operation.planned_handle for operation in second_plan.operations] == first_handles

    original_hash = compute_plan_hash(session)
    session.revision += 1
    assert compute_plan_hash(session) != original_hash

    # Resolving a field changes the payload and therefore the plan hash.
    session.changes[0].payload = {"handle": "changed"}
    assert compute_plan_hash(session) != original_hash


def test_compute_impact_counts_references():
    snapshot = TreeSnapshot(
        records={
            "person:p1": CanonicalRecord(
                key="person:p1",
                object_type="person",
                refs={"note_list": ["note:n1"]},
            ),
            "family:f1": CanonicalRecord(
                key="family:f1",
                object_type="family",
                refs={"child_ref_list": ["person:p1"]},
            ),
            "note:n1": CanonicalRecord(key="note:n1", object_type="note"),
        }
    )
    impact = compute_impact(snapshot, "person:p1")
    assert impact["counts"] == {"family": 1}
    assert impact["total"] == 1

def test_record_skip_requires_cascade_and_select_action():
    parent = Change(
        id="chg_0000000000000001",
        action="add",
        object_type="source",
        incoming_key="source:S1",
        selected=True,
    )
    child = Change(
        id="chg_0000000000000002",
        action="add",
        object_type="citation",
        incoming_key="citation:C1",
        dependencies=["source:S1"],
        selected=True,
    )
    session = DiffSession(
        id="diff_0123456789abcdef",
        created_at="now",
        updated_at="now",
        changes=[parent, child],
    )
    try:
        resolve_conflict(
            session, {"change_id": parent.id, "action": "skip"}
        )
    except ValueError as exc:
        assert "cascade" in str(exc)
    else:
        raise AssertionError("skip without cascade should fail")
    resolve_conflict(
        session,
        {"change_id": parent.id, "action": "skip", "cascade": True},
    )
    assert parent.selected is False
    assert child.selected is False
    assert child.status == "skipped"

    resolve_conflict(session, {"change_id": parent.id, "action": "select"})
    assert parent.selected is True


def test_gramps_read_defaults_do_not_conflict_with_gedcom_values():
    from gramps_mcp.diff import _diff_equal

    gramps_name = {
        "date": {
            "calendar": 0,
            "dateval": [0, 0, 0, False],
            "modifier": 0,
            "newyear": 0,
            "quality": 0,
            "sortval": 0,
            "year": 0,
        },
        "display_as": 0,
        "first_name": "John",
        "private": False,
        "sort_as": 0,
        "surname_list": [{"origintype": "", "primary": True, "surname": "Smith"}],
        "type": "Birth Name",
    }
    gedcom_name = {
        "_class": "Name",
        "first_name": "John",
        "surname_list": [{"_class": "Surname", "surname": "Smith"}],
    }
    assert _diff_equal(gramps_name, gedcom_name)
    assert _diff_equal(
        {"string": "Evidence note"},
        {"_class": "StyledText", "string": "Evidence note", "tags": []},
    )
    assert not _diff_equal(gedcom_name, {**gedcom_name, "first_name": "Jack"})

    current = CanonicalRecord(
        key="note:n1",
        object_type="note",
        handle="n1",
        data={"text": {"string": "Evidence note"}, "type": "Person Note"},
    )
    incoming = CanonicalRecord(
        key="note:N1",
        object_type="note",
        data={
            "text": {"_class": "StyledText", "string": "Evidence note", "tags": []},
            "type": {"_class": "NoteType", "string": "General"},
        },
    )
    change, conflicts = diff_record(
        incoming, current, match=MatchInfo(incoming_key="note:N1", current_key="note:n1")
    )
    assert change.action == "noop"
    assert conflicts == []


def test_diff_does_not_emit_canonical_fingerprints_for_raw_preflight():
    current = person_record(
        "person:h1", "John", "Smith", handle="h1", gramps_id="I1"
    )
    incoming = person_record("person:I1", "Johnny", "Smith", gramps_id="I1")
    change, _ = diff_record(incoming, current)
    # Raw preflight fills this from the same GET as the ETag.  A canonical
    # fingerprint would never match a raw Gramps object.
    assert change.base_fingerprint is None

    current_snapshot = TreeSnapshot(
        records={
            "source:s1": CanonicalRecord(
                key="source:s1",
                object_type="source",
                handle="s1",
                data={"title": "Source", "private": False},
            )
        }
    )
    deletions, _ = classify_deletions(
        TreeSnapshot(),
        current_snapshot,
        MatchPlan(),
        options=DiffOptions(
            source_mode="full",
            deletion_types=("source",),
            deletion_min_match_ratio=0.0,
        ),
    )
    assert deletions[0].base_fingerprint is None


def test_redaction_covers_base_conflicts_resolution_and_merge_values():
    change = Change(
        id="chg_0000000000000001",
        action="update",
        object_type="person",
        handle="p1",
        payload={
            "_class": "Person",
            "handle": "p1",
            "private": True,
            "primary_name": {"first_name": "Secret"},
        },
        fields=[
            FieldChange(
                path="primary_name",
                kind="conflict",
                current={"first_name": "Old"},
                incoming={"first_name": "New"},
                base={"first_name": "Old"},
                resolved_value={"first_name": "New"},
            )
        ],
        merge_plan={
            "values": {"primary_name": {"first_name": "Secret"}},
            "choices": {"primary_name": "titanic"},
        },
        resolution={
            "action": "custom",
            "values": {"primary_name": {"first_name": "Secret"}},
        },
    )
    policy = PrivacyPolicy(
        include_private=False, living="replace_complete_name"
    )
    redacted = redact_change_for_output(change, policy, living=True)
    assert redacted["payload"] is None
    assert redacted["redacted"] is True
    assert redacted["fields"][0]["base"] is None
    assert redacted["fields"][0]["current"] is None
    assert redacted["fields"][0]["incoming"] is None
    assert redacted["merge_plan"]["values"]["primary_name"] is None
    assert redacted["resolution"]["values"]["primary_name"] is None

    conflict = Conflict(
        id="cfl_0000000000000001",
        change_id=change.id,
        kind="field",
        path="primary_name",
        message="Name differs",
        candidates=[{"first_name": "Old"}, {"first_name": "New"}],
        resolution={"action": "custom", "value": {"first_name": "Secret"}},
    )
    redacted_conflict = redact_conflict_for_output(
        conflict, policy, living=True, object_type="person"
    )
    assert redacted_conflict["candidates"] == [LIVING_NAME, LIVING_NAME]
    assert redacted_conflict["resolution"]["value"] is None


def test_union_resolution_rejects_scalar_fields():
    change = Change(
        id="chg_0000000000000001",
        action="update",
        object_type="person",
        handle="p1",
        fields=[
            FieldChange(
                path="gender",
                kind="conflict",
                current=1,
                incoming=2,
                base=1,
            )
        ],
    )
    session = DiffSession(
        id="diff_0123456789abcdef",
        created_at="now",
        updated_at="now",
        changes=[change],
    )
    try:
        resolve_conflict(
            session,
            {"change_id": change.id, "action": "union", "path": "gender"},
        )
    except ValueError as exc:
        assert "list" in str(exc)
    else:
        raise AssertionError("union on a scalar field should fail")


def test_identity_create_and_unmatch_keep_stable_planned_handle():
    incoming = TreeSnapshot(
        records={
            "person:I1": person_record(
                "person:I1", "John", "Smith", gramps_id="I1"
            )
        }
    )
    current = TreeSnapshot(
        records={
            "person:h1": person_record(
                "person:h1",
                "Johnny",
                "Smith",
                handle="h1",
                gramps_id="I1",
            )
        }
    )
    matches = match_records(incoming, current)
    result = compare_snapshots(
        incoming, current, matches, options=DiffOptions(source_mode="patch")
    )
    session = DiffSession(
        id="diff_0123456789abcdef",
        created_at="now",
        updated_at="now",
        options=DiffOptions().to_dict(),
        changes=result.changes,
        conflicts=result.conflicts,
        incoming_snapshot=incoming,
        current_snapshot=current,
    )
    change = next(
        item for item in session.changes if item.object_type == "person"
    )
    assert change.action == "update"

    created = resolve_conflict(
        session, {"change_id": change.id, "action": "create"}
    )
    assert created.action == "add"
    assert created.handle is None
    assert created.current_key is None
    assert created.planned_handle
    assert created.payload["handle"] == created.planned_handle
    first_handle = created.planned_handle
    first_hash = compute_plan_hash(session)

    rematched = resolve_conflict(
        session,
        {
            "change_id": change.id,
            "action": "match",
            "target_handle": "h1",
        },
    )
    assert rematched.action == "update"
    assert rematched.handle == "h1"
    assert rematched.payload["handle"] == "h1"
    assert rematched.planned_handle == first_handle

    unmatched = resolve_conflict(
        session, {"change_id": change.id, "action": "unmatch"}
    )
    assert unmatched.action == "add"
    assert unmatched.planned_handle == first_handle
    assert unmatched.payload["handle"] == first_handle
    assert compute_plan_hash(session) == first_hash


def test_merge_update_same_survivor_is_incompatible():
    merge = Change(
        id="chg_0000000000000001",
        action="merge",
        object_type="person",
        handle="p1",
        merge_plan={
            "phoenix_handle": "p1",
            "titanic_handle": "p2",
        },
        selected=True,
    )
    update = Change(
        id="chg_0000000000000002",
        action="update",
        object_type="person",
        handle="p1",
        payload={"handle": "p1"},
        selected=True,
    )
    session = DiffSession(
        id="diff_0123456789abcdef",
        created_at="now",
        updated_at="now",
        changes=[merge, update],
    )
    plan = build_apply_plan(session)
    assert any(
        item["reason"] == "update_targets_merge_survivor"
        for item in plan.incompatible
    )


def _person_with_event_refs(
    key: str,
    *,
    handle: str | None,
    refs: list[str],
    metadata: list[dict[str, Any]],
) -> CanonicalRecord:
    return CanonicalRecord(
        key=key,
        object_type="person",
        handle=handle,
        data={
            "primary_name": {
                "_class": "Name",
                "first_name": "Test",
                "surname_list": [{"_class": "Surname", "surname": "Person"}],
            },
            "event_ref_list": metadata,
        },
        refs={"event_ref_list": refs},
    )


def test_object_ref_metadata_survives_reordering_and_union():
    current = _person_with_event_refs(
        "person:p1",
        handle="p1",
        refs=["event:e1", "event:e2"],
        metadata=[
            {"_class": "EventRef", "role": "Primary"},
            {"_class": "EventRef", "role": "Witness"},
        ],
    )
    # Same targets, reordered, with metadata aligned to the new order.
    reordered = _person_with_event_refs(
        "person:I1",
        handle=None,
        refs=["event:e2", "event:e1"],
        metadata=[
            {"_class": "EventRef", "role": "Witness"},
            {"_class": "EventRef", "role": "Primary"},
        ],
    )
    change, _ = diff_record(
        reordered,
        current,
        handle_map={
            "person:p1": "p1",
            "person:I1": "p1",
            "event:e1": "eh1",
            "event:e2": "eh2",
        },
    )
    assert change.action == "noop"

    role_change = _person_with_event_refs(
        "person:I1",
        handle=None,
        refs=["event:e1"],
        metadata=[{"_class": "EventRef", "role": "Witness"}],
    )
    current_one = _person_with_event_refs(
        "person:p1",
        handle="p1",
        refs=["event:e1"],
        metadata=[{"_class": "EventRef", "role": "Primary"}],
    )
    changed, _ = diff_record(
        role_change,
        current_one,
        handle_map={
            "person:p1": "p1",
            "person:I1": "p1",
            "event:e1": "eh1",
        },
    )
    assert changed.action == "update"
    field = next(
        item for item in changed.fields if item.path == "event_ref_list"
    )
    assert field.kind == "change"
    assert changed.payload["event_ref_list"][0]["role"] == "Witness"

    added_ref = _person_with_event_refs(
        "person:I1",
        handle=None,
        refs=["event:e1", "event:e2"],
        metadata=[
            {"_class": "EventRef", "role": "Primary"},
            {"_class": "EventRef", "role": "Witness"},
        ],
    )
    added, _ = diff_record(
        added_ref,
        current_one,
        handle_map={
            "person:p1": "p1",
            "person:I1": "p1",
            "event:e1": "eh1",
            "event:e2": "eh2",
        },
    )
    assert added.action == "update"
    roles = {
        entry["ref"]: entry.get("role")
        for entry in added.payload["event_ref_list"]
    }
    assert roles == {"eh1": "Primary", "eh2": "Witness"}


def test_lds_place_references_are_compared_and_applied():
    current = CanonicalRecord(
        key="person:p1",
        object_type="person",
        handle="p1",
        data={
            "primary_name": {
                "_class": "Name",
                "first_name": "Test",
                "surname_list": [{"_class": "Surname", "surname": "Person"}],
            },
            "lds_ord_list": [{"_class": "LdsOrd", "type": "Baptism"}],
        },
        refs={"lds_place_list": ["place:p1"]},
    )
    incoming = CanonicalRecord(
        key="person:I1",
        object_type="person",
        data={
            "primary_name": {
                "_class": "Name",
                "first_name": "Test",
                "surname_list": [{"_class": "Surname", "surname": "Person"}],
            },
            "lds_ord_list": [{"_class": "LdsOrd", "type": "Baptism"}],
        },
        refs={"lds_place_list": ["place:p2"]},
    )
    change, _ = diff_record(
        incoming,
        current,
        handle_map={
            "person:p1": "p1",
            "person:I1": "p1",
            "place:p1": "pl1",
            "place:p2": "pl2",
        },
    )
    assert change.action == "update"
    field = next(
        item for item in change.fields if item.path == "lds_ord_list"
    )
    assert field.kind == "change"
    assert change.payload["lds_ord_list"][0]["place"] == "pl2"


def test_lds_place_change_and_addition_stay_aligned():
    current = CanonicalRecord(
        key="person:p1",
        object_type="person",
        handle="p1",
        data={
            "lds_ord_list": [
                {"_class": "LdsOrd", "type": "Baptism"},
            ],
        },
        refs={"lds_place_list": ["place:p1"]},
    )
    incoming = CanonicalRecord(
        key="person:I1",
        object_type="person",
        data={
            "lds_ord_list": [
                {"_class": "LdsOrd", "type": "Baptism"},
                {"_class": "LdsOrd", "type": "Endowment"},
            ],
        },
        refs={"lds_place_list": ["place:p2", "place:p3"]},
    )
    change, _ = diff_record(
        incoming,
        current,
        handle_map={
            "person:p1": "p1",
            "person:I1": "p1",
            "place:p1": "pl1",
            "place:p2": "pl2",
            "place:p3": "pl3",
        },
    )
    assert change.action == "update"
    entries = change.payload["lds_ord_list"]
    assert len(entries) == 2
    assert entries[0]["type"] == "Baptism"
    assert entries[0]["place"] == "pl2"
    assert entries[1]["type"] == "Endowment"
    assert entries[1]["place"] == "pl3"

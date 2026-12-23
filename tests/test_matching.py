from __future__ import annotations

from typing import Any

from gramps_mcp.matching import (
    MatchOptions,
    assign_one_to_one,
    match_records,
    score_person,
)
from gramps_mcp.tree_model import CanonicalRecord, IdentifierSet, TreeSnapshot


def date(year: int, month: int = 1, day: int = 1) -> dict[str, Any]:
    return {
        "_class": "Date",
        "calendar": 0,
        "dateval": [day, month, year, False],
        "modifier": 0,
        "quality": 0,
    }


def person(
    key: str,
    given: str,
    surname: str,
    *,
    gramps_id: str | None = None,
    handle: str | None = None,
    xref: str | None = None,
    birth: dict[str, Any] | None = None,
    death: dict[str, Any] | None = None,
    birth_place: str = "",
    gender: int = 1,
    context: list[str] | None = None,
    refn: tuple[str, ...] = (),
    rin: tuple[str, ...] = (),
    uid: tuple[str, ...] = (),
) -> CanonicalRecord:
    facts: dict[str, Any] = {}
    if birth is not None:
        facts["birth"] = {"date": birth, "place": birth_place}
        facts["birth_year"] = birth["dateval"][2]
    if death is not None:
        facts["death"] = {"date": death, "place": ""}
        facts["death_year"] = death["dateval"][2]
    if context:
        facts["family_context"] = context
    return CanonicalRecord(
        key=key,
        object_type="person",
        xref=xref,
        handle=handle,
        gramps_id=gramps_id,
        identifiers=IdentifierSet(
            gramps_id=gramps_id, refn=refn, rin=rin, uid=uid
        ),
        data={
            "primary_name": {
                "_class": "Name",
                "first_name": given,
                "surname_list": [{"_class": "Surname", "surname": surname}],
            },
            "alternate_names": [],
            "gender": gender,
            "private": False,
        },
        facts=facts,
    )


def test_exact_gramps_id_match():
    incoming = TreeSnapshot(
        records={"person:I1": person("person:I1", "John", "Smith", gramps_id="I1")}
    )
    current = TreeSnapshot(
        records={
            "person:h1": person(
                "person:h1", "John", "Smith", gramps_id="I1", handle="h1"
            )
        }
    )
    plan = match_records(incoming, current)
    info = plan.matches["person:I1"]
    assert info.current_key == "person:h1"
    assert info.method == "gramps_id"
    assert info.confidence == "exact"
    assert plan.stats["matched"] == 1


def test_deterministic_id_sanity_check_creates_identity_conflict():
    incoming = TreeSnapshot(
        records={
            "person:I1": person(
                "person:I1",
                "John",
                "Smith",
                gramps_id="I1",
                birth=date(1900),
            )
        }
    )
    current = TreeSnapshot(
        records={
            "person:h1": person(
                "person:h1",
                "Completely",
                "Different",
                gramps_id="I1",
                handle="h1",
                birth=date(1800),
            )
        }
    )
    plan = match_records(incoming, current)
    info = plan.matches["person:I1"]
    assert info.current_key == "person:h1"
    assert info.conflict == "identity"
    assert any(conflict["kind"] == "identity" for conflict in plan.conflicts)


def test_refn_rin_uid_and_xref_matching():
    incoming = TreeSnapshot(
        records={
            "person:a": person("person:a", "A", "One", refn=("R1",)),
            "person:b": person("person:b", "B", "Two", rin=("RIN1",)),
            "person:c": person("person:c", "C", "Three", uid=("U1",)),
            "person:d": person("person:d", "D", "Four", xref="I4"),
        }
    )
    current = TreeSnapshot(
        records={
            "person:ha": person("person:ha", "A", "One", refn=("R1",), handle="ha"),
            "person:hb": person("person:hb", "B", "Two", rin=("RIN1",), handle="hb"),
            "person:hc": person("person:hc", "C", "Three", uid=("U1",), handle="hc"),
            "person:hd": person(
                "person:hd", "D", "Four", gramps_id="I4", handle="hd"
            ),
        }
    )
    plan = match_records(incoming, current)
    assert plan.matches["person:a"].method == "refn"
    assert plan.matches["person:b"].method == "rin"
    assert plan.matches["person:c"].method == "uid"
    assert plan.matches["person:d"].method == "xref"


def test_exact_source_and_place_keys():
    incoming = TreeSnapshot(
        records={
            "source:s1": CanonicalRecord(
                key="source:s1",
                object_type="source",
                data={"title": "Parish Register", "author": "A. Author"},
            ),
            "place:p1": CanonicalRecord(
                key="place:p1",
                object_type="place",
                data={
                    "name": {"_class": "PlaceName", "value": "Boston"},
                    "lat": "42.3",
                    "long": "-71.0",
                },
            ),
        }
    )
    current = TreeSnapshot(
        records={
            "source:hs": CanonicalRecord(
                key="source:hs",
                object_type="source",
                handle="hs",
                data={"title": "Parish Register", "author": "A. Author"},
            ),
            "place:hp": CanonicalRecord(
                key="place:hp",
                object_type="place",
                handle="hp",
                data={
                    "name": {"_class": "PlaceName", "value": "Boston"},
                    "lat": "42.3",
                    "long": "-71.0",
                },
            ),
        }
    )
    plan = match_records(incoming, current)
    assert plan.matches["source:s1"].method == "exact_source"
    assert plan.matches["place:p1"].method == "exact_place"


def test_fuzzy_person_accents_and_name_variants():
    incoming = TreeSnapshot(
        records={
            "person:I1": person(
                "person:I1",
                "José",
                "Müller",
                birth=date(1900),
                birth_place="München",
            )
        }
    )
    current = TreeSnapshot(
        records={
            "person:h1": person(
                "person:h1",
                "Jose",
                "Muller",
                birth=date(1900),
                birth_place="Munchen",
                handle="h1",
            )
        }
    )
    plan = match_records(incoming, current)
    info = plan.matches["person:I1"]
    assert info.current_key == "person:h1"
    assert info.method == "fuzzy_person"
    assert info.score >= 0.93
    assert info.confidence == "auto"


def test_non_latin_names_are_not_conflated():
    incoming = TreeSnapshot(
        records={
            "person:I1": person(
                "person:I1", "Владимир", "Петров", birth=date(1900)
            )
        }
    )
    current = TreeSnapshot(
        records={
            "person:h1": person(
                "person:h1", "Владимир", "Петров", birth=date(1900), handle="h1"
            ),
            "person:h2": person(
                "person:h2", "Иван", "Сидоров", birth=date(1900), handle="h2"
            ),
        }
    )
    plan = match_records(incoming, current)
    assert plan.matches["person:I1"].current_key == "person:h1"


def test_missing_dates_require_review_even_with_identical_names():
    incoming = TreeSnapshot(
        records={"person:I1": person("person:I1", "John", "Smith")}
    )
    current = TreeSnapshot(
        records={
            "person:h1": person("person:h1", "John", "Smith", handle="h1")
        }
    )
    plan = match_records(incoming, current)
    info = plan.matches["person:I1"]
    # Names alone score 1.0, but there is no strong feature, so the match
    # must not be automatic.
    assert info.current_key is None
    assert info.conflict == "identity"
    assert info.score >= 0.82


def test_same_name_different_birth_date_is_rejected():
    incoming = TreeSnapshot(
        records={
            "person:I1": person("person:I1", "John", "Smith", birth=date(1900))
        }
    )
    current = TreeSnapshot(
        records={
            "person:h1": person(
                "person:h1", "John", "Smith", birth=date(1950), handle="h1"
            )
        }
    )
    plan = match_records(incoming, current)
    assert "person:I1" not in plan.matches
    assert "person:I1" in plan.unmatched_incoming


def test_ambiguous_twins_fail_margin_requirement():
    incoming = TreeSnapshot(
        records={
            "person:I1": person("person:I1", "Twin", "Person", birth=date(1900))
        }
    )
    current = TreeSnapshot(
        records={
            "person:h1": person(
                "person:h1", "Twin", "Person", birth=date(1900), handle="h1"
            ),
            "person:h2": person(
                "person:h2", "Twin", "Person", birth=date(1900), handle="h2"
            ),
        }
    )
    plan = match_records(incoming, current)
    info = plan.matches["person:I1"]
    assert info.current_key is None
    assert info.conflict == "identity"
    assert len(info.candidates) == 2


def test_one_to_one_assignment_and_duplicate_identity():
    incoming = TreeSnapshot(
        records={
            "person:a": person("person:a", "Same", "Person", birth=date(1900)),
            "person:b": person("person:b", "Same", "Person", birth=date(1900)),
        }
    )
    current = TreeSnapshot(
        records={
            "person:h1": person(
                "person:h1", "Same", "Person", birth=date(1900), handle="h1"
            )
        }
    )
    plan = match_records(incoming, current)
    matched = [
        key for key, info in plan.matches.items() if info.current_key == "person:h1"
    ]
    assert len(matched) == 1
    duplicate = next(
        info for info in plan.matches.values() if info.conflict == "duplicate_identity"
    )
    assert duplicate.current_key is None
    assert any(
        conflict["kind"] == "duplicate_identity" for conflict in plan.conflicts
    )


def test_assign_one_to_one_is_stable_and_greedy():
    from gramps_mcp.matching import MatchCandidate

    candidates = [
        MatchCandidate("in:a", "cur:1", 0.9, "fuzzy"),
        MatchCandidate("in:a", "cur:2", 0.8, "fuzzy"),
        MatchCandidate("in:b", "cur:1", 0.85, "fuzzy"),
        MatchCandidate("in:b", "cur:2", 0.84, "fuzzy"),
    ]
    assignments, conflicts = assign_one_to_one(candidates)
    assert assignments["in:a"].current_key == "cur:1"
    assert assignments["in:b"].current_key == "cur:2"
    assert conflicts == []


def test_family_matching_from_matched_parents_and_children():
    incoming = TreeSnapshot(
        records={
            "person:f": person("person:f", "Father", "Smith", gramps_id="I1"),
            "person:m": person("person:m", "Mother", "Jones", gramps_id="I2"),
            "person:c": person("person:c", "Child", "Smith", gramps_id="I3"),
            "family:F1": CanonicalRecord(
                key="family:F1",
                object_type="family",
                data={"type": {"_class": "FamilyType", "string": "Married"}},
                refs={
                    "father_handle": ["person:f"],
                    "mother_handle": ["person:m"],
                    "child_ref_list": ["person:c"],
                },
            ),
        }
    )
    current = TreeSnapshot(
        records={
            "person:hf": person("person:hf", "Father", "Smith", gramps_id="I1", handle="hf"),
            "person:hm": person("person:hm", "Mother", "Jones", gramps_id="I2", handle="hm"),
            "person:hc": person("person:hc", "Child", "Smith", gramps_id="I3", handle="hc"),
            "family:hfam": CanonicalRecord(
                key="family:hfam",
                object_type="family",
                handle="hfam",
                data={"type": {"_class": "FamilyType", "string": "Married"}},
                refs={
                    "father_handle": ["person:hf"],
                    "mother_handle": ["person:hm"],
                    "child_ref_list": ["person:hc"],
                },
            ),
        }
    )
    plan = match_records(incoming, current)
    info = plan.matches["family:F1"]
    assert info.current_key == "family:hfam"
    assert info.method == "family"
    assert info.score >= 0.93


def test_event_matching_multiple_same_type_events():
    incoming_person = person("person:I1", "John", "Smith", gramps_id="I1")
    incoming_person.refs["event_ref_list"] = ["event:E1", "event:E2"]
    current_person = person(
        "person:h1", "John", "Smith", gramps_id="I1", handle="h1"
    )
    current_person.refs["event_ref_list"] = ["event:h10", "event:h11"]
    incoming_events = {
        "event:E1": CanonicalRecord(
            key="event:E1",
            object_type="event",
            data={
                "type": {"_class": "EventType", "string": "Birth"},
                "date": date(1900),
                "description": "",
            },
            facts={"place": "Boston"},
        ),
        "event:E2": CanonicalRecord(
            key="event:E2",
            object_type="event",
            data={
                "type": {"_class": "EventType", "string": "Death"},
                "date": date(1970),
                "description": "",
            },
            facts={"place": "Boston"},
        ),
    }
    current_events = {
        "event:h10": CanonicalRecord(
            key="event:h10",
            object_type="event",
            handle="h10",
            data={
                "type": {"_class": "EventType", "string": "Birth"},
                "date": date(1900),
                "description": "",
            },
            facts={"place": "Boston"},
        ),
        "event:h11": CanonicalRecord(
            key="event:h11",
            object_type="event",
            handle="h11",
            data={
                "type": {"_class": "EventType", "string": "Death"},
                "date": date(1970),
                "description": "",
            },
            facts={"place": "Boston"},
        ),
    }
    incoming = TreeSnapshot(
        records={"person:I1": incoming_person, **incoming_events}
    )
    current = TreeSnapshot(
        records={"person:h1": current_person, **current_events}
    )
    plan = match_records(incoming, current)
    assert plan.matches["event:E1"].current_key == "event:h10"
    assert plan.matches["event:E2"].current_key == "event:h11"
    assert plan.matches["event:E1"].method == "event_in_parent"


def test_candidate_limit_and_deterministic_order():
    incoming = TreeSnapshot(
        records={
            "person:I1": person("person:I1", "John", "Smith", birth=date(1900))
        }
    )
    current = TreeSnapshot(
        records={
            f"person:h{i}": person(
                f"person:h{i}",
                "John",
                "Smith",
                birth=date(1900),
                handle=f"h{i}",
            )
            for i in range(5)
        }
    )
    options = MatchOptions(max_candidates=2)
    plan = match_records(incoming, current, options=options)
    info = plan.matches["person:I1"]
    assert len(info.candidates) <= 2
    # All scores are equal, so the lowest current key wins deterministically.
    assert info.candidates[0].current_key == "person:h0"


def test_score_person_weights_and_missing_feature_renormalization():
    left = person("person:a", "John", "Smith", birth=date(1900), gender=1)
    right = person("person:b", "John", "Smith", birth=date(1900), gender=1)
    score, features = score_person(left, right)
    assert features["surname"] == 1.0
    assert features["given"] == 1.0
    assert features["birth"] == 1.0
    assert features["gender"] == 1.0
    assert score == 1.0

    no_dates_left = person("person:a", "John", "Smith")
    no_dates_right = person("person:b", "John", "Smith")
    score_without_dates, features_without_dates = score_person(
        no_dates_left, no_dates_right
    )
    assert "birth" not in features_without_dates
    assert score_without_dates == 1.0

def test_event_date_identity_ignores_derived_fields_and_unique_type_matches():
    incoming_person = person("person:I1", "John", "Smith", gramps_id="I1")
    incoming_person.refs["event_ref_list"] = ["event:E1", "event:E2"]
    current_person = person(
        "person:h1", "John", "Smith", gramps_id="I1", handle="h1"
    )
    current_person.refs["event_ref_list"] = ["event:h10", "event:h11"]
    gramps_read_date = {
        **date(1925, 3, 3),
        "newyear": 0,
        "sortval": 2424213,
        "text": "3 MAR 1925",
        "year": 1925,
    }
    incoming = TreeSnapshot(
        records={
            "person:I1": incoming_person,
            "event:E1": CanonicalRecord(
                key="event:E1",
                object_type="event",
                data={
                    "type": {"_class": "EventType", "string": "Birth"},
                    "date": date(1925, 3, 3),
                },
            ),
            "event:E2": CanonicalRecord(
                key="event:E2",
                object_type="event",
                data={
                    "type": {"_class": "EventType", "string": "Custom Fact"},
                    "date": None,
                },
            ),
        }
    )
    current = TreeSnapshot(
        records={
            "person:h1": current_person,
            "event:h10": CanonicalRecord(
                key="event:h10",
                object_type="event",
                handle="h10",
                data={"type": "Birth", "date": gramps_read_date},
            ),
            "event:h11": CanonicalRecord(
                key="event:h11",
                object_type="event",
                handle="h11",
                data={"type": "Custom Fact", "date": None},
            ),
        }
    )
    plan = match_records(incoming, current)
    assert plan.matches["event:E1"].current_key == "event:h10"
    assert plan.matches["event:E1"].features["date"] == 1.0
    assert plan.matches["event:E2"].current_key == "event:h11"
    assert plan.matches["event:E2"].conflict is None


def test_deterministic_lookups_require_matching_object_type():
    incoming = TreeSnapshot(
        records={
            "person:I1": person(
                "person:I1", "John", "Smith", gramps_id="X1", refn=("R1",)
            ),
            "person:I2": person("person:I2", "Jane", "Doe", xref="H1"),
        }
    )
    current = TreeSnapshot(
        records={
            # Same Gramps ID and REFN, but the wrong object type.
            "source:S1": CanonicalRecord(
                key="source:S1",
                object_type="source",
                gramps_id="X1",
                identifiers=IdentifierSet(gramps_id="X1", refn=("R1",)),
                data={"title": "Source"},
            ),
            # Same handle and Gramps ID as the XREF, wrong type.
            "source:H1": CanonicalRecord(
                key="source:H1",
                object_type="source",
                handle="H1",
                gramps_id="H1",
                data={"title": "Another source"},
            ),
            "person:P1": person(
                "person:P1", "Other", "Person", gramps_id="P1", handle="P1"
            ),
        }
    )
    plan = match_records(incoming, current)
    assert "person:I1" not in plan.matches
    assert "person:I2" not in plan.matches
    assert set(plan.unmatched_incoming) == {"person:I1", "person:I2"}


def test_reused_gramps_id_with_strong_name_conflict_and_no_dates():
    incoming = TreeSnapshot(
        records={
            "person:I1": person("person:I1", "John", "Smith", gramps_id="I1")
        }
    )
    current = TreeSnapshot(
        records={
            "person:h1": person(
                "person:h1",
                "Completely",
                "Different",
                gramps_id="I1",
                handle="h1",
            )
        }
    )
    plan = match_records(incoming, current)
    info = plan.matches["person:I1"]
    assert info.current_key == "person:h1"
    assert info.conflict == "identity"
    assert info.confidence == "review"


def test_family_type_alone_does_not_auto_match_unrelated_families():
    incoming = TreeSnapshot(
        records={
            "family:F1": CanonicalRecord(
                key="family:F1",
                object_type="family",
                data={"type": {"_class": "FamilyType", "string": "Married"}},
            )
        }
    )
    current = TreeSnapshot(
        records={
            "family:F2": CanonicalRecord(
                key="family:F2",
                object_type="family",
                handle="F2",
                data={"type": {"_class": "FamilyType", "string": "Married"}},
            )
        }
    )
    plan = match_records(incoming, current)
    assert "family:F1" not in plan.matches
    assert "family:F1" in plan.unmatched_incoming

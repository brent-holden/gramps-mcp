from __future__ import annotations

import json

import pytest

from gramps_mcp.gedcom import parse_gedcom
from gramps_mcp.tree_model import (
    CanonicalRecord,
    IdentifierSet,
    TreeSnapshot,
    build_gramps_payload,
    from_gedcom,
    from_gramps_objects,
    validate_payload,
)
from support.corpus import entry_path, golden_path, iter_entries
from support.gedcom_emitter import emit_gedcom
from support.roundtrip import (
    DEFAULT_ALLOWLIST,
    LIVE_GEDCOM_ALLOWLIST,
    assert_roundtrip_equal,
    compare_projections,
    pair_records,
    project_snapshot,
)


def _corpus_snapshot(entry_id: str) -> TreeSnapshot:
    entry = next(item for item in iter_entries() if item["id"] == entry_id)
    return from_gedcom(parse_gedcom(entry_path(entry).read_bytes()))


@pytest.mark.parametrize(
    "entry",
    [entry for entry in iter_entries() if entry["expected"] != "error"],
    ids=lambda entry: entry["id"],
)
def test_gedcom_to_emitted_gedcom_semantic_roundtrip(entry):
    before = from_gedcom(parse_gedcom(entry_path(entry).read_bytes()))
    emitted = emit_gedcom(before)
    after = from_gedcom(parse_gedcom(emitted))
    assert_roundtrip_equal(before, after)


def test_emitter_is_deterministic():
    snapshot = _corpus_snapshot("roundtrip_core")
    assert emit_gedcom(snapshot) == emit_gedcom(snapshot)


def test_roundtrip_core_matches_reviewed_golden():
    entry = next(item for item in iter_entries() if item["id"] == "roundtrip_core")
    snapshot = _corpus_snapshot("roundtrip_core")
    expected = json.loads(golden_path(entry).read_text(encoding="utf-8"))
    assert project_snapshot(snapshot) == expected


def test_gramps_payload_roundtrip_for_every_object_type():
    snapshot = _corpus_snapshot("roundtrip_core")
    handle_map = {
        key: f"handle-{index}" for index, key in enumerate(sorted(snapshot.records))
    }
    objects: dict[str, list[dict]] = {}
    for key, record in snapshot.records.items():
        payload = build_gramps_payload(
            record, handle_map=handle_map, preserve_ids=True
        )
        validate_payload(record.object_type, payload)
        objects.setdefault(record.object_type, []).append(payload)
    assert set(objects) == {
        "person",
        "family",
        "event",
        "place",
        "source",
        "citation",
        "note",
        "media",
        "repository",
    }
    rebuilt = from_gramps_objects(objects)
    assert_roundtrip_equal(snapshot, rebuilt)


def test_pair_records_uses_stable_identifiers_and_reports_unmatched():
    before = TreeSnapshot(
        records={
            "person:a": CanonicalRecord(
                key="person:a",
                object_type="person",
                identifiers=IdentifierSet(uid=("shared-uid",)),
                data={"primary_name": {"first_name": "A"}},
            ),
            "person:b": CanonicalRecord(
                key="person:b",
                object_type="person",
                data={"primary_name": {"first_name": "B"}},
            ),
        }
    )
    after = TreeSnapshot(
        records={
            "person:x": CanonicalRecord(
                key="person:x",
                object_type="person",
                identifiers=IdentifierSet(uid=("shared-uid",)),
                data={"primary_name": {"first_name": "A"}},
            )
        }
    )
    mapping, errors = pair_records(before, after)
    assert mapping == {"person:a": "person:x"}
    assert any("person:b" in error for error in errors)


def _person_snapshot(key: str, name: str, **kwargs) -> TreeSnapshot:
    return TreeSnapshot(
        records={
            key: CanonicalRecord(
                key=key,
                object_type="person",
                data={
                    "primary_name": {
                        "_class": "Name",
                        "first_name": name,
                        "surname_list": [],
                    },
                    "gender": 2,
                    "private": False,
                    "attribute_list": [],
                },
                **kwargs,
            )
        }
    )


def test_allowlist_handles_xrefs_gramps_ids_and_change():
    before = _person_snapshot("person:a", "Same", handle="h1", gramps_id="I1", change=1)
    after = _person_snapshot("person:b", "Same", handle="h2", gramps_id="I2", change=2)
    assert compare_projections(before, after) == []


def test_allowlist_place_deduplication():
    def snapshot(count: int) -> TreeSnapshot:
        records = {}
        for index in range(count):
            key = f"place:{index}"
            records[key] = CanonicalRecord(
                key=key,
                object_type="place",
                data={
                    "title": "Boston",
                    "name": {"_class": "PlaceName", "value": "Boston"},
                    "place_type": {"_class": "PlaceType", "string": "City"},
                    "lat": "",
                    "long": "",
                    "attribute_list": [],
                },
            )
        return TreeSnapshot(records=records)

    assert compare_projections(snapshot(2), snapshot(1)) == []


def test_allowlist_inline_source_becoming_shared():
    def snapshot(key: str) -> TreeSnapshot:
        return TreeSnapshot(
            records={
                key: CanonicalRecord(
                    key=key,
                    object_type="source",
                    data={
                        "title": "Same source",
                        "author": "",
                        "pubinfo": "",
                        "abbrev": "",
                        "attribute_list": [],
                    },
                )
            }
        )

    assert compare_projections(snapshot("source:inline"), snapshot("source:S1")) == []


def test_allowlist_default_note_type():
    def snapshot(note_type: str) -> TreeSnapshot:
        return TreeSnapshot(
            records={
                "note:n": CanonicalRecord(
                    key="note:n",
                    object_type="note",
                    data={
                        "text": {"_class": "StyledText", "string": "Text", "tags": []},
                        "type": {"_class": "NoteType", "string": note_type},
                    },
                )
            }
        )

    assert compare_projections(snapshot("General"), snapshot("Research")) == []
    strict = frozenset(set(DEFAULT_ALLOWLIST) - {"default-note-type"})
    assert compare_projections(snapshot("General"), snapshot("Research"), allow=strict)


def test_allowlist_media_checksum_and_file_contents_are_excluded():
    def snapshot(checksum: str) -> TreeSnapshot:
        return TreeSnapshot(
            records={
                "media:m": CanonicalRecord(
                    key="media:m",
                    object_type="media",
                    data={
                        "path": "photo.jpg",
                        "mime": "image/jpeg",
                        "desc": "Photo",
                        "checksum": checksum,
                        "attribute_list": [],
                    },
                )
            }
        )

    assert compare_projections(snapshot("abc"), snapshot("def")) == []


def test_allowlist_roman_calendar_text_fallback():
    def snapshot(text: str | None) -> TreeSnapshot:
        date = {
            "_class": "Date",
            "calendar": 0,
            "dateval": [1, 1, 1700, False],
            "modifier": 0,
            "quality": 0,
        }
        if text is not None:
            date["text"] = text
        return TreeSnapshot(
            records={
                "event:e": CanonicalRecord(
                    key="event:e",
                    object_type="event",
                    data={
                        "type": {"_class": "EventType", "string": "Event"},
                        "date": date,
                        "description": "",
                        "attribute_list": [],
                    },
                )
            }
        )

    assert compare_projections(
        snapshot("@#DROMAN@ 1 JAN 1700"), snapshot(None)
    ) == []
    strict = frozenset(set(DEFAULT_ALLOWLIST) - {"roman-calendar-text"})
    assert compare_projections(
        snapshot("@#DROMAN@ 1 JAN 1700"), snapshot(None), allow=strict
    )


def test_allowlist_name_type_normalization():
    def snapshot(name_type: str) -> TreeSnapshot:
        return TreeSnapshot(
            records={
                "person:p": CanonicalRecord(
                    key="person:p",
                    object_type="person",
                    data={
                        "primary_name": {
                            "_class": "Name",
                            "first_name": "A",
                            "surname_list": [],
                            "type": name_type,
                        },
                        "gender": 2,
                        "private": False,
                        "attribute_list": [],
                    },
                )
            }
        )

    assert compare_projections(snapshot("birth"), snapshot("Birth Name")) == []

def _live_event_snapshot(*, date_text=None, name_type="", place_type="City"):
    date = {
        "_class": "Date",
        "calendar": 0,
        "dateval": [10, 12, 1815, False],
        "modifier": 0,
        "quality": 0,
    }
    if date_text is not None:
        date["text"] = date_text
    return TreeSnapshot(
        records={
            "person:p": CanonicalRecord(
                key="person:p",
                object_type="person",
                data={
                    "primary_name": {
                        "_class": "Name",
                        "first_name": "Ada",
                        "surname_list": [],
                        "type": name_type,
                    },
                    "gender": 0,
                    "private": False,
                    "attribute_list": [],
                },
            ),
            "event:e": CanonicalRecord(
                key="event:e",
                object_type="event",
                data={
                    "type": {"_class": "EventType", "string": "Birth"},
                    "date": date,
                    "description": "",
                    "attribute_list": [],
                },
            ),
            "place:p": CanonicalRecord(
                key="place:p",
                object_type="place",
                data={
                    "title": "London, England",
                    "place_type": {"_class": "PlaceType", "string": place_type},
                    "lat": "51.5074",
                    "long": "-0.1278",
                    "attribute_list": [],
                },
            ),
        }
    )


def test_live_allowlist_ignores_structured_date_text():
    before = _live_event_snapshot(date_text="10 DEC 1815")
    after = _live_event_snapshot(date_text=None)
    assert compare_projections(before, after, allow=LIVE_GEDCOM_ALLOWLIST) == []
    strict = frozenset(set(LIVE_GEDCOM_ALLOWLIST) - {"date-text"})
    assert compare_projections(before, after, allow=strict)


def test_live_allowlist_defaults_empty_name_type():
    before = _live_event_snapshot(name_type="")
    after = _live_event_snapshot(name_type="Birth Name")
    assert compare_projections(before, after, allow=LIVE_GEDCOM_ALLOWLIST) == []
    strict = frozenset(set(LIVE_GEDCOM_ALLOWLIST) - {"name-type-default"})
    assert compare_projections(before, after, allow=strict)


def test_live_allowlist_media_path_rebase_and_place_type_loss():
    before = _live_event_snapshot()
    after = _live_event_snapshot(place_type="Unknown")
    before.records["media:m"] = CanonicalRecord(
        key="media:m",
        object_type="media",
        data={
            "path": "portraits/ada.jpg",
            "mime": "image/jpeg",
            "desc": "Ada portrait",
            "attribute_list": [],
        },
    )
    after.records["media:m"] = CanonicalRecord(
        key="media:m",
        object_type="media",
        data={
            "path": "/app/persist/grampshome/gramps/portraits/ada.jpg",
            "mime": "image/jpeg",
            "desc": "Ada portrait",
            "attribute_list": [],
        },
    )
    assert compare_projections(before, after, allow=LIVE_GEDCOM_ALLOWLIST) == []
    strict = frozenset(
        set(LIVE_GEDCOM_ALLOWLIST) - {"media-path-rebase", "place-type-loss"}
    )
    assert compare_projections(before, after, allow=strict)


def test_live_allowlist_place_title_dedup_prefers_coordinates():
    before = _live_event_snapshot()
    before.records["place:empty"] = CanonicalRecord(
        key="place:empty",
        object_type="place",
        data={
            "title": "London, England",
            "place_type": {"_class": "PlaceType", "string": "Unknown"},
            "lat": "",
            "long": "",
            "attribute_list": [],
        },
    )
    after = _live_event_snapshot(place_type="Unknown")
    assert compare_projections(before, after, allow=LIVE_GEDCOM_ALLOWLIST) == []
    strict = frozenset(set(LIVE_GEDCOM_ALLOWLIST) - {"place-title-dedup"})
    assert compare_projections(before, after, allow=strict)


def test_live_allowlist_repository_address_street_synthesis():
    def snapshot(address):
        return TreeSnapshot(
            records={
                "repository:r": CanonicalRecord(
                    key="repository:r",
                    object_type="repository",
                    data={
                        "name": "Synthetic Library",
                        "type": {"_class": "RepositoryType", "string": "Unknown"},
                        "address_list": [address],
                        "urls": [],
                    },
                )
            }
        )

    before = snapshot({"_class": "Address", "city": "London", "country": "England"})
    after = snapshot(
        {
            "_class": "Address",
            "city": "London",
            "country": "England",
            "street": "London\nEngland",
        }
    )
    assert compare_projections(before, after, allow=LIVE_GEDCOM_ALLOWLIST) == []
    strict = frozenset(
        set(LIVE_GEDCOM_ALLOWLIST) - {"repository-address-street"}
    )
    assert compare_projections(before, after, allow=strict)


def test_live_allowlist_filters_import_generated_notes():
    def snapshot(*, extra_note: bool):
        records = {
            "note:keep": CanonicalRecord(
                key="note:keep",
                object_type="note",
                data={
                    "text": {"_class": "StyledText", "string": "Keep me", "tags": []},
                    "type": {"_class": "NoteType", "string": "General"},
                },
            )
        }
        if extra_note:
            records["note:import"] = CanonicalRecord(
                key="note:import",
                object_type="note",
                data={
                    "text": {
                        "_class": "StyledText",
                        "string": "Records not imported into OBJE (multi-media object)",
                        "tags": [],
                    },
                    "type": {"_class": "NoteType", "string": "General"},
                },
            )
        return TreeSnapshot(records=records)

    before = snapshot(extra_note=False)
    after = snapshot(extra_note=True)
    assert compare_projections(before, after, allow=LIVE_GEDCOM_ALLOWLIST) == []
    strict = frozenset(set(LIVE_GEDCOM_ALLOWLIST) - {"import-generated-notes"})
    assert compare_projections(before, after, allow=strict)

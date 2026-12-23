"""Hypothesis strategies for GEDCOM parser, mapper, and mutation tests."""

from __future__ import annotations

from typing import Any

from hypothesis import strategies as st

from gramps_mcp.tree_model import CanonicalRecord, IdentifierSet, TreeSnapshot

_SAFE_ALPHABET = st.characters(
    blacklist_categories=("Cs",)  # type: ignore[arg-type]
)
name_text = st.text(
    alphabet=st.characters(
        blacklist_categories=("Cs",),  # type: ignore[arg-type]
        blacklist_characters="/",
    ),
    max_size=30,
)
short_text = st.text(alphabet=_SAFE_ALPHABET, max_size=30)
values = st.text(alphabet=_SAFE_ALPHABET, max_size=80)
levels = st.integers(min_value=0, max_value=8)
xref_names = st.from_regex(r"[A-Za-z0-9_-]{1,10}", fullmatch=True)
tags = st.sampled_from(
    [
        "HEAD",
        "TRLR",
        "INDI",
        "FAM",
        "SOUR",
        "NOTE",
        "SNOTE",
        "OBJE",
        "REPO",
        "NAME",
        "SEX",
        "BIRT",
        "DEAT",
        "DATE",
        "PLAC",
        "FILE",
        "FORM",
        "TITL",
        "CONT",
        "CONC",
        "CHAR",
        "VERS",
        "GEDC",
        "_CUSTOM",
        "UID",
        "EXID",
        "PHRASE",
        "TIME",
    ]
)


def _line(level: int, xref: str | None, tag: str, value: str) -> str:
    parts = [str(level)]
    if xref:
        parts.append(f"@{xref}@")
    parts.append(tag)
    if value:
        parts.append(value)
    return " ".join(parts)


@st.composite
def valid_lines(draw) -> str:
    level = draw(levels)
    tag = draw(tags)
    value = draw(values)
    xref = draw(xref_names) if level == 0 and draw(st.booleans()) else None
    return _line(level, xref, tag, value)


@st.composite
def malformed_lines(draw) -> str:
    kind = draw(st.integers(min_value=0, max_value=7))
    if kind == 0:
        return draw(short_text)
    if kind == 1:
        return f"{draw(levels)} @{draw(short_text)}"
    if kind == 2:
        return f"{draw(levels)} @{draw(short_text)}@"
    if kind == 3:
        return f"{draw(levels)} @{draw(short_text)}@ BAD TAG"
    if kind == 4:
        return f"{draw(levels)} {draw(short_text)}".replace(" ", "")
    if kind == 5:
        return f"{draw(st.integers(min_value=0, max_value=99))} _BAD-TAG value"
    if kind == 6:
        return f"{draw(levels)} @{draw(xref_names)}@ {draw(tags)} {draw(values)}"
    return f"{draw(levels)} {draw(tags)} {draw(values)}\x00"


@st.composite
def line_documents(draw) -> str:
    lines = [draw(valid_lines()) for _ in range(draw(st.integers(min_value=0, max_value=15)))]
    return "\n".join(lines)


@st.composite
def record_trees(draw) -> str:
    """A syntactically valid header plus a bounded nested record tree."""

    lines = ["0 HEAD", "1 GEDC", "2 VERS 5.5.1", "1 CHAR UTF-8"]
    for _ in range(draw(st.integers(min_value=0, max_value=4))):
        xref = draw(xref_names)
        tag = draw(st.sampled_from(["INDI", "FAM", "SOUR", "NOTE", "OBJE", "REPO"]))
        lines.append(f"0 @{xref}@ {tag}")
        previous_level = 0
        for _ in range(draw(st.integers(min_value=0, max_value=8))):
            level = draw(st.integers(min_value=1, max_value=min(previous_level + 1, 5)))
            child_tag = draw(tags)
            child_value = draw(values)
            lines.append(_line(level, None, child_tag, child_value))
            previous_level = level
    lines.append("0 TRLR")
    return "\n".join(lines) + "\n"


@st.composite
def encoded_documents(draw) -> bytes:
    text = draw(record_trees())
    encoding = draw(
        st.sampled_from(
            [
                "utf-8",
                "utf-8-bom",
                "utf-16-le",
                "utf-16-be",
                "utf-16-bom",
                "ascii",
                "cp1252",
                "ansel-like",
            ]
        )
    )
    if encoding == "utf-8":
        return text.encode("utf-8")
    if encoding == "utf-8-bom":
        return b"\xef\xbb\xbf" + text.encode("utf-8")
    if encoding == "utf-16-le":
        return text.encode("utf-16-le")
    if encoding == "utf-16-be":
        return text.encode("utf-16-be")
    if encoding == "utf-16-bom":
        return b"\xff\xfe" + text.encode("utf-16-le")
    if encoding == "ascii":
        return text.encode("ascii", errors="replace")
    if encoding == "cp1252":
        return text.encode("cp1252", errors="replace")
    return text.encode("ascii", errors="replace") + bytes(
        draw(st.lists(st.integers(min_value=0x80, max_value=0xFF), max_size=8))
    )


date_expressions = st.one_of(
    st.sampled_from(
        [
            "1 JAN 1900",
            "FEB 1902",
            "1900",
            "BEF 2 FEB 1902",
            "AFT 1900",
            "ABT 1900",
            "CAL 1900",
            "EST 1900",
            "INT 1900 (a phrase)",
            "BET 1 JAN 1900 AND 2 FEB 1901",
            "FROM 1 JAN 1900 TO 1901",
            "FROM 1900",
            "TO 1900",
            "10 FEB 1731/32",
            "12 MAY 44 B.C.",
            "12 MAY 44 BCE",
            "@#DJULIAN@ 1 JAN 1700",
            "@#DHEBREW@ 1 TSH 5700",
            "@#DFRENCH R@ 1 VENDEMIAIRE 1",
            "@#DFRENCH_R@ 1 VENDEMIAIRE 1",
            "@#DROMAN@ 1 JAN 1700",
            "@#DUNKNOWN@ 1 JAN 1700",
            "31 FEB 1900",
            "(unknown)",
            "",
            "not a date",
            "@#D 1 JAN 1900",
        ]
    ),
    st.builds(
        lambda day, month, year: f"{day} {month} {year}",
        st.integers(min_value=0, max_value=35),
        st.sampled_from(["JAN", "FEB", "TSH", "VENDEMIAIRE", "XXX"]),
        st.integers(min_value=0, max_value=9999),
    ),
    short_text,
)

names = st.one_of(
    st.builds(
        lambda given, surname, suffix: f"{given} /{surname}/ {suffix}".strip(),
        short_text,
        short_text,
        short_text,
    ),
    short_text,
)

places = st.builds(
    lambda city, region: f"{city}, {region}",
    short_text,
    short_text,
)

coordinates = st.one_of(
    st.builds(lambda value: f"N{value}", st.floats(allow_nan=False, allow_infinity=False)),
    st.builds(lambda value: f"W{value}", st.floats(allow_nan=False, allow_infinity=False)),
    short_text,
)


@st.composite
def canonical_records(draw) -> CanonicalRecord:
    object_type = draw(
        st.sampled_from(
            [
                "person",
                "family",
                "event",
                "place",
                "source",
                "citation",
                "note",
                "media",
                "repository",
            ]
        )
    )
    key = f"{object_type}:{draw(xref_names)}"
    identifiers = IdentifierSet(
        refn=tuple(v for v in draw(st.lists(short_text, max_size=2)) if v.strip()),
        uid=tuple(v for v in draw(st.lists(short_text, max_size=2)) if v.strip()),
    )
    data: dict[str, Any] = {"private": draw(st.booleans())}
    if object_type == "person":
        data.update(
            {
                "primary_name": {
                    "_class": "Name",
                    "first_name": draw(name_text),
                    "surname_list": [
                        {"_class": "Surname", "surname": draw(name_text)}
                    ],
                },
                "gender": draw(st.integers(min_value=0, max_value=3)),
                "alternate_names": [],
                "attribute_list": [],
            }
        )
    elif object_type == "family":
        data.update(
            {
                "type": {"_class": "FamilyType", "string": "Married"},
                "attribute_list": [],
            }
        )
    elif object_type == "event":
        data.update(
            {
                "type": {"_class": "EventType", "string": "Birth"},
                "date": None,
                "description": draw(short_text),
                "attribute_list": [],
            }
        )
    elif object_type == "place":
        data.update(
            {
                "title": draw(short_text),
                "name": {"_class": "PlaceName", "value": draw(short_text)},
                "place_type": {"_class": "PlaceType", "string": "City"},
                "lat": "",
                "long": "",
            }
        )
    elif object_type == "source":
        data.update(
            {
                "title": draw(short_text),
                "author": draw(short_text),
                "pubinfo": "",
                "abbrev": "",
                "attribute_list": [],
            }
        )
    elif object_type == "citation":
        data.update(
            {
                "page": draw(short_text),
                "confidence": draw(st.integers(min_value=0, max_value=4)),
                "date": None,
                "attribute_list": [],
            }
        )
    elif object_type == "note":
        data.update(
            {
                "text": {
                    "_class": "StyledText",
                    "string": draw(values),
                    "tags": [],
                },
                "type": {"_class": "NoteType", "string": "General"},
                "format": 0,
            }
        )
    elif object_type == "media":
        data.update(
            {
                "desc": draw(short_text),
                "path": draw(short_text),
                "mime": "",
                "checksum": "",
                "attribute_list": [],
            }
        )
    elif object_type == "repository":
        data.update(
            {
                "name": draw(short_text),
                "type": {"_class": "RepositoryType", "string": "Archive"},
                "address_list": [],
                "urls": [],
            }
        )
    return CanonicalRecord(
        key=key,
        object_type=object_type,
        private=bool(data["private"]),
        identifiers=identifiers,
        data=data,
    )


@st.composite
def tree_snapshots(draw) -> TreeSnapshot:
    records = draw(st.lists(canonical_records(), max_size=6))
    unique: dict[str, CanonicalRecord] = {}
    for record in records:
        unique.setdefault(record.key, record)

    people = [key for key, record in unique.items() if record.object_type == "person"]
    families = [
        key for key, record in unique.items() if record.object_type == "family"
    ]
    events = [key for key, record in unique.items() if record.object_type == "event"]
    places = [key for key, record in unique.items() if record.object_type == "place"]
    sources = [
        key for key, record in unique.items() if record.object_type == "source"
    ]
    citations = [
        key for key, record in unique.items() if record.object_type == "citation"
    ]
    notes = [key for key, record in unique.items() if record.object_type == "note"]
    media = [key for key, record in unique.items() if record.object_type == "media"]
    repositories = [
        key for key, record in unique.items() if record.object_type == "repository"
    ]

    for index, key in enumerate(events):
        event = unique[key]
        if places:
            event.refs["place"] = [places[index % len(places)]]
        owners = people or families
        if owners:
            owner = unique[owners[index % len(owners)]]
            owner.refs.setdefault("event_ref_list", []).append(key)
            owner.data.setdefault("event_ref_list", []).append(
                {"_class": "EventRef", "role": "Primary"}
            )
    for index, key in enumerate(citations):
        citation = unique[key]
        if sources:
            citation.refs["source_handle"] = [sources[index % len(sources)]]
        if people:
            person = unique[people[0]]
            person.refs.setdefault("citation_list", []).append(key)
    for index, key in enumerate(notes):
        if people:
            person = unique[people[index % len(people)]]
            person.refs.setdefault("note_list", []).append(key)
    for index, key in enumerate(media):
        if people:
            person = unique[people[index % len(people)]]
            person.refs.setdefault("media_list", []).append(key)
    for index, key in enumerate(repositories):
        if sources:
            source = unique[sources[index % len(sources)]]
            source.refs.setdefault("reporef_list", []).append(key)
            source.data.setdefault("reporef_list", []).append(
                {"_class": "RepoRef", "call_number": str(index)}
            )
    for index, key in enumerate(families):
        family = unique[key]
        has_marriage = any(
            unique[event_key].data.get("type", {}).get("string") == "Marriage"
            for event_key in family.refs.get("event_ref_list", [])
            if event_key in unique
        )
        if not has_marriage:
            family.data["type"] = {"_class": "FamilyType", "string": "Unknown"}
        if people:
            family.refs["father_handle"] = [people[index % len(people)]]
            family.refs["mother_handle"] = [
                people[(index + 1) % len(people)]
            ]
            family.refs["child_ref_list"] = list(people)
            family.data["child_ref_list"] = [
                {"_class": "ChildRef"} for _ in people
            ]
    referenced_places = {
        target
        for event_key in events
        for target in unique[event_key].refs.get("place", [])
    }
    for index, place_key in enumerate(places):
        if place_key in referenced_places:
            continue
        key = f"event:auto-place-{index}"
        suffix = 0
        while key in unique:
            suffix += 1
            key = f"event:auto-place-{index}-{suffix}"
        unique[key] = CanonicalRecord(
            key=key,
            object_type="event",
            data={
                "type": {"_class": "EventType", "string": "Event"},
                "date": None,
                "description": "",
                "private": False,
                "attribute_list": [],
            },
            refs={"place": [place_key]},
        )
        events.append(key)
        owners = people or families
        if owners:
            owner = unique[owners[0]]
            owner.refs.setdefault("event_ref_list", []).append(key)
            owner.data.setdefault("event_ref_list", []).append(
                {"_class": "EventRef", "role": "Primary"}
            )

    def ensure_person() -> str:
        if people:
            return people[0]
        key = "person:auto"
        suffix = 0
        while key in unique:
            suffix += 1
            key = f"person:auto-{suffix}"
        unique[key] = CanonicalRecord(
            key=key,
            object_type="person",
            data={
                "primary_name": {
                    "_class": "Name",
                    "first_name": "",
                    "surname_list": [],
                },
                "gender": 2,
                "private": False,
                "alternate_names": [],
                "attribute_list": [],
            },
        )
        people.append(key)
        return key

    def ensure_source() -> str:
        if sources:
            return sources[0]
        key = "source:auto"
        suffix = 0
        while key in unique:
            suffix += 1
            key = f"source:auto-{suffix}"
        unique[key] = CanonicalRecord(
            key=key,
            object_type="source",
            data={
                "title": "",
                "author": "",
                "pubinfo": "",
                "abbrev": "",
                "attribute_list": [],
            },
        )
        sources.append(key)
        return key

    if events and not (people or families):
        owner_key = ensure_person()
        owner = unique[owner_key]
        for event_key in events:
            owner.refs.setdefault("event_ref_list", []).append(event_key)
            owner.data.setdefault("event_ref_list", []).append(
                {"_class": "EventRef", "role": "Primary"}
            )
    if citations:
        owner_key = ensure_person()
        owner = unique[owner_key]
        source_key = ensure_source()
        for citation_key in citations:
            citation = unique[citation_key]
            if not citation.refs.get("source_handle"):
                citation.refs["source_handle"] = [source_key]
            if citation_key not in owner.refs.get("citation_list", []):
                owner.refs.setdefault("citation_list", []).append(citation_key)
    for record in unique.values():
        record.ref_meta = {}
        record.__post_init__()
    return TreeSnapshot(records=unique)


@st.composite
def mutated_bytes(draw, seed: bytes | None = None) -> bytes:
    data = bytearray(seed if seed is not None else draw(st.binary(max_size=512)))
    if not data:
        data = bytearray(b"0 HEAD\n")
    for _ in range(draw(st.integers(min_value=1, max_value=8))):
        operation = draw(st.integers(min_value=0, max_value=5))
        position = draw(st.integers(min_value=0, max_value=max(0, len(data) - 1)))
        if operation == 0 and data:
            data[position] ^= 1 << draw(st.integers(min_value=0, max_value=7))
        elif operation == 1:
            del data[position : position + draw(st.integers(min_value=1, max_value=8))]
        elif operation == 2:
            data[position:position] = bytes(
                draw(st.lists(st.integers(min_value=0, max_value=255), max_size=8))
            )
        elif operation == 3 and data:
            data[position:position] = data[position : position + 4]
        elif operation == 4 and data:
            del data[position:]
        elif operation == 5 and data:
            chunk = bytes(data[position : position + 8])
            data[position:position] = chunk * draw(st.integers(min_value=1, max_value=4))
    return bytes(data)


__all__ = [
    "canonical_records",
    "coordinates",
    "date_expressions",
    "encoded_documents",
    "line_documents",
    "malformed_lines",
    "mutated_bytes",
    "names",
    "places",
    "record_trees",
    "tree_snapshots",
    "valid_lines",
    "values",
]